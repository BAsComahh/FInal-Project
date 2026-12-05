"""Read local video frames and timestamps independently of model inference."""

import json
import math
from numbers import Real
from pathlib import Path

import cv2


class VideoSource:
    def __init__(self, path):
        self.path = Path(path).resolve()
        self.metadata_path = self.path
        if not self.path.is_file():
            raise FileNotFoundError(f"Video not found: {self.path}")
        self.capture = cv2.VideoCapture(str(self.path))
        self.fps = self.capture.get(cv2.CAP_PROP_FPS)
        frame_count = self.capture.get(cv2.CAP_PROP_FRAME_COUNT)
        if (not self.capture.isOpened() or not math.isfinite(self.fps) or self.fps <= 0
                or not math.isfinite(frame_count) or frame_count < 1):
            self.close()
            raise ValueError(f"Cannot read video timeline: {self.path}")
        self.frame_count = int(frame_count)
        self.duration = self.frame_count / self.fps
        self.frame_index = -1
        self.frame = None
        self._cursor_synced = False
        self.provenance = {}
        sidecar = self.path.with_suffix(".source.json")
        if sidecar.is_file():
            try:
                payload = json.loads(sidecar.read_text(encoding="utf-8"))
                if isinstance(payload, dict):
                    self.provenance = payload
            except (OSError, ValueError):
                pass

    @property
    def image_size(self):
        return (int(self.capture.get(cv2.CAP_PROP_FRAME_WIDTH)), int(self.capture.get(cv2.CAP_PROP_FRAME_HEIGHT)))

    def read_at(self, seconds):
        if isinstance(seconds, bool) or not isinstance(seconds, Real) or not math.isfinite(seconds) or not 0 <= seconds < self.duration:
            raise ValueError(f"Video time must be in [0, {self.duration:g}) seconds")
        return self.read_frame(min(self.frame_count - 1, int(seconds * self.fps)))

    def read_frame(self, index):
        index = min(self.frame_count - 1, max(0, int(index)))
        if index == self.frame_index:
            return self.frame

        next_index = self.frame_index + 1
        relative = self._cursor_synced and next_index <= index < next_index + self.fps
        # A failed decoder operation may advance its cursor without publishing a frame.
        self._cursor_synced = False
        if relative:
            for _ in range(index - next_index):
                if not self.capture.grab():
                    raise ValueError(f"Cannot skip to video frame {index}")
        elif (not self.capture.set(cv2.CAP_PROP_POS_FRAMES, index)
              or self.capture.get(cv2.CAP_PROP_POS_FRAMES) != index):
            raise ValueError(f"Cannot seek to video frame {index}")
        success, frame = self.capture.read()
        if not success or frame is None:
            raise ValueError(f"Cannot decode video frame {index}")
        if self.capture.get(cv2.CAP_PROP_POS_FRAMES) != index + 1:
            raise ValueError(f"Video decoder did not advance past frame {index}")
        self.frame_index = index
        self.frame = frame
        self._cursor_synced = True
        return frame

    def metadata(self):
        result = {"type": "video", "video": str(self.metadata_path), "frame_index": self.frame_index,
                  "timestamp_seconds": self.frame_index / self.fps if self.frame_index >= 0 else None, "fps": self.fps}
        offset = self.provenance.get("source_start_seconds")
        if result["timestamp_seconds"] is not None and isinstance(offset, (int, float)) and math.isfinite(offset):
            result["source_timestamp_seconds"] = offset + result["timestamp_seconds"]
        if "source_url" in self.provenance:
            result["source_url"] = self.provenance["source_url"]
        return result

    def close(self):
        self.capture.release()
