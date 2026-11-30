"""Read-only Qt application boundary for a completed or partial offline result."""
from bisect import bisect_right
from dataclasses import fields
import json
from math import isfinite
from pathlib import Path
from zipfile import BadZipFile

import cv2
import numpy as np

from components.game_data import BoardData, GameData
from components.registration.units import UnitRoster
from components.replay import ReplayInputs
from components.tracking.status import UnitTracking
from components.video_io import VideoSource
from .contracts import (command, FrameRef, MatchSnapshot, BoardSnapshot, CurrentSnapshot,
                        RosterSnapshot, RulesSnapshot, TrackingSnapshot, freeze)
from .geometry import GeometryQueries
from .offline import MANIFEST, video_identity
from .replay import Replay


class OfflineViewer:
    offline = True
    generation = 0

    def __init__(self, video, result):
        path = Path(result).resolve()
        self.root = path if path.is_dir() else path.parent
        manifest = json.loads((path / MANIFEST if path.is_dir() else path).read_text(encoding="utf-8"))
        if manifest.get("version") != 1 or not manifest.get("samples"):
            raise ValueError("Offline archive has no readable samples")
        if manifest["video"] != video_identity(video):
            raise ValueError("The source video does not match this offline archive")
        self.manifest = manifest
        self.history = (self.root / manifest["history"]).resolve()
        if not self.history.is_relative_to(self.root) or not self.history.is_file():
            raise ValueError("Offline history is missing or outside the archive")
        self.fps = manifest["fps"]
        self.duration = manifest["requested_seconds"]
        self.first = manifest["start_frame"]
        self.samples = manifest["samples"]
        self.times = tuple((row["frame"] - self.first) / self.fps for row in self.samples)
        if (self.times[0] != 0 or any(a >= b for a,b in zip(self.times,self.times[1:]))
                or any(row["second"] != i for i,row in enumerate(self.samples))):
            raise ValueError("Invalid offline sample sequence")

        self.data = GameData(board=BoardData(**manifest["board"]), units=UnitRoster.from_snapshot(manifest["roster"]))
        board = self.data.board
        board.source_to_plane = np.asarray(board.source_to_plane, dtype=float)
        board.image_to_plane = np.asarray(board.image_to_plane, dtype=float)
        self.data.rules.terrain = manifest["rules"]["terrain"]
        self.data.rules.track_facing = manifest["rules"]["facing_tracking_enabled"]
        roster = self.data.units
        self._roster = RosterSnapshot(types=freeze(roster.types), payload=freeze(roster.payload), source=roster.source,
                                      units=freeze(roster.units), bindings=freeze(roster.bindings), counters=freeze(roster.counters),
                                      next_ids=freeze({key: roster.next_unit_id(key) for key in roster.types}),
                                      registration_entries=roster.registration_entries)
        self._board = BoardSnapshot(**{f.name: freeze(getattr(board, f.name)) for f in fields(BoardSnapshot)})
        self._recovery = freeze(dict(active=False, busy=False, committing=False, candidate_generation=0,
                                     preview_revision=0, preview=None, review_unit_id=None, labels=(), note=""))
        self._revision = 0
        self._slot = None
        self._snapshot = self._snapshot_key = None
        self.closed = False
        self.source = VideoSource(video)
        try:
            if (not np.isclose(self.source.fps, self.fps, rtol=0, atol=1e-6)
                    or not 0 <= self.first <= self.samples[-1]["frame"] < self.source.frame_count):
                raise ValueError("Offline timeline and local source disagree")
            self._seek(0.0)
        except Exception:
            self.source.close()
            raise
        self.replay = Replay(self, capture=lambda: ReplayInputs(self.history, manifest["history_cutoff"],
                                                                 video=self.source.path))
        self.geometry = GeometryQueries(self)

    @property
    def offline_position(self):
        return self._requested

    def _seek(self, seconds):
        slot = bisect_right(self.times, seconds) - 1
        if slot != self._slot:
            entry = self.samples[slot]
            path = self.root / "samples" / f"{entry['second']:06d}.npz"
            try:
                with np.load(path, allow_pickle=False) as packed:
                    row = json.loads(packed["row"].tobytes().decode("utf-8"))
                    ids = row["ids"]
                    bits = packed["bits"]
                    shape = tuple(row["shape"])
                    if (shape != (len(ids), *self.data.board.homography["output_size"][::-1])
                            or len(set(ids)) != len(ids) or any(type(obj) is not int or obj < 1 for obj in ids)
                            or bits.dtype != np.uint8 or bits.size != (int(np.prod(shape)) + 7) // 8):
                        raise ValueError(f"Invalid offline masks in {path.name}")
                    masks = np.unpackbits(bits, count=int(np.prod(shape))).reshape(shape).astype(bool)
            except BadZipFile as error:
                raise ValueError(f"Cannot read offline sample {path.name}: damaged or truncated ZIP archive.") from error
            metadata = row["metadata"]
            if (metadata["frame_index"] != entry["frame"] or
                    metadata["calibration_version"] != self.data.board.calibration_version):
                raise ValueError(f"Offline frame/calibration mismatch in {path.name}")
            raw = self.source.read_frame(entry["frame"])
            homography = self.data.board.homography
            frame = cv2.warpPerspective(raw, np.asarray(homography["matrix"]), tuple(homography["output_size"]))
            current = self.data.current
            current.frame = current.prediction_frame = current.geometry_frame = frame
            current.prediction_metadata = metadata
            current.prediction = dict(object_ids=ids, masks=masks,
                                      trays={int(obj): tray for obj,tray in row["trays"].items()},
                                      unavailable_ids=row["unavailable_ids"], inactive_ids=row["inactive_ids"],
                                      geometry_metadata=metadata)
            self.data.tracking = {uid: UnitTracking(**state) for uid,state in row["tracking"].items()}
            self.data.rules.fronts = {int(obj): state for obj,state in row["fronts"].items()}
            self._slot, self._raw = slot, raw
            current.view_revision += 1
            current.geometry_revision += 1
        self._requested = seconds

    @command
    def seek(self, seconds):
        if self.closed or self.replay.active:
            raise ValueError("Return to the offline timeline before seeking")
        if not isfinite(seconds) or not 0 <= seconds <= self.duration:
            raise ValueError("Time is outside the requested offline interval")
        self._seek(seconds)

    def snapshot(self):
        current = self.data.current
        key = (current.view_revision, self._requested, self.replay.active, self.closed)
        if key == self._snapshot_key:
            return self._snapshot
        self._snapshot_key = key
        self._revision += 1
        metadata = current.prediction_metadata
        ref = FrameRef(self.generation, metadata["frame_index"], metadata["timestamp_seconds"],
                       tuple(self.data.board.source_size), metadata["calibration_version"])
        note = f"Observation {self.times[self._slot]:.2f}s after registration (source frame {ref.frame_index})"
        if self.manifest["status"] != "complete" and self._requested > self.samples[-1]["second"]:
            note += " · Requested time has not been processed"
        self._snapshot = MatchSnapshot(
            revision=self._revision, stage="playback", mode="replay" if self.replay.active else "live",
            source_ref=ref, source_image=freeze(self._raw), observation_ref=ref, board=self._board,
            current=CurrentSnapshot(**{f.name: freeze(getattr(current, f.name)) for f in fields(CurrentSnapshot)}),
            units=self._roster, rules=RulesSnapshot(freeze(self.data.rules.fronts), freeze(self.data.rules.terrain),
                                                   self.data.rules.track_facing),
            tracking=freeze({uid: TrackingSnapshot(**{f.name: freeze(getattr(state, f.name))
                                                      for f in fields(TrackingSnapshot)})
                             for uid,state in self.data.tracking.items()}),
            reference_folder=self.root, fps=self.fps, end_index=self.samples[-1]["frame"],
            playing=False, pending_play=False, closed=self.closed, registration_locked=True,
            startup_ready=True, model_failed=False, model_loaded=False, tracker_name="edgetam",
            tracker_initialized=False, facing_error=None, load_progress=None, inference_fps=1,
            history_warning=None, tray_status="ON" if current.prediction["trays"] else "NO FIT",
            note=note, registration_prompts=(), recovery=self._recovery)
        return self._snapshot

    def tick(self, now=None):
        if not self.closed and (self.replay.poll() | self.geometry.tick()):
            self._snapshot_key = None

    def close(self):
        if not self.closed:
            self.closed = True
            self.replay.close()
            self.geometry.close()
            self.source.close()
