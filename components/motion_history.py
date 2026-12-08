"""Sample-based translation/rotation events, independent of tracking models and UI."""

from copy import deepcopy
from math import atan2, degrees, hypot, isfinite

import numpy as np
from components.homography import transform_points

_EPSILON = 1e-9
SOURCE_COORDINATE_BASIS = "source_image_pixels"


class _PoseRecorder:
    def __init__(self, *, position_tolerance_mm=10.0, rotation_tolerance_deg=10.0, settle_seconds=5.0,
                 position_settle_mm=4.0, rotation_settle_deg=4.0):
        for name, value in (("position tolerance", position_tolerance_mm),
                            ("rotation tolerance", rotation_tolerance_deg), ("settle time", settle_seconds),
                            ("position settle tolerance", position_settle_mm),
                            ("rotation settle tolerance", rotation_settle_deg)):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value) or value <= 0:
                raise ValueError(f"Motion {name} must be finite and positive")
        if rotation_tolerance_deg >= 45:
            raise ValueError("Motion rotation tolerance must be less than 45 degrees (square-axis symmetry)")
        self.position_tolerance_mm = float(position_tolerance_mm)
        self.rotation_tolerance_deg = float(rotation_tolerance_deg)
        self.settle_seconds = float(settle_seconds)
        self.position_settle_mm = float(position_settle_mm)
        self.rotation_settle_deg = float(rotation_settle_deg)
        self.reset()

    def reset(self):
        self._units = {}
        self._seen = {}
        self._next_id = 0

    @staticmethod
    def _pose(unit, entry, matrix=None, inverse=None):
        corners = unit.get("corners_mm")
        try:
            if matrix is not None and unit.get("corners_source") is not None:
                corners = transform_points(unit["corners_source"], matrix).tolist()
            if len(corners) != 4 or any(len(point) != 2 for point in corners):
                return None
            corners = [[float(value) for value in point] for point in corners]
            if any(not isfinite(value) for point in corners for value in point):
                return None
            edges = [[corners[(i + 1) % 4][j] - corners[i][j] for j in (0, 1)] for i in (0, 1)]
            lengths = [hypot(*edge) for edge in edges]
            if min(lengths) <= 0:
                return None
        except (TypeError, ValueError, OverflowError):
            return None
        square = abs(lengths[0] - lengths[1]) <= 0.01 * max(lengths) + _EPSILON
        period = 90 if square else 180
        edge = edges[0 if lengths[0] >= lengths[1] else 1]
        angle = degrees(atan2(edge[1], edge[0])) % period
        pose = {"sequence": entry["sequence"], "frame_index": entry["observation_frame_index"],
                "timestamp_seconds": entry["observation_timestamp_seconds"],
                "source": deepcopy(entry["observation_source"]), "calibration_version": entry["calibration_version"],
                "center_mm": [sum(point[j] for point in corners) / 4 for j in (0, 1)],
                "corners_mm": corners, "axis_deg": angle, "axis_period_deg": period,
                "unwrapped_axis_deg": angle, "axis_edge_index": 0 if lengths[0] >= lengths[1] else 1}
        if matrix is not None:
            try:
                pose["corners_source"] = (transform_points(corners, inverse).tolist()
                                           if unit.get("corners_source") is None else deepcopy(unit["corners_source"]))
                centre = unit.get("center_source")
                pose["center_source"] = (transform_points(pose["center_mm"], inverse).tolist()
                                           if centre is None else list(centre))
                pose["center_mm"] = transform_points(pose["center_source"], matrix).tolist()
            except (TypeError, ValueError, OverflowError):
                return None
            pose["source_to_plane"] = matrix.tolist()
            pose["source_image_size"] = deepcopy(entry["observation_source"].get("source_image_size"))
        return pose

    @staticmethod
    def _compatible(original, current):
        return (original.get("corners_source") is not None and current.get("source_to_plane") is not None
                and original.get("source_image_size") == current.get("source_image_size")
                and original["source"].get("video") == current["source"].get("video"))

    @classmethod
    def _center_in_frame(cls, original, current):
        if cls._compatible(original, current):
            return transform_points(original["center_source"], current["source_to_plane"])
        return original["center_mm"]

    @staticmethod
    def _projected_edges(original, current):
        points = transform_points(original["corners_source"], current["source_to_plane"])
        return points[1:3] - points[:2]

    @classmethod
    def _axis_in_frame(cls, original, current):
        if cls._compatible(original, current):
            delta = cls._projected_edges(original, current)[original["axis_edge_index"]]
            return degrees(atan2(delta[1], delta[0])) % current["axis_period_deg"]
        return original["axis_deg"]

_RECOVERIES = ("manual_recovery", "reviewed_recovery", "automatic_recovery")
_POSE_KINDS = ("registration", "observation", "recalibration", *_RECOVERIES)


def _axis_delta(start, end, period):
    return (end - start + period / 2) % period - period / 2


class MotionRecorder(_PoseRecorder):
    """Record one maneuver between settled poses of the same physical unit."""

    def __init__(self, *, position_tolerance_mm=30.0, rotation_tolerance_deg=30.0,
                 settle_seconds=5.0, position_settle_mm=4.0, rotation_settle_deg=4.0,
                 max_settle_gap_seconds=3.0, min_settle_samples=3):
        super().__init__(position_tolerance_mm=position_tolerance_mm, rotation_tolerance_deg=rotation_tolerance_deg,
                         settle_seconds=settle_seconds, position_settle_mm=position_settle_mm,
                         rotation_settle_deg=rotation_settle_deg)
        if (isinstance(max_settle_gap_seconds, bool) or not isinstance(max_settle_gap_seconds, (int, float))
                or not isfinite(max_settle_gap_seconds) or max_settle_gap_seconds <= 0):
            raise ValueError("Motion maximum settle gap must be finite and positive")
        if type(min_settle_samples) is not int or min_settle_samples < 2:
            raise ValueError("Motion settling requires at least two distinct samples")
        self.max_settle_gap_seconds = float(max_settle_gap_seconds)
        self.min_settle_samples = min_settle_samples

    @property
    def parameters(self):
        return {name: getattr(self, name) for name in (
            "position_tolerance_mm", "rotation_tolerance_deg", "settle_seconds",
            "position_settle_mm", "rotation_settle_deg", "max_settle_gap_seconds", "min_settle_samples")}

    @property
    def has_active(self):
        return any(state["departed"] for state in self._units.values())

    def is_settled_at_anchor(self, unit_id):
        state = self._units.get(unit_id)
        return bool(state and state["anchor"] is not None and not state["departed"]
                    and not state["gap_reasons"] and not state.get("post_recovery_resettling", False)
                    and not state.get("settling_candidate", False)
                    and state["last_at_anchor"] is state["previous"])

    def settled_anchor_key(self, unit_id):
        if not self.is_settled_at_anchor(unit_id):
            return None
        return self._anchor_key(self._units[unit_id]["anchor"])

    @staticmethod
    def _anchor_key(anchor):
        return (anchor.get("sequence"), anchor["calibration_version"], anchor["frame_index"],
                anchor["timestamp_seconds"], tuple(round(float(v), 4) for v in anchor["center_mm"]),
                round(float(anchor["axis_deg"]), 4))

    def _within_event_threshold(self, state, pose):
        displacement, rotation = self._measure(state, pose)
        return (displacement <= self.position_tolerance_mm + _EPSILON
                and abs(rotation) <= self.rotation_tolerance_deg + _EPSILON)

    def static_arm_state(self, unit_id, *, expected_sequence=None):
        state = self._units.get(unit_id)
        if (state is None or state["anchor"] is None or state.get("post_recovery_resettling", False)
                or state.get("settling_candidate", False)):
            return None
        previous = state["previous"]
        if expected_sequence is not None and previous.get("sequence") != expected_sequence:
            return None
        if self.is_settled_at_anchor(unit_id):
            mode = "anchor"
        else:
            window = state["window"]
            if (len(window) < self.min_settle_samples or window[-1][0] is not previous
                    or previous["timestamp_seconds"] - window[0][0]["timestamp_seconds"] + _EPSILON < self.settle_seconds
                    or not self._within_event_threshold(state, previous)):
                return None
            mode = "off_anchor"
        return dict(mode=mode, anchor_key=self._anchor_key(state["anchor"]),
                    gap_counter=state.get("non_silent_gap_count", 0),
                    saved_pose=deepcopy({key: value for key, value in previous.items() if key != "_rotation"}))

    def can_retain_static_ref(self, unit_id, *, mode, anchor_key, gap_counter, saved_pose,
                              expected_sequence=None, expected_frame=None, expected_timestamp=None,
                              expected_calibration_version=None):
        state = self._units.get(unit_id)
        if (state is None or state["anchor"] is None or self._anchor_key(state["anchor"]) != anchor_key
                or state.get("post_recovery_resettling", False)
                or state.get("non_silent_gap_count", 0) != gap_counter):
            return False
        previous = state["previous"]
        if expected_sequence is not None and previous.get("sequence") != expected_sequence:
            return False
        if expected_frame is not None and (previous["frame_index"], previous["timestamp_seconds"],
                                           previous["calibration_version"]) != (
                                               expected_frame, expected_timestamp, expected_calibration_version):
            return False
        if saved_pose is None or not self._close_enough(saved_pose, previous, previous):
            return False
        if mode == "anchor":
            return self.is_settled_at_anchor(unit_id)
        return mode == "off_anchor" and self._within_event_threshold(state, previous)

    def active_frame_keys(self):
        keys = set()
        for state in self._units.values():
            best = None
            # A suffix leader can become the best when an earlier frame expires.
            for pose, score in reversed(state["window"]):
                if score is not None and (best is None or score >= best):
                    keys.add((pose["calibration_version"], pose["sequence"]))
                    best = score
        return keys

    @staticmethod
    def _best_frame(window):
        ranked = ((pose, score) for pose, score in window if score is not None)
        return max(ranked, key=lambda item: item[1], default=(None, None))[0]

    def note_gap(self, unit_id, reason):
        state = self._units.get(unit_id)
        if state is not None:
            state["window"].clear()
            state["gap_reasons"][reason] = None
            if reason != "silent_gap":
                state["non_silent_gap_count"] = state.get("non_silent_gap_count", 0) + 1

    def note_gap_all(self, reason):
        for unit_id in self._units:
            self.note_gap(unit_id, reason)

    @classmethod
    def _axis(cls, original, current):
        if (original["calibration_version"] != current["calibration_version"]
                and cls._compatible(original, current)):
            edges = cls._projected_edges(original, current)
            edge = edges[np.argmax(np.linalg.norm(edges, axis=1))]
            return degrees(atan2(edge[1], edge[0])) % current["axis_period_deg"]
        return original["axis_deg"] % current["axis_period_deg"]

    @classmethod
    def _pose_edges_deg(cls, pose, plane):
        if pose["calibration_version"] != plane["calibration_version"] and cls._compatible(pose, plane):
            edges = cls._projected_edges(pose, plane)
        else:
            a, b, c = pose["corners_mm"][:3]
            edges = ((b[0] - a[0], b[1] - a[1]), (c[0] - b[0], c[1] - b[1]))
        return tuple(degrees(atan2(dy, dx)) % 180.0 for dx, dy in edges)

    @classmethod
    def _pair_axis_delta(cls, first, second, plane):
        if plane["axis_period_deg"] == 180:
            return _axis_delta(cls._axis(first, plane), cls._axis(second, plane), 180.0)

        a0, a1 = cls._pose_edges_deg(first, plane)
        b0, b1 = cls._pose_edges_deg(second, plane)
        direct = (_axis_delta(a0, b0, 180.0), _axis_delta(a1, b1, 180.0))
        swapped = (_axis_delta(a0, b1, 180.0), _axis_delta(a1, b0, 180.0))
        # At a 45-degree tie, keep the observed corner order.
        use_swapped = abs(swapped[0]) + abs(swapped[1]) + _EPSILON < abs(direct[0]) + abs(direct[1])
        delta = sum(swapped if use_swapped else direct) / 2.0
        if first["calibration_version"] == second["calibration_version"] == plane["calibration_version"]:
            recorded = _axis_delta(first["axis_deg"], second["axis_deg"], 90.0)
            # Preserve the recorded value when both forms agree to numerical precision.
            if abs(recorded - delta) <= _EPSILON:
                return recorded
        return delta

    @classmethod
    def _axis_swapped(cls, original, current):
        return (current["axis_period_deg"] == 180
                and original["calibration_version"] != current["calibration_version"]
                and int(np.argmax(np.linalg.norm(cls._projected_edges(original, current), axis=1)))
                != original["axis_edge_index"])

    def _close_enough(self, first, second, plane):
        return (hypot(*(b - a for a, b in zip(self._center_in_frame(first, plane),
                                            self._center_in_frame(second, plane))))
                <= self.position_settle_mm + _EPSILON
                and abs(self._pair_axis_delta(first, second, plane))
                <= self.rotation_settle_deg + _EPSILON)

    def _window_accepts(self, window, pose):
        if not window:
            return True
        previous = window[-1][0]
        if pose["timestamp_seconds"] - previous["timestamp_seconds"] > self.max_settle_gap_seconds + _EPSILON:
            return False
        for index, (sample, _) in enumerate(window):
            if not self._close_enough(sample, pose, pose):
                return False
            if previous["calibration_version"] != pose["calibration_version"]:
                if any(not self._close_enough(sample, prior, pose) for prior, _ in window[:index]):
                    return False
        return True

    def _representative(self, window):
        current = window[-1][0]
        values = np.array([[*self._center_in_frame(sample, current),
                            self._pair_axis_delta(current, sample, current)] for sample, _ in window])
        scale = [self.position_settle_mm, self.position_settle_mm, self.rotation_settle_deg]
        distances = np.linalg.norm((values - np.median(values, axis=0)) / scale, axis=1)
        return window[int(np.argmin(distances))][0]

    def _record_rotation(self, reference, previous, pose):
        period = pose["axis_period_deg"]
        if period == 90:
            _, unwrapped = previous.get("_rotation", (None, 0.0))
            pose["_rotation"] = (None, unwrapped + self._pair_axis_delta(previous, pose, reference))
            return
        if "corners_source" in pose:
            # A rectangle's physical long edge retains its identity in source pixels.
            index = pose["axis_edge_index"]
            a, b = pose["corners_source"][index:index + 2]
            angle = degrees(atan2(b[1] - a[1], b[0] - a[0])) % period
        else:
            angle = self._axis(pose, reference)
        prev_angle, unwrapped = previous.get("_rotation", (angle, 0.0))
        pose["_rotation"] = (angle, unwrapped + _axis_delta(prev_angle, angle, period))

    @staticmethod
    def _orientation_sign(pose):
        matrix = np.asarray(pose["source_to_plane"])
        denominator = matrix[2] @ [*pose["center_source"], 1.0]
        # det(J) = det(H) / denominator³. Only its sign is needed.
        return -1 if np.linalg.slogdet(matrix)[0] * denominator < 0 else 1

    @staticmethod
    def _rectangular_phase_change(start, end, start_axis, end_axis, sign):
        matrix = np.asarray(end["source_to_plane"])
        gx, gy = matrix[2, :2]
        # A direction parallel to the source horizon maps to one common
        # direction everywhere, so the two endpoint phase cuts agree.
        tangent = (gy, -gx) if gx or gy else (1.0, 0.0)
        source_cut = degrees(atan2(tangent[1], tangent[0]))
        x, y = matrix[:2, :2] @ tangent
        metric_cut = degrees(atan2(y, x))

        def correction(pose, axis):
            phase = (sign * (pose["_rotation"][0] - source_cut)) % 180.0
            projected = (axis - metric_cut) % 180.0
            if min(phase, 180.0 - phase) <= _EPSILON:
                return _axis_delta(phase, projected, 180.0)
            return projected - phase

        return correction(end, end_axis) - correction(start, start_axis)

    def _unwrapped_rotation(self, state, end):
        start = state["last_at_anchor"]
        period = end["axis_period_deg"]
        direct = self._pair_axis_delta(start, end, end)
        if state["gap_reasons"] or state["axis_swapped"] or self._axis_swapped(start, end):
            return direct
        reference = state["rotation_reference"]
        rotation = end["_rotation"][1] - start["_rotation"][1]
        if self._compatible(start, end):
            sign = self._orientation_sign(end)
            if period == 180:
                angle, end_angle = self._axis(start, end), self._axis(end, end)
                rotation = sign * rotation + self._rectangular_phase_change(start, end, angle, end_angle, sign)
            elif reference["calibration_version"] != end["calibration_version"]:
                rotation *= sign * self._orientation_sign(reference)
        return direct + round((rotation - direct) / period) * period

    def _geometry_period_changed(self, state, pose):
        if state["measured_period"] == pose["axis_period_deg"]:
            return False
        reference = state["rotation_reference"]
        if (reference["axis_period_deg"] == 90
                and reference["calibration_version"] != pose["calibration_version"]
                and self._compatible(pose, reference)):
            # An anisotropic recalibration can change apparent squareness as a tray turns.
            a, b = np.linalg.norm(self._projected_edges(pose, reference), axis=1)
            return abs(a - b) > 0.01 * max(a, b) + _EPSILON
        return True

    def _measure(self, state, end):
        start = state["last_at_anchor"]
        disp = hypot(*(b - a for a, b in zip(self._center_in_frame(start, end), end["center_mm"])))
        return disp, self._unwrapped_rotation(state, end)

    def _matches_anchor(self, state, pose, plane):
        anchor, start = state["anchor"], state["last_at_anchor"]
        if not self._close_enough(anchor, pose, plane):
            return False
        if state["gap_reasons"] or state["axis_swapped"]:
            return True
        offset = self._pair_axis_delta(anchor, start, pose)
        return abs(offset + self._unwrapped_rotation(state, pose)) <= self.rotation_settle_deg + _EPSILON

    def _event(self, unit_id, state, end, entry, disp, rot, *, reason=None):
        self._next_id += 1
        start = state["last_at_anchor"]
        kind = ("translation" if disp > self.position_tolerance_mm + _EPSILON
                or (reason is not None and disp > self.position_settle_mm + _EPSILON) else "rotation")
        reasons = list(state["gap_reasons"])
        event = dict(event_id=f"E{self._next_id}", unit_id=unit_id, kind=kind,
                     status="interrupted" if reason is not None else "completed",
                     start=deepcopy({key: value for key, value in start.items() if key != "_rotation"}),
                     end=deepcopy({key: value for key, value in end.items() if key != "_rotation"}),
                     calibration_version=end["calibration_version"],
                     updated_sequence=entry["sequence"], recorded_source=deepcopy(entry["source"]),
                     last_observed_sequence=state["previous"]["sequence"], settle_seconds=self.settle_seconds,
                     tolerance=self.position_tolerance_mm if kind == "translation" else self.rotation_tolerance_deg,
                     estimated=True, start_estimate="last_settled_anchor_observation",
                     net_displacement_mm=disp, rotation_deg_estimate=rot,
                     orientation_basis="unoriented_tray_axis", axis_period_deg=end["axis_period_deg"],
                     crossed_gap=bool(reasons), crossed_recovery=any(item in _RECOVERIES for item in reasons),
                     gap_reasons=reasons, confirmed_source=None, replay_frame=None)
        if self._compatible(start, end):
            event["coordinate_basis"] = SOURCE_COORDINATE_BASIS
        if reason is not None:
            event.update(interruption_reason=reason, interrupted_source=deepcopy(entry["source"]))
        else:
            window = state["window"]
            best = self._best_frame(window)
            event.update(settled_since_seconds=window[0][0]["timestamp_seconds"],
                         confirmed_source=deepcopy(state["previous"]["source"]), confirmed_sequence=entry["sequence"],
                         replay_frame=({key: deepcopy(best[key]) for key in ("sequence", "calibration_version", "source")}
                                       if best is not None else None))
        return event

    def _interrupt(self, unit_id, entry, reason):
        state = self._units.pop(unit_id, None)
        if state is None or not state["departed"]:
            return []
        end = state["previous"]
        disp, rot = self._measure(state, end)
        return [self._event(unit_id, state, end, entry, disp, rot, reason=reason)]

    def interrupt_all(self, entry, reason):
        updates = []
        for unit_id in list(self._units):
            updates.extend(self._interrupt(unit_id, entry, reason))
        self._seen.clear()
        return updates

    def _at_anchor(self, state, pose):
        state.update(last_at_anchor=pose, departed=False, axis_swapped=False)
        state["gap_reasons"].clear()

    def _advance(self, unit_id, state, pose, entry, score):
        anchor = state["anchor"]
        window = state["window"]
        if not self._window_accepts(window, pose):
            window.clear()
        window.append((pose, score))
        previous = state["previous"]
        self._record_rotation(state["rotation_reference"], previous, pose)
        state["previous"] = pose
        if anchor is not None:
            if self._matches_anchor(state, pose, pose):
                self._at_anchor(state, pose)
            else:
                state["departed"] = True
                state["settling_candidate"] = True

        stamp = pose["timestamp_seconds"]
        if len(window) < self.min_settle_samples or stamp - window[0][0]["timestamp_seconds"] + _EPSILON < self.settle_seconds:
            return None
        end = self._representative(window)
        state["post_recovery_resettling"] = False
        state["settling_candidate"] = False
        if anchor is None:
            state["anchor"] = end
            self._at_anchor(state, pose)
            return None
        disp, rot = self._measure(state, end)
        if disp > self.position_tolerance_mm + _EPSILON or abs(rot) > self.rotation_tolerance_deg + _EPSILON:
            event = self._event(unit_id, state, end, entry, disp, rot)
            state["anchor"] = end
            self._at_anchor(state, pose)
            state["window"] = [(pose, score)]
            return event
        if self._matches_anchor(state, end, pose):
            self._at_anchor(state, pose)
        cutoff = stamp - self.settle_seconds - self.max_settle_gap_seconds
        while window[0][0]["timestamp_seconds"] < cutoff - _EPSILON:
            window.pop(0)
        return None

    def observe(self, entry, *, source_to_plane=None, frame_score=None):
        kind = entry["kind"]
        if kind == "interruption":
            return self.interrupt_all(entry, entry.get("interruption_reason", "recording_interrupted"))
        reused = ({uid for uid, unit in entry["units"].items() if unit.get("observation_kind") == "static_reuse"}
                  if kind in _POSE_KINDS and not entry.get("geometry_gap") else set())
        for unit_id in entry.get("tracking_interruptions", ()):
            if unit_id not in reused:
                self.note_gap(unit_id, "mask_missing")
        if entry.get("geometry_gap"):
            self.note_gap_all("geometry_unavailable")
        recovery = entry.get("recovery")
        recovered = recovery["unit_id"] if recovery is not None and kind in _RECOVERIES else None
        if recovery is not None and recovery["unit_id"] not in reused:
            self.note_gap(recovery["unit_id"], kind if recovered is not None else "tracking_failure")
            if recovered in self._units:
                self._units[recovered]["post_recovery_resettling"] = True
        updates = []
        for unit_id, unit in entry["units"].items():
            if unit_id not in reused and not unit.get("active", True):
                updates.extend(self._interrupt(unit_id, entry, "removed"))
        if kind not in _POSE_KINDS:
            return updates
        stamp, frame = entry["observation_timestamp_seconds"], entry["observation_frame_index"]
        if isinstance(stamp, bool) or not isinstance(stamp, (int, float)) or not isfinite(stamp) or stamp < 0:
            raise ValueError("Motion observations require finite non-negative source seconds")
        version = entry["calibration_version"]
        matrix = inverse = None
        if source_to_plane is not None:
            matrix = np.asarray(source_to_plane, dtype=float)
            if matrix.shape != (3, 3) or not np.isfinite(matrix).all():
                raise ValueError("Motion source mapping must be a finite 3x3 matrix")
            inverse = np.linalg.inv(matrix)
        for unit_id, unit in entry["units"].items():
            if unit_id in reused or not unit.get("active", True) or (recovered is not None and unit_id != recovered):
                continue
            seen = self._seen.get(unit_id)
            if seen is not None and (version < seen[0] or frame < seen[1] or stamp < seen[2]
                                     or (frame == seen[1] and (version == seen[0] and unit_id != recovered))):
                continue
            self._seen[unit_id] = (version, frame, stamp)
            if unit.get("tracking_status") == "failed":
                self.note_gap(unit_id, "tracking_failure")
                continue
            if unit.get("visibility") is False:
                self.note_gap(unit_id, "mask_missing")
                continue
            valid = unit.get("position_status") == "available" and unit.get("tracking_status") in (None, "tracking")
            pose = self._pose(unit, entry, matrix, inverse) if valid else None
            if pose is None:
                self.note_gap(unit_id, "geometry_unavailable")
                continue

            state = self._units.get(unit_id)
            measured_period = pose["axis_period_deg"]
            if state is not None:
                previous = state["previous"]
                changed_plane = version != previous["calibration_version"]
                if changed_plane:
                    if not self._compatible(previous, pose):
                        updates.extend(self._interrupt(unit_id, entry, "recalibration"))
                        state = None
                    elif frame == previous["frame_index"]:
                        continue
                elif (previous.get("source_image_size") != pose.get("source_image_size")
                      or previous["source"].get("video") != pose["source"].get("video")
                      or self._geometry_period_changed(state, pose)):
                    updates.extend(self._interrupt(unit_id, entry, "geometry_basis_changed"))
                    state = None
                if state is not None:
                    period = previous["axis_period_deg"]
                    if period != measured_period:
                        index = pose["axis_edge_index"]
                        a, b = pose["corners_mm"][index:index + 2]
                        pose["axis_deg"] = degrees(atan2(b[1] - a[1], b[0] - a[0])) % period
                        pose["axis_period_deg"] = period
                    if changed_plane and self._axis_swapped(previous, pose):
                        state["axis_swapped"] = True
            if state is None:
                anchor = pose if kind == "registration" else None
                state = dict(previous=pose, anchor=anchor, last_at_anchor=anchor, window=[],
                             rotation_reference=pose,
                             gap_reasons={}, non_silent_gap_count=0, departed=False, axis_swapped=False,
                             post_recovery_resettling=unit_id == recovered, settling_candidate=anchor is None)
                self._units[unit_id] = state
            elif stamp - state["previous"]["timestamp_seconds"] > self.max_settle_gap_seconds + _EPSILON:
                self.note_gap(unit_id, "silent_gap")
            state["measured_period"] = measured_period
            if (event := self._advance(unit_id, state, pose, entry,
                                       frame_score(unit_id) if frame_score is not None else None)) is not None:
                updates.append(event)
        return updates


class LegacyMotionRecorder(_PoseRecorder):
    """Rebuild pre-existing archives without changing their segmentation."""

    @property
    def has_active(self):
        return any(state[kind]["event"] is not None for state in self._units.values()
                   for kind in ("translation", "rotation"))

    @classmethod
    def _touch(cls, event, entry):
        event["updated_sequence"] = entry["sequence"]
        event["recorded_source"] = deepcopy(entry["source"])
        event["last_observed_sequence"] = entry["sequence"]
        start, end = event["start"], event["end"]
        event["calibration_version"] = end["calibration_version"]
        if event["kind"] == "translation":
            event["net_displacement_mm"] = hypot(*(b - a for a, b in zip(cls._center_in_frame(start, end), end["center_mm"])))
        else:
            event["rotation_deg_estimate"] = end["unwrapped_axis_deg"] - start["unwrapped_axis_deg"]

    def _interrupt(self, unit_id, entry, reason, *, rotation_only=False):
        state = self._units.get(unit_id) if rotation_only else self._units.pop(unit_id, None)
        updates = []
        if state is not None:
            for kind in (("rotation",) if rotation_only else ("translation", "rotation")):
                event = state[kind]["event"]
                if event is not None:
                    event.update(status="interrupted", end=deepcopy(state["previous"]),
                                 interruption_reason=reason, interrupted_source=deepcopy(entry["source"]))
                    self._touch(event, entry)
                    event["last_observed_sequence"] = state["previous"]["sequence"]
                    updates.append(deepcopy(event))
        return updates

    def interrupt_all(self, entry, reason):
        updates = []
        for unit_id in list(self._units):
            updates.extend(self._interrupt(unit_id, entry, reason))
        return updates

    def interrupt_unit(self, unit_id, entry, reason):
        updates = self._interrupt(unit_id, entry, reason)
        self._seen.pop(unit_id, None)
        return updates

    def observe(self, entry, *, source_to_plane=None, frame_score=None):
        if entry["kind"] not in ("registration", "observation", "recalibration", "manual_recovery", "reviewed_recovery", "automatic_recovery"):
            return []
        stamp, frame = entry["observation_timestamp_seconds"], entry["observation_frame_index"]
        if isinstance(stamp, bool) or not isinstance(stamp, (int, float)) or not isfinite(stamp) or stamp < 0:
            raise ValueError("Motion observations require finite non-negative source seconds")
        version = entry["calibration_version"]
        matrix = inverse = None
        if source_to_plane is not None:
            matrix = np.asarray(source_to_plane, dtype=float)
            if matrix.shape != (3, 3) or not np.isfinite(matrix).all():
                raise ValueError("Motion source mapping must be a finite 3x3 matrix")
            inverse = np.linalg.inv(matrix)
        updates = []
        for unit_id, unit in entry["units"].items():
            seen = self._seen.get(unit_id)
            if seen is not None and (version < seen[0] or frame < seen[1] or stamp < seen[2]
                                     or (version == seen[0] and frame == seen[1])):
                continue
            self._seen[unit_id] = (version, frame, stamp)
            if not unit.get("active", True):
                reason = "removed"
            elif unit.get("tracking_status") == "failed":
                reason = "tracking_failure"
            elif unit.get("visibility") is False:
                reason = "mask_missing"
            elif unit.get("position_status") != "available" or unit.get("tracking_status") not in (None, "tracking"):
                reason = "geometry_unavailable"
            else:
                reason = None
            pose = None if reason else self._pose(unit, entry, matrix, inverse)
            if pose is None:
                updates.extend(self._interrupt(unit_id, entry, reason or "geometry_unavailable"))
                continue
            state = self._units.get(unit_id)
            axis_swapped = False
            if state is not None:
                previous = state["previous"]
                compatible = self._compatible(previous, pose)
                if version != previous["calibration_version"]:
                    if not compatible:
                        updates.extend(self._interrupt(unit_id, entry, "recalibration"))
                        state = None
                    elif frame <= previous["frame_index"]:
                        continue
                    elif previous["axis_period_deg"] == 180:
                        lengths = np.linalg.norm(self._projected_edges(previous, pose), axis=1)
                        axis_swapped = int(np.argmax(lengths)) != previous["axis_edge_index"]
            if state is not None and compatible:
                # The same physical tray keeps its symmetry even when a new
                # calibration changes its apparent edge-length ratio.
                pose["axis_period_deg"] = state["previous"]["axis_period_deg"]
                pose["axis_deg"] = self._axis_in_frame(pose, pose)
            if state is not None and state["previous"]["axis_period_deg"] != pose["axis_period_deg"]:
                updates.extend(self._interrupt(unit_id, entry, "geometry_basis_changed"))
                state = None
            if state is None:
                self._units[unit_id] = {"previous": pose, "translation": {"anchor": pose, "event": None},
                                        "rotation": {"anchor": pose, "event": None}}
                continue
            previous = state["previous"]
            period = pose["axis_period_deg"]
            if axis_swapped:
                # The calibration changed which edge is the long axis of the old pose.
                # Do not connect rotation evidence across that change in axis identity.
                updates.extend(self._interrupt(unit_id, entry, "recalibration_axis_changed", rotation_only=True))
                pose["unwrapped_axis_deg"] = pose["axis_deg"]
                state["rotation"] = {"anchor": pose, "event": None}
            else:
                delta = (pose["axis_deg"] - self._axis_in_frame(previous, pose) + period / 2) % period - period / 2
                pose["unwrapped_axis_deg"] = previous["unwrapped_axis_deg"] + delta
            for kind in ("translation", "rotation"):
                event = self._advance(unit_id, kind, state[kind], previous, pose, entry, frame_score)
                if event is not None:
                    updates.append(event)
            state["previous"] = pose
        return updates


    def _advance(self, unit_id, kind, channel, previous, pose, entry, frame_score):
        anchor = channel["anchor"]
        if kind == "translation":
            change = hypot(*(b - a for a, b in zip(self._center_in_frame(anchor, pose), pose["center_mm"])))
            tolerance = self.position_tolerance_mm
        else:
            change = abs(pose["unwrapped_axis_deg"] - anchor["unwrapped_axis_deg"])
            tolerance = self.rotation_tolerance_deg
        event = channel["event"]
        if change > tolerance + _EPSILON:
            if event is None:
                self._next_id += 1
                event = {"event_id": f"E{self._next_id}", "unit_id": unit_id, "kind": kind,
                         "status": "ongoing", "calibration_version": pose["calibration_version"],
                         "start": deepcopy(previous), "end": deepcopy(pose),
                         "detected_source": deepcopy(pose["source"]), "confirmed_source": None,
                         "settle_seconds": self.settle_seconds, "tolerance": tolerance,
                         "estimated": True, "start_estimate": "previous_valid_observation"}
                if self._compatible(previous, pose):
                    event["coordinate_basis"] = SOURCE_COORDINATE_BASIS
                if kind == "rotation":
                    event.update(orientation_basis="unoriented_tray_axis", axis_period_deg=pose["axis_period_deg"])
                channel["event"] = event
            event["end"] = deepcopy(pose)
            channel["anchor"] = pose
        elif event is not None and pose["timestamp_seconds"] - anchor["timestamp_seconds"] + _EPSILON >= self.settle_seconds:
            event["end"] = deepcopy(anchor)
            event.update(status="completed", confirmed_source=deepcopy(pose["source"]),
                         confirmed_sequence=entry["sequence"])
            channel["event"] = None
            channel["anchor"] = pose
        if event is not None:
            self._touch(event, entry)
            return deepcopy(event)
        return None
