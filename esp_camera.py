"""
USB camera driver for the ESP32 + OV5640 board.

The ESP32 firmware listens on a serial port for simple text commands and
responds with JPEG or raw greyscale image data. This module handles all the
connection, command, and transfer logic so the rest of the app just calls
cam.capture() or cam.photo() and gets back pixels.

Usage from the command line:
    python esp_camera.py                 # save one full-res PNG to captures/
    python esp_camera.py --jpeg          # save as JPEG instead
    python esp_camera.py --decode        # save + run the Data Matrix decoder
    python esp_camera.py --info          # print board info and exit
"""

import datetime     # Generates the timestamp we put in every saved filename
import glob         # Last-resort scan of /dev/ttyACM* device files when udev metadata isn't available
import os           # Building file paths, checking if files exist, creating the captures folder
import time         # Measuring elapsed time during transfers and connection retries
import zlib         # CRC-32 checksum to verify that every byte of image data arrived intact

import serial                       # PySerial — the library that opens and talks to USB serial ports
from serial.tools import list_ports # Lists every connected serial device with its USB vendor ID and serial number


# ── Constants ─────────────────────────────────────────────────────────────────

ESPRESSIF_VID = 0x303A  # USB vendor ID registered to Espressif — all ESP32-S2/S3/C3/C6 boards with native USB use this

# Every frame size name the firmware understands, in order from smallest to largest
SIZES = ["QVGA", "VGA", "SVGA", "XGA", "HD", "SXGA", "UXGA", "FHD", "QXGA", "QHD", "QSXGA"]

DEFAULT_QUALITY = 4     # JPEG quality for full photos — 4 is the best this sensor produces; lower = better quality and bigger file

PREVIEW_SIZE    = None  # Frame size for live preview — None means full sensor resolution (5 MP on the OV5640)
                        # Set to e.g. "HD" here if you need faster previews at the cost of sharpness

PREVIEW_QUALITY = 10    # JPEG quality for preview frames — 10 gives ~2.7 fps at 5 MP; higher number = more compression, faster but blurrier

CAPTURE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "captures")  # Folder where photos are saved — "captures/" next to this script


# ── Custom exception types ────────────────────────────────────────────────────

class CameraError(Exception):
    """Base exception for anything that goes wrong with the camera — connection, firmware, transfer, or image."""
    pass


class TransferStalled(CameraError):
    """
    The image transfer started but stopped mid-way.

    This almost always means a USB hiccup rather than a permanent failure.
    Callers can catch this specifically and retry once before giving up,
    rather than treating it the same as a broken cable.
    """
    pass


# ── Board exclusion list ──────────────────────────────────────────────────────

# When a second ESP32 is used as the side barcode camera, its serial number
# goes in this set so the photo camera driver never accidentally steals it.
# The side scanner module manages this — it adds its board on startup.
EXCLUDE_SERIALS = set()


# ── Board discovery functions ─────────────────────────────────────────────────

def list_cameras():
    """
    Returns all connected ESP32 boards as a list of (device_path, serial_number) tuples.

    Uses the USB vendor ID to tell ESP32 boards apart from other serial devices.
    The serial number is the stable identifier — the device path (/dev/ttyACM0 etc.)
    can change after a replug, but the serial number stays the same.
    Returns an empty list if nothing is plugged in.
    """
    return [
        (p.device, p.serial_number or "")           # Pair up the device path with the serial (empty string if none)
        for p in sorted(list_ports.comports(), key=lambda p: p.device)  # Sort by device path so the order is predictable
        if p.vid == ESPRESSIF_VID                   # Only include Espressif boards, not random USB-serial adapters
    ]


def port_for_serial(serial_number):
    """
    Finds the current device path for a board with a known USB serial number.

    Returns the path string (e.g. '/dev/ttyACM1'), or None if the board
    isn't plugged in right now.
    """
    for dev, sn in list_cameras():     # Check every currently connected board
        if sn == serial_number:        # Does this one match the serial we're looking for?
            return dev                 # Yes — return its current device path
    return None                        # Board not found — it's probably unplugged


def find_ports():
    """
    Returns serial ports that look like ESP32 boards, most likely first.

    Priority order:
      1. Espressif native-USB boards (matched by vendor ID)
      2. Generic USB-serial adapters (/dev/ttyACM*, /dev/ttyUSB*) as a fallback
      3. Raw device file scan as a last resort if udev has no metadata

    Boards in EXCLUDE_SERIALS are always skipped — they belong to the side scanner.
    """
    ports = [p for p in list_ports.comports()
             if not (p.serial_number and p.serial_number in EXCLUDE_SERIALS)]  # Filter out side-scanner boards

    esp   = [p.device for p in ports if p.vid == ESPRESSIF_VID]                # Espressif boards come first
    other = [p.device for p in ports
             if p.vid != ESPRESSIF_VID and ("ACM" in p.device or "USB" in p.device)]   # Generic adapters come second

    found = esp + other     # Combine both lists, ESP32 boards at the front

    if not found and not EXCLUDE_SERIALS:   # Nothing found and no boards are excluded — try scanning device files directly
        found = sorted(glob.glob("/dev/ttyACM*")) + sorted(glob.glob("/dev/ttyUSB*"))   # Glob for common USB serial device names

    return found    # Return the list — first item is what we'll try to connect to


# ── Camera driver ─────────────────────────────────────────────────────────────

class EspCamera:
    """
    Communicates with the ESP32 camera firmware over USB serial.

    Usage:
        with EspCamera() as cam:
            data, w, h = cam.capture()      # JPEG frame
            data, ext, w, h = cam.photo()   # Best possible full-res photo

    The firmware speaks a simple line-based protocol:
      PING                 → PONG
      INFO                 → INFO chip=... sensor=... size=... quality=...
      CAP [SIZE] [QUALITY] → IMG <bytes> <width> <height> <crc32>  then <bytes> JPEG  then END
      CAP ... FAST         → same, but uses the newest buffered frame (faster for live preview)
      RAW                  → RAW <bytes> <width> <height> <crc32> GRAY  then <bytes> greyscale  then END
    """

    def __init__(self, port=None, log=None):
        self.port     = port                            # Serial port path, or None to auto-detect
        self.log      = log or (lambda text: None)      # Optional log callback; default silently swallows messages
        self.ser      = None                            # The open serial.Serial object — None until open() is called
        self.max_size = "QSXGA"                         # Largest frame size the board supports — updated from INFO after connecting
        self.fast_ok  = True                            # Flipped to False if the board rejects CAP FAST (older firmware)


    # ── Connection ────────────────────────────────────────────────────────────

    def open(self):
        """
        Opens the serial port and waits for the firmware to answer a PING.

        Auto-detects the port if none was given. Waits up to 8 seconds for
        the board to boot (it may still be starting up after the port opened).
        Raises CameraError if the port can't be opened or the firmware doesn't respond.
        """
        if self.ser is not None:    # Already open — nothing to do
            return

        port = self.port or os.environ.get("ESP_CAMERA_PORT")  # Use the given port, or fall back to an environment variable
        if not port:                        # Still no port — scan for boards automatically
            ports = find_ports()            # Get the list of likely ESP32 ports
            if not ports:                   # Nothing found at all
                raise CameraError("No camera board found. Is it plugged in by USB-C?")
            port = ports[0]                 # Use the first (most likely) board

        try:
            # Open the serial port. We leave DTR and RTS asserted (the PySerial default)
            # because toggling them resets some boards, which would abort an ongoing transfer.
            self.ser = serial.Serial(port, 115200, timeout=0.5, write_timeout=2)
        except serial.SerialException as e:
            if "Permission denied" in str(e):   # No read access to the port — common on Linux without dialout group
                raise CameraError(
                    f"No permission to open {port}. Add yourself to the dialout "
                    "group: sudo usermod -aG dialout $USER, then log out and in."
                ) from e
            raise CameraError(f"Could not open {port}: {e}") from e    # Any other serial error

        self.port = port            # Store the resolved port path so callers can read it
        self.log(f"Opened {port}")  # Let the caller know which port we ended up on

        # Keep pinging for up to 8 seconds — the board may still be booting
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            if self._command("PING", expect="PONG", timeout=1.0, quiet=True):   # Try a PING; quiet=True suppresses log spam during boot
                try:
                    self.max_size = self.info().get("max", self.max_size)   # Ask the board what its largest supported size is
                except CameraError:
                    pass    # INFO failed — not critical, the default QSXGA will do
                return      # Got a PONG — we're connected and ready

        self.close()    # Timed out — close the port cleanly before raising
        raise CameraError(
            f"{port} opened but the camera firmware did not answer. "
            "Is firmware/esp32_camera flashed?"
        )

    def close(self):
        """Closes the serial port if it's currently open."""
        if self.ser is not None:        # Only try to close if we actually opened it
            try:
                self.ser.close()        # Release the port so other processes can use it
            finally:
                self.ser = None         # Always clear the reference, even if close() raised

    def __enter__(self):
        """Opens the connection when used as 'with EspCamera() as cam:'"""
        self.open()     # Connect to the board
        return self     # Return self so the 'as cam' part works

    def __exit__(self, *exc):
        """Closes the connection when the 'with' block exits, even if an exception occurred."""
        self.close()    # Always disconnect cleanly


    # ── Low-level serial protocol ─────────────────────────────────────────────

    def _readline(self, deadline):
        """
        Reads one complete newline-terminated line from the serial port.

        Keeps accumulating bytes until it gets a newline or the deadline passes.
        Returns the stripped text string, or None if it timed out.
        """
        buf = b""                               # Accumulate raw bytes here until we see a newline
        while time.monotonic() < deadline:      # Keep reading until we run out of time
            buf += self.ser.readline()          # Read up to a newline (or timeout)
            if buf.endswith(b"\n"):             # Got a complete line?
                return buf.decode("utf-8", "replace").strip()   # Decode and strip whitespace including the newline
        return None                             # Timed out without getting a complete line

    def _command(self, cmd, expect, timeout=3.0, quiet=False):
        """
        Sends a text command and returns the first reply line starting with 'expect'.

        Flushes stale input first so leftover bytes from a previous command
        don't confuse the parser. Lines starting with ERR raise CameraError.
        Other lines are passed to the log callback unless quiet=True.

        Returns the matching line string, or None if the timeout expired.
        """
        self.ser.reset_input_buffer()           # Throw away any bytes left over from previous commands
        self.ser.write((cmd + "\n").encode())   # Send the command as UTF-8 text with a newline terminator

        deadline = time.monotonic() + timeout   # Absolute time by which we must have received a reply
        while True:
            line = self._readline(deadline)     # Read the next line from the board
            if line is None:
                return None                     # Deadline passed before we got a matching reply
            if line.startswith(expect):
                return line                     # This is the reply we were waiting for
            if line.startswith("ERR"):
                raise CameraError(line[4:] or "camera error")  # Board reported an error — raise it immediately
            if line and not quiet:
                self.log(line.lstrip("# "))     # Lines starting with "# " are log messages — strip the prefix before forwarding

    def info(self):
        """
        Asks the board for its hardware information and returns it as a dict.

        The board replies with a line like:
          INFO chip=ESP32-S3 rev=0 psram=8388608 sensor=0x5640 size=QSXGA max=QSXGA quality=10

        This gets parsed into:
          {'chip': 'ESP32-S3', 'rev': '0', 'psram': '8388608', ...}
        """
        line = self._command("INFO", expect="INFO")     # Send INFO, wait for a line starting with "INFO"
        if line is None:
            raise CameraError("No answer to INFO")      # Board didn't respond in time
        return dict(kv.split("=", 1) for kv in line.split()[1:] if "=" in kv)  # Parse "key=value" pairs; skip the leading "INFO" word


    # ── Image capture ─────────────────────────────────────────────────────────

    def capture(self, size=None, quality=None, progress=None, timeout=60, fast=False):
        """
        Takes a JPEG photo and returns (jpeg_bytes, width, height).

        size     — frame size name from SIZES, or None for the camera's maximum
        quality  — JPEG quality 4–63 (lower = better image, bigger file), or None for default
        progress — optional callable(0.0–1.0) called during transfer for a progress bar
        timeout  — maximum seconds to wait for the whole transfer to finish
        fast     — True = use the most recent buffered frame (no waiting for a fresh one)
                   This roughly doubles the frame rate for live previews.

        Size and quality are always sent explicitly in the command even if unchanged,
        because the board remembers the last settings and they might differ from what
        we expect (for example, after a full-size photo at a different quality).
        """
        size    = (size or self.max_size).upper()   # Use the board's max if none given; force uppercase to match the firmware
        quality = int(quality or DEFAULT_QUALITY)   # Default to the best quality if none given
        cmd     = f"CAP {size} {quality}"           # Build the command string
        header  = None                              # Will hold the "IMG ..." reply line

        if fast and self.fast_ok:                   # Try FAST mode if it was requested and the board supports it
            try:
                header = self._command(cmd + " FAST", expect="IMG ", timeout=40)   # 40 s is generous — large frames take time
            except CameraError as e:
                if "FAST" not in str(e):
                    raise                           # Something else went wrong — re-raise immediately
                self.fast_ok = False                # Board rejected FAST — it's older firmware; switch to normal mode permanently

        if header is None and not (fast and self.fast_ok):  # No FAST reply, or FAST wasn't requested — do a normal capture
            header = self._command(cmd, expect="IMG ", timeout=40)   # Up to 40 s — firmware retries with more compression if the frame is too large

        if header is None:
            raise CameraError("The camera did not answer")  # Neither FAST nor normal got a reply

        try:
            _, n, w, h, crc = header.split()                    # Parse "IMG <bytes> <width> <height> <crc32>"
            n, w, h, crc = int(n), int(w), int(h), int(crc, 16)    # Convert from strings to numbers; CRC is hex
        except ValueError:
            raise CameraError(f"Bad reply from camera: {header!r}")    # Unexpected format — probably a firmware mismatch

        # Sanity-check the header values before we try to read that many bytes.
        # A bogus size (negative or absurdly large) would cause _receive to either
        # hang forever or allocate gigabytes of RAM.
        MAX_BYTES = 30 * 1024 * 1024  # 30 MB upper limit — well above any real 5 MP JPEG
        if not (1 <= n <= MAX_BYTES and 1 <= w <= 10000 and 1 <= h <= 10000):
            raise CameraError(
                f"Camera header has unreasonable values: {n} bytes, {w}×{h} px"
            )

        data = self._receive(n, crc, timeout, progress)     # Read the binary image data and verify its checksum

        if not data.startswith(b"\xff\xd8"):                # Every valid JPEG starts with these two bytes (the SOI marker)
            raise CameraError("Camera did not send a JPEG") # Something is badly wrong if this check fails

        return data, w, h   # Return the JPEG bytes and the frame dimensions

    def capture_raw(self, progress=None, timeout=120):
        """
        Takes a full-resolution uncompressed greyscale photo.

        Returns (numpy_array, width, height) where the array is (height, width)
        uint8 — one byte per pixel, no colour. Data Matrix codes only need
        greyscale, and skipping colour halves the data size from ~10 MB to ~5 MB
        which is what fits in the ESP32-S3's 8 MB PSRAM.

        Raises CameraError on firmware versions that don't support the RAW command.
        """
        import numpy as np  # Import here to avoid a top-level dependency when this method isn't used

        header = self._command("RAW", expect="RAW ", timeout=40)    # Send RAW command; up to 40 s for the board to respond
        if header is None:
            raise CameraError("The camera did not answer")          # Timeout — board probably has older firmware

        try:
            _, n, w, h, crc = header.split()[:5]                        # Parse "RAW <bytes> <width> <height> <crc32> GRAY"
            n, w, h, crc = int(n), int(w), int(h), int(crc, 16)        # Convert strings to numbers
        except ValueError:
            raise CameraError(f"Bad reply from camera: {header!r}")     # Unexpected format

        # Sanity-check before reading — prevents a corrupt header from hanging the transfer
        MAX_RAW = 10 * 1024 * 1024  # 10 MB = 3200×3200 greyscale — comfortably above 5 MP greyscale (~4.9 MB)
        if not (1 <= n <= MAX_RAW and 1 <= w <= 10000 and 1 <= h <= 10000):
            raise CameraError(
                f"RAW header has unreasonable values: {n} bytes, {w}×{h} px"
            )

        if n != w * h:                                                      # Sanity check: greyscale = exactly one byte per pixel
            raise CameraError(f"Raw photo has {n} bytes, expected {w}×{h}")

        data = self._receive(n, crc, timeout, progress)                 # Receive and verify the raw pixel data

        return np.frombuffer(data, np.uint8).reshape(h, w), w, h        # Convert the flat byte stream into a 2D pixel array and return it

    def photo(self, progress=None):
        """
        Takes the best possible photo the camera can produce.

        Tries RAW (uncompressed full-resolution greyscale saved as PNG) first —
        that's completely lossless and ideal for the Data Matrix decoder.
        Falls back to a top-quality JPEG if the firmware doesn't support RAW.

        Returns (file_bytes, extension, width, height).
        """
        try:
            img, w, h = self.capture_raw(progress=progress)    # Try the uncompressed path first
        except TransferStalled:
            raise   # Transfer stalls need to be retried by the caller — don't swallow them
        except CameraError as e:
            if "RAW" not in str(e) and "raw" not in str(e):
                raise   # This is some other camera error, not a missing RAW command — re-raise it
            self.log(f"{e}: taking a JPEG instead")             # RAW not supported — log it and fall back
            data, w, h = self.capture(progress=progress)        # Take a top-quality JPEG instead
            return data, "jpg", w, h                            # Return the JPEG bytes with the .jpg extension

        import cv2 as cv    # Import here to avoid a top-level dependency when this method isn't used
        ok, png = cv.imencode(".png", img, [cv.IMWRITE_PNG_COMPRESSION, 3])     # Encode the greyscale array as lossless PNG; compression level 3 = good balance of size and speed
        if not ok:
            raise CameraError("Could not encode the photo as PNG")  # Shouldn't happen but guard anyway

        return png.tobytes(), "png", w, h   # Return the PNG bytes with the .png extension


    # ── Binary data transfer ──────────────────────────────────────────────────

    def _receive(self, n, crc, timeout, progress):
        """
        Reads exactly n bytes of image data, then verifies the CRC and END marker.

        Raises TransferStalled if data stops arriving mid-way (usually a USB hiccup
        — retrying once almost always fixes it).
        Raises CameraError if the final checksum doesn't match.
        """
        data      = bytearray()         # Grows as bytes arrive
        deadline  = time.monotonic() + timeout  # Hard deadline for the whole transfer
        last_data = time.monotonic()    # Timestamp of the last time we received any bytes

        while len(data) < n:            # Keep reading until we have all n bytes
            now = time.monotonic()

            if now > deadline or now - last_data > 5:   # Overall timeout or 5-second stall between chunks
                raise TransferStalled(
                    f"Photo transfer stopped ({len(data)} of {n} bytes)"    # Include progress so the error is informative
                )

            chunk = self.ser.read(min(65536, n - len(data)))    # Read up to 64 KB at a time, but never more than what's still missing
            if chunk:                               # Did any bytes arrive?
                last_data = time.monotonic()        # Reset the stall timer
                data += chunk                       # Append the new bytes
                if progress:
                    progress(len(data) / n)         # Update the progress bar if one was provided (0.0 to 1.0)

        # Read until we find the "END" marker, skipping blank lines and any log
        # messages the firmware sends as separators between the data and the marker.
        # The old two-readline approach only handled exactly one blank line; this
        # loop handles any number of separators and is robust to firmware verbosity.
        tail       = None
        end_dl     = time.monotonic() + 3  # Give the firmware 3 seconds to send END after the data
        while time.monotonic() < end_dl:
            line = self._readline(end_dl)   # Read one line, respecting the deadline
            if line is None:
                break               # Deadline passed without a complete line — fall through to the error below
            if line == "END":
                tail = line         # Found it — stop reading
                break
            # Any other line (blank or log message) is a separator — skip it and keep looking

        if tail != "END":
            raise CameraError("Photo transfer did not finish cleanly")  # END not received — something went wrong

        if zlib.crc32(data) != crc:                 # Compute the checksum of what we received and compare with what the board sent
            raise CameraError("Photo was damaged in transfer (checksum mismatch)")  # Bytes were corrupted in transit

        return bytes(data)      # Return immutable bytes — the caller can do whatever it wants with them


# ── Convenience functions ─────────────────────────────────────────────────────

def capture_to_file(port=None, folder=CAPTURE_DIR, size=None, quality=None,
                    progress=None, log=None, jpeg=False):
    """
    Opens the camera, takes one photo, saves it to disk, and returns the file path.

    Saves as lossless PNG by default. Pass jpeg=True (or specify size/quality)
    to save as JPEG instead.
    Automatically retries once if the transfer stalls.
    """
    jpeg = jpeg or size is not None or quality is not None   # Force JPEG mode if any JPEG-specific options were given

    for attempt in (1, 2):      # Try up to twice — once for the initial attempt, once for a stall retry
        try:
            with EspCamera(port, log=log) as cam:   # Open a camera connection (auto-detects if port is None)
                if jpeg:
                    data, w, h = cam.capture(size=size, quality=quality, progress=progress)  # JPEG path
                    ext = "jpg"             # Mark the extension for the file saver
                else:
                    data, ext, w, h = cam.photo(progress=progress)  # RAW/PNG path — ext is set by photo() itself
            break   # Transfer succeeded — exit the retry loop
        except TransferStalled as e:
            if attempt == 2:
                raise               # Second attempt also stalled — give up and let the caller handle it
            if log:
                log(f"{e}, trying again")   # Tell the user we're retrying

    path = save_photo(data, folder, ext)    # Write the bytes to a time-stamped file
    if log:
        log(f"Saved {w}×{h} photo, {len(data) // 1024} KB")    # Confirm the save with dimensions and file size
    return path     # Return the full file path so the caller can open or decode it


def save_photo(data, folder=CAPTURE_DIR, ext="jpg"):
    """
    Writes raw image bytes to a new time-stamped file and returns the full path.

    Creates the destination folder if it doesn't exist.
    If two photos are taken in the same second, appends _2, _3, etc.
    """
    os.makedirs(folder, exist_ok=True)  # Create the captures folder if it doesn't exist yet; no error if it already does

    stamp = datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")  # Build a timestamp like "2026-12-29_14-05-33"
    path  = os.path.join(folder, f"camera_{stamp}.{ext}")          # Full path for the new file

    n = 2                               # Suffix counter for collision avoidance
    while os.path.exists(path):         # If a file with this name already exists (two photos in the same second)
        path = os.path.join(folder, f"camera_{stamp}_{n}.{ext}")   # Try adding _2, _3, etc.
        n += 1                          # Increment the suffix each time

    with open(path, "wb") as f:     # Open the file in binary write mode
        f.write(data)               # Write the raw image bytes

    return path     # Return the path so the caller knows where the file ended up


# ── Command-line entry point ──────────────────────────────────────────────────

def main():
    import argparse
    ap = argparse.ArgumentParser(
        description=__doc__,                                # Use this module's docstring as the help text
        formatter_class=argparse.RawDescriptionHelpFormatter,   # Keep the formatting in the docstring intact
    )
    ap.add_argument("--port",    help="serial port, e.g. /dev/ttyACM0 (default: auto)")
    ap.add_argument("--size",    choices=SIZES, help="photo size (default: largest)")
    ap.add_argument("--quality", type=int, help="JPEG quality 4-63, lower is better")
    ap.add_argument("--jpeg",    action="store_true", help="save a JPEG instead of an uncompressed PNG")
    ap.add_argument("--out",     default=CAPTURE_DIR, help="folder for the photo")
    ap.add_argument("--info",    action="store_true", help="only print board info")
    ap.add_argument("--decode",  action="store_true", help="decode the photo to CSV")
    ap.add_argument("--layout",  default="96", help="rack format for --decode")
    a = ap.parse_args()     # Parse the command-line arguments

    try:
        if a.info:                                  # --info flag: just print what the board says about itself
            with EspCamera(a.port, log=print) as cam:   # Open the camera; log messages go straight to stdout
                print(f"Port: {cam.port}")              # Print which port we connected to
                for k, v in cam.info().items():         # Print each key-value pair from the INFO response
                    print(f"  {k}: {v}")
            return                                  # Done — exit without taking a photo

        last = [-1]     # Mutable container so the nested function can update the last-printed percentage

        def prog(frac):
            pct = int(frac * 100)           # Convert 0.0–1.0 fraction to 0–100 integer percentage
            if pct // 10 != last[0]:        # Only print when we cross a 10% boundary (0%, 10%, 20%, ...)
                last[0] = pct // 10         # Update so we don't print the same percentage twice
                print(f"  receiving… {pct}%")   # Show the user that bytes are flowing

        path = capture_to_file(a.port, a.out, a.size, a.quality, prog, log=print, jpeg=a.jpeg)  # Take the photo and save it
        print(path)     # Print the full path to the saved file

    except CameraError as e:
        raise SystemExit(f"Error: {e}")     # Print the error and exit with a non-zero status code

    if a.decode:                # --decode flag: also run the Data Matrix decoder on the saved photo
        import cv2 as cv
        import DataMatrix_Decode as dm
        from CSV import save_csv

        r    = dm.decode_rack(path, layout=a.layout)    # Decode the Data Matrix codes in the photo
        base = path.rsplit(".", 1)[0]                   # Strip the extension to build sibling filenames
        print(r.summary())                              # Print a text summary of what was found
        save_csv(r, base + ".csv")                      # Save the results as a CSV file next to the photo
        cv.imwrite(base + "_found.png", dm.annotate(r)) # Save an annotated image showing which codes were found
        print(base + ".csv")                            # Print the CSV path so the caller knows where to find it


if __name__ == "__main__":
    main()  # Run the command-line interface only when this script is executed directly
