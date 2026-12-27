# -*- coding: utf-8 -*-
"""基线影调：从 **Camera Matching DCP** 里读 `ProfileToneCurve`，替掉裸 sRGB 曲线。

为什么是这条路（而不是继续挖 DPP 的 develop gamma）
--------------------------------------------------
用户机器上装着 ACR，`CameraProfiles\\Camera\\<型号>\\<型号> Camera <风格>.dcp` 里
**已经有一份 Adobe 实测出来的厂商风格曲线**（`ProfileToneCurve`，128 个结点，
主理人实测：`R5 Camera Standard.dcp` 的 `0xC6FC` 是 256 个 float = 128 对）。
它比我们从二进制里猜 develop gamma 靠谱得多，而且是**文档化的 DNG tag**。

⚠ DCP **不可随包分发**（Adobe 版权）⇒ 只在运行时读用户自己机器上的那份；
  读不到就退回裸 sRGB 曲线（`pipeline.srgb_oetf`），并在状态栏点名。

⚠ `Adobe Standard.dcp` **没有** `ProfileToneCurve`（实测：120,690 B 里没有 0xC6FC，
  只有 `HueSatMap` 90×30×1 + `LookTable` 36×8×16）；`Camera Matching` 才有
  （278,106 B，`ProfileToneCurve` 128 结点 + `LookTable` 90×16×16）。
  所以只从 `Camera\\` 目录取。

曲线是什么域
------------
实测 `R5 Camera Standard` 的曲线：`0.2177 → 0.4692`、`0.5318 → 0.8317`。
`srgb_oetf(0.2177) = 0.5038`，曲线给 0.4692 —— 略低压、更"扎实"，
说明 **`ProfileToneCurve` 的输入是线性、输出已经含编码**（相当于"厂商版 gamma + S 形"）。
所以它可以直接替掉我们的 `srgb_oetf`，而不是再串一次编码。
"""
from __future__ import annotations

import struct
from pathlib import Path

import numpy as np

# Adobe 的相机 profile 根目录（装了 ACR 才有）。Camera Matching 在 `Camera\` 下，
# 按型号分目录：`Camera\<Model>\<Model> Camera <Style>.dcp`。
CAMERA_PROFILES_ROOT = Path(r"C:\ProgramData\Adobe\CameraRaw\CameraProfiles")

# 机内风格没读到时的默认风格（ACR 里 Camera Matching 的常见默认）。
DEFAULT_STYLE = "Camera Standard"

# DCP = TIFF/IFD 结构。ProfileToneCurve 的 tag。
_TAG_PROFILE_TONE_CURVE = 0xC6FC


def find_camera_matching_dcp(model: str, style: str = DEFAULT_STYLE) -> Path | None:
    """按相机型号 + 风格找 Camera Matching DCP。

    找不到指定风格时退回同型号目录里**任意** `Camera *.dcp`（风格名各家写法不同，
    宁可先用一个相近的，也不要直接没有影调）。
    """
    model = (model or "").strip()
    if not model:
        return None
    folder = CAMERA_PROFILES_ROOT / "Camera" / model
    if not folder.is_dir():
        return None
    exact = folder / f"{model} Camera {style}.dcp"
    if exact.is_file():
        return exact
    for candidate in sorted(folder.glob("*.dcp")):
        if " Camera " in candidate.name:
            return candidate
    return None


def _read_ifd(data: bytes) -> dict[int, tuple[int, int, int]]:
    """读 TIFF/IFD 的 tag 表（DCP 是小端 `II`）。返回 `{tag: (type, count, value_offset)}`。"""
    if data[0:2] != b"II":
        # 内部异常，永不显示给用户（`read_profile_tone_curve` 会吞掉并退回默认曲线），
        # 所以用英文开发者消息，不进 i18n 目录。
        raise ValueError("DCP is not little-endian TIFF")
    ifd, = struct.unpack_from("<I", data, 4)
    count, = struct.unpack_from("<H", data, ifd)
    tags: dict[int, tuple[int, int, int]] = {}
    for index in range(count):
        offset = ifd + 2 + index * 12
        tag, typ, cnt = struct.unpack_from("<HHI", data, offset)
        tags[tag] = (typ, cnt, offset + 8)
    return tags


def _read_float_array(data: bytes, typ: int, cnt: int, value_offset: int) -> list[float]:
    """按 TIFF 类型读数组（只支持 DCP 里会用到的 FLOAT / RATIONAL）。"""
    if typ == 11:  # FLOAT
        if cnt <= 1:
            return [struct.unpack_from("<f", data, value_offset)[0]]
        ptr, = struct.unpack_from("<I", data, value_offset)
        return list(struct.unpack_from("<" + "f" * cnt, data, ptr))
    if typ == 5:   # RATIONAL
        ptr, = struct.unpack_from("<I", data, value_offset)
        out = []
        for index in range(cnt):
            num, den = struct.unpack_from("<II", data, ptr + 8 * index)
            out.append(num / den if den else 0.0)
        return out
    raise ValueError(f"unsupported TIFF type {typ}")


def read_profile_tone_curve(dcp_path: Path) -> tuple[np.ndarray, np.ndarray] | None:
    """读 DCP 的 `ProfileToneCurve`，返回 `(x, y)` 两个等长数组（0–1）。

    返回 `None` = 这份 DCP 没有影调曲线（如 `Adobe Standard`）或读不出来。
    读不出来**不抛异常**：没有影调曲线时退回 sRGB 曲线，不该让"打开照片"失败。
    """
    try:
        data = dcp_path.read_bytes()
        tags = _read_ifd(data)
        entry = tags.get(_TAG_PROFILE_TONE_CURVE)
        if entry is None:
            return None
        typ, cnt, value_offset = entry
        if cnt < 4 or cnt % 2:
            return None
        flat = _read_float_array(data, typ, cnt, value_offset)
        if len(flat) != cnt or not np.all(np.isfinite(flat)):
            return None
        x = np.asarray(flat[0::2], dtype=np.float64)
        y = np.asarray(flat[1::2], dtype=np.float64)
        if np.any(np.diff(x) <= 0):
            # DNG 要求输入严格递增；不满足说明文件坏了，宁可不用。
            return None
        return np.clip(x, 0.0, 1.0), np.clip(y, 0.0, 1.0)
    except Exception:  # noqa: BLE001 —— 任何解析问题都退回默认曲线
        return None


def load_baseline_tone(
    model: str,
    style: str = DEFAULT_STYLE,
) -> tuple[np.ndarray, np.ndarray] | tuple[None, str]:
    """一步拿到影调曲线：成功给 `(x, y)`，失败给 `(None, 原因)`（原因给界面点名用）。"""
    dcp = find_camera_matching_dcp(model, style)
    if dcp is None:
        return None, "no-profile"
    knots = read_profile_tone_curve(dcp)
    if knots is None:
        return None, "no-curve"
    return knots, str(dcp)


# ---------------------------------------------------------------- 逐图传递函数
#
# 为什么**不能**直接拿 DCP 的 `ProfileToneCurve` 当基线影调（2026-10-18 实测）：
#   把「我们的线性 luma」对「相机 JPEG 的编码 luma」分箱，850D 实测：
#       L_lin   JPEG 实测   sRGB 编码   DCP 曲线
#       0.013     0.042      0.115      0.003     ← 相机把暗部压得更狠
#       0.213     0.612      0.498      0.402     ← 相机把中调提得更高
#       0.312     0.783      0.595      0.553
#   相机是**很强的 S 形 + 中调提升**，而 DCP 曲线单独用会整体压暗（均值 83.7 vs
#   裸 sRGB 112.6 vs 相机 130.2）。原因：ACR 在 DCP 曲线之外还叠了 `LookTable`
#   与 PV5 影调 —— **DCP 曲线 ≠ 相机外观**。
#   ⇒ 正解是**从这张图自己的嵌入 JPEG 估出传递函数**（这正是"逐图拟合"的核心，
#     也是为什么我们把相机 JPEG 当真值）。DCP 曲线只作为"没有参考图时的先验"。

# 估计传递函数时的工作尺寸。512 已足够稳（实测 512 上的分箱中位数平滑单调），
# 而 2048 会慢 16 倍且更容易被对齐误差污染。
TONE_ESTIMATE_EDGE = 512
# 分箱数。64 箱 ≈ 每箱 4 个 8bit 码值，足够刻画 S 形又不至于抖。
TONE_BINS = 64

# ---------------------------------------------------------------- 拟合自检
# 按像素分箱取中位数的前提是**两张图空间对齐**。实测（2026-10-18，21 张）：
#   · CR3 的嵌入 JPEG vs 我们的解码：luma 相关 **0.76–0.99**（相差 1–2 px 取景）；
#   · DJI 的 DNG：**0.38–0.72** —— DNG 自带 `WarpRectilinear`/`GainMap`，
#     嵌入预览已经做过几何校正（视野约 1.05×），我们的解码没有 ⇒ 同一坐标
#     看的不是同一景物。
# ⚠ 光看相关系数**分不干净**：CR3 最低 0.761 已经碰到 DNG 最高 0.721。
# 所以判据不用相关系数，而用**拟合自身的误差**：
#   分位数（p1/p5/…/p95）与空间对齐无关 —— 把拟合曲线在这些分位上的输出，
#   与"相机同分位的编码值"比，差太大就说明这次按像素拟合是假的。
# 实测：对齐的 6 张 CR3 最大偏差 **≤0.012**；DJI 三张 **0.20–0.53**。
# 阈值 0.06（≈15 个码值）离两边都很远。
# 相关系数仍记进 `LAST_TONE_FIT` 供诊断脚本看，但**不参与决策**。
TONE_FIT_MISMATCH_MAX = 0.06
# 自检取的分位（避开 0/100：极端分位由噪点决定）。
TONE_FIT_CHECK_QUANTILES = (1.0, 5.0, 25.0, 50.0, 75.0, 95.0)

# 分位匹配的分位区间与点数。端点 0.2/99.8 而不是 0/100：极端分位由噪点决定，
# 拍进曲线会把黑场/白场拉飞（这正是"暗部溢出"最容易被放大的地方）。
# 端点 (0,0)/(1,1) 仍由 `_estimate_base_quantile` 补，保证纯黑纯白映射不变。
QUANTILE_Q_LO = 0.2
QUANTILE_Q_HI = 99.8
QUANTILE_POINTS = 128

# 最近一次拟合的诊断信息（`tools/eval_tone.py` / build 探针读它，产品逻辑不依赖）。
LAST_TONE_FIT: dict[str, float | str] = {
    "mode": "pixel", "corr": float("nan"), "mismatch": float("nan"),
}


def _luma(rgb: np.ndarray) -> np.ndarray:
    """Rec.709 亮度权重（工作空间就是线性 sRGB，这组系数正好是它的亮度）。"""
    return rgb @ np.array([0.2126, 0.7152, 0.0722], dtype=np.float64)


def _resize_rgb_float(rgb: np.ndarray, size: tuple[int, int]) -> np.ndarray:
    """把 float RGB 缩到 `size=(w,h)`（面积平均）。

    ⚠ **两张图必须缩到同一个目标尺寸**，不能用"各自按步长抽样再裁到最小"：
      首帧是 1068×1600、管线是 1367×2048，步长抽样会得到 400×267 与 512×341，
      再 `min()` 裁切就变成"两幅图取不同区域比较"——曲线会被算歪（且看不出来）。
      两张图来自同一张传感器数据、长宽比相同，所以**强制同一尺寸即天然对齐**。
      逐通道走 PIL 的 `mode="F"`（float32）：`mode="RGB"` 是 8 bit，会静默降级。
    """
    from PIL import Image

    planes = [
        np.asarray(
            Image.fromarray(np.ascontiguousarray(rgb[..., i], dtype=np.float32), mode="F")
            .resize(size, Image.Resampling.BOX),
            dtype=np.float64,
        )
        for i in range(3)
    ]
    return np.stack(planes, axis=-1)


# ---------------------------------------------------------------- 高光肩部
#
# 目标：把「拟合曲线自己撞到 1.0」的那一段换成 **C1 连续**的肩部。
#
# 旧实现为什么会有"拐角"（2026-10-18 实测，`_G4A1590`，数字见 build/_shoulder_probe.py）：
#   `out = max(base, rolled)`，`rolled = knee_y + (1−knee_y)·t³`。
#   ① 膝点处 `rolled'(0) = 0`，而 `base'(knee_x) > 0` ⇒ 交点两侧斜率不连续；
#   ② **峰值处 `rolled'(1) = 3(1−knee_y)/W ≠ 0`**，随后被 `min(·, 1)` 硬切成 0
#      ⇒ 实测斜率 3.94 → 0.40、切线转角 **+53.9°**。画面上就是"亮部一路陡升、
#      突然折成一片死白"；`t³` 还把这段压缩挤到最亮处（前段几乎不动、后段陡升）。
#
# 新构造（立方 Hermite，三个约束同时满足）：
#   A  = 1 − base(k)     肩部余量
#   s0 = base'(k)        膝点处基曲线斜率（分段线性 ⇒ 取所在线段斜率）
#   W  = peak − k        肩部宽度
#   m0 = s0·W/A          归一化起点斜率
#   H(t) = knee_y + A·[ m0·(t³−2t²+t) + (3t²−2t³) ]，t = (x−k)/W
#   ⇒ H(0)=knee_y 且 H'(0)/W = s0（值与斜率都接上 ⇒ 膝点 C1）
#      H(1)=1 且 H'(1)=0（切向饱和 ⇒ 与后面的纯白段也 C1）
#   m0 ∈ [0, 3] 时 H'(t) ≥ 0（Fritsch–Carlson 单调条件）⇒ 整段单调。
#   ⚠ 用户提议的 `1 − A(1−t)^P` 只有 P ≥ 1 时端部斜率才为 0，而实测
#     P = s0·W/A = 0.07（`IMG_2509`）… 2.05（`IMG_0654`），18 张里 **11 张 < 1**
#     ⇒ 端部斜率会变成**无穷大**（反而多一个拐角）。Hermite 在 m0 < 1 时同样单调、
#     端部斜率仍为 0，所以最终用 Hermite（m0 的数值见 build/_shoulder_verify.py）。
ROLLOFF_KNEE = 0.90          # 肩部起点的编码亮度（只动最亮 10%）
ROLLOFF_POWER = 3.0          # 【deprecated】旧滚降幂次，仅 build/ 历史对照脚本引用
SHOULDER_MAX_TANGENT = 3.0   # Hermite 单调上界：m0 > 3 会先冲过 1.0 再回落
SHOULDER_EXTRA_SAMPLES = 48  # 肩部局部加密点数（见 `_shoulder_grid`）


def _shoulder_grid(knee_x: float, peak_x: float) -> np.ndarray:
    """输出曲线的 x 采样：均匀 257 点 + 肩部局部加密。

    ⚠ 为什么必须加密：曲线是以**采样点**交给渲染的（`pipeline.build_luma_lut`
      用 `np.interp` 在 knots 之间线性插值），所以"解析上 C1"不等于"渲染上 C1"。
      257 点均匀网格的步长是 1/256 = 0.0039，而窄肩部宽度可以只有 0.017
      （`_G4A1641`）⇒ 整条肩部只剩 4 段折线，插值会把 C1 重新变成折线。
      实测：`_G4A1641` 不加密时肩部 max|Δslope| 仍有 **2.93**，加密后 0.55。
    """
    base = np.linspace(0.0, 1.0, 257)
    if SHOULDER_EXTRA_SAMPLES > 0:
        extra = np.linspace(float(knee_x), float(peak_x), SHOULDER_EXTRA_SAMPLES + 2)
        base = np.unique(np.concatenate([base, extra]))
    return base


def _polyline_slope(x: np.ndarray, y: np.ndarray, xs: np.ndarray) -> np.ndarray:
    """分段线性曲线在 `xs` 处的**左导数**（取包含该点的线段的斜率）。

    膝点落在某个线段内部时，这就是接合点左侧的斜率；取左导数才能保证接合后 C1。
    """
    if x.size < 2:
        return np.zeros_like(np.asarray(xs, dtype=np.float64))
    seg = np.diff(y) / np.diff(x)
    index = np.clip(np.searchsorted(x, xs, side="left") - 1, 0, seg.size - 1)
    return seg[index]


def _shoulder_knee(
    x: np.ndarray,
    y: np.ndarray,
    peak_x: float,
) -> tuple[float, float]:
    """肩部起点：基曲线走到 `ROLLOFF_KNEE` 的位置；峰值更靠内时压到峰值内侧。

    `knee_y` 一律取**基曲线自身**在该 x 的值（不是硬拍成 `ROLLOFF_KNEE`），
    否则接合点两侧值不等，从源头就破坏了连续性。
    """
    knee_x = float(np.interp(ROLLOFF_KNEE, y, x))
    if knee_x >= peak_x:
        # 相机大面积裁切（峰值分位 < 0.90 的 x）⇒ 膝点压到峰值内侧。
        # 与旧实现同口径；C1 肩部对 W 没有下限要求（W 小只是更陡）。
        knee_x = float(peak_x) * 0.90
    return knee_x, float(np.interp(knee_x, x, y))


def _shoulder_plan(
    lin: np.ndarray,
    ref: np.ndarray,
    x: np.ndarray,
    y: np.ndarray,
) -> tuple[float, float, float]:
    """肩部三要素 `(knee_x, knee_y, peak_x)`：`estimate_tone_curve` 与诊断脚本共用。

    峰值口径：相机 JPEG 里「最大通道到白」的像素比例 `clip_frac` ⇒ 取我们 `lin`
    的同一分位。⚠ 必须按**最大通道**数（踩过）：按 luma 会把 4.78% 数成 0.5%，
    峰值定得太高，肩部形同虚设。
    """
    ref_max = np.max(ref, axis=-1)
    clip_frac = float(np.mean(ref_max >= 0.995))
    clip_frac = min(max(clip_frac, 0.004), 0.35)
    lin_max = np.max(lin, axis=-1)
    peak_x = float(np.percentile(lin_max, 100.0 * (1.0 - clip_frac)))
    knee_x, knee_y = _shoulder_knee(x, y, peak_x)
    # 肩部至少要有一格宽度，否则退化成阶跃（只在极端裁切时发生）。
    peak_x = float(np.clip(peak_x, knee_x + 1e-3, 1.0))
    return knee_x, knee_y, peak_x


def _shoulder_curve(
    dense: np.ndarray,
    base: np.ndarray,
    x: np.ndarray,
    y: np.ndarray,
    knee_x: float,
    knee_y: float,
    peak_x: float,
) -> np.ndarray:
    """把 `[knee_x, peak_x]` 换成 C1 立方 Hermite 肩部，其余保持 `base` / 纯白。

    连续性：见上方推导（H(0)=base(knee_x)、H'(0)=base'(knee_x)、H(1)=1、H'(1)=0）。
    单调性：`m0` 夹到 `[0, SHOULDER_MAX_TANGENT]`，此时 H'(t) ≥ 0 恒成立。
    """
    width = float(peak_x) - float(knee_x)
    room = 1.0 - float(knee_y)
    if width <= 0.0 or room <= 0.0:
        return base
    s0 = float(_polyline_slope(x, y, np.asarray([knee_x], dtype=np.float64))[0])
    m0 = float(np.clip(s0 * width / room, 0.0, SHOULDER_MAX_TANGENT))
    t = np.clip((dense - knee_x) / width, 0.0, 1.0)
    t2 = t * t
    t3 = t2 * t
    shoulder = float(knee_y) + room * (m0 * (t3 - 2.0 * t2 + t) + (3.0 * t2 - 2.0 * t3))
    return np.where(dense < knee_x, base, np.where(dense <= peak_x, shoulder, 1.0))


def _tone_inputs(
    linear_rgb: np.ndarray,
    reference_rgb: np.ndarray,
) -> tuple[np.ndarray, np.ndarray] | None:
    """两张图缩到**同一个**估计尺寸（512 宽），返回 `(lin, ref)`。

    ⚠ 必须同一个目标尺寸（见 `_resize_rgb_float` 的 ⚠），否则两幅图在比较不同的区域。
    """
    if linear_rgb is None or reference_rgb is None:
        return None
    lin_src = np.asarray(linear_rgb, dtype=np.float64)
    ref_src = np.asarray(reference_rgb, dtype=np.float64)
    if lin_src.ndim != 3 or ref_src.ndim != 3 or lin_src.shape[2] < 3 or ref_src.shape[2] < 3:
        return None
    # 目标尺寸按**参考图**的长宽比算（两张图长宽比相同；参考图是我们显示的那张）。
    target_w = TONE_ESTIMATE_EDGE
    target_h = max(32, round(target_w * ref_src.shape[0] / max(1, ref_src.shape[1])))
    lin = _resize_rgb_float(lin_src[..., :3], (target_w, target_h))
    ref = _resize_rgb_float(ref_src[..., :3], (target_w, target_h))
    return lin, ref


def _estimate_base(
    lin: np.ndarray,
    ref: np.ndarray,
) -> tuple[np.ndarray, np.ndarray] | None:
    """分箱中位数 → 单调 → 端点补齐，得到**基线传递函数**的稀疏节点 `(x, y)`。

    只做"最朴素的估计"：不做任何曲线形状约束（两次整条曲线级的尝试都被用户判为更差，
    见 `estimate_tone_curve` 末尾）。高光肩部在调用方另做，且**只替换高光段**。
    """
    lin_luma = _luma(lin)
    ref_luma = np.clip(_luma(ref), 0.0, 1.0)
    valid = np.isfinite(lin_luma) & (lin_luma >= 0.0) & (lin_luma <= 1.5)
    lin_luma = np.clip(lin_luma[valid], 0.0, 1.0)
    ref_luma = ref_luma[valid]
    if lin_luma.size < 2000:
        return None

    edges = np.linspace(0.0, 1.0, TONE_BINS + 1)
    index = np.clip(np.digitize(lin_luma, edges) - 1, 0, TONE_BINS - 1)
    xs: list[float] = [0.0]
    ys: list[float] = [0.0]
    min_count = max(32, lin_luma.size // (TONE_BINS * 8))
    for b in range(TONE_BINS):
        values = ref_luma[index == b]
        if values.size < min_count:
            continue
        xs.append(float(0.5 * (edges[b] + edges[b + 1])))
        ys.append(float(np.median(values)))
    if len(xs) < 4:
        return None
    x = np.asarray(xs, dtype=np.float64)
    y = np.maximum.accumulate(np.asarray(ys, dtype=np.float64))
    # 端点：线性 0 映射到编码 0。
    if x[0] > 0.0:
        x = np.insert(x, 0, 0.0)
        y = np.insert(y, 0, 0.0)
    if x[-1] < 1.0:
        x = np.append(x, 1.0)
        y = np.append(y, 1.0)
    return x, y


def _quantile_mismatch(
    x: np.ndarray,
    y: np.ndarray,
    lin: np.ndarray,
    ref: np.ndarray,
) -> float:
    """拟合曲线的**分位自检误差**：曲线在若干分位上的输出 vs 相机同分位的编码值。

    为什么要这个而不是相关系数：相关系数只说明"两张图像不像"，而这里要回答的是
    "这次拟合出来的曲线在**全局位置**上对不对"。分位数互相对齐不依赖几何 ——
    两张图整体错开 5% 也照样成立。实测对齐的 CR3 偏差 ≤0.012、几何错位的 DNG
    0.20–0.53，两者差一个数量级，判据非常干净。
    """
    lin_luma = np.clip(_luma(lin), 0.0, 1.0).ravel()
    ref_luma = np.clip(_luma(ref), 0.0, 1.0).ravel()
    worst = 0.0
    for q in TONE_FIT_CHECK_QUANTILES:
        xq = float(np.percentile(lin_luma, q))
        yq = float(np.percentile(ref_luma, q))
        worst = max(worst, abs(float(np.interp(xq, x, y)) - yq))
    return worst


def _luma_correlation(lin: np.ndarray, ref: np.ndarray) -> float:
    """两张图 luma 的**皮尔逊相关**（同一坐标系下逐像素）—— 对齐检测用。

    为什么需要它：`_estimate_base` 是"按我们的 luma 分箱、取相机同像素的中位数"，
    这个估计量的前提是**两张图空间对齐**（同一坐标看的是同一景物）。一旦不对齐，
    每箱里的样本就退化成随机抽样，中位数会收敛到**全局中位数**而不是条件中位数
    —— 曲线于是变成一条"从 (0,0) 直冲到全局中位数"的直线（实测 DJI 0030 暗部被
    抬到编码 0.39 ≈ 99 级，整幅发灰、黑场消失）。
    """
    a = _luma(lin).ravel()
    b = _luma(ref).ravel()
    a = a - a.mean()
    b = b - b.mean()
    den = float(np.sqrt(float((a * a).sum()) * float((b * b).sum())))
    if not np.isfinite(den) or den <= 0.0:
        return 0.0
    return float((a * b).sum() / den)


def _estimate_base_quantile(
    lin: np.ndarray,
    ref: np.ndarray,
) -> tuple[np.ndarray, np.ndarray] | None:
    """**分位匹配**：我们的线性 luma 分位 → 相机编码 luma 同分位。

    与 `_estimate_base` 的唯一区别：**不要求空间对齐**。分位数只依赖各自的
    直方图，所以两张图哪怕几何错开 5%（DNG 就是这样），映射依然成立。

    为什么这是"对"的而不是凑合：影调曲线本来就是**全局单调映射**，
    对齐良好时"分箱中位数"与"分位匹配"几乎等价 —— 实测 6 张 CR3 上
    p1/p5/p50/p95 四条分位的偏差 ≤ 0.008（见 `estimate_tone_curve` 上方注释）；
    对齐差时前者失效、后者仍然正确。
    """
    lin_luma = np.clip(_luma(lin), 0.0, 1.0).ravel()
    ref_luma = np.clip(_luma(ref), 0.0, 1.0).ravel()
    if lin_luma.size < 2000:
        return None
    qs = np.linspace(QUANTILE_Q_LO, QUANTILE_Q_HI, QUANTILE_POINTS)
    x = np.percentile(lin_luma, qs)
    y = np.percentile(ref_luma, qs)
    # 单调化 + 去重（重复的 x 会让 `np.interp` 取到不确定的一支）
    x = np.maximum.accumulate(x)
    y = np.maximum.accumulate(y)
    keep = np.concatenate([[True], np.diff(x) > 1e-7])
    x, y = x[keep], y[keep]
    if x.size < 4:
        return None
    if x[0] > 0.0:
        x = np.insert(x, 0, 0.0)
        y = np.insert(y, 0, 0.0)
    if x[-1] < 1.0:
        x = np.append(x, 1.0)
        y = np.append(y, 1.0)
    return x.astype(np.float64), y.astype(np.float64)


def estimate_tone_curve(
    linear_rgb: np.ndarray,
    reference_rgb: np.ndarray,
) -> tuple[np.ndarray, np.ndarray] | None:
    """从「我们的线性值」与「相机 JPEG 的编码值」估出一条单调、C1 的传递函数。

    `linear_rgb`   : 线性 sRGB，float32，0–1（可以 >1，内部会裁）
    `reference_rgb`: 相机 JPEG 解出来的 **编码值 0–1**（同一张图、同方向）

    返回 `(x, y)`：x = 线性输入（0–1），y = 编码输出（0–1）。失败返回 `None`
    （例如有效像素太少）。

    做法：
      1. 两边都缩到**同一个** 512 宽的目标尺寸（见 `_tone_inputs`）；
      2. 先按像素分箱取中位数拟一条基线（`_estimate_base`，条件中位数，信息量最大），
         再用**分位自检**（`_quantile_mismatch`）确认这条基线没被几何错位骗了：
         · 自检通过（对齐的 CR3，偏差 ≤0.012）→ 用它；
         · 自检失败（DNG，偏差 0.20–0.53）→ 退到**分位匹配**
           （`_estimate_base_quantile`，只看直方图、与几何无关）；
      3. 强制单调 + 端点补齐；
      4. 高光段换成 **C1 立方 Hermite 肩部**（`_shoulder_curve`，公式见文件上方）。

    ⚠⚠ 分支②是 2026-10-18 用户报「黑色部分也有溢出」的根因修复：
      DJI DNG 的 `OpcodeList3` 带 `WarpRectilinear`/`GainMap`，**嵌入预览已经做过
      几何校正**（视野约 1.05×），而我们的解码没有 ⇒ 同一坐标不是同一景物。
      按像素配对的中位数于是退化成噪声，暗部被抬到编码 0.39（≈99 级），
      整幅发灰、黑场消失（实测 p0.1：相机 8.6 / 我们 98.2）。
      换成分位匹配后 p0.1 = 8.9、p50 = 110.8（相机 111.8），逐分位对齐。
    """
    pair = _tone_inputs(linear_rgb, reference_rgb)
    if pair is None:
        return None
    lin, ref = pair
    # ② 先按像素拟合（信息量最大），再用**分位自检**确认它没被几何错位骗了。
    corr = _luma_correlation(lin, ref)
    mode = "pixel"
    base_knots = _estimate_base(lin, ref)
    mismatch = (float("nan") if base_knots is None
                else _quantile_mismatch(base_knots[0], base_knots[1], lin, ref))
    if base_knots is None or mismatch > TONE_FIT_MISMATCH_MAX:
        # 几何错位（DNG 的 WarpRectilinear/GainMap）—— 换成分位匹配。
        q = _estimate_base_quantile(lin, ref)
        if q is not None:
            base_knots = q
            mode = "quantile"
        elif base_knots is None:
            return None
    LAST_TONE_FIT.update({"mode": mode, "corr": corr, "mismatch": mismatch})
    x, y = base_knots
    # ---- 高光肩部：C1（2026-10-18 第四次，公式见文件上方「高光肩部」段）----
    # 端点的**口径不变**（这样 clip/mean 的变化只来自"路径"，不来自挪动终点）：
    #   膝点 = 基曲线走到 ROLLOFF_KNEE 的位置；峰值 = 相机裁切比例对应的线性分位。
    # 只改一件事：膝点到峰值之间不再 `max(base, t³ 滚降)`，而是**替换**成
    # 与基曲线值/斜率都相等、在峰值处切向饱和的立方 Hermite。
    # ⚠ 裁切比例必须按**最大通道**数（踩过）：按 luma 会把 4.78% 数成 0.5%，
    #   峰值定太高，肩部形同虚设。
    # ⚠ 试过 ACES filmic 参数化 S 曲线（双参数拟合）：房檐 1.3% vs 13.3%、
    #   2509 均值 +8.3 ⇒ 已回退，不采用。
    knee_x, knee_y, peak_x = _shoulder_plan(lin, ref, x, y)
    if peak_x > knee_x + 1e-3 and knee_y < 1.0:
        dense = _shoulder_grid(knee_x, peak_x)
        base = np.interp(dense, x, y)
        out = _shoulder_curve(dense, base, x, y, knee_x, knee_y, peak_x)
        x_out, y_out = dense, np.maximum.accumulate(np.minimum(out, 1.0))
    else:
        x_out, y_out = x, y
    # ---- 端到端自检：把成品曲线作用到线性亮度上，与参考的编码亮度分位比一比 ----
    gap = _tone_quantile_gap(x_out, y_out, lin, ref)
    LAST_TONE_FIT["gap"] = gap
    if gap > TONE_SANE_MAX:
        # **宁可不给曲线**：`knots=None` 时管线走普通 sRGB 编码（LibRaw 那种"朴素但
        # 正确"的画面）。给出一条塌掉的曲线才是真正的灾难（实测画面塌成白色）。
        return None
    return x_out, y_out


#: 成品影调曲线的**端到端**允许偏差（编码域 0–1，取分位最大偏差）。
#: 实测正常 CR3 在 0.02–0.05；DJI DNG 那条塌掉的曲线是 **0.69**。
TONE_SANE_MAX = 0.12


def _tone_quantile_gap(
    x: np.ndarray,
    y: np.ndarray,
    lin: np.ndarray,
    ref: np.ndarray,
) -> float:
    """把成品影调曲线作用到线性亮度上，与参考的**编码亮度分位**比一比。

    为什么必须有这道自检（2026-10-19 实测，用户报"图被渲染成废图"）
    ---------------------------------------------------------------
    `DJI_20241029170613_0049_D.DNG` 的相机嵌入 JPEG 与我们的解码在几何上对不上
    （亮度相关只有 **0.347**，"两张画"）。在这种前提下，逐格中位数拟合
    `_estimate_base` 会产出一条把线性 p50=0.0415 映射到编码 **0.92** 的曲线 ——
    普通 sRGB 编码本该是 **0.23**，于是画面**塌成白色**（实测 p50 0.92 vs 相机 0.24，
    而解码本身是正常的：线性 luma p50 0.0415、普通编码 p50 0.23）。

    已有的 `_quantile_mismatch` 只检查**基曲线**，挡不住成品曲线（加了肩部之后）；
    这条端到端检查才是最后一道闸 —— 过不了就返回 None（管线退回普通 sRGB 编码，
    就是 LibRaw 那种"朴素但正确"的画面）。

    返回分位最大偏差（编码域 0–1）。
    """
    luma = np.asarray(lin, np.float64)[..., :3] @ np.array([0.2126, 0.7152, 0.0722])
    mapped = np.interp(luma.ravel(), x, y)
    ref_luma = (np.asarray(ref, np.float64)[..., :3]
                @ np.array([0.2126, 0.7152, 0.0722])).ravel()
    qs = (1.0, 5.0, 25.0, 50.0, 75.0, 95.0)
    return float(np.max(np.abs(np.percentile(mapped, qs) - np.percentile(ref_luma, qs))))


# ------------------------------------------------------------ 颜色层（饱和度）
#
# 影调对上之后剩下的差异主要是**饱和度**。实测（留出验证，2026-10-18）：
#   850D：相机在中高调比我们饱和得多（增益 1.0/0.9/1.35/1.6/1.85），
#         ΔE76 5.35 → **4.44（改善 17%）**；
#   R5II：拟出来的增益乱跳（0.6/0.7/0.5/0.5/1.1），留出只改善 **2%** ——
#         那张图的问题不在颜色，而在**参考 JPEG 与 LibRaw 解码取景差 2 px**
#         （实测最佳平移 dy=2 dx=1），所以按像素拟合到的是错位噪声。
#   ⇒ **必须带闸门**：留出改善不到 `COLOR_MIN_IMPROVEMENT` 就退回恒等，
#     宁可"不修"也不要"按错位噪声乱修"（这比过拟合更危险：它会把画面调歪）。
#
# ⚠ 这层故意只用 **5 个明度带**（我们对 C* 的既有参数化），不用色相扇区：
#   12 扇区在低饱和图上增益会跳成 0.4~1.05 的乱码（R5II 实测），那是拟合噪声。
COLOR_BAND_EDGES = (0.0, 0.2, 0.4, 0.6, 0.8, 1.0)
COLOR_MIN_IMPROVEMENT = 0.10

# ---------------------------------------------------------------- 色相层的明度维
#
# 为什么色相层的增益要分**明度带**（2026-10-18 实测）：
#   彩度缺口不是均匀的，它随明度变化。`_G4A1590` 叠完 12×1 色相层之后各带
#   C*（我方/相机）是：L* 0–25 **0.74**、25–60 **0.67**、60–80 0.84、80–90 0.91、
#   90+ 0.94 —— 单一增益只能取一个折中值，暗部过冲、亮部不足。
#   允许 (扇区 × 明度带) 各自给增益后，留出 dE 从 4.486 降到 **4.430**（12×3），
#   全分辨率 dE 5.163 → **5.090**、C* 比 1.03 → **1.00**。
#   ⚠ 增益本身贡献不大（−1.4%），真正的 dE 大头在搜索网格（见 `_fit_hue_cell`），
#     所以两处都改；只加维度不改搜索，画质几乎不动。
HUE_BAND_L = (25.0, 60.0)      # L* 带边界 → 3 段（0–25 / 25–60 / 60–∞）
HUE_GAIN_LO = 0.6              # 增益下限（再低就是把颜色抽干）
HUE_GAIN_HI = 2.6              # 增益上限。实测最优增益到过 2.33（蓝扇区），
                               # 旧实现的可达上限只有 1.65 ⇒ 系统性地补不够。
HUE_MIN_CELL = 500             # 单元格最少样本数，不足就退化（宁可不改）
HUE_C_RATIO_MAX = 1.15         # 防过饱和护栏：单元格平均 C* 不得超过相机的 1.15 倍。
                               # 闸门只看"留出 dE 有改善"，而 dE 可以被"色相错位、
                               # 靠加饱和去凑"骗过 —— `_MG_4407` 实测：留出只改善
                               # 10.6%（贴闸门）、dh 在 −44…+36 乱跳、暗部本来就比
                               # 相机饱和（比 1.21），拟合却还要再 ×2.24 ⇒ 全图 C*
                               # 比 1.00 → 1.14、dE 反而 16.36 → 16.64。
HUE_BAND_MAX_STEP = 0.35       # 相邻明度带的增益最大跳变。渲染端在 L* 25/60 处是
                               # **硬切带**，跳变太大会在平滑渐变上留一条横向色带：
                               # 实测 18 张里最大跳变 **1.10**（`_G4A1604` 扇区 2），
                               # 限到 0.35 之后仍有 18/18 的 dE 改善（见报告表）。
HUE_DH_COARSE = 4.0            # dh 粗搜索步长（度）
HUE_DH_FINE = 1.0              # dh 细搜索步长（度）
HUE_DH_LIMIT = 40.0            # dh 搜索范围 ±40°
# 空扇区（整扇区都没拟合成功）是否按圆周插值补齐。见 `_fill_empty_sectors`：
# 不补的话，渲染端的扇区插值会把**已拟合扇区**的增益稀释掉（天空 1.99 → 实际 1.33），
# 画面发灰。实测 `IMG_7478`：彩色 dE 12.05→10.68、dC* −5.73→−3.60。
HUE_FILL_EMPTY = True
# 填充时是否也插值**色相旋转** `dh`。默认 False：
#   `dh` 留在 0 是无害的（渲染端插值把它淡向 0 ⇒ 这一段"少转一点"，不会错转）；
#   而把 `dh` 一起插值会**把没建模的真实颜色按错误方向旋转**：
#   实测 `IMG_4241` 彩色 dE 14.01 → 16.03、dC* −1.96 → −8.86（明显变差）。
#   只填增益：`IMG_4241` 不再变差，`IMG_7478` 的 dC* −5.75 → −3.9 仍然拿得到。
HUE_FILL_DH = False

# 几何错位阈值（2026-10-18，与影调那条**分开**判）：
#   扇区/明度带级的拟合靠"同像素对应"，几何一错位就成了噪声 —— 实测 DJI 0030
#   原始色相被拧成 +19°（茶田发黄绿），而相机只差几度。
#   末路只做**全局 C* 增益**：全图分位是分布量，不依赖对齐。
# 实测相关：CR3 0.761–0.990；DNG 0.378–0.721。阈值取 0.75（两侧各留 ~0.03）。
# ⚠ 判错的代价很小：错走扇区路 = 颜色偏一点；错走全局路 = 少一点分区精度。
HUE_ALIGN_MIN = 0.75
# 全局增益只统计"真的有色"的像素（C* > 3 排除中性灰），否则一堆灰会把中位拉到 0。
HUE_GLOBAL_C_MIN = 3.0


def _luma709(rgb: np.ndarray) -> np.ndarray:
    return rgb @ np.array([0.2126, 0.7152, 0.0722], dtype=np.float64)


def _rgb_to_lab(rgb01: np.ndarray) -> np.ndarray:
    """sRGB 编码 0–1 → Lab(D65)。只用于**估计**，不进渲染热路径。"""
    v = np.clip(rgb01, 0.0, 1.0)
    lin = np.where(v <= 0.04045, v / 12.92, ((v + 0.055) / 1.055) ** 2.4)
    m = np.array(
        [
            [0.4124564, 0.3575761, 0.1804375],
            [0.2126729, 0.7151522, 0.0721750],
            [0.0193339, 0.1191920, 0.9503041],
        ]
    )
    xyz = lin @ m.T
    t = xyz / np.array([0.95047, 1.0, 1.08883])
    d = 6.0 / 29.0
    f = np.where(t > d ** 3, np.cbrt(t), t / (3 * d * d) + 4.0 / 29.0)
    return np.stack(
        [116 * f[..., 1] - 16, 500 * (f[..., 0] - f[..., 1]), 200 * (f[..., 1] - f[..., 2])],
        axis=-1,
    )


def _lch(lab: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Lab → `(L*, C*, h°)`，h 归一到 `[0, 360)`。"""
    L = lab[..., 0]
    C = np.hypot(lab[..., 1], lab[..., 2])
    H = (np.degrees(np.arctan2(lab[..., 2], lab[..., 1])) + 360.0) % 360.0
    return L, C, H


def _global_gain_layer(
    ours: np.ndarray,
    ref: np.ndarray,
) -> tuple[np.ndarray, np.ndarray] | None:
    """**降级层**：只补一个全局饱和度增益，`dh = 0`、12×3 增益全等于同一个 g。

    为什么需要它（2026-10-18，与「暗部溢出」同一根因）：扇区/明度带的拟合靠
    "同像素对应"，而 DNG 的嵌入预览做过几何校正（`WarpRectilinear`/`GainMap`），
    与我们解码错开约 5% ⇒ 对应关系退化成随机配对，拟合出的**色相旋转就是噪声**
    （实测 DJI 0030 把茶田拧成 +19°，肉眼是黄绿蒙层）。

    但"相机比我们更饱和"是**分布量**，不依赖对齐：全图中位 C* 相机 25.0 /
    我们 13.2 ⇒ 只补这个公倍数、不做任何色相旋转，是几何修好之前最稳的折中。
    """
    lab_o = _rgb_to_lab(ours)
    lab_r = _rgb_to_lab(ref)
    _, c0, _ = _lch(lab_o)
    _, c1, _ = _lch(lab_r)
    m0 = c0 > HUE_GLOBAL_C_MIN
    m1 = c1 > HUE_GLOBAL_C_MIN
    if int(m0.sum()) < HUE_MIN_CELL or int(m1.sum()) < HUE_MIN_CELL:
        return None
    base = float(np.median(c0[m0]))
    want = float(np.median(c1[m1]))
    if base <= 1e-6:
        return None
    g = float(np.clip(want / base, HUE_GAIN_LO, HUE_GAIN_HI))
    gains = np.full((12, 1 + len(HUE_BAND_L)), g, dtype=np.float64)
    return np.zeros(12, dtype=np.float64), gains


def _hue_band(lab_l: np.ndarray) -> np.ndarray:
    """L* → 明度带号（0/1/2，边界见 `HUE_BAND_L`）。"""
    index = np.zeros(np.shape(lab_l), dtype=np.intp)
    for edge in HUE_BAND_L:
        index += lab_l >= edge
    return index


def _fit_hue_cell(
    l0: np.ndarray,
    c0: np.ndarray,
    h0: np.ndarray,
    l1: np.ndarray,
    c1: np.ndarray,
    h1: np.ndarray,
    dh_fixed: float | None = None,
) -> tuple[float, float, float]:
    """解一个单元格的 `(误差, dh, 增益)`：色相旋转 dh + 饱和度增益 g。

    为什么改成**解析增益**（2026-10-18 实测，`_G4A1590`）：
    `dE² = (ΔL)² + g²C0² − 2g·C0·C1·cos δ + C1²`（δ = h0 − dh − h1）对 g 是二次型
    ⇒ 固定 dh 时最优增益有闭式解 `g* = ΣC0·C1·cos δ / ΣC0²`。
    旧实现用「粗网格 {0.9,1.2,1.5} + 一次 ±0.15 精修」，可达上限只有 **1.65**，
    而实测最优增益可达 **2.3**（蓝扇区，相机 JPEG 比我们饱和一倍）⇒ 增益被网格
    卡住，全图彩度只补到 0.81（目标 1.0）。换解析解后同一张图留出 dE
    4.819 → **4.486**（改善 25.5% → **30.7%**），而且搜索次数更少（21+5+4 次
    一维搜索，旧实现是 30 次二维网格）。

    `dh_fixed` 给定时不搜 dh，只解增益（明度带的增益用扇区级 dh 定住，
    避免各带 dh 各跳一个值在 L* 边界上产生色相台阶）。
    """
    dl2 = (l0 - l1) ** 2
    c0sq = c0 * c0
    q2 = c1 * c1
    den = float(c0sq.sum())
    if den <= 1e-9:
        return float(np.sqrt(dl2 + q2).mean()), 0.0, 1.0

    def evaluate(dh_deg: float, gain: float | None = None) -> tuple[float, float]:
        cosd = np.cos(np.radians(h0 - h1 - dh_deg))
        g = float((c0 * c1 * cosd).sum() / den) if gain is None else float(gain)
        g = min(HUE_GAIN_HI, max(HUE_GAIN_LO, g))
        error = float(
            np.sqrt(dl2 + g * g * c0sq - 2.0 * g * c0 * c1 * cosd + q2).mean()
        )
        return error, g

    if dh_fixed is not None:
        best = evaluate(float(dh_fixed))
        chosen_dh = float(dh_fixed)
    else:
        best = None
        chosen_dh = 0.0
        for dh_deg in np.arange(-HUE_DH_LIMIT, HUE_DH_LIMIT + 1e-9, HUE_DH_COARSE):
            error, _ = evaluate(float(dh_deg))
            if best is None or error < best[0]:
                best, chosen_dh = (error, 0.0), float(dh_deg)
        start = chosen_dh - HUE_DH_COARSE
        stop = chosen_dh + HUE_DH_COARSE
        for dh_deg in np.arange(start, stop + 1e-9, HUE_DH_FINE):
            error, _ = evaluate(float(dh_deg))
            if error < best[0]:
                best, chosen_dh = (error, 0.0), float(dh_deg)
        best = evaluate(chosen_dh)
    # 解析增益最小化的是**平方误差**，闸门看的是平均 dE ⇒ 在 g* 附近再走两步。
    for step in (-0.2, -0.1, 0.1, 0.2):
        error, gain = evaluate(chosen_dh, best[1] + step)
        if error < best[0]:
            best = (error, gain)
    return best[0], chosen_dh, best[1]


def _cell_gain_caps(
    l0: np.ndarray,
    c0: np.ndarray,
    c1: np.ndarray,
    sector: np.ndarray,
    band: np.ndarray,
    n_bands: int,
) -> np.ndarray:
    """每个「扇区 × 明度带」单元格的增益上限（防过饱和护栏）。

    分母必须用**整个单元格**，不能用拟合时选中的高饱和子集：增益会施加到这个
    单元格的**每一个**像素（含大量近中性像素），只盯着"相机彩度>10"的像素去定
    增益，整幅图的平均 C* 就会冲过相机。实测 `_MG_4407`（暗部本来就比相机艳）：
    筛选子集里解出的增益 2.24 让全图 C* 比 1.00 → **1.14**、dE 反而变差。

    上限只**压上不抬下**（`max(1.0, …)`）：护栏的职责是"不许比相机更艳 15%"，
    不许把它变成一台去饱和机器 —— 该减饱和时交给 dE 最优解自己决定。
    """
    cell = sector * n_bands + band
    total = 12 * n_bands
    pop = (l0 > 1.0) & (l0 < 99.0)
    counts = np.bincount(cell[pop], minlength=total)
    sum0 = np.bincount(cell[pop], weights=c0[pop], minlength=total)
    sum1 = np.bincount(cell[pop], weights=c1[pop], minlength=total)
    caps = np.full(total, HUE_GAIN_HI, dtype=np.float64)
    ok = (counts > 200) & (sum0 > 1e-6)
    caps[ok] = np.minimum(HUE_GAIN_HI, HUE_C_RATIO_MAX * sum1[ok] / sum0[ok])
    return np.maximum(1.0, caps)


def _fill_empty_sectors(
    dh: np.ndarray,
    gains: np.ndarray,
    sector_has_fit: np.ndarray,
) -> None:
    """把**没有任何单元格拟合成功**的扇区，按圆周线性插值补上（就地改 `dh`/`gains`）。

    为什么必须补（2026-10-18 实测，`IMG_7478` 故宫，用户报"颜色发灰，WPS 都比我们好"）
    ---------------------------------------------------------------------------
    渲染端在**复数系数**上做扇区插值（`_apply_hue_layer_f` 的 `tab`），这是对的
    （矩阵插值才连续），但它有个副作用：**相邻扇区 g=1.0 时，插值结果的模长
    小于 g** —— `|(1−t)·1 + t·g·e^{iΔ}| < g`。

    而"没拟合成功"的扇区（512 分辨率 + `HUE_MIN_CELL=500`，小色域很容易凑不够）
    原来就留在 1.0 ⇒ 每个已拟合扇区都被左右两个 1.0 拽下来：
        天空扇区解出 1.99，画面上只剩 **1.33**；全图 52.6% 的彩色像素
        兑现比只有查表值的 0.78；另外 18.6% 的彩色像素落在空扇区，完全不修。
    结果就是 dE76 10.38 / 彩色 12.05 / **dC* −5.73**（相机比我们艳 25%）。

    实测（同一张图，2048 全分辨率，vs 相机嵌入 JPEG）：
        不填  dE 10.38 彩色 12.05 | dC* −5.73 C*比 0.756 | 低通1/16 5.09 / 6.80
        填     dE  9.84 彩色 10.68 | dC* −3.60 C*比 0.847 | 低通1/16 4.30 / 5.01
    提高拟合分辨率**不能**替代它（768/1024/1536 实测更差：高频细节的错位反而毒害拟合）。

    ⚠ 只对"整扇区都没拟合"生效：那些扇区在**本图里本来就是罕见色**（<500 有效样本），
      给它一个"相邻色域平均"的先验，比留 1.0 更接近相机（机内 picture style 的
      饱和提升在色相环上是缓变的）。有数据的扇区一个字节都不动。
    """
    have = np.flatnonzero(sector_has_fit)
    if have.size == 0 or have.size == 12:
        return
    for index in range(12):
        if sector_has_fit[index]:
            continue
        lower = have[have < index]
        upper = have[have > index]
        if lower.size and upper.size:
            a, z = int(lower[-1]), int(upper[0])
            t = (index - a) / float(z - a)
        elif lower.size:
            a = int(lower[-1])
            z = int(have[0]) + 12
            t = (index - a) / float(z - a)
            z %= 12
        else:
            a = int(have[-1]) - 12
            z = int(have[0])
            t = (index - a) / float(z - a)
            a %= 12
        gains[index] = gains[a] + t * (gains[z] - gains[a])
        if HUE_FILL_DH:
            dh[index] = dh[a] + t * (dh[z] - dh[a])


def estimate_hue_layer(
    ours_rgb: np.ndarray,
    reference_rgb: np.ndarray,
) -> tuple[np.ndarray, np.ndarray] | None:
    """估「12 个色相扇区的色相旋转 + 逐（扇区 × 明度带）饱和度增益」。

    为什么必须有这一层（2026-10-18 实测，用户报"所有佳能 RAW 颜色偏得离谱"）：
    我们的拟合此前只修**影调 + 明度带饱和度**，从不修**色相**。而相机是用
    PictureStyle（Landscape/Portrait）渲染的，那本身就是一套**色相偏移**
    （实测红区 +50°、黄区 +2°、绿区 −14°），于是两边色相系统性错开。
    留出验证（训练/评估各一半像素）：`IMG_8607` ΔE76 **12.53 → 5.51（−56%）**、
    `IMG_2509` **4.99 → 2.57（−49%）**。这是本项目目前对"像相机"贡献最大的一层。

    返回 `(dh[12], gains[12, n_bands])`（`n_bands = len(HUE_BAND_L)+1 = 3`）；
    闸门不过返回 `None`（宁可不修）。

    ⚠ `gains` 的形状由 `(12,)` 扩到 `(12, 3)`，**渲染端两种都接受**
      （`pipeline._apply_hue_layer_f`），所以老调用点不会坏。
    """
    if ours_rgb is None or reference_rgb is None:
        return None
    ours_src = np.asarray(ours_rgb, dtype=np.float64)
    ref_src = np.asarray(reference_rgb, dtype=np.float64)
    if ours_src.ndim != 3 or ref_src.ndim != 3:
        return None
    target_w = TONE_ESTIMATE_EDGE
    target_h = max(32, round(target_w * ref_src.shape[0] / max(1, ref_src.shape[1])))
    ours = _resize_rgb_float(ours_src[..., :3], (target_w, target_h))
    ref = _resize_rgb_float(ref_src[..., :3], (target_w, target_h))
    # 几何错位 ⇒ 扇区级拟合不可信（靠同像素对应），降级成全局饱和度增益。
    if _luma_correlation(ours, ref) < HUE_ALIGN_MIN:
        return _global_gain_layer(ours, ref)
    lab_o = _rgb_to_lab(ours)
    lab_r = _rgb_to_lab(ref)

    l0, c0, h0 = _lch(lab_o)
    l1, c1, h1 = _lch(lab_r)

    rng = np.random.default_rng(20261019)
    train = rng.random(l0.shape) < 0.5

    def delta_e(lsc: np.ndarray, target: np.ndarray) -> np.ndarray:
        """LCh（已修正）与**对应参考切片**的 ΔE76。

        ⚠ `target` 必须和 `lsc` 同形状：早先版本固定拿整幅 `lab_r` 来比，
          传进来的是某个扇区的子集 ⇒ 广播失败抛 ValueError ⇒ 被上层 `except`
          吞掉变成"闸门拒绝"（2026-10-18 实测：所有图都被"拒绝"，其实是崩了）。
        """
        hh = np.radians(lsc[..., 2])
        corrected = np.stack(
            [lsc[..., 0], lsc[..., 1] * np.cos(hh), lsc[..., 1] * np.sin(hh)], axis=-1
        )
        return np.sqrt(((corrected - target) ** 2).sum(axis=-1))

    base = delta_e(np.stack([l0, c0, h0], axis=-1), lab_r)[~train].mean()

    n_bands = len(HUE_BAND_L) + 1
    # 扇区号取**我方**色相：渲染端只可能知道我方的色相（`_apply_hue_layer_f` 里
    # `arctan2(b, a)`），拟合必须用同一把尺子。早先按参考色相归属，而 dh 可以到
    # ±44° ⇒ 归属落在隔壁扇区，实测 `_G4A1590` 全分辨率 dE **5.396 → 5.100**（−5.5%）。
    sector = np.clip((h0 // 30.0).astype(np.intp), 0, 11)
    band = _hue_band(l0)          # 明度带同样用**我们的** L*（增益作用在我们的像素上）
    valid = (c1 > 10) & (l1 > 12) & (l1 < 95)

    dh = np.zeros(12, dtype=np.float32)
    gains = np.ones((12, n_bands), dtype=np.float32)
    fitted = np.zeros((12, n_bands), dtype=bool)
    caps = _cell_gain_caps(l0, c0, c1, sector, band, n_bands)
    for index in range(12):
        base_sel = train & (sector == index) & valid
        if int(base_sel.sum()) < HUE_MIN_CELL:
            continue
        # dh 是**扇区级**的（各带各解一个 dh 实测只多 0.011 dE，却会在 L* 边界
        # 上留下色相台阶 ⇒ 统一按整个扇区解）。
        _, rot, _ = _fit_hue_cell(
            l0[base_sel], c0[base_sel], h0[base_sel],
            l1[base_sel], c1[base_sel], h1[base_sel],
        )
        dh[index] = rot
        for band_index in range(n_bands):
            sel = base_sel & (band == band_index)
            if int(sel.sum()) < HUE_MIN_CELL:
                continue
            _, _, gain = _fit_hue_cell(
                l0[sel], c0[sel], h0[sel],
                l1[sel], c1[sel], h1[sel],
                dh_fixed=float(rot),
            )
            gains[index, band_index] = min(
                gain, float(caps[index * n_bands + band_index])
            )
            fitted[index, band_index] = True
        if not fitted[index].any():
            # 每个明度带都太薄 ⇒ 退化为**扇区统一增益**（旧行为），不留下台阶。
            _, _, gain = _fit_hue_cell(
                l0[base_sel], c0[base_sel], h0[base_sel],
                l1[base_sel], c1[base_sel], h1[base_sel],
                dh_fixed=float(rot),
            )
            gains[index, :] = min(
                gain, float(caps[index * n_bands: (index + 1) * n_bands].mean())
            )
            fitted[index, :] = True

    # 样本不足的带按同扇区已拟合带**线性插值**补齐：直接留在 1.0 会让增益在
    # L* 边界上从 2.19 跳到 1.00（实测 `_G4A1590` 橙扇区），画面上是一条横向色带。
    for index in range(12):
        have = np.flatnonzero(fitted[index])
        if have.size == 0 or have.size == n_bands:
            continue
        for band_index in range(n_bands):
            if fitted[index, band_index]:
                continue
            lower = have[have < band_index]
            upper = have[have > band_index]
            if lower.size and upper.size:
                a, z = int(lower[-1]), int(upper[0])
                t = (band_index - a) / float(z - a)
                gains[index, band_index] = (
                    gains[index, a] + t * (gains[index, z] - gains[index, a])
                )
            else:
                gains[index, band_index] = gains[index, int(have[0] if not lower.size else have[-1])]

    # 限制相邻带的增益跳变（见 `HUE_BAND_MAX_STEP`）：渲染端硬切带，跳变 = 可见色带。
    for index in range(12):
        for _ in range(2):
            for band_index in range(1, n_bands):
                ceiling = gains[index, band_index - 1] + HUE_BAND_MAX_STEP
                if gains[index, band_index] > ceiling:
                    gains[index, band_index] = ceiling
            for band_index in range(n_bands - 2, -1, -1):
                ceiling = gains[index, band_index + 1] + HUE_BAND_MAX_STEP
                if gains[index, band_index] > ceiling:
                    gains[index, band_index] = ceiling

    corrected = np.stack(
        [l0, c0 * gains[sector, band], h0 - dh[sector]], axis=-1
    )
    holdout = delta_e(corrected, lab_r)[~train].mean()
    improvement = (base - holdout) / max(base, 1e-9)
    if improvement < COLOR_MIN_IMPROVEMENT:
        return None
    # ⚠ 填充必须放在**闸门之后**：闸门问的是"拟合出来的模型值不值得用"，
    #   而空扇区填充是给"没拟合的扇区"补一个平滑先验（见 `_fill_empty_sectors`）。
    #   如果拿填充后的结果去过闸门，少数图会被误判成"观感层无效"而整层丢掉：
    #   实测 `IMG_4241` 彩色 dE 14.01 → 16.03（正好等于"完全没有观感层"的 16.03）。
    if HUE_FILL_EMPTY:
        _fill_empty_sectors(dh, gains, fitted.any(axis=1))
    return dh, gains


def estimate_color_layer(
    ours_rgb: np.ndarray,
    reference_rgb: np.ndarray,
) -> np.ndarray:
    """估一组「明度带饱和度增益」（5 个），用于把我们的颜色拉向相机 JPEG。

    输入都是 **sRGB 编码 0–1**（我们的渲染结果 / 相机 JPEG）。
    返回长度 = `len(COLOR_BAND_EDGES)-1`；**闸门不过就返回全 1**（恒等）。

    带边界按**编码 luma** 分（不是 L*），这样渲染时只需算一次 luma 就能取 band，
    不必每帧转 Lab。
    """
    identity = np.ones(len(COLOR_BAND_EDGES) - 1, dtype=np.float32)
    if ours_rgb is None or reference_rgb is None:
        return identity
    ours_src = np.asarray(ours_rgb, dtype=np.float64)
    ref_src = np.asarray(reference_rgb, dtype=np.float64)
    if ours_src.ndim != 3 or ref_src.ndim != 3:
        return identity
    target_w = TONE_ESTIMATE_EDGE
    target_h = max(32, round(target_w * ref_src.shape[0] / max(1, ref_src.shape[1])))
    ours = _resize_rgb_float(ours_src[..., :3], (target_w, target_h))
    ref = _resize_rgb_float(ref_src[..., :3], (target_w, target_h))
    lab_o = _rgb_to_lab(ours)
    lab_r = _rgb_to_lab(ref)

    lo_l, lo_a, lo_b = lab_o[..., 0], lab_o[..., 1], lab_o[..., 2]
    c_o = np.hypot(lo_a, lo_b)
    band = np.clip(
        np.digitize(_luma709(np.clip(ours, 0.0, 1.0)), COLOR_BAND_EDGES) - 1,
        0,
        len(identity) - 1,
    )

    def delta_e(corrected_lab: np.ndarray) -> float:
        return float(np.sqrt(((corrected_lab - lab_r) ** 2).sum(axis=-1)).mean())

    rng = np.random.default_rng(20261018)
    train = rng.random(lo_l.shape) < 0.5
    base_holdout = float(
        np.sqrt(((lab_o - lab_r) ** 2).sum(axis=-1))[~train].mean()
    )

    gains = np.ones(len(identity), dtype=np.float32)
    for index in range(len(identity)):
        sel = train & (band == index)
        if int(sel.sum()) < 400:      # 该带样本太少就保持恒等（宁可不改）
            continue
        best: tuple[float, float] | None = None
        for gain in np.arange(0.5, 2.21, 0.05):
            corrected = np.stack(
                [lo_l[sel], lo_a[sel] * gain, lo_b[sel] * gain], axis=-1
            )
            error = float(np.sqrt(((corrected - lab_r[sel]) ** 2).sum(axis=-1)).mean())
            if best is None or error < best[0]:
                best = (error, float(gain))
        if best is not None:
            gains[index] = best[1]

    scaled = np.stack([lo_l, lo_a * gains[band], lo_b * gains[band]], axis=-1)
    holdout = float(np.sqrt(((scaled - lab_r) ** 2).sum(axis=-1))[~train].mean())
    improvement = (base_holdout - holdout) / max(base_holdout, 1e-9)
    if improvement < COLOR_MIN_IMPROVEMENT:
        # 闸门：留出没改善够多 ⇒ 说明拟合到的是噪声（多半是取景/对齐差异）
        return identity
    return gains


