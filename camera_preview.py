"""
Live preview window for the ESP32 + OV5640 USB camera.

Streams small frames so the camera can be aimed and focused, with a zoomed
centre view and a sharpness score that peaks when the lens is in focus.
"Take photo" grabs a full-size photo over the same connection.
"""
import queue
import threading
import time
import tkinter as tk

import customtkinter as ctk
import cv2 as cv
import numpy as np
from PIL import Image, ImageTk

import esp_camera

BG = "#16181d"
PANEL = "#1f2229"
PANEL_2 = "#272b34"
BORDER = "#343a46"
TEXT = "#e9ecf1"
MUTED = "#8b93a3"
ACCENT = "#4f8cff"
ACCENT_HOVER = "#3d74dc"
GOOD = "#2fa25a"
WARN = "#e8a33d"

VIEW_W, VIEW_H = 1024, 768      # full view, 4:3
ZOOM_SRC = 384                  # centre square of the full-resolution frame...
ZOOM_OUT = 384                  # ...shown pixel for pixel (1:1)


# Focus is measured in the centre and towards the four corners (as fractions
# of the frame: centre x, centre y, box size). The score is the blurriest of
# them, so turning the lens for the best score sharpens the whole rack, not
# just the middle.
FOCUS_BOXES = [(0.5, 0.5, 0.2), (0.3, 0.3, 0.16), (0.7, 0.3, 0.16),
               (0.3, 0.7, 0.16), (0.7, 0.7, 0.16)]


def _box(w, h, fx, fy, fs):
    s = int(fs * w)
    x0, y0 = int(fx * w - s / 2), int(fy * h - s / 2)
    return x0, y0, x0 + s, y0 + s


def sharpness(gray):
    """Focus scores: variance of the Laplacian in each FOCUS_BOXES area, after
    a light blur so sensor noise in dim light doesn't look 'sharp'.
    Returns (score, per-box scores); score is the lowest."""
    h, w = gray.shape
    scores = []
    for fx, fy, fs in FOCUS_BOXES:
        x0, y0, x1, y1 = _box(w, h, fx, fy, fs)
        roi = cv.GaussianBlur(gray[max(0, y0):y1, max(0, x0):x1], (3, 3), 0)
        scores.append(float(cv.Laplacian(roi, cv.CV_64F).var()) if roi.size else 0.0)
    return min(scores), scores


class PreviewWindow(ctk.CTkToplevel):
    def __init__(self, master, on_photo, on_status, font="Segoe UI"):
        """on_photo(path): a full photo was saved (called from the Tk thread).
        on_status(text): short status for the main window (Tk thread)."""
        super().__init__(master)
        self.title("Camera · live preview")
        self.configure(fg_color=BG)
        self.resizable(False, False)
        self.on_photo = on_photo
        self.on_status = on_status

        self.stop_flag = threading.Event()
        self.photo_flag = threading.Event()
        self.msgs = queue.Queue()
        self.latest = None              # (bgr frame, score, fps), newest only
        self.lock = threading.Lock()
        self.best = 0.0
        self.smooth = None
        self._tk_view = self._tk_zoom = None

        f = ctk.CTkFont(font, 12)
        fh = ctk.CTkFont(font, 13, "bold")
        fbig = ctk.CTkFont(font, 30, "bold")
        fs = ctk.CTkFont(font, 11)

        body = ctk.CTkFrame(self, fg_color="transparent")
        body.pack(padx=16, pady=16)
        self.view = tk.Label(body, bg="#000000", width=VIEW_W, height=VIEW_H,
                             fg=MUTED, text="Connecting to camera…",
                             font=(font, 13), compound="center")
        self.view.grid(row=0, column=0, rowspan=2, sticky="n")

        side = ctk.CTkFrame(body, fg_color=PANEL, corner_radius=12)
        side.grid(row=0, column=1, sticky="n", padx=(14, 0))
        ctk.CTkLabel(side, text="CENTRE ZOOM (1:1, FULL RES)", font=fs, text_color=MUTED,
                     anchor="w").pack(fill="x", padx=14, pady=(12, 4))
        self.zoom = tk.Label(side, bg="#000000", width=ZOOM_OUT, height=ZOOM_OUT)
        self.zoom.pack(padx=14)

        ctk.CTkLabel(side, text="SHARPNESS", font=fs, text_color=MUTED,
                     anchor="w").pack(fill="x", padx=14, pady=(14, 0))
        self.score_lbl = ctk.CTkLabel(side, text="–", font=fbig, text_color=TEXT,
                                      anchor="w")
        self.score_lbl.pack(fill="x", padx=14)
        self.bar = ctk.CTkProgressBar(side, height=10, progress_color=ACCENT,
                                      fg_color=PANEL_2)
        self.bar.pack(fill="x", padx=14, pady=(2, 2))
        self.bar.set(0)
        self.best_lbl = ctk.CTkLabel(side, text="Turn the lens slowly; the score (the blurriest box) "
                                     "peaks when the codes are sharp.",
                                     font=fs, text_color=MUTED, anchor="w",
                                     justify="left", wraplength=ZOOM_OUT)
        self.best_lbl.pack(fill="x", padx=14)
        ctk.CTkButton(side, text="Reset best", height=26, font=fs, width=90,
                      fg_color=PANEL_2, hover_color=BORDER,
                      command=self.reset_best).pack(anchor="w", padx=14, pady=(4, 0))

        self.photo_btn = ctk.CTkButton(side, text="📷  Take photo  ·  Space", height=40,
                                       font=fh, fg_color=ACCENT,
                                       hover_color=ACCENT_HOVER, command=self.take_photo)
        self.photo_btn.pack(fill="x", padx=14, pady=(18, 6))
        ctk.CTkButton(side, text="Close  ·  Esc", height=32, font=f, fg_color=PANEL_2,
                      hover_color=BORDER, command=self.close).pack(fill="x", padx=14)
        self.status = ctk.CTkLabel(side, text="", font=fs, text_color=MUTED,
                                   anchor="w", justify="left", wraplength=ZOOM_OUT)
        self.status.pack(fill="x", padx=14, pady=(8, 12))

        self.bind("<space>", lambda e: self.take_photo())
        self.bind("<Escape>", lambda e: self.close())
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.after(150, self.lift)
        self.after(200, self.focus_force)

        self.worker = threading.Thread(target=self._work, daemon=True)
        self.worker.start()
        self.after(40, self._poll)

    # ------------------------------------------------------------ public
    def take_photo(self):
        if not self.stop_flag.is_set() and not self.photo_flag.is_set():
            self.photo_flag.set()
            self.photo_btn.configure(state="disabled")
            self._set_status("Taking full-size photo…")

    def reset_best(self):
        self.best = 0.0

    def close(self):
        self.stop_flag.set()
        self.destroy()

    def alive(self):
        return not self.stop_flag.is_set()

    # ------------------------------------------------------------ worker
    def _work(self):
        """Background thread: never touches widgets."""
        try:
            with esp_camera.EspCamera(log=lambda t: self.msgs.put(("status", t))) as cam:
                self.msgs.put(("status", f"Connected on {cam.port}"))
                frames, t0 = 0, time.monotonic()
                fps = 0.0
                while not self.stop_flag.is_set():
                    if self.photo_flag.is_set():
                        self._full_photo(cam)
                        self.photo_flag.clear()
                        frames, t0 = 0, time.monotonic()
                        continue
                    data, _, _ = cam.capture(size=esp_camera.PREVIEW_SIZE,
                                             quality=esp_camera.PREVIEW_QUALITY,
                                             fast=True,
                                             timeout=10)
                    img = cv.imdecode(np.frombuffer(data, np.uint8), cv.IMREAD_COLOR)
                    if img is None:
                        continue
                    score, boxes = sharpness(cv.cvtColor(img, cv.COLOR_BGR2GRAY))
                    frames += 1
                    dt = time.monotonic() - t0
                    if dt >= 1.0:
                        fps, frames, t0 = frames / dt, 0, time.monotonic()
                    with self.lock:
                        self.latest = (img, score, fps, boxes)
        except Exception as e:
            if not self.stop_flag.is_set():
                self.msgs.put(("error", str(e)))

    def _full_photo(self, cam):
        try:
            t = time.monotonic()
            data, ext, w, h = cam.photo()
            path = esp_camera.save_photo(data, ext=ext)
            self.msgs.put(("photo", path,
                           f"Saved {w}×{h} photo ({len(data) // 1024} KB, "
                           f"{time.monotonic() - t:.1f} s): scanning it now"))
        except esp_camera.CameraError as e:
            self.msgs.put(("photo_error", str(e)))

    # ------------------------------------------------------------ UI thread
    def _set_status(self, text, color=MUTED):
        self.status.configure(text=text, text_color=color)

    def _poll(self):
        if self.stop_flag.is_set():
            return
        try:
            while True:
                m = self.msgs.get_nowait()
                if m[0] == "status":
                    self._set_status(m[1])
                elif m[0] == "error":
                    self.view.configure(image="", text=f"Camera error:\n{m[1]}")
                    self._set_status(m[1], WARN)
                    self.photo_btn.configure(state="disabled")
                    self.on_status(f"Camera: {m[1]}")
                elif m[0] == "photo":
                    self.photo_btn.configure(state="normal")
                    self._set_status(m[2], GOOD)
                    self.on_photo(m[1])
                elif m[0] == "photo_error":
                    self.photo_btn.configure(state="normal")
                    self._set_status(f"Photo failed: {m[1]}", WARN)
        except queue.Empty:
            pass
        with self.lock:
            latest, self.latest = self.latest, None
        if latest is not None:
            self._show(*latest)
        self.after(40, self._poll)

    def _show(self, img, score, fps, boxes):
        h, w = img.shape[:2]
        rgb = cv.cvtColor(img, cv.COLOR_BGR2RGB)

        # full view with the areas focus is measured in; the blurriest is orange
        view = cv.resize(rgb, (VIEW_W, VIEW_H), interpolation=cv.INTER_AREA)
        worst = int(np.argmin(boxes))
        for i, (fx, fy, fs) in enumerate(FOCUS_BOXES):
            x0, y0, x1, y1 = _box(VIEW_W, VIEW_H, fx, fy, fs)
            col = (232, 163, 61) if i == worst else (79, 140, 255)
            cv.rectangle(view, (x0, y0), (x1, y1), col, 2 if i == worst else 1)
            cv.putText(view, f"{boxes[i]:.0f}", (x0 + 4, y0 + 16),
                       cv.FONT_HERSHEY_SIMPLEX, 0.45, col, 1, cv.LINE_AA)
        zx, zy = VIEW_W // 2, VIEW_H // 2
        zs = ZOOM_SRC * VIEW_W // w // 2
        cv.rectangle(view, (zx - zs, zy - zs), (zx + zs, zy + zs), (255, 255, 255), 1)
        self._tk_view = ImageTk.PhotoImage(Image.fromarray(view))
        self.view.configure(image=self._tk_view, text="")

        cx, cy, r = w // 2, h // 2, ZOOM_SRC // 2
        crop = rgb[cy - r: cy + r, cx - r: cx + r]
        if crop.shape[0] != ZOOM_OUT:
            crop = cv.resize(crop, (ZOOM_OUT, ZOOM_OUT), interpolation=cv.INTER_NEAREST)
        self._tk_zoom = ImageTk.PhotoImage(Image.fromarray(crop))
        self.zoom.configure(image=self._tk_zoom)

        # smoothed score, best so far, and how close we are to it
        self.smooth = score if self.smooth is None else 0.6 * self.smooth + 0.4 * score
        s = self.smooth
        self.best = max(self.best, s)
        frac = s / self.best if self.best > 0 else 0
        near = frac >= 0.9 and self.best > 20
        self.score_lbl.configure(text=f"{s:.0f}", text_color=GOOD if near else TEXT)
        self.bar.set(min(1.0, frac))
        self.bar.configure(progress_color=GOOD if near else ACCENT)
        self.best_lbl.configure(
            text=f"Best so far {self.best:.0f}  ·  {fps:.1f} fps\n"
                 + ("In focus: close to the best seen" if near else
                    "Turn the lens slowly; the score is the blurriest of the 5 boxes "
                    "(orange), so it peaks when the whole rack is sharp."))
