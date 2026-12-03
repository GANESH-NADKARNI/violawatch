"""
Frame Processor — Production-Grade Detection Pipeline v3
- Custom helmet model (head detection) + COCO (motorcycle detection)
- Rider-only flagging, passengers ignored completely
- Multi-strategy plate reader
"""
import cv2
import numpy as np
from typing import List, Tuple, Dict, Optional
import sys, os, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from utils.plate_reader import PlateReader, consensus_plate
from utils import plate_reader as _prm


class FrameProcessor:
    COLORS = {
        "violation": (0, 0, 255),
        "safe":      (0, 220, 80),
        "vehicle":   (255, 140, 0),
        "plate":     (0, 220, 255),
        "passenger": (100, 100, 100),
    }
    HELMET_YES = {
        "with helmet","with-helmet","helmet","helmet on","wearing helmet",
        "head with helmet","head_with_helmet","has helmet","helmet_on","safe",
    }
    HELMET_NO = {
        "without helmet","without-helmet","no helmet","no-helmet",
        "head without helmet","head_without_helmet","no_helmet",
        "helmet off","not wearing helmet","unsafe","nohelmet","helmet_off",
    }

    def __init__(self, confidence=0.45):
        self.confidence   = confidence
        self.model        = None
        self.coco_model   = None
        self.custom_model = False
        self.class_map    = {}
        # Plate reading: one shared reader + a short memory per motorcycle so the
        # same bike is not OCR'd every frame and readings get voted on.
        self.plate_reader = PlateReader()
        self.plate_reader.warmup()          # load EasyOCR in background at startup
        self._plate_mem   = []
        self._calls       = 0
        # [detection] read_plates = auto | true | false
        #   auto  (default) = read plate TEXT only if the fast engine (fast-alpr) is installed
        #   false           = helmet detection only, no plate OCR at all
        try:
            import config as _c
            self.read_plates = str(_c.get("detection", "read_plates",
                                          os.environ.get("READ_PLATES", "auto"))).strip().lower()
        except Exception:
            self.read_plates = "auto"
        # A plate is only reported after this many frames read the SAME plate (config.ini
        # [detection] plate_min_agree, default 2). 1 = accept a single read (more wrong plates).
        try:
            import config as _cfg
            self.plate_min_agree = max(1, int(_cfg.get("detection", "plate_min_agree",
                                                       os.environ.get("PLATE_MIN_AGREE", "2"))))
        except Exception:
            self.plate_min_agree = 2
        self._load_models()

    def _load_models(self):
        try:
            from ultralytics import YOLO
            import config as cfg
            model_path = cfg.HELMET_MODEL or self._find_helmet_model()
            self.model = YOLO(model_path)
            self.custom_model = any(k in str(model_path).lower()
                                    for k in ("helmet","best","trained"))
            if self.custom_model:
                self._build_class_map(self.model.names)
                self.coco_model = YOLO("yolov8n.pt")
                print("[Processor] COCO vehicle detector loaded")
            print(f"[Processor] Model: {model_path}  custom={self.custom_model}")
        except ImportError:
            print("[Processor] ultralytics not installed -> demo mode")
        except Exception as e:
            print(f"[Processor] Load error: {e}")

    def _find_helmet_model(self) -> str:
        from pathlib import Path; import glob
        models_dir = Path(__file__).parent.parent / "models"
        models_dir.mkdir(exist_ok=True)
        for name in ("helmet_yolov8n.pt","helmet_yolov8s.pt","helmet_yolov8m.pt"):
            p = models_dir / name
            if p.exists() and p.stat().st_size > 100_000:
                return str(p)
        base = Path(__file__).parent.parent
        run_pts = glob.glob(str(base/"runs"/"**"/"best.pt"), recursive=True)
        if run_pts:
            return max(run_pts, key=lambda p: os.path.getmtime(p))
        return "yolov8n.pt"

    def _build_class_map(self, names: dict):
        self.class_map = {}
        for cid, name in names.items():
            n = name.lower().strip()
            if n in self.HELMET_YES:                                       self.class_map[cid] = "yes"
            elif n in self.HELMET_NO:                                      self.class_map[cid] = "no"
            elif any(k in n for k in ("motorcycle","motorbike","moto")):   self.class_map[cid] = "moto"
            elif any(k in n for k in ("car","vehicle","truck","suv")):     self.class_map[cid] = "car"
            elif "helmet" in n and "without" not in n and "no" not in n:   self.class_map[cid] = "yes"
            elif any(k in n for k in ("without","no helmet","no_helmet")): self.class_map[cid] = "no"
            else:                                                           self.class_map[cid] = "unknown"
        print(f"[Processor] Class map: { {names[k]:v for k,v in self.class_map.items()} }")

    def process(self, frame: np.ndarray) -> Tuple[np.ndarray, List[Dict]]:
        if self.model is None:
            return self._demo_mode(frame), []
        try:
            return self._run_detection(frame)
        except Exception as e:
            print(f"[Processor] Detection error: {e}")
            import traceback; traceback.print_exc()
            return frame.copy(), []

    def _run_detection(self, frame: np.ndarray):
        annotated  = frame.copy()
        violations = []

        # Step 1: Detect heads
        helmet_results = self.model(frame, conf=0.35, verbose=False)[0]
        persons = []
        for box in helmet_results.boxes:
            cls  = int(box.cls[0])
            conf = float(box.conf[0])
            x1,y1,x2,y2 = map(int, box.xyxy[0])
            if self.custom_model:
                role = self.class_map.get(cls, "unknown")
                if role == "yes":
                    persons.append({"bbox":(x1,y1,x2,y2),"conf":conf,"helmet":True})
                elif role == "no":
                    persons.append({"bbox":(x1,y1,x2,y2),"conf":conf,"helmet":False})
            else:
                if cls == 0:
                    persons.append({"bbox":(x1,y1,x2,y2),"conf":conf,"helmet":None})

        # Step 2: Detect motorcycles
        motorcycles, cars = [], []
        v_src = self.coco_model if self.coco_model else self.model
        v_res = v_src(frame, conf=0.30, verbose=False)[0]
        for box in v_res.boxes:
            cls  = int(box.cls[0])
            conf = float(box.conf[0])
            x1,y1,x2,y2 = map(int, box.xyxy[0])
            if cls == 3:
                motorcycles.append({"bbox":(x1,y1,x2,y2),"conf":conf})
                cv2.rectangle(annotated,(x1,y1),(x2,y2),self.COLORS["vehicle"],2)
            elif cls == 2:
                cars.append({"bbox":(x1,y1,x2,y2),"conf":conf})
                cv2.rectangle(annotated,(x1,y1),(x2,y2),self.COLORS["vehicle"],1)

        # Step 3: Match heads to motorcycles
        flagged = set()
        # Every head belongs to exactly ONE motorcycle (the one it sits on). Without this, a head inside
        # the zones of two overlapping bike boxes (scooter + a wide box covering a truck) was reported twice.
        owner = {}
        for mi, moto in enumerate(motorcycles):
            for p in self._heads_on_moto(moto["bbox"], persons):
                d = self._head_bike_distance(moto["bbox"], p["bbox"])
                if id(p) not in owner or d < owner[id(p)][1]:
                    owner[id(p)] = (mi, d)
        for mi, moto in enumerate(motorcycles):
            on_bike = [p for p in persons if owner.get(id(p), (None,))[0] == mi]
            if not on_bike:
                continue
            rider = self._identify_rider(moto["bbox"], on_bike)
            for p in on_bike:
                flagged.add(id(p))
                px1,py1,px2,py2 = p["bbox"]
                if p is rider:
                    has_helmet = p.get("helmet")
                    if has_helmet is None:
                        has_helmet = self._heuristic_helmet(frame, p["bbox"])
                    color = self.COLORS["safe"] if has_helmet else self.COLORS["violation"]
                    label = "HELMET OK" if has_helmet else "NO HELMET"
                    cv2.rectangle(annotated,(px1,py1),(px2,py2),color,3)
                    self._put_label(annotated,label,(px1,py1),color)
                    if not has_helmet:
                        violations.append({
                            "type":       "no_helmet",
                            "bbox":       (px1,py1,px2,py2),
                            "moto_bbox":  moto["bbox"],
                            "confidence": p["conf"],
                            "plate":      "UNKNOWN",
                        })
                else:
                    cv2.rectangle(annotated,(px1,py1),(px2,py2),self.COLORS["passenger"],1)
                    self._put_label(annotated,"PASSENGER",(px1,py1),self.COLORS["passenger"])

        # Step 4: Plate reading (shared reader, voting per motorcycle)
        self._calls += 1
        for v in violations:
            plate = None
            if self._plates_enabled():
                try:
                    plate, _q = self._resolve_plate(frame, v)
                except Exception as e:      # a plate problem must NEVER cost us the helmet detection
                    print(f"[Processor] plate reading failed (ignored): {e}")
            if plate:
                v["plate"] = plate
                bx1, _, bx2, by2 = v["bbox"]
                cv2.rectangle(annotated, (bx1, by2), (bx2, by2+26), self.COLORS["plate"], -1)
                cv2.putText(annotated, plate, (bx1+4, by2+20),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.65, (0, 0, 0), 2)
        self._plate_mem = [m for m in self._plate_mem if self._calls - m["seen"] <= 30]

        return annotated, violations

    # ── PLATE VOTING ──────────────────────────────────────────────────────

    PLATE_MAX_READS = 8      # never OCR the same bike more than this many times
    PLATE_DONE_SCORE = 2.0   # stop once the full-length reads add up to this much evidence
    PLATE_TIME_BUDGET = 8.0  # seconds of OCR we may spend on ONE bike, then we stop trying

    def _plates_enabled(self):
        m = self.read_plates
        if isinstance(m, bool):
            return m
        m = str(m).strip().lower()
        if m in ("1", "true", "yes", "on"):
            return True
        if m in ("0", "false", "no", "off"):
            return False
        return _prm._get_alpr() is not None          # auto: only when the fast engine is available

    def _match_plate_mem(self, mbox):
        """Find the memory entry of the same motorcycle (IoU or close centre)."""
        x1, y1, x2, y2 = mbox
        cx, cy = (x1 + x2) / 2.0, (y1 + y2) / 2.0
        size = max(x2 - x1, y2 - y1)
        best, best_d = None, None
        for m in self._plate_mem:
            ax1, ay1, ax2, ay2 = m["bbox"]
            d = ((cx - (ax1 + ax2) / 2.0) ** 2 + (cy - (ay1 + ay2) / 2.0) ** 2) ** 0.5
            if d < max(size, max(ax2 - ax1, ay2 - ay1)) and (best is None or d < best_d):
                best, best_d = m, d
        return best

    def _resolve_plate(self, frame, v):
        """
        Read the plate for this violation, keeping a short memory per motorcycle.
        Only FULL-length plates are kept. The final plate is a character-by-character vote
        over the reads from different frames (falls back to the best single read).
        """
        mbox = v.get("moto_bbox") or v["bbox"]
        m = self._match_plate_mem(mbox)
        if m is None:
            m = {"bbox": mbox, "votes": {}, "reads": 0, "done": False, "good": [],
                 "plate": None, "score": 0.0, "seen": self._calls, "spent": 0.0}
            self._plate_mem.append(m)
        m["bbox"], m["seen"] = mbox, self._calls

        max_reads = self.PLATE_MAX_READS if _prm._get_alpr() is not None else 2   # EasyOCR alone is slow
        if not m["done"] and m["reads"] < max_reads and m["spent"] < self.PLATE_TIME_BUDGET:
            m["reads"] += 1
            t0 = time.perf_counter()
            plate, q = self.plate_reader.read(frame, v.get("moto_bbox"), v["bbox"])
            m["spent"] += time.perf_counter() - t0
            if plate:
                m["good"].append((plate, q))
                m["votes"][plate] = m["votes"].get(plate, 0.0) + q
            if m["good"]:
                best_exact = max(m["votes"], key=m["votes"].get)
                cons = consensus_plate(m["good"])
                support = lambda s: sum(1 for pl, _ in m["good"] if pl == s)
                pick = None
                for cand in (cons, best_exact):          # vote result first, then best single read
                    if cand and support(cand) >= self.plate_min_agree:
                        pick = cand
                        break
                m["plate"] = pick                         # None until enough frames agree
                m["score"] = sum(w for _, w in m["good"])
                if pick and m["score"] >= self.PLATE_DONE_SCORE:
                    m["done"] = True
        return m["plate"], m["score"]

    @staticmethod
    def _head_bike_distance(vbbox, hbbox):
        """
        How well does this head fit sitting on this bike? Smaller = better. Measured in head-sizes:
        the head should be centred over the bike and its centre about one head-height above the bike's top.
        """
        mx1, my1, mx2, _my2 = vbbox
        hx1, hy1, hx2, hy2 = hbbox
        hw, hh = max(hx2 - hx1, 1), max(hy2 - hy1, 1)
        dx = ((hx1 + hx2) / 2.0 - (mx1 + mx2) / 2.0) / hw
        dy = ((hy1 + hy2) / 2.0 - (my1 - hh)) / hh
        return (dx * dx + dy * dy) ** 0.5

    def _heads_on_moto(self, vbbox, persons):
        mx1,my1,mx2,my2 = vbbox
        mw = mx2-mx1; mh = my2-my1
        zone_x1 = mx1 - int(mw*0.50)
        zone_x2 = mx2 + int(mw*0.50)
        zone_y1 = my1 - int(mh*2.0)
        zone_y2 = my2 + int(mh*0.30)
        result = []
        for p in persons:
            px1,py1,px2,py2 = p["bbox"]
            pcx = (px1+px2)/2; pcy = (py1+py2)/2
            if zone_x1 <= pcx <= zone_x2 and zone_y1 <= pcy <= zone_y2:
                result.append(p)
        return result

    def _identify_rider(self, vbbox, persons):
        """Rider = lowest head (highest y2). 80% vertical, 20% horizontal."""
        if len(persons) == 1:
            return persons[0]
        mx1,my1,mx2,my2 = vbbox
        mcx = (mx1+mx2)/2
        def score(p):
            px1,py1,px2,py2 = p["bbox"]
            vert  = py2 / max(my2, 1)
            horiz = 1 - abs((px1+px2)/2 - mcx) / max(mx2-mx1, 1)
            return vert*0.80 + horiz*0.20
        return max(persons, key=score)

    def _heuristic_helmet(self, frame, bbox) -> bool:
        x1,y1,x2,y2 = bbox
        ph=y2-y1; pw=x2-x1
        if ph<30 or pw<15: return False
        mx=int(pw*0.10)
        head=frame[max(0,y1):min(frame.shape[0],y1+int(ph*0.30)),
                   max(0,x1+mx):min(frame.shape[1],x2-mx)]
        if head.size==0 or head.shape[0]<6 or head.shape[1]<6: return False
        hsv=cv2.cvtColor(head,cv2.COLOR_BGR2HSV)
        gray=cv2.cvtColor(head,cv2.COLOR_BGR2GRAY)
        skin=(cv2.inRange(hsv,np.array([0,15,50]),np.array([22,200,255]))|
              cv2.inRange(hsv,np.array([0,20,30]),np.array([20,220,210]))|
              cv2.inRange(hsv,np.array([168,15,50]),np.array([180,200,255])))
        skin_r=float(np.sum(skin>0))/max(head.shape[0]*head.shape[1],1)
        if skin_r>0.30: return False
        gh,gw=max(head.shape[0]//3,1),max(head.shape[1]//3,1)
        smooth=sum(1 for r in range(3) for c in range(3)
            if gray[r*gh:(r+1)*gh,c*gw:(c+1)*gw].size>0 and
               float(np.std(gray[r*gh:(r+1)*gh,c*gw:(c+1)*gw]))<30)/9
        h_ch=hsv[:,:,0].flatten().astype(int)
        dom=float(np.max(np.bincount(h_ch,minlength=180)))/max(len(h_ch),1)
        return smooth*0.45+dom*0.35+(1-skin_r)*0.20>0.58

    def _demo_mode(self, frame):
        out=frame.copy(); h,w=frame.shape[:2]
        cv2.rectangle(out,(0,0),(w,55),(15,15,15),-1)
        cv2.putText(out,"DEMO — pip install ultralytics",
                    (10,22),cv2.FONT_HERSHEY_SIMPLEX,0.65,(0,220,220),2)
        return out

    def _put_label(self, frame, text, pos, color):
        x,y=pos; fs,ft=0.52,2
        (tw,th),_=cv2.getTextSize(text,cv2.FONT_HERSHEY_SIMPLEX,fs,ft)
        y=max(y,th+6)
        cv2.rectangle(frame,(x,y-th-5),(x+tw+6,y+4),color,-1)
        cv2.putText(frame,text,(x+3,y),cv2.FONT_HERSHEY_SIMPLEX,fs,(255,255,255),ft)