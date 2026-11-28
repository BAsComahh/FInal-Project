"""Display values for already accepted terrain and its Qt card."""
import numpy as np

from components.homography import transform_points
from components.homography.geometry import polygon_area
from .board import TERRAIN_KIND_BGR, bgr_hex


def terrain_row(state, item):
    tid = str(item.get("terrain_id") or "")
    kind = str(item.get("kind") or "blocking")
    label = str(item.get("label") or tid or "Terrain")
    height = item.get("height")
    is_obstacle = kind == "obstacle"
    height_text = "1 (fixed)" if is_obstacle else (f"{height:g}" if isinstance(height, (int, float)) else "—")
    height_raw = "1" if is_obstacle else ("" if height is None else f"{height:g}")
    bgr = TERRAIN_KIND_BGR.get(kind, (162, 174, 184))

    frame_h, frame_w = state.current.frame.shape[:2]
    matrix = state.board.homography["matrix"] if state.board.homography is not None else None
    if item.get("polygon_source") is not None and matrix is not None:
        poly_img = transform_points(item["polygon_source"], matrix)
    elif item.get("polygon_image") is not None:
        poly_img = np.asarray(item["polygon_image"], dtype=float)
    else:
        poly_img = np.empty((0, 2), dtype=float)
    vertices = int(len(poly_img))
    if vertices >= 3 and np.isfinite(poly_img).all():
        center = poly_img.mean(axis=0)
        cx = float(np.clip(center[0] / max(1, frame_w), 0.02, 0.98))
        cy = float(np.clip(center[1] / max(1, frame_h), 0.02, 0.98))
    else:
        cx, cy = 0.5, 0.5

    area_text = f"{vertices} vertices"
    try:
        if item.get("polygon_source") is not None and state.board.source_to_plane is not None:
            pts_mm = transform_points(item["polygon_source"], state.board.source_to_plane)
        elif item.get("polygon_image") is not None and state.board.image_to_plane is not None:
            pts_mm = transform_points(item["polygon_image"], state.board.image_to_plane)
        else:
            pts_mm = None
        if pts_mm is not None and len(pts_mm) >= 3 and np.isfinite(pts_mm).all():
            area_mm2 = polygon_area(pts_mm)
            if area_mm2 > 0:
                area_in2 = area_mm2 / (25.4 * 25.4)
                area_text = f"{vertices} pts · {area_in2:.1f} sq in"
    except (TypeError, ValueError):
        pass

    return dict(
        id=tid,
        label=label,
        kind=kind,
        kindLabel=kind.title(),
        heightText=height_text,
        heightRaw=height_raw,
        color=bgr_hex(bgr),
        vertices=vertices,
        areaText=area_text,
        centerX=cx,
        centerY=cy,
    )
