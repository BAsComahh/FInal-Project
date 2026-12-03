"""One-frame SAM search and missing-instance retrieval, without business-state writes."""
import logging

import cv2
import numpy as np
from PIL import Image
from application import config

from components.dinov2 import DinoV2Extractor, load_references, rank_candidates
from components.dinov2.matching import rank_similarities
from components.registration.references import extract_references
from components.sam3 import Sam3Segmenter
from .recovery import candidate_overlap_diagnostics, evaluate_candidate_overlap, masks_overlap, validate_overlap_limit
from .status import within_area_bounds


def decide_matches(unit_ids, references, candidates, masks, occupied, *, similarity, margin,
                   normal_masks=None, overlap_limit=0.0, reference_seed_areas=None, area_scale_bounds=None,
                   reference_seed_area_provenance=None):
    """Conservative gating; never force a one-to-one assignment or steal occupied pixels."""
    overlap_limit = validate_overlap_limit(overlap_limit)
    rows, overlap_stats, effective_occupied = _rank_matches(
        unit_ids, references, candidates, masks, occupied, similarity, margin, normal_masks, overlap_limit,
    )
    _attach_overlap_diagnostics(rows, masks, effective_occupied, overlap_stats, overlap_limit)
    for row in rows:
        _check_top_area(row, masks, reference_seed_areas, area_scale_bounds, reference_seed_area_provenance)
    return rows


def _check_top_area(row, masks, areas, bounds, provenance):
    low, high = bounds or (config.AUTO_RECOVERY_MIN_AREA_RATIO, config.AUTO_RECOVERY_MAX_AREA_RATIO)
    index = row["candidate_id"]
    area = int(np.count_nonzero(masks[index])) if index is not None else None
    seed = (areas or {}).get(row["unit_id"])
    seed = float(seed) if seed is not None and np.isfinite(seed) and seed > 0 else None
    ratio = area / seed if area is not None and seed is not None else None
    rejected = row["automatic"] and (ratio is None or not within_area_bounds(ratio, low, high))
    row.update(candidate_original_area=area, reference_seed_area_px=seed,
               reference_seed_area_provenance=provenance if seed is not None else None,
               candidate_area_ratio=ratio, area_scale_min=low, area_scale_max=high, area_scale_rejected=rejected)
    if rejected:
        row.update(automatic=False, reason="Reference scale unavailable" if seed is None else
                   "Candidate area outside scale bounds")


def _same_rectified_grid(saved, current, frame_size):
    """Certify a native cutout area only for the actual search raster."""
    try:
        for grid in (saved, current):
            if grid["coordinate_space"] != "rectified_table_pixels":
                return False
            for key in ("image_size", "source_image_size"):
                size = np.asarray(grid[key])
                if size.shape != (2,) or size.dtype.kind not in "iu" or (size <= 0).any():
                    return False
            if not np.array_equal(grid["image_size"], frame_size):
                return False
        if not np.array_equal(saved["source_image_size"], current["source_image_size"]):
            return False
        original, observed = (np.asarray(grid["homography"]["matrix"]) for grid in (saved, current))
        return (original.shape == (3, 3) and original.dtype.kind in "iuf" and observed.dtype.kind in "iuf"
                and np.array_equal(original, observed) and np.isfinite(original).all()
                and np.linalg.matrix_rank(original.astype(float)) == 3)
    except (KeyError, IndexError, TypeError, ValueError, OverflowError, np.linalg.LinAlgError):
        return False


def _rank_matches(unit_ids, references, candidates, masks, occupied, similarity, margin, normal_masks, overlap_limit):
    if (not np.isfinite([similarity, margin]).all() or not -1 <= similarity <= 1 or not 0 <= margin <= 2):
        raise ValueError("Invalid automatic-recovery similarity/margin configuration")
    normal_masks = None if normal_masks is None else tuple(normal_masks)
    effective_occupied = occupied
    if normal_masks:
        effective_occupied = np.asarray(occupied, dtype=bool).copy()
        for _, other in normal_masks:
            effective_occupied |= other
    overlap_stats = {}
    if normal_masks is None or overlap_limit <= 0.0:
        eligible = [i for i, mask in enumerate(masks) if mask.any() and not masks_overlap(mask, effective_occupied)]
    else:
        eligible = []
        for index, mask in enumerate(masks):
            allowed, _, stats = evaluate_candidate_overlap(
                mask, normal_masks, occupied=effective_occupied, overlap_limit=overlap_limit,
            )
            if allowed:
                eligible.append(index)
                overlap_stats[index] = stats
    ranked = rank_candidates(unit_ids, references, candidates[eligible])
    return _gate_rankings(ranked["rankings"], eligible, masks, similarity, margin), overlap_stats, effective_occupied


def _attach_overlap_diagnostics(rows, masks, occupied, overlap_stats, overlap_limit):
    for row in rows:
        row["overlap_limit"] = overlap_limit
        index = row["candidate_id"]
        if index is None:
            continue
        if index not in overlap_stats:
            _, _, overlap_stats[index] = evaluate_candidate_overlap(masks[index], None, occupied=occupied)
        row.update(candidate_overlap_diagnostics(overlap_stats[index]))


def _gate_rankings(rows, eligible, masks, similarity, margin):
    for row in rows:
        row["candidate_ids"] = [eligible[i] for i in row["candidate_ids"]]
    plausible = [row for row in rows if row["candidate_ids"] and row["scores"][0] >= similarity]
    contested = set()
    for i, row in enumerate(plausible):
        for other in plausible[i + 1:]:
            if masks_overlap(masks[row["candidate_ids"][0]], masks[other["candidate_ids"][0]]):
                contested.update((row["unit_id"], other["unit_id"]))
    for row in rows:
        index = row["candidate_ids"][0] if row["candidate_ids"] else None
        reason = ("No unoccupied candidate" if index is None else
                  "Competing missing instances" if row["unit_id"] in contested else
                  "No runner-up for margin check" if row["top_two_margin"] is None else
                  "Low similarity or small margin" if not _passes_scores(row, similarity, margin) else
                  "Automatic match")
        row.update(candidate_id=index, automatic=reason == "Automatic match", reason=reason)
    return rows


def _passes_scores(row, similarity, margin):
    gap = row["top_two_margin"]
    return gap is not None and row["scores"][0] >= similarity and gap >= margin


def _axis_cutout(image):
    # §4.3 offline comparison: undirected foreground PCA plus a near-square test.
    if "A" not in image.getbands():
        return None
    y, x = np.nonzero(np.asarray(image.getchannel("A")) >= 128)
    if len(x) < 3:
        return None
    values, vectors = np.linalg.eigh(np.cov(np.stack((x, y))))
    angle = np.degrees(np.arctan2(vectors[1, -1], vectors[0, -1])) % 180
    rotated = image.rotate(angle, resample=Image.Resampling.BICUBIC, expand=True)
    box = rotated.getchannel("A").getbbox()
    if box is None:
        return None
    return rotated.crop(box), values[-1] / max(values[0], 1e-9) < 1.25


def _aligned_cosines(extractor, references, candidates):
    ref_axes = [_axis_cutout(image) for image in references]
    can_axes = [_axis_cutout(image) for image in candidates]
    if any(axis is None for axis in (*ref_axes, *can_axes)):
        # An unknown angle must not remove a runner-up or a Missing competitor.
        return None
    ref_images, square_refs = zip(*ref_axes)
    variants, spans = [], []
    for image, square in can_axes:
        start = len(variants)
        variants.extend((image, image.transpose(Image.Transpose.ROTATE_180)))
        if square or any(square_refs):
            variants.extend((image.transpose(Image.Transpose.ROTATE_90), image.transpose(Image.Transpose.ROTATE_270)))
        spans.append((start, square))
    dots = extractor.encode(ref_images) @ extractor.encode(variants).T
    return np.clip([[row[start:start + (4 if square or square_ref else 2)].max() for start, square in spans]
                    for row, square_ref in zip(dots, square_refs)], -1, 1)


def _align_inconclusive(extractor, ids, rows, reference_images, candidate_images, raw_references, raw_candidates,
                        masks, similarity, margin, targets, areas=None, bounds=None, provenance=None):
    attempts = {row["unit_id"] for row in rows if row["unit_id"] in targets
                and row["reason"] == "Low similarity or small margin"}
    if not attempts:
        return rows
    eligible = sorted(rows[0]["candidate_ids"])
    raw_unfiltered = rank_candidates(ids, raw_references, raw_candidates)["rankings"]
    # A raw match blocked solely by occupancy stays blocked, even if alignment
    # would give a different unoccupied candidate a high score.
    attempts.difference_update(row["unit_id"] for row in raw_unfiltered if row["unit_id"] in attempts
                               and _passes_scores(row, similarity, margin) and row["candidate_ids"][0] not in eligible)
    if not attempts:
        return rows
    attempted_rows = [row for row in rows if row["unit_id"] in attempts]
    for row in attempted_rows:
        row.update(aligned_scores=[], aligned_candidate_ids=[], aligned_top_two_margin=None,
                   aligned_candidate_id=None, aligned_candidate_area_ratio=None, aligned_area_scale_rejected=False,
                   aligned_reason="2D alignment failed")
    scores = _aligned_cosines(extractor, reference_images, [candidate_images[i] for i in eligible])
    if scores is None:
        for row in attempted_rows:
            row["aligned_reason"] = "Unable to estimate a required alignment axis"
        return rows
    aligned = _gate_rankings(rank_similarities(ids, scores)["rankings"], eligible, masks, similarity, margin)
    raw_claims = [(row["unit_id"], masks[row["candidate_id"]]) for row in rows
                  if row["candidate_id"] is not None and row["scores"][0] >= similarity]
    result = rows.copy()
    for index, alternative in enumerate(aligned):
        uid = alternative["unit_id"]
        if uid not in attempts:
            continue
        if alternative["automatic"]:
            mask = masks[alternative["candidate_id"]]
            if any(other != uid and masks_overlap(mask, claim) for other, claim in raw_claims):
                alternative.update(automatic=False, reason="Competing raw missing instance")
        _check_top_area(alternative, masks, areas, bounds, provenance)
        if alternative["automatic"]:
            result[index] = {**alternative, "reason": "Automatic match (2D aligned)", "aligned": True}
        result[index].update(aligned_scores=alternative["scores"][:5],
                             aligned_candidate_ids=alternative["candidate_ids"][:5],
                             aligned_top_two_margin=alternative["top_two_margin"],
                             aligned_candidate_id=alternative["candidate_id"],
                             aligned_candidate_area_ratio=alternative.get("candidate_area_ratio"),
                             aligned_area_scale_rejected=alternative.get("area_scale_rejected", False),
                             aligned_reason=alternative["reason"])
    return result


class AutomaticRecoveryEngine:
    def __init__(self, device=None):
        self.segmenter = Sam3Segmenter(device=device)
        self.extractor = DinoV2Extractor(device=device)
        self._references = {}
        self._images = {}
        self.load_error = None

    def reset_references(self):
        self._references.clear()
        self._images.clear()

    def load(self):
        try:
            self.segmenter.load()
            self.extractor.load()
        except Exception as error:
            self.load_error = str(error)
            raise
        self.load_error = None

    def search(self, frame, folder, targets, occupied, *, prompt, detection_threshold, similarity, margin, cancelled,
               alignment_targets=(), normal_masks=None, overlap_limit=0.0, reference_seed_areas=None,
               area_scale_bounds=None, reference_seed_area_provenance=None, current_registration_grid=None):
        overlap_limit = validate_overlap_limit(overlap_limit)
        if self.load_error is not None:
            raise ValueError(f"Automatic recovery models unavailable: {self.load_error}")
        if cancelled.is_set():
            raise ValueError("Automatic search cancelled")
        root, images, samples, _ = load_references(folder, image_cache=self._images)
        if current_registration_grid is not None:
            # Registration cutout alpha is the cropped original mask at its native resolution.
            reference_seed_areas = {sample["unit_id"]: int(np.count_nonzero(image.getchannel("A")))
                                    for sample, image in zip(samples, images)
                                    if _same_rectified_grid(sample.get("source"), current_registration_grid,
                                                            frame.shape[1::-1])}
            reference_seed_area_provenance = "registration_mask_identical_grid"
        available = {sample["unit_id"]: ((root, sample["unit_id"], sample["cutout_sha256"]), image)
                     for sample, image in zip(samples, images)}
        ids = [target["unit_id"] for target in targets]
        if len(set(ids)) != len(ids) or set(ids) - available.keys():
            raise ValueError("Automatic targets must be registered missing instances")
        keys = {key for key, _ in available.values()}
        self._references = {key: vector for key, vector in self._references.items() if key in keys}
        missing = [available[uid] for uid in ids if available[uid][0] not in self._references]
        if missing:
            vectors = self.extractor.encode([image for _, image in missing])
            self._references.update({key: vector for (key, _), vector in zip(missing, vectors)})
        detection = self.segmenter.segment(frame, prompt, threshold=detection_threshold)
        if cancelled.is_set():
            raise ValueError("Automatic search cancelled")
        cutouts = extract_references(frame, {"object_ids": list(range(len(detection["masks"]))), "masks": detection["masks"]})
        nonempty = [item for item in cutouts if item["cutout"] is not None]
        masks = np.asarray([item["mask"] for item in nonempty], dtype=bool).reshape(-1, *frame.shape[:2])
        candidate_images = [Image.fromarray(cv2.cvtColor(item["cutout"], cv2.COLOR_BGRA2RGBA)) for item in nonempty]
        vectors = self.extractor.encode(candidate_images)
        if cancelled.is_set():
            raise ValueError("Automatic search cancelled")
        raw_references = np.asarray([self._references[available[uid][0]] for uid in ids])
        rows, overlap_stats, effective_occupied = _rank_matches(
            ids, raw_references, vectors, masks, occupied, similarity, margin, normal_masks, overlap_limit,
        )
        for row in rows:
            _check_top_area(row, masks, reference_seed_areas, area_scale_bounds, reference_seed_area_provenance)
        eligible_count = len(rows[0]["candidate_ids"]) if rows else 0
        counts = {"raw_candidate_count": len(detection["masks"]), "eligible_count": eligible_count,
                  "occupied_filtered_count": len(masks) - eligible_count}
        if any(row["unit_id"] in alignment_targets and row["reason"] == "Low similarity or small margin"
               for row in rows):
            try:
                rows = _align_inconclusive(self.extractor, ids, rows, [available[uid][1] for uid in ids],
                                           candidate_images, raw_references, vectors, masks, similarity, margin,
                                           alignment_targets, reference_seed_areas, area_scale_bounds,
                                           reference_seed_area_provenance)
            except Exception as error:
                logging.getLogger(__name__).warning("2D recovery alignment failed: %s", error)
        if cancelled.is_set():
            raise ValueError("Automatic search cancelled")
        _attach_overlap_diagnostics(rows, masks, effective_occupied, overlap_stats, overlap_limit)
        for target, row in zip(targets, rows):
            row.update(object_id=target["object_id"], **counts)
        return {"rows": rows, "masks": masks, **counts}
