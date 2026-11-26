import pytest

from core.camera_solver import solve_camera
from core.engine import CameraState, CursorState, Point, Rect, WindowState


DESKTOP = {"width": 1000, "height": 1000}


def win(window_id, rect=(100.0, 100.0, 200.0, 100.0), opacity=1.0):
    return WindowState(
        id=window_id,
        rect=Rect(*rect),
        opacity=opacity,
        z=1,
        text="",
        scroll_line=1,
        highlight_line=None,
        selection=None,
        filters=(),
        message_count=0,
        speaking=(),
    )


def cursor(x, y, visible=True):
    return CursorState(position=Point(x, y), visible=visible)


def run(cues, windows_by_frame, cursors):
    return solve_camera(DESKTOP, cues, windows_by_frame, cursors)


def test_default_camera_holds_canvas_center():
    windows = [tuple() for _ in range(5)]
    cursors = [cursor(0, 0) for _ in range(5)]
    cameras = run([], windows, cursors)
    assert len(cameras) == 5
    assert cameras[0] == CameraState(center=Point(500.0, 500.0), zoom=1.0)


def test_pan_zoom_interpolates_center_zoom_and_effects():
    cue = {
        "mode": "pan_zoom",
        "start_frame": 0,
        "end_frame": 5,
        "center": {"x": 100, "y": 50},
        "zoom": 2.0,
        "vignette": 0.5,
        "lens_blur": 3.0,
        "easing": "linear",
    }
    windows = [(win("a"),) for _ in range(5)]
    cursors = [cursor(500, 500) for _ in range(5)]
    cameras = run([cue], windows, cursors)
    assert cameras[0].center == Point(500.0, 500.0)
    assert cameras[0].zoom == pytest.approx(1.0)
    assert cameras[4].center == Point(100.0, 50.0)
    assert cameras[4].zoom == pytest.approx(2.0)
    assert cameras[4].vignette == pytest.approx(0.5)
    assert cameras[4].lens_blur == pytest.approx(3.0)
    assert cameras[4].focus_weights == (("a", 0.0),)


def test_push_in_tracks_presented_window_center():
    cue = {
        "mode": "push_in",
        "target_window_id": "a",
        "start_frame": 0,
        "end_frame": 5,
        "zoom": 1.5,
        "easing": "linear",
    }
    windows = [(win("a", (100.0, 200.0, 200.0, 100.0)),)] * 5
    cursors = [cursor(500, 500) for _ in range(5)]
    cameras = run([cue], windows, cursors)
    assert cameras[0].center == Point(500.0, 500.0)
    assert cameras[4].center == Point(200.0, 250.0)
    assert cameras[4].zoom == pytest.approx(1.5)


def test_follow_cursor_deadzone_and_smoothing():
    cue = {
        "mode": "follow_cursor",
        "start_frame": 0,
        "end_frame": 10,
        "zoom": 2.0,
        "deadzone": 0.1,
        "smoothing": 0.2,
        "easing": "linear",
    }
    windows = [tuple() for _ in range(10)]
    cursors = [cursor(510, 500)] * 5 + [cursor(900, 500)] * 5
    cameras = run([cue], windows, cursors)
    assert cameras[4].center.x == pytest.approx(500.0)
    assert 500.0 < cameras[5].center.x < 900.0
    assert cameras[5].center.x == pytest.approx(567.1, abs=0.5)
    assert cameras[9].center.x > cameras[5].center.x

    hidden = run([cue], windows, [cursor(900, 500, visible=False)] * 10)
    assert hidden[9].center.x == pytest.approx(500.0)


def test_focus_weights_target_and_no_dof():
    cue = {
        "mode": "pan_zoom",
        "start_frame": 0,
        "end_frame": 5,
        "dof_target_window_id": "a",
        "dof_blur": 6.0,
        "easing": "linear",
    }
    windows = [(win("a"), win("b")) for _ in range(5)]
    cursors = [cursor(500, 500) for _ in range(5)]
    cameras = run([cue], windows, cursors)
    weights = dict(cameras[4].focus_weights)
    assert weights == {"a": 0.0, "b": 6.0}

    no_dof = dict(cue)
    no_dof.pop("dof_target_window_id")
    cameras = run([no_dof], windows, cursors)
    assert dict(cameras[4].focus_weights) == {"a": 0.0, "b": 0.0}


def test_shake_is_deterministic_and_zero_in_gaps():
    cue = {
        "mode": "pan_zoom",
        "start_frame": 1,
        "end_frame": 6,
        "shake_px": 10.0,
        "easing": "linear",
    }
    windows = [tuple() for _ in range(10)]
    cursors = [cursor(500, 500) for _ in range(10)]
    first = run([cue], windows, cursors)
    second = run([cue], windows, cursors)
    assert first == second
    assert first[0].center == Point(500.0, 500.0)
    assert first[1].center == Point(500.0, 500.0)
    assert first[3].center != Point(500.0, 500.0)
    assert first[6].center == Point(500.0, 500.0)
    assert first[9].center == Point(500.0, 500.0)
