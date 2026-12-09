"""Scene mutations and their history/geometry invalidation."""
from copy import deepcopy
from .contracts import command, CommandReceipt
import numpy as np
from components.homography import transform_points
from components.game_rules.scene import validate_scene, validate_unit_profile
from components.tracking.status import UnitTracking, withhold_objects

class SceneEditing:
    def __init__(self, session, geometry, replay):
        self._session, self.geometry = session, geometry
        self._data = session.data
        self._replay = replay

    def changed(self, *, refresh_inputs=True):
        self._session.trays.invalidate()
        if refresh_inputs and self._session.registration_locked:
            self._data.record_history(kind="manual_state", source=self._session.source.metadata())
        self._session.mark_changed()
        self.geometry.invalidate()

    def validate(self, reference):
        self._session.require_registration_idle()
        if (self._session.closed or reference.generation != self._session.generation or
                reference.calibration_version != self._data.board.calibration_version):
            raise ValueError("Scene edit belongs to an expired session or calibration.")

    @command
    def remove_unit(self, unit_id, reference):
        self._set_removed(unit_id, reference, removed=True)

    @command
    def restore_unit(self, unit_id, reference):
        self._set_removed(unit_id, reference, removed=False)

    def _set_removed(self, unit_id, reference, *, removed):
        self.validate(reference)
        session, data = self._session, self._data
        worker = session.worker
        request = worker.request or {}
        if (session.offline_sampling or self._replay.active or not session.registration_locked
                or not session.playback_started or session.pending_play or session.calibration.active
                or request.get("kind") == "recalibrate"):
            raise ValueError("Remove and Restore require an online Live match.")
        obj = data.units.object_for(unit_id)
        if obj is None:
            raise ValueError("Unit is no longer registered.")
        profile = data.unit_profile(unit_id)
        if (profile.get("removed") is True) == removed:
            raise ValueError("Unit is already removed." if removed else "Unit is already on the Live roster.")

        source = session.source.metadata()
        with worker.decision_lock:
            worker.target_revisions[unit_id] = worker.target_revisions.get(unit_id, 0) + 1
            if removed:
                session.automatic_recovery.retire_unit(unit_id)
                recovery = session.recovery
                in_flight = (request.get("recovery_object_id") == obj
                             and recovery.owns_candidate(request.get("recovery_candidate")))
                if in_flight or obj == recovery.pending_binding or unit_id in (recovery.manual_target, recovery.review_unit_id):
                    recovery.cancel(force=True)
            data.units.units[unit_id]["attributes"]["removed"] = removed
            state = data.tracking.setdefault(unit_id, UnitTracking())
            state.active = not (removed or profile.get("routed") is True)
            state.visibility = False
            state.disappeared_time = source["timestamp_seconds"] if state.active else None
            state.manual_recovery_required = state.active
            state.recovery_phase = "manual" if state.active else "idle"
            state.recovery_note = "Removed by operator" if removed else None
            state.last_accepted_position = state.recovery_update_error = None
            state.usable_streak = 0
            if state.active:
                state.status = "failed"
                state.recovery_note = "Restored; mark unit to recover"
                worker.missing_competitor_version += 1

        current = data.current
        prediction = current.prediction
        inactive = set(prediction.get("inactive_ids", ())) - {obj}
        unavailable = set(prediction.get("unavailable_ids", ())) - {obj}
        (unavailable if state.active else inactive).add(obj)
        current.prediction = withhold_objects(prediction, sorted(inactive), sorted(unavailable))
        current.overlay_epoch += 1
        session.invalidate_trays((obj,))
        data.rules.fronts.pop(obj, None)
        worker.facing_states.pop(obj, None)
        session._geometry_visible = session._visible_geometry_ids()
        self.geometry.invalidate()
        session.mark_changed()
        data.record_history(kind="manual_state", source=source)

    @command
    def update_unit_profile(self, unit_id, values, reference):
        self.validate(reference)
        unit = self._data.units.units.get(unit_id)
        if unit is None:
            raise ValueError("Unit is no longer registered.")
        fields = {"height", "speed_in", "side", "unit_kind", "special_rules", "engaged", "wavering"}
        if values.keys() - fields:
            raise ValueError("Unknown editable unit profile field.")
        candidate = deepcopy(values)
        validate_unit_profile(candidate, candidate, unit_id)
        unit["attributes"].update({key: candidate[key] for key in values})
        self.changed()
        return CommandReceipt("accepted")

    @command
    def set_front(self, unit_id, source_point, reference):
        self.validate(reference)
        if self._session.registration_locked:
            raise ValueError("Initial facing is locked. Reset registration to mark it again.")
        object_id = self._data.units.object_for(unit_id)
        if object_id is None:
            raise ValueError("Unit is no longer bound to a mask.")
        metadata = self._data.current.prediction_metadata
        if metadata is None or reference.frame_index != metadata["frame_index"]:
            raise ValueError("Facing input requires the displayed observation.")
        tray = self._data.current.prediction.get("trays", {}).get(object_id)
        if tray is None:
            raise ValueError("The selected tray is no longer available.")
        point_mm = transform_points(source_point, self._data.board.source_to_plane)
        self._data.rules.set_front(object_id, tray, point_mm, self._data.current.prediction_metadata["frame_index"],
                                  source_to_plane=self._data.board.source_to_plane)
        self.changed(refresh_inputs=False)
        return CommandReceipt("accepted")

    def _next_terrain_id(self):
        used = {item.get("terrain_id") for item in self._data.rules.terrain}
        index = 1
        while f"T{index}" in used:
            index += 1
        return f"T{index}"

    def _terrain_polygon_mm(self, item):
        if item.get("polygon_source") is not None and self._data.board.source_to_plane is not None:
            return transform_points(item["polygon_source"], self._data.board.source_to_plane).tolist()
        if item.get("polygon_image") is not None and self._data.board.image_to_plane is not None:
            return transform_points(item["polygon_image"], self._data.board.image_to_plane).tolist()
        raise ValueError("Confirm the table boundary before editing terrain.")

    @command
    def terrain_point(self, source_point, positive, reference):
        return self._session.terrain_prompt.point(source_point, positive, reference)

    @command
    def terrain_undo_point(self, reference):
        return self._session.terrain_prompt.undo(reference)

    @command
    def terrain_clear_prompt(self):
        self._session.terrain_prompt.clear()

    @command
    def add_terrain(self, source_vertices, values, reference):
        self.validate(reference)
        if self._data.board.homography is None or self._data.board.source_to_plane is None:
            raise ValueError("Confirm the table boundary before editing terrain.")
        if self._session.registration_locked:
            raise ValueError("Terrain is locked after registration is saved. Reset registration to edit it again.")
        source = np.asarray(source_vertices, dtype=float)
        if source.ndim != 2 or source.shape[1] != 2 or len(source) < 3 or not np.isfinite(source).all():
            raise ValueError("Terrain requires at least three finite source points.")
        terrain_id = self._next_terrain_id()
        vertices = transform_points(source, self._data.board.homography["matrix"]).tolist()
        if not isinstance(values.get("label"), str) or not values["label"].strip():
            raise ValueError("Enter a terrain label.")
        terrain = validate_scene({"ruleset": "kow4-mini", "board_size_mm": self._data.board.board_size_mm,
            "units": [], "terrain": [{**deepcopy(values), "label": values["label"].strip(), "terrain_id": terrain_id,
                "polygon_mm": transform_points(source, self._data.board.source_to_plane).tolist()}]})["terrain"][0]
        terrain.pop("polygon_mm")
        self._data.rules.terrain.append({**terrain, "terrain_id": terrain_id,
                                       "polygon_source": source.tolist(), "polygon_image": vertices})
        self.changed(refresh_inputs=False)
        return CommandReceipt("accepted", value=terrain_id)

    @command
    def update_terrain(self, terrain_id, values, reference):
        self.validate(reference)
        if self._data.board.homography is None or self._data.board.source_to_plane is None:
            raise ValueError("Confirm the table boundary before editing terrain.")
        if self._session.registration_locked:
            raise ValueError("Terrain is locked after registration is saved. Reset registration to edit it again.")
        target = next((item for item in self._data.rules.terrain if item.get("terrain_id") == terrain_id), None)
        if target is None:
            raise ValueError("Terrain is no longer registered.")
        label = values.get("label")
        if not isinstance(label, str) or not label.strip():
            raise ValueError("Enter a terrain label.")
        candidate = deepcopy(values)
        candidate["label"] = label.strip()
        validated = validate_scene({"ruleset": "kow4-mini", "board_size_mm": self._data.board.board_size_mm,
            "units": [], "terrain": [{**candidate, "terrain_id": terrain_id,
                "polygon_mm": self._terrain_polygon_mm(target)}]})["terrain"][0]
        target["label"] = validated["label"]
        target["kind"] = validated["kind"]
        target["height"] = validated["height"]
        self.changed(refresh_inputs=False)
        return CommandReceipt("accepted", value=terrain_id)

    @command
    def delete_terrain(self, terrain_id, reference):
        self.validate(reference)
        if self._session.registration_locked:
            raise ValueError("Terrain is locked after registration is saved. Reset registration to edit it again.")
        index = next((i for i, item in enumerate(self._data.rules.terrain) if item.get("terrain_id") == terrain_id), None)
        if index is None:
            raise ValueError("Terrain is no longer registered.")
        self._data.rules.terrain.pop(index)
        self.changed(refresh_inputs=False)
        return CommandReceipt("accepted", value=terrain_id)

    @command
    def undo_terrain(self):
        self._session.require_registration_idle()
        if self._session.closed:
            raise ValueError("Match is closed.")
        if self._session.registration_locked:
            raise ValueError("Terrain is locked after registration is saved. Reset registration to edit it again.")
        if self._data.rules.terrain:
            self._data.rules.terrain.pop()
            self.changed(refresh_inputs=False)
        return CommandReceipt("accepted")
