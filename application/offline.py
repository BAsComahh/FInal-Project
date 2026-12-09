"""Portable 1 Hz results using the accepted match pipeline and its existing history."""
import argparse
from dataclasses import asdict
from decimal import Decimal, InvalidOperation
import hashlib
import json
from math import floor
from pathlib import Path
from time import sleep

import numpy as np

from components.file_io import atomic_write_file
from components.tracking.edgetam import MEMORY_GATE_MODES, validate_memory_gate_mode
from components.tracking.recovery import validate_overlap_limit

from . import config
from .recovery_policy import validate_policy

MANIFEST = "offline.json"


def video_identity(path):
    path = Path(path)
    with path.open("rb") as file:
        return {"bytes": path.stat().st_size, "sha256": hashlib.file_digest(file, "sha256").hexdigest()}


def _json(value):
    def convert(item):
        if isinstance(item, Path):
            return str(item)
        if isinstance(item, (np.ndarray, np.generic)):
            return item.tolist()
        raise TypeError(f"Cannot store {type(item).__name__}")
    return json.dumps(value, ensure_ascii=False, allow_nan=False, default=convert)


def _publish(root, manifest):
    path = root / MANIFEST
    atomic_write_file(path, lambda stream: stream.write(_json(manifest)), mode="w", encoding="utf-8",
                      prefix=f".{MANIFEST}.", suffix=".tmp")


def _drain(match, done):
    session = match._session
    while True:
        match.tick()
        if session.model_failed:
            raise RuntimeError(session.note)
        if done():
            return
        sleep(.004)


def _sample(session, store, root, manifest, second, *, render_only=False):
    data, current = session.data, session.data.current
    prediction, metadata = current.prediction, current.prediction_metadata
    frame_index = session.source.frame_index
    if prediction is None or metadata["frame_index"] != frame_index:
        raise RuntimeError(f"No accepted offline prediction for frame {frame_index}")
    geometry = prediction.get("geometry_metadata", {})
    aligned = (geometry.get("frame_index") == frame_index and
               geometry.get("calibration_version") == metadata.get("calibration_version"))
    trays = {obj: {key: tray[key] for key in ("corners_plane", "corners_image", "corners_source")
                   if key in tray}
             for obj, tray in prediction.get("trays", {}).items()
             if aligned and tray.get("observation_frame_index") == frame_index}
    if not aligned and not render_only:
        # A failed batch cannot carry an earlier tray into this observation.
        data.record_history(source=metadata, observation=({**prediction, "trays": {}},
                            current.prediction_frame, metadata))
    while store.saved_sequence < data._history_sequence:
        data.poll_history()
        if store.error:
            raise OSError(f"Cannot save offline history: {store.error}")
        sleep(.004)

    masks = np.asarray(prediction["masks"], dtype=bool)
    row = {"metadata": metadata, "ids": [int(obj) for obj in prediction["object_ids"]],
           "shape": list(masks.shape), "trays": trays,
           "unavailable_ids": prediction.get("unavailable_ids", ()),
           "inactive_ids": prediction.get("inactive_ids", ()),
           "tracking": {uid: asdict(state) for uid, state in data.tracking.items()},
           "fronts": data.rules.fronts}
    if session.static_unit_reuse_enabled:
        row.update(reused_object_ids=prediction.get("reused_object_ids", ()),
                   decoded_object_ids=prediction.get("decoded_object_ids", prediction["object_ids"]),
                   object_score_logits=[None if value is None else float(value)
                                        for value in (prediction.get("object_score_logits") or ())])
        for obj, tray in trays.items():
            original = prediction["trays"][obj]
            if original.get("observation_kind") == "static_reuse":
                tray.update({key: original[key] for key in ("static_reuse", "observation_kind",
                    "source_observation_frame_index", "source_observation_timestamp_seconds")})
    with (root / "samples" / f"{second:06d}.npz").open("xb") as stream:
        np.savez_compressed(stream, bits=np.packbits(masks),
                            row=np.frombuffer(_json(row).encode("utf-8"), dtype=np.uint8))
    manifest["samples"].append({"second": second, "frame": frame_index})
    manifest["history_cutoff"] = store.saved_sequence
    _publish(root, manifest)


def run(video, registration, output, *, seconds=300, registration_video_sha256=None, registration_frame=None,
        memory_gate_mode="nominal", auto_recovery_overlap=config.AUTO_RECOVERY_OVERLAP_REJECT_RATIO,
        auto_recovery_retry_delays=(), review_candidate_ttl=None, dormant_stop_propagation=False,
        tracker="edgetam", profile=None, checkpoint_at=(), resume_checkpoint=None, tray_core_guard=None,
        static_unit_reuse=False, static_reuse_heartbeat_interval=config.STATIC_REUSE_HEARTBEAT_INTERVAL,
        static_reuse_neighbor_mode=config.STATIC_REUSE_NEIGHBOR_MODE, profile_stages=False, **options):
    delays, ttl = validate_policy(auto_recovery_retry_delays, review_candidate_ttl,
                                  dormant_stop_propagation=dormant_stop_propagation, tracker=tracker)
    auto_recovery_overlap = validate_overlap_limit(auto_recovery_overlap)
    from .app import MatchApplication

    from .static_unit_gate import validate_static_reuse_neighbor_mode

    validate_memory_gate_mode(memory_gate_mode)
    validate_static_reuse_neighbor_mode(static_reuse_neighbor_mode)
    if type(static_reuse_heartbeat_interval) is not int or static_reuse_heartbeat_interval < 0:
        raise ValueError("Static reuse heartbeat interval must be a non-negative integer")
    if type(seconds) is not int or seconds <= 0:
        raise ValueError("Offline duration must be a positive number of whole source seconds")
    root = Path(output).resolve()
    archive = Path(registration).resolve()
    archive = archive.parent if archive.is_file() else archive
    if root.is_relative_to(archive):
        raise ValueError("Keep offline output outside the original registration archive")
    capture_at = tuple(checkpoint_at)
    if any(type(second) is not int or not 0 <= second <= seconds for second in capture_at):
        raise ValueError("Checkpoint seconds must be within the forward run")
    if len(capture_at) != len(set(capture_at)):
        raise ValueError("Checkpoint seconds must be unique")
    checkpointing = bool(capture_at or resume_checkpoint is not None)
    resume = None
    if checkpointing:
        if tracker != "edgetam":
            raise ValueError("Offline checkpoints require --tracker edgetam")
        from . import offline_checkpoint as checkpoints

        if resume_checkpoint is not None:
            resume = Path(resume_checkpoint).resolve()
            if capture_at or registration_video_sha256 is not None or registration_frame is not None:
                raise ValueError("Resume uses the checkpoint's registration proof and performs no checkpoint capture")
            if root.is_relative_to(resume):
                raise ValueError("Keep resumed output outside the immutable checkpoint")
    if (registration_video_sha256 is None) != (registration_frame is None):
        raise ValueError("Specify both the trusted registration video SHA-256 and frame, or neither")
    profile_dir = (root / "telemetry" if profile_stages else None) if profile is None else Path(profile).resolve()
    if profile_dir is not None:
        if resume is not None and profile_dir.is_relative_to(resume):
            raise ValueError("Keep resumed telemetry outside the immutable checkpoint")
        if profile_dir.is_relative_to(archive):
            raise ValueError("Keep offline profile telemetry outside the original registration archive")
        if (profile_dir / "run.json").exists() or (profile_dir / "observations.jsonl").exists():
            raise ValueError("Use a new offline profile directory to avoid mixing telemetry across runs")
    source_proof = None if registration_frame is None else (registration_frame, registration_video_sha256)
    identity = video_identity(video) if source_proof is None else None
    guards = (checkpoints.source_guard(archive, identity, video_path=video)
              if checkpointing and identity is not None else None)
    restored = checkpoints.inspect(resume, guards) if resume is not None else None
    root.mkdir(parents=True)
    (root / "samples").mkdir()
    profile_reserved = None
    if profile_dir is not None:
        profile_dir.mkdir(parents=True, exist_ok=True)
        run_path = profile_dir / "run.json"
        try:
            with run_path.open("xb"):
                pass
            profile_reserved = run_path
        except FileExistsError as error:
            raise ValueError("Use a new offline profile directory to avoid mixing telemetry across runs") from error
    try:
        match = MatchApplication(video, registration_archive=registration if resume is None else None, output_dir=root,
                                 offline_resume_frame=None if restored is None else restored["frame"],
                                 checkpoint_models=checkpointing,
                                 registration_source_proof=source_proof,
                                 offline_sampling=True, tracker=tracker, memory_gate_mode=memory_gate_mode,
                                 auto_recovery_overlap=auto_recovery_overlap, timing_dir=profile_dir,
                                 auto_recovery_retry_delays=delays, review_candidate_ttl=ttl,
                                 dormant_stop_propagation=dormant_stop_propagation,
                                 tray_core_guard_enabled=tray_core_guard, static_unit_reuse_enabled=static_unit_reuse,
                                 static_reuse_heartbeat_interval=static_reuse_heartbeat_interval,
                                 static_reuse_neighbor_mode=static_reuse_neighbor_mode,
                                 profile_stages=profile_stages, **options)
    except Exception:
        if profile_reserved is not None:
            try:
                if profile_reserved.is_file() and profile_reserved.stat().st_size == 0:
                    profile_reserved.unlink(missing_ok=True)
            except OSError:
                pass
        raise
    session = match._session
    store = session.data.history_store
    manifest = None
    try:
        if restored is not None:
            # The constructor has only loaded weights and decoded the saved raw frame.
            _drain(match, lambda: session.worker.models_loaded and not session.worker.busy)
            store = checkpoints.restore(session, resume, restored, checkpoints.runtime_guard(session))
        fps, start = session.source.fps, session.registration_start_frame
        if fps < 1:
            raise ValueError("The source frame rate is too low for independent 1 Hz samples")
        verification = session.data.current.prediction_metadata.get("registration_source_verification")
        if source_proof is not None:
            identity = {"bytes": session.source.path.stat().st_size, "sha256": verification["video_sha256"]}
        origin_second = 0 if restored is None else restored["second"]
        manifest = {"version": 1, "video": identity, "fps": fps, "start_frame": session.source.frame_index,
                    "requested_seconds": seconds, "history": store.path.relative_to(root).as_posix(),
                    "history_cutoff": store.saved_sequence, "samples": [], "status": "partial",
                    "board": asdict(session.data.board), "roster": session.data.units.snapshot(),
                    "rules": session.data.rules.snapshot(), "tray_core_guard": session._tray_core_enabled(),
                    "static_unit_reuse": static_unit_reuse,
                    "static_reuse_heartbeat_interval": static_reuse_heartbeat_interval,
                    "static_reuse_neighbor_mode": static_reuse_neighbor_mode, "profile_stages": profile_stages}
        if session.experimental_recovery:
            recovery = session.automatic_recovery
            manifest.update(recovery_policy=recovery.policy, recovery_policy_events=recovery.events)
            recovery.checkpoint = lambda: _publish(root, manifest)
        if source_proof is not None:
            manifest["registration_source_verification"] = verification
            print(f"Verified registration source: {_json(verification)}", flush=True)
        if checkpointing:
            manifest["source_grid"] = {"start_frame": start, "second_offset": origin_second}
            manifest["checkpoints"] = []
            if restored is not None:
                manifest["resumed_from"] = {key: restored[key] for key in ("frame", "second", "history_cutoff",
                                                                            "policy_cutoff")}
        _publish(root, manifest)
        if restored is None:
            _drain(match, lambda: session.startup_ready and not session.worker.busy)
            index = start + floor(fps)
            if index <= session.end_index:
                receipt = match.start()
                if receipt.status == "rejected":
                    raise ValueError(receipt.reason)
                _drain(match, lambda: session.worker.tracker_initialized and not session.pending_play
                       and not session.worker.busy and (not checkpointing or not session.trays.busy))
        if capture_at:
            if guards is None:
                guards = checkpoints.source_guard(archive, identity, video_path=video)
            guards["runtime"] = checkpoints.runtime_guard(session)

        def take_sample(second):
            _sample(session, store, root, manifest, second, render_only=restored is not None and second == 0)
            if second in capture_at:
                path, meta = checkpoints.save(session, root / "checkpoints", second, guards)
                manifest["checkpoints"].append({"path": path.relative_to(root).as_posix(),
                                                **{key: meta[key] for key in ("second", "frame", "history_cutoff",
                                                                              "policy_cutoff")}})
                _publish(root, manifest)
                print(f"Checkpoint +{second}s, source frame {meta['frame']}: {path}", flush=True)

        take_sample(0)
        for second in range(1, seconds + 1):
            index = start + floor((origin_second + second) * fps)
            if index > session.end_index:
                break
            session.request_offline_frame(index)
            _drain(match, lambda: not session.worker.busy and not session.trays.busy and not session._offline_pending_frame)
            take_sample(second)
            print(f"{second}/{seconds}s  source frame {index}", flush=True)
        if checkpointing:
            if session.experimental_recovery:
                recovery.sync_manifests()
                manifest["recovery_policy_events"] = list(recovery.events)
                manifest["recovery_policy_cutoff"] = recovery._seq
            manifest["status"] = "complete" if len(manifest["samples"]) == seconds + 1 else "source_end"
            missing = set(capture_at) - {entry["second"] for entry in manifest["checkpoints"]}
            if missing:
                raise ValueError(f"Source ended before requested checkpoints: {sorted(missing)}")
            _publish(root, manifest)
    finally:
        if checkpointing and session.experimental_recovery:
            session.automatic_recovery.checkpoint = None
        match.close()
        if session.experimental_recovery:
            session.automatic_recovery.sync_manifests()
            session.automatic_recovery.checkpoint = None
    if not checkpointing:
        if store.pending_count:
            raise OSError(f"Cannot finish offline history: {store.error}")
        manifest["history_cutoff"] = store.saved_sequence
        manifest["status"] = "complete" if len(manifest["samples"]) == seconds + 1 else "source_end"
        _publish(root, manifest)
    return root


def _parse_overlap_limit(raw):
    try:
        value = Decimal(raw)
    except InvalidOperation as error:
        raise argparse.ArgumentTypeError("Automatic recovery overlap limit must be a finite number in [0.0, 1.0)") from error
    try:
        return validate_overlap_limit(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError(str(error)) from error


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("video", type=Path)
    parser.add_argument("--registration", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True, help="New result directory")
    parser.add_argument("--seconds", type=int, default=300,
                        help="Source seconds after registration or the restored sample (default 300)")
    checkpoint = parser.add_mutually_exclusive_group()
    checkpoint.add_argument("--checkpoint-at", type=int, action="append", default=[], metavar="SECOND",
                            help="Save a complete EdgeTAM checkpoint at this original 1 Hz offset. Repeat for multiple.")
    checkpoint.add_argument("--resume-checkpoint", type=Path, metavar="DIR",
                            help="Resume a trusted checkpoint with a fresh process and a new output directory.")
    parser.add_argument("--registration-video-sha256", help="Trusted SHA-256 of the independently verified original video")
    parser.add_argument("--registration-frame", type=int, help="Trusted original registration frame; requires its video SHA-256")
    parser.add_argument("--device", help="Torch device for the batch")
    parser.add_argument("--dormant-stop-propagation", action="store_true",
                        help="Exclude retry-exhausted units from the main EdgeTAM session until explicit recovery")
    parser.add_argument("--tracker", choices=("edgetam", "sam3", "cutie"), default="edgetam")
    parser.add_argument("--tracker-model", help="Optional EdgeTAM checkpoint")
    parser.add_argument("--tracker-cache", type=Path)
    parser.add_argument("--memory-gate", dest="memory_gate_mode", choices=MEMORY_GATE_MODES, default="nominal")
    parser.add_argument("--auto-recovery-overlap", dest="auto_recovery_overlap", type=_parse_overlap_limit,
                        default=config.AUTO_RECOVERY_OVERLAP_REJECT_RATIO,
                        help="Automatic recovery overlap limit in [0, 1). Default 0.20 trims minor edge contact; 0 rejects any overlap.")
    parser.add_argument("--profile", type=Path, help="Directory for timing and tracking telemetry")
    parser.add_argument("--tray-core-guard", action=argparse.BooleanOptionalAction, default=None,
                        help="Enable fixed tray core protection (offline default is disabled)")
    parser.add_argument("--static-unit-reuse", action=argparse.BooleanOptionalAction, default=False,
                        help="Enable EdgeTAM static tray reuse and temporal memory freezing (offline default is disabled)")
    parser.add_argument("--static-reuse-neighbor-mode", choices=config.STATIC_REUSE_NEIGHBOR_MODES,
                        default=config.STATIC_REUSE_NEIGHBOR_MODE,
                        help="Optional one-hop visual wake from changed or colliding trays")
    parser.add_argument("--static-reuse-heartbeat-interval", type=int, default=config.STATIC_REUSE_HEARTBEAT_INTERVAL,
                        help="Maximum logical updates between forwards (0 disables the heartbeat)")
    parser.add_argument("--profile-stages", action="store_true", help="Synchronize and time EdgeTAM stages")
    parser.add_argument("--auto-recovery-retry-delays", default=(), metavar="SECONDS[,SECONDS...]",
                        help="Experiment: up to three incremental source-time delays, e.g. 10,30,60")
    parser.add_argument("--review-candidate-ttl", metavar="SECONDS",
                        help="Expire unattended automatic candidates this many source seconds after seeding")
    parser.add_argument("--segmentor", dest="model_id", default="facebook/sam3")
    args = vars(parser.parse_args())
    try:
        print(f"Offline result: {run(args.pop('video'), args.pop('registration'), args.pop('output_dir'), **args)}")
    except (OSError, ValueError, RuntimeError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
