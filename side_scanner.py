"""
Side barcode scanner: watches the rack's side label with a second ESP32 +
OV5640 camera and reads its 1D barcode (Code 128 etc.) the moment a tray is
put in the enclosure. No button: it streams frames all the time, reports
"tray in" once the same barcode is read twice in a row, and "tray out" when
no barcode has been seen for a moment.

    python side_scanner.py               # test from the command line
"""
import collections
import queue
import threading
import time
import tkinter as tk

import cv2 as cv
import numpy as np

import esp_camera

try:
    import zxingcpp
except ImportError:         # reported when scanning starts
    zxingcpp = None

SIDE_SIZE = "HD"        # 1280×720: plenty for a label close to the camera, ~20 fps
SIDE_QUALITY = 10
CONFIRM_READS = 2       # same text this many times in the last 3 frames = tray in
ABSENT_SECONDS = 1.5    # no barcode for this long = tray out


def _linear_format():
    for name in ("LinearCodes", "AllLinear"):   # name differs between versions
        fmt = getattr(zxingcpp.BarcodeFormat, name, None)
        if fmt is not None:
            return fmt
    return None


def read_linear(gray):
    """(text, 4x2 corner array) of the first 1D barcode in the frame, or
    (None, None). A light sharpen is tried as well, for a slightly soft label."""
    if zxingcpp is None:
        raise RuntimeError("zxing-cpp is not installed (pip install zxing-cpp)")
    fmt = _linear_format()
    sharp = cv.addWeighted(gray, 2.0, cv.GaussianBlur(gray, (0, 0), 2), -1.0, 0)
    for img in (gray, sharp):
        for r in zxingcpp.read_barcodes(img, formats=fmt, try_rotate=True,
                                        try_downscale=True):
            if r.text:
                p = r.position
                quad = np.array([(p.top_left.x, p.top_left.y),
                                 (p.top_right.x, p.top_right.y),
                                 (p.bottom_right.x, p.bottom_right.y),
                                 (p.bottom_left.x, p.bottom_left.y)], np.int32)
                return r.text, quad
    return None, None


class TrayTracker:
    """Turns per-frame reads into tray events. update() returns
    ("in", text), ("out", text) or None."""

    def __init__(self, confirm=CONFIRM_READS, absent=ABSENT_SECONDS):
        self.confirm, self.absent = confirm, absent
        self.recent = collections.deque(maxlen=3)
        self.current = None
        self.last_seen = 0.0

    def update(self, text, now):
        self.recent.append(text)
        if text:
            self.last_seen = now
            if text != self.current and self.recent.count(text) >= self.confirm:
                self.current = text       # also covers swapping trays directly
                return ("in", text)
        elif self.current and now - self.last_seen > self.absent:
            gone, self.current = self.current, None
            return ("out", gone)
        return None


class SideScanner:
    """Background thread streaming the side camera. Events are put on
    self.events: ("status", text), ("in", rack_id), ("out", rack_id), ("error", text).
    The newest frame is in self.latest as (bgr, quad or None, text or None, fps)."""

    def __init__(self, serial=None, port=None):
        self.serial, self.port = serial, port
        self.events = queue.Queue()
        self.latest = None
        self.lock = threading.Lock()
        self.stop_flag = threading.Event()
        self.tracker = TrayTracker()
        self.thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self.thread.start()
        return self

    def stop(self):
        self.stop_flag.set()

    def _run(self):
        if zxingcpp is None:
            self.events.put(("error", "zxing-cpp is not installed"))
            return
        waiting_said = False
        while not self.stop_flag.is_set():
            if self.serial:
                port = esp_camera.port_for_serial(self.serial)
            elif self.port:
                port = self.port
            else:   # none chosen yet: take the last board as soon as one appears
                cams = esp_camera.list_cameras()
                port = cams[-1][0] if cams else None
                if cams and cams[-1][1]:
                    self.serial = cams[-1][1]
                    esp_camera.EXCLUDE_SERIALS.add(self.serial)
            if not port:
                if not waiting_said:
                    self.events.put(("status", "Waiting for the side camera… "
                                     "(plug it in)"))
                    waiting_said = True
                time.sleep(1.0)
                continue
            try:
                with esp_camera.EspCamera(port) as cam:
                    self.events.put(("status", f"Watching for a tray ({port})"))
                    waiting_said = False
                    self._stream(cam)
            except Exception as e:      # unplugged, reset, transfer error...
                if self.stop_flag.is_set():
                    break
                self.events.put(("status", f"Side camera: {e}. Reconnecting…"))
                time.sleep(1.5)

    def _stream(self, cam):
        frames, t0, fps = 0, time.monotonic(), 0.0
        while not self.stop_flag.is_set():
            data, _, _ = cam.capture(size=SIDE_SIZE, quality=SIDE_QUALITY,
                                     fast=True, timeout=10)
            img = cv.imdecode(np.frombuffer(data, np.uint8), cv.IMREAD_COLOR)
            if img is None:
                continue
            text, quad = read_linear(cv.cvtColor(img, cv.COLOR_BGR2GRAY))
            ev = self.tracker.update(text, time.monotonic())
            if ev:
                self.events.put(ev)
            frames += 1
            if time.monotonic() - t0 >= 1.0:
                fps, frames, t0 = frames / (time.monotonic() - t0), 0, time.monotonic()
            with self.lock:
                self.latest = (img, quad, text, fps)


# ---------------------------------------------------------------- window
BG, PANEL, PANEL_2, BORDER = "#16181d", "#1f2229", "#272b34", "#343a46"
TEXT, MUTED, GOOD, WARN = "#e9ecf1", "#8b93a3", "#2fa25a", "#e8a33d"
VIEW_W, VIEW_H = 640, 360


def _camera_label(dev, sn):
    return f"{dev}  ·  …{sn[-8:]}" if sn else dev


class SideWindow:
    """Window for the side camera. on_tray(rack_id or None) is called (Tk
    thread) when a tray is put in or taken out; on_camera(serial) when the
    user picks a camera, so it can be remembered."""

    def __init__(self, master, serial=None, on_tray=None, on_camera=None,
                 font="Segoe UI"):
        import customtkinter as ctk
        self.ctk = ctk
        self.win = ctk.CTkToplevel(master)
        self.win.title("Side barcode · rack ID")
        self.win.configure(fg_color=BG)
        self.win.resizable(False, False)
        self.on_tray = on_tray or (lambda t: None)
        self.on_camera = on_camera or (lambda s: None)
        self.scanner = None
        self._tk_view = None
        self._alive = True

        f = ctk.CTkFont(font, 12)
        fs = ctk.CTkFont(font, 11)
        fbig = ctk.CTkFont(font, 30, "bold")

        body = ctk.CTkFrame(self.win, fg_color="transparent")
        body.pack(padx=16, pady=16)
        top = ctk.CTkFrame(body, fg_color="transparent")
        top.pack(fill="x", pady=(0, 8))
        ctk.CTkLabel(top, text="Side camera", font=f, text_color=MUTED).pack(side="left")
        self.cam_var = ctk.StringVar(value="")
        self.cam_menu = ctk.CTkOptionMenu(top, variable=self.cam_var, values=[""],
                                          width=260, font=f, dropdown_font=f,
                                          fg_color=PANEL_2, button_color=PANEL_2,
                                          command=self._pick)
        self.cam_menu.pack(side="left", padx=8)
        ctk.CTkButton(top, text="↻", width=32, font=f, fg_color=PANEL_2,
                      hover_color=BORDER, command=self._refresh).pack(side="left")

        self.view = tk.Label(body, bg="#000000", width=VIEW_W, height=VIEW_H,
                             fg=MUTED, text="Connecting…", font=(font, 13),
                             compound="center")
        self.view.pack()

        card = ctk.CTkFrame(body, fg_color=PANEL, corner_radius=12)
        card.pack(fill="x", pady=(10, 0))
        ctk.CTkLabel(card, text="RACK ID", font=fs, text_color=MUTED,
                     anchor="w").pack(fill="x", padx=14, pady=(10, 0))
        self.id_lbl = ctk.CTkLabel(card, text="No tray", font=fbig, text_color=MUTED,
                                   anchor="w")
        self.id_lbl.pack(fill="x", padx=14)
        self.status = ctk.CTkLabel(card, text="", font=fs, text_color=MUTED,
                                   anchor="w", justify="left", wraplength=VIEW_W - 30)
        self.status.pack(fill="x", padx=14, pady=(0, 6))
        self.log = ctk.CTkTextbox(card, height=110, font=ctk.CTkFont("Consolas", 11),
                                  fg_color=PANEL_2, text_color=TEXT)
        self.log.pack(fill="x", padx=14, pady=(0, 12))
        self.log.configure(state="disabled")

        self.win.protocol("WM_DELETE_WINDOW", self.close)
        self.win.bind("<Escape>", lambda e: self.close())
        self._refresh(prefer=serial)
        self.win.after(60, self._poll)

    # ------------------------------------------------------------ camera choice
    def _refresh(self, prefer=None):
        self.cams = esp_camera.list_cameras()
        labels = [_camera_label(d, s) for d, s in self.cams] or ["No camera found"]
        self.cam_menu.configure(values=labels)
        pick = None
        if prefer:
            pick = next((i for i, (_, s) in enumerate(self.cams) if s == prefer), None)
            if pick is None:    # remembered camera not plugged in yet: wait for it
                self.cam_var.set(f"…{prefer[-8:]} (not connected)")
                self._start(prefer)
                return
        if pick is None and self.cams:
            pick = len(self.cams) - 1   # with two boards, the photo camera is usually first
        if pick is None:
            self.cam_var.set(labels[0])
            self._start(None)
            return
        self.cam_var.set(labels[pick])
        self._start(self.cams[pick][1], self.cams[pick][0])

    def _pick(self, label):
        for d, s in self.cams:
            if _camera_label(d, s) == label:
                self._start(s, d)
                self.on_camera(s)
                return

    def _start(self, serial, port=None):
        if self.scanner:
            self.scanner.stop()
        esp_camera.EXCLUDE_SERIALS.clear()
        if serial:
            esp_camera.EXCLUDE_SERIALS.add(serial)   # photo camera must not take it
        self.scanner = SideScanner(serial=serial, port=None if serial else port).start()
        self._set_tray(None, log=False)

    # ------------------------------------------------------------ UI thread
    def _note(self, text):
        self.log.configure(state="normal")
        self.log.insert("end", f"{time.strftime('%H:%M:%S')}  {text}\n")
        self.log.see("end")
        self.log.configure(state="disabled")

    def _set_tray(self, rack_id, log=True):
        if rack_id:
            self.id_lbl.configure(text=rack_id, text_color=GOOD)
            if log:
                self._note(f"Tray in:  {rack_id}")
        else:
            self.id_lbl.configure(text="No tray", text_color=MUTED)
        self.on_tray(rack_id)

    def _poll(self):
        if not self._alive:
            return
        sc = self.scanner
        try:
            while sc:
                ev = sc.events.get_nowait()
                if ev[0] == "status":
                    self.status.configure(text=ev[1], text_color=MUTED)
                elif ev[0] == "error":
                    self.status.configure(text=ev[1], text_color=WARN)
                elif ev[0] == "in":
                    self._set_tray(ev[1])
                elif ev[0] == "out":
                    self._note(f"Tray out: {ev[1]}")
                    self._set_tray(None)
        except queue.Empty:
            pass
        latest = None
        if sc:
            with sc.lock:
                latest, sc.latest = sc.latest, None
        if latest is not None:
            self._show(*latest)
        self.win.after(40, self._poll)

    def _show(self, img, quad, text, fps):
        h, w = img.shape[:2]
        s = min(VIEW_W / w, VIEW_H / h)
        view = cv.resize(img, (int(w * s), int(h * s)), interpolation=cv.INTER_AREA)
        if quad is not None:
            cv.polylines(view, [(quad * s).astype(np.int32)], True, (90, 200, 120), 2)
        label = f"{text}  ·  {fps:.0f} fps" if text else f"no barcode  ·  {fps:.0f} fps"
        cv.putText(view, label, (8, 22), cv.FONT_HERSHEY_SIMPLEX, 0.6,
                   (90, 200, 120) if text else (160, 160, 160), 1, cv.LINE_AA)
        from PIL import Image, ImageTk
        self._tk_view = ImageTk.PhotoImage(Image.fromarray(cv.cvtColor(view,
                                                                    cv.COLOR_BGR2RGB)))
        self.view.configure(image=self._tk_view, text="")

    def alive(self):
        return self._alive

    def lift(self):
        self.win.lift()
        self.win.focus_force()

    def close(self):
        self._alive = False
        if self.scanner:
            self.scanner.stop()
        self.win.destroy()


def main():
    """Command-line test: print tray in / out as they happen."""
    cams = esp_camera.list_cameras()
    print("Cameras:", ", ".join(_camera_label(d, s) for d, s in cams) or "none")
    sc = SideScanner(port=cams[-1][0] if cams else None).start()
    try:
        while True:
            ev = sc.events.get()
            print(time.strftime("%H:%M:%S"), *ev, flush=True)
    except KeyboardInterrupt:
        sc.stop()


if __name__ == "__main__":
    main()
