"""ViolaWatch — Production Violation Detector v3
Motorcycle ID tracking — each moto saved ONCE maximum.
"""
import cv2, os, time, threading, base64
import numpy as np
from datetime import datetime
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).parent.parent))
from utils.frame_processor import FrameProcessor
import config as cfg


class ViolationDetector:
    def __init__(self, db=None, on_violation=None):
        self.db             = db
        self.on_violation   = on_violation
        self.processor      = FrameProcessor(cfg.CONFIDENCE)
        # Optional: record a violation ONLY when its full plate number was read
        # (config.ini  [detection] require_plate = true).  Default: false = record every violation.
        self.REQUIRE_PLATE  = str(cfg.get("detection", "require_plate", "false")).strip().lower() in ("1", "true", "yes", "on")
        self.is_running     = False
        self.cap            = None
        self._lock          = threading.Lock()
        self._current_frame = None
        self._seen: dict    = {}
        self.COOLDOWN       = max(cfg.COOLDOWN, 30)
        self.stats          = {"fps":0,"total":0,"helmet":0,"frames":0}
        self._verify_buf    = {}
        self.VERIFY_HITS    = 5
        self.VERIFY_WINDOW  = 60

    # ── LIVE CAMERA ───────────────────────────────────────────────────────

    def start_live(self, source=0):
        self.cap = cv2.VideoCapture(source)
        if not self.cap.isOpened():
            raise RuntimeError(f"Cannot open source: {source}")
        self.cap.set(cv2.CAP_PROP_FRAME_WIDTH, 1280)
        self.cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 720)
        self.cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        self.is_running = True
        threading.Thread(target=self._live_loop, daemon=True).start()
        print(f"[Detector] Live started: {source}")

    def stop(self):
        self.is_running = False
        if self.cap:
            self.cap.release()
            self.cap = None

    def _live_loop(self):
        fc, fps_t, fps_cnt, proc_frame = 0, time.time(), 0, 0
        while self.is_running:
            ret, frame = self.cap.read()
            if not ret:
                time.sleep(0.05); continue
            fc += 1; fps_cnt += 1
            if time.time()-fps_t >= 1.0:
                self.stats["fps"] = fps_cnt; fps_cnt=0; fps_t=time.time()
            if fc % cfg.FRAME_SKIP != 0: continue
            proc_frame += 1
            self.stats["frames"] += 1
            annotated, violations = self.processor.process(frame)
            self._draw_hud(annotated)
            active_keys = set()
            for v in violations:
                key = self._vkey(v)
                active_keys.add(key)
                self._auto_verify(frame, v, key, proc_frame)
            for key, buf in list(self._verify_buf.items()):
                if buf["committed"] or key not in active_keys: continue
                if buf["hits"] < self.VERIFY_HITS:
                    bx1,by1,bx2,by2 = buf["last_v"].get("bbox",(0,0,50,50))
                    cv2.rectangle(annotated,(bx1,by1),(bx2,by2),(0,220,255),2)
                    pct = int(buf["hits"]/self.VERIFY_HITS*100)
                    self._put_verify_label(annotated,f"VERIFYING {pct}%",(bx1,by1))
            self._verify_buf = {k:b for k,b in self._verify_buf.items()
                if proc_frame-b["first_frame"] < self.VERIFY_WINDOW*2
                and not (b["committed"] and proc_frame-b["first_frame"]>self.VERIFY_WINDOW)}
            with self._lock:
                self._current_frame = annotated.copy()

    # ── VIDEO FILE ────────────────────────────────────────────────────────

    def process_video_file(self, path, job_id=None, progress_cb=None, done_cb=None):
        threading.Thread(target=self._video_file_loop,
                         args=(path,job_id,progress_cb,done_cb), daemon=True).start()

    def _video_file_loop(self, path, job_id, progress_cb, done_cb):
        cap = cv2.VideoCapture(path)
        if not cap.isOpened():
            if done_cb: done_cb(0, "Cannot open video")
            return
        total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        fps   = cap.get(cv2.CAP_PROP_FPS) or 25
        if self.db and job_id:
            self.db.update_job(job_id, status="processing", total_frames=total)

        # ── Motorcycle ID tracker ─────────────────────────────────────────
        # Each unique moto gets an ID. Once saved → never saved again.
        # Matching by IoU + center distance across frames.
        moto_tracks   = {}   # id -> {bbox, saved, hits, best_frame, best_v, last_fc}
        next_id       = [0]
        saved_plates  = set()
        saved_heads   = []     # (frame, head x, head y, head width) of riders already saved
        violations_count = 0
        fc   = 0
        skip = max(int(fps * 0.5), 3)

        def find_track(bbox, head=None):
            x1,y1,x2,y2 = bbox
            cx=(x1+x2)/2; cy=(y1+y2)/2
            # IoU match
            best_id, best_score = None, 0.15
            for mid, t in moto_tracks.items():
                iou = _iou(bbox, t["bbox"])
                if iou > best_score:
                    best_score = iou; best_id = mid
            if best_id is not None: return best_id
            # Center distance match (for fast-moving vehicles)
            best_id, best_dist = None, 220
            for mid, t in moto_tracks.items():
                tx1,ty1,tx2,ty2 = t["bbox"]
                d = ((cx-(tx1+tx2)/2)**2 + (cy-(ty1+ty2)/2)**2)**0.5
                if d < best_dist:
                    best_dist = d; best_id = mid
            if best_id is not None: return best_id
            # The bike box can jump (a wide box covering a truck behind, etc.) but the rider's HEAD moves
            # smoothly. A track can match only one rider per frame, so two riders never merge.
            if head is not None:
                hx1, hy1, hx2, hy2 = head
                hcx, hcy, hw = (hx1 + hx2) / 2.0, (hy1 + hy2) / 2.0, max(hx2 - hx1, 1)
                best_d = None
                for mid, t in moto_tracks.items():
                    th = t.get("head")
                    if th is None or t["last_fc"] == fc or fc - t["last_fc"] > skip * 3: continue
                    dd = ((hcx - (th[0] + th[2]) / 2.0) ** 2 + (hcy - (th[1] + th[3]) / 2.0) ** 2) ** 0.5
                    if dd < 4.0 * max(hw, max(th[2] - th[0], 1)) and (best_d is None or dd < best_d):
                        best_d, best_id = dd, mid
            return best_id

        def _iou(a, b):
            ax1,ay1,ax2,ay2=a; bx1,by1,bx2,by2=b
            ix1=max(ax1,bx1); iy1=max(ay1,by1)
            ix2=min(ax2,bx2); iy2=min(ay2,by2)
            if ix2<=ix1 or iy2<=iy1: return 0.0
            inter=(ix2-ix1)*(iy2-iy1)
            return inter/(max((ax2-ax1)*(ay2-ay1),1)+max((bx2-bx1)*(by2-by1),1)-inter)

        while True:
            ret, frame = cap.read()
            if not ret: break
            fc += 1
            if fc % skip != 0: continue

            annotated, violations = self.processor.process(frame)
            with self._lock:
                self._current_frame = annotated.copy()

            seen_ids = set()
            for v in violations:
                moto_bbox = v.get("moto_bbox") or v["bbox"]
                mid = find_track(moto_bbox, v["bbox"])

                if mid is None:
                    mid = next_id[0]; next_id[0] += 1
                    moto_tracks[mid] = {
                        "bbox": moto_bbox, "saved": False,
                        "hits": 0, "best_frame": frame.copy(),
                        "best_v": v, "last_fc": fc, "plate": None,
                        "pf": None, "pf_score": 0.0, "head": v["bbox"],
                    }

                t = moto_tracks[mid]
                t["bbox"]   = moto_bbox
                t["head"]   = v["bbox"]
                t["last_fc"] = fc
                seen_ids.add(mid)

                if t["saved"]:
                    # Saved early (often while the bike is still far). If a clearly better view of
                    # the plate shows up later, overwrite the plate picture (the DB row is unchanged).
                    if t.get("snap") and cfg.SAVE_SNAPS:
                        sc = self._view_score(frame, moto_bbox)
                        if sc > 1.3 * t["pf_score"]:
                            t["pf_score"] = sc
                            self._save_plate_image(frame, {"moto_bbox": moto_bbox, "bbox": v["bbox"]},
                                                   (frame, moto_bbox, v["bbox"]),
                                                   os.path.join(cfg.SNAPSHOT_DIR, t["snap"][:-4] + "_plate.jpg"))
                    continue

                t["hits"] += 1
                if v.get("plate", "UNKNOWN") != "UNKNOWN":
                    t["plate"] = v["plate"]          # latest voted plate for this bike
                sc = self._view_score(frame, moto_bbox)      # keep the sharpest, closest view of this bike
                if t["pf"] is None or sc > t["pf_score"]:
                    t["pf_score"], t["pf"] = sc, (frame.copy(), moto_bbox, v["bbox"])
                if v["confidence"] > t["best_v"]["confidence"]:
                    t["best_frame"] = frame.copy()
                    t["best_v"]     = v

                # Save after 2 hits — enough to confirm, avoid false positives
                if t["hits"] >= 2:
                    if t["plate"]: t["best_v"]["plate"] = t["plate"]
                    t["best_v"]["plate_src"] = t.get("pf")
                    plate = t["best_v"].get("plate","UNKNOWN")
                    if self.REQUIRE_PLATE and plate == "UNKNOWN":
                        continue          # keep tracking this bike until a full plate is read
                    if self._dup_recent(saved_heads, t["best_v"]["bbox"], fc, skip):
                        t["saved"] = True
                        print(f"[Video] Moto#{mid} skipped: the same rider was just saved")
                        continue
                    t["saved"] = True
                    if plate != "UNKNOWN" and plate in saved_plates:
                        print(f"[Video] Duplicate plate {plate} skipped")
                        continue
                    t["snap"] = self._save_violation(t["best_frame"], t["best_v"], "video")
                    hb = t["best_v"]["bbox"]
                    saved_heads.append((fc, (hb[0] + hb[2]) / 2.0, (hb[1] + hb[3]) / 2.0, max(hb[2] - hb[0], 1)))
                    if plate != "UNKNOWN": saved_plates.add(plate)
                    violations_count += 1
                    print(f"[Video] ✅ Moto#{mid} saved  hits={t['hits']}  plate={plate}")

            # Remove stale tracks (not seen for >10 samples)
            stale = [mid for mid,t in moto_tracks.items()
                     if fc - t["last_fc"] > skip*10]
            for mid in stale:
                t = moto_tracks.pop(mid)
                # If seen only once and never saved — save on exit
                if not t["saved"] and t["hits"] >= 1:
                    if t["plate"]: t["best_v"]["plate"] = t["plate"]
                    t["best_v"]["plate_src"] = t.get("pf")
                    plate = t["best_v"].get("plate","UNKNOWN")
                    if self.REQUIRE_PLATE and plate == "UNKNOWN":
                        print(f"[Video] Moto#{mid} skipped: no full plate number read")
                    elif plate == "UNKNOWN" or plate not in saved_plates:
                        self._save_violation(t["best_frame"], t["best_v"], "video")
                        if plate != "UNKNOWN": saved_plates.add(plate)
                        violations_count += 1
                        print(f"[Video] ✅ Moto#{mid} exit-save  plate={plate}")

            if progress_cb and fc%(skip*5)==0:
                progress_cb(int(fc/max(total,1)*100), fc, violations_count)
            if self.db and job_id and fc%(skip*10)==0:
                self.db.update_job(job_id, processed=fc,
                                   violations_found=violations_count)

        # End of video — save any unsaved 1-hit tracks
        for mid, t in moto_tracks.items():
            if not t["saved"] and t["hits"] >= 1:
                if t["plate"]: t["best_v"]["plate"] = t["plate"]
                t["best_v"]["plate_src"] = t.get("pf")
                plate = t["best_v"].get("plate","UNKNOWN")
                if self.REQUIRE_PLATE and plate == "UNKNOWN":
                    print(f"[Video] Moto#{mid} skipped: no full plate number read")
                elif plate == "UNKNOWN" or plate not in saved_plates:
                    self._save_violation(t["best_frame"], t["best_v"], "video")
                    violations_count += 1

        cap.release()
        if self.db and job_id:
            self.db.update_job(job_id, status="done", processed=total,
                               violations_found=violations_count,
                               completed_at=datetime.now())
        if done_cb:
            done_cb(violations_count, None)

    # ── AUTO-VERIFY (LIVE) ────────────────────────────────────────────────

    def _vkey(self, v):
        # Zone key = motorcycle position only. (A plate appearing mid-verification
        # must not switch the key, or the hit counter restarts.)
        bbox = v.get("moto_bbox") or v.get("bbox",(0,0,100,100))
        x1,y1,x2,y2 = bbox
        return ((x1+x2)//2//200, (y1+y2)//2//200, v["type"])

    def _auto_verify(self, frame, v, key, proc_frame):
        now = time.time()
        if now - self._seen.get(key,0) < self.COOLDOWN: return
        buf = self._verify_buf.get(key)
        if buf is None or proc_frame-buf["first_frame"] > self.VERIFY_WINDOW:
            mb0 = v.get("moto_bbox") or v["bbox"]; sc0 = self._view_score(frame, mb0)
            self._verify_buf[key] = {"hits":1,"first_frame":proc_frame,
                "committed":False,"last_v":v,"last_frame":frame.copy(),
                "plate": v.get("plate") if v.get("plate","UNKNOWN") != "UNKNOWN" else None,
                "pf": (frame.copy(), mb0, v["bbox"]), "pf_score": sc0}
            return
        if buf["committed"]: return
        buf["hits"] += 1
        if v.get("plate", "UNKNOWN") != "UNKNOWN":
            buf["plate"] = v["plate"]
        mb = v.get("moto_bbox") or v["bbox"]; sc = self._view_score(frame, mb)
        if sc > buf["pf_score"]:
            buf["pf_score"], buf["pf"] = sc, (frame.copy(), mb, v["bbox"])
        if v["confidence"] > buf["last_v"]["confidence"]:
            buf["last_v"] = v; buf["last_frame"] = frame.copy()
        if buf["hits"] >= self.VERIFY_HITS:
            if buf.get("plate"): buf["last_v"]["plate"] = buf["plate"]
            buf["last_v"]["plate_src"] = buf.get("pf")
            v = buf["last_v"]
            plate = v.get("plate","UNKNOWN")
            if self.REQUIRE_PLATE and plate == "UNKNOWN":
                return                    # not recorded until a full plate number is read
            if self._dup_head(v["bbox"], now):
                buf["committed"] = True; self._seen[key] = now
                print("[Live] skipped: the same rider was just saved")
                return
            buf["committed"] = True; self._seen[key] = now
            self._remember_head(v["bbox"], now)
            if plate != "UNKNOWN":
                pk = (plate, v["type"])
                if now - self._seen.get(pk,0) < self.COOLDOWN*2: return
                self._seen[pk] = now
            print(f"[Live] ✅ {v['type']} plate={plate} hits={buf['hits']}")
            self._save_violation(buf["last_frame"], buf["last_v"], "live")

    # ── SAVE ─────────────────────────────────────────────────────────────

    @staticmethod
    def _dup_recent(saved_heads, head, fc, skip):
        """Was (almost) this same rider just saved in an EARLIER sampled frame? (video)"""
        hx1, hy1, hx2, hy2 = head
        cx, cy, hw = (hx1 + hx2) / 2.0, (hy1 + hy2) / 2.0, max(hx2 - hx1, 1)
        for sfc, scx, scy, shw in saved_heads:
            if sfc != fc and fc - sfc <= skip * 2 and ((cx - scx) ** 2 + (cy - scy) ** 2) ** 0.5 < 2.0 * max(hw, shw):
                return True
        return False

    def _dup_head(self, head, now):
        """Live camera: was this rider (head position) saved within the last 3 seconds?"""
        rh = self.__dict__.setdefault("_recent_heads", [])
        rh[:] = [r for r in rh if now - r[0] <= 3.0]
        hx1, hy1, hx2, hy2 = head
        cx, cy, hw = (hx1 + hx2) / 2.0, (hy1 + hy2) / 2.0, max(hx2 - hx1, 1)
        return any(((cx - r[1]) ** 2 + (cy - r[2]) ** 2) ** 0.5 < 2.0 * max(hw, r[3]) for r in rh)

    def _remember_head(self, head, now):
        rh = self.__dict__.setdefault("_recent_heads", [])
        hx1, hy1, hx2, hy2 = head
        rh.append((now, (hx1 + hx2) / 2.0, (hy1 + hy2) / 2.0, max(hx2 - hx1, 1)))

    @staticmethod
    def _view_score(frame, moto):
        """Higher = sharper AND closer view of the motorcycle (best frame for reading its plate)."""
        try:
            H, W = frame.shape[:2]
            x1, y1, x2, y2 = max(0, int(moto[0])), max(0, int(moto[1])), min(W, int(moto[2])), min(H, int(moto[3]))
            if x2 - x1 < 20 or y2 - y1 < 20:
                return 0.0
            g = cv2.cvtColor(frame[y1:y2, x1:x2], cv2.COLOR_BGR2GRAY)
            g = cv2.resize(g, (256, max(8, int(256 * g.shape[0] / g.shape[1]))))
            return float(cv2.Laplacian(g, cv2.CV_64F).var()) * (x2 - x1)
        except Exception:
            return 0.0

    def _save_plate_image(self, frame, v, src, path):
        """Save a clear, enlarged picture of the number plate (shown on the website). Never raises."""
        try:
            if src:
                pframe, pmoto = src[0], src[1]
                head = src[2] if len(src) > 2 else None      # head box of THAT frame (anchors the plate to this rider)
            else:
                pframe, pmoto, head = frame, v.get("moto_bbox"), v.get("bbox")
            img, found = self.processor.plate_reader.plate_image(pframe, pmoto, head)
            if img is None:
                return
            if not found:                         # say so, so nobody mistakes it for an exact plate crop
                bar = np.zeros((34, img.shape[1], 3), np.uint8)
                cv2.putText(bar, "plate not auto-located - zoomed view", (10, 23),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.6, (255, 255, 255), 1, cv2.LINE_AA)
                img = np.vstack([bar, img])
            cv2.imwrite(path, img, [cv2.IMWRITE_JPEG_QUALITY, 95])
        except Exception as e:
            print(f"[Detector] plate image failed (ignored): {e}")

    def _save_violation(self, frame, v, source_type="live"):
        plate_src = v.pop("plate_src", None)      # frames must not travel into callbacks / JSON
        plate = v.get("plate","UNKNOWN")
        snap_filename = ""
        if cfg.SAVE_SNAPS:
            os.makedirs(cfg.SNAPSHOT_DIR, exist_ok=True)
            ts    = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
            fname = f"{v['type']}_{plate}_{ts}.jpg"
            spath = os.path.join(cfg.SNAPSHOT_DIR, fname)
            x1,y1,x2,y2 = v.get("bbox",(0,0,frame.shape[1],frame.shape[0]))
            m=80; H,W=frame.shape[:2]
            crop = frame[max(0,y1-m):min(H,y2+m), max(0,x1-m):min(W,x2+m)]
            if crop.size>0 and cv2.imwrite(spath, crop):
                snap_filename = fname
                self._save_plate_image(frame, v, plate_src, spath[:-4] + "_plate.jpg")
        if self.db:
            self.db.insert_violation({
                "timestamp":      datetime.now(),
                "violation_type": v["type"],
                "plate_number":   plate,
                "confidence":     v.get("confidence",0),
                "snapshot_path":  snap_filename,
                "location":       cfg.get("camera","location","Camera 1"),
                "source_type":    source_type,
            })
        self.stats["total"] += 1
        if "helmet" in v["type"]: self.stats["helmet"] += 1
        if self.on_violation: self.on_violation(v, snap_filename)
        return snap_filename

    # ── HUD ───────────────────────────────────────────────────────────────

    def _draw_hud(self, frame):
        h,w = frame.shape[:2]
        ov  = frame.copy()
        cv2.rectangle(ov,(0,0),(w,58),(8,12,18),-1)
        cv2.addWeighted(ov,0.75,frame,0.25,0,frame)
        pending = sum(1 for b in self._verify_buf.values() if not b["committed"])
        cv2.putText(frame,
            f"LIVE  FPS:{self.stats['fps']}  Saved:{self.stats['total']}  Verifying:{pending}",
            (10,22),cv2.FONT_HERSHEY_SIMPLEX,0.60,(0,230,120),2)
        cv2.putText(frame,
            f"No Helmet:{self.stats['helmet']}  Auto-verify x{self.VERIFY_HITS}",
            (10,46),cv2.FONT_HERSHEY_SIMPLEX,0.46,(200,180,80),1)

    def _put_verify_label(self, frame, text, pos):
        x,y=pos; y=max(y-8,12); fs,ft=0.48,1
        (tw,th),_=cv2.getTextSize(text,cv2.FONT_HERSHEY_SIMPLEX,fs,ft)
        cv2.rectangle(frame,(x,y-th-4),(x+tw+6,y+4),(0,160,200),-1)
        cv2.putText(frame,text,(x+3,y),cv2.FONT_HERSHEY_SIMPLEX,fs,(255,255,255),ft)

    def get_frame_b64(self) -> str:
        with self._lock:
            if self._current_frame is None: return ""
            _,buf = cv2.imencode(".jpg",self._current_frame,
                                 [cv2.IMWRITE_JPEG_QUALITY,78])
            return base64.b64encode(buf).decode()