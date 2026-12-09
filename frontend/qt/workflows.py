"""Qt adapters for existing live maintenance commands and read-only replay."""
import math

import cv2
import numpy as np
from PIL import Image, ImageDraw
from PySide6.QtCore import QObject, Property, Signal, Slot
from frontend.presentation import can_recover_unit

from components.homography import transform_points
from components.homography.geometry import order_corners
from .board import draw_terrain_prompt, ui_font, unit_list_side
from .profile_form import catalog_rows
from .replay_view import ReplayView, step_summary_text
from .terrain_view import terrain_row


class Workflows(QObject):
    changed = Signal()
    recoveryRowsChanged = Signal()
    replayStepsChanged = Signal()
    terrainRowsChanged = Signal()
    terrainLoaded = Signal()
    formRequested = Signal()
    profileLoaded = Signal()

    def __init__(self, bridge):
        super().__init__(bridge)
        self.bridge, self.match = bridge, bridge.match
        self.mode = "live"
        self.points = []
        self.terrain_tool = "Polygon"
        self._terrain_form = None
        self.recovery_tool = "Points"
        self.recovery_vertices = []
        self._recovery_target = ""
        self._recovery_hover = False
        self._recovery_rows = []
        self._replay_steps = []
        self._replay_steps_key = None
        self._terrain_rows = []
        self._selected_terrain_id = ""
        self._terrain_info_open = False
        self._terrain_card_anchor = (0.35, 0.5)
        self._reference = None
        self._fields = []
        self._form_kind = self._unit_id = ""
        self._profile_open = False
        self._form_error = ""
        self._debug_note = ""
        self._data = dict(
            kind="live", rows=[], note="", busy=False, review=False,
            reviewUnitId="", targetUnitId="", hasCandidate=False, canConfirmTarget=False,
            tool="Points", quadVertices=[],
            candidateGeneration=0, candidateTime="—", pointCount=0,
            terrainTool="Polygon", canUseTerrainSam=False, canFinishTerrain=False,
            terrainPromptCount=0, terrainSamHint="", terrainNote="",
            step=0, steps=0, calibrationPending=False,
            profileOpen=False, profileUnitId="",
            selectedTerrainId="", terrainInfoOpen=False, selectedTerrain={},
            terrainCenterX=0.5, terrainCenterY=0.5, terrainCardX=0.35, terrainCardY=0.5,
            replayInfo=dict(stepText="", stepLabel="", stepUnit="", stepKind="", stepSide="",
                            stepSummary="", endTime="—", firstTime="—", lastTime="—",
                            observedTime="—", recordedTime="—",
                            calibrationVersion="—", unavailable="", unavailableCount=0,
                            backgroundNote="", boardDimensions="",
                            loading=False, error="", hasIndex=False),
        )
        self.replay_view = ReplayView()

    @Property("QVariantMap", notify=changed)
    def state(self):
        return self._data

    @Property("QVariantList", notify=recoveryRowsChanged)
    def recoveryRows(self):
        return self._recovery_rows

    @Property("QVariantList", notify=replayStepsChanged)
    def replaySteps(self):
        return self._replay_steps

    @Property("QVariantList", notify=terrainRowsChanged)
    def terrainRows(self):
        return self._terrain_rows

    @property
    def selected_terrain_id(self):
        return self._selected_terrain_id

    @Property("QVariantList", notify=changed)
    def fields(self):
        return self._fields

    @Property(str, notify=changed)
    def formTitle(self):
        return f"Unit information · {self._unit_id}" if self._form_kind == "profile" else "Terrain information"

    @Property(str, notify=changed)
    def formError(self):
        return self._form_error

    @Slot()
    def clearFormError(self):
        if self._form_error:
            self._form_error = ""
            self.changed.emit()

    def kind(self, state):
        return "recovery" if state.recovery["active"] else "replay" if self.match.replay.active else self.mode

    @staticmethod
    def _build_fields(rows):
        return [
            dict(
                key=key,
                label=label,
                kind=field_kind,
                value=(
                    bool(value) if field_kind == "bool"
                    else list(value) if field_kind == "stats"
                    else (", ".join(value) if isinstance(value, (tuple, list)) else str(value or "")) if field_kind == "rules"
                    else ("" if value is None else str(value))
                ),
                options=[opt[0] for opt in options] if options else [],
                optionLabels=[opt[1] for opt in options] if options else [],
            )
            for key, label, value, field_kind, options in rows
        ]

    def _load_profile(self, state, uid):
        unit = state.units.units.get(uid)
        if unit is None:
            return False
        catalog = state.units.types[unit["type_id"]]
        values = {**catalog.get("attributes", {}), **unit["attributes"]}
        summary, reference = catalog_rows(state.units, catalog, values)
        self._unit_id, self._reference, self._form_kind = uid, state.source_ref, "profile"
        self._fields = self._build_fields(summary + [
            ("speed_in", "Speed (inches)", values.get("speed_in"), "number", None),
            ("height", "Rule height", values.get("height"), "number", None),
            ("side", "Side / army", values.get("side"), "side", None),
            ("unit_kind", "Unit kind", values.get("unit_kind"), "choice",
             [("", "Unknown / Unset"), ("ordinary", "Ordinary"),
              ("war_engine", "War Engine"), ("individual", "Individual")]),
            ("special_rules", "Special rules (comma separated)", values.get("special_rules"), "rules", None),
            ("engaged", "Currently engaged", values.get("engaged"), "bool", None),
            ("wavering", "Currently wavering", values.get("wavering"), "bool", None),
        ] + reference)
        self.profileLoaded.emit()
        return True

    @Slot()
    def closeProfile(self):
        if self._profile_open or self._form_error:
            self._profile_open = False
            self._form_error = ""
            self.refresh()

    @staticmethod
    def _place_terrain_card(cx, cy):
        card_x = cx - 0.16 if cx > 0.30 else cx + 0.16
        return (float(np.clip(card_x, 0.12, 0.88)), float(np.clip(cy, 0.14, 0.86)))

    def publish(self, state, calibration):
        recovery, replay = state.recovery, self.match.replay
        if self.mode == "recalibrate" and calibration is None:
            self.mode, self.points = "live", []
        if not state.registration_editable:
            if self.mode == "terrain":
                self.mode, self.points, self._form_error = "live", [], ""
                self._terrain_form = None
            self._selected_terrain_id = ""
            self._terrain_info_open = False
        kind = self.kind(state)
        if kind != "recovery":
            self.recovery_vertices.clear()
            self._recovery_hover = False
            self._recovery_target = ""
        if self._profile_open:
            uid = self.bridge.live.unit_id
            if state.stage != "playback" or kind != "live" or not uid or uid not in state.units.units:
                self._profile_open = False
            elif uid != self._unit_id:
                self._form_error = ""
                self._load_profile(state, uid)

        terrain_rows = (
            [terrain_row(state, item) for item in state.rules.terrain]
            if state.stage == "register" and state.board.homography is not None else []
        )
        if terrain_rows != self._terrain_rows:
            self._terrain_rows = terrain_rows
            self.terrainRowsChanged.emit()
        selected_terrain = next((row for row in terrain_rows if row["id"] == self._selected_terrain_id), None)
        if self._selected_terrain_id and selected_terrain is None:
            self._selected_terrain_id = ""
            self._terrain_info_open = False

        labels = list(recovery["labels"])
        if self._recovery_target and self._recovery_target not in labels:
            self._recovery_target = ""
        target_uid = self._recovery_target or (labels[0] if len(labels) == 1 else "")
        rows = []
        for uid in labels:
            unit = state.units.units[uid]
            catalog = state.units.types[unit["type_id"]]
            tracking = state.tracking.get(uid)
            status = ("review" if uid == recovery["review_unit_id"] or
                      (tracking is not None and tracking.recovery_phase == "review")
                      else "failed" if (tracking is not None and tracking.status == "failed")
                      else "active")
            rows.append(dict(
                id=uid,
                side=catalog.get("list_id", "A"),
                name=catalog.get("unit_name") or catalog.get("name") or catalog.get("classification") or unit["type_id"],
                subtitle=catalog.get("classification") or catalog.get("formation") or "",
                status=status,
            ))
        if rows != self._recovery_rows:
            self._recovery_rows = rows
            self.recoveryRowsChanged.emit()

        replay_steps_key = (
            (replay.epoch, replay.steps,
             tuple((uid, unit_list_side(state, uid, default="")) for uid in state.units.units))
            if kind == "replay" else None
        )
        if replay_steps_key != self._replay_steps_key:
            self._replay_steps_key = replay_steps_key
            timeline = []
            if kind == "replay" and replay.steps:
                for idx, entry in enumerate(replay.steps):
                    u_id = entry.get("unit_id") or ""
                    u_side = unit_list_side(state, u_id, default="")
                    timeline.append(dict(
                        index=idx,
                        kind=entry["kind"],
                        label=entry["label"],
                        unit=u_id,
                        side=u_side,
                        time=f"{entry['end_timestamp_seconds']:.1f}s",
                        summary=step_summary_text(entry),
                    ))
            if timeline != self._replay_steps:
                self._replay_steps = timeline
                self.replayStepsChanged.emit()

        note = recovery["note"] if kind == "recovery" else replay.error if kind == "replay" else self.bridge.display_note(state)
        if kind == "debug":
            note = self._debug_note
        scene = replay.scene
        step = replay.steps[replay.selected] if replay.steps else None
        unavailable = []
        observed_time = recorded_time = calib_ver = dimensions = bg_note = "—"
        if scene is not None and scene["step"] == step:
            obs = scene["display_observation"]
            stamp = lambda value: "unknown" if value is None else f"{value:.2f}s"
            observed_time = stamp(obs.get("observation_timestamp_seconds"))
            recorded_time = stamp(obs.get("timestamp_seconds"))
            calib_ver = f"v{scene['calibration']['version']}"
            dims = scene["board_size_mm"]
            dimensions = f"{dims[0]:g} × {dims[1]:g} mm"
            bg_note = scene.get("background_note", "")
            for uid, unit in scene["units"].items():
                corners = unit.get("corners_mm")
                try:
                    pts = np.asarray(corners, dtype=float) if corners is not None else np.empty((0, 2))
                except (TypeError, ValueError):
                    pts = np.empty((0, 2))
                if not (unit.get("active", True) and unit.get("position_status") == "available"
                        and pts.shape == (4, 2) and np.isfinite(pts).all()):
                    reason = "inactive" if not unit.get("active", True) else "unavailable"
                    unavailable.append(f"{uid} ({reason})")
        else:
            dimensions = ""
            bg_note = ""

        step_unit = (step.get("unit_id") or "") if step else ""
        step_side = ""
        if step_unit and step_unit in state.units.units:
            step_type = state.units.units[step_unit]["type_id"]
            step_side = state.units.types.get(step_type, {}).get("list_id", "")
        step_summary = step_summary_text(step)

        replay_info = dict(
            stepText=(f"Step {replay.selected} / {len(replay.steps) - 1}" if replay.steps
                      else "Loading history…" if replay.loading else "No steps"),
            stepLabel=step["label"] if step else "",
            stepUnit=step_unit,
            stepKind=step["kind"] if step else "",
            stepSide=step_side,
            stepSummary=step_summary,
            endTime=f"{step['end_timestamp_seconds']:.2f}s" if step else "—",
            firstTime=f"{replay.steps[0]['end_timestamp_seconds']:.1f}s" if replay.steps else "—",
            lastTime=f"{replay.steps[-1]['end_timestamp_seconds']:.1f}s" if replay.steps else "—",
            observedTime=observed_time,
            recordedTime=recorded_time,
            calibrationVersion=calib_ver,
            unavailable=", ".join(unavailable),
            unavailableCount=len(unavailable),
            backgroundNote=bg_note,
            boardDimensions=dimensions,
            loading=replay.loading,
            hasIndex=replay.has_index,
            error=replay.error or "",
        )
        if kind == "replay" and step is not None:
            note = f"Step {replay.selected}: {step['label']} | " + (note or "")

        candidate = recovery["preview"]
        has_candidate = bool(candidate is not None and candidate["prediction"]["masks"][0].any())
        busy = recovery["busy"] or recovery["committing"]
        review = recovery["review_unit_id"] is not None
        draft = state.terrain_prompt
        sam_hint = ("Click prompt is unavailable after a model error." if state.model_failed
                    else "Waiting for SAM3 to prepare the first frame." if not state.startup_ready
                    else "Click to include or exclude terrain with SAM3.")
        terrain_note = "Left click adds vertices. Right click undoes the last vertex."
        if self.terrain_tool == "Click prompt":
            terrain_note = draft.error or ("Segmenting terrain…" if draft.busy else
                "Left click adds a positive point. Right click adds a negative point.")
            if not draft.can_use_sam:
                terrain_note = sam_hint
        view = dict(
            kind=kind,
            rows=rows,
            note=note,
            busy=busy,
            review=review,
            reviewUnitId=recovery["review_unit_id"] or "",
            targetUnitId=target_uid,
            hasCandidate=has_candidate,
            canConfirmTarget=bool(has_candidate and not review and target_uid and not busy),
            tool=self.recovery_tool,
            quadVertices=self.recovery_vertices.copy(),
            candidateGeneration=recovery["candidate_generation"],
            candidateTime=(f"{candidate['metadata']['timestamp_seconds']:.2f}s" if candidate else "—"),
            pointCount=len(self.points),
            terrainTool=self.terrain_tool,
            canUseTerrainSam=draft.can_use_sam,
            canFinishTerrain=self._terrain_can_finish(state),
            terrainPromptCount=len(draft.points),
            terrainSamHint=sam_hint,
            terrainNote=terrain_note,
            step=replay.selected,
            steps=len(replay.steps),
            calibrationPending=bool(calibration and (calibration["pending"] or calibration["draft"])),
            profileOpen=self._profile_open,
            profileUnitId=self._unit_id,
            selectedTerrainId=self._selected_terrain_id,
            terrainInfoOpen=self._terrain_info_open,
            selectedTerrain=selected_terrain or {},
            terrainCenterX=selected_terrain["centerX"] if selected_terrain else 0.5,
            terrainCenterY=selected_terrain["centerY"] if selected_terrain else 0.5,
            terrainCardX=float(self._terrain_card_anchor[0]),
            terrainCardY=float(self._terrain_card_anchor[1]),
            replayInfo=replay_info,
        )
        if kind != "replay" or view != self._data:
            self._data = view
            self.changed.emit()

    def refresh(self, receipt=None, *, feedback=None):
        return self.bridge.refresh_view(receipt, feedback=feedback)

    @Slot(str)
    @Slot(str, str)
    def open(self, tool, unit_id=""):
        if self.bridge.closed:
            return
        if self.bridge.offline:
            if tool == "replay":
                if self.match.playing:
                    self.match.pause()
                self.bridge.live.done()
                self.refresh(self.match.replay.open())
            return
        state = self.match.snapshot()
        if tool == "terrain":
            if not state.registration_editable or state.board.homography is None:
                return
            self.bridge.clear_registration_vertices()
            self.match.scene.terrain_clear_prompt()
            self.mode, self.points, self._reference = "terrain", [], state.source_ref
            self.terrain_tool, self._terrain_form = "Polygon", None
            self._form_error = ""
            self.refresh()
            return
        if state.stage != "playback" or state.recovery["committing"]:
            return
        if tool in ("recover", "correct") and (state.tracker_name != "edgetam" or not state.tracker_initialized
                                                or state.model_failed):
            return
        if unit_id and (tool != "recover" or self.kind(state) != "live" or not can_recover_unit(state, unit_id)):
            return
        if self.mode == "debug":
            return
        if tool == "debug":
            if self.kind(state) != "live":
                return
            receipt = self.match.pause_debug()
            if receipt.status == "accepted":
                self.bridge.live.done()
                self.mode = "debug"
                self._debug_note = "Video paused. Save the current frame, masks, trays and tracking state."
            self.refresh(receipt)
            return
        if tool == "profile":
            uid = self.bridge.live.unit_id
            if uid is None or uid not in state.units.units:
                return
            self._profile_open = True
            self._form_error = ""
            self._load_profile(state, uid)
            self.refresh()
            return
        if self.mode == "recalibrate":
            self.match.calibration.cancel_recalibration()
        self.match.recovery.cancel()
        self.match.replay.clear()
        self.bridge.live.done()
        self.mode, self.points = "live", []
        if tool in ("correct", "recover"):
            uid = self.bridge.live.unit_id if tool == "correct" else (unit_id or None)
            self.recovery_tool = "Points"
            self.recovery_vertices.clear()
            self._recovery_hover = False
            self._recovery_target = uid or ""
            manual = tool == "correct" or (uid in state.tracking and state.tracking[uid].manual_recovery_required)
            receipt = self.match.recovery.open(uid, manual=manual)
            self.refresh(receipt)
        elif tool == "recalibrate":
            receipt = self.match.calibration.begin_recalibration()
            if receipt.status != "rejected":
                self.mode = "recalibrate"
            self.refresh(receipt)
        elif tool == "replay":
            self.refresh(self.match.replay.open())

    def show_form(self, kind, rows):
        self._form_kind = kind
        self._form_error = ""
        self._fields = self._build_fields(rows)
        self.changed.emit()
        self.formRequested.emit()

    @Slot("QVariantList", result=bool)
    def saveForm(self, rows):
        values = {}
        try:
            for row in rows:
                if row["kind"] in ("readonly", "stats"):
                    continue
                value = row["value"]
                if row["kind"] == "number":
                    value = None if str(value).strip() == "" else float(value)
                    if value is not None and (not math.isfinite(value) or value < 0):
                        raise ValueError("Enter finite, non-negative numbers, or leave unknown values empty.")
                elif row["kind"] == "rules":
                    value = [part.strip() for part in str(value).split(",") if part.strip()]
                elif row["kind"] == "choice":
                    value = str(value).strip() or None
                elif row["kind"] != "bool":
                    value = str(value).strip() or None
                values[row["key"]] = value
        except ValueError as error:
            self._form_error = str(error)
            self.changed.emit()
            return False

        feedback = None
        if self._form_kind == "profile":
            receipt = self.match.scene_editing.update_unit_profile(self._unit_id, values, self._reference)
        else:
            if self._terrain_form is None:
                self._form_error = "The terrain draft expired. Finish a new draft."
                self.changed.emit()
                return False
            vertices, reference = self._terrain_form
            receipt = self.match.scene_editing.add_terrain(vertices, values, reference)
            if receipt.status != "rejected":
                if self.terrain_tool == "Click prompt":
                    self.match.scene.terrain_clear_prompt()
                else:
                    self.points = []
                self._terrain_form = None
                state = self.match.snapshot()
                self._reference = state.source_ref
                feedback = f"Terrain saved ({len(state.rules.terrain)} total)."

        if receipt.status == "rejected":
            self._form_error = receipt.reason
            self.changed.emit()
            return False

        self._form_error = ""
        if self._form_kind == "profile" and self._profile_open:
            self._load_profile(self.match.snapshot(), self._unit_id)
        return self.refresh(receipt, feedback=feedback)

    @Slot(str)
    def setTerrainTool(self, tool):
        if self.mode != "terrain" or tool == self.terrain_tool or tool not in ("Polygon", "Click prompt"):
            return
        state = self.match.snapshot()
        if not state.registration_editable or (tool == "Click prompt" and not state.terrain_prompt.can_use_sam):
            return
        self.match.scene.terrain_clear_prompt()
        self.terrain_tool, self._terrain_form = tool, None
        self.refresh()

    def terrain_point_count(self, state):
        return len(state.terrain_prompt.points) if self.terrain_tool == "Click prompt" else len(self.points)

    def undo_terrain_point(self, state):
        if not state.registration_editable:
            return
        if self.terrain_tool == "Click prompt":
            if state.terrain_prompt.points:
                self.refresh(self.match.scene.terrain_undo_point(state.source_ref))
        elif self.points:
            self.points.pop()
            self.refresh()

    @Slot()
    def clearTerrainPrompt(self):
        if self.mode == "terrain" and self.terrain_tool == "Click prompt":
            self._terrain_form = None
            self.refresh(self.match.scene.terrain_clear_prompt())

    def leave_terrain(self):
        if self.mode == "terrain":
            self.match.scene.terrain_clear_prompt()
            self.mode, self.points, self._terrain_form = "live", [], None

    def _terrain_can_finish(self, state):
        if self.mode != "terrain" or not state.registration_editable:
            return False
        if self.terrain_tool == "Polygon":
            return len(self.points) >= 3
        draft = state.terrain_prompt
        return (draft.can_use_sam and draft.reference == state.source_ref and draft.source_vertices is not None
                and draft.result_revision == draft.prompt_revision)

    @Slot()
    def finishTerrain(self):
        state = self.match.snapshot()
        if not self._terrain_can_finish(state):
            return
        if self.terrain_tool == "Click prompt":
            draft = state.terrain_prompt
            self._terrain_form = draft.source_vertices, draft.reference
        else:
            self._terrain_form = tuple(map(tuple, self.points)), self._reference
        self.show_form("terrain", [
            ("label", "Label", "Terrain", "text", None),
            ("kind", "Terrain kind", "blocking", "choice",
             [("blocking", "Blocking"), ("difficult", "Difficult"), ("obstacle", "Obstacle"),
              ("hill", "Hill"), ("decorative", "Decorative")]),
            ("height", "Rule height (optional)", None, "number", None),
        ])

    @Slot(int)
    def selectReplayStep(self, index):
        if self.bridge.closed:
            return
        if self.match.replay.active:
            self.refresh(self.match.replay.select(int(index)))

    @Slot(str)
    @Slot(str, bool)
    @Slot(str, bool, float, float)
    def selectTerrain(self, terrain_id, open_info=False, anchor_x=-1.0, anchor_y=-1.0):
        if self.bridge.closed:
            return
        state = self.match.snapshot()
        if not state.registration_editable:
            return
        item = next((t for t in state.rules.terrain if t.get("terrain_id") == terrain_id), None)
        if item is None:
            return
        row = terrain_row(state, item)
        self._selected_terrain_id = terrain_id
        if open_info:
            self._terrain_info_open = True
        cx = row["centerX"] if anchor_x < 0 else float(np.clip(anchor_x, 0.02, 0.98))
        cy = row["centerY"] if anchor_y < 0 else float(np.clip(anchor_y, 0.02, 0.98))
        self._terrain_card_anchor = self._place_terrain_card(cx, cy)
        self._form_error = ""
        self.refresh()
        self.terrainLoaded.emit()

    @Slot()
    @Slot(str)
    def openTerrainInfo(self, terrain_id=""):
        if self.bridge.closed:
            return
        state = self.match.snapshot()
        if not state.registration_editable:
            return
        tid = terrain_id or self._selected_terrain_id
        if not tid:
            return
        if not any(t.get("terrain_id") == tid for t in state.rules.terrain):
            return
        if tid != self._selected_terrain_id:
            self.selectTerrain(tid, True)
            return
        self._terrain_info_open = not self._terrain_info_open if not terrain_id else True
        self._form_error = ""
        self.refresh()
        if self._terrain_info_open:
            self.terrainLoaded.emit()

    @Slot()
    def closeTerrainInfo(self):
        if self.bridge.closed:
            return
        changed = False
        if self.mode == "terrain":
            if self._selected_terrain_id or self._terrain_info_open or self._form_error:
                self._selected_terrain_id = ""
                self._terrain_info_open = False
                self._form_error = ""
                changed = True
        elif self._terrain_info_open or self._form_error:
            self._terrain_info_open = False
            self._form_error = ""
            changed = True
        if changed:
            self.refresh()

    def clear_terrain_selection(self):
        if self._selected_terrain_id or self._terrain_info_open or self._form_error:
            self._selected_terrain_id = ""
            self._terrain_info_open = False
            self._form_error = ""
            return True
        return False

    @Slot()
    def clearTerrainSelection(self):
        if self.clear_terrain_selection():
            self.refresh()

    @Slot(float, float)
    def moveTerrainCard(self, x, y):
        if not self.bridge.closed:
            self._terrain_card_anchor = (float(np.clip(x, 0.04, 0.96)), float(np.clip(y, 0.04, 0.96)))
            self.refresh()

    @Slot(str, str, str, str, result=bool)
    def saveTerrainEdit(self, terrain_id, label, kind, height_text):
        if self.bridge.closed:
            return False
        state = self.match.snapshot()
        try:
            clean_label = str(label or "").strip()
            if not clean_label:
                raise ValueError("Enter a terrain label.")
            clean_kind = str(kind or "").strip() or "blocking"
            values = {"label": clean_label, "kind": clean_kind}
            if clean_kind != "obstacle":
                raw_h = str(height_text if height_text is not None else "").strip()
                if raw_h == "":
                    values["height"] = None
                else:
                    h_val = float(raw_h)
                    if not math.isfinite(h_val) or h_val < 0:
                        raise ValueError("Enter a finite, non-negative height, or leave unknown values empty.")
                    values["height"] = h_val
        except ValueError as error:
            self._form_error = str(error)
            self.changed.emit()
            return False
        receipt = self.match.scene_editing.update_terrain(terrain_id, values, state.source_ref)
        if receipt.status == "rejected":
            self._form_error = receipt.reason
            self.changed.emit()
            return False
        self._form_error = ""
        self.refresh(receipt, feedback=f"Updated terrain {clean_label} ({terrain_id}).")
        self.terrainLoaded.emit()
        return True

    @Slot(str, result=bool)
    def deleteTerrain(self, terrain_id):
        if self.bridge.closed:
            return False
        state = self.match.snapshot()
        receipt = self.match.scene_editing.delete_terrain(terrain_id, state.source_ref)
        if receipt.status == "rejected":
            self._form_error = receipt.reason
            self.changed.emit()
            return False
        if self._selected_terrain_id == terrain_id:
            self._selected_terrain_id = ""
            self._terrain_info_open = False
        self._form_error = ""
        self.refresh(receipt, feedback=f"Removed terrain {terrain_id}.")
        return True

    @Slot(str)
    def action(self, action):
        if self.bridge.closed:
            return
        if self.bridge.offline:
            if action == "cancel":
                self.refresh(self.match.replay.clear())
                return
            if action not in ("refresh", "previous", "next"):
                return
        if self.mode == "debug":
            if action == "saveDebug":
                receipt = self.match.save_debug()
                if receipt.status == "accepted":
                    self._debug_note = f"Saved snapshot: {receipt.value}"
                self.refresh(receipt)
            elif action == "cancel":
                receipt = self.match.resume_debug()
                self.mode = "live"
                self.refresh(receipt)
            return
        if action == "undoTerrain":
            self.refresh(self.match.scene_editing.undo_terrain())
        elif action == "cancel":
            state = self.match.snapshot()
            if state.recovery["committing"]:
                return
            if state.registration_finishing:
                self.match.registration.cancel_finish()
            self.match.recovery.cancel()
            self.match.replay.clear()
            self.match.calibration.cancel_recalibration()
            self.leave_terrain()
            self.mode, self.points = "live", []
            self._selected_terrain_id = ""
            self._terrain_info_open = False
            self.recovery_vertices.clear()
            self._recovery_hover = False
            self._recovery_target = ""
            self._form_error = ""
            self.refresh()
        elif action == "clear":
            self.recovery_vertices.clear()
            self._recovery_hover = False
            self.refresh(self.match.recovery.clear_candidate())
        elif action == "correct":
            state = self.bridge.displayed_state
            self.refresh(self.match.recovery.bind(state.recovery["review_unit_id"], state.recovery["candidate_generation"]))
        elif action == "reject":
            self.recovery_vertices.clear()
            self._recovery_hover = False
            self.refresh(self.match.recovery.reject())
        elif action == "refresh":
            self.refresh(self.match.replay.refresh())
        elif action in ("previous", "next"):
            self.refresh(self.match.replay.navigate(-1 if action == "previous" else 1))

    @Slot(str)
    def setRecoveryTool(self, tool):
        if not self.bridge.closed and tool in ("Points", "Rectangle", "Quad"):
            if tool != self.recovery_tool:
                self.recovery_vertices.clear()
            self.recovery_tool = tool
            self.refresh()

    @Slot()
    def undoRecoveryVertex(self):
        if not self.bridge.closed and self.recovery_vertices:
            self.recovery_vertices.pop()
            self.refresh()

    @Slot(float, float, float, float)
    def drawRecoveryRectangle(self, x0, y0, x1, y1):
        if self.bridge.closed or self.recovery_tool != "Rectangle":
            return
        state = self.bridge.displayed_state or self.match.snapshot()
        if self.kind(state) != "recovery" or state.recovery["busy"] or state.recovery["committing"]:
            return
        width, height = self.bridge.display_size
        left, right = sorted((min(max(x0, 0), width - 1), min(max(x1, 0), width - 1)))
        top, bottom = sorted((min(max(y0, 0), height - 1), min(max(y1, 0), height - 1)))
        vertices = [[left, top], [right, top], [right, bottom], [left, bottom]]
        source = transform_points(vertices, state.board.homography["inverse_matrix"])
        receipt = self.match.recovery.manual_mask(source, state.source_ref)
        if receipt.status != "rejected":
            self.recovery_vertices.clear()
            self._recovery_hover = False
        self.refresh(receipt)

    @Slot()
    def confirmTarget(self):
        if self.bridge.closed:
            return
        state = self.match.snapshot()
        target = self._data.get("targetUnitId") or ""
        if self.kind(state) == "recovery" and target:
            self.refresh(self.match.recovery.bind(target, state.recovery["candidate_generation"]))

    @Slot(str)
    def selectCandidate(self, uid):
        if self.bridge.closed:
            return
        state = self.match.snapshot()
        rec = state.recovery
        if self.kind(state) != "recovery" or rec["busy"] or rec["committing"]:
            return
        preview = rec["preview"]
        has_candidate = preview is not None and preview["prediction"]["masks"][0].any()
        if has_candidate and rec["review_unit_id"] is None:
            self._recovery_hover = False
            self.refresh(self.match.recovery.bind(uid, rec["candidate_generation"]))
            return
        if uid != rec["review_unit_id"]:
            receipt = self.match.recovery.select_unit(uid)
            if receipt.status != "rejected":
                self._recovery_target = uid
                self.recovery_vertices.clear()
                self._recovery_hover = False
                self.refresh(receipt)
                return
        self._recovery_target = uid
        self.bridge.notice = (
            f"Reviewing {uid}: click Correct to confirm, No to search again, or redraw."
            if uid == rec["review_unit_id"]
            else f"Target {uid} selected. Use Points, Rectangle, or Four corners to draw a mask, then click or drag {uid} to confirm."
        )
        self.bridge.publish_local_change()

    @Slot(str, str, result=bool)
    def applyCalibration(self, width, depth):
        from application.contracts import CommandReceipt
        try:
            size = [float(width), float(depth)]
            if not all(math.isfinite(value) and value > 0 for value in size):
                raise ValueError("Enter positive, finite dimensions.")
            corners = order_corners(self.points)
        except ValueError as error:
            return self.refresh(CommandReceipt("rejected", str(error)))
        boundary = {"method": "manual", "estimated": False}
        receipt = self.match.calibration.apply_recalibration(corners, boundary, board_size_in=size)
        return self.refresh(receipt)

    def click(self, x, y, positive, state):
        kind = self.kind(state)
        if kind == "live":
            return False
        if kind == "recalibrate" and not self._data["calibrationPending"]:
            if positive and len(self.points) < 4:
                self.points.append([x, y])
            elif not positive and self.points:
                self.points.pop()
            self.refresh()
        elif kind in ("recovery", "terrain"):
            if kind == "terrain" and (not self.match.snapshot().registration_editable or state.board.homography is None):
                return True
            if kind == "recovery":
                if self.recovery_tool == "Quad":
                    if state.recovery["busy"] or state.recovery["committing"]:
                        return True
                    if not positive:
                        if self.recovery_vertices:
                            self.recovery_vertices.pop()
                            self.refresh()
                        else:
                            self.bridge.publish_local_change(notice="Right-click removes unfinished corners. Use Clear / Retry to clear the candidate.")
                        return True
                    vertices = [*self.recovery_vertices, [x, y]]
                    if len(vertices) == 4:
                        source = transform_points(vertices, state.board.homography["inverse_matrix"])
                        receipt = self.match.recovery.manual_mask(source, state.source_ref)
                        if receipt.status != "rejected":
                            self.recovery_vertices.clear()
                            self._recovery_hover = False
                        self.refresh(receipt)
                    else:
                        self.recovery_vertices = vertices
                        self.refresh()
                    return True
                if self.recovery_tool == "Rectangle":
                    if not positive:
                        self.bridge.publish_local_change(notice="Drag with the left button to draw a rectangle, or use Clear / Retry.")
                    return True
                source = transform_points([x, y], state.board.homography["inverse_matrix"])
                self.refresh(self.match.recovery.point(source, positive, state.source_ref))
            else:
                source = transform_points([x, y], state.board.homography["inverse_matrix"])
                if self.terrain_tool == "Click prompt":
                    self.refresh(self.match.scene.terrain_point(source, positive, state.source_ref))
                    return True
                if positive:
                    self.points.append(source.tolist())
                elif self.points:
                    self.points.pop()
                self.refresh()
        return True

    @staticmethod
    def _hits_candidate(candidate, x, y, pad=8):
        if candidate is None:
            return False
        mask = candidate["prediction"]["masks"][0]
        h, w = mask.shape[:2]
        if not (0 <= y < h and 0 <= x < w):
            return False
        ix, iy = int(x), int(y)
        if mask[iy, ix]:
            return True
        x0, x1 = max(0, ix - pad), min(w, ix + pad + 1)
        y0, y1 = max(0, iy - pad), min(h, iy + pad + 1)
        return bool(mask[y0:y1, x0:x1].any())

    @Slot(float, float)
    def hoverRecovery(self, x, y):
        state = self.bridge.displayed_state or self.match.snapshot()
        hit = self.kind(state) == "recovery" and self._hits_candidate(state.recovery["preview"], x, y)
        if hit != self._recovery_hover:
            self._recovery_hover = hit
            self.bridge.publish_local_change()

    @Slot()
    def clearRecoveryHover(self):
        if self._recovery_hover:
            self._recovery_hover = False
            self.bridge.publish_local_change()

    @Slot(str, float, float, int, int)
    def dropUnit(self, uid, x, y, revision, generation):
        self._recovery_hover = False
        state = self.bridge.displayed_state or self.match.snapshot()
        candidate = state.recovery["preview"]
        if self.kind(state) != "recovery" or candidate is None:
            self.bridge.publish_local_change(notice="Draw a candidate mask first, then click or drag the unit ID.")
            return
        if not self._hits_candidate(candidate, x, y):
            self.bridge.publish_local_change(notice="Drop the unit ID onto the yellow candidate mask, or click its card to confirm.")
            return
        self.refresh(self.match.recovery.bind(uid, generation))

    def interactive_key(self, state):
        kind = self.kind(state)
        if kind == "recovery":
            return (kind, state.recovery["preview_revision"], self._recovery_hover)
        if kind == "terrain" and self.terrain_tool == "Click prompt":
            draft = state.terrain_prompt
            return (kind, self.terrain_tool, draft.draft_id, draft.points, draft.result_revision)
        if kind in ("terrain", "recalibrate"):
            return (kind, tuple(map(tuple, self.points)), state.board.calibration_version)
        return None

    def has_interactive(self, state):
        kind = self.kind(state)
        if kind == "recovery":
            return state.recovery["preview"] is not None
        if kind == "terrain" and self.terrain_tool == "Click prompt":
            return bool(state.terrain_prompt.points)
        if kind in ("terrain", "recalibrate"):
            return bool(self.points)
        return False

    def draw_interactive(self, state, rgba):
        kind = self.kind(state)
        scale = max(1.0, rgba.shape[0] / 720.0)
        if kind == "terrain" and self.terrain_tool == "Click prompt":
            draw_terrain_prompt(rgba, state.terrain_prompt, scale)
            return
        if kind == "recovery" and state.recovery["preview"] is not None:
            mask = state.recovery["preview"]["prediction"]["masks"][0]
            if mask.shape == rgba.shape[:2]:
                ys = np.flatnonzero(mask.any(axis=1))
                xs = np.flatnonzero(mask.any(axis=0))
                if len(xs):
                    x0, y0, x1, y1 = int(xs[0]), int(ys[0]), int(xs[-1]) + 1, int(ys[-1]) + 1
                    sub = mask[y0:y1, x0:x1].astype(np.uint8)
                    fill = (120, 210, 90, 82) if self._recovery_hover else (64, 208, 250, 72)
                    stroke = (153, 211, 54, 255) if self._recovery_hover else (72, 224, 255, 255)
                    rgba[y0:y1, x0:x1][sub != 0] = fill
                    contours, _ = cv2.findContours(sub, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE, offset=(x0, y0))
                    cv2.drawContours(rgba, contours, -1, (26, 20, 12, 240), max(4, round(4.4 * scale)), cv2.LINE_AA)
                    cv2.drawContours(rgba, contours, -1, stroke, max(2, round(2.4 * scale)), cv2.LINE_AA)
        if self.points and kind in ("terrain", "recalibrate"):
            if kind == "terrain" and state.board.homography is None:
                return
            points = np.asarray(self.points) if kind == "recalibrate" else transform_points(self.points, state.board.homography["matrix"])
            points = np.rint(points).astype(np.int32)
            line_bgra = (150, 218, 100, 255) if kind == "terrain" else (255, 232, 76, 255)
            if kind == "terrain" and len(points) >= 3:
                cv2.fillPoly(rgba, [points], (130, 212, 92, 34))
                cv2.line(rgba, tuple(points[-1]), tuple(points[0]), (28, 22, 14, 150), max(3, round(3.0 * scale)), cv2.LINE_AA)
                cv2.line(rgba, tuple(points[-1]), tuple(points[0]), (150, 218, 100, 170), max(1, round(1.5 * scale)), cv2.LINE_AA)
            if len(points) >= 2:
                cv2.polylines(rgba, [points], False, (28, 22, 14, 235), max(4, round(4.4 * scale)), cv2.LINE_AA)
                cv2.polylines(rgba, [points], False, line_bgra, max(2, round(2.2 * scale)), cv2.LINE_AA)
            node_r = max(10, round(11.0 * scale))
            font = ui_font(max(13, round(14 * scale)), bold=True)
            height, width = rgba.shape[:2]
            for i, point in enumerate(points):
                px, py = int(point[0]), int(point[1])
                cv2.circle(rgba, (px, py), node_r + 2, (28, 22, 14, 245), -1, cv2.LINE_AA)
                cv2.circle(rgba, (px, py), node_r, line_bgra, -1, cv2.LINE_AA)
                label = str(i + 1)
                bbox = font.getbbox(label)
                tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
                x0 = max(0, px - node_r)
                y0 = max(0, py - node_r)
                x1 = min(width, x0 + node_r * 2)
                y1 = min(height, y0 + node_r * 2)
                if x1 > x0 and y1 > y0:
                    pil_roi = Image.fromarray(rgba[y0:y1, x0:x1], "RGBA")
                    ImageDraw.Draw(pil_roi).text(
                        ((x1 - x0 - tw) // 2 - bbox[0], (y1 - y0 - th) // 2 - bbox[1]),
                        label, font=font, fill=(28, 22, 14, 255),
                    )
                    rgba[y0:y1, x0:x1] = np.asarray(pil_roi)

    def render_video(self, state, frame):
        kind = self.kind(state)
        if kind == "replay":
            return self.replay_view.render(
                state, self.match.replay, frame,
                show_trays=bool(self.bridge.show_trays), show_labels=bool(self.bridge.show_labels),
            )
        if kind == "recalibrate":
            return state.source_image
        return frame
