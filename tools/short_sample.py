"""Run fresh EdgeTAM tracking on a short archived 1 Hz window and compare results."""
import argparse
import json
from math import floor, isclose, isfinite
import os
from pathlib import Path

import cv2
import numpy as np

from application import config, offline
from application.offline_rebuild import _load_sample
from application.registration_archive import read_archive
from components.homography.geometry import homography_matrix
from components.registration import UnitRoster, extract_references, save_registration
from components.registration.rule_state import RuleState
from components.tracking.status import nominal_pixel_areas
from components.video_io import VideoSource


MAX_SECONDS = 60
RETRY_DELAYS = (10, 30, 60)
CANDIDATE_TTL = 60
OVERLAP_LIMIT = 0.20
ARMS = {"arm_c": True, "arm_2": False}


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def write_json(path, payload):
    with path.open("x", encoding="utf-8") as stream:
        json.dump(payload, stream, ensure_ascii=False, allow_nan=False, indent=2)
        stream.write("\n")


def archive_member(root, relative):
    path = (root / relative).resolve(strict=True)
    if not path.is_relative_to(root):
        raise ValueError(f"Archive path escapes {root}: {relative}")
    return path


def validate_board(board):
    homography = board["homography"]
    size = homography["output_size"]
    if len(size) != 2 or any(type(n) is not int or n < 2 for n in size):
        raise ValueError("Invalid rectified grid size")
    matrix, inverse, plane = (
        homography_matrix(value, message="Invalid archived homography or metric mapping")
        for value in (homography["matrix"], homography["inverse_matrix"], board["image_to_plane"])
    )
    if (not np.allclose(matrix @ inverse, np.eye(3), rtol=1e-5, atol=1e-5)
            or np.linalg.matrix_rank(plane) != 3
            or not np.allclose(plane @ matrix, board["source_to_plane"], rtol=1e-5, atol=1e-5)):
        raise ValueError("Archived homography, inverse or metric mapping disagree")
    return matrix


def read_sample(root, second, frame_index, fps, board, registration_ids):
    path = archive_member(root, f"samples/{second:06d}.npz")
    row, bits, masks = _load_sample(path)
    md = row["metadata"]
    ids = row["ids"]
    image_size = board["homography"]["output_size"]
    if (masks.shape != (len(ids), *image_size[::-1]) or bits.dtype != np.uint8
            or bits.size != (masks.size + 7) // 8
            or any(type(obj) is not int or obj not in registration_ids for obj in ids)):
        raise ValueError(f"Invalid published mask IDs or grid in {path}")
    if (type(md["frame_index"]) is not int or md["frame_index"] != frame_index
            or not isclose(md["timestamp_seconds"], frame_index / fps, rel_tol=0, abs_tol=1e-6)
            or not isclose(md["fps"], fps, rel_tol=0, abs_tol=1e-6)
            or md["coordinate_space"] != "rectified_table_pixels"
            or md["image_size"] != image_size or md["source_image_size"] != board["source_size"]
            or md["calibration_version"] != board["calibration_version"]
            or md["homography"] != board["homography"] or md["image_to_plane"] != board["image_to_plane"]
            or md["board_size_mm"] != board["board_size_mm"]):
        raise ValueError(f"Source frame, time, calibration or rectified grid mismatch in {path}")
    return row, dict(zip(ids, masks, strict=True))


def unavailable_ids(row):
    return set(row["unavailable_ids"]) | set(row["inactive_ids"])


def frozen_tray_raster(corners, shape):
    if (corners.shape != (4, 2) or not np.isfinite(corners).all()
            or not cv2.isContourConvex(corners.astype(np.float32))):
        raise ValueError("The victim needs an accepted seed tray on the rectified grid")
    region = np.zeros(shape, dtype=np.uint8)
    cv2.fillConvexPoly(region, np.rint(corners).astype(np.int32), 1)
    area = int(np.count_nonzero(region))
    if not area:
        raise ValueError("The frozen victim tray does not cover any rectified pixels")
    return region.astype(bool), area


def measure(row, masks, target_ids, tray, tray_area):
    unavailable = unavailable_ids(row)
    units = {}
    for unit_id, obj in target_ids.items():
        mask = masks.get(obj)
        pixels = 0 if mask is None else int(np.count_nonzero(mask))
        available = pixels > 0 and obj not in unavailable
        coverage = np.count_nonzero(mask & tray) / tray_area if available else 0.0
        units[unit_id] = {
            "mask_available": available,
            "tray_available": available and str(obj) in row["trays"],
            "published_mask_pixels": pixels,
            "frozen_tray_coverage": coverage,
        }
    return {
        "mask_pair_available": all(unit["mask_available"] for unit in units.values()),
        "tray_pair_available": all(unit["tray_available"] for unit in units.values()),
        "units": units,
    }


def read_seed_frame(video, metadata, board, matrix, last_frame):
    source = VideoSource(video)
    try:
        index = metadata["frame_index"]
        if (not isclose(source.fps, metadata["fps"], rel_tol=0, abs_tol=1e-6)
                or not 0 <= index <= last_frame < source.frame_count):
            raise ValueError("Local video timeline does not cover the archived window")
        raw = source.read_frame(index)
        decoded = source.metadata()
        if list(raw.shape[1::-1]) != board["source_size"]:
            raise ValueError("Decoded video dimensions disagree with the archived source grid")
        for field in ("source_url", "source_timestamp_seconds"):
            if field in metadata and metadata[field] != decoded.get(field):
                raise ValueError(f"Archived {field} disagrees with the local video provenance")
        if index > 0:
            source.read_frame(max(0, index - floor(source.fps)))
            if not np.array_equal(raw, source.read_frame(index)):
                raise ValueError(f"Direct and sequential video decodes disagree at frame {index}")
        return cv2.warpPerspective(raw, matrix, board["homography"]["output_size"]), decoded
    finally:
        source.close()


def save_seed(output, video, frame, metadata, masks, roster, board, terrain):
    prediction = {"object_ids": list(masks), "masks": np.stack(list(masks.values())).astype(bool)}
    rules = RuleState()
    rules.terrain = terrain
    rules.track_facing = config.FACING_TRACKING_ENABLED
    metadata.update(
        object_ids=prediction["object_ids"], clicks=[], manual_masks=[], session_frame=0,
        display_video_frame=metadata["frame_index"], registration_complete=True,
        table_boundary=board["table_boundary"], rule_inputs=rules.snapshot(),
    )
    references = extract_references(frame, prediction, source=metadata, roster=roster)
    overlay = frame.copy()
    for ref in references:
        ref["origin"] = "archived_published_mask"
        mask = ref["mask"]
        color = np.random.default_rng(ref["object_id"]).integers(60, 255, 3)
        overlay[mask] = (overlay[mask] * .5 + color * .5).astype(np.uint8)
    registration = save_registration(frame, overlay, references, metadata, output, roster=roster)
    loaded = read_archive(registration, video)
    try:
        restored = loaded["prediction"]
        if (restored["object_ids"] != prediction["object_ids"]
                or not np.array_equal(restored["masks"], prediction["masks"])
                or not np.array_equal(loaded["frame"], frame)
                or loaded["roster"].snapshot() != roster.snapshot()
                or any(loaded["metadata"][key] != metadata[key] for key in
                       ("frame_index", "timestamp_seconds", "image_size", "source_image_size",
                        "homography", "image_to_plane", "calibration_version"))
                or loaded["rules"].fronts or restored["trays"]):
            raise ValueError("Derived registration failed its strict round-trip check")
    finally:
        loaded["source"].close()
    return registration


def prepare(video, archive, output, seed_second, end_second, victim, other, arms):
    manifest = read_json(archive / offline.MANIFEST)
    duration = end_second - seed_second
    if not 0 <= seed_second < end_second or duration > MAX_SECONDS:
        raise ValueError(f"Choose a positive window of at most {MAX_SECONDS} source seconds")
    if manifest["version"] != 1:
        raise ValueError("Choose a version 1 offline archive")
    fps, original_start = manifest["fps"], manifest["start_frame"]
    if not isfinite(fps) or fps < 1 or type(original_start) is not int or original_start < 0:
        raise ValueError("Invalid archived 1 Hz source timeline")
    history = archive_member(archive, manifest["history"])
    original = read_json(history.with_name("prompts.json"))
    registration_ids = original["object_ids"]
    if (not registration_ids or len(set(registration_ids)) != len(registration_ids)
            or any(type(obj) is not int or obj < 1 for obj in registration_ids)
            or original["registration_complete"] is not True or original["frame_index"] != original_start):
        raise ValueError("Invalid original registration order or start frame")
    roster = UnitRoster.from_snapshot(manifest["roster"])
    if (read_json(history.with_name("units.json")) != roster.snapshot()
            or set(registration_ids) != roster.bindings.keys()):
        raise ValueError("Offline roster disagrees with the original registration")
    target_ids = {uid: roster.object_for(uid) for uid in (victim, other)}
    if victim == other or None in target_ids.values():
        raise ValueError("Choose two different unit IDs from the original roster")

    board = manifest["board"]
    matrix = validate_board(board)
    samples = manifest["samples"]
    seed_frame = original_start + floor(seed_second * fps)
    window = samples[seed_second:end_second + 1]
    timeline = [
        {"second": seed_second + offset, "frame": seed_frame + floor(offset * fps)}
        for offset in range(duration + 1)
    ]
    if window != timeline:
        raise ValueError("Archived observations do not match the runner's seed-relative 1 Hz frame grid")

    row, published = read_sample(archive, seed_second, seed_frame, fps, board, roster.bindings)
    unavailable = unavailable_ids(row)
    masks = {obj: published[obj] for obj in registration_ids
             if obj in published and obj not in unavailable and published[obj].any()}
    omitted = []
    for obj in registration_ids:
        if obj not in masks:
            reason = ("inactive" if obj in row["inactive_ids"] else
                      "no published mask slot" if obj not in published else
                      "unavailable" if obj in unavailable else "empty mask")
            omitted.append({"object_id": obj, "unit_id": roster.bindings[obj], "reason": reason})
    if any(obj not in masks for obj in target_ids.values()):
        raise ValueError(f"Both targets require a usable seed mask. Omitted IDs: {omitted}")

    width, height = board["homography"]["output_size"]
    shape = (height, width)
    corners = np.asarray(row["trays"].get(str(target_ids[victim]), {}).get("corners_image"), dtype=float)
    tray, tray_area = frozen_tray_raster(corners, shape)
    rows = []
    for offset, entry in enumerate(timeline):
        second, index = entry["second"], entry["frame"]
        sample, sample_masks = (row, published) if offset == 0 else read_sample(
            archive, second, index, fps, board, roster.bindings)
        rows.append({
            "archive_second": second, "local_second": offset, "source_frame": index,
            "video_timestamp_seconds": sample["metadata"]["timestamp_seconds"],
            "historical": measure(sample, sample_masks, target_ids, tray, tray_area),
        })

    identity = offline.video_identity(video)
    if identity != manifest["video"]:
        raise ValueError("Local MP4 byte length or SHA-256 disagrees with the offline archive")
    frame, decoded = read_seed_frame(video, row["metadata"], board, matrix, timeline[-1]["frame"])
    metadata = {
        **decoded, "coordinate_space": "rectified_table_pixels", "image_size": [width, height],
        "source_image_size": board["source_size"], "calibration_version": board["calibration_version"],
        "homography": board["homography"], "image_to_plane": board["image_to_plane"],
        "board_size_mm": board["board_size_mm"], "short_sample_source": {
            "offline_manifest": str(archive / offline.MANIFEST), "archive_second": seed_second, "video": identity,
        },
    }
    snapshot = roster.snapshot()
    kept = {roster.bindings[obj] for obj in masks}
    snapshot["bindings"] = [binding for binding in snapshot["bindings"] if binding["object_id"] in masks]
    snapshot["units"] = [unit for unit in snapshot["units"] if unit["unit_id"] in kept]
    filtered = UnitRoster.from_snapshot(snapshot)
    dimensions = {obj: roster.types[filtered.units[uid]["type_id"]].get("dimension")
                  for obj, uid in filtered.bindings.items()}
    areas = nominal_pixel_areas({
        "image_to_plane": board["image_to_plane"],
        "sizes": {obj: (dim["width_mm"], dim["depth_mm"]) for obj, dim in dimensions.items() if dim},
    })

    output.mkdir(parents=True, exist_ok=False)
    registration = save_seed(output / "registration", video, frame, metadata, masks, filtered, board,
                             manifest["rules"]["terrain"])
    report = {
        "video_path": str(video), "video_identity": identity,
        "seed_registration": str(registration), "seed_offline_sample": str(archive / "samples" / f"{seed_second:06d}.npz"),
        "seed_video_metadata": decoded, "rectified_grid": [width, height], "board": board,
        "seed_context": "Archived published masks and exact decoded frame. Rebuilt seed and matcher references, fresh temporal and recovery state.",
        "seed_registration_order": list(masks),
        "seed_bindings": [{"object_id": obj, "unit_id": filtered.bindings[obj],
                           "type_id": filtered.units[filtered.bindings[obj]]["type_id"],
                           "nominal_footprint_pixels": areas.get(obj)} for obj in masks],
        "omitted_ids": omitted, "victim": victim, "other": other, "target_object_ids": target_ids,
        "frozen_victim_tray_corners_image": corners.tolist(), "frozen_victim_tray_pixels": tray_area,
        "replay_paths": {"historical": str(archive), **{arm: str(output / arm) for arm in arms}},
        "policy": {"tracker": "edgetam", "memory_gate": "nominal", "retry_delays_seconds": RETRY_DELAYS,
                   "review_candidate_ttl_seconds": CANDIDATE_TTL, "overlap_limit": OVERLAP_LIMIT,
                   "dormant_stop_enabled": {arm: ARMS[arm] for arm in arms}},
        "rows": rows,
    }
    write_json(output / "prepare.json", report)
    return report


def dormant_evidence(profile):
    evidence = []
    with (profile / "observations.jsonl").open(encoding="utf-8") as stream:
        for line in stream:
            row = json.loads(line)
            excluded = row.get("excluded_dormant_object_ids", [])
            attempted = row.get("attempted_object_ids")
            completed = row.get("active_propagated_object_ids")
            if (row["kind"] == "propagate" and row["tracker"] == "edgetam"
                    and row.get("dormant_stop_propagation") is True and row["error"] is None
                    and excluded and isinstance(attempted, list) and isinstance(completed, list)
                    and not set(excluded).intersection(attempted) and not set(excluded).intersection(completed)):
                evidence.append({
                    "source_frame": row["source_frame_index"], "excluded_ids": excluded,
                    "attempted_ids": attempted, "completed_ids": completed,
                })
    return evidence


def run_arms(video, output, report, device):
    rows = report["rows"]
    expected = [{"second": row["local_second"], "frame": row["source_frame"]} for row in rows]
    target_ids = report["target_object_ids"]
    shape = tuple(report["rectified_grid"][::-1])
    tray, tray_area = frozen_tray_raster(np.asarray(report["frozen_victim_tray_corners_image"]), shape)
    report["runtime"] = {}
    for arm, dormant_stop in report["policy"]["dormant_stop_enabled"].items():
        profile = output / "telemetry" / arm
        root = offline.run(
            video, report["seed_registration"], output / arm, seconds=len(rows) - 1,
            tracker="edgetam", memory_gate_mode="nominal", auto_recovery_overlap=OVERLAP_LIMIT,
            auto_recovery_retry_delays=RETRY_DELAYS, review_candidate_ttl=CANDIDATE_TTL,
            dormant_stop_propagation=dormant_stop, profile=profile, device=device,
        )
        manifest = read_json(root / offline.MANIFEST)
        if (manifest["status"] != "complete" or manifest["samples"] != expected
                or manifest["video"] != report["video_identity"]):
            raise ValueError(f"{arm} did not publish the complete aligned sample sequence")
        policy = manifest["recovery_policy"]
        profile_manifest = read_json(profile / "run.json")
        if (policy["retry_delays_seconds"] != list(RETRY_DELAYS)
                or policy["review_candidate_ttl_seconds"] != CANDIDATE_TTL
                or policy["dormant_stop_propagation"] is not dormant_stop
                or profile_manifest["tracker"] != "edgetam" or profile_manifest["memory_gate_mode"] != "nominal"
                or profile_manifest["auto_recovery_overlap_reject_ratio"] != OVERLAP_LIMIT):
            raise ValueError(f"{arm} did not report the requested configuration")
        board = manifest["board"]
        validate_board(board)
        if (not isclose(manifest["fps"], report["seed_video_metadata"]["fps"], rel_tol=0, abs_tol=1e-6)
                or any(board[key] != report["board"][key] for key in
                       ("homography", "image_to_plane", "board_size_mm", "source_size", "calibration_version"))):
            raise ValueError(f"{arm} published on a different source or rectified grid")
        roster = UnitRoster.from_snapshot(manifest["roster"])
        bindings = [(obj, uid, roster.units[uid]["type_id"]) for obj, uid in roster.bindings.items()]
        expected_bindings = {(item["object_id"], item["unit_id"], item["type_id"])
                             for item in report["seed_bindings"]}
        if set(bindings) != expected_bindings:
            raise ValueError(f"{arm} published a different roster")
        for row, entry in zip(rows, expected, strict=True):
            sample, masks = read_sample(root, entry["second"], entry["frame"], manifest["fps"],
                                        manifest["board"], roster.bindings)
            row[arm] = measure(sample, masks, target_ids, tray, tray_area)
        evidence = dormant_evidence(profile)
        report["runtime"][arm] = {
            "offline_manifest": str(root / offline.MANIFEST),
            "history": str(archive_member(root, manifest["history"])),
            "profile_manifest": str(profile / "run.json"),
            "profile_observations": str(profile / "observations.jsonl"),
            "recovery_policy": policy,
            "dormant_stop_observed": bool(evidence), "dormant_stop_evidence": evidence,
        }
    write_json(output / "comparison.json", report)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("video", type=Path, help="Local copy of the archived source MP4")
    parser.add_argument("--archive", type=Path, required=True, help="Historical offline result directory")
    parser.add_argument("--seed-second", type=int, required=True, help="Seed second relative to original registration")
    parser.add_argument("--end-second", type=int, required=True, help="Inclusive end, at most 60 seconds after seed")
    parser.add_argument("--victim", required=True, help="Unit ID owning the frozen seed tray")
    parser.add_argument("--other", required=True, help="Unit ID for the other mask on that tray")
    parser.add_argument("--output-dir", type=Path, required=True, help="New directory for this invocation")
    parser.add_argument("--dry-prepare", action="store_true", help="Prepare and verify the seed with no model inference")
    parser.add_argument("--arm", choices=("c", "2", "both"), default="c", help="Arm C (default), Arm 2, or both")
    parser.add_argument("--device", help="Torch device for the runtime")
    args = parser.parse_args()
    try:
        video, archive, output = (path.expanduser().resolve() for path in (args.video, args.archive, args.output_dir))
        if os.name != "nt" or any(path.drive.startswith("\\\\") for path in (video, archive, output)):
            raise ValueError("The harness runs on local Windows paths")
        if video.suffix.lower() != ".mp4":
            raise ValueError("Choose the original local MP4")
        if output.is_relative_to(archive):
            raise ValueError("Keep the output outside the historical archive")
        if output.exists():
            raise FileExistsError(f"Choose a new output directory: {output}")
        arms = tuple(ARMS) if args.arm == "both" else (f"arm_{args.arm}",)
        report = prepare(video, archive, output, args.seed_second, args.end_second, args.victim, args.other, arms)
        print(f"Prepared and verified registration: {report['seed_registration']}", flush=True)
        print(f"Omitted IDs: {json.dumps(report['omitted_ids'])}", flush=True)
        print(f"Preparation report: {output / 'prepare.json'}", flush=True)
        if not args.dry_prepare:
            run_arms(video, output, report, args.device)
            print(f"Aligned comparison: {output / 'comparison.json'}")
            for arm in arms:
                print(f"Qt replay for {arm}: {report['replay_paths'][arm]}")
    except (OSError, ValueError, KeyError, TypeError, RuntimeError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
