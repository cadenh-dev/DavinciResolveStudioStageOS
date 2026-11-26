"""Installer behavior tests: dry run, link/copy modes, idempotence, conflicts."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INSTALLER = ROOT / "scripts" / "install_resolve_plugin.sh"
FUSES = [
    "StageOS_Cursor.fuse",
    "StageOS_Desktop.fuse",
    "StageOS_WindowFrame.fuse",
]
MACROS = [
    "StageOS_ChatWindow.setting",
    "StageOS_CodeWindow.setting",
    "StageOS_StickyNote.setting",
    "StageOS_VoiceCall.setting",
]


def run_installer(*arguments, cwd=None):
    return subprocess.run(
        ["bash", str(INSTALLER), *map(str, arguments)],
        cwd=str(cwd or ROOT),
        text=True,
        capture_output=True,
        timeout=120,
    )


def manifest(base: Path) -> Path:
    return base / "StageOS" / ".stageos-install-manifest"


def test_dry_run_with_space_path_writes_nothing(tmp_path):
    base = tmp_path / "Fusion Base With Spaces"
    result = run_installer("--dry-run", "--base-path", base)

    assert result.returncode == 0, result.stderr
    assert not base.exists()
    assert "StageOS/runtime" in result.stdout
    assert "StageOS - Build Scene.py" in result.stdout
    assert "no files written" in result.stdout
    assert "manifest" in result.stdout


def test_link_mode_files_and_shared_launcher(tmp_path):
    base = tmp_path / "Fusion Link Space"
    result = run_installer("--base-path", base)
    assert result.returncode == 0, result.stderr

    assert (base / "StageOS" / "runtime").is_symlink()
    assert (base / "StageOS" / "runtime").resolve() == ROOT
    assert (base / "StageOS" / "runtime" / "core" / "engine.py").is_file()

    for name in FUSES:
        destination = base / "Fuses" / "StageOS" / name
        assert destination.is_symlink()
        assert destination.resolve() == (ROOT / "resolve_plugin" / "fuses" / name)
    for name in MACROS:
        assert (base / "Macros" / "StageOS" / name).is_symlink()
        assert (base / "Templates" / "Edit" / "Generators" / "StageOS" / name).is_symlink()

    utility = base / "Scripts" / "Utility" / "StageOS - Build Scene.py"
    comp = base / "Scripts" / "Comp" / "StageOS - Build Scene.py"
    assert utility.is_symlink()
    assert comp.is_symlink()
    assert utility.resolve() == ROOT / "resolve_plugin" / "scripts" / "stageos_launcher.py"
    assert comp.resolve() == utility.resolve()

    text = manifest(base).read_text(encoding="utf-8")
    assert "mode=link" in text
    assert str(base / "Fuses" / "StageOS" / FUSES[0]) in text


def test_link_mode_idempotent(tmp_path):
    base = tmp_path / "Fusion Repeat Link"
    assert run_installer("--base-path", base).returncode == 0
    first = manifest(base).read_text(encoding="utf-8")
    targets = {
        path: os.readlink(path)
        for path in (base / "Fuses" / "StageOS").iterdir()
    }

    second = run_installer("--base-path", base)
    assert second.returncode == 0, second.stderr
    assert manifest(base).read_text(encoding="utf-8") == first
    assert {
        path: os.readlink(path)
        for path in (base / "Fuses" / "StageOS").iterdir()
    } == targets


def test_copy_mode_is_self_contained(tmp_path):
    base = tmp_path / "Fusion Copy Space"
    result = run_installer("--copy", "--base-path", base)
    assert result.returncode == 0, result.stderr

    runtime = base / "StageOS" / "runtime"
    assert runtime.is_dir() and not runtime.is_symlink()
    assert (runtime / "core" / "engine.py").read_bytes() == (
        ROOT / "core" / "engine.py"
    ).read_bytes()
    assert (runtime / "schema" / "scene.schema.json").is_file()
    assert (runtime / "resolve_plugin" / "scripts" / "stageos_builder.py").is_file()
    assert (runtime / "resolve_plugin" / "scripts" / "stageos_launcher.py").is_file()
    assert (runtime / "assets" / "sfx").is_dir()
    assert not (runtime / "tests").exists()
    assert not (runtime / "mcp_server").exists()
    assert not any(runtime.rglob("__pycache__"))

    utility = base / "Scripts" / "Utility" / "StageOS - Build Scene.py"
    assert utility.is_file() and not utility.is_symlink()
    assert utility.read_bytes() == (
        ROOT / "resolve_plugin" / "scripts" / "stageos_launcher.py"
    ).read_bytes()

    assert (base / "Fuses" / "StageOS" / FUSES[2]).is_file()
    assert (base / "Macros" / "StageOS" / MACROS[0]).is_file()
    assert (
        base / "Templates" / "Edit" / "Generators" / "StageOS" / MACROS[0]
    ).is_file()
    assert "mode=copy" in manifest(base).read_text(encoding="utf-8")


def test_copy_mode_idempotent(tmp_path):
    base = tmp_path / "Fusion Repeat Copy"
    assert run_installer("--copy", "--base-path", base).returncode == 0
    first = manifest(base).read_text(encoding="utf-8")
    before = (base / "StageOS" / "runtime" / "core" / "engine.py").read_bytes()

    second = run_installer("--copy", "--base-path", base)
    assert second.returncode == 0, second.stderr
    assert manifest(base).read_text(encoding="utf-8") == first
    assert (base / "StageOS" / "runtime" / "core" / "engine.py").read_bytes() == before


def test_conflict_preserves_unrelated_file(tmp_path):
    base = tmp_path / "Fusion Conflict"
    destination = base / "Fuses" / "StageOS" / FUSES[0]
    destination.parent.mkdir(parents=True)
    destination.write_text("my own fuse", encoding="utf-8")

    result = run_installer("--base-path", base)

    assert result.returncode != 0
    assert "conflict" in (result.stderr + result.stdout).lower()
    assert destination.read_text(encoding="utf-8") == "my own fuse"
    assert not (base / "StageOS").exists()
    assert not manifest(base).exists()


def test_conflict_detected_in_dry_run(tmp_path):
    base = tmp_path / "Fusion Conflict Dry"
    destination = base / "Macros" / "StageOS" / MACROS[0]
    destination.parent.mkdir(parents=True)
    destination.write_text("different", encoding="utf-8")

    result = run_installer("--dry-run", "--base-path", base)
    assert result.returncode != 0
    assert "conflict" in (result.stderr + result.stdout).lower()
    assert destination.read_text(encoding="utf-8") == "different"


def test_mode_switch_fails_with_actionable_error(tmp_path):
    base = tmp_path / "Fusion Mode Switch"
    assert run_installer("--base-path", base).returncode == 0
    original = manifest(base).read_text(encoding="utf-8")

    switched = run_installer("--copy", "--base-path", base)
    assert switched.returncode != 0
    assert "mode" in switched.stderr.lower()
    assert manifest(base).read_text(encoding="utf-8") == original
    assert (base / "StageOS" / "runtime").is_symlink()


def test_missing_manifest_blocks_overwriting_unrelated_file(tmp_path):
    base = tmp_path / "Fusion No Manifest"
    assert run_installer("--copy", "--base-path", base).returncode == 0
    manifest(base).unlink()
    target = base / "StageOS" / "runtime" / "core" / "engine.py"
    target.write_text("unrelated", encoding="utf-8")

    result = run_installer("--copy", "--base-path", base)
    assert result.returncode != 0
    assert "manifest entry missing" in (result.stderr + result.stdout).lower()
    assert target.read_text(encoding="utf-8") == "unrelated"


def test_parse_errors_are_nonzero(tmp_path):
    missing = run_installer("--base-path")
    assert missing.returncode != 0
    unknown = run_installer("--nonsense")
    assert unknown.returncode != 0
