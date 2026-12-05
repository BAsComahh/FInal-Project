"""Version-specific state adapter for the streaming EdgeTAM session."""

from .edgetam import EdgeTamTracker, _ENABLE_CUDA_GPU_STATE
from .hf_session import configure_video_session
from components.torch_runtime import bind_cuda_device, resolve_device


TRANSFORMERS_VERSION = "5.18.0"
_TRACKER = ("object_ids", "registration_order", "_compact_roster", "_recoverable_ids",
            "index", "source_frame", "_image_shape", "_last_frame", "_registration_homography",
            "_registration_seeds", "_seed_pixel_areas")
_SESSION = ("processed_frames", "video_height", "video_width", "max_vision_features_cache_size",
            "_obj_id_to_idx", "_obj_idx_to_id", "obj_ids", "point_inputs_per_obj", "mask_inputs_per_obj",
            "output_dict_per_obj", "frames_tracked_per_obj", "obj_with_new_inputs")


def capture_tracker(tracker):
    if type(tracker) is not EdgeTamTracker or tracker.session is None:
        raise ValueError("A checkpoint requires an initialized streaming EdgeTAM session")
    session = tracker.session
    # The EdgeTAM adapter uses Sam2VideoProcessor, which constructs the SAM2 state class.
    if (type(session).__name__ != "Sam2VideoInferenceSession"
            or set(vars(session)) != {*_SESSION, "cache", "dtype", "inference_device",
                                     "inference_state_device", "video_storage_device", "store_output"}
            or set(vars(session.cache)) != {"_vision_features", "inference_device", "inference_state_device",
                                           "max_vision_features_cache_size", "cache_vision_features"}):
        raise ValueError("Unsupported Transformers EdgeTAM session or feature cache layout")
    return {"tracker": {key: getattr(tracker, key) for key in _TRACKER},
            "session": {key: getattr(session, key) for key in _SESSION},
            "dtype": str(session.dtype).removeprefix("torch."),
            "vision_features": session.cache._vision_features}


def restore_tracker(tracker, state):
    import torch

    bind_cuda_device(tracker.device)
    device = resolve_device(tracker.device)
    storage = device if _ENABLE_CUDA_GPU_STATE and device.type == "cuda" else "cpu"
    session_data = state["session"]
    session = configure_video_session(tracker.processor.init_video_session(
        inference_device=tracker.device, inference_state_device=storage,
        video_storage_device="cpu", processing_device="cpu", dtype=getattr(torch, state["dtype"]),
        max_vision_features_cache_size=session_data["max_vision_features_cache_size"],
    ), tracker.device)
    for key in _SESSION:
        setattr(session, key, session_data[key])
    session.cache._vision_features = state["vision_features"]
    for key in _TRACKER:
        setattr(tracker, key, state["tracker"][key])
    tracker.session = session
    # Do not call sync_dormant_objects here. This preserves the exact captured roster.
    if session.obj_ids != tracker.object_ids:
        raise ValueError("Checkpoint EdgeTAM object order is inconsistent")
    return tracker
