"""First-frame terrain prompts and conversion to the game's metric polygon."""

from dataclasses import replace

import cv2
import numpy as np

from components.game_rules.geometry import triangles
from components.game_rules.scene import validate_scene
from components.homography import transform_points
from .contracts import CommandReceipt, TerrainPromptSnapshot, freeze


def _has_2x2_interior(mask, contour):
    x, y, width, height = cv2.boundingRect(contour)
    if width < 2 or height < 2:
        return False
    region = np.zeros((height, width), dtype=np.uint8)
    cv2.drawContours(region, [contour - (x, y)], -1, 1, thickness=cv2.FILLED)
    component = (region > 0) & mask[y:y + height, x:x + width]
    return bool((component[:-1, :-1] & component[:-1, 1:] & component[1:, :-1] & component[1:, 1:]).any())


def _polygon_mask_fill(mask, points):
    x, y, width, height = cv2.boundingRect(points.astype(np.int32))
    if width <= 0 or height <= 0:
        return 0.0
    filled = np.zeros((height, width), dtype=np.uint8)
    cv2.fillPoly(filled, [(points - (x, y)).astype(np.int32)], 1)
    poly_pixels = int(np.count_nonzero(filled))
    if poly_pixels <= 0:
        return 0.0
    covered = int(np.count_nonzero((filled > 0) & mask[y:y + height, x:x + width]))
    return covered / poly_pixels


def mask_to_terrain_polygon(mask, homography, source_to_plane, board_size_mm):
    mask_bool = np.asarray(mask, dtype=bool)
    contours, _ = cv2.findContours(mask_bool.astype(np.uint8), cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    contour = max(contours, key=cv2.contourArea, default=None)
    # Require a genuinely enclosed 2D region (nonzero contour area and at least one 2x2 filled block).
    if contour is None or cv2.contourArea(contour) <= 0.0 or not _has_2x2_interior(mask_bool, contour):
        return None, None, "SAM3 found no enclosed terrain area. Adjust the prompts or use Polygon."

    # Back off before using a hull so thin and concave shapes retain their geometry.
    for use_hull in (False, True):
        outline = cv2.convexHull(contour) if use_hull else contour
        perimeter = cv2.arcLength(outline, True)
        min_fill = 0.50 if use_hull else 0.25
        for factor in (0.015, 0.008, 0.004, 0.002, 0.001, 0.0):
            points = cv2.approxPolyDP(outline, factor * perimeter, True).reshape(-1, 2)
            if len(points) < 3 or _polygon_mask_fill(mask_bool, points) < min_fill:
                continue
            try:
                source = transform_points(points, homography["inverse_matrix"])
                metric = transform_points(source, source_to_plane)
                scene = validate_scene({
                    "ruleset": "kow4-mini", "board_size_mm": board_size_mm,
                    "terrain": [{"terrain_id": "draft", "kind": "blocking", "polygon_mm": metric.tolist()}],
                })
                triangles(scene["terrain"][0]["polygon_mm"])
                image = transform_points(source, homography["matrix"])
            except ValueError:
                continue
            return tuple(map(tuple, source.tolist())), tuple(map(tuple, image.tolist())), None
    return None, None, "The mask does not form a valid terrain polygon. Adjust the prompts or use Polygon."


class TerrainPrompt:
    def __init__(self, session):
        self.session = session
        self.state = TerrainPromptSnapshot()
        self._pending = False

    @property
    def can_use_sam(self):
        session = self.session
        return (not session.closed and not session.registration_locked and not session.playback_started
                and session.startup_ready and not session.model_failed and session.data.board.homography is not None
                and session.data.board.source_to_plane is not None and not session.registration_finishing)

    def _frame_key(self):
        session = self.session
        return session.generation, session.data.board.calibration_version, session.source.frame_index

    def _validate_reference(self, reference):
        self.session.require_registration_idle()
        if not self.can_use_sam:
            raise ValueError("SAM3 terrain prompts require an unlocked registration with a confirmed table and ready model.")
        if (reference.generation, reference.calibration_version, reference.frame_index) != self._frame_key():
            raise ValueError("The terrain prompt belongs to an expired registration frame.")
        if self.state.reference is not None and self.state.reference != reference:
            self.clear()

    def point(self, source_point, positive, reference):
        self._validate_reference(reference)
        if not positive and not self.state.points:
            raise ValueError("Start a terrain draft with a positive click.")
        data = self.session.data
        x, y = transform_points(source_point, data.board.homography["matrix"])
        height, width = data.current.frame.shape[:2]
        if not (0 <= x < width and 0 <= y < height):
            raise ValueError("Click inside the focused table image.")
        return self._set_points((*self.state.points, (float(x), float(y), bool(positive))), reference)

    def undo(self, reference):
        self._validate_reference(reference)
        points = self.state.points[:-1]
        if not points:
            self.clear()
            return CommandReceipt("accepted")
        return self._set_points(points, reference)

    def _set_points(self, points, reference):
        self.state = TerrainPromptSnapshot(draft_id=self.state.draft_id,
            prompt_revision=self.state.prompt_revision + 1, reference=reference, points=points, busy=True)
        self._pending = True
        return CommandReceipt("pending", request_id=self.state.prompt_revision)

    def clear(self):
        self._pending = False
        if self.state.reference is not None:
            self.state = TerrainPromptSnapshot(draft_id=self.state.draft_id + 1,
                prompt_revision=self.state.prompt_revision + 1)
            self.session.worker.clear_terrain_session()

    def take_request(self):
        if not self._pending:
            return None
        draft = self.state
        ref = draft.reference
        if not self.can_use_sam or (ref.generation, ref.calibration_version, ref.frame_index) != self._frame_key():
            self.clear()
            return None
        self._pending = False
        session = self.session
        points = tuple((x, y) for x, y, _ in draft.points)
        labels = tuple(int(positive) for _, _, positive in draft.points)
        return {"frame": session.data.current.frame, "metadata": session.frame_metadata(),
                "generation": ref.generation, "prompt": (points, labels, draft.draft_id, draft.prompt_revision)}

    def accept(self, request, mask, error):
        draft = self.state
        metadata = request["metadata"]
        _, _, draft_id, revision = request["prompt"]
        if draft_id != draft.draft_id:
            return
        if (request["generation"], metadata["calibration_version"], metadata["frame_index"]) != self._frame_key() or not self.can_use_sam:
            self.clear()
            return
        if revision != draft.prompt_revision:
            return
        source = image = None
        if error is not None:
            reason = f"Terrain segmentation failed: {error or type(error).__name__}."
        else:
            board = self.session.data.board
            source, image, reason = mask_to_terrain_polygon(mask, board.homography, board.source_to_plane, board.board_size_mm)
        self.state = replace(draft, busy=False, result_revision=revision, source_vertices=source,
                             polygon_image=image, mask=freeze(mask), error=reason or "")
