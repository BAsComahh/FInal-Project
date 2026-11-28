"""Serialize model operations outside the playback/UI thread."""

from concurrent.futures import CancelledError, ThreadPoolExecutor
from copy import copy, deepcopy
import ctypes
from ctypes import wintypes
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
from components.sam3.video import VideoPredictor
from components.tracking import create_tracker
from components.tracking.edgetam import bind_cuda_device, video_session_diagnostics
from components.boundary_detection.tray.temporal import TrayStability


def _process_memory_mib():
    try:
        class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD),
                ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        psapi = ctypes.WinDLL("psapi", use_last_error=True)
        psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESS_MEMORY_COUNTERS), wintypes.DWORD]
        psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        counters = _PROCESS_MEMORY_COUNTERS(cb=ctypes.sizeof(_PROCESS_MEMORY_COUNTERS))
        if psapi.GetProcessMemoryInfo(kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb):
            return {
                "working_set_mib": round(counters.WorkingSetSize / (1024 ** 2), 2),
                "peak_working_set_mib": round(counters.PeakWorkingSetSize / (1024 ** 2), 2),
                "commit_mib": round(counters.PagefileUsage / (1024 ** 2), 2),
                "peak_commit_mib": round(counters.PeakPagefileUsage / (1024 ** 2), 2),
                "nonpaged_pool_kib": round(counters.QuotaNonPagedPoolUsage / 1024, 2),
            }
    except Exception:
        pass
    return {}


def _gpu_memory_diagnostics(device):
    try:
        import torch

        if not torch.cuda.is_available():
            return {"available": False, "device": str(device or "cpu")}
        target = torch.device(device) if device and str(device).startswith("cuda") else torch.device(f"cuda:{torch.cuda.current_device()}")
        idx = target.index if target.index is not None else torch.cuda.current_device()
        return {
            "available": True,
            "device": f"cuda:{idx}",
            "thread_current_device": f"cuda:{torch.cuda.current_device()}",
            "gpu_name": torch.cuda.get_device_name(idx),
            "allocated_mib": round(torch.cuda.memory_allocated(idx) / (1024 ** 2), 2),
            "reserved_mib": round(torch.cuda.memory_reserved(idx) / (1024 ** 2), 2),
            "max_allocated_mib": round(torch.cuda.max_memory_allocated(idx) / (1024 ** 2), 2),
        }
    except Exception as error:
        return {"available": False, "device": str(device), "error": str(error)}


def _point_ids(clicks):
    groups = {}
    for click in clicks:
        groups.setdefault(click["object_id"], []).append(click["click_id"])
    return groups


def _detached_candidate_error(error):
    # The request owns this error, so its traceback must not retain the worker frame.
    error.__cause__ = error.__context__ = None
    return error.with_traceback(None)


class TaskWorker:
    """One in-flight request; playback never waits for its result."""

    def __init__(self, model_id="facebook/sam3", device=None, *, profile=False, tray_search=config.DEFAULT_TRAY_SEARCH,
                 tracker=DEFAULT_TRACKER, tracker_model=None, tracker_cache=None):
        if tray_search not in ("adaptive", "full", "local"):
            raise ValueError("tray_search must be adaptive, full or local")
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
            self.timing_dir = PROJECT_ROOT / "outputs/tracking_comparison" / f"sam_{uuid4().hex[:12]}"
            self.timing_dir.mkdir(parents=True)
            runtime_cfg = (
                self.tracker.runtime_config()
                if self.tracker is not None and hasattr(self.tracker, "runtime_config")
                else {"model_precision": "float32", "inference_state_device": "cpu"}
            )
            run = {"model": model_id, "tracker": tracker,
                   "tracker_model": self.tracker.model_id if self.tracker is not None else model_id,
                   "requested_device": device, "profile": True, "tray_search": tray_search,
                   "tray_stability": vars(self.tray_stability),
                   "versions": {name: importlib.metadata.version(name) for name in ("torch", "transformers", "opencv-python")},
                   "model_precision": runtime_cfg["model_precision"],
                   "inference_state_device": runtime_cfg["inference_state_device"]}
            root = PROJECT_ROOT
            run["source_hashes"] = {name: hashlib.sha256((root / name).read_bytes()).hexdigest() for name in (
                "application/task_worker.py", "components/sam3/video/predictor.py", "components/boundary_detection/tray/detector.py",
                "components/boundary_detection/tray/batch.py", "components/boundary_detection/tray/temporal.py")}
            if self.tracker is not None:
                name = f"components/tracking/{tracker}.py"
                run["source_hashes"][name] = hashlib.sha256((root / name).read_bytes()).hexdigest()
            (self.timing_dir / "run.json").write_text(json.dumps(run, indent=2), encoding="utf-8")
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
            if self.tracker.source_frame != request["metadata"]["frame_index"]:
                raise ValueError("Automatic search requires the current tracking observation")
            initial = request["prediction"]
            occupied = np.zeros(request["frame"].shape[:2], bool)
            for obj, mask in zip(initial["object_ids"], initial["masks"]):
                if obj in batch["normal_ids"]:
                    occupied |= mask
            found = self.automatic.search(request["frame"], batch["reference_folder"], batch["targets"], occupied,
                                          prompt=batch["prompt"], detection_threshold=batch["detection_threshold"],
                                          similarity=batch["similarity"], margin=batch["margin"], cancelled=batch["cancelled"],
                                          alignment_targets=batch["unit_ids"])
            rows, masks = found["rows"], found["masks"]
            request["automatic_rows"] = rows
            prediction, candidates = None, {}
            from components.tracking.recovery import RecoveryCandidate
            # Commit raw automatic matches before supplemental ones, then seed reviews.
            for row in sorted(rows, key=lambda row: (not row["automatic"], row.get("aligned", False))):
                if batch["cancelled"].is_set():
                    break
                uid = row["unit_id"]
                if uid not in batch["unit_ids"]:
                    continue
                index, obj = row["candidate_id"], row["object_id"]
                if index is None:
                    continue
                try:
                    if np.any(masks[index] & occupied):
                        raise ValueError("Candidate overlaps an occupied normal unit")
                    if row["automatic"]:
                        def mark_consumed():
                            with batch["decision_lock"]:
                                if batch["cancelled"].is_set() or batch["unit_decisions"].get(uid) == "manual":
                                    raise ValueError("Automatic recovery was cancelled for this unit")
                                batch["unit_decisions"][uid] = "applying"
                                request["automatic_consumed"].append(obj)

                        prediction = self.tracker.update_mask(request["frame"], obj, masks[index],
                            source_frame=request["metadata"]["frame_index"], on_consumed=mark_consumed)
                        request["automatic_applied"].append(obj)
                        if prediction["masks"][prediction["object_ids"].index(obj)].any():
                            occupied |= masks[index]
                    else:
                        if index not in candidates:
                            candidate = RecoveryCandidate()
                            candidate.requires_continuity = True
                            candidate.seed_mask(self.tracker, request["frame"], masks[index], request["metadata"]["frame_index"])
                            candidates[index] = candidate
                        row["candidate"] = candidates[index]
                except Exception as error:
                    if obj in request["automatic_consumed"]:
                        row["update_error"] = str(error) or type(error).__name__
                    row["reason"] = f"Recovery requires manual input: {error}"
            return prediction
        except Exception as error:
            request["automatic_error"] = str(error)
            return None

    def diagnostics(self, request=None):
        device = self.predictor.device or (getattr(self.tracker, "device", None) if self.tracker is not None else None)
        candidates = () if request is None else request.get("automatic_candidates", ())
        manual = None if request is None else request.get("recovery_candidate")
        return {
            "process_memory": _process_memory_mib(),
            "gpu": _gpu_memory_diagnostics(device),
            "predictor_session": video_session_diagnostics(getattr(self.predictor, "session", None)),
            "tracker_session": video_session_diagnostics(getattr(self.tracker, "session", None)) if self.tracker is not None else None,
            "automatic_candidates": len(candidates),
            "sam3_shared_weight_bytes": self.sam3_shared_weight_bytes,
            "manual_candidate": bool(manual is not None and getattr(getattr(manual, "backend", None), "session", None) is not None),
        }

    def _run(self, request):
        started = perf_counter()
        kind = request["kind"]
        bind_cuda_device(self.predictor.device or (getattr(self.tracker, "device", None) if self.tracker is not None else None))
        try:
            if kind == "load":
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
                request["runtime_diagnostics"] = self.last_diagnostics = self.diagnostics(request)
                return None
            if kind == "prepare":
                self.predictor.prepare_initial_frame(request["frame"], source_frame=request["metadata"]["frame_index"])
                request["runtime_diagnostics"] = self.last_diagnostics = self.diagnostics(request)
                return None
            if kind == "reset":
                self.predictor.reset()
                if self.tracker is not None:
                    self.tracker.reset()
                    self.tracker_initialized = False
                self.prompts.clear()
                if self.automatic is not None:
                    self.automatic.references.clear()
                self.facing_references.clear()
                self.facing_states.clear()
                self.facing_fronts.clear()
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
                prediction = backend.initialize(request["frame"], initial["object_ids"], initial["masks"],
                                                source_frame=request["metadata"]["frame_index"])
                if self.tracker is not None:
                    self.predictor.reset()
                self.tracker_initialized = True
            elif kind == "recalibrate":
                backend = copy(self.tracker if self.tracker is not None else self.predictor)
                # Detach the session before reset: the old backend remains valid until commit.
                if hasattr(backend, "session"):
                    backend.session = None
                backend.reset()
                initial = request["prediction"]
                recovery = {"recoverable_ids": initial["unseeded_ids"]} if self.tracker_name == "edgetam" else {}
                prediction = backend.initialize(request["frame"], initial["object_ids"], initial["masks"],
                                                source_frame=request["metadata"]["frame_index"], **recovery)
                request["new_backend"] = backend
            elif kind == "propagate":
                if not self.tracker_initialized:
                    raise ValueError("Finish the registered-mask handoff before tracking")
                backend = self.tracker if self.tracker is not None else self.predictor
                prediction = backend.propagate(request["frame"],
                    source_frame=request["metadata"]["frame_index"])
                candidate = request.get("recovery_candidate")
                if candidate is not None:
                    if candidate.cancelled.is_set():
                        candidate.release()
                    else:
                        try:
                            request["candidate_result"] = candidate.advance(request["frame"], request["metadata"]["frame_index"])
                        except Exception as error:
                            request["candidate_error"] = _detached_candidate_error(error)
                request["automatic_updates"] = []
                for candidate in request.get("automatic_candidates", ()):
                    if candidate.cancelled.is_set():
                        candidate.release()
                        continue
                    try:
                        result = candidate.advance(request["frame"], request["metadata"]["frame_index"])
                        request["automatic_updates"].append((candidate, result, None))
                    except Exception as error:
                        request["automatic_updates"].append((candidate, None, _detached_candidate_error(error)))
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
                candidate = request["recovery_candidate"]
                result = candidate.advance(request["frame"], request["metadata"]["frame_index"])
                mask = result["masks"][0]
                if not mask.any():
                    raise ValueError("Candidate disappeared before confirmation. Retry on a visible target.")
                candidate._check()
                prompt = request.get("prompt") or {}
                normal_ids = prompt.get("normal_ids", [])
                normal_labels = prompt.get("normal_labels") or {}
                if normal_ids:
                    if self.tracker.source_frame != request["metadata"]["frame_index"] or request.get("prediction") is None:
                        raise ValueError("Wait for matching normal-unit observations before confirming recovery")
                    cand_area = int(np.count_nonzero(mask))
                    occupied = np.zeros(mask.shape, bool)
                    conflicts = []
                    for obj, other in zip(request["prediction"]["object_ids"], request["prediction"]["masks"]):
                        if obj not in normal_ids:
                            continue
                        occupied |= other
                        inter = int(np.count_nonzero(mask & other))
                        if inter == 0:
                            continue
                        other_area = int(np.count_nonzero(other))
                        ratio = max(inter / max(1, cand_area), inter / max(1, other_area))
                        if ratio >= config.RECOVERY_OVERLAP_REJECT_RATIO:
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
                def mark_consumed():
                    candidate._check()
                    request["recovery_consumed"] = True

                prediction = self.tracker.update_mask(request["frame"], request["recovery_object_id"], mask,
                    source_frame=request["metadata"]["frame_index"], on_consumed=mark_consumed)
                request["recovery_applied"] = True
                candidate.release()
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
        if prediction is not None:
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
            record["tray_attempts"] = {obj: {key: row.get(key) for key in
                ("attempted", "seconds", "error", "reuse_check")} | {
                    "baseline_frame_index": (row.get("fit_sample") or {}).get("frame_index"),
                    "baseline_timestamp_seconds": (row.get("fit_sample") or {}).get("timestamp_seconds")}
                for obj, row in (request.get("tray_attempts") or {}).items()}
        if request["kind"] == "automatic_recovery":
            record.update(automatic_applied=request.get("automatic_applied", []),
                          automatic_error=request.get("automatic_error"),
                          automatic_rows=[{key: row.get(key) for key in ("unit_id", "reason", "top_two_margin")}
                                          for row in request.get("automatic_rows", [])])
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

    def submit(self, kind, *, frame=None, metadata=None, prompt=None, generation=0, clicks=None, prediction=None,
               tray_context=None, raw_frame=None, calibration_token=None, recovery_candidate=None, recovery_object_id=None,
               automatic_request=None, automatic_candidates=(), previous_trays=None, tray_epoch=None,
               tray_attempts=None, tracking=None, tray_ids=None, tray_versions=None):
        if self.busy:
            raise RuntimeError("A SAM3 request is already in flight")
        self.request = {"kind": kind, "frame": frame.copy() if frame is not None else None,
                        "metadata": dict(metadata) if metadata is not None else None,
                        "prompt": prompt, "generation": generation, "clicks": deepcopy(clicks),
                        "prediction": deepcopy(prediction) if kind in ("automatic_recovery", "recovery_commit") else prediction,
                        "raw_frame": raw_frame.copy() if raw_frame is not None else None,
                        "calibration_token": calibration_token,
                        "recovery_candidate": recovery_candidate, "recovery_object_id": recovery_object_id,
                        "automatic_request": automatic_request, "automatic_candidates": tuple(automatic_candidates),
                        "tray_epoch": tray_epoch, "tray_attempts": tray_attempts, "tracking": tracking,
                        "tray_ids": tray_ids, "tray_versions": tray_versions,
                        "facing_references": dict(self.facing_references), "facing_excluded": tuple(self.facing_excluded),
                        "facing_fronts": deepcopy(self.facing_fronts), "facing_states": deepcopy(self.facing_states),
                        "previous_trays": deepcopy({obj: tray for obj, tray in (previous_trays or {}).items()
                                                    if obj not in self.facing_excluded}),
                        "tray_context": deepcopy(self.tray_context if tray_context is None else tray_context)}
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
        self.executor.shutdown(wait=False, cancel_futures=True)
