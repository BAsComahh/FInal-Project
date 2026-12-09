"""Bounded CPU tray fitting; model work remains on TaskWorker's serial queue."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from time import perf_counter

from components.boundary_detection.tray.batch import fit_registered_trays


def _genuine_baselines(trays):
    if not trays or not any(row.get("observation_kind") == "static_reuse" for row in trays.values()):
        return trays
    result = dict(trays)
    for obj, row in trays.items():
        if row.get("observation_kind") == "static_reuse":
            result[obj] = {
                **{k: v for k, v in row.items() if k not in ("static_reuse", "observation_kind",
                      "source_observation_frame_index", "source_observation_timestamp_seconds")},
                "method": row["fit_method"], "observation_frame_index": row["source_observation_frame_index"],
                "timestamp_seconds": row["source_observation_timestamp_seconds"],
            }
    return result


def update_trays(request, prediction, *, search, stability, previous=None):
    """Fit requested IDs and merge their results, shared by registration and Live."""
    prediction = {**prediction, "geometry_pending": False}
    context, kind = request["tray_context"], request["kind"]
    metadata = request["metadata"]
    if kind == "facing":
        prediction.pop("facing_results", None)
    if context is None:
        prediction.update(trays={}, tray_errors={}, tray_fit_stats={})
        return prediction
    corrected = (request.get("automatic_applied", []) if kind == "automatic_recovery" else
                 [request["recovery_object_id"]] if kind == "recovery_commit" else [])
    targets = corrected if corrected else request.get("tray_ids")
    target = prediction
    reused = {} if kind == "trays" else (request.get("reused_trays") or prediction.get("static_reuse_trays") or {})
    reused = {obj: tray for obj, tray in reused.items() if obj not in corrected}
    # Invalidation can remove a reuse tray while keeping the frozen mask visible.
    undecoded = (set(prediction["object_ids"]) - set(prediction["decoded_object_ids"])
                 if "decoded_object_ids" in prediction else set())
    normal_trays, normal_errors, attempts = {}, {}, {}
    if corrected:
        old = request.get("prediction") or {}
        if old.get("geometry_metadata", {}).get("frame_index") != request["metadata"]["frame_index"]:
            # A scoped mask commit still needs a common geometry frame for the other units.
            normal = [i for i, obj in enumerate(prediction["object_ids"]) if obj not in corrected and obj not in reused
                      and obj not in undecoded
                      and obj not in old.get("unavailable_ids", ()) and obj not in old.get("inactive_ids", ())]
            batch = {"object_ids": [prediction["object_ids"][i] for i in normal], "masks": prediction["masks"][normal]}
            baselines = {**old.get("trays", {}), **request.get("previous_trays", {})}
            normal_trays, normal_errors = fit_registered_trays(request["frame"], batch, context,
                previous=_genuine_baselines(baselines) if search != "full" else None, reuse_stable=search == "adaptive",
                stability=stability, source_frame=metadata["frame_index"], source_time=metadata.get("timestamp_seconds"),
                attempts=attempts)
            old = {**old, "trays": normal_trays, "tray_errors": normal_errors}
            request["prediction"] = old
    excluded = (set(prediction.get("unavailable_ids", ())) | set(prediction.get("inactive_ids", ()))) - set(corrected)
    excluded.update(undecoded - reused.keys())
    if targets is not None or excluded or reused:
        selected = [i for i, obj in enumerate(prediction["object_ids"])
                    if obj not in excluded and obj not in reused and (targets is None or obj in targets)]
        target = {"object_ids": [prediction["object_ids"][i] for i in selected], "masks": prediction["masks"][selected]}
    trays, errors = {}, {}
    if not reused or target["object_ids"]:
        trays, errors = fit_registered_trays(request["frame"], target, context,
            previous=_genuine_baselines(previous) if search != "full" else None, reuse_stable=search == "adaptive",
            stability=stability, source_frame=metadata["frame_index"], source_time=metadata.get("timestamp_seconds"),
            attempts=attempts)
    if targets is not None:
        old = request.get("prediction") or {}
        prediction["trays"] = {**{obj: tray for obj, tray in old.get("trays", {}).items() if obj not in targets}, **trays}
        prediction["tray_errors"] = {**{obj: error for obj, error in old.get("tray_errors", {}).items() if obj not in targets}, **errors}
    else:
        prediction.update(trays=trays, tray_errors=errors)
    if reused:
        for obj, tray in reused.items():
            if obj in excluded:
                continue
            prediction["trays"][obj] = {
                **deepcopy(tray), "fit_method": tray.get("fit_method", tray["method"]),
                "source_observation_frame_index": tray.get("source_observation_frame_index", tray["observation_frame_index"]),
                "source_observation_timestamp_seconds": tray.get("source_observation_timestamp_seconds", tray.get("timestamp_seconds")),
                "observation_frame_index": metadata["frame_index"], "timestamp_seconds": metadata["timestamp_seconds"],
                "method": "static_reuse", "static_reuse": True, "observation_kind": "static_reuse",
            }
            prediction["tray_errors"].pop(obj, None)
    request["tray_attempts"] = attempts
    prediction["tray_fit_stats"] = dict(
        reused=sum(tray["method"] == "stable_reuse" for tray in (*normal_trays.values(), *trays.values())),
        refitted=sum(row["attempted"] for row in attempts.values()), unavailable=len(normal_errors) + len(errors),
        retry_wait=sum(not row["attempted"] and "corners_image" not in row for row in attempts.values()))
    if reused:
        prediction["tray_fit_stats"]["static_reused"] = sum(
            tray.get("observation_kind") == "static_reuse" for tray in prediction["trays"].values())
    return prediction


class TrayWorker:
    """One running batch and one replaceable latest batch, committed by the owner."""
    def __init__(self, search, stability, *, on_drop=None):
        self.search, self.stability = search, stability
        self.on_drop = on_drop
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="tray-fit")
        self.future = self.request = self.pending = self.awaiting = None
        self.epoch = 0
        self.attempts = {}

    @property
    def busy(self):
        return self.future is not None or self.pending is not None or self.awaiting is not None

    def invalidate(self, object_ids=None):
        if self.on_drop is not None:
            for request in (self.request, self.pending, self.awaiting):
                if request is not None and request["tray_epoch"] == self.epoch:
                    self.on_drop(request)
        self.epoch += 1
        self.pending = self.awaiting = None
        if object_ids is None:
            self.attempts.clear()
        else:
            for obj in object_ids:
                self.attempts.pop(obj, None)

    def offer(self, request, prediction, tracking, *, static_reuse_epochs=None, static_wake_reasons=None,
              static_clipped_ids=(), reused_trays=None):
        if self.pending is not None and self.on_drop is not None:
            self.on_drop(self.pending)
        self.pending = {**{key: request[key] for key in ("frame", "metadata", "raw_frame", "generation")},
                        "kind": "facing", "prediction": dict(prediction),
                        "tray_context": deepcopy(request["tray_context"]), "tray_epoch": self.epoch,
                        "tracking": deepcopy(tracking), "static_reuse_epochs": dict(static_reuse_epochs or {}),
                        "static_wake_reasons": dict(static_wake_reasons or {}),
                        "static_clipped_ids": tuple(static_clipped_ids), "reused_trays": deepcopy(reused_trays)}

    def start(self, previous):
        if self.future is not None or self.awaiting is not None or self.pending is None:
            return
        request, self.pending = self.pending, None
        excluded = set(request["prediction"].get("unavailable_ids", ())) | set(request["prediction"].get("inactive_ids", ()))
        prior = {obj: row for obj, row in {**previous, **self.attempts}.items() if obj not in excluded}
        self.request = request
        self.future = self.executor.submit(self._fit, request, prior)

    def _fit(self, request, previous):
        started = perf_counter()
        prediction = update_trays(request, request["prediction"], search=self.search, stability=self.stability, previous=previous)
        prediction["timings_seconds"] = {**prediction.get("timings_seconds", {}), "tray_fit": perf_counter() - started}
        return prediction

    def take_ready(self):
        """Return a completed request with its prediction or batch exception."""
        if self.future is None or not self.future.done():
            return None
        future, request = self.future, self.request
        self.future = self.request = None
        if request["tray_epoch"] != self.epoch:
            if self.on_drop is not None:
                self.on_drop(request)
            return None
        self.awaiting = request
        try:
            prediction = future.result()
        except Exception as error:
            return request, None, error
        return request, prediction, None

    def accept(self, request, *, valid=True, excluded=()):
        if self.awaiting is None or request.get("tray_epoch") != self.epoch:
            return False
        if valid:
            self.attempts = {obj: row for obj, row in (request.get("tray_attempts") or {}).items() if obj not in excluded}
        self.awaiting = None
        return valid

    def close(self):
        self.invalidate()
        self.executor.shutdown(wait=False, cancel_futures=True)
