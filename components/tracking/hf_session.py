"""Session storage used by the installed Transformers 5.18.0 video backends."""

from contextlib import contextmanager
from functools import partial
from weakref import proxy

from components.torch_runtime import resolve_device


def _store_output_pageable(
    self,
    obj_idx,
    frame_idx,
    output_key=None,
    output_value=None,
    is_conditioning_frame=True,
):
    import torch

    storage_key = "cond_frame_outputs" if is_conditioning_frame else "non_cond_frame_outputs"
    if output_key is None and isinstance(output_value, dict):
        self.output_dict_per_obj[obj_idx][storage_key][frame_idx] = {}
        for key, value in output_value.items():
            self.store_output(obj_idx, frame_idx, key, value, is_conditioning_frame)
        return
    if output_key in ("object_pointer", "object_score_logits"):
        self.output_dict_per_obj[obj_idx][storage_key][frame_idx][output_key] = output_value
    elif isinstance(output_value, torch.Tensor):
        self.output_dict_per_obj[obj_idx][storage_key][frame_idx][output_key] = output_value.detach().to(
            self.inference_state_device, non_blocking=False
        )
    else:
        self.output_dict_per_obj[obj_idx][storage_key][frame_idx][output_key] = output_value


def _cache_vision_features_pageable(self, frame_idx, features):
    import torch

    if len(self._vision_features) >= self.max_vision_features_cache_size:
        self._vision_features.pop(min(self._vision_features.keys()))
    cached = {}
    for key, value in features.items():
        if isinstance(value, torch.Tensor):
            cached[key] = value.detach().to(self.inference_state_device, non_blocking=False)
        elif isinstance(value, (list, tuple)) and value and isinstance(value[0], torch.Tensor):
            cached[key] = [v.detach().to(self.inference_state_device, non_blocking=False) for v in value]
        else:
            cached[key] = value
    self._vision_features[frame_idx] = cached


def configure_video_session(session, device):
    """Avoid hipHostMalloc pinned-memory accumulation and redundant 1-frame feature transfers."""
    if session is None:
        return None
    if hasattr(session, "cache") and session.cache is not None:
        session.cache.inference_state_device = device
        # A callback stored on its owner must not keep that owner alive.
        session.cache.cache_vision_features = partial(_cache_vision_features_pageable, proxy(session.cache))
    session.store_output = partial(_store_output_pageable, proxy(session))
    return session


@contextmanager
def profile_vision_stages(model, session, index, stamp, timings):
    """Time HF 5.18's first and cached feature preparation within its official forward."""
    prepare = model._prepare_vision_features
    overrides = vars(model)
    had_override = "_prepare_vision_features" in overrides
    previous = overrides.get("_prepare_vision_features")

    def timed_prepare(*args, **kwargs):
        cached = index in session.cache._vision_features
        key = "vision_cached" if cached else "vision_first"
        started = stamp()
        result = prepare(*args, **kwargs)
        timings[key] += stamp() - started
        return result

    model._prepare_vision_features = timed_prepare
    try:
        yield
    finally:
        if had_override:
            model._prepare_vision_features = previous
        else:
            del model._prepare_vision_features


def prune_video_session(session, model, current_idx):
    """Bound streaming session state to the exact windows read by Transformers 5.18.0."""
    import torch

    if session is None or model is None or current_idx is None:
        return
    if session.processed_frames:
        for k in [k for k in session.processed_frames if k < current_idx]:
            session.processed_frames.pop(k, None)
    mem_window = max(0, int(getattr(model, "num_maskmem", getattr(model.config, "num_maskmem", 7))) - 1)
    ptr_window = max(0, int(getattr(model.config, "max_object_pointers_in_encoder", 16)) - 1)
    max_window = max(mem_window, ptr_window)
    min_mem_idx = current_idx - mem_window
    min_ptr_idx = current_idx - max_window
    pending_objs = set(getattr(session, "obj_with_new_inputs", ()))
    state_device = resolve_device(getattr(session, "inference_state_device", "cpu"))

    for obj_idx, obj_id in list(getattr(session, "_obj_idx_to_id", {}).items()):
        if obj_id not in pending_objs:
            mask_inputs = session.mask_inputs_per_obj.get(obj_idx)
            if mask_inputs:
                for k in [k for k in mask_inputs if k <= current_idx]:
                    mask_inputs.pop(k, None)
            point_inputs = session.point_inputs_per_obj.get(obj_idx)
            if point_inputs:
                for k in [k for k in point_inputs if k < current_idx]:
                    point_inputs.pop(k, None)
        od = session.output_dict_per_obj.get(obj_idx)
        if not od:
            continue
        for k, entry in list(od.get("cond_frame_outputs", {}).items()):
            entry.pop("high_res_masks", None)
            if k < current_idx:
                entry.pop("pred_masks", None)
            for tk, tv in list(entry.items()):
                if isinstance(tv, torch.Tensor):
                    if tk in ("maskmem_features", "maskmem_pos_enc") and resolve_device(tv.device) != state_device:
                        entry[tk] = tv.detach().to(state_device, non_blocking=False).clone()
                    elif not tv.is_cuda and tv.is_pinned():
                        entry[tk] = tv.detach().clone()
        non_cond = od.get("non_cond_frame_outputs", {})
        for k in list(non_cond):
            if k < min_ptr_idx:
                non_cond.pop(k, None)
                continue
            entry = non_cond[k]
            entry.pop("high_res_masks", None)
            if k < current_idx:
                entry.pop("pred_masks", None)
            if k < min_mem_idx:
                entry.pop("maskmem_features", None)
                entry.pop("maskmem_pos_enc", None)
            for tk, tv in list(entry.items()):
                if isinstance(tv, torch.Tensor):
                    if tk in ("maskmem_features", "maskmem_pos_enc") and resolve_device(tv.device) != state_device:
                        entry[tk] = tv.detach().to(state_device, non_blocking=False).clone()
                    elif not tv.is_cuda and tv.is_pinned():
                        entry[tk] = tv.detach().clone()
        tracked = session.frames_tracked_per_obj.get(obj_idx)
        if tracked and len(tracked) > max_window + 1:
            for k in [k for k in tracked if k < min_ptr_idx]:
                tracked.pop(k, None)


def video_session_diagnostics(session):
    """Return lightweight counts and byte totals for a Transformers video inference session."""
    import torch

    if session is None:
        return {"active": False, "processed_frames": 0, "cond_frames": 0, "non_cond_frames": 0,
                "cpu_mib": 0.0, "gpu_mib": 0.0, "pinned_mib": 0.0}
    cpu_bytes = gpu_bytes = pinned_bytes = 0

    def _account(tensor):
        nonlocal cpu_bytes, gpu_bytes, pinned_bytes
        if not isinstance(tensor, torch.Tensor):
            return
        nbytes = tensor.numel() * tensor.element_size()
        if tensor.is_cuda:
            gpu_bytes += nbytes
        else:
            cpu_bytes += nbytes
            if tensor.is_pinned():
                pinned_bytes += nbytes

    processed = session.processed_frames or {}
    for tensor in processed.values():
        _account(tensor)
    cache_entries = getattr(getattr(session, "cache", None), "_vision_features", {}) or {}
    for vf in cache_entries.values():
        for val in vf.values():
            for tensor in (val if isinstance(val, (list, tuple)) else (val,)):
                _account(tensor)
    cond_frames = set()
    non_cond_frames = set()
    for od in (session.output_dict_per_obj or {}).values():
        for k, entry in od.get("cond_frame_outputs", {}).items():
            cond_frames.add(k)
            for tensor in entry.values():
                _account(tensor)
        for k, entry in od.get("non_cond_frame_outputs", {}).items():
            non_cond_frames.add(k)
            for tensor in entry.values():
                _account(tensor)
    for md in (session.mask_inputs_per_obj or {}).values():
        for tensor in md.values():
            _account(tensor)
    return {
        "active": True,
        "objects": len(getattr(session, "obj_ids", ())),
        "processed_frames": len(processed),
        "cond_frames": len(cond_frames),
        "non_cond_frames": len(non_cond_frames),
        "cpu_mib": round(cpu_bytes / (1024 ** 2), 2),
        "gpu_mib": round(gpu_bytes / (1024 ** 2), 2),
        "pinned_mib": round(pinned_bytes / (1024 ** 2), 2),
    }
