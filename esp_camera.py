"""
Take a photo with the ESP32 + OV5640 camera over USB and save it as a JPEG.

The board runs the firmware in firmware/esp32_camera. Used by TkinterUI.py
("Take photo"), and from the command line:

    python esp_camera.py                 # one photo into captures/
    python esp_camera.py --decode        # ...and decode it to CSV
    python esp_camera.py --info          # show what the board reports
"""
import datetime
import glob
import os
import time
import zlib

import serial
from serial.tools import list_ports

ESPRESSIF_VID = 0x303A      # native USB on ESP32-S2/S3/C3/C6
SIZES = ["QVGA", "VGA", "SVGA", "XGA", "HD", "SXGA", "UXGA", "FHD", "QXGA", "QHD",
         "QSXGA"]
DEFAULT_QUALITY = 10        # JPEG quality for photos; lower = better, larger
PREVIEW_SIZE = "XGA"        # 1024×768, same 4:3 view as the full photo, ~10 fps
PREVIEW_QUALITY = 12
CAPTURE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "captures")


class CameraError(Exception):
    pass


class TransferStalled(CameraError):
    """The photo started arriving but stopped; trying again usually works."""


def find_ports():
    """Serial ports that look like an ESP32 board, most likely first."""
    ports = list(list_ports.comports())
    esp = [p.device for p in ports if p.vid == ESPRESSIF_VID]
    other = [p.device for p in ports
             if p.vid != ESPRESSIF_VID and ("ACM" in p.device or "USB" in p.device)]
    found = esp + other
    if not found:       # fall back to device files, e.g. if udev info is missing
        found = sorted(glob.glob("/dev/ttyACM*")) + sorted(glob.glob("/dev/ttyUSB*"))
    return found


class EspCamera:
    def __init__(self, port=None, log=None):
        self.port = port
        self.log = log or (lambda text: None)
        self.ser = None
        self.max_size = "QSXGA"     # updated from the board's INFO on open

    # ------------------------------------------------------------ connection
    def open(self):
        if self.ser is not None:
            return
        port = self.port or os.environ.get("ESP_CAMERA_PORT")
        if not port:
            ports = find_ports()
            if not ports:
                raise CameraError("No camera board found. Is it plugged in by USB-C?")
            port = ports[0]
        try:
            # Leave DTR/RTS asserted (the default): changing them can reset the board.
            self.ser = serial.Serial(port, 115200, timeout=0.5, write_timeout=2)
        except serial.SerialException as e:
            if "Permission denied" in str(e):
                raise CameraError(
                    f"No permission to open {port}. Add yourself to the dialout "
                    "group: sudo usermod -aG dialout $USER, then log out and in.") from e
            raise CameraError(f"Could not open {port}: {e}") from e
        self.port = port
        self.log(f"Opened {port}")
        # The board may still be booting (or resetting after the port opened).
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            if self._command("PING", expect="PONG", timeout=1.0, quiet=True):
                try:
                    self.max_size = self.info().get("max", self.max_size)
                except CameraError:
                    pass
                return
        self.close()
        raise CameraError(f"{port} opened but the camera firmware did not answer. "
                          "Is firmware/esp32_camera flashed?")

    def close(self):
        if self.ser is not None:
            try:
                self.ser.close()
            finally:
                self.ser = None

    def __enter__(self):
        self.open()
        return self

    def __exit__(self, *exc):
        self.close()

    # ------------------------------------------------------------ protocol
    def _readline(self, deadline):
        buf = b""
        while time.monotonic() < deadline:
            buf += self.ser.readline()
            if buf.endswith(b"\n"):
                return buf.decode("utf-8", "replace").strip()
        return None

    def _command(self, cmd, expect, timeout=3.0, quiet=False):
        """Send a command and return the first reply line starting with expect."""
        self.ser.reset_input_buffer()
        self.ser.write((cmd + "\n").encode())
        deadline = time.monotonic() + timeout
        while True:
            line = self._readline(deadline)
            if line is None:
                return None
            if line.startswith(expect):
                return line
            if line.startswith("ERR"):
                raise CameraError(line[4:] or "camera error")
            if line and not quiet:
                self.log(line.lstrip("# "))

    def info(self):
        line = self._command("INFO", expect="INFO")
        if line is None:
            raise CameraError("No answer to INFO")
        return dict(kv.split("=", 1) for kv in line.split()[1:] if "=" in kv)

    def capture(self, size=None, quality=None, progress=None, timeout=60):
        """Take a photo now. Returns (jpeg_bytes, width, height).
        Defaults: the camera's largest size at DEFAULT_QUALITY. Always sent
        explicitly, because the board keeps the last size used (e.g. preview)."""
        size = (size or self.max_size).upper()
        quality = int(quality or DEFAULT_QUALITY)
        cmd = f"CAP {size} {quality}"
        # up to ~25 s if the board has to retry with more compression
        header = self._command(cmd, expect="IMG ", timeout=40)
        if header is None:
            raise CameraError("The camera did not answer")
        try:
            _, n, w, h, crc = header.split()
            n, w, h, crc = int(n), int(w), int(h), int(crc, 16)
        except ValueError:
            raise CameraError(f"Bad reply from camera: {header!r}")

        data = bytearray()
        deadline = time.monotonic() + timeout
        last_data = time.monotonic()
        while len(data) < n:
            now = time.monotonic()
            if now > deadline or now - last_data > 5:
                raise TransferStalled(
                    f"Photo transfer stopped ({len(data)} of {n} bytes)")
            chunk = self.ser.read(min(65536, n - len(data)))
            if chunk:
                last_data = time.monotonic()
                data += chunk
                if progress:
                    progress(len(data) / n)
        tail = self._readline(time.monotonic() + 3)
        if tail == "":                          # blank line before END
            tail = self._readline(time.monotonic() + 3)
        if tail != "END":
            raise CameraError("Photo transfer did not finish cleanly")
        if zlib.crc32(data) != crc:
            raise CameraError("Photo was damaged in transfer (checksum mismatch)")
        if not data.startswith(b"\xff\xd8"):
            raise CameraError("Camera did not send a JPEG")
        return bytes(data), w, h


def capture_to_file(port=None, folder=CAPTURE_DIR, size=None, quality=None,
                    progress=None, log=None):
    """Take one photo and save it in folder. Returns the file path."""
    for attempt in (1, 2):
        try:
            with EspCamera(port, log=log) as cam:
                data, w, h = cam.capture(size=size, quality=quality, progress=progress)
            break
        except TransferStalled as e:
            if attempt == 2:
                raise
            if log:
                log(f"{e}, trying again")
    path = save_photo(data, folder)
    if log:
        log(f"Saved {w}×{h} photo, {len(data) // 1024} KB")
    return path


def save_photo(data, folder=CAPTURE_DIR):
    """Write JPEG bytes to a new time-stamped file in folder; returns the path."""
    os.makedirs(folder, exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    path = os.path.join(folder, f"camera_{stamp}.jpg")
    n = 2
    while os.path.exists(path):         # two photos in the same second
        path = os.path.join(folder, f"camera_{stamp}_{n}.jpg")
        n += 1
    with open(path, "wb") as f:
        f.write(data)
    return path


def main():
    import argparse
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", help="serial port, e.g. /dev/ttyACM0 (default: auto)")
    ap.add_argument("--size", choices=SIZES, help="photo size (default: largest)")
    ap.add_argument("--quality", type=int, help="JPEG quality 4-63, lower is better")
    ap.add_argument("--out", default=CAPTURE_DIR, help="folder for the photo")
    ap.add_argument("--info", action="store_true", help="only print board info")
    ap.add_argument("--decode", action="store_true", help="decode the photo to CSV")
    ap.add_argument("--layout", default="96", help="rack format for --decode")
    a = ap.parse_args()

    try:
        if a.info:
            with EspCamera(a.port, log=print) as cam:
                print(f"Port: {cam.port}")
                for k, v in cam.info().items():
                    print(f"  {k}: {v}")
            return
        last = [-1]

        def prog(frac):
            pct = int(frac * 100)
            if pct // 10 != last[0]:
                last[0] = pct // 10
                print(f"  receiving… {pct}%")
        path = capture_to_file(a.port, a.out, a.size, a.quality, prog, log=print)
        print(path)
    except CameraError as e:
        raise SystemExit(f"Error: {e}")

    if a.decode:
        import cv2 as cv
        import DataMatrix_Decode as dm
        from CSV import save_csv
        r = dm.decode_rack(path, layout=a.layout)
        print(r.summary())
        base = path.rsplit(".", 1)[0]
        save_csv(r, base + ".csv")
        cv.imwrite(base + "_found.png", dm.annotate(r))
        print(base + ".csv")


if __name__ == "__main__":
    main()
