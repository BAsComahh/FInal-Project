"""Owner-thread reference and wake policy for experimental static tray reuse."""
from copy import deepcopy
from dataclasses import dataclass, replace
from math import isfinite

import cv2
import numpy as np

from . import config
from .tray_core_guard import _luma, _readonly, _roi


@dataclass(frozen=True)
class StaticUnitReference:
    object_id: int
    unit_id: str
    scope: tuple
    tray_bounds: tuple
    corners: tuple
    full_tray_mask: np.ndarray
    template: np.ndarray
    saved_mask: np.ndarray
    saved_tray: dict
    reference_frame_index: int
    reference_source_time: float
    last_forward_logical_index: int
    phase_offset: int
    last_verified_frame_index: int
    last_verified_source_time: float
    heartbeat_started: bool = False
    anchor_key: tuple = ()
    settled_mode: str = "anchor"
    gap_counter: int = 0
    saved_pose: dict | None = None


@dataclass(frozen=True)
class StaticUnitPlan:
    run_ids: tuple
    frozen_refs: dict
    epochs: dict
    wake_reasons: dict


def _matches_p3(frame, ref, *, min_gray_std, min_correlation, residual_threshold, max_changed_fraction):
    current = _luma(frame, _roi(ref.tray_bounds), ref.full_tray_mask).astype(float)
    if current.std() < min_gray_std:
        return False
    if not np.corrcoef(current, ref.template)[0, 1] >= min_correlation:
        return False
    residual = current - ref.template
    return np.mean(np.abs(residual - np.median(residual)) > residual_threshold) <= max_changed_fraction


def _tray_bounds(corners, shape):
    size = np.asarray(shape[::-1])
    if corners.shape != (4, 2) or not np.isfinite(corners).all():
        return None
    x0, y0 = np.clip(np.floor(corners.min(axis=0)), 0, size).astype(int)
    x1, y1 = np.clip(np.ceil(corners.max(axis=0)) + 1, 0, size).astype(int)
    return (x0, y0, x1, y1) if x0 < x1 and y0 < y1 else None


def _mask_bounds(mask):
    x, y, width, height = cv2.boundingRect(mask.astype(np.uint8))
    return (x, y, x + width, y + height) if width and height else None


def _near(first, second, margin):
    x0, y0, x1, y1 = first
    a0, b0, a1, b1 = second
    return (x0 < a1 + margin and a0 < x1 + margin
            and y0 < b1 + margin and b0 < y1 + margin)


def validate_static_reuse_neighbor_mode(mode):
    if mode not in config.STATIC_REUSE_NEIGHBOR_MODES:
        raise ValueError(f"Unknown static reuse neighbor mode: {mode!r}")
    return mode


class StaticUnitLedger:
    def __init__(self, heartbeat_interval=config.STATIC_REUSE_HEARTBEAT_INTERVAL,
                 neighbor_mode=config.STATIC_REUSE_NEIGHBOR_MODE):
        if type(heartbeat_interval) is not int or heartbeat_interval < 0:
            raise ValueError("Static reuse heartbeat interval must be a non-negative integer")
        self.heartbeat_interval = heartbeat_interval
        self.neighbor_mode = validate_static_reuse_neighbor_mode(neighbor_mode)
        self.epochs = {}
        self.references = {}
        self.pending_conflict_wake_ids = set()
        self.pending_validation: dict[int, tuple] = {}
        self.scope = self.last_observation = None

    @property
    def predicate(self):
        return dict(min_gray_std=config.STATIC_REUSE_MIN_GRAY_STD,
                    min_correlation=config.STATIC_REUSE_MIN_CORRELATION,
                    residual_threshold=config.STATIC_REUSE_RESIDUAL_THRESHOLD,
                    max_changed_fraction=config.STATIC_REUSE_MAX_CHANGED_FRACTION)

    def invalidate(self, object_ids):
        for obj in object_ids:
            self.epochs[obj] = self.epochs.get(obj, 0) + 1
            self.references.pop(obj, None)
            self.pending_validation.pop(obj, None)
            self.pending_conflict_wake_ids.discard(obj)

    def clear(self):
        self.invalidate(tuple(self.epochs))
        self.references.clear()
        self.pending_conflict_wake_ids.clear()
        self.pending_validation.clear()
        self.scope = self.last_observation = None

    def retire_pending_batch(self, generation, calibration_version, frame_index, source_time, epochs=None):
        self.invalidate([obj for obj, token in self.pending_validation.items()
                         if token[:2] == (generation, calibration_version)
                         and token[3:] == (frame_index, source_time)
                         and (epochs is None or epochs.get(obj) == token[2])])

    def snapshot_epochs(self, object_ids):
        return {obj: self.epochs.setdefault(obj, 0) for obj in object_ids}

    def matches_epoch(self, obj, epochs):
        return epochs.get(obj) == self.epochs.get(obj, 0)

    def _check_scope(self, scope, frame_index, source_time):
        if self.last_observation is not None:
            old_frame, old_time = self.last_observation
            if (scope != self.scope or frame_index < old_frame or source_time < old_time
                    or (frame_index == old_frame) != (source_time == old_time)):
                self.clear()
        self.scope = scope

    def plan_frame(self, scope, frame, frame_index, source_time, next_logical_index, object_ids, *,
                   unit_scopes, last_masks, last_trays):
        self._check_scope(scope, frame_index, source_time)
        wake, frozen = {}, {}
        interval, predicate = self.heartbeat_interval, self.predicate
        for obj in object_ids:
            ref = self.references.get(obj)
            if ref is None:
                wake[obj] = "unavailable"
            elif ref.scope != unit_scopes.get(obj):
                wake[obj] = "scope"
            elif (frame_index <= ref.last_verified_frame_index or source_time <= ref.last_verified_source_time):
                wake[obj] = "observation_order"
            elif not _matches_p3(frame, ref, **predicate):
                wake[obj] = "visual_change"
            elif obj in self.pending_validation:
                wake[obj] = "pending_validation"
            elif obj in self.pending_conflict_wake_ids:
                wake[obj] = "frozen_conflict"
            elif interval and (next_logical_index - ref.last_forward_logical_index >= interval
                               or (not ref.heartbeat_started and (next_logical_index + ref.phase_offset) % interval == 0)):
                wake[obj] = "heartbeat"
            else:
                frozen[obj] = ref

        # Ensure pairwise disjointness among candidate frozen masks captured on different frames.
        if len(frozen) > 1:
            occupied = np.zeros(frame.shape[:2], dtype=bool)
            overlap_mask = np.zeros(frame.shape[:2], dtype=bool)
            for ref in frozen.values():
                overlap_mask |= occupied & ref.saved_mask
                occupied |= ref.saved_mask
            if overlap_mask.any():
                colliding = [obj for obj, ref in frozen.items() if (ref.saved_mask & overlap_mask).any()]
                for obj in colliding:
                    wake[obj] = "frozen_overlap"
                    del frozen[obj]
                self.invalidate(colliding)

        if self.neighbor_mode == "visual_1hop" and frozen:
            bounds = []
            for obj, reason in wake.items():
                if reason not in ("visual_change", "frozen_conflict", "frozen_overlap"):
                    continue
                box = _mask_bounds(last_masks[obj]) if obj in last_masks else None
                if box is None:
                    tray = last_trays.get(obj, {})
                    box = _tray_bounds(np.asarray(tray.get("corners_image")), frame.shape[:2])
                if box is not None:
                    bounds.append(box)
            margin = config.STATIC_REUSE_NEIGHBOR_MARGIN_PX
            for obj, ref in tuple(frozen.items()):
                if any(_near(box, ref.tray_bounds, margin) for box in bounds):
                    wake[obj] = "neighbor"
                    del frozen[obj]
        epochs = self.snapshot_epochs(object_ids)
        return StaticUnitPlan(tuple(obj for obj in object_ids if obj in wake), frozen, epochs, wake)

    @staticmethod
    def _can_retain(recorder, unit_id, ref, **observation):
        return recorder.can_retain_static_ref(unit_id, mode=ref.settled_mode, anchor_key=ref.anchor_key,
                                              gap_counter=ref.gap_counter, saved_pose=ref.saved_pose,
                                              **observation)

    def reconcile_history(self, unit_ids, recorder):
        self.invalidate([obj for obj, ref in self.references.items()
                         if obj not in self.pending_validation
                         and not self._can_retain(recorder, unit_ids.get(obj), ref)])

    def validate_pending_geometry(self, generation, metadata, epochs, prediction, *, unit_scopes, unit_ids,
                                  recorder, accepted_seq, reused_ids, touched_ids):
        version = metadata["calibration_version"]
        frame, stamp = metadata["frame_index"], metadata["timestamp_seconds"]
        for obj, token in tuple(self.pending_validation.items()):
            if token[3:] < (frame, stamp):
                self.invalidate((obj,))
            elif token == (generation, version, epochs.get(obj), frame, stamp):
                tray = prediction["trays"].get(obj)
                if (obj not in reused_ids and obj not in prediction.get("tray_errors", {})
                        and obj not in touched_ids and obj in unit_scopes
                        and tray is not None and tray.get("observation_frame_index") == frame
                        and tray.get("observation_kind") != "static_reuse"
                        and self._can_retain(recorder, unit_ids[obj], self.references[obj],
                                             expected_sequence=accepted_seq, expected_frame=frame,
                                             expected_timestamp=stamp, expected_calibration_version=version)):
                    del self.pending_validation[obj]
                else:
                    self.invalidate((obj,))

    def accept_propagation(self, scope, frame_index, source_time, logical_index, prediction, *, epochs, wake_reasons):
        self._check_scope(scope, frame_index, source_time)
        self.last_observation = frame_index, source_time
        generation, calibration_version = scope[:2]
        static_reuse = prediction.get("static_reuse") or {}
        conflict_active = set(static_reuse.get("conflict_active_ids", ()))
        conflict_owners = set(static_reuse.get("frozen_conflict_owner_ids", ()))
        # Match the propagation's epochs before retiring any clipped contributors.
        conflict_wake = {obj for obj in conflict_active | conflict_owners if self.matches_epoch(obj, epochs)}
        for obj in prediction.get("decoded_object_ids", prediction["object_ids"]):
            if not self.matches_epoch(obj, epochs):
                continue
            self.pending_conflict_wake_ids.discard(obj)
            if (ref := self.references.get(obj)) is not None:
                self.references[obj] = replace(
                    ref, last_forward_logical_index=logical_index,
                    heartbeat_started=ref.heartbeat_started or wake_reasons.get(obj) == "heartbeat",
                )
                if (obj in self.pending_validation or obj in conflict_active
                        or wake_reasons.get(obj) not in ("heartbeat", "frozen_conflict", "neighbor")):
                    self.invalidate((obj,))
                else:
                    self.pending_validation[obj] = (generation, calibration_version, epochs[obj],
                                                    frame_index, source_time)
        for obj in prediction.get("reused_object_ids", ()):
            if self.matches_epoch(obj, epochs) and (ref := self.references.get(obj)) is not None:
                self.references[obj] = replace(ref, last_verified_frame_index=frame_index,
                                               last_verified_source_time=source_time)
        self.pending_conflict_wake_ids.update(conflict_wake)

    def accept_geometry(self, scope, frame, frame_index, source_time, logical_index, object_ids, masks, trays, *,
                        unit_scopes, unit_ids, arm_state_fn, epochs, latest_frame_index,
                        touched_ids=(), reused_ids=()):
        if (frame_index != latest_frame_index or scope != self.scope or not isfinite(source_time)
                or self.last_observation != (frame_index, source_time)):
            return
        touched, reused = set(touched_ids), set(reused_ids)
        predicate = self.predicate
        for row, obj in enumerate(object_ids):
            if obj in reused or not self.matches_epoch(obj, epochs):
                continue
            tray = trays.get(obj)
            if obj in touched or obj not in unit_scopes or tray is None:
                if obj in self.references:
                    self.invalidate((obj,))
                continue
            if (obj in self.references or tray.get("observation_kind") == "static_reuse"
                    or tray.get("observation_frame_index") != latest_frame_index or not masks[row].any()):
                continue
            uid = unit_ids[obj]
            arm = arm_state_fn(uid)
            if arm is None:
                continue
            corners = np.asarray(tray.get("corners_image"), dtype=float)
            bounds = _tray_bounds(corners, frame.shape[:2])
            if bounds is None:
                continue
            roi = _roi(bounds)
            x0, y0, x1, y1 = bounds
            polygon = np.zeros((y1 - y0, x1 - x0), dtype=np.uint8)
            cv2.fillConvexPoly(polygon, np.rint(corners - (x0, y0)).astype(np.int32), 1)
            full_mask = polygon.astype(bool)
            for other, mask in enumerate(masks):
                if other != row:
                    full_mask &= ~mask[roi]
            template = _luma(frame, roi, full_mask)
            if template.size < 2 or template.std() < predicate["min_gray_std"]:
                continue
            self.references[obj] = StaticUnitReference(
                obj, uid, unit_scopes[obj], bounds, tuple(map(tuple, corners)),
                _readonly(full_mask), _readonly(template), _readonly(masks[row].astype(bool, copy=False)),
                deepcopy(tray), frame_index, source_time, logical_index,
                obj % self.heartbeat_interval if self.heartbeat_interval else 0, frame_index, source_time,
                anchor_key=arm["anchor_key"], settled_mode=arm["mode"], gap_counter=arm["gap_counter"],
                saved_pose=arm["saved_pose"],
            )

    def export_state(self):
        return dict(neighbor_mode=self.neighbor_mode, epochs=dict(self.epochs), references=deepcopy(self.references),
                    pending_validation=dict(self.pending_validation),
                    pending_conflict_wake_ids=set(self.pending_conflict_wake_ids),
                    scope=self.scope, last_observation=self.last_observation)

    def import_state(self, state):
        self.neighbor_mode = validate_static_reuse_neighbor_mode(state["neighbor_mode"])
        self.epochs = dict(state["epochs"])
        self.pending_validation = dict(state["pending_validation"])
        self.pending_conflict_wake_ids = set(state["pending_conflict_wake_ids"])
        self.scope, self.last_observation = state["scope"], state["last_observation"]
        self.references = {
            obj: replace(ref, full_tray_mask=_readonly(ref.full_tray_mask), template=_readonly(ref.template),
                         saved_mask=_readonly(ref.saved_mask), saved_tray=deepcopy(ref.saved_tray),
                         saved_pose=deepcopy(ref.saved_pose))
            for obj, ref in state["references"].items()
        }
