"""End-to-end Fusion serialization checks for compiled StageOS scenes."""

from __future__ import annotations

import re
from pathlib import Path

from core.engine import compile_scene, load_scene
from resolve_plugin.serializer import compile_fusion, write_fusion

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples" / "code-walkthrough.json"


def _sample():
    scene = load_scene(EXAMPLE)
    return compile_scene(scene, asset_root=EXAMPLE.parent)


def _block(text: str, header: str) -> str:
    """Return the balanced-brace Lua node block that starts at ``header``."""
    start = text.index(header)
    opening = text.index("{", start)
    depth = 0
    for index in range(opening, len(text)):
        if text[index] == "{":
            depth += 1
        elif text[index] == "}":
            depth -= 1
            if depth == 0:
                return text[start : index + 1].lstrip()
    raise AssertionError("unbalanced Lua block for %s" % header)


def _keys(text: str) -> list[tuple[int, float]]:
    return [
        (int(frame), float(value))
        for frame, value in re.findall(r"\[(\d+)\] = \{ ([\d.]+)", text)
    ]


def _step_value(keys: list[tuple[int, float]], frame: int) -> float:
    value = keys[0][1]
    for key_frame, key_value in keys:
        if key_frame > frame:
            break
        value = key_value
    return value


def _scene(windows, actions=(), camera=(), duration=40):
    return {
        "version": 1,
        "project_name": "Compiled Features",
        "duration_frames": duration,
        "desktop": {
            "width": 640,
            "height": 360,
            "fps": 30,
            "theme": "light",
            "wallpaper": {"type": "solid", "color": "#DCE5EC"},
        },
        "cursor_policy": "preempt",
        "windows": list(windows),
        "cursor_actions": list(actions),
        "camera": list(camera),
    }


def _note(window_id="n", rect=None, title="Note"):
    return {
        "id": window_id,
        "type": "note",
        "style": "plain",
        "title": title,
        "rect": rect or {"x": 100, "y": 50, "width": 300, "height": 200},
        "start_frame": 0,
        "payload": {"text": ""},
    }


def test_sample_loads_compiles_and_writes_settings(tmp_path):
    compiled = _sample()
    graph = compile_fusion(compiled)
    setting_path, comp_path = write_fusion(compiled, tmp_path / "fusion")

    assert setting_path.name == "scene.setting"
    assert comp_path.name == "scene.comp"
    written = setting_path.read_text(encoding="utf-8")
    assert written == graph.settings
    assert written.startswith("{\n  Tools = ordered() {")
    assert written.rstrip().endswith('ActiveTool = "MediaOut1"\n}')
    assert "Composition {" in comp_path.read_text(encoding="utf-8")


def test_single_cursor_feeds_camera_and_media_out():
    settings = compile_fusion(_sample()).settings
    assert settings.count("StageOSCursor = Fuse.StageOSCursor") == 1

    camera = _block(settings, "\n      Camera = ")
    assert 'Input = Input { SourceOp = "StageOSCursor", Source = "Output" }' in camera
    media_out = _block(settings, "\n      MediaOut1 = ")
    assert 'Input = Input { SourceOp = "Camera", Source = "Output" }' in media_out


def test_camera_zoom_uses_scalar_size_spline_not_xy_path():
    settings = compile_fusion(_sample()).settings
    camera = _block(settings, "\n      Camera = ")
    assert 'Size = Input { SourceOp = "CameraSize", Source = "Value" }' in camera
    assert "CameraSize = BezierSpline {" in settings
    assert "CameraSize = XYPath" not in settings

    keys = _keys(_block(settings, "\n      CameraSize = "))
    assert keys[0] == (0, 1.0)
    assert _step_value(keys, 79) == 1.2


def test_focus_blur_is_downstream_of_frame_and_title():
    settings = compile_fusion(_sample()).settings
    dof = _block(settings, "\n      WeditorDof = ")
    assert dof.startswith("WeditorDof = Blur")
    assert 'Input = Input { SourceOp = "WeditorTitleMerge", Source = "Output" }' in dof

    title = _block(settings, "\n      WeditorTitleMerge = ")
    assert 'Background = Input { SourceOp = "WeditorFrame", Source = "Output" }' in title

    frame_at = settings.index("\n      WeditorFrame = ")
    title_at = settings.index("\n      WeditorTitleMerge = ")
    dof_at = settings.index("\n      WeditorDof = ")
    assert frame_at < title_at < dof_at


def test_filters_make_window_relative_masks_and_disable_when_removed():
    scene = _scene(
        [_note()],
        actions=[
            {
                "action": "filter",
                "target_window_id": "n",
                "start_frame": 2,
                "duration_frames": 6,
                "params": {
                    "mode": "blur",
                    "rect": {"x": 20, "y": 30, "width": 100, "height": 60},
                    "strength": 0.7,
                },
            },
            {
                "action": "filter",
                "target_window_id": "n",
                "start_frame": 12,
                "duration_frames": 6,
                "params": {
                    "mode": "off",
                    "rect": {"x": 20, "y": 30, "width": 100, "height": 60},
                },
            },
        ],
    )
    compiled = compile_scene(scene, asset_root=".")
    settings = compile_fusion(compiled).settings

    mask = _block(settings, "\n      WnFilterMask = ")
    assert mask.startswith("WnFilterMask = RectangleMask")
    centre_x = (100.0 + 20.0 + 100.0 / 2.0) / 640.0
    centre_y = 1.0 - (50.0 + 30.0 + 60.0 / 2.0) / 360.0
    assert "Center = Input { Value = { %r, %r } }" % (centre_x, centre_y) in mask

    blur = _block(settings, "\n      WnBlur = ")
    assert 'EffectMask = Input { SourceOp = "WnFilterMask", Source = "Mask" }' in blur

    levels = _block(settings, "\n      WnFilterLevel = ")
    assert levels.startswith("WnFilterLevel = BezierSpline")
    assert (7, 0.7) in _keys(levels)
    assert _keys(levels)[-1] == (17, 0.0)


def test_exactly_one_active_stack_on_z_order_switch():
    scene = _scene(
        [
            {
                "id": "a",
                "type": "note",
                "style": "bar",
                "title": "A",
                "rect": {"x": 40, "y": 40, "width": 240, "height": 160},
                "start_frame": 0,
                "payload": {"text": "A"},
            },
            {
                "id": "b",
                "type": "note",
                "style": "bar",
                "title": "B",
                "rect": {"x": 180, "y": 80, "width": 240, "height": 160},
                "start_frame": 0,
                "payload": {"text": "B"},
            },
        ],
        actions=[
            {
                "action": "bring_to_front",
                "target_window_id": "a",
                "start_frame": 10,
                "duration_frames": 4,
            }
        ],
        duration=20,
    )
    compiled = compile_scene(scene, asset_root=".")
    orders = []
    for frame in compiled.frames:
        order = tuple(state.id for state in frame.windows if state.opacity > 0)
        if order not in orders:
            orders.append(order)
    assert orders == [("a", "b"), ("b", "a")]

    settings = compile_fusion(compiled).settings
    assert settings.count("StackSwitch1 = Merge") == 1
    switch = _keys(_block(settings, "\n      Stack1Blend = "))
    assert _step_value(switch, 10) == 0.0
    assert _step_value(switch, 11) == 1.0

    for frame in range(20):
        blend = _step_value(switch, frame)
        active_stacks = (1 if blend == 0.0 else 0) + (1 if blend == 1.0 else 0)
        assert active_stacks == 1


def test_chat_emits_authored_content_and_visibility_frames():
    settings = compile_fusion(_sample()).settings
    assert 'StyledText = Input { Value = "Alex  10:42" }' in settings
    assert 'StyledText = Input { Value = "The demo is ready." }' in settings
    assert 'StyledText = Input { Value = "You  10:43" }' in settings
    assert 'StyledText = Input { Value = "Taking a look now." }' in settings
    assert 'StyledText = Input { Value = "👍 1" }' in settings

    first = _keys(_block(settings, "\n      BubbleVisible = "))
    second = _keys(_block(settings, "\n      BubbleVisible_2 = "))
    assert (151, 1.0) in first
    assert _step_value(first, 150) == 0.0
    assert (185, 1.0) in second
    assert _step_value(second, 184) == 0.0


def test_note_write_on_keys_for_type_and_erase():
    scene = _scene(
        [_note()],
        actions=[
            {
                "action": "type",
                "target_window_id": "n",
                "start_frame": 2,
                "duration_frames": 10,
                "params": {"text": "Hello"},
            },
            {
                "action": "erase",
                "target_window_id": "n",
                "start_frame": 20,
                "duration_frames": 10,
                "params": {"count": 5},
            },
        ],
        duration=50,
    )
    compiled = compile_scene(scene, asset_root=".")
    settings = compile_fusion(compiled).settings

    text = _block(settings, "\n      WnNoteText = ")
    assert text.startswith("WnNoteText = TextPlus")
    assert 'StyledText = Input { Value = "Hello" }' in text
    assert 'WriteOnEnd = Input { SourceOp = "WnWriteOn", Source = "Value" }' in text

    keys = _keys(_block(settings, "\n      WnWriteOn = "))
    growth = [value for frame, value in keys if frame <= 10]
    assert growth[0] == 0.0
    assert growth[-1] == 1.0
    assert growth == sorted(growth)
    assert keys[-1] == (28, 0.0)


def test_voice_call_serialized_speaking_control_changes_with_time():
    scene = _scene(
        [
            {
                "id": "call",
                "type": "voice_call",
                "style": "plain",
                "title": "Call",
                "rect": {"x": 80, "y": 40, "width": 480, "height": 280},
                "start_frame": 0,
                "payload": {
                    "participants": [
                        {
                            "id": "mara",
                            "name": "Mara",
                            "amplitude": [
                                {"frame": 0, "level": 0.0},
                                {"frame": 8, "level": 1.0},
                                {"frame": 16, "level": 0.0},
                            ],
                        }
                    ]
                },
            }
        ],
        duration=24,
    )
    compiled = compile_scene(scene, asset_root=".")
    levels = [dict(frame.windows[0].speaking)["mara"] for frame in compiled.frames]
    assert levels[0] == 0.0
    assert levels[4] == 0.5
    assert levels[8] == 1.0
    assert levels[16] == 0.0

    settings = compile_fusion(compiled).settings
    keys = _keys(_block(settings, "\n      CallRingLevel = "))
    assert keys[0] == (0, 0.0)
    assert (4, 0.5) in keys
    assert (8, 1.0) in keys
    assert _step_value(keys, 16) == 0.0
    assert len({value for _, value in keys}) > 2


def test_pixelation_uses_registered_resolve_operator():
    scene = _scene(
        [_note()],
        actions=[{
            "action": "filter",
            "target_window_id": "n",
            "start_frame": 0,
            "duration_frames": 1,
            "params": {"mode": "pixelate", "rect": {"x": 10, "y": 10, "width": 80, "height": 60}},
        }],
    )
    graph = compile_fusion(compile_scene(scene))
    operator = "ofx.com.blackmagicdesign.resolvefx.MosaicBlur"
    mosaic = _block(graph.settings, "\n      WnMosaic = ")
    assert operator in graph.tool_ids
    assert mosaic.startswith(f"WnMosaic = {operator} {{")
    assert "Source = Input { SourceOp" in mosaic
    assert 'EffectMask = Input { SourceOp = "WnFilterMask"' in mosaic
