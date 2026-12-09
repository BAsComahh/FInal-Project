"""Internal missing episodes and post-search human requests, independent of the visible tool."""
from copy import deepcopy
import json
from pathlib import Path
from threading import Event
from time import perf_counter

from . import config


AREA_DIAGNOSTICS = ("reference_seed_area_px", "reference_seed_area_provenance", "candidate_area_ratio",
                    "area_scale_min", "area_scale_max", "area_scale_rejected", "aligned_scores",
                    "aligned_candidate_ids", "aligned_top_two_margin", "aligned_candidate_id",
                    "aligned_candidate_area_ratio", "aligned_area_scale_rejected", "aligned_reason")


def _search_diagnostics(row):
    diagnostics = {key: row.get(key) for key in ("scores", "top_two_margin", "reason", "candidate_id", "candidate_ids")}
    diagnostics.update({key: row[key] for key in (
        "raw_candidate_count", "eligible_count", "occupied_filtered_count", *AREA_DIAGNOSTICS,
        "overlap_limit", "candidate_original_area", "candidate_union_overlap_pixels",
        "candidate_union_overlap_ratio", "candidate_max_neighbor_ratio", "candidate_max_neighbor_id",
        "candidate_prompt_area", "published_mask_area",
    ) if key in row})
    return diagnostics


def create_automatic_recovery(session, auto_recovery_retry_delays=(), review_candidate_ttl=None, *,
                              dormant_stop_propagation=False, tracker="edgetam"):
    from .recovery_policy import ExperimentalRecovery, validate_policy
    delays, ttl = validate_policy(auto_recovery_retry_delays, review_candidate_ttl,
                                  dormant_stop_propagation=dormant_stop_propagation, tracker=tracker)
    if delays or ttl is not None:
        return ExperimentalRecovery(session, delays, ttl, dormant_stop_propagation=dormant_stop_propagation)
    return AutomaticRecovery(session)


class AutomaticRecovery:
    policy = None

    def __init__(self, session):
        self._session = session
        self.records = {}
        self.batch = None

    @property
    def enabled(self):
        return config.AUTO_RECOVERY_ENABLED and self._session.worker.tracker_name == "edgetam"

    def _phase(self, uid, phase, note):
        state = self._session.data.tracking.get(uid)
        if state is not None:
            changed = (state.recovery_phase, state.recovery_note) != (phase, note)
            state.recovery_phase, state.recovery_note = phase, note
            if changed:
                self._log(uid, phase, note, self.records.get(uid, {}).get("diagnostics"))
        self._session.mark_changed()

    def _log(self, uid, phase, note, diagnostics, **fields):
        session = self._session
        if session.data.reference_folder is None:
            return
        entry = {"unit_id": uid, "phase": phase, "reason": note,
                 "source": session.source.metadata(), "generation": session.generation,
                 "observation": session.data.current.prediction_metadata, "diagnostics": diagnostics, **fields}
        try:
            path = Path(session.data.reference_folder) / "automatic_recovery.jsonl"
            self._append_log(path, json.dumps(entry, ensure_ascii=False) + "\n")
        except OSError as error:
            print(f"Automatic recovery log could not be written: {error}", flush=True)

    def _append_log(self, path, line):
        with path.open("a", encoding="utf-8") as stream:
            stream.write(line)

    def observe(self):
        data = self._session.data
        failed = {uid for uid, state in data.tracking.items() if state.active and state.status == "failed"}
        for uid in list(self.records):
            if uid not in failed:
                if self.batch is not None and uid in {target["unit_id"] for target in self.batch["targets"]}:
                    self.invalidate("Missing set changed during search")
                record = self.records.pop(uid)
                candidate = record.get("candidate")
                if candidate is not None and not any(
                        other in failed and row.get("candidate") is candidate for other, row in self.records.items()):
                    candidate.cancel()
                self._phase(uid, None, None)
        for uid, record in self.records.items():
            if record.get("candidate") is not None and record["candidate"].cancelled.is_set():
                record["candidate"] = record["preview"] = None
                self._phase(uid, "manual", "Candidate was invalidated; manual input required")
        if not self.enabled or not self._session.registration_locked:
            return
        recovery = self._session.recovery
        manual_target = recovery.manual_target if recovery is not None and recovery.active else None
        for uid in failed - self.records.keys() - {manual_target}:
            if data.tracking[uid].manual_recovery_required:
                continue
            self.records[uid] = {}
            self._phase(uid, "queued", "Waiting for one automatic search")

    def _queued_ids(self):
        return [uid for uid in self.records if self._session.data.tracking[uid].recovery_phase == "queued"]

    def take_request(self):
        session, data = self._session, self._session.data
        if not self.enabled or self.batch is not None or not session.worker.tracker_initialized or session.model_failed:
            return None
        if data.current.prediction is None or data.current.prediction_metadata is None:
            return None
        ids = self._queued_ids()
        if not ids:
            return None
        # All currently missing references guard identity conflicts; only queued IDs get a new attempt.
        targets = [{"unit_id": uid, "object_id": obj, "manual_only": state.manual_recovery_required}
                   for obj, uid in data.units.bindings.items()
                   if (state := data.tracking.get(uid)) is not None and state.active and state.status == "failed"]
        normal = sorted(session._visible_geometry_ids() & data.units.bindings.keys())
        worker = session.worker
        self.batch = {"cancelled": Event(), "unit_ids": ids, "targets": targets,
                      "unit_decisions": {}, "decision_lock": worker.decision_lock,
                      "target_revisions": {uid: worker.target_revisions.get(uid, 0) for uid in ids},
                      "missing_competitor_version": worker.missing_competitor_version,
                      "reference_folder": str(data.reference_folder), "normal_ids": normal,
                      "similarity": config.AUTO_RECOVERY_SIMILARITY, "margin": config.AUTO_RECOVERY_MARGIN,
                      "overlap_limit": session.auto_recovery_overlap,
                      "prompt": config.AUTO_RECOVERY_PROMPT, "detection_threshold": config.AUTO_RECOVERY_DETECTION_THRESHOLD}
        for uid in ids:
            self._phase(uid, "searching", "Automatic search in progress")
        return "automatic_recovery", {"frame": data.current.prediction_frame,
                                     "metadata": deepcopy(data.current.prediction_metadata),
                                     "raw_frame": session.prediction_raw_frame, "generation": session.generation,
                                     "prediction": data.current.prediction, "automatic_request": self.batch}

    def valid(self, request):
        return (request.get("automatic_request") is self.batch and self.batch is not None
                and not self.batch["cancelled"].is_set()
                and request["metadata"].get("calibration_version") == self._session.data.board.calibration_version)

    def accept(self, request, error=None):
        if not self.valid(request):
            for row in request.get("automatic_rows", []):
                if row.get("candidate") is not None:
                    row["candidate"].cancel()
            return
        batch, self.batch = self.batch, None
        rows = {row["unit_id"]: row for row in request.get("automatic_rows", [])}
        decisions = batch["unit_decisions"]
        for uid in batch["unit_ids"]:
            if decisions.get(uid) in ("manual", "removed"):
                continue
            state = self._session.data.tracking.get(uid)
            if uid not in self.records or state is None or not state.active or state.status != "failed":
                continue
            row = rows.get(uid, {})
            candidate = row.get("candidate")
            self.records[uid] = {"candidate": candidate,
                                 "preview": {"prediction": candidate.prediction, "metadata": deepcopy(request["metadata"])}
                                 if candidate is not None else None,
                                 "diagnostics": _search_diagnostics(row)}
            self._phase(uid, "review" if candidate is not None else "manual",
                        str(error) if error is not None else row.get("reason", "Automatic search could not recover this unit"))
        for row in rows.values():
            self._cancel_unowned_candidate(row.get("candidate"))

    def _cancel_unowned_candidate(self, candidate):
        if (candidate is not None and not self._session.recovery.owns_candidate(candidate)
                and not any(row.get("candidate") is candidate for row in self.records.values())):
            candidate.cancel()

    def retire_unit(self, uid):
        """Called under the worker decision lock when an operator removes a target."""
        if self.batch is not None:
            self.batch["unit_decisions"][uid] = "removed"
        record = self.records.pop(uid, None)
        if record is not None:
            self._cancel_unowned_candidate(record.get("candidate"))

    def take_over_manually(self, uid):
        batch = self.batch
        if batch is not None and uid in batch["unit_ids"]:
            with batch["decision_lock"]:
                decisions = batch["unit_decisions"]
                if decisions.get(uid) == "applying":
                    return False
                decisions[uid] = "manual"
        record = self.records.get(uid)
        if record is not None:
            if (self._session.data.tracking[uid].recovery_phase == "queued"
                    and not record.get("explicit_retry")):
                # A queued first search remains eligible after manual correction ends.
                del self.records[uid]
            else:
                candidate = record.get("candidate")
                record["candidate"] = record["preview"] = None
                self._cancel_unowned_candidate(candidate)
            self._phase(uid, "manual", "Operator requested manual correction")
        return True

    def candidates(self):
        return list({id(record["candidate"]): record["candidate"] for record in self.records.values()
                     if record.get("candidate") is not None and not record["candidate"].cancelled.is_set()}.values())

    def accept_propagation(self, request):
        for candidate, prediction, error in request.get("automatic_updates", []):
            for uid, record in self.records.items():
                if record.get("candidate") is not candidate:
                    continue
                if error is not None or prediction is None or not prediction["masks"][0].any():
                    candidate.cancel()
                    record["candidate"] = record["preview"] = None
                    self._phase(uid, "manual", f"Candidate unavailable: {error or 'No mask'}")
                else:
                    record["preview"] = {"prediction": prediction, "metadata": deepcopy(request["metadata"])}

    def take_candidate(self, uid):
        record = self.records.get(uid, {})
        candidate, preview = record.get("candidate"), record.get("preview")
        if candidate is None or candidate.cancelled.is_set() or preview is None:
            return None
        # A competing candidate can be reviewed for one ID at a time, never cloned into two identities.
        for other, row in self.records.items():
            if row.get("candidate") is candidate:
                row["candidate"] = row["preview"] = None
                self._phase(other, "manual", "Candidate transferred to manual review")
        return candidate, preview, record.get("diagnostics", {})

    def retry(self, uid):
        state = self._session.data.tracking.get(uid)
        if (uid not in self.records or state is None or not state.active
                or state.status != "failed" or state.manual_recovery_required):
            return False
        record = self.records[uid]
        if record.get("candidate") is not None:
            record["candidate"].cancel()
        self.records[uid] = {"explicit_retry": True}
        self._phase(uid, "queued", "User requested one new automatic search")
        return True

    def invalidate(self, reason, *, reset=False):
        if self.batch is not None:
            with self.batch["decision_lock"]:
                self.batch["cancelled"].set()
            self.batch = None
        for uid, record in self.records.items():
            if record.get("candidate") is not None:
                record["candidate"].cancel()
            record["candidate"] = record["preview"] = None
            self._phase(uid, None if reset else "manual", reason)
        if reset:
            self.records.clear()

    def accept_worker_result(self, request, prediction, error):
        session = self._session
        valid = self.valid(request)
        revisions = request["automatic_request"]["target_revisions"]
        consumed_ids = [obj for obj in request.get("automatic_consumed", ())
                        if (uid := session.data.units.bindings.get(obj)) in revisions
                        and session.worker.target_current(uid, revisions[uid])]
        if consumed_ids:
            session.invalidate_recovery_trays(consumed_ids)
        rows = {row["object_id"]: row for row in request.get("automatic_rows", ())}
        for obj in consumed_ids:
            row = rows.get(obj, {})
            failure = error or row.get("update_error") or request.get("automatic_error")
            if (valid and self.current_attempt(request, row["unit_id"]) and error is None
                    and prediction is not None and obj in request.get("automatic_applied", [])):
                try:
                    session.data.accept_recovery(prediction, request["frame"], request["metadata"], obj,
                                              source=session.source.metadata(), disappearance_seconds=session.disappearance_seconds,
                                              method="automatic")
                    session.worker.commit_facing(request, (obj,))
                    session.merge_tray_attempts(request)
                    session.prediction_raw_frame = request.get("raw_frame")
                    session._geometry_visible.update(session._visible_geometry_ids() & {obj})
                    self._log(row["unit_id"], None, row["reason"], _search_diagnostics(row))
                    continue
                except Exception as accept_error:
                    failure = accept_error
                    row["reason"] = str(accept_error) or type(accept_error).__name__
            if request["metadata"].get("calibration_version") == session.data.board.calibration_version:
                self.fail_consumed(request, obj, failure)
        self.accept(request, error or request.get("automatic_error"))
        consumed = session.worker.tracker.source_frame
        if consumed is not None:
            session.last_submitted_frame = max(session.last_submitted_frame, consumed)
        session.next_inference_time = perf_counter()
        if valid:
            unresolved = sum(session.data.tracking.get(uid) is not None and session.data.tracking[uid].status == "failed"
                             for uid in request["automatic_request"]["unit_ids"])
            session.note = (f"Recovery: {unresolved} unit(s) need human input." if unresolved else
                         f"Recovery: {len(request.get('automatic_applied', []))} unit(s) recovered automatically.")
        session.mark_changed()

    def current_attempt(self, request, uid):
        return True

    def fail_consumed(self, request, obj, failure):
        session = self._session
        session.data.fail_recovery(obj, session.source.metadata(), method="automatic", error=failure)
