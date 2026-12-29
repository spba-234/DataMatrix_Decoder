"""
DM Scanner - desktop app for decoding SBS racks of Data Matrix tubes.

Run:  python TkinterUI.py
Drop one or more rack photos (or a folder) on the window, or press Ctrl+O.
Every photo is scanned in the background, so the window never freezes.
Click a well on the rack map to type or hand-scan a code that could not be read.
"""
import datetime
import json
import os
import queue
import threading

import customtkinter as ctk
from tkinter import filedialog, messagebox
from PIL import Image
import cv2 as cv

import DataMatrix_Decode as dm
from CSV import rows_for, save_csv, to_text

try:
    from tkinterdnd2 import DND_FILES, TkinterDnD
    HAS_DND = True
except ImportError:          # app still works, just without drag and drop
    HAS_DND = False

IMAGE_EXT = (".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff", ".webp")

# ---------------------------------------------------------------- theme
BG = "#16181d"
PANEL = "#1f2229"
PANEL_2 = "#272b34"
BORDER = "#343a46"
TEXT = "#e9ecf1"
MUTED = "#8b93a3"
ACCENT = "#4f8cff"
ACCENT_HOVER = "#3d74dc"

STATUS_COLOR = {          # tile fill, text colour
    dm.OK: ("#2f9e5b", "#ffffff"),
    dm.MANUAL: ("#3d7be0", "#ffffff"),
    dm.NOREAD: ("#d64545", "#ffffff"),
    dm.DUPLICATE: ("#e8862a", "#ffffff"),
    dm.CHECK: ("#d9b52b", "#1b1b1b"),
    dm.EMPTY: ("#2a2e37", "#5f6776"),
}
STATUS_NAME = {
    dm.OK: "Read", dm.MANUAL: "Manual", dm.NOREAD: "No read",
    dm.DUPLICATE: "Duplicate", dm.CHECK: "Check", dm.EMPTY: "Empty",
}
LAYOUT_NAMES = {
    "96": "96 wells (8 × 12)", "48": "48 wells (6 × 8)", "24": "24 wells (4 × 6)",
    "12": "12 wells (3 × 4)", "6": "6 wells (2 × 3)", "384": "384 wells (16 × 24)",
}
FONT = "Segoe UI"
MONO = "Consolas"


if HAS_DND:
    class Window(ctk.CTk, TkinterDnD.DnDWrapper):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            self.TkdndVersion = TkinterDnD._require(self)
else:
    class Window(ctk.CTk):
        pass


SETTINGS_FILE = os.path.join(os.path.expanduser("~"), ".dm_scanner.json")


def load_settings():
    try:
        with open(SETTINGS_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_settings(data):
    try:
        with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=1)
    except OSError:
        pass


class WellDialog(ctk.CTkToplevel):
    """
    Close-up of one well with a box to type or hand-scan its code.
    Enter saves, Esc cancels. A handheld scanner types the code and presses
    Enter by itself, so fixing a well is: look, scan, done.
    value afterwards: None = cancelled, "" = mark empty, else the code.
    """

    def __init__(self, master, res, well, fonts, step_text=""):
        super().__init__(master)
        self.value = None
        self.title(f"Well {well.label}")
        self.configure(fg_color=PANEL)
        self.resizable(False, False)
        self.transient(master)
        f, f_small, f_h, f_mono = fonts

        pil = Image.fromarray(dm.well_crop(res, well, 300))
        self._img = ctk.CTkImage(light_image=pil, dark_image=pil, size=(300, 300))
        ctk.CTkLabel(self, image=self._img, text="").pack(padx=20, pady=(20, 10))

        fill, _ = STATUS_COLOR[well.status]
        head = ctk.CTkFrame(self, fg_color="transparent")
        head.pack(fill="x", padx=20)
        ctk.CTkLabel(head, text=well.label, font=ctk.CTkFont(FONT, 20, "bold"),
                     text_color=TEXT).pack(side="left")
        ctk.CTkLabel(head, text=f"  ●  {STATUS_NAME[well.status]}", font=f,
                     text_color=fill).pack(side="left")
        if step_text:
            ctk.CTkLabel(head, text=step_text, font=f_small,
                         text_color=MUTED).pack(side="right")

        self.entry = ctk.CTkEntry(self, width=300, height=40, font=f_mono,
                                  placeholder_text="Scan or type the code",
                                  fg_color=PANEL_2, border_color=BORDER,
                                  text_color=TEXT)
        self.entry.pack(padx=20, pady=(12, 4))
        if well.text:
            self.entry.insert(0, well.text)
        ctk.CTkLabel(self, text="Enter saves  ·  Esc cancels", font=f_small,
                     text_color=MUTED).pack()

        btns = ctk.CTkFrame(self, fg_color="transparent")
        btns.pack(fill="x", padx=20, pady=(12, 20))
        ctk.CTkButton(btns, text="Mark empty", width=96, height=36, font=f,
                      fg_color=PANEL_2, hover_color=BORDER, text_color=TEXT,
                      command=lambda: self._finish("")).pack(side="left")
        ctk.CTkButton(btns, text="Save", width=96, height=36, font=f_h,
                      fg_color=ACCENT, hover_color=ACCENT_HOVER,
                      command=self._save).pack(side="right")
        ctk.CTkButton(btns, text="Cancel", width=80, height=36, font=f,
                      fg_color="transparent", hover_color=PANEL_2,
                      text_color=MUTED, command=self.destroy).pack(side="right",
                                                                   padx=8)
        self.bind("<Return>", lambda e: self._save())
        self.bind("<Escape>", lambda e: self.destroy())
        self.after(80, self._grab)

    def _grab(self):
        try:
            self.lift()
            self.grab_set()
            self.entry.focus_force()
            self.entry.select_range(0, "end")
        except Exception:   # window not viewable yet on some systems
            self.after(80, self._grab)

    def _save(self):
        text = self.entry.get().strip()
        if text:
            self._finish(text)

    def _finish(self, value):
        self.value = value
        self.destroy()


class ScanItem:
    def __init__(self, path):
        self.path = path
        self.name = os.path.basename(path)
        self.result = None          # dm.RackResult
        self.opts = {}              # settings used for this scan
        self.state = "waiting"      # waiting / scanning / done / error
        self.error = ""
        self.row_button = None


class App:
    def __init__(self, root):
        self.root = root
        root.title("DM Scanner")
        root.geometry("1320x840")
        root.minsize(1100, 700)
        root.configure(fg_color=BG)

        self.settings = load_settings()
        self.items = []
        self.current = None
        self.events = queue.Queue()
        self.cancel_flag = threading.Event()
        self.worker = None
        self.pending = []
        self.tiles = {}
        self.photo_ctk = None
        self._resize_job = None

        self.f_title = ctk.CTkFont(FONT, 22, "bold")
        self.f_h = ctk.CTkFont(FONT, 13, "bold")
        self.f = ctk.CTkFont(FONT, 12)
        self.f_small = ctk.CTkFont(FONT, 11)
        self.f_mono = ctk.CTkFont(MONO, 12)

        root.grid_columnconfigure(1, weight=1)
        root.grid_rowconfigure(0, weight=1)
        self._build_sidebar()
        self._build_main()
        self._build_tiles(self._layout_key())

        root.protocol("WM_DELETE_WINDOW", self.on_close)
        root.bind("<Control-o>", lambda e: self.browse())
        root.bind("<Control-f>", lambda e: self.find_entry.focus_set())
        root.bind("<Control-s>", lambda e: self.export_current())
        root.bind("<Control-t>", lambda e: self.take_photo())
        root.bind("<Control-l>", lambda e: self.open_preview())
        if HAS_DND:
            root.drop_target_register(DND_FILES)
            root.dnd_bind("<<Drop>>", self.on_drop)
        root.after(60, self.poll)

    # ============================================================ layout
    def _section(self, parent, text):
        ctk.CTkLabel(parent, text=text.upper(), font=self.f_small,
                     text_color=MUTED, anchor="w").pack(fill="x", padx=18, pady=(14, 4))

    def _build_sidebar(self):
        sb = ctk.CTkFrame(self.root, width=310, fg_color=PANEL, corner_radius=0)
        sb.grid(row=0, column=0, sticky="nsw")
        sb.grid_propagate(False)
        sb.pack_propagate(False)

        head = ctk.CTkFrame(sb, fg_color="transparent")
        head.pack(fill="x", padx=18, pady=(20, 2))
        ctk.CTkLabel(head, text="DM Scanner", font=self.f_title,
                     text_color=TEXT, anchor="w").pack(fill="x")
        ctk.CTkLabel(head, text="SBS rack · Data Matrix decoder", font=self.f_small,
                     text_color=MUTED, anchor="w").pack(fill="x")

        # drop zone
        self.drop = ctk.CTkFrame(sb, height=110, fg_color=PANEL_2, corner_radius=12,
                                 border_width=2, border_color=BORDER)
        self.drop.pack(fill="x", padx=18, pady=(18, 4))
        self.drop.pack_propagate(False)
        dz1 = ctk.CTkLabel(self.drop, text="⬇", font=ctk.CTkFont(FONT, 26),
                           text_color=ACCENT)
        dz1.pack(pady=(14, 0))
        hint = "Drop rack photos or a folder" if HAS_DND else "Click to add rack photos"
        dz2 = ctk.CTkLabel(self.drop, text=f"{hint}\nor click to browse  ·  Ctrl+O",
                           font=self.f_small, text_color=MUTED)
        dz2.pack()
        for w in (self.drop, dz1, dz2):
            w.bind("<Button-1>", lambda e: self.browse())
            w.bind("<Enter>", lambda e: self.drop.configure(border_color=ACCENT))
            w.bind("<Leave>", lambda e: self.drop.configure(border_color=BORDER))

        # USB camera (ESP32 + OV5640, firmware/esp32_camera)
        cam_row = ctk.CTkFrame(sb, fg_color="transparent")
        cam_row.pack(fill="x", padx=18, pady=(6, 0))
        cam_row.grid_columnconfigure((0, 1), weight=1, uniform="cam")
        self.cam_btn = ctk.CTkButton(cam_row, text="📷 Take photo", height=36,
                                     font=self.f, fg_color=PANEL_2, hover_color=BORDER,
                                     text_color=TEXT, command=self.take_photo)
        self.cam_btn.grid(row=0, column=0, sticky="ew", padx=(0, 4))
        ctk.CTkButton(cam_row, text="👁 Live preview", height=36, font=self.f,
                      fg_color=PANEL_2, hover_color=BORDER, text_color=TEXT,
                      command=self.open_preview).grid(row=0, column=1, sticky="ew",
                                                      padx=(4, 0))
        ctk.CTkButton(cam_row, text="🏷 Side barcode (rack ID)", height=32, font=self.f,
                      fg_color=PANEL_2, hover_color=BORDER, text_color=TEXT,
                      command=self.open_side).grid(row=1, column=0, columnspan=2,
                                                   sticky="ew", pady=(6, 0))
        self.preview = None
        self.side = None
        self.side_rack_id = None
        self.cam_text = ctk.CTkLabel(sb, text="USB camera  ·  Ctrl+T photo, Ctrl+L preview",
                                     font=self.f_small, text_color=MUTED, anchor="w",
                                     justify="left", wraplength=270)
        self.cam_text.pack(fill="x", padx=18)

        # settings
        self._section(sb, "Rack format")
        self.layout_var = ctk.StringVar(
            value=LAYOUT_NAMES.get(self.settings.get("layout"), LAYOUT_NAMES["96"]))
        ctk.CTkOptionMenu(sb, values=list(LAYOUT_NAMES.values()),
                          variable=self.layout_var, font=self.f, dropdown_font=self.f,
                          fg_color=PANEL_2, button_color=PANEL_2,
                          button_hover_color=BORDER, text_color=TEXT,
                          command=lambda v: self._on_layout()).pack(fill="x", padx=18)

        self._section(sb, "Orientation")
        self.orient_var = ctk.StringVar(
            value=self.settings.get("orientation", "A1 top-left"))
        ctk.CTkSegmentedButton(sb, values=["A1 top-left", "Rotated 180°"],
                               variable=self.orient_var, font=self.f,
                               selected_color=ACCENT, selected_hover_color=ACCENT_HOVER
                               ).pack(fill="x", padx=18)

        self._section(sb, "Accuracy vs speed")
        speed = self.settings.get("speed", "Balanced")
        self.speed_var = ctk.StringVar(
            value=speed if speed in dm.SPEED_PRESETS else "Balanced")
        ctk.CTkSegmentedButton(sb, values=list(dm.SPEED_PRESETS), font=self.f,
                               variable=self.speed_var, selected_color=ACCENT,
                               selected_hover_color=ACCENT_HOVER).pack(fill="x", padx=18)
        self.speed_hint = ctk.CTkLabel(sb, text="", font=self.f_small,
                                       text_color=MUTED, anchor="w")
        self.speed_hint.pack(fill="x", padx=18, pady=(2, 0))
        self.speed_var.trace_add("write", lambda *a: (self._speed_hint(),
                                                       self._settings_changed()))
        self.orient_var.trace_add("write", lambda *a: self._settings_changed())
        self._speed_hint()

        # scan buttons
        btns = ctk.CTkFrame(sb, fg_color="transparent")
        btns.pack(fill="x", padx=18, pady=(16, 4))
        btns.grid_columnconfigure(0, weight=1)
        self.scan_btn = ctk.CTkButton(btns, text="Scan", height=40, font=self.f_h,
                                      fg_color=ACCENT, hover_color=ACCENT_HOVER,
                                      command=self.rescan)
        self.scan_btn.grid(row=0, column=0, sticky="ew")
        self.cancel_btn = ctk.CTkButton(btns, text="Stop", width=70, height=40,
                                        font=self.f, fg_color=PANEL_2,
                                        hover_color=BORDER, command=self.cancel,
                                        state="disabled")
        self.cancel_btn.grid(row=0, column=1, padx=(8, 0))

        self.progress = ctk.CTkProgressBar(sb, height=6, progress_color=ACCENT,
                                           fg_color=PANEL_2)
        self.progress.pack(fill="x", padx=18, pady=(8, 2))
        self.progress.set(0)
        self.prog_text = ctk.CTkLabel(sb, text="Ready", font=self.f_small,
                                      text_color=MUTED, anchor="w")
        self.prog_text.pack(fill="x", padx=18)

        # queue
        self._section(sb, "Photos")
        self.queue_frame = ctk.CTkScrollableFrame(sb, fg_color="transparent")
        self.queue_frame.pack(fill="both", expand=True, padx=8, pady=(0, 6))
        self.empty_queue = ctk.CTkLabel(self.queue_frame, text="No photos yet",
                                        font=self.f_small, text_color=MUTED)
        self.empty_queue.pack(pady=12)
        clear = ctk.CTkButton(sb, text="Clear list", height=28, font=self.f_small,
                              fg_color="transparent", hover_color=PANEL_2,
                              text_color=MUTED, command=self.clear_queue)
        clear.pack(fill="x", padx=18, pady=(0, 14))

    def _build_main(self):
        main = ctk.CTkFrame(self.root, fg_color=BG, corner_radius=0)
        main.grid(row=0, column=1, sticky="nsew", padx=20, pady=16)
        main.grid_columnconfigure(0, weight=1)
        main.grid_rowconfigure(2, weight=1)

        # header: file name + stat chips
        head = ctk.CTkFrame(main, fg_color="transparent")
        head.grid(row=0, column=0, sticky="ew")
        head.grid_columnconfigure(0, weight=1)
        self.file_label = ctk.CTkLabel(head, text="No photo selected",
                                       font=ctk.CTkFont(FONT, 18, "bold"),
                                       text_color=TEXT, anchor="w")
        self.file_label.grid(row=0, column=0, sticky="w")
        self.msg_label = ctk.CTkLabel(head, text="", font=self.f_small,
                                      text_color="#e8a33d", anchor="w", justify="left")
        self.msg_label.grid(row=1, column=0, sticky="w")
        chips = ctk.CTkFrame(head, fg_color="transparent")
        chips.grid(row=0, column=1, rowspan=2, sticky="e")
        self.chips = {}
        for key, name in (("read", "Read"), (dm.NOREAD, "No read"),
                          ("flag", "To check"), (dm.EMPTY, "Empty"), ("time", "Time")):
            chip = ctk.CTkFrame(chips, fg_color=PANEL, corner_radius=10)
            chip.pack(side="left", padx=4)
            val = ctk.CTkLabel(chip, text="–", font=ctk.CTkFont(FONT, 18, "bold"),
                               text_color=TEXT)
            val.pack(padx=14, pady=(6, 0))
            ctk.CTkLabel(chip, text=name, font=self.f_small,
                         text_color=MUTED).pack(padx=14, pady=(0, 6))
            self.chips[key] = val

        # legend
        leg = ctk.CTkFrame(main, fg_color="transparent")
        leg.grid(row=1, column=0, sticky="w", pady=(10, 4))
        for st in (dm.OK, dm.MANUAL, dm.NOREAD, dm.DUPLICATE, dm.CHECK, dm.EMPTY):
            ctk.CTkLabel(leg, text="●", text_color=STATUS_COLOR[st][0],
                         font=ctk.CTkFont(FONT, 14)).pack(side="left", padx=(0, 3))
            ctk.CTkLabel(leg, text=STATUS_NAME[st], font=self.f_small,
                         text_color=MUTED).pack(side="left", padx=(0, 14))

        # tabs
        self.tabs = ctk.CTkTabview(main, fg_color=PANEL, corner_radius=14,
                                   segmented_button_selected_color=ACCENT,
                                   segmented_button_selected_hover_color=ACCENT_HOVER)
        self.tabs.grid(row=2, column=0, sticky="nsew")
        self.tab_map = self.tabs.add("Rack map")
        self.tab_photo = self.tabs.add("Photo")
        self.tab_table = self.tabs.add("Table")

        tools = ctk.CTkFrame(self.tab_map, fg_color="transparent")
        tools.pack(fill="x", padx=6, pady=(4, 0))
        self.find_entry = ctk.CTkEntry(tools, width=240, height=32, font=self.f,
                                       placeholder_text="Find a code  (Ctrl+F)",
                                       fg_color=PANEL_2, border_color=BORDER,
                                       text_color=TEXT)
        self.find_entry.pack(side="left")
        self.find_entry.bind("<KeyRelease>", lambda e: self.find_code())
        self.find_entry.bind("<Escape>", lambda e: self._clear_find())
        self.find_result = ctk.CTkLabel(tools, text="", font=self.f_small,
                                        text_color=MUTED)
        self.find_result.pack(side="left", padx=10)
        self.fix_btn = ctk.CTkButton(tools, text="Fix unresolved", width=140,
                                     height=32, font=self.f_h,
                                     fg_color=STATUS_COLOR[dm.NOREAD][0],
                                     hover_color="#b83a3a",
                                     command=self.fix_unresolved)
        self.highlight = None

        self.map_frame = ctk.CTkFrame(self.tab_map, fg_color="transparent")
        self.map_frame.pack(fill="both", expand=True, padx=6, pady=6)
        self.detail = ctk.CTkLabel(self.tab_map, text="Click a well to type or "
                                   "hand-scan its code.", font=self.f_small,
                                   text_color=MUTED, anchor="w")
        self.detail.pack(fill="x", padx=10, pady=(0, 4))

        self.photo_label = ctk.CTkLabel(self.tab_photo, text="Scan a photo to see "
                                        "the detected codes", text_color=MUTED,
                                        font=self.f)
        self.photo_label.pack(fill="both", expand=True)
        self.tab_photo.bind("<Configure>", self._on_photo_resize)

        self.table = ctk.CTkTextbox(self.tab_table, font=self.f_mono, fg_color=PANEL_2,
                                    text_color=TEXT, wrap="none")
        self.table.pack(fill="both", expand=True, padx=6, pady=6)

        # export bar
        bar = ctk.CTkFrame(main, fg_color="transparent")
        bar.grid(row=3, column=0, sticky="ew", pady=(12, 0))
        ctk.CTkLabel(bar, text="CSV layout", font=self.f_small,
                     text_color=MUTED).pack(side="left", padx=(2, 8))
        self.csv_var = ctk.StringVar(value=self.settings.get("csv", "Grid"))
        ctk.CTkSegmentedButton(bar, values=["Grid", "List A1→A12", "List A1→H1"],
                               variable=self.csv_var, font=self.f,
                               selected_color=ACCENT, selected_hover_color=ACCENT_HOVER,
                               command=lambda v: self._fill_table()).pack(side="left")
        ctk.CTkButton(bar, text="Export all…", width=110, height=36, font=self.f,
                      fg_color=PANEL, hover_color=PANEL_2,
                      command=self.export_all).pack(side="right")
        ctk.CTkButton(bar, text="Export CSV", width=120, height=36, font=self.f_h,
                      fg_color=ACCENT, hover_color=ACCENT_HOVER,
                      command=self.export_current).pack(side="right", padx=8)
        ctk.CTkButton(bar, text="Copy", width=80, height=36, font=self.f,
                      fg_color=PANEL, hover_color=PANEL_2,
                      command=self.copy_current).pack(side="right")

    def _build_tiles(self, layout):
        for w in self.map_frame.winfo_children():
            w.destroy()
        self.tiles = {}
        rows, cols = dm.LAYOUTS[layout]
        small = cols > 12
        hfont = ctk.CTkFont(FONT, 9 if small else 11)
        f = ctk.CTkFont(MONO, 8 if small else 11, "bold")
        self.map_frame.grid_columnconfigure(0, weight=0)
        for c in range(cols):
            self.map_frame.grid_columnconfigure(c + 1, weight=1, uniform="col")
            ctk.CTkLabel(self.map_frame, text=str(c + 1), font=hfont,
                         text_color=MUTED).grid(row=0, column=c + 1)
        for r in range(rows):
            self.map_frame.grid_rowconfigure(r + 1, weight=1, uniform="row")
            ctk.CTkLabel(self.map_frame, text=dm.ROW_LETTERS[r], font=hfont,
                         text_color=MUTED, width=20).grid(row=r + 1, column=0)
            for c in range(cols):
                fill, fg = STATUS_COLOR[dm.EMPTY]
                t = ctk.CTkButton(self.map_frame, text="", font=f, fg_color=fill,
                                  text_color=fg, hover_color=BORDER,
                                  corner_radius=6 if small else 10, border_width=0,
                                  width=10, height=10,
                                  command=lambda r=r, c=c: self.edit_well(r, c))
                t.grid(row=r + 1, column=c + 1, sticky="nsew",
                       padx=1 if small else 3, pady=1 if small else 3)
                t.bind("<Enter>", lambda e, r=r, c=c: self._hover(r, c))
                self.tiles[(r, c)] = t
        self._tile_layout = layout

    # ============================================================ helpers
    def _layout_key(self):
        name = self.layout_var.get()
        return next(k for k, v in LAYOUT_NAMES.items() if v == name)

    def _on_layout(self):
        if self.current is None or self.current.result is None:
            self._build_tiles(self._layout_key())
        self._settings_changed()

    def _settings_changed(self):
        it = self.current
        if it is not None and it.result is not None and it.opts != self._current_opts():
            self.prog_text.configure(text="Settings changed: press Scan to apply")

    def _speed_hint(self):
        per, total = dm.SPEED_PRESETS[self.speed_var.get()]
        self.speed_hint.configure(
            text=f"Hard codes: up to {per:g} s each, {total:g} s per photo")

    def _set_busy(self, busy):
        self.scan_btn.configure(state="disabled" if busy else "normal")
        self.cancel_btn.configure(state="normal" if busy else "disabled")

    # ============================================================ adding photos
    def browse(self):
        paths = filedialog.askopenfilenames(
            title="Choose rack photos",
            filetypes=[("Images", " ".join("*" + e for e in IMAGE_EXT)),
                       ("All files", "*.*")])
        if paths:
            self.add_paths(paths)

    def take_photo(self):
        """Take a photo with the USB camera, then scan it like a dropped file."""
        if self.preview is not None and self.preview.alive():
            self.preview.take_photo()       # the preview owns the serial port
            return
        if str(self.cam_btn.cget("state")) == "disabled":
            return      # already taking one
        self.cam_btn.configure(state="disabled")
        self.cam_text.configure(text="Connecting to camera…", text_color=MUTED)
        threading.Thread(target=self._capture_work, daemon=True).start()

    def open_preview(self):
        """Live camera view for aiming and focusing; its photos get scanned."""
        if self.preview is not None and self.preview.alive():
            self.preview.lift()
            self.preview.focus_force()
            return
        if str(self.cam_btn.cget("state")) == "disabled":
            self.cam_text.configure(text="Wait for the current photo to finish")
            return
        try:
            from camera_preview import PreviewWindow
        except ImportError as e:
            self.cam_text.configure(text=f"Camera support missing ({e.name}). "
                                    "Run: pip install -r requirements.txt",
                                    text_color="#e8a33d")
            return

        def photo_taken(path):
            self.cam_text.configure(text=f"Saved {os.path.basename(path)}",
                                    text_color=MUTED)
            self.add_paths([path], show_when_done=True)

        def status(text):
            self.cam_text.configure(text=text, text_color="#e8a33d")
        self.preview = PreviewWindow(self.root, on_photo=photo_taken,
                                     on_status=status, font=FONT)

    def open_side(self):
        """Side camera: reads the rack's side barcode by itself whenever a tray
        is put in. Its rack ID names the camera photos taken while it's in."""
        if self.side is not None and self.side.alive():
            self.side.lift()
            return
        try:
            from side_scanner import SideWindow
        except ImportError as e:
            self.cam_text.configure(text=f"Side scanner missing ({e.name})",
                                    text_color="#e8a33d")
            return

        def tray(rack_id):
            self.side_rack_id = rack_id
            if rack_id:
                self.cam_text.configure(text=f"Tray in: rack {rack_id}", text_color=MUTED)

        def camera(serial):
            self.settings["side_camera"] = serial
        self.side = SideWindow(self.root, serial=self.settings.get("side_camera"),
                               on_tray=tray, on_camera=camera, font=FONT)

    def _capture_work(self):
        """Background thread: never touches widgets, only posts events."""
        try:
            import esp_camera
        except ImportError as e:
            self.events.put(("cam_done", None, f"Camera support missing ({e.name}). "
                             "Run: pip install -r requirements.txt"))
            return
        last = [-1]

        def prog(frac):
            pct = int(frac * 100)
            if pct // 5 != last[0]:
                last[0] = pct // 5
                self.events.put(("cam", f"Receiving photo… {pct}%"))
        try:
            self.events.put(("cam", "Taking photo…"))
            path = esp_camera.capture_to_file(progress=prog,
                                              log=lambda t: self.events.put(("cam", t)))
            self.events.put(("cam_done", path, None))
        except Exception as e:
            self.events.put(("cam_done", None, f"Camera: {e}"))

    def on_drop(self, event):
        self.add_paths(self.root.tk.splitlist(event.data))

    def add_paths(self, paths, show_when_done=False):
        """Queue photos for scanning. show_when_done: open each one's result as
        soon as it is scanned (camera photos), even if another photo is on screen."""
        files = []
        for p in paths:
            if os.path.isdir(p):
                for n in sorted(os.listdir(p)):
                    if n.lower().endswith(IMAGE_EXT):
                        files.append(os.path.join(p, n))
            elif p.lower().endswith(IMAGE_EXT):
                files.append(p)
        if not files:
            self.prog_text.configure(text="No image files in that drop")
            return
        known = {it.path for it in self.items}
        new = [ScanItem(p) for p in files if p not in known]
        for it in new:
            it.show_when_done = show_when_done
            # camera photo: remember the tray the side camera saw at that moment
            it.rack_hint = self.side_rack_id if show_when_done else None
            self.items.append(it)
            self._add_row(it)
        self.start_worker(new)

    def _add_row(self, it):
        self.empty_queue.pack_forget()
        b = ctk.CTkButton(self.queue_frame, text="", anchor="w", height=46,
                          font=self.f_small, fg_color=PANEL_2, hover_color=BORDER,
                          text_color=TEXT, corner_radius=8,
                          command=lambda it=it: self.show(it))
        b.pack(fill="x", padx=4, pady=3)
        it.row_button = b
        self._update_row(it)

    def _update_row(self, it):
        if it.state == "done":
            c = it.result.counts()
            bad = c[dm.NOREAD] + c[dm.DUPLICATE] + c[dm.CHECK]
            dot = "✓" if bad == 0 else "!"
            sub = f"{c[dm.OK] + c[dm.MANUAL] + c[dm.CHECK] + c[dm.DUPLICATE]} read"
            if bad:
                sub += f" · {bad} need attention"
        elif it.state == "error":
            dot, sub = "×", it.error[:40]
        elif it.state == "scanning":
            dot, sub = "…", "scanning…"
        else:
            dot, sub = "○", "waiting"
        name = it.name if len(it.name) < 30 else it.name[:27] + "…"
        it.row_button.configure(text=f"{dot}  {name}\n      {sub}")
        sel = it is self.current
        it.row_button.configure(border_width=2 if sel else 0, border_color=ACCENT)

    def clear_queue(self):
        if self.worker and self.worker.is_alive():
            self.prog_text.configure(text="Stop the scan before clearing the list")
            return
        for it in self.items:
            it.row_button.destroy()
        self.items, self.current = [], None
        self.empty_queue.pack(pady=12)
        self.show(None)

    # ============================================================ scanning
    def rescan(self):
        if not self.items:
            self.browse()
            return
        targets = [self.current] if self.current else self.items
        for it in targets:
            it.state, it.result = "waiting", None
            self._update_row(it)
        self.start_worker(targets)

    def _current_opts(self):
        return dict(layout=self._layout_key(), speed=self.speed_var.get(),
                    rotate180=self.orient_var.get() != "A1 top-left")

    def start_worker(self, items):
        opts = self._current_opts()
        for it in items:
            it.opts = opts          # settings at the moment it was queued
            if it not in self.pending:
                self.pending.append(it)
        if self.worker and self.worker.is_alive():
            return      # the running worker picks them up
        self.cancel_flag.clear()
        self.worker = threading.Thread(target=self._work, daemon=True)
        self._set_busy(True)
        self.worker.start()

    def _work(self):
        """Background thread: never touches widgets, only posts events."""
        while self.pending and not self.cancel_flag.is_set():
            it = self.pending.pop(0)
            self.events.put(("state", it, "scanning"))

            def prog(frac, text, it=it):
                self.events.put(("progress", it, frac, text))
            try:
                it.result = dm.decode_rack(it.path, progress=prog,
                                           cancel=self.cancel_flag.is_set,
                                           **it.opts)
                self.events.put(("state", it, "done"))
            except Exception as e:  # keep going with the next photo
                it.error = str(e)
                self.events.put(("state", it, "error"))
        self.events.put(("finished",))

    def cancel(self):
        self.cancel_flag.set()
        self.prog_text.configure(text="Stopping…")

    def poll(self):
        try:
            while True:
                ev = self.events.get_nowait()
                kind = ev[0]
                if kind == "progress":
                    _, it, frac, text = ev
                    self.progress.set(frac)
                    self.prog_text.configure(text=f"{it.name}: {text}")
                elif kind == "state":
                    _, it, state = ev
                    it.state = state
                    if state == "done" and it.result is not None and \
                            not it.result.rack_id and getattr(it, "rack_hint", None):
                        it.result.rack_id = it.rack_hint
                    self._update_row(it)
                    if state == "done" and (self.current is None or
                                            self.current is it or
                                            getattr(it, "show_when_done", False) or
                                            self.current.result is None):
                        self.show(it)
                    elif state == "error":
                        self.prog_text.configure(text=f"{it.name}: {it.error}")
                elif kind == "cam":
                    self.cam_text.configure(text=ev[1], text_color=MUTED)
                elif kind == "cam_done":
                    path, err = ev[1], ev[2]
                    self.cam_btn.configure(state="normal")
                    if err:
                        self.cam_text.configure(text=err, text_color="#e8a33d")
                    else:
                        self.cam_text.configure(
                            text=f"Saved {os.path.basename(path)}", text_color=MUTED)
                        self.add_paths([path], show_when_done=True)
                elif kind == "finished":
                    if self.pending and not self.cancel_flag.is_set():
                        self.start_worker([])   # photos added at the last moment
                        continue
                    self._set_busy(False)
                    done = sum(1 for i in self.items if i.state == "done")
                    self.progress.set(1 if done else 0)
                    self.prog_text.configure(
                        text="Stopped" if self.cancel_flag.is_set()
                        else f"Done · {done} photo{'s' if done != 1 else ''} scanned")
        except queue.Empty:
            pass
        self.root.after(60, self.poll)

    # ============================================================ showing results
    def show(self, it):
        prev, self.current = self.current, it
        for x in (prev, it):
            if x is not None and x.row_button is not None:
                self._update_row(x)
        res = it.result if it else None
        if res is None:
            self.file_label.configure(text=it.name if it else "No photo selected")
            self.msg_label.configure(
                text=f"Could not scan: {it.error}" if it and it.state == "error" else "")
            for v in self.chips.values():
                v.configure(text="–")
            self._build_tiles(self._layout_key())
            self.photo_label.configure(image=None, text="Scan a photo to see "
                                       "the detected codes")
            self.photo_ctk = None
            self.table.delete("1.0", "end")
            return
        layout = next(k for k, v in dm.LAYOUTS.items() if v == (res.rows, res.cols))
        if layout != getattr(self, "_tile_layout", None):
            self._build_tiles(layout)
        self.file_label.configure(
            text=it.name + (f"   ·   Rack {res.rack_id}" if res.rack_id else ""))
        self.msg_label.configure(text=res.message)
        self._refresh_result()
        self._show_photo()

    def _refresh_result(self):
        res = self.current.result
        c = res.counts()
        self.chips["read"].configure(text=str(c[dm.OK] + c[dm.MANUAL]))
        self.chips[dm.NOREAD].configure(
            text=str(c[dm.NOREAD]),
            text_color=STATUS_COLOR[dm.NOREAD][0] if c[dm.NOREAD] else TEXT)
        flag = c[dm.DUPLICATE] + c[dm.CHECK]
        self.chips["flag"].configure(
            text=str(flag), text_color=STATUS_COLOR[dm.DUPLICATE][0] if flag else TEXT)
        self.chips[dm.EMPTY].configure(text=str(c[dm.EMPTY]))
        self.chips["time"].configure(text=f"{res.seconds:.1f}s")
        small = res.cols > 12
        for w in res.wells:
            fill, fg = STATUS_COLOR[w.status]
            if w.text:
                short = w.text if len(w.text) <= (6 if small else 10) else \
                    "…" + w.text[-(5 if small else 7):]
                label = short if small else f"{w.label}\n{short}"
            elif w.status == dm.NOREAD:
                label = "?" if small else f"{w.label}\nno read"
            else:
                label = "" if small else w.label
            self.tiles[(w.row, w.col)].configure(text=label, fg_color=fill,
                                                 text_color=fg)
        self._fill_table()
        self._update_row(self.current)
        n = len(dm.unresolved(res))
        if n:
            self.fix_btn.configure(text=f"Fix {n} unresolved")
            self.fix_btn.pack(side="right")
        else:
            self.fix_btn.pack_forget()
        self.find_code()

    def _hover(self, r, c):
        if not self.current or not self.current.result:
            return
        w = self.current.result.well(r, c)
        txt = w.text or "—"
        self.detail.configure(
            text=f"{w.label}   {txt}   ·   {STATUS_NAME[w.status]}"
                 f"{'  (needed a retry)' if w.retried and w.text else ''}"
                 "   ·   click to edit")

    def _csv_opts(self):
        v = self.csv_var.get()
        if v == "Grid":
            return dict(layout="grid")
        return dict(layout="list", order="row" if "A12" in v else "col")

    def _fill_table(self):
        self.table.delete("1.0", "end")
        if self.current and self.current.result:
            rows = rows_for(self.current.result, **self._csv_opts())
            widths = [max(len(r[i]) for r in rows if i < len(r))
                      for i in range(max(len(r) for r in rows))]
            self.table.insert("end", "\n".join(
                "  ".join(cell.ljust(widths[i]) for i, cell in enumerate(r))
                for r in rows))

    def _on_photo_resize(self, event):
        if self._resize_job:
            self.root.after_cancel(self._resize_job)
        self._resize_job = self.root.after(120, self._show_photo)

    def _show_photo(self):
        self._resize_job = None
        if not self.current or not self.current.result:
            return
        ann = dm.annotate(self.current.result)
        pil = Image.fromarray(cv.cvtColor(ann, cv.COLOR_BGR2RGB))
        bw = max(200, self.tab_photo.winfo_width() - 20)
        bh = max(150, self.tab_photo.winfo_height() - 20)
        s = min(bw / pil.width, bh / pil.height)
        size = (max(1, int(pil.width * s)), max(1, int(pil.height * s)))
        self.photo_ctk = ctk.CTkImage(light_image=pil, dark_image=pil, size=size)
        self.photo_label.configure(image=self.photo_ctk, text="")

    # ============================================================ manual edit
    def _fonts(self):
        return (self.f, self.f_small, self.f_h, self.f_mono)

    def edit_well(self, r, c, step_text=""):
        """Open the close-up for one well. Returns True if it was changed."""
        if not self.current or not self.current.result:
            return False
        res = self.current.result
        w = res.well(r, c)
        dlg = WellDialog(self.root, res, w, self._fonts(), step_text)
        self.root.wait_window(dlg)
        if dlg.value is None:          # cancelled
            return False
        dm.set_manual(res, r, c, dlg.value)
        self._refresh_result()
        self._show_photo()
        self._hover(r, c)
        return True

    def fix_unresolved(self):
        """Walk through every no-read / duplicate / check well in order."""
        if not self.current or not self.current.result:
            return
        todo = dm.unresolved(self.current.result)
        for i, w in enumerate(todo, 1):
            if not self.edit_well(w.row, w.col, step_text=f"{i} of {len(todo)}"):
                break                  # cancelled: stop the walk-through
        left = len(dm.unresolved(self.current.result))
        self.prog_text.configure(text="All wells resolved" if not left
                                 else f"{left} well(s) still unresolved")

    # ============================================================ find
    def find_code(self):
        q = self.find_entry.get().strip().upper()
        if self.highlight is not None and self.highlight in self.tiles:
            self.tiles[self.highlight].configure(border_width=0)
        self.highlight = None
        if not q or not self.current or not self.current.result:
            self.find_result.configure(text="")
            return
        hits = [w for w in self.current.result.wells
                if w.text and q in w.text.upper()]
        if not hits:
            self.find_result.configure(text="Not in this rack",
                                       text_color=STATUS_COLOR[dm.NOREAD][0])
            return
        exact = [w for w in hits if w.text.upper() == q]
        w = (exact or hits)[0]
        self.highlight = (w.row, w.col)
        self.tiles[self.highlight].configure(border_width=3, border_color=TEXT)
        more = f"  (+{len(hits) - 1} more)" if len(hits) > 1 else ""
        self.find_result.configure(text=f"{w.label}: {w.text}{more}",
                                   text_color=TEXT)
        self.tabs.set("Rack map")

    def _clear_find(self):
        self.find_entry.delete(0, "end")
        self.find_code()

    # ============================================================ settings
    def on_close(self):
        data = {"layout": self._layout_key(),
                "orientation": self.orient_var.get(),
                "speed": self.speed_var.get(),
                "csv": self.csv_var.get()}
        if self.settings.get("side_camera"):
            data["side_camera"] = self.settings["side_camera"]
        save_settings(data)
        if self.side is not None and self.side.alive():
            self.side.close()
        self.cancel_flag.set()
        self.root.destroy()

    # ============================================================ export
    def _default_name(self, it):
        stem = os.path.splitext(it.name)[0]
        if it.result is not None and it.result.rack_id:
            stem = "".join(ch for ch in it.result.rack_id
                           if ch.isalnum() or ch in "-_") or stem
        return f"{stem}_{datetime.datetime.now():%Y-%m-%d_%H-%M-%S}.csv"

    def _warn_unresolved(self, res):
        c = res.counts()
        return c[dm.NOREAD] + c[dm.DUPLICATE]

    def export_current(self):
        it = self.current
        if not it or not it.result:
            self.prog_text.configure(text="Nothing to export yet")
            return
        todo = dm.unresolved(it.result)
        if todo:
            names = ", ".join(w.label for w in todo[:8]) + \
                (" …" if len(todo) > 8 else "")
            if not messagebox.askyesno(
                    "Unresolved wells",
                    f"{len(todo)} well(s) still need checking: {names}\n\n"
                    "Export anyway?", parent=self.root):
                return
        path = filedialog.asksaveasfilename(
            defaultextension=".csv", initialfile=self._default_name(it),
            initialdir=os.path.dirname(it.path), filetypes=[("CSV", "*.csv")])
        if not path:
            return
        save_csv(it.result, path, **self._csv_opts())
        n = self._warn_unresolved(it.result)
        self.prog_text.configure(
            text=f"Saved {os.path.basename(path)}" +
                 (f"  ·  ⚠ {n} well(s) unresolved" if n else ""))

    def export_all(self):
        done = [i for i in self.items if i.result]
        if not done:
            self.prog_text.configure(text="Nothing to export yet")
            return
        folder = filedialog.askdirectory(title="Save all CSV files to…")
        if not folder:
            return
        for it in done:
            save_csv(it.result, os.path.join(folder, self._default_name(it)),
                     **self._csv_opts())
        self.prog_text.configure(text=f"Saved {len(done)} CSV files")

    def copy_current(self):
        if not self.current or not self.current.result:
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(to_text(self.current.result, **self._csv_opts()))
        self.prog_text.configure(text="Copied, paste straight into Excel")


if __name__ == "__main__":
    ctk.set_appearance_mode("dark")
    root = Window()
    App(root)
    root.mainloop()
