"""
Live preview window for the ESP32 + OV5640 USB camera.

Opens a window that streams frames continuously so you can aim and focus the
lens before taking a photo. A sharpness score updates in real time — the higher
the number the sharper the image. Turn the lens slowly and stop when the number
peaks. A zoomed 1:1 crop of the centre lets you check fine detail without
squinting at the small preview. When you're happy, hit Space or the button to
grab a full-resolution photo over the same USB connection.

The camera thread reconnects automatically if the USB link drops — a momentary
cable jostle or firmware reset will not close the window.
"""

import queue        # Thread-safe message queue — the camera thread drops results here, the UI thread picks them up
import threading    # Lets the camera loop run in the background so the window doesn't freeze while waiting for frames
import time         # Used for measuring elapsed time when calculating FPS and timing the reconnect countdown

import tkinter as tk            # Basic Tkinter label widget — we swap a new image into it every frame
import customtkinter as ctk     # Styled widgets (buttons, fonts, progress bar) layered on top of Tkinter

import cv2 as cv        # Resizing frames to fit the canvas, drawing the focus boxes, converting BGR→RGB
import numpy as np      # Pixel arrays and finding the index of the minimum value in the scores list
from PIL import Image, ImageTk  # PIL bridges the gap between OpenCV numpy arrays and Tkinter's PhotoImage format

import esp_camera   # Our own module that handles all USB serial communication with the ESP32 board


# ── Dark theme colour palette ─────────────────────────────────────────────────
# Every colour in the UI comes from these constants.
# Changing the theme means changing these values and nothing else.

BG           = "#16181d"    # Main window background — very dark near-black grey
PANEL        = "#1f2229"    # Slightly lighter surface for card and sidebar backgrounds
PANEL_2      = "#272b34"    # Yet another step lighter — used for inset areas inside panels
BORDER       = "#343a46"    # Subtle border and button hover colour
TEXT         = "#e9ecf1"    # Main readable text — off-white, easier on the eyes than pure white
MUTED        = "#8b93a3"    # Dimmed grey for secondary labels that shouldn't grab attention
ACCENT       = "#4f8cff"    # Bright blue — the primary action colour (photo button, progress bar)
ACCENT_HOVER = "#3d74dc"    # Slightly darker blue that appears when the mouse hovers over the button
GOOD         = "#2fa25a"    # Green — signals that the image is sharp and ready
WARN         = "#e8a33d"    # Orange — signals an error or warning the user should notice


# ── Preview canvas and zoom panel dimensions ──────────────────────────────────

VIEW_W, VIEW_H = 1024, 768  # Width and height of the main camera preview canvas in pixels (4:3 aspect ratio)
ZOOM_SRC = 384              # Pixel size of the square we crop from the centre of the full-res frame
ZOOM_OUT = 384              # Size we display that crop at — 1:1 mapping, so no scaling blur is introduced

# How long to wait before attempting to reconnect after a camera error.
# 4 seconds is long enough to avoid hammering the USB bus but short enough to feel responsive.
RECONNECT_DELAY = 4


# ── Focus measurement box definitions ────────────────────────────────────────
# Five boxes where we measure sharpness: the centre and all four corners.
# Format per entry: (centre_x_fraction, centre_y_fraction, size_fraction_of_width)
# Corners are pushed close to the edges so we catch lens blur that only appears
# at the periphery — the kind you'd completely miss if you only measured the centre.
# The overall focus score is the LOWEST of these five, so the whole frame must be
# sharp before the number peaks, not just the sweet spot in the middle.

FOCUS_BOXES = [
    (0.5,  0.5,  0.20),    # Centre of the frame — always the reference point
    (0.12, 0.13, 0.14),    # Top-left corner — near the edge of the lens coverage
    (0.88, 0.13, 0.14),    # Top-right corner
    (0.12, 0.87, 0.14),    # Bottom-left corner
    (0.88, 0.87, 0.14),    # Bottom-right corner
]


def _box(w, h, fx, fy, fs):
    """
    Converts a focus box definition from fractions to pixel coordinates.

    Takes the display canvas size (w × h in pixels) and a box defined as
    fractions (centre_x, centre_y, size), and returns the top-left and
    bottom-right pixel corners as (x0, y0, x1, y1).

    Box size is always based on frame width so it stays square — a 0.14
    fraction on a 1024-wide canvas gives a 143 × 143 px box.
    """
    s  = int(fs * w)            # Convert the size fraction to a pixel length (always based on width)
    x0 = int(fx * w - s / 2)   # Left edge of the box: move left by half the box width from the centre
    y0 = int(fy * h - s / 2)   # Top edge of the box: move up by half the box height from the centre
    return x0, y0, x0 + s, y0 + s  # Return (left, top, right, bottom) as a pixel rectangle


def sharpness(gray):
    """
    Scores how sharp a greyscale frame is, returning one number per focus box.

    Uses variance of the Laplacian — a standard autofocus metric. The
    Laplacian is an edge detector, so a sharp image has large values and
    a blurry one has values near zero. High variance means the edges are
    crisp and well-defined.

    A small Gaussian blur is applied before measuring to suppress pixel-level
    sensor noise — without it, a dark noisy frame would score 'sharp' because
    noise looks just like tiny edges to the Laplacian.

    Returns (overall_score, [per_box_scores]).
    The overall score is the minimum across all boxes — the entire frame
    must be sharp, not just one area.
    """
    h, w   = gray.shape     # Unpack the frame height and width from the array shape
    scores = []             # Will hold one sharpness number per focus box

    for fx, fy, fs in FOCUS_BOXES:                     # Loop over each of the five focus box definitions
        x0, y0, x1, y1 = _box(w, h, fx, fy, fs)       # Get the pixel coordinates of this box

        roi = gray[max(0, y0):y1, max(0, x0):x1]       # Slice the pixels inside the box; clamp y0/x0 to 0 so we don't go negative near corners
        roi = cv.GaussianBlur(roi, (3, 3), 0)           # Blur gently to remove single-pixel noise before scoring

        score = float(cv.Laplacian(roi, cv.CV_64F).var()) if roi.size else 0.0  # Variance of edges = sharpness; 0 if the crop was empty
        scores.append(score)                            # Add this box's score to the list

    return min(scores), scores  # The overall score is the worst (lowest) box — a sharp centre can't save a blurry corner


# ── Preview window class ──────────────────────────────────────────────────────

class PreviewWindow(ctk.CTkToplevel):
    """
    The floating live-preview window shown when you click "Open camera".

    A background thread grabs and measures frames continuously. The UI thread
    polls every 40 ms and renders whatever is newest. They share only one
    variable (self.latest) which is guarded by a lock so neither thread
    sees a half-written value.

    The background thread auto-reconnects after a camera error, counting down
    visibly before each retry so the user knows what's happening.

    Callbacks:
      on_photo(path)  — called on the Tk thread once a full photo is saved to disk
      on_status(text) — sends a one-line status string up to the main window
    """

    def __init__(self, master, on_photo, on_status, font="Segoe UI"):
        super().__init__(master)                    # Initialise as a child toplevel of the main window
        self.title("Camera · live preview")         # Window title bar text
        self.configure(fg_color=BG)                 # Dark background — matches the rest of the app
        self.resizable(False, False)                # Prevent the user from resizing — layout would break

        self.on_photo  = on_photo                   # Store the callback so we can call it when a photo is saved
        self.on_status = on_status                  # Store the callback so we can send status text to the main window

        # ── Thread coordination objects ───────────────────────────────────────
        self.stop_flag  = threading.Event()         # Raise this flag to tell the background thread to exit cleanly
        self.photo_flag = threading.Event()         # Raise this flag to ask the background thread to take a photo
        self.msgs       = queue.Queue()             # Background thread puts messages here; UI thread drains it
        self.latest     = None                      # Holds the most recent (frame, score, fps, boxes) tuple
        self.lock       = threading.Lock()          # Prevents the UI thread from reading while the camera thread is writing

        # ── Sharpness state ───────────────────────────────────────────────────
        self.best   = 0.0   # The highest sharpness score seen since the window opened (or last reset)
        self.smooth = None  # Exponentially smoothed score — prevents the displayed number from jumping every frame

        self._tk_view = self._tk_zoom = None        # Tkinter image holders — if we let these go, the images vanish from the UI

        # ── Font definitions ──────────────────────────────────────────────────
        f    = ctk.CTkFont(font, 12)           # Normal body text size
        fh   = ctk.CTkFont(font, 13, "bold")   # Slightly larger bold — used on the main photo button
        fbig = ctk.CTkFont(font, 30, "bold")   # Large bold — the sharpness score number
        fs   = ctk.CTkFont(font, 11)           # Small text for section headers and hint lines

        # ── Outer container ───────────────────────────────────────────────────
        body = ctk.CTkFrame(self, fg_color="transparent")   # Transparent wrapper so the BG colour shows through
        body.pack(padx=16, pady=16)                          # 16 px margin around the whole window content

        # ── Main camera view — left column ────────────────────────────────────
        self.view = tk.Label(
            body,
            bg="#000000",                   # Black background while the camera is connecting
            width=VIEW_W, height=VIEW_H,    # Fixed pixel size matching our VIEW constants
            fg=MUTED,                       # Text colour for the "Connecting…" placeholder message
            text="Connecting to camera…",   # Shown before the first frame arrives
            font=(font, 13),
            compound="center",              # 'center' lets text overlay the image at the same time
        )
        self.view.grid(row=0, column=0, rowspan=2, sticky="n")  # Spans two rows so the side panel aligns to the top

        # ── Side panel — right column ─────────────────────────────────────────
        side = ctk.CTkFrame(body, fg_color=PANEL, corner_radius=12)    # Rounded card for the right column
        side.grid(row=0, column=1, sticky="n", padx=(14, 0))           # 14 px gap between the view and the panel

        # Section header for the zoom crop
        ctk.CTkLabel(side, text="CENTRE ZOOM (1:1, FULL RES)", font=fs, text_color=MUTED, anchor="w").pack(fill="x", padx=14, pady=(12, 4))

        # The zoom image label — shows a 1:1 crop of the frame centre at full sensor resolution
        self.zoom = tk.Label(side, bg="#000000", width=ZOOM_OUT, height=ZOOM_OUT)
        self.zoom.pack(padx=14)  # Horizontal padding to match the other elements in the panel

        # Section header for the sharpness score
        ctk.CTkLabel(side, text="SHARPNESS", font=fs, text_color=MUTED, anchor="w").pack(fill="x", padx=14, pady=(14, 0))

        # The big sharpness number — turns green when the score is close to its best seen value
        self.score_lbl = ctk.CTkLabel(side, text="–", font=fbig, text_color=TEXT, anchor="w")
        self.score_lbl.pack(fill="x", padx=14)  # Left-aligned inside the panel

        # Progress bar — represents the current score as a fraction of the best ever seen
        self.bar = ctk.CTkProgressBar(side, height=10, progress_color=ACCENT, fg_color=PANEL_2)
        self.bar.pack(fill="x", padx=14, pady=(2, 2))   # Thin bar with small vertical padding
        self.bar.set(0)                                  # Start at zero until we have a reading

        # Hint text below the bar — updated live; says "In focus" when the score peaks
        self.best_lbl = ctk.CTkLabel(
            side,
            text="Turn the lens slowly; the score (the blurriest box) peaks when the codes are sharp.",
            font=fs, text_color=MUTED, anchor="w", justify="left", wraplength=ZOOM_OUT,
        )
        self.best_lbl.pack(fill="x", padx=14)  # Wraps at ZOOM_OUT width so it doesn't overflow the panel

        # Reset best button — clears self.best so the bar recalibrates from zero
        ctk.CTkButton(
            side, text="Reset best", height=26, font=fs, width=90,
            fg_color=PANEL_2, hover_color=BORDER,
            command=self.reset_best,
        ).pack(anchor="w", padx=14, pady=(4, 0))  # Left-aligned with a small gap above

        # Main action button — also triggered by the Space bar
        self.photo_btn = ctk.CTkButton(
            side, text="📷  Take photo  ·  Space", height=40,
            font=fh, fg_color=ACCENT, hover_color=ACCENT_HOVER,
            command=self.take_photo,
        )
        self.photo_btn.pack(fill="x", padx=14, pady=(18, 6))  # Extra gap above to separate it visually

        # Close button — also triggered by Escape
        ctk.CTkButton(
            side, text="Close  ·  Esc", height=32, font=f,
            fg_color=PANEL_2, hover_color=BORDER,
            command=self.close,
        ).pack(fill="x", padx=14)  # Same width as the photo button, right below it

        # Status label at the very bottom — shows "Connected on /dev/ttyACM0", errors, etc.
        self.status = ctk.CTkLabel(
            side, text="", font=fs, text_color=MUTED,
            anchor="w", justify="left", wraplength=ZOOM_OUT,
        )
        self.status.pack(fill="x", padx=14, pady=(8, 12))  # Small padding at the bottom of the panel

        # ── Keyboard shortcuts ────────────────────────────────────────────────
        self.bind("<space>",  lambda e: self.take_photo())  # Spacebar triggers the photo button
        self.bind("<Escape>", lambda e: self.close())        # Escape closes the window

        self.protocol("WM_DELETE_WINDOW", self.close)       # Clicking the × also runs our close() so we clean up properly

        self.after(150, self.lift)          # Wait 150 ms then bring the window to the front (some window managers need this)
        self.after(200, self.focus_force)   # 200 ms gives the window time to fully appear before stealing keyboard focus

        # ── Background thread ─────────────────────────────────────────────────
        # daemon=True means the thread will be killed automatically when the program exits,
        # so we don't need to join it explicitly on shutdown.
        self.worker = threading.Thread(target=self._work, daemon=True)
        self.worker.start()         # Launch the thread — it will immediately try to connect to the camera

        self.after(40, self._poll)  # Kick off the UI polling loop — first tick in 40 ms


    # ── Public API ────────────────────────────────────────────────────────────

    def take_photo(self):
        """
        Signals the background thread to take a full-resolution photo.

        We set a flag rather than calling the camera directly because only
        the background thread owns the camera connection. The button is
        disabled right away so a second click doesn't stack another request.
        """
        if not self.stop_flag.is_set() and not self.photo_flag.is_set():    # Only act if the window is open and no photo is already in progress
            self.photo_flag.set()                               # Tell the camera thread to take a photo on its next loop
            self.photo_btn.configure(state="disabled")          # Grey out the button so the user can't click again mid-transfer
            self._set_status("Taking full-size photo…")         # Give the user immediate feedback that something is happening

    def reset_best(self):
        """Clears the best-ever sharpness score so the progress bar starts over from zero."""
        self.best = 0.0     # Setting to zero means the very next frame becomes the new "best"

    def close(self):
        """Stops the camera thread and removes the window from the screen."""
        self.stop_flag.set()    # Signals the background thread to stop looping and exit cleanly
        self.destroy()          # Removes the Tkinter window immediately

    def alive(self):
        """
        Returns True if the window is still open and usable.

        Checks both the stop flag AND whether the tkinter window still
        exists — a destroyed window is never alive even if stop_flag
        was not explicitly set.
        """
        if self.stop_flag.is_set():
            return False    # close() was called — definitely not alive
        try:
            return bool(self.winfo_exists())   # Ask tkinter if the window still physically exists
        except Exception:
            return False    # Any tkinter error means the window is gone


    # ── Background camera thread ──────────────────────────────────────────────

    def _work(self):
        """
        Runs entirely on the background thread — never touches widgets directly.

        Connects to the ESP32, streams preview frames at the configured
        size/quality, measures sharpness each frame, and stores results in
        self.latest. When the photo flag is set by the UI thread, it pauses
        streaming, grabs a full-res shot, then goes straight back to streaming.

        If the camera disconnects for any reason (USB hiccup, firmware reset,
        cable nudge) this loop waits RECONNECT_DELAY seconds then tries again
        automatically — the window stays open the whole time.
        """
        while not self.stop_flag.is_set():  # Keep looping until the user closes the window
            try:
                with esp_camera.EspCamera(log=lambda t: self.msgs.put(("status", t))) as cam:  # Open the camera; driver log messages go into the queue as status events
                    # Tell the UI that we successfully connected so it can re-enable the photo button
                    self.msgs.put(("reconnected", f"Connected on {cam.port}"))

                    frames = 0              # Count of frames since the last FPS measurement
                    t0     = time.monotonic()   # Timestamp of the last FPS reset
                    fps    = 0.0            # Most recently calculated frames per second

                    while not self.stop_flag.is_set():  # Inner loop: stream frames until error or close

                        if self.photo_flag.is_set():            # Has the UI thread asked for a full photo?
                            self._full_photo(cam)               # Take it — this blocks until the transfer finishes
                            self.photo_flag.clear()             # Mark the request as handled
                            frames, t0 = 0, time.monotonic()   # Reset the FPS counter — the photo gap would skew it
                            continue                            # Jump back to the top without streaming a preview frame

                        data, _, _ = cam.capture(               # Grab a preview frame from the camera
                            size    = esp_camera.PREVIEW_SIZE,  # Full resolution (None = max, 5 MP on OV5640)
                            quality = esp_camera.PREVIEW_QUALITY,  # JPEG quality 10 — fast enough for live preview
                            fast    = True,                     # Take the most recent buffered frame, don't wait for a fresh one
                            timeout = 10,                       # Give up after 10 seconds if no frame arrives
                        )

                        img = cv.imdecode(np.frombuffer(data, np.uint8), cv.IMREAD_COLOR)   # Decode the JPEG bytes into a BGR numpy pixel array
                        if img is None:     # imdecode returns None if the data was corrupt or empty
                            continue        # Skip this frame and try again immediately

                        score, boxes = sharpness(cv.cvtColor(img, cv.COLOR_BGR2GRAY))  # Measure sharpness in all five boxes on a greyscale copy

                        frames += 1                             # Count this frame towards the FPS measurement
                        dt = time.monotonic() - t0              # How much time has passed since the last FPS reset?
                        if dt >= 1.0:                           # Update FPS once per second to avoid flickering
                            fps    = frames / dt
                            frames = 0
                            t0     = time.monotonic()

                        with self.lock:                                     # Acquire the lock so the UI thread doesn't read mid-write
                            self.latest = (img, score, fps, boxes)          # Overwrite the latest frame — UI thread picks it up on its next poll

            except Exception as e:
                # Camera crashed, dropped, or disconnected.
                # We only care if the window is still open (stop_flag not set means the user didn't close it).
                if self.stop_flag.is_set():
                    break   # Normal shutdown — exit without posting anything

                # Clear any in-flight photo request so the button doesn't stay grey forever
                self.photo_flag.clear()

                # Tell the UI about the error so it can show something in the view area
                self.msgs.put(("error", str(e)))

                # Count down before trying to reconnect, checking stop_flag every second.
                # This gives the user visible feedback and avoids hammering the USB bus.
                for remaining in range(RECONNECT_DELAY, 0, -1):
                    if self.stop_flag.is_set():
                        return   # User closed the window during the countdown — exit immediately
                    self.msgs.put(("reconnecting", f"Reconnecting in {remaining}s…"))
                    time.sleep(1)

    def _full_photo(self, cam):
        """
        Takes a full-resolution photo and saves it. Called from the background thread.

        Uses cam.photo() which tries RAW (uncompressed greyscale PNG) first
        and falls back to JPEG if the firmware doesn't support RAW.

        TransferStalled is re-raised so it bubbles up to _work's reconnect loop —
        a stalled transfer means the serial port is in a bad state and the
        whole connection needs to be restarted, not just the photo retried.
        """
        try:
            t = time.monotonic()                                # Record when we started so we can report how long it took
            data, ext, w, h = cam.photo()                       # Take the best photo the firmware can produce
            path = esp_camera.save_photo(data, ext=ext)         # Write the bytes to a time-stamped file in captures/
            self.msgs.put(("photo", path,                       # Tell the UI thread the photo is saved and ready to decode
                           f"Saved {w}×{h} photo ({len(data) // 1024} KB, "
                           f"{time.monotonic() - t:.1f} s): scanning it now"))
        except esp_camera.TransferStalled:
            raise   # Let transfer stalls propagate to _work so it triggers a full reconnect
        except esp_camera.CameraError as e:
            self.msgs.put(("photo_error", str(e)))              # Other camera errors: show to user and keep streaming


    # ── UI thread ─────────────────────────────────────────────────────────────

    def _set_status(self, text, color=MUTED):
        """Updates the status label text and colour at the bottom of the side panel."""
        self.status.configure(text=text, text_color=color)     # Apply both text and colour in a single configure call

    def _poll(self):
        """
        Called every 40 ms on the Tkinter main thread.

        Drains the message queue then renders the latest camera frame.
        Schedules itself to run again at the end so it loops indefinitely
        until the window is closed.

        Wrapped in a TclError guard so it fails silently if the window was
        destroyed between the last after() call and this execution.
        """
        if self.stop_flag.is_set():     # If the window is closing, stop scheduling new polls
            return

        try:
            # ── Drain the message queue ───────────────────────────────────────
            try:
                while True:                             # Keep pulling messages until the queue is empty
                    m = self.msgs.get_nowait()          # Get the next message without blocking

                    if m[0] == "status":
                        self._set_status(m[1])          # Regular info line from the driver — show it in the status label

                    elif m[0] == "error":
                        # Camera crashed or disconnected. Clear the preview and show a holding message.
                        # The _work thread is about to countdown and reconnect automatically.
                        self.view.configure(image="", text="Camera disconnected\nReconnecting…")
                        self._tk_view = None            # Release the old image reference so it can be garbage collected
                        self._set_status(m[1], WARN)    # Show the actual error text in orange in the status area
                        self.photo_btn.configure(state="disabled")  # Disable while reconnecting — will be re-enabled on reconnect
                        self.on_status(f"Camera: {m[1]}")           # Bubble the error up to the main window's status bar

                    elif m[0] == "reconnecting":
                        # _work is counting down before its next connection attempt
                        self._set_status(m[1], WARN)    # Show "Reconnecting in Xs…" in the status area

                    elif m[0] == "reconnected":
                        # Connection is live again — clear the error overlay and re-enable the photo button
                        self.view.configure(text="")    # Remove the "Camera disconnected" text; next frame will fill the view
                        self.photo_btn.configure(state="normal")    # Re-enable the button
                        self._set_status(m[1])          # Show "Connected on /dev/ttyACM0"
                        self.on_status("")              # Clear the error in the main window's status bar

                    elif m[0] == "photo":
                        self.photo_btn.configure(state="normal")    # Photo finished — re-enable the button
                        self._set_status(m[2], GOOD)                # Show the "Saved X×Y, N KB" message in green
                        self.on_photo(m[1])                         # Tell the main window the file path so it can decode it

                    elif m[0] == "photo_error":
                        self.photo_btn.configure(state="normal")            # Photo failed — re-enable the button so the user can retry
                        self._set_status(f"Photo failed: {m[1]}", WARN)    # Show the failure reason in orange

            except queue.Empty:
                pass    # No more messages right now — that's completely normal, just move on

            # ── Render the latest frame ───────────────────────────────────────
            with self.lock:                                 # Acquire the lock before touching self.latest
                latest, self.latest = self.latest, None    # Grab the frame and clear it so we don't redraw the same one next poll

            if latest is not None:          # Only try to draw if a new frame actually arrived
                self._show(*latest)         # Unpack and draw the frame, score, fps, and box scores

            self.after(40, self._poll)      # Schedule the next poll in 40 ms (~25 redraws per second)

        except tk.TclError:
            # The window was destroyed (or is in the process of being destroyed)
            # between when this poll was scheduled and now. Stop polling silently.
            pass

    def _show(self, img, score, fps, boxes):
        """
        Renders one camera frame to the preview window.

        Does three things in order:
          1. Resizes the frame and draws the five focus boxes with scores
          2. Cuts out the centre square for the 1:1 zoom panel
          3. Updates the sharpness score number, progress bar, and hint text
        """
        h, w = img.shape[:2]                            # Get the frame's height and width in pixels
        if w == 0 or h == 0:
            return  # Guard against malformed frames that decoded to a zero-size image

        rgb = cv.cvtColor(img, cv.COLOR_BGR2RGB)        # OpenCV stores pixels as BGR; PIL and Tkinter expect RGB — convert once here

        # ── 1. Scale the frame and draw focus boxes ───────────────────────────
        view = cv.resize(rgb, (VIEW_W, VIEW_H), interpolation=cv.INTER_AREA)   # Scale down to the canvas size using INTER_AREA (best for shrinking)

        worst = int(np.argmin(boxes))   # Index of the box with the lowest (worst) sharpness score — that's the one to highlight

        for i, (fx, fy, fs) in enumerate(FOCUS_BOXES):             # Loop through all five focus box definitions
            x0, y0, x1, y1 = _box(VIEW_W, VIEW_H, fx, fy, fs)     # Convert this box's fractions to pixel coordinates on the scaled view

            col       = (232, 163, 61) if i == worst else (79, 140, 255)    # Orange for the blurriest box, blue for all others
            thickness = 2 if i == worst else 1                              # Thicker border on the worst box so it jumps out

            cv.rectangle(view, (x0, y0), (x1, y1), col, thickness)         # Draw the rectangle outline on the preview image

            cv.putText(view, f"{boxes[i]:.0f}", (x0 + 4, y0 + 16),         # Print the score number 4 px from the left and 16 px from the top of the box
                       cv.FONT_HERSHEY_SIMPLEX, 0.45, col, 1, cv.LINE_AA)  # Small anti-aliased text in the same colour as the box border

        # Draw a white box on the preview showing what the zoom panel covers
        zs = max(1, ZOOM_SRC * VIEW_W // w // 2)       # Half-size of the zoom source area scaled to preview pixels; min 1 to avoid zero
        zx = VIEW_W // 2                                # Horizontal centre of the preview canvas
        zy = VIEW_H // 2                                # Vertical centre of the preview canvas
        cv.rectangle(view, (zx - zs, zy - zs), (zx + zs, zy + zs), (255, 255, 255), 1)   # White outline of the zoom crop area

        self._tk_view = ImageTk.PhotoImage(Image.fromarray(view))   # Convert the annotated OpenCV array to a Tkinter-compatible image
        self.view.configure(image=self._tk_view, text="")           # Push the new image to the label and clear the placeholder text

        # ── 2. Centre zoom crop ───────────────────────────────────────────────
        # Clamp the crop region to stay within the image bounds — guards against
        # frames smaller than 2*ZOOM_SRC (should not happen with 5 MP, but safety first).
        cx   = w // 2                       # Horizontal centre pixel of the original full-res frame
        cy   = h // 2                       # Vertical centre pixel
        r    = ZOOM_SRC // 2               # Half the crop size
        x0c  = max(0, cx - r)              # Left edge of the crop, clamped so we don't go negative
        x1c  = min(w, cx + r)              # Right edge, clamped to the frame width
        y0c  = max(0, cy - r)              # Top edge, clamped
        y1c  = min(h, cy + r)              # Bottom edge, clamped
        crop = rgb[y0c:y1c, x0c:x1c]      # Slice the centre square from the full-res RGB frame

        if crop.shape[:2] != (ZOOM_OUT, ZOOM_OUT):                                         # If the crop isn't exactly the right size (clamped, or tiny frame)
            crop = cv.resize(crop, (ZOOM_OUT, ZOOM_OUT), interpolation=cv.INTER_NEAREST)   # Resize it — NEAREST keeps pixel edges sharp rather than blending

        self._tk_zoom = ImageTk.PhotoImage(Image.fromarray(crop))   # Convert the crop to a Tkinter image
        self.zoom.configure(image=self._tk_zoom)                    # Update the zoom panel

        # ── 3. Update the sharpness score display ─────────────────────────────
        if self.smooth is None:
            self.smooth = score                             # First frame ever — start the smoothed value from scratch
        else:
            self.smooth = 0.6 * self.smooth + 0.4 * score  # Exponential moving average: 60% old, 40% new reading — smooths out frame-to-frame noise

        s         = self.smooth                     # Short alias for the smoothed score
        self.best = max(self.best, s)               # Update the all-time best if this frame beat it

        frac = s / self.best if self.best > 0 else 0    # What fraction of the best score are we at? (1.0 = exactly at the best)

        near = frac >= 0.9 and self.best > 20           # "Near focus" = within 10% of best, and best is high enough to not be noise

        self.score_lbl.configure(text=f"{s:.0f}", text_color=GOOD if near else TEXT)   # Show the number in green when in focus, white otherwise

        self.bar.set(min(1.0, frac))                                            # Fill the bar proportionally; cap at 1.0 so it doesn't overflow
        self.bar.configure(progress_color=GOOD if near else ACCENT)             # Green bar when in focus, blue otherwise

        self.best_lbl.configure(
            text=(
                f"Best so far {self.best:.0f}  ·  {fps:.1f} fps\n"             # Always show the best and current FPS
                + ("In focus: close to the best seen" if near else              # Encouraging message when sharp
                   "Turn the lens slowly; the score is the blurriest of the 5 boxes "  # Instruction while still focusing
                   "(orange), so it peaks when the whole rack is sharp.")
            )
        )
