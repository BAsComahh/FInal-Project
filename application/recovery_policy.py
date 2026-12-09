"""Opt-in recovery experiment on the owner thread's accepted source clock."""
from collections import Counter, deque
from dataclasses import dataclass
from itertools import accumulate
from math import isfinite
from weakref import WeakSet

from .automatic_recovery import AutomaticRecovery, _search_diagnostics


def _positive(value):
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError("Recovery delays and TTL must be finite positive seconds")
    try:
        seconds = float(value)
    except (OverflowError, ValueError) as error:
        raise ValueError("Recovery delays and TTL must be finite positive seconds") from error
    if not isfinite(seconds) or seconds <= 0:
        raise ValueError("Recovery delays and TTL must be finite positive seconds")
    return seconds


def validate_policy(auto_recovery_retry_delays=(), review_candidate_ttl=None, *, dormant_stop_propagation=False, tracker="edgetam"):
    delays = auto_recovery_retry_delays
    if isinstance(delays, str):
        delays = delays.split(",")
    if not isinstance(delays, (tuple, list)) or len(delays) > 3 or delays == []:
        raise ValueError("Supply up to three incremental recovery delays")
    delays = tuple(map(_positive, delays))
    if dormant_stop_propagation and tracker != "edgetam":
        raise ValueError("--dormant-stop-propagation requires --tracker edgetam")
    if dormant_stop_propagation and not delays:
        raise ValueError("--dormant-stop-propagation requires --auto-recovery-retry-delays")
    if not all(map(isfinite, accumulate(delays))):
        raise ValueError("Cumulative recovery delays must be finite")
    return delays, None if review_candidate_ttl is None else _positive(review_candidate_ttl)


@dataclass(frozen=True)
class Attempt:
    episode_id: tuple
    kind: str
    index: int | None
    scheduled: float | None


@dataclass
class Episode:
    identity: tuple
    t0: float | None
    deadlines: tuple
    next_index: int = 0
    token: Attempt | None = None
    retired: bool = False
    dormant: bool = False


class ExperimentalRecovery(AutomaticRecovery):
    def __init__(self, session, auto_recovery_retry_delays=(), review_candidate_ttl=None, *, dormant_stop_propagation=False):
        super().__init__(session)
        delays, self.ttl = validate_policy(auto_recovery_retry_delays, review_candidate_ttl)
        self.offsets = tuple(accumulate(delays))
        self.policy = dict(retry_delays_seconds=list(delays), retry_offsets_seconds=list(self.offsets),
                           review_candidate_ttl_seconds=self.ttl, dormant_blocks_d05=bool(delays),
                           clock="accepted_main_source_time")
        self.policy["dormant_stop_propagation"] = dormant_stop_propagation
        self.events = []
        self.checkpoint = None
        self.manifests_pending = False
        self._pending_journal = deque()
        self._journal_offset = None
        self.episodes = {}
        self._b08_failure_times = {}
        self.sequences = Counter()
        self.last_main = None
        self.main_ready = False
        self.released = WeakSet()
        self._seq = 0

    def dormant_object_ids(self):
        """Owner-thread snapshot. Operator No may change the phase of a latched episode."""
        return tuple(obj for obj, uid in self._session.data.units.bindings.items()
                     if (episode := self.episodes.get(uid)) is not None and episode.dormant)

    def _event(self, uid, event, reason, *, token=None, seed=None, metadata=None, outcome=None):
        session = self._session
        metadata = metadata or session.data.current.prediction_metadata or {}
        identity = self.episodes[uid].identity
        self._seq += 1
        entry = dict(seq=self._seq, event=event, reason=reason, episode_id=list(identity), episode_sequence=identity[2],
                     unit_id=uid, generation=identity[0], calibration_version=metadata.get("calibration_version"),
                     source_frame_index=metadata.get("frame_index"), observation_time_seconds=metadata.get("timestamp_seconds"),
                     attempt_kind=token.kind if token else None, attempt_index=token.index if token else None,
                     scheduled_time_seconds=token.scheduled if token else None, candidate_seed_time_seconds=seed)
        if outcome is not None:
            entry["outcome"] = outcome
        if event == "candidate_expired":
            entry["scheduled_time_seconds"] = seed + self.ttl
        state = session.data.tracking.get(uid)
        self._log(uid, state.recovery_phase if state else None, reason, self.records[uid].get("diagnostics"),
                  **{k: v for k, v in entry.items() if k != "unit_id"})
        self.events.append(entry)
        self.manifests_pending = True
        if self._pending_journal:
            return
        try:
            self.sync_manifests()
        except OSError as error:
            print(f"Recovery telemetry sync pending: {error}", flush=True)

    def _append_log(self, path, line):
        self._pending_journal.append((path, line))
        self._flush_journal()

    def _flush_journal(self):
        while self._pending_journal:
            path, line = self._pending_journal[0]
            with path.open("a", encoding="utf-8") as stream:
                if self._journal_offset is None:
                    self._journal_offset = stream.tell()
                else:
                    # Only the owner thread writes this journal. Replace any partial append on retry.
                    stream.truncate(self._journal_offset)
                stream.write(line)
            self._pending_journal.popleft()
            self._journal_offset = None

    def sync_manifests(self):
        """Flush the journal before publishing either manifest."""
        self._flush_journal()
        if not self.manifests_pending:
            return
        self._session.worker.publish_policy(self.policy, self.events)
        if self.checkpoint:
            self.checkpoint()
        self.manifests_pending = False

    def release_unowned(self, candidate, *, joined=False):
        if candidate is None or candidate in self.released or self._session.recovery.owns_candidate(candidate):
            return
        if any(row.get("candidate") is candidate for row in self.records.values()):
            return
        self.released.add(candidate)
        candidate.cancel()
        if joined:
            candidate.release()
        else:
            self._session.worker.executor.submit(candidate.release)

    def _detach(self, uid):
        record = self.records[uid]
        candidate = record.pop("candidate", None)
        for key in ("preview", "seed", "offer_token"):
            record.pop(key, None)
        self.release_unowned(candidate)

    def discard_result(self, request, *, joined=False):
        for row in request.get("automatic_rows", ()):
            self.release_unowned(row.get("candidate"), joined=joined)

    def _new(self, uid, stamp):
        gen = self._session.generation
        self.sequences[gen, uid] += 1
        deadlines = tuple(stamp + n for n in self.offsets) if stamp is not None else ()
        episode = Episode((gen, uid, self.sequences[gen, uid]), stamp, deadlines)
        self.episodes[uid] = episode
        self.records[uid] = {}
        return episode

    def _finish(self, uid, reason, metadata=None, *, outcome=None):
        episode = self.episodes[uid]
        token = episode.token
        if token is not None:
            self._event(uid, "attempt_finished", reason, token=token, metadata=metadata, outcome=outcome or reason)
            episode.token = None
        return token

    def _end(self, uid, reason):
        self._finish(uid, reason)
        self._detach(uid)
        if self.episodes[uid].dormant:
            self._event(uid, "dormant_exit", reason)
        self._event(uid, "episode_end", reason)
        del self.records[uid], self.episodes[uid]
        self._phase(uid, None, None)

    def _failed(self):
        return {uid for uid, state in self._session.data.tracking.items()
                if state.active and state.status == "failed" and not state.manual_recovery_required}

    def retire_unit(self, uid):
        if self.batch is not None:
            self.batch["unit_decisions"][uid] = "removed"
        self._b08_failure_times.pop(uid, None)
        if uid in self.episodes:
            self._end(uid, "deactivated")

    def _retire_batch(self, reason):
        batch = self.batch
        if batch is None:
            return
        with batch["decision_lock"]:
            batch["cancelled"].set()
        self.batch = None
        for uid in batch["unit_ids"]:
            if self.current_attempt({"automatic_request": batch}, uid):
                self._finish(uid, reason)
                self._phase(uid, "manual", reason)

    def observe(self, recovered_reason="recovered_same_id"):
        # Administrative reconciliation may run on a redraw. It can never arm a timer.
        failed = self._failed()
        for uid in self._b08_failure_times.keys() - failed:
            del self._b08_failure_times[uid]
        if self.batch:
            batch = self.batch
            targets = {target["unit_id"] for target in batch["targets"]
                       if not target["manual_only"] and batch["unit_decisions"].get(target["unit_id"]) != "removed"}
            if failed != targets:
                self._retire_batch("missing_set_changed")
        for uid in self.episodes.keys() - failed:
            state = self._session.data.tracking.get(uid)
            self._end(uid, recovered_reason if state and state.active else "deactivated")

    def _operator_owns(self, uid):
        session = self._session
        operator = session.recovery
        if operator.active and uid in (operator.review_unit_id, operator.manual_target):
            return True
        binding = operator.pending_binding
        request = session.worker.request
        if request and request["kind"] == "recovery_commit":
            binding = request["recovery_object_id"]
        return binding is not None and session.data.units.bindings.get(binding) == uid

    def _queue(self, uid, kind, index, scheduled):
        self._detach(uid)
        episode = self.episodes[uid]
        episode.token = Attempt(episode.identity, kind, index, scheduled)
        self._phase(uid, "queued", "Waiting for automatic search")
        self._event(uid, "attempt_queued", kind, token=episode.token)

    def accepted_main(self, request):
        self.main_ready = False
        if request["kind"] != "propagate":
            return
        meta = request["metadata"]
        frame, stamp = meta["frame_index"], meta["timestamp_seconds"]
        if self.last_main and (frame <= self.last_main[0] or stamp <= self.last_main[1]):
            return
        self.last_main = frame, stamp
        self.observe("d05_resume")
        session = self._session
        if not self.enabled or not session.registration_locked:
            return
        if session.calibration.active:
            for uid in self._failed() - self.episodes.keys():
                self._b08_failure_times.setdefault(uid, stamp)
            return
        self.main_ready = True
        for uid in sorted(self._failed()):
            episode = self.episodes.get(uid) or self._new(uid, stamp)
            state = session.data.tracking[uid]
            if state.recovery_update_error:
                self.consumed_error(uid)
                continue
            record = self.records[uid]
            token = record.get("offer_token")
            if (self.ttl is not None and token and token.episode_id == episode.identity
                    and record.get("candidate") is not None and stamp >= record["seed"] + self.ttl):
                seed = record["seed"]
                self._detach(uid)
                self._phase(uid, "manual", "Unconfirmed candidate expired")
                self._event(uid, "candidate_expired", "review_candidate_ttl", token=token, seed=seed)

    def _queued_ids(self):
        if self.main_ready:
            self.main_ready = False
            stamp = self.last_main[1]
            for uid, episode in self.episodes.items():
                if (episode.identity[0] != self._session.generation or episode.retired or episode.token
                        or self._operator_owns(uid) or episode.next_index > len(self.offsets)):
                    continue
                index = episode.next_index
                due = episode.deadlines[index - 1] if index else episode.t0
                if stamp >= due:
                    self._queue(uid, "retry" if index else "initial", index, due)
        return [uid for uid in super()._queued_ids()
                if (token := self.episodes[uid].token) and token.episode_id[0] == self._session.generation]

    def take_request(self):
        result = super().take_request()
        if result:
            tokens = self.batch["tokens"] = {}
            for uid in self.batch["unit_ids"]:
                episode = self.episodes[uid]
                tokens[uid] = episode.token
                if episode.token.kind != "operator_no":
                    episode.next_index += 1
                self._event(uid, "attempt_started", episode.token.kind, token=episode.token)
        return result

    def current_attempt(self, request, uid):
        episode = self.episodes.get(uid)
        token = request["automatic_request"]["tokens"].get(uid)
        return (episode is not None and token is not None and token is episode.token
                and token.episode_id[0] == self._session.generation)

    def accept_worker_result(self, request, prediction, error):
        self.observe()
        super().accept_worker_result(request, prediction, error)

    def fail_consumed(self, request, obj, failure):
        uid = self._session.data.units.bindings.get(obj)
        token = request["automatic_request"]["tokens"].get(uid)
        episode = self.episodes.get(uid)
        if (episode and token and episode.identity == token.episode_id
                and token.episode_id[0] == self._session.generation):
            super().fail_consumed(request, obj, failure)
            self.consumed_error(uid)

    def consumed_error(self, uid):
        episode = self.episodes.get(uid)
        if episode is None:
            episode = self._new(uid, None)
        if self.records[uid].get("consumed"):
            return
        self.records[uid]["consumed"] = True
        episode.retired = True
        token = self._finish(uid, "consumed_update_error")
        self._detach(uid)
        self._phase(uid, "dormant" if episode.dormant else "manual", "consumed_update_error")
        if token is None:
            self._event(uid, "consumed_update_error", "consumed_update_error")

    def accept(self, request, error=None):
        if not self.valid(request):
            self.discard_result(request)
            return
        batch, self.batch = self.batch, None
        rows = {row["unit_id"]: row for row in request.get("automatic_rows", ())}
        for uid in batch["unit_ids"]:
            if not self.current_attempt(request, uid):
                continue
            state = self._session.data.tracking[uid]
            if state.recovery_update_error:
                self.consumed_error(uid)
                continue
            if state.status != "failed" or not state.active:
                self._end(uid, "automatic_commit" if state.active else "deactivated")
                continue
            row = rows.get(uid, {})
            candidate = row.get("candidate")
            if batch["unit_decisions"].get(uid) == "manual":
                candidate = None
                reason = outcome = "operator_takeover"
            else:
                reason = str(error or row.get("reason") or "No candidate")
                if error:
                    candidate = None
                    outcome = "search_exception"
                elif candidate is not None:
                    outcome = "review"
                elif row.get("automatic"):
                    outcome = "pre_consumption_failure"
                else:
                    outcome = "manual" if row.get("candidate_id") is not None else "no_match"
            record = self.records[uid]
            record["diagnostics"] = _search_diagnostics(row)
            episode = self.episodes[uid]
            exhausted = (episode.token.kind != "operator_no" and bool(self.offsets)
                         and episode.next_index > len(self.offsets))
            if exhausted and outcome == "review":
                outcome = "exhausted_candidate"
            token = self._finish(uid, reason, request["metadata"], outcome=outcome)
            if exhausted:
                episode.dormant = episode.retired = True
                state.usable_streak = 0
                self._phase(uid, "dormant", "Automatic retry budget exhausted")
                self._event(uid, "dormant_enter", "retry_budget_exhausted", token=token)
            else:
                if candidate is not None:
                    candidate.owner_releases = True
                    record.update(candidate=candidate, preview=dict(prediction=candidate.prediction,
                                  metadata=dict(request["metadata"])), seed=request["metadata"]["timestamp_seconds"],
                                  offer_token=token)
                self._phase(uid, "review" if candidate else "manual", reason)
        # Adopt every shared offer before reclaiming any unused search result.
        self.discard_result(request)

    def take_candidate(self, uid):
        result = super().take_candidate(uid)
        if result:
            for record in self.records.values():
                if record.get("candidate") is None:
                    record.pop("seed", None)
                    record.pop("offer_token", None)
        return result

    def accept_propagation(self, request):
        for candidate, prediction, error in request.get("automatic_updates", ()):
            for uid, record in self.records.items():
                if record.get("candidate") is not candidate:
                    continue
                if error or prediction is None or not prediction["masks"][0].any():
                    self._detach(uid)
                    self._phase(uid, "manual", str(error or "Candidate missing"))
                else:
                    record["preview"] = dict(prediction=prediction, metadata=dict(request["metadata"]))

    def take_over_manually(self, uid):
        if uid not in self.episodes:
            return True
        searching = self.batch and uid in self.batch["unit_ids"]
        if searching:
            with self.batch["decision_lock"]:
                if self.batch["unit_decisions"].get(uid) == "applying":
                    return False
                self.batch["unit_decisions"][uid] = "manual"
        episode = self.episodes[uid]
        if not searching:
            self._finish(uid, "operator_takeover")
        self._detach(uid)
        self._phase(uid, "dormant" if episode.dormant else "manual", "Operator requested manual correction")
        return True

    def retry(self, uid):
        episode = self.episodes.get(uid)
        if (not episode or episode.identity[0] != self._session.generation or episode.token
                or uid not in self._failed() or self.records[uid].get("consumed")
                or self._session.data.tracking[uid].recovery_update_error):
            return False
        episode.retired = True
        self._queue(uid, "operator_no", None, None)
        return True

    def recalibrated(self, metadata):
        # B08 retires the old schedule. Keep the D05 latch on the same physical unit.
        self._b08_failure_times.clear()
        failed = self._failed()
        for uid, previous in list(self.episodes.items()):
            self._end(uid, "recalibration")
            if uid in failed:
                episode = self._new(uid, None)
                episode.retired, episode.dormant = True, previous.dormant
                self._phase(uid, "dormant" if episode.dormant else "manual",
                            "Recalibration retired the automatic schedule")
                if episode.dormant:
                    self._event(uid, "dormant_enter", "recalibration_carryover", metadata=metadata)

    def recalibration_cancelled(self):
        for uid in sorted((self._failed() - self.episodes.keys()) & self._b08_failure_times.keys()):
            self._new(uid, self._b08_failure_times[uid])
        self._b08_failure_times.clear()

    def invalidate(self, reason, *, reset=False):
        self.main_ready = False
        self._retire_batch(reason)
        for uid, episode in list(self.episodes.items()):
            if reset:
                self._end(uid, "administrative_" + reason.lower().replace(" ", "_"))
            else:
                self._finish(uid, reason)
                episode.retired = True
                self._detach(uid)
                self._phase(uid, "dormant" if episode.dormant else "manual", reason)
        if reset:
            self._b08_failure_times.clear()
            self.last_main = None
            self.sequences.clear()
