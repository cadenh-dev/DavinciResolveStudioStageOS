import json
from fractions import Fraction

import pytest

from core.cursor_solver import (
    ReplayEvent,
    curved_point,
    ease,
    load_action_log,
    replay_action,
    resolve_actions,
    sample_replay,
)
from core.engine import Point, SceneError


def test_ease_functions_and_clamping():
    assert ease("linear", 0.25) == pytest.approx(0.25)
    assert ease("smoothstep", 0.5) == pytest.approx(0.5)
    assert ease("ease_in", 0.5) == pytest.approx(0.25)
    assert ease("ease_out", 0.5) == pytest.approx(0.75)
    assert ease("ease_in_out", 0.25) == pytest.approx(0.125)
    assert ease("ease_in_out", 0.75) == pytest.approx(0.875)
    assert ease("minimum_jerk", 0.0) == 0.0
    assert ease("minimum_jerk", 1.0) == 1.0
    assert ease("linear", 2.0) == 1.0
    assert ease("linear", -2.0) == 0.0
    with pytest.raises(SceneError):
        ease("bogus", 0.5)


def test_curved_point_hits_endpoints_and_bends():
    start = Point(0.0, 0.0)
    end = Point(100.0, 0.0)
    assert curved_point(start, end, 0.0) == start
    assert curved_point(start, end, 1.0) == end
    middle = curved_point(start, end, 0.5)
    assert middle.x == pytest.approx(50.0)
    assert abs(middle.y) > 1.0
    straight = curved_point(start, end, 0.5, bend=0.0)
    assert straight.y == pytest.approx(0.0, abs=1e-9)


def test_resolve_actions_preempts_previous_interval():
    actions = [
        {"action": "move", "start_frame": 0, "duration_frames": 20, "params": {"point": {"x": 1, "y": 1}}},
        {"action": "move", "start_frame": 10, "duration_frames": 20, "params": {"point": {"x": 2, "y": 2}}},
    ]
    timings = resolve_actions(actions, "preempt", 100)
    assert [t.status for t in timings] == ["preempted", "scheduled"]
    assert (timings[0].start, timings[0].end) == (0, 10)
    assert (timings[1].start, timings[1].end) == (10, 30)
    assert [t.index for t in timings] == [0, 1]


def test_resolve_actions_ties_keep_later_and_drop_earlier():
    actions = [
        {"action": "move", "start_frame": 10, "duration_frames": 5, "params": {"point": {"x": 1, "y": 1}}},
        {"action": "park", "start_frame": 10, "duration_frames": 5, "params": {"point": {"x": 2, "y": 2}}},
    ]
    timings = resolve_actions(actions, "preempt", 100)
    assert timings[0].status == "dropped"
    assert (timings[0].start, timings[0].end) == (10, 10)
    assert timings[1].status == "scheduled"
    assert (timings[1].start, timings[1].end) == (10, 15)


def test_resolve_actions_queue_shifts_and_preserves_duration():
    actions = [
        {"action": "move", "start_frame": 0, "duration_frames": 20, "params": {"point": {"x": 1, "y": 1}}},
        {"action": "move", "start_frame": 10, "duration_frames": 20, "params": {"point": {"x": 2, "y": 2}}},
        {"action": "move", "start_frame": 50, "duration_frames": 5, "params": {"point": {"x": 3, "y": 3}}},
    ]
    timings = resolve_actions(actions, "queue", 100)
    assert [t.status for t in timings] == ["scheduled", "queued", "scheduled"]
    assert (timings[1].start, timings[1].end) == (20, 40)
    assert (timings[2].start, timings[2].end) == (50, 55)


def test_resolve_actions_drops_out_of_scene():
    actions = [
        {"action": "move", "start_frame": 120, "duration_frames": 5, "params": {"point": {"x": 1, "y": 1}}}
    ]
    timing = resolve_actions(actions, "preempt", 100)[0]
    assert timing.status == "dropped"
    assert (timing.start, timing.end) == (100, 100)


def test_load_action_log_time_ms_and_click_offset(tmp_path):
    log = tmp_path / "log.json"
    log.write_text(
        json.dumps(
            {
                "version": 1,
                "events": [
                    {"frame": 4, "type": "move", "x": 0, "y": 0},
                    {"time_ms": 150, "type": "click_down", "x": 1, "y": 2},
                    {"time_ms": 350, "type": "click_up", "x": 3, "y": 4},
                ],
            }
        ),
        encoding="utf-8",
    )
    events = load_action_log(log, Fraction(10), click_offset_frames=-2)
    assert [(event.frame, event.kind) for event in events] == [
        (0, "click_down"),
        (2, "click_up"),
        (4, "move"),
    ]
    assert events[0].point == Point(1.0, 2.0)
    # Moves are not shifted; clicks clamp at zero after the offset.
    assert events[2].frame == 4


def test_load_action_log_rejects_unknown_container(tmp_path):
    log = tmp_path / "log.json"
    log.write_text(json.dumps({"version": 2, "events": []}), encoding="utf-8")
    with pytest.raises(SceneError) as error:
        load_action_log(log, Fraction(30))
    assert "version" in str(error.value) or "container" in str(error.value)


def test_replay_action_shape_and_empty():
    events = (
        ReplayEvent(2, "move", Point(0.0, 0.0)),
        ReplayEvent(5, "click_down", Point(10.0, 4.0)),
    )
    action = replay_action(events, "faithful")
    assert action is not None
    assert action["action"] == "path"
    assert action["start_frame"] == 2
    assert action["duration_frames"] == 4
    assert action["_replay_events"] == events
    assert action["_replay_mode"] == "faithful"
    assert replay_action(tuple(), "clean") is None
    with pytest.raises(SceneError):
        replay_action(events, "bogus")


def test_sample_replay_faithful_holds_previous():
    events = (
        ReplayEvent(0, "move", Point(0.0, 0.0)),
        ReplayEvent(5, "click_down", Point(5.0, 5.0)),
        ReplayEvent(10, "move", Point(10.0, 0.0)),
    )
    assert sample_replay(events, "faithful", -5) == Point(0.0, 0.0)
    assert sample_replay(events, "faithful", 4) == Point(0.0, 0.0)
    assert sample_replay(events, "faithful", 5) == Point(5.0, 5.0)
    assert sample_replay(events, "faithful", 9) == Point(5.0, 5.0)
    assert sample_replay(events, "faithful", 50) == Point(10.0, 0.0)


def test_sample_replay_clean_anchors_and_collapsed_frames():
    events = (
        ReplayEvent(0, "move", Point(0.0, 0.0)),
        ReplayEvent(0, "move", Point(1.0, 1.0)),
        ReplayEvent(0, "click_down", Point(2.0, 2.0)),
        ReplayEvent(5, "move", Point(5.0, 5.0)),
    )
    assert sample_replay(events, "clean", 0) == Point(2.0, 2.0)
    assert sample_replay(events, "clean", 5) == Point(5.0, 5.0)
    midpoint = sample_replay(events, "clean", 2)
    assert midpoint.x != pytest.approx(3.5)
    with pytest.raises(SceneError):
        sample_replay(events, "bogus", 0)
