# ViolaWatch v2

Real-time **helmet violation detection** for motorcycles. It watches a live camera or an uploaded video,
finds riders without a helmet (ignoring passengers), saves a snapshot and a clear picture of the
**number plate**, stores everything in a database, and shows it all on a web dashboard that also works
from a phone.

Author: Ganesh Nadkarni

---

## Contents

1. [What it does](#1-what-it-does)
2. [How detection works](#2-how-detection-works)
3. [Requirements](#3-requirements)
4. [Installation](#4-installation-windows--git-bash)
5. [Models](#5-models)
6. [Running it](#6-running-it)
7. [Using the dashboard](#7-using-the-dashboard)
8. [Number plates](#8-number-plates)
9. [Configuration](#9-configuration)
10. [Database](#10-database)
11. [API](#11-api)
12. [Project structure](#12-project-structure)
13. [Phone camera, ngrok and hosting](#13-phone-camera-ngrok-and-hosting)
14. [Troubleshooting](#14-troubleshooting)
15. [Limitations (please read)](#15-limitations-please-read)
16. [Roadmap](#16-roadmap)

---

## 1. What it does

| Feature | Details |
|---|---|
| Helmet detection | Custom YOLOv8 model detects heads as *With Helmet* / *Without Helmet* |
| Rider vs passenger | Only the **rider** is checked. Passengers are drawn grey and never flagged |
| No duplicates | Each motorcycle is tracked with an ID and saved **once** |
| Verification | Live camera needs 5 detections before saving, which removes one-frame false alarms |
| Plate picture | A clear, enlarged picture of the number plate is saved for every violation |
| Plate text (OCR) | Optional. Reads Indian plates, validates the format, votes across frames |
| Inputs | Webcam, IP/phone camera (HTTP/RTSP), uploaded video (MP4, AVI, MOV, MKV) |
| Storage | MySQL, PostgreSQL (Supabase) or SQLite, chosen automatically |
| Dashboard | Dark web UI: live view, violation log, detail panel, status, delete, CSV export |

---

## 2. How detection works

Each processed frame goes through these steps (`utils/frame_processor.py`):

1. **Heads.** The helmet model (`models/helmet_yolov8n.pt`) finds heads and labels them With / Without Helmet.
2. **Motorcycles.** The standard COCO model (`yolov8n.pt`) finds motorcycles. (The helmet model only knows heads.)
3. **Match.** Each head is matched to a motorcycle using a search zone around the bike: 2x the bike's height
   above it, 50% wider on each side, 30% below. This handles riders sitting above the bike and sidecar bikes. A head is assigned to only **one** bike (the one it sits on), so overlapping bike boxes can never report the same rider twice.
4. **Rider.** Among the heads on one bike, the rider is the **lowest** head (score = 80% vertical + 20% horizontal).
   The others are passengers.
5. **Violation.** If the rider is *Without Helmet*, it is a violation. Heads that are not on any motorcycle are ignored.
6. **Plate.** The number plate is located and a clear picture is saved. If OCR is enabled, the text is read as well.

**Saving (`core/detector.py`)**

| Mode | Rule |
|---|---|
| Live camera | Same zone detected **5 times within 60 frames**, then saved. 30 s cooldown per zone |
| Video file | One frame every 0.5 s is checked. Each bike gets an ID (IoU match, or centre within 220 px; if the bike box jumps, the rider's **head** is followed instead). Saved after **2 hits** and **never saved twice** |

---

## 3. Requirements

* Windows 10/11 (also works on Linux/macOS), **Python 3.11+** (3.13 confirmed)
* 8 GB RAM recommended
* No GPU needed. It runs on CPU (about 5 FPS effective). A GPU is only used if PyTorch has CUDA (NVIDIA)
* Internet on first run (downloads `yolov8n.pt` and the OCR/plate models)

---

## 4. Installation (Windows + Git Bash)

```bash
cd /d/violawatch
python -m venv venv
source venv/Scripts/activate

pip install -r requirements.txt
pip install mysql-connector-python        # only if you use local MySQL
pip install "fast-alpr[onnx]"             # RECOMMENDED: fast plate detector + plate OCR
pip install easyocr                       # OPTIONAL: slower fallback OCR (needs PyTorch)
```

`requirements.txt` holds: ultralytics, opencv-python-headless, numpy, Pillow, flask, flask-cors, gunicorn,
Werkzeug, requests, python-dotenv, psycopg2-binary.

> **Git Bash and paths:** use forward slashes and ordinary quotes, e.g. `"D:/videotest/IMG_0377.MOV"`.
> Backslashes inside double quotes get eaten (`D:\videotest` turns into `D:videotest`).

---

## 5. Models

Put the trained helmet model here: `models/helmet_yolov8n.pt` (classes: `0 = With Helmet`, `1 = Without Helmet`).
`yolov8n.pt` (COCO, for motorcycles) downloads automatically.

**Training your own** (the dataset comes from Roboflow):

```bash
pip install roboflow
python -c "from roboflow import Roboflow; rf=Roboflow(api_key='YOUR_ROBOFLOW_API_KEY'); rf.workspace('bike-helmets').project('bike-helmet-detection-2vdjo').version(2).download('yolov8', location='Bike-Helmet-Detection-2')"
python train.py
```

`train.py` trains and copies the best weights to `models/helmet_yolov8n.pt`. On CPU, 50 epochs takes hours.
Current model: YOLOv8n, mAP50 about 0.72, trained on roughly 500 images, mostly Thai/Southeast-Asian footage.

> Keep your Roboflow API key private. If it has been pasted anywhere public, regenerate it in your Roboflow account.

---

## 6. Running it

```bash
source venv/Scripts/activate
python main.py --web            # web dashboard at http://localhost:5000
```

(`python main.py` without `--web` starts the desktop Tkinter GUI.)

Start-up messages to look for:

```
[Processor] Class map: {'With Helmet': 'yes', 'Without Helmet': 'no'}
[DB] SQLite active: ...            (or MySQL connected / PostgreSQL connected)
[PlateReader] fast-alpr ready      (if installed)
```

---

## 7. Using the dashboard

Open `http://localhost:5000`.

* **Video Upload:** drop a video. Watch progress under *Recent Jobs*. Violations appear in the log as bikes pass.
* **Live Monitor:** enter a camera source (`0` = webcam, or a URL) and press Start.
  Yellow **VERIFYING x%** boxes show detections collecting hits before saving.
* **Violations log:** click a row to see its snapshot, plate, time, confidence and status in the **Detail** panel.
* **Status:** Pending / Reviewed / Actioned / Dismissed, then *Save Status*. *Delete* removes a false positive.
* **CSV:** exports the log. **Clear All** wipes all records.
* Box colours: red = NO HELMET, green = HELMET OK, grey = PASSENGER, orange = vehicle.

Saving is automatic. The buttons are only for reviewing records afterwards.

---

## 8. Number plates

### What you get

For **every** violation the app saves, next to the rider snapshot:

```
web/static/snapshots/no_helmet_<plate>_<time>.jpg          rider snapshot
web/static/snapshots/no_helmet_<plate>_<time>_plate.jpg    clear, enlarged number-plate picture
```

* If the plate is **located** by the plate detector, the picture is a tight, zoomed, contrast-enhanced crop of it.
* If it is **not located**, the picture is the zoomed bike area, labelled *"plate not auto-located"*.
* The picture is **refined**: a video violation is saved after 2 hits (often while the bike is far), and the plate
  picture is replaced by a clearer one if a much sharper/closer frame appears later.

### Seeing it on the website

1. **Gallery page (works out of the box):** copy `plates.html` to `web/static/`, then open
   `http://localhost:5000/static/plates.html`. It shows each plate picture large (click for full size).
2. **Inside the Detail panel, under the PLATE box:** copy `plate_in_detail.js` to `web/static/` and add ONE line
   before `</body>` in `web/index.html`:

   ```html
   <script src="/static/plate_in_detail.js"></script>
   ```

   It reads the snapshot the Detail panel already shows, derives the matching `_plate.jpg`, and places it under the
   PLATE box. When the picture is showing, the **"Undetected"** text is hidden (it comes back for old records that have no picture, and a plate that was read as text is never hidden). It was tested against several layouts but not against your exact `index.html`. If it lands in the
   wrong spot, the dashboard needs a direct edit instead.

Only violations recorded **after** installing these files have a plate picture. Older records show
"No plate picture for this record".

### Reading the plate text (OCR)

Two engines, tried in this order:

| Engine | Speed | Notes |
|---|---|---|
| **fast-alpr** (plate detector + plate OCR, ONNX) | about 0.06 s/frame on CPU | Recommended. `pip install "fast-alpr[onnx]"` |
| **EasyOCR** | seconds per read on CPU | Fallback. Slow, so it is limited to a few reads per bike |

Every reading is forced into the Indian plate format (state code + RTO + series + number) and checked against the real
state codes. Common confusions are fixed (O/0, I/1, Z/2, S/5, B/8). Anything that does not fit becomes **UNKNOWN**,
so a wrong plate is never invented.

Rules that make it reliable:

* **Full length only.** A plate must be exactly **10 characters**. Reads with 8 or 9 characters are treated as partial and rejected.
* **Frames must agree.** A plate is reported only after **2 frames** read the same plate (character-by-character voting).
* **Only this rider's plate.** The plate search is limited to the rider's own column, and a plate is accepted only if it is in line with the rider's head and below it. The plate of a truck or another vehicle in view is ignored.
* **Time budget.** At most 8 s of OCR per bike, so a slow engine can never freeze detection.
* **Plate trouble never costs a detection.** Any plate error is caught and ignored; the helmet detection still saves.

### Plate settings

`config.ini`, section `[detection]`:

| Key | Default | Meaning |
|---|---|---|
| `read_plates` | `auto` | `auto` = read plate **text** only if fast-alpr is installed. `true` = always. `false` = helmet detection only, no OCR |
| `plate_min_agree` | `2` | Frames that must agree before a plate is reported. `1` = accept a single read (more wrong plates) |
| `require_plate` | `false` | `true` = record a violation **only** when a full plate number was read |

Environment variables (optional):

| Variable | Default | Meaning |
|---|---|---|
| `PLATE_ENGINE` | `auto` | `auto`, `fastalpr` or `easyocr` |
| `PLATE_LEN` | `10` | Accepted plate length. `9,10` for older plates, `any` to disable |
| `READ_PLATES`, `PLATE_MIN_AGREE` | | Same as the config keys |

### Test plate reading on a video

```bash
python test_plate.py "D:/videotest/IMG_0377.MOV" --debug
python test_plate.py "D:/videotest/IMG_0377.MOV" 20 --debug     # start at 20 seconds
```

It prints which engine read each plate and (with `--debug`) every raw text box the OCR saw. Only bikes at least
150 px wide are tested (narrower plates are only a few pixels wide and cannot be read by anything).

### Measured accuracy (synthetic benchmark, not your footage)

Random valid Indian plates, blurred, tilted and JPEG-compressed, 40 per size, 5 frames each:

| Plate width | Old reader (correct / **wrong** / unknown) | Current (correct / **wrong** / unknown) |
|---|---|---|
| 150 px | 21 / **16** / 3 | 18 / **0** / 22 |
| 170 px | 30 / **10** / 0 | 28 / **3** / 9 |
| 200 px | 36 / **4** / 0 | 39 / **0** / 1 |

The gain is fewer **wrong** plates, at the cost of more UNKNOWNs on poor footage. Real footage will differ.
The number that matters most is **plate size in pixels**. Footage that is too small or too blurry cannot be read by any model.

---

## 9. Configuration

`config/config.ini`:

```ini
[database]
host = localhost
port = 3306
user = root
password = your_password
database = violawatch

[detection]
confidence_threshold = 0.45
frame_skip = 2              ; live camera: process every Nth frame
save_snapshots = true
snapshot_dir = web/static/snapshots
cooldown_seconds = 10       ; the code enforces at least 30
read_plates = auto
plate_min_agree = 2
require_plate = false

[camera]
default_source = 0
location = Camera 1

[server]
host = 0.0.0.0
port = 5000
upload_folder = web/static/uploads
max_upload_mb = 500

[models]
helmet_model =              ; blank = auto-detect models/helmet_yolov8n.pt
```

**Environment variables override `config.ini`:** `DATABASE_URL`, `DB_HOST`, `DB_PORT`, `DB_USER`, `DB_PASSWORD`, `DB_NAME`, `PORT`.

> A password containing `#` or `%` breaks `config.ini` (`#` starts a comment, `%` is special).
> Set it as an environment variable instead: `setx DB_PASSWORD "#your#password#"`, then reopen the terminal.

---

## 10. Database

Chosen automatically, in this order:

1. **PostgreSQL**, if `DATABASE_URL` is set (e.g. Supabase)
2. **MySQL**, if host and user are configured
3. **SQLite**, always works (`violawatch.db` in the project folder)

Tables:

* `violations`: `id, timestamp, violation_type, plate_number, confidence, snapshot_path, location, source_type, status, notes, created_at`
* `video_jobs`: `id, filename, status, total_frames, processed, violations_found, created_at, completed_at, error_msg`

`snapshot_path` stores the **file name only**. Images are served from `/api/images/<filename>`.
Images are files on disk (`web/static/snapshots/`), not stored inside the database.

---

## 11. API

| Method | Endpoint | Purpose |
|---|---|---|
| GET | `/api/stats` | Totals, today, 7-day trend, live FPS |
| GET | `/api/violations` | Paginated list (filters: type, plate, source) |
| GET | `/api/violations/<id>` | One violation |
| PATCH | `/api/violations/<id>/status` | Update status / notes |
| DELETE | `/api/violations/<id>` | Delete one |
| GET | `/api/violations/export` | CSV |
| POST | `/api/camera/start` / `stop` | Start/stop live detection |
| GET | `/api/camera/frame` | Current frame (base64 JPEG) |
| POST | `/api/upload` | Upload a video for processing |
| GET | `/api/jobs` | Video jobs and progress |
| GET | `/api/images/<filename>` | Snapshot or plate picture |
| GET | `/health` | Health check |

---

## 12. Project structure

```
violawatch/
├── main.py                       entry point (--web for the dashboard)
├── server.py                     Flask API + serves the dashboard
├── train.py                      trains the helmet model
├── test_plate.py                 test plate reading on a video
├── requirements.txt
├── config/        config.ini, __init__.py
├── core/          detector.py            live loop, video loop, tracking, saving
├── utils/         frame_processor.py     YOLO inference, matching, rider logic
│                  plate_reader.py        plate OCR, plate picture, Indian-plate validation
├── database/      db_manager.py          MySQL / PostgreSQL / SQLite
├── web/           index.html             dashboard
│   └── static/    plates.html            gallery of plate pictures
│                  plate_in_detail.js     puts the plate picture in the Detail panel
│                  snapshots/             rider snapshots + *_plate.jpg
│                  uploads/               uploaded videos
├── models/        helmet_yolov8n.pt
├── yolov8n.pt                    COCO model (auto-downloaded)
└── Procfile, railway.toml, render.yaml, Dockerfile     hosting
```

---

## 13. Phone camera, ngrok and hosting

**Phone as a camera (Android):** install *IP Webcam*, press *Start server*, and keep phone and laptop on the **same Wi-Fi**.
Use `http://<phone-ip>:8080/video` (or `rtsp://<phone-ip>:8080/h264_ulaw.sdp`) as the camera source on the Live tab.

**View from your phone anywhere (ngrok):**

```bash
python main.py --web                  # terminal 1
./ngrok.exe http 5000                 # terminal 2 -> open the https:// URL it prints
```

Start ViolaWatch **before** ngrok (otherwise: `ERR_NGROK_3200 endpoint is offline`).
The free URL changes on every restart. Processing happens on your PC, so the live camera works.

**Cloud hosting (Railway / Render):** upload and violation history work. The **live camera does not**, because a server
has no camera. Use a persistent database (e.g. Supabase via `DATABASE_URL`), because free-tier disks are wiped on restart.
The Docker image installs CPU-only PyTorch to stay under size limits; `easyocr` is left out of `requirements.txt` for the same reason
(`fast-alpr` is light and works there).

---

## 14. Troubleshooting

| Problem | Cause and fix |
|---|---|
| **Nothing is stored** | Check `require_plate` is `false` (or absent). With `true`, violations without a readable plate are skipped, and the terminal prints `skipped: no full plate number read` |
| **Helmet not detected** | Check the terminal for `[Processor] Detection error`. Confirm `models/helmet_yolov8n.pt` exists. Set `read_plates = false` to rule out plate code |
| **Plate says "Undetected"** | Normal when OCR can't read it. Use the plate **picture**. For text, install `fast-alpr[onnx]` and use sharper footage |
| **No plate picture** | Only records made after installing the new files have one. Check `web/static/snapshots/` for `*_plate.jpg` |
| **`/static/plates.html` gives 404** | Copy `plates.html` into `web/static/`. If it still fails, the Flask static folder is set differently |
| **Plate picture under the wrong box** | `plate_in_detail.js` couldn't find the PLATE box in your layout; it falls back to under the snapshot. The dashboard needs a direct edit |
| **`Could not open video`** | Wrong path (see Git Bash note) or an unsupported codec (iPhone `.MOV` is often HEVC). Convert to H.264 MP4 |
| **MySQL access denied** | Wrong password, or `#`/`%` in it. Use the `DB_PASSWORD` environment variable |
| **`ERR_NGROK_3200`** | ViolaWatch isn't running. Start it first, then ngrok |
| **Live camera: cannot open source** | Webcam busy or wrong index. Try 1 or 2, close other apps |
| **Slow processing** | CPU only. Raise `frame_skip`, set `read_plates = false`, or use a GPU machine |
| **`gpu=False` in the log** | Your PyTorch is the CPU build, or the GPU isn't NVIDIA. AMD/integrated graphics can't run CUDA |
| **Same rider saved twice** | Make sure you have the latest `frame_processor.py` and `detector.py` (one bike per head, head-based tracking, duplicate guard) |
| **Plate picture shows another vehicle's plate** | Fixed in the latest `plate_reader.py` / `detector.py` (plate must be in line with the rider). Records saved earlier keep their old picture; delete them and re-upload the video |

---

## 15. Limitations (please read)

* **Plate reading depends on pixels.** If the plate is only about 12 px tall, blurred, tilted, or heavily compressed
  (for example a video sent through WhatsApp), no open model reads it reliably. Plate **pictures** still help a person read it.
  Use original, uncompressed footage and a camera placed closer, lower and facing the traffic.
* **Helmet accuracy is moderate.** YOLOv8n trained on about 500 images, mostly non-Indian. More Indian road data and a larger model will help.
* **CPU only** at about 5 FPS effective; one camera at a time.
* Seatbelt detection was removed (too many false positives without a trained model).
* Live camera is not available on cloud hosting.
* Passenger vs rider on unusual vehicles (sidecars, three-seat loads) can still be wrong occasionally.

---

## 16. Roadmap

* More Indian training data and a larger model (YOLOv8s/x) once a GPU is available
* One combined model: helmet + motorcycle + licence plate
* Multi-camera support
* Plate picture built directly into the dashboard Detail panel
* Speed estimation, phone-use detection, repeat-offender matching