# Scene and core contract

StageOS uses an original flat desktop design. Resolve's Fusion graph and Fairlight tracks are the editable outputs. Scene validation, replay, timing, and SFX generation are independent of Resolve.

## Public Python interfaces

Python 3.10–3.12. JSON objects are plain dictionaries. Use frozen dataclasses for compiled states and tuple collections for ordered results.

```python
# core/engine.py
class SceneError(ValueError): ...

@dataclass(frozen=True)
class Point:
    x: float
    y: float

@dataclass(frozen=True)
class Rect:
    x: float
    y: float
    width: float
    height: float

@dataclass(frozen=True)
class FilterState:
    mode: str
    rect: Rect
    strength: float

@dataclass(frozen=True)
class WindowState:
    id: str
    rect: Rect
    opacity: float
    z: int
    text: str
    scroll_line: int
    highlight_line: int | None
    selection: tuple[int, int] | None
    filters: tuple[FilterState, ...]
    message_count: int
    speaking: tuple[tuple[str, float], ...]

@dataclass(frozen=True)
class CursorState:
    position: Point
    visible: bool = False
    mode: str = "pointer"
    angle: float = 0.0
    down: bool = False
    scale: float = 1.0

@dataclass(frozen=True)
class CameraState:
    center: Point
    zoom: float
    focus_weights: tuple[tuple[str, float], ...] = ()
    vignette: float = 0.0
    lens_blur: float = 0.0

@dataclass(frozen=True)
class SfxEvent:
    frame: int
    kind: str
    target_window_id: str | None = None

@dataclass(frozen=True)
class ActionTiming:
    index: int
    action: str
    target_window_id: str | None
    requested_start: int
    start: int
    end: int  # exclusive
    status: str  # scheduled, queued, preempted, dropped

@dataclass(frozen=True)
class FrameState:
    frame: int
    windows: tuple[WindowState, ...]  # back to front, explicit opacity 0 for hidden windows
    cursor: CursorState
    camera: CameraState

@dataclass(frozen=True)
class CompiledScene:
    scene: dict
    fps: Fraction
    frames: tuple[FrameState, ...]
    actions: tuple[ActionTiming, ...]
    sfx: tuple[SfxEvent, ...]
    asset_paths: tuple[Path, ...]
    def summary(self) -> dict: ...

def load_scene(path: str | Path) -> dict: ...
def validate_scene(scene: dict) -> None: ...
def compile_scene(scene: dict, *, asset_root: str | Path = ".") -> CompiledScene: ...

# core/cursor_solver.py
@dataclass(frozen=True)
class ReplayEvent:
    frame: int
    kind: str
    point: Point

def ease(name: str, t: float) -> float: ...
def curved_point(start: Point, end: Point, t: float, *, bend: float = 0.18,
                 easing: str = "minimum_jerk") -> Point: ...
def resolve_actions(actions: list[dict], policy: str, duration_frames: int) -> tuple[ActionTiming, ...]: ...
def load_action_log(path: str | Path, fps: Fraction, *, click_offset_frames: int = 0) -> tuple[ReplayEvent, ...]: ...
def replay_action(events: tuple[ReplayEvent, ...], mode: str) -> dict | None: ...
def sample_replay(events: tuple[ReplayEvent, ...], mode: str, frame: int) -> Point: ...

# core/camera_solver.py
def solve_camera(desktop: dict, cues: list[dict],
                 windows_by_frame: Sequence[tuple[WindowState, ...]],
                 cursor_by_frame: Sequence[CursorState]) -> tuple[CameraState, ...]: ...

# core/sfx.py
def ensure_sfx_assets(directory: str | Path) -> dict[str, Path]: ...
def write_sfx_stem(path: str | Path, events: Sequence[SfxEvent], fps: Fraction,
                   duration_frames: int, assets: Mapping[str, Path]) -> Path: ...
```

Define engine dataclasses and error before loading solvers. Use function-local solver imports in engine to avoid circular imports when clients import either solver directly. Keep the serialized scene immutable by convention and deep copy it before resolving paths. Unit tests must import all three public modules in any order.

## Validation and coordinates

- The schema is Draft 2020-12. Reject unknown properties, malformed variants, duplicate JSON keys, non-finite numbers, unsafe frame arithmetic and unsupported references. Load with duplicate-key and invalid-constant rejection. Reject non-finite values recursively before schema checks for Python callers.
- Frame ranges are zero-based and half-open. A scene of duration 300 has frames 0 through 299. Window, action, cue, and payload event frame numbers are scene-relative. Media trims are source-relative. FPS is an integer or exact positive rational string converted with `Fraction`, in the range 1 through 240. Time conversion uses integer/Fraction arithmetic.
- Positions are continuous canvas pixels from the top-left, x right and y down. Window x/y are the top-left of its base rectangle. Rectangles may start off-canvas. An explicit path is absolute. No coordinate rounding before compilation. The default cursor begins invisible at canvas center.
- Reject duplicate window/participant IDs, unknown window references, times outside scene bounds, backwards ranges, source trims where out <= in, unsorted or duplicate highlight/scroll/amplitude frames, unsorted chat messages (same-frame messages allowed), line numbers outside the code document, and reversed selections. Require cursor text editing and selection targets to be note or code windows. Require camera ranges not to overlap and start < end <= scene duration. Require a camera target and a cursor target to exist at the authored start, before close/queue runtime effects. End frames may equal duration. Actions may overrun the scene and are truncated. Require nonzero scene duration. Explicit begin/end pair must have at least one active frame.
- `load_scene` validates and returns authored data unchanged. `compile_scene` validates and resolves asset paths against `asset_root`, sorted and deduplicated in `asset_paths`. Validate file existence while compiling, with clear SceneError pointing at the path. Resolve-side tooling receives absolute paths. Media/audio probing belongs to Resolve preparation, except WAV amplitude envelopes below.
- Defaults are preempt policy, radius 12px, shadow 20px, dock disabled, no folders, no transitions if omitted, no media loop unless set, note text empty, code line numbers enabled, and no camera effects. If transition is present, default duration is 12 frames. Clamp entrance and exit to available window frames and apply exit after entrance when the two overlap. Transparent windows retain state.
- Summary keys are `project_name`, `duration_frames`, `fps` (canonical fraction string), `window_count`, `actions` (ActionTiming as dicts in authored order including synthetic replay indices), `collisions_fixed` (number queued/preempted/dropped), and `sfx_counts` (all five cue names, including zeros).

## Cursor scheduling and movement

Actions are sorted by (requested start, authored list index). An action owns [start,end). Queue shifts start to the preceding interval's actual end and preserves duration up to scene truncation. Preempt cuts the preceding interval at the new start. For ties, the later list entry wins and the earlier zero-length interval is dropped. Completely out-of-scene actions are dropped with start=end=duration. Return timings in original list order. Ignore dropped actions while sampling. Each action starts from the preceding frame's cursor (or the initial cursor). Cancellation retains the last emitted position, window mutation and text, and releases a pressed button at the next frame if there is one.

For movement, clamp t to [0,1]. Use cubic Bézier with P0=start, P3=end, P1=start+(end-start)/3+bend*N and P2=start+2*(end-start)/3+bend*N, where N=(-dy,dx). Evaluate at eased t. Default t is minimum jerk, 6t^5-15t^4+10t^3. Other easing functions are linear t, smoothstep 3t²-2t³, squared ease-in, 1-(1-t)² ease-out, and quadratic symmetric ease-in-out. Early preemption uses the original requested duration denominator so it does not change history. One-frame motion samples at t=1. Multi-frame motion starts at t=0, reaches t=1 on its final authored frame. `path` traverses the starting cursor and explicit waypoints using normalized polyline length, eased per whole route, with straight interpolation inside each segment. Ignore duplicate adjacent vertices. Move approaches an explicit point or target center. Park defaults to (0.96w,0.92h). Arrow switches cursor mode to arrow, defaults to current point and angle 0 degrees clockwise, and persists until next visible action. Hide persists until another action begins. A hidden cursor stays at its last pixel.

Target actions use live window state. Start an action against a hidden/closed target by consuming its interval without visual or SFX changes. If the target becomes hidden mid-action, cancel further mutations and release any pressed button. For point targets, read the displayed rect at start. Close targets (x+18,y+16), bring-to-front and drag target the horizontally centered title bar at y+16, resize targets bottom-right, and text/filter/scroll target center. Clip targets to their rect for very small windows.

Split target actions with a press into approach and operation. For authored duration d, operation starts at slot min(d-1,floor(0.4*d)); use minimum-jerk approach finishing at that slot. Press for close/bring_to_front/drag/resize/select_text. Emit click_down at this slot and click_up at last authored slot or upon cancellation. A single-frame click emits both in that order. Drag and resize also emit drag_start at press, then interpolate displacement/size during operation from their local starting rect. Drag params point is the final top-left. Resize preserves top-left. Close starts configured exit at release frame, default `close_button` over 12 frames; hides at hard end even if transition incomplete. Bring-to-front updates z at press. Scroll increments current one-based line at the final authored slot (clamp to [1, number of lines] for code, [1, 2^31-1] elsewhere). Filter replaces/adds one same-region filter or removes it for off, at final slot, storing FilterState.rect relative to the untransformed window's top-left. Censor regions move with the window. Selection sets clipped zero-based end-exclusive Unicode code-point offsets at release.

Type and erase approach the writing target in the first 40 percent of their duration without a mouse click. For n characters and q operation frames, schedule character i at operation_start+floor(i*q/n), 0 <= i < n. Type appends characters, erase removes from end up to current length. Emit keystroke only for changes actually made. Offsets are Python Unicode code points. Clear selection when text changes. Mouse-down samples have scale 0.85, other samples have scale 1.0. When down and up share a frame, scale that frame to 0.85 and leave down false. Equal-frame SFX preserve event emission order. Process window opens before cursor actions and emit window_open once per visible requested start even if entrance opacity begins at zero.

## Recording replay

StageOS action-log JSON v1 is `{"version":1,"events":[{"frame":0,"type":"move","x":0,"y":0}]}`. Each event has either integer `frame` or nonnegative integer `time_ms` (exact round-half-up to frames), type move/click_down/click_up, and finite x/y in source video pixels. Preserve stable file order for equal adjusted frames. Apply click_offset_frames only to click events and clamp negative adjusted frames to zero. Unknown recorder container/event formats fail with an error naming the accepted JSON structure. The supplied recorder bundle has no sample take or event field definition. Document this adapter boundary.

`sample_replay` in faithful mode uses the last sample at or before frame, holding previous values between raw samples. Clean mode keeps the first and last samples and clicks, with curved approach between anchors. Equal-frame anchors collapse to last position for drawing while all click events survive. Clamp samples before/after trajectory to its endpoints. An empty replay has no synthetic action. `replay_action` returns an internal path action with normal keys plus `_replay_events` and `_replay_mode`. Its start is first event frame and its duration is last-first+1. The engine adds the recording window's scene start to that timing and appends it to ordinary actions so the same collision policy arbitrates cursor ownership. Replay mapping is source video pixel -> desktop using the authored rect. Source dimensions for accurate scaling are optional recording payload `source_width` and `source_height` together; default source dimensions equal the authored base window dimensions. Use current rect positions and scale on playback. Emit retained raw click events with the same timestamp shift as the synthetic interval. `in_frame` trims video source only. Trim authored replay separately when needed. Replay release/cancellation follows the same rule as authored actions.

## Windows and camera

Window state holds base geometry mutations plus presentation transform. Windows start in list order, but promote at actual open (same-frame order is list order). Keep a monotonically increasing z counter for opens and promotions. Cursor mutations operate on base geometry, using the presented rect when acquiring a target. Return all windows sorted by z. For authored exits, start at end minus configured duration. Ease transition progress with smoothstep, using [0,1] over frames. Pop scales from 0.86 to 1 centered and fades. Fade changes opacity only. Drag_in/push travel from the chosen off-canvas edge (default right), optionally using opacity for drag_in, and push remains opaque. Drag_out travels fully off the chosen edge and fades. Close_button shrinks toward the close control and fades. Minimize_dock scales to 0.08 at (canvas width / 2, 0.95*canvas height) and fades. Reverse trajectories when used on the other edge of life. A transition at one frame reaches its final endpoint on that frame. Webcam REC elapsed time derives from the authored start.
 
Apply line highlight and scroll cues at exact frame and hold. Chat message_count is number of messages at or before frame. Speaking amplitude is linear between authored samples, 0 before first and hold after last. If amplitude is omitted and an audio_path is provided, derive linear RMS from 16-bit PCM WAV per scene frame at audio onset equal to window start using sample rate and Fraction. Use all channels, normalize by 32768, and return 0 after audio ends. An explicitly empty amplitude list means silence. Return participant pairs in payload order.

Camera cues have non-overlapping half-open ranges. Start from previous camera state, ease through centered or targeted position and zoom, then hold final state through gaps. A push_in tracks presented window center during the cue. Pan_zoom uses center if supplied, otherwise canvas center, and zoom if supplied, otherwise preceding zoom. Follow_cursor uses deadzone fractions of current zoomed viewport dimensions per axis (default 0.08), moving only toward the excess beyond deadzone, then applying smoothing (default 0.2) per frame. Follow-cursor holds through gaps and ignores a hidden cursor. Interpolate zoom and each window blur weight from the last state to its new value (0 for the focus window, configured blur for other windows, 0 for all if no DOF target). Vignette and lens_blur interpolate from previous values to configured values, default 0. Shake is deterministic and translation-only, applied to the reported center with no feedback into follow state: `shake_px*(sin(0.73*f), sin(1.13*f+0.7))` multiplied by eased cue progress, zero during gaps. Quantize only during Fusion serialization.

## Audio assets

Generate deterministic mono 48 kHz 16-bit PCM WAV cues `click_down`, `click_up`, `drag_start`, `keystroke` and `window_open` with short, soft decaying sine/noise envelopes rather than literal foley. Use the name as file stem. Preserve existing files, write newly generated files atomically. `write_sfx_stem` mixes in integer accumulators at the half-up rounded sample offset of each event's scene frame, clips after mixing, and emits exactly the scene duration in samples. Bounds-check every cue. Same-frame and overlapping cues retain their onsets in the dedicated Fairlight lane.
