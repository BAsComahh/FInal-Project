"""Derive settled motion history from portable offline masks without running models."""
import argparse
from collections import Counter
from contextlib import closing
from functools import lru_cache
import json
from pathlib import Path
import shutil
import sqlite3
from uuid import uuid4

import cv2
import numpy as np

from components.file_io import rename_path
from components.history import SCHEMA_VERSION
from components.homography import transform_points
from components.motion_history import MotionRecorder
from components.replay import _rebuild_records
from components.replay_frames import event_frame_key, replay_frame_score, save_replay_frame
from components.video_io import VideoSource

from .config import MOTION_PARAMETERS
from .offline import MANIFEST, _json, _publish, video_identity


def _load_sample(path):
    with np.load(path, allow_pickle=False) as archive:
        row = json.loads(archive["row"].tobytes())
        bits = archive["bits"]
    shape = tuple(row["shape"])
    if len(shape) != 3 or shape[0] != len(row["ids"]) or len(set(row["ids"])) != shape[0]:
        raise ValueError(f"Invalid masks in {path.name}")
    return row, bits, np.unpackbits(bits, count=int(np.prod(shape))).reshape(shape)


def _filter_samples(root, manifest, min_mask_iou, unit_ids):
    samples = {}
    rejected = Counter()
    rejected_positions = set()
    last_accepted = {}
    for sample in manifest["samples"]:
        path = root / "samples" / f"{sample['second']:06d}.npz"
        row, bits, masks = _load_sample(path)
        metadata = row["metadata"]
        index = metadata["frame_index"]
        if index != sample["frame"] or index in samples:
            raise ValueError(f"Inconsistent offline frame in {path.name}")
        version = metadata["calibration_version"]
        changed = False
        scores = {}
        for obj, mask in zip(row["ids"], masks):
            tray = row["trays"].get(str(obj))
            if tray is None:
                continue
            score = replay_frame_score(mask, tray["corners_image"], mask.shape)
            scores[unit_ids[obj]] = (tray["corners_plane"], score)
            if (score[0] if score else 0.0) < min_mask_iou:
                unit_id = unit_ids[obj]
                rejected[unit_id] += 1
                rejected_positions.add((unit_id, version, index))
                del row["trays"][str(obj)]
                row["fronts"].pop(str(obj), None)
                changed = True
        for unit_id, tracking in row["tracking"].items():
            position = tracking.get("last_accepted_position")
            if position is None:
                continue
            key = (unit_id, position["calibration_version"], position["frame_index"])
            if key in rejected_positions:
                tracking["last_accepted_position"] = last_accepted.get(unit_id)
                changed = True
            else:
                last_accepted[unit_id] = position
        if changed:
            np.savez_compressed(path, bits=bits,
                                row=np.frombuffer(_json(row).encode("utf-8"), dtype=np.uint8))
        samples[index] = (path, version, scores)
    return samples, dict(sorted(rejected.items()))


def _rebuild_database(path, manifest, samples, min_mask_iou):
    recorder = MotionRecorder(**MOTION_PARAMETERS)
    objects = {row["unit_id"]: row["object_id"] for row in manifest["roster"]["bindings"]}
    cutoff = manifest["history_cutoff"]
    frames, references, events = {}, {}, []
    headers, rejected_units = [], []
    closing_entry = None
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("PRAGMA journal_mode=DELETE")
        connection.execute("PRAGMA foreign_keys=ON")
        if connection.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
            raise ValueError("Offline rebuild requires a version 2 history database")
        calibrations = {version: json.loads(payload)["board"] for version, payload in connection.execute(
            "SELECT version, payload FROM calibrations")}
        plane_to_image = {version: np.linalg.inv(board["image_to_plane"]) for version, board in calibrations.items()}
        original_reasons = {sequence: json.loads(payload).get("interruption_reason")
                            for sequence, payload in connection.execute(
                                "SELECT updated_sequence, payload FROM motion_events")}

        @lru_cache(maxsize=1)
        def masks_at(sample_path):
            row, _, masks = _load_sample(sample_path)
            return dict(zip(row["ids"], masks))

        for entry in _rebuild_records(connection, {}, cutoff):
            sequence = entry["sequence"]
            version = entry["calibration_version"]
            index = entry["observation_frame_index"]
            references[(version, sequence)] = index
            board = calibrations[version]
            if entry["kind"] == "interruption" and "interruption_reason" not in entry:
                entry["interruption_reason"] = original_reasons.get(sequence) or "recording_interrupted"
            scores = {}
            for unit_id, unit in entry["units"].items():
                if unit["position_status"] != "available":
                    continue
                sample = samples.get(index)
                if sample is None:
                    raise ValueError(f"No offline mask sample for geometry frame {index}")
                sample_path, sample_version, saved_scores = sample
                saved = saved_scores.get(unit_id)
                if sample_version == version and saved is not None and saved[0] == unit["corners_mm"]:
                    score = saved[1]
                else:
                    mask = masks_at(sample_path).get(objects[unit_id])
                    if mask is None:
                        raise ValueError(f"No offline mask for {unit_id} at frame {index}")
                    if sample_version == version:
                        corners = transform_points(unit["corners_mm"], plane_to_image[version])
                    else:
                        source = unit.get("corners_source")
                        if source is None:
                            source = transform_points(unit["corners_mm"], np.linalg.inv(board["source_to_plane"]))
                        corners = transform_points(source, calibrations[sample_version]["homography"]["matrix"])
                    score = replay_frame_score(mask, corners, mask.shape)
                if (score[0] if score else 0.0) < min_mask_iou:
                    unit.update(corners_mm=None, corners_source=None, center_source=None,
                                position_status="unavailable")
                    rejected_units.append((_json(unit), unit_id, sequence))
                else:
                    scores[unit_id] = score

            updates = recorder.observe(entry, source_to_plane=board["source_to_plane"], frame_score=scores.get)
            entry["motion_event_ids"] = [event["event_id"] for event in updates]
            headers.append((_json({key: value for key, value in entry.items() if key != "units"}), sequence))
            events.extend(updates)
            if entry["kind"] == "registration":
                frames[(version, sequence)] = index

        if recorder.has_active:
            # The offline runner closes the match before publishing its history cutoff.
            closing_entry = {key: value for key, value in entry.items()
                             if key not in ("recovery", "tracking_interruptions", "geometry_gap")}
            closing_entry.update(sequence=cutoff + 1, kind="interruption", interruption_reason="session_closed")
            updates = recorder.observe(closing_entry)
            closing_entry["motion_event_ids"] = [event["event_id"] for event in updates]
            events.extend(updates)

        for event in events:
            if event["status"] == "completed":
                key = event_frame_key(event) or (event["calibration_version"], event["end"]["sequence"])
                frames[key] = references[key]

        with connection:
            connection.execute("DELETE FROM motion_events")
            connection.execute("DELETE FROM unit_history WHERE sequence>?", (cutoff,))
            connection.execute("DELETE FROM observations WHERE sequence>?", (cutoff,))
            connection.execute("""INSERT INTO metadata VALUES ('motion_parameters', ?)
                ON CONFLICT(key) DO UPDATE SET payload=excluded.payload""", (_json(recorder.parameters),))
            connection.executemany("UPDATE observations SET payload=? WHERE sequence=?", headers)
            connection.executemany("UPDATE unit_history SET payload=? WHERE unit_id=? AND sequence=?", rejected_units)
            if closing_entry is not None:
                sequence, stamp = closing_entry["sequence"], closing_entry["timestamp_seconds"]
                units = closing_entry.pop("units")
                connection.execute("INSERT INTO observations VALUES (?, ?, ?, ?)",
                                   (sequence, stamp, closing_entry["calibration_version"], _json(closing_entry)))
                connection.executemany("INSERT INTO unit_history VALUES (?, ?, ?, ?)",
                                       [(uid, sequence, stamp, _json(unit)) for uid, unit in units.items()])
            connection.executemany("INSERT INTO motion_events VALUES (?, ?, ?, ?, ?, ?, ?)", [
                (event["event_id"], event["unit_id"], event["kind"], event["start"]["timestamp_seconds"],
                 event.get("settled_since_seconds", event["end"]["timestamp_seconds"]),
                 event["updated_sequence"], _json(event)) for event in events])
        if connection.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise ValueError("Derived history failed SQLite quick_check")
        if connection.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("Derived history has a foreign key violation")
        if connection.execute("""SELECT 1 FROM observations o, json_each(o.payload, '$.motion_event_ids') AS id
                WHERE NOT EXISTS (SELECT 1 FROM motion_events m WHERE m.event_id=id.value) LIMIT 1""").fetchone():
            raise ValueError("Derived history references a missing motion event")
    if closing_entry is not None:
        manifest["history_cutoff"] = closing_entry["sequence"]
    return calibrations, frames


def rebuild_offline_history(source_archive, video, output_dir, *, min_mask_iou=0.50):
    """Filter archived trays and rebuild observations, events and screenshots in a new directory."""
    source, output = Path(source_archive).resolve(), Path(output_dir).resolve()
    if output.exists() or output.is_relative_to(source):
        raise ValueError("Choose a new output directory outside the source archive")
    if not 0 <= min_mask_iou <= 1:
        raise ValueError("min_mask_iou must be in [0,1]")
    manifest = json.loads((source / MANIFEST).read_text(encoding="utf-8"))
    if manifest.get("version") != 1 or not manifest.get("samples"):
        raise ValueError("Invalid offline archive")
    history = (source / manifest["history"]).resolve().relative_to(source)
    if manifest["video"] != video_identity(video):
        raise ValueError("Video does not match the offline archive")
    unit_ids = {row["object_id"]: row["unit_id"] for row in manifest["roster"]["bindings"]}

    output.parent.mkdir(parents=True, exist_ok=True)
    # Standard mkdir inherits the workspace ACL on Windows. The ACL survives rename.
    stage = output.parent / f".offline-rebuild-{uuid4().hex}"
    stage.mkdir()
    try:
        # Copy the database and any WAL first. SQLite only opens the staged copies.
        shutil.copytree(source, stage, dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns("replay_frames", history.name + "-shm"))
        samples, rejected = _filter_samples(stage, manifest, min_mask_iou, unit_ids)
        calibrations, frames = _rebuild_database(stage / history, manifest, samples, min_mask_iou)
        (stage / history.parent / "replay_frames").mkdir()
        with closing(VideoSource(video)) as decoder:
            for key, index in sorted(frames.items(), key=lambda item: item[1]):
                if not 0 <= index < decoder.frame_count:
                    raise ValueError(f"Replay frame {index} is outside the source video")
                homography = calibrations[key[0]]["homography"]
                frame = cv2.warpPerspective(decoder.read_frame(index), np.asarray(homography["matrix"]),
                                            tuple(homography["output_size"]))
                save_replay_frame(stage / history, key, frame)
        manifest["history_rebuild"] = {"min_mask_iou": min_mask_iou, "rejected_sample_trays": rejected}
        _publish(stage, manifest)
        if output.exists():
            raise FileExistsError(output)
        rename_path(stage, output)
    except BaseException:
        shutil.rmtree(stage, ignore_errors=True)
        raise
    return output


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source_archive", type=Path)
    parser.add_argument("video", type=Path)
    parser.add_argument("output_dir", type=Path)
    parser.add_argument("--min-mask-iou", type=float, default=0.50)
    args = parser.parse_args()
    print(rebuild_offline_history(args.source_archive, args.video, args.output_dir, min_mask_iou=args.min_mask_iou))
