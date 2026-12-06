"""Apply the existing tray fitter to a matching frame and object masks."""

from copy import deepcopy
from time import perf_counter

import cv2
import numpy as np

from components.homography.geometry import transform_points
from components.replay_frames import replay_frame_score
from ..geometry import rectangle_corners
from .detector import TrayConfig, fit_tray
from .temporal import TrayStability, describe_mask


MIN_QUARTER_TURN_IOU_GAIN = 0.10


def _prefers_perpendicular(mask, centroid, previous_corners, size, mapping, config, previous_iou):
    points = np.vstack((centroid, previous_corners[:2]))
    if mapping is not None:
        try:
            points = transform_points(points, mapping)
            inverse = np.linalg.inv(mapping)
        except (ValueError, np.linalg.LinAlgError):
            return False
    axis = points[2] - points[1]
    angle = np.arctan2(axis[1], axis[0])
    boxes = np.vstack((rectangle_corners(points[0], angle, size),
                       rectangle_corners(points[0], angle + np.pi / 2, size)))
    if mapping is not None:
        divisors = boxes @ inverse[2, :2] + inverse[2, 2]
        if not ((divisors > 0).all() or (divisors < 0).all()):
            return False
        try:
            boxes = transform_points(boxes, inverse)
        except ValueError:
            return False
    # Compare equal visible areas. Near the image boundary, keep the existing search.
    if (boxes < 0).any() or (boxes > np.asarray(mask.shape[::-1]) - 1).any():
        return False
    parallel_iou, _ = replay_frame_score(mask, boxes[:4], mask.shape) or (0.0, 0.0)
    perpendicular_iou, fill = replay_frame_score(mask, boxes[4:], mask.shape) or (0.0, 0.0)
    return (fill > config.min_mask_fill and perpendicular_iou >= config.min_mask_iou
            and perpendicular_iou >= max(parallel_iou, previous_iou) + MIN_QUARTER_TURN_IOU_GAIN)


def fit_registered_trays(frame, prediction, context, *, previous=None, reuse_stable=False,
                         stability=None, source_frame=None, source_time=None, attempts=None, cancelled=None,
                         full_search_distance=0.50):
    """Return observed proposals keyed by SAM object ID, plus per-unit errors.

    context has image_to_plane and sizes (object_id -> width/depth in mm).
    Missing dimensions and empty masks produce no tray; no boxes are invented.
    In adaptive mode full_search_distance is measured in tray short sides.
    Set it to None to always try a compatible previous pose before full search.
    source_time is the observation's video time in seconds for failed-fit retries.
    """
    trays, errors = {}, {}
    stability = stability or TrayStability()
    config = TrayConfig()
    mapping = context["image_to_plane"]
    mapping_key = None if mapping is None else tuple(float(value) for value in np.asarray(mapping).ravel())
    for object_id, mask in zip(prediction["object_ids"], prediction["masks"]):
        if cancelled is not None and cancelled.is_set():
            break
        started = perf_counter()
        size = context["sizes"].get(object_id)
        if size is None or not mask.any():
            continue
        sample = None
        try:
            if frame.dtype != np.uint8 or frame.ndim != 3 or frame.shape[2] != 3 or mask.shape != frame.shape[:2]:
                raise ValueError("Tray masks must match the current uint8 BGR frame")
            cache_context = (mapping_key, tuple(float(value) for value in size), tuple(mask.shape))
            prior = (previous or {}).get(object_id)
            if prior is not None and (prior.get("cache_context") != cache_context or
                    source_frame is not None and prior.get("observation_frame_index") is not None and
                    prior["observation_frame_index"] > source_frame):
                prior = None
            if reuse_stable:
                sample = dict(describe_mask(mask), frame_index=source_frame, timestamp_seconds=source_time)
            initial = prior.get("corners_image") if prior is not None else None
            check = None
            reuse, prior_iou = False, 0.0
            if reuse_stable and prior is not None and prior.get("fit_sample") is not None:
                short_side = (np.linalg.norm(np.roll(initial, -1, axis=0) - initial, axis=1).min()
                              if initial is not None else min(prior["fit_sample"]["bbox"][2:]))
                stable, check = stability.compare(prior["fit_sample"], sample, short_side)
                failed_at = prior["fit_sample"].get("timestamp_seconds")
                retry_due = (initial is None and source_time is not None and failed_at is not None
                             and source_time >= failed_at + stability.failed_retry_seconds)
                if initial is None:
                    check["failure_retry_due"] = retry_due
                reuse = stable and not retry_due
                if reuse and initial is not None:
                    prior_iou, fill = replay_frame_score(mask, initial, mask.shape) or (0.0, 0.0)
                    check.update(tray_mask_iou=prior_iou, tray_mask_fill=fill)
                    reuse = prior_iou >= config.min_mask_iou and fill > config.min_mask_fill
            if (initial is not None and size[0] != size[1] and prior_iou <= 1 - MIN_QUARTER_TURN_IOU_GAIN
                    and _prefers_perpendicular(mask, (sample or describe_mask(mask))["centroid"],
                                               initial, size, mapping, config, prior_iou)):
                initial, reuse = None, False
                if check is not None:
                    check.update(direct_full=True, quarter_turn_refit=True)
            if reuse:
                prior = {key: value for key, value in prior.items() if key != "area_prune_reason"}
                if initial is not None:
                    tray = deepcopy(prior)
                    tray.update(method="stable_reuse", fit_method=prior.get("fit_method", prior["method"]),
                                observation_frame_index=source_frame, reuse_check=check)
                    trays[object_id] = tray
                else:
                    errors[object_id] = "Tray fit waits for mask change or retry time after failure"
                if attempts is not None:
                    attempts[object_id] = dict(prior, observation_frame_index=source_frame, reuse_check=check,
                                               attempted=False, seconds=perf_counter() - started)
                continue
            if initial is not None and check is not None and full_search_distance is not None:
                centers = np.asarray([prior["fit_sample"]["centroid"], sample["centroid"]])
                if mapping is not None:
                    centers = transform_points(centers, mapping)
                displacement = float(np.linalg.norm(centers[1] - centers[0]) / min(size))
                direct_full = displacement > full_search_distance
                check.update(refit_displacement_short_sides=displacement, direct_full=direct_full)
                if direct_full:
                    initial = None
            result = fit_tray(frame, mask, size, image_to_plane=mapping, config=config, initial_corners=initial)
            if result["success"]:
                tray = result["best"]
                tray.update(cache_context=cache_context, observation_frame_index=source_frame)
                if sample is not None:
                    tray["fit_sample"] = sample
                if check is not None:
                    tray["reuse_check"] = check
                trays[object_id] = tray
            else:
                errors[object_id] = "Tray fit needs review"
            if attempts is not None:
                attempts[object_id] = dict(trays.get(object_id, {}), cache_context=cache_context,
                    fit_sample=sample,
                    observation_frame_index=source_frame, reuse_check=check, attempted=True,
                    seconds=perf_counter() - started, error=errors.get(object_id))
                if "area_prune_reason" in result:
                    attempts[object_id]["area_prune_reason"] = result["area_prune_reason"]
        except (ValueError, cv2.error) as error:
            errors[object_id] = str(error)
            if attempts is not None and sample is not None:
                attempts[object_id] = dict(cache_context=cache_context, fit_sample=sample,
                    observation_frame_index=source_frame, attempted=True, seconds=perf_counter() - started,
                    reuse_check=check, error=str(error))
    return trays, errors
