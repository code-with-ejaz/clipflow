"""
ClipFlow - Facecam detection for picture-in-picture clips.

Samples frames across a clip range file, runs OpenCV Haar face detection,
and returns the box of a face that persists in the same corner region in
at least 60% of the sampled frames. A facecam is a small face that stays
in (nearly) the same screen position frame after frame, while faces inside
the game/content move around - so detections are clustered by position
across frames and the most persistent cluster wins. Never crashes on
no-face: returns None.
"""

import subprocess
from pathlib import Path
from typing import Dict, Any, Optional

import cv2
import numpy as np

from backend.config import settings

SAMPLE_FRAMES = 8
MIN_PERSISTENCE = 0.60
# Two detections belong to the same on-screen face if their centres are
# this close (pixels, in source resolution).
CLUSTER_RADIUS_PX = 120.0


def _corner_of(cx: float, cy: float, width: int, height: int) -> str:
    """Which corner quadrant a point (in pixels) falls in."""
    side = "left" if cx < width / 2.0 else "right"
    vert = "top" if cy < height / 2.0 else "bottom"
    return f"{vert}_{side}"


def detect_facecam(range_file: Path, start_time: float, end_time: float) -> Optional[Dict[str, Any]]:
    """Detect a persistent corner facecam in the clip range.

    range_file is the already-fetched range file (includes a 2s pad before
    start_time); start/end are the true clip times in source-video seconds.
    Returns {"x", "y", "w", "h", "corner", "persistence"} in source pixels
    of the range file, or None when no face persists in one corner.
    """
    try:
        # Cascade shipped with opencv-python-headless 5.x no longer bundles
        # the XML files, so fall back to the copy bundled with this module.
        cascade_path = cv2.data.haarcascades + "haarcascade_frontalface_default.xml"
        if not Path(cascade_path).exists():
            cascade_path = str(Path(__file__).resolve().parent / "haarcascade_frontalface_default.xml")
        detector = cv2.CascadeClassifier(cascade_path)
        if detector.empty():
            return None
        cap = cv2.VideoCapture(str(range_file))
        if not cap.isOpened():
            return None
        try:
            fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
            total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
            width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
            height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
            if total_frames <= 0 or width <= 0 or height <= 0:
                return None
            # Sample ~8 frames evenly across the true clip span inside the
            # range file (range file starts ~2s before start_time).
            pad = 2.0
            clip_dur = max(end_time - start_time, 0.1)
            clusters: list = []  # each: {"cx", "cy", "boxes": [...], "frames": set}
            sampled = 0
            for i in range(SAMPLE_FRAMES):
                frac = (i + 0.5) / SAMPLE_FRAMES
                t_in_range = pad + frac * clip_dur
                frame_no = min(int(t_in_range * fps), total_frames - 1)
                cap.set(cv2.CAP_PROP_POS_FRAMES, frame_no)
                ok, frame = cap.read()
                if not ok or frame is None:
                    continue
                sampled += 1
                gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
                faces = detector.detectMultiScale(
                    gray, scaleFactor=1.1, minNeighbors=5, minSize=(60, 60)
                )
                for (x, y, w, h) in faces:
                    cx, cy = float(x) + w / 2.0, float(y) + h / 2.0
                    best = None
                    for cl in clusters:
                        dx, dy = cx - cl["cx"], cy - cl["cy"]
                        if dx * dx + dy * dy <= CLUSTER_RADIUS_PX ** 2:
                            best = cl
                            break
                    if best is None:
                        clusters.append({
                            "cx": cx, "cy": cy,
                            "boxes": [(int(x), int(y), int(w), int(h))],
                            "frames": {i},
                        })
                    else:
                        best["boxes"].append((int(x), int(y), int(w), int(h)))
                        best["frames"].add(i)
                        n = len(best["boxes"])
                        best["cx"] = sum(b[0] + b[2] / 2.0 for b in best["boxes"]) / n
                        best["cy"] = sum(b[1] + b[3] / 2.0 for b in best["boxes"]) / n
            if sampled == 0 or not clusters:
                return None
            # Most persistent cluster wins; break ties by smaller box
            # (a facecam is small next to the game/content faces).
            clusters.sort(key=lambda c: (-len(c["frames"]), np.median([b[2] * b[3] for b in c["boxes"]])))
            best = clusters[0]
            persistence = len(best["frames"]) / sampled
            if persistence < MIN_PERSISTENCE:
                return None
            arr = np.median(np.array(best["boxes"], dtype=float), axis=0)
            x, y, w, h = (int(round(v)) for v in arr)
            # Widen the tight face box ~3x so the PiP shows head/shoulders
            # instead of a blurry 70px face blown up to 340px wide.
            cx, cy = x + w / 2.0, y + h / 2.0
            w2, h2 = int(w * 3), int(h * 3)
            x2 = int(max(0, min(cx - w2 / 2.0, width - w2)))
            y2 = int(max(0, min(cy - h2 / 2.0, height - h2)))
            x, y, w, h = x2, y2, w2, h2
            return {
                "x": max(x, 0),
                "y": max(y, 0),
                "w": max(w, 1),
                "h": max(h, 1),
                "corner": _corner_of(cx, cy, width, height),
                "persistence": round(persistence, 2),
                "source_width": width,
                "source_height": height,
            }
        finally:
            cap.release()
    except Exception:
        # Facecam detection must never break a clip render.
        return None
