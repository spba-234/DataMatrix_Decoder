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
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Optional

import cv2 as cv
import numpy as np

try:
    import zxingcpp
except ImportError:  # lets the module import (and the UI start) without it
    zxingcpp = None

# --------------------------------------------------------------------------
# Rack formats (rows, columns). SBS footprint, A1 top-left.
LAYOUTS = {
    "96": (8, 12),
    "48": (6, 8),
    "24": (4, 6),
    "12": (3, 4),
    "6": (2, 3),
    "384": (16, 24),
}

ROW_LETTERS = "ABCDEFGHIJKLMNOP"

# Speed presets: (seconds per well, seconds for the whole retry stage)
SPEED_PRESETS = {
    "Fast": (0.25, 3.0),
    "Balanced": (0.6, 8.0),
    "Thorough": (1.2, 15.0),
}

OK, NOREAD, EMPTY, DUPLICATE, CHECK, MANUAL = (
    "ok", "noread", "empty", "duplicate", "check", "manual")


@dataclass
class Well:
    row: int                     # 0-based
    col: int                     # 0-based
    text: Optional[str] = None
    status: str = EMPTY
    center: tuple = (0.0, 0.0)   # pixel position in the photo
    quad: Optional[np.ndarray] = None  # 4 corners of the decoded code
    retried: bool = False
    manual: bool = False

    @property
    def label(self) -> str:
        return f"{ROW_LETTERS[self.row]}{self.col + 1}"


@dataclass
class RackResult:
    path: str
    rows: int
    cols: int
    wells: list = field(default_factory=list)   # row-major, rows*cols
    pitch: float = 0.0
    seconds: float = 0.0
    message: str = ""
    rack_id: Optional[str] = None               # 1D barcode on the rack side
    image: Optional[np.ndarray] = None          # original BGR photo

    def well(self, r, c) -> Well:
        return self.wells[r * self.cols + c]

    def grid(self):
        """List of rows, each a list of text (None where nothing was read)."""
        return [[self.well(r, c).text for c in range(self.cols)]
                for r in range(self.rows)]

    def counts(self):
        out = {OK: 0, NOREAD: 0, EMPTY: 0, DUPLICATE: 0, CHECK: 0, MANUAL: 0}
        for w in self.wells:
            out[w.status] += 1
        return out

    def summary(self) -> str:
        c = self.counts()
        read = c[OK] + c[CHECK] + c[DUPLICATE] + c[MANUAL]
        tubes = read + c[NOREAD]
        parts = [f"{read}/{tubes} tubes read"]
        if c[NOREAD]:
            bad = ", ".join(w.label for w in self.wells if w.status == NOREAD)
            parts.append(f"no read: {bad}")
        if c[DUPLICATE]:
            parts.append(f"{c[DUPLICATE]} duplicate")
        if c[CHECK]:
            parts.append(f"{c[CHECK]} to check")
        parts.append(f"{c[EMPTY]} empty")
        parts.append(f"{self.seconds:.1f} s")
        return " · ".join(parts)


# --------------------------------------------------------------------------
# zxing helpers

def _zx_read(img, invert=False, pure=False, max_symbols=0, **extra):
    """Read Data Matrix codes; copes with older/newer zxing-cpp versions."""
    if zxingcpp is None:
        raise RuntimeError("zxing-cpp is not installed (pip install zxing-cpp)")
    if invert:
        img = cv.bitwise_not(img)
    kw = dict(formats=zxingcpp.BarcodeFormat.DataMatrix, try_rotate=True,
              try_downscale=True, is_pure=pure, **extra)
    if max_symbols:
        kw["max_number_of_symbols"] = max_symbols
    # newest options first; drop the ones an older zxing-cpp doesn't know
    base = [kw,
            {k: v for k, v in kw.items() if k != "max_number_of_symbols"},
            {k: v for k, v in kw.items() if k not in extra and
             k != "max_number_of_symbols"}]
    attempts = [{"try_invert": False, **a} for a in base] + base + \
        [{"formats": kw["formats"]}]
    for a in attempts:
        try:
            return zxingcpp.read_barcodes(img, **a)
        except TypeError:
            continue
    return []


def _quad(r):
    p = r.position
    return np.array([(p.top_left.x, p.top_left.y), (p.top_right.x, p.top_right.y),
                     (p.bottom_right.x, p.bottom_right.y),
                     (p.bottom_left.x, p.bottom_left.y)], np.float32)


def _sharpen(g, amount=1.5, sigma=2.0):
    return cv.addWeighted(g, 1 + amount, cv.GaussianBlur(g, (0, 0), sigma), -amount, 0)


def _full_pass(gray):
    """
    Whole-photo passes, both polarities. The plain pass catches most codes;
    sharpened / denoised / upscaled / deblurred passes rescue soft focus and
    smudges.
    All are cheap (tens of ms each). Returns list of (cx, cy, text, quad).
    """
    found = []

    def add(results, scale):
        for r in results:
            if not r.text:
                continue
            q = _quad(r) / scale
            cx, cy = q.mean(axis=0)
            size = np.linalg.norm(q[0] - q[2])
            # same code seen by an earlier pass -> keep one
            if any(t == r.text and np.hypot(cx - x, cy - y) < size
                   for x, y, t, _ in found):
                continue
            found.append((float(cx), float(cy), r.text, q))

    sharp = _sharpen(gray)
    up = cv.resize(sharp, None, fx=1.5, fy=1.5, interpolation=cv.INTER_CUBIC) \
        if max(gray.shape) < 3000 else None
    passes = [(gray, 1.0, {}), (sharp, 1.0, {"try_denoise": True})]
    # deblurred passes: rescue codes a soft lens smeared, mostly at the edges
    for sigma in (2.5, 4.0):
        passes.append((_deblur(gray, sigma, 8), 1.0, {}))
    if up is not None:
        passes.append((up, 1.5, {"try_denoise": True}))
    for img, scale, opts in passes:
        for inv in (False, True):
            add(_zx_read(img, invert=inv, **opts), scale)
    return found


def _rack_barcode(gray):
    """Text of a linear (1D) barcode in the photo, e.g. the rack ID label."""
    fmt = None
    for name in ("LinearCodes", "AllLinear"):   # name differs between versions
        fmt = getattr(zxingcpp.BarcodeFormat, name, None)
        if fmt is not None:
            break
    if fmt is None:
        return None
    try:
        for r in zxingcpp.read_barcodes(gray, formats=fmt):
            if r.text:
                return r.text
    except Exception:
        pass
    return None


# --------------------------------------------------------------------------
# Grid geometry

def _autocorr(gray, smooth):
    """Normalised autocorrelation of the x and y edge profiles, summed."""
    g = gray.astype(np.float32)
    gx = np.abs(cv.Sobel(g, cv.CV_32F, 1, 0, ksize=3)).mean(axis=0)
    gy = np.abs(cv.Sobel(g, cv.CV_32F, 0, 1, ksize=3)).mean(axis=1)

    def ac(p):
        p = p - cv.GaussianBlur(p.reshape(1, -1), (0, 0), sigmaX=smooth).ravel()
        p = p - p.mean()
        n = len(p)
        f = np.fft.rfft(p, 2 * n)
        a = np.fft.irfft(f * np.conj(f))[:n]
        return a / (a[0] + 1e-9)

    ax, ay = ac(gx), ac(gy)
    n = min(len(ax), len(ay))
    return ax[:n] + ay[:n]


def _peaks(score, lo, hi, k=4):
    """Up to k local maxima of score in [lo, hi), best first, sub-pixel."""
    hi = min(hi, len(score) - 1)
    out = []
    for i in range(max(lo, 1), hi):
        if score[i] >= score[i - 1] and score[i] >= score[i + 1]:
            s0, s1, s2 = score[i - 1], score[i], score[i + 1]
            d = s0 - 2 * s1 + s2
            off = 0.5 * (s0 - s2) / d if d < 0 else 0.0
            out.append((float(s1), i + off))
    out.sort(reverse=True)
    return [p for _, p in out[:k]]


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
        side = float(np.median([(np.linalg.norm(q[0] - q[1]) +
                                 np.linalg.norm(q[1] - q[2])) / 2
                                for *_, q in codes]))
        lo, hi = int(side * 1.8), int(side * 5.0) + 2
        smooth = side * 2.5
    else:
        side = None
        guess = min(w / cols, h / rows)
        lo, hi = int(guess * 0.5), int(guess * 1.15) + 2
        smooth = guess
    cands = _peaks(_autocorr(gray, smooth), lo, hi) if lo < hi else []

    # neighbour distances between codes (each code to its nearest one)
    nn = []
    if len(codes) >= 2:
        pts = np.array([(c[0], c[1]) for c in codes])
        d = np.linalg.norm(pts[None] - pts[:, None], axis=2)
        np.fill_diagonal(d, np.inf)
        nn = d.min(axis=1)
        nn = nn[nn < 12 * (side or hi)]

    def misfit(p):
        if len(nn) == 0:
            return 0.0
        k = np.maximum(1, np.round(nn / p))
        return float(np.mean(np.abs(nn / p - k)))

    if len(nn):
        # the shortest neighbour distance is often exactly one pitch
        cands += [float(v) for v in nn if lo <= v <= hi]
    if not cands:
        return side * 2.6 if side else max(8.0, min(w / cols, h / rows))
    # prefer the candidate that fits the code spacing; among equals, the
    # autocorrelation order (strongest first) decides
    best = min(range(len(cands)), key=lambda i: (round(misfit(cands[i]), 2), i))
    p = cands[best]
    if len(nn):   # refine with the neighbour distances that are 1 pitch
        one = nn[np.abs(nn / p - 1) < 0.15]
        if len(one) >= 2:
            p = float(np.median(one))
    return p


def _fit_lattice(pts, pitch):
    """
    pts: Nx2 code centres. Returns (A, idx) where A is a 3x2 affine matrix with
    [x, y] = [1, col, row] @ A and idx the integer (col, row) of each point,
    relative to an arbitrary origin.
    """
    pts = np.asarray(pts, np.float64)
    ref = pts[np.argmin(np.linalg.norm(pts - np.median(pts, axis=0), axis=1))]
    ang = _estimate_angle(pts, pitch)
    ca, sa = np.cos(ang), np.sin(ang)
    A = np.array([[ref[0], ref[1]], [pitch * ca, pitch * sa],
                  [-pitch * sa, pitch * ca]])
    # grow outwards from the centre code so small rotation/scale errors
    # never add up to a whole well before they are corrected
    dist = np.linalg.norm(pts - ref, axis=1)
    for radius in (2.5, 4.5, 7.5, 1e9):
        sel = dist <= radius * pitch
        if sel.sum() >= 4:
            A, _ = _fit_subset(pts[sel], A, pitch)
    return _fit_subset(pts, A, pitch)


def _estimate_angle(pts, pitch):
    """Rack rotation from neighbouring codes (radians, within ±45°)."""
    if len(pts) < 2:
        return 0.0
    d = pts[None, :, :] - pts[:, None, :]
    dist = np.linalg.norm(d, axis=2)
    np.fill_diagonal(dist, np.inf)
    vecs = []
    for i in range(len(pts)):
        j = int(np.argmin(dist[i]))
        k = dist[i, j] / pitch
        if abs(k - round(k)) < 0.25 and round(k) >= 1:
            vecs.append(d[i, j])
    if not vecs:
        return 0.0
    a = np.arctan2([v[1] for v in vecs], [v[0] for v in vecs])
    # angles repeat every 90°: average on the 4θ circle
    m = np.arctan2(np.sin(4 * a).mean(), np.cos(4 * a).mean()) / 4
    return float(m)


def _fit_subset(pts, A, pitch):
    idx = None
    for _ in range(6):
        # invert the current affine map to get lattice coords
        M = A[1:].T                      # 2x2: [dx,dy] = M @ [col,row]
        inv = np.linalg.inv(M)
        rel = (pts - A[0]) @ inv.T
        new_idx = np.round(rel).astype(int)
        if idx is not None and np.array_equal(new_idx, idx):
            break
        idx = new_idx
        X = np.column_stack([np.ones(len(pts)), idx[:, 0], idx[:, 1]])
        uniq_c, uniq_r = len(set(idx[:, 0])), len(set(idx[:, 1]))
        if len(pts) >= 4 and uniq_c >= 2 and uniq_r >= 2:
            A_new, *_ = np.linalg.lstsq(X, pts, rcond=None)
            # refuse silly fits (scale drift >25% or big shear)
            sx, sy = np.linalg.norm(A_new[1]), np.linalg.norm(A_new[2])
            if 0.75 * pitch < sx < 1.25 * pitch and 0.75 * pitch < sy < 1.25 * pitch:
                A = A_new
                continue
        # few points: translation only, keep pitch
        A = A.copy()
        A[0] = (pts - idx @ A[1:]).mean(axis=0)
    return A, idx


def _band_energy(gray, A, rows, cols, idx_range_c, idx_range_r):
    """Edge energy per lattice column/row band; used to find the rack edges."""
    g = cv.Canny(cv.GaussianBlur(gray, (5, 5), 0), 40, 120).astype(np.float32)
    h, w = gray.shape
    pitch = (np.linalg.norm(A[1]) + np.linalg.norm(A[2])) / 2
    half = int(pitch * 0.45)

    def cell_energy(c, r):
        x, y = np.array([1, c, r]) @ A
        if not (0 <= x < w and 0 <= y < h):
            return -1.0      # well centre is outside the photo
        # clip to the photo: edge wells of a rack that fills the frame count
        x0, x1 = max(0, int(x - half)), min(w, int(x + half))
        y0, y1 = max(0, int(y - half)), min(h, int(y + half))
        return float(g[y0:y1, x0:x1].mean())

    cE = {c: np.mean([cell_energy(c, r) for r in idx_range_r]) for c in idx_range_c}
    rE = {r: np.mean([cell_energy(c, r) for c in idx_range_c]) for r in idx_range_r}
    return cE, rE


def _choose_offset(lo, hi, n, energy):
    """Pick the n-wide window [o, o+n) containing [lo, hi] with most energy."""
    best, best_s = lo, -1e18
    for o in range(hi - n + 1, lo + 1):
        s = sum(energy.get(k, -1.0) for k in range(o, o + n))
        if s >= best_s:   # ties (cropped photo): codes start at row/col 1
            best, best_s = o, s
    return best


# --------------------------------------------------------------------------
# Per-well helpers

def _crop(gray, cx, cy, half):
    h, w = gray.shape
    x0, y0 = max(0, int(cx - half)), max(0, int(cy - half))
    x1, y1 = min(w, int(cx + half)), min(h, int(cy + half))
    return gray[y0:y1, x0:x1], (x0, y0)


def _code_score(gray, cx, cy, pitch):
    """How much a well centre looks like a 2D code (edge density x contrast)."""
    roi, _ = _crop(gray, cx, cy, pitch * 0.28)
    if roi.size == 0:
        return 0.0
    e = cv.Canny(roi, 50, 150)
    return float((e > 0).mean()) * float(roi.std())


def _deblur(g, sigma, iters=10):
    """Richardson-Lucy deconvolution for a Gaussian blur: recovers detail that
    a soft lens or slight defocus smeared (worst at the edges of a wide-angle
    photo), which plain sharpening can't."""
    img = g.astype(np.float32) / 255.0 + 1e-3
    est = img.copy()
    for _ in range(iters):
        conv = cv.GaussianBlur(est, (0, 0), sigma)
        est *= cv.GaussianBlur(img / (conv + 1e-6), (0, 0), sigma)
    return np.clip(est * 255.0, 0, 255).astype(np.uint8)


def _variants(roi):
    """Image clean-ups to try on a hard well, cheapest / most likely first."""
    """Yields (image, scale) pairs; scale maps back to the crop's pixels."""
    up = cv.resize(roi, None, fx=2, fy=2, interpolation=cv.INTER_CUBIC)
    yield up, 2
    yield _sharpen(up, 1.5, 3), 2
    yield _sharpen(up, 3.0, 4), 2        # out-of-focus scans
    yield _deblur(up, 2.0), 2             # soft lens / edge-of-frame blur
    yield _deblur(up, 3.5), 2
    clahe = cv.createCLAHE(clipLimit=3.0, tileGridSize=(4, 4)).apply(up)
    yield clahe, 2
    _, otsu = cv.threshold(cv.GaussianBlur(clahe, (3, 3), 0), 0, 255,
                           cv.THRESH_BINARY + cv.THRESH_OTSU)
    yield otsu, 2
    # dot-peened codes: join the dots so the modules become solid
    for k in (3, 5, 7):
        ker = cv.getStructuringElement(cv.MORPH_ELLIPSE, (k, k))
        yield cv.morphologyEx(otsu, cv.MORPH_CLOSE, ker), 2
        yield cv.morphologyEx(otsu, cv.MORPH_OPEN, ker), 2
    bs = max(11, (up.shape[0] // 6) | 1)
    yield cv.adaptiveThreshold(up, 255, cv.ADAPTIVE_THRESH_GAUSSIAN_C,
                               cv.THRESH_BINARY, bs, 2), 2
    for t in (90, 110, 130, 150, 170, 190):
        yield cv.threshold(up, t, 255, cv.THRESH_BINARY)[1], 2
    up3 = cv.resize(roi, None, fx=3, fy=3, interpolation=cv.INTER_LANCZOS4)
    yield cv.medianBlur(up3, 3), 3


def _retry_well(gray, cx, cy, pitch, deadline):
    roi, (x0, y0) = _crop(gray, cx, cy, pitch * 0.5)
    if roi.size == 0:
        return None
    for img, scale in _variants(roi):
        for opts in _retry_options():
            for inv in (False, True):
                if time.perf_counter() > deadline:
                    return None
                try:
                    res = _zx_read(img, invert=inv, **opts)
                except Exception:
                    res = []
                for r in res:
                    if not r.text:
                        continue
                    # only accept a code that sits in THIS well, never a
                    # neighbour's code peeking in at the edge of the crop
                    qx, qy = (_quad(r) / scale).mean(axis=0)
                    if np.hypot(x0 + qx - cx, y0 + qy - cy) < 0.3 * pitch:
                        return r.text
    return None


def _retry_options():
    """zxing settings to try on a hard well. try_denoise rescues codes with
    smudges or ink marks on them (needs zxing-cpp 2.3+; skipped if older)."""
    opts = [{}]
    if zxingcpp is not None:
        opts.append({"try_denoise": True})
        gh = getattr(getattr(zxingcpp, "Binarizer", None), "GlobalHistogram", None)
        if gh is not None:
            opts.append({"try_denoise": True, "binarizer": gh})
    return opts


def _signature(text):
    return "".join("A" if ch.isalpha() else "9" if ch.isdigit() else ch
                   for ch in text)


# --------------------------------------------------------------------------
# Main entry point

def load_image(path):
    """cv.imread that also works with non-ASCII paths on Windows."""
    data = np.fromfile(path, dtype=np.uint8)
    img = cv.imdecode(data, cv.IMREAD_COLOR)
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
    t0 = time.perf_counter()
    rows, cols = LAYOUTS[layout]
    per_well, retry_total = SPEED_PRESETS[speed]
    say = progress or (lambda f, t: None)
    stop = cancel or (lambda: False)

    path = source if isinstance(source, str) else "<image>"
    img = load_image(source) if isinstance(source, str) else source
    if img.ndim == 2:
        img = cv.cvtColor(img, cv.COLOR_GRAY2BGR)
    notes = []
    if img.shape[0] > img.shape[1] * 1.15 and rows != cols:
        # rack photographed sideways: turn it landscape so rows are rows
        img = cv.rotate(img, cv.ROTATE_90_CLOCKWISE)
        notes.append("Photo was portrait, so it was turned 90° clockwise. "
                     "If A1 ends up in the wrong corner, use Rotated 180°.")
    gray = cv.cvtColor(img, cv.COLOR_BGR2GRAY)
    res = RackResult(path=path, rows=rows, cols=cols, image=img)

    say(0.05, "Reading codes…")
    codes = _full_pass(gray)
    res.rack_id = _rack_barcode(gray)

    say(0.35, "Fitting the well grid…")
    pitch = _estimate_pitch(gray, rows, cols, codes)
    if len(codes) == 0:
        res.wells = [Well(r, c) for r in range(rows) for c in range(cols)]
        res.pitch = pitch
        notes.append("No codes found. Check the photo is in focus and the "
                     "rack is face-down on the scanner.")
        res.message = " ".join(notes)
        res.seconds = time.perf_counter() - t0
        return res

    pts = np.array([(c[0], c[1]) for c in codes])
    A, idx = _fit_lattice(pts, pitch)

    # throw out stray reads that don't sit on the lattice, then refit
    pred = np.column_stack([np.ones(len(idx)), idx]) @ A
    err = np.linalg.norm(pred - pts, axis=1)
    good = err < 0.35 * pitch
    if good.sum() >= 1 and not good.all():
        codes = [c for c, g in zip(codes, good) if g]
        pts = pts[good]
        A, idx = _fit_lattice(pts, pitch)

    cmin, cmax = int(idx[:, 0].min()), int(idx[:, 0].max())
    rmin, rmax = int(idx[:, 1].min()), int(idx[:, 1].max())
    if cmax - cmin + 1 > cols or rmax - rmin + 1 > rows:
        span_c, span_r = cmax - cmin + 1, rmax - rmin + 1
        fits = [k for k, (r_, c_) in sorted(LAYOUTS.items(), key=lambda kv:
                                            kv[1][0] * kv[1][1])
                if c_ >= span_c and r_ >= span_r]
        hint = f" This looks like a {fits[0]}-well rack." if fits else ""
        notes.append(f"Codes span {span_r} × {span_c} wells, more than the "
                     f"{rows} × {cols} rack format.{hint} Some codes were "
                     "left out; check the Rack format setting.")
        cmax = min(cmax, cmin + cols - 1)
        rmax = min(rmax, rmin + rows - 1)

    # where is well A1? If the codes already span the full rack it's fixed;
    # otherwise use the rack's edges in the photo.
    if cmax - cmin + 1 < cols or rmax - rmin + 1 < rows:
        cE, rE = _band_energy(gray, A, rows, cols,
                              range(cmax - cols + 1, cmin + cols),
                              range(rmax - rows + 1, rmin + rows))
        c0 = _choose_offset(cmin, cmax, cols, cE)
        r0 = _choose_offset(rmin, rmax, rows, rE)
    else:
        c0, r0 = cmin, rmin
    pitch = float((np.linalg.norm(A[1]) + np.linalg.norm(A[2])) / 2)
    res.pitch = pitch

    # build wells
    wells = {}
    for r in range(rows):
        for c in range(cols):
            x, y = np.array([1, c + c0, r + r0]) @ A
            wells[(r, c)] = Well(r, c, center=(float(x), float(y)))
    h, w = gray.shape
    if any(not (-0.2 * pitch < wl.center[0] < w + 0.2 * pitch and
                -0.2 * pitch < wl.center[1] < h + 0.2 * pitch)
           for wl in wells.values()):
        notes.append("Part of the rack seems to be outside the photo, so well "
                     "positions may be shifted. Rescan with the whole rack visible.")
    for (cx, cy, text, q), (ci, ri) in zip(codes, idx):
        key = (int(ri) - r0, int(ci) - c0)
        if key in wells and wells[key].text is None:
            w = wells[key]
            w.text, w.status, w.quad, w.center = text, OK, q, (cx, cy)

    # occupancy: does an unread well contain a code?
    say(0.45, "Checking empty wells…")
    read_scores = [_code_score(gray, *w.center, pitch)
                   for w in wells.values() if w.status == OK]
    ref = float(np.median(read_scores)) if read_scores else 0.0
    thresh = max(0.3 * ref, 1.0)
    todo = []
    for w in wells.values():
        if w.status == OK:
            continue
        x, y = w.center
        if not (0 <= x < gray.shape[1] and 0 <= y < gray.shape[0]):
            continue        # well is outside the photo: nothing to read
        s = _code_score(gray, *w.center, pitch)
        if s >= thresh:
            w.status = NOREAD
            todo.append(w)

    # targeted retries with time limits
    if todo:
        stage_deadline = time.perf_counter() + retry_total
        for i, w in enumerate(todo):
            if stop() or time.perf_counter() > stage_deadline:
                break
            say(0.5 + 0.45 * i / len(todo), f"Retrying {w.label} "
                f"({i + 1}/{len(todo)})…")
            deadline = min(stage_deadline, time.perf_counter() + per_well)
            text = _retry_well(gray, *w.center, pitch, deadline)
            w.retried = True
            if text:
                w.text, w.status = text, OK

    # validation: duplicates and odd-looking codes
    seen = {}
    for w in wells.values():
        if w.text:
            seen.setdefault(w.text, []).append(w)
    for ws in seen.values():
        if len(ws) > 1:
            for w in ws:
                w.status = DUPLICATE
    sigs = [(_signature(w.text), len(w.text)) for w in wells.values() if w.text]
    if len(sigs) >= 5:
        common = max(set(sigs), key=sigs.count)
        if sigs.count(common) / len(sigs) >= 0.8:
            for w in wells.values():
                if w.text and w.status == OK and \
                        (_signature(w.text), len(w.text)) != common:
                    w.status = CHECK

    if rotate180:
        flipped = {}
        for (r, c), w in wells.items():
            nr, nc = rows - 1 - r, cols - 1 - c
            w.row, w.col = nr, nc
            flipped[(nr, nc)] = w
        wells = flipped

    res.wells = [wells[(r, c)] for r in range(rows) for c in range(cols)]
    res.message = " ".join(notes)
    res.seconds = time.perf_counter() - t0
    say(1.0, "Done")
    return res


def set_manual(res: RackResult, row, col, text):
    """Type in (or hand-scan) a code for one well; '' marks it empty."""
    w = res.well(row, col)
    text = (text or "").strip()
    w.text = text or None
    w.manual = bool(text)
    w.status = MANUAL if text else EMPTY
    revalidate(res)


def revalidate(res: RackResult):
    """Re-check duplicates after a manual change."""
    for w in res.wells:
        if w.status == DUPLICATE:
            w.status = MANUAL if w.manual else OK
    seen = {}
    for w in res.wells:
        if w.text:
            seen.setdefault(w.text, []).append(w)
    for ws in seen.values():
        if len(ws) > 1:
            for w in ws:
                w.status = DUPLICATE


def well_crop(res: RackResult, w: Well, size=320):
    """Close-up of one well from the photo (RGB), for checking it by eye."""
    half = int(res.pitch * 0.55) or 40
    cx, cy = int(w.center[0]), int(w.center[1])
    img = res.image
    pad = cv.copyMakeBorder(img, half, half, half, half, cv.BORDER_CONSTANT,
                            value=(20, 20, 20))
    crop = pad[cy:cy + 2 * half, cx:cx + 2 * half]
    crop = cv.resize(crop, (size, size), interpolation=cv.INTER_CUBIC)
    return cv.cvtColor(crop, cv.COLOR_BGR2RGB)


def unresolved(res: RackResult):
    """Wells that need a person to look at them, in A1, A2, … order."""
    return [w for w in res.wells if w.status in (NOREAD, DUPLICATE, CHECK)]


# --------------------------------------------------------------------------
# Drawing

STATUS_BGR = {
    OK: (90, 200, 80), MANUAL: (230, 160, 60), NOREAD: (60, 60, 235),
    DUPLICATE: (40, 150, 255), CHECK: (40, 210, 240), EMPTY: (130, 130, 130),
}


def annotate(res: RackResult, max_side=1600):
    """Photo with every well marked by status. Returns BGR image."""
    img = res.image.copy()
    s = min(1.0, max_side / max(img.shape[:2]))
    if s < 1.0:
        img = cv.resize(img, None, fx=s, fy=s, interpolation=cv.INTER_AREA)
    img = cv.addWeighted(img, 0.75, np.zeros_like(img), 0.25, 0)
    p = res.pitch * s
    th = max(2, int(p / 45))
    font = cv.FONT_HERSHEY_SIMPLEX
    fs = max(0.35, p / 160)
    for w in res.wells:
        col = STATUS_BGR[w.status]
        cx, cy = w.center[0] * s, w.center[1] * s
        if w.quad is not None and w.status != MANUAL:
            cv.polylines(img, [np.int32(w.quad * s)], True, col, th, cv.LINE_AA)
        elif w.status == EMPTY:
            cv.circle(img, (int(cx), int(cy)), int(p * 0.12), col, 1, cv.LINE_AA)
        else:
            r = int(p * 0.3)
            cv.rectangle(img, (int(cx - r), int(cy - r)), (int(cx + r), int(cy + r)),
                         col, th, cv.LINE_AA)
            if w.status == NOREAD:
                cv.line(img, (int(cx - r), int(cy - r)), (int(cx + r), int(cy + r)), col, th)
                cv.line(img, (int(cx - r), int(cy + r)), (int(cx + r), int(cy - r)), col, th)
        if w.status != EMPTY:
            org = (max(2, int(cx - p * 0.45)),
                   max(int(26 * fs), int(cy - p * 0.36)))  # keep row A on-screen
            cv.putText(img, w.label, org, font, fs, (0, 0, 0), th + 2, cv.LINE_AA)
            cv.putText(img, w.label, org, font, fs, col, max(1, th - 1), cv.LINE_AA)
    return img


# --------------------------------------------------------------------------
if __name__ == "__main__":
    import sys
    from CSV import save_csv
    if len(sys.argv) < 2:
        print("usage: python DataMatrix_Decode.py photo.jpg [photo2.jpg ...]")
        sys.exit(1)
    for p in sys.argv[1:]:
        r = decode_rack(p)
        print(p, "->", r.summary())
        out = p.rsplit(".", 1)[0]
        save_csv(r, out + ".csv")
        cv.imwrite(out + "_found.png", annotate(r))
