"""Rectified source-frame files shared by history recording and replay."""
from pathlib import Path
from uuid import uuid4

import cv2
import numpy as np

from components.image_io import save_image


def replay_frame_path(history_path, key):
    version, sequence = key
    return Path(history_path).parent / "replay_frames" / f"v{version}_s{sequence}.jpg"


def save_replay_frame(history_path, key, frame):
    path = replay_frame_path(history_path, key)
    temporary = path.with_name(f".{path.stem}_{uuid4().hex}.jpg")
    try:
        save_image(temporary, frame)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def replay_frame_score(mask, corners, image_shape):
    """Prefer visible tray coverage while penalizing mask outside the tray."""
    try:
        corners = np.asarray(corners, dtype=float)
    except (TypeError, ValueError):
        return None
    if getattr(mask, "shape", None) != image_shape or corners.shape != (4, 2) or not np.isfinite(corners).all():
        return None
    size = np.asarray(mask.shape[::-1])
    x0, y0 = np.clip(np.floor(corners.min(axis=0)), 0, size).astype(int)
    x1, y1 = np.clip(np.ceil(corners.max(axis=0)) + 1, 0, size).astype(int)
    if x0 >= x1 or y0 >= y1:
        return None
    region = np.zeros((y1 - y0, x1 - x0), dtype=np.uint8)
    points = np.rint((corners - (x0, y0)) * 16).astype(np.int32)
    try:
        cv2.fillConvexPoly(region, points, 1, shift=4)
    except cv2.error:
        return None
    inside = int(np.count_nonzero(region & (mask[y0:y1, x0:x1] != 0)))
    if not inside:
        return None
    tray_area = int(cv2.countNonZero(region))
    outside = int(np.count_nonzero(mask)) - inside
    return inside / (tray_area + outside), inside / tray_area


def event_frame_key(event):
    if "replay_frame" not in event:
        return event["calibration_version"], event["end"]["sequence"]
    frame = event["replay_frame"]
    if isinstance(frame, dict):
        version, sequence = frame.get("calibration_version"), frame.get("sequence")
        if type(version) is int and type(sequence) is int and version >= 0 and sequence > 0:
            return version, sequence
    return None
