"""Fixed photo cores for ordinary Live EdgeTAM mask publication."""
from dataclasses import dataclass, replace
from itertools import combinations
from math import isfinite

import cv2
import numpy as np

from . import config


@dataclass(frozen=True)
class TrayCoreReference:
    object_id: int
    tray_bounds: tuple
    corners: tuple
    bounds: tuple
    core: np.ndarray
    template: np.ndarray
    frame_index: int
    source_time: float

    @property
    def roi(self):
        return _roi(self.bounds)

    @property
    def area(self):
        return self.template.size


def _roi(bounds):
    x0, y0, x1, y1 = bounds
    return np.s_[y0:y1, x0:x1]


def _readonly(array):
    return np.frombuffer(array.tobytes(), dtype=array.dtype).reshape(array.shape)


def _luma(frame, roi, core):
    return cv2.cvtColor(frame[roi], cv2.COLOR_BGR2GRAY)[core]


def _matches(frame, reference):
    current = _luma(frame, reference.roi, reference.core).astype(float)
    if current.std() < config.EDGETAM_TRAY_CORE_MIN_GRAY_STD:
        return False
    correlation = np.corrcoef(current, reference.template)[0, 1]
    if not correlation >= config.EDGETAM_TRAY_CORE_MIN_CORRELATION:
        return False
    residual = current - reference.template
    changed = np.abs(residual - np.median(residual)) > config.EDGETAM_TRAY_CORE_RESIDUAL_THRESHOLD
    return changed.mean() <= config.EDGETAM_TRAY_CORE_MAX_CHANGED_FRACTION


def _relocated(mask, reference):
    covered = np.count_nonzero(mask[reference.roi] & reference.core)
    if covered >= config.EDGETAM_TRAY_CORE_RELOCATION_MAX_COVERAGE * reference.area:
        return False
    outside = np.count_nonzero(mask) - np.count_nonzero(mask[_roi(reference.tray_bounds)])
    return outside >= config.EDGETAM_TRAY_CORE_RELOCATION_MIN_OUTSIDE * reference.area


def _make_reference(obj, frame, masks, row, corners, frame_index, source_time):
    size = np.asarray(frame.shape[1::-1])
    x0, y0 = np.clip(np.floor(corners.min(axis=0)), 0, size).astype(int)
    x1, y1 = np.clip(np.ceil(corners.max(axis=0)) + 1, 0, size).astype(int)
    if x0 >= x1 or y0 >= y1:
        return None
    tray_bounds = (x0, y0, x1, y1)
    roi = _roi(tray_bounds)
    tray = np.zeros((y1 - y0, x1 - x0), dtype=np.uint8)
    points = np.rint(corners - (x0, y0)).astype(np.int32)
    cv2.fillConvexPoly(tray, points, 1)
    core = tray.astype(bool) & masks[row][roi]
    for other, mask in enumerate(masks):
        if other != row:
            core &= ~mask[roi]
    inset = config.EDGETAM_TRAY_CORE_INSET_PX
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * inset + 1, 2 * inset + 1))
    core = cv2.erode(core.astype(np.uint8), kernel, borderType=cv2.BORDER_CONSTANT, borderValue=0)
    left, top, width, height = cv2.boundingRect(core)
    if not width or not height:
        return None
    bounds = (x0 + left, y0 + top, x0 + left + width, y0 + top + height)
    core = core[top:top + height, left:left + width].astype(bool)
    template = _luma(frame, _roi(bounds), core)
    if template.std() < config.EDGETAM_TRAY_CORE_MIN_GRAY_STD:
        return None
    return TrayCoreReference(obj, tray_bounds, tuple(map(tuple, corners)), bounds, _readonly(core),
                             _readonly(template), frame_index, source_time)


def _unique_cores(eligible):
    unique = {obj: ref.core.copy() for obj, ref in eligible.items()}
    overlapping = set()
    for a, b in combinations(eligible.values(), 2):
        x0, y0 = max(a.bounds[0], b.bounds[0]), max(a.bounds[1], b.bounds[1])
        x1, y1 = min(a.bounds[2], b.bounds[2]), min(a.bounds[3], b.bounds[3])
        if x0 >= x1 or y0 >= y1:
            continue
        ax, ay = a.bounds[:2]
        bx, by = b.bounds[:2]
        a_roi = _roi((x0 - ax, y0 - ay, x1 - ax, y1 - ay))
        b_roi = _roi((x0 - bx, y0 - by, x1 - bx, y1 - by))
        shared = a.core[a_roi] & b.core[b_roi]
        if shared.any():
            unique[a.object_id][a_roi] &= ~shared
            unique[b.object_id][b_roi] &= ~shared
            overlapping.add(frozenset((a.object_id, b.object_id)))
    return unique, overlapping


def apply_tray_core_guard(frame, object_ids, native_masks, references, positive_mask):
    """Propose publication edits using only pre-edit mask evidence."""
    rows = {obj: row for row, obj in enumerate(object_ids)}
    eligible, retired = {}, set()
    for ref in references:
        obj = ref.object_id
        if obj not in rows or _relocated(native_masks[rows[obj]], ref):
            retired.add(obj)
        elif _matches(frame, ref):
            eligible[obj] = ref
    edits, touched = [], set()
    transferred = blanked = 0
    unique, overlapping = _unique_cores(eligible)
    supported = {obj for obj, ref in eligible.items()
                 if np.count_nonzero(native_masks[rows[obj]][ref.roi] & unique[obj]) >=
                 config.EDGETAM_TRAY_CORE_CHALLENGER_MIN_COVERAGE * ref.area}
    for obj, ref in eligible.items():
        owner = rows[obj]
        roi = ref.roi
        claim = unique[obj] & ~native_masks[owner][roi]
        if not claim.any():
            continue
        positive = None
        for donor, row in rows.items():
            if donor == obj:
                continue
            challenged = claim & native_masks[row][roi]
            if not challenged.any():
                continue
            if positive is None:
                positive = positive_mask(obj, roi)
                if positive.shape != claim.shape or positive.dtype != np.bool_:
                    raise ValueError("EdgeTAM owner positivity does not match the tray ROI")
            restore = challenged & positive
            can_blank = donor in supported and frozenset((donor, obj)) not in overlapping
            remove = challenged if can_blank else restore
            count = int(np.count_nonzero(remove))
            if count:
                edits.append((owner, row, roi, restore, remove))
                restored = int(np.count_nonzero(restore))
                transferred += restored
                blanked += count - restored
                touched.update((obj, donor))
    masks = native_masks
    if edits:
        masks = native_masks.copy()
        for owner, donor, roi, restore, remove in edits:
            masks[owner][roi][restore] = True
            masks[donor][roi][remove] = False
    return masks, {"touched_ids": sorted(touched), "retired_ids": sorted(retired),
                   "transferred_pixels": transferred, "blanked_pixels": blanked}


class TrayCoreLedger:
    """Owner-thread references scoped to one generation and rectified pixel grid."""
    def __init__(self):
        self.clear()

    def clear(self):
        self.scope = None
        self.references = {}
        self.last_intervention = {}
        self.last_observation = None

    def invalidate(self, object_ids):
        for obj in object_ids:
            self.references.pop(obj, None)

    def _rewound(self, scope, frame_index, source_time):
        if scope != self.scope or self.last_observation is None:
            return False
        old_frame, old_time = self.last_observation
        return (frame_index < old_frame or source_time < old_time
                or (frame_index == old_frame) != (source_time == old_time))

    @staticmethod
    def _live(ref, frame_index, source_time):
        return (frame_index >= ref.frame_index and
                0 <= source_time - ref.source_time <= config.EDGETAM_TRAY_CORE_EXPIRY_SECONDS)

    def snapshot(self, scope, frame_index, source_time, active_ids):
        if (scope != self.scope or not isfinite(source_time) or self._rewound(scope, frame_index, source_time)
                or self.last_observation == (frame_index, source_time)):
            return ()
        return tuple(ref for obj, ref in self.references.items()
                     if obj in active_ids and frame_index > ref.frame_index and source_time > ref.source_time
                     and self._live(ref, frame_index, source_time))

    def accept_propagation(self, scope, frame_index, source_time, active_ids, diagnostics, *, preserved_ids=()):
        if not isfinite(source_time) or self._rewound(scope, frame_index, source_time):
            return
        if scope != self.scope:
            self.clear()
            self.scope = scope
        retired = set(diagnostics.get("retired_ids", ()))
        preserved = set(preserved_ids)
        self.references = {obj: ref for obj, ref in self.references.items()
                           if obj in preserved or (obj in active_ids and obj not in retired
                                                   and self._live(ref, frame_index, source_time))}
        for obj in set(diagnostics.get("touched_ids", ())) - preserved:
            self.last_intervention[obj] = max(frame_index, self.last_intervention.get(obj, -1))
        self.last_observation = frame_index, source_time

    def accept_geometry(self, scope, frame_index, source_time, frame, object_ids, masks, trays, healthy_ids, *,
                        touched_ids=()):
        if not isfinite(source_time) or self._rewound(scope, frame_index, source_time):
            return
        same_scope = scope == self.scope
        refs = dict(self.references) if same_scope else {}
        dirty = self.last_intervention if same_scope else {}
        for row, obj in enumerate(object_ids):
            ref = refs.get(obj)
            if obj not in healthy_ids:
                # Accepted propagation owns retirement. A temporary loss cannot
                # refresh a reference, but does not discard its remaining lease.
                continue
            if ref is not None and (frame_index <= ref.frame_index or source_time <= ref.source_time):
                continue
            if obj in touched_ids:
                continue
            if ref is not None and (not self._live(ref, frame_index, source_time) or _relocated(masks[row], ref)):
                refs.pop(obj)
                ref = None
            tray = trays.get(obj, {})
            fit = tray.get("fit_sample") or {}
            fit_frame = fit.get("frame_index")
            fit_time = fit.get("timestamp_seconds")
            if (tray.get("method") != "stable_reuse" or tray.get("observation_frame_index") != frame_index
                    or fit_frame is None or not dirty.get(obj, -1) < fit_frame < frame_index
                    or (fit_time is not None and not fit_time < source_time)):
                continue
            corners = np.asarray(tray["corners_image"], dtype=float)
            if corners.shape != (4, 2) or not np.isfinite(corners).all():
                continue
            if ref is None:
                reference = _make_reference(obj, frame, masks, row, corners, frame_index, source_time)
                if reference is not None:
                    refs[obj] = reference
            elif tuple(map(tuple, corners)) == ref.corners and _matches(frame, ref):
                refs[obj] = replace(ref, frame_index=frame_index, source_time=source_time)
        self.scope, self.references, self.last_intervention = scope, refs, dirty
        self.last_observation = frame_index, source_time
