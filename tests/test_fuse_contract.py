"""Check Fuse Lua syntax and portable OpenCL syntax through a DCTL shim."""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

FUSE_DIR = Path(__file__).resolve().parents[1] / "resolve_plugin" / "fuses"
FUSES = (
    ("StageOS_WindowFrame", "StageOSWindowFrame", ["src"]),
    ("StageOS_Cursor", "StageOSCursor", ["src", "glyph"]),
    ("StageOS_Desktop", "StageOSDesktop", ["src"]),
)

OPENCL_SHIM = r"""
#define __KERNEL__ __kernel
#define __DEVICE__ static inline
#define __CONSTANTREF__ __constant
#define __TEXTURE2D__ read_only image2d_t
#define __TEXTURE2D_WRITE__ write_only image2d_t
#define DEFINE_KERNEL_ITERATORS_XY(x, y) int x = get_global_id(0), y = get_global_id(1);
#define _saturatef(x) clamp((x), 0.0f, 1.0f)
#define _fabs fabs
#define _fmaxf fmax
#define _fminf fmin
#define _sqrtf sqrt
#define _clampf clamp
#define _expf exp
#define _cosf cos
#define _sinf sin
__constant sampler_t row_sampler =
    CLK_NORMALIZED_COORDS_TRUE | CLK_ADDRESS_CLAMP_TO_EDGE | CLK_FILTER_LINEAR;
#define _tex2DVec4(tex, u, v) read_imagef(tex, row_sampler, (float2)(u, v))
#define _tex2DVec4Write(tex, x, y, rgba) write_imagef(tex, (int2)(x, y), rgba)
"""


@pytest.fixture(params=FUSES, ids=[fuse[0] for fuse in FUSES])
def fuse(request):
    filename, registry, textures = request.param
    path = FUSE_DIR / (filename + ".fuse")
    lua = path.read_text(encoding="utf-8")
    blocks = dict(re.findall(r"^(\w+)\s*=\s*\[\[(.*?)\]\]", lua, re.M | re.S))
    return path, registry, textures, lua, blocks[registry + "Params"], blocks[registry + "Source"]


def test_fuse_bindings(fuse):
    _, registry, textures, lua, params, source = fuse
    assert re.findall(r'FuRegisterClass\("([^"]+)", CT_Tool', lua) == [registry]
    assert re.findall(r"__TEXTURE2D__\s+(\w+)", source) == textures
    assert re.findall(r'node:AddInput\("(\w+)"', lua) == textures
    assert re.findall(r"__TEXTURE2D_WRITE__\s+(\w+)", source) == ["dst"]
    assert re.findall(r'node:AddOutput\("(\w+)"', lua) == ["dst"]
    fields = set(re.findall(r"(?:float|int)\s+(\w+)", params))
    assert fields == set(re.findall(r"params->(\w+)", source))
    assert fields == set(re.findall(r"params\.(\w+)", lua))
    assert re.findall(r"IMG_Depth\s*=\s*(\d+)", lua)
    assert set(re.findall(r"IMG_Depth\s*=\s*(\d+)", lua)) == {"7"}  # RGBA half float
    assert 'node:AddSampler("RowSampler", TEX_FILTER_MODE_LINEAR,' in lua
    assert "TEX_NORMALIZED_COORDS_TRUE" in lua
    assert not re.search(r"\b(__device__|__global__|blockIdx|threadIdx|cudaMalloc)\b", source)


def test_fuse_lua_syntax(fuse):
    luac = shutil.which("luac")
    if not luac:
        pytest.skip("luac unavailable")
    result = subprocess.run([luac, "-p", str(fuse[0])], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_fuse_opencl_syntax_through_shim(fuse, tmp_path):
    clang = shutil.which("clang")
    if not clang:
        pytest.skip("clang unavailable")
    path, registry, _, _, params, source = fuse
    program = tmp_path / (path.stem + ".cl")
    program.write_text(
        OPENCL_SHIM + f"typedef struct {{ {params} }} {registry}Params;\n" + source,
        encoding="utf-8",
    )
    result = subprocess.run(
        [clang, "-x", "cl", "-cl-std=CL1.2", "-fsyntax-only", str(program)],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
