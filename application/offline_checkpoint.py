"""Immutable, trusted same-build checkpoints for the offline EdgeTAM runner."""

import argparse
from contextlib import closing
from hashlib import file_digest, sha256
from importlib.metadata import PackageNotFoundError, version
import json
from math import floor, isfinite
import os
from pathlib import Path
import pickle
import shutil
import sqlite3
import sys
from tempfile import TemporaryDirectory

import cv2
import numpy as np

from application import config
from components.file_io import rename_path
from components.history import HistoryStore
from components.torch_runtime import bind_cuda_device, resolve_device
from components.tracking.edgetam import _MODEL_ID, _REVISION
from components.tracking.edgetam_checkpoint import TRANSFORMERS_VERSION, capture_tracker, restore_tracker
from components.tracking.recovery import RecoveryCandidate

FORMAT = 1
_INDEX = "checkpoint.json"
_DATA = "state.pickle"
_TENSORS = "tensors.pt"
_REFERENCES = "references"
_HISTORY = "history.sqlite3"
_GAME = ("board", "units", "rules", "current", "history", "calibrations", "tracking",
         "reference_folder", "global_history", "motion_recorder", "_history_sequence", "_history_latest_time")
_SESSION = ("start", "registration_start_frame", "initial_frame", "prediction_raw_frame",
            "generation", "tray_versions", "_geometry_visible", "last_submitted_frame", "note")
_WORKER = ("facing_references", "facing_states", "facing_fronts", "facing_excluded",
           "tray_context", "last_diagnostics", "prompts")
_POLICY = ("episodes", "_b08_failure_times", "sequences", "last_main", "_seq", "events")
_CANDIDATE = ("prediction", "seed_frame", "seed_point", "seed_prompt_added",
              "requires_continuity", "owner_releases")
_HISTORY_STATE = ("metadata", "saved_sequence", "_frames", "_active_frames", "_calibrations")
_REGISTRATION = ("clicks", "next_click_id", "unconfirmed", "_sam_masks", "_manual_masks", "_manual_edits")
_TRAY_CORE = ("scope", "references", "last_intervention", "last_observation")


def _select(owner, keys):
    return {key: getattr(owner, key) for key in keys}


def _assign(owner, state, keys):
    if state.keys() != set(keys):
        raise ValueError(f"Incompatible checkpoint state for {type(owner).__name__}")
    for key, value in state.items():
        setattr(owner, key, value)


def _digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def _inventory(root, paths):
    return {path.relative_to(root).as_posix(): _digest(path) for path in sorted(paths)}


def _tree(root):
    return (path for path in root.rglob("*") if path.is_file())


def _stable_hash(data):
    return sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def source_guard(archive, video, *, video_path):
    """Hash the supplied registration and the code that executes the continuation."""
    root = Path(__file__).resolve().parents[1]
    code = (path for folder in ("application", "components") for path in _tree(root / folder)
            if path.suffix in (".py", ".toml"))
    sidecar = Path(video_path).resolve().with_suffix(".source.json")
    registration = _inventory(archive, _tree(archive))
    if not {"prompts.json", "units.json", "instances.json", "frame.png", "overlay.png"} <= registration.keys():
        raise ValueError("Cannot fingerprint the complete source registration archive")
    return {"video": video, "registration": _stable_hash(registration),
            "code": _stable_hash(_inventory(root, code)), "source_provenance": _digest(sidecar) if sidecar.is_file() else None}


def pin_model_sources(worker):
    """Resolve the actual local assets before loading checkpoint-mode model wrappers."""
    from huggingface_hub import try_to_load_from_cache

    tracker = worker.tracker
    if tracker.model_id != _MODEL_ID:
        path = Path(tracker.model_id)
        if not path.is_dir():
            raise ValueError("Offline checkpoints require default pinned EdgeTAM or a local tracker snapshot")
        tracker.model_id = str(path.resolve())
    engine = worker.automatic
    wrappers = (worker.predictor,) + ((engine.segmenter, engine.extractor) if engine is not None else ())
    for wrapper in wrappers:
        path = Path(wrapper.model_id)
        if path.is_dir():
            wrapper.model_id = str(path.resolve())
            continue
        config = try_to_load_from_cache(wrapper.model_id, "config.json")
        if isinstance(config, str) and Path(config).parent.parent.name == "snapshots":
            wrapper.model_id = str(Path(config).parent.resolve())
        elif wrapper is worker.predictor:
            raise ValueError(f"Cannot resolve a local snapshot for {wrapper.model_id}")


def _model(wrapper, local, pinned=None):
    if wrapper.model is None:
        return {"available": False}
    path = Path(wrapper.model_id)
    if path.is_dir():
        if path not in local:
            local[path] = _stable_hash(_inventory(path, _tree(path)))
        return {"local": local[path]}
    if pinned is None:
        raise ValueError(f"Cannot verify the loaded checkpoint assets for {wrapper.model_id}")
    return {"id": wrapper.model_id, "revision": pinned}


def _version(name):
    try:
        return version(name)
    except PackageNotFoundError:
        return None


def runtime_guard(session):
    """Use resolved model and runtime identities, including effective execution device."""
    import torch

    worker = session.worker
    target = resolve_device(worker.tracker.device)
    tracker_config = worker.tracker.runtime_config()
    tracker_config["inference_state_device"] = resolve_device(tracker_config["inference_state_device"]).type
    libraries = {name: _version(name) for name in ("transformers", "torch", "torchvision", "numpy",
                                                  "Pillow", "timm", "scipy", "safetensors", "huggingface-hub")}
    if libraries["transformers"] != TRANSFORMERS_VERSION:
        raise ValueError(f"Offline EdgeTAM checkpoints require Transformers {TRANSFORMERS_VERSION}")
    facing = worker.facing
    engine = worker.automatic
    local = {}
    guard = {
        "python": sys.version, "libraries": libraries, "opencv": sha256(cv2.getBuildInformation().encode()).hexdigest(),
        "accelerator": torch.cuda.get_device_name(target) if target.type == "cuda" else target.type,
        "cuda": torch.version.cuda, "hip": torch.version.hip,
        "tracker": _model(worker.tracker, local, _REVISION if worker.tracker.model_id == _MODEL_ID else None),
        "tracker_config": tracker_config, "predictor": _model(worker.predictor, local),
        "automatic": None if engine is None else {
            "segmenter": _model(engine.segmenter, local), "extractor": _model(engine.extractor, local),
            "loaded": engine.load_error is None,
        },
        "facing": None if facing is None or facing.model is None else
            _stable_hash(_inventory(facing.cache, (
                *(path for path in _tree(facing.cache / "source") if path.suffix == ".py"),
                *(_tree(facing.cache / "models")),
            ))),
        "policy": session.automatic_recovery.policy, "overlap": float(session.auto_recovery_overlap),
        "gate": worker.memory_gate_mode, "tray_search": worker.tray_search,
        "disappearance_seconds": session.disappearance_seconds, "inference_fps": session.inference_fps,
        "motion": session.data.motion_recorder.parameters,
    }
    if session._tray_core_enabled():
        guard["tray_core_guard"] = True
    if session.static_units is not None:
        guard.update(static_unit_reuse=True, static_reuse_predicate=session.static_units.predicate,
                     static_reuse_heartbeat_interval=session.static_units.heartbeat_interval,
                     static_reuse_neighbor_margin_px=config.STATIC_REUSE_NEIGHBOR_MARGIN_PX,
                     static_reuse_neighbor_mode=session.static_units.neighbor_mode,
                     static_reuse_policy_version=3)
    return guard


class _StateWriter(pickle.Pickler):
    def __init__(self, file):
        super().__init__(file, protocol=5)
        import torch

        self.torch = torch
        self.tensors = []
        self.tensor_ids = {}

    def persistent_id(self, value):
        if isinstance(value, self.torch.Tensor):
            if id(value) not in self.tensor_ids:
                index = len(self.tensors)
                self.tensor_ids[id(value)] = index
                # A slice can retain the storage for a dense object batch.
                self.tensors.append((value.device.type, value.detach().to("cpu", copy=True)))
            return "tensor", self.tensor_ids[id(value)]
        if isinstance(value, self.torch.nn.Module):
            raise ValueError("A checkpoint cannot contain model objects")
        return None


class _StateReader(pickle.Unpickler):
    def __init__(self, file, tensors, device):
        super().__init__(file)
        self.tensors = tensors
        self.device = resolve_device(device)
        self.loaded = {}

    def persistent_load(self, identifier):
        kind, index = identifier
        if kind != "tensor":
            raise pickle.UnpicklingError("Unknown checkpoint payload reference")
        if index not in self.loaded:
            origin, tensor = self.tensors[index]
            if origin not in ("cpu", self.device.type):
                raise ValueError("Checkpoint tensor placement is incompatible")
            self.loaded[index] = tensor if origin == "cpu" else tensor.to(self.device)
        return self.loaded[index]


def _write_state(root, state):
    with (root / _DATA).open("xb") as stream:
        writer = _StateWriter(stream)
        writer.dump(state)
    writer.torch.save(writer.tensors, root / _TENSORS)


def _read_state(root, device):
    import torch

    bind_cuda_device(device)
    tensors = torch.load(root / _TENSORS, map_location="cpu", weights_only=True)
    with (root / _DATA).open("rb") as stream:
        return _StateReader(stream, tensors, device).load()


def _capture_models(worker, recovery):
    candidates, records = [], {}
    indices = {}
    for uid, record in recovery.records.items():
        row = dict(record)
        if (candidate := row.get("candidate")) is not None:
            if candidate not in indices:
                if candidate.cancelled.is_set() or candidate.backend is None:
                    raise ValueError(f"Checkpoint contains a cancelled or uninitialized offer for {uid}")
                indices[candidate] = len(candidates)
                candidates.append((_select(candidate, _CANDIDATE), capture_tracker(candidate.backend)))
            row["candidate"] = indices[candidate]
        records[uid] = row
    engine = worker.automatic
    return {"main": capture_tracker(worker.tracker), "records": records, "candidates": candidates,
            "engine": None if engine is None else (engine._references, engine._images, engine.load_error)}


def _restore_models(worker, recovery, state, old_folder, folder):
    restore_tracker(worker.tracker, state["main"])
    candidates = []
    for fields, backend in state["candidates"]:
        candidate = RecoveryCandidate()
        _assign(candidate, fields, _CANDIDATE)
        candidate.backend = restore_tracker(worker.tracker.clone_detached(), backend)
        candidates.append(candidate)
    for record in state["records"].values():
        if record.get("candidate") is not None:
            record["candidate"] = candidates[record["candidate"]]
    recovery.records = state["records"]
    if state["engine"] is not None:
        references, images, worker.automatic.load_error = state["engine"]
        worker.automatic._references = {
            (folder / key.relative_to(old_folder), uid, digest): vector
            for (key, uid, digest), vector in references.items()
        }
        cache = worker.automatic._images
        for key, (_, digest, image) in images.items():
            destination = folder / key.relative_to(old_folder)
            stamp = destination.stat()
            cache[destination] = ((stamp.st_mtime_ns, stamp.st_ctime_ns, stamp.st_size), digest, image)


def _backup(store, destination):
    with closing(sqlite3.connect(store.path.resolve().as_uri() + "?mode=ro", uri=True)) as source, \
            closing(sqlite3.connect(destination)) as target:
        source.backup(target)
        target.execute("PRAGMA journal_mode=DELETE")
        prefix = target.execute("SELECT MIN(sequence), MAX(sequence), COUNT(*) FROM observations").fetchone()
        if prefix != (1, store.saved_sequence, store.saved_sequence):
            raise ValueError("Committed history is not the complete checkpoint prefix")


def _copy_references(folder, destination):
    destination.mkdir()
    for path in folder.iterdir():
        if path.is_dir() and (path.name.startswith("object_") or path.name == "replay_frames"):
            shutil.copytree(path, destination / path.name)
        elif path.name in ("frame.png", "overlay.png", "instances.json", "prompts.json", "units.json", "scene.json",
                           "automatic_recovery.jsonl"):
            shutil.copy2(path, destination / path.name)


def _frame_digest(frame):
    return sha256(np.ascontiguousarray(frame)).hexdigest()


def _write_capsule_payload(folder, source_references, store, state, manifest):
    references = folder / _REFERENCES
    _copy_references(source_references, references)
    _backup(store, references / _HISTORY)
    _write_state(folder, state)
    manifest["files"] = _inventory(folder, _tree(folder))


def save(session, root, second, guards):
    """Capture at a completed sample boundary, then publish the new capsule once."""
    data, worker, trays = session.data, session.worker, session.trays
    recovery, manual, registration = session.automatic_recovery, session.recovery, session.registration
    store = data.history_store
    if (not session.offline_sampling or not worker.tracker_initialized or not session.playback_started
            or session.closed or session.model_failed or session.playing or session.pending_play or worker.busy
            or worker.predictor.session is not None
            or worker.request is not None or trays.busy or trays.request is not None or session.pending_trays
            or session._offline_pending_frame or recovery.batch is not None or manual.active or manual.busy
            or manual.pending_binding is not None or manual._candidate is not None
            or session.needs_load or session.needs_reset or session.needs_prepare or session.calibration.active
            or session.calibration._detection is not None or registration.pending_clicks
            or registration.pending_update is not None or registration.updating_points or session.retired_histories
            or (session.experimental_recovery and recovery.main_ready)
            or any(state.recovery_phase in ("queued", "searching") for state in data.tracking.values())):
        raise ValueError("Offline checkpoint requires a quiescent accepted sample")
    if (store.pending_count or store.error or store._future is not None
            or store.saved_sequence != data._history_sequence or store.saved_sequence < 1):
        raise ValueError("Offline checkpoint requires committed, contiguous history")
    if session.experimental_recovery:
        recovery.sync_manifests()
        if recovery._pending_journal or recovery._journal_offset is not None or recovery.manifests_pending:
            raise ValueError("Offline checkpoint requires a flushed recovery journal")

    frame = session.source.frame_index
    if (frame != session.registration_start_frame + floor(second * session.source.fps)
            or frame != worker.tracker.source_frame or frame != data.current.prediction_metadata["frame_index"]):
        raise ValueError("Checkpoint source, model, observation, and schedule disagree")
    # Untracked candidate releases are submitted directly to the serial executor.
    models = worker.executor.submit(_capture_models, worker, recovery).result()
    state = {"game": _select(data, _GAME), "session": _select(session, _SESSION),
             "video_path": session.source.metadata_path,
             "worker": _select(worker, _WORKER), "registration": _select(registration, _REGISTRATION),
             "trays": _select(trays, ("epoch", "attempts")), "history": _select(store, _HISTORY_STATE),
             "policy": _select(recovery, _POLICY) if session.experimental_recovery else None, "models": models}
    if session.static_units is not None:
        state["static_units"] = session.static_units.export_state()
    if session._tray_core_enabled():
        state["tray_core_guard"] = _select(session.tray_core_guard, _TRAY_CORE)
    destination = root / f"checkpoint-{second:06d}"
    if destination.exists():
        raise FileExistsError(f"Checkpoint already exists: {destination}")
    root.mkdir(parents=True, exist_ok=True)
    manifest = {"version": FORMAT, "frame": frame, "second": second, "fps": session.source.fps,
                "start_frame": session.registration_start_frame, "raw_frame": _frame_digest(session.source.frame),
                "history_cutoff": store.saved_sequence, "policy_cutoff": getattr(recovery, "_seq", 0),
                "guards": guards}
    if os.name == "nt":
        # Windows can deny a directory rename while a descendant file is open.
        destination.mkdir(exist_ok=False)
        _write_capsule_payload(destination, data.reference_folder, store, state, manifest)
        pending = destination / ".checkpoint.json.pending"
        with pending.open("x", encoding="utf-8") as stream:
            json.dump(manifest, stream, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        rename_path(pending, destination / _INDEX)
    else:
        with TemporaryDirectory(prefix=".pending-", dir=root) as workspace:
            draft = Path(workspace) / "capsule"
            draft.mkdir()
            _write_capsule_payload(draft, data.reference_folder, store, state, manifest)
            (draft / _INDEX).write_text(json.dumps(manifest, indent=2), encoding="utf-8")
            draft.rename(destination)
    return destination, manifest


def inspect(root, guards):
    """Reject incompatible or damaged files before loading the trusted state."""
    root = Path(root).resolve()
    index = root / _INDEX
    meta = json.loads(index.read_text(encoding="utf-8"))
    if not isinstance(meta, dict) or meta.get("version") != FORMAT:
        raise ValueError("Unsupported offline checkpoint version")
    if (not isinstance(meta.get("guards"), dict) or not isinstance(meta.get("files"), dict)
            or not {"runtime", *guards} <= meta["guards"].keys()
            or not {_DATA, _TENSORS, f"{_REFERENCES}/{_HISTORY}"} <= meta["files"].keys()
            or any(type(meta.get(key)) is not int or meta[key] < 0
                   for key in ("frame", "second", "start_frame", "history_cutoff", "policy_cutoff"))
            or type(meta.get("fps")) not in (float, int) or not isfinite(meta["fps"]) or meta["fps"] < 1
            or not isinstance(meta.get("raw_frame"), str) or len(meta["raw_frame"]) != 64):
        raise ValueError("Invalid offline checkpoint manifest")
    for key, expected in guards.items():
        if meta["guards"].get(key) != expected:
            raise ValueError(f"Offline checkpoint {key} is incompatible")
    entries = list(root.rglob("*"))
    if any(path.is_symlink() or not path.resolve().is_relative_to(root) for path in entries):
        raise ValueError("Offline checkpoint contains redirected files")
    if meta["files"] != _inventory(root, (path for path in entries if path.is_file() and path != index)):
        raise ValueError("Offline checkpoint file checksum or inventory mismatch")
    return meta


def restore(session, root, meta, guard):
    """Reopen a private history fork and transplant into fresh loaded models."""
    saved_guard = meta["guards"]["runtime"]
    if saved_guard != guard:
        changed = sorted(key for key in saved_guard.keys() | guard.keys() if saved_guard.get(key) != guard.get(key))
        raise ValueError(f"Offline checkpoint runtime differs in: {", ".join(changed)}")
    worker, recovery, data = session.worker, session.automatic_recovery, session.data
    source = session.source
    if (source.fps != meta["fps"] or not 0 <= meta["frame"] < source.frame_count
            or meta["frame"] != meta["start_frame"] + floor(meta["second"] * source.fps)):
        raise ValueError("Offline checkpoint source grid is incompatible")
    decoded = source.read_frame(meta["frame"])
    if _frame_digest(decoded) != meta["raw_frame"]:
        raise ValueError("Offline checkpoint source frame differs from fresh decoding")
    state = worker.executor.submit(_read_state, root, worker.tracker.device).result()
    # Source provenance must remain stable for a movement that crosses this boundary.
    source.metadata_path = state["video_path"]
    folder = session.output_dir / _REFERENCES
    shutil.copytree(root / _REFERENCES, folder)
    _assign(data, state["game"], _GAME)
    previous = data.reference_folder.resolve()
    data.reference_folder = folder
    for calibration in data.calibrations:
        if calibration["reference_folder"] == previous:
            calibration["reference_folder"] = folder
    history = state["history"]
    history["metadata"]["reference_folder"] = str(folder)
    for calibration in history["_calibrations"].values():
        if calibration["reference_folder"] == previous:
            calibration["reference_folder"] = folder
    if data._history_sequence != meta["history_cutoff"] or history["saved_sequence"] != meta["history_cutoff"]:
        raise ValueError("Offline checkpoint history cutoff mismatch")
    store = HistoryStore(folder / _HISTORY, history["metadata"])
    _assign(store, history, _HISTORY_STATE)
    for image in store._frames.values():
        image.setflags(write=False)
    data.history_store = store
    _assign(session, state["session"], _SESSION)
    _assign(worker, state["worker"], _WORKER)
    _assign(session.trays, state["trays"], ("epoch", "attempts"))
    if session.static_units is not None:
        session.static_units.import_state(state["static_units"])
    if session._tray_core_enabled():
        _assign(session.tray_core_guard, state["tray_core_guard"], _TRAY_CORE)
        for ref in session.tray_core_guard.references.values():
            ref.core.setflags(write=False)
            ref.template.setflags(write=False)
    _assign(session.registration, state["registration"], _REGISTRATION)
    if state["policy"] is not None:
        _assign(recovery, state["policy"], _POLICY)
        if recovery._seq != meta["policy_cutoff"]:
            raise ValueError("Offline checkpoint recovery journal cutoff mismatch")
        recovery.manifests_pending = True
    worker.executor.submit(_restore_models, worker, recovery, state["models"], previous, folder).result()
    if (session.registration_start_frame != meta["start_frame"] or worker.tracker.source_frame != meta["frame"]
            or data.current.prediction_metadata["frame_index"] != meta["frame"]):
        raise ValueError("Restored checkpoint frame mismatch")
    worker.tracker_initialized = session.startup_ready = session.playback_started = True
    return store


# Acceptance reads only portable offline output. It never deserializes checkpoint state.
def _result(path):
    from .offline import MANIFEST

    root = Path(path).resolve()
    manifest = json.loads((root / MANIFEST).read_text(encoding="utf-8"))
    history = (root / manifest["history"]).resolve()
    if (manifest.get("version") != 1 or manifest.get("status") not in ("complete", "source_end")
            or not history.is_relative_to(root) or not history.is_file()):
        raise ValueError(f"Invalid or unfinished offline result: {root}")
    return root, manifest, history


def _logical(value):
    if isinstance(value, dict):
        return {key: _logical(item) for key, item in value.items()
                if key not in ("video", "reference_folder", "accepted_at", "task_submitted_at",
                               "task_completed_at", "timings_seconds", "inference_seconds")}
    if isinstance(value, list):
        return [_logical(item) for item in value]
    return value


def _sample_index(manifest):
    rows = manifest["samples"]
    grid, fps = manifest["source_grid"], manifest["fps"]
    if (not rows or rows[0]["frame"] != manifest["start_frame"]
            or any(row["second"] != i or row["frame"] != grid["start_frame"] + floor(
                (grid["second_offset"] + i) * fps) for i, row in enumerate(rows))):
        raise ValueError("Missing or out-of-order original-grid samples")
    index = {row["frame"]: row["second"] for row in rows}
    if len(index) != len(rows):
        raise ValueError("Duplicate absolute source frame in result")
    return index


def _read_sample(root, index, frame):
    with np.load(root / "samples" / f"{index[frame]:06d}.npz", allow_pickle=False) as sample:
        row, bits = json.loads(sample["row"].tobytes()), sample["bits"]
    ids, shape = row["ids"], tuple(row["shape"])
    if (not ids or len(ids) != len(set(ids)) or row["metadata"]["frame_index"] != frame
            or len(shape) != 3 or shape[0] != len(ids) or any(type(size) is not int or size <= 0 for size in shape)
            or bits.dtype != np.uint8 or bits.shape != ((int(np.prod(shape)) + 7) // 8,)
            or not np.unpackbits(bits, count=int(np.prod(shape))).any()):
        raise ValueError(f"Missing, empty, or invalid masks at absolute frame {frame} in {root}")
    return _logical(row), bits


def _logical_rows(connection, query, args=()):
    return [(*columns, _logical(json.loads(payload))) for *columns, payload in connection.execute(query, args)]


def _logical_history(history, cutoff, end_frame):
    with closing(sqlite3.connect(history.as_uri() + "?mode=ro", uri=True)) as connection:
        connection.execute("BEGIN")
        rows = _logical_rows(connection, """
            SELECT sequence, timestamp_seconds, calibration_version, payload
            FROM observations WHERE sequence BETWEEN 1 AND ? ORDER BY sequence
        """, (cutoff,))
        if len(rows) != cutoff:
            raise ValueError(f"Offline history has a missing prefix in {history}")
        observations = [row for row in rows if row[-1]["frame_index"] <= end_frame]
        if not observations or observations[-1][-1]["frame_index"] != end_frame:
            raise ValueError(f"No exact committed history cutoff for source frame {end_frame} in {history}")
        end_sequence = observations[-1][0]
        units = _logical_rows(connection, """
            SELECT sequence, unit_id, timestamp_seconds, payload
            FROM unit_history WHERE sequence <= ? ORDER BY sequence, unit_id
        """, (end_sequence,))
        events = _logical_rows(connection, """
            SELECT event_id, unit_id, kind, start_seconds, end_seconds, updated_sequence, payload
            FROM motion_events WHERE updated_sequence <= ? ORDER BY event_id
        """, (end_sequence,))
        calibrations = _logical_rows(connection, "SELECT version, payload FROM calibrations ORDER BY version")
        return observations, units, events, calibrations


def _logical_policy(manifest, frame):
    policy = manifest.get("recovery_policy_events", [])
    cutoff = manifest.get("recovery_policy_cutoff", 0)
    if [event["seq"] for event in policy] != list(range(1, cutoff + 1)):
        raise ValueError("Offline recovery journal has a missing prefix")
    return [_logical(event) for event in policy if event["source_frame_index"] <= frame]


def compare(continuous, branch, end_frame):
    """Compare an intact branch prefix and every sample through an absolute frame."""
    left, a, a_history = _result(continuous)
    right, b, b_history = _result(branch)
    checkpoint = b["resumed_from"]
    start_frame = checkpoint["frame"]
    ai, bi = _sample_index(a), _sample_index(b)
    if (a["video"] != b["video"] or a["fps"] != b["fps"]
            or a["source_grid"]["start_frame"] != b["source_grid"]["start_frame"]
            or a["source_grid"]["second_offset"] != 0 or b["source_grid"]["second_offset"] != checkpoint["second"]
            or a.get("recovery_policy") != b.get("recovery_policy")
            or not any(all(entry[key] == value for key, value in checkpoint.items()) for entry in a["checkpoints"])):
        raise ValueError("Results do not describe a continuation and its own checkpoint branch")
    wanted = [frame for frame in ai if start_frame <= frame <= end_frame]
    if (len(wanted) < 2 or wanted[0] != start_frame or wanted[-1] != end_frame
            or [frame for frame in bi if frame <= end_frame] != wanted):
        raise ValueError("Missing required absolute source frames in the compared interval")
    for frame in wanted:
        lhs, lhs_bits = _read_sample(left, ai, frame)
        rhs, rhs_bits = _read_sample(right, bi, frame)
        if lhs["ids"] != rhs["ids"] or lhs["shape"] != rhs["shape"] or not np.array_equal(lhs_bits, rhs_bits):
            raise ValueError(f"Ordered object IDs or mask bits differ at absolute frame {frame}")
        if lhs != rhs:
            fields = sorted(key for key in lhs.keys() | rhs.keys() if lhs.get(key) != rhs.get(key))
            raise ValueError(f"Observation, trays, or tracking differ at absolute frame {frame}: {fields}")
    if _logical_policy(a, end_frame) != _logical_policy(b, end_frame):
        raise ValueError("Logical recovery policy events differ")
    lhs_history = _logical_history(a_history, a["history_cutoff"], end_frame)
    rhs_history = _logical_history(b_history, b["history_cutoff"], end_frame)
    for name, lhs, rhs in zip(("observations", "unit history", "motion events", "calibrations"), lhs_history, rhs_history):
        if lhs != rhs:
            raise ValueError(f"Logical SQLite {name} differ through absolute frame {end_frame}")
    return {"first_frame": start_frame, "last_frame": end_frame, "samples": len(wanted),
            "history_observations": len(lhs_history[0]), "policy_events": len(_logical_policy(b, end_frame))}


def validate_replay(result, video=None, *, require_straddling=False):
    """Run the native replay index and verify the saved Step 0 and selected JPEGs."""
    from components.image_io import load_image
    from components.replay import ReplayInputs, read_replay_index, read_replay_scene
    from components.replay_frames import event_frame_key, replay_frame_path

    _, manifest, history = _result(result)
    index = read_replay_index(ReplayInputs(history, manifest["history_cutoff"], video=video))
    if not len(index):
        raise ValueError("Native replay has no registration step")
    cutoff = manifest.get("resumed_from", {}).get("history_cutoff")
    straddling = 0
    for position, step in enumerate(index.steps):
        event = step["event"]
        key = (0, 1) if event is None else event_frame_key(event)
        scene = read_replay_scene(index, position)
        if event is None:
            key = (scene["observation"]["calibration_version"], 1)
        if scene["background"] is None or (key and not replay_frame_path(history, key).is_file()):
            raise ValueError(f"Native replay step {position} has no saved image")
        if key:
            try:
                saved_image = load_image(replay_frame_path(history, key))
            except (OSError, ValueError, cv2.error) as error:
                raise ValueError(f"Native replay step {position} has a damaged saved image") from error
            if (scene["display_observation"]["sequence"] != key[1]
                    or not np.array_equal(scene["background"], saved_image)):
                raise ValueError(f"Native replay step {position} did not display its saved image")
        if cutoff is not None and event and key and key[1] <= cutoff < event["confirmed_sequence"]:
            straddling += 1
    if require_straddling and not straddling:
        raise ValueError("No completed movement selects a saved image from before the branch boundary")
    return {"steps": len(index), "straddling_images": straddling}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    checking = commands.add_parser("compare", help="Compare same-build offline results by absolute frame")
    checking.add_argument("continuous", type=Path)
    checking.add_argument("branch", type=Path)
    checking.add_argument("--end-frame", type=int, required=True)
    replay = commands.add_parser("replay", help="Validate native replay and saved step images")
    replay.add_argument("result", type=Path)
    replay.add_argument("--video", type=Path)
    replay.add_argument("--require-straddling", action="store_true")
    args = parser.parse_args()
    try:
        metrics = (compare(args.continuous, args.branch, args.end_frame) if args.command == "compare"
                   else validate_replay(args.result, args.video, require_straddling=args.require_straddling))
        print(json.dumps(metrics))
    except (OSError, ValueError, RuntimeError, KeyError, sqlite3.Error) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
