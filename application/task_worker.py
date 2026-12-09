"""Serialize model operations outside the playback/UI thread."""

from concurrent.futures import CancelledError, ThreadPoolExecutor
from copy import deepcopy
import importlib.metadata
import hashlib
import json
from pathlib import Path
from threading import Lock
from time import perf_counter
import traceback
from uuid import uuid4

import numpy as np

from .config import DEFAULT_TRACKER, PROJECT_ROOT, AUTO_RECOVERY_ENABLED
from . import config
from .automatic_recovery import AREA_DIAGNOSTICS
from .diagnostics import gpu_memory_diagnostics, process_memory_mib
from components.file_io import atomic_write_file
from components.sam3.video import VideoPredictor
from components.tracking import create_tracker
from components.tracking.edgetam import validate_memory_gate_mode
from components.tracking.status import nominal_pixel_areas, usable_propagation
from components.tracking.recovery import (candidate_overlap_diagnostics, clip_recovery_mask,
                                          evaluate_candidate_overlap, validate_overlap_limit)
from components.torch_runtime import bind_cuda_device
from components.tracking.hf_session import video_session_diagnostics
from components.boundary_detection.tray.temporal import TrayStability


def _point_ids(clicks):
    groups = {}
    for click in clicks:
        groups.setdefault(click["object_id"], []).append(click["click_id"])
    return groups


def _detached_candidate_error(error):
    # The request owns this error, so its traceback must not retain the worker frame.
    error.__cause__ = error.__context__ = None
    return error.with_traceback(None)


def _recovery_prediction(observation):
    prediction = {**observation, "object_ids": list(observation["object_ids"]),
                  "masks": observation["masks"].copy(), "timings_seconds": {}}
    if observation.get("object_score_logits") is not None:
        prediction["object_score_logits"] = list(observation["object_score_logits"])
    return prediction


class TaskWorker:
    """One in-flight request; playback never waits for its result."""

    def __init__(self, model_id="facebook/sam3", device=None, *, profile=False, timing_dir=None,
                 tray_search=config.DEFAULT_TRAY_SEARCH, tracker=DEFAULT_TRACKER, tracker_model=None,
                 tracker_cache=None, memory_gate_mode="nominal",
                 auto_recovery_overlap=config.AUTO_RECOVERY_OVERLAP_REJECT_RATIO, recovery_policy=None,
                 dormant_stop_propagation=False, dormant_snapshot=None, excluded_snapshot=None):
        self.dormant_stop_propagation = dormant_stop_propagation
        self.dormant_snapshot = dormant_snapshot
        self._operator_excluded_snapshot = excluded_snapshot
        self.decision_lock = Lock()
        self.target_revisions = {}
        self.missing_competitor_version = 0
        self.experimental_recovery = recovery_policy is not None
        if tray_search not in ("adaptive", "full", "local"):
            raise ValueError("tray_search must be adaptive, full or local")
        validate_memory_gate_mode(memory_gate_mode)
        self.memory_gate_mode = memory_gate_mode
        self.auto_recovery_overlap = validate_overlap_limit(auto_recovery_overlap)
        profile = profile or timing_dir is not None
        self.tray_stability = TrayStability(config.TRAY_STABLE_CENTROID_PCT, config.TRAY_STABLE_MIN_MASK_IOU,
                                            config.TRAY_FAILED_RETRY_SECONDS)
        self.predictor = VideoPredictor(model_id, device, profile=profile)
        self.tracker = create_tracker(tracker, model_id=tracker_model, device=device, cache_dir=tracker_cache)
        self.tracker_name = tracker
        self.automatic = None
        self.automatic_progress = None
        self.sam3_shared_weight_bytes = 0
        self.facing = None
        self.facing_references = {}
        self.facing_excluded = set()
        self.facing_fronts = {}
        self.facing_states = {}
        self.facing_recovery = None
        self.facing_progress = None
        if config.FACING_TRACKING_ENABLED and config.DVMNET_FACING_ENABLED:
            from components.facing.dvmnet import FacingEstimator
            from components.facing.recovery import FacingRecovery
            self.facing = FacingEstimator(config.DVMNET_FACING_CACHE, device, margin_deg=config.FACING_EDGE_MARGIN_DEG)
            self.facing_recovery = FacingRecovery(min_similarity=config.FACING_CHECK_MIN_SIMILARITY,
                alternative_margin=config.FACING_CHECK_ALTERNATIVE_MARGIN, consecutive=config.FACING_CHECK_CONSECUTIVE,
                min_coverage=config.FACING_CHECK_MIN_COVERAGE, retry_change=config.FACING_RETRY_APPEARANCE_CHANGE,
                retry_seconds=config.FACING_RETRY_MIN_SECONDS)
        if tracker == "edgetam" and AUTO_RECOVERY_ENABLED:
            from components.tracking.automatic_recovery import AutomaticRecoveryEngine
            self.automatic = AutomaticRecoveryEngine(device)
        self.tracker_initialized = self.tracker is None
        self.tray_search = tray_search
        self.timing_dir = None
        self._timing_lock = Lock()
        if profile:
            self.timing_dir = (Path(timing_dir) if timing_dir is not None else
                               PROJECT_ROOT / "outputs/tracking_comparison" / f"sam_{uuid4().hex[:12]}")
            self.timing_dir.mkdir(parents=True, exist_ok=True)
            runtime_cfg = (
                self.tracker.runtime_config()
                if self.tracker is not None and hasattr(self.tracker, "runtime_config")
                else {"model_precision": "float32", "inference_state_device": "cpu"}
            )
            run = {"model": model_id, "tracker": tracker,
                   "tracker_model": self.tracker.model_id if self.tracker is not None else model_id,
                   "requested_device": device, "profile": True, "tray_search": tray_search,
                   "memory_gate_mode": memory_gate_mode,
                   "auto_recovery_overlap_reject_ratio": self.auto_recovery_overlap,
                   "tray_stability": vars(self.tray_stability),
                   "versions": {name: importlib.metadata.version(name) for name in ("torch", "transformers", "opencv-python")},
                   "model_precision": runtime_cfg["model_precision"],
                   "inference_state_device": runtime_cfg["inference_state_device"]}
            root = PROJECT_ROOT
            run["source_hashes"] = {name: hashlib.sha256((root / name).read_bytes()).hexdigest() for name in (
                "application/task_worker.py", "components/sam3/video/predictor.py", "components/boundary_detection/tray/detector.py",
                "components/boundary_detection/tray/batch.py", "components/boundary_detection/tray/temporal.py",
                "components/tracking/recovery.py", "components/tracking/automatic_recovery.py",
                "application/automatic_recovery.py")}
            if self.tracker is not None:
                name = f"components/tracking/{tracker}.py"
                run["source_hashes"][name] = hashlib.sha256((root / name).read_bytes()).hexdigest()
            if recovery_policy is not None:
                run.update(recovery_policy=recovery_policy, recovery_policy_events=[])
                for name in ("application/recovery_policy.py", "application/session.py", "application/offline.py",
                             "components/tracking/status.py"):
                    run["source_hashes"][name] = hashlib.sha256((root / name).read_bytes()).hexdigest()
            self.run_manifest = run
            self._publish_run()
            print(f"Tracking timing log: {self.timing_dir}", flush=True)
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="sam3-video")
        self.future = self.request = None
        self.prompts = []
        self.tray_context = None
        self.last_diagnostics = None
        bind_cuda_device(device)

    @property
    def busy(self):
        return self.future is not None

    def _publish_run(self):
        path = self.timing_dir / "run.json"
        atomic_write_file(path, lambda stream: stream.write(json.dumps(self.run_manifest, indent=2)),
                          mode="w", encoding="utf-8", prefix=".run.", suffix=".json.tmp")

    def publish_policy(self, policy, events):
        if self.timing_dir is not None:
            self.run_manifest.update(recovery_policy=policy, recovery_policy_events=events)
            self._publish_run()

    @property
    def models_loaded(self):
        return self.predictor.model is not None and (self.tracker is None or self.tracker.model is not None)

    @property
    def load_progress(self):
        if self.facing_progress is not None:
            return self.facing_progress
        if self.automatic_progress is not None:
            return self.automatic_progress
        if self.request is not None and self.request["kind"] == "automatic_recovery":
            return ("Searching automatic unit recovery", None, None)
        if self.request is not None and self.request["kind"] == "recalibrate":
            return ("Rebuilding tracking for calibration", None, None)
        if self.tracker is not None and self.request is not None and self.request["kind"] == "start_tracker":
            return self.tracker.load_progress or (f"Preparing {self.tracker_name} memory", None, None)
        return self.predictor.load_progress or (self.tracker.load_progress if self.tracker is not None else None)

    def _automatic_recovery(self, request):
        batch = request["automatic_request"]
        request["automatic_rows"] = []
        request["automatic_applied"] = []
        request["automatic_consumed"] = []
        try:
            if self.automatic is None:
                raise ValueError("Automatic recovery is unavailable for this backend")
            backend = self.tracker if self.tracker is not None else self.predictor
            if backend.source_frame != request["metadata"]["frame_index"]:
                raise ValueError("Automatic search requires the current tracking observation")
            initial = request["prediction"]
            overlap_limit = validate_overlap_limit(batch.get("overlap_limit", self.auto_recovery_overlap))
            normal_set = set(batch["normal_ids"])
            occupied_units = [(obj, mask) for obj, mask in zip(initial["object_ids"], initial["masks"])
                              if obj in normal_set]
            occupied = np.zeros(request["frame"].shape[:2], bool)
            for _, mask in occupied_units:
                occupied |= mask
            seed_areas = backend.seed_pixel_areas() if self.tracker_name == "edgetam" else {}
            by_unit = {target["unit_id"]: seed_areas.get(target["object_id"]) for target in batch["targets"]}
            found = self.automatic.search(request["frame"], batch["reference_folder"], batch["targets"], occupied,
                                          prompt=batch["prompt"], detection_threshold=batch["detection_threshold"],
                                          similarity=batch["similarity"], margin=batch["margin"], cancelled=batch["cancelled"],
                                          alignment_targets=batch["unit_ids"], normal_masks=occupied_units,
                                          overlap_limit=overlap_limit, reference_seed_areas=by_unit,
                                          reference_seed_area_provenance="edgetam_registration_current_grid",
                                          current_registration_grid=request["metadata"] if self.tracker_name != "edgetam" else None,
                                          area_scale_bounds=(config.AUTO_RECOVERY_MIN_AREA_RATIO, config.AUTO_RECOVERY_MAX_AREA_RATIO))
            rows, masks = found["rows"], found["masks"]
            request["automatic_rows"] = rows
            merged_prediction, review_results = _recovery_prediction(initial), {}
            from components.tracking.recovery import RecoveryCandidate
            # Commit raw automatic matches before supplemental ones, then seed reviews.
            for row in sorted(rows, key=lambda row: (not row["automatic"], row.get("aligned", False))):
                if batch["cancelled"].is_set():
                    break
                uid = row["unit_id"]
                if uid not in batch["unit_ids"]:
                    continue
                index = row["candidate_id"]
                if index is None:
                    continue
                obj = int(row["object_id"])
                try:
                    if row["automatic"] or index not in review_results:
                        allowed, clipped_mask, stats = evaluate_candidate_overlap(
                            masks[index], occupied_units, occupied=occupied, overlap_limit=overlap_limit,
                        )
                        candidate_error = None
                        if not allowed:
                            if (stats["max_neighbor_ratio"] < overlap_limit
                                    and stats["union_overlap_ratio"] < overlap_limit):
                                candidate_error = "Candidate has no unoccupied pixels left"
                            else:
                                candidate_error = "Candidate overlaps an occupied normal unit"
                        if not row["automatic"]:
                            candidate = None
                            if allowed:
                                try:
                                    draft = RecoveryCandidate()
                                    draft.requires_continuity = True
                                    draft.owner_releases = self.experimental_recovery
                                    draft.seed_mask(self.tracker, request["frame"], clipped_mask,
                                                    request["metadata"]["frame_index"])
                                    candidate = draft
                                except Exception as error:
                                    candidate_error = str(error)
                            review_results[index] = candidate, stats, candidate_error

                    if not row["automatic"]:
                        candidate, stats, candidate_error = review_results[index]
                    row.update(candidate_overlap_diagnostics(stats))
                    if candidate_error is not None:
                        raise ValueError(candidate_error)
                    if row["automatic"]:
                        def mark_consumed():
                            with batch["decision_lock"]:
                                if (batch["cancelled"].is_set() or batch["unit_decisions"].get(uid) in ("manual", "removed")
                                        or not self.target_current(uid, batch["target_revisions"][uid])):
                                    raise ValueError("Automatic recovery was cancelled for this unit")
                                if self.missing_competitor_version != batch["missing_competitor_version"]:
                                    raise ValueError("Missing identities changed during the search")
                                batch["unit_decisions"][uid] = "applying"
                                request["automatic_consumed"].append(obj)

                        protected_ids = normal_set | set(request["automatic_applied"])
                        new_mask = self._merge_recovery_target(
                            request, merged_prediction, obj, clipped_mask, mark_consumed, protected_ids=protected_ids,
                        )
                        request["automatic_applied"].append(obj)
                        occupied_units.append((obj, new_mask))
                        occupied |= new_mask
                        row["published_mask_area"] = int(np.count_nonzero(new_mask))
                    else:
                        row["candidate"] = candidate
                except Exception as error:
                    if obj in request["automatic_consumed"]:
                        row["update_error"] = str(error) or type(error).__name__
                    row["reason"] = f"Recovery requires manual input: {error}"
            return merged_prediction if request["automatic_applied"] else None
        except Exception as error:
            request["automatic_error"] = str(error)
            return None

    def diagnostics(self, request=None):
        device = self.predictor.device or (getattr(self.tracker, "device", None) if self.tracker is not None else None)
        candidates = () if request is None else request.get("automatic_candidates", ())
        manual = None if request is None else request.get("recovery_candidate")
        return {
            "process_memory": process_memory_mib(),
            "gpu": gpu_memory_diagnostics(device),
            "predictor_session": video_session_diagnostics(getattr(self.predictor, "session", None)),
            "tracker_session": video_session_diagnostics(getattr(self.tracker, "session", None)) if self.tracker is not None else None,
            "automatic_candidates": len(candidates),
            "sam3_shared_weight_bytes": self.sam3_shared_weight_bytes,
            "manual_candidate": bool(manual is not None and getattr(getattr(manual, "backend", None), "session", None) is not None),
        }

    def _load_models(self, request):
        self.predictor.load()
        if self.tracker is not None:
            self.tracker.load()
        if self.automatic is not None:
            self.automatic_progress = ("Loading recovery SAM text and DINO models", None, None)
            try:
                self.automatic.load()
            except Exception as error:
                print(f"Automatic recovery unavailable; manual recovery retained: {error}", flush=True)
            else:
                from components.sam3.segmenter import share_sam3_vision_weights

                self.automatic_progress = ("Checking shared SAM3 vision weights", None, None)
                self.sam3_shared_weight_bytes = share_sam3_vision_weights(self.predictor, self.automatic.segmenter)
            finally:
                self.automatic_progress = None
        if self.facing is not None:
            self.facing_progress = ("Loading and warming DVMNet facing", None, None)
            try:
                self.facing.device = self.predictor.device
                self.facing.load()
            except Exception as error:
                self.facing.error = str(error)
                self.facing.model = None
                print(f"DVMNet facing unavailable; tracking retained: {error}", flush=True)
            finally:
                self.facing_progress = None

    def _prepare_initial_frame(self, request):
        self.predictor.prepare_initial_frame(request["frame"], source_frame=request["metadata"]["frame_index"],
                                             cache_key=self._frame_cache_key(request))

    @staticmethod
    def _frame_cache_key(request):
        metadata = request["metadata"]
        return request["generation"], metadata["calibration_version"], metadata["frame_index"]

    def clear_terrain_session(self):
        # Queue behind any active inference without occupying the request slot.
        self.executor.submit(self.predictor.clear_terrain_session)

    def _reset_models(self, request):
        self.predictor.reset()
        if self.tracker is not None:
            self.tracker.reset()
            self.tracker_initialized = False
        self.prompts.clear()
        if self.automatic is not None:
            self.automatic.reset_references()
        self.facing_references.clear()
        self.facing_states.clear()
        self.facing_fronts.clear()

    _MODEL_LIFECYCLE = {"load": _load_models, "prepare": _prepare_initial_frame, "reset": _reset_models}

    def _propagate(self, request):
        if not self.tracker_initialized:
            raise ValueError("Finish the registered-mask handoff before tracking")
        backend = self.tracker if self.tracker is not None else self.predictor
        options = {}
        if self.tracker_name == "edgetam":
            if request.get("frozen_masks") is not None:
                options["frozen_masks"] = request["frozen_masks"]
            if request.get("profile_stages"):
                options["profile_stages"] = True
            gate_main = self.memory_gate_mode == "cond_only" or request.get("gate_live_memory")
            options["memory_gate_mode"] = self.memory_gate_mode if gate_main else "off"
            if request.get("tray_core_references") is not None:
                options["tray_core_references"] = request["tray_core_references"]
        areas = (nominal_pixel_areas(request["tray_context"])
                 if request["metadata"].get("coordinate_space") == "rectified_table_pixels" else {})
        if options.get("memory_gate_mode") in ("nominal", "cond_only"):
            options["tray_pixel_areas"] = areas
        if self.tracker_name == "edgetam":
            backend.sync_dormant_objects(request["excluded_object_ids"])
        elif self.tracker_name == "cutie":
            options["excluded_object_ids"] = request["excluded_object_ids"]
            options["retain_probabilities"] = True
        source_frame = request["metadata"]["frame_index"]
        timed = self.experimental_recovery and self.tracker_name == "edgetam" and self.timing_dir is not None
        if timed:
            request["attempted_object_ids"] = list(backend.object_ids)
            started = perf_counter()
        try:
            prediction = backend.propagate(request["frame"], source_frame=source_frame, **options)
        finally:
            if timed:
                request["main_propagate_seconds"] = perf_counter() - started
        reproject = prediction.pop("_cutie_reproject", None)
        if reproject is not None:
            request["_cutie_reproject"] = lambda excluded: usable_propagation(reproject(excluded), areas)["masks"]
        if timed:
            request["active_propagated_object_ids"] = list(prediction.get("decoded_object_ids", prediction["object_ids"]))
        candidate = request.get("recovery_candidate")
        if candidate is not None:
            if candidate.cancelled.is_set():
                if not getattr(candidate, "owner_releases", False):
                    candidate.release()
            else:
                try:
                    request["candidate_result"] = candidate.advance(request["frame"], request["metadata"]["frame_index"])
                except Exception as error:
                    request["candidate_error"] = _detached_candidate_error(error)
        request["automatic_updates"] = []
        for candidate in request.get("automatic_candidates", ()):
            if candidate.cancelled.is_set():
                if not self.experimental_recovery:
                    candidate.release()
                continue
            try:
                # The offer may transfer while this operation runs. Its current owner decides on loss.
                options = {"enforce_continuity": False} if self.experimental_recovery else {}
                result = candidate.advance(request["frame"], request["metadata"]["frame_index"], **options)
                request["automatic_updates"].append((candidate, result, None))
            except Exception as error:
                request["automatic_updates"].append((candidate, None, _detached_candidate_error(error)))
        return usable_propagation(prediction, areas)

    def _merge_recovery_target(self, request, prediction, obj, mask, on_consumed, *, protected_ids=None):
        ids, masks = prediction["object_ids"], prediction["masks"]
        if protected_ids is None:
            excluded = set(prediction.get("unavailable_ids", ())) | set(prediction.get("inactive_ids", ()))
            allowed = {other for other in ids if other != obj and other not in excluded}
        else:
            allowed = {other for other in protected_ids if other != obj}
        frozen_occupied = np.zeros(mask.shape, bool)
        for other, other_mask in zip(ids, masks):
            if other in allowed:
                frozen_occupied |= other_mask
        preserved = request.setdefault("recovery_memory_presence_preserved", {}).setdefault(str(obj), {})
        applied = set(request.get("automatic_applied", ()))
        excluded_rows = set(request["excluded_object_ids"]) - applied
        self.tracker.sync_dormant_objects(excluded_rows)
        waking = obj not in self.tracker.object_ids
        try:
            corrected = self.tracker.update_mask(
                request["frame"], obj, mask, source_frame=request["metadata"]["frame_index"],
                on_consumed=on_consumed, protected_mask=frozen_occupied, memory_presence_preserved=preserved,
            )
            corrected_index = corrected["object_ids"].index(obj)
            new_mask = corrected["masks"][corrected_index]
            scores, corrected_scores = prediction.get("object_score_logits"), corrected.get("object_score_logits")
            score = corrected_scores[corrected_index] if corrected_scores is not None else None
            if obj in ids:
                index = ids.index(obj)
                masks[index] = new_mask
                if scores is None and corrected_scores is not None:
                    scores = prediction["object_score_logits"] = [None] * len(ids)
                if scores is not None:
                    scores[index] = score
            else:
                order = self.tracker.registration_order
                preceding = set(order[:order.index(obj)])
                index = sum(other in preceding for other in ids)
                merged_masks = np.concatenate((masks[:index], new_mask[None], masks[index:]))
                if scores is None and corrected_scores is not None:
                    scores = [None] * len(ids)
                prediction["masks"] = merged_masks
                ids.insert(index, obj)
                if scores is not None:
                    scores.insert(index, score)
                    prediction["object_score_logits"] = scores
            decoded = prediction.get("decoded_object_ids")
            if decoded is not None and obj not in decoded:
                prediction["decoded_object_ids"] = [*decoded, obj]
            if obj in prediction.get("reused_object_ids", ()):
                reused = [other for other in prediction["reused_object_ids"] if other != obj]
                prediction["reused_object_ids"] = reused
                prediction["static_reuse"] = {**prediction["static_reuse"], "reused_ids": reused}
                prediction["static_reuse_trays"] = {other: tray for other, tray in
                                                    prediction.get("static_reuse_trays", {}).items() if other != obj}
                tray = prediction.get("trays", {}).get(obj)
                if tray is not None and tray.get("observation_kind") == "static_reuse":
                    prediction["trays"] = {other: value for other, value in prediction["trays"].items() if other != obj}
            return new_mask
        except Exception:
            if waking and obj in self.tracker.object_ids:
                self.tracker.sync_dormant_objects(excluded_rows | {obj})
            raise

    def _confirm_recovery(self, request):
        if self.tracker.source_frame != request["metadata"]["frame_index"] or request.get("prediction") is None:
            raise ValueError("Wait for matching normal-unit observations before confirming recovery")
        candidate = request["recovery_candidate"]
        result = candidate.advance(request["frame"], request["metadata"]["frame_index"])
        mask = result["masks"][0]
        if not mask.any():
            raise ValueError("Candidate disappeared before confirmation. Retry on a visible target.")
        candidate._check()
        prompt = request.get("prompt") or {}
        normal_ids = prompt.get("normal_ids", [])
        normal_labels = prompt.get("normal_labels") or {}
        observation = request["prediction"]
        if normal_ids:
            mask = clip_recovery_mask(mask, zip(observation["object_ids"], observation["masks"]),
                                      normal_ids, normal_labels, overlap_limit=config.RECOVERY_OVERLAP_REJECT_RATIO)

        def mark_consumed():
            with self.decision_lock:
                candidate._check()
                if not self.target_current(request["recovery_unit_id"], request["target_revision"]):
                    raise ValueError("Recovery target changed before confirmation")
                request["recovery_consumed"] = True

        prediction = _recovery_prediction(observation)
        protected_ids = normal_ids if "normal_ids" in prompt else None
        self._merge_recovery_target(
            request, prediction, request["recovery_object_id"], mask, mark_consumed, protected_ids=protected_ids,
        )
        request["recovery_applied"] = True
        if not getattr(candidate, "owner_releases", False):
            candidate.release()
        return prediction

    def _run(self, request):
        started = perf_counter()
        kind = request["kind"]
        bind_cuda_device(self.predictor.device or (getattr(self.tracker, "device", None) if self.tracker is not None else None))
        try:
            if kind == "terrain_segment":
                points, labels, _, _ = request["prompt"]
                return self.predictor.segment_terrain_points(
                    request["frame"], points, labels, cache_key=self._frame_cache_key(request))
            if operation := self._MODEL_LIFECYCLE.get(kind):
                operation(self, request)
                request["runtime_diagnostics"] = self.last_diagnostics = self.diagnostics(request)
                return None
            if kind == "replace":
                old, new = _point_ids(self.prompts), _point_ids(request["clicks"])
                changed = [obj for obj in new if new[obj] != old.get(obj)]
                prediction = self.predictor.replace_initial_points(
                    request["frame"], request["clicks"], changed_ids=changed,
                    source_frame=request["metadata"]["frame_index"])
                self.prompts = deepcopy(request["clicks"])
                for click in request["clicks"]:
                    click["session_frame"] = self.predictor.index
            elif kind == "click":
                prompt = request["prompt"]
                prediction = self.predictor.click(request["frame"], prompt["point"],
                    object_id=prompt["object_id"], positive=prompt["positive"],
                    source_frame=request["metadata"]["frame_index"])
                self.prompts.append(deepcopy(prompt))
            elif kind == "start_tracker":
                initial = request["prediction"]
                backend = self.tracker if self.tracker is not None else self.predictor
                registration = ({"registration_homography": request["registration_homography"]}
                                if self.tracker_name == "edgetam" else {})
                prediction = backend.initialize(request["frame"], initial["object_ids"], initial["masks"],
                                                 source_frame=request["metadata"]["frame_index"], **registration)
                if self.tracker is not None:
                    self.predictor.reset()
                self.tracker_initialized = True
            elif kind == "recalibrate":
                live_backend = self.tracker if self.tracker is not None else self.predictor
                backend = live_backend.clone_detached()
                initial = request["prediction"]
                recovery = ({"recoverable_ids": initial["recoverable_ids"],
                             "registration_order": live_backend.registration_order}
                            if self.tracker_name == "edgetam" else {})
                prediction = backend.initialize(request["frame"], initial["object_ids"], initial["masks"],
                                                source_frame=request["metadata"]["frame_index"], **recovery)
                request["new_backend"] = backend
            elif kind == "propagate":
                prediction = self._propagate(request)
            elif kind == "automatic_recovery":
                prediction = self._automatic_recovery(request)
            elif kind in ("recovery_seed", "recovery_seed_mask", "recovery_point", "recovery_advance"):
                candidate = request["recovery_candidate"]
                source_frame = request["metadata"]["frame_index"]
                if kind == "recovery_seed":
                    return candidate.seed(self.predictor, self.tracker, request["frame"], request["prompt"]["point"], source_frame)
                if kind == "recovery_seed_mask":
                    return candidate.seed_mask(self.tracker, request["frame"], request["prompt"]["mask"], source_frame)
                if kind == "recovery_point":
                    return candidate.correct(request["frame"], request["prompt"]["point"], request["prompt"]["positive"], source_frame)
                return candidate.advance(request["frame"], source_frame)
            elif kind == "recovery_commit":
                prediction = self._confirm_recovery(request)
            elif kind in ("trays", "facing"):
                prediction = dict(request["prediction"])
                if kind == "trays":
                    prediction["timings_seconds"] = {}
            else:
                raise ValueError(f"Unknown SAM3 operation: {kind}")
            self.last_diagnostics = self.diagnostics(request)
            if kind in ("start_tracker", "recalibrate", "automatic_recovery", "recovery_commit") or (
                    kind == "propagate" and prediction is not None and prediction.get("frame_idx", 0) % 30 == 0):
                request["runtime_diagnostics"] = self.last_diagnostics
        except Exception:
            request["error_traceback"] = traceback.format_exc()
            request["runtime_diagnostics"] = self.last_diagnostics = self.diagnostics(request)
            raise
        if prediction is not None:
            prediction = dict(prediction)
            operation_finished = perf_counter()
            if kind not in ("propagate", "facing", "click", "replace"):
                from .tray_worker import update_trays
                prediction = update_trays(request, prediction, search=self.tray_search, stability=self.tray_stability,
                    previous=request["previous_trays"] if kind == "start_tracker" else None)
            elif kind in ("propagate", "click", "replace"):
                prediction.update(trays={}, tray_errors={}, geometry_pending=True)
            trays_finished = perf_counter()
            references = request.get("facing_references", {})
            if kind not in ("propagate", "click", "replace") and self.facing is not None and references:
                corrected = (request.get("automatic_applied", []) if kind == "automatic_recovery" else
                             [request["recovery_object_id"]] if kind == "recovery_commit" else None)
                previous_faces = (request.get("prediction") or {}).get("facing_results", {}) if corrected else {}
                if (request.get("prediction") or {}).get("geometry_metadata", {}).get("frame_index") != request["metadata"]["frame_index"]:
                    previous_faces = {}
                excluded = set(request.get("facing_excluded", ())) - set(corrected or ())
                try:
                    faces, updates = self.facing_recovery.evaluate(self.facing, prediction, request.get("raw_frame"),
                        request["metadata"], request["tray_context"], references, request["facing_fronts"],
                        request["facing_states"], excluded, corrected, force=corrected or ())
                    request["next_facing_states"] = updates
                except Exception as error:
                    faces = {obj: {"status": "unknown", "reason": str(error), "unit_id": ref["unit_id"],
                                   "reference_id": ref["reference_id"], "frame_index": request["metadata"]["frame_index"],
                                   "calibration_version": request["metadata"].get("calibration_version")}
                             for obj, ref in references.items() if corrected is None or obj in corrected}
                prediction["facing_results"] = {**previous_faces, **faces}
            finished = perf_counter()
            prediction["timings_seconds"] = {**prediction.get("timings_seconds", {}),
                "worker_operation": (prediction.get("timings_seconds", {}).get("worker_operation", 0)
                                     if kind == "facing" else operation_finished - started),
                "tray_fit": (prediction.get("timings_seconds", {}).get("tray_fit", 0)
                             if kind == "facing" else trays_finished - operation_finished),
                "facing": finished - trays_finished,
                "worker_total": finished - started}
            prediction["inference_seconds"] = finished - started
            metadata = request["metadata"]
            prediction.update(source_frame_index=metadata["frame_index"],
                              tracking_backend=self.tracker_name if kind in ("propagate", "facing", "start_tracker", "recalibrate", "recovery_commit", "automatic_recovery") else "sam3_registration",
                              observation_time_seconds=metadata.get("timestamp_seconds"),
                              task_submitted_at=request.get("submitted_at"), task_completed_at=finished)
        return prediction

    def _write_timing_record(self, request, prediction, error, *, started, finished):
        if self.timing_dir is None:
            return
        metadata = request["metadata"] or {}
        record = {"kind": request["kind"], "generation": request["generation"],
                  "calibration_version": metadata.get("calibration_version"),
                  "source_frame_index": metadata.get("frame_index"),
                  "observation_time_seconds": metadata.get("timestamp_seconds"),
                  "submitted_at": request.get("submitted_at", started), "started_at": started, "completed_at": finished,
                  "request_seconds": finished - started, "device": self.predictor.device,
                  "tracker": self.tracker_name, "error": error}
        if prediction is not None and request["kind"] != "terrain_segment":
            record.update(object_ids=prediction["object_ids"], timings_seconds=prediction.get("timings_seconds", {}),
                          tray_fit_stats=prediction.get("tray_fit_stats", {}),
                          timing_gpu_synchronized=prediction.get("timing_gpu_synchronized", False),
                          inference_call_count=prediction.get("inference_call_count"),
                          object_score_logits=prediction.get("object_score_logits"),
                          trays={key: {**{name: row.get(name) for name in
                                          ("method", "mask_fill", "mask_coverage", "edge_support",
                                           "corner_support", "acceptance")},
                                       "fit_frame_index": row.get("fit_sample", {}).get("frame_index"),
                                       "fit_method": row.get("fit_method", row["method"]),
                                       "reuse_check": row.get("reuse_check")}
                                 for key, row in prediction.get("trays", {}).items()})
            if request["kind"] == "propagate" and "memory_gate" in prediction:
                record["memory_gate"] = prediction["memory_gate"]
                record["decoded_object_ids"] = prediction.get("decoded_object_ids", prediction["object_ids"])
                if "static_reuse" in prediction:
                    record["static_reuse"] = prediction["static_reuse"]
                    record["pending_input_full_fallback"] = prediction["pending_input_full_fallback"]
                    record["static_wake_reasons"] = request["static_wake_reasons"]
                if "stage_timings" in prediction:
                    record["stage_timings"] = prediction["stage_timings"]
            record["tray_attempts"] = {obj: {key: row.get(key) for key in
                ("attempted", "seconds", "error", "reuse_check", "area_prune_reason")} | {
                    "baseline_frame_index": (row.get("fit_sample") or {}).get("frame_index"),
                    "baseline_timestamp_seconds": (row.get("fit_sample") or {}).get("timestamp_seconds")}
                for obj, row in (request.get("tray_attempts") or {}).items()}
        if self.experimental_recovery and request["kind"] == "propagate":
            if self.tracker_name == "edgetam":
                completed = request.get("active_propagated_object_ids")
                record.update(dormant_stop_propagation=self.dormant_stop_propagation,
                              excluded_dormant_object_ids=request.get("excluded_dormant_object_ids", ()),
                              attempted_object_ids=request.get("attempted_object_ids"),
                              active_propagated_object_ids=completed,
                              active_propagated_count=len(completed) if completed is not None else None,
                              main_propagate_seconds=request.get("main_propagate_seconds"))
            record["automatic_candidate_count"] = len({id(c) for c, _, _ in request.get("automatic_updates", ())})
        if request["kind"] == "automatic_recovery":
            record.update(automatic_applied=request.get("automatic_applied", []),
                          automatic_error=request.get("automatic_error"),
                          automatic_rows=[{key: row.get(key) for key in (
                              "unit_id", "reason", "top_two_margin", "overlap_limit", "candidate_original_area",
                              "candidate_union_overlap_pixels", "candidate_union_overlap_ratio",
                              "candidate_max_neighbor_ratio", "candidate_max_neighbor_id", "candidate_prompt_area",
                              "published_mask_area", "candidate_id", *AREA_DIAGNOSTICS,
                          )} for row in request.get("automatic_rows", [])])
        if request.get("recovery_memory_presence_preserved"):
            record["recovery_memory_presence_preserved"] = request["recovery_memory_presence_preserved"]
        with self._timing_lock:
            with (self.timing_dir / "observations.jsonl").open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(record) + "\n")

    def record_direct_geometry(self, request, prediction, error=None):
        """Record directly-accepted TrayWorker geometry in --profile logs without blocking TaskWorker."""
        if self.timing_dir is None:
            return
        finished = perf_counter()
        tray_seconds = float((prediction or {}).get("timings_seconds", {}).get("tray_fit", 0.0))
        self._write_timing_record(
            request, prediction, str(error) if error is not None else None,
            started=finished - tray_seconds, finished=finished,
        )

    def _recorded_run(self, request):
        started, prediction, error = perf_counter(), None, None
        try:
            prediction = self._run(request)
            return prediction
        except Exception as exception:
            error = str(exception)
            raise
        finally:
            self._write_timing_record(request, prediction, error, started=started, finished=perf_counter())

    def target_current(self, unit_id, revision):
        return self.target_revisions.get(unit_id, 0) == revision

    def excluded_snapshot(self, dormant_ids=None):
        excluded = set(self._operator_excluded_snapshot()) if self._operator_excluded_snapshot is not None else set()
        if self.dormant_stop_propagation:
            excluded.update(self.dormant_snapshot() if dormant_ids is None else dormant_ids)
        return excluded

    def submit(self, kind, *, frame=None, metadata=None, prompt=None, generation=0, clicks=None, prediction=None,
               tray_context=None, raw_frame=None, calibration_token=None, recovery_candidate=None, recovery_object_id=None,
               recovery_unit_id=None, target_revision=None,
               automatic_request=None, automatic_candidates=(), previous_trays=None, tray_epoch=None,
               tray_attempts=None, tracking=None, tray_ids=None, tray_versions=None, gate_live_memory=False,
               registration_homography=None, tray_core_references=None, frozen_masks=None, profile_stages=False,
               static_reuse_epochs=None, static_wake_reasons=None, static_references=None, static_clipped_ids=(),
               reused_trays=None):
        if self.busy:
            raise RuntimeError("A SAM3 request is already in flight")
        self.request = {"kind": kind, "frame": frame.copy() if frame is not None else None,
                        "metadata": dict(metadata) if metadata is not None else None,
                         "registration_homography": deepcopy(registration_homography),
                        "prompt": prompt, "generation": generation, "clicks": deepcopy(clicks),
                        "prediction": deepcopy(prediction) if kind in ("automatic_recovery", "recovery_commit") else prediction,
                        "raw_frame": raw_frame.copy() if raw_frame is not None else None,
                        "calibration_token": calibration_token,
                        "recovery_candidate": recovery_candidate, "recovery_object_id": recovery_object_id,
                        "recovery_unit_id": recovery_unit_id, "target_revision": target_revision,
                        "automatic_request": automatic_request, "automatic_candidates": tuple(automatic_candidates),
                        "tray_epoch": tray_epoch, "tray_attempts": tray_attempts, "tracking": tracking,
                        "tray_core_references": tray_core_references, "frozen_masks": frozen_masks,
                        "profile_stages": profile_stages, "static_reuse_epochs": static_reuse_epochs,
                        "static_wake_reasons": static_wake_reasons, "static_references": static_references,
                        "static_clipped_ids": static_clipped_ids, "reused_trays": reused_trays,
                        "tray_ids": tray_ids, "tray_versions": tray_versions, "gate_live_memory": gate_live_memory,
                        "facing_references": dict(self.facing_references), "facing_excluded": tuple(self.facing_excluded),
                        "facing_fronts": deepcopy(self.facing_fronts), "facing_states": deepcopy(self.facing_states),
                        "previous_trays": deepcopy({obj: tray for obj, tray in (previous_trays or {}).items()
                                                    if obj not in self.facing_excluded}),
                        "tray_context": deepcopy(self.tray_context if tray_context is None else tray_context)}
        if ((self.tracker_name == "edgetam" and kind in ("propagate", "automatic_recovery", "recovery_commit"))
                or (self.tracker_name == "cutie" and kind == "propagate")):
            dormant = tuple(self.dormant_snapshot()) if self.dormant_stop_propagation else ()
            self.request["excluded_dormant_object_ids"] = dormant
            self.request["excluded_object_ids"] = self.excluded_snapshot(dormant)
        self.request["submitted_at"] = perf_counter()
        self.future = self.executor.submit(self._recorded_run if self.timing_dir is not None else self._run, self.request)

    def commit_facing(self, request, object_ids=None):
        """Owner-thread commit after generation/calibration and observation acceptance."""
        for obj, state in request.get("next_facing_states", {}).items():
            if object_ids is not None and obj not in object_ids:
                continue
            reference = self.facing_references.get(obj)
            if reference is not None and reference["reference_id"] == state["reference_id"]:
                self.facing_states[obj] = state

    def poll(self):
        if self.future is None or not self.future.done():
            return None
        future, request = self.future, self.request
        self.future = self.request = None
        if future.cancelled():
            return request, None, CancelledError()
        # Re-raising here would attach this frame (and its Future) to the error.
        error = future.exception()
        if isinstance(error, Exception):
            return request, None, error
        return request, future.result(), None

    def close(self):
        if self.future is not None:
            self.future.cancel()
        self.clear_terrain_session()
        self.executor.shutdown(wait=self.experimental_recovery)
