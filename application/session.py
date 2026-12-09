"""Source clock, one serial model queue and accepted observations/history."""
from copy import deepcopy
from math import isfinite
from pathlib import Path
import sys
from time import perf_counter
import cv2
import numpy as np
from components.video_io import VideoSource
from components.tracking.recovery import validate_overlap_limit
from components.tracking.status import validate_disappearance_seconds
from components.motion_history import MotionRecorder
from . import config
from .automatic_recovery import create_automatic_recovery
from .calibration import Calibration
from .recovery import Recovery
from .registration import Registration
from .terrain_prompt import TerrainPrompt
from .contracts import CommandReceipt
from .diagnostics import open_fault_log, close_fault_log, write_runtime_diagnostics
from .task_worker import TaskWorker
from .tray_worker import TrayWorker
from .tray_core_guard import TrayCoreLedger
from .static_unit_gate import StaticUnitLedger, validate_static_reuse_neighbor_mode

class MatchSession:
    def __init__(self, video, data, *, sample, model_id="facebook/sam3", device=None, start=0, seconds=None,
                 inference_fps=config.DEFAULT_INFERENCE_FPS, output_dir=None,
                 profile=False, timing_dir=None, tray_search=config.DEFAULT_TRAY_SEARCH, tracker=config.DEFAULT_TRACKER,
                 tracker_model=None, tracker_cache=None, offline_sampling=False, offline_resume_frame=None,
                 checkpoint_models=False, memory_gate_mode="nominal",
                 auto_recovery_overlap=config.AUTO_RECOVERY_OVERLAP_REJECT_RATIO,
                 auto_recovery_retry_delays=(), review_candidate_ttl=None, dormant_stop_propagation=False,
                 tray_core_guard_enabled=None, static_unit_reuse_enabled=None,
                 static_reuse_heartbeat_interval=config.STATIC_REUSE_HEARTBEAT_INTERVAL,
                 static_reuse_neighbor_mode=config.STATIC_REUSE_NEIGHBOR_MODE, profile_stages=False):
        self.automatic_recovery = create_automatic_recovery(self, auto_recovery_retry_delays, review_candidate_ttl,
                                                         dormant_stop_propagation=dormant_stop_propagation, tracker=tracker)
        self.experimental_recovery = self.automatic_recovery.policy is not None
        if seconds is not None and (seconds <= 0 or not np.isfinite(seconds)):
            raise ValueError("seconds must be positive")
        if inference_fps is not None and (inference_fps <= 0 or not np.isfinite(inference_fps)):
            raise ValueError("inference-fps must be positive")
        self.disappearance_seconds = validate_disappearance_seconds(config.TRACKING_DISAPPEARANCE_SECONDS)
        self.auto_recovery_overlap = validate_overlap_limit(auto_recovery_overlap)
        self.data = data
        self.offline_sampling = offline_sampling
        self.tray_core_guard = TrayCoreLedger()
        self.tray_core_guard_enabled = (config.EDGETAM_TRAY_CORE_GUARD_ENABLED and not offline_sampling
                                        if tray_core_guard_enabled is None else tray_core_guard_enabled)
        if static_unit_reuse_enabled is None:
            static_unit_reuse_enabled = (config.STATIC_UNIT_REUSE_ENABLED and not offline_sampling
                                         and tracker == "edgetam")
        if (static_unit_reuse_enabled or profile_stages) and tracker != "edgetam":
            raise ValueError("Static unit reuse and stage profiling require EdgeTAM")
        self.static_unit_reuse_enabled = static_unit_reuse_enabled
        self.static_reuse_heartbeat_interval = static_reuse_heartbeat_interval
        neighbor_mode = validate_static_reuse_neighbor_mode(static_reuse_neighbor_mode)
        self.static_units = (StaticUnitLedger(static_reuse_heartbeat_interval, neighbor_mode)
                             if static_unit_reuse_enabled else None)
        self.profile_stages = profile_stages
        self._offline_pending_frame = False
        self.data.rules.track_facing = config.FACING_TRACKING_ENABLED
        self.data.motion_recorder = MotionRecorder(**config.MOTION_PARAMETERS)
        self.output_dir = Path(output_dir) if output_dir is not None else config.DEFAULT_OUTPUT_DIR
        self._fault_file = open_fault_log(self.output_dir)
        self.worker = TaskWorker(model_id, device, profile=profile, timing_dir=timing_dir, tray_search=tray_search,
                                 tracker=tracker, tracker_model=tracker_model, tracker_cache=tracker_cache,
                                 memory_gate_mode=memory_gate_mode, auto_recovery_overlap=self.auto_recovery_overlap,
                                 recovery_policy=self.automatic_recovery.policy, dormant_stop_propagation=dormant_stop_propagation,
                                 dormant_snapshot=self.automatic_recovery.dormant_object_ids if dormant_stop_propagation else None,
                                 excluded_snapshot=self._operator_excluded_objects)
        if self.worker.timing_dir is not None and (offline_sampling or static_unit_reuse_enabled
                                                    or tray_core_guard_enabled is not None or profile_stages):
            self.worker.run_manifest.update(tray_core_guard=self._tray_core_enabled(),
                static_unit_reuse=static_unit_reuse_enabled,
                static_reuse_heartbeat_interval=static_reuse_heartbeat_interval,
                static_reuse_neighbor_mode=neighbor_mode, profile_stages=profile_stages)
            self.worker._publish_run()
        self.trays = TrayWorker(
            tray_search, self.worker.tray_stability,
            on_drop=self._retire_static_geometry if self.static_units is not None else None,
        )
        self.source = None
        try:
            if checkpoint_models:
                from .offline_checkpoint import pin_model_sources

                pin_model_sources(self.worker)
            self.worker.submit("load", generation=0)
            self.source = VideoSource(video)
            if offline_resume_frame is None:
                self.data.current.frame = self.source.read_at(start)
            elif not offline_sampling or not 0 <= offline_resume_frame < self.source.frame_count:
                raise ValueError("Invalid offline checkpoint source frame")
            else:
                self.data.current.frame = self.source.read_frame(offline_resume_frame)
        except Exception:
            if self.source is not None:
                self.source.close()
            self.worker.close()
            self.trays.close()
            close_fault_log(self._fault_file)
            raise
        self.initial_frame = self.data.current.frame
        self.registration_start_frame = self.source.frame_index
        self.data.board.source_size = self.data.current.frame.shape[1::-1]
        self.start = start
        self.playback_seconds = seconds
        self.end_index = self.source.frame_count - 1
        if seconds is not None:
            self.end_index = min(self.end_index, int((start + seconds) * self.source.fps) - 1)
        self.inference_fps = inference_fps
        self.load_progress = None
        self.pending_trays = set()
        self.tray_versions = {}
        self._geometry_visible = set()
        self.generation = 0
        self.needs_reset = False
        self.needs_load = False
        self.needs_prepare = offline_resume_frame is None
        self.startup_ready = False
        self.model_failed = self.closed = self.playing = False
        self.pending_play = False
        self.playback_started = False
        self.prediction_raw_frame = None
        self.presented_frame = None
        self.registration = Registration(self, sample)
        self.terrain_prompt = TerrainPrompt(self)
        self.deferred_registration = None
        self.calibration = Calibration(self, sample)
        self.recovery = Recovery(self, sample)
        self.next_inference_time = 0.0
        self.last_submitted_frame = -1
        self.retired_histories = []
        self._history_errors = ()
        self.configure_trays()
        self.note = "Loading SAM3 and preparing the first frame. Confirm the table boundary first."

    @property
    def registration_locked(self):
        return self.data.reference_folder is not None

    @property
    def registration_finishing(self):
        return self.deferred_registration is not None

    def require_registration_idle(self):
        if self.registration_finishing:
            raise ValueError("Registration is finishing. Cancel the pending action to resume editing.")

    @property
    def inference_interval(self):
        return 0.0 if self.inference_fps is None else 1 / self.inference_fps

    def install_registration(self, draft, folder):
        """Install a validated registration in the source and history lifecycle."""
        data, metadata = self.data, draft["metadata"]
        self.generation += 1
        self._clear_geometry_ledgers()
        self.automatic_recovery.invalidate("Registration archive loaded", reset=True)
        self.recovery.cancel(force=True)
        self.trays.invalidate()
        self.tray_versions.clear()
        old_source, self.source = self.source, draft["source"]
        old_source.close()
        self.start = metadata["frame_index"] / self.source.fps
        self.end_index = self.source.frame_count - 1
        if self.playback_seconds is not None:
            self.end_index = min(self.end_index, int((self.start + self.playback_seconds) * self.source.fps) - 1)
        self.initial_frame = draft["raw"]
        self.registration_start_frame = metadata["frame_index"]
        self.prediction_raw_frame = draft["raw"]
        self.presented_frame = None
        self.needs_reset = True
        self.needs_load = not self.worker.models_loaded
        self.needs_prepare = False
        self.startup_ready = self.model_failed = self.playing = self.pending_play = False
        self.worker.tracker_initialized = False
        self.last_submitted_frame = -1
        self.next_inference_time = 0
        self.registration.restore_draft_prompts(metadata.get("clicks", []))
        data.board, data.units, data.rules = draft["board"], draft["roster"], draft["rules"]
        data.current.frame, data.current.prediction = draft["frame"], None
        data.tracking.clear()
        data.history.clear()
        data.global_history.clear()
        data.calibrations.clear()
        self.configure_trays()
        self.pending_trays.clear()
        data.reference_folder = folder
        data.record_calibration(metadata)
        data.start_history(folder, metadata)
        data.accept_observation(draft["prediction"], draft["frame"], metadata,
                                disappearance_seconds=self.disappearance_seconds)
        data.record_history(kind="registration")
        self.mark_changed()
        self.note = f"Loaded {len(draft['prediction']['object_ids'])} saved masks. Preparing tracking; Start video when ready. New run: {folder}"

    def _history_stores(self):
        current = [self.data.history_store] if self.data.history_store is not None else []
        return current + self.retired_histories

    @property
    def history_warning(self):
        failed = [store for store in self._history_stores() if store.error is not None]
        if not failed:
            return None
        count = sum(store.pending_count for store in failed)
        return f"History not saved: {count} updates pending. Retrying; RAM may grow. {failed[0].error}"

    def _poll_history(self):
        self.data.poll_history()
        for store in self.retired_histories[:]:
            store.poll()
            if not store.pending_count:
                store.close()
                self.retired_histories.remove(store)
        errors = tuple((str(store.path), store.error) for store in self._history_stores() if store.error is not None)
        if errors != self._history_errors:
            for path, error in errors:
                print(f"History not saved: {path}: {error}. Retrying; pending data retained in RAM.", file=sys.stderr, flush=True)
                write_runtime_diagnostics(self, "history_error", error=error, extra={"history_path": path})
            if not errors and self._history_errors:
                print("History writes resumed; any remaining queued updates are draining.", flush=True)
            self._history_errors = errors

    def _warp_frame(self, frame):
        if self.data.board.homography is None:
            return frame
        return cv2.warpPerspective(frame, self.data.board.homography["matrix"], self.data.board.homography["output_size"])

    def frame_metadata(self, *, board=None, frame=None, source_metadata=None):
        board = self.data.board if board is None else board
        frame = self.data.current.frame if frame is None else frame
        metadata = self.source.metadata() if source_metadata is None else dict(source_metadata)
        if board.homography is not None:
            metadata.update(
                coordinate_space="rectified_table_pixels", image_size=list(frame.shape[1::-1]),
                source_image_size=list(board.source_size), calibration_version=board.calibration_version,
                homography={key: value.tolist() if isinstance(value, np.ndarray) else value
                            for key, value in board.homography.items()},
            )
            if board.image_to_plane is not None:
                metadata.update(image_to_plane=board.image_to_plane.tolist(), board_size_mm=list(board.board_size_mm))
        return metadata

    def configure_trays(self, object_ids=None, *, refit=True):
        sizes = {}
        if self.data.units:
            for object_id, unit_id in self.data.units.bindings.items():
                type_id = self.data.units.units[unit_id]["type_id"]
                dimension = self.data.units.types[type_id].get("dimension", {})
                if "width_mm" in dimension and "depth_mm" in dimension:
                    sizes[object_id] = (dimension["width_mm"], dimension["depth_mm"])
        self.worker.tray_context = ({"image_to_plane": self.data.board.image_to_plane, "sizes": sizes}
                                    if self.data.board.image_to_plane is not None else None)
        targets = (set(object_ids) if object_ids is not None else
                   set(sizes) | set((self.data.current.prediction or {}).get("object_ids", ())))
        self.invalidate_trays(targets)
        if refit:
            unconfirmed = self.registration.unconfirmed if hasattr(self, "registration") else set()
            self.pending_trays.update((targets & sizes.keys()) - unconfirmed)

    def invalidate_trays(self, object_ids):
        """Invalidate only edited objects; a running fit cannot restore their old trays."""
        targets = set(object_ids)
        if not targets:
            return
        self.trays.invalidate(targets)
        self.tray_core_guard.invalidate(targets)
        self.invalidate_static_units(targets)
        self.pending_trays.difference_update(targets)
        for obj in targets:
            self.tray_versions[obj] = self.tray_versions.get(obj, 0) + 1
        current = self.data.current
        if current.prediction is not None:
            updated = {**current.prediction, **{key: {obj: row for obj, row in
                current.prediction.get(key, {}).items() if obj not in targets}
                for key in ("trays", "tray_errors", "facing_results", "static_reuse_trays")}}
            if "reused_object_ids" in updated:
                updated["reused_object_ids"] = [obj for obj in updated["reused_object_ids"] if obj not in targets]
            current.prediction = updated

    def invalidate_recovery_trays(self, object_ids):
        """Forget only geometry associated with a consumed backend edit."""
        targets = set(object_ids)
        if not targets:
            return
        if self._tray_core_enabled():
            self.invalidate_trays(targets)
        else:
            self.trays.invalidate(targets)
            self.invalidate_static_units(targets)

    def _operator_excluded_objects(self):
        removed, awaiting = self.data.operator_exclusions()
        return removed | awaiting

    def merge_tray_attempts(self, request):
        excluded = self._operator_excluded_objects()
        self.trays.attempts.update({obj: row for obj, row in (request.get("tray_attempts") or {}).items()
                                    if obj not in excluded})

    def _clear_geometry_ledgers(self):
        self.tray_core_guard.clear()
        if self.static_units is not None:
            self.static_units.clear()

    def _retire_static_geometry(self, request):
        ledger = self.static_units
        if ledger is not None:
            metadata = request["metadata"]
            ledger.retire_pending_batch(request["generation"], metadata.get("calibration_version"),
                                        metadata["frame_index"], metadata["timestamp_seconds"],
                                        request.get("static_reuse_epochs"))

    def invalidate_static_units(self, object_ids):
        if self.static_units is not None:
            targets = set(object_ids)
            if not targets:
                return
            self.static_units.invalidate(targets)
            current = self.data.current
            if current.prediction is not None:
                updated = {**current.prediction}
                changed = False
                if "static_reuse_trays" in updated:
                    updated["static_reuse_trays"] = {obj: row for obj, row in updated["static_reuse_trays"].items()
                                                     if obj not in targets}
                    changed = True
                if "reused_object_ids" in updated:
                    updated["reused_object_ids"] = [obj for obj in updated["reused_object_ids"] if obj not in targets]
                    changed = True
                if changed:
                    current.prediction = updated

    def _tray_core_enabled(self):
        return self.tray_core_guard_enabled and self.worker.tracker_name == "edgetam"

    def _tray_core_scope(self, frame, metadata):
        return self._rectified_scope(frame, metadata) if self._tray_core_enabled() else None

    def _rectified_scope(self, frame, metadata):
        if not self.playback_started:
            return None
        if (metadata.get("coordinate_space") != "rectified_table_pixels"
                or metadata.get("calibration_version") != self.data.board.calibration_version
                or tuple(metadata.get("image_size", ())) != frame.shape[1::-1]
                or metadata.get("timestamp_seconds") is None or not isfinite(metadata["timestamp_seconds"])):
            return None
        return self.generation, self.data.board.calibration_version, frame.shape[:2]

    def _tray_core_ids(self, *, require_healthy=False):
        prediction = self.data.current.prediction or {}
        inactive = set(prediction.get("inactive_ids", ()))
        dormant = ({uid for uid, episode in self.automatic_recovery.episodes.items() if episode.dormant}
                   if self.experimental_recovery else set())
        return {obj for obj in prediction.get("object_ids", ())
                if obj not in inactive and (uid := self.data.units.bindings.get(obj)) is not None and uid not in dormant
                and (state := self.data.tracking.get(uid)) is not None and state.active
                and (not require_healthy or (state.status == "tracking" and state.visibility))}

    def _static_unit_scopes(self, scope):
        if scope is None or self.worker.tray_context is None:
            return {}
        sizes = self.worker.tray_context["sizes"]
        roster = self.data.units
        manual = {self.recovery.manual_target, self.recovery.review_unit_id}
        return {obj: (*scope, roster.units[uid]["type_id"], tuple(sizes[obj]))
                for obj in self._tray_core_ids(require_healthy=True) if obj in sizes
                and (uid := roster.bindings[obj]) not in manual
                and self.data.tracking[uid].recovery_phase is None}

    def _static_propagation_options(self, values, backend):
        options = {"profile_stages": True} if self.profile_stages else {}
        ledger = self.static_units
        if ledger is None:
            return options
        frame, metadata = values["frame"], values["metadata"]
        scope = self._rectified_scope(frame, metadata)
        stamp, frame_index = metadata["timestamp_seconds"], metadata["frame_index"]
        previous = self.data.current.prediction
        if scope is None or stamp <= self.data.current.prediction_metadata["timestamp_seconds"]:
            ledger.clear()
            return {**options, "frozen_masks": {}, "static_reuse_epochs": ledger.snapshot_epochs(backend.object_ids),
                    "static_wake_reasons": {obj: "scope" for obj in backend.object_ids}}
        plan = ledger.plan_frame(
            scope, frame, frame_index, stamp, backend.index + 1, backend.object_ids,
            unit_scopes=self._static_unit_scopes(scope), last_trays=previous.get("trays", {}),
            last_masks=dict(zip(previous["object_ids"], previous["masks"])),
        )
        return {**options, "frozen_masks": {obj: ref.saved_mask for obj, ref in plan.frozen_refs.items()},
                "static_references": plan.frozen_refs, "static_reuse_epochs": plan.epochs,
                "static_wake_reasons": plan.wake_reasons}

    def _reject_stale_static_rows(self, request, prediction):
        reused = prediction.get("reused_object_ids", ())
        if not reused:
            return prediction
        ledger, epochs = self.static_units, request["static_reuse_epochs"]
        stale = {obj for obj in reused if not ledger.matches_epoch(obj, epochs)}
        accepted = [obj for obj in reused if obj not in stale]
        references = request["static_references"]
        if stale:
            masks = prediction["masks"].copy()
            masks[[row for row, obj in enumerate(prediction["object_ids"]) if obj in stale]] = False
            prediction = {**prediction, "masks": masks, "reused_object_ids": accepted,
                          "static_reuse": {**prediction["static_reuse"], "reused_ids": accepted,
                                           "stale_reuse_ids": sorted(stale)}}
        prediction["static_reuse_trays"] = {
            obj: {**references[obj].saved_tray, "source_observation_frame_index": references[obj].reference_frame_index,
                  "source_observation_timestamp_seconds": references[obj].reference_source_time} for obj in accepted
        }
        return prediction

    def capture_facing_references(self):
        """Freeze initial manual facing material once, alongside registration."""
        self.worker.facing_references.clear()
        self.worker.facing_states.clear()
        if self.worker.facing is None:
            return
        from components.facing import make_reference
        current = self.data.current
        masks = dict(zip(current.prediction["object_ids"], current.prediction["masks"]))
        for obj, front in self.data.rules.fronts.items():
            uid = self.data.units.bindings.get(obj)
            if uid is None or front.get("source") != "manual":
                continue
            try:
                reference = make_reference(self.prediction_raw_frame, masks[obj], current.prediction_metadata,
                                           front, current.prediction["trays"][obj], uid)
            except Exception as error:
                reference = {"unit_id": uid, "reference_id": f"unavailable-{uid}", "error": str(error),
                             "frame_index": current.prediction_metadata["frame_index"],
                             "calibration_version": self.data.board.calibration_version}
            self.worker.facing_references[obj] = reference
            front["appearance_reference_id"] = reference["reference_id"]
        self.worker.facing_fronts = deepcopy(self.data.rules.fronts)

    def mark_changed(self, *, geometry=True):
        self.data.current.view_revision += 1
        if geometry:
            self.data.current.geometry_revision += 1

    def source_sample(self):
        return {"frame": self.data.current.frame, "metadata": self.frame_metadata(),
                "generation": self.generation, "raw_frame": self.source.frame}

    def tray_status(self):
        if self.data.board.image_to_plane is None:
            return "NO CALIB"
        if not self.worker.tray_context["sizes"]:
            return "NO SIZES"
        if self.data.current.prediction is None:
            return "WAIT MASK"
        trays = self.data.current.prediction.get("trays", {})
        if trays:
            return f"ON ({len(trays)})"
        if self.data.current.prediction.get("tray_errors"):
            return "CHECK FIT"
        if self.pending_trays or self.worker.busy or self.trays.busy:
            return "FITTING"
        return "NO FIT"

    def start_stream(self, now=None):
        if not self.data.rules.track_facing:
            self.data.rules.fronts.clear()
        self._geometry_visible = self._visible_geometry_ids()
        if not self.offline_sampling:
            self.resume_source(now)
        self.pending_play = False

    def request_offline_frame(self, index):
        if (not self.offline_sampling or not self.worker.tracker_initialized or self.closed or self.model_failed
                or self.worker.busy or self.trays.busy or self._offline_pending_frame):
            raise RuntimeError("Finish the current offline sample before advancing")
        if not self.source.frame_index < index <= self.end_index:
            raise ValueError("Offline samples must advance to a valid, later source frame")
        self.data.current.frame = self._warp_frame(self.source.read_frame(index))
        self._offline_pending_frame = True
        self.schedule()

    def resume_source(self, now=None):
        self.play_start = perf_counter() if now is None else now
        self.play_start_frame = self.source.frame_index
        self.playing = True

    def schedule(self, now=None):
        try:
            self._schedule(now)
        finally:
            if self.experimental_recovery:
                # Only this scheduling pass may dispatch against the accepted main observation.
                self.automatic_recovery.main_ready = False

    def defer_registration(self, action, *, start=False):
        if not self.worker.busy or self.worker.request["kind"] != "terrain_segment":
            return None
        self.terrain_prompt.clear()
        if self.deferred_registration is None or start:
            self.deferred_registration = action
        self.note = "Finishing terrain inference before completing registration."
        return CommandReceipt("pending", self.note)

    def cancel_terrain_registration(self):
        self.deferred_registration = None
        self.terrain_prompt.clear()

    def _schedule(self, now):
        registration, calibration = self.registration, self.calibration
        now = perf_counter() if now is None else now
        self.worker.facing_fronts = deepcopy(self.data.rules.fronts) if self.data.rules.track_facing else {}
        self.worker.facing_excluded = {obj for obj, uid in (self.data.units.bindings.items() if self.data.units else ())
                                       if uid in self.data.tracking and
                                       (not self.data.tracking[uid].active or self.data.tracking[uid].status == "failed")}
        self.automatic_recovery.observe()
        observation = self.data.current.prediction or {}
        self.pending_trays.difference_update(observation.get("unavailable_ids", ()), observation.get("inactive_ids", ()))
        if self.worker.busy or self.closed:
            return
        if calibration.submit_pending():
            return
        if self.needs_reset:
            self.needs_reset = False
            self.worker.submit("reset", generation=self.generation)
        elif self.needs_load:
            self.needs_load = False
            self.worker.submit("load", generation=self.generation)
        elif self.needs_prepare and self.data.board.homography is not None and not self.model_failed:
            self.needs_prepare = False
            self.worker.submit("prepare", frame=self.data.current.frame, metadata=self.frame_metadata(), generation=self.generation)
        elif not self.model_failed and self.recovery is not None and (request := self.recovery.take_request()) is not None:
            kind, values = request
            options = self._static_propagation_options(values, self.worker.tracker) if kind == "propagate" else {}
            self.worker.submit(kind, **values, **options, previous_trays=self.trays.attempts if kind == "recovery_commit" else None)
            if kind == "propagate":
                self.last_submitted_frame = values["metadata"]["frame_index"]
                self.next_inference_time = now + self.inference_interval
        elif (request := registration.take_pending_request()) is not None:
            kind, values = request
            self.worker.submit(kind, **values, generation=self.generation, raw_frame=self.source.frame)
        elif self.pending_trays and self.data.current.prediction is not None:
            targets = tuple(sorted(self.pending_trays))
            self.pending_trays.clear()
            self.worker.submit("trays", frame=self.data.current.prediction_frame,
                               metadata=self.frame_metadata(frame=self.data.current.prediction_frame,
                                                            source_metadata=self.data.current.prediction_metadata),
                               prediction=self.data.current.prediction, generation=self.generation, raw_frame=self.prediction_raw_frame,
                               tray_ids=targets, tray_versions={obj: self.tray_versions[obj] for obj in targets})
        elif (terrain := self.terrain_prompt.take_request()) is not None:
            self.worker.submit("terrain_segment", **terrain)
        elif self.pending_play and not self.worker.tracker_initialized and not self.model_failed:
            self.worker.submit("start_tracker", frame=self.data.current.prediction_frame, metadata=self.data.current.prediction_metadata,
                               prediction=self.data.current.prediction, generation=self.generation, raw_frame=self.prediction_raw_frame,
                               registration_homography=self.data.board.homography,
                               previous_trays={**self.data.current.prediction.get("trays", {}), **self.trays.attempts})
        elif not self.model_failed and self._needs_facing_task() and (ready := self.trays.take_ready()) is not None:
            request, prediction, error = ready
            if error is not None:
                self._accept_geometry(request, prediction, error, direct=True)
            else:
                self.worker.submit("facing", frame=request["frame"], metadata=request["metadata"],
                    raw_frame=request.get("raw_frame"), prediction=prediction, generation=request["generation"],
                    tray_context=request["tray_context"], tray_epoch=request["tray_epoch"],
                    tray_attempts=request.get("tray_attempts", {}), tracking=request["tracking"],
                    static_reuse_epochs=request["static_reuse_epochs"], static_wake_reasons=request["static_wake_reasons"],
                    static_clipped_ids=request["static_clipped_ids"], reused_trays=request["reused_trays"])
        elif not calibration.active and (request := self.automatic_recovery.take_request()) is not None:
            kind, values = request
            self.worker.submit(kind, **values, previous_trays=self.trays.attempts)
        elif ((self._offline_pending_frame or (self.playing and now >= self.next_inference_time))
              and self.data.current.prediction is not None and not self.model_failed and not registration.updating_points):
            values = self.source_sample()
            backend = self.worker.tracker if self.worker.tracker is not None else self.worker.predictor
            consumed = backend.source_frame
            if values["metadata"]["frame_index"] <= max(self.last_submitted_frame, consumed if consumed is not None else -1):
                return
            candidate = self.recovery.for_propagation() if self.recovery is not None else None
            metadata = values["metadata"]
            scope = self._tray_core_scope(values["frame"], metadata)
            previous_time = self.data.current.prediction_metadata["timestamp_seconds"]
            if scope is not None and metadata["timestamp_seconds"] <= previous_time:
                scope = None
            references = (self.tray_core_guard.snapshot(
                scope, metadata["frame_index"], metadata["timestamp_seconds"], self._tray_core_ids(),
            ) if scope is not None else None)
            self.worker.submit("propagate", **values, recovery_candidate=candidate, gate_live_memory=True,
                               automatic_candidates=self.automatic_recovery.candidates(), tray_core_references=references,
                               **self._static_propagation_options(values, backend))
            self._offline_pending_frame = False
            self.last_submitted_frame = values["metadata"]["frame_index"]
            self.next_inference_time = now + self.inference_interval
        elif not self.model_failed and self.recovery is not None and not self.playing:
            candidate = self.recovery.for_propagation()
            if candidate is not None and self.source.frame_index > candidate.backend.source_frame:
                self.worker.submit("recovery_advance", **self.source_sample(), recovery_candidate=candidate)

    def _needs_facing_task(self):
        return bool(self.worker.facing is not None and self.worker.facing_references)

    def _poll_direct_trays(self):
        """Accept completed TrayWorker geometry immediately when facing evaluation is inactive."""
        if self.model_failed or self._needs_facing_task():
            return
        ready = self.trays.take_ready()
        if ready is None:
            return
        self._accept_geometry(*ready, direct=True)

    def _accept_geometry(self, request, prediction, error, *, direct=False):
        if request["generation"] != self.generation:
            self.trays.accept(request, valid=False)
            self._retire_static_geometry(request)
            return
        current = self.data.current
        metadata = request["metadata"]
        previous = (current.prediction or {}).get("geometry_metadata")
        valid = (metadata.get("calibration_version") == self.data.board.calibration_version and
                 current.prediction is not None and metadata["frame_index"] <= current.prediction_metadata["frame_index"] and
                 (previous is None or metadata["frame_index"] >= previous["frame_index"]))
        if error is not None:
            current_batch = self.trays.awaiting is not None and request.get("tray_epoch") == self.trays.epoch
            self.trays.accept(request, valid=False)
            self._retire_static_geometry(request)
            if direct:
                self.worker.record_direct_geometry(request, prediction, error)
            if valid and current_batch:
                if self.static_units is not None:
                    self.static_units.clear()
                if current.prediction is not None:
                    current.prediction = {**current.prediction, "static_reuse_trays": {}, "reused_object_ids": []}
                self.data.record_history(kind="tracking_gap", source=self.source.metadata(),
                                         geometry_gap=True)
            self.note = f"Tray/facing update failed; mask tracking continues: {error}"
            return
        if not self.trays.accept(request, valid=valid, excluded=self._operator_excluded_objects()):
            self._retire_static_geometry(request)
            return
        if direct:
            self.worker.record_direct_geometry(request, prediction, None)
        ledger = self.static_units
        reused = prediction.get("reused_object_ids", ())
        epochs = request.get("static_reuse_epochs") or {}
        if ledger is not None and reused:
            stale = {obj for obj in reused if not ledger.matches_epoch(obj, epochs)}
            if stale:
                prediction = {**prediction, "trays": {obj: tray for obj, tray in prediction["trays"].items()
                                                       if obj not in stale}}
        prediction = self.data.accept_geometry(prediction, request["frame"], metadata)
        guard = prediction.get("tray_core_guard")
        if (guard is not None and "error" not in guard
                and metadata["frame_index"] == current.prediction_metadata["frame_index"]
                and metadata["timestamp_seconds"] == current.prediction_metadata["timestamp_seconds"]):
            scope = self._tray_core_scope(request["frame"], metadata)
            if scope is not None:
                try:
                    # An untouched owner is identical to its native row. Native winner
                    # rows are exclusive, so other published rows cannot overlap it.
                    self.tray_core_guard.accept_geometry(
                        scope, metadata["frame_index"], metadata["timestamp_seconds"], request["frame"],
                        prediction["object_ids"], prediction["masks"], prediction["trays"],
                        self._tray_core_ids(require_healthy=True),
                        touched_ids=set(guard["touched_ids"]) | set(reused),
                    )
                except Exception as guard_error:
                    print(f"Tray core reference skipped: {guard_error}", file=sys.stderr, flush=True)
        self.worker.commit_facing(request, self._visible_geometry_ids())
        consumed = self.data.record_history(source=self.source.metadata(),
                                            observation=(prediction, request["frame"], metadata), tracking=request["tracking"])
        if ledger is not None and consumed:
            accepted_seq = self.data._history_sequence
            recorder, unit_ids = self.data.motion_recorder, self.data.units.bindings
            reused_set = set(reused)
            scope = self._rectified_scope(request["frame"], metadata)
            unit_scopes = self._static_unit_scopes(scope) if scope is not None else {}
            clipped_ids = set(request.get("static_clipped_ids") or ()) | set(
                (prediction.get("static_reuse") or {}).get("conflict_active_ids", ()))
            guard_touched = set((guard or {}).get("touched_ids", ()))
            touched_ids = guard_touched | clipped_ids
            ledger.validate_pending_geometry(
                request["generation"], metadata, epochs, prediction, unit_scopes=unit_scopes, unit_ids=unit_ids,
                recorder=recorder, accepted_seq=accepted_seq, reused_ids=reused_set, touched_ids=touched_ids,
            )
            ledger.invalidate(obj for obj in prediction.get("tray_errors", {})
                              if obj not in reused_set and (not epochs or ledger.matches_epoch(obj, epochs)))
            ledger.reconcile_history(unit_ids, recorder)
            latest = current.prediction_metadata["frame_index"]
            if scope is not None and metadata["frame_index"] == latest:
                ledger.accept_geometry(
                    scope, request["frame"], latest, metadata["timestamp_seconds"], prediction["frame_idx"],
                    prediction["object_ids"], prediction["masks"], prediction["trays"], latest_frame_index=latest,
                    unit_scopes=unit_scopes, unit_ids=unit_ids, epochs=epochs, touched_ids=touched_ids, reused_ids=reused_set,
                    arm_state_fn=lambda uid: recorder.static_arm_state(uid, expected_sequence=accepted_seq),
                )
        elif ledger is not None:
            self._retire_static_geometry(request)
        self.mark_changed()
        self.note = self._tracking_note()

    def _tracking_note(self):
        prediction = self.data.current.prediction or {}
        times = prediction.get("timings_seconds") or {}
        backend = prediction.get("tracking_backend", "model")
        mask_time = times.get("worker_operation", prediction.get("inference_seconds", 0.0))
        tray_time = times.get("tray_fit", 0.0)
        stats = prediction.get("tray_fit_stats") or {}
        detail = (f" (reuse {stats.get('reused', 0)}, refit {stats.get('refitted', 0)}, "
                  f"retry wait {stats.get('retry_wait', 0)})" if stats else "")
        return f"Mask ({backend}) {mask_time:.2f}s | tray {tray_time:.2f}s{detail}"

    def _visible_geometry_ids(self):
        prediction = self.data.current.prediction or {}
        unavailable = set(prediction.get("unavailable_ids", ())) | set(prediction.get("inactive_ids", ()))
        return {obj for obj, mask in zip(prediction.get("object_ids", ()), prediction.get("masks", ()))
                if obj not in unavailable and mask.any()}

    def _queue_geometry(self, request):
        prediction = self.data.current.prediction
        metadata = request["metadata"]
        scope = self._tray_core_scope(request["frame"], metadata)
        guard = prediction.get("tray_core_guard", {})
        if scope is not None and "error" not in guard:
            self.tray_core_guard.accept_propagation(
                scope, metadata["frame_index"], metadata["timestamp_seconds"], self._tray_core_ids(), guard,
                preserved_ids=prediction.get("reused_object_ids", ()),
            )
        visible = self._visible_geometry_ids()
        ledger = self.static_units
        if ledger is not None:
            scope = self._rectified_scope(request["frame"], metadata)
            if scope is not None:
                ledger.accept_propagation(scope, metadata["frame_index"], metadata["timestamp_seconds"],
                    prediction["frame_idx"], prediction, epochs=request.get("static_reuse_epochs") or {},
                    wake_reasons=request.get("static_wake_reasons") or {})
            ledger.invalidate((self._geometry_visible - visible) | set(guard.get("touched_ids", ())))
        if visible != self._geometry_visible:
            lost = self._geometry_visible - visible
            self.trays.invalidate(self._geometry_visible ^ visible)
            if lost:
                self.data.record_history(kind="tracking_gap", source=self.source.metadata(),
                    interruptions=[self.data.units.bindings[obj] for obj in lost if obj in self.data.units.bindings])
            self._geometry_visible = visible
            self.data.current.geometry_revision += 1
        if not self.pending_trays:
            static_reuse = prediction.get("static_reuse") or {}
            clipped_ids = set(static_reuse.get("conflict_active_ids", ()))
            clipped_ids.update(obj for obj, pixels in static_reuse.get("clipped_pixels", {}).items() if pixels)
            self.trays.offer(request, prediction, self.data.tracking,
                             static_reuse_epochs=request.get("static_reuse_epochs"),
                             static_wake_reasons=request.get("static_wake_reasons"), static_clipped_ids=clipped_ids,
                             reused_trays=prediction.get("static_reuse_trays"))
        else:
            self._retire_static_geometry(request)

    def advance(self, now=None):
        registration, calibration = self.registration, self.calibration
        if self.closed:
            return
        now = perf_counter() if now is None else now
        self._poll_direct_trays()
        completed = self.worker.poll()
        if completed is not None and completed[0]["kind"] == "terrain_segment":
            self.terrain_prompt.accept(*completed)
            action, self.deferred_registration = self.deferred_registration, None
            if action is not None:
                receipt = action(now)
                if receipt.status == "rejected":
                    self.note = receipt.reason
            completed = None
        if completed is not None:
            request, prediction, error = completed
            reproject = request.pop("_cutie_reproject", None)
            if reproject is not None and prediction is not None and request["generation"] == self.generation:
                excluded = self.worker.excluded_snapshot()
                if excluded - request["excluded_object_ids"]:
                    try:
                        prediction["masks"] = reproject(excluded)
                    except Exception as failure:
                        prediction, error = None, failure
            del reproject
            diag_error = error or request.get("automatic_error") or request.get("candidate_error")
            if diag_error is not None or request.get("runtime_diagnostics") is not None:
                write_runtime_diagnostics(self, "task_error" if diag_error is not None else request["kind"],
                                        request=request, error=diag_error)
            if request["generation"] == self.generation:
                if request["kind"] == "facing":
                    self._accept_geometry(request, prediction, error)
                    prediction = error = None
                elif request["kind"] == "automatic_recovery":
                    self.automatic_recovery.accept_worker_result(request, prediction, error)
                    prediction = error = None
                elif request["kind"].startswith("recovery_"):
                    self.recovery.accept_worker_result(request, prediction, error)
                    prediction = error = None
                elif request.get("recovery_candidate") is not None and self.recovery is not None:
                    self.recovery.accept(request, request.get("candidate_result"), request.get("candidate_error"))
                if not self.experimental_recovery:
                    self.automatic_recovery.accept_propagation(request)
                if self.recovery is not None and not self.experimental_recovery:
                    for candidate, result, failure in request.get("automatic_updates", []):
                        if self.recovery.owns_candidate(candidate):
                            self.recovery.accept({**request, "recovery_candidate": candidate}, result, failure)
                registration.accept_prompt_result(request, prediction)
                if request["kind"] == "trays" and self.data.current.prediction is None:
                    prediction = None
                if request["kind"] == "recalibrate":
                    if calibration.accept_result(request, prediction, error):
                        self._clear_geometry_ledgers()
                    else:
                        prediction = error = None
                if error is not None:
                    self._clear_geometry_ledgers()
                    self.trays.invalidate()
                    self.data.finish_motion("model_error", self.source.metadata())
                    self.model_failed = True
                    self.terrain_prompt.clear()
                    if self.recovery is not None:
                        self.recovery.cancel(force=True)
                    self.note = f"Model/tracking error: {error}. R resets the session."
                elif prediction is not None:
                    prediction["accepted_at"] = perf_counter()
                    prediction = registration.merge_trays(request, prediction)
                    propagation = request["kind"] == "propagate"
                    if propagation and self.static_units is not None:
                        prediction = self._reject_stale_static_rows(request, prediction)
                    recovery_target = None
                    if propagation and self.recovery is not None:
                        uid = (self.data.units.bindings.get(self.recovery.pending_binding)
                               if self.recovery.pending_binding is not None else self.recovery.review_unit_id)
                        state = self.data.tracking.get(uid)
                        if state is not None and state.status == "failed":
                            recovery_target = state
                    accepted = self.data.accept_observation(
                        prediction, request["frame"], request["metadata"],
                        disappearance_seconds=self.disappearance_seconds if self.registration_locked else None,
                        resume_visible_masks=propagation,
                        dormant_ids=({uid for uid, episode in self.automatic_recovery.episodes.items()
                                      if episode.dormant} if self.experimental_recovery else ()))
                    if accepted:
                        if request["kind"] != "propagate":
                            self.worker.commit_facing(request, self._visible_geometry_ids())
                            self.merge_tray_attempts(request)
                        self.prediction_raw_frame = request.get("raw_frame")
                        if propagation:
                            if recovery_target is not None and recovery_target.status == "tracking":
                                self.recovery.cancel()
                            if self.experimental_recovery:
                                self.automatic_recovery.accepted_main(request)
                                self.automatic_recovery.accept_propagation(request)
                            self._queue_geometry(request)
                        if request["kind"] == "recalibrate":
                            self._geometry_visible = self._visible_geometry_ids()
                            if self.registration_locked:
                                self.data.record_history(kind="recalibration", source=self.source.metadata())
                        if request["kind"] == "click":
                            self.last_submitted_frame = max(self.last_submitted_frame, request["metadata"]["frame_index"])
                            self.next_inference_time = now + self.inference_interval
                        elif request["kind"] == "replace":
                            self.last_submitted_frame = request["metadata"]["frame_index"]
                            self.next_inference_time = now + self.inference_interval
                        elif request["kind"] == "start_tracker":
                            self.start_stream(now)
                        self.mark_changed(geometry=request["kind"] != "propagate")
                        self.note = self._tracking_note()
                        if request["kind"] in ("click", "replace"):
                            self.note = "Mask updated. Assign its type to confirm and fit this unit's tray."
                elif request["kind"] == "replace":
                    self.last_submitted_frame = -1
                    self.note = ("Point undone. Manual masks remain." if self.data.current.prediction is not None else
                                 "Point undone. No objects remain; click to register again.")
                elif request["kind"] == "load":
                    self.note = ("Weights loaded. Preparing rectified first-frame features." if self.data.board.homography is not None else
                                 "Weights loaded. Confirm the table corners to focus the battlefield.")
                elif request["kind"] == "prepare":
                    self.startup_ready = True
                    self.note = f"SAM3 and first-frame features ready on {self.worker.predictor.device}. Segment targets; Tab labels."
                if (request["kind"] in ("reset", "load") and self.registration_locked and not self.playback_started
                        and self.worker.models_loaded and not self.needs_load and error is None):
                    self.startup_ready = True
                    self.capture_facing_references()
                    self.note = "Saved registration loaded. Start video when ready."
            else:
                if request["kind"] == "facing":
                    self._retire_static_geometry(request)
                if self.experimental_recovery:
                    self.automatic_recovery.discard_result(request)
        if self.playing:
            target = min(self.end_index, self.play_start_frame + int((now - self.play_start) * self.source.fps))
            if target > self.source.frame_index:
                try:
                    self.data.current.frame = self._warp_frame(self.source.read_frame(target))
                except (OSError, ValueError, cv2.error) as error:
                    self.playing = False
                    self.note = str(error)
            if target >= self.end_index:
                self.playing = False
                if not self.model_failed:
                    self.note = "Video interval complete. Final registration references are already saved."
        self._poll_direct_trays()
        self.trays.start((self.data.current.prediction or {}).get("trays", {}))
        self.schedule(now)
        self._poll_history()

        progress = self.worker.load_progress
        if progress != self.load_progress or progress is not None:
            self.load_progress = progress

    def pause_source(self):
        self.playing = False

    def reset(self):
        self.cancel_terrain_registration()
        self._clear_geometry_ledgers()
        self.trays.invalidate()
        self.pending_trays.clear()
        self.worker.tracker_initialized = self.worker.tracker is None
        self.tray_versions.clear()
        self._geometry_visible = set()
        self.worker.facing_references.clear()
        self.worker.facing_states.clear()
        self.worker.facing_fronts.clear()
        self.automatic_recovery.invalidate("Registration reset", reset=True)
        if self.recovery is not None:
            self.recovery.cancel(force=True)
        self.presented_frame = None
        self.playing = self.pending_play = self.playback_started = False
        self.data.finish_motion("reset", self.source.metadata())
        if self.data.history_store is not None:
            self.retired_histories.append(self.data.history_store)
            self.data.history_store = None
        self.data.reference_folder = None
        self.data.history.clear()
        self.data.global_history.clear()
        self.data.motion_recorder.reset()
        self.data.tracking.clear()
        self.data.rules.fronts.clear()
        self.generation += 1
        self.needs_reset = True
        self.needs_load = not self.worker.models_loaded
        self.needs_prepare = True
        self.startup_ready = False
        self.data.current.frame = self._warp_frame(self.source.read_frame(self.registration_start_frame))
        self.data.calibrations.clear()
        if self.data.board.homography is not None:
            self.data.record_calibration(self.frame_metadata())
        self.data.current.prediction = self.data.current.prediction_frame = self.data.current.prediction_metadata = None
        self.data.current.geometry_frame = None
        self.prediction_raw_frame = None
        self.last_submitted_frame = -1
        self.next_inference_time = 0
        self.model_failed = False
        self.mark_changed()
        self.note = "Reset. Old in-flight results will be discarded."

    def close(self):
        if self.closed:
            if self.experimental_recovery:
                self.automatic_recovery.sync_manifests()
            return
        self.closed = True
        self.cancel_terrain_registration()
        self._clear_geometry_ledgers()
        try:
            try:
                self.automatic_recovery.invalidate("Session closed", reset=True)
            finally:
                if self.recovery is not None:
                    self.recovery.cancel(force=True)
            self.playing = False
            self.data.finish_motion("session_closed", self.source.metadata())
        finally:
            self.worker.close()
            if self.experimental_recovery and self.worker.request is not None:
                self.automatic_recovery.discard_result(self.worker.request, joined=True)
            self.source.close()
            self.trays.close()
            for store in self._history_stores():
                if not store.close():
                    print(f"History not saved on exit: {store.path}: {store.pending_count} updates remain in RAM; "
                          f"they will be lost when the process exits. {store.error}", file=sys.stderr, flush=True)
            write_runtime_diagnostics(self, "session_closed")
            close_fault_log(self._fault_file)
            self._fault_file = None
        if self.experimental_recovery:
            self.automatic_recovery.sync_manifests()
