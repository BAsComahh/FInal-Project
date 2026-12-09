"""Owner-thread recovery drafts; inference stays on the shared serial worker."""
from copy import deepcopy
from time import perf_counter

from components.tracking.recovery import RecoveryCandidate
from components.homography import transform_points
from components.homography.geometry import rasterize_manual_quad
from .contracts import command, CommandReceipt, freeze


class Recovery:
    def __init__(self, session, sample):
        self._session = session
        self._sample = sample
        self.candidate_generation = 0
        self.preview_revision = 0
        self.active = self.committing = False
        self._candidate = self._preview = self.pending_prompt = self.pending_binding = None
        self._candidate_target_revisions = self._binding_target_revision = None
        self.manual_target = None
        self.review_unit_id = None
        self.note = "Use Points, Rectangle, or Four corners to mark the unit, then click or drag its ID to confirm."

    def snapshot(self):
        return freeze({
            "active": self.active, "busy": self.busy, "committing": self.committing,
            "candidate_generation": self.candidate_generation, "preview_revision": self.preview_revision,
            "preview": self._preview, "review_unit_id": self.review_unit_id, "labels": self.labels(), "note": self.note,
        })

    def owns_candidate(self, candidate):
        return candidate is self._candidate

    def _discard_candidate(self):
        candidate, self._candidate = self._candidate, None
        self._candidate_target_revisions = self._binding_target_revision = None
        if candidate is not None:
            if getattr(candidate, "owner_releases", False):
                self._session.automatic_recovery.release_unowned(candidate)
            else:
                candidate.cancel()

    def _set_preview(self, preview):
        if preview is not self._preview:
            self._preview = preview
            self.preview_revision += 1

    @property
    def busy(self):
        request = self._session.worker.request
        return (self.pending_prompt is not None or self.committing
                or (request is not None and request.get("recovery_candidate") is self._candidate
                    and request["kind"] in ("recovery_seed", "recovery_seed_mask", "recovery_point")))

    @command
    def open(self, unit_id=None, *, manual=False):
        if (self._session.closed or not self._session.registration_locked or not self._session.worker.tracker_initialized
                or self._session.worker.tracker_name != "edgetam" or self._session.model_failed):
            raise ValueError("Manual recovery requires a registered, running EdgeTAM session.")
        if self.committing:
            raise ValueError("Wait for the confirmed recovery to finish.")
        automatic = self._session.automatic_recovery
        if manual:
            self._take_over_manually(unit_id)
        self.cancel()
        self._session.presented_frame = None
        self.active = True
        if manual:
            return self._report_manual_target(unit_id)
        self.note = "Use Points, Rectangle, or Four corners, then click or drag an existing ID to confirm."
        offers = automatic.records
        selected = unit_id or next((uid for uid in offers if offers[uid].get("candidate") is not None), None)
        if selected is not None:
            if self.select_unit(selected).status != "accepted":
                state = self._session.data.tracking.get(selected)
                if state is not None and (reason := state.recovery_update_error or state.recovery_note):
                    self.note = f"{selected}: {reason}. Use Points, Rectangle, or Four corners to draw a candidate."
        self._session.mark_changed()
        return CommandReceipt("accepted")

    @command
    def clear_candidate(self):
        if self.committing:
            return CommandReceipt("rejected", self.note)
        self._discard_candidate()
        self.pending_prompt = None
        self._set_preview(None)
        self.candidate_generation += 1
        self.review_unit_id = None
        self.note = "Candidate cleared. Add a positive point to retry."
        self._session.mark_changed()
        return CommandReceipt("accepted")

    @command
    def cancel(self, *, force=False):
        self.candidate_generation += 1
        self.active = False
        self.review_unit_id = None
        self.manual_target = None
        if self.pending_binding is not None:
            self.pending_binding = None
            self.committing = False
        if force:
            self.committing = False
        if not self.committing:
            self._discard_candidate()
            self.pending_prompt = None
            self._set_preview(None)
        elif self._candidate is not None:
            self._candidate.cancel()
        return CommandReceipt("accepted")

    def labels(self):
        data = self._session.data
        return [unit_id for unit_id, state in data.tracking.items()
                if state.active and ((state.status == "failed" and state.recovery_phase not in ("queued", "searching"))
                                     or unit_id == self.manual_target)]

    @command
    def select_unit(self, unit_id):
        if self.busy or unit_id not in self.labels():
            return CommandReceipt("rejected", self.note)
        switched_manual = self.manual_target not in (None, unit_id)
        if switched_manual:
            self.manual_target = None
        offered = self._session.automatic_recovery.take_candidate(unit_id)
        if offered is None:
            if switched_manual or self.review_unit_id not in (None, unit_id):
                return self.clear_candidate()
            return CommandReceipt("rejected", self.note)
        self.clear_candidate()
        self._candidate, preview, diagnostics = offered
        self._set_preview(preview)
        self.review_unit_id = unit_id
        scores = diagnostics.get("scores") or []
        score = f"{scores[0]:.3f}" if scores else "unknown"
        self.note = f"Proposed {unit_id} | seed cosine {score}. Correct confirms; No starts one new search."
        return CommandReceipt("accepted", value=True)

    @command
    def reject(self):
        if (not self.active or self.busy or self.review_unit_id is None or self._preview is None
                or self._candidate is None or self._candidate.cancelled.is_set()
                or not self._preview["prediction"]["masks"][0].any()):
            return CommandReceipt("rejected", self.note)
        if not self._session.automatic_recovery.retry(self.review_unit_id):
            return CommandReceipt("rejected", self.note)
        self.cancel()
        self._session.mark_changed()
        return CommandReceipt("accepted")

    def _take_over_manually(self, unit_id):
        state = self._session.data.tracking.get(unit_id)
        if self._session.closed or state is None or not state.active:
            raise ValueError("Pick a currently registered, active unit mask.")
        if not self._session.automatic_recovery.take_over_manually(unit_id):
            raise ValueError("Wait for automatic recovery to finish applying this unit's mask.")

    def _report_manual_target(self, unit_id):
        if self._session.static_units is not None:
            object_id = self._session.data.units.object_for(unit_id)
            if object_id is not None:
                self._session.invalidate_static_units((object_id,))
        self.manual_target = unit_id
        self.note = f"Draft correction for {unit_id}. Original tracking continues until confirmation."
        self._session.mark_changed()
        return CommandReceipt("accepted")

    @command
    def report_error(self, unit_id):
        if self.committing:
            return CommandReceipt("rejected", self.note)
        self._take_over_manually(unit_id)
        if self.review_unit_id is not None or self.manual_target not in (None, unit_id):
            self.clear_candidate()
        return self._report_manual_target(unit_id)

    @command
    def point(self, source_point, positive, reference):
        snapshot = self._sample(reference)
        point = transform_points(source_point, self._session.data.board.homography["matrix"])
        if self.busy:
            self.note = "Wait for the candidate update; playback continues."
            return CommandReceipt("rejected", self.note)
        if not self.active or snapshot is None:
            return CommandReceipt("rejected", self.note)
        if self._candidate is None:
            if not positive:
                self.note = "Start a candidate with a positive point."
                return CommandReceipt("rejected", self.note)
            self._candidate = RecoveryCandidate()
            self._candidate_target_revisions = dict(self._session.worker.target_revisions)
            kind = "recovery_seed"
        else:
            if self._preview is None:
                self.note = "Clear / Retry to create a new candidate."
                return CommandReceipt("rejected", self.note)
            kind = "recovery_point"
        self.pending_prompt = {"kind": kind, "snapshot": snapshot,
                               "point": list(map(float, point)), "positive": bool(positive),
                               "point_source": transform_points(point, self._session.data.board.homography["inverse_matrix"]).tolist()}
        self.note = "Updating candidate; source playback continues."
        self._session.mark_changed()
        return CommandReceipt("pending", request_id=self.candidate_generation)

    @command
    def manual_mask(self, source_corners, reference):
        if not self.active:
            return CommandReceipt("rejected", self.note)
        if self.busy:
            self.note = "Wait for the candidate update; playback continues."
            return CommandReceipt("rejected", self.note)
        snapshot = self._sample(reference)
        if snapshot is None:
            return CommandReceipt("rejected", self.note)
        _, mask = rasterize_manual_quad(
            source_corners, self._session.data.board.homography["matrix"], snapshot["frame"].shape,
            bounds_error="Draw the mask inside the video frame.",
        )
        self._discard_candidate()
        self.candidate_generation += 1
        self.review_unit_id = None
        self._set_preview(None)
        self._candidate = RecoveryCandidate()
        self._candidate_target_revisions = dict(self._session.worker.target_revisions)
        self.pending_prompt = {"kind": "recovery_seed_mask", "snapshot": snapshot, "mask": mask}
        self.note = "Building candidate from manual shape; playback continues."
        self._session.mark_changed()
        return CommandReceipt("pending", request_id=self.candidate_generation)

    @command
    def bind(self, unit_id, candidate_generation):
        if candidate_generation != self.candidate_generation or not self.active:
            raise ValueError("Recovery candidate changed; review the current candidate before confirming.")
        if self.busy or unit_id not in self.labels() or self._preview is None:
            raise ValueError("Wait for a current candidate and choose an available existing ID.")
        revision = self._session.worker.target_revisions.get(unit_id, 0)
        revisions = self._candidate_target_revisions
        if (self._session.data.tracking[unit_id].manual_recovery_required
                and (revisions is None or revisions.get(unit_id) != revision)):
            raise ValueError("Mark the restored unit with a fresh manual candidate before confirming.")
        if not self._preview["prediction"]["masks"][0].any():
            raise ValueError("Candidate is missing. Redraw, add points, or Clear / Retry.")
        object_id = next(obj for obj, unit in self._session.data.units.bindings.items() if unit == unit_id)
        self.pending_binding = object_id
        self._binding_target_revision = revision
        self.committing = True
        self.note = f"Applying recovery for {unit_id}; playback continues."
        self._session.mark_changed()
        return CommandReceipt("pending", request_id=self.candidate_generation)

    def _reject_pending_binding(self, reason):
        self.pending_binding, self.committing = None, False
        self.clear_candidate()
        self.note = f"Recovery failed because {reason}. Draw a new candidate or cancel."

    def take_request(self):
        if self.pending_prompt is not None:
            pending, self.pending_prompt = self.pending_prompt, None
            snapshot = pending["snapshot"]
            prompt = ({"mask": pending["mask"]} if pending["kind"] == "recovery_seed_mask"
                      else {"point": pending["point"], "positive": pending["positive"],
                            "point_source": pending["point_source"]})
            return pending["kind"], {**snapshot, "recovery_candidate": self._candidate, "prompt": prompt}
        if self.pending_binding is not None:
            session = self._session
            data = session.data
            unit_id = data.units.bindings[self.pending_binding]
            target_revision = self._binding_target_revision
            if not session.worker.target_current(unit_id, target_revision):
                self._reject_pending_binding("the target changed before confirmation")
                return None
            observed = data.current.prediction_metadata
            tracked_frame = session.worker.tracker.source_frame
            candidate_frame = self._candidate.backend.source_frame
            if observed is None or observed["frame_index"] != tracked_frame or tracked_frame < candidate_frame:
                source_frame = session.source.frame_index
                if source_frame > tracked_frame:
                    # A decoded frame can still be tracked after playback reaches the end.
                    return "propagate", {**session.source_sample(), "recovery_candidate": self._candidate,
                                         "automatic_candidates": session.automatic_recovery.candidates()}
                if not session.playing or source_frame >= session.end_index:
                    self._reject_pending_binding("playback cannot supply a matching tracking frame")
                return None
            snapshot = {"frame": data.current.prediction_frame, "metadata": deepcopy(observed),
                        "raw_frame": session.prediction_raw_frame, "generation": session.generation}
            object_id, self.pending_binding = self.pending_binding, None
            normal = sorted((session._visible_geometry_ids() & data.units.bindings.keys()) - {object_id})
            normal_labels = {obj: self._session.data.units.bindings[obj] for obj in normal}
            return "recovery_commit", {**snapshot, "recovery_candidate": self._candidate, "recovery_object_id": object_id,
                                       "recovery_unit_id": unit_id, "target_revision": target_revision,
                                       "prediction": self._session.data.current.prediction,
                                       "prompt": {"method": "reviewed" if self.review_unit_id is not None else "manual",
                                                  "normal_ids": normal, "normal_labels": normal_labels}}
        return None

    def for_propagation(self):
        return self._candidate if self.active and self._preview is not None and not self.busy else None

    def accept(self, request, prediction, error=None):
        candidate = request.get("recovery_candidate")
        if candidate is not self._candidate:
            return
        if request["kind"] == "recovery_commit":
            self.committing = False
            if error is None and request.get("recovery_applied"):
                self.cancel()
                self._session.note = "Unit recovered with its original ID. Facing is unknown."
            elif not candidate.cancelled.is_set():
                if request.get("recovery_consumed"):
                    if self.review_unit_id is None:
                        self._set_preview(None)
                    else:
                        self.clear_candidate()
                    self.note = f"Recovery not applied: {error}. Clear / Retry."
                elif (candidate.backend is not None and candidate.backend.session is not None
                      and candidate.backend.source_frame == request["metadata"]["frame_index"]
                      and candidate.prediction is not None and candidate.prediction["masks"][0].any()):
                    self._set_preview({"prediction": candidate.prediction, "metadata": deepcopy(request["metadata"])})
                    self.note = f"Recovery not applied: {error}"
                else:
                    self._reject_pending_binding(f"the candidate is no longer usable ({error})")
                    return
            else:
                self.cancel()
        elif self.pending_binding is not None and error is not None:
            self._reject_pending_binding(f"candidate could not reach the matching frame ({error})")
            return
        elif self.active and not candidate.cancelled.is_set():
            if error is not None:
                self._set_preview(None)
                self.note = f"Candidate error: {error}. Clear / Retry."
            elif prediction is not None:
                self._set_preview({"prediction": prediction, "metadata": deepcopy(request["metadata"])})
                self.note = ((f"Review {self.review_unit_id}: Correct confirms; No starts one new search."
                              if self.review_unit_id is not None else "Click or drag an existing ID from the right panel to confirm.")
                             if prediction["masks"][0].any() else "Candidate missing. Redraw, add points, or Clear / Retry.")
        self._session.mark_changed()

    def accept_worker_result(self, request, prediction, error):
        session = self._session
        if request["metadata"].get("calibration_version") != session.data.board.calibration_version:
            self.accept(request, None, ValueError("Calibration changed. Start a new recovery."))
            return
        if request["kind"] == "recovery_commit" and not session.worker.target_current(
                request["recovery_unit_id"], request["target_revision"]):
            if self.committing and self.owns_candidate(request["recovery_candidate"]):
                self._reject_pending_binding("the target changed before confirmation")
            return
        candidate = request["recovery_candidate"]
        cancelled = candidate is not self._candidate or candidate.cancelled.is_set()
        consumed = request.get("recovery_consumed")
        if cancelled:
            if request["kind"] != "recovery_commit" or not consumed:
                return
            error = ValueError("Confirmed update was invalidated after the backend consumed it.")
        if request["kind"] == "recovery_commit" and consumed:
            object_id = request["recovery_object_id"]
            session.invalidate_recovery_trays((object_id,))
            method = (request.get("prompt") or {}).get("method", "manual")
            if error is None:
                try:
                    session.data.accept_recovery(prediction, request["frame"], request["metadata"], object_id,
                                              source=session.source.metadata(), disappearance_seconds=session.disappearance_seconds, method=method)
                    session.worker.commit_facing(request, (object_id,))
                    session.merge_tray_attempts(request)
                    session.prediction_raw_frame = request.get("raw_frame")
                    session._geometry_visible.update(session._visible_geometry_ids() & {object_id})
                except Exception as failure:
                    error = failure
            if error is not None:
                session.data.fail_recovery(object_id, session.source.metadata(), method=method, error=error)
                if (session.experimental_recovery and
                        not session.data.tracking[session.data.units.bindings[object_id]].manual_recovery_required):
                    session.automatic_recovery.consumed_error(session.data.units.bindings[object_id])
            elif session.experimental_recovery:
                session.automatic_recovery.observe(f"{method}_commit")
            consumed_frame = session.worker.tracker.source_frame
            if consumed_frame is None:
                consumed_frame = request["metadata"]["frame_index"]
            session.last_submitted_frame = max(session.last_submitted_frame, consumed_frame)
            session.next_inference_time = perf_counter() + session.inference_interval
        self.accept(request, prediction, error)
        session.mark_changed()
