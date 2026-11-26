"""Cursor easing, action scheduling, and recorder replay for StageOS."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any, Iterable

from .engine import ActionTiming, Point, SceneError


@dataclass(frozen=True)
class ReplayEvent:
    frame: int
    kind: str
    point: Point


MOVEMENT_ACTION_NAMES = ("move", "park", "path", "arrow", "hide")
REPLAY_KINDS = ("move", "click_down", "click_up")

def _clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return low if value < low else high if value > high else value


def ease(name: str, t: float) -> float:
    """Evaluate one of the contract easing functions on a clamped input."""

    t = _clamp(float(t))
    if name == "linear":
        return t
    if name == "smoothstep":
        return t * t * (3.0 - 2.0 * t)
    if name == "ease_in":
        return t * t
    if name == "ease_out":
        return 1.0 - (1.0 - t) * (1.0 - t)
    if name == "ease_in_out":
        if t < 0.5:
            return 2.0 * t * t
        return 1.0 - 2.0 * (1.0 - t) * (1.0 - t)
    if name == "minimum_jerk":
        return t * t * t * (t * (t * 6.0 - 15.0) + 10.0)
    raise SceneError(f"Unknown easing: {name!r}")


def curved_point(
    start: Point,
    end: Point,
    t: float,
    *,
    bend: float = 0.18,
    easing: str = "minimum_jerk",
) -> Point:
    """Cubic Bezier movement with a perpendicular bend at P1/P2."""

    t = _clamp(float(t))
    eased = ease(easing, t)
    dx = end.x - start.x
    dy = end.y - start.y
    nx = -dy
    ny = dx
    p1x = start.x + dx / 3.0 + bend * nx
    p1y = start.y + dy / 3.0 + bend * ny
    p2x = start.x + 2.0 * dx / 3.0 + bend * nx
    p2y = start.y + 2.0 * dy / 3.0 + bend * ny
    one = 1.0 - eased
    a = one * one * one
    b = 3.0 * one * one * eased
    c = 3.0 * one * eased * eased
    d = eased * eased * eased
    return Point(
        a * start.x + b * p1x + c * p2x + d * end.x,
        a * start.y + b * p1y + c * p2y + d * end.y,
    )


def resolve_actions(
    actions: list[dict], policy: str, duration_frames: int
) -> tuple[ActionTiming, ...]:
    """Resolve cursor action ownership under the preempt or queue policy."""

    if policy not in ("preempt", "queue"):
        raise SceneError(f"Unknown cursor policy: {policy!r}")

    indexed = list(enumerate(actions))
    ordered = sorted(
        indexed, key=lambda item: (int(item[1]["start_frame"]), item[0])
    )

    resolved: dict[int, dict[str, Any]] = {}
    if policy == "queue":
        previous_end = 0
        for index, action in ordered:
            requested = int(action["start_frame"])
            length = int(action["duration_frames"])
            if requested >= duration_frames:
                resolved[index] = {
                    "start": duration_frames,
                    "end": duration_frames,
                    "status": "dropped",
                }
                continue
            start = max(requested, previous_end)
            if start >= duration_frames:
                resolved[index] = {
                    "start": duration_frames,
                    "end": duration_frames,
                    "status": "dropped",
                }
                continue
            end = min(start + length, duration_frames)
            resolved[index] = {
                "start": start,
                "end": end,
                "status": "queued" if start != requested else "scheduled",
            }
            previous_end = end
    else:
        previous: dict[str, Any] | None = None
        previous_end = 0
        for index, action in ordered:
            requested = int(action["start_frame"])
            length = int(action["duration_frames"])
            if requested >= duration_frames:
                resolved[index] = {
                    "start": duration_frames,
                    "end": duration_frames,
                    "status": "dropped",
                }
                continue
            if previous is not None and requested < previous_end:
                if previous["start"] >= requested:
                    previous["start"] = requested
                    previous["end"] = requested
                    previous["status"] = "dropped"
                else:
                    previous["end"] = requested
                    previous["status"] = "preempted"
            start = requested
            end = min(start + length, duration_frames)
            resolved[index] = {"start": start, "end": end, "status": "scheduled"}
            previous = resolved[index]
            previous_end = end

    result: list[ActionTiming | None] = [None] * len(actions)
    for index, action in enumerate(actions):
        entry = resolved[index]
        result[index] = ActionTiming(
            index=index,
            action=str(action["action"]),
            target_window_id=action.get("target_window_id"),
            requested_start=int(action["start_frame"]),
            start=int(entry["start"]),
            end=int(entry["end"]),
            status=str(entry["status"]),
        )
    return tuple(item for item in result if item is not None)


def _round_half_up(value: Fraction) -> int:
    return (value.numerator * 2 + value.denominator) // (2 * value.denominator)


def _no_duplicate_keys(pairs: Iterable[tuple[str, Any]]) -> dict:
    result: dict = {}
    for key, value in pairs:
        if key in result:
            raise SceneError(f"Duplicate action-log key: {key!r}")
        result[key] = value
    return result


def _reject_constant(value: str) -> None:
    raise SceneError(f"Invalid action-log constant: {value}")


_ACCEPTED_LOG = (
    'expected {"version":1,"events":[{"frame":0,"type":"move","x":0,"y":0}]} '
    "where each event carries frame or time_ms, type move/click_down/click_up, and finite x/y"
)


def load_action_log(
    path: str | Path, fps: Fraction, *, click_offset_frames: int = 0
) -> tuple[ReplayEvent, ...]:
    """Read StageOS action-log JSON v1 and convert it to scene frames.

    Adapter boundary: the supplied recorder bundle ships no sample take and no
    event field definition, so StageOS accepts only the documented JSON v1
    container above.  Recorder containers or event shapes outside it fail with
    an error that names the accepted structure.  ``in_frame`` trims video
    source only; authored replay trimming is a separate concern.
    """

    try:
        raw = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise SceneError(f"Unable to read action log {path}: {exc}") from exc
    try:
        document = json.loads(
            raw,
            object_pairs_hook=_no_duplicate_keys,
            parse_constant=_reject_constant,
        )
    except SceneError:
        raise
    except (json.JSONDecodeError, TypeError, ValueError) as exc:
        raise SceneError(f"Invalid action log {path}: {exc}; {_ACCEPTED_LOG}") from exc

    if not isinstance(document, dict) or document.get("version") != 1:
        raise SceneError(f"Invalid action log {path}: unknown container; {_ACCEPTED_LOG}")
    events = document.get("events")
    if not isinstance(events, list):
        raise SceneError(f"Invalid action log {path}: missing events list; {_ACCEPTED_LOG}")

    converted: list[ReplayEvent] = []
    for position, event in enumerate(events):
        if not isinstance(event, dict):
            raise SceneError(
                f"Invalid action log event {position} in {path}; {_ACCEPTED_LOG}"
            )
        kind = event.get("type")
        if kind not in REPLAY_KINDS:
            raise SceneError(
                f"Invalid action log event type {kind!r} in {path}; {_ACCEPTED_LOG}"
            )
        x = event.get("x")
        y = event.get("y")
        if (
            not isinstance(x, (int, float))
            or isinstance(x, bool)
            or not isinstance(y, (int, float))
            or isinstance(y, bool)
            or not math.isfinite(float(x))
            or not math.isfinite(float(y))
        ):
            raise SceneError(
                f"Invalid action log coordinates in event {position} of {path}; {_ACCEPTED_LOG}"
            )

        if "frame" in event and "time_ms" in event:
            raise SceneError(
                f"Action log event {position} in {path} has both frame and time_ms; {_ACCEPTED_LOG}"
            )
        if "frame" in event:
            frame = event["frame"]
            if not isinstance(frame, int) or isinstance(frame, bool) or frame < 0:
                raise SceneError(
                    f"Invalid action log frame in event {position} of {path}; {_ACCEPTED_LOG}"
                )
            adjusted = int(frame)
        elif "time_ms" in event:
            time_ms = event["time_ms"]
            if (
                not isinstance(time_ms, int)
                or isinstance(time_ms, bool)
                or time_ms < 0
            ):
                raise SceneError(
                    f"Invalid action log time_ms in event {position} of {path}; {_ACCEPTED_LOG}"
                )
            adjusted = _round_half_up(Fraction(time_ms, 1000) * Fraction(fps))
        else:
            raise SceneError(
                f"Action log event {position} in {path} lacks frame or time_ms; {_ACCEPTED_LOG}"
            )

        if kind in ("click_down", "click_up"):
            adjusted = max(0, adjusted + int(click_offset_frames))

        converted.append(ReplayEvent(adjusted, kind, Point(float(x), float(y))))

    converted.sort(key=lambda event: event.frame)
    return tuple(converted)


def _clean_anchors(events: tuple[ReplayEvent, ...]) -> list[tuple[int, Point]]:
    anchors: list[tuple[int, ReplayEvent]] = []
    if events:
        anchors.append((events[0].frame, events[0]))
    for event in events:
        if event.kind in ("click_down", "click_up"):
            anchors.append((event.frame, event))
    if events:
        anchors.append((events[-1].frame, events[-1]))
    anchors.sort(key=lambda item: item[0])
    collapsed: list[tuple[int, Point]] = []
    for frame, event in anchors:
        if collapsed and collapsed[-1][0] == frame:
            collapsed[-1] = (frame, event.point)
        else:
            collapsed.append((frame, event.point))
    return collapsed


def replay_action(events: tuple[ReplayEvent, ...], mode: str) -> dict | None:
    """Build the internal path action for a recorder replay, if any events exist."""

    if mode not in ("faithful", "clean"):
        raise SceneError(f"Unknown replay mode: {mode!r}")
    if not events:
        return None

    first = events[0].frame
    last = events[-1].frame
    if mode == "faithful":
        points = [{"x": event.point.x, "y": event.point.y} for event in events]
    else:
        points = [
            {"x": point.x, "y": point.y} for _, point in _clean_anchors(events)
        ]
    return {
        "action": "path",
        "start_frame": first,
        "duration_frames": last - first + 1,
        "easing": "linear",
        "params": {"points": points},
        "_replay_events": events,
        "_replay_mode": mode,
    }


def sample_replay(
    events: tuple[ReplayEvent, ...], mode: str, frame: int
) -> Point:
    """Sample a replay trajectory at a source-video frame."""

    if mode not in ("faithful", "clean"):
        raise SceneError(f"Unknown replay mode: {mode!r}")
    if not events:
        raise SceneError("Cannot sample an empty replay")

    if mode == "faithful":
        chosen = events[0]
        for event in events:
            if event.frame <= frame:
                chosen = event
            else:
                break
        return chosen.point

    anchors = _clean_anchors(events)
    if frame <= anchors[0][0]:
        return anchors[0][1]
    if frame >= anchors[-1][0]:
        return anchors[-1][1]
    for (left_frame, left_point), (right_frame, right_point) in zip(
        anchors, anchors[1:]
    ):
        if left_frame <= frame <= right_frame:
            if right_frame == left_frame:
                return right_point
            t = (frame - left_frame) / (right_frame - left_frame)
            return curved_point(left_point, right_point, t)
    return anchors[-1][1]
