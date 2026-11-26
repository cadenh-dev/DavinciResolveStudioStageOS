"""Scene validation and deterministic compilation for StageOS.

The public dataclasses and ``SceneError`` are defined here before any solver is
loaded.  Solver imports inside :func:`compile_scene` are function-local so
clients may import the solvers directly without creating an import cycle.
"""

from __future__ import annotations

import copy
import json
import math
import os
import wave
from array import array
from dataclasses import dataclass, replace
from fractions import Fraction
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from jsonschema import Draft202012Validator


class SceneError(ValueError):
    """Raised for invalid scenes, parse failures, and asset failures."""


@dataclass(frozen=True)
class Point:
    x: float
    y: float


@dataclass(frozen=True)
class Rect:
    x: float
    y: float
    width: float
    height: float


@dataclass(frozen=True)
class FilterState:
    mode: str
    rect: Rect
    strength: float


@dataclass(frozen=True)
class WindowState:
    id: str
    rect: Rect
    opacity: float
    z: int
    text: str
    scroll_line: int
    highlight_line: int | None
    selection: tuple[int, int] | None
    filters: tuple[FilterState, ...]
    message_count: int
    speaking: tuple[tuple[str, float], ...]


@dataclass(frozen=True)
class CursorState:
    position: Point
    visible: bool = False
    mode: str = "pointer"
    angle: float = 0.0
    down: bool = False
    scale: float = 1.0


@dataclass(frozen=True)
class CameraState:
    center: Point
    zoom: float
    focus_weights: tuple[tuple[str, float], ...] = ()
    vignette: float = 0.0
    lens_blur: float = 0.0


@dataclass(frozen=True)
class SfxEvent:
    frame: int
    kind: str
    target_window_id: str | None = None


@dataclass(frozen=True)
class ActionTiming:
    index: int
    action: str
    target_window_id: str | None
    requested_start: int
    start: int
    end: int  # exclusive
    status: str  # scheduled, queued, preempted, dropped


@dataclass(frozen=True)
class FrameState:
    frame: int
    windows: tuple[WindowState, ...]
    cursor: CursorState
    camera: CameraState


@dataclass(frozen=True)
class CompiledScene:
    scene: dict
    fps: Fraction
    frames: tuple[FrameState, ...]
    actions: tuple[ActionTiming, ...]
    sfx: tuple[SfxEvent, ...]
    asset_paths: tuple[Path, ...]

    def summary(self) -> dict:
        counts = {
            "click_down": 0,
            "click_up": 0,
            "drag_start": 0,
            "keystroke": 0,
            "window_open": 0,
        }
        for event in self.sfx:
            counts[event.kind] = counts.get(event.kind, 0) + 1
        collisions = sum(
            1 for timing in self.actions if timing.status in ("queued", "preempted", "dropped")
        )
        return {
            "project_name": self.scene["project_name"],
            "duration_frames": self.scene["duration_frames"],
            "fps": str(self.fps),
            "window_count": len(self.scene["windows"]),
            "actions": [
                {
                    "index": timing.index,
                    "action": timing.action,
                    "target_window_id": timing.target_window_id,
                    "requested_start": timing.requested_start,
                    "start": timing.start,
                    "end": timing.end,
                    "status": timing.status,
                }
                for timing in self.actions
            ],
            "collisions_fixed": collisions,
            "sfx_counts": counts,
        }


# ---------------------------------------------------------------------------
# Loading and validation


_SCHEMA_CACHE: dict | None = None


def _scene_schema() -> dict:
    global _SCHEMA_CACHE
    if _SCHEMA_CACHE is None:
        import importlib.resources

        raw = (
            importlib.resources.files("schema")
            .joinpath("scene.schema.json")
            .read_text(encoding="utf-8")
        )
        _SCHEMA_CACHE = json.loads(raw)
    return _SCHEMA_CACHE


def _no_duplicate_keys(pairs: Iterable[tuple[str, Any]]) -> dict:
    result: dict = {}
    for key, value in pairs:
        if key in result:
            raise SceneError(f"Duplicate JSON key: {key!r}")
        result[key] = value
    return result


def _reject_constant(value: str) -> None:
    raise SceneError(f"Invalid JSON constant: {value}")


def load_scene(path: str | Path) -> dict:
    """Load a scene JSON file, rejecting duplicate keys and non-finite constants."""

    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise SceneError(f"Unable to read scene {path}: {exc}") from exc
    try:
        scene = json.loads(
            text,
            object_pairs_hook=_no_duplicate_keys,
            parse_constant=_reject_constant,
        )
    except SceneError:
        raise
    except (json.JSONDecodeError, TypeError, ValueError) as exc:
        raise SceneError(f"Unable to parse scene {path}: {exc}") from exc
    validate_scene(scene)
    return scene


def _reject_nonfinite(value: Any, path: str = "$") -> None:
    if isinstance(value, float):
        if not math.isfinite(value):
            raise SceneError(f"Non-finite number at {path}")
    elif isinstance(value, dict):
        for key, item in value.items():
            _reject_nonfinite(item, f"{path}.{key}" if isinstance(key, str) else f"{path}[{key!r}]")
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _reject_nonfinite(item, f"{path}[{index}]")


def _fps_fraction(desktop: Mapping[str, Any]) -> Fraction:
    raw = desktop["fps"]
    try:
        fps = Fraction(raw) if not isinstance(raw, int) else Fraction(raw, 1)
    except (ZeroDivisionError, ValueError, TypeError) as exc:
        raise SceneError(f"Invalid fps: {raw!r}") from exc
    if not (1 <= fps <= 240):
        raise SceneError(f"fps must be between 1 and 240, got {fps}")
    return fps


def _require_frame_bounds(frame: int, duration: int, label: str) -> None:
    if frame < 0 or frame >= duration:
        raise SceneError(f"{label} frame {frame} is outside scene bounds 0..{duration - 1}")


def validate_scene(scene: dict) -> None:
    """Validate a scene against the JSON Schema plus cross-field rules."""

    if not isinstance(scene, dict):
        raise SceneError("Scene must be a JSON object")
    _reject_nonfinite(scene)

    validator = Draft202012Validator(_scene_schema())
    errors = sorted(
        validator.iter_errors(scene),
        key=lambda error: (list(error.absolute_path), error.message),
    )
    if errors:
        error = errors[0]
        path = "$"
        for part in error.absolute_path:
            path += f"[{part!r}]" if isinstance(part, str) else f"[{part}]"
        raise SceneError(f"Scene schema violation at {path}: {error.message}")

    duration = scene["duration_frames"]
    if duration < 1:
        raise SceneError("Scene duration must be nonzero")
    _fps_fraction(scene["desktop"])

    windows = scene["windows"]
    window_by_id: dict[str, dict] = {}
    for index, window in enumerate(windows):
        window_id = window["id"]
        if window_id in window_by_id:
            raise SceneError(f"Duplicate window id: {window_id!r}")
        window_by_id[window_id] = window

        start = window["start_frame"]
        if start >= duration:
            raise SceneError(f"Window {window_id!r} starts outside scene bounds")
        end = window.get("end_frame", duration)
        if end > duration:
            raise SceneError(f"Window {window_id!r} ends outside scene bounds")
        if end <= start:
            raise SceneError(f"Window {window_id!r} has a backwards or empty range")
        for transition_key in ("entrance", "exit"):
            transition = window.get(transition_key)
            if transition is not None and transition.get("duration_frames", 12) < 1:
                raise SceneError(f"Window {window_id!r} has an invalid {transition_key} duration")

        payload = window.get("payload") or {}
        kind = window["type"]
        if kind == "media":
            in_frame = payload.get("in_frame", 0)
            out_frame = payload.get("out_frame")
            if out_frame is not None and out_frame <= in_frame:
                raise SceneError(f"Window {window_id!r} has an invalid media trim")
        elif kind == "recording":
            in_frame = payload.get("in_frame", 0)
            out_frame = payload.get("out_frame")
            if out_frame is not None and out_frame <= in_frame:
                raise SceneError(f"Window {window_id!r} has an invalid recording trim")
        elif kind == "code":
            text = payload.get("text", "")
            line_count = text.count("\n") + 1
            for cue_name in ("highlight", "scroll"):
                frames = [cue["frame"] for cue in payload.get(cue_name, [])]
                if any(a >= b for a, b in zip(frames, frames[1:])):
                    raise SceneError(
                        f"Window {window_id!r} has unsorted or duplicate {cue_name} frames"
                    )
                for cue in payload.get(cue_name, []):
                    _require_frame_bounds(
                        cue["frame"], duration, f"Window {window_id!r} {cue_name}"
                    )
                    if cue["line"] > line_count:
                        raise SceneError(
                            f"Window {window_id!r} {cue_name} line {cue['line']} "
                            f"is outside the {line_count}-line document"
                        )
        elif kind == "chat":
            messages = payload.get("messages", [])
            frames = [message["frame"] for message in messages]
            if any(a > b for a, b in zip(frames, frames[1:])):
                raise SceneError(f"Window {window_id!r} has unsorted chat messages")
            for message in messages:
                _require_frame_bounds(message["frame"], duration, f"Window {window_id!r} chat")
        elif kind == "voice_call":
            participants = payload.get("participants", [])
            seen: set[str] = set()
            for participant in participants:
                participant_id = participant["id"]
                if participant_id in seen:
                    raise SceneError(f"Duplicate participant id: {participant_id!r}")
                seen.add(participant_id)
                samples = participant.get("amplitude", [])
                sample_frames = [sample["frame"] for sample in samples]
                if any(a >= b for a, b in zip(sample_frames, sample_frames[1:])):
                    raise SceneError(
                        f"Participant {participant_id!r} has unsorted or duplicate amplitude frames"
                    )
                for sample in samples:
                    _require_frame_bounds(
                        sample["frame"], duration, f"Participant {participant_id!r} amplitude"
                    )

    actions = scene["cursor_actions"]
    for index, action in enumerate(actions):
        start = action["start_frame"]
        if start + action["duration_frames"] > 2147483647:
            raise SceneError(f"Cursor action {index} uses unsafe frame arithmetic")
        target_id = action.get("target_window_id")
        if target_id is not None:
            if target_id not in window_by_id:
                raise SceneError(f"Cursor action {index} references unknown window {target_id!r}")
            target = window_by_id[target_id]
            if target["start_frame"] > start:
                raise SceneError(
                    f"Cursor action {index} targets window {target_id!r} before it opens"
                )
            if action["action"] in ("type", "erase", "select_text") and target["type"] not in (
                "note",
                "code",
            ):
                raise SceneError(
                    f"Cursor action {index} edits unsupported window type {target['type']!r}"
                )
        if action["action"] == "select_text":
            params = action["params"]
            if params["start"] > params["end"]:
                raise SceneError(f"Cursor action {index} has a reversed selection")

    previous_end = 0
    for index, cue in enumerate(sorted(scene["camera"], key=lambda item: item["start_frame"])):
        start = cue["start_frame"]
        end = cue["end_frame"]
        if start >= end:
            raise SceneError(f"Camera cue {index} has an empty or backwards range")
        if end > duration:
            raise SceneError(f"Camera cue {index} ends outside scene bounds")
        if start < previous_end:
            raise SceneError(f"Camera cue {index} overlaps the previous cue")
        previous_end = end
        target_id = cue.get("target_window_id")
        if target_id is not None and target_id not in window_by_id:
            raise SceneError(f"Camera cue {index} references unknown window {target_id!r}")
        if cue["mode"] == "push_in":
            if window_by_id[target_id]["start_frame"] > start:
                raise SceneError(
                    f"Camera cue {index} targets window {target_id!r} before it opens"
                )
        dof_target = cue.get("dof_target_window_id")
        if dof_target is not None and dof_target not in window_by_id:
            raise SceneError(f"Camera cue {index} references unknown DOF window {dof_target!r}")


# ---------------------------------------------------------------------------
# Asset resolution


def _resolve_asset(raw: str | Path, asset_root: str | Path) -> Path:
    path = Path(raw)
    if not path.is_absolute():
        path = Path(asset_root) / path
    return Path(os.path.abspath(path))


def _asset_fields(scene: dict) -> Iterable[tuple[dict, str]]:
    wallpaper = scene["desktop"].get("wallpaper", {})
    if wallpaper.get("type") in ("image", "video"):
        yield wallpaper, "path"
    for window in scene["windows"]:
        payload = window.get("payload") or {}
        kind = window["type"]
        if kind == "media":
            yield payload, "path"
        elif kind == "voice_call":
            for participant in payload.get("participants", []):
                if participant.get("avatar_path"):
                    yield participant, "avatar_path"
                if participant.get("audio_path"):
                    yield participant, "audio_path"
        elif kind == "recording":
            yield payload, "video_path"
            yield payload, "log_path"


def _resolve_assets(scene: dict, asset_root: str | Path) -> tuple[Path, ...]:
    resolved: dict[str, Path] = {}
    for entry, key in _asset_fields(scene):
        path = _resolve_asset(entry[key], asset_root)
        if not path.is_file():
            raise SceneError(f"Asset not found: {path}")
        entry[key] = str(path)
        resolved[str(path)] = path
    return tuple(resolved[key] for key in sorted(resolved))


# ---------------------------------------------------------------------------
# Window presentation


def _clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return low if value < low else high if value > high else value


def _lerp(start: float, end: float, t: float) -> float:
    return start + (end - start) * t


def _progress(start: int, duration: int, frame: int) -> float:
    if duration <= 1:
        return 1.0
    t = _clamp((frame - start) / (duration - 1))
    return t * t * (3.0 - 2.0 * t)


def _clip_point(point: Point, rect: Rect) -> Point:
    x = min(max(point.x, rect.x), rect.x + rect.width)
    y = min(max(point.y, rect.y), rect.y + rect.height)
    return Point(x, y)


def _transition_transform(
    spec: Mapping[str, Any], departure: float, rect: Rect, desktop: Mapping[str, Any]
) -> tuple[float, float, float, float]:
    """Return (scale, center dx, center dy, opacity) for a transition state."""

    kind = spec.get("type", "none")
    d = _clamp(departure)
    if kind == "none":
        return (1.0, 0.0, 0.0, 1.0)
    if kind == "pop":
        return (1.0 - 0.14 * d, 0.0, 0.0, 1.0 - d)
    if kind == "fade":
        return (1.0, 0.0, 0.0, 1.0 - d)
    if kind == "drag_in":
        dx, dy = _edge_offset(spec, d, rect, desktop)
        return (1.0, dx, dy, 1.0 - d)
    if kind == "push":
        dx, dy = _edge_offset(spec, d, rect, desktop)
        return (1.0, dx, dy, 1.0)
    if kind == "drag_out":
        dx, dy = _edge_offset(spec, d, rect, desktop)
        return (1.0, dx, dy, 1.0 - d)
    if kind == "close_button":
        target = _clip_point(Point(rect.x + 18.0, rect.y + 16.0), rect)
        center = Point(rect.x + rect.width / 2.0, rect.y + rect.height / 2.0)
        return (
            max(0.0, 1.0 - d),
            (target.x - center.x) * d,
            (target.y - center.y) * d,
            1.0 - d,
        )
    if kind == "minimize_dock":
        target = Point(float(desktop["width"]) / 2.0, 0.95 * float(desktop["height"]))
        center = Point(rect.x + rect.width / 2.0, rect.y + rect.height / 2.0)
        return (
            1.0 - 0.92 * d,
            (target.x - center.x) * d,
            (target.y - center.y) * d,
            1.0 - d,
        )
    return (1.0, 0.0, 0.0, 1.0)


def _edge_offset(
    spec: Mapping[str, Any], departure: float, rect: Rect, desktop: Mapping[str, Any]
) -> tuple[float, float]:
    direction = spec.get("direction", "right")
    if direction == "right":
        return ((float(desktop["width"]) - rect.x) * departure, 0.0)
    if direction == "left":
        return ((-rect.width - rect.x) * departure, 0.0)
    if direction == "top":
        return (0.0, (-rect.height - rect.y) * departure)
    return (0.0, (float(desktop["height"]) - rect.y) * departure)


def _hard_end(window: "_WindowRuntime") -> int:
    end = window.end
    if window.closed_at is not None and window.close_transition is not None:
        end = min(end, window.closed_at + int(window.close_transition.get("duration_frames", 12)))
    return end


def _present(
    window: "_WindowRuntime", frame: int, desktop: Mapping[str, Any]
) -> tuple[Rect, float]:
    if frame < window.start or frame >= _hard_end(window):
        return window.rect, 0.0

    transforms: list[tuple[Mapping[str, Any], float]] = []
    available = max(1, window.end - window.start)
    if window.entrance is not None:
        duration = min(int(window.entrance.get("duration_frames", 12)), available)
        if frame < window.start + duration:
            transforms.append(
                (window.entrance, 1.0 - _progress(window.start, duration, frame))
            )
    if window.exit is not None:
        duration = min(int(window.exit.get("duration_frames", 12)), available)
        exit_start = max(window.start, window.end - duration)
        if frame >= exit_start:
            transforms.append((window.exit, _progress(exit_start, duration, frame)))
    if window.closed_at is not None and window.close_transition is not None:
        duration = int(window.close_transition.get("duration_frames", 12))
        if frame >= window.closed_at:
            transforms.append(
                (window.close_transition, _progress(window.closed_at, duration, frame))
            )

    scale = 1.0
    opacity = 1.0
    cx = window.rect.x + window.rect.width / 2.0
    cy = window.rect.y + window.rect.height / 2.0
    for spec, departure in transforms:
        part_scale, dx, dy, part_opacity = _transition_transform(spec, departure, window.rect, desktop)
        scale *= part_scale
        cx += dx
        cy += dy
        opacity *= part_opacity
    width = window.rect.width * scale
    height = window.rect.height * scale
    return Rect(cx - width / 2.0, cy - height / 2.0, width, height), _clamp(opacity)


def _visible(window: "_WindowRuntime", frame: int, desktop: Mapping[str, Any]) -> bool:
    if frame < window.start or frame >= _hard_end(window):
        return False
    _, opacity = _present(window, frame, desktop)
    return opacity > 1e-9


class _WindowRuntime:
    def __init__(
        self,
        spec: dict,
        index: int,
        duration: int,
        fps: Fraction,
        asset_root: str | Path,
    ) -> None:
        self.spec = spec
        self.index = index
        self.id: str = spec["id"]
        self.kind: str = spec["type"]
        self.rect = Rect(
            float(spec["rect"]["x"]),
            float(spec["rect"]["y"]),
            float(spec["rect"]["width"]),
            float(spec["rect"]["height"]),
        )
        self.start = int(spec["start_frame"])
        self.end = int(spec.get("end_frame", duration))
        self.entrance = spec.get("entrance")
        self.exit = spec.get("exit")
        self.z = index + 1
        self.closed_at: int | None = None
        self.close_transition: dict | None = None
        self.duration = duration
        self.fps = fps
        self.asset_root = asset_root
        self.payload: dict = spec.get("payload") or {}

        self.text = ""
        self.line_count = 1
        self.scroll_line = 1
        self.highlight_line: int | None = None
        if self.kind == "code":
            self.text = self.payload.get("text", "")
            self.line_count = self.text.count("\n") + 1
        elif self.kind == "note":
            self.text = self.payload.get("text", "")
        self.selection: tuple[int, int] | None = None
        self.filters: list[FilterState] = []
        self.message_count = 0
        self.speaking: tuple[tuple[str, float], ...] = ()
        self._amplitude_cache: dict[str, list[float]] = {}

    # -- cues ---------------------------------------------------------------

    def apply_cues(self, frame: int) -> None:
        if self.kind == "code":
            for cue in self.payload.get("highlight", []):
                if cue["frame"] <= frame:
                    self.highlight_line = cue["line"]
            for cue in self.payload.get("scroll", []):
                if cue["frame"] <= frame:
                    self.scroll_line = cue["line"]
        elif self.kind == "chat":
            self.message_count = sum(
                1 for message in self.payload.get("messages", []) if message["frame"] <= frame
            )
        elif self.kind == "voice_call":
            self.speaking = tuple(
                (participant["id"], self._level(participant, frame))
                for participant in self.payload.get("participants", [])
            )

    def _level(self, participant: Mapping[str, Any], frame: int) -> float:
        if "amplitude" in participant:
            samples = participant["amplitude"]
            if not samples:
                return 0.0
            if frame < samples[0]["frame"]:
                return 0.0
            if frame >= samples[-1]["frame"]:
                return float(samples[-1]["level"])
            for left, right in zip(samples, samples[1:]):
                if left["frame"] <= frame <= right["frame"]:
                    if right["frame"] == left["frame"]:
                        return float(right["level"])
                    t = (frame - left["frame"]) / (right["frame"] - left["frame"])
                    return float(left["level"]) + (float(right["level"]) - float(left["level"])) * t
            return float(samples[-1]["level"])
        if participant.get("audio_path"):
            return self._audio_level(participant, frame)
        return 0.0

    def _audio_level(self, participant: Mapping[str, Any], frame: int) -> float:
        if frame < self.start:
            return 0.0
        participant_id = participant["id"]
        series = self._amplitude_cache.get(participant_id)
        if series is None:
            series = self._derive_audio_levels(participant)
            self._amplitude_cache[participant_id] = series
        return series[frame] if 0 <= frame < len(series) else 0.0

    def _derive_audio_levels(self, participant: Mapping[str, Any]) -> list[float]:
        path = _resolve_asset(participant["audio_path"], self.asset_root)
        try:
            with wave.open(str(path), "rb") as handle:
                channels = handle.getnchannels()
                sample_width = handle.getsampwidth()
                sample_rate = handle.getframerate()
                frame_count = handle.getnframes()
                raw = handle.readframes(frame_count)
        except (OSError, wave.Error) as exc:
            raise SceneError(f"Unable to read audio {path}: {exc}") from exc
        if sample_width != 2:
            raise SceneError(f"Audio {path} is not 16-bit PCM")
        samples = array("h")
        samples.frombytes(raw)
        levels = [0.0] * self.duration
        if frame_count == 0 or channels < 1:
            return levels
        fps = self.fps
        for scene_frame in range(self.start, self.duration):
            start_index = int(Fraction((scene_frame - self.start) * sample_rate, 1) / fps)
            end_index = int(Fraction((scene_frame - self.start + 1) * sample_rate, 1) / fps)
            start_index = min(start_index, frame_count)
            end_index = min(max(end_index, start_index), frame_count)
            if start_index >= frame_count:
                break
            offset = start_index * channels
            count = (end_index - start_index) * channels
            if count <= 0:
                continue
            total = 0
            for value in samples[offset : offset + count]:
                total += value * value
            levels[scene_frame] = min(1.0, math.sqrt(total / count) / 32768.0)
        return levels


# ---------------------------------------------------------------------------
# Simulation helpers


def _round_half_up(value: Fraction) -> int:
    return (value.numerator * 2 + value.denominator) // (2 * value.denominator)


def _path_point(vertices: Sequence[Point], eased: float) -> Point:
    if len(vertices) == 1:
        return vertices[0]
    lengths: list[float] = []
    total = 0.0
    for left, right in zip(vertices, vertices[1:]):
        length = math.hypot(right.x - left.x, right.y - left.y)
        lengths.append(length)
        total += length
    if total <= 0.0:
        return vertices[-1]
    target = _clamp(eased) * total
    travelled = 0.0
    for (left, right), length in zip(zip(vertices, vertices[1:]), lengths):
        if target <= travelled + length and length > 0.0:
            t = (target - travelled) / length
            return Point(_lerp(left.x, right.x, t), _lerp(left.y, right.y, t))
        travelled += length
    return vertices[-1]


def _target_point(action: str, rect: Rect) -> Point:
    if action == "close":
        point = Point(rect.x + 18.0, rect.y + 16.0)
    elif action in ("bring_to_front", "drag"):
        point = Point(rect.x + rect.width / 2.0, rect.y + 16.0)
    elif action == "resize":
        point = Point(rect.x + rect.width, rect.y + rect.height)
    else:
        point = Point(rect.x + rect.width / 2.0, rect.y + rect.height / 2.0)
    return _clip_point(point, rect)


PRESS_ACTIONS = {"close", "bring_to_front", "drag", "resize", "select_text"}
MOVEMENT_ACTIONS = {"move", "park", "path"}
TARGET_ACTIONS = {
    "move",
    "resize",
    "close",
    "bring_to_front",
    "scroll",
    "type",
    "erase",
    "select_text",
    "filter",
    "drag",
}


def _init_action_state(
    spec: dict,
    timing: "ActionTiming",
    frame: int,
    cursor: CursorState,
    windows_by_id: Mapping[str, _WindowRuntime],
    desktop: Mapping[str, Any],
) -> tuple[dict, CursorState]:
    action = spec["action"]
    state: dict[str, Any] = {
        "start": timing.start,
        "base": cursor.position,
        "noop": False,
        "canceled": False,
        "window": None,
        "target_id": spec.get("target_window_id"),
    }
    state["target_id"] = spec.get("target_window_id") or spec.get("_replay_window_id")

    target_id = spec.get("target_window_id")
    if target_id is not None:
        window = windows_by_id.get(target_id)
        if window is not None:
            state["window"] = window
            if not _visible(window, frame, desktop):
                state["noop"] = True
                return state, cursor
            rect, _ = _present(window, frame, desktop)
            state["target_rect"] = rect
    elif spec.get("_replay_events") is not None:
        window = windows_by_id.get(spec["_replay_window_id"])
        if window is not None:
            state["window"] = window
            if not _visible(window, frame, desktop):
                state["noop"] = True
                return state, cursor

    duration = int(spec["duration_frames"])
    state["duration"] = duration
    state["op_start"] = min(duration - 1, int(0.4 * duration))
    state["press"] = action in PRESS_ACTIONS
    state["route"] = None

    if action == "hide":
        cursor = replace(cursor, visible=False)
        return state, cursor
    if action == "arrow":
        params = spec.get("params") or {}
        position = cursor.position
        if params.get("point") is not None:
            position = Point(float(params["point"]["x"]), float(params["point"]["y"]))
        cursor = replace(
            cursor,
            position=position,
            visible=True,
            mode="arrow",
            angle=float(params.get("angle", 0.0)),
        )
        state["fixed"] = position
        return state, cursor
    if state["noop"]:
        return state, cursor

    cursor = replace(cursor, visible=True, mode="pointer", angle=0.0)
    if action == "move":
        params = spec.get("params") or {}
        if params.get("point") is not None:
            state["target"] = Point(float(params["point"]["x"]), float(params["point"]["y"]))
        else:
            rect = state["target_rect"]
            state["target"] = Point(rect.x + rect.width / 2.0, rect.y + rect.height / 2.0)
        state["bend"] = float(params.get("bend", 0.18))
        state["easing"] = spec.get("easing", "minimum_jerk")
    elif action == "park":
        params = spec.get("params") or {}
        if params.get("point") is not None:
            state["target"] = Point(float(params["point"]["x"]), float(params["point"]["y"]))
        else:
            state["target"] = Point(
                0.96 * float(desktop["width"]), 0.92 * float(desktop["height"])
            )
        state["easing"] = spec.get("easing", "minimum_jerk")
    elif action == "path":
        params = spec.get("params") or {}
        vertices = [cursor.position]
        for point in params.get("points", []):
            candidate = Point(float(point["x"]), float(point["y"]))
            if abs(candidate.x - vertices[-1].x) > 0.0 or abs(candidate.y - vertices[-1].y) > 0.0:
                vertices.append(candidate)
        state["route"] = vertices
        state["easing"] = spec.get("easing", "minimum_jerk")
    elif action in TARGET_ACTIONS:
        state["target"] = _target_point(action, state["target_rect"])
        if action == "drag":
            state["start_rect"] = state["window"].rect
            point = spec["params"]["point"]
            state["final_point"] = Point(float(point["x"]), float(point["y"]))
        elif action == "resize":
            state["start_rect"] = state["window"].rect
            state["final_width"] = float(spec["params"]["width"])
            state["final_height"] = float(spec["params"]["height"])
        elif action == "type":
            state["available"] = int(duration - state["op_start"])
            state["characters"] = list(spec["params"]["text"])
            n = len(state["characters"])
            state["schedule"] = [
                state["op_start"] + (index * state["available"]) // n for index in range(n)
            ]
        elif action == "erase":
            state["available"] = int(duration - state["op_start"])
            n = int(spec["params"]["count"])
            state["schedule"] = [
                state["op_start"] + (index * state["available"]) // n for index in range(n)
            ]
        elif action == "select_text":
            state["selection"] = (int(spec["params"]["start"]), int(spec["params"]["end"]))

    if spec.get("_replay_events") is not None:
        state["replay_events"] = spec["_replay_events"]
        state["replay_mode"] = spec["_replay_mode"]
        state["replay_offset"] = int(spec["_replay_offset"]) + timing.start - timing.requested_start
        clicks = {}
        for event in state["replay_events"]:
            if event.kind != "move":
                clicks.setdefault(event.frame, []).append(event.kind)
        state["replay_clicks"] = clicks
        payload = state["window"].payload
        state["source_width"] = float(
            payload.get("source_width", state["window"].spec["rect"]["width"])
        )
        state["source_height"] = float(
            payload.get("source_height", state["window"].spec["rect"]["height"])
        )
    return state, cursor


def _step_action(
    state: dict,
    spec: dict,
    timing: "ActionTiming",
    frame: int,
    cursor: CursorState,
    sfx: list[SfxEvent],
    z_counter: list[int],
) -> tuple[CursorState, bool]:
    """Advance one frame of an action. Returns (cursor, touched_down)."""

    from .cursor_solver import curved_point, ease, sample_replay

    action = spec["action"]
    start = timing.start
    duration = state["duration"]
    touched = False

    if action == "hide":
        return cursor, touched
    if action == "arrow":
        position = state.get("fixed", cursor.position)
        return replace(cursor, position=position, visible=True, mode="arrow"), touched

    if spec.get("_replay_events") is not None:
        local = frame - state["replay_offset"]
        source = sample_replay(state["replay_events"], state["replay_mode"], local)
        window = state["window"]
        rect = window.rect
        position = Point(
            rect.x + (source.x / state["source_width"]) * rect.width,
            rect.y + (source.y / state["source_height"]) * rect.height,
        )
        down = cursor.down
        for kind in state["replay_clicks"].get(local, ()):
            down = kind == "click_down"
            touched |= down
            sfx.append(SfxEvent(frame, kind, state.get("target_id")))
        if down and frame + 1 == timing.end == timing.start + duration:
            down = False
            sfx.append(SfxEvent(frame, "click_up", state.get("target_id")))
        return replace(cursor, position=position, visible=True, down=down), touched

    if action in MOVEMENT_ACTIONS or action == "path":
        if action == "path":
            if duration > 1:
                t = _clamp((frame - start) / (duration - 1))
            else:
                t = 1.0
            position = _path_point(state["route"], ease(state["easing"], t))
        else:
            if duration > 1:
                t = _clamp((frame - start) / (duration - 1))
            else:
                t = 1.0
            position = curved_point(
                state["base"],
                state["target"],
                t,
                bend=state.get("bend", 0.18),
                easing=state["easing"],
            )
        return replace(cursor, position=position, visible=True), touched

    if action not in TARGET_ACTIONS:
        return cursor, touched

    op_start = state["op_start"]
    target = state["target"]
    if frame < start + op_start:
        t = (frame - start) / op_start if op_start > 0 else 1.0
        position = curved_point(
            state["base"], target, _clamp(t), easing="minimum_jerk"
        )
    else:
        position = target

    press_frame = start + op_start
    release_frame = start + duration - 1
    completes = release_frame < timing.end
    window = state["window"]

    if state["press"] and frame == press_frame:
        cursor = replace(cursor, down=True, position=position, visible=True)
        touched = True
        sfx.append(SfxEvent(frame, "click_down", state.get("target_id")))
        if action in ("drag", "resize"):
            sfx.append(SfxEvent(frame, "drag_start", state.get("target_id")))
        if action == "bring_to_front":
            z_counter[0] += 1
            window.z = z_counter[0]

    if action in ("drag", "resize") and frame >= press_frame:
        start_rect: Rect = state["start_rect"]
        denominator = release_frame - press_frame
        u = 0.0 if denominator <= 0 else _clamp((frame - press_frame) / denominator)
        if action == "drag":
            point = state["final_point"]
            new_x = _lerp(start_rect.x, point.x, u)
            new_y = _lerp(start_rect.y, point.y, u)
            window.rect = Rect(new_x, new_y, start_rect.width, start_rect.height)
            position = Point(
                position.x + (new_x - start_rect.x),
                position.y + (new_y - start_rect.y),
            )
        else:
            new_w = _lerp(start_rect.width, state["final_width"], u)
            new_h = _lerp(start_rect.height, state["final_height"], u)
            window.rect = Rect(start_rect.x, start_rect.y, new_w, new_h)
            position = Point(window.rect.x + new_w, window.rect.y + new_h)

    if action in ("type", "erase") and frame >= press_frame:
        slots = state["schedule"]
        if action == "type":
            characters = state["characters"]
            for index, slot in enumerate(slots):
                if slot == frame - start:
                    window.text = window.text + characters[index]
                    window.selection = None
                    sfx.append(SfxEvent(frame, "keystroke", state.get("target_id")))
        else:
            for slot in slots:
                if slot == frame - start:
                    if window.text:
                        window.text = window.text[:-1]
                        window.selection = None
                        sfx.append(SfxEvent(frame, "keystroke", state.get("target_id")))

    if frame == release_frame and completes:
        if state["press"]:
            cursor = replace(cursor, down=False, position=position, visible=True)
            sfx.append(SfxEvent(frame, "click_up", state.get("target_id")))
        if action == "close":
            window.closed_at = frame
            window.close_transition = (
                dict(window.exit) if window.exit else {"type": "close_button", "duration_frames": 12}
            )
        elif action == "scroll":
            lines = int(spec["params"]["lines"])
            maximum = (
                window.text.count("\n") + 1 if window.kind == "code" else 2**31 - 1
            )
            window.scroll_line = min(max(1, window.scroll_line + lines), maximum)
        elif action == "filter":
            _apply_filter(window, spec["params"])
        elif action == "select_text":
            start_offset, end_offset = state["selection"]
            start_offset = min(max(0, start_offset), len(window.text))
            end_offset = min(max(0, end_offset), len(window.text))
            window.selection = (min(start_offset, end_offset), max(start_offset, end_offset))

    return replace(cursor, position=position), touched


def _apply_filter(window: _WindowRuntime, params: Mapping[str, Any]) -> None:
    rect = params["rect"]
    local = Rect(
        float(rect["x"]),
        float(rect["y"]),
        float(rect["width"]),
        float(rect["height"]),
    )
    remaining = [item for item in window.filters if item.rect != local]
    if params["mode"] != "off":
        remaining.append(
            FilterState(
                mode=params["mode"],
                rect=local,
                strength=float(params.get("strength", 1.0)),
            )
        )
    window.filters = remaining


def _simulate(
    scene: dict,
    desktop: Mapping[str, Any],
    windows: list[_WindowRuntime],
    fps: Fraction,
) -> tuple[list[tuple[WindowState, ...]], list[CursorState], list[SfxEvent], tuple[ActionTiming, ...]]:
    from .cursor_solver import load_action_log, replay_action, resolve_actions

    duration = int(scene["duration_frames"])
    windows_by_id = {window.id: window for window in windows}

    specs: list[dict] = [dict(action) for action in scene["cursor_actions"]]
    for window in windows:
        if window.kind != "recording":
            continue
        payload = window.payload
        log_path = _resolve_asset(payload["log_path"], window.asset_root)
        events = load_action_log(
            log_path, fps, click_offset_frames=int(payload.get("click_offset_frames", 0))
        )
        replay = replay_action(events, payload["mode"])
        if replay is not None:
            replay["start_frame"] = int(replay["start_frame"]) + window.start
            replay["target_window_id"] = window.id
            replay["_replay_window_id"] = window.id
            replay["_replay_offset"] = window.start
            specs.append(replay)

    policy = scene.get("cursor_policy", "preempt")
    timings = resolve_actions(specs, policy, duration)
    timing_by_index = {timing.index: timing for timing in timings}
    active_at: list[int | None] = [None] * duration
    for timing in timings:
        if timing.status == "dropped":
            continue
        for frame in range(timing.start, min(timing.end, duration)):
            active_at[frame] = timing.index

    cursor = CursorState(position=Point(desktop["width"] / 2.0, desktop["height"] / 2.0))
    sfx: list[SfxEvent] = []
    window_frames: list[tuple[WindowState, ...]] = []
    cursor_frames: list[CursorState] = []
    states: dict[int, dict] = {}
    pending_release: tuple[int, str | None] | None = None
    z_counter = [len(windows)]

    for frame in range(duration):
        for window in windows:
            if window.start == frame:
                z_counter[0] += 1
                window.z = z_counter[0]
                sfx.append(SfxEvent(frame, "window_open", window.id))

        for window in windows:
            window.apply_cues(frame)

        touched = False
        if pending_release is not None and frame >= pending_release[0]:
            if cursor.down:
                cursor = replace(cursor, down=False)
                sfx.append(SfxEvent(frame, "click_up", pending_release[1]))
            pending_release = None

        timing_index = active_at[frame]
        if timing_index is not None:
            spec = specs[timing_index]
            timing = timing_by_index[timing_index]
            state = states.get(timing_index)
            if state is None or state.get("start") != timing.start:
                state, cursor = _init_action_state(
                    spec, timing, frame, cursor, windows_by_id, desktop
                )
                states[timing_index] = state

            if not state["noop"] and not state["canceled"]:
                target = state.get("window")
                if target is not None and frame > timing.start and not _visible(
                    target, frame, desktop
                ):
                    state["canceled"] = True
                    if cursor.down:
                        pending_release = (frame + 1, state.get("target_id"))
                else:
                    cursor, touched = _step_action(
                        state, spec, timing, frame, cursor, sfx, z_counter
                    )

            if (
                timing.end == frame + 1
                and cursor.down
                and timing.end < timing.start + int(spec["duration_frames"])
            ):
                pending_release = (timing.end, state.get("target_id"))

        scale = 0.85 if (cursor.down or touched) else 1.0
        cursor = replace(cursor, scale=scale)
        cursor_frames.append(cursor)

        window_states: list[WindowState] = []
        for window in windows:
            rect, opacity = _present(window, frame, desktop)
            window_states.append(
                WindowState(
                    id=window.id,
                    rect=rect,
                    opacity=opacity,
                    z=window.z,
                    text=window.text,
                    scroll_line=window.scroll_line,
                    highlight_line=window.highlight_line,
                    selection=window.selection,
                    filters=tuple(window.filters),
                    message_count=window.message_count,
                    speaking=window.speaking,
                )
            )
        window_states.sort(key=lambda item: item.z)
        window_frames.append(tuple(window_states))

    return window_frames, cursor_frames, sfx, timings


# ---------------------------------------------------------------------------
# Compilation


def compile_scene(scene: dict, *, asset_root: str | Path = ".") -> CompiledScene:
    """Validate, resolve assets, simulate cursor/windows, camera, and SFX."""

    from .camera_solver import solve_camera  # function-local to avoid cycles

    data = copy.deepcopy(scene)
    validate_scene(data)
    fps = _fps_fraction(data["desktop"])
    duration = int(data["duration_frames"])
    asset_paths = _resolve_assets(data, asset_root)

    windows = [
        _WindowRuntime(spec, index, duration, fps, asset_root)
        for index, spec in enumerate(data["windows"])
    ]
    window_frames, cursor_frames, sfx, timings = _simulate(
        data, data["desktop"], windows, fps
    )
    cameras = solve_camera(data["desktop"], data["camera"], window_frames, cursor_frames)

    frames = tuple(
        FrameState(
            frame=index,
            windows=window_frames[index],
            cursor=cursor_frames[index],
            camera=cameras[index],
        )
        for index in range(duration)
    )

    return CompiledScene(
        scene=data,
        fps=fps,
        frames=frames,
        actions=timings,
        sfx=tuple(sfx),
        asset_paths=asset_paths,
    )
