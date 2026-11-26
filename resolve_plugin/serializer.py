"""Deterministic Fusion (Lua) serialization for compiled StageOS scenes.

The public entry points are :class:`Binding`, :class:`FusionGraph`,
:func:`lua_value`, :func:`compile_fusion` and :func:`write_fusion`.

The module deliberately keeps a very small Lua value model:
:class:`_Table` for ordinary Lua tables and :class:`_Ctor` for Fusion
constructors such as ``Composition`` or ``Fuse.StageOSWindowFrame``.  There is
no expression support: every authored string is quoted, so scene text can
never be concatenated into Lua code.
"""

from __future__ import annotations

import math
import os
import re
import tempfile
import textwrap
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from core.engine import CompiledScene, FrameState, Rect, WindowState


# ---------------------------------------------------------------------------
# Public data model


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


IMAGE_SUFFIXES = frozenset(
    {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".exr", ".bmp", ".webp", ".dpx"}
)

_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_LUA_RESERVED = frozenset(
    """
    and break do else elseif end false for function goto if in local nil not or
    repeat return then true until while
    """.split()
)


@dataclass(frozen=True)
class _Table:
    items: tuple[tuple[object, object], ...] = ()
    ordered: bool = False


@dataclass(frozen=True)
class _Ctor:
    name: str
    items: tuple[tuple[object, object], ...] = ()


def _quote_lua(text: str) -> str:
    out = ['"']
    for char in text:
        code = ord(char)
        if char == '"':
            out.append('\\"')
        elif char == "\\":
            out.append("\\\\")
        elif code < 0x20 or code == 0x7F:
            out.append("\\%03d" % code)
        else:
            out.append(char)
    out.append('"')
    return "".join(out)


def _number(value: float | int) -> str:
    if isinstance(value, bool):  # bools are handled before this function
        raise TypeError("boolean is not a number")
    if isinstance(value, int):
        return str(value)
    if not math.isfinite(value):
        raise ValueError("non-finite number cannot be serialized")
    if value == 0.0:
        return "0"
    if float(value).is_integer() and abs(value) < 1e16:
        return str(int(value))
    return repr(float(value))


def _key(value: object) -> str:
    if isinstance(value, int) and not isinstance(value, bool):
        return "[%d]" % value
    text = str(value)
    if _IDENTIFIER.match(text) and text not in _LUA_RESERVED:
        return text
    return "[%s]" % _quote_lua(text)


def _inline(value: object, depth: int = 0) -> str | None:
    """Return a single-line representation for small flat values."""

    if depth > 3:
        return None
    if value is None:
        raise ValueError("null cannot be serialized as Lua")
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return _number(value)
    if isinstance(value, str):
        return _quote_lua(value)
    if isinstance(value, dict):
        return _inline(_Table(tuple(value.items())), depth)
    if isinstance(value, (_Table, _Ctor)):
        if len(value.items) > 6:
            return None
        parts: list[str] = []
        sequence = 0
        for key, item in value.items:
            if isinstance(key, int) and key == sequence + 1:
                sequence += 1
                rendered = _inline(item, depth + 1)
                if rendered is None:
                    return None
                parts.append(rendered)
            else:
                sequence = -1
                rendered = _inline(item, depth + 1)
                if rendered is None:
                    return None
                parts.append("%s = %s" % (_key(key), rendered))
        prefix = ""
        if isinstance(value, _Ctor):
            prefix = value.name + " "
        elif value.ordered:
            prefix = "ordered() "
        return prefix + "{ " + ", ".join(parts) + " }"
    if isinstance(value, (list, tuple)):
        if len(value) > 6:
            return None
        rendered_items = []
        for item in value:
            rendered = _inline(item, depth + 1)
            if rendered is None:
                return None
            rendered_items.append(rendered)
        return "{ " + ", ".join(rendered_items) + " }"
    return None


def _render(value: object, indent: int = 0) -> str:
    inline = _inline(value)
    if inline is not None:
        return inline

    pad = "  " * indent
    inner = "  " * (indent + 1)

    if value is None:
        raise ValueError("null cannot be serialized as Lua")
    if isinstance(value, dict):
        value = _Table(tuple(value.items()))

    if isinstance(value, _Table):
        opener = "ordered() {" if value.ordered else "{"
        lines = [opener]
        sequence = 0
        for key, item in value.items:
            rendered = _render(item, indent + 1)
            if isinstance(key, int) and key == sequence + 1:
                sequence += 1
                lines.append(inner + rendered + ",")
            else:
                sequence = -1
                lines.append(inner + _key(key) + " = " + rendered + ",")
        lines.append(pad + "}")
        return "\n".join(lines)

    if isinstance(value, _Ctor):
        lines = [value.name + " {"]
        sequence = 0
        for key, item in value.items:
            rendered = _render(item, indent + 1)
            if isinstance(key, int) and key == sequence + 1:
                sequence += 1
                lines.append(inner + rendered + ",")
            else:
                sequence = -1
                lines.append(inner + _key(key) + " = " + rendered + ",")
        lines.append(pad + "}")
        return "\n".join(lines)

    if isinstance(value, (list, tuple)):
        lines = ["{"]
        for item in value:
            lines.append(inner + _render(item, indent + 1) + ",")
        lines.append(pad + "}")
        return "\n".join(lines)

    raise TypeError("unsupported value for Lua serialization: %r" % (type(value),))


def lua_value(value: object) -> str:
    """Serialize a finite Lua value.  Null and non-finite numbers are rejected."""

    if value is None:
        raise ValueError("null cannot be serialized as Lua")
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("non-finite number cannot be serialized")
    if isinstance(value, dict):
        value = _Table(tuple(value.items()))
    elif isinstance(value, (set, frozenset)):
        raise TypeError("unordered collections cannot be serialized")
    return _render(value)


# ---------------------------------------------------------------------------
# Small constructors


def _inp(value: object) -> _Ctor:
    return _Ctor("Input", (("Value", value),))


def _src(node: str, source: str = "Output") -> _Ctor:
    return _Ctor("Input", (("SourceOp", node), ("Source", source)))


def _as_input(value: object) -> object:
    if isinstance(value, _Ctor) and value.name == "Input":
        return value
    return _inp(value)


def _table(*items: tuple[object, object], ordered: bool = False) -> _Table:
    return _Table(tuple(items), ordered=ordered)


def _fu(value: str) -> _Ctor:
    return _Ctor("FuID", ((1, value),))


def _pair(x: float, y: float) -> _Table:
    return _Table(((1, x), (2, y)))


def _colour(hex_value: str, alpha: float = 1.0) -> tuple[float, float, float, float]:
    text = hex_value.lstrip("#")
    if len(text) == 8:
        red, green, blue, alpha_byte = (
            int(text[0:2], 16),
            int(text[2:4], 16),
            int(text[4:6], 16),
            int(text[6:8], 16),
        )
        alpha = alpha_byte / 255.0
    elif len(text) == 6:
        red, green, blue = int(text[0:2], 16), int(text[2:4], 16), int(text[4:6], 16)
    else:
        red = green = blue = 0
    return (red / 255.0, green / 255.0, blue / 255.0, alpha)


@dataclass(frozen=True)
class _Palette:
    text: str
    secondary: str
    body: str
    chrome: str
    bubble: str
    accent: str


def _palette(theme: str) -> _Palette:
    if theme == "dark":
        return _Palette("#E6EBF3", "#A8B5C9", "#232A33", "#2E3742", "#364051", "#29466A")
    return _Palette("#202833", "#596879", "#FFFFFF", "#F5F7FA", "#EBEFF3", "#CFE3FC")


def _safe_id(text: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_]", "_", text)
    if not cleaned or cleaned[0].isdigit():
        cleaned = "_" + cleaned
    return cleaned


def _path_of(raw: str | Path) -> Path:
    return Path(os.path.abspath(str(raw)))


def _resolve_scene_path(compiled: CompiledScene, raw: str | Path) -> Path:
    """Use the canonical path established by compile_scene."""

    return _path_of(raw)


def _binding_kind(path: Path) -> str:
    return "image" if path.suffix.lower() in IMAGE_SUFFIXES else "video"


# ---------------------------------------------------------------------------
# Scene sampling helpers


def _window_frames(compiled: CompiledScene) -> dict[str, tuple[WindowState, ...]]:
    grouped: dict[str, list[WindowState]] = {}
    for frame in compiled.frames:
        for state in frame.windows:
            grouped.setdefault(state.id, []).append(state)
    return {key: tuple(value) for key, value in grouped.items()}


def _visible(state: WindowState) -> bool:
    return state.opacity > 1e-9


def _rect(state: WindowState) -> Rect:
    return state.rect


def _body_rect(rect: Rect, style: str) -> Rect:
    inset = 16.0
    chrome = 36.0 if style in ("bar", "webcam") else 30.0 if style == "overlay" else 0.0
    return Rect(
        rect.x + inset,
        rect.y + inset + chrome,
        max(1.0, rect.width - 2.0 * inset),
        max(1.0, rect.height - 2.0 * inset - chrome),
    )


def _px_point(width: int, height: int, x: float, y: float) -> tuple[float, float]:
    return (x / float(width), 1.0 - y / float(height))


def _hex_or(default: str, value: object) -> str:
    if isinstance(value, str) and re.match(r"^#[0-9A-Fa-f]{6}([0-9A-Fa-f]{2})?$", value):
        return value
    return default


def _text_lines(text: str) -> list[str]:
    return text.split("\n") if text else [""]


# ---------------------------------------------------------------------------
# Code tokenization (Pygments with TextLexer fallback)


_TOKEN_COLOURS = {
    "keyword": "#4D83BF",
    "string": "#B06A3C",
    "comment": "#7A8899",
    "number": "#8B6BB1",
}


def _token_class(token: object) -> str:
    from pygments.token import Comment, Keyword, Number, String

    if token in Keyword:
        return "keyword"
    if token in String:
        return "string"
    if token in Comment:
        return "comment"
    if token in Number:
        return "number"
    return "text"


def _tokenize(text: str, language: str) -> list[list[tuple[str, str]]]:
    from pygments.lexers import get_lexer_by_name
    from pygments.util import ClassNotFound
    from pygments.token import Text

    try:
        lexer = get_lexer_by_name(language or "text")
    except ClassNotFound:
        from pygments.lexers.special import TextLexer

        lexer = TextLexer()

    lines: list[list[tuple[str, str]]] = [[]]
    for token, value in lexer.get_tokens(text):
        cls = "text" if token in Text else _token_class(token)
        parts = value.split("\n")
        for index, part in enumerate(parts):
            if index:
                lines.append([])
            if part:
                # Expand tabs at four columns for stable monospace placement.
                expanded = part.expandtabs(4)
                if lines[-1] and lines[-1][-1][0] == cls:
                    lines[-1][-1] = (cls, lines[-1][-1][1] + expanded)
                else:
                    lines[-1].append((cls, expanded))
    return lines


# ---------------------------------------------------------------------------
# Graph construction


class _Builder:
    def __init__(
        self,
        compiled: CompiledScene,
        media_ids: Mapping[Path, str],
        frame_offset: int,
        bindings: tuple[Binding, ...],
        media_frames: Mapping[Path, int],
    ) -> None:
        self.compiled = compiled
        self.scene = compiled.scene
        self.frames: tuple[FrameState, ...] = compiled.frames
        self.desktop = self.scene["desktop"]
        self.width = int(self.desktop["width"])
        self.height = int(self.desktop["height"])
        self.theme = self.desktop.get("theme", "light")
        self.palette = _palette(self.theme)
        self.frame_offset = frame_offset
        self.duration = int(self.scene["duration_frames"])
        self.fps_fraction = compiled.fps
        self.bindings = bindings
        self.binding_by_path = {binding.path: binding for binding in bindings}
        self.media_frames = {_path_of(key): value for key, value in media_frames.items()}
        self.media_ids = {
            str(_path_of(key)): value for key, value in dict(media_ids or {}).items()
        }
        self.tools: dict[str, _Ctor] = {}
        self._name_counter: dict[str, int] = {}
        self._column_rows: dict[int, int] = {}
        self._window_states = _window_frames(compiled)

    # -- primitives -------------------------------------------------------

    def path(self, raw: str | Path) -> Path:
        return _path_of(raw)

    def _fresh(self, base: str) -> str:
        cleaned = _safe_id(base)
        counter = self._name_counter.get(cleaned, 0) + 1
        self._name_counter[cleaned] = counter
        if counter == 1 and cleaned not in self.tools:
            return cleaned
        return "%s_%d" % (cleaned, counter)

    def add(self, base: str, node: _Ctor, column: int) -> str:
        name = self._fresh(base)
        row = self._column_rows.get(column, 0)
        self._column_rows[column] = row + 1
        position = _table(
            ("Pos", _table((1, 40 + column * 240), (2, 40 + row * 74)))
        )
        node = _Ctor(node.name, node.items + (("ViewInfo", _Ctor("OperatorInfo", (("Pos", position.items[0][1]),))),))
        self.tools[name] = node
        return name

    def _colour_inputs(self, rgba: tuple[float, float, float, float]) -> tuple[tuple[object, object], ...]:
        return (
            ("TopLeftRed", _inp(rgba[0])),
            ("TopLeftGreen", _inp(rgba[1])),
            ("TopLeftBlue", _inp(rgba[2])),
            ("TopLeftAlpha", _inp(rgba[3])),
        )

    def background(self, base: str, column: int, rgba: tuple[float, float, float, float]) -> str:
        inputs = _table(
            ("Width", _inp(self.width)),
            ("Height", _inp(self.height)),
            *self._colour_inputs(rgba),
        )
        return self.add(base, _Ctor("Background", (("Inputs", inputs),)), column)

    def rectangle_mask(
        self,
        base: str,
        column: int,
        centre: object,
        width: object,
        height: object,
        *,
        corner: float = 0.0,
        level: object | None = None,
    ) -> str:
        inputs: list[tuple[object, object]] = [
            ("Filter", _inp(_fu("Fast Gaussian"))),
            ("OutputSize", _inp(_fu("Custom"))),
            ("MaskWidth", _inp(self.width)),
            ("MaskHeight", _inp(self.height)),
            ("PixelAspect", _inp(_pair(1, 1))),
            ("UseFrameFormatSettings", _inp(1)),
            ("ClippingMode", _inp(_fu("None"))),
            ("Center", _as_input(centre)),
            ("Width", _as_input(width)),
            ("Height", _as_input(height)),
        ]
        if corner:
            inputs.append(("CornerRadius", _inp(corner / float(self.width))))
        if level is not None:
            inputs.append(("Level", _as_input(level)))
        return self.add(base, _Ctor("RectangleMask", (("Inputs", _table(*inputs)),)), column)

    def merge(
        self,
        base: str,
        column: int,
        background: str,
        foreground: str,
        blend: object | None = None,
        *,
        operator: str = "Over",
        mask: str | None = None,
    ) -> str:
        inputs: list[tuple[object, object]] = [
            ("Background", _src(background)),
            ("Foreground", _src(foreground)),
            ("Operator", _inp(_fu(operator))),
        ]
        if blend is not None:
            inputs.append(("Blend", _as_input(blend)))
        if mask is not None:
            inputs.append(("EffectMask", _src(mask, "Mask")))
        return self.add(base, _Ctor("Merge", (("Inputs", _table(*inputs)),)), column)

    def text(
        self,
        base: str,
        column: int,
        *,
        text: str,
        anchor: object,
        size_px: float,
        colour: str,
        font: str = "DejaVu Sans",
        write_on: object | None = None,
        mask: str | None = None,
        alpha: float = 1.0,
    ) -> str:
        rgba = _colour(colour, alpha)
        inputs: list[tuple[object, object]] = [
            ("Width", _inp(self.width)),
            ("Height", _inp(self.height)),
            ("StyledText", _inp(text)),
            ("Font", _inp(font)),
            ("Style", _inp("Book")),
            ("Size", _inp(size_px / float(self.height))),
            ("Center", _as_input(anchor)),
            ("HorizontalJustificationNew", _inp(0)),
            ("VerticalJustificationNew", _inp(2)),
            ("Red1", _inp(rgba[0])),
            ("Green1", _inp(rgba[1])),
            ("Blue1", _inp(rgba[2])),
            ("Alpha1", _inp(rgba[3])),
        ]
        if write_on is not None:
            inputs.append(("WriteOnEnd", _as_input(write_on)))
        if mask is not None:
            inputs.append(("EffectMask", _src(mask, "Mask")))
        return self.add(base, _Ctor("TextPlus", (("Inputs", _table(*inputs)),)), column)

    # -- animation --------------------------------------------------------

    def _frames(self) -> Iterable[tuple[int, int]]:
        for local in range(len(self.frames)):
            yield local, self.frame_offset + local

    def num(self, base: str, values: Sequence[float], column: int) -> object:
        values = [float(value) for value in values]
        if not values:
            raise ValueError("animation needs at least one sample")
        for value in values:
            if not math.isfinite(value):
                raise ValueError("non-finite animation sample")
        if all(value == values[0] for value in values):
            return values[0]
        keys = []
        count = len(values)
        for index, (local, frame) in enumerate(self._frames()):
            entry: list[tuple[object, object]] = [(1, values[index])]
            if index + 1 < count:
                span = (self.frame_offset + index + 1) - frame
                entry.append(("RH", _table((1, frame + span / 3.0), (2, values[index] + (values[index + 1] - values[index]) / 3.0))))
            if index > 0:
                span = frame - (self.frame_offset + index - 1)
                entry.append(("LH", _table((1, frame - span / 3.0), (2, values[index] - (values[index] - values[index - 1]) / 3.0))))
            entry.append(("Flags", _table(("Linear", True))))
            keys.append((frame, _table(*entry)))
        node = self.add(
            base,
            _Ctor(
                "BezierSpline",
                (
                    ("SplineColor", _table(("Red", 28), ("Green", 216), ("Blue", 243))),
                    ("CtrlWZoom", False),
                    ("KeyFrames", _table(*keys)),
                ),
            ),
            column,
        )
        return _src(node, "Value")

    def discrete(self, base: str, values: Sequence[object], column: int) -> object:
        if not values:
            raise ValueError("discrete animation needs at least one sample")
        normalized = [1.0 if value is True else 0.0 if value is False else value for value in values]
        if all(value == normalized[0] for value in normalized):
            return normalized[0]
        keys: list[tuple[object, object]] = []
        previous = object()
        for local, frame in self._frames():
            value = normalized[local]
            if local == 0:
                keys.append((frame, _table((1, value))))
            elif value != normalized[local - 1]:
                keys.append((frame, _table((1, value), ("Flags", _table(("StepIn", True))))))
            previous = value
        node = self.add(
            base,
            _Ctor(
                "BezierSpline",
                (
                    ("SplineColor", _table(("Red", 224), ("Green", 145), ("Blue", 62))),
                    ("CtrlWZoom", False),
                    ("KeyFrames", _table(*keys)),
                ),
            ),
            column,
        )
        return _src(node, "Value")

    def point(self, base: str, values: Sequence[tuple[float, float]], column: int) -> object:
        if not values:
            raise ValueError("point animation needs at least one sample")
        xs = [float(value[0]) for value in values]
        ys = [float(value[1]) for value in values]
        if all(x == xs[0] for x in xs) and all(y == ys[0] for y in ys):
            return _pair(xs[0], ys[0])
        x_input = self.num(base + "X", xs, column)
        y_input = self.num(base + "Y", ys, column)
        node = self.add(
            base,
            _Ctor(
                "XYPath",
                (("Inputs", _table(("X", _as_input(x_input)), ("Y", _as_input(y_input)))),),
            ),
            column,
        )
        return _src(node, "Position")

    def values(self, getter) -> list:
        return [getter(frame, index) for index, frame in enumerate(self.frames)]

    # -- desktop ----------------------------------------------------------

    def build_desktop(self) -> str:
        wallpaper = self.desktop.get("wallpaper", {"type": "solid", "color": "#DCE5EC"})
        folders = self.desktop.get("folders", []) or []
        wallpaper_rgba = (0.0, 0.0, 0.0, 1.0)
        wallpaper_node: str | None = None
        if wallpaper.get("type") == "solid":
            wallpaper_rgba = _colour(wallpaper.get("color", "#DCE5EC"))
        else:
            path = self.path(wallpaper["path"])
            wallpaper_node = self._media_node(
                "Wallpaper", 0, path, 0, None, wallpaper.get("type") == "video"
            )
            if wallpaper_node is None:
                wallpaper_node = self._placeholder(
                    "Wallpaper", 0, path, _pair(0.04, 0.93)
                )

        inputs: list[tuple[object, object]] = [
            ("Width", _inp(self.width)),
            ("Height", _inp(self.height)),
            ("Theme", _inp(0 if self.theme == "light" else 1)),
            ("WallpaperRed", _inp(wallpaper_rgba[0])),
            ("WallpaperGreen", _inp(wallpaper_rgba[1])),
            ("WallpaperBlue", _inp(wallpaper_rgba[2])),
            ("WallpaperAlpha", _inp(wallpaper_rgba[3])),
            ("DockEnabled", _inp(1 if self.desktop.get("dock_enabled", False) else 0)),
            ("IconCount", _inp(0)),
        ]
        if wallpaper_node is not None:
            inputs.append(("Input", _src(wallpaper_node)))
        desktop_name = self.add(
            "StageOSDesktop", _Ctor("Fuse.StageOSDesktop", (("Inputs", _table(*inputs)),)), 0
        )
        root = desktop_name
        if folders:
            for index, folder in enumerate(folders):
                root = self._folder(root, index, folder)
        return root

    def _folder(self, root: str, index: int, folder: Mapping[str, Any]) -> str:
        position = folder["position"]
        x, y = float(position["x"]), float(position["y"])
        tab_w, tab_h = 132.0, 86.0
        rgba = _colour(self.palette.chrome, 0.94)
        tab = self.background("FolderTab", 1, rgba)
        mask = self.rectangle_mask(
            "FolderMask",
            1,
            _pair(*_px_point(self.width, self.height, x + tab_w / 2.0, y + tab_h / 2.0)),
            tab_w / float(self.width),
            tab_h / float(self.height),
            corner=12.0,
        )
        tab_node = self.tools.pop(tab)
        inputs = list(tab_node.items[0][1].items)  # type: ignore[union-attr]
        inputs.append(("EffectMask", _src(mask, "Mask")))
        self.tools[tab] = _Ctor("Background", (("Inputs", _table(*inputs)),))
        label = self.text(
            "FolderLabel",
            1,
            text=str(folder["title"]),
            anchor=_pair(*_px_point(self.width, self.height, x + 12.0, y + tab_h / 2.0)),
            size_px=18.0,
            colour=self.palette.text,
        )
        merged_tab = self.merge("FolderTabMerge", 1, root, tab)
        return self.merge("FolderLabelMerge", 1, merged_tab, label)

    # -- media ------------------------------------------------------------

    def _media_node(
        self,
        base: str,
        column: int,
        path: Path,
        in_frame: int,
        out_frame: int | None,
        loop: bool,
        start_frame: int = 0,
    ) -> str | None:
        media_id = self.media_ids.get(str(path))
        if media_id is None:
            return None
        kind = _binding_kind(path)
        source_length = self.media_frames.get(path)
        if source_length is not None:
            if not 0 <= in_frame < source_length or (
                out_frame is not None and out_frame > source_length
            ):
                raise ValueError(f"Media trim exceeds source duration for {path}")
            out_frame = out_frame if out_frame is not None else source_length
        inputs: list[tuple[object, object]] = [
            ("MediaSource", _inp(_fu("MediaPool"))),
            ("MediaID", _inp(media_id)),
            ("Layer", _inp(0)),
            ("GlobalIn", _inp(self.frame_offset)),
            ("GlobalOut", _inp(self.frame_offset + (source_length or self.duration) - 1)),
        ]
        custom = _table(
            ("MediaProps", _table(("MEDIA_ID", media_id), ("MEDIA_PATH", str(path))))
        )
        node = self.add(
            "MediaIn",
            _Ctor("MediaIn", (("Inputs", _table(*inputs)), ("CustomData", custom))),
            column,
        )
        if kind != "video":
            return node

        local_frames = [max(0, frame - start_frame) for frame in range(self.duration)]
        if loop and out_frame is not None:
            times = [in_frame + local % (out_frame - in_frame) for local in local_frames]
        elif out_frame is not None:
            times = [min(in_frame + local, out_frame - 1) for local in local_frames]
        else:
            times = [in_frame + local for local in local_frames]
        times = [frame + self.frame_offset for frame in times]

        source_time = self.discrete("SourceTime", times, column)
        stretch_inputs: list[tuple[object, object]] = [
            ("Input", _src(node)),
            ("SourceTime", _as_input(source_time)),
        ]
        stretched = self.add(
            "TimeStretcher", _Ctor("TimeStretcher", (("Inputs", _table(*stretch_inputs)),)), column
        )
        if loop and out_frame is None:
            speed = self.add(
                "TimeSpeed",
                _Ctor(
                    "TimeSpeed",
                    (
                        (
                            "Inputs",
                            _table(
                                ("Input", _src(stretched)),
                                ("Speed", _inp(1.0)),
                                ("Loop", _inp(1)),
                            ),
                        ),
                    ),
                ),
                column,
            )
            return speed
        return stretched

    def _placeholder(self, base: str, column: int, path: Path, anchor: object, size_px: float = 24.0) -> str:
        node = self.text(
            base,
            column,
            text="Unbound source: " + path.name,
            anchor=anchor,
            size_px=size_px,
            colour=self.palette.secondary,
        )
        tool = self.tools.pop(node)
        custom = _table(("MediaProps", _table(("MEDIA_PATH", str(path)))))
        self.tools[node] = _Ctor("TextPlus", tool.items + (("CustomData", custom),))
        return node

    def _media_branch(
        self,
        prefix: str,
        column: int,
        path: Path,
        body_centre: object,
        body_size: object,
        body_mask: str,
        in_frame: int,
        out_frame: int | None,
        loop: bool,
        start_frame: int = 0,
    ) -> str:
        base = self.background(prefix + "Base", column, (0.0, 0.0, 0.0, 0.0))
        tool = self.tools.pop(base)
        inputs = list(tool.items[0][1].items)  # type: ignore[union-attr]
        inputs.append(("EffectMask", _src(body_mask, "Mask")))
        self.tools[base] = _Ctor("Background", (("Inputs", _table(*inputs)),))
        media = self._media_node(prefix, column, path, in_frame, out_frame, loop, start_frame)
        if media is None:
            return self.merge(
                prefix + "Missing", column, base, self._placeholder(prefix, column, path, body_centre)
            )
        resize = self.add(
            "Resize",
            _Ctor(
                "BetterResize",
                (
                    (
                        "Inputs",
                        _table(
                            ("Input", _src(media)),
                            ("Width", _inp(self.width)),
                            ("Height", _inp(self.height)),
                        ),
                    ),
                ),
            ),
            column,
        )
        transform = self.add(
            "MediaTransform",
            _Ctor(
                "Transform",
                (
                    (
                        "Inputs",
                        _table(
                            ("Input", _src(resize)),
                            ("Center", _as_input(body_centre)),
                            ("Size", _as_input(body_size)),
                            ("Pivot", _inp(_pair(0.5, 0.5))),
                        ),
                    ),
                ),
            ),
            column,
        )
        return self.merge(prefix + "MediaMerge", column, base, transform, mask=body_mask)

    # -- windows ----------------------------------------------------------

    def build_window(self, spec: Mapping[str, Any]) -> str:
        window_id = str(spec["id"])
        states = self._window_states[window_id]
        style = spec["style"]
        prefix = "W" + _safe_id(window_id)
        body_rects = [_body_rect(state.rect, style) for state in states]
        body_centre_values = [
            _px_point(self.width, self.height, rect.x + rect.width / 2.0, rect.y + rect.height / 2.0)
            for rect in body_rects
        ]
        body_size_values = [
            (rect.width / self.width, rect.height / self.height) for rect in body_rects
        ]
        body_centre = self.point(prefix + "BodyCentre", body_centre_values, 2)
        body_size = self.num(prefix + "MediaScale", [max(pair) for pair in body_size_values], 2) if spec["type"] in ("media", "recording") else None
        width_input = self.num(prefix + "BodyWidth", [value[0] for value in body_size_values], 2)
        height_input = self.num(prefix + "BodyHeight", [value[1] for value in body_size_values], 2)
        body_mask = self.rectangle_mask(
            prefix + "BodyMask", 2, body_centre, width_input, height_input
        )

        content = self._build_content(spec, states, prefix, body_centre, body_size, body_mask)
        content = self._apply_filters(spec, states, prefix, content, body_mask)

        rect_x = self.num(prefix + "X", [state.rect.x for state in states], 5)
        rect_y = self.num(prefix + "Y", [state.rect.y for state in states], 5)
        rect_w = self.num(prefix + "Width", [state.rect.width for state in states], 5)
        rect_h = self.num(prefix + "Height", [state.rect.height for state in states], 5)
        style_number = {"bar": 0, "overlay": 1, "plain": 2, "webcam": 3}.get(style, 0)
        title_height = 36.0 if style in ("bar", "webcam") else 30.0 if style == "overlay" else 0.0
        frame_inputs: list[tuple[object, object]] = [
            ("Input", _src(content)),
            ("Width", _inp(self.width)),
            ("Height", _inp(self.height)),
            ("WindowX", _as_input(rect_x)),
            ("WindowY", _as_input(rect_y)),
            ("WindowWidth", _as_input(rect_w)),
            ("WindowHeight", _as_input(rect_h)),
            ("Radius", _inp(float(self.desktop.get("corner_radius", 12)))),
            ("ShadowSoftness", _inp(float(self.desktop.get("shadow_softness", 20)))),
            ("Theme", _inp(0 if self.theme == "light" else 1)),
            ("Style", _inp(style_number)),
            ("TitleHeight", _inp(title_height)),
        ]
        framed = self.add(
            prefix + "Frame",
            _Ctor("Fuse.StageOSWindowFrame", (("Inputs", _table(*frame_inputs)),)),
            5,
        )
        titled = self._title(spec, states, prefix, framed, body_rects)
        return self._apply_depth(titled, window_id, prefix)

    def _title(
        self,
        spec: Mapping[str, Any],
        states: Sequence[WindowState],
        prefix: str,
        framed: str,
        body_rects: Sequence[Rect],
    ) -> str:
        title = spec.get("title")
        if not title:
            return framed
        style = spec["style"]
        anchors = []
        for rect in (state.rect for state in states):
            offset = 16.0 if style in ("bar", "webcam") else 14.0
            left = 66.0 if style in ("bar", "overlay") else 20.0
            anchors.append(_px_point(self.width, self.height, rect.x + left, rect.y + offset))
        anchor = self.point(prefix + "TitleAnchor", anchors, 6)
        label = self.text(
            prefix + "Title",
            6,
            text=str(title),
            anchor=anchor,
            size_px=22.0,
            colour=self.palette.text,
        )
        masks = []
        for state in states:
            rect = state.rect
            height = 36.0 if style in ("bar", "webcam") else 30.0 if style == "overlay" else 28.0
            left = rect.x + 4.0
            top = rect.y + 4.0
            masks.append(
                _px_point(self.width, self.height, left + (rect.width - 8.0) / 2.0, top + height / 2.0)
            )
        mask_centre = self.point(prefix + "TitleMaskCentre", masks, 6)
        mask_width = self.num(
            prefix + "TitleMaskWidth",
            [(max(1.0, state.rect.width - 8.0)) / self.width for state in states],
            6,
        )
        mask_height = self.num(
            prefix + "TitleMaskHeight",
            [36.0 / self.height if style in ("bar", "webcam") else 30.0 / self.height if style == "overlay" else 28.0 / self.height for state in states],
            6,
        )
        mask = self.rectangle_mask(
            prefix + "TitleMask", 6, mask_centre, mask_width, mask_height
        )
        tool = self.tools.pop(label)
        inputs = list(tool.items[0][1].items)  # type: ignore[union-attr]
        inputs.append(("EffectMask", _src(mask, "Mask")))
        self.tools[label] = _Ctor("TextPlus", (("Inputs", _table(*inputs)),))
        return self.merge(prefix + "TitleMerge", 6, framed, label)

    def _build_content(
        self,
        spec: Mapping[str, Any],
        states: Sequence[WindowState],
        prefix: str,
        body_centre: object,
        body_size: object,
        body_mask: str,
    ) -> str:
        kind = spec["type"]
        if kind == "media":
            payload = spec["payload"]
            path = self.path(payload["path"])
            branch = self._media_branch(
                prefix + "Media",
                2,
                path,
                body_centre,
                body_size,
                body_mask,
                int(payload.get("in_frame", 0)),
                payload.get("out_frame"),
                bool(payload.get("loop", False)),
                spec["start_frame"],
            )
            if spec["style"] == "webcam":
                branch = self._recording_overlay(states, prefix, branch, spec["start_frame"])
            return branch
        if kind == "recording":
            payload = spec["payload"]
            path = self.path(payload["video_path"])
            branch = self._media_branch(
                prefix + "Recording",
                2,
                path,
                body_centre,
                body_size,
                body_mask,
                int(payload.get("in_frame", 0)),
                payload.get("out_frame"),
                False,
                spec["start_frame"],
            )
            if spec["style"] == "webcam":
                branch = self._recording_overlay(states, prefix, branch, spec["start_frame"])
            return branch
        if kind == "note":
            return self._note(spec, states, prefix, body_centre, body_size, body_mask)
        if kind == "code":
            return self._code(spec, states, prefix, body_centre, body_size, body_mask)
        if kind == "chat":
            return self._chat(spec, states, prefix, body_centre, body_size, body_mask)
        if kind == "voice_call":
            return self._voice(spec, states, prefix, body_centre, body_size, body_mask)
        return self.background(prefix + "EmptyBody", 2, _colour(self.palette.body))

    def _body_background(
        self, prefix: str, body_mask: str, colour: str, alpha: float = 1.0
    ) -> str:
        node = self.background(prefix + "Body", 2, _colour(colour, alpha))
        tool = self.tools.pop(node)
        inputs = list(tool.items[0][1].items)  # type: ignore[union-attr]
        inputs.append(("EffectMask", _src(body_mask, "Mask")))
        self.tools[node] = _Ctor("Background", (("Inputs", _table(*inputs)),))
        return node

    def _note(
        self,
        spec: Mapping[str, Any],
        states: Sequence[WindowState],
        prefix: str,
        body_centre: object,
        body_size: object,
        body_mask: str,
    ) -> str:
        payload = spec["payload"]
        plate_colour = _hex_or("#FFF4B8", payload.get("color"))
        root = self._body_background(prefix, body_mask, plate_colour)
        red, green, blue, _ = _colour(plate_colour)
        lightness = 0.2126 * red + 0.7152 * green + 0.0722 * blue
        ink = "#202833" if lightness >= 0.55 else "#E6EBF3"
        texts = [state.text for state in states]
        runs = _prefix_runs(texts)
        cache: dict[str, list[str]] = {}
        for start, end, run_text in runs:
            if not run_text:
                continue
            ratios = []
            for index, value in enumerate(texts):
                if start <= index <= end and run_text:
                    ratios.append(min(1.0, max(0.0, len(value) / float(len(run_text)))))
                else:
                    ratios.append(0.0)
            write_on = self.discrete(prefix + "WriteOn", ratios, 3)
            lines = cache.setdefault(run_text, _text_lines(run_text))
            anchors = [
                _px_point(
                    self.width,
                    self.height,
                    rect.x + 26.0,
                    rect.y + 26.0,
                )
                for rect in [_body_rect(state.rect, spec["style"]) for state in states]
            ]
            anchor = self.point(prefix + "NoteAnchor", anchors, 3)
            node = self.text(
                prefix + "NoteText",
                3,
                text="\n".join(lines),
                anchor=anchor,
                size_px=28.0,
                colour=ink,
                write_on=write_on,
                mask=body_mask,
            )
            root = self.merge(prefix + "NoteMerge", 3, root, node)
        return root

    def _code(
        self,
        spec: Mapping[str, Any],
        states: Sequence[WindowState],
        prefix: str,
        body_centre: object,
        body_size: object,
        body_mask: str,
    ) -> str:
        payload = spec["payload"]
        background = self._body_background(prefix, body_mask, self.palette.body)
        language = str(payload.get("language", "text"))
        line_numbers = bool(payload.get("line_numbers", True))
        texts = [state.text for state in states]
        runs = _prefix_runs(texts)
        line_height = 26.0
        char_width = 12.0
        padding = 20.0
        cache: dict[str, list[list[tuple[str, str]]]] = {}
        code_root: str | None = None

        # Highlight backdrop beneath all text.
        highlight_values = [
            state.highlight_line if state.highlight_line is not None else 0 for state in states
        ]
        highlight_active = self.discrete(
            prefix + "HighlightActive", [1.0 if value else 0.0 for value in highlight_values], 3
        )
        highlight_centres = []
        for state in states:
            rect = _body_rect(state.rect, spec["style"])
            line = state.highlight_line or 1
            highlight_centres.append(
                _px_point(
                    self.width,
                    self.height,
                    rect.x + rect.width / 2.0,
                    rect.y + padding + (line - 1) * line_height + line_height / 2.0,
                )
            )
        highlight_centre = self.point(prefix + "HighlightCentre", highlight_centres, 3)
        highlight_mask = self.rectangle_mask(
            prefix + "HighlightMask",
            3,
            highlight_centre,
            self.num(prefix + "HighlightWidth", [(rect.width - 2 * padding) / self.width for rect in [_body_rect(s.rect, spec["style"]) for s in states]], 3),
            line_height / self.height,
            level=highlight_active,
        )
        highlight = self.background("Highlight", 3, (0.99, 0.89, 0.55, 0.55))
        tool = self.tools.pop(highlight)
        inputs = list(tool.items[0][1].items)  # type: ignore[union-attr]
        inputs.append(("EffectMask", _src(highlight_mask, "Mask")))
        self.tools[highlight] = _Ctor("Background", (("Inputs", _table(*inputs)),))
        code_root = highlight

        # Selection backdrop.
        selection_rects = []
        selection_width_px: list[float] = []
        for state in states:
            rect = _body_rect(state.rect, spec["style"])
            selection = state.selection
            if selection is None:
                selection_rects.append(None)
                selection_width_px.append(8.0)
                continue
            layout = cache.get(state.text)
            if layout is None:
                layout = _tokenize(state.text, language)
                cache[state.text] = layout
            coords = _selection_bounds(layout, selection[0], selection[1], char_width)
            if coords is None:
                selection_rects.append(None)
                selection_width_px.append(8.0)
            else:
                (start_col, start_line, end_col, end_line) = coords
                if start_line == end_line:
                    width_px = max(8.0, (end_col - start_col) * char_width)
                else:
                    width_px = max(8.0, rect.width - 2.0 * padding - start_col * char_width)
                selection_width_px.append(width_px)
                selection_rects.append(
                    _px_point(
                        self.width,
                        self.height,
                        rect.x + padding + start_col * char_width + width_px / 2.0,
                        rect.y + padding + (start_line + (end_line - start_line) / 2.0) * line_height + line_height / 2.0,
                    )
                )
        selection_values = [item is not None for item in selection_rects]
        selection_active = self.discrete(
            prefix + "SelectionActive", selection_values, 3
        )
        if any(selection_values):
            fallback = selection_rects[0] or _px_point(self.width, self.height, 0, 0)
            centres = [item if item is not None else fallback for item in selection_rects]
            selection_centre = self.point(prefix + "SelectionCentre", centres, 3)
            selection_mask = self.rectangle_mask(
                prefix + "SelectionMask",
                3,
                selection_centre,
                self.num(
                    prefix + "SelectionWidth",
                    [value / self.width for value in selection_width_px],
                    3,
                ),
                line_height / self.height,
                level=selection_active,
            )
            selection = self.background("Selection", 3, (0.31, 0.51, 0.75, 0.35))
            tool = self.tools.pop(selection)
            inputs = list(tool.items[0][1].items)  # type: ignore[union-attr]
            inputs.append(("EffectMask", _src(selection_mask, "Mask")))
            self.tools[selection] = _Ctor("Background", (("Inputs", _table(*inputs)),))
            code_root = self.merge(prefix + "SelectionMerge", 3, code_root, selection)

        # Line numbers.
        max_lines = max((len(_text_lines(text)) for text in texts), default=1)
        if line_numbers and max_lines:
            anchors = [
                _px_point(
                    self.width,
                    self.height,
                    _body_rect(state.rect, spec["style"]).x + padding,
                    _body_rect(state.rect, spec["style"]).y + padding,
                )
                for state in states
            ]
            anchor = self.point(prefix + "GutterAnchor", anchors, 3)
            gutter = self.text(
                prefix + "LineNumbers",
                3,
                text="\n".join(str(index) for index in range(1, max_lines + 1)),
                anchor=anchor,
                size_px=18.0,
                colour=self.palette.secondary,
                font="DejaVu Sans Mono",
                mask=body_mask,
            )
            code_root = self.merge(prefix + "GutterMerge", 3, code_root, gutter)
            text_offset = padding + char_width * (len(str(max_lines)) + 1)
        else:
            text_offset = padding

        # Token spans, one Text+ per contiguous styled span per line.
        for start, end, run_text in runs:
            if not run_text:
                continue
            layout = cache.get(run_text)
            if layout is None:
                layout = _tokenize(run_text, language)
                cache[run_text] = layout
            cumulative = 0
            for line_index, spans in enumerate(layout):
                column = 0
                for cls, value in spans:
                    span_length = len(value)
                    anchors = []
                    for index, state in enumerate(states):
                        rect = _body_rect(state.rect, spec["style"])
                        anchors.append(
                            _px_point(
                                self.width,
                                self.height,
                                rect.x + text_offset + column * char_width,
                                rect.y + padding + line_index * line_height,
                            )
                        )
                    ratios = []
                    for index in range(len(states)):
                        if start <= index <= end and len(run_text):
                            prefix_chars = len(texts[index])
                            base = cumulative
                            if prefix_chars <= base:
                                ratios.append(0.0)
                            elif prefix_chars >= base + span_length:
                                ratios.append(1.0)
                            else:
                                ratios.append((prefix_chars - base) / float(span_length))
                        else:
                            ratios.append(0.0)
                    write_on = self.discrete(prefix + "CodeOn", ratios, 3)
                    anchor = self.point(prefix + "CodeAnchor", anchors, 3)
                    colour = _TOKEN_COLOURS.get(cls, self.palette.text)
                    node = self.text(
                        prefix + "CodeSpan",
                        3,
                        text=value,
                        anchor=anchor,
                        size_px=20.0,
                        colour=colour,
                        font="DejaVu Sans Mono",
                        write_on=write_on,
                    )
                    code_root = self.merge(prefix + "CodeMerge", 3, code_root, node)
                    column += span_length
                    cumulative += span_length
                cumulative += 1  # newline

        scroll_values = [(state.scroll_line - 1) * line_height for state in states]
        centre_y = [0.5 + value / self.height for value in scroll_values]
        scroll_centre = self.point(
            prefix + "ScrollCentre", [(0.5, y) for y in centre_y], 4
        )
        scrolled = self.add(
            prefix + "Scroll",
            _Ctor(
                "Transform",
                (
                    (
                        "Inputs",
                        _table(
                            ("Input", _src(code_root)),
                            ("Center", _as_input(scroll_centre)),
                            ("Size", _inp(1.0)),
                            ("Pivot", _inp(_pair(0.5, 0.5))),
                        ),
                    ),
                ),
            ),
            4,
        )
        final = self.add(
            prefix + "Clip",
            _Ctor(
                "Transform",
                (
                    (
                        "Inputs",
                        _table(
                            ("Input", _src(scrolled)),
                            ("Center", _inp(_pair(0.5, 0.5))),
                            ("Size", _inp(1.0)),
                            ("Pivot", _inp(_pair(0.5, 0.5))),
                        ),
                    ),
                ),
            ),
            4,
        )
        return self.merge(prefix + "CodeContent", 4, background, final, mask=body_mask)

    def _chat(
        self,
        spec: Mapping[str, Any],
        states: Sequence[WindowState],
        prefix: str,
        body_centre: object,
        body_size: object,
        body_mask: str,
    ) -> str:
        payload = spec["payload"]
        messages = payload.get("messages", [])
        base_rect = _body_rect(Rect(**spec["rect"]), spec["style"])
        bubble_width = max(1.0, base_rect.width - 48.0) * 0.72
        wrap_chars = max(12, int(bubble_width / 9.0))
        root = self._body_background(prefix, body_mask, self.palette.body)
        empty = self.background(prefix + "Messages", 3, (0.0, 0.0, 0.0, 0.0))
        content_root = empty
        cursor_y = 18.0
        heights: list[float] = []
        for index, message in enumerate(messages):
            role = message["role"]
            wrapped = textwrap.wrap(message["text"], wrap_chars) or [""]
            reactions = message.get("reactions") or []
            bubble_h = 48.0 + 22.0 * len(wrapped) + (16.0 if reactions else 0.0)
            heights.append(bubble_h)
            width = min(bubble_width, 60.0 + max((len(line) for line in wrapped), default=1) * 9.0)
            left = 24.0 if role == "received" else max(24.0, base_rect.width - 64.0 - width)
            top = cursor_y
            rgba = _colour(self.palette.bubble if role == "received" else self.palette.accent)
            bubble_bg = self.background("Bubble", 3, rgba)
            bubble_centre = _pair(
                *_px_point(
                    self.width,
                    self.height,
                    base_rect.x + left + width / 2.0,
                    base_rect.y + top + bubble_h / 2.0,
                )
            )
            bubble_mask = self.rectangle_mask(
                "BubbleMask",
                3,
                bubble_centre,
                width / self.width,
                bubble_h / self.height,
                corner=12.0,
            )
            tool = self.tools.pop(bubble_bg)
            inputs = list(tool.items[0][1].items)  # type: ignore[union-attr]
            inputs.append(("EffectMask", _src(bubble_mask, "Mask")))
            self.tools[bubble_bg] = _Ctor("Background", (("Inputs", _table(*inputs)),))

            anchor = _pair(
                *_px_point(
                    self.width,
                    self.height,
                    base_rect.x + left + 12.0,
                    base_rect.y + top + 8.0,
                )
            )
            header = str(message["sender"])
            timestamp = str(message.get("timestamp", ""))
            if timestamp:
                header = header + "  " + timestamp
            header_node = self.text(
                "BubbleHeader",
                3,
                text=header,
                anchor=anchor,
                size_px=15.0,
                colour=self.palette.secondary,
            )
            body_node = self.text(
                "BubbleText",
                3,
                text="\n".join(wrapped),
                anchor=_pair(
                    *_px_point(
                        self.width,
                        self.height,
                        base_rect.x + left + 12.0,
                        base_rect.y + top + 30.0,
                    )
                ),
                size_px=19.0,
                colour=self.palette.text,
            )
            nodes = [bubble_bg, header_node, body_node]
            if reactions:
                reaction_text = " ".join(
                    "%s %s" % (item["emoji"], item.get("count", 1)) for item in reactions
                )
                nodes.append(
                    self.text(
                        "BubbleReaction",
                        3,
                        text=reaction_text,
                        anchor=_pair(
                            *_px_point(
                                self.width,
                                self.height,
                                base_rect.x + left + 12.0,
                                base_rect.y + top + bubble_h - 22.0,
                            )
                        ),
                        size_px=14.0,
                        colour=self.palette.secondary,
                    )
                )
            bubble = nodes[0]
            for extra in nodes[1:]:
                bubble = self.merge("BubbleTextMerge", 3, bubble, extra)
            visible_values = [1.0 if state.message_count > index else 0.0 for state in states]
            visible = self.discrete("BubbleVisible", visible_values, 3)
            content_root = self.merge("BubbleVisibility", 3, content_root, bubble, visible)
            cursor_y += bubble_h + 12.0

        if not messages:
            return root
        scroll_centres = []
        for state in states:
            rect = _body_rect(state.rect, spec["style"])
            visible_height = 36.0 + sum(heights[: state.message_count])
            visible_height += 12.0 * max(0, state.message_count - 1)
            extension = max(0.0, visible_height - rect.height)
            scroll_y = max(0.0, extension - 22.0 * (state.scroll_line - 1))
            scroll_centres.append((
                0.5 + (rect.x - base_rect.x) / self.width,
                0.5 + (scroll_y - rect.y + base_rect.y) / self.height,
            ))
        scroll = self.point(prefix + "ChatScroll", scroll_centres, 4)
        clipped = self.add(
            prefix + "ChatClip",
            _Ctor(
                "Transform",
                (
                    (
                        "Inputs",
                        _table(
                            ("Input", _src(content_root)),
                            ("Center", _as_input(scroll)),
                            ("Size", _inp(1.0)),
                            ("Pivot", _inp(_pair(0.5, 0.5))),
                        ),
                    ),
                ),
            ),
            4,
        )
        return self.merge(prefix + "ChatContent", 4, root, clipped, mask=body_mask)

    def _voice(
        self,
        spec: Mapping[str, Any],
        states: Sequence[WindowState],
        prefix: str,
        body_centre: object,
        body_size: object,
        body_mask: str,
    ) -> str:
        participants = spec["payload"].get("participants", [])
        base_rect = _body_rect(Rect(**spec["rect"]), spec["style"])
        root = self._body_background(prefix, body_mask, self.palette.body)
        all_tiles = self.background(prefix + "Participants", 3, (0.0, 0.0, 0.0, 0.0))
        columns = min(3, max(1, len(participants)))
        rows = max(1, (len(participants) + columns - 1) // columns)
        gap = 14.0
        available_w = max(1.0, base_rect.width - 32.0)
        available_h = max(1.0, base_rect.height - 32.0)
        tile_w = max(1.0, (available_w - gap * (columns - 1)) / columns)
        tile_h = max(1.0, (available_h - gap * (rows - 1)) / rows)
        for index, participant in enumerate(participants):
            column = index % columns
            row = index // columns
            left = base_rect.x + 16.0 + column * (tile_w + gap)
            top = base_rect.y + 16.0 + row * (tile_h + gap)
            tile_bg = self.background("CallTile", 3, _colour(self.palette.bubble))
            tile_mask = self.rectangle_mask(
                "CallTileMask",
                3,
                _pair(*_px_point(self.width, self.height, left + tile_w / 2.0, top + tile_h / 2.0)),
                tile_w / self.width,
                tile_h / self.height,
                corner=14.0,
            )
            tool = self.tools.pop(tile_bg)
            inputs = list(tool.items[0][1].items)  # type: ignore[union-attr]
            inputs.append(("EffectMask", _src(tile_mask, "Mask")))
            self.tools[tile_bg] = _Ctor("Background", (("Inputs", _table(*inputs)),))
            tile = tile_bg

            avatar_path = participant.get("avatar_path")
            if avatar_path:
                avatar = self._media_node(
                    "Avatar",
                    3,
                    self.path(avatar_path),
                    0,
                    None,
                    False,
                )
                if avatar is not None:
                    avatar_resize = self.add(
                        "AvatarResize",
                        _Ctor(
                            "BetterResize",
                            (
                                (
                                    "Inputs",
                                    _table(
                                        ("Input", _src(avatar)),
                                        ("Width", _inp(self.width)),
                                        ("Height", _inp(self.height)),
                                    ),
                                ),
                            ),
                        ),
                        3,
                    )
                    avatar_transform = self.add(
                        "AvatarTransform",
                        _Ctor(
                            "Transform",
                            (
                                (
                                    "Inputs",
                                    _table(
                                        ("Input", _src(avatar_resize)),
                                        (
                                            "Center",
                                            _as_input(
                                                _pair(
                                                    *_px_point(
                                                        self.width,
                                                        self.height,
                                                        left + tile_w / 2.0,
                                                        top + tile_h / 2.0,
                                                    )
                                                )
                                            ),
                                        ),
                                        ("Size", _inp(max(tile_w / self.width, tile_h / self.height))),
                                        ("Pivot", _inp(_pair(0.5, 0.5))),
                                    ),
                                ),
                            ),
                        ),
                        3,
                    )
                    tile = self.merge("CallAvatar", 3, tile, avatar_transform, mask=tile_mask)

            name = self.text(
                "CallName",
                3,
                text=str(participant["name"]),
                anchor=_pair(
                    *_px_point(
                        self.width,
                        self.height,
                        left + 14.0,
                        top + tile_h - 34.0,
                    )
                ),
                size_px=18.0,
                colour=self.palette.text,
            )
            tile = self.merge("CallNameMerge", 3, tile, name)

            amplitude_values = []
            for state in states:
                level = dict(state.speaking).get(participant["id"], 0.0)
                amplitude_values.append(max(0.0, min(1.0, float(level))))
            ring_active = self.discrete(
                "CallRingLevel", amplitude_values, 3
            )
            ring_centre = _pair(
                *_px_point(
                    self.width,
                    self.height,
                    left + tile_w / 2.0,
                    top + tile_h / 2.0,
                )
            )
            ring_mask = self.add(
                "CallRingMask",
                _Ctor(
                    "EllipseMask",
                    (
                        (
                            "Inputs",
                            _table(
                                ("Filter", _inp(_fu("Fast Gaussian"))),
                                ("MaskWidth", _inp(self.width)),
                                ("MaskHeight", _inp(self.height)),
                                ("Center", _inp(ring_centre)),
                                ("Width", _inp(tile_w / self.width)),
                                ("Height", _inp(tile_h / self.height)),
                                ("SoftEdge", _inp(0.003)),
                                ("Solid", _inp(0)),
                                ("BorderWidth", _inp(0.02)),
                                ("Level", _as_input(ring_active)),
                            ),
                        ),
                    ),
                ),
                3,
            )
            ring = self.background("CallRing", 3, _colour("#4D83BF", 0.9))
            tool = self.tools.pop(ring)
            inputs = list(tool.items[0][1].items)  # type: ignore[union-attr]
            inputs.append(("EffectMask", _src(ring_mask, "Mask")))
            self.tools[ring] = _Ctor("Background", (("Inputs", _table(*inputs)),))
            tile = self.merge("CallRingMerge", 3, tile, ring)
            all_tiles = self.merge("CallTiles", 3, all_tiles, tile)

        centres = [
            (0.5 + (rect.x - base_rect.x) / self.width,
             0.5 - (rect.y - base_rect.y) / self.height)
            for rect in (_body_rect(state.rect, spec["style"]) for state in states)
        ]
        inputs = _table(
            ("Input", _src(all_tiles)),
            ("Center", _as_input(self.point(prefix + "CallPosition", centres, 4))),
        )
        shifted = self.add(
            prefix + "CallTransform", _Ctor("Transform", (("Inputs", inputs),)), 4
        )
        return self.merge(prefix + "CallContent", 4, root, shifted, mask=body_mask)

    def _recording_overlay(
        self,
        states: Sequence[WindowState],
        prefix: str,
        branch: str,
        start_frame: int,
    ) -> str:
        # Deterministic stepped per-second clock anchored at the window start.
        # One Text+ per distinct second keeps the value editable while the
        # discrete visibility track provides the stepped REC clock.
        seconds = [int(max(0, local - start_frame) / self.fps_fraction) for local in range(len(self.frames))]
        anchors = []
        for state in states:
            rect = _body_rect(state.rect, "bar")
            anchors.append(
                _px_point(
                    self.width,
                    self.height,
                    rect.x + 52.0,
                    rect.y + 10.0,
                )
            )
        anchor = self.point(prefix + "RecAnchor", anchors, 3)
        root = branch
        for second in sorted(set(seconds)):
            visible = [1.0 if value == second else 0.0 for value in seconds]
            blend = self.discrete(prefix + "RecSecond", visible, 3)
            label = self.text(
                prefix + "RecTime",
                3,
                text="%02d:%02d" % (second // 60, second % 60),
                anchor=anchor,
                size_px=18.0,
                colour="#E6EBF3",
            )
            root = self.merge(prefix + "RecTimeMerge", 3, root, label, blend)
        if isinstance(anchor, _Table):
            label_anchor = anchor
        else:
            label_anchor = _pair(0.035, 0.955)
        rec_anchor_values = []
        for state in states:
            rect = _body_rect(state.rect, "bar")
            rec_anchor_values.append(
                _px_point(self.width, self.height, rect.x + 20.0, rect.y + 10.0)
            )
        rec_anchor = self.point(prefix + "RecLabelAnchor", rec_anchor_values, 3)
        del label_anchor
        rec_label = self.text(
            prefix + "RecLabel",
            3,
            text="REC",
            anchor=rec_anchor,
            size_px=16.0,
            colour="#D05252",
        )
        dot = self.background("RecDot", 3, _colour("#D05252"))
        dot_centre = self.point(prefix + "RecDotCentre", [
            _px_point(self.width, self.height, _body_rect(state.rect, "bar").x + 10.0, _body_rect(state.rect, "bar").y + 18.0)
            for state in states
        ], 3)
        dot_mask = self.rectangle_mask(
            prefix + "RecDotMask",
            3,
            dot_centre,
            10.0 / self.width,
            10.0 / self.height,
            corner=5.0,
        )
        tool = self.tools.pop(dot)
        inputs = list(tool.items[0][1].items)  # type: ignore[union-attr]
        inputs.append(("EffectMask", _src(dot_mask, "Mask")))
        self.tools[dot] = _Ctor("Background", (("Inputs", _table(*inputs)),))
        root = self.merge(prefix + "RecLabelMerge", 3, root, dot)
        root = self.merge(prefix + "RecLabelTextMerge", 3, root, rec_label)
        return root

    def _apply_filters(
        self,
        spec: Mapping[str, Any],
        states: Sequence[WindowState],
        prefix: str,
        content: str,
        body_mask: str,
    ) -> str:
        unique: list[tuple[str, Rect]] = []
        for state in states:
            for item in state.filters:
                key = (item.mode, item.rect)
                if item.mode != "off" and key not in unique:
                    unique.append(key)
        if not unique:
            return content
        for index, (mode, rect) in enumerate(unique):
            centres = []
            widths = []
            heights = []
            levels = []
            for state in states:
                absolute = Rect(
                    state.rect.x + rect.x,
                    state.rect.y + rect.y,
                    rect.width,
                    rect.height,
                )
                centres.append(
                    _px_point(
                        self.width,
                        self.height,
                        absolute.x + absolute.width / 2.0,
                        absolute.y + absolute.height / 2.0,
                    )
                )
                widths.append(absolute.width / self.width)
                heights.append(absolute.height / self.height)
                active = next(
                    (
                        item.strength
                        for item in state.filters
                        if item.mode == mode and item.rect == rect
                    ),
                    0.0,
                )
                levels.append(active)
            centre_input = self.point(prefix + "FilterCentre", centres, 4)
            width_input = self.num(prefix + "FilterWidth", widths, 4)
            height_input = self.num(prefix + "FilterHeight", heights, 4)
            level = self.discrete(prefix + "FilterLevel", levels, 4)
            mask = self.rectangle_mask(
                prefix + "FilterMask",
                4,
                centre_input,
                width_input,
                height_input,
                level=level,
            )
            if mode == "pixelate":
                node_inputs = _table(
                    ("Source", _src(content)),
                    ("PixelFrequency", _inp(42)),
                    ("EffectMask", _src(mask, "Mask")),
                )
                content = self.add(
                    prefix + "Mosaic",
                    _Ctor("ofx.com.blackmagicdesign.resolvefx.MosaicBlur", (("Inputs", node_inputs),)),
                    4,
                )
            else:
                size_values = [2.0 + 18.0 * max(0.0, min(1.0, value)) for value in levels]
                x_blur = self.num(prefix + "FilterX", size_values, 4)
                y_blur = self.num(prefix + "FilterY", size_values, 4)
                node_inputs = _table(
                    ("Input", _src(content)),
                    ("XBlurSize", _as_input(x_blur)),
                    ("YBlurSize", _as_input(y_blur)),
                    ("EffectMask", _src(mask, "Mask")),
                )
                content = self.add(
                    prefix + "Blur",
                    _Ctor("Blur", (("Inputs", node_inputs),)),
                    4,
                )
        return content

    def _apply_depth(self, content: str, window_id: str, prefix: str) -> str:
        values = []
        for frame in self.frames:
            weights = dict(frame.camera.focus_weights)
            values.append(max(0.0, float(weights.get(window_id, 0.0))))
        if not any(value > 1e-9 for value in values):
            return content
        sizes = [value * 18.0 for value in values]
        x_blur = self.num(prefix + "DofX", sizes, 4)
        y_blur = self.num(prefix + "DofY", sizes, 4)
        return self.add(
            prefix + "Dof",
            _Ctor(
                "Blur",
                (
                    (
                        "Inputs",
                        _table(
                            ("Input", _src(content)),
                            ("XBlurSize", _as_input(x_blur)),
                            ("YBlurSize", _as_input(y_blur)),
                        ),
                    ),
                ),
            ),
            4,
        )

    # -- assembly ---------------------------------------------------------

    def _branch_outputs(self, desktop_root: str) -> tuple[str, dict[str, str]]:
        branches: dict[str, str] = {}
        for spec in self.scene["windows"]:
            branches[spec["id"]] = self.build_window(spec)
        return desktop_root, branches

    def _stack(self, desktop_root: str, branches: Mapping[str, str]) -> str:
        visible_tuples: list[tuple[str, ...]] = []
        for frame in self.frames:
            ids = tuple(state.id for state in frame.windows if _visible(state))
            if not any(ids):
                ids = ()
            if ids not in visible_tuples:
                visible_tuples.append(ids)
        if not visible_tuples:
            visible_tuples = [()]

        stack_outputs: list[tuple[str, tuple[str, ...]]] = []
        for stack_index, ids in enumerate(visible_tuples):
            root = desktop_root
            for layer_index, window_id in enumerate(ids):
                states = self._window_states[window_id]
                opacity = self.num(
                    "W%sOpacity" % _safe_id(window_id),
                    [state.opacity for state in states],
                    7,
                )
                root = self.merge(
                    "Stack%dLayer%d" % (stack_index, layer_index),
                    7,
                    root,
                    branches[window_id],
                    opacity,
                )
            stack_outputs.append((root, ids))

        if len(stack_outputs) == 1:
            return stack_outputs[0][0]
        accumulator = stack_outputs[0][0]
        for index, (node, ids) in enumerate(stack_outputs[1:], start=1):
            active = [1.0 if tuple(state.id for state in frame.windows if _visible(state)) == ids else 0.0 for frame in self.frames]
            blend = self.discrete("Stack%dBlend" % index, active, 8)
            accumulator = self.merge(
                "StackSwitch%d" % index, 8, accumulator, node, blend
            )
        return accumulator

    def _cursor(self, root: str) -> str:
        xs = [frame.cursor.position.x for frame in self.frames]
        ys = [frame.cursor.position.y for frame in self.frames]
        x_input = self.num("CursorX", xs, 9)
        y_input = self.num("CursorY", ys, 9)
        mode_map = {"pointer": 0, "highlight": 1, "arrow": 2}
        modes = [mode_map.get(frame.cursor.mode, 0) for frame in self.frames]
        visible = [1.0 if frame.cursor.visible else 0.0 for frame in self.frames]
        angle = [frame.cursor.angle for frame in self.frames]
        scale = [frame.cursor.scale for frame in self.frames]
        inputs = _table(
            ("Input", _src(root)),
            ("Width", _inp(self.width)),
            ("Height", _inp(self.height)),
            ("X", _as_input(x_input)),
            ("Y", _as_input(y_input)),
            ("Visible", _as_input(self.discrete("CursorVisible", visible, 9))),
            ("Mode", _as_input(self.discrete("CursorMode", modes, 9))),
            ("Angle", _as_input(self.num("CursorAngle", angle, 9))),
            ("Scale", _as_input(self.num("CursorScale", scale, 9))),
        )
        return self.add(
            "StageOSCursor",
            _Ctor("Fuse.StageOSCursor", (("Inputs", inputs),)),
            9,
        )

    def _camera(self, root: str) -> str:
        centres = []
        sizes = []
        for frame in self.frames:
            zoom = float(frame.camera.zoom)
            # Contract convention: camera centre in top-left pixels.
            centres.append(
                (
                    0.5 + zoom * (0.5 - frame.camera.center.x / float(self.width)),
                    0.5 + zoom * (frame.camera.center.y / float(self.height) - 0.5),
                )
            )
            sizes.append(zoom)
        centre_input = self.point("CameraCentre", centres, 10)
        size_input = self.num("CameraSize", sizes, 10)
        return self.add(
            "Camera",
            _Ctor(
                "Transform",
                (
                    (
                        "Inputs",
                        _table(
                            ("Input", _src(root)),
                            ("Center", _as_input(centre_input)),
                            ("Size", _as_input(size_input)),
                            ("Pivot", _inp(_pair(0.5, 0.5))),
                        ),
                    ),
                ),
            ),
            10,
        )

    def _lens(self, root: str) -> str:
        values = [max(0.0, float(frame.camera.lens_blur)) for frame in self.frames]
        if not any(value > 1e-9 for value in values):
            return root
        sizes = [value * 6.0 for value in values]
        x_blur = self.num("LensX", sizes, 11)
        y_blur = self.num("LensY", sizes, 11)
        return self.add(
            "LensBlur",
            _Ctor(
                "Blur",
                (
                    (
                        "Inputs",
                        _table(
                            ("Input", _src(root)),
                            ("XBlurSize", _as_input(x_blur)),
                            ("YBlurSize", _as_input(y_blur)),
                        ),
                    ),
                ),
            ),
            11,
        )

    def _vignette(self, root: str) -> str:
        values = [max(0.0, min(1.0, float(frame.camera.vignette))) for frame in self.frames]
        if not any(value > 1e-9 for value in values):
            return root
        level = self.num("VignetteLevel", values, 11)
        black = self.background("Vignette", 11, (0.0, 0.0, 0.0, 1.0))
        mask = self.add(
            "VignetteMask",
            _Ctor(
                "EllipseMask",
                (
                    (
                        "Inputs",
                        _table(
                            ("Filter", _inp(_fu("Fast Gaussian"))),
                            ("MaskWidth", _inp(self.width)),
                            ("MaskHeight", _inp(self.height)),
                            ("Center", _inp(_pair(0.5, 0.5))),
                            ("Width", _inp(1.0)),
                            ("Height", _inp(1.0)),
                            ("SoftEdge", _inp(0.35)),
                            ("Invert", _inp(1)),
                            ("Level", _as_input(level)),
                        ),
                    ),
                ),
            ),
            11,
        )
        tool = self.tools.pop(black)
        inputs = list(tool.items[0][1].items)  # type: ignore[union-attr]
        inputs.append(("EffectMask", _src(mask, "Mask")))
        self.tools[black] = _Ctor("Background", (("Inputs", _table(*inputs)),))
        return self.merge("VignetteMerge", 11, root, black)

    def build(self) -> tuple[str, str]:
        desktop_root = self.build_desktop()
        _, branches = self._branch_outputs(desktop_root)
        root = self._stack(desktop_root, branches)
        root = self._cursor(root)
        root = self._camera(root)
        root = self._lens(root)
        root = self._vignette(root)
        out = self.add(
            "MediaOut1",
            _Ctor(
                "MediaOut",
                (
                    (
                        "Inputs",
                        _table(
                            ("Index", _inp("0")),
                            ("Input", _src(root)),
                        ),
                    ),
                ),
            ),
            12,
        )
        tools_body = self._render_tools()
        settings = "{\n  Tools = ordered() {\n%s\n  },\n  ActiveTool = %s\n}\n" % (
            _indent(tools_body, 2),
            _quote_lua(out),
        )
        comp = (
            "Composition {\n"
            "  CurrentTime = %d,\n"
            "  RenderRange = { %d, %d },\n"
            "  GlobalRange = { %d, %d },\n"
            "  CurrentID = 0,\n"
            "  HiQ = true,\n"
            "  PlaybackUpdateMode = 0,\n"
            "  StereoMode = false,\n"
            "  SavedOutputs = 1,\n"
            "  HeldTools = 0,\n"
            "  DisabledTools = 0,\n"
            "  LockedTools = 0,\n"
            "  AudioOffset = 0,\n"
            "  Tools = {\n%s\n  }\n"
            "}\n"
        ) % (
            self.frame_offset,
            self.frame_offset,
            self.frame_offset + self.duration - 1,
            self.frame_offset,
            self.frame_offset + self.duration - 1,
            _indent(tools_body, 2),
        )
        return settings, comp

    def _render_tools(self) -> str:
        entries = []
        for name, node in self.tools.items():
            entries.append("  %s = %s," % (name, _render(node, 1)))
        return "\n".join(entries)


def _indent(text: str, levels: int) -> str:
    prefix = "  " * levels
    return "\n".join(prefix + line if line else line for line in text.split("\n"))


def _prefix_runs(texts: Sequence[str]) -> list[tuple[int, int, str]]:
    """Group successive prefix-compatible texts and keep the longest text."""

    runs: list[tuple[int, int, str]] = []
    index = 0
    total = len(texts)
    while index < total:
        start = index
        longest = texts[index]
        end = index
        while end + 1 < total and (
            texts[end + 1].startswith(longest) or longest.startswith(texts[end + 1])
        ):
            if len(texts[end + 1]) > len(longest):
                longest = texts[end + 1]
            end += 1
        runs.append((start, end, longest))
        index = end + 1
    return runs


def _selection_bounds(
    layout: Sequence[Sequence[tuple[str, str]]],
    start: int,
    end: int,
    char_width: float,
) -> tuple[int, int, int, int] | None:
    if start >= end:
        return None
    offset = 0
    start_pos = None
    end_pos = None
    for line_index, spans in enumerate(layout):
        line_length = sum(len(value) for _, value in spans)
        if start_pos is None and offset + line_length >= start:
            start_pos = (start - offset, line_index)
        if end_pos is None and offset + line_length >= end:
            end_pos = (end - offset, line_index)
        offset += line_length + 1
    if start_pos is None:
        start_pos = (0, 0)
    if end_pos is None:
        end_pos = start_pos
    return (start_pos[0], start_pos[1], end_pos[0], end_pos[1])


# ---------------------------------------------------------------------------
# Bindings


def _collect_bindings(compiled: CompiledScene) -> tuple[Binding, ...]:
    scene = compiled.scene
    candidates: list[tuple[str, Path, str, int, int | None, bool]] = []

    wallpaper = scene["desktop"].get("wallpaper", {})
    if wallpaper.get("type") in ("image", "video"):
        path = _path_of(_resolve_scene_path(compiled, wallpaper["path"]))
        candidates.append(("wallpaper", path, _binding_kind(path), 0, None, True))

    for spec in scene["windows"]:
        payload = spec.get("payload") or {}
        kind = spec["type"]
        window_id = _safe_id(str(spec["id"]))
        if kind == "media":
            path = _path_of(_resolve_scene_path(compiled, payload["path"]))
            candidates.append(
                (
                    window_id + "_" + _safe_id(path.stem),
                    path,
                    _binding_kind(path),
                    int(payload.get("in_frame", 0)),
                    payload.get("out_frame"),
                    bool(payload.get("loop", False)),
                )
            )
        elif kind == "recording":
            path = _path_of(_resolve_scene_path(compiled, payload["video_path"]))
            candidates.append(
                (
                    window_id + "_" + _safe_id(path.stem),
                    path,
                    _binding_kind(path),
                    int(payload.get("in_frame", 0)),
                    payload.get("out_frame"),
                    False,
                )
            )
        elif kind == "voice_call":
            for participant in payload.get("participants", []):
                if participant.get("avatar_path"):
                    path = _path_of(_resolve_scene_path(compiled, participant["avatar_path"]))
                    candidates.append(
                        (
                            window_id + "_" + _safe_id(participant["id"]),
                            path,
                            _binding_kind(path),
                            0,
                            None,
                            False,
                        )
                    )

    candidates.sort(key=lambda item: (str(item[1]), item[0]))
    seen: set[str] = set()
    bindings: list[Binding] = []
    used_names: set[str] = set()
    for name, path, kind, in_frame, out_frame, loop in candidates:
        key = str(path)
        if key in seen:
            continue
        seen.add(key)
        unique = name or path.stem
        counter = 1
        while unique in used_names:
            counter += 1
            unique = "%s_%d" % (name, counter)
        used_names.add(unique)
        bindings.append(
            Binding(
                name=unique,
                path=path,
                kind=kind,
                in_frame=int(in_frame),
                out_frame=int(out_frame) if out_frame is not None else None,
                loop=bool(loop),
            )
        )
    return tuple(bindings)


# ---------------------------------------------------------------------------
# Public compiler


def compile_fusion(
    compiled: CompiledScene,
    *,
    media_ids: Mapping[Path, str] | None = None,
    frame_offset: int = 0,
    media_frames: Mapping[Path, int] | None = None,
) -> FusionGraph:
    if not isinstance(frame_offset, int) or isinstance(frame_offset, bool):
        raise TypeError("frame_offset must be an integer")
    if not compiled.frames:
        raise ValueError("compiled scene has no frames")
    bindings = _collect_bindings(compiled)
    builder = _Builder(compiled, media_ids or {}, frame_offset, bindings, media_frames or {})
    settings, comp = builder.build()
    tool_ids = {tool.name for tool in builder.tools.values()}
    if bindings:
        tool_ids.update(("MediaIn", "BetterResize"))
    if any(binding.kind == "video" for binding in bindings):
        tool_ids.add("TimeStretcher")
    return FusionGraph(settings=settings, comp=comp, media=bindings, tool_ids=tuple(sorted(tool_ids)))


def _atomic_write(path: Path, text: str) -> None:
    handle = tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", newline="\n", dir=str(path.parent), delete=False
    )
    temporary = Path(handle.name)
    try:
        with handle:
            handle.write(text)
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


def write_fusion(
    compiled: CompiledScene,
    directory: str | Path,
    *,
    media_ids: Mapping[Path, str] | None = None,
    frame_offset: int = 0,
    media_frames: Mapping[Path, int] | None = None,
) -> tuple[Path, Path]:
    graph = compile_fusion(compiled, media_ids=media_ids, frame_offset=frame_offset, media_frames=media_frames)
    target = Path(directory)
    target.mkdir(parents=True, exist_ok=True)
    setting_path = target / "scene.setting"
    comp_path = target / "scene.comp"
    _atomic_write(setting_path, graph.settings)
    _atomic_write(comp_path, graph.comp)
    return setting_path, comp_path


# ---------------------------------------------------------------------------
# Editable window macros / generators
#
# These settings are shared by Macros/StageOS and Generators/StageOS.  Each is
# a MacroOperator built only from native Text+, Background and Merge nodes plus
# the StageOSWindowFrame Fuse, and publishes text, theme and the post-window
# Transform centre/size through InstanceInput.


def _macro_transform(center: tuple[float, float], size: tuple[float, float]) -> _Ctor:
    return _Ctor(
        "Transform",
        (
            (
                "Inputs",
                _table(
                    ("Center", _inp(_pair(*center))),
                    ("Size", _inp(size[0])),
                    ("Pivot", _inp(_pair(0.5, 0.5))),
                ),
            ),
            ("ViewInfo", _Ctor("OperatorInfo", (("Pos", _table((1, 820), (2, 40))),))),
        ),
    )


def _macro_text(
    name: str,
    text: str,
    center: tuple[float, float],
    size: float,
    colour: tuple[float, float, float, float],
    font: str = "DejaVu Sans",
    pos: tuple[int, int] = (100, 100),
    width: int = 960,
    height: int = 600,
) -> _Ctor:
    inputs = _table(
        ("Width", _inp(width)),
        ("Height", _inp(height)),
        ("StyledText", _inp(text)),
        ("Font", _inp(font)),
        ("Style", _inp("Book")),
        ("Size", _inp(size)),
        ("Center", _inp(_pair(*center))),
        ("HorizontalJustificationNew", _inp(0)),
        ("VerticalJustificationNew", _inp(2)),
        ("Red1", _inp(colour[0])),
        ("Green1", _inp(colour[1])),
        ("Blue1", _inp(colour[2])),
        ("Alpha1", _inp(colour[3])),
    )
    return _Ctor(
        "TextPlus",
        (("Inputs", inputs), ("ViewInfo", _Ctor("OperatorInfo", (("Pos", _table((1, pos[0]), (2, pos[1]))),)))),
    )


def _macro_background(
    colour: tuple[float, float, float, float],
    pos: tuple[int, int],
    width: int = 960,
    height: int = 600,
) -> _Ctor:
    return _Ctor(
        "Background",
        (
            (
                "Inputs",
                _table(
                    ("Width", _inp(width)),
                    ("Height", _inp(height)),
                    ("TopLeftRed", _inp(colour[0])),
                    ("TopLeftGreen", _inp(colour[1])),
                    ("TopLeftBlue", _inp(colour[2])),
                    ("TopLeftAlpha", _inp(colour[3])),
                ),
            ),
            ("ViewInfo", _Ctor("OperatorInfo", (("Pos", _table((1, pos[0]), (2, pos[1]))),))),
        ),
    )


def _macro_merge(background: str, foreground: str, pos: tuple[int, int]) -> _Ctor:
    return _Ctor(
        "Merge",
        (
            (
                "Inputs",
                _table(
                    ("Background", _src(background)),
                    ("Foreground", _src(foreground)),
                ),
            ),
            ("ViewInfo", _Ctor("OperatorInfo", (("Pos", _table((1, pos[0]), (2, pos[1]))),))),
        ),
    )


def _macro_tools(kind: str) -> tuple[dict[str, _Ctor], dict[str, tuple[str, str, object]], tuple[float, float], tuple[float, float]]:
    light_text = _colour("#202833")
    secondary = _colour("#596879")
    tools: dict[str, _Ctor] = {}
    controls: dict[str, tuple[str, str, object]] = {}
    size = (0.62, 0.62)
    centre = (0.5, 0.5)

    if kind == "code":
        tools["Background1"] = _macro_background(_colour("#1E242C"), (100, 100))
        tools["Text1"] = _macro_text(
            "Text1", "def greet(name):", (38.0 / 960.0, 56.0 / 600.0), 0.045, _colour("#E6EBF3"), "DejaVu Sans Mono", (100, 40)
        )
        tools["Text2"] = _macro_text(
            "Text2", "    return f\"Hello, {name}!\"", (38.0 / 960.0, 96.0 / 600.0), 0.045, _colour("#B06A3C"), "DejaVu Sans Mono", (100, 0)
        )
        tools["Text3"] = _macro_text(
            "Text3", "print(greet(\"StageOS\"))", (38.0 / 960.0, 136.0 / 600.0), 0.045, _colour("#E6EBF3"), "DejaVu Sans Mono", (100, 0)
        )
        controls["Input1"] = ("Text1", "StyledText", "def greet(name):")
        controls["Input2"] = ("Text2", "StyledText", "    return f\"Hello, {name}!\"")
        controls["Input3"] = ("Text3", "StyledText", "print(greet(\"StageOS\"))")
        content = "Background1"
        for name in ("Text1", "Text2", "Text3"):
            content = "Merge" + name
            tools[content] = _macro_merge(content[:-1] if False else "Background1" if content == "MergeText1" else "Merge" + ("Text1" if name == "Text2" else "Text2"), name, (400, 200 + len(tools) * 20))
        frame_style = 0
        title = "greet.py"
        theme = 1
    elif kind == "chat":
        tools["Background1"] = _macro_background(_colour("#F5F7FA"), (100, 100))
        tools["BubbleA"] = _macro_background(_colour("#EBEFF3"), (100, 160))
        tools["BubbleB"] = _macro_background(_colour("#CFE3FC"), (100, 220))
        tools["Text1"] = _macro_text(
            "Text1", "Alex\n\nThe demo is ready.", (70.0 / 960.0, 180.0 / 600.0), 0.032, light_text, "DejaVu Sans", (400, 160)
        )
        tools["Text2"] = _macro_text(
            "Text2", "You\n\nTaking a look now.", (560.0 / 960.0, 300.0 / 600.0), 0.032, light_text, "DejaVu Sans", (400, 220)
        )
        controls["Input1"] = ("Text1", "StyledText", "Alex\n\nThe demo is ready.")
        controls["Input2"] = ("Text2", "StyledText", "You\n\nTaking a look now.")
        tools["MergeBubble1"] = _macro_merge("Background1", "BubbleA", (400, 160))
        tools["MergeText1"] = _macro_merge("MergeBubble1", "Text1", (400, 180))
        tools["MergeBubble2"] = _macro_merge("MergeText1", "BubbleB", (400, 220))
        tools["MergeText2"] = _macro_merge("MergeBubble2", "Text2", (400, 240))
        content = "MergeText2"
        frame_style = 1
        title = "Team"
        theme = 0
    elif kind == "sticky":
        tools["Background1"] = _macro_background(_colour("#FFF4B8"), (100, 100))
        tools["Text1"] = _macro_text(
            "Text1", "Review\n\nGreeting looks good.", (34.0 / 960.0, 34.0 / 600.0), 0.048, light_text, "DejaVu Sans", (100, 60)
        )
        controls["Input1"] = ("Text1", "StyledText", "Review\n\nGreeting looks good.")
        tools["Merge1"] = _macro_merge("Background1", "Text1", (400, 100))
        content = "Merge1"
        frame_style = 2
        title = "Review"
        theme = 0
    else:  # voice_call
        tools["Background1"] = _macro_background(_colour("#F5F7FA"), (100, 100))
        tools["Tile1"] = _macro_background(_colour("#EBEFF3"), (100, 160))
        tools["Tile2"] = _macro_background(_colour("#364051"), (100, 220))
        tools["Tile3"] = _macro_background(_colour("#29466A"), (100, 280))
        tools["Text1"] = _macro_text(
            "Text1", "Alex", (70.0 / 960.0, 200.0 / 600.0), 0.034, light_text, "DejaVu Sans", (400, 160)
        )
        tools["Text2"] = _macro_text(
            "Text2", "Blair", (360.0 / 960.0, 200.0 / 600.0), 0.034, _colour("#E6EBF3"), "DejaVu Sans", (400, 160)
        )
        tools["Text3"] = _macro_text(
            "Text3", "Casey", (650.0 / 960.0, 200.0 / 600.0), 0.034, _colour("#E6EBF3"), "DejaVu Sans", (400, 160)
        )
        controls["Input1"] = ("Text1", "StyledText", "Alex")
        controls["Input2"] = ("Text2", "StyledText", "Blair")
        controls["Input3"] = ("Text3", "StyledText", "Casey")
        tools["MergeTile1"] = _macro_merge("Background1", "Tile1", (400, 160))
        tools["MergeTile2"] = _macro_merge("MergeTile1", "Tile2", (400, 220))
        tools["MergeTile3"] = _macro_merge("MergeTile2", "Tile3", (400, 280))
        tools["MergeText1"] = _macro_merge("MergeTile3", "Text1", (400, 300))
        tools["MergeText2"] = _macro_merge("MergeText1", "Text2", (400, 320))
        tools["MergeText3"] = _macro_merge("MergeText2", "Text3", (400, 340))
        content = "MergeText3"
        frame_style = 0
        title = "Call"
        theme = 0

    frame_inputs = _table(
        ("Input", _src(content)),
        ("Width", _inp(960)),
        ("Height", _inp(600)),
        ("WindowX", _inp(0)),
        ("WindowY", _inp(0)),
        ("WindowWidth", _inp(960)),
        ("WindowHeight", _inp(600)),
        ("Radius", _inp(12)),
        ("ShadowSoftness", _inp(20)),
        ("Theme", _inp(theme)),
        ("Style", _inp(frame_style)),
        ("TitleHeight", _inp(36 if frame_style in (0, 3) else 30 if frame_style == 1 else 0)),
    )
    tools["WindowFrame1"] = _Ctor(
        "Fuse.StageOSWindowFrame",
        (("Inputs", frame_inputs), ("ViewInfo", _Ctor("OperatorInfo", (("Pos", _table((1, 700), (2, 100))),)))),
    )
    tools["TextTitle"] = _macro_text(
        "TextTitle", title, (24.0 / 960.0, 18.0 / 600.0), 0.036, light_text, "DejaVu Sans", (700, 40)
    )
    tools["MergeTitle"] = _macro_merge("WindowFrame1", "TextTitle", (700, 160))
    tools["Transform1"] = _macro_transform(centre, size)
    tool = tools.pop("Transform1")
    inputs = list(tool.items[0][1].items)  # type: ignore[union-attr]
    inputs.append(("Input", _src("MergeTitle")))
    tools["Transform1"] = _Ctor("Transform", (("Inputs", _table(*inputs)), tool.items[1]))
    controls["Theme"] = ("WindowFrame1", "Theme", theme)
    return tools, controls, centre, size


def _macro_document(kind: str, tool_name: str) -> str:
    tools, controls, centre, size = _macro_tools(kind)
    lines = ["{"]
    lines.append("  Tools = ordered() {")
    lines.append("    %s = MacroOperator {" % tool_name)
    lines.append("      Inputs = ordered() {")
    index = 1
    for _, (source_op, source, default) in controls.items():
        lines.append("        Input%d = InstanceInput {" % index)
        lines.append('          SourceOp = %s,' % _quote_lua(source_op))
        lines.append('          Source = %s,' % _quote_lua(source))
        lines.append("          Default = %s," % lua_value(default))
        lines.append("        },")
        index += 1
    for label, default in (
        ("Position", _pair(*centre)),
        ("Scale", size[0]),
    ):
        source = "Center" if label == "Position" else "Size"
        lines.append("        Input%d = InstanceInput {" % index)
        lines.append('          SourceOp = "Transform1",')
        lines.append('          Source = %s,' % _quote_lua(source))
        lines.append('          Name = %s,' % _quote_lua(label))
        lines.append("          Default = %s," % lua_value(default))
        lines.append("        },")
        index += 1
    lines.append("      },")
    lines.append("      Outputs = {")
    lines.append("        MainOutput1 = InstanceOutput {")
    lines.append('          SourceOp = "Transform1",')
    lines.append('          Source = "Output",')
    lines.append("        }")
    lines.append("      },")
    lines.append("      ViewInfo = GroupInfo { Pos = { 0, 0 } },")
    lines.append("      Tools = ordered() {")
    for name, node in tools.items():
        lines.append("        %s = %s," % (name, _indent(_render(node, 2), 2).lstrip()))
    lines.append("      },")
    lines.append("    }")
    lines.append("  },")
    lines.append("  ActiveTool = %s" % _quote_lua(tool_name))
    lines.append("}")
    return "\n".join(lines) + "\n"


MACRO_FILES = {
    "StageOS_CodeWindow": "code",
    "StageOS_ChatWindow": "chat",
    "StageOS_StickyNote": "sticky",
    "StageOS_VoiceCall": "voice_call",
}


def macro_setting(tool_name: str) -> str:
    """Return an editable MacroOperator setting for one bundled window macro."""

    return _macro_document(MACRO_FILES[tool_name], tool_name)
