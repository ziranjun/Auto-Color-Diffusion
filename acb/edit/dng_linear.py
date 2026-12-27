# -*- coding: utf-8 -*-
"""线性 DNG（`PhotometricInterpretation=34892` LinearRaw）直读：ACR → DNG 工作流。

为什么需要它
------------
用户把 CR3 用 ACR「渲染成 DNG」之后再打开，LibRaw 在 **unpack 阶段直接放弃**
（`imread` 成功、`sizes` 可读，但 `postprocess` 抛
`LibRawFileUnsupportedError: Unsupported file format or not RAW file`，
`extract_thumb` 抛 `LibRawOutOfOrderCallError`）。实测这两个文件的 TIFF 头是：

    SubIFD[0] 5464×8192  SamplesPerPixel=3  BitsPerSample=16
    PhotometricInterpretation=34892 (LinearRaw)   Compression=52546 (**JPEG XL**)
    TileWidth×TileLength=400×432，266 个 tile，每个 tile 是一个独立的 JXL 文件
    LinearizationTable = 65536 项（**必须过表**，否则暗部/中间调整体偏亮 0.14 编码）

`52546` 是 DNG 1.7 新增的 **JPEG XL** 压缩码（规范原文：「DNG Version 1.7.0.0 adds
support for JPEG XL compression … Value = 52546」）。LibRaw 0.22.1 不认识它，所以
不是"文件坏了"，而是**压缩方式超出了唯一解码器的能力**。

本模块做什么
------------
1. 按 TIFF/IFD 结构直接读 `LinearRaw`：支持 strips / tiles、无压缩 / Deflate /
   PackBits，以及 **JPEG XL tile**（用 `imagecodecs`，没有就退 `pillow-jxl-plugin`，
   两个都没有就报一条能照做的中文错误）；
2. **不做去马赛克、不做白平衡**（数据已经是去马赛克后的线性值，WB 已在 ACR 里烘焙）；
3. 按 `LinearizationTable` 还原线性值，按 `BlackLevel/WhiteLevel` 归一，
   按 `DefaultCropOrigin/Size` 裁剪，按 `Orientation` 摆正；
4. 判定数据所在色彩空间并给出「源 → 线性 sRGB(D65)」矩阵：
   · **优先读 JXL 码流里嵌的 ICC**（ACR 18.7 写的是 `RGB_D65_202_Per_Lin`
     = **Rec.2020 原色 + D65 + 线性 TRC**，实测把 Rec.2020→sRGB 之后与 DNG 自带
     预览的 dE 4.53，按 sRGB 直读是 5.42、按 ProPhoto 是 11.46 ⇒ 以 ICC 为准）；
   · 没有 ICC 时按 DNG 规范当**相机原生空间**（LinearRaw 的规范定义），
     用 `dng_color.dng_camera_to_srgb`；
   · 再没有就当作线性 sRGB（并在 `LinearDngInfo.source_space` 里记成 unknown）。

⚠ 与 `pipeline.linear_from_camera` 的契约：本模块返回的是**源空间**的
  `uint16 + 源→线性sRGB 矩阵`，矩阵乘与高光保色相仍由管线那一份代码做
  （分块 1:1 渲染因此与整幅预览逐像素一致）。
"""

from __future__ import annotations

import io
import os
import struct
import threading
import zlib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from ..i18n import T

# DNG / TIFF tag（只列本模块用到的）
TAG_NEW_SUBFILE_TYPE = 254
TAG_WIDTH = 256
TAG_HEIGHT = 257
TAG_BITS = 258
TAG_COMPRESSION = 259
TAG_PHOTOMETRIC = 262
TAG_ORIENTATION = 274
TAG_STRIP_OFFSETS = 273
TAG_SAMPLES = 277
TAG_ROWS_PER_STRIP = 278
TAG_STRIP_BYTES = 279
TAG_PLANAR = 284
TAG_PREDICTOR = 317
TAG_TILE_W = 322
TAG_TILE_H = 323
TAG_TILE_OFFSETS = 324
TAG_TILE_BYTES = 325
TAG_SUB_IFDS = 330
TAG_DNG_VERSION = 50706
TAG_LINEARIZATION = 50712
TAG_BLACK_REPEAT = 50713
TAG_BLACK = 50714
TAG_WHITE = 50717
TAG_CROP_ORIGIN = 50719
TAG_CROP_SIZE = 50720
TAG_AS_SHOT_NEUTRAL = 50728
TAG_AS_SHOT_WHITE_XY = 50729
TAG_ACTIVE_AREA = 50829

PHOTOMETRIC_LINEAR_RAW = 34892
PHOTOMETRIC_CFA = 32803

COMP_NONE = 1
COMP_LZW = 5
COMP_JPEG = 7
COMP_DEFLATE = 8
COMP_PACKBITS = 32773
COMP_LOSSY_JPEG = 34892
COMP_JXL = 52546

COMPRESSION_NAMES = {
    COMP_NONE: "无压缩",
    COMP_LZW: "LZW",
    COMP_JPEG: "JPEG",
    COMP_DEFLATE: "Deflate",
    COMP_PACKBITS: "PackBits",
    COMP_LOSSY_JPEG: "有损 JPEG",
    COMP_JXL: "JPEG XL",
}

#: 能解的压缩码。JPEG（7/34892）只能解 8 bit（Pillow 没有 16 bit 无损 JPEG）。
_SUPPORTED = {COMP_NONE, COMP_DEFLATE, COMP_PACKBITS, COMP_JXL, COMP_JPEG, COMP_LOSSY_JPEG}

# Bradford D50→D65 与 XYZ(D65)→sRGB。与 `pipeline.py` 同一组常数；这里**不 import
# pipeline**（pipeline 会 import 本模块，反向 import 会成环）。
_MA = np.array([[0.8951, 0.2664, -0.1614],
                [-0.7502, 1.7135, 0.0367],
                [0.0389, -0.0685, 1.0296]], dtype=np.float64)
_D50 = np.array([0.96422, 1.0, 0.82521])
_D65 = np.array([0.95047, 1.0, 1.08883])
BRADFORD_D50_TO_D65 = np.linalg.inv(_MA) @ np.diag((_MA @ _D65) / (_MA @ _D50)) @ _MA
XYZ_TO_SRGB = np.array([[3.2404542, -1.5371385, -0.4985314],
                        [-0.9692660, 1.8760108, 0.0415560],
                        [0.0556434, -0.2040259, 1.0572252]])

# 已知原色在 **ICC PCS（D50）** 下的 RGB→XYZ 矩阵（**列 = R/G/B 原色**，与 ICC tag
# 的 rXYZ/gXYZ/bXYZ 同序）。只用于把判定结果说清楚（`_classify`）与无 ICC 时的兜底，
# 不参与 ICC 路径的换算。
_KNOWN_SPACES = {
    "sRGB": np.array([[0.4360747, 0.3850649, 0.1430804],
                      [0.2225045, 0.7168786, 0.0606169],
                      [0.0139322, 0.0971045, 0.7141733]]),
    "Rec.2020": np.array([[0.6734619, 0.1656647, 0.1251068],
                          [0.2790375, 0.6753387, 0.0456238],
                          [-0.0019379, 0.0299835, 0.7971649]]),
    "Adobe RGB": np.array([[0.6097559, 0.2052401, 0.1492240],
                           [0.3111242, 0.6256560, 0.0632192],
                           [0.0194811, 0.0608900, 0.7448382]]),
    "Display P3": np.array([[0.5151188, 0.2919771, 0.1571035],
                            [0.2411893, 0.6922438, 0.0665690],
                            [-0.0010494, 0.0418837, 0.7845292]]),
    "ProPhoto": np.array([[0.7976749, 0.1351917, 0.0313534],
                          [0.2880402, 0.7118741, 0.0000857],
                          [0.0, 0.0, 0.8252100]]),
}


class LinearDngError(RuntimeError):
    """线性 DNG 解不出来。消息**已经是给人看的中文**（调用方直接显示）。"""


@dataclass(frozen=True)
class LinearDngInfo:
    """一个线性 DNG 的头部事实（全部来自 TIFF tag / JXL ICC，不是猜的）。"""

    path: str
    width: int
    height: int
    samples: int
    bits: int
    compression: int
    photometric: int
    planar: int
    tiled: bool
    tile_width: int
    tile_height: int
    orientation: int
    black: tuple[float, ...]
    white: float
    crop: tuple[int, int, int, int]      # (x, y, w, h)
    has_linearization: bool
    icc: bytes | None
    source_space: str                    # "sRGB"/"Rec.2020"/"camera"/"unknown"…
    rgb_to_xyz_d50: tuple[tuple[float, ...], ...] | None

    @property
    def is_jxl(self) -> bool:
        return self.compression == COMP_JXL

    @property
    def compression_name(self) -> str:
        return _compression_label(self.compression)


def _compression_label(code: int) -> str:
    """压缩码 → 给人看的名字（`T()`：英文模式下也要能读）。"""
    name = COMPRESSION_NAMES.get(code)
    return T(name) if name else T("未知压缩码 {0}").format(code)


# --------------------------------------------------------------------------- #
# TIFF 读取
# --------------------------------------------------------------------------- #
_DTYPES = {1: "u1", 3: "u2", 4: "u4", 6: "i1", 8: "i2", 9: "i4", 11: "f4", 12: "f8"}


def _values(tiff, typ: int, cnt: int, field: bytes) -> np.ndarray:
    """按类型取数组（不做 Python 逐项转换 —— LinearizationTable 有 65536 项）。"""
    if typ in (5, 10):  # RATIONAL / SRATIONAL
        code = "u4" if typ == 5 else "i4"
        size = 8 * cnt
        raw = field[:size] if size <= 4 else tiff._read(
            struct.unpack(tiff.end + "I", field)[0], size)
        flat = np.frombuffer(raw, dtype=np.dtype(tiff.end + code))
        num = flat[0::2].astype(np.float64)
        den = flat[1::2].astype(np.float64)
        return np.where(den != 0, num / np.where(den != 0, den, 1.0), 0.0)
    dtype = np.dtype(tiff.end + _DTYPES.get(typ, "u1"))
    size = dtype.itemsize * cnt
    raw = field[:size] if size <= 4 else tiff._read(
        struct.unpack(tiff.end + "I", field)[0], size)
    return np.frombuffer(raw, dtype=dtype)


def _entry(tiff, entries: list, tag: int):
    for item in entries:
        if item[0] == tag:
            return item
    return None


def _scalar(tiff, entries, tag, default=None):
    e = _entry(tiff, entries, tag)
    if e is None:
        return default
    vals = _values(tiff, e[1], e[2], e[3])
    return vals[0] if vals.size else default


def _array(tiff, entries, tag):
    e = _entry(tiff, entries, tag)
    return None if e is None else _values(tiff, e[1], e[2], e[3])


def _ifd_offsets(tiff, entries) -> list[int]:
    subs = _array(tiff, entries, TAG_SUB_IFDS)
    return [int(v) for v in (subs if subs is not None else [])]


def _open_linear_ifd(path: Path):
    """返回 `(tiff, entries, fh)`：主图 IFD（LinearRaw + 3 通道 + NewSubfileType=0）。

    不是线性 DNG（例如 CFA 的 DJI DNG、或普通 CR3）返回 `None`。
    """
    from .dng_color import _Tiff

    fh = open(path, "rb")
    try:
        tiff = _Tiff(fh)
    except Exception:  # noqa: BLE001 —— 不是 TIFF 就当"不是线性 DNG"
        fh.close()
        return None
    offsets = [tiff.ifd0]
    try:
        entries0, _ = tiff.ifd(tiff.ifd0)
        offsets += _ifd_offsets(tiff, entries0)
    except Exception:  # noqa: BLE001
        fh.close()
        return None

    best = None
    for off in offsets:
        try:
            entries, _ = tiff.ifd(off)
        except Exception:  # noqa: BLE001
            continue
        photometric = int(_scalar(tiff, entries, TAG_PHOTOMETRIC, -1))
        samples = int(_scalar(tiff, entries, TAG_SAMPLES, 1))
        subtype = int(_scalar(tiff, entries, TAG_NEW_SUBFILE_TYPE, 0))
        if photometric != PHOTOMETRIC_LINEAR_RAW or samples < 3:
            continue
        w = int(_scalar(tiff, entries, TAG_WIDTH, 0))
        h = int(_scalar(tiff, entries, TAG_HEIGHT, 0))
        key = (subtype != 0, -(w * h))      # NewSubfileType=0 优先，其次面积最大
        if best is None or key < best[0]:
            best = (key, entries)
    if best is None:
        fh.close()
        return None
    return tiff, best[1], fh


# --------------------------------------------------------------------------- #
# JPEG XL：tile 解码 + ICC
# --------------------------------------------------------------------------- #
def _jxl_decode_tile(data: bytes, *, want_icc: bool = False):
    """解一个 JXL tile。返回 `(uint16 HxWx3, icc 或 None)`。

    16 bit 走 `imagecodecs`（libjxl，真 16 位）；没有它才退 `pillow-jxl-plugin`
    （Pillow 没有 RGB16 模式，插件会把 16 位**截成 8 位** —— 只能当降级）。

    ⚠ 两种解码器都**可能**失败（文件损坏 / 截断）。先试 imagecodecs，失败再试
      pillow-jxl，两个都不行才报错 —— 但报错要说清是"没有解码器"还是"数据坏了"，
      否则用户会照着错误提示去装一个已经装好的包。
    """
    icc = None
    if want_icc:
        try:
            from pillow_jxl import Decoder

            _jpeg, _info, _raw, icc, _boxes = Decoder(num_threads=1)(data)
        except Exception:  # noqa: BLE001 —— 拿不到 ICC 不是致命错误
            icc = None

    have_decoder = False
    last_error: BaseException | None = None
    try:
        import imagecodecs

        have_decoder = True
        arr = imagecodecs.jpegxl_decode(data)
        if arr.dtype == np.uint8:
            arr = arr.astype(np.uint16) * 257
        return np.ascontiguousarray(arr.astype(np.uint16, copy=False)), icc
    except ImportError:
        pass
    except Exception as exc:  # noqa: BLE001 —— 换 pillow-jxl 再试
        last_error = exc

    try:
        from PIL import Image
        import pillow_jxl  # noqa: F401  （注册插件）

        have_decoder = True
        with Image.open(io.BytesIO(data)) as im:
            arr = np.asarray(im.convert("RGB"), dtype=np.uint8)
        return np.ascontiguousarray(arr.astype(np.uint16) * 257), icc
    except ImportError:
        pass
    except Exception as exc:  # noqa: BLE001
        last_error = exc

    if not have_decoder:
        raise LinearDngError(T(
            "这张 DNG 用 JPEG XL 压缩（Compression=52546），但当前环境没有 JXL 解码器。"
            "请执行 pip install imagecodecs（推荐）或 pip install pillow-jxl-plugin，"
            "或在 ACR 里把 DNG 压缩方式改成「无压缩 / Deflate」后重新导出。"
        ))
    raise LinearDngError(T(
        "这张 DNG 的 JPEG XL 数据解不开（{0}）。请在 ACR 里把压缩方式改成"
        "「无压缩 / Deflate」重新导出。"
    ).format(last_error)) from last_error


def _icc_matrix(icc: bytes):
    """从 ICC 求 `(RGB→XYZ(D50) 矩阵, 描述, 线性化函数)`。

    `线性化函数` 是 `callable(x)->x`：ICC 的 TRC 描述"设备值 → 线性"，数据就是按它
    编码的，所以**正向**作用即可（不是求逆）。
    """
    if not icc or len(icc) < 132:
        return None
    try:
        count = struct.unpack_from(">I", icc, 128)[0]
        tags: dict[bytes, tuple[int, int]] = {}
        for i in range(min(count, 256)):
            sig, off, size = struct.unpack_from(">4sII", icc, 132 + 12 * i)
            tags[sig] = (off, size)

        def xyz(sig: bytes):
            if sig not in tags:
                return None
            off, _size = tags[sig]
            if icc[off:off + 4] != b"XYZ ":
                return None
            return [struct.unpack_from(">i", icc, off + 8 + 4 * k)[0] / 65536.0
                    for k in range(3)]

        r, g, b = xyz(b"rXYZ"), xyz(b"gXYZ"), xyz(b"bXYZ")
        if r is None or g is None or b is None:
            return None
        matrix = np.array([r, g, b], dtype=np.float64).T

        def trc(sig: bytes):
            if sig not in tags:
                return None
            off, _size = tags[sig]
            kind = icc[off:off + 4]
            if kind == b"curv":
                n = struct.unpack_from(">I", icc, off + 8)[0]
                if n == 0:
                    return lambda x: np.clip(x, 0.0, None)
                if n == 1:
                    gamma = struct.unpack_from(">H", icc, off + 12)[0] / 256.0
                    return lambda x: np.power(np.clip(x, 0.0, None), gamma)
                table = np.frombuffer(icc, dtype=">u2", count=n, offset=off + 12) / 65535.0
                grid = np.linspace(0.0, 1.0, n)
                return lambda x: np.interp(np.clip(x, 0.0, 1.0), grid, table)
            if kind == b"para":
                func = struct.unpack_from(">H", icc, off + 8)[0]
                nparams = {0: 1, 1: 3, 2: 4, 3: 5, 4: 7}.get(func, 0)
                # ⚠ 只能按 func 读对应个数：func=3 只有 5 个参数，硬读 7 个会越过
                #   536 字节的 profile 末尾抛 struct.error（实测把整个 ICC 判成"没有"）。
                params = [struct.unpack_from(">i", icc, off + 12 + 4 * k)[0] / 65536.0
                          for k in range(nparams)]
                if func == 0:
                    gamma = params[0]
                    return lambda x: np.power(np.clip(x, 0.0, None), gamma)
                if func == 3:  # sRGB 型：Y=(aX+b)^g (X>=d)，Y=cX (X<d)
                    _g, a, b, c, d = params[:5]
                    return lambda x: np.where(
                        x >= d,
                        np.power(np.clip(a * x + b, 0.0, None), _g),
                        x / c if c else x)
                return None
            return None

        funcs = [trc(b"rTRC"), trc(b"gTRC"), trc(b"bTRC")]
        if any(f is None for f in funcs):
            same = (funcs[0] is not None and funcs[1] is funcs[0] and funcs[2] is funcs[0])
            if not same:
                return None

        def linearize(rgb: np.ndarray) -> np.ndarray:
            out = np.empty_like(rgb)
            for ch in range(3):
                out[..., ch] = funcs[ch](rgb[..., ch])
            return out

        # 描述（只用于报告）
        desc = ""
        if b"desc" in tags:
            off, size = tags[b"desc"]
            if icc[off:off + 4] == b"desc":
                n = struct.unpack_from(">I", icc, off + 8)[0]
                desc = icc[off + 12:off + 12 + max(0, n - 1)].decode("latin-1", "replace")
            elif icc[off:off + 4] == b"mluc":
                try:
                    n = struct.unpack_from(">I", icc, off + 8)[0]
                    rec = struct.unpack_from(">II", icc, off + 16)
                    ln, pos = rec
                    desc = icc[off + pos:off + pos + ln].decode("utf-16-be", "replace")
                except Exception:  # noqa: BLE001
                    desc = ""
        return matrix, desc, linearize
    except Exception:  # noqa: BLE001 —— 坏 ICC 就当没有
        return None


def _classify(matrix: np.ndarray) -> str:
    best, name = 1e9, "unknown"
    for label, ref in _KNOWN_SPACES.items():
        err = float(np.max(np.abs(matrix - ref)))
        if err < best:
            best, name = err, label
    return name if best < 0.02 else "unknown"


# --------------------------------------------------------------------------- #
# 主入口
# --------------------------------------------------------------------------- #
def is_rendered_linear_dng(path: str | Path) -> bool:
    """「渲染线性 DNG」的签名 —— 这种文件**必须**走本模块，不能交给 LibRaw。

    判据（三条同时成立）：
      · 主图是 `LinearRaw` 三通道（已去马赛克）；
      · 有 `LinearizationTable`（数据不是直接线性，要先过表）；
      · **没有** `AsShotNeutral`（白平衡已烘焙进数据，AsShotWhiteXY 只记录白点）。

    为什么这很重要：ACR 的渲染 DNG 数据在 **Rec.2020**（由码流里的 ICC 指定），
    而 TIFF tag 里的 `ColorMatrix1` 仍描述**原相机**。LibRaw 若能打开这种文件，
    会按"相机原生空间"去套那个矩阵 ⇒ 颜色必错。实测这两个 JXL 文件 LibRaw 直接
    放弃，所以走不到这条分支；但用户一旦改成"无压缩"重新导出，LibRaw 可能就
    能打开了 —— 那时必须由我们把关，否则又回到"颜色不对"。
    """
    opened = _open_linear_ifd(Path(path))
    if opened is None:
        return False
    tiff, entries, fh = opened
    try:
        return (_entry(tiff, entries, TAG_LINEARIZATION) is not None
                and _entry(tiff, entries, TAG_AS_SHOT_NEUTRAL) is None)
    finally:
        fh.close()


def inspect(path: str | Path) -> LinearDngInfo | None:
    """读头部。**不是线性 DNG 返回 None**（CFA 的 DNG / 普通 RAW 都走 rawpy）。"""
    p = Path(path)
    opened = _open_linear_ifd(p)
    if opened is None:
        return None
    tiff, entries, fh = opened
    try:
        width = int(_scalar(tiff, entries, TAG_WIDTH, 0))
        height = int(_scalar(tiff, entries, TAG_HEIGHT, 0))
        samples = int(_scalar(tiff, entries, TAG_SAMPLES, 3))
        bits = int(_scalar(tiff, entries, TAG_BITS, 16))
        compression = int(_scalar(tiff, entries, TAG_COMPRESSION, 1))
        photometric = int(_scalar(tiff, entries, TAG_PHOTOMETRIC, PHOTOMETRIC_LINEAR_RAW))
        planar = int(_scalar(tiff, entries, TAG_PLANAR, 1))
        orientation = int(_scalar(tiff, entries, TAG_ORIENTATION, 1))
        tiled = _entry(tiff, entries, TAG_TILE_OFFSETS) is not None
        tile_w = int(_scalar(tiff, entries, TAG_TILE_W, 0))
        tile_h = int(_scalar(tiff, entries, TAG_TILE_H, 0))

        black_raw = _array(tiff, entries, TAG_BLACK)
        white = float(_scalar(tiff, entries, TAG_WHITE, (1 << bits) - 1))
        black = tuple(float(v) for v in (black_raw if black_raw is not None else [0.0]))
        if len(black) == 1 and samples > 1:
            black = tuple(black * samples)
        if len(black) > samples:
            black = black[:samples]
        while len(black) < samples:
            black = black + (black[-1] if black else 0.0,)

        origin = _array(tiff, entries, TAG_CROP_ORIGIN)
        size = _array(tiff, entries, TAG_CROP_SIZE)
        crop = (int(origin[0]) if origin is not None else 0,
                int(origin[1]) if origin is not None else 0,
                int(size[0]) if size is not None else width,
                int(size[1]) if size is not None else height)

        icc = None
        if compression == COMP_JXL:
            offs = _array(tiff, entries, TAG_TILE_OFFSETS)
            cnts = _array(tiff, entries, TAG_TILE_BYTES)
            if offs is not None and cnts is not None and len(offs):
                try:
                    icc = _jxl_decode_tile(
                        tiff._read(int(offs[0]), int(cnts[0])), want_icc=True)[1]
                except LinearDngError:
                    icc = None      # 没有解码器：留着让 decode_native 报那条"装什么包"的错误

        rgb_to_xyz = None
        source_space = "unknown"
        parsed = _icc_matrix(icc) if icc else None
        if parsed is not None:
            matrix, desc, _lin = parsed
            rgb_to_xyz = matrix
            source_space = _classify(matrix)
            if source_space == "unknown" and "202" in desc:
                # 描述是 `RGB_D65_202_Per_Lin`（Adobe 对 Rec.2020 的命名）
                source_space = "Rec.2020"
        elif _entry(tiff, entries, TAG_AS_SHOT_NEUTRAL) is not None:
            source_space = "camera"
        else:
            # 没有 ICC 的「渲染 DNG」：ACR 的 JXL 文件带 LinearizationTable 且没有
            # AsShotNeutral（WB 已烘焙），实测数据是线性 Rec.2020（见模块头）。
            # ⚠ 这是**推测定案**：手上只有 JXL 样本，无法验证无压缩导出的同款设置。
            source_space = "Rec.2020" if _entry(tiff, entries, TAG_LINEARIZATION) else "sRGB"
            rgb_to_xyz = _KNOWN_SPACES.get(source_space)

        return LinearDngInfo(
            path=str(p), width=width, height=height, samples=samples, bits=bits,
            compression=compression, photometric=photometric, planar=planar,
            tiled=tiled, tile_width=tile_w, tile_height=tile_h, orientation=orientation,
            black=black, white=white, crop=crop,
            has_linearization=_entry(tiff, entries, TAG_LINEARIZATION) is not None,
            icc=icc, source_space=source_space,
            rgb_to_xyz_d50=None if rgb_to_xyz is None
            else tuple(tuple(float(v) for v in row) for row in np.asarray(rgb_to_xyz)),
        )
    finally:
        fh.close()


def source_to_srgb_matrix(info: LinearDngInfo) -> np.ndarray:
    """源空间 → 线性 sRGB(D65) 的 3×3。

    相机原生空间这一路交给 `dng_color`（按 DNG 规范插值 ColorMatrix1/2 +
    AsShotNeutral）；它解析失败才退到"数据已经是线性 sRGB"。
    """
    if info.source_space == "camera":
        try:
            from .dng_color import dng_camera_to_srgb

            spec = dng_camera_to_srgb(info.path)
            if spec is not None:
                arr = np.asarray(spec, dtype=np.float64)
                if arr.shape == (3, 3) and np.all(np.isfinite(arr)) and abs(np.linalg.det(arr)) > 1e-9:
                    return arr
        except Exception:  # noqa: BLE001 —— 解析失败不该让本来能开的文件打不开
            pass
        return np.eye(3)
    if info.rgb_to_xyz_d50 is None:
        return np.eye(3)
    m = np.asarray(info.rgb_to_xyz_d50, dtype=np.float64)
    out = XYZ_TO_SRGB @ BRADFORD_D50_TO_D65 @ m
    if not np.all(np.isfinite(out)) or abs(np.linalg.det(out)) < 1e-9:
        return np.eye(3)
    return out


def _decompress(compression: int, blob: bytes, expected: int) -> bytes:
    if compression == COMP_NONE:
        return blob
    if compression == COMP_DEFLATE:
        return zlib.decompress(blob)
    if compression == COMP_PACKBITS:
        out = bytearray()
        i = 0
        n = len(blob)
        while i < n and len(out) < expected:
            header = blob[i]
            i += 1
            if header < 128:
                count = header + 1
                out += blob[i:i + count]
                i += count
            elif header > 128:
                count = 257 - header
                out += bytes([blob[i]]) * count
                i += 1
            # header == 128: no-op
        return bytes(out[:expected])
    raise LinearDngError(T(
        "这张 DNG 的压缩方式（{0}）不在支持列表里。请在 ACR 里把压缩方式改成"
        "「无压缩 / Deflate」重新导出。"
    ).format(_compression_label(compression)))


def _unpredict(arr: np.ndarray, samples: int, predictor: int) -> np.ndarray:
    """还原 TIFF 水平差分预测（Predictor=2）。arr 已 reshape 成 (rows, width, spp)。"""
    if predictor != 2:
        return arr
    # uint16 的累加**按模 65536** 回绕，正是 TIFF predictor 的定义。
    return np.add.accumulate(arr, axis=1, dtype=arr.dtype)


def _decode_blocks(tiff, entries, info: LinearDngInfo) -> np.ndarray:
    """把 strips/tiles 解成 `(H, W, samples)` 的 uint16（未过 LUT/黑白电平）。"""
    width, height, samples = info.width, info.height, info.samples
    bps_bytes = 1 if info.bits <= 8 else 2
    if info.planar != 1:
        raise LinearDngError(T(
            "这张线性 DNG 用的是分离平面（PlanarConfiguration=2），当前不支持；"
            "请在 ACR 里重新导出。"
        ))

    canvas = np.zeros((height, width, samples), dtype=np.uint16)
    predictor = int(_scalar(tiff, entries, 317, 1) or 1)

    if info.tiled:
        offs = _array(tiff, entries, TAG_TILE_OFFSETS)
        cnts = _array(tiff, entries, TAG_TILE_BYTES)
        tw, th = info.tile_width, info.tile_height
        if offs is None or cnts is None or tw <= 0 or th <= 0:
            raise LinearDngError(T("线性 DNG 的 tile 结构不完整（缺 TileOffsets/ByteCounts）。"))
        cols = (width + tw - 1) // tw
        if info.compression == COMP_JXL:
            # JXL 是**每个 tile 一个独立码流**：266 个 400×432（实测 16 ms/个）。
            # libjxl 在解码时会放 GIL，多线程实测 4.2 s → 0.74 s（8 线程）。
            # 各 tile 写入 canvas 的不相交区域，numpy 层面是安全的。
            # ⚠ 文件句柄**不是**线程安全的（seek+read 会被别的线程插进来，
            #   实测表现为 "not a JPEG XL codestream"）⇒ 读字节这一小段加锁。
            read_lock = threading.Lock()

            def read_block(off: int, cnt: int) -> bytes:
                with read_lock:
                    return tiff._read(off, cnt)

            def work(i: int) -> None:
                off, cnt = int(offs[i]), int(cnts[i])
                tile = _jxl_decode_tile(read_block(off, cnt))[0]
                row, col = divmod(i, cols)
                th_eff = min(th, height - row * th)
                tw_eff = min(tw, width - col * tw)
                canvas[row * th:row * th + th_eff, col * tw:col * tw + tw_eff] = \
                    tile[:th_eff, :tw_eff]

            workers = min(8, max(1, (os.cpu_count() or 4)))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                list(pool.map(work, range(len(offs))))
            return canvas
        for i, (off, cnt) in enumerate(zip(offs, cnts)):
            blob = tiff._read(int(off), int(cnt))
            row, col = divmod(i, cols)
            if info.compression in (COMP_JPEG, COMP_LOSSY_JPEG):
                tile = _decode_jpeg_block(blob)
                th_eff = min(th, height - row * th)
                tw_eff = min(tw, width - col * tw)
                canvas[row * th:row * th + th_eff, col * tw:col * tw + tw_eff] = tile[:th_eff, :tw_eff]
                continue
            raw = _decompress(info.compression, blob, th * tw * samples * bps_bytes)
            tile = _bytes_to_array(raw, tw, th, samples, info.bits, tiff.end)
            tile = _unpredict(tile, samples, predictor)
            th_eff = min(th, height - row * th)
            tw_eff = min(tw, width - col * tw)
            canvas[row * th:row * th + th_eff, col * tw:col * tw + tw_eff] = tile[:th_eff, :tw_eff]
        return canvas

    offs = _array(tiff, entries, TAG_STRIP_OFFSETS)
    cnts = _array(tiff, entries, TAG_STRIP_BYTES)
    rows_per = int(_scalar(tiff, entries, TAG_ROWS_PER_STRIP, height) or height)
    if offs is None or cnts is None:
        raise LinearDngError(T("线性 DNG 缺 StripOffsets/StripByteCounts，读不出像素。"))
    for i, (off, cnt) in enumerate(zip(offs, cnts)):
        y0 = i * rows_per
        rows = min(rows_per, height - y0)
        if rows <= 0:
            break
        blob = tiff._read(int(off), int(cnt))
        if info.compression in (COMP_JPEG, COMP_LOSSY_JPEG):
            canvas[y0:y0 + rows] = _decode_jpeg_block(blob)[:rows, :width]
            continue
        raw = _decompress(info.compression, blob, rows * width * samples * bps_bytes)
        strip = _bytes_to_array(raw, width, rows, samples, info.bits, tiff.end)
        strip = _unpredict(strip, samples, predictor)
        canvas[y0:y0 + rows] = strip
    return canvas


def _bytes_to_array(raw: bytes, width: int, height: int, samples: int,
                     bits: int, endian: str) -> np.ndarray:
    if bits <= 8:
        arr = np.frombuffer(raw, dtype=np.uint8)[: width * height * samples]
        return arr.reshape(height, width, samples).astype(np.uint16) * 257
    dt = np.dtype(endian + "u2")
    arr = np.frombuffer(raw, dtype=dt)[: width * height * samples]
    if endian == ">":
        arr = arr.astype(np.uint16)
    return np.ascontiguousarray(arr.reshape(height, width, samples)).astype(np.uint16, copy=False)


def _decode_jpeg_block(blob: bytes) -> np.ndarray:
    from PIL import Image

    with Image.open(io.BytesIO(blob)) as im:
        arr = np.asarray(im.convert("RGB"), dtype=np.uint8)
    if arr.ndim != 3:
        raise LinearDngError(T("线性 DNG 的 JPEG 分块不是 3 通道，无法解码。"))
    return arr.astype(np.uint16) * 257


def _apply_orientation(arr: np.ndarray, orientation: int) -> np.ndarray:
    if orientation == 2:
        return arr[:, ::-1]
    if orientation == 3:
        return arr[::-1, ::-1]
    if orientation == 4:
        return arr[::-1]
    if orientation == 5:
        return np.swapaxes(arr, 0, 1)
    if orientation == 6:
        return np.rot90(arr, k=3)
    if orientation == 7:
        return np.swapaxes(arr[::-1, ::-1], 0, 1)
    if orientation == 8:
        return np.rot90(arr, k=1)
    return arr


def decode_native(path: str | Path, *, info: LinearDngInfo | None = None
                  ) -> tuple[np.ndarray, np.ndarray]:
    """全分辨率线性 DNG → `(uint16 H×W×3 源空间线性值, 源→线性 sRGB 矩阵)`。

    `uint16` 里装的是**已经过 LinearizationTable / 黑白电平归一**的线性值
    （65535 = 白），所以调用方可以直接套 `pipeline.linear_from_camera`。
    """
    p = Path(path)
    info = info or inspect(p)
    if info is None:
        raise LinearDngError(T("这张文件不是线性 DNG（主图不是 LinearRaw 三通道）。"))
    if info.compression not in _SUPPORTED:
        raise LinearDngError(T(
            "这张 DNG 的压缩方式是「{0}」，LibRaw 与内置解码器都读不了。"
            "请在 ACR 的「转换为 DNG」里把压缩方式改成「无压缩」或「Deflate」重新导出。"
        ).format(info.compression_name))

    opened = _open_linear_ifd(p)
    if opened is None:
        raise LinearDngError(T("这张文件的主图 IFD 读不出来（文件可能被截断）。"))
    tiff, entries, fh = opened
    try:
        canvas = _decode_blocks(tiff, entries, info)
        lut = _array(tiff, entries, TAG_LINEARIZATION)
        if lut is not None and lut.size >= 2:
            table = np.asarray(lut[:65536], dtype=np.uint16)
            if table.size < 65536:                 # 少数文件给 4096/16384 项
                table = np.interp(np.linspace(0, 1, 65536),
                                  np.linspace(0, 1, table.size),
                                  table.astype(np.float64) / 65535.0)
                table = np.clip(table * 65535.0 + 0.5, 0, 65535).astype(np.uint16)
            canvas = np.ascontiguousarray(table[canvas])
    finally:
        fh.close()

    # 黑白电平归一（ACR 的渲染 DNG：black=0 / white=65535，是恒等）
    for ch in range(canvas.shape[2]):
        b = info.black[ch] if ch < len(info.black) else 0.0
        scale = 65535.0 / max(1e-9, info.white - b)
        if b != 0.0 or info.white != 65535.0:
            plane = (canvas[..., ch].astype(np.float32) - np.float32(b)) * np.float32(scale)
            canvas[..., ch] = np.clip(plane + 0.5, 0, 65535).astype(np.uint16)

    # DefaultCrop
    x, y, cw, chh = info.crop
    if (x, y, cw, chh) != (0, 0, info.width, info.height):
        canvas = canvas[y:y + chh, x:x + cw]

    canvas = _apply_orientation(canvas, info.orientation)
    return np.ascontiguousarray(canvas), source_to_srgb_matrix(info)


def embedded_jpeg(path: str | Path) -> bytes | None:
    """从 DNG 里抠出**嵌入 JPEG 预览**的字节（LibRaw 打不开时的参考图后备）。

    ACR 的渲染 DNG 只在 IFD0 放一张 171×256 的 JPEG（`Compression=7`）。虽然小，
    但它是文件里唯一带相机/ACR 观感的参照 —— 比"没有参考"好。
    """
    p = Path(path)
    try:
        from .dng_color import _Tiff

        with open(p, "rb") as fh:
            tiff = _Tiff(fh)
            offsets = [tiff.ifd0]
            entries0, _ = tiff.ifd(tiff.ifd0)
            offsets += _ifd_offsets(tiff, entries0)
            for off in offsets:
                try:
                    entries, _ = tiff.ifd(off)
                except Exception:  # noqa: BLE001
                    continue
                comp = int(_scalar(tiff, entries, TAG_COMPRESSION, 1))
                if comp not in (COMP_JPEG, 6):
                    continue
                so = _array(tiff, entries, TAG_STRIP_OFFSETS)
                sc = _array(tiff, entries, TAG_STRIP_BYTES)
                if so is None or sc is None or not len(so):
                    continue
                blob = b"".join(tiff._read(int(o), int(c)) for o, c in zip(so, sc))
                if blob[:2] == b"\xff\xd8":
                    return blob
    except Exception:  # noqa: BLE001 —— 抠不到就返回 None，由调用方点名
        return None
    return None


__all__ = [
    "BRADFORD_D50_TO_D65", "COMPRESSION_NAMES", "LinearDngError", "LinearDngInfo",
    "XYZ_TO_SRGB", "decode_native", "embedded_jpeg", "inspect",
    "is_rendered_linear_dng", "source_to_srgb_matrix",
]
