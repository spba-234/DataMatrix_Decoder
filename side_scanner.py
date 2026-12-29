"""
Side barcode scanner — watches the rack's side label with a second ESP32 camera.

A second OV5640 camera is mounted to the side of the enclosure, pointing at
the barcode label on the tray. This module streams frames from that camera
continuously in the background and reads the 1D barcode (Code 128 / EAN / etc.)
the moment a tray slides in.

No button is needed — it fires automatically:
  - "Tray in"  fires once the same barcode is confirmed in two consecutive frames
  - "Tray out" fires after the barcode has been absent for 1.5 seconds

Run directly for a quick command-line test:
    python side_scanner.py
"""

import collections  # deque — a fixed-length list we use as a rolling window of the last few frame results
import queue        # Thread-safe message queue between the scanner thread and the UI thread
import threading    # The scanner runs on its own thread so it never blocks the UI
import time         # For the absence timer (when did we last see a barcode?) and FPS counting
import tkinter as tk  # Basic label widget that we swap a camera image into every frame

import cv2 as cv    # Resizing frames to fit the preview canvas, drawing the barcode outline, colour conversion
import numpy as np  # Array maths on pixel data and barcode corner coordinates

import esp_camera   # Our USB camera driver — handles all serial communication with the ESP32 board

# zxing-cpp does the actual barcode decoding.
# We import it here with a try/except so the whole app doesn't crash if it's
# not installed — instead we report the error when scanning actually starts.
try:
    import zxingcpp         # The barcode decoder library
except ImportError:
    zxingcpp = None         # If it's missing, every function that needs it will raise a clear error message


# ── Scanner behaviour settings ────────────────────────────────────────────────

SIDE_SIZE    = "HD"     # Capture at 1280×720 — close-up labels don't need 5 MP, and HD gives ~20 fps
SIDE_QUALITY = 10       # JPEG quality 10 — fast to transfer and plenty sharp enough for barcode lines

CONFIRM_READS  = 2      # The same barcode text must appear this many times in the last 3 frames
                        # before we declare the tray "in". Stops a single noisy frame triggering a false event.

ABSENT_SECONDS = 1.5    # Once no barcode has been seen for this many seconds, we declare the tray "out".
                        # Short enough to feel instant, but long enough to survive a momentary missed read.


# ── Barcode format helpers ────────────────────────────────────────────────────

def _linear_format():
    """
    Returns the zxing-cpp constant for 1D (linear) barcode formats.

    The name of this constant changed between library versions.
    We try both names so the code works regardless of which is installed.
    Returns None only if neither name exists (broken install).
    """
    for name in ("LinearCodes", "AllLinear"):               # Try the new name first, then the old one
        fmt = getattr(zxingcpp.BarcodeFormat, name, None)  # Look up the attribute; None if it doesn't exist
        if fmt is not None:                                 # We found the right name for this version
            return fmt                                      # Return the format constant and stop searching
    return None                                             # Neither name matched — something is wrong with the install


def read_linear(gray):
    """
    Tries to read a 1D barcode from a greyscale camera frame.

    Attempts the raw frame first, then a lightly sharpened version.
    Labels that are slightly out of focus often decode on the second pass
    even when the first fails.

    Returns:
      (text, quad)  — the decoded string and the four corner pixels as a 4×2 numpy array
      (None, None)  — if no barcode was found in either attempt
    """
    if zxingcpp is None:                                                # Library not installed — fail loudly
        raise RuntimeError("zxing-cpp is not installed (pip install zxing-cpp)")

    fmt = _linear_format()  # Get the barcode format constant we'll pass to the decoder

    # Unsharp mask: take the original, subtract a blurred copy, add it back amplified.
    # The formula  2.0 * gray - 1.0 * blur  = gray + (gray - blur) = sharpened edges.
    # This helps thin barcode stripes show up better without introducing colour fringing.
    sharp = cv.addWeighted(gray, 2.0, cv.GaussianBlur(gray, (0, 0), 2), -1.0, 0)

    for img in (gray, sharp):   # Try the original first, then the sharpened version
        for r in zxingcpp.read_barcodes(img, formats=fmt, try_rotate=True, try_downscale=True):  # Ask the decoder for all barcodes it can find
            if r.text:                      # Ignore any results with empty text (partial reads)
                p = r.position             # The position object holds the four corner coordinates of the barcode

                # Build a 4×2 numpy array of corner points in order: TL, TR, BR, BL
                quad = np.array([
                    (p.top_left.x,     p.top_left.y),      # Top-left corner pixel
                    (p.top_right.x,    p.top_right.y),     # Top-right corner pixel
                    (p.bottom_right.x, p.bottom_right.y),  # Bottom-right corner pixel
                    (p.bottom_left.x,  p.bottom_left.y),   # Bottom-left corner pixel
                ], np.int32)                                # int32 is what OpenCV's polylines expects

                return r.text, quad     # Return the first valid barcode we find and stop searching

    return None, None   # We tried both images and found nothing


# ── Tray event logic ──────────────────────────────────────────────────────────

class TrayTracker:
    """
    Converts raw per-frame barcode reads into clean "tray in" / "tray out" events.

    Per-frame reads are noisy — a single bad frame, partial read, or brief
    occlusion shouldn't flip the tray state. This class adds a small confirmation
    window and an absence timeout so only real state changes fire events.

    Call update(text, now) every frame to get back:
      ("in",  barcode_text)   — tray just confirmed as present
      ("out", barcode_text)   — tray just confirmed as absent
      None                    — no state change this frame
    """

    def __init__(self, confirm=CONFIRM_READS, absent=ABSENT_SECONDS):
        self.confirm   = confirm                        # How many matching reads needed before firing "in"
        self.absent    = absent                         # How many seconds with no read before firing "out"
        self.recent    = collections.deque(maxlen=3)    # Rolling window of the last 3 frame results (text or None)
        self.current   = None                           # The barcode text of whatever tray is currently in the rack
        self.last_seen = 0.0                            # Monotonic timestamp of the last successful barcode read

    def update(self, text, now):
        """
        Feed in this frame's result and get back a tray event (or None).

        text — the decoded barcode string this frame, or None if the frame had no barcode
        now  — the current time from time.monotonic()
        """
        self.recent.append(text)        # Add this frame's result to the rolling window, dropping the oldest if full

        if text:                                                                            # We got a valid read this frame
            self.last_seen = now                                                            # Update the timestamp so the absence timer resets

            if text != self.current and self.recent.count(text) >= self.confirm:           # New tray (or swapped tray) confirmed enough times in the window?
                self.current = text                                                         # This also handles the case of swapping directly from one tray to another
                return ("in", text)                                                        # Fire the "tray in" event

        elif self.current and now - self.last_seen > self.absent:   # No read this frame, we had a tray, and it's been absent long enough
            gone, self.current = self.current, None                 # Capture the outgoing rack ID and clear the current tray
            return ("out", gone)                                    # Fire the "tray out" event with the ID of the tray that left

        return None     # Nothing has changed this frame


# ── Background streaming thread ───────────────────────────────────────────────

class SideScanner:
    """
    Streams the side camera continuously on a background thread and emits tray events.

    Events go onto the self.events queue as tuples:
      ("status", text)       — connection info or waiting message
      ("in",     rack_id)    — a tray was just confirmed as present
      ("out",    rack_id)    — a tray was just confirmed as gone
      ("error",  text)       — something broke

    The latest decoded frame is always in self.latest as:
      (bgr_image, quad_or_None, barcode_text_or_None, fps_float)
    """

    def __init__(self, serial=None, port=None):
        self.serial = serial    # USB serial number of the board (stays constant even if the port path changes)
        self.port   = port      # Fixed port path (e.g. /dev/ttyACM1) if we don't have a serial number

        self.events    = queue.Queue()      # Events the UI thread should react to
        self.latest    = None               # Latest (frame, quad, text, fps) for the UI to display
        self.lock      = threading.Lock()   # Prevents the UI thread reading self.latest while we're writing it
        self.stop_flag = threading.Event()  # Set this flag to ask the thread to exit cleanly
        self.tracker   = TrayTracker()      # Converts per-frame reads into tray events

        self.thread = threading.Thread(target=self._run, daemon=True)   # daemon=True: thread dies automatically when the app exits

    def start(self):
        """Starts the background thread and returns self so you can chain: scanner = SideScanner().start()"""
        self.thread.start()     # Launch the thread — it immediately starts looking for a camera
        return self             # Return self so the caller can store the scanner and call start() in one line

    def stop(self):
        """Signals the background thread to exit on its next loop iteration."""
        self.stop_flag.set()    # The thread checks this flag at the top of every iteration

    def _run(self):
        """
        Main loop for the background thread.

        Waits until a camera appears, connects, streams frames, and
        automatically reconnects if the camera is unplugged or resets.
        Runs until stop() is called.
        """
        if zxingcpp is None:                                            # Can't scan without the decoder
            self.events.put(("error", "zxing-cpp is not installed"))    # Let the UI know so it can tell the user
            return                                                      # Exit the thread — there's nothing we can do

        waiting_said = False    # Tracks whether we've already posted the "waiting for camera" status message

        while not self.stop_flag.is_set():  # Keep running until stop() is called

            # ── Find the port to use this iteration ───────────────────────────
            if self.serial:
                port = esp_camera.port_for_serial(self.serial)  # We know the serial number — look up its current port path
            elif self.port:
                port = self.port                                # We were given a fixed port path — use it directly
            else:
                cams = esp_camera.list_cameras()                # No preference yet — scan all connected boards
                port = cams[-1][0] if cams else None            # Take the last one; photo camera is usually first (/dev/ttyACM0)

                if cams and cams[-1][1]:                        # Did the last board have a serial number?
                    self.serial = cams[-1][1]                   # Remember it so we keep using the same board after a replug
                    esp_camera.EXCLUDE_SERIALS.add(self.serial) # Tell the photo camera driver to leave this board alone

            # ── If no camera is available, wait and try again ─────────────────
            if not port:
                if not waiting_said:                            # Only post this message once, not every second
                    self.events.put(("status", "Waiting for the side camera… (plug it in)"))
                    waiting_said = True                         # Don't repeat the message on the next iteration
                time.sleep(1.0)                                 # Wait a second before scanning for cameras again
                continue                                        # Jump back to the top of the loop

            # ── Stream until the camera disconnects ───────────────────────────
            try:
                with esp_camera.EspCamera(port) as cam:                             # Open the camera connection
                    self.events.put(("status", f"Watching for a tray ({port})"))    # Tell the UI we're connected and scanning
                    waiting_said = False                                             # Reset so "waiting" will show again if it disconnects
                    self._stream(cam)                                               # Loop inside here until the camera throws or stop_flag is set

            except Exception as e:
                if self.stop_flag.is_set():     # If stop() was called, this exception is expected — just exit cleanly
                    break
                self.events.put(("status", f"Side camera: {e}. Reconnecting…"))    # Camera dropped — tell the UI and try again
                time.sleep(1.5)                                                      # Brief pause before reconnecting

    def _stream(self, cam):
        """
        Grab frames continuously, decode barcodes, and store results.

        Runs until the camera raises an exception or stop_flag is set.
        Each frame result is stored in self.latest so the UI can display it.
        """
        frames = 0              # Frame counter for FPS calculation
        t0     = time.monotonic()   # Time of the last FPS reset
        fps    = 0.0            # Most recently measured frames per second

        while not self.stop_flag.is_set():  # Keep looping until stop() is called

            data, _, _ = cam.capture(size=SIDE_SIZE, quality=SIDE_QUALITY, fast=True, timeout=10)  # Grab the newest buffered JPEG frame — fast=True skips waiting for a fresh one

            img = cv.imdecode(np.frombuffer(data, np.uint8), cv.IMREAD_COLOR)  # Decode the JPEG bytes into a BGR numpy pixel array
            if img is None:     # imdecode returns None for corrupt or empty data
                continue        # Skip this frame and try again immediately

            text, quad = read_linear(cv.cvtColor(img, cv.COLOR_BGR2GRAY))  # Convert to greyscale and try to find a barcode

            ev = self.tracker.update(text, time.monotonic())   # Feed the result to the tracker — it may fire a tray event
            if ev:                                              # Did the tracker detect a tray state change?
                self.events.put(ev)                            # Post the event so the UI thread can react to it

            frames += 1                                         # Count this frame
            if time.monotonic() - t0 >= 1.0:                   # Has a full second passed?
                fps    = frames / (time.monotonic() - t0)       # Calculate frames per second over the last second
                frames = 0                                      # Reset the frame counter
                t0     = time.monotonic()                       # Reset the timer

            with self.lock:                                     # Lock before writing self.latest
                self.latest = (img, quad, text, fps)            # Overwrite with the newest frame — UI thread picks this up on its next poll


# ── UI colours and dimensions ─────────────────────────────────────────────────
# Dark theme matching the rest of the app — defined here because SideWindow uses them

BG, PANEL, PANEL_2, BORDER = "#16181d", "#1f2229", "#272b34", "#343a46"    # Background shades from darkest to lightest
TEXT, MUTED, GOOD, WARN     = "#e9ecf1", "#8b93a3", "#2fa25a", "#e8a33d"   # Text: normal, dimmed, success green, warning orange

VIEW_W, VIEW_H = 640, 360   # The side camera preview is smaller than the main camera preview


def _camera_label(dev, sn):
    """
    Returns a human-readable label for a camera device.

    Shows the port path (e.g. /dev/ttyACM1) plus the last 8 characters of
    the serial number so you can tell two identical boards apart. If there's
    no serial number, just shows the port path.
    """
    return f"{dev}  ·  …{sn[-8:]}" if sn else dev  # sn[-8:] gives the last 8 chars — enough to be unique, short enough to fit


# ── Side camera window ────────────────────────────────────────────────────────

class SideWindow:
    """
    Floating window that shows the side camera preview and reports the current rack ID.

    Starts a SideScanner in the background and displays events and frames as
    they arrive. Includes a camera selector dropdown so the user can switch
    between boards without restarting.

    Callbacks:
      on_tray(rack_id or None)  — called on the Tk thread when a tray arrives or leaves
      on_camera(serial)         — called when the user manually picks a different camera
                                  so the choice can be remembered between sessions
    """

    def __init__(self, master, serial=None, on_tray=None, on_camera=None, font="Segoe UI"):
        import customtkinter as ctk     # Import here so other modules can import side_scanner without ctk installed
        self.ctk = ctk                  # Store the reference so other methods can use ctk without re-importing

        self.win = ctk.CTkToplevel(master)          # Create a child toplevel window attached to the main window
        self.win.title("Side barcode · rack ID")    # Title bar text
        self.win.configure(fg_color=BG)             # Dark background matching the rest of the app
        self.win.resizable(False, False)             # Fixed size — prevents layout getting weird

        self.on_tray   = on_tray   or (lambda t: None)  # Default to a no-op so we don't have to check for None later
        self.on_camera = on_camera or (lambda s: None)  # Same for the camera change callback

        self.scanner  = None    # The active SideScanner instance (replaced whenever the user changes cameras)
        self._tk_view = None    # Tkinter image reference — must stay alive or the image vanishes from the label
        self._alive   = True    # Flipped to False when the window is closed, stops the poll loop

        # ── Fonts ─────────────────────────────────────────────────────────────
        f    = ctk.CTkFont(font, 12)           # Normal text
        fs   = ctk.CTkFont(font, 11)           # Small label text
        fbig = ctk.CTkFont(font, 30, "bold")   # Large bold for the rack ID

        # ── Layout container ──────────────────────────────────────────────────
        body = ctk.CTkFrame(self.win, fg_color="transparent")   # Transparent wrapper so the BG colour shows through
        body.pack(padx=16, pady=16)                              # 16 px outer margin

        # ── Top bar: camera selector ──────────────────────────────────────────
        top = ctk.CTkFrame(body, fg_color="transparent")    # Another transparent row for the camera picker controls
        top.pack(fill="x", pady=(0, 8))                     # Stretch across the full width; 8 px gap below

        ctk.CTkLabel(top, text="Side camera", font=f, text_color=MUTED).pack(side="left")  # Static "Side camera" label on the left

        self.cam_var  = ctk.StringVar(value="")     # Holds the currently selected camera label text
        self.cam_menu = ctk.CTkOptionMenu(
            top, variable=self.cam_var, values=[""],    # Start with a blank list; _refresh() fills it in
            width=260, font=f, dropdown_font=f,
            fg_color=PANEL_2, button_color=PANEL_2,
            command=self._pick,                         # _pick() is called when the user selects a different camera
        )
        self.cam_menu.pack(side="left", padx=8)         # 8 px gap between the label and the dropdown

        ctk.CTkButton(
            top, text="↻", width=32, font=f,
            fg_color=PANEL_2, hover_color=BORDER,
            command=self._refresh,                      # Rescan for connected boards when clicked
        ).pack(side="left")                             # Sits right next to the dropdown

        # ── Camera preview label ──────────────────────────────────────────────
        self.view = tk.Label(
            body, bg="#000000",                     # Black until a frame arrives
            width=VIEW_W, height=VIEW_H,            # Fixed pixel size
            fg=MUTED, text="Connecting…",           # Placeholder text shown before the first frame
            font=(font, 13), compound="center",     # 'center' lets text overlay the image
        )
        self.view.pack()    # Stacks below the top bar

        # ── Info card: rack ID and event log ──────────────────────────────────
        card = ctk.CTkFrame(body, fg_color=PANEL, corner_radius=12)     # Rounded card below the preview
        card.pack(fill="x", pady=(10, 0))                                # 10 px gap above, flush at the bottom

        ctk.CTkLabel(card, text="RACK ID", font=fs, text_color=MUTED,
                     anchor="w").pack(fill="x", padx=14, pady=(10, 0))  # Small section header

        self.id_lbl = ctk.CTkLabel(card, text="No tray", font=fbig, text_color=MUTED, anchor="w")  # Big rack ID text — grey when empty, green when a tray is in
        self.id_lbl.pack(fill="x", padx=14)    # Left-aligned inside the card

        self.status = ctk.CTkLabel(
            card, text="", font=fs, text_color=MUTED,
            anchor="w", justify="left", wraplength=VIEW_W - 30,    # Wrap before the edge so long messages don't overflow
        )
        self.status.pack(fill="x", padx=14, pady=(0, 6))   # Small gap below the status line

        self.log = ctk.CTkTextbox(
            card, height=110,
            font=ctk.CTkFont("Consolas", 11),   # Monospace font so timestamps line up neatly
            fg_color=PANEL_2, text_color=TEXT,
        )
        self.log.pack(fill="x", padx=14, pady=(0, 12))     # 12 px padding at the bottom of the card
        self.log.configure(state="disabled")                # Read-only until we explicitly enable it to append a line

        # ── Window close / keyboard shortcuts ────────────────────────────────
        self.win.protocol("WM_DELETE_WINDOW", self.close)       # X button runs our close() so the scanner thread gets stopped
        self.win.bind("<Escape>", lambda e: self.close())        # Escape key also closes

        self._refresh(prefer=serial)    # Scan for cameras immediately — tries to select the preferred serial if provided

        self.win.after(60, self._poll)  # Start the UI poll loop — first tick in 60 ms


    # ── Camera selection ──────────────────────────────────────────────────────

    def _refresh(self, prefer=None):
        """
        Scans for connected ESP32 boards and rebuilds the dropdown.

        If 'prefer' is a serial number, selects that board first.
        If the preferred board isn't connected yet, starts waiting for it.
        Falls back to the last board in the list if no preference is given.
        """
        self.cams = esp_camera.list_cameras()   # Get the current list of connected ESP32 boards

        labels = [_camera_label(d, s) for d, s in self.cams] or ["No camera found"]   # Build labels or show a placeholder
        self.cam_menu.configure(values=labels)  # Update the dropdown with the new list

        pick = None     # Index of the board we'll select — determined below

        if prefer:
            pick = next((i for i, (_, s) in enumerate(self.cams) if s == prefer), None)    # Search the list for the preferred serial number

            if pick is None:                                            # Preferred board isn't plugged in yet
                self.cam_var.set(f"…{prefer[-8:]} (not connected)")    # Show a placeholder in the dropdown
                self._start(prefer)                                     # Start a scanner that will wait for the board to appear
                return                                                  # Nothing more to do until it connects

        if pick is None and self.cams:              # No preference or preferred board not found — default to the last listed board
            pick = len(self.cams) - 1               # With two boards, the photo camera is usually first so the side camera is last

        if pick is None:                            # No boards at all
            self.cam_var.set(labels[0])             # Show "No camera found" in the dropdown
            self._start(None)                       # Start a scanner that will keep waiting
            return                                  # Nothing more to do

        self.cam_var.set(labels[pick])                              # Update the dropdown to show the selected board
        self._start(self.cams[pick][1], self.cams[pick][0])         # Start the scanner with this board's serial and port

    def _pick(self, label):
        """Called by the dropdown when the user manually selects a different camera."""
        for d, s in self.cams:                      # Search for the board that matches the selected label
            if _camera_label(d, s) == label:        # Found it
                self._start(s, d)                   # Start a fresh scanner for this board
                self.on_camera(s)                   # Tell the main window to remember this choice
                return                              # Stop searching

    def _start(self, serial, port=None):
        """
        Stops any existing scanner and starts a fresh one for the given board.

        Also updates EXCLUDE_SERIALS so the photo camera driver won't
        accidentally connect to the same board as the side scanner.
        """
        if self.scanner:
            self.scanner.stop()     # Cleanly stop the old scanner thread before starting a new one

        esp_camera.EXCLUDE_SERIALS.clear()      # Clear any stale exclusions from the previous scanner
        if serial:
            esp_camera.EXCLUDE_SERIALS.add(serial)  # Reserve this board for the side scanner

        self.scanner = SideScanner(serial=serial, port=None if serial else port).start()   # Start a new scanner; prefer serial-based lookup over fixed port

        self._set_tray(None, log=False)     # Reset the rack ID display — log=False means no event log entry for this UI reset


    # ── UI thread ─────────────────────────────────────────────────────────────

    def _note(self, text):
        """Appends a timestamped line to the event log at the bottom of the window."""
        self.log.configure(state="normal")                                  # Temporarily enable editing
        self.log.insert("end", f"{time.strftime('%H:%M:%S')}  {text}\n")   # Insert the new line at the end
        self.log.see("end")                                                 # Scroll down so the latest line is always visible
        self.log.configure(state="disabled")                                # Back to read-only

    def _set_tray(self, rack_id, log=True):
        """
        Updates the big rack ID label for a tray arriving or leaving.

        rack_id — a barcode string means a tray is in; None means it's out.
        log     — set False to suppress the event log entry (used for UI resets).
        Always calls on_tray() to keep the main window in sync.
        """
        if rack_id:
            self.id_lbl.configure(text=rack_id, text_color=GOOD)   # Show the rack ID in green
            if log:
                self._note(f"Tray in:  {rack_id}")                 # Add an entry to the event log
        else:
            self.id_lbl.configure(text="No tray", text_color=MUTED)    # Reset to grey "No tray" text

        self.on_tray(rack_id)   # Notify the main window so it can update its own state

    def _poll(self):
        """
        Called every 40 ms on the Tk main thread.

        Drains the scanner's event queue (tray in/out, status, errors)
        then renders the latest camera frame if one is available.
        Reschedules itself to keep running until the window closes.
        """
        if not self._alive:     # Window has been closed — stop scheduling more polls
            return

        sc = self.scanner       # Local reference in case self.scanner gets replaced mid-poll

        try:
            while sc:                                   # Keep draining until the queue is empty
                ev = sc.events.get_nowait()             # Get the next event without blocking

                if ev[0] == "status":
                    self.status.configure(text=ev[1], text_color=MUTED)    # Connection or waiting message — grey text

                elif ev[0] == "error":
                    self.status.configure(text=ev[1], text_color=WARN)     # Something broke — orange text

                elif ev[0] == "in":
                    self._set_tray(ev[1])               # Tray confirmed — update the rack ID display and log it

                elif ev[0] == "out":
                    self._note(f"Tray out: {ev[1]}")    # Log the outgoing rack ID
                    self._set_tray(None)                # Clear the rack ID display

        except queue.Empty:
            pass    # Nothing waiting in the queue right now — completely normal, just continue

        latest = None                   # Will hold the frame to display this tick
        if sc:
            with sc.lock:                                   # Acquire the lock before reading self.latest
                latest, sc.latest = sc.latest, None         # Grab the latest frame and clear it so we don't redraw it next tick

        if latest is not None:          # Only try to render if a new frame actually arrived
            self._show(*latest)         # Unpack (img, quad, text, fps) and draw it

        self.win.after(40, self._poll)  # Schedule the next poll in 40 ms

    def _show(self, img, quad, text, fps):
        """
        Renders the latest camera frame to the preview label.

        Scales the frame to fit the preview canvas, draws a green outline
        around the barcode if one was found, and overlays the decoded text
        and frame rate in the top-left corner.
        """
        h, w = img.shape[:2]        # Height and width of the original frame in pixels

        s = min(VIEW_W / w, VIEW_H / h)                                             # Scale factor that fits the frame inside the canvas while keeping the aspect ratio
        view = cv.resize(img, (int(w * s), int(h * s)), interpolation=cv.INTER_AREA)   # Resize using INTER_AREA (best for making images smaller)

        if quad is not None:                                                        # Did we find a barcode this frame?
            cv.polylines(view, [(quad * s).astype(np.int32)], True, (90, 200, 120), 2)  # Draw a green quadrilateral around the barcode corners; scale coords to match the resized image

        label = f"{text}  ·  {fps:.0f} fps" if text else f"no barcode  ·  {fps:.0f} fps"  # Build the overlay text — shows the barcode or "no barcode" plus FPS
        cv.putText(
            view, label, (8, 22),                           # Position: 8 px from left, 22 px from top
            cv.FONT_HERSHEY_SIMPLEX, 0.6,                   # Font style and scale
            (90, 200, 120) if text else (160, 160, 160),    # Green if we found a barcode, grey if not
            1, cv.LINE_AA,                                  # 1 px thick, anti-aliased for smooth edges
        )

        from PIL import Image, ImageTk  # Local import to avoid a circular import at module level
        self._tk_view = ImageTk.PhotoImage(Image.fromarray(cv.cvtColor(view, cv.COLOR_BGR2RGB)))    # Convert BGR → RGB → PIL → Tkinter image
        self.view.configure(image=self._tk_view, text="")  # Push the new image to the label and clear the placeholder text


    # ── Window lifecycle ──────────────────────────────────────────────────────

    def alive(self):
        """Returns True while the window is still open."""
        return self._alive      # _alive is flipped to False in close()

    def lift(self):
        """Brings the window to the front and gives it keyboard focus."""
        self.win.lift()         # Raise the window above other windows
        self.win.focus_force()  # Force keyboard focus even if another app has it

    def close(self):
        """Stops the scanner thread and destroys the window."""
        self._alive = False         # Stop the poll loop from scheduling more ticks
        if self.scanner:
            self.scanner.stop()     # Signal the background thread to exit
        self.win.destroy()          # Remove the window from the screen


# ── Command-line test entry point ─────────────────────────────────────────────

def main():
    """
    Quick command-line test — no GUI, just prints tray events as they happen.

    Plug in the side camera, run:
        python side_scanner.py
    Then slide a tray in and out. Press Ctrl+C to stop.
    """
    cams = esp_camera.list_cameras()    # Find connected ESP32 boards
    print("Cameras:", ", ".join(_camera_label(d, s) for d, s in cams) or "none")   # Print them or "none" if nothing is plugged in

    sc = SideScanner(port=cams[-1][0] if cams else None).start()    # Use the last camera in the list (same default as the UI)

    try:
        while True:
            ev = sc.events.get()                                # Block here until an event arrives
            print(time.strftime("%H:%M:%S"), *ev, flush=True)  # Print the timestamp and event (e.g. "14:32:05 in RACK001")
    except KeyboardInterrupt:
        sc.stop()   # Ctrl+C — cleanly stop the scanner thread before exiting


if __name__ == "__main__":
    main()  # Only run when the script is executed directly, not when imported as a module
