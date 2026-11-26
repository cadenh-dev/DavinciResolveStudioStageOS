---
name: stageos-resolve-mcp
description: Author original StageOS desktop scenes and build them into DaVinci Resolve with the stageos-resolve-mcp tools. Use when asked for a screen-recording-style demo, window/cursor animation, camera focus, or a Resolve timeline built from an authored desktop scene.
---

# StageOS Resolve MCP

StageOS composes an original desktop scene (windows, cursor, camera) and builds
it as native Resolve Fusion compositions, a media carrier, and a dedicated SFX
Fairlight stem. The user chooses the scene data: real script text, chat lines,
window positions, palette, timing, and camera moves. Do not invent sensitive
content or treat the supplied example as a required story.

## Workflow

1. Compose a small scene with `create_desktop_scene`, then `spawn_window`,
   `queue_cursor_action`, and `set_virtual_camera`. Use `import_action_log` only
   for an existing StageOS action-log recording.
2. Call `validate_and_preview_timeline`. It compiles without touching Resolve
   and returns the summary, including action timings and collision counts.
3. Fix errors and re-preview. Do not deploy until the preview is right.
4. Call `build_in_resolve` once to create the timeline in the running Resolve
   project.

All seven tools are synchronous and share one locked draft. A failure leaves
the previous committed draft intact. Set `STAGEOS_DRAFT_PATH` to persist the
draft atomically between server restarts, and `STAGEOS_ASSET_ROOT` to resolve
relative media, audio, and action-log paths. Without an asset root, relative
paths are based on the server's working directory.

## Scene timing and identity rules

- `fps` is an integer or an exact rational string such as `"30000/1001"`.
  StageOS accepts 1 through 240. Never pass a decimal string.
- Frame ranges are zero-based and half-open. A 300-frame scene has frames
  0–299. A window starting at frame 12 occupies 12 onward; an action
  `start_frame=20, duration_frames=30` ends at 50.
- With no explicit `duration_frames`, the scene starts at ten seconds rounded
  up from the frame rate and grows to fit edits. An explicit duration is fixed;
  edits outside it fail validation instead of silently stretching the scene.
- There is one cursor. Overlapping cursor actions are resolved by the policy,
  default `preempt`. Preview reports queued, preempted, and dropped actions.
- Window IDs are author-chosen and must be unique. Target actions refer to
  these IDs. Window order in the list is back-to-front until opens promote.
- The canvas is top-left pixel coordinates, x right and y down. Window x/y are
  the top-left of the base rectangle. Positions may start off-canvas.
- String `entrance`/`exit` values become `{"type": ...}`. A transition can also
  be an object with `type`, `duration_frames`, and `direction`.

## Concrete code walkthrough

This mirrors `examples/code-walkthrough.json`: a code editor, a note that is
typed into, and a chat window brought forward.

```python
create_desktop_scene(
    project_name="Code Walkthrough",
    width=1920, height=1080, fps=30,
    theme="light",
    wallpaper={"type": "solid", "color": "#DCE5EC"},
    dock_enabled=True,
)

spawn_window(
    window_id="editor", type="code", style="bar",
    x=180, y=155, width=1000, height=600,
    start_frame=0, entrance={"type": "pop", "duration_frames": 16},
    title="greet.py",
    payload={
        "language": "python",
        "line_numbers": True,
        "text": 'def greet(name):\n    return f"Hello, {name}!"\n\nprint(greet("StageOS"))',
        "highlight": [{"frame": 26, "line": 2}, {"frame": 105, "line": 4}],
    },
)

spawn_window(
    window_id="notes", type="note", style="plain",
    x=1275, y=185, width=465, height=215,
    start_frame=12, entrance="fade", title="Review",
    payload={"text": "Review\n", "color": "#FFF0AF"},
)

spawn_window(
    window_id="chat", type="chat", style="overlay",
    x=1190, y=465, width=555, height=430,
    start_frame=130, entrance={"type": "drag_in", "direction": "right",
                               "duration_frames": 18},
    title="Team",
    payload={"messages": [
        {"frame": 151, "sender": "Alex", "role": "received",
         "text": "The demo is ready.", "timestamp": "10:42"},
        {"frame": 185, "sender": "You", "role": "sent",
         "text": "Taking a look now.", "timestamp": "10:43"},
    ]},
)

queue_cursor_action("move", "editor", 20, 30, {})
queue_cursor_action("move", "notes", 46, 24, {})
queue_cursor_action("type", "notes", 72, 54,
                    {"text": "Greeting looks good."})
queue_cursor_action("bring_to_front", "chat", 165, 25, {})
queue_cursor_action("park", None, 252, 22,
                    {"point": {"x": 1830, "y": 990}})

set_virtual_camera(
    "push_in", "editor", zoom=1.2, dof_blur=4,
    start_frame=30, end_frame=80, easing="ease_in_out",
    options={"dof_target_window_id": "editor"},
)
set_virtual_camera(
    "push_in", "chat", zoom=1.23, dof_blur=5,
    start_frame=150, end_frame=199,
)
set_virtual_camera(
    "pan_zoom", None, zoom=1.0, dof_blur=0,
    start_frame=225, end_frame=270, easing="smoothstep",
)

print(validate_and_preview_timeline())
print(build_in_resolve("Code Walkthrough", insert_at_playhead=False))
```

`type` and `erase` approach their target without a click. A chat window needs
an explicit `bring_to_front` when the cursor or audience should focus it.
Camera cues must not overlap, and `push_in` requires a target window. Positive
`dof_blur` defaults focus to the camera target when the target exists.

## Recording import

`import_action_log(video_path, log_path, mode, click_offset_frames=0)` adds
`recording-1`, `recording-2`, ... as a plain window covering 80% of the canvas,
centred at frame zero. Relative paths are validated against the asset root but
the authored path strings are preserved in the scene. The log must be StageOS
action-log JSON v1:

```json
{"version": 1, "events": [{"frame": 0, "type": "move", "x": 100, "y": 200}]}
```

Events use source-video pixels and either an integer `frame` or nonnegative
`time_ms`; `x`/`y` are source-video pixels. `source_width`/`source_height`
together in the recording payload are optional and improve mapping to the
authored window. The supplied existing recorder bundle has no sample take and
no raw `.sor` format fixture or field definition; do not claim to parse `.sor`.
Use the documented JSON v1 adapter and fail clearly on unknown containers.

## Build behavior and requirements

- Build revalidates the draft snapshot and uses the shared Resolve builder.
  It creates a uniquely named timeline unless inserting at the playhead and
  appends onto dedicated video and audio tracks. It writes exactly one synced
  WAV stem onto the StageOS SFX Fairlight track.
- Offline compilation is available without Resolve:
  `python -m resolve_plugin.scripts.stageos_builder <scene.json> --compile-only --output-dir <dir>`.
- `ffmpeg` and `ffprobe` must be on `PATH` for the exact-length media carrier
  and media probing.
- Resolve's Local scripting must be enabled in
  Preferences > System > General > External scripting using > Local.
- The MCP server requires Python 3.10–3.12. Resolve's embedded Python must see
  `mcp`, `jsonschema`, and `Pygments` on its `sys.path` for in-app scripts.
- The Resolve container or machine must see the same filesystem paths as the
  MCP server. Paths that exist only in a container are not visible to Resolve
  until mounted equivalently.
- Restart Resolve after installing new Fuses/Macros so they are picked up.

## Launch and registration

Install the Fuses, Macros, generators, and Fusion build dialog with:

```bash
scripts/install_resolve_plugin.sh              # symlink this checkout
scripts/install_resolve_plugin.sh --copy       # self-contained runtime
scripts/install_resolve_plugin.sh --dry-run    # plan only
```

Run the stdio server from the repository:

```bash
python -m mcp_server.server
# or, after the package is on PATH:
stageos-resolve-mcp
```

Example MCP client registration:

```json
{
  "mcpServers": {
    "stageos": {
      "command": "stageos-resolve-mcp",
      "env": {
        "STAGEOS_DRAFT_PATH": "/home/me/.local/share/StageOS/draft.json",
        "STAGEOS_ASSET_ROOT": "/home/me/media"
      }
    }
  }
}
```

The server must not be launched with Resolve's argv; it only serves stdio.

See `docs/integration-contract.md` and `docs/core-contract.md` for the complete
tool signatures and scene semantics, and `schema/scene.schema.json` for the
Draft 2020-12 scene schema.
