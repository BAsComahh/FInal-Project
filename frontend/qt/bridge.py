"""Qt registration and Live inputs; business facts stay in application."""
from pathlib import Path

import cv2
import numpy as np
from PySide6.QtCore import QObject, Property, QTimer, QUrl, Signal, Slot

from application.contracts import CommandReceipt
from components.homography import transform_points
from components.homography.geometry import order_corners
from frontend.presentation import live_units
from .board import BoardImages, BoardRenderer
from .live import LiveSelection, MOVE_ORDERS
from .workflows import Workflows


class MatchBridge(QObject):
    changed = Signal()
    uncertaintyChanged = Signal()
    catalogChanged = Signal()
    catalogProgressChanged = Signal()
    badgesChanged = Signal()
    consoleChanged = Signal()

    def __init__(self, match, parent=None):
        super().__init__(parent)
        self.match = match
        self.images = BoardImages()
        self.renderer = BoardRenderer()
        self.live = LiveSelection(match)
        self.selected = 1
        self._last_bound = None
        self._edit_existing = False
        self._hover_object_id = None
        self.mode = "Points"
        self._manual_vertices = []
        self.show_masks = True
        self.show_trays = True
        self.show_labels = True
        self.show_terrain = True
        self._saved_overlays = None
        self._saved_replay_overlays = None
        self.table_mode = "detecting"
        self.corners, self.corner_points = None, []
        self.corner_method = "lsd"
        self.notice = ""
        self._feedback = None
        self._view = {}
        self._console = {}
        root = Path(__file__).resolve().parents[2]
        self._inputs_folder = QUrl.fromLocalFile(str(root / "inputs")).toString()
        self._archives_folder = QUrl.fromLocalFile(str(root / "outputs/sam3_registration")).toString()
        self._catalog_types = None
        self._catalog = []
        self._catalog_a = []
        self._catalog_b = []
        self._catalog_key = None
        self._catalog_progress = {}
        self._badges = []
        self._uncertainty = dict(rowsA=[], rowsB=[], removedRows=[], removedCount=0, totalCount=0, generation=-1)
        self._shown = self._video_key = self._published_key = None
        self._image_revision = 0
        self._overlay_revision = 0
        self._interactive_revision = 0
        self._has_overlay = False
        self._has_interactive = False
        self._local_revision = 0
        self._closed = False
        self.offline = getattr(match, "offline", False)
        self._snapshot = match.snapshot()
        self.flow = Workflows(self)
        self.timer = QTimer(self)
        self.timer.setInterval(15)
        self.timer.timeout.connect(self.advance)
        self.detectCorners()
        self._publish()
        self.timer.start()

    @Property("QVariantMap", notify=changed)
    def state(self):
        return self._view

    @Property("QVariantMap", notify=consoleChanged)
    def console(self):
        return self._console

    @Property("QVariantList", notify=catalogChanged)
    def catalogA(self):
        return self._catalog_a

    @Property("QVariantList", notify=catalogChanged)
    def catalogB(self):
        return self._catalog_b

    @Property("QVariantMap", notify=catalogProgressChanged)
    def catalogProgress(self):
        return self._catalog_progress

    @Property("QVariantList", constant=True)
    def moveOrders(self):
        return [dict(id=key, label=label) for key, label in MOVE_ORDERS]

    @Property("QVariantMap", notify=uncertaintyChanged)
    def uncertainty(self):
        return self._uncertainty

    @Property("QVariantList", notify=badgesChanged)
    def badges(self):
        return self._badges

    @Slot()
    def advance(self):
        if self._closed:
            return
        self.match.tick()
        result = None if self.offline else self.match.calibration.take_detected_corners()
        if result is not None and self.table_mode == "detecting" and self.match.snapshot().stage == "table":
            found = result.value if result.status == "accepted" else {"success": False}
            self.corners = found["corners"] if found["success"] else None
            self.table_mode = "review" if self.corners else "manual"
            self.notice = ("Check TL / TR / BR / BL before continuing." if self.corners else
                           "Automatic table boundary detection failed. Click four table corners manually.")
            self._local_revision += 1
        state = self.match.snapshot()
        if not self.offline and self.flow.kind(state) != "replay":
            overlay_done, overlay_rgba = self.renderer.poll_overlay(state.source_ref.generation, state.current.overlay_epoch)
            if overlay_done:
                self.images.publish(overlay_rgba, kind="overlay")
                self._has_overlay = overlay_rgba is not None
                self._overlay_revision += 1
                self._local_revision += 1
        self._publish()

    def _publish(self):
        state = self.match.snapshot()
        self.live.sync(state)
        calibration = self.match.calibration.status if state.stage == "recalibrate" else None
        key = (state.revision, self._local_revision, calibration)
        if key == self._published_key:
            return
        self._snapshot = state
        self._published_key = key
        self.flow.publish(state, calibration)
        if not self.offline and (uncertainty := live_units(state)) != self._uncertainty:
            self._uncertainty = uncertainty
            self.uncertaintyChanged.emit()
        live = state.stage in ("playback", "recalibrate")
        selected = self.live.object_id(state, self.live.unit_id) if live else self.selected
        target = self.live.object_id(state, self.live.target_id) if live else None
        queries = self.match.geometry if live and self.flow.kind(state) == "live" and self.live.tool != "select" else None
        flow_kind = self.flow.kind(state)
        if self.offline and queries is not None:
            # Seeks also publish directly, without an intervening match tick.
            queries.tick()

        in_replay = flow_kind == "replay"
        if in_replay:
            video_frame = self.flow.render_video(state, state.current.frame)
            video_key = (flow_kind, self.flow.replay_view.image_key)
        else:
            video_key = (flow_kind, state.source_ref)
        if video_key != self._video_key:
            if not in_replay:
                video_frame = self.flow.render_video(state, state.current.frame)
            self.images.publish(video_frame, kind="video")
            self._display_size = video_frame.shape[1::-1]
            if not (in_replay or self.offline):
                self.match.present(state.source_ref)
            self._video_key = video_key
            self._image_revision += 1
        # Hit tests use the shown observation, which can update independently of the video image.
        self._shown = state

        if in_replay:
            self.renderer.suspend_overlay()
        else:
            self._publish_live_overlays(state, selected=selected, target=target, queries=queries)

        active_badges = (
            [] if not self.show_labels
            else self.flow.replay_view.badges if flow_kind == "replay"
            else self.renderer.badges if (self._has_overlay and (not live or flow_kind in ("live", "recovery", "debug")))
            else []
        )
        badges_changed = active_badges != self._badges
        if badges_changed:
            self._badges = active_badges
            self.live.set_badges(active_badges)

        if state.units.types is not self._catalog_types:
            self._catalog_types = state.units.types
            rows = []
            for type_id, entry_id in state.units.registration_entries:
                row = self._catalog_types[type_id]
                title = row.get("unit_name") or row.get("name") or row.get("classification") or type_id
                subtitle = row.get("classification") or row.get("formation") or ""
                points = row.get("attributes", {}).get("points") if entry_id else None
                rows.append(dict(id=type_id, entryId=entry_id, side=row.get("list_id", "A"),
                                 title=title, subtitle=subtitle if subtitle != title else "",
                                 pointsLabel=f"{points} pts" if type(points) is int else ""))
            if rows != self._catalog_key:
                self._catalog_a = [row for row in rows if row["side"] == "A"]
                self._catalog_b = [row for row in rows if row["side"] == "B"]
                self._catalog = self._catalog_a + self._catalog_b
                self._catalog_key = rows
                self.catalogChanged.emit()

        console = self.live.data(state)
        console_changed = console != self._console
        if console_changed:
            self._console = console

        prediction = state.current.prediction
        object_ids = set(prediction["object_ids"]) if prediction is not None else set()
        masks_list = list(zip(prediction["object_ids"], prediction["masks"])) if prediction is not None else []
        unconfirmed_ids = set(getattr(state, "registration_unconfirmed", ()))
        if state.stage == "register":
            progress = {}
            for object_id, unit_id in state.units.bindings.items():
                entry_id = state.units.units[unit_id].get("source_entry_id")
                if entry_id:
                    row = progress.setdefault(entry_id, {"ids": [], "unconfirmed": False})
                    row["ids"].append(unit_id)
                    row["unconfirmed"] |= object_id in unconfirmed_ids
            if progress != self._catalog_progress:
                self._catalog_progress = progress
                self.catalogProgressChanged.emit()
        selected_unit = state.units.bindings.get(self.selected)
        progress = state.load_progress
        model_label = (progress[0] if progress else "Model ready" if state.startup_ready else "Preparing model")
        if self.offline:
            model_label = "Offline · read-only"
        elif state.model_failed:
            model_label = "Model error · reset to retry"
        observation = state.observation_ref
        age = (max(0, state.source_ref.timestamp_seconds - observation.timestamp_seconds)
               if observation is not None else None)
        geometry = (prediction or {}).get("geometry_metadata")
        editable = state.registration_editable
        terrain_active = editable and flow_kind == "terrain"
        calibration_error = calibration["error"] if calibration else None
        self._view = dict(
            stage=state.stage,
            offline=self.offline,
            offlinePlaying=self.offline and state.playing,
            offlineSpeed=self.match.speed if self.offline else 1.0,
            offlineSpeeds=list(self.match.speeds) if self.offline else [],
            offlineDuration=self.match.duration if self.offline else 0,
            offlinePosition=self.match.offline_position if self.offline else 0,
            offlineObservation=state.note if self.offline else "",
            locked=state.registration_locked,
            registrationFinishing=state.registration_finishing,
            editable=editable,
            ready=state.startup_ready and not state.model_failed,
            mode=self.mode,
            manualVertices=self._manual_vertices.copy(),
            selected=self.selected,
            hoverObjectId=self._hover_object_id if (editable and not terrain_active and self._hover_object_id in object_ids) else -1,
            selectedLabel=selected_unit or f"Mask {self.selected}",
            hasSelection=self.selected in object_ids,
            replacingBound=bool(editable and selected_unit is not None and self.selected in object_ids),
            canFront=bool(editable and not terrain_active and selected_unit and prediction is not None and
                          self.selected in prediction.get("trays", {})),
            assigned=len(state.units.bindings),
            total=len(object_ids),
            unassigned=[
                dict(id=int(obj), label=f"Mask {obj}" if mask.any() else f"Mask {obj} (empty)")
                for obj, mask in masks_list if obj not in state.units.bindings
            ],
            unconfirmed=[
                dict(id=int(obj), label=f"{state.units.bindings[obj]} · Mask {obj}")
                for obj in sorted(unconfirmed_ids & state.units.bindings.keys()) if obj in object_ids
            ],
            undo=(self.flow.terrain_point_count(state) > 0 if terrain_active else
                  not self.offline and (bool(self._manual_vertices) or self.match.registration.can_undo)),
            typesA=self._catalog_a,
            typesB=self._catalog_b,
            types=self._catalog,
            imageRevision=self._image_revision,
            overlayRevision=self._overlay_revision,
            hasOverlay=self._has_overlay,
            interactiveRevision=self._interactive_revision,
            hasInteractive=self._has_interactive,
            imageWidth=self._display_size[0],
            imageHeight=self._display_size[1],
            tableMode=self.table_mode,
            cornerCount=len(self.corner_points),
            canConfirmCorners=self.corners is not None,
            boardWidth=f"{state.board.board_size_mm[0] / 25.4:g}",
            boardDepth=f"{state.board.board_size_mm[1] / 25.4:g}",
            modelLabel=model_label,
            loading=not state.startup_ready and not state.model_failed,
            progress=(progress[1] / progress[2] if progress and progress[1] is not None and progress[2] else -1),
            note=self.notice or calibration_error or self.display_note(state),
            noticeError=bool(self.notice or calibration_error),
            historyWarning=state.history_warning or "",
            sourceTime=f"{state.source_ref.timestamp_seconds:.2f}",
            observationTime=f"{observation.timestamp_seconds:.2f}" if observation else "—",
            observationAge=f"{age:.2f}" if age is not None else "—",
            geometryTime=f"{geometry['timestamp_seconds']:.2f}" if geometry else "—",
            playing=state.playing,
            pendingPlay=state.pending_play,
            canRecover=(not self.offline and state.tracker_name == "edgetam" and state.tracker_initialized
                        and state.registration_locked and not state.model_failed),
            console=self._console,
            reference=str(state.reference_folder or ""),
            masks=self.show_masks,
            trays=self.show_trays,
            labels=self.show_labels,
            terrain=self.show_terrain,
            anyOverlay=bool(
                (self.show_trays or self.show_labels) if flow_kind == "replay"
                else (self.show_masks or self.show_trays or self.show_labels or self.show_terrain)
            ),
            allOverlays=bool(
                (self.show_trays and self.show_labels) if flow_kind == "replay"
                else (self.show_masks and self.show_trays and self.show_labels and self.show_terrain)
            ),
            trayStatus=state.tray_status,
            terrainCount=len(state.rules.terrain),
            inputsFolder=self._inputs_folder,
            archivesFolder=self._archives_folder,
        )
        if badges_changed:
            self.badgesChanged.emit()
        if console_changed:
            self.consoleChanged.emit()
        self.changed.emit()

    def _publish_live_overlays(self, state, *, selected, target, queries):
        overlay_updated, overlay_rgba = self.renderer.sync_overlay(
            state,
            selected=selected,
            masks=self.show_masks,
            trays=self.show_trays,
            labels=self.show_labels,
            terrain=self.show_terrain,
            selected_terrain=self.flow.selected_terrain_id,
            synchronous=self.offline,
        )
        if overlay_updated:
            self.images.publish(overlay_rgba, kind="overlay")
            self._has_overlay = overlay_rgba is not None
            self._overlay_revision += 1

        int_updated, int_rgba = self.renderer.render_interactive(
            state,
            selected=selected,
            target=target,
            queries=queries,
            trays=self.show_trays,
            corners=self.corners if state.stage == "table" else None,
            points=self.corner_points if state.stage == "table" else (),
            flow=self.flow,
        )
        if int_updated:
            self.images.publish(int_rgba, kind="interactive")
            self._has_interactive = int_rgba is not None
            self._interactive_revision += 1

    @property
    def closed(self):
        return self._closed

    @property
    def displayed_state(self):
        return self._shown

    @property
    def display_size(self):
        return self._display_size

    def clear_registration_vertices(self):
        self._manual_vertices.clear()

    def display_note(self, snapshot):
        if self._feedback is not None:
            initial_note, message = self._feedback
            if snapshot.note == initial_note:
                return message
            self._feedback = None
        return snapshot.note

    def publish_local_change(self, *, notice=None):
        if notice is not None:
            self.notice = notice
        self._local_revision += 1
        self._publish()

    def refresh_view(self, receipt=None, *, feedback=None):
        self.notice = receipt.reason if receipt is not None and receipt.status == "rejected" else ""
        if feedback is not None:
            self._feedback = (self.match.snapshot().note, feedback)
        self.publish_local_change()
        return receipt is None or receipt.status != "rejected"

    @Slot(float, float, bool, int)
    def click(self, x, y, positive, image_revision):
        if self._closed or self.match.snapshot().registration_finishing:
            return
        if image_revision != self._image_revision or self._shown is None:
            self.notice = "The displayed frame changed. Please click again."
            self._local_revision += 1
            self._publish()
            return
        shown = self._shown
        width, height = self._display_size
        if not (0 <= x < width and 0 <= y < height):
            return
        if self.flow.click(x, y, positive, shown):
            return
        if shown.stage == "table":
            if self.table_mode == "manual":
                if not positive:
                    self.undo()
                    return
                if len(self.corner_points) < 4:
                    self.corner_points.append([x, y])
                self.corners = None
                if len(self.corner_points) == 4:
                    try:
                        self.corners = order_corners(self.corner_points)
                    except ValueError as error:
                        self.notice = str(error)
                        self._local_revision += 1
                        self._publish()
                        return
                self.refresh_view()
            return
        if shown.stage == "playback":
            self.live.click(shown, x, y, positive)
            self.refresh_view()
            return
        if shown.stage != "register" or shown.registration_locked:
            return
        if self.mode in ("Quad", "Rectangle"):
            if not positive:
                if self._manual_vertices:
                    self._manual_vertices.pop()
                    self.refresh_view()
                else:
                    last_manual = self.match.registration.last_manual_object
                    bindings = shown.units.bindings
                    unconfirmed = set(getattr(shown, "registration_unconfirmed", ()))
                    if last_manual == self.selected and (self.selected not in bindings or self.selected in unconfirmed):
                        self.undo()
                    else:
                        self.notice = "Use Undo (Ctrl+Z) to remove a previous mask."
                        self._local_revision += 1
                        self._publish()
            elif self.mode == "Quad":
                vertices = [*self._manual_vertices, [x, y]]
                if len(vertices) == 4:
                    self._submit_manual_mask(vertices)
                else:
                    self._manual_vertices = vertices
                    self.refresh_view()
            return
        if self.mode == "Assign":
            if not positive:
                if self.flow.selected_terrain_id:
                    self.flow.clearTerrainSelection()
                return
            hit = self._unit_object_at(shown, x, y)
            if hit is not None:
                self._clear_terrain_ui()
                self.selected = hit
                self._edit_existing = True
                self.refresh_view()
                return
            terrain_hit = self._terrain_at(shown, x, y)
            if terrain_hit is not None:
                self.flow.selectTerrain(terrain_hit, False, x / max(1, width), y / max(1, height))
                return
            if self.flow.selected_terrain_id:
                self.flow.clearTerrainSelection()
                return
            self.notice = "No mask or terrain here. Click a mask, label, or terrain to select it."
            self._local_revision += 1
            self._publish()
            return
        source = transform_points([x, y], shown.board.homography["inverse_matrix"])
        if self.mode == "Front":
            unit_id = shown.units.bindings.get(self.selected)
            if unit_id is None or shown.observation_ref is None:
                self.notice = "Bind a type and wait for a tray before marking its front."
                self._local_revision += 1
                self._publish()
                return
            receipt = self.match.scene_editing.set_front(unit_id, source, shown.observation_ref)
            if receipt.status != "rejected":
                self.mode = "Assign"
                self._edit_existing = False
        else:
            receipt = self.match.registration.point(self.selected, source, shown.source_ref, positive=positive)
        self.refresh_view(receipt)

    def _submit_manual_mask(self, vertices):
        shown = self._shown
        source = transform_points(vertices, shown.board.homography["inverse_matrix"])
        receipt = self.match.registration.manual_mask(self.selected, source, shown.source_ref)
        if receipt.status == "accepted":
            self._manual_vertices.clear()
        self.refresh_view(receipt)

    @Slot(float, float, float, float, int)
    def drawMaskRectangle(self, x0, y0, x1, y1, image_revision):
        if (self._closed or self.mode != "Rectangle" or not self._view["editable"]
                or self.flow.mode == "terrain" or image_revision != self._image_revision):
            return
        width, height = self._display_size
        left, right = sorted((min(max(x0, 0), width - 1), min(max(x1, 0), width - 1)))
        top, bottom = sorted((min(max(y0, 0), height - 1), min(max(y1, 0), height - 1)))
        self._submit_manual_mask([[left, top], [right, top], [right, bottom], [left, bottom]])

    def _unit_object_at(self, state, x, y):
        if state is None:
            return None
        prediction = state.current.prediction
        if prediction is None:
            return None
        height, width = state.current.frame.shape[:2]
        if not (0 <= x < width and 0 <= y < height):
            return None
        ix, iy = int(x), int(y)
        for obj, mask in reversed(list(zip(prediction["object_ids"], prediction["masks"]))):
            if iy < mask.shape[0] and ix < mask.shape[1] and mask[iy, ix]:
                return int(obj)
        trays = prediction.get("trays", {})
        for obj in reversed(list(prediction["object_ids"])):
            tray = trays.get(obj)
            if tray is not None and cv2.pointPolygonTest(
                    np.asarray(tray["corners_image"], np.float32), (float(x), float(y)), False) >= 0:
                return int(obj)
        nx, ny = x / max(1, width), y / max(1, height)
        pad_x, pad_y = 4.0 / max(1, width), 4.0 / max(1, height)
        for badge in reversed(self._badges):
            if badge.get("kind") == "unit" and int(badge.get("objectId", -1)) > 0:
                bx, by, bw, bh = badge["x"], badge["y"], badge["w"], badge["h"]
                if bx - pad_x <= nx <= bx + bw + pad_x and by - pad_y <= ny <= by + bh + pad_y:
                    return int(badge["objectId"])
        return None

    def _terrain_at(self, state, x, y):
        if state is None or state.board.homography is None or not state.rules.terrain or not self.show_terrain:
            return None
        height, width = state.current.frame.shape[:2]
        if not (0 <= x < width and 0 <= y < height):
            return None
        if self.show_labels:
            nx, ny = x / max(1, width), y / max(1, height)
            pad_x, pad_y = 4.0 / max(1, width), 4.0 / max(1, height)
            for badge in reversed(self._badges):
                if badge.get("kind") == "terrain" and badge.get("unitId"):
                    bx, by, bw, bh = badge["x"], badge["y"], badge["w"], badge["h"]
                    if bx - pad_x <= nx <= bx + bw + pad_x and by - pad_y <= ny <= by + bh + pad_y:
                        return str(badge["unitId"])
        matrix = state.board.homography["matrix"]
        for item in reversed(state.rules.terrain):
            polygon = (transform_points(item["polygon_source"], matrix)
                       if item.get("polygon_source") is not None else np.asarray(item["polygon_image"], dtype=float))
            if len(polygon) >= 3 and cv2.pointPolygonTest(np.asarray(polygon, np.float32), (float(x), float(y)), False) >= 0:
                return str(item.get("terrain_id") or "")
        return None

    def _clear_terrain_ui(self):
        self.flow.clear_terrain_selection()

    @Slot(str)
    def setMode(self, mode):
        if mode in ("Points", "Assign", "Front", "Quad", "Rectangle") and self._view["editable"] and self.flow.mode != "terrain":
            if mode != self.mode:
                self._manual_vertices.clear()
            if mode != "Assign":
                self._clear_terrain_ui()
            self.mode = mode
            state = self.match.snapshot()
            ids = (state.current.prediction or {}).get("object_ids", ())
            if mode == "Assign" and self.selected not in ids and ids:
                # Drawing/points mode pre-selects a not-yet-created mask; fall back to the last assigned one.
                self.selected = self._last_bound if self._last_bound in ids else ids[-1]
                self._edit_existing = False
            elif mode in ("Points", "Quad", "Rectangle") and self.selected in state.units.bindings and not self._edit_existing:
                # After binding/front/fallback on a unit, returning to a drawing tool starts a new unit instead of overwriting it.
                self.selected = max(self.match.registration.known_ids(), default=0) + 1
            self.refresh_view()

    @Slot(int)
    def selectMask(self, object_id):
        if self._view["editable"] and self.flow.mode != "terrain":
            self._manual_vertices.clear()
            self._clear_terrain_ui()
            self.selected, self.mode = object_id, "Assign"
            self._edit_existing = True
            self.refresh_view()

    @Slot()
    def newObject(self):
        if self._view["editable"] and self.flow.mode != "terrain":
            self._manual_vertices.clear()
            self._clear_terrain_ui()
            self.selected = max(self.match.registration.known_ids(), default=0) + 1
            self._edit_existing = False
            if self.mode not in ("Quad", "Rectangle"):
                self.mode = "Points"
            self.refresh_view()

    @Slot(str)
    @Slot(str, str)
    def assign(self, type_id, source_entry_id="", *, object_id=None):
        if not self._closed and self.flow.mode != "terrain":
            self._clear_terrain_ui()
            object_id = self.selected if object_id is None else object_id
            receipt = self.match.registration.bind(object_id, type_id, source_entry_id=source_entry_id or None)
            self._hover_object_id = None
            if receipt.status != "rejected":
                self._manual_vertices.clear()
                self.selected = self._last_bound = object_id
                self._edit_existing = False
                if self.mode in ("Points", "Quad", "Rectangle"):
                    self.newObject()
                    return
                self.mode = "Assign"
            self.refresh_view(receipt)

    @Slot(float, float, int)
    def hoverType(self, x, y, image_revision):
        if image_revision != self._image_revision or not self._view["editable"] or self.flow.mode == "terrain":
            hit = None
        else:
            hit = self._unit_object_at(self._shown, x, y)
        if hit != self._hover_object_id:
            self._hover_object_id = hit
            self._local_revision += 1
            self._publish()

    @Slot()
    def clearHover(self):
        if self._hover_object_id is not None:
            self._hover_object_id = None
            self._local_revision += 1
            self._publish()

    @Slot(str, float, float, int)
    @Slot(str, float, float, int, str)
    def dropType(self, type_id, x, y, image_revision, source_entry_id=""):
        self._hover_object_id = None
        if image_revision != self._image_revision or not self._view["editable"] or self.flow.mode == "terrain":
            return
        object_id = self._unit_object_at(self._shown, x, y)
        if object_id is None:
            self.notice = "Drop the type onto a mask, tray, or unit label."
            self._local_revision += 1
            self._publish()
            return
        self.assign(type_id, source_entry_id, object_id=object_id)

    @Slot()
    def unbind(self):
        if self.flow.mode == "terrain":
            return
        if self._last_bound == self.selected:
            self._last_bound = None
        self._edit_existing = True
        self._hover_object_id = None
        self.refresh_view(self.match.registration.unbind(self.selected))

    @Slot()
    def undo(self):
        if self.match.snapshot().registration_finishing:
            return
        if self._snapshot.stage == "table":
            if self.table_mode == "manual" and self.corner_points:
                self.corner_points.pop()
                self.corners = None
            self.refresh_view()
        elif self.flow.mode == "terrain":
            self.flow.undo_terrain_point(self.match.snapshot())
        else:
            if self._manual_vertices:
                self._manual_vertices.pop()
                self.refresh_view()
                return
            prompts = self.match.snapshot().registration_prompts
            receipt = self.match.registration.undo_point()
            if receipt.value is not None:
                self.selected = receipt.value
                self._edit_existing = False
            elif prompts and receipt.status != "rejected":
                self.selected = prompts[-1]["object_id"]
                self._edit_existing = False
            self.refresh_view(receipt)

    @Slot()
    def detectCorners(self):
        state = self.match.snapshot()
        if self._closed or state.stage != "table":
            return
        self.table_mode, self.corner_method = "detecting", "lsd"
        self.corners, self.corner_points = None, []
        self.refresh_view(self.match.calibration.detect_corners(state.source_ref))

    @Slot()
    def manualCorners(self):
        if self._snapshot.stage == "table":
            self.table_mode, self.corner_method = "manual", "manual"
            self.corners, self.corner_points = None, []
            self.refresh_view()

    @Slot()
    def reviewDimensions(self):
        if self.corners is not None:
            self.table_mode = "dimensions"
            self.refresh_view()

    @Slot()
    def backToCorners(self):
        self.table_mode = "manual" if self.corner_method == "manual" else "review"
        self.refresh_view()

    @Slot(str, str, result=bool)
    def confirmTable(self, width, depth):
        try:
            size = [float(width), float(depth)]
        except ValueError:
            self.notice = "Enter positive, finite table dimensions in both fields."
            self._local_revision += 1
            self._publish()
            return False
        boundary = {"method": self.corner_method}
        receipt = self.match.calibration.confirm_table(self.corners, boundary, board_size_in=size)
        return self.refresh_view(receipt)

    @Slot(QUrl, str)
    def importList(self, url, side):
        if self.offline:
            return
        if url.isLocalFile():
            self.refresh_view(self.match.registration.import_unit_list(url.toLocalFile(), side))

    @Slot()
    def finish(self):
        if self.offline:
            return
        if self._manual_vertices:
            self.refresh_view(CommandReceipt("rejected", "Finish the four corners or undo the draft before saving."))
            return
        if self.flow.mode == "terrain":
            if self.flow.points:
                self.refresh_view(CommandReceipt("rejected", "Finish or cancel the terrain polygon before saving."))
                return
            self.flow.leave_terrain()
        self._clear_terrain_ui()
        self.refresh_view(self.match.registration.finish_registration())

    @Slot()
    def start(self):
        if self.offline:
            return
        if self._manual_vertices:
            self.refresh_view(CommandReceipt("rejected", "Finish the four corners or undo the draft before starting."))
            return
        if self.flow.mode == "terrain":
            if self.flow.points:
                self.refresh_view(CommandReceipt("rejected", "Finish or cancel the terrain polygon before starting."))
                return
            self.flow.leave_terrain()
        self._clear_terrain_ui()
        self.refresh_view(self.match.start())

    @Slot()
    def reset(self):
        if self.offline:
            return
        self.flow.action("cancel")
        receipt = self.match.reset()
        if receipt.status != "rejected":
            self.selected, self.mode = 1, "Points"
            self._manual_vertices.clear()
            self._last_bound = None
            self._edit_existing = False
            self._hover_object_id = None
            self.live.clear()
        self.refresh_view(receipt)

    @Slot(QUrl)
    def loadArchive(self, path):
        if self.offline:
            return
        if not path.isLocalFile():
            self.refresh_view(CommandReceipt("rejected", "Choose a local registration file or folder."))
            return
        receipt = self.match.registration.load_archive(path.toLocalFile())
        if receipt.status != "rejected":
            self.flow.action("cancel")
            self.live.clear()
            state = self.match.snapshot()
            self.selected = next(iter(state.current.prediction["object_ids"]), 1)
            self._last_bound = None
            self._edit_existing = False
            self._hover_object_id = None
            self.mode = "Assign"
            self._manual_vertices.clear()
            self.corners, self.corner_points = None, []
        self.refresh_view(receipt)

    @Slot(str)
    def liveTool(self, tool):
        if not self._closed and (not self.offline or tool in ("select", "distance")):
            self.live.set_tool(tool, self.match.snapshot())
            self.refresh_view()

    @Slot(str)
    def inspectUnit(self, unit_id):
        if not self._closed:
            self.live.inspect(unit_id, self.match.snapshot())
            self.refresh_view()

    @Slot(str, int)
    def removeUnit(self, unit_id, generation):
        self._set_unit_removed(unit_id, generation, removed=True)

    @Slot(str, int)
    def restoreUnit(self, unit_id, generation):
        self._set_unit_removed(unit_id, generation, removed=False)

    def _set_unit_removed(self, unit_id, generation, *, removed):
        if self._closed or self.offline:
            return
        state = self.match.snapshot()
        if (state.stage != "playback" or self.flow.kind(state) != "live"
                or state.source_ref.generation != generation or self.flow.state["profileOpen"]):
            return
        command = self.match.scene.remove_unit if removed else self.match.scene.restore_unit
        self.refresh_view(command(unit_id, state.source_ref))

    @Slot(float, float)
    def moveUnitCard(self, x, y):
        if not self._closed:
            self.live.set_card_anchor(x, y)
            self.refresh_view()

    @Slot(float, float)
    def setViewportSize(self, width, height):
        if not self._closed:
            self.live.set_viewport_size(width, height)

    @Slot(str)
    def moveOrder(self, order):
        if not self._closed:
            self.live.set_order(order, self.match.snapshot())
            self.refresh_view()

    @Slot()
    def clearSelection(self):
        if not self._closed:
            self.live.clear()
            self.refresh_view()

    @Slot()
    def doneTool(self):
        if not self._closed:
            self.live.done()
            self.refresh_view()

    @Slot()
    def escapeLive(self):
        if not self._closed:
            if self.flow.kind(self.match.snapshot()) != "live":
                self.flow.action("cancel")
                return
            self.live.escape()
            self.refresh_view()

    @Slot(float)
    def seekOffline(self, seconds):
        if self.offline and not self._closed:
            self.refresh_view(self.match.seek(seconds))

    @Slot()
    def toggleOfflinePlayback(self):
        if self.offline and not self._closed:
            self.refresh_view(self.match.toggle_playback())

    @Slot()
    def pauseOfflinePlayback(self):
        if self.offline and not self._closed:
            self.refresh_view(self.match.pause())

    @Slot(float, bool)
    def finishOfflineScrub(self, seconds, resume):
        if self.offline and not self._closed:
            receipt = self.match.seek(seconds)
            if resume and receipt.status == "accepted":
                receipt = self.match.play(restart_at_end=False)
            self.refresh_view(receipt)

    @Slot(float)
    def setOfflineSpeed(self, speed):
        if self.offline and not self._closed:
            self.refresh_view(self.match.set_speed(speed))

    @Slot(float)
    def stepOffline(self, seconds):
        if self.offline and not self._closed:
            self.refresh_view(self.match.step(seconds))

    @Slot(str, bool)
    def setOverlay(self, overlay, enabled):
        flag = bool(enabled)
        if overlay == "masks":
            self.show_masks = flag
        elif overlay == "trays":
            self.show_trays = flag
        elif overlay == "labels":
            self.show_labels = flag
        elif overlay == "terrain":
            self.show_terrain = flag
        else:
            return
        self._saved_overlays = None
        self._saved_replay_overlays = None
        self.refresh_view()

    @Slot()
    def toggleAllOverlays(self):
        if self._closed:
            return
        if self.flow.kind(self._snapshot) == "replay":
            if self.show_trays or self.show_labels:
                self._saved_replay_overlays = (self.show_trays, self.show_labels)
                self.show_trays = self.show_labels = False
            else:
                saved = self._saved_replay_overlays
                if saved is not None and any(saved):
                    self.show_trays, self.show_labels = saved
                else:
                    self.show_trays = self.show_labels = True
                self._saved_replay_overlays = None
            self.refresh_view()
            return
        any_on = self.show_masks or self.show_trays or self.show_labels or self.show_terrain
        if any_on:
            self._saved_overlays = (self.show_masks, self.show_trays, self.show_labels, self.show_terrain)
            self.show_masks = self.show_trays = self.show_labels = self.show_terrain = False
        else:
            saved = self._saved_overlays
            if saved is not None and any(saved):
                self.show_masks, self.show_trays, self.show_labels, self.show_terrain = saved
            else:
                self.show_masks = self.show_trays = self.show_labels = self.show_terrain = True
            self._saved_overlays = None
        self.refresh_view()

    @Slot()
    def close(self):
        if self._closed:
            return
        self._closed = True
        self.timer.stop()
        self.renderer.close()
        self.match.close()
