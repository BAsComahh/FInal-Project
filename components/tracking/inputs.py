"""Input checks shared by the EdgeTAM and Cutie adapters."""

from numbers import Integral

import numpy as np


def validate_frame_bgr(frame, backend):
    if (not isinstance(frame, np.ndarray) or frame.dtype != np.uint8
            or frame.ndim != 3 or frame.shape[2] != 3 or min(frame.shape[:2]) < 1):
        raise ValueError(f"{backend} expects a nonempty uint8 BGR frame with shape (H, W, 3)")


def source_index(value, default):
    value = default if value is None else value
    if isinstance(value, (bool, np.bool_)) or not isinstance(value, Integral) or value < 0:
        raise ValueError("source_frame must be a nonnegative integer")
    return int(value)
