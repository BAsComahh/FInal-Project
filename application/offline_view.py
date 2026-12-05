"""Read-only Qt application boundary for a completed or partial offline result."""
from bisect import bisect_right
from dataclasses import fields
import json
from math import floor, isfinite
from numbers import Real
from pathlib import Path
import time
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
    speeds = (0.5, 1.0, 1.5, 2.0, 4.0)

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
        grid = manifest.get("source_grid", {"start_frame": self.first, "second_offset": 0})
        self._grid_start, self._grid_offset = grid["start_frame"], grid["second_offset"]
        self.samples = manifest["samples"]
        self.sample_frames = tuple(row["frame"] for row in self.samples)
        if (self._grid_frame(0) != self.first or self.sample_frames[0] != self.first
                or any(type(index) is not int for index in self.sample_frames)
                or any(a >= b for a, b in zip(self.sample_frames, self.sample_frames[1:]))
                or any(row["second"] != i for i, row in enumerate(self.samples))):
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
        self._video_frame_index = None
        self._playing = False
        self._speed = 1.0
        self._last_tick = None
        self._playback_error = ""
        self._snapshot = self._snapshot_key = None
        self.closed = False
        self.source = VideoSource(video)
        try:
            if (not np.isclose(self.source.fps, self.fps, rtol=0, atol=1e-6)
                    or not 0 <= self.first <= self.samples[-1]["frame"] < self.source.frame_count):
                raise ValueError("Offline timeline and local source disagree")
            self._playback_end = min(self.duration, (self.source.frame_count - self._grid_start) / self.fps
                                     - self._grid_offset)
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

    @property
    def playing(self):
        return self._playing

    @property
    def speed(self):
        return self._speed

    def _rectify(self, raw):
        homography = self._board.homography
        return cv2.warpPerspective(raw, np.asarray(homography["matrix"]), homography["output_size"])

    def _grid_frame(self, seconds):
        return self._grid_start + floor((self._grid_offset + seconds) * self.fps)

    def _seek(self, seconds):
        current = self.data.current
        video_index = min(self._grid_frame(seconds), self.source.frame_count - 1)
        slot = bisect_right(self.sample_frames, video_index) - 1
        observation_index = self.sample_frames[slot]
        # Read a crossed observation before the display frame so forward playback
        # can continue with the same decoder cursor.
        observation_raw = None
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
            if (metadata["frame_index"] != observation_index or
                    metadata["calibration_version"] != self.data.board.calibration_version):
                raise ValueError(f"Offline frame/calibration mismatch in {path.name}")
            prediction = dict(object_ids=ids, masks=masks,
                              trays={int(obj): tray for obj, tray in row["trays"].items()},
                              unavailable_ids=row["unavailable_ids"], inactive_ids=row["inactive_ids"],
                              geometry_metadata=metadata)
            tracking = {uid: UnitTracking(**state) for uid, state in row["tracking"].items()}
            fronts = {int(obj): state for obj, state in row["fronts"].items()}
            if observation_index == self._video_frame_index:
                observation_frame = current.frame
            else:
                observation_raw = self.source.read_frame(observation_index)
                observation_frame = self._rectify(observation_raw)

        if video_index != self._video_frame_index:
            if observation_raw is not None and observation_index == video_index:
                raw, frame = observation_raw, observation_frame
            else:
                raw = self.source.read_frame(video_index)
                frame = self._rectify(raw)
            self._video_frame_index, self._raw = video_index, raw
            current.frame = frame

        if slot != self._slot:
            current.prediction_frame = current.geometry_frame = observation_frame
            current.prediction_metadata = metadata
            current.prediction = prediction
            self.data.tracking = tracking
            self.data.rules.fronts = fronts
            self._slot = slot
            current.view_revision += 1
            current.geometry_revision += 1
        self._requested = seconds
        self._playback_error = ""

    def _require_timeline(self):
        if self.closed:
            raise ValueError("Match is closed.")
        if self.replay.active:
            raise ValueError("Return to the offline timeline before using playback controls.")

    def _set_playing(self, playing):
        self._playing = playing
        self._last_tick = None

    @command
    def play(self, *, restart_at_end=True):
        self._require_timeline()
        if self._requested >= self._playback_end:
            if not restart_at_end:
                return
            self._seek(0.0)
        self._set_playing(True)

    @command
    def pause(self):
        self._require_timeline()
        self._set_playing(False)

    @command
    def toggle_playback(self):
        return self.pause() if self.playing else self.play()

    @command
    def set_speed(self, speed):
        self._require_timeline()
        if isinstance(speed, bool) or not isinstance(speed, Real) or speed not in self.speeds:
            raise ValueError("Select one of the available playback speeds.")
        self._speed = float(speed)
        self._last_tick = None

    @command
    def step(self, delta_seconds):
        self._require_timeline()
        if not isfinite(delta_seconds):
            raise ValueError("Time step must be finite.")
        return self.seek(min(max(0.0, self._requested + delta_seconds), self.duration))

    @command
    def seek(self, seconds):
        self._require_timeline()
        if not isfinite(seconds) or not 0 <= seconds <= self.duration:
            raise ValueError("Time is outside the requested offline interval")
        self._seek(seconds)
        self._last_tick = None

    def snapshot(self):
        current = self.data.current
        key = (current.view_revision, self._video_frame_index, self._requested, self._playing,
               self._speed, self.replay.active, self.closed, self._playback_error)
        if key == self._snapshot_key:
            return self._snapshot
        self._snapshot_key = key
        self._revision += 1
        metadata = current.prediction_metadata
        source_ref = FrameRef(self.generation, self._video_frame_index, self._video_frame_index / self.fps,
                              self._board.source_size, self._board.calibration_version)
        observation_ref = FrameRef(self.generation, metadata["frame_index"], metadata["timestamp_seconds"],
                                   self._board.source_size, metadata["calibration_version"])
        video_time = (self._video_frame_index - self.first) / self.fps
        observation_time = (observation_ref.frame_index - self.first) / self.fps
        note = (f"Video {video_time:.2f}s (frame {source_ref.frame_index}) · "
                f"1 Hz observation {observation_time:.2f}s (frame {observation_ref.frame_index})")
        if self.manifest["status"] != "complete" and self._requested > self.samples[-1]["second"]:
            note += " · Requested time has not been processed"
        if self._playback_error:
            note += f" · {self._playback_error}"
        self._snapshot = MatchSnapshot(
            revision=self._revision, stage="playback", mode="replay" if self.replay.active else "live",
            source_ref=source_ref, source_image=freeze(self._raw), observation_ref=observation_ref, board=self._board,
            current=CurrentSnapshot(**{f.name: freeze(getattr(current, f.name)) for f in fields(CurrentSnapshot)}),
            units=self._roster, rules=RulesSnapshot(freeze(self.data.rules.fronts), freeze(self.data.rules.terrain),
                                                   self.data.rules.track_facing),
            tracking=freeze({uid: TrackingSnapshot(**{f.name: freeze(getattr(state, f.name))
                                                      for f in fields(TrackingSnapshot)})
                             for uid,state in self.data.tracking.items()}),
            reference_folder=self.root, fps=self.fps,
            end_index=min(self._grid_frame(self.duration), self.source.frame_count - 1),
            playing=self._playing, pending_play=False, closed=self.closed, registration_locked=True,
            startup_ready=True, model_failed=False, model_loaded=False, tracker_name="edgetam",
            tracker_initialized=False, facing_error=None, load_progress=None, inference_fps=1,
            history_warning=None, tray_status="ON" if current.prediction["trays"] else "NO FIT",
            note=note, registration_prompts=(), recovery=self._recovery)
        return self._snapshot

    def tick(self, now=None):
        if self.closed:
            return
        if self.replay.active:
            self._set_playing(False)
        elif self.playing:
            now = time.monotonic() if now is None else now
            previous, self._last_tick = self._last_tick, now
            if self._requested >= self._playback_end:
                self._set_playing(False)
            elif previous is not None:
                dt = min(max(0.0, now - previous), 0.25)
                try:
                    self._seek(min(self._requested + dt * self.speed, self._playback_end))
                except (ValueError, OSError, cv2.error) as error:
                    self._set_playing(False)
                    self._playback_error = str(error)
                if self._requested >= self._playback_end:
                    self._set_playing(False)
        if self.replay.poll() | self.geometry.tick():
            self._snapshot_key = None

    def close(self):
        if not self.closed:
            self.closed = True
            self._set_playing(False)
            self.replay.close()
            self.geometry.close()
            self.source.close()
