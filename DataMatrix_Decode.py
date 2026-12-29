"""
SBS-format rack Data Matrix decoder (engine).

Import it and call decode_rack(path_or_image, layout="96"), or run it from the
command line:  python DataMatrix_Decode.py photo.jpg [more photos...]

How it works, in short:
  1. One fast zxing pass over the whole photo (both white-on-black and
     black-on-white codes).
  2. The well grid is fitted to the decoded codes (pitch from the photo's
     own repeating pattern, then a least-squares fit, so a slightly rotated
     or scaled rack still lines up). Works for full AND sparse racks.
  3. Every well is checked for a code-like patch, so a well is reported as
     OK, NO READ (a code is there but could not be read) or EMPTY.
  4. Only the NO READ wells are retried, one small crop at a time, with a
     list of image clean-ups (contrast, thresholds, dot-joining for
     dot-peened codes, upscaling). Each well and the whole retry stage have a
     time limit, so the scan never hangs on a bad code.
  5. Results are checked for duplicates and for codes that don't look like
     the rest of the rack.
"""
from __future__ import annotations  # lets us write type hints like Well without quoting them

import time              # used to measure how long each step takes and enforce per-well time limits
from dataclasses import dataclass, field  # clean way to define the Well and RackResult data structures
from typing import Optional              # Optional[X] means the value can be X or None

import cv2 as cv    # OpenCV — image loading, resizing, blurring, Canny edge detection, etc.
import numpy as np  # NumPy — all the grid maths, autocorrelation, least-squares fitting

try:
    import zxingcpp   # the barcode reader that handles Data Matrix (and 1D codes for the rack label)
except ImportError:  # lets the module import (and the UI start) without it
    zxingcpp = None  # gracefully degrade — the UI will show an install hint if the user tries to scan

# --------------------------------------------------------------------------
# Rack formats (rows, columns). SBS footprint, A1 top-left.
LAYOUTS = {
    "96":  (8, 12),   # standard 96-well SBS rack
    "48":  (6, 8),    # half-height rack
    "24":  (4, 6),    # quarter rack
    "12":  (3, 4),    # small test rack
    "6":   (2, 3),    # six-tube strip
    "384": (16, 24),  # high-density 384-well rack
}

ROW_LETTERS = "ABCDEFGHIJKLMNOP"  # used to build well labels (A1, B3, P24, …) — 16 letters covers up to 384-well

# Speed presets: (seconds per well, seconds for the whole retry stage)
# Fast is for quick screening; Thorough gives the decoder more time to crack hard codes
SPEED_PRESETS = {
    "Fast":      (0.25, 3.0),   # up to 0.25 s per hard code, 3 s total for retries
    "Balanced":  (0.6,  8.0),   # the default — good accuracy without being slow
    "Thorough":  (1.2, 15.0),   # maximum effort — worth it for dot-peened or smudged codes
}

# Status constants — these strings flow through the entire codebase as a simple enum
OK, NOREAD, EMPTY, DUPLICATE, CHECK, MANUAL = (
    "ok", "noread", "empty", "duplicate", "check", "manual")


@dataclass
class Well:
    row: int                     # 0-based row index (A=0, B=1, …)
    col: int                     # 0-based column index (1=0, 2=1, …)
    text: Optional[str] = None   # the decoded barcode string; None if the well is empty or unread
    status: str = EMPTY          # one of the status constants above; EMPTY until proven otherwise
    center: tuple = (0.0, 0.0)   # (x, y) pixel position of this well's centre in the full photo
    quad: Optional[np.ndarray] = None  # 4 corner points of the decoded code (from zxing), used for the annotated overlay
    retried: bool = False        # True if this well needed a targeted retry pass to be read
    manual: bool = False         # True if the user typed or scanned the code in by hand

    @property
    def label(self) -> str:
        # Build the human-readable label, e.g. "A1", "H12", "P24"
        return f"{ROW_LETTERS[self.row]}{self.col + 1}"


@dataclass
class RackResult:
    path: str                             # filesystem path of the photo that was decoded
    rows: int                             # number of rows in the rack (e.g. 8 for a 96-well rack)
    cols: int                             # number of columns in the rack (e.g. 12 for a 96-well rack)
    wells: list = field(default_factory=list)   # row-major list of Well objects: wells[r*cols + c]
    pitch: float = 0.0                    # centre-to-centre distance between adjacent wells in pixels
    seconds: float = 0.0                  # total time the decode took, in seconds
    message: str = ""                     # any notes from the decoder (rotation warnings, partial reads, etc.)
    rack_id: Optional[str] = None         # text from a 1D barcode on the side of the rack, if one was found
    image: Optional[np.ndarray] = None    # original BGR photo — kept so we can crop individual wells for the UI

    def well(self, r, c) -> Well:
        # Convenience accessor so the caller doesn't need to know the flat array layout
        return self.wells[r * self.cols + c]

    def grid(self):
        """List of rows, each a list of text (None where nothing was read)."""
        return [[self.well(r, c).text for c in range(self.cols)]
                for r in range(self.rows)]

    def counts(self):
        # Count how many wells are in each status — used for the UI chips and the summary line
        out = {OK: 0, NOREAD: 0, EMPTY: 0, DUPLICATE: 0, CHECK: 0, MANUAL: 0}
        for w in self.wells:
            out[w.status] += 1   # increment the counter for whatever status this well has
        return out

    def summary(self) -> str:
        # Build a one-line human-readable summary, e.g. "88/96 tubes read · no read: B4, C7 · 2 empty · 3.2 s"
        c = self.counts()
        read = c[OK] + c[CHECK] + c[DUPLICATE] + c[MANUAL]  # everything that has a text value
        tubes = read + c[NOREAD]   # total tubes present (read + couldn't read)
        parts = [f"{read}/{tubes} tubes read"]
        if c[NOREAD]:
            bad = ", ".join(w.label for w in self.wells if w.status == NOREAD)
            parts.append(f"no read: {bad}")   # list the problem wells by label
        if c[DUPLICATE]:
            parts.append(f"{c[DUPLICATE]} duplicate")
        if c[CHECK]:
            parts.append(f"{c[CHECK]} to check")
        parts.append(f"{c[EMPTY]} empty")
        parts.append(f"{self.seconds:.1f} s")   # always include the scan time
        return " · ".join(parts)   # separate each piece with a middle dot


# --------------------------------------------------------------------------
# zxing helpers

def _zx_read(img, invert=False, pure=False, max_symbols=0, **extra):
    """Read Data Matrix codes; copes with older/newer zxing-cpp versions."""
    if zxingcpp is None:
        raise RuntimeError("zxing-cpp is not installed (pip install zxing-cpp)")
    if invert:
        img = cv.bitwise_not(img)   # flip black and white — some codes print white-on-black
    # Build the keyword dict; older versions of zxing-cpp don't accept all of these
    kw = dict(formats=zxingcpp.BarcodeFormat.DataMatrix, try_rotate=True,
              try_downscale=True, is_pure=pure, **extra)
    if max_symbols:
        kw["max_number_of_symbols"] = max_symbols   # limit how many codes we look for in one call
    # Build a cascade of option dicts from most capable to least; we try each until one doesn't throw TypeError
    base = [kw,
            {k: v for k, v in kw.items() if k != "max_number_of_symbols"},
            {k: v for k, v in kw.items() if k not in extra and
             k != "max_number_of_symbols"}]
    attempts = [{"try_invert": False, **a} for a in base] + base + \
        [{"formats": kw["formats"]}]  # last resort: bare minimum args that every version accepts
    for a in attempts:
        try:
            return zxingcpp.read_barcodes(img, **a)   # try this set of options
        except TypeError:
            continue   # this version of zxing-cpp doesn't know that keyword — try the next set
    return []   # nothing worked — return empty list so the caller can carry on


def _quad(r):
    # Extract the four corner coordinates of a decoded code as a (4, 2) float32 array
    p = r.position
    return np.array([(p.top_left.x, p.top_left.y), (p.top_right.x, p.top_right.y),
                     (p.bottom_right.x, p.bottom_right.y),
                     (p.bottom_left.x, p.bottom_left.y)], np.float32)


def _sharpen(g, amount=1.5, sigma=2.0):
    # Unsharp mask: add the difference between the original and a blurred version back in
    return cv.addWeighted(g, 1 + amount, cv.GaussianBlur(g, (0, 0), sigma), -amount, 0)


def _full_pass(gray):
    """
    Whole-photo passes, both polarities. The plain pass catches most codes;
    sharpened / denoised / upscaled / deblurred passes rescue soft focus and
    smudges.
    All are cheap (tens of ms each). Returns list of (cx, cy, text, quad).
    """
    found = []  # accumulates (centre_x, centre_y, text, quad) for every code seen across all passes

    def add(results, scale):
        # Add zxing results to 'found', de-duplicating codes seen by earlier passes
        for r in results:
            if not r.text:
                continue   # ignore empty results (zxing sometimes returns them)
            q = _quad(r) / scale   # un-scale the corners back to original-image pixels
            cx, cy = q.mean(axis=0)   # centre of the code
            size = np.linalg.norm(q[0] - q[2])   # rough code diameter (diagonal)
            # If another pass already found this code, skip it — same text and close position
            if any(t == r.text and np.hypot(cx - x, cy - y) < size
                   for x, y, t, _ in found):
                continue
            found.append((float(cx), float(cy), r.text, q))

    sharp = _sharpen(gray)   # pre-sharpened version — used by several passes below
    # Upscale to 1.5× only if the photo is smaller than 3000 px wide — avoids wasting time on huge files
    up = cv.resize(sharp, None, fx=1.5, fy=1.5, interpolation=cv.INTER_CUBIC) \
        if max(gray.shape) < 3000 else None
    # Build the list of passes: (image, scale_used, extra_zxing_opts)
    passes = [(gray, 1.0, {}), (sharp, 1.0, {"try_denoise": True})]
    # Deblurred passes rescue codes that a soft lens or slight defocus smeared, especially at the frame edges
    for sigma in (2.5, 4.0):
        passes.append((_deblur(gray, sigma, 8), 1.0, {}))   # two deblur strengths
    if up is not None:
        passes.append((up, 1.5, {"try_denoise": True}))   # 1.5× upscale helps small codes
    for img, scale, opts in passes:
        for inv in (False, True):
            add(_zx_read(img, invert=inv, **opts), scale)   # try both normal and inverted polarity
    return found


def _rack_barcode(gray):
    """Text of a linear (1D) barcode in the photo, e.g. the rack ID label."""
    fmt = None
    # The linear code format name changed between zxing-cpp versions — try both
    for name in ("LinearCodes", "AllLinear"):
        fmt = getattr(zxingcpp.BarcodeFormat, name, None)
        if fmt is not None:
            break   # found the right attribute name for this version
    if fmt is None:
        return None   # this version of zxing-cpp doesn't expose linear codes at all
    try:
        for r in zxingcpp.read_barcodes(gray, formats=fmt):
            if r.text:
                return r.text   # return the first 1D code found (there's usually at most one)
    except Exception:
        pass   # any error — just carry on without a rack ID
    return None


# --------------------------------------------------------------------------
# Grid geometry

def _autocorr(gray, smooth):
    """Normalised autocorrelation of the x and y edge profiles, summed."""
    g = gray.astype(np.float32)   # promote to float so the edge filters don't clip
    gx = np.abs(cv.Sobel(g, cv.CV_32F, 1, 0, ksize=3)).mean(axis=0)   # mean horizontal edge energy per column
    gy = np.abs(cv.Sobel(g, cv.CV_32F, 0, 1, ksize=3)).mean(axis=1)   # mean vertical edge energy per row

    def ac(p):
        # Subtract a Gaussian-smoothed trend (slow background variation) so only the periodic part remains
        p = p - cv.GaussianBlur(p.reshape(1, -1), (0, 0), sigmaX=smooth).ravel()
        p = p - p.mean()   # remove any remaining DC offset
        n = len(p)
        f = np.fft.rfft(p, 2 * n)   # zero-pad to 2N to avoid circular wrap-around artefacts
        a = np.fft.irfft(f * np.conj(f))[:n]   # power spectrum → autocorrelation, keep first half
        return a / (a[0] + 1e-9)   # normalise so the zero-lag peak is always 1

    ax, ay = ac(gx), ac(gy)   # autocorrelation in both directions
    n = min(len(ax), len(ay))  # trim to the same length (they should be nearly equal)
    return ax[:n] + ay[:n]    # sum: a pitch that shows up in both directions scores highest


def _peaks(score, lo, hi, k=4):
    """Up to k local maxima of score in [lo, hi), best first, sub-pixel."""
    hi = min(hi, len(score) - 1)   # don't go past the end of the array
    out = []
    for i in range(max(lo, 1), hi):
        if score[i] >= score[i - 1] and score[i] >= score[i + 1]:
            # Parabolic interpolation for sub-pixel accuracy
            s0, s1, s2 = score[i - 1], score[i], score[i + 1]
            d = s0 - 2 * s1 + s2   # second derivative (negative at a peak)
            off = 0.5 * (s0 - s2) / d if d < 0 else 0.0   # sub-pixel offset from the integer peak
            out.append((float(s1), i + off))
    out.sort(reverse=True)   # strongest peaks first
    return [p for _, p in out[:k]]   # return only the positions, not the scores


def _estimate_pitch(gray, rows, cols, codes):
    """
    Well pitch (centre-to-centre distance) in pixels.
    With codes: search between 1.8x and 5x the code size (tubes are always a
    few code-widths apart), and pick the candidate that best explains the
    distances between neighbouring codes. Without codes: guess from the
    photo size, assuming the rack roughly fills it.
    """
    h, w = gray.shape
    if codes:
        # Estimate the code size from the median diagonal across all found codes
        side = float(np.median([(np.linalg.norm(q[0] - q[1]) +
                                 np.linalg.norm(q[1] - q[2])) / 2
                                for *_, q in codes]))
        lo, hi = int(side * 1.8), int(side * 5.0) + 2   # pitch must be between 1.8× and 5× the code size
        smooth = side * 2.5   # autocorrelation smoothing scale — removes within-code periodicity
    else:
        side = None
        guess = min(w / cols, h / rows)   # rough guess: rack fills the frame
        lo, hi = int(guess * 0.5), int(guess * 1.15) + 2
        smooth = guess
    # Find autocorrelation peaks in the plausible pitch range
    cands = _peaks(_autocorr(gray, smooth), lo, hi) if lo < hi else []

    # Measure nearest-neighbour distances between decoded codes — these should be integer multiples of the pitch
    nn = []
    if len(codes) >= 2:
        pts = np.array([(c[0], c[1]) for c in codes])
        d = np.linalg.norm(pts[None] - pts[:, None], axis=2)   # pairwise distance matrix
        np.fill_diagonal(d, np.inf)   # ignore distance from a point to itself
        nn = d.min(axis=1)   # nearest-neighbour distance for each code
        nn = nn[nn < 12 * (side or hi)]   # discard outliers (codes from a different rack)

    def misfit(p):
        # How well does pitch p explain the nearest-neighbour distances?
        # Perfect: every distance is an exact multiple of p → misfit = 0
        if len(nn) == 0:
            return 0.0
        k = np.maximum(1, np.round(nn / p))   # nearest integer multiple of p
        return float(np.mean(np.abs(nn / p - k)))   # mean fractional error

    if len(nn):
        # The shortest neighbour distance is often exactly one pitch — add it as a candidate
        cands += [float(v) for v in nn if lo <= v <= hi]
    if not cands:
        # Complete fallback: no autocorrelation peaks and no codes — just use the image geometry
        return side * 2.6 if side else max(8.0, min(w / cols, h / rows))
    # Pick the candidate with the smallest misfit; ties broken by autocorrelation order (strongest first)
    best = min(range(len(cands)), key=lambda i: (round(misfit(cands[i]), 2), i))
    p = cands[best]
    if len(nn):   # refine with the neighbour distances that are closest to exactly one pitch
        one = nn[np.abs(nn / p - 1) < 0.15]
        if len(one) >= 2:
            p = float(np.median(one))   # median is robust to stray outliers
    return p


def _fit_lattice(pts, pitch):
    """
    pts: Nx2 code centres. Returns (A, idx) where A is a 3x2 affine matrix with
    [x, y] = [1, col, row] @ A and idx the integer (col, row) of each point,
    relative to an arbitrary origin.
    """
    pts = np.asarray(pts, np.float64)
    # Start from the code closest to the median — this avoids outlier codes messing up the initial guess
    ref = pts[np.argmin(np.linalg.norm(pts - np.median(pts, axis=0), axis=1))]
    ang = _estimate_angle(pts, pitch)   # estimate the rack's tilt angle
    ca, sa = np.cos(ang), np.sin(ang)
    # Initial affine matrix: origin at ref, axes aligned with the estimated angle
    A = np.array([[ref[0], ref[1]], [pitch * ca, pitch * sa],
                  [-pitch * sa, pitch * ca]])
    # Grow outwards from the centre code in increasingly large circles, refitting at each radius.
    # This prevents small rotation/scale errors from accumulating across a large rack.
    dist = np.linalg.norm(pts - ref, axis=1)
    for radius in (2.5, 4.5, 7.5, 1e9):
        sel = dist <= radius * pitch   # select codes within this radius
        if sel.sum() >= 4:
            A, _ = _fit_subset(pts[sel], A, pitch)   # refit using only the nearby codes
    return _fit_subset(pts, A, pitch)   # final fit using all codes


def _estimate_angle(pts, pitch):
    """Rack rotation from neighbouring codes (radians, within ±45°)."""
    if len(pts) < 2:
        return 0.0   # can't estimate an angle from a single point
    d = pts[None, :, :] - pts[:, None, :]   # displacement vectors between all pairs
    dist = np.linalg.norm(d, axis=2)
    np.fill_diagonal(dist, np.inf)   # ignore self-pairs
    vecs = []
    for i in range(len(pts)):
        j = int(np.argmin(dist[i]))   # index of the nearest code
        k = dist[i, j] / pitch        # how many pitches away is it?
        if abs(k - round(k)) < 0.25 and round(k) >= 1:
            vecs.append(d[i, j])   # only use vectors that are close to an integer multiple of the pitch
    if not vecs:
        return 0.0   # no reliable neighbours — assume no rotation
    a = np.arctan2([v[1] for v in vecs], [v[0] for v in vecs])
    # Average on the 4θ circle so that 0°, 90°, 180°, 270° all map to the same angle
    m = np.arctan2(np.sin(4 * a).mean(), np.cos(4 * a).mean()) / 4
    return float(m)


def _fit_subset(pts, A, pitch):
    idx = None
    for _ in range(6):   # iterate up to 6 times; usually converges in 2–3
        # Invert the current affine map to get fractional lattice coordinates for each code
        M = A[1:].T                      # 2×2 matrix: [dx,dy] = M @ [col,row]
        inv = np.linalg.inv(M)
        rel = (pts - A[0]) @ inv.T       # fractional lattice coordinates (col, row) for each point
        new_idx = np.round(rel).astype(int)   # snap to integer lattice positions
        if idx is not None and np.array_equal(new_idx, idx):
            break   # lattice indices haven't changed — we've converged
        idx = new_idx
        X = np.column_stack([np.ones(len(pts)), idx[:, 0], idx[:, 1]])   # design matrix for least-squares
        uniq_c, uniq_r = len(set(idx[:, 0])), len(set(idx[:, 1]))
        if len(pts) >= 4 and uniq_c >= 2 and uniq_r >= 2:
            A_new, *_ = np.linalg.lstsq(X, pts, rcond=None)   # least-squares affine fit
            # Reject fits where the scale drifted more than 25% or the shear is unreasonable
            sx, sy = np.linalg.norm(A_new[1]), np.linalg.norm(A_new[2])
            if 0.75 * pitch < sx < 1.25 * pitch and 0.75 * pitch < sy < 1.25 * pitch:
                A = A_new   # accept the new fit and iterate again
                continue
        # Too few points or bad fit: update only the translation, keep the pitch and angle
        A = A.copy()
        A[0] = (pts - idx @ A[1:]).mean(axis=0)   # least-squares translation given fixed axes
    return A, idx


def _band_energy(gray, A, rows, cols, idx_range_c, idx_range_r):
    """Edge energy per lattice column/row band; used to find the rack edges."""
    # Edge map: bright pixels wherever there's a sharp transition (tube walls, code modules, labels)
    g = cv.Canny(cv.GaussianBlur(gray, (5, 5), 0), 40, 120).astype(np.float32)
    h, w = gray.shape
    pitch = (np.linalg.norm(A[1]) + np.linalg.norm(A[2])) / 2   # average pitch from the fitted axes
    half = int(pitch * 0.45)   # half the size of the region to sample around each well centre

    def cell_energy(c, r):
        # Mean edge density in the patch around lattice position (c, r)
        x, y = np.array([1, c, r]) @ A   # pixel coordinates from lattice coordinates
        if not (0 <= x < w and 0 <= y < h):
            return -1.0      # well centre is outside the photo — count it as negative energy so it won't be chosen
        x0, x1 = max(0, int(x - half)), min(w, int(x + half))
        y0, y1 = max(0, int(y - half)), min(h, int(y + half))
        return float(g[y0:y1, x0:x1].mean())   # mean edge density in the well's patch

    # Average energy across each column band (all rows in that column) and each row band
    cE = {c: np.mean([cell_energy(c, r) for r in idx_range_r]) for c in idx_range_c}
    rE = {r: np.mean([cell_energy(c, r) for c in idx_range_c]) for r in idx_range_r}
    return cE, rE


def _choose_offset(lo, hi, n, energy):
    """Pick the n-wide window [o, o+n) containing [lo, hi] with most energy."""
    best, best_s = lo, -1e18   # start with the leftmost/topmost candidate
    for o in range(hi - n + 1, lo + 1):
        s = sum(energy.get(k, -1.0) for k in range(o, o + n))   # total energy in this window
        if s >= best_s:   # ties: codes start at row/col 1 (the >= keeps the later candidate which is towards the edge)
            best, best_s = o, s
    return best


# --------------------------------------------------------------------------
# Per-well helpers

def _crop(gray, cx, cy, half):
    # Safely crop a square patch centred on (cx, cy) — clamps to image boundaries
    h, w = gray.shape
    x0, y0 = max(0, int(cx - half)), max(0, int(cy - half))
    x1, y1 = min(w, int(cx + half)), min(h, int(cy + half))
    return gray[y0:y1, x0:x1], (x0, y0)   # return the crop and its top-left corner for coordinate mapping


def _code_score(gray, cx, cy, pitch):
    """How much a well centre looks like a 2D code (edge density x contrast)."""
    roi, _ = _crop(gray, cx, cy, pitch * 0.28)   # small patch — just the code, not the surrounding tube wall
    if roi.size == 0:
        return 0.0   # well is completely outside the photo
    e = cv.Canny(roi, 50, 150)   # find edges within the patch
    return float((e > 0).mean()) * float(roi.std())   # edge fraction × contrast = how "code-like" this patch is


def _deblur(g, sigma, iters=10):
    """Richardson-Lucy deconvolution for a Gaussian blur: recovers detail that
    a soft lens or slight defocus smeared (worst at the edges of a wide-angle
    photo), which plain sharpening can't."""
    img = g.astype(np.float32) / 255.0 + 1e-3   # normalise to [0,1] and add a tiny floor to avoid division by zero
    est = img.copy()   # start the estimate as the blurred image itself
    for _ in range(iters):
        # Richardson-Lucy update: divide the original by the re-blurred estimate, then blur again
        conv = cv.GaussianBlur(est, (0, 0), sigma)
        est *= cv.GaussianBlur(img / (conv + 1e-6), (0, 0), sigma)
    return np.clip(est * 255.0, 0, 255).astype(np.uint8)   # back to uint8


def _variants(roi):
    """Image clean-ups to try on a hard well, cheapest / most likely first."""
    """Yields (image, scale) pairs; scale maps back to the crop's pixels."""
    up = cv.resize(roi, None, fx=2, fy=2, interpolation=cv.INTER_CUBIC)   # 2× upscale — makes small codes easier to read
    yield up, 2
    yield _sharpen(up, 1.5, 3), 2         # mild sharpening — good for slightly soft focus
    yield _sharpen(up, 3.0, 4), 2         # aggressive sharpening — for noticeably out-of-focus codes
    yield _deblur(up, 2.0), 2             # RL deblur with a small sigma — slight defocus or lens softness
    yield _deblur(up, 3.5), 2             # RL deblur with a larger sigma — more severe defocus
    clahe = cv.createCLAHE(clipLimit=3.0, tileGridSize=(4, 4)).apply(up)
    yield clahe, 2                         # local contrast enhancement — helps low-contrast or faded codes
    # Otsu binarisation on the CLAHE image: threshold that maximises between-class variance
    _, otsu = cv.threshold(cv.GaussianBlur(clahe, (3, 3), 0), 0, 255,
                           cv.THRESH_BINARY + cv.THRESH_OTSU)
    yield otsu, 2
    # Morphological operations on the binary image to join broken dot-peened code modules
    for k in (3, 5, 7):
        ker = cv.getStructuringElement(cv.MORPH_ELLIPSE, (k, k))
        yield cv.morphologyEx(otsu, cv.MORPH_CLOSE, ker), 2   # closing: joins nearby dots
        yield cv.morphologyEx(otsu, cv.MORPH_OPEN, ker), 2    # opening: removes noise speckles
    # Adaptive threshold: each pixel is binarised relative to its local neighbourhood
    bs = max(11, (up.shape[0] // 6) | 1)   # block size must be odd and at least 11
    yield cv.adaptiveThreshold(up, 255, cv.ADAPTIVE_THRESH_GAUSSIAN_C,
                               cv.THRESH_BINARY, bs, 2), 2
    # Fixed global thresholds across the full brightness range — catches codes that none of the above helped
    for t in (90, 110, 130, 150, 170, 190):
        yield cv.threshold(up, t, 255, cv.THRESH_BINARY)[1], 2
    # 3× Lanczos upscale + median blur: last resort for very small or noisy codes
    up3 = cv.resize(roi, None, fx=3, fy=3, interpolation=cv.INTER_LANCZOS4)
    yield cv.medianBlur(up3, 3), 3


def _retry_well(gray, cx, cy, pitch, deadline):
    # Crop a slightly larger patch than used for detection — we want the full code with a small margin
    roi, (x0, y0) = _crop(gray, cx, cy, pitch * 0.5)
    if roi.size == 0:
        return None   # well is entirely outside the photo
    for img, scale in _variants(roi):
        for opts in _retry_options():
            for inv in (False, True):
                if time.perf_counter() > deadline:
                    return None   # time's up — give up on this well
                try:
                    res = _zx_read(img, invert=inv, **opts)
                except Exception:
                    res = []   # zxing threw an unexpected error — skip this variant
                for r in res:
                    if not r.text:
                        continue
                    # Map the code centre back to full-image coordinates and check it's actually in this well,
                    # not a neighbour's code peeking in at the edge of the crop
                    qx, qy = (_quad(r) / scale).mean(axis=0)
                    if np.hypot(x0 + qx - cx, y0 + qy - cy) < 0.3 * pitch:
                        return r.text   # confirmed: the code belongs to this well
    return None   # all variants exhausted — this well genuinely cannot be read


def _retry_options():
    """zxing settings to try on a hard well. try_denoise rescues codes with
    smudges or ink marks on them (needs zxing-cpp 2.3+; skipped if older)."""
    opts = [{}]   # always start with the default settings
    if zxingcpp is not None:
        opts.append({"try_denoise": True})   # denoising helps smudged or ink-contaminated codes
        # GlobalHistogram binariser: sometimes handles uneven lighting better than the default
        gh = getattr(getattr(zxingcpp, "Binarizer", None), "GlobalHistogram", None)
        if gh is not None:
            opts.append({"try_denoise": True, "binarizer": gh})
    return opts


def _signature(text):
    # Reduce a barcode to its structural pattern: letters → A, digits → 9, symbols unchanged
    # e.g. "AB1234-5" → "AA9999-9"  — used to detect codes that look different from the rest of the rack
    return "".join("A" if ch.isalpha() else "9" if ch.isdigit() else ch
                   for ch in text)


# --------------------------------------------------------------------------
# Main entry point

def load_image(path):
    """cv.imread that also works with non-ASCII paths on Windows."""
    data = np.fromfile(path, dtype=np.uint8)   # read raw bytes — works with any path encoding
    img = cv.imdecode(data, cv.IMREAD_COLOR)   # decode the image format (JPEG, PNG, etc.)
    if img is None:
        raise ValueError(f"Could not read image: {path}")
    return img


def decode_rack(source, layout="96", speed="Balanced", rotate180=False,
                progress=None, cancel=None) -> RackResult:
    """
    source:    file path or BGR/grayscale numpy image
    layout:    key of LAYOUTS ("96", "48", ...)
    speed:     key of SPEED_PRESETS
    rotate180: rack was scanned upside down (A1 bottom-right)
    progress:  optional callback(fraction 0..1, text)
    cancel:    optional callable returning True to stop early
    """
    t0 = time.perf_counter()   # start the clock — we report total scan time in the result
    rows, cols = LAYOUTS[layout]
    per_well, retry_total = SPEED_PRESETS[speed]   # unpack time limits for the chosen speed preset
    say = progress or (lambda f, t: None)   # no-op if no progress callback was given
    stop = cancel or (lambda: False)         # no-op cancel check if none was given

    path = source if isinstance(source, str) else "<image>"   # for the result's path field
    img = load_image(source) if isinstance(source, str) else source   # accept either a path or a numpy array
    if img.ndim == 2:
        img = cv.cvtColor(img, cv.COLOR_GRAY2BGR)   # promote grayscale to BGR so the rest of the code is uniform
    notes = []   # warning messages that will be shown in the UI (rotation warning, partial rack, etc.)
    if img.shape[0] > img.shape[1] * 1.15 and rows != cols:
        # Portrait photo of a landscape rack: rotate 90° clockwise so rows are horizontal
        img = cv.rotate(img, cv.ROTATE_90_CLOCKWISE)
        notes.append("Photo was portrait, so it was turned 90° clockwise. "
                     "If A1 ends up in the wrong corner, use Rotated 180°.")
    gray = cv.cvtColor(img, cv.COLOR_BGR2GRAY)   # convert to greyscale once and reuse everywhere
    res = RackResult(path=path, rows=rows, cols=cols, image=img)   # build the result object to fill in

    say(0.05, "Reading codes…")
    codes = _full_pass(gray)   # run all the whole-photo decode passes; returns (cx, cy, text, quad) list
    res.rack_id = _rack_barcode(gray)   # also look for a 1D barcode (the rack's ID label on the side)

    say(0.35, "Fitting the well grid…")
    pitch = _estimate_pitch(gray, rows, cols, codes)   # figure out how far apart the wells are
    if len(codes) == 0:
        # Couldn't read a single code — build an all-empty result and return early
        res.wells = [Well(r, c) for r in range(rows) for c in range(cols)]
        res.pitch = pitch
        notes.append("No codes found. Check the photo is in focus and the "
                     "rack is face-down on the scanner.")
        res.message = " ".join(notes)
        res.seconds = time.perf_counter() - t0
        return res

    pts = np.array([(c[0], c[1]) for c in codes])   # just the (x, y) centres for the geometry fit
    A, idx = _fit_lattice(pts, pitch)   # fit an affine grid to the decoded code positions

    # Throw out any codes that sit far off the fitted lattice (stray reads from labels etc.), then refit
    pred = np.column_stack([np.ones(len(idx)), idx]) @ A   # predicted positions from the current fit
    err = np.linalg.norm(pred - pts, axis=1)   # error between predicted and actual positions
    good = err < 0.35 * pitch   # keep codes that are within 35% of a pitch from their predicted position
    if good.sum() >= 1 and not good.all():
        codes = [c for c, g in zip(codes, good) if g]   # filter out the strays
        pts = pts[good]
        A, idx = _fit_lattice(pts, pitch)   # refit with the cleaned-up set

    cmin, cmax = int(idx[:, 0].min()), int(idx[:, 0].max())   # range of column indices in the decoded set
    rmin, rmax = int(idx[:, 1].min()), int(idx[:, 1].max())   # range of row indices in the decoded set
    if cmax - cmin + 1 > cols or rmax - rmin + 1 > rows:
        # The codes span more positions than the selected rack format — probably the wrong format selected
        span_c, span_r = cmax - cmin + 1, rmax - rmin + 1
        # Suggest the smallest format that could contain the full span
        fits = [k for k, (r_, c_) in sorted(LAYOUTS.items(), key=lambda kv:
                                            kv[1][0] * kv[1][1])
                if c_ >= span_c and r_ >= span_r]
        hint = f" This looks like a {fits[0]}-well rack." if fits else ""
        notes.append(f"Codes span {span_r} × {span_c} wells, more than the "
                     f"{rows} × {cols} rack format.{hint} Some codes were "
                     "left out; check the Rack format setting.")
        cmax = min(cmax, cmin + cols - 1)   # clamp to the selected rack size
        rmax = min(rmax, rmin + rows - 1)

    # Find where well A1 is in the photo.
    # If the codes fill the whole rack we know exactly; if the rack is sparse or partially out of frame
    # we use edge energy to find the band of rows/columns that contains the most physical structure.
    if cmax - cmin + 1 < cols or rmax - rmin + 1 < rows:
        cE, rE = _band_energy(gray, A, rows, cols,
                              range(cmax - cols + 1, cmin + cols),
                              range(rmax - rows + 1, rmin + rows))
        c0 = _choose_offset(cmin, cmax, cols, cE)   # column offset for the grid origin
        r0 = _choose_offset(rmin, rmax, rows, rE)   # row offset for the grid origin
    else:
        c0, r0 = cmin, rmin   # full rack visible — origin is simply the minimum indices
    pitch = float((np.linalg.norm(A[1]) + np.linalg.norm(A[2])) / 2)   # refine pitch from the fitted axes
    res.pitch = pitch

    # Build Well objects for every position in the rack, placing them at their computed pixel centres
    wells = {}
    for r in range(rows):
        for c in range(cols):
            x, y = np.array([1, c + c0, r + r0]) @ A   # pixel centre from lattice coordinates
            wells[(r, c)] = Well(r, c, center=(float(x), float(y)))
    h, w = gray.shape
    if any(not (-0.2 * pitch < wl.center[0] < w + 0.2 * pitch and
                -0.2 * pitch < wl.center[1] < h + 0.2 * pitch)
           for wl in wells.values()):
        # Some wells are well outside the photo — the grid origin might be wrong
        notes.append("Part of the rack seems to be outside the photo, so well "
                     "positions may be shifted. Rescan with the whole rack visible.")
    # Fill in the codes that were successfully decoded in the full-pass
    for (cx, cy, text, q), (ci, ri) in zip(codes, idx):
        key = (int(ri) - r0, int(ci) - c0)   # convert lattice index to (row, col) relative to A1
        if key in wells and wells[key].text is None:
            w = wells[key]
            w.text, w.status, w.quad, w.center = text, OK, q, (cx, cy)   # mark it as read

    # Occupancy check: does each unread well actually contain a code?
    # We compare each well's "code score" to the median score of wells we did read.
    say(0.45, "Checking empty wells…")
    read_scores = [_code_score(gray, *w.center, pitch)
                   for w in wells.values() if w.status == OK]
    ref = float(np.median(read_scores)) if read_scores else 0.0   # typical code score for a readable well
    thresh = max(0.3 * ref, 1.0)   # threshold: 30% of the typical score (but at least 1.0 to avoid false positives)
    todo = []   # wells that look like they contain a code but couldn't be read
    for w in wells.values():
        if w.status == OK:
            continue   # already read — skip
        x, y = w.center
        if not (0 <= x < gray.shape[1] and 0 <= y < gray.shape[0]):
            continue        # well centre is outside the image bounds — can't assess it
        s = _code_score(gray, *w.center, pitch)
        if s >= thresh:
            w.status = NOREAD   # it looks like a code is there but zxing missed it
            todo.append(w)      # queue it for a targeted retry

    # Targeted retry stage: revisit each NOREAD well with a battery of image transformations
    if todo:
        stage_deadline = time.perf_counter() + retry_total   # hard deadline for the whole retry stage
        for i, w in enumerate(todo):
            if stop() or time.perf_counter() > stage_deadline:
                break   # either cancelled or ran out of time
            say(0.5 + 0.45 * i / len(todo), f"Retrying {w.label} "
                f"({i + 1}/{len(todo)})…")
            deadline = min(stage_deadline, time.perf_counter() + per_well)   # per-well deadline
            text = _retry_well(gray, *w.center, pitch, deadline)
            w.retried = True   # mark it so the UI can show "(needed a retry)" on hover
            if text:
                w.text, w.status = text, OK   # the retry succeeded — promote from NOREAD to OK

    # Validation pass 1: flag any code that appears in more than one well
    seen = {}
    for w in wells.values():
        if w.text:
            seen.setdefault(w.text, []).append(w)   # group wells by their text
    for ws in seen.values():
        if len(ws) > 1:
            for w in ws:
                w.status = DUPLICATE   # every occurrence of a repeated code is a duplicate

    # Validation pass 2: flag codes whose structure doesn't match the majority pattern
    # e.g. one well decodes to "12345" when all others decode to "AA999999" → it's suspicious
    sigs = [(_signature(w.text), len(w.text)) for w in wells.values() if w.text]
    if len(sigs) >= 5:
        common = max(set(sigs), key=sigs.count)   # the most frequent (signature, length) pair
        if sigs.count(common) / len(sigs) >= 0.8:   # only flag if >80% of codes share a pattern
            for w in wells.values():
                if w.text and w.status == OK and \
                        (_signature(w.text), len(w.text)) != common:
                    w.status = CHECK   # minority pattern — might be a stray code or mislabelled tube

    if rotate180:
        # Flip the entire grid so A1 ends up in the top-left after a 180° rotation
        flipped = {}
        for (r, c), w in wells.items():
            nr, nc = rows - 1 - r, cols - 1 - c   # mirror both axes
            w.row, w.col = nr, nc
            flipped[(nr, nc)] = w
        wells = flipped   # replace the original dict with the flipped one

    res.wells = [wells[(r, c)] for r in range(rows) for c in range(cols)]   # flatten into a row-major list
    res.message = " ".join(notes)   # join all warning notes into one string for the UI
    res.seconds = time.perf_counter() - t0   # record the total elapsed time
    say(1.0, "Done")
    return res


def set_manual(res: RackResult, row, col, text):
    """Type in (or hand-scan) a code for one well; '' marks it empty."""
    w = res.well(row, col)
    text = (text or "").strip()   # strip whitespace and treat None as empty string
    w.text = text or None          # None means no code at all; empty string becomes None
    w.manual = bool(text)          # True if the user provided a non-empty code
    w.status = MANUAL if text else EMPTY   # MANUAL for a typed code, EMPTY for a cleared well
    revalidate(res)   # re-run duplicate detection now that the well data has changed


def revalidate(res: RackResult):
    """Re-check duplicates after a manual change."""
    # First clear any existing DUPLICATE status back to whatever it was before
    for w in res.wells:
        if w.status == DUPLICATE:
            w.status = MANUAL if w.manual else OK   # restore the pre-duplicate status
    # Now re-run duplicate detection from scratch
    seen = {}
    for w in res.wells:
        if w.text:
            seen.setdefault(w.text, []).append(w)
    for ws in seen.values():
        if len(ws) > 1:
            for w in ws:
                w.status = DUPLICATE   # re-flag everything that now appears more than once


def well_crop(res: RackResult, w: Well, size=320):
    """Close-up of one well from the photo (RGB), for checking it by eye."""
    half = int(res.pitch * 0.55) or 40   # crop radius: slightly larger than the well so the edges show
    cx, cy = int(w.center[0]), int(w.center[1])
    img = res.image
    # Pad the image so wells at the edge of the rack don't get clipped by the crop
    pad = cv.copyMakeBorder(img, half, half, half, half, cv.BORDER_CONSTANT,
                            value=(20, 20, 20))   # dark grey padding
    crop = pad[cy:cy + 2 * half, cx:cx + 2 * half]   # crop the padded image (the padding shifts the indices)
    crop = cv.resize(crop, (size, size), interpolation=cv.INTER_CUBIC)   # scale to the requested display size
    return cv.cvtColor(crop, cv.COLOR_BGR2RGB)   # convert to RGB for PIL / tkinter


def unresolved(res: RackResult):
    """Wells that need a person to look at them, in A1, A2, … order."""
    # NOREAD: code is there but couldn't be read; DUPLICATE/CHECK: needs human judgement
    return [w for w in res.wells if w.status in (NOREAD, DUPLICATE, CHECK)]


# --------------------------------------------------------------------------
# Drawing

# BGR colours for each status — these are used to draw on the annotated photo
STATUS_BGR = {
    OK:        (90,  200, 80),   # green
    MANUAL:    (230, 160, 60),   # orange-yellow
    NOREAD:    (60,  60,  235),  # red (BGR order — the 235 is in the blue channel... wait, this is BGR so 235 is red)
    DUPLICATE: (40,  150, 255),  # orange
    CHECK:     (40,  210, 240),  # yellow
    EMPTY:     (130, 130, 130),  # grey
}


def annotate(res: RackResult, max_side=1600):
    """Photo with every well marked by status. Returns BGR image."""
    img = res.image.copy()   # never modify the original — make a copy to draw on
    s = min(1.0, max_side / max(img.shape[:2]))   # scale factor to fit within max_side while keeping aspect ratio
    if s < 1.0:
        img = cv.resize(img, None, fx=s, fy=s, interpolation=cv.INTER_AREA)   # shrink with AREA interpolation (best for downscaling)
    img = cv.addWeighted(img, 0.75, np.zeros_like(img), 0.25, 0)   # darken the background so the overlays are more visible
    p = res.pitch * s   # pitch in display pixels (after the scale-down)
    th = max(2, int(p / 45))   # line thickness proportional to the pitch so it looks right at any resolution
    font = cv.FONT_HERSHEY_SIMPLEX
    fs = max(0.35, p / 160)   # font scale proportional to the pitch
    for w in res.wells:
        col = STATUS_BGR[w.status]
        cx, cy = w.center[0] * s, w.center[1] * s   # well centre in display pixels
        if w.quad is not None and w.status != MANUAL:
            # Draw the actual decoded code outline (the quad zxing found)
            cv.polylines(img, [np.int32(w.quad * s)], True, col, th, cv.LINE_AA)
        elif w.status == EMPTY:
            # Empty well: tiny dot so the user can see the grid aligns correctly
            cv.circle(img, (int(cx), int(cy)), int(p * 0.12), col, 1, cv.LINE_AA)
        else:
            # No quad available (manual entry, or failed retry): draw a rectangle
            r = int(p * 0.3)
            cv.rectangle(img, (int(cx - r), int(cy - r)), (int(cx + r), int(cy + r)),
                         col, th, cv.LINE_AA)
            if w.status == NOREAD:
                # Cross inside the rectangle for NOREAD wells — visually distinct from other statuses
                cv.line(img, (int(cx - r), int(cy - r)), (int(cx + r), int(cy + r)), col, th)
                cv.line(img, (int(cx - r), int(cy + r)), (int(cx + r), int(cy - r)), col, th)
        if w.status != EMPTY:
            # Draw the well label (e.g. "A3") with a black outline for legibility on any background
            org = (max(2, int(cx - p * 0.45)),
                   max(int(26 * fs), int(cy - p * 0.36)))  # keep row A labels visible at the top of the photo
            cv.putText(img, w.label, org, font, fs, (0, 0, 0), th + 2, cv.LINE_AA)   # thick black shadow
            cv.putText(img, w.label, org, font, fs, col, max(1, th - 1), cv.LINE_AA)  # thin coloured text on top
    return img


# --------------------------------------------------------------------------
if __name__ == "__main__":
    import sys
    from CSV import save_csv
    if len(sys.argv) < 2:
        print("usage: python DataMatrix_Decode.py photo.jpg [photo2.jpg ...]")
        sys.exit(1)
    for p in sys.argv[1:]:
        r = decode_rack(p)   # decode each photo from the command line
        print(p, "->", r.summary())   # print a one-line summary to the terminal
        out = p.rsplit(".", 1)[0]   # strip the file extension to build the output base name
        save_csv(r, out + ".csv")   # save the barcode data as a CSV file
        cv.imwrite(out + "_found.png", annotate(r))   # save the annotated photo as a PNG
