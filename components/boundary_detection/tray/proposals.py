"""LSD evidence and pose proposals for the tray search."""

import numpy as np

from ..geometry import line_intersection
from ..lsd import detect_lsd_lines
from ..merge import merge_collinear_segments


def line_pool(view, config, lengths, *, merge=True):
    raw = detect_lsd_lines(view["image"], blur_size=3)
    length = np.linalg.norm(raw[:, 2:] - raw[:, :2], axis=1)
    midpoint = np.rint((raw[:, :2] + raw[:, 2:]) / 2).astype(int)
    inside = view["valid"][midpoint[:, 1], midpoint[:, 0]] != 0
    raw = raw[inside & (length >= lengths["min_line_length"])]
    length = np.linalg.norm(raw[:, 2:] - raw[:, :2], axis=1)
    raw = raw[np.argsort(-length, kind="stable")[:config.max_lines * 2]].astype(float)
    return raw, merged_pool(raw, config, lengths) if merge else raw[:config.max_lines]


def merged_pool(raw, config, lengths):
    pool = raw.copy()
    if config.merge and len(raw):
        groups = merge_collinear_segments(raw, min_segment_length=lengths["min_line_length"],
                                          check_source_length=False, check_axis=False,
                                          distance_tolerance=lengths["merge_distance"],
                                          max_gap=lengths["merge_gap"], min_coverage=0.5)
        if groups:
            pool = np.vstack((pool, [group["line"] for group in groups]))
    length = np.linalg.norm(pool[:, 2:] - pool[:, :2], axis=1)
    # Preserve rotated local edges; do not reuse table-border axis/region filters.
    return pool[np.argsort(-length, kind="stable")[:config.max_lines]]


def _same_corner_rays(first, second):
    a, b = first
    u, v = second
    return (a @ u > 0.97 and b @ v > 0.97) or (a @ v > 0.97 and b @ u > 0.97)


def find_corners(lines, config, shape, lengths):
    found = []
    tolerance = lengths["endpoint_gap"]
    for i, a in enumerate(lines):
        u = a[2:] - a[:2]
        u = u / np.linalg.norm(u)
        for j in range(i + 1, len(lines)):
            b = lines[j]
            v = b[2:] - b[:2]
            v = v / np.linalg.norm(v)
            if abs(u @ v) > np.sin(np.radians(config.angle_tolerance_deg)):
                continue
            point = line_intersection(a, b)
            if point is None or not (0 <= point[0] < shape[1] and 0 <= point[1] < shape[0]):
                continue
            gaps = [np.linalg.norm(line.reshape(2, 2) - point, axis=1).min() for line in (a, b)]
            if max(gaps) > tolerance:
                continue
            rays = [line.reshape(2, 2)[np.argmax(np.linalg.norm(line.reshape(2, 2) - point, axis=1))] - point
                    for line in (a, b)]
            rays = [ray / np.linalg.norm(ray) for ray in rays]
            strength = (sum(np.linalg.norm(line[2:] - line[:2]) for line in (a, b))
                        / (lengths["corner_nudge"] + sum(gaps)))
            found.append({"point": point, "rays": rays, "line_indices": [i, j], "strength": float(strength)})
    found.sort(key=lambda item: -item["strength"])
    unique = []
    for item in found:
        if not any(np.linalg.norm(item["point"] - old["point"]) < lengths["corner_dedup"]
                   and _same_corner_rays(item["rays"], old["rays"]) for old in unique):
            unique.append(item)
        if len(unique) >= config.max_corners:
            break
    return unique


def corner_proposals(corners, size):
    for index, item in enumerate(corners):
        rays = (item["rays"],) if size[0] == size[1] else (item["rays"], item["rays"][::-1])
        for first, second in rays:
            angle = np.arctan2(first[1], first[0])
            side = 1 if first[0] * second[1] - first[1] * second[0] > 0 else -1
            across = np.array([-first[1], first[0]]) * side
            center = item["point"] + first * size[0] / 2 + across * size[1] / 2
            yield center, angle, {"corner_index": index}


def local_proposals(center, angle, lengths, provenance):
    nudge = 2 * lengths["corner_nudge"]
    half_step = lengths["half_beam_step"]
    offsets = sorted({-half_step, -nudge, 0, nudge, half_step})
    for dx in offsets:
        for dy in offsets:
            for degrees in (-2, 0, 2):
                yield center + np.array([dx, dy]), angle + np.radians(degrees), provenance


def edge_seeds(lines, size, mask_center):
    for index, line in enumerate(lines[:12]):
        u = (line[2:] - line[:2]) / np.linalg.norm(line[2:] - line[:2])
        normal = np.array([-u[1], u[0]])
        on_line = line[:2] + u * ((mask_center - line[:2]) @ u)
        swaps = (False,) if size[0] == size[1] else (False, True)
        for swap in swaps:
            across = size[0] if swap else size[1]
            angle = np.arctan2(u[1], u[0]) + (np.pi / 2 if swap else 0)
            for side in (-1, 1):
                center = on_line + normal * side * across / 2
                yield center, angle, {"line_index": index, "search": "edge_beam"}


BEAM_MOVES = tuple((x, y) for x in (-1, 0, 1) for y in (-1, 0, 1) if x or y)


def beam_neighbors(center, angle, step):
    for x, y in BEAM_MOVES:
        yield center + step * np.array([x, y]) / np.hypot(x, y), angle
    for degrees in (-5, 5):
        yield center, angle + np.radians(degrees)
