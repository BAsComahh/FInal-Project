"""Application-level tracking validity, independent of model session memory."""

from copy import deepcopy
from dataclasses import dataclass
from math import isfinite, ulp

import numpy as np

from application import config


@dataclass
class UnitTracking:
    status: str = "tracking"
    visibility: bool | None = None
    disappeared_time: float | None = None
    frame_index: int = -1
    timestamp_seconds: float | None = None
    calibration_version: int = -1
    active: bool = True
    last_accepted_position: dict | None = None
    recovery_phase: str | None = None
    recovery_note: str | None = None
    recovery_update_error: str | None = None
    usable_streak: int = 0
    manual_recovery_required: bool = False


def nominal_pixel_areas(context):
    """Convert bound physical footprints to the current affine rectified grid."""
    if not context:
        return {}
    mapping = np.asarray(context.get("image_to_plane"), dtype=float)
    if mapping.shape != (3, 3) or not np.isfinite(mapping).all() or mapping[2, 2] == 0:
        return {}
    with np.errstate(over="ignore", invalid="ignore"):
        mapping = mapping / mapping[2, 2]
        if not np.isfinite(mapping).all() or not np.allclose(mapping[2, :2], 0, atol=1e-12):
            return {}
        (a, b), (c, d) = mapping[:2, :2]
        scale = abs(float(a * d - b * c))
    if not isfinite(scale) or scale <= 0:
        return {}
    areas = {}
    for obj, (width, depth) in context.get("sizes", {}).items():
        if width is None or depth is None or not (isfinite(width) and isfinite(depth) and width > 0 and depth > 0):
            continue
        area = float(width) * float(depth) / scale
        if isfinite(area) and area > 0:
            areas[obj] = area
    return areas


def within_area_bounds(ratio, low, high):
    """Allow a few double-precision rounding steps at inclusive area thresholds."""
    return low - 4 * ulp(low) <= ratio <= high + 4 * ulp(high)


def usable_propagation(prediction, nominal_areas):
    """Publish owned masks without altering backend results or score order."""
    masks = prediction["masks"].copy()
    for index, obj in enumerate(prediction["object_ids"]):
        if obj in nominal_areas:
            ratio = np.count_nonzero(masks[index]) / nominal_areas[obj]
            if not within_area_bounds(ratio, config.CL06_MIN_AREA_RATIO, config.CL06_MAX_AREA_RATIO):
                masks[index] = False
    return {**prediction, "masks": masks}


def validate_disappearance_seconds(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value) or value <= 0:
        raise ValueError("TRACKING_DISAPPEARANCE_SECONDS must be a positive finite number.")
    return float(value)


def withhold_objects(prediction, inactive, unavailable):
    """Keep published masks and per-object geometry aligned with availability."""
    excluded = set(inactive) | set(unavailable)
    masks = prediction["masks"]
    withheld = [i for i, obj in enumerate(prediction["object_ids"]) if obj in excluded and masks[i].any()]
    if withheld:
        masks = masks.copy()
        masks[withheld] = False
    published = {**prediction, "masks": masks, "inactive_ids": list(inactive), "unavailable_ids": list(unavailable)}
    if excluded:
        for key in ("trays", "facing_results", "tray_errors", "tray_attempts", "static_reuse_trays"):
            if key in published:
                published[key] = {obj: row for obj, row in published[key].items() if obj not in excluded}
        if "reused_object_ids" in published:
            published["reused_object_ids"] = [obj for obj in published["reused_object_ids"] if obj not in excluded]
    return published


def update_tracking(records, roster, prediction, metadata, disappearance_seconds, *, resume_visible_masks=False,
                    dormant_ids=()):
    """Annotate raw results, with same-ID mask return enabled for live propagation."""
    timeout = validate_disappearance_seconds(disappearance_seconds)
    stamp = metadata["timestamp_seconds"]
    if isinstance(stamp, bool) or not isinstance(stamp, (int, float)) or not isfinite(stamp) or stamp < 0:
        raise ValueError("Tracking observations require a non-negative finite source timestamp.")
    frame_index = metadata["frame_index"]
    version = metadata.get("calibration_version", 0)
    visible = {obj for obj, mask in zip(prediction["object_ids"], prediction["masks"], strict=True) if mask.any()}
    reused = set(prediction.get("reused_object_ids", ()))
    unavailable, inactive = [], []
    for object_id, unit_id in roster.bindings.items():
        unit = roster.units[unit_id]
        profile = {**roster.types[unit["type_id"]].get("attributes", {}), **unit["attributes"]}
        record = records.setdefault(unit_id, UnitTracking())
        active = profile.get("routed") is not True and profile.get("removed") is not True
        if not active:
            record.usable_streak = 0
            record.active = False
            record.visibility = False
            inactive.append(object_id)
            continue
        if not record.active and record.status != "failed":
            record.status, record.disappeared_time, record.frame_index = "tracking", None, -1
        record.active = True
        new_frame = frame_index > record.frame_index
        fresh = new_frame and (record.timestamp_seconds is None or stamp > record.timestamp_seconds)
        replacement = version > record.calibration_version
        if replacement:
            record.usable_streak = 0
        if new_frame or (frame_index == record.frame_index and replacement):
            usable = object_id in visible and not record.manual_recovery_required
            record.frame_index = frame_index
            record.timestamp_seconds = max(float(stamp), record.timestamp_seconds or 0.0)
            record.calibration_version = version
            if not usable or unit_id in dormant_ids:
                record.usable_streak = 0
            elif (object_id not in reused and record.status == "failed" and resume_visible_masks
                  and fresh and record.recovery_update_error is None):
                record.usable_streak += 1
            if usable and (record.status != "failed" or record.usable_streak >= config.D05_RECOVERY_CONSECUTIVE_OBSERVATIONS):
                record.status, record.disappeared_time = "tracking", None
                record.usable_streak = 0
                record.recovery_phase = record.recovery_note = None
            elif not usable and record.status != "failed":
                if record.disappeared_time is None:
                    record.disappeared_time = float(stamp)
                record.status = "failed" if stamp - record.disappeared_time >= timeout else "pending"
            record.visibility = usable and record.status == "tracking"
            tray = prediction.get("trays", {}).get(object_id)
            if (object_id not in reused and record.status == "tracking" and record.visibility and tray is not None
                    and tray.get("observation_kind") != "static_reuse"):
                record.last_accepted_position = {
                    "corners_mm": deepcopy(tray["corners_plane"]), "frame_index": frame_index,
                    "corners_source": deepcopy(tray.get("corners_source")),
                    "center_source": deepcopy(tray.get("center_source")),
                    "timestamp_seconds": float(stamp), "calibration_version": version,
                }
        if record.manual_recovery_required:
            record.status, record.visibility, record.usable_streak = "failed", False, 0
        if record.status != "tracking" or object_id not in visible:
            unavailable.append(object_id)
    return withhold_objects(prediction, inactive, unavailable)
