# Integration contracts

[Core types and scene semantics](core-contract.md) are the input to the native compiler. Time and coordinates use scene frames and top-left canvas pixels until Fusion serialization.

```python
# resolve_plugin/serializer.py
@dataclass(frozen=True)
class Binding:
    name: str
    path: Path
    kind: str
    in_frame: int = 0
    out_frame: int | None = None
    loop: bool = False

@dataclass(frozen=True)
class FusionGraph:
    settings: str
    comp: str
    media: tuple[Binding, ...]
    tool_ids: tuple[str, ...]

def lua_value(value: object) -> str: ...
def compile_fusion(compiled: CompiledScene, *, media_ids: Mapping[Path, str] | None = None,
                   frame_offset: int = 0, media_frames: Mapping[Path, int] | None = None) -> FusionGraph: ...
def write_fusion(compiled: CompiledScene, directory: str | Path, *,
                 media_ids: Mapping[Path, str] | None = None,
                 frame_offset: int = 0, media_frames: Mapping[Path, int] | None = None) -> tuple[Path, Path]: ...

# resolve_plugin/scripts/stageos_builder.py
class ResolveBuildError(RuntimeError): ...
def connect_resolve() -> Any: ...
def build_scene(scene: dict, *, timeline_name: str | None = None,
                insert_at_playhead: bool = False, asset_root: str | Path = ".",
                output_dir: str | Path | None = None, resolve: Any = None) -> dict: ...
def build_from_file(path: str | Path, **options: Any) -> dict: ...
def main() -> None: ...
```

## Fusion

Serialize finite Lua values, escape arbitrary text, and reject null. The settings are an `ordered()` Tools table. The comp is a `Composition` with inclusive GlobalRange and RenderRange and a single connected MediaOut1. Use linear 1-frame BezierSpline samples and stepped switching. Flip y for Fusion normalized Points. Put native Text+ and media in a shared window branch with window transforms, content clipping and per-window blur ahead of stacking. Use Text+ WriteOn for prefix animation and retain editability across rewrites. Share window branches across Merge stacks for observed z orders and gate complete stacks on discrete z changes. Put the only cursor ahead of the global camera Transform with lens blur and vignette after the transform. Live media nodes use MediaIn and resolved Media Pool IDs, per-source trims, looping and time mapping. Include source metadata and an explicit offline diagnostic for unbound media.

Lua Fuses register through FuRegisterClass, Create(), Process(req), and DVIPComputeNode. Use Blackmagic's portable [Fuse SDK](https://documents.blackmagicdesign.com/UserManuals/Fusion_Fuse_SDK.pdf) APIs with __KERNEL__, TEXTURE2D, _tex2DVec4, premultiplied RGBA, and bounds checks. Image output ID is Output. Input image ID is Input. Registry/control IDs are:

- StageOSWindowFrame accepts Width, Height, WindowX, WindowY, WindowWidth, WindowHeight, Radius, ShadowSoftness, Theme (light 0), Style (bar 0, overlay 1, plain 2, webcam 3), and TitleHeight. Input is full-canvas prelaid content. Draw a shadow, background, rounded content mask, border, chrome, controls and badge. Native Text+ supplies titles and timers.
- StageOSCursor accepts Width and Height (zero uses input size), X, Y, Visible, Mode (pointer 0, highlight 1, arrow 2), Angle (clockwise degrees), Scale, and optional Glyph image. Coordinates retain subpixel precision, glyph hotspot is top left and hidden cursor passes through Input.
- StageOSDesktop accepts Width, Height, Theme, WallpaperRed, WallpaperGreen, WallpaperBlue, WallpaperAlpha, DockEnabled, IconCount. Input is optional wallpaper in cover framing. Draw the optional dock and default icon grid. Authored folder positions and labels use native scene nodes.

The four editable window macros and four Edit Page generators use native Text+, Background, Merge and StageOSWindowFrame. Publish controls through InstanceInput and a single image InstanceOutput.

## Timeline placement

Validate and prepare the scene before writes. Check that Resolve has registered the Fusion operators used by the graph. If inserting at playhead, address the active timeline at the exact timecode including drop-frame and timeline start, verify matching dimensions/rate, and append onto dedicated video and audio tracks. Otherwise create a uniquely named timeline matching the scene and start at its first frame. Resolve's zero-argument InsertFusionCompositionIntoTimeline lacks public duration control. Use an exact-length inert ProRes MOV media carrier at the scene rate and dimensions with a native Fusion composition attached by ImportFusionComp. The carrier supplies only exact edit placement. Use a dedicated StageOS_Assets media bin, bind imported sources and their durations to MediaIn, and put the mixed WAV stem on a dedicated StageOS SFX Fairlight track. Verify both returned item ranges, inspect the attached comp, save the project on success, and roll back items and tracks or timeline created by a failed build. Restore selected bin. Result keys include timeline_name, start_frame, duration_frames, comp_path, setting_path, sfx_count, video_track, and audio_track.

Utility main() uses Fusion UIManager, an injected Resolve/Fusion/bmd handle when available, and a picker/status. External connect_resolve() imports DaVinciResolveScript via normal module search, RESOLVE_SCRIPT_API, or canonical Linux Modules paths.

## MCP and install

```python
def create_desktop_scene(project_name: str, width: int, height: int, fps: int | str,
                         theme: str, wallpaper: dict, dock_enabled: bool,
                         duration_frames: int | None = None,
                         cursor_policy: str = "preempt") -> dict: ...
def spawn_window(window_id: str, type: str, style: str, x: float, y: float,
                 width: float, height: float, start_frame: int, entrance: str | dict,
                 payload: dict, end_frame: int | None = None,
                 exit: str | dict | None = None, title: str | None = None) -> dict: ...
def queue_cursor_action(action: str, target_window_id: str | None, start_frame: int,
                        duration_frames: int, params: dict, easing: str = "minimum_jerk") -> dict: ...
def set_virtual_camera(mode: str, target_window_id: str | None, zoom: float,
                       dof_blur: float, start_frame: int, end_frame: int, easing: str = "minimum_jerk",
                       options: dict | None = None) -> dict: ...
def import_action_log(video_path: str, log_path: str, mode: str, click_offset_frames: int = 0) -> dict: ...
def validate_and_preview_timeline() -> dict: ...
def build_in_resolve(timeline_name: str, insert_at_playhead: bool = False) -> dict: ...
def main() -> None: ...
```

FastMCP synchronous stdio tools, single locked draft per server, atomic persistence with STAGEOS_DRAFT_PATH, relative files based at STAGEOS_ASSET_ROOT or cwd. On validation/persistence failure preserve draft. Inferred duration starts at ten seconds rounded up and extends to fit edits. Explicit duration is fixed. Positive dof_blur defaults focus to target_window_id. Recording import adds recording-N at frame zero centered at 80% canvas size and extends inferred duration to cover log. Preview uses CompiledScene.summary() and has no side effects. Build revalidates snapshot and uses the shared Utility builder.

Installer command is `scripts/install_resolve_plugin.sh [--dry-run] [--base-path FUSION_DIR] [--copy]`. Default symlinks; install Fuses/StageOS, Macros/StageOS, Templates/Edit/Generators/StageOS, Scripts/Utility, Scripts/Comp. Dry-run performs no writes. Copy mode keeps Python module and schema discovery working. Preserve conflicting unrelated destinations.
