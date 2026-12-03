"""Corner, single-edge and mask-search proposals for a known-size tray."""

from dataclasses import asdict, dataclass
import heapq
import math

import numpy as np

from ..scale import percent_to_length
from components.homography.geometry import transform_points
from .geometry import make_work_view
from .proposals import (BEAM_MOVES, beam_neighbors, corner_proposals, edge_seeds, find_corners,
                        line_pool, local_proposals, merged_pool)
from .scoring import TrayScorer, fit_score


@dataclass
class TrayConfig:
    mode: str = "auto"
    merge: bool = True
    max_work_size: int = 512
    roi_margin_pct: float = 25
    min_line_length_pct: float = 12
    angle_tolerance_deg: float = 12
    endpoint_gap_pct: float = 18
    edge_tolerance_pct: float = 2.5
    merge_distance_pct: float = 2.5
    merge_gap_pct: float = 30
    corner_dedup_pct: float = 3
    corner_nudge_pct: float = 1
    candidate_dedup_pct: float = 1.5
    max_lines: int = 64
    max_corners: int = 16
    angle_step_deg: float = 5
    search_pct: float = 35
    refine_rounds: int = 6
    min_mask_coverage: float | None = None
    min_corner_edge_support: float = 0.40
    min_single_edge_support: float = 0.20
    top_k: int = 5
    min_visible_fraction: float = 0.80
    min_mask_fill: float = 0.80
    min_mask_iou: float = 0.50
    min_adjacent_edge_support: float = 0.65

    def validate(self):
        if self.mode not in ("auto", "corner", "edge", "mask"):
            raise ValueError("mode must be auto, corner, edge or mask")
        for key in ("roi_margin_pct", "min_line_length_pct", "endpoint_gap_pct", "edge_tolerance_pct",
                    "merge_distance_pct", "merge_gap_pct", "corner_dedup_pct", "corner_nudge_pct",
                    "candidate_dedup_pct", "search_pct"):
            percent_to_length(getattr(self, key), 1, name=key)
        if not 0 < self.angle_tolerance_deg < 45 or not 0 < self.angle_step_deg <= 45:
            raise ValueError("Angle tolerance must be in (0,45); angle step in (0,45]")
        for key in ("min_mask_fill", "min_mask_iou", "min_corner_edge_support", "min_single_edge_support"):
            if not 0 <= getattr(self, key) <= 1:
                raise ValueError(f"{key} must be in [0,1]")
        if self.min_mask_coverage is not None and not 0 <= self.min_mask_coverage <= 1:
            raise ValueError("min_mask_coverage must be in [0,1]")
        if not 0 < self.min_adjacent_edge_support <= 1:
            raise ValueError("min_adjacent_edge_support must be in (0,1]")
        if not 0 < self.min_visible_fraction <= 1:
            raise ValueError("min_visible_fraction must be in (0,1]")
        for key in ("max_work_size", "max_lines", "max_corners", "top_k"):
            value = getattr(self, key)
            if isinstance(value, bool) or int(value) != value or value < (32 if key == "max_work_size" else 1):
                raise ValueError(f"Invalid {key}")
        if isinstance(self.refine_rounds, bool) or int(self.refine_rounds) != self.refine_rounds or self.refine_rounds < 0:
            raise ValueError("refine_rounds must be a non-negative integer")


def _work_lengths(size, config):
    short_side = float(min(size))
    lengths = {name: percent_to_length(getattr(config, f"{name}_pct"), short_side, name=f"{name}_pct")
               for name in ("min_line_length", "endpoint_gap", "edge_tolerance", "merge_distance", "merge_gap",
                            "corner_dedup", "corner_nudge", "candidate_dedup")}
    lengths["half_beam_step"] = 0.05 * short_side
    lengths["search_width"] = percent_to_length(config.search_pct, float(size[0]), name="search_pct")
    lengths["search_depth"] = percent_to_length(config.search_pct, float(size[1]), name="search_pct")
    return lengths


def _row_interval(row, width, height):
    """Enclose a homogeneous row on [-1, width] x [-1, height]."""
    a, b, c = map(float, row)
    x = (-a, a * width)
    y = (-b, b * height)
    lo = math.nextafter(min(x), -math.inf) + math.nextafter(min(y), -math.inf)
    hi = math.nextafter(max(x), math.inf) + math.nextafter(max(y), math.inf)
    return (math.nextafter(math.nextafter(lo, -math.inf) + c, -math.inf),
            math.nextafter(math.nextafter(hi, math.inf) + c, math.inf))


def _work_box_inside_frame(view, image_shape):
    height, width = view["mask"].shape
    rows = [_row_interval(row, float(width), float(height)) for row in view["work_to_image"]]
    if not all(math.isfinite(value) for interval in rows for value in interval):
        return False
    denominator = rows[2]
    if denominator[0] <= 0 <= denominator[1]:
        return False
    for numerator, length in zip(rows[:2], (image_shape[1], image_shape[0])):
        quotients = [n / d for n in numerator for d in denominator]
        lo = math.nextafter(min(quotients), -math.inf)
        hi = math.nextafter(max(quotients), math.inf)
        # The scorer also represents the continuous frame boundary in float32.
        if length < 1 or not (0.0 <= lo <= hi <= min(length - 1, float(np.float32(length - 1)))):
            return False
    return True


def _area_prune_reason(view, image_shape, config):
    mask_area = int(np.count_nonzero(view["mask"]))
    area = float(view["size"][0]) * float(view["size"][1])
    if not math.isfinite(area) or area <= 0:
        return None
    if config.min_mask_iou > 0 and mask_area > area:
        # mask_scores rounds M + visible_area before subtracting the intersection.
        denominator_floor = max(1.0, float(mask_area) - math.ulp(2.0 * mask_area))
        if area / denominator_floor < config.min_mask_iou:
            return "mask_area_too_large"
    if min(1.0, mask_area / area) <= config.min_mask_fill and _work_box_inside_frame(view, image_shape):
        return "mask_area_too_small"
    return None


def _search_beam(seeds, scorer, method, rounds):
    width, depth = scorer.view["size"]
    step = 0.10 * min(width, depth)
    period = np.pi / 2 if width == depth else np.pi
    poses, scores = {}, {}

    def add(frontier, center, angle, provenance):
        key = (round(float(center[0]), 7), round(float(center[1]), 7),
               round(float(angle % period), 9) % round(period, 9))
        if key not in scores:
            poses[key] = center, angle, provenance
            scores[key] = scorer.coarse_score(center, angle, method)
        frontier[key] = None

    frontier = {}
    for center, angle, provenance in seeds:
        add(frontier, center, angle, provenance)
    for round_index in range(rounds + 1):
        ranked = sorted(frontier, key=scores.__getitem__, reverse=True)[:3]
        selected = [key for key in ranked if np.isfinite(scores[key])]
        if round_index == rounds or not selected:
            break
        if round_index and set(selected) == set(beam):
            break
        beam = selected
        frontier = dict.fromkeys(beam)
        for key in beam:
            center, angle, provenance = poses[key]
            for position, rotation in beam_neighbors(center, angle, step):
                add(frontier, position, rotation, provenance)
    return [poses[key] for key in selected], len(scores), round_index


def _mask_seeds(scorer, centers, config):
    width, depth = scorer.view["size"]
    angles = np.arange(0, 90 if width == depth else 180, config.angle_step_deg)
    return ((center, angle, {"search": "mask_beam"}) for center in centers for angle in np.radians(angles))


def _rank(proposals, method, scorer, config):
    heap, count = [], 0

    def offer(scored, serial):
        item, visible_work_area = scored
        entry = (_reliable_corner(item, method, config), item["score"], serial, item, visible_work_area)
        if len(heap) < max(20, config.top_k * 4):
            heapq.heappush(heap, entry)
        elif entry[:3] > heap[0][:3]:
            heapq.heapreplace(heap, entry)

    for index, proposal in enumerate(proposals):
        scored = scorer.score(proposal, method)
        if scored is None:
            continue
        count += 1
        offer(scored, index)
    ranked = []
    for _, _, _, item, visible_work_area in heap:
        proposal = (np.asarray(item["center_work"]), np.radians(item["angle_deg"]), item["provenance"])
        if method == "mask":
            exact = scorer.score(proposal, method, exact=True)
            if exact is not None:
                ranked.append(exact[0])
            continue
        # Only the mask sampling changes at this stage. The original LSD score
        # was already computed for this exact position and angle.
        center, angle, _ = proposal
        coverage, fill, iou = scorer.mask_scores(center, angle, scorer.all_points, visible_work_area)
        item.update(mask_coverage=coverage, mask_fill=fill, mask_iou=iou,
                    score=fit_score(method, fill, iou, item["edge_support"], item["corner_support"]))
        ranked.append(item)
    ranked.sort(key=lambda item: (_acceptance(item, method, config) is not None,
                                  _reliable_corner(item, method, config), item["score"]), reverse=True)
    unique = []
    period = 90 if scorer.view["size"][0] == scorer.view["size"][1] else 180
    for item in ranked:
        if not any(np.linalg.norm(np.asarray(item["center_work"]) - old["center_work"]) < scorer.thresholds["candidate_dedup"]
                   and abs(((item["angle_deg"] - old["angle_deg"] + period / 2) % period) - period / 2) < 2 for old in unique):
            unique.append(item)
        if len(unique) >= config.top_k:
            break
    return count, unique


def _reliable_corner(item, method, config):
    return (method != "mask" and config.min_mask_coverage is None
            and item["mask_fill"] > config.min_mask_fill
            and item["mask_iou"] >= config.min_mask_iou
            and item["corner_support"] >= config.min_adjacent_edge_support)


def _acceptance(item, method, config):
    if not (item["mask_fill"] > config.min_mask_fill and item["mask_iou"] >= config.min_mask_iou):
        return None
    edge_ok = item["edge_support"] >= _min_edge_support(method, config)
    if config.min_mask_coverage is not None:
        return "mask_coverage" if edge_ok and item["mask_coverage"] >= config.min_mask_coverage else None
    if edge_ok:
        return "mask_fill"
    return "reliable_corner" if _reliable_corner(item, method, config) else None


def _accepted_candidate(top, method, config):
    return next((item for item in top if _acceptance(item, method, config) is not None), None)


def _min_edge_support(method, config):
    if method in ("corner", "local"):
        return config.min_corner_edge_support
    return config.min_single_edge_support if method == "edge" else 0.0


def _fit_seeds(seeds, method, scorer, config):
    beam, count, rounds = _search_beam(seeds, scorer, method, int(config.refine_rounds))
    diagnostics = []
    for center, angle, provenance in beam:
        proposals = (local_proposals(center, angle, scorer.thresholds, provenance)
                     if config.refine_rounds else [(center, angle, provenance)])
        evaluated, top = _rank(proposals, method, scorer, config)
        count += evaluated
        if _accepted_candidate(top, method, config):
            return count, top, rounds
        diagnostics.extend(top)
    diagnostics.sort(key=lambda item: -item["score"])
    return count, diagnostics[:config.top_k], rounds


def _rank_local(corners, scorer, config):
    points = transform_points(corners, scorer.view["image_to_work"])
    center = points.mean(axis=0)
    axis = points[1] - points[0]
    angle = np.arctan2(axis[1], axis[0])
    return _fit_seeds([(center, angle, {"initialization": "previous_accepted_corners"})],
                      "local", scorer, config)


def _rank_complete(method, scorer, config, lines, corners):
    if method == "corner":
        return _fit_seeds(corner_proposals(corners, scorer.view["size"]), method, scorer, config)
    if method == "edge":
        return _fit_seeds(edge_seeds(lines, scorer.view["size"], scorer.center), method, scorer, config)

    count, top, rounds = _fit_seeds(_mask_seeds(scorer, [scorer.center], config), method, scorer, config)
    if _accepted_candidate(top, method, config):
        return count, top, rounds
    bbox_center = (scorer.all_points.min(axis=0) + scorer.all_points.max(axis=0)) / 2
    offsets = np.array(((0, 0), *BEAM_MOVES), dtype=float)
    offsets *= [scorer.thresholds["search_width"], scorer.thresholds["search_depth"]]
    retry_count, retry_top, retry_rounds = _fit_seeds(
        _mask_seeds(scorer, bbox_center + offsets, config), method, scorer, config)
    if _accepted_candidate(retry_top, method, config):
        top = retry_top
    else:
        top = sorted(top + retry_top, key=lambda item: -item["score"])[:config.top_k]
    return count + retry_count, top, rounds + retry_rounds


def fit_tray(image, mask, size, *, image_to_plane=None, config=None, initial_corners=None):
    """Fit one rectangular tray; size is in pixels or calibrated plane units.

    Results are geometry proposals requiring visual validation, not measured
    accuracy guarantees. All image corners refer to the original input image.
    """
    config = config or TrayConfig()
    config.validate()
    image = np.asarray(image)
    mask = np.asarray(mask)
    size = np.asarray(size, dtype=float)
    if image.dtype != np.uint8 or image.ndim != 3 or image.shape[2] != 3:
        raise ValueError("image must be a uint8 BGR image")
    if mask.ndim != 2 or mask.shape != image.shape[:2] or not np.isfinite(mask).all():
        raise ValueError("mask must be finite and match the original image dimensions")
    mask = mask != 0
    if not mask.any():
        raise ValueError("Cannot fit a tray to an empty mask")
    if size.shape != (2,) or not np.isfinite(size).all() or (size <= 0).any():
        raise ValueError("size must be a positive finite width/depth pair")
    if initial_corners is not None:
        initial_corners = np.asarray(initial_corners, dtype=float)
        if initial_corners.shape != (4, 2) or not np.isfinite(initial_corners).all():
            raise ValueError("initial_corners must be four finite cyclic image points")
    margin = percent_to_length(config.roi_margin_pct, 1, name="roi_margin_pct")
    view = make_work_view(image, mask, size, image_to_plane, config.max_work_size, margin)
    lengths = _work_lengths(view["size"], config)
    reason = _area_prune_reason(view, image.shape, config)
    if reason is None:
        result = _search_work_view(view, image.shape, config, lengths, initial_corners)
    else:
        if config.mode == "auto" and initial_corners is not None:
            # A pruned local fit must still reject an unprojectable seed.
            transform_points(initial_corners, view["image_to_work"])
        result = {"success": False, "best": None, "stages": [], "raw_lines_work": [],
                  "candidate_lines_work": [], "corner_candidates_work": [], "area_prune_reason": reason}
    return {**result, "needs_review": True,
            "coordinate_space": "image_pixels" if image_to_plane is None else "calibrated_plane",
            "requested_size": size.tolist(), "corner_order": "cyclic; width follows reported angle",
            "config": asdict(config),
            "percentage_basis": {"local_lengths": "tray_short_side_work_px",
                                 "tray_short_side_work_px": float(min(view["size"])),
                                 "search": "tray_width_and_depth_work_px", "tray_size_work_px": view["size"].tolist(),
                                 "roi_margin": "bbox_max_span_padding_and_tray_diagonal_radius_multiplier"},
            "resolved_lengths_work_px": lengths,
            "image_to_work": view["image_to_work"].tolist(), "work_size": list(view["mask"].shape[::-1])}


def _search_work_view(view, image_shape, config, lengths, initial_corners):
    local = initial_corners is not None and config.mode == "auto"
    raw, lines = line_pool(view, config, lengths, merge=not local)
    corners = [] if local else find_corners(lines, config, view["mask"].shape, lengths)
    scorer = TrayScorer(view, raw, image_shape, config, lengths)
    stages, chosen = [], None
    for method in (("local", "corner", "edge", "mask") if local else ("corner", "edge", "mask")):
        if config.mode != "auto" and config.mode != method:
            continue
        if method == "corner" and local:
            lines = merged_pool(raw, config, lengths)
            corners = find_corners(lines, config, view["mask"].shape, lengths)
        if method == "local":
            count, top, rounds = _rank_local(initial_corners, scorer, config)
        else:
            count, top, rounds = _rank_complete(method, scorer, config, lines, corners)
        if method == "mask":
            # Edge evidence is reported for the retained candidates only.
            for item in top:
                item.update(scorer.edge_evidence(np.asarray(item["corners_work"])))
        accepted_item = _accepted_candidate(top, method, config)
        accepted = accepted_item is not None
        stages.append({"method": method, "candidate_count": count, "beam_rounds": rounds,
                       "accepted": accepted, "top": top,
                       "accepted_index": top.index(accepted_item) if accepted else None})
        if accepted:
            accepted_item["acceptance"] = _acceptance(accepted_item, method, config)
            chosen = accepted_item
            break
    success = chosen is not None
    if chosen is None:
        available = [stage["top"][0] for stage in stages if stage["top"]]
        chosen = max(available, key=lambda item: item["mask_fill"]) if available else None
    return {"success": success, "best": chosen, "stages": stages,
            "raw_lines_work": raw.tolist(), "candidate_lines_work": lines.tolist(),
            "corner_candidates_work": [{"point": c["point"].tolist(), "line_indices": c["line_indices"],
                                         "strength": c["strength"]} for c in corners]}
