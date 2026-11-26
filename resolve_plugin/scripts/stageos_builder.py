"""Build compiled StageOS scenes inside DaVinci Resolve.

The module is deliberately importable without Resolve installed: the Resolve
scripting module is only imported by :func:`connect_resolve` and by the
optional Fusion dialog.

The public surface is intentionally small.  Everything else is a plain helper
so the build can be exercised with deterministic fake Resolve objects in the
test suite.
"""

from __future__ import annotations

import argparse
import importlib
import json
import os
import re
import shutil
import subprocess
import sys
import sysconfig
import threading
from fractions import Fraction
from pathlib import Path
from typing import Any, Mapping, Sequence

from core.engine import CompiledScene, SceneError, compile_scene, load_scene
from core.sfx import SAMPLE_RATE, ensure_sfx_assets, write_sfx_stem

try:  # pragma: no cover - guarded so the module works offline
    from resolve_plugin.serializer import Binding, compile_fusion, write_fusion
except Exception as exc:  # pragma: no cover - defensive only
    raise ImportError("StageOS serializer is required for the builder") from exc


class ResolveBuildError(RuntimeError):
    """Raised when a prepared scene cannot be written into Resolve."""


# A single process-wide lock around every Resolve mutation.
_RESOLVE_LOCK = threading.RLock()

# Optional pre-connected handle used by the Fusion dialog / tests.
_INJECTED_RESOLVE: Any = None

_DROP_RATE_DECIMALS = {
    Fraction(24000, 1001): "23.976",
    Fraction(30000, 1001): "29.97",
    Fraction(48000, 1001): "47.952",
    Fraction(60000, 1001): "59.94",
    Fraction(120000, 1001): "119.88",
}

_RATE_ALIASES = {
    Fraction("23.976"): Fraction(24000, 1001),
    Fraction("23.98"): Fraction(24000, 1001),
    Fraction("29.97"): Fraction(30000, 1001),
    Fraction("47.952"): Fraction(48000, 1001),
    Fraction("59.94"): Fraction(60000, 1001),
    Fraction("119.88"): Fraction(120000, 1001),
}

_VIDEO_SUFFIXES = frozenset(
    {
        ".mov",
        ".mp4",
        ".mxf",
        ".avi",
        ".mkv",
        ".m4v",
        ".webm",
        ".r3d",
        ".braw",
        ".ari",
        ".dng",
        ".mts",
        ".m2ts",
    }
)
_NON_MEDIA_SUFFIXES = frozenset({".json", ".sor"})


# ---------------------------------------------------------------------------
# Small helpers


def _error(operation: str, observed: object, exc: BaseException | None = None) -> ResolveBuildError:
    message = f"{operation} failed (observed {observed!r})"
    if exc is not None:
        message += f": {exc}"
    error = ResolveBuildError(message)
    if exc is not None:
        error.__cause__ = exc
    return error


def _call(operation: str, function: Any, *args: Any, **kwargs: Any) -> Any:
    try:
        return function(*args, **kwargs)
    except ResolveBuildError:
        raise
    except Exception as exc:
        raise _error(operation, function, exc) from exc


def _truthy(value: object) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def _as_int(value: object, operation: str) -> int:
    try:
        if isinstance(value, bool):
            raise ValueError("boolean")
        if isinstance(value, float) and not value.is_integer():
            raise ValueError("not integral")
        return int(float(str(value).strip()))
    except (TypeError, ValueError, OverflowError) as exc:
        raise _error(operation, value, exc) from exc


def _path_text(path: str | Path) -> str:
    return str(Path(os.path.abspath(str(path))))


def _dedupe_paths(paths: Sequence[str | Path]) -> list[Path]:
    seen: set[str] = set()
    result: list[Path] = []
    for raw in paths:
        path = Path(_path_text(raw))
        key = str(path)
        if key in seen:
            continue
        seen.add(key)
        result.append(path)
    return result


def _normalize_rate(raw: object) -> Fraction:
    if isinstance(raw, bool):
        raise ResolveBuildError(f"invalid frame rate {raw!r}")
    if isinstance(raw, Fraction):
        value = raw
    elif isinstance(raw, int):
        value = Fraction(raw, 1)
    elif isinstance(raw, float):
        value = Fraction(str(raw))
    else:
        text = str(raw).strip()
        try:
            value = Fraction(text)
        except (ValueError, ZeroDivisionError) as exc:
            raise _error("parse frame rate", raw, exc) from exc
    value = _RATE_ALIASES.get(value, value)
    if value <= 0:
        raise ResolveBuildError(f"invalid frame rate {raw!r}")
    return value


def _nominal_fps(rate: Fraction) -> int:
    return int(round(float(rate)))


def _drop_frames_per_minute(nominal: int) -> int:
    if nominal % 30:
        raise ResolveBuildError(
            f"drop-frame timecode requires 30/60/120 fps, got nominal {nominal}"
        )
    return 2 * (nominal // 30)


def _is_drop_rate(rate: Fraction) -> bool:
    nominal = _nominal_fps(rate)
    return nominal in (30, 60, 120) and rate == Fraction(nominal * 1000, 1001)


def _decimal_rate(rate: Fraction) -> str:
    if rate in _DROP_RATE_DECIMALS:
        return _DROP_RATE_DECIMALS[rate]
    if rate.denominator == 1:
        return str(rate.numerator)
    text = ("%.9f" % float(rate)).rstrip("0").rstrip(".")
    return text or "0"


def _timecode_pattern() -> re.Pattern[str]:
    return re.compile(r"^(\d{1,2}):(\d{2}):(\d{2})([:;])(\d{2,3})$")


def _parse_timecode(text: object, rate: Fraction, *, drop_setting: bool = False) -> int:
    if not isinstance(text, str):
        raise ResolveBuildError(f"invalid timecode {text!r}")
    match = _timecode_pattern().match(text.strip())
    if match is None:
        raise ResolveBuildError(f"unsupported timecode {text!r}")
    hours, minutes, seconds = (int(match.group(i)) for i in (1, 2, 3))
    separator = match.group(4)
    frames = int(match.group(5))
    nominal = _nominal_fps(rate)
    if hours > 23 or minutes > 59 or seconds > 59 or frames >= nominal:
        raise ResolveBuildError(f"unsupported timecode {text!r} at {rate}")
    drop = separator == ";" or drop_setting
    label_frames = (hours * 3600 + minutes * 60 + seconds) * nominal + frames
    if not drop:
        return label_frames
    if not _is_drop_rate(rate):
        raise ResolveBuildError(f"drop-frame label {text!r} is incompatible with {rate} fps")
    dropped_per_minute = _drop_frames_per_minute(nominal)
    total_minutes = hours * 60 + minutes
    if total_minutes % 10 != 0 and seconds == 0 and frames < dropped_per_minute:
        raise ResolveBuildError(
            f"invalid drop-frame label {text!r}: frames 00-{dropped_per_minute - 1:02d} "
            "are skipped at this minute"
        )
    dropped = dropped_per_minute * (total_minutes - total_minutes // 10)
    return label_frames - dropped


def _day_frames(rate: Fraction, drop: bool) -> int:
    nominal = _nominal_fps(rate)
    if drop:
        dropped = _drop_frames_per_minute(nominal) * (1440 - 144)
        return 24 * 3600 * nominal - dropped
    return 24 * 3600 * nominal


def _optional_setting(timeline: Any, key: str, settings: Mapping[str, object] | None = None) -> object | None:
    try:
        return _timeline_setting(timeline, key, settings)
    except ResolveBuildError:
        return None


def _settings_mapping(timeline: Any) -> dict[str, object]:
    result: dict[str, object] = {}
    getter = getattr(timeline, "GetSettings", None)
    if callable(getter):
        try:
            raw = getter()
        except Exception:
            raw = None
        if isinstance(raw, Mapping):
            result.update({str(key): value for key, value in raw.items()})
        elif isinstance(raw, (list, tuple)):
            flat: list[object] = list(raw)
            if flat and all(not isinstance(item, (Mapping, list, tuple)) for item in flat):
                if len(flat) % 2 == 0:
                    for index in range(0, len(flat), 2):
                        result[str(flat[index])] = flat[index + 1]
            else:
                for item in flat:
                    if isinstance(item, Mapping):
                        result.update({str(key): value for key, value in item.items()})
                    elif isinstance(item, (list, tuple)) and len(item) == 2:
                        result[str(item[0])] = item[1]
    return result


def _timeline_setting(
    timeline: Any, key: str, settings: Mapping[str, object] | None = None
) -> object:
    if settings is not None and key in settings:
        return settings[key]
    singular = getattr(timeline, "GetSetting", None)
    if callable(singular):
        return _call(f"read timeline setting {key}", singular, key)
    raise ResolveBuildError(f"timeline does not expose setting {key!r}")


def _timeline_name(timeline: Any) -> str:
    getter = getattr(timeline, "GetName", None)
    if not callable(getter):
        raise ResolveBuildError("timeline does not expose GetName()")
    name = _call("read timeline name", getter)
    if name is None:
        raise _error("read timeline name", name)
    return str(name)


def _timeline_identity(timeline: Any) -> object:
    for name in ("GetUniqueId", "GetUniqueID", "GetId"):
        getter = getattr(timeline, name, None)
        if callable(getter):
            try:
                return getter()
            except Exception:
                return id(timeline)
    return id(timeline)


def _timeline_start(timeline: Any) -> int:
    getter = getattr(timeline, "GetStartFrame", None)
    if not callable(getter):
        raise ResolveBuildError("timeline does not expose GetStartFrame()")
    return _as_int(_call("read timeline start frame", getter), "timeline start frame")


def _timeline_empty(timeline: Any) -> bool:
    for track_type in ("video", "audio"):
        count = getattr(timeline, "GetTrackCount", None)
        if not callable(count):
            continue
        try:
            total = int(count(track_type) or 0)
        except Exception:
            continue
        for index in range(1, total + 1):
            items = getattr(timeline, "GetItemListInTrack", None)
            if not callable(items):
                continue
            try:
                entries = items(track_type, index)
            except Exception:
                continue
            if entries:
                return False
    return True


def _track_count(timeline: Any, track_type: str) -> int:
    getter = getattr(timeline, "GetTrackCount", None)
    if not callable(getter):
        return 0
    return int(_call(f"read {track_type} track count", getter, track_type) or 0)


def _track_items(timeline: Any, track_type: str, index: int) -> list[Any] | None:
    getter = getattr(timeline, "GetItemListInTrack", None)
    if not callable(getter):
        return None
    result = _call(f"read {track_type} track {index} items", getter, track_type, index)
    if result is None:
        return []
    return list(result)


def _item_duration(item: Any) -> int:
    return _as_int(_call("read timeline item duration", item.GetDuration), "item duration")


def _item_start(item: Any) -> int:
    return _as_int(_call("read timeline item start", item.GetStart), "item start")


def _clip_path(clip: Any) -> str | None:
    getter = getattr(clip, "GetClipProperty", None)
    if not callable(getter):
        return None
    try:
        value = getter("File Path")
    except Exception:
        return None
    if value is None:
        return None
    return _path_text(value)


def _folder_name(folder: Any) -> str:
    getter = getattr(folder, "GetName", None)
    if callable(getter):
        value = _call("read folder name", getter)
        if value is not None:
            return str(value)
    return ""


# ---------------------------------------------------------------------------
# Resolve connection and process preparation


def connect_resolve() -> Any:
    """Return a Resolve handle from an injection, module path, or env path."""

    global _INJECTED_RESOLVE
    for name in ("_INJECTED_RESOLVE", "_RESOLVE", "resolve"):
        candidate = globals().get(name)
        if candidate is not None:
            return candidate

    module = None
    try:
        module = importlib.import_module("DaVinciResolveScript")
    except ImportError:
        module = None

    if module is None:
        candidates: list[str] = []
        api = os.environ.get("RESOLVE_SCRIPT_API")
        if api:
            candidates.extend([api, os.path.join(api, "Modules")])
        candidates.append("/opt/resolve/Developer/Scripting/Modules")
        for candidate in candidates:
            if candidate and os.path.isdir(candidate) and candidate not in sys.path:
                sys.path.append(candidate)
        try:
            module = importlib.import_module("DaVinciResolveScript")
        except ImportError as exc:
            raise _error(
                "import DaVinciResolveScript",
                candidates,
                exc,
            ) from exc

    scriptapp = getattr(module, "scriptapp", None)
    if not callable(scriptapp):
        raise ResolveBuildError(
            "DaVinciResolveScript has no scriptapp(); enable Local scripting in "
            "Resolve Preferences > System > General > External scripting using"
        )
    try:
        resolve = scriptapp("Resolve")
    except Exception as exc:
        raise ResolveBuildError(
            "connect to Resolve failed: "
            f"{exc}; enable Local scripting in Resolve Preferences > System > "
            "General > External scripting using"
        ) from exc
    if resolve is None:
        raise ResolveBuildError(
            "connect to Resolve failed (observed None); start Resolve and enable "
            "Local scripting in Preferences > System > General > External scripting using"
        )
    _INJECTED_RESOLVE = resolve
    return resolve


def _asset_root_default() -> Path:
    return Path(__file__).resolve().parents[2] / "assets" / "sfx"


def _inside_system_packages(path: Path) -> bool:
    resolved = path.resolve()
    for key in ("purelib", "platlib"):
        try:
            root = Path(sysconfig.get_paths()[key]).resolve()
        except (KeyError, OSError):
            continue
        if resolved == root or root in resolved.parents:
            return True
    return "site-packages" in resolved.parts or "dist-packages" in resolved.parts


def _sfx_directory(output_root: Path) -> Path:
    repository = _asset_root_default()
    if (
        repository.is_dir()
        and os.access(repository, os.W_OK)
        and not _inside_system_packages(repository)
    ):
        return repository
    return output_root / "sfx"


def _output_root(output_dir: str | Path | None) -> Path:
    if output_dir is not None:
        return Path(output_dir).expanduser()
    env = os.environ.get("STAGEOS_OUTPUT_DIR")
    if env:
        return Path(env).expanduser()
    return Path.home() / ".local" / "share" / "StageOS" / "builds"


def _slug(text: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", text.strip())
    cleaned = cleaned.strip("-._")
    return cleaned or "stageos"


def _unique_build_dir(base: Path, name: str) -> Path:
    base = base.expanduser()
    base.mkdir(parents=True, exist_ok=True)
    stem = _slug(name)
    candidate = base / stem
    counter = 2
    while candidate.exists():
        candidate = base / f"{stem}-{counter}"
        counter += 1
    candidate.mkdir(parents=True)
    return candidate


def _ffmpeg_tool(name: str) -> str:
    found = shutil.which(name)
    if not found:
        raise ResolveBuildError(f"{name} is required on PATH for the StageOS carrier")
    return found


def _run_command(argv: Sequence[str], operation: str, *, timeout: float) -> subprocess.CompletedProcess[str]:
    try:
        result = subprocess.run(
            list(argv),
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise _error(operation, argv, exc) from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise ResolveBuildError(
            f"{operation} failed (observed exit {result.returncode}): {detail}"
        )
    return result


def _generate_carrier(path: Path, width: int, height: int, rate: Fraction, frames: int) -> Path:
    """Create an exact-length inert ProRes 4444 carrier MOV."""

    ffmpeg = _ffmpeg_tool("ffmpeg")
    rate_text = f"{rate.numerator}/{rate.denominator}"
    argv = [
        ffmpeg,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "lavfi",
        "-i",
        f"color=c=black:s={width}x{height}:r={rate_text}",
        "-frames:v",
        str(frames),
        "-vf",
        "format=yuv444p10le",
        "-c:v",
        "prores_ks",
        "-profile:v",
        "4",
        "-pix_fmt",
        "yuv444p10le",
        "-an",
        "-threads",
        "2",
        str(path),
    ]
    _run_command(argv, "generate carrier", timeout=600)
    _validate_carrier(path, width, height, rate, frames)
    return path


def _probe_json(path: Path, argv: Sequence[str], operation: str, timeout: float = 120) -> dict:
    result = _run_command(argv, operation, timeout=timeout)
    try:
        payload = json.loads(result.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise _error(operation, result.stdout, exc) from exc
    if not isinstance(payload, dict):
        raise _error(operation, payload)
    return payload


def _fraction_from_rate_text(text: object) -> Fraction | None:
    if text is None:
        return None
    value = str(text).strip()
    if not value or value in {"0/0", "N/A"}:
        return None
    try:
        return Fraction(value)
    except (ValueError, ZeroDivisionError):
        return None


def _validate_carrier(path: Path, width: int, height: int, rate: Fraction, frames: int) -> None:
    ffprobe = _ffmpeg_tool("ffprobe")
    payload = _probe_json(
        path,
        [
            ffprobe,
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=width,height,nb_frames,avg_frame_rate,r_frame_rate",
            "-of",
            "json",
            str(path),
        ],
        "probe carrier",
        timeout=120,
    )
    streams = payload.get("streams")
    if not isinstance(streams, list) or not streams:
        raise ResolveBuildError(f"probe carrier failed (observed {payload!r})")
    stream = streams[0]
    observed_frames = stream.get("nb_frames")
    try:
        observed_frames_int = int(observed_frames)
    except (TypeError, ValueError):
        raise ResolveBuildError(
            f"probe carrier failed: missing frame count (observed {observed_frames!r})"
        )
    observed_width = stream.get("width")
    observed_height = stream.get("height")
    if observed_frames_int != frames:
        raise ResolveBuildError(
            f"carrier frame count mismatch (observed {observed_frames_int}, expected {frames})"
        )
    if observed_width != width or observed_height != height:
        raise ResolveBuildError(
            "carrier dimensions mismatch (observed "
            f"{observed_width}x{observed_height}, expected {width}x{height})"
        )
    rates = [
        value
        for value in (
            _fraction_from_rate_text(stream.get("avg_frame_rate")),
            _fraction_from_rate_text(stream.get("r_frame_rate")),
        )
        if value is not None
    ]
    if not rates or all(value != rate for value in rates):
        raise ResolveBuildError(
            f"carrier frame rate mismatch (observed {rates!r}, expected {rate})"
        )


def _probe_media_frames(path: Path) -> int:
    ffprobe = _ffmpeg_tool("ffprobe")
    payload = _probe_json(
        path,
        [
            ffprobe,
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-count_frames",
            "-show_entries",
            "stream=nb_read_frames",
            "-of",
            "json",
            str(path),
        ],
        f"probe media frames for {path}",
        timeout=300,
    )
    streams = payload.get("streams")
    if not isinstance(streams, list) or not streams:
        raise ResolveBuildError(
            f"probe media frames failed for {path}: missing video duration "
            f"(observed {payload!r})"
        )
    value = streams[0].get("nb_read_frames")
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ResolveBuildError(
            f"probe media frames failed for {path}: missing duration "
            f"(observed {value!r})"
        ) from exc


def _probe_source_frames(path: Path) -> int | None:
    if path.suffix.lower() not in _VIDEO_SUFFIXES:
        return None
    return _probe_media_frames(path)


# ---------------------------------------------------------------------------
# Resolve object helpers


def _require_method(obj: Any, name: str, operation: str) -> Any:
    method = getattr(obj, name, None)
    if not callable(method):
        raise ResolveBuildError(f"{operation} failed: object exposes no {name}()")
    return method


def _project_and_resolve(resolve: Any) -> tuple[Any, Any, Any]:
    manager = _call("get project manager", _require_method(resolve, "GetProjectManager", "get project manager"))
    if manager is None:
        raise ResolveBuildError("get project manager failed (observed None)")
    project = _call("get current project", _require_method(manager, "GetCurrentProject", "get current project"))
    if project is None:
        raise ResolveBuildError(
            "get current project failed (observed None); open a Resolve project first"
        )
    media_pool = _call("get media pool", _require_method(project, "GetMediaPool", "get media pool"))
    if media_pool is None:
        raise ResolveBuildError("get media pool failed (observed None)")
    return manager, project, media_pool


def _current_timeline(project: Any) -> Any | None:
    getter = getattr(project, "GetCurrentTimeline", None)
    if not callable(getter):
        return None
    return getter()


def _timeline_by_index(project: Any, index: int) -> Any:
    getter = getattr(project, "GetTimelineByIndex", None)
    if not callable(getter):
        return None
    return getter(index)


def _unique_timeline_name(project: Any, base: str) -> str:
    names: set[str] = set()
    count_getter = getattr(project, "GetTimelineCount", None)
    count = int(count_getter() or 0) if callable(count_getter) else 0
    for index in range(1, count + 1):
        timeline = _timeline_by_index(project, index)
        if timeline is None:
            continue
        name_getter = getattr(timeline, "GetName", None)
        if callable(name_getter):
            try:
                names.add(str(name_getter()))
            except Exception:
                continue
    candidate = base
    suffix = 2
    while candidate in names:
        candidate = f"{base} ({suffix})"
        suffix += 1
    return candidate


def _create_timeline(
    project: Any,
    media_pool: Any,
    name: str,
    rate: Fraction,
    width: int,
    height: int,
    created: list[Any] | None = None,
) -> Any:
    creator = getattr(media_pool, "CreateEmptyTimeline", None)
    if not callable(creator):
        raise ResolveBuildError("create timeline failed: MediaPool exposes no CreateEmptyTimeline()")
    timeline = _call("create timeline", creator, name)
    if timeline is None:
        raise ResolveBuildError(f"create timeline failed (observed None) for {name!r}")
    if created is not None:
        created.append(timeline)
    if not _timeline_empty(timeline):
        raise ResolveBuildError(f"create timeline failed: {name!r} is not empty")
    setter = getattr(timeline, "SetSettings", None)
    if not callable(setter):
        raise ResolveBuildError("set timeline settings failed: no SetSettings()")
    decimal = _decimal_rate(rate)
    _select_timeline(project, timeline, "select new timeline for settings")
    if _call("enable custom timeline settings", setter, {"useCustomSettings": "1"}) is False:
        raise ResolveBuildError("enable custom timeline settings failed (observed False)")
    settings = {
        "timelineFrameRate": decimal,
        "timelineResolutionWidth": str(width),
        "timelineResolutionHeight": str(height),
    }
    result = _call("set timeline settings", setter, dict(settings))
    if result is False:
        raise ResolveBuildError("set timeline settings failed (observed False)")
    actual = _settings_mapping(timeline)
    checks = {
        "timelineFrameRate": rate,
        "timelineResolutionWidth": width,
        "timelineResolutionHeight": height,
    }
    custom = _timeline_setting(timeline, "useCustomSettings", actual)
    if not _truthy(custom):
        raise ResolveBuildError(
            f"timeline setting mismatch for useCustomSettings (observed {custom!r})"
        )
    for key, expected in checks.items():
        raw = _timeline_setting(timeline, key, actual)
        if key == "timelineFrameRate":
            observed = _normalize_rate(raw)
            if observed != expected:
                raise ResolveBuildError(
                    f"timeline setting mismatch for {key} (observed {raw!r}, expected {_decimal_rate(rate)})"
                )
        else:
            observed = _as_int(raw, f"timeline setting {key}")
            if observed != expected:
                raise ResolveBuildError(
                    f"timeline setting mismatch for {key} (observed {observed!r}, expected {expected})"
                )
    return timeline


def _select_timeline(project: Any, timeline: Any, operation: str) -> None:
    setter = getattr(project, "SetCurrentTimeline", None)
    if not callable(setter):
        raise ResolveBuildError(f"{operation} failed: no SetCurrentTimeline()")
    result = _call(operation, setter, timeline)
    if result is False:
        raise ResolveBuildError(f"{operation} failed (observed False)")
    current = _call("read current timeline", _current_timeline, project)
    if current is None or _timeline_identity(current) != _timeline_identity(timeline):
        raise ResolveBuildError(
            f"{operation} failed: active timeline is not the requested timeline"
        )


def _ensure_tracks(
    timeline: Any,
    *,
    new_timeline: bool,
    added: list[tuple[Any, str, int]],
) -> tuple[int, int]:
    indexes: list[int] = []
    for track_type, track_arg, label in (
        ("video", None, "StageOS"),
        ("audio", "stereo", "StageOS SFX"),
    ):
        count = _track_count(timeline, track_type)
        index: int | None = None
        if new_timeline and count >= 1:
            items = _track_items(timeline, track_type, 1)
            if items is None or len(items) == 0:
                index = 1
        if index is None:
            adder = getattr(timeline, "AddTrack", None)
            if not callable(adder):
                raise ResolveBuildError(f"add {track_type} track failed: no AddTrack()")
            args: tuple[Any, ...] = (track_type,) if track_arg is None else (track_type, track_arg)
            result = _call(f"add {track_type} track", adder, *args)
            if result is False:
                raise ResolveBuildError(f"add {track_type} track failed (observed False)")
            after = _track_count(timeline, track_type)
            if after <= count:
                raise ResolveBuildError(
                    f"add {track_type} track failed (observed count {after}, was {count})"
                )
            index = after
            added.append((timeline, track_type, index))
        name_setter = getattr(timeline, "SetTrackName", None)
        if not callable(name_setter):
            raise ResolveBuildError(f"set {track_type} track name failed: no SetTrackName()")
        result = _call(
            f"set {track_type} track name", name_setter, track_type, index, label
        )
        if result is False:
            raise ResolveBuildError(
                f"set {track_type} track name failed (observed False) for {label!r}"
            )
        name_getter = getattr(timeline, "GetTrackName", None)
        if callable(name_getter):
            try:
                actual = name_getter(track_type, index)
            except Exception:
                actual = None
            if actual not in (None, "") and str(actual) != label:
                raise ResolveBuildError(
                    f"set {track_type} track name failed (observed {actual!r}, expected {label!r})"
                )
        indexes.append(index)
    return indexes[0], indexes[1]


def _append_one(
    media_pool: Any,
    entry: dict[str, object],
    operation: str,
) -> Any:
    appender = getattr(media_pool, "AppendToTimeline", None)
    if not callable(appender):
        raise ResolveBuildError(f"{operation} failed: no AppendToTimeline()")
    result = _call(operation, appender, [entry])
    if result is None or result is False:
        raise ResolveBuildError(f"{operation} failed (observed {result!r})")
    if isinstance(result, (list, tuple)):
        items = list(result)
    else:
        items = [result]
    if len(items) != 1 or items[0] is None:
        raise ResolveBuildError(
            f"{operation} failed (observed {len(items)} appended items, expected 1)"
        )
    return items[0]


# ---------------------------------------------------------------------------
# Media pool import


def _find_folder(media_pool: Any, name: str) -> Any | None:
    root = _call("get root folder", _require_method(media_pool, "GetRootFolder", "get root folder"))
    if root is None:
        raise ResolveBuildError("get root folder failed (observed None)")
    getter = getattr(root, "GetSubFolderList", None)
    if not callable(getter):
        return None
    folders = _call("list root subfolders", getter)
    for folder in folders or []:
        if _folder_name(folder) == name:
            return folder
    return None


def _ensure_assets_bin(media_pool: Any) -> tuple[Any, bool]:
    root = _call("get root folder", _require_method(media_pool, "GetRootFolder", "get root folder"))
    if root is None:
        raise ResolveBuildError("get root folder failed (observed None)")
    existing = _find_folder(media_pool, "StageOS_Assets")
    if existing is not None:
        return existing, False
    creator = getattr(media_pool, "AddSubFolder", None)
    if not callable(creator):
        raise ResolveBuildError("create StageOS_Assets bin failed: no AddSubFolder()")
    folder = _call("create StageOS_Assets bin", creator, root, "StageOS_Assets")
    if folder is None:
        raise ResolveBuildError(f"create StageOS_Assets bin failed (observed {folder!r})")
    name = _folder_name(folder)
    if name and name != "StageOS_Assets":
        raise ResolveBuildError(
            f"create StageOS_Assets bin failed (observed {name!r})"
        )
    return folder, True


def _import_media(
    media_pool: Any,
    folder: Any,
    path: Path,
    imported: list[Any],
) -> Any:
    getter = getattr(folder, "GetClipList", None)
    clips = _call("list bin clips", getter) if callable(getter) else []
    target = _path_text(path)
    for clip in clips or []:
        if _clip_path(clip) == target:
            return clip
    importer = getattr(media_pool, "ImportMedia", None)
    if not callable(importer):
        raise ResolveBuildError("import media failed: no ImportMedia()")
    result = _call("import media", importer, [target])
    if result is None:
        raise ResolveBuildError(f"import media failed (observed None) for {target}")
    items = list(result) if isinstance(result, (list, tuple)) else [result]
    items = [item for item in items if item is not None]
    if not items:
        raise ResolveBuildError(f"import media failed (observed no items) for {target}")
    clip = items[0]
    imported.extend(items)
    observed = _clip_path(clip)
    if observed is not None and observed != target:
        raise ResolveBuildError(
            f"import media failed: reported path {observed!r}, expected {target!r}"
        )
    return clip


def _clip_frame_count(clip: Any) -> int | None:
    getter = getattr(clip, "GetClipProperty", None)
    if not callable(getter):
        return None
    try:
        raw = getter("Frames")
    except Exception:
        return None
    if raw is None or str(raw).strip() == "":
        return None
    try:
        value = int(float(str(raw).strip()))
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _item_in_track(timeline: Any, track_type: str, index: int, item: Any) -> bool:
    entries = _track_items(timeline, track_type, index)
    if entries is None:
        return True
    for candidate in entries:
        if candidate is item:
            return True
    identity = _timeline_identity(item)
    for candidate in entries:
        if _timeline_identity(candidate) == identity:
            return True
    try:
        start = _item_start(item)
        duration = _item_duration(item)
    except ResolveBuildError:
        return False
    for candidate in entries:
        try:
            if _item_start(candidate) == start and _item_duration(candidate) == duration:
                return True
        except ResolveBuildError:
            continue
    return False


# ---------------------------------------------------------------------------
# Fusion composition verification


def _verify_fusion_comp(item: Any, comp_path: Path) -> None:
    importer = getattr(item, "ImportFusionComp", None)
    if not callable(importer):
        raise ResolveBuildError("import Fusion comp failed: item exposes no ImportFusionComp()")
    result = _call("import Fusion comp", importer, str(comp_path))
    if not result:
        raise ResolveBuildError(
            f"import Fusion comp failed (observed {result!r}) for {comp_path}"
        )
    counter = getattr(item, "GetFusionCompCount", None)
    count = _call("read Fusion comp count", counter) if callable(counter) else None
    try:
        count_value = int(count)
    except (TypeError, ValueError):
        count_value = 0
    if count_value < 1:
        raise ResolveBuildError(
            f"import Fusion comp failed: Fusion comp count {count!r} is less than 1"
        )
    comp = result
    if not callable(getattr(comp, "FindTool", None)):
        getter = getattr(item, "GetFusionCompByIndex", None)
        comp = _call("find imported Fusion comp", getter, count_value) if callable(getter) else None
    finder = getattr(comp, "FindTool", None)
    if not callable(finder):
        raise ResolveBuildError("imported Fusion comp does not expose its tools")
    output = _call("find MediaOut1 in Fusion comp", finder, "MediaOut1")
    if not output:
        raise ResolveBuildError("Fusion composition is missing MediaOut1")
    get_main = getattr(output, "FindMainInput", None)
    if callable(get_main):
        main = _call("find MediaOut1 image input", get_main, 1)
        get_connected = getattr(main, "GetConnectedOutput", None)
        if not callable(get_connected) or not _call("verify MediaOut1 connection", get_connected):
            raise ResolveBuildError("Fusion MediaOut1 input is not connected")


# ---------------------------------------------------------------------------
# Rollback


def _delete_media_pool_items(media_pool: Any, items: Sequence[Any], errors: list[str]) -> None:
    if not items:
        return
    deleter = getattr(media_pool, "DeleteClips", None)
    if not callable(deleter):
        errors.append("media pool exposes no DeleteClips()")
        return
    try:
        result = deleter(list(items))
        if result is False:
            errors.append("DeleteClips returned False for imported media")
    except Exception as exc:
        errors.append(f"delete imported media failed: {exc}")


def _delete_timeline(media_pool: Any, timeline: Any, errors: list[str]) -> None:
    deleter = getattr(media_pool, "DeleteTimelines", None)
    if not callable(deleter):
        errors.append("media pool exposes no DeleteTimelines()")
        return
    try:
        result = deleter([timeline])
        if result is False:
            errors.append("DeleteTimelines returned False")
    except Exception as exc:
        errors.append(f"delete timeline failed: {exc}")


def _delete_created_bin(media_pool: Any, folder: Any, errors: list[str]) -> None:
    try:
        clips = folder.GetClipList()
    except Exception as exc:
        errors.append(f"inspect created bin failed: {exc}")
        return
    if clips:
        return
    deleter = getattr(media_pool, "DeleteFolders", None)
    if callable(deleter):
        try:
            result = deleter([folder])
            if result is False:
                errors.append("DeleteFolders returned False")
        except Exception as exc:
            errors.append(f"delete created bin failed: {exc}")
        return
    errors.append("media pool exposes no folder deletion API")


def _rollback(
    *,
    project: Any,
    media_pool: Any,
    root: Any,
    previous_timeline: Any,
    new_timeline: Any,
    added_tracks: Sequence[tuple[Any, str, int]],
    appended: Sequence[tuple[Any, Any]],
    imported: Sequence[Any],
    created_bin: Any,
) -> list[str]:
    errors: list[str] = []
    if new_timeline is not None:
        _delete_timeline(media_pool, new_timeline, errors)
    else:
        for timeline, item in reversed(list(appended)):
            deleter = getattr(timeline, "DeleteClips", None)
            if not callable(deleter):
                errors.append("timeline exposes no DeleteClips()")
                continue
            try:
                result = deleter([item], False)
                if result is False:
                    errors.append("DeleteClips returned False for appended item")
            except Exception as exc:
                errors.append(f"delete appended item failed: {exc}")
        for timeline, track_type, index in reversed(list(added_tracks)):
            deleter = getattr(timeline, "DeleteTrack", None)
            if not callable(deleter):
                errors.append("timeline exposes no DeleteTrack()")
                continue
            try:
                result = deleter(track_type, index)
                if result is False:
                    errors.append(f"DeleteTrack returned False for {track_type} {index}")
            except Exception as exc:
                errors.append(f"delete {track_type} track failed: {exc}")
    if previous_timeline is not None:
        try:
            _select_timeline(project, previous_timeline, "restore previous timeline")
        except Exception as exc:
            errors.append(f"restore previous timeline failed: {exc}")
    _delete_media_pool_items(media_pool, imported, errors)
    if created_bin is not None:
        _delete_created_bin(media_pool, created_bin, errors)
    return errors


# ---------------------------------------------------------------------------
# Public builder


def build_scene(
    scene: dict,
    *,
    timeline_name: str | None = None,
    insert_at_playhead: bool = False,
    asset_root: str | Path = ".",
    output_dir: str | Path | None = None,
    resolve: Any = None,
) -> dict:
    """Compile a scene and build it into the active Resolve project."""

    compiled = compile_scene(scene, asset_root=asset_root)
    graph = compile_fusion(compiled)
    width = int(compiled.scene["desktop"]["width"])
    height = int(compiled.scene["desktop"]["height"])
    rate = _normalize_rate(compiled.fps)
    duration = int(compiled.scene["duration_frames"])
    base_name = timeline_name or str(compiled.scene["project_name"])

    output_root = _output_root(output_dir)
    build_dir = _unique_build_dir(output_root, base_name)

    sfx_assets = ensure_sfx_assets(_sfx_directory(output_root))
    stem_path: Path | None = None
    if compiled.sfx:
        stem_path = write_sfx_stem(
            build_dir / "stageos_sfx.wav",
            compiled.sfx,
            compiled.fps,
            duration,
            sfx_assets,
        )
    carrier_path = _generate_carrier(
        build_dir / "stageos_carrier.mov", width, height, rate, duration
    )
    inst = _INJECTED_RESOLVE if resolve is None else resolve
    if inst is None:
        inst = connect_resolve()

    with _RESOLVE_LOCK:
        return _build_locked(
            compiled,
            graph,
            inst,
            timeline_name=timeline_name,
            insert_at_playhead=insert_at_playhead,
            output_dir=output_root,
            build_dir=build_dir,
            carrier_path=carrier_path,
            stem_path=stem_path,
            sfx_assets=sfx_assets,
            rate=rate,
            width=width,
            height=height,
            duration=duration,
            base_name=base_name,
        )


def _require_fusion_tools(resolve: Any, tool_ids: Sequence[str]) -> None:
    fusion = _call("get Fusion registry", _require_method(resolve, "Fusion", "get Fusion registry"))
    find = _require_method(fusion, "FindReg", "look up Fusion operator")
    missing = [tool_id for tool_id in tool_ids if not _call(f"look up Fusion operator {tool_id}", find, tool_id)]
    if missing:
        message = "Resolve has not registered Fusion tools: " + ", ".join(missing) + "."
        if any(tool_id.startswith("Fuse.StageOS") for tool_id in missing):
            message += " Install the StageOS plugin and restart Resolve before building."
        raise ResolveBuildError(message)


def _build_locked(
    compiled: CompiledScene,
    graph: Any,
    resolve: Any,
    *,
    timeline_name: str | None,
    insert_at_playhead: bool,
    output_dir: Path,
    build_dir: Path,
    carrier_path: Path,
    stem_path: Path | None,
    sfx_assets: Mapping[str, Path],
    rate: Fraction,
    width: int,
    height: int,
    duration: int,
    base_name: str,
) -> dict:
    manager, project, media_pool = _project_and_resolve(resolve)
    _require_fusion_tools(resolve, graph.tool_ids)
    get_page = getattr(resolve, "GetCurrentPage", None)
    open_page = getattr(resolve, "OpenPage", None)
    original_page = get_page() if callable(get_page) and callable(open_page) else None
    previous_timeline = _current_timeline(project)
    if insert_at_playhead and previous_timeline is None:
        raise ResolveBuildError(
            "get current timeline failed (observed None); open a timeline first"
        )

    start_frame = 0
    target_timeline = previous_timeline
    drop_setting = False
    if insert_at_playhead:
        settings = _settings_mapping(previous_timeline)
        actual_name = _timeline_name(previous_timeline)
        if timeline_name is not None and actual_name != timeline_name:
            raise ResolveBuildError(
                f"active timeline name mismatch (observed {actual_name!r}, "
                f"expected {timeline_name!r})"
            )
        actual_width = _as_int(
            _timeline_setting(previous_timeline, "timelineResolutionWidth", settings),
            "timeline width",
        )
        actual_height = _as_int(
            _timeline_setting(previous_timeline, "timelineResolutionHeight", settings),
            "timeline height",
        )
        if actual_width != width or actual_height != height:
            raise ResolveBuildError(
                "active timeline dimensions mismatch (observed "
                f"{actual_width}x{actual_height}, expected {width}x{height})"
            )
        actual_rate = _normalize_rate(
            _timeline_setting(previous_timeline, "timelineFrameRate", settings)
        )
        if actual_rate != rate:
            raise ResolveBuildError(
                f"active timeline frame rate mismatch (observed {actual_rate}, expected {rate})"
            )
        drop_setting = _truthy(
            _optional_setting(previous_timeline, "timelineDropFrameTimecode", settings)
        )
        current_tc = _call(
            "read current timecode",
            _require_method(previous_timeline, "GetCurrentTimecode", "read current timecode"),
        )
        start_tc = _call(
            "read timeline start timecode",
            _require_method(previous_timeline, "GetStartTimecode", "read timeline start timecode"),
        )
        drop_setting = drop_setting or any(";" in str(tc) for tc in (current_tc, start_tc))
        parsed_current = _parse_timecode(current_tc, rate, drop_setting=drop_setting)
        parsed_start = _parse_timecode(start_tc, rate, drop_setting=drop_setting)
        if parsed_current < parsed_start:
            parsed_current += _day_frames(rate, drop_setting)
        timeline_start = _timeline_start(previous_timeline)
        start_frame = parsed_current - parsed_start + timeline_start
        if start_frame < timeline_start:
            raise ResolveBuildError(
                f"playhead offset is negative (observed {start_frame}, timeline start {timeline_start})"
            )

    root = _call("get root folder", _require_method(media_pool, "GetRootFolder", "get root folder"))
    if root is None:
        raise ResolveBuildError("get root folder failed (observed None)")
    original_folder = None
    if callable(getattr(media_pool, "GetCurrentFolder", None)):
        original_folder = _call("read current bin", media_pool.GetCurrentFolder)

    imported: list[Any] = []
    appended: list[tuple[Any, Any]] = []
    added_tracks: list[tuple[Any, str, int]] = []
    new_timeline: Any | None = None
    created_timelines: list[Any] = []
    created_bin: Any | None = None
    asset_folder: Any | None = None
    clips_by_path: dict[str, Any] = {}
    audio_duration = 0
    video_index = 0
    audio_index = 0
    actual_name = base_name
    comp_path = build_dir / "scene.comp"
    setting_path = build_dir / "scene.setting"

    try:
        if callable(open_page) and original_page != "edit":
            opened = _call("open Edit page for timeline placement", open_page, "edit")
            if not opened:
                raise ResolveBuildError(f"open Edit page for timeline placement failed (observed {opened!r})")
        if not insert_at_playhead:
            actual_name = _unique_timeline_name(project, base_name)
            new_timeline = _create_timeline(
                project, media_pool, actual_name, rate, width, height, created=created_timelines
            )
            target_timeline = new_timeline
            start_frame = _timeline_start(new_timeline)

        asset_folder, bin_created = _ensure_assets_bin(media_pool)
        if bin_created:
            created_bin = asset_folder
        set_folder = getattr(media_pool, "SetCurrentFolder", None)
        if callable(set_folder):
            result = _call("select StageOS_Assets bin", set_folder, asset_folder)
            if result is False:
                raise ResolveBuildError("select StageOS_Assets bin failed (observed False)")

        video_index, audio_index = _ensure_tracks(
            target_timeline,
            new_timeline=not insert_at_playhead,
            added=added_tracks,
        )

        media_paths: list[str | Path] = [binding.path for binding in graph.media]
        for path in compiled.asset_paths:
            if path.suffix.lower() in _NON_MEDIA_SUFFIXES:
                continue
            media_paths.append(path)
        media_paths.extend(Path(value) for value in sfx_assets.values())
        if stem_path is not None:
            media_paths.append(stem_path)
        media_paths.append(carrier_path)
        requested = _dedupe_paths(media_paths)
        for path in requested:
            if not path.is_file():
                raise ResolveBuildError(f"media asset not found (observed {path})")
            clip = _import_media(media_pool, asset_folder, path, imported)
            clips_by_path[str(path)] = clip

        carrier_clip = clips_by_path[_path_text(carrier_path)]
        media_ids: dict[Path, str] = {}
        media_frames: dict[Path, int] = {}
        for binding in graph.media:
            path = Path(_path_text(binding.path))
            clip = clips_by_path.get(str(path))
            if clip is None:
                raise ResolveBuildError(
                    f"media clip not imported (observed {path})"
                )
            getter = getattr(clip, "GetMediaId", None)
            media_id = _call("read media id", getter) if callable(getter) else None
            if not media_id:
                raise ResolveBuildError(
                    f"read media id failed (observed {media_id!r}) for {path}"
                )
            media_ids[path] = str(media_id)
            if binding.kind != "video":
                continue
            frames = _clip_frame_count(clip)
            if frames is None:
                frames = _probe_source_frames(path)
            if frames is None:
                raise ResolveBuildError(f"resolve media duration failed for {path}")
            if not 0 <= binding.in_frame < frames or (
                binding.out_frame is not None and binding.out_frame > frames
            ):
                raise ResolveBuildError(f"media trim exceeds {frames} source frames for {path}")
            media_frames[path] = frames

        try:
            setting_path, comp_path = write_fusion(
                compiled,
                build_dir,
                media_ids=media_ids,
                media_frames=media_frames,
                frame_offset=0,
            )
        except SceneError:
            raise
        except Exception as exc:
            raise _error("write Fusion output", build_dir, exc) from exc

        current_now = _call("read current timeline", _current_timeline, project)
        if current_now is None or _timeline_identity(current_now) != _timeline_identity(target_timeline):
            raise ResolveBuildError(
                "active timeline changed before writing (observed timeline identity mismatch)"
            )

        carrier_item = _append_one(
            media_pool,
            {
                "mediaPoolItem": carrier_clip,
                "startFrame": 0,
                "endFrame": duration,
                "mediaType": 1,
                "trackIndex": video_index,
                "recordFrame": start_frame,
            },
            "append carrier",
        )
        appended.append((target_timeline, carrier_item))
        observed_start = _item_start(carrier_item)
        observed_duration = _item_duration(carrier_item)
        if observed_start != start_frame or observed_duration != duration:
            raise ResolveBuildError(
                "append carrier range mismatch (observed "
                f"{observed_start}+{observed_duration}, expected {start_frame}+{duration})"
            )
        if not _item_in_track(target_timeline, "video", video_index, carrier_item):
            raise ResolveBuildError("append carrier failed: item is not on the StageOS video track")
        if stem_path is not None:
            audio_clip = clips_by_path[_path_text(stem_path)]
            audio_entry: dict[str, object] = {
                "mediaPoolItem": audio_clip,
                "mediaType": 2,
                "trackIndex": audio_index,
                "recordFrame": start_frame,
            }
            try:
                audio_item = _append_one(media_pool, audio_entry, "append SFX stem")
            except ResolveBuildError as first_error:
                message = str(first_error)
                if not any(reason in message for reason in ("observed None", "observed False", "0 appended items")):
                    raise
                bounded = dict(audio_entry)
                bounded["startFrame"] = 0
                source_frames = _clip_frame_count(audio_clip)
                if source_frames is None:
                    source_rate = _normalize_rate(audio_clip.GetClipProperty("FPS"))
                    source_frames = float(Fraction(duration) * source_rate / rate)
                bounded["endFrame"] = source_frames
                audio_item = _append_one(
                    media_pool, bounded, "append SFX stem (bounded)"
                )
            appended.append((target_timeline, audio_item))
            audio_start = _item_start(audio_item)
            if audio_start != start_frame:
                raise ResolveBuildError(
                    f"append SFX stem start mismatch (observed {audio_start}, expected {start_frame})"
                )
            audio_duration = _item_duration(audio_item)
            if abs(audio_duration - duration) > 1:
                raise ResolveBuildError(
                    "append SFX stem duration mismatch (observed "
                    f"{audio_duration}, expected {duration} +/- 1 frame)"
                )
            if not _item_in_track(target_timeline, "audio", audio_index, audio_item):
                raise ResolveBuildError(
                    "append SFX stem failed: item is not on the SFX track"
                )

        _verify_fusion_comp(carrier_item, comp_path)
        saver = getattr(manager, "SaveProject", None)
        if not callable(saver):
            raise ResolveBuildError("save project failed: no SaveProject()")
        saved = _call("save project", saver)
        if saved is False:
            raise ResolveBuildError("save project failed (observed False)")

        return {
            "timeline_name": actual_name,
            "start_frame": start_frame,
            "duration_frames": duration,
            "fps": float(rate),
            "comp_path": str(comp_path),
            "setting_path": str(setting_path),
            "sfx_count": len(compiled.sfx),
            "video_track": video_index,
            "audio_track": audio_index,
            "audio_duration_frames": audio_duration,
        }
    except BaseException as exc:
        rollback_timeline = new_timeline
        if rollback_timeline is None and created_timelines:
            rollback_timeline = created_timelines[0]
        errors = _rollback(
            project=project,
            media_pool=media_pool,
            root=root,
            previous_timeline=previous_timeline,
            new_timeline=rollback_timeline,
            added_tracks=[
                (timeline, track_type, index)
                for timeline, track_type, index in added_tracks
                if not (rollback_timeline is not None and timeline is rollback_timeline)
            ],
            appended=appended,
            imported=imported,
            created_bin=created_bin,
        )
        if errors:
            message = str(exc)
            if not isinstance(exc, ResolveBuildError):
                message = f"build failed: {exc}"
            raise ResolveBuildError(
                message + "; cleanup failed: " + "; ".join(errors)
            ) from exc
        if isinstance(exc, (ResolveBuildError, SceneError)):
            raise
        raise ResolveBuildError(f"build failed (observed {exc!r}): {exc}") from exc
    finally:
        setter = getattr(media_pool, "SetCurrentFolder", None)
        if original_folder is not None and callable(setter):
            try:
                setter(original_folder)
            except Exception:
                pass
        if original_page and original_page != "edit":
            try:
                open_page(original_page)
            except Exception:
                pass


def build_from_file(path: str | Path, **options: Any) -> dict:
    """Load a scene file and build it, basing relative assets at its directory."""

    scene_path = Path(path).expanduser()
    scene = load_scene(scene_path)
    options = dict(options)
    if "asset_root" not in options:
        options["asset_root"] = scene_path.resolve().parent
    return build_scene(scene, **options)


# ---------------------------------------------------------------------------
# Command line and Fusion dialog


def _compile_only(path: Path, output_dir: str | Path | None) -> dict:
    scene = load_scene(path)
    compiled = compile_scene(scene, asset_root=path.resolve().parent)
    target = Path(output_dir).expanduser() if output_dir is not None else path.resolve().parent
    setting_path, comp_path = write_fusion(compiled, target)
    return {
        "setting_path": str(setting_path),
        "comp_path": str(comp_path),
        "duration_frames": int(compiled.scene["duration_frames"]),
        "fps": float(_normalize_rate(compiled.fps)),
    }


def _dialog_bmd(resolve: Any) -> Any:
    module = sys.modules.get("DaVinciResolveScript")
    if module is not None and getattr(module, "bmd", None) is not None:
        return getattr(module, "bmd")
    try:
        module = importlib.import_module("DaVinciResolveScript")
        if getattr(module, "bmd", None) is not None:
            return getattr(module, "bmd")
    except ImportError:
        pass
    fusion = resolve.Fusion() if callable(getattr(resolve, "Fusion", None)) else None
    if fusion is not None and getattr(fusion, "bmd", None) is not None:
        return getattr(fusion, "bmd")
    raise ResolveBuildError(
        "Fusion dialog failed: bmd is unavailable; enable Local scripting in Resolve"
    )


def run_dialog(resolve: Any = None, bmd: Any = None) -> None:
    """Open the small Fusion UI used by Resolve's Scripts menu launcher."""

    if resolve is None:
        resolve = _INJECTED_RESOLVE if _INJECTED_RESOLVE is not None else connect_resolve()
    fusion_getter = getattr(resolve, "Fusion", None)
    fusion = _call("get Fusion", fusion_getter) if callable(fusion_getter) else None
    if fusion is None:
        raise ResolveBuildError("get Fusion failed (observed None)")
    ui = getattr(fusion, "UIManager", None)
    if ui is None:
        raise ResolveBuildError("Fusion UIManager is unavailable")
    if bmd is None:
        bmd = _dialog_bmd(resolve)
    dispatcher = getattr(bmd, "UIDispatcher", None)
    if not callable(dispatcher):
        raise ResolveBuildError("bmd.UIDispatcher is unavailable")
    disp = dispatcher(ui)
    window = disp.AddWindow(
        {
            "ID": "StageOSBuilder",
            "WindowTitle": "StageOS Builder",
            "Geometry": [200, 200, 720, 180],
        },
        [
            ui.Label({"ID": "PathLabel", "Text": "Scene JSON", "Geometry": [10, 12, 90, 24]}),
            ui.LineEdit({"ID": "ScenePath", "Text": "", "Geometry": [100, 10, 500, 28]}),
            ui.Button({"ID": "Browse", "Text": "Browse", "Geometry": [610, 10, 90, 28]}),
            ui.Button({"ID": "Build", "Text": "Build", "Geometry": [610, 50, 90, 28]}),
            ui.Label({"ID": "Status", "Text": "", "Geometry": [10, 90, 690, 50]}),
        ],
    )
    items = window.GetItems()
    path_edit = items["ScenePath"]
    status = items["Status"]

    def browse(event: Any) -> None:
        request = getattr(globals().get("fu"), "RequestFile", None)
        if not callable(request):
            request = getattr(fusion, "RequestFile", None)
        try:
            selected = request() if callable(request) else None
        except Exception as exc:
            status.SetText(f"Browse failed: {exc}")
            return
        if selected:
            path_edit.SetText(str(selected))

    def build(event: Any) -> None:
        raw = str(path_edit.GetText() or "").strip()
        if not raw:
            status.SetText("Choose a scene JSON file first")
            return
        status.SetText("Building...")
        try:
            result = build_from_file(raw, resolve=resolve)
        except Exception as exc:
            status.SetText(f"Build failed: {exc}")
            return
        status.SetText(
            "Built %s at %s (%s frames)"
            % (result["timeline_name"], result["start_frame"], result["duration_frames"])
        )

    window.On.Browse.Clicked = browse
    window.On.Build.Clicked = build
    window.On.StageOSBuilder.Close = lambda event: disp.ExitLoop()
    window.Show()
    disp.RunLoop()
    window.Hide()


def main() -> None:
    parser = argparse.ArgumentParser(description="Build a StageOS scene in DaVinci Resolve")
    parser.add_argument("path", nargs="?", help="scene JSON file")
    parser.add_argument("--timeline", default=None, help="insert into this timeline name")
    parser.add_argument("--at-playhead", action="store_true", help="insert at the playhead")
    parser.add_argument("--output-dir", default=None, help="build output directory")
    parser.add_argument(
        "--compile-only",
        action="store_true",
        help="write scene.setting and scene.comp without Resolve",
    )
    args = parser.parse_args()

    try:
        if args.path is None:
            run_dialog()
            return
        scene_path = Path(args.path)
        if args.compile_only:
            result = _compile_only(scene_path, args.output_dir)
        else:
            result = build_from_file(
                scene_path,
                timeline_name=args.timeline,
                insert_at_playhead=args.at_playhead,
                output_dir=args.output_dir,
            )
        print(json.dumps(result, sort_keys=True))
    except (ResolveBuildError, SceneError, OSError) as exc:
        print(f"stageos_builder: {exc}", file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":  # pragma: no cover
    main()
