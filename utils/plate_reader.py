"""
ViolaWatch — Indian License Plate Reader (v2)

What changed compared to the old reader
  1. EasyOCR model is loaded ONCE (shared singleton) instead of once per frame.
  2. Looks for the plate on the LOWER part of the motorcycle, not below the head.
  3. Gives EasyOCR upscaled grayscale/colour images (no hard binarisation).
  4. Joins split text boxes, so two-line plates (KA22EN / 6543) are read as one plate.
  5. Every reading is forced into the Indian plate format (state code + RTO + series
     + number) and checked against the list of real state codes. If it does not fit,
     the result is rejected (UNKNOWN) instead of saving garbage.
  6. Optional: if a trained plate detector exists at models/plate*.pt it is used to
     crop the plate first (much better accuracy).
  7. Optional but recommended: `pip install "fast-alpr[onnx]"` adds a plate-specific
     detector + plate OCR (ONNX, fast, no PyTorch). It runs FIRST; EasyOCR is the fallback.
     Choose with env var PLATE_ENGINE = auto (default) | fastalpr | easyocr

Public API
    reader = PlateReader()
    plate, quality = reader.read(frame, moto_bbox, head_bbox)   # ("KA22EY0854", 0.71) or (None, 0.0)
"""
import os
import re
import threading
from pathlib import Path
from typing import List, Optional, Tuple

import cv2
import numpy as np

# ── Constants ────────────────────────────────────────────────────────────────

ALLOWLIST = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"

# Valid Indian RTO state / UT codes
STATE_CODES = {
    "AN", "AP", "AR", "AS", "BR", "CG", "CH", "DD", "DL", "DN", "GA", "GJ",
    "HP", "HR", "JH", "JK", "KA", "KL", "LA", "LD", "MH", "ML", "MN", "MP",
    "MZ", "NL", "OD", "OR", "PB", "PY", "RJ", "SK", "TG", "TN", "TR", "TS",
    "UK", "UA", "UP", "WB",
}

# Characters OCR commonly mixes up
LETTER_TO_DIGIT = {"O": "0", "Q": "0", "D": "0", "U": "0", "I": "1", "L": "1",
                   "J": "1", "Z": "2", "S": "5", "G": "6", "T": "7", "B": "8",
                   "A": "4"}
DIGIT_TO_LETTER = {"0": "O", "1": "I", "2": "Z", "4": "A", "5": "S", "6": "G",
                   "7": "T", "8": "B"}

def _parse_lengths():
    """PLATE_LEN env var: '10' (default), '9,10' for older plates, or 'any'."""
    raw = os.environ.get("PLATE_LEN", "10").strip().lower()
    if raw in ("", "0", "any"):
        return None
    try:
        return frozenset(int(x) for x in raw.split(",") if x.strip())
    except ValueError:
        return frozenset({10})


ALLOWED_LENGTHS = _parse_lengths()   # a plate shorter than this is a PARTIAL read -> rejected
_UNSET = object()

SUB_COST = 0.7        # penalty per corrected character
MAX_COST = 2.0        # reject readings that need more correction than this
MIN_QUALITY = 0.20    # reject readings with lower overall quality than this
GOOD_ENOUGH = 0.45    # stop trying more variants/regions once we reach this

# ── Shared EasyOCR engine (loaded once) ──────────────────────────────────────

_reader = None
_reader_lock = threading.Lock()
_ocr_lock = threading.Lock()      # EasyOCR/torch is not guaranteed thread-safe
_plate_det = None
_plate_det_checked = False
_alpr = None
_alpr_checked = False
_alpr_lock = threading.Lock()


def _get_reader():
    """Load EasyOCR a single time and reuse it forever."""
    global _reader
    if _reader is not None:
        return _reader or None
    with _reader_lock:
        if _reader is None:
            try:
                import easyocr
                try:
                    import torch
                    gpu = bool(torch.cuda.is_available())
                except Exception:
                    gpu = False
                _reader = easyocr.Reader(["en"], gpu=gpu, verbose=False)
                print(f"[PlateReader] EasyOCR ready (gpu={gpu})")
            except Exception as e:
                print(f"[PlateReader] EasyOCR unavailable: {e}  ->  pip install easyocr")
                _reader = False
    return _reader or None


def _get_alpr():
    """Optional fast-alpr (plate detector + plate OCR). Returns None if not installed."""
    global _alpr, _alpr_checked
    if _alpr_checked:
        return _alpr
    with _alpr_lock:
        if not _alpr_checked:
            try:
                from fast_alpr import ALPR
                _alpr = ALPR(detector_model="yolo-v9-t-512-license-plate-end2end",
                             detector_conf_thresh=0.30,
                             ocr_model="cct-s-v2-global-model")
                print("[PlateReader] fast-alpr ready")
            except Exception:
                _alpr = None            # optional dependency: stay silent, use EasyOCR
            _alpr_checked = True
    return _alpr


def _get_plate_detector():
    """Optional YOLO plate detector. Only used if models/plate*.pt exists."""
    global _plate_det, _plate_det_checked
    if _plate_det_checked:
        return _plate_det
    _plate_det_checked = True
    try:
        models_dir = Path(__file__).resolve().parent.parent / "models"
        found = sorted(p for p in models_dir.glob("*.pt") if "plate" in p.name.lower())
        if found:
            from ultralytics import YOLO
            _plate_det = YOLO(str(found[0]))
            print(f"[PlateReader] Using plate detector: {found[0].name}")
    except Exception as e:
        print(f"[PlateReader] Plate detector not loaded: {e}")
        _plate_det = None
    return _plate_det


# ── Indian plate format fitting ──────────────────────────────────────────────

def _clean(text: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", text.upper())


def _fit_template(window: str, template: str) -> Optional[Tuple[str, float]]:
    """
    Force `window` into `template`.
      L = must be a letter, D = must be a digit, any other char = literal.
    Returns (fixed_string, cost) or None if it cannot fit.
    """
    if len(window) != len(template):
        return None
    out, cost = [], 0.0
    for ch, t in zip(window, template):
        if t == "L":
            if ch.isalpha():
                out.append(ch)
            elif ch in DIGIT_TO_LETTER:
                out.append(DIGIT_TO_LETTER[ch]); cost += SUB_COST
            else:
                return None
        elif t == "D":
            if ch.isdigit():
                out.append(ch)
            elif ch in LETTER_TO_DIGIT:
                out.append(LETTER_TO_DIGIT[ch]); cost += SUB_COST
            else:
                return None
        else:  # literal letter (BH series)
            if ch == t:
                out.append(ch)
            elif DIGIT_TO_LETTER.get(ch) == t:
                out.append(t); cost += SUB_COST
            else:
                return None
    return "".join(out), cost


def _fit_window(w: str) -> Optional[Tuple[str, float]]:
    """Fit one exact-length window to a standard or BH-series Indian plate."""
    n = len(w)
    best = None

    # Standard:  SS DD L{1-3} D{1-4}     e.g. KA22EN6543
    for sl in (1, 2, 3):
        for nl in (4, 3, 2, 1):
            if 4 + sl + nl != n:
                continue
            r = _fit_template(w, "LLDD" + "L" * sl + "D" * nl)
            if not r:
                continue
            plate, cost = r
            if plate[:2] not in STATE_CODES:
                continue
            cost += (4 - nl) * 0.35 + (0.6 if sl == 3 else 0.0)
            if best is None or cost < best[1]:
                best = (plate, cost)

    # Delhi style:  DL D L L{1-3} D{1-4}   e.g. DL3CAF4449  (RTO code is digit+letter)
    for sl in (1, 2, 3):
        for nl in (4, 3, 2, 1):
            if 4 + sl + nl != n:
                continue
            r = _fit_template(w, "LLDL" + "L" * sl + "D" * nl)
            if not r:
                continue
            plate, cost = r
            if plate[:2] != "DL":
                continue
            cost += (4 - nl) * 0.35 + (0.6 if sl == 3 else 0.0)
            if best is None or cost < best[1]:
                best = (plate, cost)

    # Bharat series:  DD BH DDDD L{1-2}    e.g. 22BH6543AA
    for sl in (1, 2):
        if 8 + sl == n:
            r = _fit_template(w, "DDBH" + "DDDD" + "L" * sl)
            if r and (best is None or r[1] < best[1]):
                best = r
    return best


def fit_plate(raw: str, lengths=_UNSET) -> Optional[Tuple[str, float]]:
    """
    Find the best Indian-plate reading inside a noisy OCR string.
    Tries every window of 6-10 characters, so junk before/after (like the IND
    sticker) is dropped. Returns (plate, cost) or None.
    """
    if lengths is _UNSET:
        lengths = ALLOWED_LENGTHS
    s = _clean(raw)
    if s.startswith("IND") and len(s) > 9:      # blue "IND" strip next to the plate
        s = s[3:]
    n = len(s)
    if n < 6:
        return None
    best = None
    for length in range(min(n, 10), 5, -1):
        if lengths and length not in lengths:
            continue                              # shorter reads = partial plate, rejected
        for start in range(0, n - length + 1):
            r = _fit_window(s[start:start + length])
            if not r:
                continue
            plate, cost = r
            cost += 0.8 * (n - length)           # dropping a char is worse than fixing one
            if cost <= MAX_COST and (best is None or cost < best[1]):
                best = (plate, cost)
    return best


def consensus_plate(reads) -> Optional[str]:
    """
    reads: [(plate, weight)] — full-length plates read in different frames.
    Votes character by character, so one wrong letter in one frame is out-voted by the
    others (EY / EV / EY  ->  EY). Needs >= 2 reads of the same length. Returns a valid
    plate string or None.
    """
    by_len = {}
    for plate, w in reads:
        by_len.setdefault(len(plate), []).append((plate, w))
    best = None
    for length, group in by_len.items():
        if len(group) < 2:
            continue
        out = []
        for i in range(length):
            tally = {}
            for plate, w in group:
                tally[plate[i]] = tally.get(plate[i], 0.0) + w
            out.append(max(tally, key=tally.get))
        cand = "".join(out)
        fit = fit_plate(cand, lengths=None)
        mass = sum(w for _, w in group)
        if fit and fit[0] == cand and (best is None or mass > best[1]):
            best = (cand, mass)
    return best[0] if best else None


# ── Joining EasyOCR boxes into plate-like strings ────────────────────────────

def _build_candidates(dets) -> List[Tuple[str, float]]:
    """
    EasyOCR returns separate boxes (often one per line). Build candidate strings:
    each box alone, each text line, two stacked lines joined (two-line plates),
    and everything in reading order.
    """
    items = []
    for box, text, conf in dets:
        t = _clean(text)
        if not t:
            continue
        xs = [p[0] for p in box]
        ys = [p[1] for p in box]
        items.append({"t": t, "c": float(conf),
                      "x1": min(xs), "x2": max(xs), "y1": min(ys), "y2": max(ys)})
    if not items:
        return []

    for it in items:
        it["cy"] = (it["y1"] + it["y2"]) / 2.0
        it["h"] = max(it["y2"] - it["y1"], 1.0)

    cands = [(it["t"], it["c"]) for it in items]

    # group boxes into text lines
    items.sort(key=lambda i: i["cy"])
    lines = []
    for it in items:
        for ln in lines:
            if abs(it["cy"] - ln["cy"]) < 0.6 * max(it["h"], ln["h"]):
                ln["items"].append(it)
                ln["cy"] = float(np.mean([i["cy"] for i in ln["items"]]))
                ln["h"] = max(ln["h"], it["h"])
                break
        else:
            lines.append({"items": [it], "cy": it["cy"], "h": it["h"]})

    for ln in lines:
        its = sorted(ln["items"], key=lambda i: i["x1"])
        ln["txt"] = "".join(i["t"] for i in its)
        ln["conf"] = float(np.mean([i["c"] for i in its]))
        cands.append((ln["txt"], ln["conf"]))

    lines.sort(key=lambda l: l["cy"])
    for a, b in zip(lines, lines[1:]):                 # two-line plates
        if (b["cy"] - a["cy"]) < 2.2 * max(a["h"], b["h"]):
            cands.append((a["txt"] + b["txt"], (a["conf"] + b["conf"]) / 2.0))
    if len(lines) > 2:
        cands.append(("".join(l["txt"] for l in lines),
                      float(np.mean([l["conf"] for l in lines]))))
    return cands


def enhance_for_viewing(img, target_w=900):
    """Make a small plate crop easy for a person to READ: zoom, local contrast, sharpen."""
    h, w = img.shape[:2]
    scale = max(1.0, min(6.0, target_w / float(max(w, 1))))
    if scale > 1.0:
        img = cv2.resize(img, None, fx=scale, fy=scale, interpolation=cv2.INTER_LANCZOS4)
    l, a, b = cv2.split(cv2.cvtColor(img, cv2.COLOR_BGR2LAB))
    l = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8)).apply(l)       # local contrast on brightness only
    img = cv2.cvtColor(cv2.merge((l, a, b)), cv2.COLOR_LAB2BGR)
    blur = cv2.GaussianBlur(img, (0, 0), 1.6)
    return cv2.addWeighted(img, 1.6, blur, -0.6, 0)                         # unsharp mask


# ── Main class ───────────────────────────────────────────────────────────────

class PlateReader:
    MIN_MOTO_W = 45     # skip bikes too small/far away to read a plate
    MIN_MOTO_H = 60
    # Plate characters are roughly 4% of the bike's width tall. EasyOCR wants ~30px
    # tall characters, so zoom = 800 / bike_width  (clamped).
    TARGET = 800.0
    MIN_ZOOM, MAX_ZOOM = 1.5, 4.0
    MAX_SIDE = 2400     # never feed EasyOCR an image bigger than this

    def __init__(self):
        # cheap on purpose — the heavy models are shared singletons
        self.engine = os.environ.get("PLATE_ENGINE", "auto").strip().lower()
        self.last_engine = None
        self.last_partials = []     # short reads (e.g. 8-9 chars) seen in the last read() call

    def warmup(self):
        """Load the models in the background so the first violation isn't slow."""
        if self.engine in ("auto", "fastalpr"):
            threading.Thread(target=_get_alpr, daemon=True).start()
        if self.engine in ("auto", "easyocr"):
            threading.Thread(target=_get_reader, daemon=True).start()

    # ---- public ------------------------------------------------------------

    def read(self, frame, moto_bbox=None, head_bbox=None) -> Tuple[Optional[str], float]:
        """Return (plate, quality 0-1) or (None, 0.0). self.last_engine says who read it."""
        self.last_engine = None
        self.last_partials = []
        if frame is None:
            return None, 0.0
        use_fast = self.engine in ("auto", "fastalpr") and _get_alpr() is not None
        use_easy = self.engine in ("auto", "easyocr") and _get_reader() is not None
        if not (use_fast or use_easy):
            return None, 0.0
        regions = self._regions(frame, moto_bbox, head_bbox)
        best = (None, 0.0)

        # 1) fast plate-specific engine (cheap, so try it on every region)
        if use_fast:
            for region, _ref_w, org in regions:
                plate, q = self._fast_read(region, org, head_bbox, moto_bbox)
                if plate and q > best[1]:
                    best, self.last_engine = (plate, q), "fast-alpr"
                if best[1] >= GOOD_ENOUGH:
                    return best

        # 2) EasyOCR fallback (slower): zoomed region by region
        if use_easy:
            for region, ref_w, _org in regions:
                for crop, zoom in self._plate_crops(region, ref_w):
                    plate, q = self._ocr_region(crop, zoom)
                    if plate and q > best[1]:
                        best, self.last_engine = (plate, q), "easyocr"
                    if best[1] >= GOOD_ENOUGH:
                        return best
        return best if best[1] >= MIN_QUALITY else (None, 0.0)

    FAST_ZOOM = 3.0     # zoom the tight plate crop before OCR (measured: more full, correct reads)

    def _fast_read(self, region, origin=(0, 0), head_bbox=None, moto_bbox=None) -> Tuple[Optional[str], float]:
        """
        fast-alpr: detect plate box(es), zoom the TIGHT crop 3x, OCR it, and keep a FULL-length,
        valid Indian plate. (Padding the crop was tried and measured WORSE: the OCR reads the
        border/background as characters.) Shorter reads are remembered in self.last_partials.
        """
        alpr = _get_alpr()
        if alpr is None or region is None or region.size == 0:
            return None, 0.0
        reads = []
        try:
            with _ocr_lock:
                for d in alpr.detector.predict(region):
                    bb = d.bounding_box
                    x1, y1, x2, y2 = int(bb.x1), int(bb.y1), int(bb.x2), int(bb.y2)
                    if not self._plate_belongs((x1, y1, x2, y2), origin, head_bbox, moto_bbox):
                        continue                      # another vehicle's plate (e.g. the truck behind)
                    crop = self._crop(region, x1, y1, x2, y2)
                    if crop is None or crop.shape[1] < 8 or crop.shape[0] < 4:
                        continue
                    crop = cv2.resize(crop, None, fx=self.FAST_ZOOM, fy=self.FAST_ZOOM,
                                      interpolation=cv2.INTER_CUBIC)
                    o = alpr.ocr.predict(crop)
                    if o is not None and o.text:
                        c = o.confidence
                        c = float(np.mean(c[:len(o.text)])) if isinstance(c, (list, tuple, np.ndarray)) else float(c)
                        reads.append((o.text, c))
        except Exception as e:
            print(f"[PlateReader] fast-alpr error: {e}")
            return None, 0.0
        best = (None, 0.0)
        for text, conf in reads:
            fit = fit_plate(text)
            if fit:
                plate, cost = fit
                q = conf * (1.0 - cost / 3.0)
                if q > best[1]:
                    best = (plate, q)
            elif fit_plate(text, lengths=None):          # valid-looking but too short -> partial
                self.last_partials.append(_clean(text))
        return best

    def locate_plate(self, region, origin=(0, 0), head_bbox=None, moto_bbox=None):
        """Tight (x1, y1, x2, y2) of this rider's plate in `region` (fast-alpr detector), else None."""
        alpr = _get_alpr()
        if alpr is None or region is None or region.size == 0:
            return None
        try:
            with _ocr_lock:
                dets = alpr.detector.predict(region)
            rw = region.shape[1]
            best, best_score = None, None
            for d in dets or []:
                bb = d.bounding_box
                x1, y1, x2, y2 = int(bb.x1), int(bb.y1), int(bb.x2), int(bb.y2)
                bw, bh = x2 - x1, y2 - y1
                if not (bw >= 24 and bh >= 8 and bw >= 0.06 * rw and 1.2 <= bw / float(bh) <= 8.0):
                    continue                                      # must LOOK like a plate
                if not self._plate_belongs((x1, y1, x2, y2), origin, head_bbox, moto_bbox):
                    continue                                      # and belong to THIS rider
                score = float(d.confidence)
                if head_bbox is not None:                         # prefer the one right under the rider
                    hx1, _a, hx2, _b = head_bbox
                    score -= 0.15 * abs(origin[0] + (x1 + x2) / 2.0 - (hx1 + hx2) / 2.0) / max(hx2 - hx1, 1)
                if best_score is None or score > best_score:
                    best, best_score = (x1, y1, x2, y2), score
            return best
        except Exception as e:
            print(f"[PlateReader] locate error: {e}")
            return None

    def plate_image(self, frame, moto_bbox=None, head_bbox=None):
        """
        A clear, enlarged picture of the number plate for people to read (no OCR needed).
        Returns (image_or_None, found):
          found=True  -> the plate was located and cropped (zoomed + contrast + sharpened)
          found=False -> not located; returns the zoomed, enhanced motorcycle area instead
        """
        regions = self._regions(frame, moto_bbox, head_bbox)
        for region, _ref_w, org in regions:
            box = self.locate_plate(region, org, head_bbox, moto_bbox)
            if box:
                x1, y1, x2, y2 = box
                bw, bh = x2 - x1, y2 - y1
                crop = self._crop(region, x1 - 0.25 * bw, y1 - 0.45 * bh, x2 + 0.25 * bw, y2 + 0.45 * bh)   # generous: never cut a character
                if crop is not None:
                    return enhance_for_viewing(crop, 900), True
        if regions:
            return enhance_for_viewing(regions[0][0], 1000), False
        return None, False

    # legacy helpers (so old callers keep working)
    def read_from_region(self, frame, head_bbox, expand=120) -> Optional[str]:
        return self.read(frame, None, head_bbox)[0]

    def read_from_moto(self, frame, moto_bbox, expand=30) -> Optional[str]:
        return self.read(frame, moto_bbox, None)[0]

    def debug_dump(self, frame, moto_bbox=None, head_bbox=None, out_dir=None) -> List[str]:
        """Return human-readable lines of EVERYTHING EasyOCR saw (for diagnosing failures)."""
        lines = []
        alpr = _get_alpr()
        lines.append("  fast-alpr: " + ("installed" if alpr else "NOT installed  (pip install \"fast-alpr[onnx]\")"))
        if alpr is not None:
            for ri, (region, _w, _o) in enumerate(self._regions(frame, moto_bbox, head_bbox)):
                try:
                    res = alpr.predict(region)
                except Exception as e:
                    lines.append(f"  fast-alpr error: {e}"); continue
                lines.append(f"  fast-alpr region {ri}: {len(res)} plate box(es) found")
                for r in res:
                    t = r.ocr.text if r.ocr else None
                    bb = r.detection.bounding_box
                    mine = self._plate_belongs((int(bb.x1), int(bb.y1), int(bb.x2), int(bb.y2)), _o, head_bbox, moto_bbox)
                    fit = fit_plate(t) if t else None
                    lines.append(f"      det conf={r.detection.confidence:.2f}  " + ("" if mine else "[IGNORED: not this rider's plate] ") + f"text={t!r}  "
                                 + (f"-> valid plate {fit[0]}" if fit else
                                  ("-> PARTIAL (too short, need " + ",".join(map(str, sorted(ALLOWED_LENGTHS or []))) + " chars)"
                                   if (t and fit_plate(t, lengths=None)) else "-> not a valid Indian plate")))
        reader = _get_reader()
        if reader is None:
            return lines + ["EasyOCR not available"]
        for ri, (region, ref_w, _o) in enumerate(self._regions(frame, moto_bbox, head_bbox)):
            for ci, (crop, zoom) in enumerate(self._plate_crops(region, ref_w)):
                for vi, variant in enumerate(self._variants(crop, zoom)):
                    if out_dir is not None:
                        cv2.imwrite(str(Path(out_dir) / f"r{ri}_c{ci}_v{vi}.png"), variant)
                    with _ocr_lock:
                        dets = reader.readtext(
                            variant, allowlist=ALLOWLIST, detail=1, paragraph=False,
                            min_size=10, text_threshold=0.4, low_text=0.25,
                            width_ths=0.8, contrast_ths=0.1, adjust_contrast=0.6)
                    lines.append(f"  region {ri} zoom {zoom:.1f}x variant {vi} "
                                 f"({variant.shape[1]}x{variant.shape[0]}px): {len(dets)} text boxes")
                    for _b, text, conf in dets:
                        lines.append(f"      raw {text!r:22} conf={conf:.2f}")
                    for text, conf in _build_candidates(dets):
                        fit = fit_plate(text)
                        if fit:
                            lines.append(f"      -> plate candidate {fit[0]} (cost {fit[1]:.1f}, ocr conf {conf:.2f})")
        return lines

    # ---- regions -----------------------------------------------------------

    @staticmethod
    def _crop(frame, x1, y1, x2, y2):
        H, W = frame.shape[:2]
        x1, y1 = max(0, int(x1)), max(0, int(y1))
        x2, y2 = min(W, int(x2)), min(H, int(y2))
        if x2 - x1 < 8 or y2 - y1 < 8:
            return None
        return frame[y1:y2, x1:x2]

    @staticmethod
    def _crop_o(frame, x1, y1, x2, y2):
        """Like _crop but also returns the crop's top-left corner in the frame: (crop, ox, oy)."""
        H, W = frame.shape[:2]
        x1, y1 = max(0, int(x1)), max(0, int(y1))
        x2, y2 = min(W, int(x2)), min(H, int(y2))
        if x2 - x1 < 8 or y2 - y1 < 8:
            return None, 0, 0
        return frame[y1:y2, x1:x2], x1, y1

    @staticmethod
    def _plate_belongs(box, origin, head_bbox, moto_bbox):
        """
        Does a plate box (in region coordinates) plausibly belong to THIS rider's bike?
        Rejects plates of other vehicles in view (e.g. the goods truck behind the rider).
        Rule: horizontally in line with the rider's head, and below the head.
        """
        x1, y1, x2, y2 = box
        ox, oy = origin
        pcx, pcy = ox + (x1 + x2) / 2.0, oy + (y1 + y2) / 2.0
        if head_bbox is not None:
            hx1, hy1, hx2, hy2 = head_bbox
            hw, hh = max(hx2 - hx1, 1), max(hy2 - hy1, 1)
            if abs(pcx - (hx1 + hx2) / 2.0) > 2.5 * hw:
                return False
            return hy2 - 0.5 * hh <= pcy <= hy2 + 8 * hh
        if moto_bbox is not None:                     # no head known: must be inside the middle of the bike box
            mx1, my1, mx2, my2 = moto_bbox
            mw, mh = max(mx2 - mx1, 1), max(my2 - my1, 1)
            return mx1 + 0.1 * mw <= pcx <= mx2 - 0.1 * mw and my1 <= pcy <= my2 + 0.1 * mh
        return True

    def _regions(self, frame, moto_bbox, head_bbox):
        """
        Where could the plate be? It depends on camera angle, so don't guess one spot:
          1) the motorcycle box (+margin), limited to the RIDER'S COLUMN when the head is known,
             so other vehicles beside/behind (a truck, an auto) are not in the picture
          2) the area below the rider's head - front plates seen from above
        Returns [(crop, reference_width, (origin_x, origin_y))]. reference_width decides how much
        to zoom in, because plate text is a roughly fixed fraction of the bike's width.
        """
        regs = []
        if moto_bbox is not None:
            x1, y1, x2, y2 = moto_bbox
            w, h = x2 - x1, y2 - y1
            if w >= self.MIN_MOTO_W and h >= self.MIN_MOTO_H:
                rx1, rx2 = x1 - 0.15 * w, x2 + 0.15 * w
                if head_bbox is not None:
                    hx1, _hy1, hx2, _hy2 = head_bbox
                    hcx, hw = (hx1 + hx2) / 2.0, max(hx2 - hx1, 1)
                    half = max(3.0 * hw, 0.35 * w)             # at least ~70% of the bike's width
                    rx1, rx2 = max(rx1, hcx - half), min(rx2, hcx + half)
                c, ox, oy = self._crop_o(frame, rx1, y1 - 0.05 * h, rx2, y2 + 0.10 * h)
                if c is not None:
                    regs.append((c, float(min(w, rx2 - rx1)), (ox, oy)))
        if head_bbox is not None:
            hx1, hy1, hx2, hy2 = head_bbox
            hw, hh = hx2 - hx1, hy2 - hy1
            cx = (hx1 + hx2) / 2.0
            c, ox, oy = self._crop_o(frame, cx - 2.5 * hw, hy2, cx + 2.5 * hw, hy2 + 5 * hh)
            if c is not None:
                regs.append((c, 4.5 * float(hw), (ox, oy)))
        return regs

    def _plate_crops(self, region, ref_w):
        """[(image, zoom)]. Trained plate detector crops first (if present), then the region."""
        det = _get_plate_detector()
        crops = []
        if det is not None:
            try:
                res = det(region, conf=0.25, verbose=False)[0]
                boxes = sorted(res.boxes, key=lambda b: -float(b.conf[0]))[:2]
                for b in boxes:
                    x1, y1, x2, y2 = map(int, b.xyxy[0])
                    pw, ph = x2 - x1, y2 - y1
                    c = self._crop(region, x1 - 0.1 * pw, y1 - 0.2 * ph,
                                   x2 + 0.1 * pw, y2 + 0.2 * ph)
                    if c is not None:       # tight plate crop: zoom so it is ~400px wide
                        crops.append((c, max(2.0, min(6.0, 400.0 / c.shape[1]))))
            except Exception as e:
                print(f"[PlateReader] detector error: {e}")
        zoom = max(self.MIN_ZOOM, min(self.MAX_ZOOM, self.TARGET / max(ref_w, 1.0)))
        crops.append((region, zoom))
        return crops

    # ---- OCR ---------------------------------------------------------------

    def _variants(self, img, zoom):
        """Zoom in, then give EasyOCR a plain gray image and a contrast-enhanced one."""
        h, w = img.shape[:2]
        zoom = min(zoom, self.MAX_SIDE / float(max(h, w)))
        if zoom > 1.0:
            img = cv2.resize(img, None, fx=zoom, fy=zoom, interpolation=cv2.INTER_LANCZOS4)
        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        yield gray                                              # plain: no added artefacts
        enh = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8)).apply(gray)
        blur = cv2.GaussianBlur(enh, (0, 0), 1.5)
        yield cv2.addWeighted(enh, 1.5, blur, -0.5, 0)          # contrast + mild sharpen

    def _ocr_region(self, img, zoom) -> Tuple[Optional[str], float]:
        reader = _get_reader()
        if reader is None:
            return None, 0.0
        overall = (None, 0.0)
        for variant in self._variants(img, zoom):
            try:
                with _ocr_lock:
                    dets = reader.readtext(
                        variant, allowlist=ALLOWLIST, detail=1, paragraph=False,
                        min_size=10, text_threshold=0.4, low_text=0.25,
                        width_ths=0.8, contrast_ths=0.1, adjust_contrast=0.6)
            except Exception as e:
                print(f"[PlateReader] OCR error: {e}")
                continue
            best = (None, 0.0)
            for text, conf in _build_candidates(dets):
                fit = fit_plate(text)
                if not fit:
                    continue
                plate, cost = fit
                q = conf * (1.0 - cost / 3.0)
                if q > best[1]:
                    best = (plate, q)
            if best[1] > overall[1]:
                overall = best
            if overall[1] >= GOOD_ENOUGH:
                break
        return overall