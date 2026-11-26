import hashlib
import wave
from array import array
from fractions import Fraction

import pytest

from core.engine import SceneError, SfxEvent
from core.sfx import CUE_NAMES, SAMPLE_RATE, ensure_sfx_assets, write_sfx_stem


def read_samples(path):
    with wave.open(str(path), "rb") as handle:
        assert handle.getnchannels() == 1
        assert handle.getsampwidth() == 2
        assert handle.getframerate() == SAMPLE_RATE
        samples = array("h")
        samples.frombytes(handle.readframes(handle.getnframes()))
    return list(samples)


def write_cue(path, samples):
    data = array("h", samples)
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(SAMPLE_RATE)
        handle.writeframes(data.tobytes())


def test_ensure_sfx_assets_creates_and_preserves_files(tmp_path):
    assets = ensure_sfx_assets(tmp_path)
    assert set(assets) == set(CUE_NAMES)
    for name, path in assets.items():
        assert path.exists()
        assert path.stem == name
        assert len(read_samples(path)) > 0

    before = {
        name: hashlib.sha256(path.read_bytes()).hexdigest()
        for name, path in assets.items()
    }
    assets_again = ensure_sfx_assets(tmp_path)
    after = {
        name: hashlib.sha256(path.read_bytes()).hexdigest()
        for name, path in assets_again.items()
    }
    assert before == after


def test_write_sfx_stem_length_and_sample_offsets(tmp_path):
    assets = ensure_sfx_assets(tmp_path / "cues")
    output = tmp_path / "stem.wav"
    write_sfx_stem(
        output,
        [SfxEvent(1, "click_down", "note")],
        Fraction(25),
        10,
        assets,
    )
    samples = read_samples(output)
    assert len(samples) == 10 * SAMPLE_RATE // 25
    assert any(value != 0 for value in samples)


def test_write_sfx_stem_mixes_at_half_up_offsets(tmp_path):
    cue = tmp_path / "blip.wav"
    write_cue(cue, [1000, -1000, 500])
    assets = {"click_down": cue}
    output = tmp_path / "stem.wav"
    write_sfx_stem(
        output,
        [SfxEvent(1, "click_down")],
        Fraction(100),
        2,
        assets,
    )
    samples = read_samples(output)
    assert len(samples) == 960
    assert samples[479] == 0
    assert samples[480:483] == [1000, -1000, 500]


def test_write_sfx_stem_mixes_same_frame_and_clips(tmp_path):
    cue = tmp_path / "loud.wav"
    write_cue(cue, [30000, -30000])
    assets = {"click_down": cue}
    output = tmp_path / "stem.wav"
    write_sfx_stem(
        output,
        [SfxEvent(0, "click_down"), SfxEvent(0, "click_down")],
        Fraction(100),
        2,
        assets,
    )
    samples = read_samples(output)
    assert samples[0] == 32767
    assert samples[1] == -32768


def test_write_sfx_stem_rejects_unknown_or_out_of_bounds_cues(tmp_path):
    assets = ensure_sfx_assets(tmp_path / "cues")
    with pytest.raises(SceneError):
        write_sfx_stem(
            tmp_path / "a.wav",
            [SfxEvent(0, "explosion")],
            Fraction(30),
            10,
            assets,
        )
    with pytest.raises(SceneError):
        write_sfx_stem(
            tmp_path / "b.wav",
            [SfxEvent(10, "click_down")],
            Fraction(30),
            10,
            assets,
        )
