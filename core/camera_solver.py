"""Deterministic camera solver for compiled StageOS scenes."""

from __future__ import annotations

import math
from typing import Mapping, Sequence

from .cursor_solver import ease
from .engine import CameraState, CursorState, Point, WindowState


def _clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return low if value < low else high if value > high else value


def _lerp(start: float, end: float, t: float) -> float:
    return start + (end - start) * t


def _cue_progress(frame: int, start: int, end: int) -> float:
    span = end - start
    if span <= 1:
        return 1.0
    return _clamp((frame - start) / (span - 1))


def _visible_windows(windows: Sequence[WindowState]) -> list[WindowState]:
    return [window for window in windows if window.opacity > 1e-9]


def _focus_targets(
    cue: Mapping, windows: Sequence[WindowState]
) -> dict[str, float]:
    visible = _visible_windows(windows)
    target_id = cue.get("dof_target_window_id")
    if target_id is None:
        return {window.id: 0.0 for window in visible}
    blur = float(cue.get("dof_blur", 0.0))
    return {
        window.id: (0.0 if window.id == target_id else blur) for window in visible
    }


def _focus_tuple(
    weights: Mapping[str, float], windows: Sequence[WindowState]
) -> tuple[tuple[str, float], ...]:
    return tuple(
        (window.id, float(weights.get(window.id, 0.0)))
        for window in _visible_windows(windows)
    )


def solve_camera(
    desktop: dict,
    cues: list[dict],
    windows_by_frame: Sequence[tuple[WindowState, ...]],
    cursor_by_frame: Sequence[CursorState],
) -> tuple[CameraState, ...]:
    """Resolve per-frame camera states from authored camera cues."""

    frame_count = len(cursor_by_frame)
    canvas_width = float(desktop["width"])
    canvas_height = float(desktop["height"])

    cue_at: dict[int, dict] = {}
    for cue in cues:
        start = int(cue["start_frame"])
        end = min(int(cue["end_frame"]), frame_count)
        for frame in range(start, end):
            cue_at[frame] = cue

    hold_center = Point(canvas_width / 2.0, canvas_height / 2.0)
    hold_zoom = 1.0
    hold_focus: dict[str, float] = {}
    hold_vignette = 0.0
    hold_lens = 0.0
    focus_active = False

    cue_state: dict[int, dict] = {}
    results: list[CameraState] = []

    for frame in range(frame_count):
        cue = cue_at.get(frame)
        if cue is None:
            results.append(
                CameraState(
                    center=hold_center,
                    zoom=hold_zoom,
                    focus_weights=(
                        _focus_tuple(hold_focus, windows_by_frame[frame])
                        if focus_active
                        else ()
                    ),
                    vignette=hold_vignette,
                    lens_blur=hold_lens,
                )
            )
            continue

        start = int(cue["start_frame"])
        end = int(cue["end_frame"])
        if start not in cue_state:
            cue_state[start] = {
                "base_center": hold_center,
                "base_zoom": hold_zoom,
                "base_focus": dict(hold_focus),
                "base_vignette": hold_vignette,
                "base_lens": hold_lens,
                "follow_center": hold_center,
            }
        base = cue_state[start]
        progress = ease(cue.get("easing", "minimum_jerk"), _cue_progress(frame, start, end))
        mode = cue["mode"]
        windows = windows_by_frame[frame]

        zoom_target = float(cue.get("zoom", base["base_zoom"]))
        zoom = _lerp(base["base_zoom"], zoom_target, progress)

        if mode == "push_in":
            target_id = cue["target_window_id"]
            target_center = base["base_center"]
            for window in windows:
                if window.id == target_id:
                    target_center = Point(
                        window.rect.x + window.rect.width / 2.0,
                        window.rect.y + window.rect.height / 2.0,
                    )
                    break
            center = Point(
                _lerp(base["base_center"].x, target_center.x, progress),
                _lerp(base["base_center"].y, target_center.y, progress),
            )
        elif mode == "pan_zoom":
            configured = cue.get("center")
            if configured is not None:
                target_center = Point(float(configured["x"]), float(configured["y"]))
            else:
                target_center = Point(canvas_width / 2.0, canvas_height / 2.0)
            center = Point(
                _lerp(base["base_center"].x, target_center.x, progress),
                _lerp(base["base_center"].y, target_center.y, progress),
            )
        else:  # follow_cursor
            center = base["follow_center"]
            cursor = cursor_by_frame[frame]
            if cursor.visible:
                viewport_width = canvas_width / zoom if zoom != 0 else canvas_width
                viewport_height = canvas_height / zoom if zoom != 0 else canvas_height
                allow_x = float(cue.get("deadzone", 0.08)) * viewport_width
                allow_y = float(cue.get("deadzone", 0.08)) * viewport_height
                smoothing = float(cue.get("smoothing", 0.2))
                dx = cursor.position.x - center.x
                dy = cursor.position.y - center.y
                if abs(dx) > allow_x:
                    center = Point(
                        center.x + math.copysign(abs(dx) - allow_x, dx) * smoothing,
                        center.y,
                    )
                if abs(dy) > allow_y:
                    center = Point(
                        center.x,
                        center.y + math.copysign(abs(dy) - allow_y, dy) * smoothing,
                    )
                base["follow_center"] = center

        focus_active = True
        target_focus = _focus_targets(cue, windows)
        focus: dict[str, float] = {}
        for window_id, target_value in target_focus.items():
            base_value = float(base["base_focus"].get(window_id, 0.0))
            focus[window_id] = _lerp(base_value, target_value, progress)

        vignette = _lerp(
            base["base_vignette"], float(cue.get("vignette", 0.0)), progress
        )
        lens_blur = _lerp(
            base["base_lens"], float(cue.get("lens_blur", 0.0)), progress
        )

        shake = float(cue.get("shake_px", 0.0)) * progress
        reported_center = Point(
            center.x + shake * math.sin(0.73 * frame),
            center.y + shake * math.sin(1.13 * frame + 0.7),
        )

        results.append(
            CameraState(
                center=reported_center,
                zoom=zoom,
                focus_weights=_focus_tuple(focus, windows),
                vignette=vignette,
                lens_blur=lens_blur,
            )
        )

        hold_center = center
        hold_zoom = zoom
        hold_focus = focus
        hold_vignette = vignette
        hold_lens = lens_blur

    return tuple(results)
