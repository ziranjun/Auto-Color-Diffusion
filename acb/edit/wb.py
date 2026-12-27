# -*- coding: utf-8 -*-
"""白平衡：把「目标色温 + 色调」换成线性 sRGB 上的**对角增益**。

为什么是"相对 as-shot 的增益"（而不是绝对开尔文换算）
------------------------------------------------------
`decode_linear_srgb` 已经用 `use_camera_wb=True` 解过一遍，也就是**线性数据里
中性色已经是中性**（以相机 as-shot 白点为基准）。所以用户拖色温滑杆时，真正要
做的是"把假定的照明从 as-shot 挪到目标值"，即一个**相对**变换：

    目标白点比 as-shot 更蓝（更高 K） ⇒ 必须把画面往暖里推（R 增、B 减）
    —— 这正是 ACR / Lightroom 的手感：滑杆往右（K 变大）画面变暖。

实现 = 两个白点在**线性 sRGB 里的坐标之比**（归一化到 G=1）。色温→xy 走 DNG SDK
同一张等温线表（`dng_color._TEMP_TABLE`，Wyszecki & Stiles p.228 原表），
`_cct_from_xy` 是它的正向版本 —— 两边共用一张表，未来改表不会只改一半。

⚠ 这是"A 大致对齐"路线下的**自洽实现**，不追求与 ACR 逐像素一致（用户的验收
  目标是"相机屏幕 vs 我们解码"，不是"与 ACR 一致"）。它保证的三件事：
  ① 目标 = as-shot 时**逐位恒等**（一个乘法都不做）；② 单调（K 越大越暖、
  Tint 越大越洋红）；③ 不改变亮度（增益按 G 归一化）。
"""
from __future__ import annotations

import functools

import numpy as np

from .dng_color import _TEMP_TABLE, _xy_to_xyz

# CIE 1931 xy → XYZ(D65) 后转线性 sRGB。数值与 `colorspace.py` 的 XYZ_TO_SRGB_D65 同源，
# 这里只用来算**白点**（3×3 常数），不进热路径。
_XYZ_TO_SRGB = np.array(
    [
        [3.2404542, -1.5371385, -0.4985314],
        [-0.9692660, 1.8760108, 0.0415560],
        [0.0556434, -0.2040259, 1.0572252],
    ],
    dtype=np.float64,
)

# 色温范围：低端到 2000K（钨丝灯），高端 25000K。表本身到 600 mired（≈1667K），
# 两端都做夹取 —— 超出范围的色温在物理上已没有意义（ACR 允许 50000，但那一段
# 的等温线几乎是直线，增益差异肉眼不可见）。
CCT_MIN = 1667.0
CCT_MAX = 25000.0

# Tint 刻度 → 1960 UCS 图上的 v 位移。±150 对应 ±0.0195（实测：0.02 的 v 位移
# 已是肉眼明显的绿/洋红偏色，再大就成"滤镜"而不是白平衡）。
TINT_V_SCALE = 0.00013


def _uv_from_cct(cct: float) -> tuple[float, float]:
    """色温 → 1960 UCS `(u, v)`：在 `_TEMP_TABLE` 的 mired 轴上线性插值。

    表是 `(mired, u, v, slope)`。mired = 1e6/K，所以 K 越大 mired 越小；
    表按 mired **升序**（即色温降序）排列，用 `np.interp` 直接插。
    """
    mired = 1.0e6 / float(np.clip(cct, CCT_MIN, CCT_MAX))
    table = np.asarray([(row[0], row[1], row[2]) for row in _TEMP_TABLE],
                       dtype=np.float64)
    u = float(np.interp(mired, table[:, 0], table[:, 1]))
    v = float(np.interp(mired, table[:, 0], table[:, 2]))
    return u, v


def _xy_from_uv(u: float, v: float) -> tuple[float, float]:
    """1960 UCS → CIE xy（`dng_temperature.cpp::Get_xy_coord` 的逆变换）。"""
    denom = 2.0 * u - 8.0 * v + 4.0
    if abs(denom) < 1e-9:
        raise ValueError("degenerate uv")
    return 3.0 * u / denom, 2.0 * v / denom


def white_xy(temperature: float, tint: float = 0.0) -> tuple[float, float]:
    """(色温, Tint) → 白点 xy。Tint 沿 1960 UCS 的 v 轴平移（正 = 偏绿的白点）。"""
    u, v = _uv_from_cct(temperature)
    v += float(tint) * TINT_V_SCALE
    return _xy_from_uv(u, v)


def _linear_srgb_of_white(xy: tuple[float, float]) -> np.ndarray:
    xyz = _xy_to_xyz(xy)
    rgb = _XYZ_TO_SRGB @ xyz
    # 极端色温下个别分量可能为负（超出 sRGB 色域）⇒ 夹到极小正值，避免负增益。
    return np.maximum(rgb, 1e-6)


@functools.lru_cache(maxsize=256)
def _cached_gains(base_cct: float, target_cct: float, tint: float) -> tuple[float, float, float]:
    base = _linear_srgb_of_white(white_xy(base_cct, 0.0))
    target = _linear_srgb_of_white(white_xy(target_cct, tint))
    # 比值方向：目标白点更蓝 ⇒ 增益 R>1、B<1（画面变暖），见模块 docstring。
    gains = base / target
    gains = gains / gains[1]                 # 归一化到 G=1 ⇒ 不改变整体亮度
    return (float(gains[0]), float(gains[1]), float(gains[2]))


def wb_gains(base_cct: float, target_cct: float, tint: float = 0.0) -> np.ndarray:
    """线性 sRGB 的 `(3,)` 增益（float32）。**恒等时返回 [1,1,1]**。

    `base_cct` = 相机 as-shot 色温（`EditParams.base_temperature()`）；
    `target_cct` = 用户拖到的色温；`tint` = ACR 刻度（-150..150）。
    """
    if (abs(float(target_cct) - float(base_cct)) < 1e-6
            and abs(float(tint)) < 1e-9):
        return np.ones(3, dtype=np.float32)
    return np.asarray(
        _cached_gains(round(float(base_cct), 3), round(float(target_cct), 3),
                      round(float(tint), 3)),
        dtype=np.float32,
    )


def is_identity(wb: dict | None) -> bool:
    """`EditParams.wb_adjustment()` 给的字典是否恒等（一帧都不该做）。"""
    if not wb:
        return True
    base = float(wb.get("base_temperature", 5500.0))
    return (abs(float(wb.get("temperature", base)) - base) < 1e-6
            and abs(float(wb.get("tint", 0.0))) < 1e-9)


__all__ = [
    "CCT_MIN", "CCT_MAX", "TINT_V_SCALE",
    "white_xy", "wb_gains", "is_identity",
]
