# StageOS

StageOS describes desktop scenes as JSON and compiles them into editable DaVinci Resolve Fusion compositions with frame-synchronized sound.

A scene declares a canvas, windows, one cursor, camera cues, and optional recorded input. StageOS validates that data, resolves timing and collisions, and produces native Fusion nodes, a matching media carrier, and a dedicated Fairlight stem. The compiled Fusion graph stays editable in Resolve, so window chrome, text, cursor movement, and camera moves remain adjustable after the build.

Read the [scene contract](docs/core-contract.md), the [integration contract](docs/integration-contract.md), the [JSON Schema](schema/scene.schema.json), the [code walkthrough scene](examples/code-walkthrough.json), and the [usage skill](skill/SKILL.md).

## Requirements

- Python 3.10 through 3.12.
- FFmpeg and ffprobe on `PATH` for the inert media carrier and for media probing.
- DaVinci Resolve Studio with Local scripting enabled under Preferences > System > General > External scripting using > Local.
- A shared filesystem view. Resolve reads the paths StageOS writes, so a path that exists only inside a container is invisible to Resolve until the same path is mounted at the same location.
- The embedded Resolve Python interpreter must find `jsonschema` and `Pygments` for in-app scripts. To use a separate dependency directory, set `STAGEOS_PYTHON_SITE_PACKAGES` in Resolve’s launch environment to a directory built for its embedded Python version.

## Install from a checkout

Create a virtual environment and install the package in editable mode.

```bash
python3 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -e .
```

Include the test extra for the test suite.

```bash
.venv/bin/python -m pip install -e '.[test]'
```

## Install the Resolve plugin

The installer copies or links Fuses, macros, Edit Page generators, and the build script into a Fusion directory. Run `--dry-run` first to inspect the plan. A dry run writes nothing.

```bash
scripts/install_resolve_plugin.sh --dry-run --base-path "$HOME/.local/share/DaVinciResolve/Fusion"
```

A real install uses the same flags without `--dry-run`.

```bash
scripts/install_resolve_plugin.sh --base-path "$HOME/.local/share/DaVinciResolve/Fusion"
```

The default mode creates symlinks to this checkout, so edits in the repository appear in Resolve and the checkout must remain in place. `--copy` writes a self-contained runtime under `StageOS/runtime` and every installed file, then the original checkout is no longer needed. An installation keeps one mode. Switching modes requires removing the manifest and the files it lists.

Destinations are `Fuses/StageOS`, `Macros/StageOS`, `Templates/Edit/Generators/StageOS`, `Scripts/Utility`, and `Scripts/Comp`. Existing unrelated files are preserved and reported as conflicts. A conflicted install changes nothing.

Restart Resolve after installing or updating Fuses and templates so the new assets are registered. The build script then appears under Workspace > Scripts > Utility as **StageOS - Build Scene**. Without arguments it opens the scene picker and status window.

## Compile without Resolve

Offline compilation validates a scene and writes `scene.setting` and `scene.comp`. Run this from the repository root.

```bash
.venv/bin/python -m resolve_plugin.scripts.stageos_builder examples/code-walkthrough.json --compile-only --output-dir .stageos/walkthrough
```

The same command without `--compile-only` builds a timeline in the running Resolve project. `--output-dir` selects the build root and defaults to `STAGEOS_OUTPUT_DIR` or `$HOME/.local/share/StageOS/builds`.

## What a build writes

A build creates a unique directory per timeline and keeps its intermediates. That directory holds `scene.setting`, `scene.comp`, `stageos_carrier.mov`, and `stageos_sfx.wav` when the scene has sound cues. The carrier is an inert ProRes MOV at the scene dimensions and rate. It supplies exact edit placement, and Resolve attaches the Fusion composition with `ImportFusionComp`. The sound stem is mono 48 kHz 16-bit PCM WAV and lands on a dedicated StageOS SFX Fairlight track.

## Recording logs

`import_action_log` accepts the normalized StageOS action-log JSON v1 format.

```json
{"version": 1, "events": [{"frame": 0, "type": "move", "x": 100, "y": 200}]}
```

Log paths are resolved against `STAGEOS_ASSET_ROOT`, or the server working directory when no root is set, while the authored path strings remain in the scene. Each event carries an integer `frame` or a nonnegative `time_ms` plus finite `x` and `y` in source video pixels. Optional `source_width` and `source_height` in the recording payload improve mapping to the authored window. Unknown recorder containers fail with an error naming the accepted structure. The supplied reference recorder archive has no raw container example and no event field definition, so StageOS treats the JSON v1 format as the adapter boundary.

## MCP server

The package installs a synchronous stdio server named `stageos-resolve-mcp`. Register the virtual environment executable and set the environment paths for the draft, assets, and build output.

```json
{
  "mcpServers": {
    "stageos": {
      "command": "/home/me/StageOS/.venv/bin/stageos-resolve-mcp",
      "env": {
        "STAGEOS_DRAFT_PATH": "/home/me/.local/share/StageOS/draft.json",
        "STAGEOS_ASSET_ROOT": "/home/me/media",
        "STAGEOS_OUTPUT_DIR": "/home/me/.local/share/StageOS/builds"
      }
    }
  }
}
```

Install [the companion skill](skill/SKILL.md) in a folder named `stageos-resolve-mcp` under your agent’s skills directory.

All seven tools share one locked draft. A failed call leaves the previous committed draft intact. Relative media, audio, and log paths resolve from `STAGEOS_ASSET_ROOT`.

## Tests

```bash
.venv/bin/python -m pytest
```

The suite covers the engine, cursor solver, camera solver, serializer, sound generation, and builder without contacting Resolve.
