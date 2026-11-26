"""Tests for the deterministic Fusion serializer."""

from __future__ import annotations

import math
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from core.engine import compile_scene, load_scene
from resolve_plugin.serializer import (
    Binding,
    FusionGraph,
    compile_fusion,
    lua_value,
    write_fusion,
)

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples" / "code-walkthrough.json"


def _sample():
    scene = load_scene(EXAMPLE)
    return compile_scene(scene, asset_root=EXAMPLE.parent)


def _tools_block(text: str, marker: str) -> str:
    start = text.index(marker) + len(marker)
    end = text.index("\n  }", start)
    return text[start:end]


def _lua_available() -> bool:
    return shutil.which("lua") is not None


def _parse_setting(path: Path) -> None:
    script = 'assert(load("return " .. (io.open("%s"):read("*a"))))' % path
    result = subprocess.run(["lua", "-e", script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_lua_value_quoting_and_rejection():
    value = lua_value('a"b\\c\r\n\t\x01é')
    assert '\\"' in value
    assert "\\\\" in value
    assert "\\013" in value
    assert "\\010" in value
    assert "\\009" in value
    assert "\\001" in value
    assert "é" in value

    assert lua_value({"a b": 1, "ok": True}) == '{ ["a b"] = 1, ok = true }'
    with pytest.raises(ValueError):
        lua_value(None)
    with pytest.raises(ValueError):
        lua_value(float("nan"))
    with pytest.raises(ValueError):
        lua_value(float("inf"))
    with pytest.raises(ValueError):
        lua_value({"nested": {"bad": None}})
    with pytest.raises(TypeError):
        lua_value(frozenset({1, 2}))


def test_sample_shape_and_ranges():
    graph = compile_fusion(_sample())
    assert isinstance(graph, FusionGraph)
    assert graph.settings.startswith("{\n  Tools = ordered() {")
    assert graph.comp.startswith("Composition {")
    assert "RenderRange = { 0, 299 }" in graph.comp
    assert "GlobalRange = { 0, 299 }" in graph.comp
    assert graph.comp.count("StageOSCursor = Fuse.StageOSCursor") == 1
    assert graph.comp.count("MediaOut1 = MediaOut") == 1
    assert re.search(
        r'MediaOut1 = MediaOut \{ Inputs = \{ Index = Input \{ Value = "0" \}, Input = Input \{ SourceOp = "[A-Za-z0-9_]+", Source = "Output" \}',
        graph.comp,
    )
    assert "BezierSpline {" in graph.comp
    assert "Flags = { Linear = true }" in graph.comp
    assert "Flags = { StepIn = true }" in graph.comp
    assert graph.media == ()

    settings_tools = _tools_block(graph.settings, "Tools = ordered() {\n")
    comp_tools = _tools_block(graph.comp, "Tools = {\n")
    assert settings_tools == comp_tools

    names = set(re.findall(r"^      ([A-Za-z_][A-Za-z0-9_]*) = ", graph.comp, re.M))
    references = set(re.findall(r'SourceOp = "([^"]+)"', graph.comp))
    assert references <= names
    assert len(names) > 50


def test_comp_is_finite_and_has_no_new_expression_text():
    graph = compile_fusion(_sample())
    for token in re.findall(r"(?<![\w.])(-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)", graph.comp):
        value = float(token)
        assert math.isfinite(value)
    assert "return " not in graph.comp
    assert ".." not in graph.comp


@pytest.mark.skipif(not _lua_available(), reason="lua interpreter not installed")
def test_settings_parse_as_lua():
    graph = compile_fusion(_sample())
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "scene.setting"
        path.write_text(graph.settings, encoding="utf-8")
        _parse_setting(path)


def test_media_offline_and_online_bindings():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        image = root / "still.png"
        image.write_bytes(b"\x89PNG\r\n\x1a\n")
        scene = {
            "version": 1,
            "project_name": "Media",
            "duration_frames": 12,
            "desktop": {
                "width": 640,
                "height": 360,
                "fps": 30,
                "theme": "light",
                "wallpaper": {"type": "solid", "color": "#DCE5EC"},
            },
            "cursor_policy": "preempt",
            "windows": [
                {
                    "id": "m",
                    "type": "media",
                    "style": "plain",
                    "rect": {"x": 10, "y": 10, "width": 320, "height": 180},
                    "start_frame": 0,
                    "payload": {"path": "still.png", "in_frame": 2, "out_frame": 8},
                }
            ],
            "cursor_actions": [],
            "camera": [],
        }
        compiled = compile_scene(scene, asset_root=root)

        offline = compile_fusion(compiled)
        assert len(offline.media) == 1
        binding = offline.media[0]
        assert isinstance(binding, Binding)
        assert binding.path == Path(str(image))
        assert binding.kind == "image"
        assert "MediaIn = " not in offline.comp
        assert "Unbound source: still.png" in offline.comp
        assert str(image) in offline.comp

        online = compile_fusion(compiled, media_ids={image: "pool-id"})
        assert "MediaIn = " in online.comp
        assert " = BetterResize {" in online.comp
        assert "BetterResize" in online.tool_ids
        assert 'MediaID = Input { Value = "pool-id" }' in online.comp
        assert 'MEDIA_ID = "pool-id"' in online.comp
        assert "Unbound source" not in online.comp
        names = set(re.findall(r"^      ([A-Za-z_][A-Za-z0-9_]*) = ", online.comp, re.M))
        references = set(re.findall(r'SourceOp = "([^"]+)"', online.comp))
        assert references <= names


def test_frame_offset_shifts_keys_and_ranges():
    graph = compile_fusion(_sample(), frame_offset=100)
    assert "RenderRange = { 100, 399 }" in graph.comp
    assert "GlobalRange = { 100, 399 }" in graph.comp
    assert "[100] =" in graph.comp
    assert "[99] =" not in graph.comp
    assert "[0] =" not in graph.comp


def test_write_fusion_is_atomic_and_deterministic():
    compiled = _sample()
    with tempfile.TemporaryDirectory() as directory:
        first = write_fusion(compiled, Path(directory) / "one")
        second = write_fusion(compiled, Path(directory) / "two")
        assert first[0].name == "scene.setting"
        assert first[1].name == "scene.comp"
        assert first[0].read_bytes() == second[0].read_bytes()
        assert first[1].read_bytes() == second[1].read_bytes()
        assert first[0].read_text(encoding="utf-8").endswith("\n")
        assert not list(first[0].parent.glob("*.tmp"))


def test_macros_and_generators_parse_and_share_presets():
    names = (
        "StageOS_CodeWindow",
        "StageOS_ChatWindow",
        "StageOS_StickyNote",
        "StageOS_VoiceCall",
    )
    for name in names:
        macro = ROOT / "resolve_plugin" / "macros" / (name + ".setting")
        generator = ROOT / "resolve_plugin" / "generators" / (name + ".setting")
        assert macro.is_file()
        assert generator.is_file()
        assert macro.read_bytes() == generator.read_bytes()
        text = macro.read_text(encoding="utf-8")
        assert "MacroOperator {" in text
        assert "InstanceOutput {" in text
        assert 'Source = "Output"' in text
        assert "Fuse.StageOSWindowFrame" in text
        assert "Transform" in text
        if _lua_available():
            _parse_setting(macro)


def test_asset_identity_and_video_clock_use_window_start(tmp_path):
    sample = load_scene(ROOT / "examples" / "code-walkthrough.json")
    sample["windows"] = []
    sample["cursor_actions"] = []
    sample["camera"] = []
    sample["duration_frames"] = 18
    video = tmp_path / "same.mov"
    nested = tmp_path / "nested" / "same.mov"
    nested.parent.mkdir()
    for path in (video, nested):
        path.touch()
    for index, path in enumerate(("same.mov", "nested/same.mov")):
        sample["windows"].append({
            "id": f"media{index}",
            "type": "media",
            "style": "plain",
            "rect": {"x": 10, "y": 10, "width": 320, "height": 180},
            "start_frame": 10,
            "payload": {"path": path, "in_frame": 1, "loop": True},
        })
    compiled = compile_scene(sample, asset_root=tmp_path)
    graph = compile_fusion(
        compiled, media_ids={video: "a", nested: "b"}, media_frames={video: 4, nested: 4}
    )
    assert {binding.path for binding in graph.media} == {video, nested}
    assert 'MediaID = Input { Value = "a" }' in graph.comp
    assert 'MediaID = Input { Value = "b" }' in graph.comp
    assert "[11] = { 2," in graph.comp
    assert "[13] = { 1," in graph.comp
    assert "TimeSpeed {" not in graph.comp
