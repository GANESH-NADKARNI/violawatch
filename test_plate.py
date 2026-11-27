"""
Test number-plate reading on a VIDEO (or one image) and see what EasyOCR reads.

Usage (from the project folder, venv active):
    python test_plate.py "D:\\video.mp4" 2 --debug

      2        = start at 2 seconds (optional, default 0).  Use the part where a
                 bike with a visible plate comes close to the camera.
      --debug  = also print EVERYTHING EasyOCR saw for each big bike (paste this to me)

Only the 3 biggest bikes per frame are tested; bikes narrower than 150px are skipped
because a plate on them is only a few pixels wide (nothing could read it).
Crops EasyOCR was given are saved in ./plate_debug/ .
"""
import sys
from pathlib import Path

import cv2

sys.path.insert(0, str(Path(__file__).resolve().parent))
from utils.plate_reader import PlateReader, _get_reader

VIDEO_EXT = {".mp4", ".avi", ".mov", ".mkv", ".m4v", ".wmv"}
MAX_FRAMES = 12          # sampled frames (one every 0.5 s)
MIN_BIKE_W = 150         # narrower bikes: plate too small to read


def find_motorcycles(coco, img):
    res = coco(img, conf=0.30, verbose=False)[0]
    boxes = [tuple(map(int, b.xyxy[0])) for b in res.boxes if int(b.cls[0]) == 3]
    return sorted(boxes, key=lambda b: -(b[2] - b[0]) * (b[3] - b[1]))


def frames_from(path, start_sec):
    if Path(path).suffix.lower() in VIDEO_EXT:
        cap = cv2.VideoCapture(path)
        if not cap.isOpened():
            print("Could not open video:", path)
            return
        fps = cap.get(cv2.CAP_PROP_FPS) or 25
        step = max(int(fps * 0.5), 3)
        idx = int(start_sec * fps)
        cap.set(cv2.CAP_PROP_POS_FRAMES, idx)
        while True:
            ok, frame = cap.read()
            if not ok:
                break
            if idx % step == 0:
                yield f"t={idx / fps:.1f}s", frame
            idx += 1
        cap.release()
    else:
        img = cv2.imread(path)
        if img is None:
            print("Could not read image:", path)
            return
        yield "image", img


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    debug = "--debug" in sys.argv
    if not args:
        print(__doc__)
        return
    path = args[0]
    start = float(args[1]) if len(args) > 1 else 0.0

    from utils.plate_reader import _get_alpr
    print("engines:  fast-alpr =", "YES" if _get_alpr() else "no  (pip install \"fast-alpr[onnx]\")",
          "|  EasyOCR =", "YES" if _get_reader() else "no  (pip install easyocr)")
    if _get_reader() is None and _get_alpr() is None:
        print("No plate engine available.")
        return
    try:
        from ultralytics import YOLO
        coco = YOLO("yolov8n.pt")
    except Exception as e:
        print("Needs ultralytics + yolov8n.pt to find motorcycles:", e)
        return

    out = Path("plate_debug")
    out.mkdir(exist_ok=True)
    pr = PlateReader()
    tested = read_ok = skipped_small = 0
    seen = {}

    for n, (label, frame) in enumerate(frames_from(path, start)):
        if n >= MAX_FRAMES:
            break
        bikes = find_motorcycles(coco, frame)
        big = [b for b in bikes if (b[2] - b[0]) >= MIN_BIKE_W][:3]
        skipped_small += len(bikes) - len(big)
        if not big:
            print(f"{label}: {len(bikes)} bike(s), none big enough to read a plate")
            continue
        for k, moto in enumerate(big):
            w, h = moto[2] - moto[0], moto[3] - moto[1]
            plate, q = pr.read(frame, moto, None)
            tested += 1
            if plate:
                read_ok += 1
                seen[plate] = seen.get(plate, 0) + 1
            tag = label.replace("=", "").replace(".", "_")
            cv2.imwrite(str(out / f"{tag}_bike{k}.png"), frame[max(0, moto[1]):moto[3], max(0, moto[0]):moto[2]])
            print(f"{label}: bike {k} ({w}x{h}px) -> {plate or 'UNKNOWN'}"
                  + (f"  (quality {q:.2f}, read by {pr.last_engine})" if plate else ""))
            if debug:
                for line in pr.debug_dump(frame, moto, None, out_dir=out):
                    print(line)

    print(f"\nSUMMARY: read a plate on {read_ok} of {tested} readable-size bikes "
          f"({skipped_small} small/far bikes skipped)")
    if seen:
        print("Plates seen:", ", ".join(f"{p} x{c}" for p, c in sorted(seen.items(), key=lambda x: -x[1])))
    print("Bike crops + the exact images given to EasyOCR are in ./plate_debug/")


if __name__ == "__main__":
    main()