"""Deterministic tests for the Resolve builder (no GUI, fake Resolve API)."""

from __future__ import annotations

import copy
import json
import shutil
import wave
from fractions import Fraction
from pathlib import Path

import pytest

from core.engine import SceneError
from resolve_plugin.scripts import stageos_builder as builder

ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# Minimal fake Resolve API


class FakeTool:
    def __init__(self, connected: bool = True) -> None:
        self.connected = connected

    def GetInput(self, name: str):
        return True if self.connected else None


class FakeComp:
    def __init__(self) -> None:
        self.tool = FakeTool()

    def FindTool(self, name: str):
        return self.tool if name == "MediaOut1" else None


class FakeClip:
    def __init__(self, path: str, media_id: str, frames: int | None) -> None:
        self.path = path
        self.media_id = media_id
        self.frames = frames

    def GetClipProperty(self, key: str):
        if key == "File Path":
            return self.path
        if key == "Frames":
            return None if self.frames is None else str(self.frames)
        return None

    def GetMediaId(self):
        return self.media_id


class FakeTimelineItem:
    def __init__(self, clip: FakeClip, start: int, duration: int) -> None:
        self.clip = clip
        self.start = start
        self.duration = duration
        self.comps: list[FakeComp] = []
        self.fail_comp = False

    def GetStart(self):
        return self.start

    def GetDuration(self):
        return self.duration

    def GetMediaId(self):
        return self.clip.media_id

    def ImportFusionComp(self, path: str):
        if self.fail_comp:
            return False
        self.comps.append(FakeComp())
        return True

    def GetFusionCompCount(self):
        return len(self.comps)

    def GetFusionCompByIndex(self, index: int):
        if 1 <= index <= len(self.comps):
            return self.comps[index - 1]
        return None


class FakeTimeline:
    def __init__(self, name: str, width: int = 1920, height: int = 1080, fps: str = "24") -> None:
        self.name = name
        self.settings = {
            "timelineResolutionWidth": str(width),
            "timelineResolutionHeight": str(height),
            "timelineFrameRate": fps,
            "timelinePlaybackFrameRate": fps,
            "timelineDropFrameTimecode": "0",
        }
        self.tracks: dict[str, list[list[FakeTimelineItem]]] = {
            "video": [[]],
            "audio": [[]],
        }
        self.track_names: dict[tuple[str, int], str] = {}
        self.start_frame = 0
        self.start_timecode = "01:00:00:00"
        self.current_timecode = "01:00:00:00"
        self.append_calls: list[list[dict]] = []
        self.fail_append = False
        self.bad_video_start_offset = 0
        self.deleted_clips: list[FakeTimelineItem] = []
        self.deleted_tracks: list[tuple[str, int]] = []
        self.settings_calls: list[dict] = []

    def GetName(self):
        return self.name

    def GetSettings(self):
        return list(self.settings.items())

    def GetSetting(self, key: str):
        return self.settings.get(key)

    def SetSettings(self, values: dict):
        self.settings_calls.append(dict(values))
        for key, value in values.items():
            self.settings[key] = str(value)
        return True

    def GetStartFrame(self):
        return self.start_frame

    def GetStartTimecode(self):
        return self.start_timecode

    def GetCurrentTimecode(self):
        return self.current_timecode

    def GetUniqueId(self):
        return f"timeline-{id(self)}"

    def GetTrackCount(self, track_type: str):
        return len(self.tracks[track_type])

    def AddTrack(self, track_type: str, kind: str | None = None):
        self.tracks[track_type].append([])
        return True

    def DeleteTrack(self, track_type: str, index: int):
        self.deleted_tracks.append((track_type, index))
        del self.tracks[track_type][index - 1]
        return True

    def SetTrackName(self, track_type: str, index: int, name: str):
        self.track_names[(track_type, index)] = name
        return True

    def GetTrackName(self, track_type: str, index: int):
        return self.track_names.get((track_type, index), "")

    def GetItemListInTrack(self, track_type: str, index: int):
        if index < 1 or index > len(self.tracks[track_type]):
            return []
        return list(self.tracks[track_type][index - 1])

    def append(self, entries: list[dict]):
        self.append_calls.append(copy.deepcopy(entries))
        if self.fail_append:
            return []
        items = []
        for entry in entries:
            clip = entry["mediaPoolItem"]
            start = int(entry.get("recordFrame", 0))
            if entry.get("mediaType") == 1:
                start += self.bad_video_start_offset
            if "endFrame" in entry:
                duration = int(entry["endFrame"]) - int(entry.get("startFrame", 0))
            else:
                duration = int(clip.frames or 0)
            index = int(entry["trackIndex"])
            item = FakeTimelineItem(clip, start, duration)
            item.fail_comp = getattr(self, "fail_comp", False)
            self.tracks[entry["mediaType"] == 2 and "audio" or "video"][index - 1].append(item)
            items.append(item)
        return items

    def DeleteClips(self, items, ripple: bool = False):
        self.deleted_clips.extend(items)
        for track_type in ("video", "audio"):
            for track in self.tracks[track_type]:
                track[:] = [item for item in track if item not in items]
        return True


class FakeFolder:
    def __init__(self, name: str) -> None:
        self.name = name
        self.clips: list[FakeClip] = []
        self.subfolders: list[FakeFolder] = []

    def GetName(self):
        return self.name

    def GetSubFolderList(self):
        return list(self.subfolders)

    def AddSubFolder(self, name: str):
        folder = FakeFolder(name)
        self.subfolders.append(folder)
        return folder

    def GetClipList(self):
        return list(self.clips)

    def DeleteSubFolder(self, folder):
        self.subfolders.remove(folder)
        return True


class FakeMediaPool:
    def __init__(self, project: FakeProject) -> None:
        self.project = project
        self.root = FakeFolder("Master")
        self.current = self.root
        self.import_calls: list[list[str]] = []
        self.media_counter = 0
        self.deleted_media: list[FakeClip] = []
        self.wav_frames = 30

    def GetRootFolder(self):
        return self.root

    def GetCurrentFolder(self):
        return self.current

    def SetCurrentFolder(self, folder):
        self.current = folder
        return True

    def AppendToTimeline(self, entries: list[dict]):
        return self.project.current.append(entries)

    def AddSubFolder(self, parent, name):
        return parent.AddSubFolder(name)

    def ImportMedia(self, paths):
        self.import_calls.append(list(paths))
        created = []
        for path in paths:
            self.media_counter += 1
            suffix = Path(path).suffix.lower()
            frames = self.wav_frames if suffix == ".wav" else (120 if suffix == ".mov" else None)
            clip = FakeClip(str(Path(path)), f"media-{self.media_counter}", frames)
            self.current.clips.append(clip)
            created.append(clip)
        return created

    def CreateEmptyTimeline(self, name: str):
        timeline = FakeTimeline(name)
        self.project.timelines.append(timeline)
        return timeline

    def DeleteTimelines(self, timelines):
        for timeline in timelines:
            if timeline in self.project.timelines:
                self.project.timelines.remove(timeline)
            if self.project.current is timeline:
                self.project.current = None
        return True

    def DeleteClips(self, clips):
        self.deleted_media.extend(clips)
        for folder in self._folders(self.root):
            folder.clips[:] = [clip for clip in folder.clips if clip not in clips]
        return True

    def DeleteFolders(self, folders):
        for folder in folders:
            if folder in self.root.subfolders:
                self.root.subfolders.remove(folder)
        return True

    def _folders(self, folder: FakeFolder):
        yield folder
        for child in folder.subfolders:
            yield from self._folders(child)


class FakeProject:
    def __init__(self) -> None:
        self.timelines: list[FakeTimeline] = []
        self.current: FakeTimeline | None = None
        self.media_pool = FakeMediaPool(self)
        self.manager: FakeProjectManager | None = None

    def GetMediaPool(self):
        return self.media_pool

    def GetTimelineCount(self):
        return len(self.timelines)

    def GetTimelineByIndex(self, index: int):
        if 1 <= index <= len(self.timelines):
            return self.timelines[index - 1]
        return None

    def GetCurrentTimeline(self):
        return self.current

    def SetCurrentTimeline(self, timeline):
        self.current = timeline
        return True

    def GetName(self):
        return "Project"


class FakeProjectManager:
    def __init__(self, project: FakeProject) -> None:
        self.project = project
        self.save_calls = 0

    def GetCurrentProject(self):
        return self.project

    def SaveProject(self):
        self.save_calls += 1
        return True


class FakeResolve:
    def __init__(self, project: FakeProject) -> None:
        self.manager = FakeProjectManager(project)
        self.missing_tools = set()
        project.manager = self.manager

    def Fusion(self):
        return self

    def FindReg(self, tool_id):
        return None if tool_id in self.missing_tools else tool_id

    def GetProjectManager(self):
        return self.manager


# ---------------------------------------------------------------------------
# Helpers


def _scene(
    *,
    name: str = "Scene",
    fps=30,
    duration: int = 30,
    media_path: Path | None = None,
) -> dict:
    windows = []
    if media_path is not None:
        windows.append(
            {
                "id": "media",
                "type": "media",
                "style": "bar",
                "title": "Media",
                "rect": {"x": 100, "y": 100, "width": 640, "height": 360},
                "start_frame": 0,
                "payload": {"path": str(media_path), "in_frame": 0},
            }
        )
    return {
        "version": 1,
        "project_name": name,
        "duration_frames": duration,
        "desktop": {
            "width": 1920,
            "height": 1080,
            "fps": fps,
            "theme": "light",
            "wallpaper": {"type": "solid", "color": "#000000"},
        },
        "windows": windows,
        "cursor_actions": [],
        "camera": [],
    }


def _setup(tmp_path: Path, monkeypatch, scene: dict, *, existing: bool = True):
    project = FakeProject()
    if existing:
        desktop = scene["desktop"]
        timeline = FakeTimeline(
            scene["project_name"],
            width=int(desktop["width"]),
            height=int(desktop["height"]),
            fps=builder._decimal_rate(builder._normalize_rate(desktop["fps"])),
        )
        project.timelines.append(timeline)
        project.current = timeline
    resolve = FakeResolve(project)

    def fake_carrier(path: Path, width: int, height: int, rate, frames: int):
        Path(path).write_bytes(b"carrier")
        return Path(path)

    monkeypatch.setattr(builder, "_generate_carrier", fake_carrier)
    monkeypatch.setattr(builder, "_sfx_directory", lambda output_root: tmp_path / "sfx")
    return resolve, project


def _find_timeline(project: FakeProject, name: str) -> FakeTimeline:
    for timeline in project.timelines:
        if timeline.name == name:
            return timeline
    raise AssertionError(f"timeline {name!r} not found")


def _carrier_entry(timeline: FakeTimeline) -> dict:
    for call in timeline.append_calls:
        for entry in call:
            if entry.get("mediaType") == 1:
                return entry
    raise AssertionError("no carrier append")


# ---------------------------------------------------------------------------
# Tests


def test_new_timeline_unique_name_exact_append_and_media_ids(tmp_path, monkeypatch):
    video = tmp_path / "clip.mov"
    video.write_bytes(b"video")
    scene = _scene(name="My Scene", media_path=video)
    resolve, project = _setup(tmp_path, monkeypatch, scene)

    result = builder.build_scene(scene, asset_root=tmp_path, output_dir=tmp_path / "out", resolve=resolve)

    assert result["timeline_name"] == "My Scene (2)"
    assert result["start_frame"] == 0
    assert result["duration_frames"] == 30
    assert result["video_track"] == 1
    assert result["audio_track"] == 1
    assert result["sfx_count"] >= 1
    assert result["audio_duration_frames"] == 30
    assert Path(result["comp_path"]).is_file()
    assert Path(result["setting_path"]).is_file()
    assert Path(result["comp_path"]).read_text(encoding="utf-8").startswith("Composition")

    timeline = _find_timeline(project, "My Scene (2)")
    assert timeline.settings_calls[1]["timelineFrameRate"] == "30"
    entry = _carrier_entry(timeline)
    assert set(entry) == {
        "mediaPoolItem",
        "startFrame",
        "endFrame",
        "mediaType",
        "trackIndex",
        "recordFrame",
    }
    assert entry["startFrame"] == 0
    assert entry["endFrame"] == 30
    assert entry["mediaType"] == 1
    assert entry["trackIndex"] == 1
    assert entry["recordFrame"] == 0
    assert len(timeline.tracks["video"][0]) == 1
    assert timeline.tracks["video"][0][0].GetFusionCompCount() == 1
    assert project.manager.save_calls == 1

    comp_text = Path(result["comp_path"]).read_text(encoding="utf-8")
    bindings = [clip for clip in project.media_pool.root.subfolders[0].clips if clip.path == str(video)]
    assert len(bindings) == 1
    assert bindings[0].media_id in comp_text
    assert "GlobalRange = { 0, 0 }" not in comp_text
    assert "GlobalRange = { 0, 29 }" in comp_text


def test_validation_blocks_all_resolve_writes(tmp_path, monkeypatch):
    scene = _scene()
    scene["duration_frames"] = 0
    resolve, project = _setup(tmp_path, monkeypatch, scene)

    def forbidden(*args, **kwargs):
        raise AssertionError("carrier must not be generated for an invalid scene")

    monkeypatch.setattr(builder, "_generate_carrier", forbidden)
    with pytest.raises(SceneError):
        builder.build_scene(scene, output_dir=tmp_path / "out", resolve=resolve)

    assert project.media_pool.import_calls == []
    assert project.manager.save_calls == 0
    assert project.timelines == [] or len(project.timelines) == 1
    assert project.media_pool.root.subfolders == []


def test_fractional_rate_drop_frame_at_playhead(tmp_path, monkeypatch):
    scene = _scene(fps="30000/1001", duration=100)
    resolve, project = _setup(tmp_path, monkeypatch, scene)
    timeline = project.current
    timeline.settings.update(
        {
            "timelineFrameRate": "29.97",
            "timelinePlaybackFrameRate": "29.97",
            "timelineDropFrameTimecode": "1",
        }
    )
    timeline.start_timecode = "01:00:00;00"
    timeline.current_timecode = "01:00:01;02"
    timeline.start_frame = 1000

    result = builder.build_scene(
        scene,
        insert_at_playhead=True,
        timeline_name="Scene",
        output_dir=tmp_path / "out",
        resolve=resolve,
    )

    assert result["start_frame"] == 1032
    assert result["timeline_name"] == "Scene"
    assert _carrier_entry(timeline)["recordFrame"] == 1032
    assert "GlobalRange = { 0, 99 }" in Path(result["comp_path"]).read_text(encoding="utf-8")


def test_drop_frame_rejects_skipped_label(tmp_path, monkeypatch):
    scene = _scene(fps="30000/1001")
    resolve, project = _setup(tmp_path, monkeypatch, scene)
    timeline = project.current
    timeline.settings.update(
        {"timelineFrameRate": "29.97", "timelinePlaybackFrameRate": "29.97"}
    )
    timeline.start_timecode = "01:01:00;01"
    timeline.current_timecode = "01:01:00;02"

    with pytest.raises(builder.ResolveBuildError):
        builder.build_scene(
            scene,
            insert_at_playhead=True,
            output_dir=tmp_path / "out",
            resolve=resolve,
        )
    assert timeline.append_calls == []


def test_insert_preserves_original_tracks_and_restores_bin(tmp_path, monkeypatch):
    scene = _scene(duration=30)
    resolve, project = _setup(tmp_path, monkeypatch, scene)
    timeline = project.current
    video_clip = FakeClip("/old/video.mov", "old-v", 100)
    audio_clip = FakeClip("/old/audio.wav", "old-a", 100)
    old_video = FakeTimelineItem(video_clip, 0, 10)
    old_audio = FakeTimelineItem(audio_clip, 0, 10)
    timeline.tracks["video"][0].append(old_video)
    timeline.tracks["audio"][0].append(old_audio)
    old_bin = project.media_pool.root.AddSubFolder("Somewhere")
    project.media_pool.current = old_bin

    result = builder.build_scene(
        scene, insert_at_playhead=True, output_dir=tmp_path / "out", resolve=resolve
    )

    assert result["video_track"] == 2
    assert result["audio_track"] == 2
    assert timeline.tracks["video"][0] == [old_video]
    assert timeline.tracks["audio"][0] == [old_audio]
    assert len(timeline.tracks["video"][1]) == 1
    assert project.media_pool.current is old_bin
    assert len(project.timelines) == 1


def test_rollback_on_comp_import_failure(tmp_path, monkeypatch):
    scene = _scene(duration=30)
    resolve, project = _setup(tmp_path, monkeypatch, scene)
    timeline = project.current
    timeline.fail_comp = True
    old_bin = project.media_pool.root.AddSubFolder("Elsewhere")
    project.media_pool.current = old_bin

    with pytest.raises(builder.ResolveBuildError):
        builder.build_scene(
            scene, insert_at_playhead=True, output_dir=tmp_path / "out", resolve=resolve
        )

    assert project.current is timeline
    assert timeline.GetTrackCount("video") == 1
    assert timeline.GetTrackCount("audio") == 1
    assert timeline.tracks["video"][0] == []
    assert timeline.tracks["audio"][0] == []
    assert project.media_pool.current is old_bin
    assert project.manager.save_calls == 0
    # Newly imported media and the created destination bin are removed.
    folders = {folder.GetName(): folder for folder in project.media_pool.root.subfolders}
    assert "StageOS_Assets" not in folders
    assert folders["Elsewhere"].clips == []


def test_rollback_on_out_of_range_append(tmp_path, monkeypatch):
    scene = _scene(duration=30)
    resolve, project = _setup(tmp_path, monkeypatch, scene)
    timeline = project.current
    timeline.bad_video_start_offset = 5

    with pytest.raises(builder.ResolveBuildError):
        builder.build_scene(
            scene, insert_at_playhead=True, output_dir=tmp_path / "out", resolve=resolve
        )

    assert project.current is timeline
    assert timeline.GetTrackCount("video") == 1
    assert timeline.GetTrackCount("audio") == 1
    assert timeline.tracks["video"][0] == []
    assert timeline.tracks["audio"][0] == []
    assert project.manager.save_calls == 0
    assert project.media_pool.import_calls != []
    assert project.media_pool.deleted_media != []
    # All imported clips were removed from the created bin, which is then deleted.
    assert all(not folder.clips for folder in project.media_pool.root.subfolders)
    assert [folder.GetName() for folder in project.media_pool.root.subfolders] == []


def test_compile_only_writes_files_without_resolve(tmp_path, monkeypatch, capsys):
    scene_path = tmp_path / "scene.json"
    scene_path.write_text(json.dumps(_scene(duration=12)), encoding="utf-8")
    output = tmp_path / "compiled"

    monkeypatch.setattr(
        builder.sys,
        "argv",
        ["stageos_builder.py", str(scene_path), "--compile-only", "--output-dir", str(output)],
    )
    builder.main()
    result = json.loads(capsys.readouterr().out)
    assert (output / "scene.setting").is_file()
    assert (output / "scene.comp").is_file()
    assert result["duration_frames"] == 12
    assert result["setting_path"].endswith("scene.setting")
    assert result["comp_path"].endswith("scene.comp")


def test_audio_stem_length_is_reported(tmp_path, monkeypatch):
    scene = _scene(duration=48)
    scene["windows"] = [
        {
            "id": "note",
            "type": "note",
            "style": "plain",
            "title": "Note",
            "rect": {"x": 10, "y": 10, "width": 300, "height": 200},
            "start_frame": 0,
            "payload": {"text": "hello"},
        }
    ]
    resolve, project = _setup(tmp_path, monkeypatch, scene)
    project.media_pool.wav_frames = 48

    result = builder.build_scene(
        scene, insert_at_playhead=True, output_dir=tmp_path / "out", resolve=resolve
    )

    assert result["sfx_count"] >= 1
    assert result["audio_duration_frames"] == 48
    timeline = project.current
    audio_entries = [
        entry
        for call in timeline.append_calls
        for entry in call
        if entry.get("mediaType") == 2
    ]
    assert len(audio_entries) == 1
    assert "startFrame" not in audio_entries[0]
    assert "endFrame" not in audio_entries[0]
    assert audio_entries[0]["recordFrame"] == result["start_frame"]


@pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="ffmpeg/ffprobe not installed",
)
def test_actual_carrier_at_tiny_resolution(tmp_path):
    carrier = tmp_path / "tiny.mov"
    builder._generate_carrier(carrier, 64, 36, Fraction(24), 4)
    assert carrier.is_file()
    builder._validate_carrier(carrier, 64, 36, Fraction(24), 4)


def test_new_timeline_can_start_from_project_with_no_timelines(tmp_path, monkeypatch):
    scene = _scene()
    resolve, project = _setup(tmp_path, monkeypatch, scene, existing=False)
    result = builder.build_scene(scene, resolve=resolve, output_dir=tmp_path / "out")
    assert project.current.name == result["timeline_name"]
    assert len(project.timelines) == 1


def test_unregistered_fuse_stops_build_before_timeline_changes(tmp_path, monkeypatch):
    scene = _scene()
    resolve, project = _setup(tmp_path, monkeypatch, scene)
    resolve.missing_tools.add("Fuse.StageOSCursor")

    with pytest.raises(builder.ResolveBuildError, match=r"Fuse\.StageOSCursor.*restart Resolve"):
        builder.build_scene(scene, resolve=resolve, output_dir=tmp_path / "out")
    assert len(project.timelines) == 1
    assert not project.media_pool.import_calls
    assert not project.current.append_calls
