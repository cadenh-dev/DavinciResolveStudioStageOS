"""Deterministic StageOS SFX cue generation and Fairlight stem mixing."""

from __future__ import annotations

import math
import os
import wave
from array import array
from fractions import Fraction
from pathlib import Path
from typing import Mapping, Sequence

from .engine import SceneError, SfxEvent

SAMPLE_RATE = 48000
CUE_NAMES = ("click_down", "click_up", "drag_start", "keystroke", "window_open")


def _round_half_up(value: Fraction) -> int:
    return (value.numerator * 2 + value.denominator) // (2 * value.denominator)


def _cue_samples(name: str) -> list[int]:
    if name == "click_down":
        duration, decay, amplitude = 0.045, 55.0, 0.45
        tone = lambda t: math.sin(2.0 * math.pi * 480.0 * t) + 0.35 * math.sin(
            2.0 * math.pi * 960.0 * t
        )
    elif name == "click_up":
        duration, decay, amplitude = 0.032, 70.0, 0.32
        tone = lambda t: math.sin(2.0 * math.pi * 700.0 * t) + 0.25 * math.sin(
            2.0 * math.pi * 1180.0 * t
        )
    elif name == "drag_start":
        duration, decay, amplitude = 0.065, 38.0, 0.26
        tone = lambda t: (
            0.55 * math.sin(2.0 * math.pi * 92.0 * t)
            + 0.30 * math.sin(2.0 * math.pi * 137.0 * t + 0.4)
            + 0.15 * math.sin(2.0 * math.pi * 233.0 * t + 1.1)
        )
    elif name == "keystroke":
        duration, decay, amplitude = 0.022, 120.0, 0.22
        tone = lambda t: math.sin(2.0 * math.pi * 1750.0 * t) + 0.4 * math.sin(
            2.0 * math.pi * 2600.0 * t + 0.9
        )
    elif name == "window_open":
        duration, decay, amplitude = 0.16, 16.0, 0.30

        def tone(t: float) -> float:
            phase = 2.0 * math.pi * (280.0 * t + (620.0 - 280.0) * t * t / (2.0 * duration))
            return math.sin(phase) + 0.2 * math.sin(2.0 * phase)
    else:
        raise SceneError(f"Unknown SFX cue: {name!r}")

    count = int(round(duration * SAMPLE_RATE))
    attack = 0.0025
    samples: list[int] = []
    for index in range(count):
        t = index / SAMPLE_RATE
        envelope = math.exp(-decay * t) * (1.0 - math.exp(-t / attack))
        value = amplitude * envelope * tone(t)
        samples.append(int(max(-1.0, min(1.0, value)) * 32767.0))
    return samples


def _write_wav(path: Path, samples: Sequence[int]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    data = array("h", samples)
    with wave.open(str(temporary), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(SAMPLE_RATE)
        handle.writeframes(data.tobytes())
    os.replace(temporary, path)


def ensure_sfx_assets(directory: str | Path) -> dict[str, Path]:
    """Create any missing deterministic cue WAVs and return all five paths."""

    root = Path(directory)
    root.mkdir(parents=True, exist_ok=True)
    assets: dict[str, Path] = {}
    for name in CUE_NAMES:
        path = root / f"{name}.wav"
        if not path.exists():
            _write_wav(path, _cue_samples(name))
        assets[name] = path
    return assets


def _read_cue(path: Path) -> list[int]:
    try:
        with wave.open(str(path), "rb") as handle:
            channels = handle.getnchannels()
            sample_width = handle.getsampwidth()
            rate = handle.getframerate()
            raw = handle.readframes(handle.getnframes())
    except (OSError, wave.Error) as exc:
        raise SceneError(f"Unable to read SFX cue {path}: {exc}") from exc
    if sample_width != 2 or channels != 1:
        raise SceneError(f"SFX cue {path} must be mono 16-bit PCM")
    if rate != SAMPLE_RATE:
        raise SceneError(f"SFX cue {path} must be {SAMPLE_RATE} Hz")
    samples = array("h")
    samples.frombytes(raw)
    return list(samples)


def write_sfx_stem(
    path: str | Path,
    events: Sequence[SfxEvent],
    fps: Fraction,
    duration_frames: int,
    assets: Mapping[str, Path],
) -> Path:
    """Mix cue onsets into one mono 48 kHz 16-bit PCM stem for the scene."""

    fps = Fraction(fps)
    if fps <= 0:
        raise SceneError(f"fps must be positive, got {fps}")
    if duration_frames < 1:
        raise SceneError("duration_frames must be positive")

    total = _round_half_up(Fraction(duration_frames * SAMPLE_RATE, 1) / fps)
    accumulator = [0] * total

    for event in events:
        cue_path = assets.get(event.kind)
        if cue_path is None:
            raise SceneError(f"Unknown SFX cue: {event.kind!r}")
        if event.frame < 0 or event.frame >= duration_frames:
            raise SceneError(
                f"SFX cue {event.kind!r} frame {event.frame} is outside scene bounds"
            )
        samples = _read_cue(Path(cue_path))
        offset = _round_half_up(Fraction(event.frame * SAMPLE_RATE, 1) / fps)
        if offset >= total:
            raise SceneError(f"SFX cue {event.kind!r} starts beyond the scene")
        limit = min(len(samples), total - offset)
        for index in range(limit):
            accumulator[offset + index] += samples[index]

    mixed = [max(-32768, min(32767, value)) for value in accumulator]
    output = Path(path)
    _write_wav(output, mixed)
    return output
