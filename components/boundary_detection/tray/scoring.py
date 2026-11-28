"""Visibility, fill and exact LSD evidence for one tray candidate."""

import cv2
import numpy as np

from components.homography.geometry import transform_points
from ..geometry import rectangle_corners as rectangle
from .directional_chamfer import DirectionalChamfer


_EDGE_SAMPLES = np.linspace(0.03, 0.97, 24)[:, None]


class TrayScorer:
    def __init__(self, view, raw, image_shape, config, lengths):
        self.view, self.config = view, config
        height, width = image_shape[:2]
        self.frame_polygon = np.array([[0, 0], [width - 1, 0], [width - 1, height - 1], [0, height - 1]],
                                      dtype=np.float32)
        self.thresholds = lengths
        ys, xs = np.nonzero(view["mask"])
        self.all_points = np.column_stack((xs, ys)).astype(float)
        indices = np.linspace(0, len(xs) - 1, min(4096, len(xs))).astype(int)
        self.points = self.all_points[indices]
        self.center = self.all_points.mean(axis=0)
        self.raw = raw
        self.line_delta = raw[:, 2:] - raw[:, :2]
        self.line_length_sq = (self.line_delta ** 2).sum(axis=1)
        self.lengths = np.linalg.norm(self.line_delta, axis=1)
        self.directions = self.line_delta / np.maximum(self.lengths[:, None], 1e-9)
        self.angle_cosine = np.cos(np.radians(config.angle_tolerance_deg))
        self.tolerance = lengths["edge_tolerance"]
        self.mask_area = len(self.all_points)
        self.area = float(np.prod(view["size"]))
        self._chamfer = None

    @property
    def chamfer(self):
        if self._chamfer is None:
            self._chamfer = DirectionalChamfer(self.view, self.raw, self.tolerance,
                                               np.radians(self.config.angle_tolerance_deg))
        return self._chamfer

    def mask_scores(self, center, angle, points, visible_work_area):
        delta = points - center
        u = np.array([np.cos(angle), np.sin(angle)])
        v = np.array([-u[1], u[0]])
        edge_x = np.abs(delta @ u) - self.view["size"][0] / 2
        edge_y = np.abs(delta @ v) - self.view["size"][1] / 2
        # A pixel centred exactly on an edge contributes one half on that axis.
        tolerance = 1e-9
        share_x = (edge_x < -tolerance) + 0.5 * (np.abs(edge_x) <= tolerance)
        share_y = (edge_y < -tolerance) + 0.5 * (np.abs(edge_y) <= tolerance)
        coverage = float((share_x * share_y).mean())
        intersection = min(coverage * self.mask_area, visible_work_area)
        iou = intersection / max(1, self.mask_area + visible_work_area - intersection)
        return coverage, intersection / visible_work_area, iou

    def coarse_score(self, center, angle, method):
        polygons = self.polygons(center, angle)
        if polygons is None:
            return -np.inf
        _, _, _, visible_work_area = polygons
        points = self.points if method == "mask" else self.points[::4]
        _, fill, iou = self.mask_scores(center, angle, points, visible_work_area)
        if method == "mask" or not len(self.raw):
            return fit_score(method, fill, iou, 0.0, 0.0)
        distance = self.chamfer.distances(np.asarray([center]), angle)[0]
        _, edge_support, corner_support = _edge_evidence(np.exp(-0.5 * (distance / self.tolerance) ** 2))
        return fit_score(method, fill, iou, edge_support, corner_support)

    def polygons(self, center, angle):
        polygon = rectangle(center, angle, self.view["size"])
        height, width = self.view["mask"].shape
        if ((polygon < -1e-6).any() or (polygon[:, 0] > width - 1 + 1e-6).any() or (polygon[:, 1] > height - 1 + 1e-6).any()):
            return None
        mapping = self.view["work_to_image"]
        divisors = polygon @ mapping[2, :2] + mapping[2, 2]
        if not ((divisors > 0).all() or (divisors < 0).all()):
            return None
        image_polygon = transform_points(polygon, mapping)
        visible_fraction = 1.0
        visible_work_area = self.area
        if ((image_polygon < -1e-6).any() or
                (image_polygon > self.frame_polygon[2] + 1e-6).any()):
            projected = image_polygon.astype(np.float32)
            if not cv2.isContourConvex(projected):
                return None
            area = cv2.contourArea(projected)
            visible_area, clipped = cv2.intersectConvexConvex(projected, self.frame_polygon)
            if area <= 0 or visible_area <= 0:
                return None
            visible_fraction = min(visible_area / area, 1.0)
            if visible_fraction + 1e-6 < self.config.min_visible_fraction:
                return None
            # The image-space gate and mask scoring use different areas under perspective.
            clipped_work = transform_points(clipped.reshape(-1, 2), self.view["image_to_work"])
            visible_work_area = min(cv2.contourArea(clipped_work.astype(np.float32)), self.area)
            if visible_work_area <= 0:
                return None
        return polygon, image_polygon, visible_fraction, visible_work_area

    def edge_evidence(self, polygon):
        samples_per_side = np.zeros((4, 24))
        for index, (a, b) in enumerate(zip(polygon, np.roll(polygon, -1, axis=0))):
            direction = (b - a) / np.linalg.norm(b - a)
            aligned = np.abs(self.directions @ direction) >= self.angle_cosine
            lines = self.raw[aligned]
            if not len(lines):
                continue
            samples = a + _EDGE_SAMPLES * (b - a)
            x, y = np.rint(samples).astype(int).T
            visible = self.view["visible"][y, x]
            line_delta = self.line_delta[aligned]
            offset = samples[:, None] - lines[None, :, :2]
            t = np.clip((offset * line_delta).sum(axis=2) / self.line_length_sq[aligned], 0, 1)
            nearest = lines[None, :, :2] + t[:, :, None] * line_delta
            distances = np.linalg.norm(samples[:, None] - nearest, axis=2).min(axis=1)
            samples_per_side[index] = np.exp(-0.5 * (distances / self.tolerance) ** 2) * visible
        sides, edge_support, corner_support = _edge_evidence(samples_per_side)
        return dict(edge_support=edge_support, edge_support_per_side=sides.tolist(),
                    corner_support=corner_support)

    def score(self, proposal, method, *, exact=False):
        center, angle, provenance = proposal
        polygons = self.polygons(center, angle)
        if polygons is None:
            return None
        polygon, image_polygon, visible_fraction, visible_work_area = polygons
        points = self.all_points if exact else self.points
        coverage, fill, iou = self.mask_scores(center, angle, points, visible_work_area)
        evidence = (self.edge_evidence(polygon) if method != "mask" else
                    dict(edge_support=0.0, edge_support_per_side=[0.0] * 4, corner_support=0.0))
        score = fit_score(method, fill, iou, evidence["edge_support"], evidence["corner_support"])
        return {"method": method, "score": score, "mask_coverage": coverage, "mask_fill": fill,
                "mask_iou": float(iou), "visible_fraction": visible_fraction,
                **evidence,
                "center_work": np.asarray(center).tolist(), "angle_deg": float(np.degrees(angle) % 180),
                "corners_work": polygon.tolist(), "corners_image": image_polygon.tolist(),
                "corners_plane": transform_points(polygon, self.view["work_to_plane"]).tolist(),
                "center_plane": transform_points(center, self.view["work_to_plane"]).tolist(),
                "provenance": provenance}, visible_work_area


def _edge_evidence(samples):
    sides = samples.mean(axis=1)
    # A corner needs two supported sides and visible evidence near their shared vertex.
    supported_sides = np.minimum(sides, np.roll(sides, -1))
    starts = samples[:, :4].mean(axis=1)
    ends = samples[:, -4:].mean(axis=1)
    supported_vertices = np.minimum(ends, np.roll(starts, -1))
    corner = np.minimum(supported_sides, supported_vertices).max()
    return sides, float(sides.mean()), float(corner)


def fit_score(method, fill, iou, edge_support, corner_support):
    if method == "mask":
        return 0.8 * fill + 0.2 * iou
    return 0.65 * edge_support + 0.20 * corner_support + 0.15 * fill
