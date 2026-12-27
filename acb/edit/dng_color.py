# -*- coding: utf-8 -*-
"""按 DNG 规范解析「相机原生 RGB → 线性 sRGB(D65)」的 3×3 矩阵。

为什么需要这个模块
------------------
`rawpy` 对 DNG 只暴露 `rawpy.color_matrix`（= LibRaw 的 `cmatrix`）与全零的
`rgb_xyz_matrix`，而 `cmatrix` 是**单一归一化**的成品矩阵，**不随拍摄光源变化**。
实测（2026-10-18，两张 DJI DNG，`ColorMatrix1/2` 完全相同）：

    #0040  AsShotNeutral=[0.4220, 1, 0.6336]  dE76 11.96  dhue  +3.1°
    #0027  AsShotNeutral=[0.4686, 1, 0.5622]  dE76 16.60  dhue +24.2°

#0027 的 as-shot 白点落在 CM1(Standard A) 与 CM2(D65) **之间**，LibRaw 的单一
cmatrix 表达不了这个插值 ⇒ 色相整体偏 +24°。本模块直接从 DNG 的 TIFF/IFD 读
`ColorMatrix1/2` + `CalibrationIlluminant1/2` + `AsShotNeutral`（以及可选的
`AnalogBalance` / `CameraCalibration1/2` / `ForwardMatrix1/2`），按 DNG 规范插值。

算法出处（**不是凭印象**）
-----------------------
* Adobe DNG SDK 1.4 `source/dng_color_spec.cpp`：
  `dng_color_spec::FindXYZtoCamera()`（插值系数 g）、`dng_color_spec::SetWhiteXY()`
  （`fCameraWhite`、`fPCStoCamera`、`fCameraToPCS`）、`dng_color_spec::NeutralToXY()`
  （由 AsShotNeutral 反解白点的定点迭代）。
  <https://github.com/aizvorski/dng_sdk/blob/master/source/dng_color_spec.cpp>
* 同 SDK `source/dng_camera_profile.cpp`：`IlluminantToTemperature()`
  （**A=2850K、D65=6500K**，不是 2856/6504）、`NormalizeColorMatrix()`、
  `NormalizeForwardMatrix()`（FM @ [1,1,1] 强制等于 PCS(D50) 白点）。
* 同 SDK `source/dng_temperature.cpp`：`dng_temperature::Set_xy_coord()`
  （Wyszecki & Stiles 2nd ed. p.228 的 Robertson 表，31 行，本模块原样移植）。
* DNG 规范 1.4 第 6 章 “Mapping Camera Color Space to CIE XYZ Space”。

⚠ **修正一处常见误传**：CM1/CM2 的插值**不是**「相机白点倒数空间」的线性插值，
而是 **mired（倒色温 1/T）空间**的线性插值：

    g = (1/T − 1/T2) / (1/T1 − 1/T2)        # g = CM1 的权重

其中 T 是 **as-shot 白点的 CCT**（Robertson 法），T1/T2 由
`CalibrationIlluminant1/2` 查表得到。依据：`dng_color_spec::FindXYZtoCamera()`。

管线约定（**本模块与 `pipeline.py` 的契约**）
------------------------------------------
输入是 `rawpy.postprocess(output_color=raw, use_camera_wb=True)` 得到的相机原生
RGB：LibRaw 的 `camera_whitebalance` 逐位等于 `1/AsShotNeutral`，所以这份输入的
**场景中性 = [1,1,1]**。因此返回矩阵的约定是：

    线性 sRGB(D65) = M @ 相机RGB(已 WB，中性=[1,1,1])      # M @ [1,1,1] ≈ [1,1,1]

模块**只读**：不写文件、不碰 GUI、不 import rawpy（几十 MB 的 RAW 只 seek 读几个
IFD，通常 < 2 ms）。
"""

from __future__ import annotations

import math
import struct
from dataclasses import dataclass
from pathlib import Path

import numpy as np

__all__ = ["DngColorSpec", "analyze_dng_color", "dng_camera_to_srgb", "read_dng_color_tags"]

# --------------------------------------------------------------------------- #
# DNG tag ids（DNG 1.4，dng_tag_codes.h）
# --------------------------------------------------------------------------- #
TAG_ANALOG_BALANCE = 50727
TAG_AS_SHOT_NEUTRAL = 50728
TAG_AS_SHOT_WHITE_XY = 50729
TAG_CALIBRATION_ILLUMINANT_1 = 50778
TAG_CALIBRATION_ILLUMINANT_2 = 50779
TAG_CAMERA_CALIBRATION_1 = 50723
TAG_CAMERA_CALIBRATION_2 = 50724
TAG_COLOR_MATRIX_1 = 50721
TAG_COLOR_MATRIX_2 = 50722
TAG_FORWARD_MATRIX_1 = 50964
TAG_FORWARD_MATRIX_2 = 50965
TAG_PROFILE_CALIBRATION_SIGNATURE = 50932
TAG_CAMERA_CALIBRATION_SIGNATURE = 50931
TAG_SUB_IFDS = 330
TAG_EXIF_IFD = 34665

# 只需要这 10 个；其余 tag（NoiseProfile 有 49 KB）一律不读。
_WANTED = frozenset(
    {
        TAG_COLOR_MATRIX_1,
        TAG_COLOR_MATRIX_2,
        TAG_CALIBRATION_ILLUMINANT_1,
        TAG_CALIBRATION_ILLUMINANT_2,
        TAG_AS_SHOT_NEUTRAL,
        TAG_AS_SHOT_WHITE_XY,
        TAG_ANALOG_BALANCE,
        TAG_CAMERA_CALIBRATION_1,
        TAG_CAMERA_CALIBRATION_2,
        TAG_FORWARD_MATRIX_1,
        TAG_FORWARD_MATRIX_2,
        TAG_CAMERA_CALIBRATION_SIGNATURE,
        TAG_PROFILE_CALIBRATION_SIGNATURE,
    }
)

# TIFF 基本类型 → 每项字节数。BigTIFF（magic 43）不支持，DNG 也没有在用。
_TYPE_SIZES = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 6: 1, 7: 1, 8: 2, 9: 4, 10: 8, 11: 4, 12: 8, 13: 4}
_STRUCT_CODES = {1: "B", 3: "H", 4: "I", 6: "b", 8: "h", 9: "i", 11: "f", 12: "d", 13: "I"}

_MAX_COUNT = 1 << 20       # 防坏文件把 count 读成天文数字
_MAX_IFDS = 32             # IFD 递归上限


# --------------------------------------------------------------------------- #
# TIFF / IFD 解析（只 seek 读需要的字节，绝不把 74 MB 的 DNG 读进内存）
# --------------------------------------------------------------------------- #
class _Tiff:
    """最小 TIFF 读取器：header + IFD 链 + 任意类型数组。"""

    def __init__(self, fh):
        self.fh = fh
        head = self._read(0, 8)
        if head[:2] == b"II":
            self.end = "<"
        elif head[:2] == b"MM":
            self.end = ">"
        else:
            raise ValueError("not a TIFF/DNG file")
        magic, self.ifd0 = struct.unpack_from(self.end + "HI", head, 2)
        if magic != 42:
            raise ValueError(f"unsupported TIFF magic {magic}")

    def _read(self, offset: int, size: int) -> bytes:
        if offset < 0 or size < 0:
            raise ValueError("negative offset/size")
        self.fh.seek(offset)
        blob = self.fh.read(size)
        if len(blob) != size:
            raise ValueError("truncated file")
        return blob

    def ifd(self, offset: int) -> tuple[list[tuple[int, int, int, bytes]], int]:
        """读一个 IFD，返回 `([(tag, type, count, 4 字节 value/offset 字段)], next_ifd)`。"""
        (count,) = struct.unpack(self.end + "H", self._read(offset, 2))
        if count > 4096:
            raise ValueError(f"implausible IFD entry count {count}")
        raw = self._read(offset + 2, count * 12 + 4)
        entries = []
        for index in range(count):
            tag, typ, cnt = struct.unpack_from(self.end + "HHI", raw, index * 12)
            entries.append((tag, typ, cnt, raw[index * 12 + 8 : index * 12 + 12]))
        (next_ifd,) = struct.unpack_from(self.end + "I", raw, count * 12)
        return entries, next_ifd

    def values(self, typ: int, cnt: int, field: bytes):
        """按 TIFF 类型解码数组。SHORT/LONG/RATIONAL/SRATIONAL 等混合类型都支持。"""
        if typ == 2:  # ASCII
            size = cnt
        else:
            size = _TYPE_SIZES.get(typ, 0) * cnt
        if size == 0 or cnt > _MAX_COUNT:
            raise ValueError(f"unsupported TIFF type {typ} / count {cnt}")
        if size <= 4:
            raw = field[:size]
        else:
            (pointer,) = struct.unpack(self.end + "I", field)
            raw = self._read(pointer, size)
        if typ == 2:
            return raw.rstrip(b"\x00").decode("latin-1")
        if typ in (5, 10):  # RATIONAL / SRATIONAL
            code = "II" if typ == 5 else "ii"
            flat = struct.unpack(self.end + code * cnt, raw)
            return [
                float(flat[2 * i]) / float(flat[2 * i + 1]) if flat[2 * i + 1] else math.inf
                for i in range(cnt)
            ]
        code = _STRUCT_CODES.get(typ)
        if code is None:
            raise ValueError(f"unsupported TIFF type {typ}")
        return list(struct.unpack(self.end + code * cnt, raw))


def _collect_entries(path: Path) -> dict[int, tuple[int, int, bytes]]:
    """收集 IFD0 / SubIFDs / ExifIFD 里的 tag（**先到先得**，IFD0 优先）。

    DNG 规范把色彩 tag 放在「描述原始数据的那个 IFD」；实测两张 DJI DNG 都在
    **IFD0**（46 个 tag 里就有 50706/50721/50722/50728/50778/50779）。这里仍然
    递归 SubIFD(330) 与 ExifIFD(34665)，因为别的机型/转换器会把 raw IFD 放到
    SubIFD 里 —— 少扫一层就会静默拿不到矩阵。
    """
    found: dict[int, tuple[int, int, bytes]] = {}
    with open(path, "rb") as fh:
        tiff = _Tiff(fh)
        seen: set[int] = set()

        def walk(offset: int, depth: int) -> None:
            if depth > 3 or len(seen) >= _MAX_IFDS or offset == 0 or offset in seen:
                return
            seen.add(offset)
            entries, next_ifd = tiff.ifd(offset)
            for tag, typ, cnt, field in entries:
                if tag in _WANTED and tag not in found:
                    found[tag] = (typ, cnt, field)
            for tag, typ, cnt, field in entries:
                if tag in (TAG_SUB_IFDS, TAG_EXIF_IFD):
                    try:
                        subs = tiff.values(typ, cnt, field)
                    except Exception:  # noqa: BLE001 —— 坏指针不该让整次解析失败
                        continue
                    for sub in subs:
                        walk(int(sub), depth + 1)
            walk(next_ifd, depth + 1)

        walk(tiff.ifd0, 0)
    return found


def read_dng_color_tags(path: str | Path) -> dict[str, list[float] | str]:
    """把本模块关心的 tag 原样读出来（给探针/排查用；解析失败返回 `{}`）。

    `AnalogBalance` / `CameraCalibration*` / `ForwardMatrix*` / `AsShotWhiteXY`
    在两张 DJI DNG 里都**不存在**，所以缺 tag 是正常情况、不是错误。
    """
    names = {
        TAG_COLOR_MATRIX_1: "ColorMatrix1",
        TAG_COLOR_MATRIX_2: "ColorMatrix2",
        TAG_CALIBRATION_ILLUMINANT_1: "CalibrationIlluminant1",
        TAG_CALIBRATION_ILLUMINANT_2: "CalibrationIlluminant2",
        TAG_ANALOG_BALANCE: "AnalogBalance",
        TAG_CAMERA_CALIBRATION_1: "CameraCalibration1",
        TAG_CAMERA_CALIBRATION_2: "CameraCalibration2",
        TAG_AS_SHOT_NEUTRAL: "AsShotNeutral",
        TAG_AS_SHOT_WHITE_XY: "AsShotWhiteXY",
        TAG_FORWARD_MATRIX_1: "ForwardMatrix1",
        TAG_FORWARD_MATRIX_2: "ForwardMatrix2",
    }
    try:
        entries = _collect_entries(Path(path))
        # 二次打开只为解码（_collect_entries 已经关掉了文件句柄）
        with open(path, "rb") as fh:
            tiff = _Tiff(fh)
            out: dict[str, list[float] | str] = {}
            for tag, (typ, cnt, field) in entries.items():
                name = names.get(tag)
                if name is None:
                    continue
                try:
                    value = tiff.values(typ, cnt, field)
                except Exception:  # noqa: BLE001
                    continue
                out[name] = value
        return out
    except Exception:  # noqa: BLE001 —— 排查工具，坏了就返回空
        return {}


# --------------------------------------------------------------------------- #
# 色彩科学常数（与 DNG SDK 对齐）
# --------------------------------------------------------------------------- #
# dng_xy_coord::D50_xy_coord() = (0.3457, 0.3585)；PCS 白点 = 该 xy 的 XYZ（Y=1）。
_PCS_XY = (0.3457, 0.3585)

# dng_color_spec.cpp::MapWhiteMatrix() 用的线性化 Bradford。
_BRADFORD = np.array(
    [
        [0.8951, 0.2664, -0.1614],
        [-0.7502, 1.7135, 0.0367],
        [0.0389, -0.0685, 1.0296],
    ],
    dtype=np.float64,
)

# sRGB(D65) ↔ XYZ。sRGB 矩阵自带 D65 白点，行和 = D65 XYZ ⇒ 白 → [1,1,1]。
_SRGB_TO_XYZ = np.array(
    [
        [0.4124564, 0.3575761, 0.1804375],
        [0.2126729, 0.7151522, 0.0721750],
        [0.0193339, 0.1191920, 0.9503041],
    ],
    dtype=np.float64,
)
_XYZ_TO_SRGB = np.linalg.inv(_SRGB_TO_XYZ)

# EXIF LightSource → 色温。**逐条照抄** dng_camera_profile.cpp::IlluminantToTemperature()。
_ILLUMINANT_TEMPERATURE = {
    1: 5500.0,    # lsDaylight
    2: 4150.0,    # lsFluorescent
    3: 2850.0,    # lsTungsten
    4: 5500.0,    # lsFlash
    9: 5500.0,    # lsFineWeather
    10: 6500.0,   # lsCloudyWeather
    11: 7500.0,   # lsShade
    12: 6400.0,   # lsDaylightFluorescent
    13: 5050.0,   # lsDayWhiteFluorescent
    14: 4150.0,   # lsCoolWhiteFluorescent
    15: 3525.0,   # lsWhiteFluorescent
    16: 2925.0,   # lsWarmWhiteFluorescent
    17: 2850.0,   # lsStandardLightA  ← 两张 DJI DNG 的 CalibrationIlluminant1
    18: 5500.0,   # lsStandardLightB
    19: 6500.0,   # lsStandardLightC
    20: 5500.0,   # lsD55
    21: 6500.0,   # lsD65            ← 两张 DJI DNG 的 CalibrationIlluminant2
    22: 7500.0,   # lsD75
    23: 5000.0,   # lsD50
    24: 3200.0,   # lsISOStudioTungsten
}

# Wyszecki & Stiles, "Color Science", 2nd ed., p.228 —— dng_temperature.cpp 原表。
# 每行 (r = 1e6/T, u, v, 等温线斜率)。
_TEMP_TABLE = (
    (0.0, 0.18006, 0.26352, -0.24341),
    (10.0, 0.18066, 0.26589, -0.25479),
    (20.0, 0.18133, 0.26846, -0.26876),
    (30.0, 0.18208, 0.27119, -0.28539),
    (40.0, 0.18293, 0.27407, -0.30470),
    (50.0, 0.18388, 0.27709, -0.32675),
    (60.0, 0.18494, 0.28021, -0.35156),
    (70.0, 0.18611, 0.28342, -0.37915),
    (80.0, 0.18740, 0.28668, -0.40955),
    (90.0, 0.18880, 0.28997, -0.44278),
    (100.0, 0.19032, 0.29326, -0.47888),
    (125.0, 0.19462, 0.30141, -0.58204),
    (150.0, 0.19962, 0.30921, -0.70471),
    (175.0, 0.20525, 0.31647, -0.84901),
    (200.0, 0.21142, 0.32312, -1.0182),
    (225.0, 0.21807, 0.32909, -1.2168),
    (250.0, 0.22511, 0.33439, -1.4512),
    (275.0, 0.23247, 0.33904, -1.7298),
    (300.0, 0.24010, 0.34308, -2.0637),
    (325.0, 0.24702, 0.34655, -2.4681),
    (350.0, 0.25591, 0.34951, -2.9641),
    (375.0, 0.26400, 0.35200, -3.5814),
    (400.0, 0.27218, 0.35407, -4.3633),
    (425.0, 0.28039, 0.35577, -5.3762),
    (450.0, 0.28863, 0.35714, -6.7262),
    (475.0, 0.29685, 0.35823, -8.5955),
    (500.0, 0.30505, 0.35907, -11.324),
    (525.0, 0.31320, 0.35968, -15.628),
    (550.0, 0.32129, 0.36011, -23.325),
    (575.0, 0.32931, 0.36038, -40.770),
    (600.0, 0.33724, 0.36051, -116.45),
)


def _xy_to_xyz(xy: tuple[float, float]) -> np.ndarray:
    x, y = xy
    return np.array([x / y, 1.0, (1.0 - x - y) / y], dtype=np.float64)


def _xyz_to_xy(xyz: np.ndarray) -> tuple[float, float]:
    total = float(xyz[0] + xyz[1] + xyz[2])
    if abs(total) < 1e-12:
        raise ValueError("degenerate XYZ")
    return (float(xyz[0]) / total, float(xyz[1]) / total)


_PCS_XYZ = _xy_to_xyz(_PCS_XY)


def _map_white_matrix(white1: tuple[float, float], white2: tuple[float, float]) -> np.ndarray:
    """Bradford 白点适应 `white1 → white2`（照抄 dng_color_spec.cpp::MapWhiteMatrix）。"""
    w1 = _BRADFORD @ _xy_to_xyz(white1)
    w2 = _BRADFORD @ _xy_to_xyz(white2)
    w1 = np.maximum(w1, 0.0)
    w2 = np.maximum(w2, 0.0)
    scale = np.array(
        [
            float(np.clip(w2[i] / w1[i], 0.1, 10.0)) if w1[i] > 0.0 else 10.0
            for i in range(3)
        ]
    )
    return np.linalg.inv(_BRADFORD) @ np.diag(scale) @ _BRADFORD


def _cct_from_xy(x: float, y: float) -> float:
    """xy → 相关色温（Robertson 法，照抄 dng_temperature.cpp::Set_xy_coord）。"""
    denom = 1.5 - x + 6.0 * y
    if abs(denom) < 1e-12:
        raise ValueError("degenerate xy")
    u = 2.0 * x / denom
    v = 3.0 * y / denom
    last = (0.0, 0.0, 0.0)
    for index in range(1, 31):
        du, dv = 1.0, _TEMP_TABLE[index][3]
        norm = math.hypot(1.0, dv)
        du /= norm
        dv /= norm
        uu = u - _TEMP_TABLE[index][1]
        vv = v - _TEMP_TABLE[index][2]
        dt = -uu * dv + vv * du
        if dt <= 0.0 or index == 30:
            # ⚠ 顺序不能反：SDK 是「先把**正**的 dt 归零，再取负」。写成
            # `dt = -max(dt, 0.0)` 会把本侧的负距离抹成 0 ⇒ f 恒为 0 ⇒ CCT 偏
            # 一整档（实测 D65 会算成 5714K 而不是 6504K）。
            if dt > 0.0:
                dt = 0.0
            dt = -dt
            last_dt, _, _ = last
            f = 0.0 if index == 1 else dt / (last_dt + dt)
            r_prev = _TEMP_TABLE[index - 1][0]
            r_cur = _TEMP_TABLE[index][0]
            return 1.0e6 / (r_prev * f + r_cur * (1.0 - f))
        last = (dt, du, dv)
    raise AssertionError("unreachable")  # pragma: no cover


def _illuminant_temperature(code: float) -> float:
    """`CalibrationIlluminant1/2` → 色温（0 = 未知 ⇒ 调用方走单矩阵路径）。"""
    try:
        return _ILLUMINANT_TEMPERATURE.get(int(round(code)), 0.0)
    except (TypeError, ValueError):
        return 0.0


def _as_matrix(value, channels: int = 3) -> np.ndarray | None:
    """tag 值 → (3,3) 矩阵；形状/有限性不合格返回 None。"""
    if value is None:
        return None
    try:
        flat = np.asarray(value, dtype=np.float64).ravel()
    except (TypeError, ValueError):
        return None
    if flat.size != channels * channels:
        return None
    m = flat.reshape(channels, channels)
    if not np.all(np.isfinite(m)) or abs(float(np.linalg.det(m))) < 1e-9:
        return None
    return m


def _as_vector(value, channels: int = 3) -> np.ndarray | None:
    if value is None:
        return None
    try:
        vec = np.asarray(value, dtype=np.float64).ravel()
    except (TypeError, ValueError):
        return None
    if vec.size != channels or not np.all(np.isfinite(vec)) or np.any(vec <= 0.0):
        return None
    return vec


# --------------------------------------------------------------------------- #
# 结果
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class DngColorSpec:
    """一次 DNG 色彩解析的全部中间量（给探针/报告用，便于复现每个数字）。"""

    matrix: np.ndarray                 # 相机(已WB) → 线性 sRGB(D65)
    t: float                           # ColorMatrix1 的插值权重 g ∈ [0,1]（1=CM1）
    temperature: float                 # as-shot 白点的 CCT
    white_xy: tuple[float, float]      # as-shot 白点的 xy（由 AsShotNeutral 反解）
    color_matrix: np.ndarray           # 插值后、已乘 AnalogBalance/CameraCalibration
    color_matrix_1: np.ndarray         # 已乘 AnalogBalance/CameraCalibration1
    color_matrix_2: np.ndarray | None
    forward_matrix: np.ndarray | None
    as_shot_neutral: np.ndarray
    analog_balance: np.ndarray
    camera_calibration_1: np.ndarray
    calibration_temperature_1: float
    calibration_temperature_2: float
    used_forward_matrix: bool
    white_scale: float                 # 1/max(cm @ XYZ(white))；报告用（行归一后不再影响结果）
    row_normalize_gain: np.ndarray     # M @ [1,1,1] 的倒数（≈1，记录偏差大小）


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #
def analyze_dng_color(path: str | Path) -> DngColorSpec | None:
    """按 DNG 规范解析并计算矩阵；任何关键信息缺失/不自洽都返回 `None`。

    步骤（编号对应 DNG SDK 的函数）：

    1. 读 tag（IFD0 / SubIFDs / ExifIFD，先到先得）；
    2. `NormalizeColorMatrix`：把 CM1/CM2 缩放到 `CM @ PCS(D50) 的 max = 1`
       （DNG SDK 读 profile 时做，**这项在最终结果里会被行归一抵消**）；
    3. `CM1 = AnalogBalance @ CameraCalibration1 @ ColorMatrix1`（CM2 同）；
    4. `NeutralToXY`：由 AsShotNeutral 定点迭代反解 as-shot 白点 xy；
    5. `FindXYZtoCamera`：`g = (1/T − 1/T2) / (1/T1 − 1/T2)`，插值 CM（与 FM）；
    6. 有 ForwardMatrix 时 `CameraToPCS = FM @ diag(1/refWhite) @ inv(AB @ CC)`；
       否则 `CameraToPCS = inv(cm @ MapWhiteMatrix(D50, white))`（“adapt in XYZ”）；
    7. `M = XYZ→sRGB(D65) @ Bradford(D50→D65) @ CameraToPCS @ diag(AsShotNeutral)`，
       最后按行归一，保证 `M @ [1,1,1] = [1,1,1]`（实测修正量 < 1e-6）。
    """
    p = Path(path)
    tags = read_dng_color_tags(p)
    if not tags:
        return None

    cm1_raw = _as_matrix(tags.get("ColorMatrix1"))
    if cm1_raw is None:
        return None  # 没有 ColorMatrix1 就没有任何规范路径可用
    cm2_raw = _as_matrix(tags.get("ColorMatrix2"))
    fm1 = _as_matrix(tags.get("ForwardMatrix1"))
    fm2 = _as_matrix(tags.get("ForwardMatrix2"))

    asn = _as_vector(tags.get("AsShotNeutral"))
    white_xy_tag = tags.get("AsShotWhiteXY")
    if asn is None and not white_xy_tag:
        return None  # 没有 as-shot 白点：无法确定拍摄光源 ⇒ 交回旧路径

    ab_vector = _as_vector(tags.get("AnalogBalance"))
    if ab_vector is None:
        ab_vector = np.ones(3)
    # ⚠ AnalogBalance 在规范里是**对角矩阵**（dng_color_spec 里 set 的是 [j][j]），
    # 直接拿 1-D 向量去 `@` 矩阵会静默降成一维，后面 solve 才炸。
    ab = np.diag(ab_vector)

    # CameraCalibration 只在签名匹配时生效（dng_color_spec 构造函数）。
    sig_cam = tags.get("CameraCalibrationSignature") or ""
    sig_profile = tags.get("ProfileCalibrationSignature") or ""
    apply_calibration = sig_cam == sig_profile
    cc1 = _as_matrix(tags.get("CameraCalibration1")) if apply_calibration else None
    cc2 = _as_matrix(tags.get("CameraCalibration2")) if apply_calibration else None
    cc1 = np.eye(3) if cc1 is None else cc1
    cc2 = np.eye(3) if cc2 is None else cc2

    # --- 标定色温 ---
    t1 = _illuminant_temperature((tags.get("CalibrationIlluminant1") or [0])[0])
    t2 = _illuminant_temperature((tags.get("CalibrationIlluminant2") or [0])[0])
    if cm2_raw is None or t1 <= 0.0 or t2 <= 0.0 or t1 == t2:
        # DNG SDK：单矩阵（或色温不可用）时 T1=T2=5000，CM2=CM1，FM2=FM1，CC2=CC1。
        t1 = t2 = 5000.0
        cm2_raw = cm1_raw
        fm2 = fm1
        cc2 = cc1
    elif t1 > t2:  # 色温必须递增，否则交换（CM/FM/CC 一起换）
        t1, t2 = t2, t1
        cm1_raw, cm2_raw = cm2_raw, cm1_raw
        fm1, fm2 = fm2, fm1
        cc1, cc2 = cc2, cc1

    def normalize_color_matrix(m: np.ndarray) -> np.ndarray:
        coord = m @ _PCS_XYZ
        peak = float(coord.max())
        if 0.0 < peak and not (0.99 <= peak <= 1.01):
            m = m / peak
        return m

    def normalize_forward_matrix(m: np.ndarray | None) -> np.ndarray | None:
        """`FM @ [1,1,1]` 强制等于 PCS(D50) 白点（dng_camera_profile.cpp）。"""
        if m is None:
            return None
        xyz = m @ np.ones(3)
        if np.any(np.abs(xyz) < 1e-9):
            return None
        return np.diag(_PCS_XYZ) @ np.diag(1.0 / xyz) @ m

    cm1 = normalize_color_matrix(ab @ cc1 @ cm1_raw)
    cm2 = normalize_color_matrix(ab @ cc2 @ cm2_raw)
    fm1 = normalize_forward_matrix(fm1)
    fm2 = normalize_forward_matrix(fm2)
    if fm1 is None:
        fm2 = None  # FM1 缺失时 FM2 无意义（SDK 同样成对使用）

    def interpolate(
        white: tuple[float, float],
    ) -> tuple[np.ndarray, np.ndarray | None, np.ndarray, float]:
        """按 mired 空间插值 CM / FM / CameraCalibration，返回 `(cm, fm, cc, g)`。"""
        temperature = _cct_from_xy(*white)
        if t1 == t2 or temperature <= t1:
            g = 1.0
        elif temperature >= t2:
            g = 0.0
        else:
            inv_t = 1.0 / temperature
            g = (inv_t - 1.0 / t2) / ((1.0 / t1) - (1.0 / t2))
        color = g * cm1 + (1.0 - g) * cm2
        if fm1 is not None and fm2 is not None:
            forward: np.ndarray | None = g * fm1 + (1.0 - g) * fm2
        else:
            forward = fm1  # 只有一个（或都没有）时照 SDK：有 1 用 1
        calibration = g * cc1 + (1.0 - g) * cc2
        return color, forward, calibration, g

    # --- as-shot 白点：NeutralToXY 定点迭代（最多 30 轮） ---
    if asn is not None:
        white: tuple[float, float] = _PCS_XY
        for _ in range(30):
            color, _, _, _ = interpolate(white)
            try:
                xyz = np.linalg.solve(color, asn)
            except np.linalg.LinAlgError:
                return None
            nxt = _xyz_to_xy(xyz)
            if abs(nxt[0] - white[0]) + abs(nxt[1] - white[1]) < 1e-7:
                white = nxt
                break
            white = nxt
    else:
        white = (float(white_xy_tag[0]), float(white_xy_tag[1]))  # type: ignore[index]

    color_matrix, forward_matrix, camera_calibration, g = interpolate(white)
    temperature = _cct_from_xy(*white)

    # --- 相机白（camera white）与 PCS→camera ---
    camera_white = color_matrix @ _xy_to_xyz(white)
    peak = float(camera_white.max())
    if not np.isfinite(peak) or peak <= 0.0:
        return None
    white_scale = 1.0 / peak
    camera_white = np.clip(white_scale * camera_white, 0.001, 1.0)

    if forward_matrix is not None:
        # FM 路径：FM 的目标就是 PCS(D50)，只需把「参考相机白」除掉。
        individual_to_reference = np.linalg.inv(ab @ camera_calibration)
        ref_white = individual_to_reference @ camera_white
        if np.any(np.abs(ref_white) < 1e-9):
            return None
        camera_to_pcs = (
            forward_matrix @ np.diag(1.0 / ref_white) @ individual_to_reference
        )
    else:
        pcs_to_camera = color_matrix @ _map_white_matrix(_PCS_XY, white)
        scale = float((pcs_to_camera @ _PCS_XYZ).max())
        if not np.isfinite(scale) or abs(scale) < 1e-12:
            return None
        try:
            camera_to_pcs = np.linalg.inv(pcs_to_camera / scale)
        except np.linalg.LinAlgError:
            return None

    # --- θ：PCS(D50) → 线性 sRGB(D65) ---
    d50_to_d65 = _map_white_matrix(_PCS_XY, _xyz_to_xy(_srgb_white_xyz()))
    pcs_to_srgb = _XYZ_TO_SRGB @ d50_to_d65

    # 最后乘 diag(AsShotNeutral)：输入是「已 WB」的相机 RGB（中性=1），
    # 而 CameraToPCS 吃的是未除白平衡的相机值 ⇒ 补上这一步才是同一空间。
    asn_scale = asn if asn is not None else camera_white
    matrix = pcs_to_srgb @ camera_to_pcs @ np.diag(asn_scale)

    # 行归一：把「数值上的白点残差」清掉（AsShotNeutral 与插值矩阵算出的 camera
    # white 不会逐位相等）。实测修正量 < 1e-6，不改变色彩。
    neutral_out = matrix @ np.ones(3)
    if np.any(np.abs(neutral_out) < 1e-9):
        return None
    gain = 1.0 / neutral_out
    matrix = np.diag(gain) @ matrix
    if not np.all(np.isfinite(matrix)):
        return None

    return DngColorSpec(
        matrix=matrix,
        t=g,
        temperature=temperature,
        white_xy=white,
        color_matrix=color_matrix,
        color_matrix_1=cm1,
        color_matrix_2=cm2,
        forward_matrix=forward_matrix,
        as_shot_neutral=asn_scale,
        analog_balance=ab_vector,
        camera_calibration_1=cc1,
        calibration_temperature_1=t1,
        calibration_temperature_2=t2,
        used_forward_matrix=forward_matrix is not None,
        white_scale=white_scale,
        row_normalize_gain=gain,
    )


def _srgb_white_xyz() -> np.ndarray:
    """sRGB 的 D65 白点 XYZ（Y=1）= `_SRGB_TO_XYZ @ [1,1,1]`（**行和**，不是列和）。"""
    return _SRGB_TO_XYZ.sum(axis=1)


def dng_camera_to_srgb(path: str | Path) -> np.ndarray | None:
    """DNG → 「相机原生 RGB（已 WB，中性=[1,1,1]）→ 线性 sRGB(D65)」的 3×3。

    返回 `None` 表示读不到关键 tag（没有 ColorMatrix1 / 没有 as-shot 白点 /
    矩阵奇异 / 文件不是 TIFF）—— 调用方应退回旧路径（LibRaw 的 `cmatrix`）。

    只读；不依赖 rawpy；一张 74 MB 的 DNG 通常 < 2 ms（只 seek 读几个 IFD）。
    """
    try:
        spec = analyze_dng_color(path)
    except Exception:  # noqa: BLE001 —— 解析失败是预期分支，交给旧路径
        return None
    return None if spec is None else spec.matrix.copy()
