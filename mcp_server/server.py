"""StageOS MCP server: author a desktop scene and build it in Resolve.

The server keeps one in-memory draft scene protected by a lock.  All tools are
synchronous; the official MCP SDK serves them over stdio from :func:`main`.
Optional drafts are persisted atomically to ``STAGEOS_DRAFT_PATH`` so a tool
session survives a restart.
"""

from __future__ import annotations

import copy
import json
import math
import os
import re
import tempfile
import threading
from fractions import Fraction
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import FastMCP

from core.engine import SceneError, compile_scene, validate_scene

mcp = FastMCP("stageos-resolve-mcp")

_DRAFT_VERSION = 1
_STATE_LOCK = threading.RLock()
_STATE: dict[str, Any] | None = None
_STATE_PATH: Path | None = None
_STATE_LOADED = False

_RECORDING_ID = re.compile(r"^recording-([0-9]+)$")


# ---------------------------------------------------------------------------
# Draft state and persistence


def _draft_path() -> Path | None:
    raw = os.environ.get("STAGEOS_DRAFT_PATH")
    if not raw:
        return None
    return Path(raw).expanduser().resolve()


def _asset_root() -> Path:
    raw = os.environ.get("STAGEOS_ASSET_ROOT")
    base = Path(raw).expanduser() if raw else Path.cwd()
    return base.resolve()


def _empty_state() -> dict[str, Any]:
    return {"version": _DRAFT_VERSION, "scene": None, "duration_is_explicit": False}


def _reject_constant(value: str) -> None:
    raise ValueError(f"non-finite JSON number {value!r} is not allowed")


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def _read_draft(path: Path) -> dict[str, Any]:
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"Unable to read StageOS draft {path}: {exc}") from exc
    try:
        state = json.loads(
            raw,
            object_pairs_hook=_no_duplicate_keys,
            parse_constant=_reject_constant,
        )
    except (json.JSONDecodeError, ValueError, TypeError) as exc:
        raise ValueError(f"Corrupt StageOS draft {path}: {exc}") from exc

    if not isinstance(state, dict):
        raise ValueError(f"Corrupt StageOS draft {path}: expected a JSON object")
    expected = {"version", "scene", "duration_is_explicit"}
    if set(state) != expected:
        raise ValueError(
            f"Corrupt StageOS draft {path}: expected keys {sorted(expected)}, "
            f"observed {sorted(state)}"
        )
    if state["version"] != _DRAFT_VERSION:
        raise ValueError(
            f"Corrupt StageOS draft {path}: unsupported version {state['version']!r}"
        )
    if not isinstance(state["duration_is_explicit"], bool):
        raise ValueError(
            f"Corrupt StageOS draft {path}: duration_is_explicit must be boolean"
        )
    if not isinstance(state["scene"], dict):
        raise ValueError(f"Corrupt StageOS draft {path}: scene must be an object")
    try:
        validate_scene(state["scene"])
    except SceneError as exc:
        raise ValueError(f"Corrupt StageOS draft {path}: {exc}") from exc
    return state


def _write_draft(state: dict[str, Any]) -> None:
    """Atomically persist *state* when STAGEOS_DRAFT_PATH is configured."""

    path = _draft_path()
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(
        prefix=".stageos-draft-", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(state, handle, ensure_ascii=False, allow_nan=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        try:
            directory = os.open(str(path.parent), os.O_RDONLY)
        except OSError:
            directory = None
        if directory is not None:
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _ensure_state_locked() -> dict[str, Any]:
    global _STATE, _STATE_PATH, _STATE_LOADED

    path = _draft_path()
    if _STATE_LOADED and _STATE is not None and path == _STATE_PATH:
        return _STATE

    if path is None or not path.exists():
        state = _empty_state()
    else:
        state = _read_draft(path)
    _STATE = state
    _STATE_PATH = path
    _STATE_LOADED = True
    return state


def _scene_snapshot_locked() -> dict[str, Any]:
    state = _ensure_state_locked()
    scene = state["scene"]
    if not isinstance(scene, dict):
        raise ValueError(
            "No StageOS draft scene exists yet; call create_desktop_scene first"
        )
    return copy.deepcopy(scene)


def _commit_locked(scene: dict[str, Any], duration_is_explicit: bool) -> dict[str, Any]:
    """Validate and persist a candidate before making it the live draft."""

    validate_scene(scene)
    candidate = {
        "version": _DRAFT_VERSION,
        "scene": scene,
        "duration_is_explicit": bool(duration_is_explicit),
    }
    _write_draft(candidate)
    global _STATE
    _STATE = candidate
    return candidate


def _reset_for_tests() -> None:
    """Clear the in-memory draft; the next tool call reloads from the env."""

    global _STATE, _STATE_PATH, _STATE_LOADED
    with _STATE_LOCK:
        _STATE = None
        _STATE_PATH = None
        _STATE_LOADED = False


# ---------------------------------------------------------------------------
# Shared authoring helpers


def _require_int(value: object, name: str, *, minimum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer")
    if minimum is not None and value < minimum:
        raise ValueError(f"{name} must be at least {minimum}")
    return value


def _parse_rate(fps: int | str) -> Fraction:
    if isinstance(fps, bool):
        raise ValueError("fps must be an integer or an exact rational string")
    if isinstance(fps, int):
        rate = Fraction(fps)
    elif isinstance(fps, str):
        if not re.fullmatch(r"[1-9][0-9]{0,8}/[1-9][0-9]{0,8}", fps):
            raise ValueError(
                "fps strings must use an exact positive rational such as "
                "'30000/1001'"
            )
        rate = Fraction(fps)
    else:
        raise ValueError("fps must be an integer or an exact rational string")
    if rate < 1 or rate > 240:
        raise ValueError("fps must be between 1 and 240")
    return rate


def _inferred_duration(rate: Fraction) -> int:
    return max(1, math.ceil(10 * rate))


def _extend_inferred(
    scene: dict[str, Any], duration_is_explicit: bool, required: int
) -> None:
    if duration_is_explicit:
        return
    current = int(scene["duration_frames"])
    if required > current:
        scene["duration_frames"] = int(required)


def _transition(value: str | dict[str, Any], name: str) -> dict[str, Any]:
    if isinstance(value, str):
        return {"type": value}
    if isinstance(value, dict):
        return copy.deepcopy(value)
    raise ValueError(f"{name} must be a transition name or object")


def _payload_frame_requirement(window_type: str, payload: dict[str, Any]) -> int:
    frames: list[int] = []

    def collect(entries: object) -> None:
        if not isinstance(entries, list):
            return
        for entry in entries:
            if isinstance(entry, dict) and isinstance(entry.get("frame"), int):
                frames.append(int(entry["frame"]))

    if window_type == "chat":
        collect(payload.get("messages"))
    elif window_type == "code":
        collect(payload.get("highlight"))
        collect(payload.get("scroll"))
    elif window_type == "voice_call":
        participants = payload.get("participants")
        if isinstance(participants, list):
            for participant in participants:
                if isinstance(participant, dict):
                    collect(participant.get("amplitude"))
    return max(frames) + 1 if frames else 0


def _window_payload(payload: object) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("payload must be a JSON object")
    return copy.deepcopy(payload)


# ---------------------------------------------------------------------------
# MCP tools


@mcp.tool()
def create_desktop_scene(
    project_name: str,
    width: int,
    height: int,
    fps: int | str,
    theme: str,
    wallpaper: dict,
    dock_enabled: bool,
    duration_frames: int | None = None,
    cursor_policy: str = "preempt",
) -> dict:
    """Create a new desktop scene draft, replacing any existing draft.

    ``duration_frames=None`` infers ten seconds rounded up from ``fps``;
    an explicit duration is fixed and later edits beyond it fail validation.
    """

    rate = _parse_rate(fps)
    if not isinstance(wallpaper, dict):
        raise ValueError("wallpaper must be a JSON object")
    width = _require_int(width, "width", minimum=1)
    height = _require_int(height, "height", minimum=1)
    if not isinstance(project_name, str) or not project_name:
        raise ValueError("project_name must be a non-empty string")
    if not isinstance(dock_enabled, bool):
        raise ValueError("dock_enabled must be a boolean")

    if duration_frames is None:
        duration = _inferred_duration(rate)
        explicit = False
    else:
        duration = _require_int(duration_frames, "duration_frames", minimum=1)
        explicit = True

    scene = {
        "version": 1,
        "project_name": project_name,
        "duration_frames": duration,
        "desktop": {
            "width": width,
            "height": height,
            "fps": fps,
            "theme": theme,
            "wallpaper": copy.deepcopy(wallpaper),
            "dock_enabled": dock_enabled,
        },
        "cursor_policy": cursor_policy,
        "windows": [],
        "cursor_actions": [],
        "camera": [],
    }

    with _STATE_LOCK:
        _commit_locked(scene, explicit)
    return {
        "project_name": project_name,
        "duration_frames": duration,
        "duration_is_explicit": explicit,
        "fps": str(rate),
        "window_count": 0,
    }


@mcp.tool()
def spawn_window(
    window_id: str,
    type: str,
    style: str,
    x: float,
    y: float,
    width: float,
    height: float,
    start_frame: int,
    entrance: str | dict,
    payload: dict,
    end_frame: int | None = None,
    exit: str | dict | None = None,
    title: str | None = None,
) -> dict:
    """Add a window at authored canvas pixels and a scene-relative start frame.

    String entrances/exits become ``{"type": ...}``.  An inferred duration
    grows to cover the window start, explicit end and payload event frames.
    """

    start_frame = _require_int(start_frame, "start_frame", minimum=0)
    body = _window_payload(payload)
    window: dict[str, Any] = {
        "id": window_id,
        "type": type,
        "style": style,
        "rect": {"x": x, "y": y, "width": width, "height": height},
        "start_frame": start_frame,
        "entrance": _transition(entrance, "entrance"),
        "payload": body,
    }
    if end_frame is not None:
        window["end_frame"] = _require_int(end_frame, "end_frame", minimum=0)
    if exit is not None:
        window["exit"] = _transition(exit, "exit")
    if title is not None:
        if not isinstance(title, str):
            raise ValueError("title must be a string or omitted")
        window["title"] = title

    with _STATE_LOCK:
        state = _ensure_state_locked()
        scene = _scene_snapshot_locked()
        explicit = bool(state["duration_is_explicit"])
        scene["windows"].append(window)
        required = start_frame + 1
        if end_frame is not None:
            required = max(required, end_frame)
        required = max(required, _payload_frame_requirement(type, body))
        _extend_inferred(scene, explicit, required)
        _commit_locked(scene, explicit)
        index = len(scene["windows"]) - 1
        duration = scene["duration_frames"]

    result = {
        "window_id": window_id,
        "index": index,
        "start_frame": start_frame,
        "scene_duration_frames": duration,
        "duration_is_explicit": explicit,
    }
    if "end_frame" in window:
        result["end_frame"] = window["end_frame"]
    return result


@mcp.tool()
def queue_cursor_action(
    action: str,
    target_window_id: str | None,
    start_frame: int,
    duration_frames: int,
    params: dict,
    easing: str = "minimum_jerk",
) -> dict:
    """Queue one cursor action; target_window_id is omitted from the scene if None.

    Inferred scene durations grow to cover the action's start plus duration.
    """

    start_frame = _require_int(start_frame, "start_frame", minimum=0)
    duration = _require_int(duration_frames, "duration_frames", minimum=1)
    body = _window_payload(params)
    entry: dict[str, Any] = {
        "action": action,
        "start_frame": start_frame,
        "duration_frames": duration,
        "easing": easing,
        "params": body,
    }
    if target_window_id is not None:
        entry["target_window_id"] = target_window_id

    with _STATE_LOCK:
        state = _ensure_state_locked()
        scene = _scene_snapshot_locked()
        explicit = bool(state["duration_is_explicit"])
        scene["cursor_actions"].append(entry)
        _extend_inferred(scene, explicit, start_frame + duration)
        _commit_locked(scene, explicit)
        index = len(scene["cursor_actions"]) - 1
        scene_duration = scene["duration_frames"]

    return {
        "index": index,
        "action": action,
        "target_window_id": target_window_id,
        "start_frame": start_frame,
        "duration_frames": duration,
        "easing": easing,
        "scene_duration_frames": scene_duration,
        "duration_is_explicit": explicit,
    }


_CAMERA_OPTIONS = (
    "center",
    "dof_target_window_id",
    "deadzone",
    "smoothing",
    "shake_px",
    "vignette",
    "lens_blur",
)


@mcp.tool()
def set_virtual_camera(
    mode: str,
    target_window_id: str | None,
    zoom: float,
    dof_blur: float,
    start_frame: int,
    end_frame: int,
    easing: str = "minimum_jerk",
    options: dict | None = None,
) -> dict:
    """Add a non-overlapping camera cue with optional focus and lens effects.

    Only documented option fields are merged; primary arguments always win.
    Positive ``dof_blur`` with a target defaults DOF focus to that window.
    """

    start_frame = _require_int(start_frame, "start_frame", minimum=0)
    end_frame = _require_int(end_frame, "end_frame", minimum=0)
    if options is not None and not isinstance(options, dict):
        raise ValueError("options must be a JSON object or omitted")

    cue: dict[str, Any] = {
        "mode": mode,
        "start_frame": start_frame,
        "end_frame": end_frame,
        "zoom": zoom,
        "dof_blur": dof_blur,
        "easing": easing,
    }
    if target_window_id is not None:
        cue["target_window_id"] = target_window_id

    if options:
        for key in _CAMERA_OPTIONS:
            if key in options and options[key] is not None:
                cue[key] = copy.deepcopy(options[key])
    if (
        isinstance(dof_blur, (int, float))
        and not isinstance(dof_blur, bool)
        and dof_blur > 0
        and target_window_id is not None
        and "dof_target_window_id" not in cue
    ):
        cue["dof_target_window_id"] = target_window_id

    with _STATE_LOCK:
        state = _ensure_state_locked()
        scene = _scene_snapshot_locked()
        explicit = bool(state["duration_is_explicit"])
        scene["camera"].append(cue)
        _extend_inferred(scene, explicit, end_frame)
        _commit_locked(scene, explicit)
        index = len(scene["camera"]) - 1
        scene_duration = scene["duration_frames"]

    return {
        "index": index,
        "mode": mode,
        "target_window_id": target_window_id,
        "start_frame": start_frame,
        "end_frame": end_frame,
        "scene_duration_frames": scene_duration,
        "duration_is_explicit": explicit,
    }


@mcp.tool()
def import_action_log(
    video_path: str,
    log_path: str,
    mode: str,
    click_offset_frames: int = 0,
) -> dict:
    """Add a centred ``recording-N`` window replaying a StageOS action-log v1 file.

    Relative paths are validated against STAGEOS_ASSET_ROOT (or the cwd) while
    the authored path strings are kept in the scene unchanged.
    """

    if mode not in ("clean", "faithful"):
        raise ValueError("mode must be 'clean' or 'faithful'")
    click_offset_frames = _require_int(
        click_offset_frames, "click_offset_frames"
    )
    root = _asset_root()

    def resolved(raw: str) -> Path:
        path = Path(raw).expanduser()
        return (root / path).resolve() if not path.is_absolute() else path.resolve()

    video = resolved(video_path)
    if not video.is_file():
        raise ValueError(f"Recording video does not exist: {video}")
    log = resolved(log_path)
    if not log.is_file():
        raise ValueError(f"Action log does not exist: {log}")

    with _STATE_LOCK:
        state = _ensure_state_locked()
        scene = _scene_snapshot_locked()
        explicit = bool(state["duration_is_explicit"])
        rate = _parse_rate(scene["desktop"]["fps"])
        from core.cursor_solver import load_action_log

        events = load_action_log(
            log, rate, click_offset_frames=click_offset_frames
        )

        used = set()
        for existing in scene["windows"]:
            match = _RECORDING_ID.match(str(existing.get("id", "")))
            if match:
                used.add(int(match.group(1)))
        number = 1
        while number in used:
            number += 1
        window_id = f"recording-{number}"

        desktop = scene["desktop"]
        canvas_width = float(desktop["width"])
        canvas_height = float(desktop["height"])
        rect_width = canvas_width * 0.8
        rect_height = canvas_height * 0.8
        rect = {
            "x": (canvas_width - rect_width) / 2,
            "y": (canvas_height - rect_height) / 2,
            "width": rect_width,
            "height": rect_height,
        }
        payload = {
            "video_path": video_path,
            "log_path": log_path,
            "mode": mode,
            "click_offset_frames": click_offset_frames,
        }
        scene["windows"].append(
            {
                "id": window_id,
                "type": "recording",
                "style": "plain",
                "rect": rect,
                "start_frame": 0,
                "entrance": {"type": "none"},
                "payload": payload,
            }
        )
        last_event = max((event.frame for event in events), default=-1)
        _extend_inferred(scene, explicit, last_event + 1)
        _commit_locked(scene, explicit)
        index = len(scene["windows"]) - 1
        scene_duration = scene["duration_frames"]

    return {
        "window_id": window_id,
        "index": index,
        "mode": mode,
        "event_count": len(events),
        "last_event_frame": last_event,
        "rect": rect,
        "scene_duration_frames": scene_duration,
        "duration_is_explicit": explicit,
    }


@mcp.tool()
def validate_and_preview_timeline() -> dict:
    """Validate and compile the draft scene without touching Resolve."""

    with _STATE_LOCK:
        scene = _scene_snapshot_locked()
    root = _asset_root()
    compiled = compile_scene(scene, asset_root=root)
    return compiled.summary()


@mcp.tool()
def build_in_resolve(timeline_name: str, insert_at_playhead: bool = False) -> dict:
    """Build an immutable draft snapshot into Resolve via the shared builder."""

    if not isinstance(timeline_name, str):
        raise ValueError("timeline_name must be a string")
    if not isinstance(insert_at_playhead, bool):
        raise ValueError("insert_at_playhead must be a boolean")
    with _STATE_LOCK:
        scene = _scene_snapshot_locked()
    root = _asset_root()
    validate_scene(scene)

    from resolve_plugin.scripts import stageos_builder as builder

    return builder.build_scene(
        scene,
        timeline_name=timeline_name,
        insert_at_playhead=insert_at_playhead,
        asset_root=root,
    )


def main() -> None:
    """Serve the seven StageOS tools over the MCP stdio transport."""

    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
