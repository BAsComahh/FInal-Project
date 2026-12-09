"""Causal EdgeTAM tracking through Transformers' supported streaming API.

The Transformers conversion is ``yonigozlan/EdgeTAM-hf`` (Apache-2.0).
Only local checkpoints are loaded; the project cache and the existing default
Hugging Face cache are both supported. Initial SAM3 masks are mask prompts,
without generating another set of click prompts or editing tracking history.
"""

from copy import copy

from numbers import Integral
from pathlib import Path
from time import perf_counter

import numpy as np

from application import config
from application.tray_core_guard import apply_tray_core_guard
from components.homography import transform_points
from components.torch_runtime import bind_cuda_device, default_device, resolve_device
from . import enable_tracking_dependencies
from .inputs import source_index, validate_frame_bgr
from .hf_session import configure_video_session, profile_vision_stages, prune_video_session


_ABSENT = object()
MEMORY_GATE_MODES = ("nominal", "seed", "off", "cond_only")


def validate_memory_gate_mode(mode):
    if mode not in MEMORY_GATE_MODES:
        raise ValueError("memory_gate_mode must be nominal, seed, off or cond_only")


def _restore_frame_entries(entries, index):
    for records, value in entries:
        if value is _ABSENT:
            records.pop(index, None)
        else:
            records[index] = value


def _freeze_object_memories(session, object_ids, index):
    """Keep post-conditioning memories at the same relative offsets on a skipped decode."""
    for obj in object_ids:
        obj_idx = session.obj_id_to_idx(obj)
        od = session.output_dict_per_obj.get(obj_idx)
        if od is None:
            continue
        latest_cond = max(od.get("cond_frame_outputs", ()), default=-1)
        non_cond = od.get("non_cond_frame_outputs")
        if not non_cond:
            continue
        shifted = {}
        for k, entry in non_cond.items():
            if k > latest_cond:
                assert k < index, f"Unexpected EdgeTAM memory index {k} for frame {index}"
                entry.pop("pred_masks", None)
                entry.pop("high_res_masks", None)
                k += 1
            shifted[k] = entry
        od["non_cond_frame_outputs"] = shifted


def _wake_checkpoint(session, advancing):
    """Keep references to HF state a provisional append/streamed forward can overwrite."""
    records = [session.cache._vision_features]
    if session.processed_frames is not None:
        records.append(session.processed_frames)
    if advancing:
        # A later-frame edit also prunes earlier memory and prompts. Keep dictionary
        # entries by reference, including the tensors; a same-frame edit skips pruning.
        for idx, outputs in session.output_dict_per_obj.items():
            records.extend((session.frames_tracked_per_obj[idx], session.point_inputs_per_obj[idx],
                            session.mask_inputs_per_obj[idx]))
            for history in outputs.values():
                records.append(history)
                records.extend(history.values())
    return [(record, record.copy()) for record in records]


_MODEL_ID = "yonigozlan/EdgeTAM-hf"
_REVISION = "c266ce53b3fc00f0f495b583f6a116c4e57f53bb"
_DOCUMENTATION = "https://huggingface.co/docs/transformers/model_doc/edgetam_video"

# Controlled CUDA/HIP acceleration toggles for Transformers 5.18.0 EdgeTAM:
# - _ENABLE_CUDA_FAST_ATTENTION: local FP16 autocast + SDPA backend selection on
#   memory_attention & spatial_perceiver (zero Conv2d layers) plus per-_infer()
#   Layer-0 self-attention caching across objects on the same frame.
# - _ENABLE_CUDA_GPU_STATE: keep prune-bounded session memory on the active GPU
#   instead of synchronous CPU<->GPU transfers on every frame.
_ENABLE_CUDA_FAST_ATTENTION = True
_ENABLE_CUDA_GPU_STATE = True


def _install_cuda_attention_accel(model):
    """Wrap Transformers 5.18.0 memory_attention & spatial_perceiver for CUDA/HIP."""
    if not _ENABLE_CUDA_FAST_ATTENTION or getattr(model, "_edgetam_cuda_accel_installed", False):
        return False
    ma = getattr(model, "memory_attention", None)
    sp = getattr(model, "spatial_perceiver", None)
    layers = getattr(ma, "layers", None) if ma is not None else None
    if ma is None or sp is None or not layers:
        return False
    layer0 = layers[0]
    required_ma = ("rotary_emb", "position_ids", "position_ids_k", "layer_norm")
    required_l0 = ("layer_norm1", "self_attn", "dropout1", "layer_norm2", "cross_attn_image",
                   "dropout2", "layer_norm3", "mlp", "dropout3")
    if not (all(hasattr(ma, attr) for attr in required_ma) and all(hasattr(layer0, attr) for attr in required_l0)):
        return False

    import torch
    from torch.nn.attention import SDPBackend, sdpa_kernel

    orig_ma_forward = ma.forward
    orig_sp_forward = sp.forward
    fast_backends = [SDPBackend.EFFICIENT_ATTENTION, SDPBackend.FLASH_ATTENTION, SDPBackend.MATH]
    model._edgetam_layer0_cache = None

    def fast_ma_forward(
        current_vision_features,
        memory,
        current_vision_position_embeddings=None,
        memory_posision_embeddings=None,
        num_object_pointer_tokens=0,
        num_spatial_memory_tokens=-1,
    ):
        if not current_vision_features.is_cuda:
            return orig_ma_forward(
                current_vision_features=current_vision_features,
                memory=memory,
                current_vision_position_embeddings=current_vision_position_embeddings,
                memory_posision_embeddings=memory_posision_embeddings,
                num_object_pointer_tokens=num_object_pointer_tokens,
                num_spatial_memory_tokens=num_spatial_memory_tokens,
            )
        with torch.autocast("cuda", dtype=torch.float16), sdpa_kernel(fast_backends):
            cache = getattr(model, "_edgetam_layer0_cache", None)
            if (
                cache is None
                or current_vision_features.ndim != 3
                or current_vision_features.shape[1] != 1
            ):
                return orig_ma_forward(
                    current_vision_features=current_vision_features,
                    memory=memory,
                    current_vision_position_embeddings=current_vision_position_embeddings,
                    memory_posision_embeddings=memory_posision_embeddings,
                    num_object_pointer_tokens=num_object_pointer_tokens,
                    num_spatial_memory_tokens=num_spatial_memory_tokens,
                ).float()

            key = (
                id(current_vision_features),
                current_vision_features.data_ptr(),
                tuple(current_vision_features.shape),
                id(current_vision_position_embeddings),
                current_vision_position_embeddings.data_ptr()
                if current_vision_position_embeddings is not None
                else 0,
            )
            cached = cache.get(key)
            if cached is None:
                cache.clear()
                out0 = current_vision_features
                if current_vision_position_embeddings is not None:
                    out0 = out0 + 0.1 * current_vision_position_embeddings
                out0 = out0.transpose(0, 1)
                rope_pe = ma.rotary_emb(out0, ma.position_ids)
                rope_pe_k = ma.rotary_emb(out0, ma.position_ids_k)
                q0 = out0.unsqueeze(1) if out0.ndim == 3 else out0
                first_layer = ma.layers[0]
                q_norm = first_layer.layer_norm1(q0)
                q_sa, _ = first_layer.self_attn(
                    query=q_norm, key=q_norm, value=q_norm, position_embeddings=rope_pe,
                )
                q_after_sa = q0 + first_layer.dropout1(q_sa)
                q_ln2 = first_layer.layer_norm2(q_after_sa)
                cached = (q_after_sa, q_ln2, rope_pe, rope_pe_k)
                cache[key] = cached
            q_after_sa, q_ln2, rope_pe, rope_pe_k = cached
            mem = memory.transpose(0, 1).unsqueeze(1)
            mem_pe = (
                memory_posision_embeddings.transpose(0, 1).unsqueeze(1)
                if memory_posision_embeddings is not None
                else None
            )
            first_layer = ma.layers[0]
            q_ca, _ = first_layer.cross_attn_image(
                query=q_ln2,
                key=mem if mem_pe is None else mem + mem_pe,
                value=mem,
                position_embeddings=rope_pe,
                position_embeddings_k=rope_pe_k,
                num_k_exclude_rope=num_object_pointer_tokens,
                rope_k_repeat=num_spatial_memory_tokens,
            )
            queries = q_after_sa + first_layer.dropout2(q_ca)
            output = queries + first_layer.dropout3(first_layer.mlp(first_layer.layer_norm3(queries)))
            for layer in ma.layers[1:]:
                output = layer(
                    queries=output,
                    keys=mem,
                    key_point_embedding=mem_pe,
                    rope_position_embeddings=rope_pe,
                    rope_position_embeddings_k=rope_pe_k,
                    num_k_exclude_rope=num_object_pointer_tokens,
                    rope_k_repeat=num_spatial_memory_tokens,
                )
            return ma.layer_norm(output).transpose(0, 1).float()

    def fast_sp_forward(hidden_states, positional_encoding=None):
        if not hidden_states.is_cuda:
            return orig_sp_forward(hidden_states, positional_encoding)
        with torch.autocast("cuda", dtype=torch.float16), sdpa_kernel(fast_backends):
            latents, pos = orig_sp_forward(hidden_states, positional_encoding)
            return latents.float(), (pos.float() if pos is not None else None)

    ma.forward = fast_ma_forward
    sp.forward = fast_sp_forward
    model._edgetam_cuda_accel_installed = True
    return True


class EdgeTamTracker:
    def __init__(self, model_id=None, device=None, cache_dir=None):
        self.model_id = str(model_id) if model_id is not None else _MODEL_ID
        self.device = device
        self.cache_dir = (
            Path(cache_dir).expanduser().resolve() if cache_dir is not None
            else Path(__file__).resolve().parents[2] / "outputs" / "model_cache"
        )
        self.load_progress = None
        self.model = self.processor = self.session = None
        self.reset()

    def _from_pretrained(self, factory, *, raw_config=False, **kwargs):
        # Existing user caches remain readable when the project cache is empty.
        if self.model_id == _MODEL_ID:
            kwargs.setdefault("revision", _REVISION)
        error = None
        for cache_dir in (str(self.cache_dir), None):
            try:
                load = factory.get_config_dict if raw_config else factory.from_pretrained
                return load(
                    self.model_id, cache_dir=cache_dir, local_files_only=True, **kwargs,
                )
            except OSError as caught:
                error = caught
        raise RuntimeError(
            f"EdgeTAM checkpoint '{self.model_id}' is unavailable locally. Download the "
            "Transformers checkpoint with huggingface_hub.snapshot_download "
            f"(repo_id='{self.model_id}', cache_dir=r'{self.cache_dir}'"
            f"{', revision=' + repr(_REVISION) if self.model_id == _MODEL_ID else ''}), or pass its "
            "local snapshot directory as model_id. The original Meta edgetam.pt file "
            f"is a different format. Model: https://huggingface.co/{self.model_id}; "
            f"backend documentation: {_DOCUMENTATION}. Original error: {error}"
        ) from error

    def load(self):
        """Load local weights once, keeping optional dependencies lazy."""
        if self.model is not None:
            return
        self.load_progress = ("Loading EdgeTAM dependencies", None, None)
        try:
            enable_tracking_dependencies()
            try:
                import torch
                from transformers import EdgeTamVideoConfig, Sam2VideoProcessor
                from components.sam3.video.loading import weight_loading_progress
                from .edgetam_compat import video_model_class
            except ImportError as error:
                raise RuntimeError(
                    f"EdgeTAM dependencies are unavailable ({error}). Use the project's "
                    "sam3-demo environment with compatible torch/torchvision and "
                    "Transformers 5.18.0, whose EdgeTamVideoModel and mask-prompt "
                    f"Sam2VideoProcessor APIs this adapter uses. See {_DOCUMENTATION}."
                ) from error

            if self.device is None:
                self.device = default_device()
            self.load_progress = ("Loading EdgeTAM processor", None, None)
            processor = self._from_pretrained(Sam2VideoProcessor)
            config_data, _ = self._from_pretrained(EdgeTamVideoConfig, raw_config=True)
            # HF 5.18 creates default vision configs while formatting repr(), causing
            # an unwanted Hub lookup. The checkpoint supplies its complete config.
            config_data["has_no_defaults_at_init"] = True
            config_data["vision_config"]["has_no_defaults_at_init"] = True
            config = EdgeTamVideoConfig.from_dict(config_data)

            def report(progress):
                self.load_progress = progress

            self.load_progress = ("Loading EdgeTAM weights", None, None)
            try:
                with weight_loading_progress(report):
                    model, info = self._from_pretrained(video_model_class(), config=config, output_loading_info=True)
            except ImportError as error:
                raise RuntimeError(
                    f"EdgeTAM's backbone dependency is unavailable ({error}). Install "
                    "timm with RepViT support in this Python environment, alongside "
                    f"compatible torch/torchvision. See {_DOCUMENTATION}."
                ) from error
            if info.get("missing_keys") or info.get("mismatched_keys"):
                raise ValueError("The checkpoint is missing compatible EdgeTAM video weights")
            self.load_progress = (f"Moving EdgeTAM to {self.device}", None, None)
            try:
                bind_cuda_device(self.device)
                model = model.to(device=self.device, dtype=torch.float32).eval().requires_grad_(False)
                if _ENABLE_CUDA_FAST_ATTENTION and resolve_device(self.device).type == "cuda":
                    _install_cuda_attention_accel(model)
            except RuntimeError as error:
                raise RuntimeError(
                    f"EdgeTAM could not use device {self.device}: {error}. Use a "
                    "compatible PyTorch/device environment or select device='cpu'."
                ) from error
            self.model, self.processor = model, processor
        finally:
            self.load_progress = None

    def runtime_config(self):
        """Describe effective precision and session state placement for profile logs."""
        target = resolve_device(self.device if self.device is not None else default_device())
        is_cuda = target.type == "cuda"
        return {
            "model_precision": (
                "float32+fp16_memory_attention_perceiver"
                if is_cuda and _ENABLE_CUDA_FAST_ATTENTION else "float32"
            ),
            "inference_state_device": str(target) if is_cuda and _ENABLE_CUDA_GPU_STATE else "cpu",
        }

    def clone_detached(self):
        """Reuse loaded weights in a draft with no mutable live session."""
        clone = copy(self)
        clone.session = None
        clone.reset()
        return clone

    def reset(self):
        """Discard the official per-video session while retaining loaded weights."""
        if self.session is not None:
            if self.session.processed_frames is not None:
                self.session.processed_frames.clear()
            self.session.reset_inference_session()
        self.session = None
        self.object_ids = []
        self.registration_order = ()
        self._compact_roster = False
        self._recoverable_ids = frozenset()
        self.index = -1
        self.source_frame = None
        self._image_shape = None
        self._last_frame = None
        self._registration_homography = None
        self._registration_seeds = {}
        self._seed_pixel_areas = {}

    def seed_pixel_areas(self):
        """Snapshot original registration areas expressed in this tracker's grid."""
        return self._seed_pixel_areas.copy()

    def transfer_registration_seeds(self, previous, homography):
        """Activate registration references in a successfully initialized B08 tracker."""
        self.registration_order = previous.registration_order
        self._registration_homography = registration = previous._registration_homography
        self._registration_seeds = seeds = previous._registration_seeds.copy()
        self._seed_pixel_areas = {}
        if registration is None or homography is None:
            return
        matrix = np.asarray(homography["matrix"], dtype=float)
        mapping = matrix @ registration["inverse_matrix"]
        if not np.isfinite(mapping).all() or mapping[2, 2] == 0:
            return
        mapping = mapping / mapping[2, 2]
        if not np.allclose(mapping[2, :2], 0, atol=1e-12):
            return
        width, height = homography["output_size"]
        candidates = set(self.object_ids) | set(self._recoverable_ids)
        if ((np.array_equal(matrix, registration.get("matrix")) or np.array_equal(mapping, np.eye(3)))
                and (width, height) == registration["output_size"]):
            self._seed_pixel_areas = {obj: seeds[obj][0] for obj in candidates if obj in seeds}
            return
        (a, b), (c, d) = mapping[:2, :2]
        scale = abs(float(a * d - b * c))
        if not np.isfinite(scale) or scale <= 0:
            return
        for obj in candidates:
            if obj not in seeds:
                continue
            area, (x0, y0, x1, y1) = seeds[obj]
            # A foreground pixel occupies a full cell centered at its integer coordinate.
            x0, y0, x1, y1 = x0 - 0.5, y0 - 0.5, x1 + 0.5, y1 + 0.5
            try:
                corners = transform_points([(x0, y0), (x1, y0), (x1, y1), (x0, y1)], mapping)
            except ValueError:
                continue
            if (corners > -0.5).all() and (corners < (width - 0.5, height - 0.5)).all():
                self._seed_pixel_areas[obj] = area * scale

    def _infer(self, frame, session, object_ids, index, source_frame, *,
               apply_non_overlapping_constraints=True, prune=True, tray_core_references=None,
               frozen_masks=None, frozen_union=None, profile_stages=False):
        from contextlib import nullcontext
        import torch
        from torch.nn.attention import SDPBackend, sdpa_kernel
        from PIL import Image

        bind_cuda_device(self.device)
        stage_timings = None
        if profile_stages:
            device = torch.device(self.device or "cpu")
            sync = device.type == "cuda" and torch.cuda.is_available()

            def stamp():
                if sync:
                    torch.cuda.synchronize(device)
                return perf_counter()

            stage_timings = dict(image_preprocess=0.0, vision_first=0.0, vision_cached=0.0,
                                 object_memory_decode_encode=0.0, postprocess_guard_exclusion=0.0)
            started = stamp()
        inputs = self.processor(
            images=Image.fromarray(np.ascontiguousarray(frame[..., ::-1])), return_tensors="pt",
        )
        if profile_stages:
            stage_timings["image_preprocess"] = stamp() - started
        attn_ctx = (
            sdpa_kernel([SDPBackend.MATH])
            if self.device is not None and torch.cuda.is_available() and torch.device(self.device).type == "cuda"
            else nullcontext()
        )
        # Scope Layer-0 self-attention cache strictly to one _infer() invocation to prevent
        # cross-frame data_ptr() reuse and cross-session RecoveryCandidate interference.
        layer0_cache = {} if getattr(self.model, "_edgetam_cuda_accel_installed", False) else None
        if layer0_cache is not None:
            self.model._edgetam_layer0_cache = layer0_cache
        try:
            with torch.inference_mode(), attn_ctx:
                if profile_stages:
                    started = stamp()
                    with profile_vision_stages(self.model, session, index, stamp, stage_timings):
                        outputs = self.model(inference_session=session, frame_idx=index, frame=inputs.pixel_values[0])
                    after_forward = stamp()
                    stage_timings["object_memory_decode_encode"] = max(
                        0.0, after_forward - started - stage_timings["vision_first"] - stage_timings["vision_cached"],
                    )
                else:
                    outputs = self.model(inference_session=session, frame_idx=index, frame=inputs.pixel_values[0])
                output_ids = list(outputs.object_ids)
                if (len(output_ids) != len(object_ids) or set(output_ids) != set(object_ids)
                        or outputs.frame_idx != index):
                    raise RuntimeError("EdgeTAM returned inconsistent object IDs or frame index")
                output_rows = {obj: row for row, obj in enumerate(output_ids)}
                order = [output_rows[obj] for obj in object_ids]
                masks = self.processor.post_process_masks(
                    [outputs.pred_masks], original_sizes=inputs.original_sizes, binarize=True,
                    apply_non_overlapping_constraints=apply_non_overlapping_constraints,
                )[0]
                if tuple(masks.shape) != (len(object_ids), 1, *frame.shape[:2]):
                    raise RuntimeError(f"EdgeTAM returned unexpected mask shape {tuple(masks.shape)}")
                prediction = {
                    "object_ids": list(object_ids),
                    "masks": masks[:, 0][order].detach().cpu().numpy().astype(bool, copy=False),
                    "frame_idx": index,
                    "source_frame_index": source_frame,
                }
                if outputs.object_score_logits is not None:
                    logits = outputs.object_score_logits.reshape(-1)
                    if logits.numel() != len(object_ids):
                        raise RuntimeError("EdgeTAM returned inconsistent object presence scores")
                    prediction["object_score_logits"] = logits[order].detach().float().cpu().tolist()
                if frozen_masks:
                    raw_positive = self.processor.post_process_masks(
                        [outputs.pred_masks], original_sizes=inputs.original_sizes, binarize=True,
                        apply_non_overlapping_constraints=False,
                    )[0]
                    if tuple(raw_positive.shape) != (len(object_ids), 1, *frame.shape[:2]):
                        raise ValueError("Unexpected EdgeTAM raw positivity shape")
                    union_t = torch.as_tensor(frozen_union, dtype=torch.bool, device=raw_positive.device)
                    hits = (raw_positive[:, 0] & union_t).flatten(1).any(dim=1).cpu().tolist()
                    contributors, owners = [], set()
                    for obj in object_ids:
                        if hits[output_rows[obj]]:
                            positive = raw_positive[output_rows[obj], 0].detach().cpu().numpy()
                            contributors.append(obj)
                            owners.update(owner for owner, mask in frozen_masks.items() if np.any(positive & mask))
                    prediction["_frozen_conflicts"] = contributors, sorted(owners)

                    def positive_mask(obj, roi):
                        return raw_positive[output_rows[obj], 0][roi].detach().cpu().numpy()

                elif tray_core_references is not None:
                    post_process = self.processor.post_process_masks

                    def positive_mask(obj, roi):
                        row = output_rows[obj]
                        positive = post_process(
                            [outputs.pred_masks[row:row + 1]], original_sizes=inputs.original_sizes,
                            binarize=True, apply_non_overlapping_constraints=False,
                        )[0]
                        if tuple(positive.shape) != (1, 1, *frame.shape[:2]):
                            raise ValueError("Unexpected EdgeTAM owner positivity shape")
                        return positive[0, 0][roi].detach().cpu().numpy()

                if tray_core_references is not None:
                    try:
                        masks, diagnostics = apply_tray_core_guard(
                            frame, object_ids, prediction["masks"], tray_core_references, positive_mask,
                        )
                    except Exception as error:
                        prediction["tray_core_guard"] = {"error": str(error)}
                    else:
                        prediction["tray_core_guard"] = diagnostics
                        if diagnostics["touched_ids"]:
                            prediction["_tray_core_masks"] = masks
                if prune:
                    prune_video_session(session, self.model, index)
                if profile_stages:
                    stage_timings["postprocess_guard_exclusion"] = stamp() - after_forward
                    prediction["stage_timings"] = stage_timings
            return prediction
        finally:
            if layer0_cache is not None:
                layer0_cache.clear()
                self.model._edgetam_layer0_cache = None

    def initialize(self, frame, object_ids, masks, *, source_frame=None, recoverable_ids=(),
                   registration_homography=None, registration_order=None):
        """Memorize registered masks and retain seedless B08 IDs for recovery."""
        validate_frame_bgr(frame, "EdgeTAM")
        object_ids = list(object_ids)
        if (not object_ids or any(isinstance(value, (bool, np.bool_))
                                 or not isinstance(value, Integral) or value <= 0
                                 for value in object_ids)
                or len(set(object_ids)) != len(object_ids)):
            raise ValueError("EdgeTAM object IDs must be distinct positive integers")
        object_ids = [int(value) for value in object_ids]
        if (not isinstance(masks, np.ndarray) or masks.dtype != np.bool_
                or masks.shape != (len(object_ids), *frame.shape[:2])):
            raise ValueError("Initial masks must be bool with shape (len(object_ids), H, W)")
        if registration_order is not None:
            positions = {obj: i for i, obj in enumerate(object_ids)}
            object_ids = [obj for obj in registration_order if obj in positions]
            if len(object_ids) != len(positions):
                raise ValueError("Unknown ID in B08 seed roster")
            masks = masks[[positions[obj] for obj in object_ids]]
        source_frame = source_index(source_frame, 0)
        self.load()
        import torch

        self.reset()
        registration_seeds = {}
        if registration_homography is not None:
            registration_homography = {
                "matrix": np.array(registration_homography["matrix"], copy=True),
                "inverse_matrix": np.array(registration_homography["inverse_matrix"], copy=True),
                "output_size": tuple(registration_homography["output_size"]),
            }
            for obj, mask in zip(object_ids, masks):
                y, x = np.nonzero(mask)
                if x.size:
                    registration_seeds[obj] = (
                        float(np.count_nonzero(mask)), (int(x.min()), int(y.min()), int(x.max()), int(y.max())),
                    )
        bind_cuda_device(self.device)
        state_device = (
            resolve_device(self.device)
            if _ENABLE_CUDA_GPU_STATE and resolve_device(self.device).type == "cuda"
            else "cpu"
        )
        session = configure_video_session(
            self.processor.init_video_session(
                inference_device=self.device, inference_state_device=state_device,
                video_storage_device="cpu", processing_device="cpu", dtype=torch.float32,
            ),
            self.device,
        )
        with torch.inference_mode():
            self.processor.add_inputs_to_inference_session(
                # The official session consumes this list as prompts are processed.
                inference_session=session, frame_idx=0, obj_ids=list(object_ids),
                input_masks=list(masks), original_size=frame.shape[:2],
            )
            prediction = self._infer(frame, session, object_ids, 0, source_frame)
        self.session, self.object_ids = session, object_ids
        self.registration_order = (tuple(registration_order) if registration_order is not None
                                   else tuple(object_ids) + tuple(recoverable_ids))
        self._compact_roster = registration_order is not None
        self._recoverable_ids = frozenset(recoverable_ids)
        self._registration_homography = registration_homography
        self._registration_seeds = registration_seeds
        self._seed_pixel_areas = {obj: area for obj, (area, _) in registration_seeds.items()}
        self.index, self.source_frame, self._image_shape = 0, source_frame, frame.shape[:2]
        self._last_frame = frame.copy()
        return prediction

    def sync_dormant_objects(self, dormant_ids, *, restore=None):
        """Reindex HF 5.18's dense stores in place. Return removed rows by reference."""
        old = self.object_ids
        dormant = set(dormant_ids)
        restore = restore or {}
        wanted = (set(old) - dormant) | restore.keys()
        ids = [obj for obj in self.registration_order if obj in wanted]
        if len(ids) != len(wanted):
            raise ValueError("Unregistered ID in EdgeTAM roster")
        return self._set_active_rows(old, ids, restore)

    def _set_active_rows(self, old, ids, restore):
        session = self.session
        indices = dict(enumerate(old))
        by_id = {obj: i for i, obj in indices.items()}
        stores = ("point_inputs_per_obj", "mask_inputs_per_obj", "output_dict_per_obj", "frames_tracked_per_obj")
        if (len(by_id) != len(old) or session.obj_ids != old or session._obj_id_to_idx != by_id
                or session._obj_idx_to_id != indices or list(session._obj_id_to_idx) != old
                or not set(session.obj_with_new_inputs).issubset(by_id) or restore.keys() & by_id.keys()
                or any(getattr(session, name).keys() != indices.keys() for name in stores)):
            raise ValueError("Inconsistent EdgeTAM session indices")
        if ids == old == self.object_ids and not restore:
            self._compact_roster = True
            return {}
        removed = {obj: {name: getattr(session, name)[by_id[obj]] for name in stores}
                   for obj in old if obj not in ids}
        replacements = {name: {i: restore[obj][name] if obj in restore else getattr(session, name)[by_id[obj]]
                               for i, obj in enumerate(ids)} for name in stores}
        pending = [obj for obj in session.obj_with_new_inputs if obj in ids]
        replacements.update(_obj_id_to_idx={obj: i for i, obj in enumerate(ids)},
                            _obj_idx_to_id=dict(enumerate(ids)), obj_ids=list(ids), obj_with_new_inputs=pending)
        recoverable = self._recoverable_ids.union(removed).difference(ids)
        vars(session).update(replacements)
        self.object_ids, self._recoverable_ids = ids, recoverable
        self._compact_roster = True
        return removed

    def _edit_frame(self, frame, source_frame):
        if self.session is None:
            raise ValueError("Initialize EdgeTAM before editing a tracked object")
        validate_frame_bgr(frame, "EdgeTAM")
        if frame.shape[:2] != self._image_shape:
            raise ValueError("Recovery frame size does not match its tracking session")
        source_frame = source_index(source_frame, self.source_frame)
        if source_frame < self.source_frame:
            raise ValueError("Recovery cannot apply prompts to an older source frame")
        if source_frame == self.source_frame and not np.array_equal(frame, self._last_frame):
            raise ValueError("A source frame number cannot refer to a different image")
        return source_frame, self.index + int(source_frame > self.source_frame)

    def correct_points(self, frame, points, labels, *, source_frame=None):
        """Refine one disposable candidate using frame-bound official prompts."""
        source_frame, _ = self._edit_frame(frame, source_frame)
        points, labels = np.asarray(points, dtype=float), list(labels)
        if (len(self.object_ids) != 1 or points.ndim != 2 or points.shape[1] != 2
                or not len(points) or len(points) != len(labels) or not np.isfinite(points).all()
                or any(label not in (0, 1) for label in labels)
                or (points < 0).any() or (points >= np.asarray(frame.shape[1::-1])).any()):
            raise ValueError("Candidate prompts require valid points and positive/negative labels")
        if source_frame > self.source_frame:
            self.propagate(frame, source_frame=source_frame)
        self.processor.add_inputs_to_inference_session(
            inference_session=self.session, frame_idx=self.index, obj_ids=self.object_ids[0],
            input_points=[[points.tolist()]], input_labels=[[labels]],
            original_size=frame.shape[:2], clear_old_inputs=False,
        )
        return self._infer(frame, self.session, self.object_ids, self.index, source_frame)

    def update_mask(self, frame, object_id, mask, *, source_frame=None, on_consumed=None,
                    protected_mask=None, memory_presence_preserved=None):
        """Apply a recovered mask, isolating a same-frame edit from other objects."""
        source_frame, index = self._edit_frame(frame, source_frame)
        if (isinstance(object_id, (bool, np.bool_)) or not isinstance(object_id, Integral)
                or (object_id not in self.object_ids and object_id not in self._recoverable_ids)
                or not isinstance(mask, np.ndarray) or mask.dtype != np.bool_
                or mask.shape != frame.shape[:2] or not mask.any()):
            raise ValueError("Recovery requires a registered object ID and a nonempty mask")
        same_frame = index == self.index
        if same_frame and protected_mask is not None and (
                not isinstance(protected_mask, np.ndarray) or protected_mask.dtype != np.bool_
                or protected_mask.shape != frame.shape[:2]):
            raise ValueError("Protected recovery pixels require a bool mask matching the frame")
        session = self.session
        new_object = object_id not in self.object_ids
        wake = new_object and self._compact_roster
        object_ids = [*self.object_ids, object_id] if new_object else self.object_ids
        if wake:
            canonical = [obj for obj in self.registration_order if obj in object_ids]
            if len(canonical) != len(object_ids):
                raise ValueError("Unregistered ID in EdgeTAM roster")
            checkpoint = _wake_checkpoint(session, advancing=not same_frame)
            previous_images = session.processed_frames
            previous_session_ids = session.obj_ids
            previous_pending = session.obj_with_new_inputs
        if not same_frame:
            last_frame = frame.copy()
        unrelated, target_entries = {}, []
        obj_idx = None if new_object else session.obj_id_to_idx(object_id)
        if same_frame:
            # AGENTS.md SAM policy: project-owned Transformers 5.18.0 adaptation.
            # The public Meta and HF APIs do not guarantee these transaction semantics.
            pending = session.obj_with_new_inputs.copy()
            for other_id in self.object_ids:
                if other_id != object_id:
                    other_idx = session.obj_id_to_idx(other_id)
                    non_cond = session.output_dict_per_obj[other_idx]["non_cond_frame_outputs"]
                    tracked = session.frames_tracked_per_obj[other_idx]
                    unrelated[other_id] = [(records, records.get(index, _ABSENT)) for records in (non_cond, tracked)]
            if not new_object:
                outputs = session.output_dict_per_obj[obj_idx]
                target_entries = [(records, records.get(index, _ABSENT)) for records in (
                    outputs["cond_frame_outputs"], outputs["non_cond_frame_outputs"],
                    session.frames_tracked_per_obj[obj_idx], session.mask_inputs_per_obj[obj_idx],
                    session.point_inputs_per_obj[obj_idx],
                )]
        if on_consumed is not None:
            on_consumed()
        try:
            try:
                if not new_object:
                    session.frames_tracked_per_obj[obj_idx].pop(index, None)
                    session.output_dict_per_obj[obj_idx]["non_cond_frame_outputs"].pop(index, None)
                self.processor.add_inputs_to_inference_session(
                    inference_session=session, frame_idx=index, obj_ids=[object_id],
                    input_masks=[mask], original_size=frame.shape[:2],
                )
                prediction = self._infer(
                    frame, session, object_ids, index, source_frame,
                    # The accepted observation supplies occupancy for a Live correction.
                    apply_non_overlapping_constraints=not same_frame or protected_mask is None,
                    prune=not same_frame,
                )
            finally:
                for other_id, entries in unrelated.items():
                    _restore_frame_entries(entries, index)
                    if memory_presence_preserved is not None:
                        non_cond, previous = entries[0]
                        memory_presence_preserved[str(other_id)] = (index in non_cond) == (previous is not _ABSENT)
            if same_frame:
                target = object_ids.index(object_id)
                final_target_mask = prediction["masks"][target]
                if protected_mask is not None:
                    final_target_mask = final_target_mask & ~protected_mask
                if not final_target_mask.any():
                    raise ValueError("Recovered mask overlaps frozen tracked units with no unoccupied pixels left")
                prediction["masks"][target] = final_target_mask
                session.obj_with_new_inputs = [obj for obj in pending if obj != object_id]
            elif new_object and not prediction["masks"][-1].any():
                raise ValueError("Recovered object produced no current mask")
            if wake:
                if canonical != object_ids:
                    order = [object_ids.index(obj) for obj in canonical]
                    prediction["object_ids"] = list(canonical)
                    prediction["masks"] = prediction["masks"][order]
                    if "object_score_logits" in prediction:
                        prediction["object_score_logits"] = [prediction["object_score_logits"][i] for i in order]
                # HF still has the appended slot at the end until every allocation succeeds.
                self._set_active_rows(object_ids, canonical, {})
            else:
                self.object_ids = object_ids
            if not same_frame:
                self.index, self.source_frame, self._last_frame = index, source_frame, last_frame
            return prediction
        except Exception:
            if new_object and object_id in session._obj_id_to_idx:
                # Transformers 5.18 has no remove-object API. Undo just the newly appended slot.
                obj_idx = session._obj_id_to_idx.pop(object_id)
                session._obj_idx_to_id.pop(obj_idx, None)
                session.obj_ids = previous_session_ids if wake else list(session._obj_id_to_idx)
                if object_id in session.obj_with_new_inputs:
                    session.obj_with_new_inputs.remove(object_id)
                for records in (session.point_inputs_per_obj, session.mask_inputs_per_obj,
                                session.output_dict_per_obj, session.frames_tracked_per_obj):
                    records.pop(obj_idx, None)
            elif same_frame:
                _restore_frame_entries(target_entries, index)
            if same_frame:
                session.obj_with_new_inputs = pending
                for entries in unrelated.values():
                    _restore_frame_entries(entries, index)
            if wake:
                for record, snapshot in checkpoint:
                    record.clear()
                    record.update(snapshot)
                session.processed_frames = previous_images
                session.obj_with_new_inputs = previous_pending
            elif not same_frame:
                # A failed forward may already have consumed a new frame/cache index.
                self.index, self.source_frame, self._last_frame = index, source_frame, last_frame
            raise

    def propagate(self, frame, *, source_frame=None, tray_pixel_areas=None, memory_gate_mode="nominal",
                  tray_core_references=None, frozen_masks=None, profile_stages=False):
        """Consume one source frame, decoding only requested rows when the prompt queue is empty."""
        validate_memory_gate_mode(memory_gate_mode)
        if self.session is None:
            raise ValueError("Initialize EdgeTAM with registered masks before propagation")
        validate_frame_bgr(frame, "EdgeTAM")
        if frame.shape[:2] != self._image_shape:
            raise ValueError("Frame size changed; reset and register the new video first")
        source_frame = source_index(source_frame, self.source_frame + 1)
        if source_frame <= self.source_frame:
            raise ValueError("EdgeTAM propagation requires a strictly later source frame")
        if not self.object_ids:
            # A provisional same-frame wake may have cached the previous image.
            prune_video_session(self.session, self.model, self.index + 1)
            self.index += 1
            self.source_frame = source_frame
            self._last_frame = frame.copy()
            return {"object_ids": [], "masks": np.zeros((0, *frame.shape[:2]), dtype=bool),
                    "frame_idx": self.index, "source_frame_index": source_frame, "object_score_logits": [],
                    "active_propagated_count": 0, "memory_gate": {}}
        try:
            # Dense indices describe processed frames, including when sampling a video.
            index = self.index + 1
            optional = {"tray_core_references": tray_core_references} if tray_core_references is not None else {}
            old_ids = list(self.object_ids)
            experimental = frozen_masks is not None
            pending_fallback = experimental and bool(self.session.obj_with_new_inputs)
            frozen = {} if pending_fallback else {obj: frozen_masks[obj] for obj in old_ids
                                                   if frozen_masks is not None and obj in frozen_masks}
            if len(frozen) > 1:
                occupied = np.zeros(self._image_shape, dtype=bool)
                overlap_mask = np.zeros(self._image_shape, dtype=bool)
                for mask in frozen.values():
                    overlap_mask |= occupied & mask
                    occupied |= mask
                if overlap_mask.any():
                    for obj in [obj for obj, mask in frozen.items() if (mask & overlap_mask).any()]:
                        frozen.pop(obj, None)
            run_ids = [obj for obj in old_ids if obj not in frozen]
            detached = None
            if frozen and run_ids:
                old_recoverable, old_compact = frozenset(self._recoverable_ids), self._compact_roster
                old_pending = list(self.session.obj_with_new_inputs)
                detached = self._set_active_rows(old_ids, run_ids, {})
                union = np.logical_or.reduce(list(frozen.values()))
                if tray_core_references is not None:
                    optional["tray_core_references"] = tuple(ref for ref in tray_core_references
                                                              if ref.object_id in run_ids)
                optional.update(prune=False, frozen_masks=frozen, frozen_union=union)
            if profile_stages:
                optional["profile_stages"] = True
            if run_ids:
                prediction = self._infer(frame, self.session, run_ids, index, source_frame, **optional)
            else:
                _freeze_object_memories(self.session, frozen, index)
                prune_video_session(self.session, self.model, index)
                prediction = {"object_ids": [], "masks": (), "frame_idx": index, "source_frame_index": source_frame}
                if profile_stages:
                    prediction["stage_timings"] = dict(image_preprocess=0.0, vision_first=0.0, vision_cached=0.0,
                                                       object_memory_decode_encode=0.0, postprocess_guard_exclusion=0.0)
            conflict_active, conflict_owners = prediction.pop("_frozen_conflicts", ([], []))
            conflict_set = set(conflict_active)
            areas = self._seed_pixel_areas if memory_gate_mode == "seed" else (tray_pixel_areas or {})
            minimum_ratio = config.EDGETAM_MEMORY_GATE_MIN_AREA_RATIO
            maximum_ratio = config.EDGETAM_MEMORY_GATE_MAX_AREA_RATIO
            memory_gate = {}
            for obj, mask in zip(prediction["object_ids"], prediction["masks"]):
                area = int(np.count_nonzero(mask))
                expected = areas.get(obj)
                provenance, denominator, ratio, kept = "bypass", None, None, True
                if memory_gate_mode == "off":
                    provenance = "off"
                elif expected is not None and np.isfinite(expected) and expected > 0:
                    provenance, denominator = memory_gate_mode, float(expected)
                    ratio = area / denominator
                elif memory_gate_mode == "cond_only":
                    provenance = "cond_only"
                if memory_gate_mode == "cond_only" or (ratio is not None and not minimum_ratio <= ratio <= maximum_ratio):
                    outputs = self.session.output_dict_per_obj[self.session.obj_id_to_idx(obj)]
                    if index not in outputs["cond_frame_outputs"]:
                        # HF 5.18 stores both spatial features and pointers in this entry.
                        outputs["non_cond_frame_outputs"].pop(index, None)
                        kept = False
                if obj in conflict_set:
                    outputs = self.session.output_dict_per_obj[self.session.obj_id_to_idx(obj)]
                    outputs["non_cond_frame_outputs"].pop(index, None)
                    kept = False
                memory_gate[str(obj)] = {"area": area, "denominator": denominator, "provenance": provenance,
                                         "ratio": ratio, "kept": kept}
            prediction["memory_gate"] = memory_gate
            if detached is not None:
                self._set_active_rows(run_ids, old_ids, detached)
                self._recoverable_ids, self._compact_roster = old_recoverable, old_compact
                self.session.obj_with_new_inputs = old_pending
                _freeze_object_memories(self.session, frozen, index)
                prune_video_session(self.session, self.model, index)
            publication = prediction.pop("_tray_core_masks", None)
            if publication is not None:
                prediction["masks"] = publication
            if experimental:
                clipped = {}
                if frozen:
                    started = perf_counter() if profile_stages else None
                    published = dict(zip(run_ids, prediction["masks"]))
                    for obj, mask in published.items():
                        clipped[obj] = int(np.count_nonzero(mask & union))
                        published[obj] = mask & ~union
                    published.update(frozen)
                    scores = dict(zip(run_ids, prediction.get("object_score_logits", ())))
                    prediction.update(object_ids=old_ids, masks=np.stack([published[obj] for obj in old_ids]),
                                      object_score_logits=[scores.get(obj) for obj in old_ids])
                    if started is not None:
                        prediction["stage_timings"]["postprocess_guard_exclusion"] += perf_counter() - started
                reused_ids = list(frozen)
                prediction.update(
                    reused_object_ids=reused_ids, decoded_object_ids=run_ids, active_propagated_count=len(run_ids),
                    pending_input_full_fallback=pending_fallback,
                    static_reuse=dict(reused_ids=reused_ids, decoded_ids=run_ids, conflict_active_ids=conflict_active,
                                      frozen_conflict_owner_ids=conflict_owners, clipped_pixels=clipped),
                )
        except Exception:
            # An interrupted official forward may have partially updated the session.
            self.reset()
            raise
        self.index += 1
        self.source_frame = source_frame
        self._last_frame = frame.copy()
        return prediction
