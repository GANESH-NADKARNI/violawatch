"""
ViolaWatch — Helmet Model Training Script
Usage: python train.py
"""
from ultralytics import YOLO
import shutil, glob, os
from pathlib import Path

# ── Config ────────────────────────────────────────────────────────────────────
DATASET  = "Bike-Helmet-Detection-2/data.yaml"  # path to dataset
EPOCHS   = 50       # more = better accuracy (50 recommended, 20 for quick test)
IMGSZ    = 640      # image size (640 recommended)
BATCH    = 8        # reduce to 4 if running out of memory
PATIENCE = 10       # early stop if no improvement for N epochs
NAME     = "helmet_v3"
# ─────────────────────────────────────────────────────────────────────────────

def train():
    if not Path(DATASET).exists():
        print(f"ERROR: Dataset not found at {DATASET}")
        print("Run this first to download:")
        print('  python -c "from roboflow import Roboflow; rf=Roboflow(api_key=\'XKVxCvT4Z4q6ROeORD7i\'); rf.workspace(\'bike-helmets\').project(\'bike-helmet-detection-2vdjo\').version(2).download(\'yolov8\', location=\'Bike-Helmet-Detection-2\')"')
        return

    print(f"Training for {EPOCHS} epochs...")
    model = YOLO("yolov8n.pt")
    results = model.train(
        data=DATASET,
        epochs=EPOCHS,
        imgsz=IMGSZ,
        batch=BATCH,
        patience=PATIENCE,
        name=NAME,
        device="cpu",
        workers=2,
        cache=False,
    )

    # Save best model
    os.makedirs("models", exist_ok=True)
    pts = glob.glob("runs/**/best.pt", recursive=True)
    if pts:
        best = max(pts, key=os.path.getmtime)
        dest = "models/helmet_yolov8n.pt"
        shutil.copy(best, dest)
        print(f"\n✅ Model saved to {dest}")
        m = YOLO(dest)
        print(f"Classes: {m.names}")
        metrics = results.results_dict
        print(f"mAP50: {metrics.get('metrics/mAP50(B)', 0):.3f}")
        print(f"mAP50-95: {metrics.get('metrics/mAP50-95(B)', 0):.3f}")
    else:
        print("ERROR: No best.pt found in runs/")

if __name__ == "__main__":
    train()