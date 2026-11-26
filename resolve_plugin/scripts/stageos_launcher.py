"""Bootstrap the StageOS Fusion build dialog from Resolve's Scripts menu.

The installed script lives at ``Fusion/Scripts/Utility`` or ``Fusion/Scripts/
Comp`` and finds the private runtime at ``Fusion/StageOS/runtime``.  When run
directly from a repository checkout this module prepends that checkout instead.

This file deliberately does not parse ``argv``: Resolve starts scripts with its
own arguments, which must be ignored.
"""

from __future__ import annotations

import os
import site
import sys


def _prepend(path: str | os.PathLike[str]) -> None:
    location = os.path.abspath(os.fspath(path))
    if os.path.isdir(location) and location not in sys.path:
        sys.path.insert(0, location)


def _script_path() -> str:
    name = globals().get("__file__")
    if not name:
        name = sys.argv[0] if sys.argv else os.getcwd()
    return os.path.abspath(os.fspath(name))


def _bootstrap() -> None:
    override = os.environ.get("STAGEOS_RUNTIME")
    if override:
        _prepend(os.path.expanduser(override))

    script_dir = os.path.dirname(_script_path())
    # Fusion/Scripts/{Utility,Comp}/script.py -> Fusion/StageOS/runtime
    fusion_root = os.path.dirname(os.path.dirname(script_dir))
    _prepend(os.path.join(fusion_root, "StageOS", "runtime"))
    # Running this file directly from a checkout -> repository root.
    if os.path.isdir(os.path.join(fusion_root, "resolve_plugin")):
        _prepend(fusion_root)

    for entry in os.environ.get("STAGEOS_PYTHON_SITE_PACKAGES", "").split(
        os.pathsep
    ):
        entry = entry.strip()
        if entry:
            site.addsitedir(os.path.expanduser(entry))


_bootstrap()

from resolve_plugin.scripts.stageos_builder import run_dialog  # noqa: E402


def main() -> None:
    """Open the StageOS build dialog with any injected Resolve handles."""

    resolve = globals().get("resolve")
    bmd = globals().get("bmd")
    run_dialog(resolve=resolve, bmd=bmd)


if __name__ == "__main__":
    main()
