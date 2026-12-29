"""
Take a photo with the ESP32 + OV5640 camera over USB and save it as a JPEG.

The board runs the firmware in firmware/esp32_camera. Used by TkinterUI.py
("Take photo"), and from the command line:

    python esp_camera.py                 # one uncompressed photo (PNG) into captures/
    python esp_camera.py --jpeg          # ...as a JPEG instead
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
DEFAULT_QUALITY = 4         # JPEG quality for photos: 4 is the best the sensor does.
                            # The board raises it by itself if a frame is too big.
PREVIEW_SIZE = None         # None = the camera's full resolution (5 MP on the OV5640)
PREVIEW_QUALITY = 10          # 10: ~2.7 fps at 5 MP; 8 is ~2.2 fps
CAPTURE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "captures")


class CameraError(Exception):
    pass


class TransferStalled(CameraError):
    """The photo started arriving but stopped; trying again usually works."""


# USB serial numbers of boards that have another job (the side barcode
# camera), so the photo camera never picks them by itself.
EXCLUDE_SERIALS = set()


def list_cameras():
    """Connected ESP32 boards as [(device, serial number)]. Identical boards
    are told apart by serial number, which stays the same when the device
    name (/dev/ttyACM0, ACM1...) changes."""
    return [(p.device, p.serial_number or "") for p in sorted(
        list_ports.comports(), key=lambda p: p.device) if p.vid == ESPRESSIF_VID]


def port_for_serial(serial):
    """Device name of the board with this USB serial number, or None."""
    for dev, sn in list_cameras():
        if sn == serial:
            return dev
    return None


def find_ports():
    """Serial ports that look like an ESP32 board, most likely first."""
    ports = [p for p in list_ports.comports()
             if not (p.serial_number and p.serial_number in EXCLUDE_SERIALS)]
    esp = [p.device for p in ports if p.vid == ESPRESSIF_VID]
    other = [p.device for p in ports
             if p.vid != ESPRESSIF_VID and ("ACM" in p.device or "USB" in p.device)]
    found = esp + other
    if not found and not EXCLUDE_SERIALS:   # no udev info: try the device files
        found = sorted(glob.glob("/dev/ttyACM*")) + sorted(glob.glob("/dev/ttyUSB*"))
    return found


class EspCamera:
    def __init__(self, port=None, log=None):
        self.port = port
        self.log = log or (lambda text: None)
        self.ser = None
        self.max_size = "QSXGA"     # updated from the board's INFO on open
        self.fast_ok = True         # False once the board rejects CAP ... FAST (old firmware)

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

    def capture(self, size=None, quality=None, progress=None, timeout=60, fast=False):
        """Take a photo now. Returns (jpeg_bytes, width, height).
        Defaults: the camera's largest size at DEFAULT_QUALITY. Always sent
        explicitly, because the board keeps the last size used (e.g. preview).
        fast: for live preview, take the newest buffered frame (no wait for a
        fresh one), so frames come about twice as often."""
        size = (size or self.max_size).upper()
        quality = int(quality or DEFAULT_QUALITY)
        cmd = f"CAP {size} {quality}"
        header = None
        if fast and self.fast_ok:
            try:
                header = self._command(cmd + " FAST", expect="IMG ", timeout=40)
            except CameraError as e:
                if "FAST" not in str(e):
                    raise
                self.fast_ok = False    # older firmware: use normal captures
        if header is None and not (fast and self.fast_ok):
            # up to ~25 s if the board has to retry with more compression
            header = self._command(cmd, expect="IMG ", timeout=40)
        if header is None:
            raise CameraError("The camera did not answer")
        try:
            _, n, w, h, crc = header.split()
            n, w, h, crc = int(n), int(w), int(h), int(crc, 16)
        except ValueError:
            raise CameraError(f"Bad reply from camera: {header!r}")

        data = self._receive(n, crc, timeout, progress)
        if not data.startswith(b"\xff\xd8"):
            raise CameraError("Camera did not send a JPEG")
        return data, w, h

    def capture_raw(self, progress=None, timeout=120):
        """Full-resolution photo with no compression: 8-bit greyscale pixels.
        Returns (numpy array h×w, width, height). Raises CameraError on firmware
        that has no RAW command."""
        import numpy as np
        header = self._command("RAW", expect="RAW ", timeout=40)
        if header is None:
            raise CameraError("The camera did not answer")
        try:
            _, n, w, h, crc = header.split()[:5]
            n, w, h, crc = int(n), int(w), int(h), int(crc, 16)
        except ValueError:
            raise CameraError(f"Bad reply from camera: {header!r}")
        if n != w * h:
            raise CameraError(f"Raw photo has {n} bytes, expected {w}×{h}")
        data = self._receive(n, crc, timeout, progress)
        return np.frombuffer(data, np.uint8).reshape(h, w), w, h

    def photo(self, progress=None):
        """The best photo the camera can take: uncompressed full resolution,
        as PNG bytes (lossless). Falls back to a top-quality JPEG on firmware
        without raw support. Returns (file_bytes, extension, width, height)."""
        try:
            img, w, h = self.capture_raw(progress=progress)
        except TransferStalled:
            raise
        except CameraError as e:
            if "RAW" not in str(e) and "raw" not in str(e):
                raise
            self.log(f"{e}: taking a JPEG instead")
            data, w, h = self.capture(progress=progress)
            return data, "jpg", w, h
        import cv2 as cv
        ok, png = cv.imencode(".png", img, [cv.IMWRITE_PNG_COMPRESSION, 3])
        if not ok:
            raise CameraError("Could not encode the photo as PNG")
        return png.tobytes(), "png", w, h

    def _receive(self, n, crc, timeout, progress):
        """Read exactly n bytes of image data, then END; check the CRC."""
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
        return bytes(data)


def capture_to_file(port=None, folder=CAPTURE_DIR, size=None, quality=None,
                    progress=None, log=None, jpeg=False):
    """Take one photo and save it in folder. Returns the file path.
    Uncompressed PNG by default; a JPEG if jpeg, size or quality is given."""
    jpeg = jpeg or size is not None or quality is not None
    for attempt in (1, 2):
        try:
            with EspCamera(port, log=log) as cam:
                if jpeg:
                    data, w, h = cam.capture(size=size, quality=quality,
                                             progress=progress)
                    ext = "jpg"
                else:
                    data, ext, w, h = cam.photo(progress=progress)
            break
        except TransferStalled as e:
            if attempt == 2:
                raise
            if log:
                log(f"{e}, trying again")
    path = save_photo(data, folder, ext)
    if log:
        log(f"Saved {w}×{h} photo, {len(data) // 1024} KB")
    return path


def save_photo(data, folder=CAPTURE_DIR, ext="jpg"):
    """Write image file bytes to a new time-stamped file in folder; returns the path."""
    os.makedirs(folder, exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    path = os.path.join(folder, f"camera_{stamp}.{ext}")
    n = 2
    while os.path.exists(path):         # two photos in the same second
        path = os.path.join(folder, f"camera_{stamp}_{n}.{ext}")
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
    ap.add_argument("--jpeg", action="store_true",
                    help="save a JPEG instead of an uncompressed PNG")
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
        path = capture_to_file(a.port, a.out, a.size, a.quality, prog, log=print,
                               jpeg=a.jpeg)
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
