"""End-to-end MCP tool tests over the official SDK in-process transport."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from mcp.shared.memory import create_connected_server_and_client_session

import test_builder
from mcp_server import server
from resolve_plugin.scripts import stageos_builder as builder

WALLPAPER = {"type": "solid", "color": "#DCE5EC"}


def _scene_args(**overrides):
    args = {
        "project_name": "Scene",
        "width": 1920,
        "height": 1080,
        "fps": 30,
        "theme": "light",
        "wallpaper": dict(WALLPAPER),
        "dock_enabled": False,
    }
    args.update(overrides)
    return args


def _window_args(**overrides):
    args = {
        "window_id": "note",
        "type": "note",
        "style": "plain",
        "x": 100,
        "y": 100,
        "width": 400,
        "height": 300,
        "start_frame": 0,
        "entrance": "fade",
        "payload": {"text": "Hello"},
        "title": "Note",
    }
    args.update(overrides)
    return args


def call_tools(calls):
    """Run (tool, arguments) pairs over one in-process SDK session."""

    async def run():
        async with create_connected_server_and_client_session(server.mcp) as client:
            results = []
            for name, arguments in calls:
                result = await client.call_tool(name, arguments)
                text = result.content[0].text if result.content else ""
                results.append((result.isError, text))
            return results

    return asyncio.run(run())


def payload(call):
    is_error, text = call
    assert not is_error, text
    return json.loads(text)


def run_ok(results):
    for is_error, text in results:
        assert not is_error, text
    return [json.loads(text) for _, text in results]


def error_text(call):
    is_error, text = call
    assert is_error, text
    return text


@pytest.fixture
def workdir(tmp_path, monkeypatch):
    monkeypatch.setenv("STAGEOS_DRAFT_PATH", str(tmp_path / "state" / "draft.json"))
    monkeypatch.setenv("STAGEOS_ASSET_ROOT", str(tmp_path))
    server._reset_for_tests()
    try:
        yield tmp_path
    finally:
        server._reset_for_tests()


# ---------------------------------------------------------------------------
# All seven tools


def test_all_seven_tools_end_to_end(workdir):
    created = payload(
        call_tools(
            [("create_desktop_scene", _scene_args(duration_frames=600))]
        )[0]
    )
    assert created["duration_frames"] == 600

    results = call_tools(
        [
            (
                "spawn_window",
                _window_args(
                    window_id="editor",
                    type="code",
                    style="bar",
                    width=900,
                    height=560,
                    payload={
                        "language": "python",
                        "line_numbers": True,
                        "text": "def greet(name):\n    return name",
                        "highlight": [{"frame": 40, "line": 1}],
                    },
                    title="greet.py",
                ),
            ),
            (
                "queue_cursor_action",
                {
                    "action": "type",
                    "target_window_id": "editor",
                    "start_frame": 10,
                    "duration_frames": 30,
                    "params": {"text": "hello"},
                },
            ),
            (
                "set_virtual_camera",
                {
                    "mode": "push_in",
                    "target_window_id": "editor",
                    "zoom": 1.2,
                    "dof_blur": 4,
                    "start_frame": 50,
                    "end_frame": 90,
                    "options": {"shake_px": 1.5, "vignette": 0.1},
                },
            ),
            ("validate_and_preview_timeline", {}),
        ]
    )
    spawned = payload(results[0])
    assert spawned["window_id"] == "editor"
    assert payload(results[1])["duration_frames"] == 30
    camera = payload(results[2])
    assert camera["index"] == 0

    preview = payload(results[3])
    assert preview["duration_frames"] == 600
    assert preview["window_count"] == 1
    assert preview["sfx_counts"]["keystroke"] == 5


def test_import_action_log_tool(workdir):
    video = workdir / "clip tap.mp4"
    video.write_bytes(b"video")
    log = workdir / "take log.json"
    log.write_text(
        json.dumps(
            {
                "version": 1,
                "events": [
                    {"frame": 0, "type": "move", "x": 10, "y": 10},
                    {"frame": 400, "type": "move", "x": 100, "y": 200},
                    {"frame": 405, "type": "click_down", "x": 100, "y": 200},
                    {"frame": 405, "type": "click_up", "x": 100, "y": 200},
                ],
            }
        ),
        encoding="utf-8",
    )

    create = payload(
        call_tools([("create_desktop_scene", _scene_args())])[0]
    )
    assert create["duration_frames"] == 300
    results = call_tools(
        [
            (
                "import_action_log",
                {
                    "video_path": "clip tap.mp4",
                    "log_path": "take log.json",
                    "mode": "clean",
                    "click_offset_frames": 5,
                },
            ),
            ("validate_and_preview_timeline", {}),
        ]
    )
    imported = payload(results[0])
    preview = payload(results[1])

    assert imported["window_id"] == "recording-1"
    assert imported["last_event_frame"] == 410
    assert preview["duration_frames"] == 411
    assert preview["window_count"] == 1
    draft = json.loads((workdir / "state" / "draft.json").read_text())
    saved = draft["scene"]["windows"][0]
    assert saved["payload"]["video_path"] == "clip tap.mp4"
    assert saved["payload"]["log_path"] == "take log.json"
    assert saved["rect"] == {"x": 192.0, "y": 108.0, "width": 1536.0, "height": 864.0}
    assert draft["duration_is_explicit"] is False


# ---------------------------------------------------------------------------
# Duration, persistence and rollback


def test_inferred_duration_and_explicit_bounds(workdir):
    create = payload(
        call_tools(
            [("create_desktop_scene", _scene_args(fps="30000/1001"))]
        )[0]
    )
    assert create["duration_frames"] == 300
    assert create["fps"] == "30000/1001"

    bad = call_tools(
        [
            (
                "create_desktop_scene",
                _scene_args(fps="29.97"),
            )
        ]
    )[0]
    assert "exact positive rational" in error_text(bad)

    zero = call_tools(
        [("create_desktop_scene", _scene_args(duration_frames=0))]
    )[0]
    assert "at least 1" in error_text(zero)

    payload(call_tools([("create_desktop_scene", _scene_args(duration_frames=5))])[0])
    beyond = call_tools(
        [("spawn_window", _window_args(start_frame=5))]
    )[0]
    assert "outside" in error_text(beyond).lower() or "duration" in error_text(
        beyond
    ).lower()

    preview = payload(call_tools([("validate_and_preview_timeline", {})])[0])
    assert preview["duration_frames"] == 5
    assert preview["window_count"] == 0


def test_atomic_persistence_and_reload(workdir):
    run_ok(
        call_tools(
            [
                ("create_desktop_scene", _scene_args(duration_frames=120)),
                ("spawn_window", _window_args()),
            ]
        )
    )
    draft_path = workdir / "state" / "draft.json"
    document = json.loads(draft_path.read_text(encoding="utf-8"))
    assert document["version"] == 1
    assert document["duration_is_explicit"] is True
    assert document["scene"]["windows"][0]["id"] == "note"

    server._reset_for_tests()
    preview = payload(call_tools([("validate_and_preview_timeline", {})])[0])
    assert preview["window_count"] == 1
    assert preview["duration_frames"] == 120


def test_persistence_failure_rolls_back(workdir, monkeypatch):
    run_ok(
        call_tools(
            [
                ("create_desktop_scene", _scene_args(duration_frames=120)),
                ("spawn_window", _window_args()),
            ]
        )
    )
    before = (workdir / "state" / "draft.json").read_text(encoding="utf-8")

    original = server._write_draft

    def boom(state):
        raise OSError("disk full")

    monkeypatch.setattr(server, "_write_draft", boom)
    failed = call_tools([("spawn_window", _window_args(window_id="second"))])[0]
    assert "disk full" in error_text(failed)
    monkeypatch.setattr(server, "_write_draft", original)

    preview = payload(call_tools([("validate_and_preview_timeline", {})])[0])
    assert preview["window_count"] == 1
    assert (workdir / "state" / "draft.json").read_text(encoding="utf-8") == before


def test_corrupt_persisted_draft_rejected(workdir):
    path = workdir / "state" / "draft.json"
    path.parent.mkdir(parents=True)
    path.write_text("{not json", encoding="utf-8")
    result = call_tools([("validate_and_preview_timeline", {})])[0]
    assert "Corrupt StageOS draft" in error_text(result)

    path.write_text(
        json.dumps({"version": 1, "scene": {}, "duration_is_explicit": "yes"}),
        encoding="utf-8",
    )
    server._reset_for_tests()
    result = call_tools([("validate_and_preview_timeline", {})])[0]
    assert "duration_is_explicit" in error_text(result)


def test_invalid_mutations_preserve_previous_draft(workdir):
    run_ok(
        call_tools(
            [
                ("create_desktop_scene", _scene_args(duration_frames=600)),
                ("spawn_window", _window_args(window_id="note")),
                (
                    "queue_cursor_action",
                    {
                        "action": "type",
                        "target_window_id": "note",
                        "start_frame": 10,
                        "duration_frames": 20,
                        "params": {"text": "ok"},
                    },
                ),
            ]
        )
    )
    baseline = payload(call_tools([("validate_and_preview_timeline", {})])[0])

    duplicate = call_tools(
        [("spawn_window", _window_args(window_id="note"))]
    )[0]
    assert "duplicate" in error_text(duplicate).lower()

    bad_params = call_tools(
        [
            (
                "queue_cursor_action",
                {
                    "action": "type",
                    "target_window_id": "note",
                    "start_frame": 40,
                    "duration_frames": 20,
                    "params": {},
                },
            )
        ]
    )[0]
    assert bad_params[0] is True

    preview = payload(call_tools([("validate_and_preview_timeline", {})])[0])
    assert preview["window_count"] == baseline["window_count"]
    assert len(preview["actions"]) == len(baseline["actions"])


def test_preview_never_calls_resolve(workdir, monkeypatch):
    run_ok(
        call_tools(
            [
                ("create_desktop_scene", _scene_args()),
                ("spawn_window", _window_args()),
            ]
        )
    )

    def forbidden(*args, **kwargs):
        raise AssertionError("preview must not connect to Resolve")

    monkeypatch.setattr(builder, "connect_resolve", forbidden)
    preview = payload(call_tools([("validate_and_preview_timeline", {})])[0])
    assert preview["project_name"] == "Scene"


def test_draft_path_is_absolute_and_asset_root_used(workdir, monkeypatch):
    monkeypatch.chdir(workdir)
    monkeypatch.setenv("STAGEOS_DRAFT_PATH", "relative/draft.json")
    server._reset_for_tests()
    payload(call_tools([("create_desktop_scene", _scene_args())])[0])
    assert (workdir / "relative" / "draft.json").is_file()


# ---------------------------------------------------------------------------
# Camera and build


def test_camera_options_and_overlap(workdir):
    run_ok(
        call_tools(
            [
                ("create_desktop_scene", _scene_args(duration_frames=600)),
                ("spawn_window", _window_args(window_id="note")),
                ("spawn_window", _window_args(window_id="other", x=600)),
            ]
        )
    )
    first = payload(
        call_tools(
            [
                (
                    "set_virtual_camera",
                    {
                        "mode": "push_in",
                        "target_window_id": "note",
                        "zoom": 1.4,
                        "dof_blur": 6,
                        "start_frame": 10,
                        "end_frame": 60,
                        "options": {
                            "center": {"x": 300, "y": 200},
                            "deadzone": 0.1,
                            "smoothing": 0.3,
                            "lens_blur": 2,
                        },
                    },
                )
            ]
        )[0]
    )
    assert first["index"] == 0

    draft = json.loads((workdir / "state" / "draft.json").read_text())
    cue = draft["scene"]["camera"][0]
    assert cue["center"] == {"x": 300, "y": 200}
    assert cue["deadzone"] == 0.1
    assert cue["dof_target_window_id"] == "note"

    overlap = call_tools(
        [
            (
                "set_virtual_camera",
                {
                    "mode": "pan_zoom",
                    "target_window_id": None,
                    "zoom": 1,
                    "dof_blur": 0,
                    "start_frame": 50,
                    "end_frame": 90,
                },
            )
        ]
    )[0]
    assert overlap[0] is True
    preview = payload(call_tools([("validate_and_preview_timeline", {})])[0])
    assert preview["duration_frames"] == 600


def test_build_in_resolve_uses_builder_and_fake_resolve(workdir, monkeypatch):
    run_ok(
        call_tools(
            [
                ("create_desktop_scene", _scene_args(duration_frames=48)),
                ("spawn_window", _window_args()),
                (
                    "queue_cursor_action",
                    {
                        "action": "type",
                        "target_window_id": "note",
                        "start_frame": 5,
                        "duration_frames": 20,
                        "params": {"text": "Hi"},
                    },
                ),
            ]
        )
    )

    project = test_builder.FakeProject()
    project.media_pool.wav_frames = 48
    resolve = test_builder.FakeResolve(project)
    monkeypatch.setattr(builder, "_INJECTED_RESOLVE", resolve)
    def fake_carrier(path, width, height, rate, frames):
        Path(path).write_bytes(b"carrier")
        return Path(path)

    monkeypatch.setattr(builder, "_generate_carrier", fake_carrier)
    monkeypatch.setattr(
        builder, "_sfx_directory", lambda output_root: workdir / "sfx"
    )
    monkeypatch.setenv("STAGEOS_OUTPUT_DIR", str(workdir / "builds"))

    built = payload(
        call_tools([("build_in_resolve", {"timeline_name": "StageOS Build"})])[0]
    )
    assert built["timeline_name"] == "StageOS Build"
    assert built["duration_frames"] == 48
    assert built["sfx_count"] >= 1
    assert Path(built["comp_path"]).is_file()
    assert Path(built["setting_path"]).is_file()

    timeline = test_builder._find_timeline(project, "StageOS Build")
    entries = [entry for call in timeline.append_calls for entry in call]
    assert any(entry.get("mediaType") == 1 for entry in entries)
    assert any(entry.get("mediaType") == 2 for entry in entries)
    assert project.manager.save_calls == 1
