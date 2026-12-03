"""Disposable SAM seed and EdgeTAM candidate; no business IDs or history writes."""
from decimal import Decimal
import math
from numbers import Number
from threading import Event

import cv2
import numpy as np


def masks_overlap(first, second):
    return bool(np.any(first & second))


def clip_recovery_mask(mask, observations, normal_ids, normal_labels, *, overlap_limit):
    """Apply the existing manual confirmation policy against normal observations."""
    cand_area = int(np.count_nonzero(mask))
    occupied = np.zeros(mask.shape, bool)
    conflicts = []
    for obj, other in observations:
        if obj not in normal_ids:
            continue
        occupied |= other
        inter = int(np.count_nonzero(mask & other))
        if inter == 0:
            continue
        other_area = int(np.count_nonzero(other))
        ratio = max(inter / max(1, cand_area), inter / max(1, other_area))
        if ratio >= overlap_limit:
            conflicts.append((normal_labels.get(obj, f"Object {obj}"), ratio))
    if conflicts:
        conflicts.sort(key=lambda item: -item[1])
        summary = ", ".join(f"{uid} ({ratio:.0%})" for uid, ratio in conflicts)
        raise ValueError(
            f"Candidate overlaps normally tracked unit {summary}. Adjust the mask or Correct that unit first."
        )
    total_overlap = int(np.count_nonzero(mask & occupied))
    if total_overlap > 0:
        if total_overlap / max(1, cand_area) >= 0.50:
            raise ValueError("Candidate is mostly covered by normally tracked units. Adjust the mask or Correct them first.")
        mask = mask & ~occupied
        if not mask.any():
            raise ValueError("Candidate has no unoccupied pixels left. Adjust the mask or Clear / Retry.")
    return mask


def validate_overlap_limit(overlap_limit):
    message = "Automatic recovery overlap limit must be a finite number in [0.0, 1.0)"
    if (isinstance(overlap_limit, (bool, np.bool_))
            or not isinstance(overlap_limit, Number) or np.iscomplexobj(overlap_limit)):
        raise ValueError(message)
    if isinstance(overlap_limit, Decimal) and not overlap_limit.is_finite():
        raise ValueError(message)
    try:
        in_range = bool(0 <= overlap_limit < 1)
    except (TypeError, ValueError, ArithmeticError) as error:
        raise ValueError(message) from error
    if not in_range:
        raise ValueError(message)
    try:
        limit = float(overlap_limit)
    except (TypeError, ValueError, OverflowError) as error:
        raise ValueError(message) from error
    if not math.isfinite(limit) or not 0.0 <= limit < 1.0 or (overlap_limit > 0 and limit == 0.0):
        raise ValueError(message)
    return 0.0 if limit == 0.0 else limit


def evaluate_candidate_overlap(mask, normal_masks, occupied=None, *, overlap_limit=0.0):
    """Evaluate an automatic candidate and return its unoccupied prompt when allowed."""
    overlap_limit = validate_overlap_limit(overlap_limit)
    original_area = int(np.count_nonzero(mask))
    stats = dict(original_area=original_area, union_overlap_pixels=0, union_overlap_ratio=0.0,
                 max_neighbor_ratio=0.0, max_neighbor_id=None, prompt_area=0)
    if original_area == 0:
        return False, None, stats
    if overlap_limit > 0.0 and normal_masks is None:
        raise ValueError("normal_masks is required when overlap_limit > 0")

    overlap_mask = (mask & occupied) if occupied is not None else np.zeros(mask.shape, bool)
    max_neighbor_ratio, max_neighbor_id = 0.0, None
    if normal_masks is not None:
        for obj, other in normal_masks:
            hit = mask & other
            inter = int(np.count_nonzero(hit))
            if inter == 0:
                continue
            overlap_mask |= hit
            other_area = int(np.count_nonzero(other))
            ratio = max(inter / original_area, inter / max(1, other_area))
            if ratio < max_neighbor_ratio:
                continue
            try:
                obj = int(obj)
            except (TypeError, ValueError, OverflowError):
                obj = str(obj)
            if max_neighbor_id is None or ratio > max_neighbor_ratio or (isinstance(obj, str), obj) < (
                    isinstance(max_neighbor_id, str), max_neighbor_id):
                max_neighbor_ratio, max_neighbor_id = ratio, obj

    union_overlap_pixels = int(np.count_nonzero(overlap_mask))
    union_overlap_ratio = union_overlap_pixels / original_area
    if overlap_limit <= 0.0:
        clipped_mask = mask if union_overlap_pixels == 0 else None
    elif max_neighbor_ratio < overlap_limit and union_overlap_ratio < overlap_limit:
        clipped_mask = (mask & ~overlap_mask) if union_overlap_pixels > 0 else mask
        if not clipped_mask.any():
            clipped_mask = None
    else:
        clipped_mask = None
    allowed = clipped_mask is not None
    stats.update(union_overlap_pixels=union_overlap_pixels, union_overlap_ratio=union_overlap_ratio,
                 max_neighbor_ratio=max_neighbor_ratio, max_neighbor_id=max_neighbor_id,
                 prompt_area=int(np.count_nonzero(clipped_mask)) if allowed else 0)
    return allowed, clipped_mask, stats


def candidate_overlap_diagnostics(stats):
    return {f"candidate_{key}": value for key, value in stats.items()}


class RecoveryCandidate:
    def __init__(self):
        self.cancelled = Event()
        self.backend = None
        self.prediction = None
        self.seed_frame = self.seed_point = None
        self.seed_prompt_added = False
        self.requires_continuity = False
        self.owner_releases = False

    def seed_mask(self, tracker, frame, mask, source_frame):
        self._check()
        if not mask.any():
            raise ValueError("Recovery seed mask is empty")
        backend = tracker.clone_detached()
        self.backend = backend
        try:
            self.prediction = backend.initialize(frame, [1], mask[None], source_frame=source_frame)
            if not self.prediction["masks"][0].any():
                self.cancel()
                raise ValueError("Edge returned an empty recovery seed")
        except Exception:
            self.release()
            raise
        self.seed_frame = source_frame
        # A later negative point on this frame still needs a foreground anchor.
        y, x = np.unravel_index(cv2.distanceTransform(mask.astype(np.uint8), cv2.DIST_L2, 3).argmax(), mask.shape)
        self.seed_point = [float(x), float(y)]
        self._check()
        return self.prediction

    def cancel(self):
        self.cancelled.set()

    def release(self):
        if self.backend is not None and getattr(self.backend, "session", None) is not None:
            if self.backend.session.processed_frames is not None:
                self.backend.session.processed_frames.clear()
            self.backend.session.reset_inference_session()
            self.backend.session = None

    def _check(self):
        if self.cancelled.is_set():
            if not self.owner_releases:
                self.release()
            raise ValueError("Recovery draft was cancelled")

    def seed(self, predictor, tracker, frame, point, source_frame):
        self._check()
        predictor.load()
        sam = predictor.clone_detached()
        try:
            initial = sam.click(frame, point, object_id=1, positive=True, source_frame=source_frame)
            self._check()
            if not initial["masks"][0].any():
                raise ValueError("SAM returned no candidate. Clear / Retry on the target.")
            backend = tracker.clone_detached()
            self.backend = backend
            self.prediction = backend.initialize(frame, [1], initial["masks"][:1], source_frame=source_frame)
            self.seed_frame, self.seed_point = source_frame, list(point)
            self._check()
            return self.prediction
        finally:
            sam.reset()

    def advance(self, frame, source_frame, *, enforce_continuity=True):
        self._check()
        if self.backend is None:
            raise ValueError("Add a positive point to create a candidate first")
        if source_frame < self.backend.source_frame:
            raise ValueError("Candidate is newer than the clicked frame. Retry on the current view.")
        if source_frame > self.backend.source_frame:
            self.prediction = self.backend.propagate(frame, source_frame=source_frame)
        if enforce_continuity and self.requires_continuity and not self.prediction["masks"][0].any():
            self.cancel()
            if not self.owner_releases:
                self.release()
            raise ValueError("Recovery candidate disappeared. Clear / Retry on the current frame.")
        self._check()
        return self.prediction

    def correct(self, frame, point, positive, source_frame):
        self.advance(frame, source_frame)
        points, labels = [list(point)], [int(positive)]
        if source_frame == self.seed_frame and not self.seed_prompt_added:
            points.insert(0, self.seed_point)
            labels.insert(0, 1)
        self.prediction = self.backend.correct_points(frame, points, labels, source_frame=source_frame)
        self.seed_prompt_added = True
        self._check()
        return self.prediction
