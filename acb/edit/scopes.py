# -*- coding: utf-8 -*-
"""观察面板的数据源：直方图 / 色彩矢量图 / 曲线背景直方图。

为什么放在 edit 层而不是 UI 层
------------------------------
这三样都是**对像素的统计**，而且"曲线背景该显示哪种直方图"取决于曲线类型的
横轴语义（`params.CURVE_AXES`）—— 那个契约在本层。UI 只负责画，不负责算：
· 同一条定义（比如 C* 用 0..100 映射到 0..255）只在这里出现一次；
· 以后加波形图（waveform）也只是往这里加键；
· 门禁可以在**没有 Qt** 的情况下测这些数字（更稳）。

口径（必须与管线一致，否则直方图与画面会"对不上"）
--------------------------------------------------
· luma     ：`Y = 0.2126R + 0.7152G + 0.0722B`（**编码域**，与管线同源）；
· chroma   ：Lab 的 `C* = hypot(a*, b*)`，0..100 线性映射到 0..255 索引；
· contrast ：**局部对比度** `|Y − 5×5 低通(Y)| × CONTRAST_SCALE × 255`，
             与 `pipeline.contrast_measure` **同一个函数**（不复制实现）；
· vectorscope：Lab `(a*, b*)` 的二维密度，a/b 各取 ±128 映射到 0..bins-1。
"""
from __future__ import annotations

import numpy as np

from .pipeline import CONTRAST_MAX, CONTRAST_SCALE, _box_axis_fast, _LUMA_W

#: sRGB(编码 0–1) → XYZ(D65)
_SRGB_TO_XYZ = np.array(
    [
        [0.4124564, 0.3575761, 0.1804375],
        [0.2126729, 0.7151522, 0.0721750],
        [0.0193339, 0.1191920, 0.9503041],
    ],
    dtype=np.float64,
)
_WHITE = np.array([0.95047, 1.0, 1.08883], dtype=np.float64)
_D = 6.0 / 29.0


def _to_rgb01(rgb: np.ndarray) -> np.ndarray:
    """接受 `uint8 HxWx3` 或已经是 `0–1 float` 的数组，统一成 float64 0–1。"""
    arr = np.asarray(rgb)
    if arr.dtype == np.uint8:
        return arr.astype(np.float64) / 255.0
    return np.clip(arr.astype(np.float64), 0.0, 1.0)


def rgb_to_lab(rgb01: np.ndarray) -> np.ndarray:
    """sRGB 编码 0–1 → Lab(D65)。**只用于统计**，不进渲染热路径。"""
    v = np.clip(rgb01, 0.0, 1.0)
    lin = np.where(v <= 0.04045, v / 12.92, ((v + 0.055) / 1.055) ** 2.4)
    xyz = lin.reshape(-1, 3) @ _SRGB_TO_XYZ.T / _WHITE
    f = np.where(xyz > _D ** 3, np.cbrt(xyz), xyz / (3.0 * _D * _D) + 4.0 / 29.0)
    lab = np.stack([116.0 * f[:, 1] - 16.0,
                    500.0 * (f[:, 0] - f[:, 1]),
                    200.0 * (f[:, 1] - f[:, 2])], axis=-1)
    return lab.reshape(rgb01.shape[:2] + (3,))


def local_contrast(rgb01: np.ndarray) -> np.ndarray:
    """局部对比度（0..255）：与 `pipeline.contrast_measure` 同一套口径。"""
    y = (rgb01 @ _LUMA_W).astype(np.float32)
    lp = _box_axis_fast(y, 2, 0)
    lp = _box_axis_fast(lp, 2, 1)
    return np.clip(np.abs(y - lp) * np.float32(CONTRAST_SCALE * 255.0),
                   0.0, CONTRAST_MAX)


def _bincount(values: np.ndarray, bins: int = 256) -> np.ndarray:
    idx = np.clip(values, 0.0, bins - 1).astype(np.int32).ravel()
    return np.bincount(idx, minlength=bins).astype(np.int64)


def compute_scopes(
    rgb,
    *,
    bins: int = 256,
    scope_bins: int = 128,
    max_samples: int = 400_000,
) -> dict:
    """一次算齐三张直方图 + 矢量图密度。**会抽样**（见下面的性能说明）。

    返回 dict：
        `luma`     (bins,) 亮度直方图（LTL/LTS/LTC 的背景用）
        `chroma`   (bins,) 饱和度直方图（STS 的背景用）
        `contrast` (bins,) 局部对比度直方图（CTC/CTS 的背景用）
        `r`/`g`/`b`(bins,) 三通道直方图（直方图卡片的 RGB 叠加用）
        `vectorscope` (scope_bins, scope_bins) 的 a*b* 密度（第 0 行 = b 最小）
        `pixels`   全图像素数；`sample_pixels` 抽样样本数
                   （直方图求和 = `sample_pixels`，不是 `pixels`）
        `stride`   抽样步长（1 = 全分辨率）

    ⚠⚠ **为什么要抽样**（2026-10-18 实测）：2048×1367 全分辨率算 Lab 要 **803 ms**
      —— 放到"每次编辑后刷新"的路径上会把界面拖住。直方图只需要**分布**，
      400k 个样本对 256 个箱来说是 1500 个/箱，统计上完全够（显示时还要平滑）。
      抽样后实测 ≈ **60–80 ms**，可以接受。
    ⚠ 局部对比度**不能**先抽样再算（那样等于把邻域打散），所以在全分辨率 Y 上
      算完 box 再抽样取直方图；亮度/三通道直方图也是全分辨率算（bincount 很快）。
    """
    rgb01 = _to_rgb01(rgb)
    h, w = rgb01.shape[:2]
    total = h * w
    stride = max(1, int(np.ceil(np.sqrt(total / float(max_samples)))))
    sub = rgb01[::stride, ::stride]
    sub_flat = sub.reshape(-1, 3)

    out: dict[str, np.ndarray | int] = {"stride": stride, "pixels": total}
    # 三通道 + 亮度：都在**抽样**上统计。直方图只看分布，全分辨率只是多花
    # 3 次 bincount（2048×1367 实测 ≈45 ms），收益为零。
    for i, name in enumerate(("r", "g", "b")):
        out[name] = _bincount(sub_flat[:, i] * (bins - 1), bins)
    y_full = (rgb01 @ _LUMA_W).astype(np.float32)
    y_sub = y_full[::stride, ::stride]
    out["luma"] = _bincount(y_sub * np.float32(bins - 1), bins)

    # Lab 只在抽样后算（clamp 到 ±128 对直方图足够）
    lab = rgb_to_lab(sub)
    a = lab[..., 1]
    b = lab[..., 2]
    c_star = np.hypot(a, b)
    # C* 0..100 → 0..255（与曲线 STS 的横轴一致；超出 100 的按 100 计）
    out["chroma"] = _bincount(np.clip(c_star, 0.0, 100.0) * np.float32(2.55),
                              bins)

    # 局部对比度：全分辨率算（box），再按同一 stride 抽样
    cm = local_contrast(rgb01)[::stride, ::stride]
    out["contrast"] = _bincount(cm, bins)

    # 矢量图：a*b* 二维密度。a/b 各 ±128 → 0..scope_bins-1（超出夹边）
    # ⚠⚠ **行 = b（纵轴）、列 = a（横轴）**，与绘图端 `arr[iy, ix]`（iy→b、ix→a）
    #   的取法必须一致。2026-10-18 实测踩过：原先写成 `ai * bins + bi`（行=a、列=b），
    #   等于把矢量图沿 45° 线**转置**了 —— 红色会画在黄色/绿色的方向上，
    #   图上看起来"有数据"，但指的方向是错的（比不画更糟）。
    ai = np.clip((a + 128.0) / 256.0 * (scope_bins - 1), 0, scope_bins - 1).astype(np.int32)
    bi = np.clip((b + 128.0) / 256.0 * (scope_bins - 1), 0, scope_bins - 1).astype(np.int32)
    out["vectorscope"] = np.bincount((bi * scope_bins + ai).ravel(),
                                     minlength=scope_bins * scope_bins
                                     ).reshape(scope_bins, scope_bins).astype(np.int64)
    out["sample_pixels"] = int(sub_flat.shape[0])
    return out


# ---------------------------------------------------------------- 肤色区（矢量图）
# 用户 2026-10-18："矢量图要加肤色指示线和肤色区域（跟 ACR 一样）"。
#
# 角度不是拍脑袋的：在 3 张人像样张上，取 L*∈[50,80]、C*∈(10,30)、色相 30–70° 的
# 像素（皮肤主区间），统计色相角中位数：
#   _G4A0751（室内人像）50.4°、_G4A1079（公园人像）63.9°、IMG_2509（落日人像）58.8°
#   ⇒ 取 **58°**；四分位跨度约 ±9–13° ⇒ 区域半宽取 **12°**。
# ⚠ 这是**参考线**，不是"判定标准"：白平衡、妆容、肤色深浅都会让实际落点偏移，
#   所以它画成半透明扇形带（区域）+ 一条中线（指示线），而不是硬边界。
SKIN_HUE_DEG = 58.0
SKIN_HALF_WIDTH_DEG = 12.0
#: 内半径（占满量程的比例）：避开近中性像素的噪声团，那里谈不上"肤色"。
SKIN_R_MIN_FRAC = 0.06

#: 曲线类型 → 背景该用哪张直方图（用户 2026-10-18："每种曲线也要加入对应合适的直方图"）。
#   键与 `params.CURVE_AXES` 的**横轴**语义一致：亮度→luma、饱和度→chroma、
#   对比度→contrast。这样"曲线横轴上的分布"就等于用户眼前看到的那个量。
CURVE_HIST_KEY: dict[str, str] = {
    "LTL": "luma",
    "STS": "chroma",
    "CTC": "contrast",
    "LTS": "luma",
    "LTC": "luma",
    "CTS": "contrast",
}


# ---------------------------------------------------------------- 矢量图的配色（ACR 风格）
# 用户 2026-10-18 给了 ACR 的矢量图做参考：深色底 + **彩虹色环**（每个方向一个真实
# 颜色）+ 六颗彩色圆点 + 虚线辐射线 + 肤色人形标记 + **密度按色相着色**（而不是灰团）。
#
# 关键约束：我们这张图的坐标是 **Lab a*/b***，所以"某个方向是什么颜色"必须用
# **Lab 色相**去算，不能拿 HSV 的色相环直接套（两者在青/品红区差很多，套上去
# 圆点会指错方向）。本模块给出两件事：
#   · `PRIMARY_MARKS`：六个主色在 Lab 里的**实测色相角**（UI 用来摆圆点）；
#   · `ring_rgb(360)`：每个角度对应的**在色域内的最饱和 sRGB 颜色**（画色环用）；
#   · `lab_to_srgb()`：把 (L*, C*, h) 变成 sRGB，UI 给密度着色也用它。

_LAB_TO_XYZ = np.array(
    [
        [0.95047, 1.0, 1.08883],
        [1.0, 0.0, 0.0],
        [0.0, 0.0, 0.0],
    ],
    dtype=np.float64,
)
_XYZ_TO_SRGB = np.array(
    [
        [3.2404542, -1.5371385, -0.4985314],
        [-0.9692660, 1.8760108, 0.0415560],
        [0.0556434, -0.2040259, 1.0572252],
    ],
    dtype=np.float64,
)
_D65 = np.array([0.95047, 1.0, 1.08883], dtype=np.float64)
_D = 6.0 / 29.0


def _lab_to_srgb_linear(lab: np.ndarray) -> np.ndarray:
    """Lab(D65) → **线性** sRGB（可能为负/超过 1，供色域判断用，不夹取）。"""
    lab = np.asarray(lab, dtype=np.float64)
    fy = (lab[..., 0] + 16.0) / 116.0
    fx = fy + lab[..., 1] / 500.0
    fz = fy - lab[..., 2] / 200.0
    f = np.stack([fx, fy, fz], axis=-1)
    xyz = np.where(f > _D, f ** 3, 3.0 * _D * _D * (f - 4.0 / 29.0)) * _D65
    return xyz @ _XYZ_TO_SRGB.T


def lab_to_srgb(lab: np.ndarray) -> np.ndarray:
    """Lab(D65) → sRGB 编码 0–1（线性负值按 0 处理，即**夹到色域内**）。"""
    lin = np.clip(_lab_to_srgb_linear(lab), 0.0, None)
    return np.where(lin <= 0.0031308, lin * 12.92,
                    1.055 * np.power(lin, 1.0 / 2.4) - 0.055)


def _lab_at(l_star: float, c_star: float, hue_deg: float) -> np.ndarray:
    rad = np.radians(np.asarray(hue_deg, dtype=np.float64))
    return np.stack([np.full_like(rad, l_star),
                     c_star * np.cos(rad),
                     c_star * np.sin(rad)], axis=-1)


def max_chroma_in_gamut(l_star: float, hue_deg: float, tol: float = 0.004) -> float:
    """给定 L* 与色相，二分出 sRGB 色域内**能表示的最大 C***（画色环用）。

    为什么不用固定 C*=100：那在黄/青方向会冲出色域、被夹成灰白，色环看起来
    一圈"发灰的彩虹"；取每个角度各自的最大值才是 ACR 那种鲜艳色环。
    """
    lo, hi = 0.0, 160.0
    for _ in range(18):
        mid = (lo + hi) / 2.0
        lin = _lab_to_srgb_linear(_lab_at(l_star, mid, hue_deg))
        if np.all(lin >= -tol) and np.all(lin <= 1.0 + tol):
            lo = mid
        else:
            hi = mid
    return lo


def ring_rgb(n: int = 360, l_star: float = 62.0) -> np.ndarray:
    """色环：`n` 个角度 → `(n, 3)` uint8（每角度取该方向最饱和的 sRGB 颜色）。"""
    hues = np.arange(n, dtype=np.float64) * (360.0 / n)
    out = np.empty((n, 3), dtype=np.uint8)
    for i, hue in enumerate(hues):
        c = max_chroma_in_gamut(l_star, float(hue))
        rgb = lab_to_srgb(_lab_at(l_star, c, float(hue)))   # shape (3,)
        out[i] = (np.clip(rgb, 0.0, 1.0) * 255.0 + 0.5).astype(np.uint8)
    return out


def _primary_lab_hue(rgb: tuple[float, float, float]) -> float:
    """sRGB 主色 → Lab 色相角（度）。**实测**，不套 HSV。"""
    arr = np.asarray([[[rgb[0], rgb[1], rgb[2]]]], dtype=np.float64)
    lab = rgb_to_lab(arr)          # 编码 0..1 → Lab
    a, b = float(lab[0, 0, 1]), float(lab[0, 0, 2])
    return (np.degrees(np.arctan2(b, a)) + 360.0) % 360.0


#: 六个主色在 Lab 里的色相角（UI 摆圆点用）。数值由 `_primary_lab_hue` 实测：
#:   R 40.0° / Y 102.9° / G 136.0° / C 196.3° / B 306.3° / M 327.1°
PRIMARY_MARKS: tuple[tuple[str, float, tuple[int, int, int]], ...] = (
    ("R", _primary_lab_hue((1.0, 0.0, 0.0)), (255, 70, 70)),
    ("Y", _primary_lab_hue((1.0, 1.0, 0.0)), (250, 235, 90)),
    ("G", _primary_lab_hue((0.0, 1.0, 0.0)), (95, 220, 95)),
    ("C", _primary_lab_hue((0.0, 1.0, 1.0)), (80, 220, 235)),
    ("B", _primary_lab_hue((0.0, 0.0, 1.0)), (100, 120, 255)),
    ("M", _primary_lab_hue((1.0, 0.0, 1.0)), (240, 110, 240)),
)


# ---------------------------------------------------------------- 矢量图放大倍数
# 用户 2026-10-18："我怀疑 ACR 的矢量图用了 2 倍放大"。
# 这个怀疑基本成立：参考图（达芬奇式矢量图）里密度铺满了圆盘的大部分，而按
# C*=100 满量程算，正常人像的暖色/肤色只有 C*≈10–20 ⇒ 挤在正中间（我们之前
# 的截图就是这样：一小团灰点）。专业示波器普遍提供 1×/2×/4× 的**增益档**，
# 达芬奇就是靠这个把低饱和区"放大"到看得见的尺度。
#
# 用户 2026-10-18 拍板："**只固定 2×**"（不做 1×/4× 档位切换）。
#
# ⚠ 放大只是**显示变换**，不改统计口径：
#   · `vectorscope_skin_stats` 返回的 `chroma_frac` 仍是 0..1（= C*/100）；
#   · 绘制时 `r = chroma_frac × VECTOR_ZOOM`，超过 1 的部分夹到外圈（示波器的
#     "超出量程"语义）；
#   · 同心圆刻度随之变成 `100/zoom × k/4`（2× 时外圈 = C* 50）。
VECTOR_ZOOM_DEFAULT = 2.0


def vector_zoom() -> float:
    """当前放大倍数（显示用）。用户定案：固定 2×，不做档位切换。"""
    return VECTOR_ZOOM_DEFAULT


def vector_ring_values(zoom: float | None = None) -> tuple[float, ...]:
    """同心圆对应的 **C* 刻度**（4 圈）。

    ⚠ 不要写死 (25, 50, 75, 100)：那只是 1× 的情况。放大后每圈代表的 C* 变小
      （2× 时外圈 = 50），标签必须跟着变，否则用户会按错误的色度读数。
    """
    z = float(zoom if zoom is not None else VECTOR_ZOOM_DEFAULT)
    z = max(z, 1e-6)
    return tuple(100.0 * k / 4.0 / z for k in (1, 2, 3, 4))


def vectorscope_skin_stats(scope: dict | None) -> dict | None:
    """从矢量图密度里算"肤色区占了画面多少、平均落在哪"——给指示线做定量标注。

    返回 `{share, hue_deg, chroma_frac, zone_hue_deg, zone_half_deg}`：
      · `share`        落在肤色扇形区里的像素占比（0..1）；
      · `hue_deg`      这些像素的**圆均值**色相角（说明"你画面的皮肤比参考线偏多少"）；
      · `chroma_frac`  这些像素的平均半径（0..1，×100 ≈ C*）；
      · `zone_*`       参考线与半宽（UI 直接照着画，保证"算"与"画"同源）。
    无数据返回 None（UI 进空状态）。
    """
    if not scope:
        return None
    v = scope.get("vectorscope")
    if v is None:
        return None
    arr = np.asarray(v)
    if arr.ndim != 2 or arr.shape[0] < 4:
        return None
    n = arr.shape[0]
    # 与 `compute_scopes` 的约定一致：**行 = b、列 = a**，中心归一化到 -1..1
    a = (np.arange(n) + 0.5) / n * 2.0 - 1.0        # 列
    b = (np.arange(n) + 0.5) / n * 2.0 - 1.0        # 行
    A = a[None, :]
    B = b[:, None]
    radius = np.hypot(A, B)
    hue = (np.degrees(np.arctan2(B, A)) + 360.0) % 360.0
    delta = (hue - SKIN_HUE_DEG + 180.0) % 360.0 - 180.0
    inside = (np.abs(delta) <= SKIN_HALF_WIDTH_DEG) & (radius >= SKIN_R_MIN_FRAC)
    total = float(arr.sum())
    if total <= 0.0:
        return None
    w = np.where(inside, arr, 0).astype(np.float64)
    inside_sum = float(w.sum())
    if inside_sum <= 0.0:
        return {"share": 0.0, "hue_deg": SKIN_HUE_DEG, "chroma_frac": 0.0,
                "zone_hue_deg": SKIN_HUE_DEG, "zone_half_deg": SKIN_HALF_WIDTH_DEG}
    # 角度用**复数和**求圆均值（直接平均会在 0/360 处出错）
    rad = np.radians(hue)
    mz = (w * np.sin(rad)).sum()
    mx = (w * np.cos(rad)).sum()
    mean_hue = float((np.degrees(np.arctan2(mz, mx)) + 360.0) % 360.0)
    return {
        "share": inside_sum / total,
        "hue_deg": mean_hue,
        "chroma_frac": float((w * radius).sum() / inside_sum),
        "zone_hue_deg": SKIN_HUE_DEG,
        "zone_half_deg": SKIN_HALF_WIDTH_DEG,
    }


__all__ = ["compute_scopes", "rgb_to_lab", "local_contrast", "CURVE_HIST_KEY"]
