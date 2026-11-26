import json
from fractions import Fraction
from pathlib import Path

import pytest

from core.engine import (
    ActionTiming,
    SceneError,
    compile_scene,
    load_scene,
    validate_scene,
)

ROOT = Path(__file__).resolve().parents[1]


def make_scene(actions=None, windows=None, camera=None, duration=60, policy=None):
    scene = {
        "version": 1,
        "project_name": "Test",
        "duration_frames": duration,
        "desktop": {
            "width": 800,
            "height": 600,
            "fps": 30,
            "theme": "dark",
            "wallpaper": {"type": "solid", "color": "#101010"},
        },
        "windows": windows or [],
        "cursor_actions": actions or [],
        "camera": camera or [],
    }
    if policy is not None:
        scene["cursor_policy"] = policy
    return scene


def note_window(window_id="note", start=0, end=None, rect=None, text="hello"):
    window = {
        "id": window_id,
        "type": "note",
        "style": "plain",
        "rect": rect or {"x": 100, "y": 100, "width": 200, "height": 100},
        "start_frame": start,
        "payload": {"text": text},
    }
    if end is not None:
        window["end_frame"] = end
    return window


def move_action(start, duration, point, target=None):
    action = {
        "action": "move",
        "start_frame": start,
        "duration_frames": duration,
        "params": {"point": {"x": point[0], "y": point[1]}},
    }
    if target is not None:
        action["target_window_id"] = target
    return action


def test_compile_example_scene():
    scene = load_scene(ROOT / "examples" / "code-walkthrough.json")
    compiled = compile_scene(scene)
    summary = compiled.summary()
    assert compiled.fps == Fraction(30)
    assert len(compiled.frames) == 300
    assert compiled.asset_paths == ()
    assert summary["project_name"] == "Code Walkthrough"
    assert summary["duration_frames"] == 300
    assert summary["fps"] == "30"
    assert summary["window_count"] == 3
    assert summary["sfx_counts"] == {
        "click_down": 1,
        "click_up": 1,
        "drag_start": 0,
        "keystroke": 20,
        "window_open": 3,
    }
    assert all(isinstance(action, dict) for action in summary["actions"])
    assert len(summary["actions"]) == 5


def test_load_scene_rejects_duplicate_keys(tmp_path):
    path = tmp_path / "scene.json"
    path.write_text(
        '{"version":1,"version":1,"project_name":"x","duration_frames":1,'
        '"desktop":{"width":1,"height":1,"fps":30,"theme":"dark",'
        '"wallpaper":{"type":"solid","color":"#000000"}},"windows":[],'
        '"cursor_actions":[],"camera":[]}',
        encoding="utf-8",
    )
    with pytest.raises(SceneError):
        load_scene(path)


def test_validation_rejects_unknown_references_and_reversed_selection():
    scene = make_scene(actions=[move_action(0, 10, (10, 10), target="missing")])
    with pytest.raises(SceneError):
        validate_scene(scene)

    window = note_window()
    scene = make_scene(
        windows=[window],
        actions=[
            {
                "action": "select_text",
                "target_window_id": "note",
                "start_frame": 0,
                "duration_frames": 5,
                "params": {"start": 4, "end": 1},
            }
        ],
    )
    with pytest.raises(SceneError):
        validate_scene(scene)

    scene = make_scene(
        windows=[window],
        camera=[
            {
                "mode": "pan_zoom",
                "start_frame": 0,
                "end_frame": 5,
                "target_window_id": "missing",
            }
        ],
    )
    with pytest.raises(SceneError):
        validate_scene(scene)

    scene = make_scene(
        windows=[window],
        camera=[
            {
                "mode": "pan_zoom",
                "start_frame": 0,
                "end_frame": 5,
                "dof_target_window_id": "missing",
            }
        ],
    )
    with pytest.raises(SceneError):
        validate_scene(scene)


def test_compile_reports_missing_asset_path(tmp_path):
    scene = make_scene(
        windows=[
            {
                "id": "media",
                "type": "media",
                "style": "plain",
                "rect": {"x": 0, "y": 0, "width": 100, "height": 100},
                "start_frame": 0,
                "payload": {"path": "missing.png"},
            }
        ]
    )
    with pytest.raises(SceneError) as error:
        compile_scene(scene, asset_root=tmp_path)
    assert "missing.png" in str(error.value)


def test_asset_paths_are_sorted_deduplicated_and_absolute(tmp_path):
    asset = tmp_path / "clip.png"
    asset.write_bytes(b"x")
    windows = [
        {
            "id": "a",
            "type": "media",
            "style": "plain",
            "rect": {"x": 0, "y": 0, "width": 100, "height": 100},
            "start_frame": 0,
            "payload": {"path": "clip.png"},
        },
        {
            "id": "b",
            "type": "media",
            "style": "plain",
            "rect": {"x": 0, "y": 0, "width": 100, "height": 100},
            "start_frame": 10,
            "payload": {"path": "clip.png"},
        },
    ]
    compiled = compile_scene(make_scene(windows=windows), asset_root=tmp_path)
    assert compiled.asset_paths == (asset.resolve(),)


def test_preempt_and_queue_policies_are_reflected_in_summary():
    actions = [move_action(0, 20, (100, 100)), move_action(10, 20, (700, 500))]
    preempt = compile_scene(make_scene(actions=actions, policy="preempt"))
    queue = compile_scene(make_scene(actions=actions, policy="queue"))

    assert [action.status for action in preempt.actions] == ["preempted", "scheduled"]
    assert [(action.start, action.end) for action in preempt.actions] == [(0, 10), (10, 30)]
    assert [action.status for action in queue.actions] == ["scheduled", "queued"]
    assert [(action.start, action.end) for action in queue.actions] == [(0, 20), (20, 40)]
    assert preempt.summary()["collisions_fixed"] == 1
    assert queue.summary()["collisions_fixed"] == 1


def test_move_curve_endpoints_and_hold():
    scene = make_scene(actions=[move_action(5, 4, (700, 500))])
    compiled = compile_scene(scene)
    assert compiled.frames[4].cursor.position.x == 400.0
    assert compiled.frames[4].cursor.position.y == 300.0
    assert compiled.frames[5].cursor.position.x == pytest.approx(400.0)
    assert compiled.frames[5].cursor.position.y == pytest.approx(300.0)
    assert compiled.frames[8].cursor.position.x == pytest.approx(700.0)
    assert compiled.frames[8].cursor.position.y == pytest.approx(500.0)
    assert compiled.frames[9].cursor.position.x == pytest.approx(700.0)
    assert compiled.frames[8].cursor.visible is True


def test_cancelled_drag_freezes_geometry_and_releases_before_new_press():
    scene = make_scene(
        windows=[note_window()],
        actions=[
            {
                "action": "drag",
                "target_window_id": "note",
                "start_frame": 10,
                "duration_frames": 20,
                "params": {"point": {"x": 300, "y": 250}},
            },
            move_action(20, 10, (700, 500)),
        ],
    )
    compiled = compile_scene(scene)
    assert compiled.frames[18].cursor.down is True
    assert compiled.frames[19].cursor.down is True
    assert compiled.frames[19].windows[0].rect.x > 100
    frozen = compiled.frames[20].windows[0].rect
    assert frozen == compiled.frames[19].windows[0].rect
    assert compiled.frames[20].cursor.down is False
    assert compiled.frames[21].cursor.scale == 1.0
    assert [event.kind for event in compiled.sfx] == [
        "window_open",
        "click_down",
        "drag_start",
        "click_up",
    ]
    assert compiled.sfx[-1].frame == 20


def test_cancelled_type_keeps_partial_text_and_stops_changes():
    scene = make_scene(
        windows=[note_window(text="")],
        actions=[
            {
                "action": "type",
                "target_window_id": "note",
                "start_frame": 0,
                "duration_frames": 20,
                "params": {"text": "abcdefghij"},
            },
            move_action(10, 5, (700, 500)),
        ],
    )
    compiled = compile_scene(scene)
    assert compiled.frames[9].windows[0].text == "ab"
    assert compiled.frames[10].windows[0].text == "ab"
    assert compiled.frames[19].windows[0].text == "ab"
    assert [event.frame for event in compiled.sfx if event.kind == "keystroke"] == [8, 9]


def test_window_transitions_opacity_and_z_order():
    windows = [
        note_window("first", start=0, end=20),
        note_window("second", start=10),
    ]
    windows[0]["entrance"] = {"type": "fade", "duration_frames": 12}
    scene = make_scene(windows=windows, duration=30)
    compiled = compile_scene(scene)

    def by_id(frame, window_id):
        return next(window for window in compiled.frames[frame].windows if window.id == window_id)

    assert by_id(0, "first").opacity == 0.0
    assert by_id(11, "first").opacity == pytest.approx(1.0)
    assert by_id(19, "first").opacity == pytest.approx(1.0)
    assert by_id(20, "first").opacity == 0.0
    assert by_id(10, "second").z > by_id(10, "first").z
    assert [window.id for window in compiled.frames[15].windows] == ["first", "second"]


def test_scroll_and_selection_mutations():
    code = {
        "id": "code",
        "type": "code",
        "style": "plain",
        "rect": {"x": 0, "y": 0, "width": 300, "height": 200},
        "start_frame": 0,
        "payload": {"text": "one\ntwo\nthree"},
    }
    actions = [
        {
            "action": "scroll",
            "target_window_id": "code",
            "start_frame": 0,
            "duration_frames": 5,
            "params": {"lines": 10},
        },
        {
            "action": "select_text",
            "target_window_id": "code",
            "start_frame": 10,
            "duration_frames": 5,
            "params": {"start": 1, "end": 99},
        },
    ]
    compiled = compile_scene(make_scene(windows=[code], actions=actions))
    code_state = compiled.frames[4].windows[0]
    assert code_state.scroll_line == 3
    assert compiled.frames[14].windows[0].selection == (1, 13)


def write_recording_assets(directory):
    (directory / "take.mp4").write_bytes(b"video")
    (directory / "log.json").write_text(
        json.dumps(
            {
                "version": 1,
                "events": [
                    {"frame": 0, "type": "move", "x": 0, "y": 0},
                    {"frame": 10, "type": "move", "x": 200, "y": 150},
                    {"frame": 10, "type": "click_down", "x": 200, "y": 150},
                    {"frame": 12, "type": "click_up", "x": 200, "y": 150},
                    {"frame": 20, "type": "move", "x": 400, "y": 300},
                ],
            }
        ),
        encoding="utf-8",
    )


def recording_scene(mode, extra_actions=None):
    return make_scene(
        windows=[
            {
                "id": "rec",
                "type": "recording",
                "style": "plain",
                "rect": {"x": 100, "y": 50, "width": 400, "height": 300},
                "start_frame": 5,
                "payload": {
                    "video_path": "take.mp4",
                    "log_path": "log.json",
                    "mode": mode,
                },
            }
        ],
        actions=extra_actions or [],
        duration=40,
    )


def test_replay_faithful_vs_clean_and_collision(tmp_path):
    write_recording_assets(tmp_path)
    faithful = compile_scene(
        recording_scene("faithful", [move_action(30, 5, (700, 500))]),
        asset_root=tmp_path,
    )
    clean = compile_scene(recording_scene("clean"), asset_root=tmp_path)

    assert faithful.frames[8].cursor.position.x == pytest.approx(100.0)
    assert faithful.frames[8].cursor.position.y == pytest.approx(50.0)
    assert clean.frames[8].cursor.position.x != pytest.approx(100.0)
    assert faithful.frames[4].cursor.visible is False
    assert faithful.frames[5].cursor.visible is True
    assert faithful.actions[-1].action == "path"
    assert faithful.summary()["actions"][-1]["index"] == 1

    collided = compile_scene(
        recording_scene("faithful", [move_action(16, 5, (700, 500))]),
        asset_root=tmp_path,
    )
    replay = collided.actions[-1]
    assert replay.status == "preempted"
    assert (replay.start, replay.end) == (5, 16)
    kinds = [(event.frame, event.kind) for event in collided.sfx]
    assert (15, "click_down") in kinds
    assert (16, "click_up") in kinds
    assert collided.frames[16].cursor.down is False


def test_action_timing_is_frozen():
    timing = ActionTiming(0, "move", None, 3, 3, 9, "scheduled")
    with pytest.raises(Exception):
        timing.start = 4


def test_queued_replay_keeps_trajectory_and_clicks_together(tmp_path):
    write_recording_assets(tmp_path)
    scene = recording_scene("faithful", [move_action(0, 10, (700, 500))])
    scene["cursor_policy"] = "queue"
    compiled = compile_scene(scene, asset_root=tmp_path)

    assert compiled.actions[-1].start == 10
    assert compiled.frames[19].cursor.position.x == 100
    assert compiled.frames[20].cursor.position.x == 300
    assert [(cue.frame, cue.kind) for cue in compiled.sfx if cue.kind.startswith("click")] == [
        (20, "click_down"),
        (22, "click_up"),
    ]


def test_filter_region_stays_window_relative_and_can_be_cleared_after_drag():
    region = {"x": 10, "y": 15, "width": 35, "height": 40}
    actions = [
        {
            "action": "filter", "target_window_id": "note",
            "start_frame": 0, "duration_frames": 1,
            "params": {"mode": "blur", "rect": region},
        },
        {
            "action": "drag", "target_window_id": "note",
            "start_frame": 2, "duration_frames": 6,
            "params": {"point": {"x": 300, "y": 200}},
        },
        {
            "action": "filter", "target_window_id": "note",
            "start_frame": 8, "duration_frames": 1,
            "params": {"mode": "off", "rect": region},
        },
    ]
    compiled = compile_scene(make_scene(actions=actions, windows=[note_window()]))
    assert compiled.frames[7].windows[0].rect.x == 300
    assert compiled.frames[7].windows[0].filters[0].rect.x == 10
    assert not compiled.frames[8].windows[0].filters
