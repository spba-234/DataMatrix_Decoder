"""
DM Scanner - desktop app for decoding SBS racks of Data Matrix tubes.

Run:  python TkinterUI.py
Drop one or more rack photos (or a folder) on the window, or press Ctrl+O.
Every photo is scanned in the background, so the window never freezes.
Click a well on the rack map to type or hand-scan a code that could not be read.
"""
import datetime   # used to stamp exported CSV filenames with the current date and time
import json       # settings are saved to disk as a JSON file so they survive restarts
import os         # file paths, directory listings, and the home-folder path
import queue      # thread-safe message pipe from the background worker to the UI
import threading  # runs the decode engine on a background thread to keep the window responsive

import customtkinter as ctk         # modern-looking tk widgets with rounded corners and dark-mode support
from tkinter import filedialog, messagebox  # standard dialogs: open-file, save-as, yes/no box
from PIL import Image               # Pillow — converts OpenCV BGR images into something tkinter can display
import cv2 as cv                    # OpenCV — used here only to convert annotated images to RGB for display

import DataMatrix_Decode as dm      # the decoding engine — decode_rack(), annotate(), set_manual(), etc.
from CSV import rows_for, save_csv, to_text  # CSV export helpers

try:
    from tkinterdnd2 import DND_FILES, TkinterDnD  # drag-and-drop support (optional)
    HAS_DND = True   # library is present — register the window as a drop target
except ImportError:          # app still works, just without drag and drop
    HAS_DND = False  # library is missing — browse button still works fine

# File extensions we'll accept when the user opens or drops photos
IMAGE_EXT = (".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff", ".webp")

# ---------------------------------------------------------------- theme
# Every colour used in the UI lives here so changing the look is a one-place edit
BG      = "#16181d"   # main window background — almost black
PANEL   = "#1f2229"   # sidebar and dialog background — slightly lighter
PANEL_2 = "#272b34"   # inputs and secondary cards — a step lighter again
BORDER  = "#343a46"   # subtle borders and hover highlights
TEXT    = "#e9ecf1"   # primary text — near white, easy on dark backgrounds
MUTED   = "#8b93a3"   # secondary text — greyed out but still readable
ACCENT  = "#4f8cff"   # blue highlight: selected buttons, borders, progress bar
ACCENT_HOVER = "#3d74dc"  # slightly darker blue for button hover states

# Maps each decode status to (tile background colour, tile text colour)
STATUS_COLOR = {
    dm.OK:        ("#2f9e5b", "#ffffff"),   # green  — cleanly decoded
    dm.MANUAL:    ("#3d7be0", "#ffffff"),   # blue   — user typed the code in
    dm.NOREAD:    ("#d64545", "#ffffff"),   # red    — code is there but couldn't be read
    dm.DUPLICATE: ("#e8862a", "#ffffff"),   # orange — same code appeared twice
    dm.CHECK:     ("#d9b52b", "#1b1b1b"),   # yellow — code looks different from the rest
    dm.EMPTY:     ("#2a2e37", "#5f6776"),   # dark   — no tube in this well
}
# Human-readable labels shown in the legend and in the well close-up dialog
STATUS_NAME = {
    dm.OK: "Read", dm.MANUAL: "Manual", dm.NOREAD: "No read",
    dm.DUPLICATE: "Duplicate", dm.CHECK: "Check", dm.EMPTY: "Empty",
}
# Maps the internal layout key (e.g. "96") to the display name shown in the dropdown
LAYOUT_NAMES = {
    "96":  "96 wells (8 × 12)",
    "48":  "48 wells (6 × 8)",
    "24":  "24 wells (4 × 6)",
    "12":  "12 wells (3 × 4)",
    "6":   "6 wells (2 × 3)",
    "384": "384 wells (16 × 24)",
}
FONT = "Segoe UI"   # proportional font used for all labels and buttons
MONO = "Consolas"   # monospaced font used for the barcode table and code entry box


# Build the Window base class depending on whether drag-and-drop is available.
# TkinterDnD needs to wrap the root window to handle file drops.
if HAS_DND:
    class Window(ctk.CTk, TkinterDnD.DnDWrapper):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)          # initialise both parent classes
            self.TkdndVersion = TkinterDnD._require(self)  # activate the DnD extension in Tcl
else:
    class Window(ctk.CTk):  # no DnD: just a normal customtkinter window
        pass


# Settings file in the user's home folder — survives app restarts
SETTINGS_FILE = os.path.join(os.path.expanduser("~"), ".dm_scanner.json")


def load_settings():
    try:
        with open(SETTINGS_FILE, encoding="utf-8") as f:
            return json.load(f)   # parse the JSON back into a Python dict
    except (OSError, ValueError):
        return {}  # file missing or corrupted — start with empty settings (all defaults)


def save_settings(data):
    try:
        with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=1)  # pretty-print with one-space indent so it's readable if opened manually
    except OSError:
        pass  # saving settings is best-effort — if it fails, just carry on


class WellDialog(ctk.CTkToplevel):
    """
    Close-up of one well with a box to type or hand-scan its code.
    Enter saves, Esc cancels. A handheld scanner types the code and presses
    Enter by itself, so fixing a well is: look, scan, done.
    value afterwards: None = cancelled, "" = mark empty, else the code.
    """

    def __init__(self, master, res, well, fonts, step_text=""):
        super().__init__(master)   # create the top-level window, parented to the main window
        self.value = None          # will hold the result when the dialog closes
        self.title(f"Well {well.label}")  # window title bar shows which well we're editing
        self.configure(fg_color=PANEL)    # match the sidebar background colour
        self.resizable(False, False)      # fixed size — no need to resize a close-up dialog
        self.transient(master)            # keep the dialog above its parent window at all times
        f, f_small, f_h, f_mono = fonts   # unpack the four font objects passed in from App

        # Grab a 300×300 close-up crop of this well from the decoded photo
        pil = Image.fromarray(dm.well_crop(res, well, 300))
        # Wrap it in a CTkImage so customtkinter can display it at the right DPI
        self._img = ctk.CTkImage(light_image=pil, dark_image=pil, size=(300, 300))
        ctk.CTkLabel(self, image=self._img, text="").pack(padx=20, pady=(20, 10))  # show the crop at the top

        fill, _ = STATUS_COLOR[well.status]   # get the colour for this status (we only need the fill here)
        head = ctk.CTkFrame(self, fg_color="transparent")   # header row: label + status dot
        head.pack(fill="x", padx=20)
        ctk.CTkLabel(head, text=well.label, font=ctk.CTkFont(FONT, 20, "bold"),
                     text_color=TEXT).pack(side="left")   # e.g. "A3" in large bold text
        ctk.CTkLabel(head, text=f"  ●  {STATUS_NAME[well.status]}", font=f,
                     text_color=fill).pack(side="left")   # coloured dot + status name next to the label
        if step_text:
            # Only shown when called from fix_unresolved() — shows "2 of 5" so the user knows their progress
            ctk.CTkLabel(head, text=step_text, font=f_small,
                         text_color=MUTED).pack(side="right")

        # Text box where the user types or scans the barcode
        self.entry = ctk.CTkEntry(self, width=300, height=40, font=f_mono,
                                  placeholder_text="Scan or type the code",
                                  fg_color=PANEL_2, border_color=BORDER,
                                  text_color=TEXT)
        self.entry.pack(padx=20, pady=(12, 4))
        if well.text:
            self.entry.insert(0, well.text)  # pre-fill with whatever was read before so the user can correct it
        ctk.CTkLabel(self, text="Enter saves  ·  Esc cancels", font=f_small,
                     text_color=MUTED).pack()  # keyboard shortcut hint so the user doesn't have to look for buttons

        btns = ctk.CTkFrame(self, fg_color="transparent")  # button row at the bottom
        btns.pack(fill="x", padx=20, pady=(12, 20))
        # Mark empty button: clears the well completely (passes "" as the value)
        ctk.CTkButton(btns, text="Mark empty", width=96, height=36, font=f,
                      fg_color=PANEL_2, hover_color=BORDER, text_color=TEXT,
                      command=lambda: self._finish("")).pack(side="left")
        # Save button: confirms whatever is in the text box
        ctk.CTkButton(btns, text="Save", width=96, height=36, font=f_h,
                      fg_color=ACCENT, hover_color=ACCENT_HOVER,
                      command=self._save).pack(side="right")
        # Cancel button: closes without changing anything (self.value stays None)
        ctk.CTkButton(btns, text="Cancel", width=80, height=36, font=f,
                      fg_color="transparent", hover_color=PANEL_2,
                      text_color=MUTED, command=self.destroy).pack(side="right",
                                                                   padx=8)
        self.bind("<Return>", lambda e: self._save())    # Enter key = save
        self.bind("<Escape>", lambda e: self.destroy())  # Esc key = cancel
        self.after(80, self._grab)  # wait a tick before grabbing focus — the window might not be visible yet

    def _grab(self):
        try:
            self.lift()              # bring the dialog in front of everything else
            self.grab_set()          # make it modal: block input to the main window while it's open
            self.entry.focus_force() # put the cursor in the text box straight away
            self.entry.select_range(0, "end")  # select all existing text so a scan immediately replaces it
        except Exception:   # window not viewable yet on some systems
            self.after(80, self._grab)  # not ready yet — try again in another 80 ms

    def _save(self):
        text = self.entry.get().strip()  # grab whatever the user typed, trimming whitespace
        if text:
            self._finish(text)  # only save if there's actually something in the box

    def _finish(self, value):
        self.value = value   # store the result so the caller can read it after wait_window()
        self.destroy()       # close the dialog, which unblocks wait_window() in edit_well()


class ScanItem:
    def __init__(self, path):
        self.path = path                  # full filesystem path to the image file
        self.name = os.path.basename(path)  # just the filename, used in list buttons and status text
        self.result = None          # dm.RackResult once scanning completes; None until then
        self.opts = {}              # the layout/speed/orientation settings that were active when this was queued
        self.state = "waiting"      # one of: waiting / scanning / done / error
        self.error = ""             # error message if state == "error"
        self.row_button = None      # the sidebar list button for this item (assigned in _add_row)


class App:
    def __init__(self, root):
        self.root = root          # keep a reference to the window so we can call after(), destroy(), etc.
        root.title("DM Scanner")  # window title bar text
        root.geometry("1320x840") # default size — wide enough for the sidebar + rack map side by side
        root.minsize(1100, 700)   # smallest the user can drag the window — below this the layout breaks
        root.configure(fg_color=BG)  # dark background colour for the whole window

        self.settings = load_settings()  # read saved preferences from disk (or {} if the file doesn't exist)
        self.items = []           # list of ScanItem objects, one per photo in the sidebar queue
        self.current = None       # the ScanItem currently displayed in the main area (or None)
        self.events = queue.Queue()          # background threads post events here; poll() drains it on the UI thread
        self.cancel_flag = threading.Event() # set this to ask the worker thread to stop early
        self.worker = None        # the background threading.Thread that runs the decoder
        self.pending = []         # ScanItems waiting to be decoded (worker pops from the front)
        self.tiles = {}           # dict mapping (row, col) → CTkButton for the rack map tiles
        self.photo_ctk = None     # the CTkImage shown in the Photo tab (keep a reference or tk drops it)
        self._resize_job = None   # after() handle for the debounced photo resize timer

        # Font definitions used throughout the app — defined once so every widget is consistent
        self.f_title = ctk.CTkFont(FONT, 22, "bold")  # app name in the sidebar header
        self.f_h     = ctk.CTkFont(FONT, 13, "bold")  # button labels and chip values
        self.f       = ctk.CTkFont(FONT, 12)           # general body text
        self.f_small = ctk.CTkFont(FONT, 11)           # hints, muted labels, section headers
        self.f_mono  = ctk.CTkFont(MONO, 12)           # the table view and barcode entry box

        # Two-column layout: sidebar is fixed width, main area stretches to fill the rest
        root.grid_columnconfigure(1, weight=1)  # column 1 (main) expands when the window is resized
        root.grid_rowconfigure(0, weight=1)     # single row fills the full window height
        self._build_sidebar()         # create all the left-panel widgets
        self._build_main()            # create the right-panel widgets (map, photo, table, export bar)
        self._build_tiles(self._layout_key())  # draw an empty rack grid matching the saved layout preference

        root.protocol("WM_DELETE_WINDOW", self.on_close)       # save settings and clean up when the X is clicked
        root.bind("<Control-o>", lambda e: self.browse())       # Ctrl+O opens the file picker
        root.bind("<Control-f>", lambda e: self.find_entry.focus_set())  # Ctrl+F jumps to the search box
        root.bind("<Control-s>", lambda e: self.export_current())        # Ctrl+S saves a CSV
        root.bind("<Control-t>", lambda e: self.take_photo())   # Ctrl+T triggers the camera shutter
        root.bind("<Control-l>", lambda e: self.open_preview()) # Ctrl+L opens the live preview window
        if HAS_DND:
            root.drop_target_register(DND_FILES)           # tell tkdnd this window accepts file drops
            root.dnd_bind("<<Drop>>", self.on_drop)        # call on_drop() whenever files are dropped on it
        root.after(60, self.poll)  # start the event-polling loop — runs every 60 ms for the app's lifetime

    # ============================================================ layout
    def _section(self, parent, text):
        # Draws a small all-caps section label (like "RACK FORMAT") in the sidebar
        ctk.CTkLabel(parent, text=text.upper(), font=self.f_small,
                     text_color=MUTED, anchor="w").pack(fill="x", padx=18, pady=(14, 4))

    def _build_sidebar(self):
        # The sidebar is a fixed-width panel on the left — all the controls live here
        sb = ctk.CTkFrame(self.root, width=310, fg_color=PANEL, corner_radius=0)
        sb.grid(row=0, column=0, sticky="nsw")  # stick to the top, bottom, and left edges
        sb.grid_propagate(False)   # don't let children shrink the sidebar below 310 px
        sb.pack_propagate(False)   # same but for pack layout inside the frame

        # App name and tagline at the top of the sidebar
        head = ctk.CTkFrame(sb, fg_color="transparent")
        head.pack(fill="x", padx=18, pady=(20, 2))
        ctk.CTkLabel(head, text="DM Scanner", font=self.f_title,
                     text_color=TEXT, anchor="w").pack(fill="x")   # big bold title
        ctk.CTkLabel(head, text="SBS rack · Data Matrix decoder", font=self.f_small,
                     text_color=MUTED, anchor="w").pack(fill="x")  # subtitle explains what the app does

        # Drop zone: a bordered box the user can drag photos onto, or click to browse
        self.drop = ctk.CTkFrame(sb, height=110, fg_color=PANEL_2, corner_radius=12,
                                 border_width=2, border_color=BORDER)
        self.drop.pack(fill="x", padx=18, pady=(18, 4))
        self.drop.pack_propagate(False)   # keep the height at 110 px regardless of content
        dz1 = ctk.CTkLabel(self.drop, text="⬇", font=ctk.CTkFont(FONT, 26),
                           text_color=ACCENT)   # big blue down-arrow icon
        dz1.pack(pady=(14, 0))
        # The hint text changes depending on whether drag-and-drop is actually available
        hint = "Drop rack photos or a folder" if HAS_DND else "Click to add rack photos"
        dz2 = ctk.CTkLabel(self.drop, text=f"{hint}\nor click to browse  ·  Ctrl+O",
                           font=self.f_small, text_color=MUTED)
        dz2.pack()
        # Bind click and hover events to all three widgets so the whole zone is interactive
        for w in (self.drop, dz1, dz2):
            w.bind("<Button-1>", lambda e: self.browse())   # left-click opens the file picker
            w.bind("<Enter>", lambda e: self.drop.configure(border_color=ACCENT))   # blue border on hover
            w.bind("<Leave>", lambda e: self.drop.configure(border_color=BORDER))   # back to grey on leave

        # Camera button row — Take photo / Live preview / Side barcode
        cam_row = ctk.CTkFrame(sb, fg_color="transparent")
        cam_row.pack(fill="x", padx=18, pady=(6, 0))
        cam_row.grid_columnconfigure((0, 1), weight=1, uniform="cam")  # two equal columns
        # Take photo: fires the ESP32 shutter and loads the resulting image for scanning
        self.cam_btn = ctk.CTkButton(cam_row, text="📷 Take photo", height=36,
                                     font=self.f, fg_color=PANEL_2, hover_color=BORDER,
                                     text_color=TEXT, command=self.take_photo)
        self.cam_btn.grid(row=0, column=0, sticky="ew", padx=(0, 4))
        # Live preview: opens a streaming window to aim and focus the camera before shooting
        ctk.CTkButton(cam_row, text="👁 Live preview", height=36, font=self.f,
                      fg_color=PANEL_2, hover_color=BORDER, text_color=TEXT,
                      command=self.open_preview).grid(row=0, column=1, sticky="ew",
                                                      padx=(4, 0))
        # Side barcode: watches the side camera for 1D tray labels and captures the rack ID automatically
        ctk.CTkButton(cam_row, text="🏷 Side barcode (rack ID)", height=32, font=self.f,
                      fg_color=PANEL_2, hover_color=BORDER, text_color=TEXT,
                      command=self.open_side).grid(row=1, column=0, columnspan=2,
                                                   sticky="ew", pady=(6, 0))
        self.preview = None          # PreviewWindow instance when it's open, None otherwise
        self.side = None             # SideWindow instance when it's open, None otherwise
        self.side_rack_id = None     # the last rack ID the side camera read (tagged onto camera photos)
        # Status line below the camera buttons — shows "Connecting…", progress, errors, etc.
        self.cam_text = ctk.CTkLabel(sb, text="USB camera  ·  Ctrl+T photo, Ctrl+L preview",
                                     font=self.f_small, text_color=MUTED, anchor="w",
                                     justify="left", wraplength=270)
        self.cam_text.pack(fill="x", padx=18)

        # Settings section
        self._section(sb, "Rack format")
        # Dropdown: pick 96, 48, 24, 12, 6, or 384 wells
        self.layout_var = ctk.StringVar(
            value=LAYOUT_NAMES.get(self.settings.get("layout"), LAYOUT_NAMES["96"]))  # restore saved choice or default to 96
        ctk.CTkOptionMenu(sb, values=list(LAYOUT_NAMES.values()),
                          variable=self.layout_var, font=self.f, dropdown_font=self.f,
                          fg_color=PANEL_2, button_color=PANEL_2,
                          button_hover_color=BORDER, text_color=TEXT,
                          command=lambda v: self._on_layout()).pack(fill="x", padx=18)

        self._section(sb, "Orientation")
        # Toggle between A1 top-left (normal) and 180° rotated (rack scanned upside down)
        self.orient_var = ctk.StringVar(
            value=self.settings.get("orientation", "A1 top-left"))  # restore saved orientation or use the normal default
        ctk.CTkSegmentedButton(sb, values=["A1 top-left", "Rotated 180°"],
                               variable=self.orient_var, font=self.f,
                               selected_color=ACCENT, selected_hover_color=ACCENT_HOVER
                               ).pack(fill="x", padx=18)

        self._section(sb, "Accuracy vs speed")
        # Speed preset: "Fast" just runs quickly; "Thorough" spends more time retrying hard-to-read codes
        speed = self.settings.get("speed", "Balanced")
        self.speed_var = ctk.StringVar(
            value=speed if speed in dm.SPEED_PRESETS else "Balanced")  # fall back to Balanced if the saved value is unrecognised
        ctk.CTkSegmentedButton(sb, values=list(dm.SPEED_PRESETS), font=self.f,
                               variable=self.speed_var, selected_color=ACCENT,
                               selected_hover_color=ACCENT_HOVER).pack(fill="x", padx=18)
        # Hint label underneath the speed buttons — shows exact time limits for the current preset
        self.speed_hint = ctk.CTkLabel(sb, text="", font=self.f_small,
                                       text_color=MUTED, anchor="w")
        self.speed_hint.pack(fill="x", padx=18, pady=(2, 0))
        # Update the hint text and mark settings as changed whenever the speed or orientation changes
        self.speed_var.trace_add("write", lambda *a: (self._speed_hint(),
                                                       self._settings_changed()))
        self.orient_var.trace_add("write", lambda *a: self._settings_changed())
        self._speed_hint()  # populate the hint label for the first time right now

        # Scan / Stop button row
        btns = ctk.CTkFrame(sb, fg_color="transparent")
        btns.pack(fill="x", padx=18, pady=(16, 4))
        btns.grid_columnconfigure(0, weight=1)
        # Scan button: starts (or restarts) the decoding worker
        self.scan_btn = ctk.CTkButton(btns, text="Scan", height=40, font=self.f_h,
                                      fg_color=ACCENT, hover_color=ACCENT_HOVER,
                                      command=self.rescan)
        self.scan_btn.grid(row=0, column=0, sticky="ew")
        # Stop button: sets the cancel flag so the worker finishes the current photo and then exits
        self.cancel_btn = ctk.CTkButton(btns, text="Stop", width=70, height=40,
                                        font=self.f, fg_color=PANEL_2,
                                        hover_color=BORDER, command=self.cancel,
                                        state="disabled")  # disabled until a scan is actually running
        self.cancel_btn.grid(row=0, column=1, padx=(8, 0))

        # Thin progress bar that fills left-to-right as the current photo is decoded
        self.progress = ctk.CTkProgressBar(sb, height=6, progress_color=ACCENT,
                                           fg_color=PANEL_2)
        self.progress.pack(fill="x", padx=18, pady=(8, 2))
        self.progress.set(0)  # start at zero (empty bar)
        # Text below the bar: "Scanning…", "Done", "Stopped", etc.
        self.prog_text = ctk.CTkLabel(sb, text="Ready", font=self.f_small,
                                      text_color=MUTED, anchor="w")
        self.prog_text.pack(fill="x", padx=18)

        # Photo queue — scrollable list of all loaded photos
        self._section(sb, "Photos")
        self.queue_frame = ctk.CTkScrollableFrame(sb, fg_color="transparent")
        self.queue_frame.pack(fill="both", expand=True, padx=8, pady=(0, 6))
        # Placeholder shown when no photos have been loaded yet
        self.empty_queue = ctk.CTkLabel(self.queue_frame, text="No photos yet",
                                        font=self.f_small, text_color=MUTED)
        self.empty_queue.pack(pady=12)
        # Small "Clear list" button at the very bottom of the sidebar
        clear = ctk.CTkButton(sb, text="Clear list", height=28, font=self.f_small,
                              fg_color="transparent", hover_color=PANEL_2,
                              text_color=MUTED, command=self.clear_queue)
        clear.pack(fill="x", padx=18, pady=(0, 14))

    def _build_main(self):
        # The right-hand panel: file header, legend, tabs (rack map / photo / table), export bar
        main = ctk.CTkFrame(self.root, fg_color=BG, corner_radius=0)
        main.grid(row=0, column=1, sticky="nsew", padx=20, pady=16)
        main.grid_columnconfigure(0, weight=1)  # single column that stretches horizontally
        main.grid_rowconfigure(2, weight=1)     # row 2 (the tab view) gets all the extra vertical space

        # Header row: file name on the left, stat chips on the right
        head = ctk.CTkFrame(main, fg_color="transparent")
        head.grid(row=0, column=0, sticky="ew")
        head.grid_columnconfigure(0, weight=1)  # file label stretches; chips stay on the right
        # Large bold filename — updated whenever a scan finishes or the user clicks a photo in the sidebar
        self.file_label = ctk.CTkLabel(head, text="No photo selected",
                                       font=ctk.CTkFont(FONT, 18, "bold"),
                                       text_color=TEXT, anchor="w")
        self.file_label.grid(row=0, column=0, sticky="w")
        # Warning/info line below the filename — shows things like "Rack was rotated 90°"
        self.msg_label = ctk.CTkLabel(head, text="", font=self.f_small,
                                      text_color="#e8a33d", anchor="w", justify="left")
        self.msg_label.grid(row=1, column=0, sticky="w")
        # Stat chips: Read count, No-read count, To-check count, Empty count, Scan time
        chips = ctk.CTkFrame(head, fg_color="transparent")
        chips.grid(row=0, column=1, rowspan=2, sticky="e")
        self.chips = {}   # maps key string → the CTkLabel that shows the number inside each chip
        for key, name in (("read", "Read"), (dm.NOREAD, "No read"),
                          ("flag", "To check"), (dm.EMPTY, "Empty"), ("time", "Time")):
            chip = ctk.CTkFrame(chips, fg_color=PANEL, corner_radius=10)  # rounded card for each stat
            chip.pack(side="left", padx=4)
            val = ctk.CTkLabel(chip, text="–", font=ctk.CTkFont(FONT, 18, "bold"),
                               text_color=TEXT)  # the big number inside the chip
            val.pack(padx=14, pady=(6, 0))
            ctk.CTkLabel(chip, text=name, font=self.f_small,
                         text_color=MUTED).pack(padx=14, pady=(0, 6))  # the small label below the number
            self.chips[key] = val  # save a reference so _refresh_result() can update the numbers

        # Colour legend — a row of dots showing what each colour means
        leg = ctk.CTkFrame(main, fg_color="transparent")
        leg.grid(row=1, column=0, sticky="w", pady=(10, 4))
        for st in (dm.OK, dm.MANUAL, dm.NOREAD, dm.DUPLICATE, dm.CHECK, dm.EMPTY):
            ctk.CTkLabel(leg, text="●", text_color=STATUS_COLOR[st][0],
                         font=ctk.CTkFont(FONT, 14)).pack(side="left", padx=(0, 3))  # coloured dot
            ctk.CTkLabel(leg, text=STATUS_NAME[st], font=self.f_small,
                         text_color=MUTED).pack(side="left", padx=(0, 14))  # label after each dot

        # Tab view: Rack map / Photo / Table
        self.tabs = ctk.CTkTabview(main, fg_color=PANEL, corner_radius=14,
                                   segmented_button_selected_color=ACCENT,
                                   segmented_button_selected_hover_color=ACCENT_HOVER)
        self.tabs.grid(row=2, column=0, sticky="nsew")
        self.tab_map   = self.tabs.add("Rack map")  # grid of coloured tiles, one per well
        self.tab_photo = self.tabs.add("Photo")     # the annotated rack photo
        self.tab_table = self.tabs.add("Table")     # text table of barcodes (copy/paste ready)

        # Rack map toolbar: search box and "Fix unresolved" button
        tools = ctk.CTkFrame(self.tab_map, fg_color="transparent")
        tools.pack(fill="x", padx=6, pady=(4, 0))
        self.find_entry = ctk.CTkEntry(tools, width=240, height=32, font=self.f,
                                       placeholder_text="Find a code  (Ctrl+F)",
                                       fg_color=PANEL_2, border_color=BORDER,
                                       text_color=TEXT)
        self.find_entry.pack(side="left")
        self.find_entry.bind("<KeyRelease>", lambda e: self.find_code())   # search on every keystroke
        self.find_entry.bind("<Escape>", lambda e: self._clear_find())     # Esc clears the search
        self.find_result = ctk.CTkLabel(tools, text="", font=self.f_small,
                                        text_color=MUTED)   # shows "A3: ABC123" or "Not in this rack"
        self.find_result.pack(side="left", padx=10)
        # "Fix unresolved" button — only visible when there are NOREAD/DUPLICATE/CHECK wells
        self.fix_btn = ctk.CTkButton(tools, text="Fix unresolved", width=140,
                                     height=32, font=self.f_h,
                                     fg_color=STATUS_COLOR[dm.NOREAD][0],  # red — draws attention
                                     hover_color="#b83a3a",
                                     command=self.fix_unresolved)
        self.highlight = None   # (row, col) of the well currently highlighted by the find function

        # The rack map itself — tiles are added by _build_tiles()
        self.map_frame = ctk.CTkFrame(self.tab_map, fg_color="transparent")
        self.map_frame.pack(fill="both", expand=True, padx=6, pady=6)
        # Hint at the bottom of the map tab
        self.detail = ctk.CTkLabel(self.tab_map, text="Click a well to type or "
                                   "hand-scan its code.", font=self.f_small,
                                   text_color=MUTED, anchor="w")
        self.detail.pack(fill="x", padx=10, pady=(0, 4))

        # Photo tab: a single label that shows the annotated image, scaled to fit
        self.photo_label = ctk.CTkLabel(self.tab_photo, text="Scan a photo to see "
                                        "the detected codes", text_color=MUTED,
                                        font=self.f)
        self.photo_label.pack(fill="both", expand=True)
        self.tab_photo.bind("<Configure>", self._on_photo_resize)  # re-fit the image whenever the tab is resized

        # Table tab: a scrollable monospaced text box containing the barcode grid
        self.table = ctk.CTkTextbox(self.tab_table, font=self.f_mono, fg_color=PANEL_2,
                                    text_color=TEXT, wrap="none")  # no word-wrap so columns line up
        self.table.pack(fill="both", expand=True, padx=6, pady=6)

        # Export bar along the bottom: CSV layout selector, Copy, Export CSV, Export all
        bar = ctk.CTkFrame(main, fg_color="transparent")
        bar.grid(row=3, column=0, sticky="ew", pady=(12, 0))
        ctk.CTkLabel(bar, text="CSV layout", font=self.f_small,
                     text_color=MUTED).pack(side="left", padx=(2, 8))
        # Three-way toggle for the CSV layout: grid, row-major list, or column-major list
        self.csv_var = ctk.StringVar(value=self.settings.get("csv", "Grid"))
        ctk.CTkSegmentedButton(bar, values=["Grid", "List A1→A12", "List A1→H1"],
                               variable=self.csv_var, font=self.f,
                               selected_color=ACCENT, selected_hover_color=ACCENT_HOVER,
                               command=lambda v: self._fill_table()).pack(side="left")  # update table preview on click
        ctk.CTkButton(bar, text="Export all…", width=110, height=36, font=self.f,
                      fg_color=PANEL, hover_color=PANEL_2,
                      command=self.export_all).pack(side="right")   # save a CSV for every photo in the queue
        ctk.CTkButton(bar, text="Export CSV", width=120, height=36, font=self.f_h,
                      fg_color=ACCENT, hover_color=ACCENT_HOVER,
                      command=self.export_current).pack(side="right", padx=8)  # save the current photo's CSV
        ctk.CTkButton(bar, text="Copy", width=80, height=36, font=self.f,
                      fg_color=PANEL, hover_color=PANEL_2,
                      command=self.copy_current).pack(side="right")  # copy to clipboard for pasting into Excel

    def _build_tiles(self, layout):
        # Clear out any existing tiles before building a fresh grid
        for w in self.map_frame.winfo_children():
            w.destroy()
        self.tiles = {}
        rows, cols = dm.LAYOUTS[layout]  # get the actual row/column counts for this format
        small = cols > 12   # 384-well racks need smaller tiles and fonts to fit on screen
        hfont = ctk.CTkFont(FONT, 9 if small else 11)   # font for the row/column header labels
        f = ctk.CTkFont(MONO, 8 if small else 11, "bold")  # font for the barcode text inside each tile
        self.map_frame.grid_columnconfigure(0, weight=0)   # column 0 holds the row-letter labels — fixed width
        for c in range(cols):
            self.map_frame.grid_columnconfigure(c + 1, weight=1, uniform="col")  # all tile columns share space equally
            ctk.CTkLabel(self.map_frame, text=str(c + 1), font=hfont,
                         text_color=MUTED).grid(row=0, column=c + 1)  # column number headers: 1, 2, 3, ...
        for r in range(rows):
            self.map_frame.grid_rowconfigure(r + 1, weight=1, uniform="row")  # all tile rows share vertical space equally
            ctk.CTkLabel(self.map_frame, text=dm.ROW_LETTERS[r], font=hfont,
                         text_color=MUTED, width=20).grid(row=r + 1, column=0)  # row letter headers: A, B, C, ...
            for c in range(cols):
                fill, fg = STATUS_COLOR[dm.EMPTY]   # start every tile as "empty" until a scan fills them in
                # Each tile is a button so the user can click it to open the well editor
                t = ctk.CTkButton(self.map_frame, text="", font=f, fg_color=fill,
                                  text_color=fg, hover_color=BORDER,
                                  corner_radius=6 if small else 10, border_width=0,
                                  width=10, height=10,
                                  command=lambda r=r, c=c: self.edit_well(r, c))  # capture r and c for the closure
                t.grid(row=r + 1, column=c + 1, sticky="nsew",
                       padx=1 if small else 3, pady=1 if small else 3)  # tighter spacing for large racks
                t.bind("<Enter>", lambda e, r=r, c=c: self._hover(r, c))  # show well info in the detail label on hover
                self.tiles[(r, c)] = t  # store the button so _refresh_result() can update its colour and text
        self._tile_layout = layout  # remember which layout is currently drawn so we don't rebuild unnecessarily

    # ============================================================ helpers
    def _layout_key(self):
        # Convert the display name back to the internal key ("96 wells (8 × 12)" → "96")
        name = self.layout_var.get()
        return next(k for k, v in LAYOUT_NAMES.items() if v == name)

    def _on_layout(self):
        # Called when the user picks a different rack format from the dropdown
        if self.current is None or self.current.result is None:
            self._build_tiles(self._layout_key())  # no scan loaded yet — just redraw the empty grid
        self._settings_changed()  # let the user know they need to rescan if a photo is already showing

    def _settings_changed(self):
        # If the current photo was scanned with different settings, tell the user to rescan
        it = self.current
        if it is not None and it.result is not None and it.opts != self._current_opts():
            self.prog_text.configure(text="Settings changed: press Scan to apply")

    def _speed_hint(self):
        # Update the small text under the speed buttons with the actual time limits
        per, total = dm.SPEED_PRESETS[self.speed_var.get()]
        self.speed_hint.configure(
            text=f"Hard codes: up to {per:g} s each, {total:g} s per photo")

    def _set_busy(self, busy):
        # Switch the scan/stop buttons between active and disabled states
        self.scan_btn.configure(state="disabled" if busy else "normal")
        self.cancel_btn.configure(state="normal" if busy else "disabled")

    # ============================================================ adding photos
    def browse(self):
        # Open the system file picker so the user can select image files manually
        paths = filedialog.askopenfilenames(
            title="Choose rack photos",
            filetypes=[("Images", " ".join("*" + e for e in IMAGE_EXT)),
                       ("All files", "*.*")])
        if paths:
            self.add_paths(paths)  # hand the selected paths to the common loading function

    def take_photo(self):
        """Take a photo with the USB camera, then scan it like a dropped file."""
        if self.preview is not None and self.preview.alive():
            self.preview.take_photo()       # the preview owns the serial port — let it handle the shutter
            return
        if str(self.cam_btn.cget("state")) == "disabled":
            return      # a photo is already in progress — ignore the second press
        self.cam_btn.configure(state="disabled")   # grey out the button so it can't be pressed twice
        self.cam_text.configure(text="Connecting to camera…", text_color=MUTED)
        threading.Thread(target=self._capture_work, daemon=True).start()  # do the USB transfer on a background thread

    def open_preview(self):
        """Live camera view for aiming and focusing; its photos get scanned."""
        if self.preview is not None and self.preview.alive():
            self.preview.lift()          # bring an existing preview window to the front
            self.preview.focus_force()   # and give it keyboard focus
            return
        if str(self.cam_btn.cget("state")) == "disabled":
            self.cam_text.configure(text="Wait for the current photo to finish")
            return
        try:
            from camera_preview import PreviewWindow  # imported here so the app starts even without the camera libraries
        except ImportError as e:
            self.cam_text.configure(text=f"Camera support missing ({e.name}). "
                                    "Run: pip install -r requirements.txt",
                                    text_color="#e8a33d")
            return

        def photo_taken(path):
            # Called by the preview window whenever the user clicks "Take photo" inside it
            self.cam_text.configure(text=f"Saved {os.path.basename(path)}",
                                    text_color=MUTED)
            self.add_paths([path], show_when_done=True)  # immediately queue it for scanning and show the result

        def status(text):
            # Called by the preview window to surface error messages in the sidebar
            self.cam_text.configure(text=text, text_color="#e8a33d")

        self.preview = PreviewWindow(self.root, on_photo=photo_taken,
                                     on_status=status, font=FONT)

    def open_side(self):
        """Side camera: reads the rack's side barcode by itself whenever a tray
        is put in. Its rack ID names the camera photos taken while it's in."""
        if self.side is not None and self.side.alive():
            self.side.lift()   # bring the existing window to the front instead of opening a second one
            return
        try:
            from side_scanner import SideWindow  # imported lazily so the app starts without the camera
        except ImportError as e:
            self.cam_text.configure(text=f"Side scanner missing ({e.name})",
                                    text_color="#e8a33d")
            return

        def tray(rack_id):
            # Called by the side scanner whenever a rack slides in or out
            self.side_rack_id = rack_id   # remember the ID so camera photos get tagged with it
            if rack_id:
                self.cam_text.configure(text=f"Tray in: rack {rack_id}", text_color=MUTED)

        def camera(serial):
            # Called when the user picks a camera — persist the choice so it's remembered next time
            self.settings["side_camera"] = serial

        self.side = SideWindow(self.root, serial=self.settings.get("side_camera"),
                               on_tray=tray, on_camera=camera, font=FONT)

    def _capture_work(self):
        """Background thread: never touches widgets, only posts events."""
        try:
            import esp_camera  # imported here — not available on all machines
        except ImportError as e:
            self.events.put(("cam_done", None, f"Camera support missing ({e.name}). "
                             "Run: pip install -r requirements.txt"))
            return
        last = [-1]  # mutable list so the nested closure can mutate it (Python closures can't rebind names)

        def prog(frac):
            pct = int(frac * 100)
            if pct // 5 != last[0]:      # only post an event every 5 % to avoid flooding the queue
                last[0] = pct // 5
                self.events.put(("cam", f"Receiving photo… {pct}%"))
        try:
            self.events.put(("cam", "Taking photo…"))  # immediately show something in the status bar
            path = esp_camera.capture_to_file(progress=prog,
                                              log=lambda t: self.events.put(("cam", t)))
            self.events.put(("cam_done", path, None))   # success — tell the UI thread the path
        except Exception as e:
            self.events.put(("cam_done", None, f"Camera: {e}"))  # something went wrong — post the error message

    def on_drop(self, event):
        # Tkdnd gives us the dropped filenames as a Tcl list — splitlist turns it into Python strings
        self.add_paths(self.root.tk.splitlist(event.data))

    def add_paths(self, paths, show_when_done=False):
        """Queue photos for scanning. show_when_done: open each one's result as
        soon as it is scanned (camera photos), even if another photo is on screen."""
        files = []
        for p in paths:
            if os.path.isdir(p):
                # If a folder was dropped, add every image file inside it, sorted alphabetically
                for n in sorted(os.listdir(p)):
                    if n.lower().endswith(IMAGE_EXT):
                        files.append(os.path.join(p, n))
            elif p.lower().endswith(IMAGE_EXT):
                files.append(p)   # it's an image file — add it directly
        if not files:
            self.prog_text.configure(text="No image files in that drop")
            return
        known = {it.path for it in self.items}   # paths already in the queue — don't add duplicates
        new = [ScanItem(p) for p in files if p not in known]
        for it in new:
            it.show_when_done = show_when_done  # camera photos jump to the front of the view when done
            # Tag the photo with whichever tray the side scanner saw at this exact moment
            it.rack_hint = self.side_rack_id if show_when_done else None
            self.items.append(it)   # add to the master list so clear_queue() finds it
            self._add_row(it)       # create its sidebar button right now (before scanning)
        self.start_worker(new)  # kick off background scanning for the new arrivals

    def _add_row(self, it):
        self.empty_queue.pack_forget()   # hide the "No photos yet" placeholder
        # Create a sidebar button for this photo — clicking it shows its result in the main area
        b = ctk.CTkButton(self.queue_frame, text="", anchor="w", height=46,
                          font=self.f_small, fg_color=PANEL_2, hover_color=BORDER,
                          text_color=TEXT, corner_radius=8,
                          command=lambda it=it: self.show(it))
        b.pack(fill="x", padx=4, pady=3)
        it.row_button = b        # keep a reference so _update_row() can change the button's text
        self._update_row(it)     # fill in the initial "○  filename  waiting" text

    def _update_row(self, it):
        # Rewrite the sidebar button text to reflect the item's current state
        if it.state == "done":
            c = it.result.counts()   # count wells by status
            bad = c[dm.NOREAD] + c[dm.DUPLICATE] + c[dm.CHECK]  # anything the user needs to check
            dot = "✓" if bad == 0 else "!"   # tick if all good, exclamation if attention needed
            sub = f"{c[dm.OK] + c[dm.MANUAL] + c[dm.CHECK] + c[dm.DUPLICATE]} read"
            if bad:
                sub += f" · {bad} need attention"  # append the count that needs reviewing
        elif it.state == "error":
            dot, sub = "×", it.error[:40]   # show the first 40 characters of the error
        elif it.state == "scanning":
            dot, sub = "…", "scanning…"
        else:
            dot, sub = "○", "waiting"
        # Truncate very long filenames so they don't overflow the sidebar
        name = it.name if len(it.name) < 30 else it.name[:27] + "…"
        it.row_button.configure(text=f"{dot}  {name}\n      {sub}")
        # Highlight the currently selected item with a blue border
        sel = it is self.current
        it.row_button.configure(border_width=2 if sel else 0, border_color=ACCENT)

    def clear_queue(self):
        if self.worker and self.worker.is_alive():
            self.prog_text.configure(text="Stop the scan before clearing the list")
            return   # don't remove items while the worker is still using them
        for it in self.items:
            it.row_button.destroy()   # remove each sidebar button from the UI
        self.items, self.current = [], None   # reset the item list and selection
        self.pending.clear()          # also clear the worker's pending queue so stale items don't survive a restart
        self.empty_queue.pack(pady=12)         # show the "No photos yet" placeholder again
        self.show(None)   # clear the main area

    # ============================================================ scanning
    def rescan(self):
        if not self.items:
            self.browse()   # no photos yet — open the file picker instead
            return
        # Rescan only the currently selected photo, or all photos if nothing is selected
        targets = [self.current] if self.current else self.items
        for it in targets:
            it.state, it.result = "waiting", None   # reset so the worker processes them again
            self._update_row(it)
        self.start_worker(targets)

    def _current_opts(self):
        # Snapshot of the current settings — stored with each scan so we can detect when settings changed
        return dict(layout=self._layout_key(), speed=self.speed_var.get(),
                    rotate180=self.orient_var.get() != "A1 top-left")

    def start_worker(self, items):
        opts = self._current_opts()   # capture settings at the moment each item is queued
        for it in items:
            it.opts = opts          # attach the settings to the item
            if it not in self.pending:
                self.pending.append(it)   # add to the queue only once
        if self.worker and self.worker.is_alive():
            return      # a worker is already running — it will pick up the new items automatically
        self.cancel_flag.clear()   # make sure the stop flag is cleared before starting a new run
        self.worker = threading.Thread(target=self._work, daemon=True)  # daemon thread dies with the app
        self._set_busy(True)       # disable Scan, enable Stop
        self.worker.start()

    def _work(self):
        """Background thread: never touches widgets, only posts events."""
        while self.pending and not self.cancel_flag.is_set():
            it = self.pending.pop(0)   # grab the next item from the front of the queue
            self.events.put(("state", it, "scanning"))   # tell the UI to show "scanning…" on this row

            def prog(frac, text, it=it):
                # Progress callback called by the decoder; posts to the event queue instead of touching widgets
                self.events.put(("progress", it, frac, text))
            try:
                it.result = dm.decode_rack(it.path, progress=prog,
                                           cancel=self.cancel_flag.is_set,
                                           **it.opts)   # run the full decode pipeline
                self.events.put(("state", it, "done"))  # post the success event
            except Exception as e:  # keep going with the next photo even if this one fails
                it.error = str(e)
                self.events.put(("state", it, "error"))   # post the error so the UI can show it
        self.events.put(("finished",))   # signal that the worker is finished so the UI can re-enable the Scan button

    def cancel(self):
        self.cancel_flag.set()   # the worker checks this flag between items and will exit cleanly
        self.prog_text.configure(text="Stopping…")

    def poll(self):
        # Drain all queued events from the background threads and update the UI accordingly.
        # Called every 60 ms by tkinter's after() scheduler — this is the only place widgets are touched from events.
        try:
            while True:
                ev = self.events.get_nowait()   # non-blocking get — raises queue.Empty when drained
                kind = ev[0]
                if kind == "progress":
                    _, it, frac, text = ev
                    self.progress.set(frac)   # update the progress bar fill level
                    self.prog_text.configure(text=f"{it.name}: {text}")   # show which step is running
                elif kind == "state":
                    _, it, state = ev
                    it.state = state   # update the item's state before touching the UI
                    if state == "done" and it.result is not None and \
                            not it.result.rack_id and getattr(it, "rack_hint", None):
                        it.result.rack_id = it.rack_hint   # tag the rack with the side scanner's ID if the decoder didn't find one
                    self._update_row(it)   # refresh the sidebar button text/icon
                    if state == "done" and (self.current is None or
                                            self.current is it or
                                            getattr(it, "show_when_done", False) or
                                            self.current.result is None):
                        self.show(it)   # auto-select the finished item if nothing else is showing
                    elif state == "error":
                        self.prog_text.configure(text=f"{it.name}: {it.error}")  # surface errors in the status bar
                elif kind == "cam":
                    self.cam_text.configure(text=ev[1], text_color=MUTED)   # live "Receiving photo… 42%" updates
                elif kind == "cam_done":
                    path, err = ev[1], ev[2]
                    self.cam_btn.configure(state="normal")   # re-enable the button regardless of success or failure
                    if err:
                        self.cam_text.configure(text=err, text_color="#e8a33d")   # show any error in amber
                    else:
                        self.cam_text.configure(
                            text=f"Saved {os.path.basename(path)}", text_color=MUTED)
                        self.add_paths([path], show_when_done=True)   # queue and auto-show the new photo
                elif kind == "finished":
                    if self.pending and not self.cancel_flag.is_set():
                        self.start_worker([])   # photos were added while the worker was running — kick off a new pass
                        continue
                    self._set_busy(False)   # re-enable Scan, disable Stop
                    done = sum(1 for i in self.items if i.state == "done")
                    self.progress.set(1 if done else 0)   # fill or empty the progress bar
                    self.prog_text.configure(
                        text="Stopped" if self.cancel_flag.is_set()
                        else f"Done · {done} photo{'s' if done != 1 else ''} scanned")
        except queue.Empty:
            pass   # nothing left in the queue this tick — that's normal
        self.root.after(60, self.poll)   # schedule the next poll in 60 ms

    # ============================================================ showing results
    def show(self, it):
        # Swap to a new photo: update the sidebar selection highlight and populate the main area
        prev, self.current = self.current, it   # update self.current and remember what was selected before
        for x in (prev, it):
            if x is not None and x.row_button is not None:
                self._update_row(x)   # refresh the border on both the old and new selection
        res = it.result if it else None
        if res is None:
            # Nothing to show yet — clear the main area and show placeholder text
            self.file_label.configure(text=it.name if it else "No photo selected")
            self.msg_label.configure(
                text=f"Could not scan: {it.error}" if it and it.state == "error" else "")
            for v in self.chips.values():
                v.configure(text="–")   # dash in every stat chip
            self._build_tiles(self._layout_key())   # show an empty rack grid
            self.photo_label.configure(image=None, text="Scan a photo to see "
                                       "the detected codes")
            self.photo_ctk = None   # release the old image
            self.table.delete("1.0", "end")   # clear the table
            return
        # Find the layout key that matches the result's row/col counts (the scan auto-detected it).
        # Fall back to the currently selected layout if the result has an unexpected size —
        # this prevents a StopIteration crash on malformed or partial results.
        layout = next((k for k, v in dm.LAYOUTS.items() if v == (res.rows, res.cols)),
                      self._layout_key())
        if layout != getattr(self, "_tile_layout", None):
            self._build_tiles(layout)   # rebuild the grid if the format changed
        self.file_label.configure(
            text=it.name + (f"   ·   Rack {res.rack_id}" if res.rack_id else ""))  # show rack ID if we have one
        self.msg_label.configure(text=res.message)   # show any notes from the decoder (e.g. "photo was rotated")
        self._refresh_result()   # update tile colours, chips, table, fix button
        self._show_photo()       # render the annotated photo in the Photo tab

    def _refresh_result(self):
        res = self.current.result
        c = res.counts()   # count wells by status to fill the stat chips
        self.chips["read"].configure(text=str(c[dm.OK] + c[dm.MANUAL]))   # OK + manually entered
        self.chips[dm.NOREAD].configure(
            text=str(c[dm.NOREAD]),
            text_color=STATUS_COLOR[dm.NOREAD][0] if c[dm.NOREAD] else TEXT)   # red if any no-reads, white if none
        flag = c[dm.DUPLICATE] + c[dm.CHECK]   # combined count of wells that need attention
        self.chips["flag"].configure(
            text=str(flag), text_color=STATUS_COLOR[dm.DUPLICATE][0] if flag else TEXT)  # orange if any flags
        self.chips[dm.EMPTY].configure(text=str(c[dm.EMPTY]))
        self.chips["time"].configure(text=f"{res.seconds:.1f}s")  # scan duration to one decimal place
        small = res.cols > 12   # 384-well racks use shorter display text to fit in the tile
        for w in res.wells:
            fill, fg = STATUS_COLOR[w.status]
            if w.text:
                # Truncate long barcodes so they fit inside the tile
                short = w.text if len(w.text) <= (6 if small else 10) else \
                    "…" + w.text[-(5 if small else 7):]
                label = short if small else f"{w.label}\n{short}"   # small racks: code only; normal: "A3\nABC123"
            elif w.status == dm.NOREAD:
                label = "?" if small else f"{w.label}\nno read"   # mark unread wells with a question mark
            else:
                label = "" if small else w.label   # empty wells: just the well label or nothing at all
            self.tiles[(w.row, w.col)].configure(text=label, fg_color=fill,
                                                 text_color=fg)   # repaint the tile with its status colour
        self._fill_table()       # rebuild the text table in the Table tab
        self._update_row(self.current)   # refresh the sidebar button too
        n = len(dm.unresolved(res))   # count wells that still need human attention
        if n:
            self.fix_btn.configure(text=f"Fix {n} unresolved")
            self.fix_btn.pack(side="right")   # show the Fix button now that there's something to fix
        else:
            self.fix_btn.pack_forget()   # hide it if everything is resolved
        self.find_code()   # re-run the search in case a code was just manually corrected

    def _hover(self, r, c):
        # Show a one-line summary of this well in the detail bar when the user hovers over a tile
        if not self.current or not self.current.result:
            return
        w = self.current.result.well(r, c)
        txt = w.text or "—"   # dash if no text
        self.detail.configure(
            text=f"{w.label}   {txt}   ·   {STATUS_NAME[w.status]}"
                 f"{'  (needed a retry)' if w.retried and w.text else ''}"
                 "   ·   click to edit")

    def _csv_opts(self):
        # Translate the segmented button's display text into keyword args for rows_for() / save_csv()
        v = self.csv_var.get()
        if v == "Grid":
            return dict(layout="grid")
        return dict(layout="list", order="row" if "A12" in v else "col")  # A1→A12 is row-major; A1→H1 is column-major

    def _fill_table(self):
        # Repopulate the Table tab with the latest barcode data, formatted as a fixed-width text table
        self.table.delete("1.0", "end")   # clear the previous content first
        if self.current and self.current.result:
            rows = rows_for(self.current.result, **self._csv_opts())   # get the rows in the chosen layout
            if not rows:
                return  # guard against an empty result set — max() on an empty sequence would crash
            # Calculate each column's width so the cells line up neatly
            max_cols = max(len(r) for r in rows)   # widest row determines the column count
            widths = [max((len(r[i]) for r in rows if i < len(r)), default=0)
                      for i in range(max_cols)]
            self.table.insert("end", "\n".join(
                "  ".join(cell.ljust(widths[i]) for i, cell in enumerate(r))
                for r in rows))   # pad each cell to the column width and join with two spaces

    def _on_photo_resize(self, event):
        # Debounce the resize event: cancel any pending redraw and schedule a new one 120 ms later
        if self._resize_job:
            self.root.after_cancel(self._resize_job)
        self._resize_job = self.root.after(120, self._show_photo)  # wait for the resize to settle before redrawing

    def _show_photo(self):
        self._resize_job = None   # clear the debounce handle
        if not self.current or not self.current.result:
            return
        ann = dm.annotate(self.current.result)   # draw status overlays on a copy of the original photo
        pil = Image.fromarray(cv.cvtColor(ann, cv.COLOR_BGR2RGB))   # OpenCV is BGR; PIL expects RGB
        bw = max(200, self.tab_photo.winfo_width() - 20)   # available width inside the tab (minus padding)
        bh = max(150, self.tab_photo.winfo_height() - 20)  # available height inside the tab
        s = min(bw / pil.width, bh / pil.height)   # uniform scale factor that fits the photo in both dimensions
        size = (max(1, int(pil.width * s)), max(1, int(pil.height * s)))   # never go below 1 pixel
        self.photo_ctk = ctk.CTkImage(light_image=pil, dark_image=pil, size=size)   # keep reference or garbage collector kills it
        self.photo_label.configure(image=self.photo_ctk, text="")   # display the scaled image

    # ============================================================ manual edit
    def _fonts(self):
        # Package the app's four fonts into a tuple for passing to WellDialog
        return (self.f, self.f_small, self.f_h, self.f_mono)

    def edit_well(self, r, c, step_text=""):
        """Open the close-up for one well. Returns True if it was changed."""
        if not self.current or not self.current.result:
            return False   # nothing loaded — nothing to edit
        res = self.current.result
        w = res.well(r, c)
        dlg = WellDialog(self.root, res, w, self._fonts(), step_text)
        self.root.wait_window(dlg)   # block the main window until the dialog closes (modal behaviour)
        if dlg.value is None:          # user clicked Cancel or pressed Esc
            return False
        dm.set_manual(res, r, c, dlg.value)   # update the well and re-run duplicate detection
        self._refresh_result()   # repaint tiles and chips
        self._show_photo()       # re-annotate the photo with the new code
        self._hover(r, c)        # update the detail bar for the well we just edited
        return True

    def fix_unresolved(self):
        """Walk through every no-read / duplicate / check well in order."""
        if not self.current or not self.current.result:
            return
        todo = dm.unresolved(self.current.result)   # get the list of wells that need attention
        for i, w in enumerate(todo, 1):
            if not self.edit_well(w.row, w.col, step_text=f"{i} of {len(todo)}"):
                break                  # user cancelled the dialog — stop the walk-through early
        left = len(dm.unresolved(self.current.result))   # count what's still unresolved after the walk
        self.prog_text.configure(text="All wells resolved" if not left
                                 else f"{left} well(s) still unresolved")

    # ============================================================ find
    def find_code(self):
        q = self.find_entry.get().strip().upper()   # search query, normalised to uppercase
        if self.highlight is not None and self.highlight in self.tiles:
            self.tiles[self.highlight].configure(border_width=0)   # remove the highlight from the previous result
        self.highlight = None
        if not q or not self.current or not self.current.result:
            self.find_result.configure(text="")   # empty search box — clear the result label
            return
        # Find every well whose decoded text contains the query string
        hits = [w for w in self.current.result.wells
                if w.text and q in w.text.upper()]
        if not hits:
            self.find_result.configure(text="Not in this rack",
                                       text_color=STATUS_COLOR[dm.NOREAD][0])  # red "Not found" message
            return
        # Prefer an exact match over a partial match
        exact = [w for w in hits if w.text.upper() == q]
        w = (exact or hits)[0]   # take the exact match if there is one, otherwise the first partial hit
        self.highlight = (w.row, w.col)
        self.tiles[self.highlight].configure(border_width=3, border_color=TEXT)  # white border on the matching tile
        more = f"  (+{len(hits) - 1} more)" if len(hits) > 1 else ""   # show a count if multiple wells matched
        self.find_result.configure(text=f"{w.label}: {w.text}{more}",
                                   text_color=TEXT)
        self.tabs.set("Rack map")   # switch to the Rack map tab so the highlighted tile is visible

    def _clear_find(self):
        self.find_entry.delete(0, "end")   # wipe the search box
        self.find_code()   # run find_code() with an empty query to remove the highlight

    # ============================================================ settings
    def on_close(self):
        # Save preferences to disk and shut everything down cleanly when the window is closed
        data = {"layout": self._layout_key(),
                "orientation": self.orient_var.get(),
                "speed": self.speed_var.get(),
                "csv": self.csv_var.get()}
        if self.settings.get("side_camera"):
            data["side_camera"] = self.settings["side_camera"]   # preserve the saved camera serial number
        save_settings(data)   # write to ~/.dm_scanner.json
        if self.side is not None and self.side.alive():
            self.side.close()   # stop the side scanner's background thread before exiting
        self.cancel_flag.set()   # tell the decode worker to stop (it checks this flag between items)
        self.root.destroy()      # destroy the window and end the mainloop

    # ============================================================ export
    def _default_name(self, it):
        # Build a default filename like "rack42_2026-01-15_09-32-11.csv"
        stem = os.path.splitext(it.name)[0]   # strip the image extension from the photo filename
        if it.result is not None and it.result.rack_id:
            # If a rack ID was read, use that as the stem (strip non-filesystem-safe characters)
            stem = "".join(ch for ch in it.result.rack_id
                           if ch.isalnum() or ch in "-_") or stem
        return f"{stem}_{datetime.datetime.now():%Y-%m-%d_%H-%M-%S}.csv"

    def _warn_unresolved(self, res):
        # Return the count of wells that are still unresolved (NOREAD or DUPLICATE)
        c = res.counts()
        return c[dm.NOREAD] + c[dm.DUPLICATE]

    def export_current(self):
        it = self.current
        if not it or not it.result:
            self.prog_text.configure(text="Nothing to export yet")
            return
        todo = dm.unresolved(it.result)   # check whether there are any wells that still need fixing
        if todo:
            names = ", ".join(w.label for w in todo[:8]) + \
                (" …" if len(todo) > 8 else "")   # list up to 8 problem wells by name
            # Ask the user whether to export anyway — they might have intentionally left some unresolved
            if not messagebox.askyesno(
                    "Unresolved wells",
                    f"{len(todo)} well(s) still need checking: {names}\n\n"
                    "Export anyway?", parent=self.root):
                return   # user said no — go back and fix the wells first
        path = filedialog.asksaveasfilename(
            defaultextension=".csv", initialfile=self._default_name(it),
            initialdir=os.path.dirname(it.path), filetypes=[("CSV", "*.csv")])
        if not path:
            return   # user cancelled the save dialog
        save_csv(it.result, path, **self._csv_opts())   # write the CSV to the chosen path
        n = self._warn_unresolved(it.result)
        self.prog_text.configure(
            text=f"Saved {os.path.basename(path)}" +
                 (f"  ·  ⚠ {n} well(s) unresolved" if n else ""))  # append a warning if unresolved wells are still present

    def export_all(self):
        done = [i for i in self.items if i.result]   # only export photos that have finished scanning
        if not done:
            self.prog_text.configure(text="Nothing to export yet")
            return
        folder = filedialog.askdirectory(title="Save all CSV files to…")
        if not folder:
            return   # user cancelled the folder picker
        for it in done:
            save_csv(it.result, os.path.join(folder, self._default_name(it)),
                     **self._csv_opts())   # save one CSV per photo into the chosen folder
        self.prog_text.configure(text=f"Saved {len(done)} CSV files")

    def copy_current(self):
        if not self.current or not self.current.result:
            return
        self.root.clipboard_clear()   # clear whatever was in the clipboard before
        self.root.clipboard_append(to_text(self.current.result, **self._csv_opts()))  # put the tab-separated table on the clipboard
        self.prog_text.configure(text="Copied, paste straight into Excel")


if __name__ == "__main__":
    ctk.set_appearance_mode("dark")   # force dark mode regardless of the OS setting
    root = Window()   # create the main window (with or without DnD support depending on what's installed)
    App(root)         # wire up all the widgets and start the event loop
    root.mainloop()   # hand control to tkinter — this call blocks until the window is closed
