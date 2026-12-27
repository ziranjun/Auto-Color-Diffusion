# -*- coding: utf-8 -*-
"""编辑参数总线：**一份参数对象**贯穿「预览 / 导出 / 写 XMP / 读回」。

为什么要有这个文件（2026-10-18，P0）
------------------------------------
在此之前每个参数都是**散落的关键字参数**：
`render_preview(exposure_ev, knots, sat_gains, hue_layer, chroma_nr, luma_nr, sharpen)`。
ACR 等价的能力面有 60+ 个参数（基础 11 + 曲线 + HSL 24 + 分级 + 校准 + 镜头 +
几何 + 蒙版），继续散着传会在加第一个蒙版时全部推倒重来 —— 所以先把"参数的形状"
定死：**渲染只吃 `EditParams`，导出只吃 `EditParams`，写 XMP 从它映射，
读回时灌回它，蒙版以后就是它里面的一个字段。**

两个通道（用户 2026-10-18 定案：**出图真源是我们自己的管线** ⇒ 大致对齐）
------------------------------------------------------------------------
· `to_crs_params()` / `from_crs_params()`：只写 **ACR 能准确解释**的子集
  （曝光 / 白平衡 / 影调 / 饱和度 / 效果 / 曲线点）。ACR 打开"差不多"就行。
· `to_json()` / `from_json()`：**我们自己的完整参数**（含 12 扇区观感层、
  307 点基线曲线、引导滤波强度等 ACR 根本没有的东西），写进 XMP 的私有
  命名空间 `acb:`。⇒ 我们自己的往返**无损**。

字段命名约定
------------
· 名字与 ACR 面板一一对应，**crs 字段名**放在 `FieldSpec.crs` 里，不要混进属性名。
· 所有"面板参数"都是 **ACR 的整数刻度**（-100..100、0..100、-150..150），
  不是我们的内部单位。内部单位只在管线里出现。
· ⚠ 本文件**不放任何用户可见文案**（label 由 UI 用 `T()` 提供）：
  放进来会绕过 i18n 扫描，而且 edit 层不该依赖 UI 的翻译表。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, fields
from typing import Any

import numpy as np

# 参数格式版本：`acb:` JSON 里带着它。改字段语义时 +1，读旧版本做迁移。
# v2（2026-10-18）：单条 `curve_points` → 多条 `curves`（用户要达芬奇那套 6 条曲线）。
PARAMS_VERSION = 2
#: 兼容读取的最低版本（v1 的 `curve_points` 会迁移成 `curves["LTL"]`）。
PARAMS_MIN_VERSION = 1

# ---------------------------------------------------------------- 曲线类型
# 用户 2026-10-18 定稿（参考达芬奇的曲线交互，但轴用**亮度/饱和度/对比度**）：
#   LTL 亮度→亮度（主控，等于 ACR 的点曲线）   LTS 亮度→饱和度
#   STS 饱和→饱和                              LTC 亮度→对比度
#   CTC 对比→对比                              CTS 对比→饱和度
# ⚠ 用户明确否掉了"色相"：这里的 C 是**对比度**，不是 Hue。
#   对比度是全局量，逐像素版本取**局部对比度**（亮度高频振幅 |Y − 低通(Y)|），
#   实现见 `pipeline._contrast_measure`。这条通道动的是"细节强度"，不是色相。
# ⚠ 这 6 个键是**数据契约**：XMP 私有 JSON 里存的就是它们，改名等于破坏已存文件。
CURVE_KEYS: tuple[str, ...] = ("LTL", "STS", "CTC", "LTS", "LTC", "CTS")

#: 各曲线两条轴的含义（UI 画坐标轴标签、管线解释 y 值都靠它）。
#   `luma`      = 编码亮度（0..255）
#   `chroma`    = 饱和度 C*（0..100 映射到 0..255）
#   `contrast`  = 局部对比度（亮度高频振幅，见 pipeline._contrast_measure）
#: `CURVE_NEUTRAL` 说明"这条曲线的恒等形状"：
#   `"diagonal"` = x=y 时无改动（y 是同单位的输出值）
#   `"midline"`  = 水平中线 y=128 时无改动（y 映射成倍率：128→1.0×、0→0×、255→2.0×）
CURVE_AXES: dict[str, tuple[str, str]] = {
    "LTL": ("luma", "luma"),
    "STS": ("chroma", "chroma"),
    "CTC": ("contrast", "contrast"),
    "LTS": ("luma", "chroma"),
    "LTC": ("luma", "contrast"),
    "CTS": ("contrast", "chroma"),
}
CURVE_NEUTRAL: dict[str, str] = {
    "LTL": "diagonal",
    "STS": "diagonal",
    "CTC": "diagonal",
    "LTS": "midline",
    "LTC": "midline",
    "CTS": "midline",
}
#: 主控曲线的键（`EditParams.curve_points` 读写它）。
PRIMARY_CURVE = "LTL"


# ---------------------------------------------------------------- HSL 8 段（P1）
# 用户 2026-10-18 定的 P1 第一块：ACR「HSL / 颜色」面板那 8 段。
# 键名顺序 = ACR 面板顺序（红 → 橙 → 黄 → 绿 → 浅绿 → 蓝 → 紫 → 洋红）。
# ⚠ 键名是**数据契约**（XMP 私有 JSON / 侧车），改名等于破坏已存文件。
HSL_BANDS: tuple[str, ...] = (
    "red", "orange", "yellow", "green", "aqua", "blue", "purple", "magenta",
)
#: 段 → crs 字段后缀（ACR 的 `HueAdjustmentRed` 等就是这个后缀）。
HSL_CRS_SUFFIX: dict[str, str] = {
    "red": "Red", "orange": "Orange", "yellow": "Yellow", "green": "Green",
    "aqua": "Aqua", "blue": "Blue", "purple": "Purple", "magenta": "Magenta",
}
#: 三种调整的 crs 前缀（`HueAdjustment*` / `SaturationAdjustment*` / `LuminanceAdjustment*`）。
HSL_KINDS: tuple[str, ...] = ("hue", "sat", "lum")
HSL_CRS_PREFIX: dict[str, str] = {
    "hue": "HueAdjustment", "sat": "SaturationAdjustment", "lum": "LuminanceAdjustment",
}


@dataclass(frozen=True)
class HslField:
    """HSL 一个 (段 × 调整项) 的规格 —— UI 生成 24 个滑块/数值框的唯一真源。

    `key` 形如 `"red_hue"`；`crs` 是 ACR 字段名（`HueAdjustmentRed`）。
    """

    band: str
    kind: str
    crs: str
    lo: float = -100.0
    hi: float = 100.0
    step: float = 1.0
    default: float = 0.0

    @property
    def key(self) -> str:
        return f"{self.band}_{self.kind}"


#: 24 个 HSL 字段（8 段 × 3 项），顺序 = 面板顺序：每段先色相、再饱和、再明亮度。
HSL_FIELDS: tuple[HslField, ...] = tuple(
    HslField(band=band, kind=kind,
             crs=f"{HSL_CRS_PREFIX[kind]}{HSL_CRS_SUFFIX[band]}")
    for band in HSL_BANDS
    for kind in HSL_KINDS
)
HSL_BY_CRS: dict[str, HslField] = {f.crs: f for f in HSL_FIELDS}


# ---------------------------------------------------------------- 字段规格
@dataclass(frozen=True)
class FieldSpec:
    """一个面板参数的**唯一真源**：范围 / 步进 / 默认值 / 对应的 crs 字段。

    UI 直接用它生成「滑块 + 数值框」（用户硬规则：每个可调参数都要两者都有），
    管线用它做夹取，写 XMP 用它做整数化 —— 三处共用一份定义，避免
    "滑杆写 100 而 XMP 写 150"这类漂移。

    `step` 是**面板步进**：整数刻度用 1，曝光用 0.05。
    `crs` 为 `None` 表示 ACR 没有对应字段（我们的私有参数）。
    """

    name: str
    lo: float
    hi: float
    step: float
    default: float
    crs: str | None = None
    integer: bool = True          # 写 crs 时是否必须是整数


# 基础面板（ACR「基本」面板的顺序）。**只放真参数**，没有"纹理/清晰度/去雾"
# 那些还没实现的（宁可少列，不要放个滑杆却不生效 —— 那是欺骗）。
BASIC_FIELDS: tuple[FieldSpec, ...] = (
    FieldSpec("temperature", 2000.0, 50000.0, 50.0, 5500.0, "Temperature"),
    FieldSpec("tint", -150.0, 150.0, 1.0, 0.0, "Tint"),
    FieldSpec("exposure", -5.0, 5.0, 0.05, 0.0, "Exposure2012", integer=False),
    FieldSpec("contrast", -100.0, 100.0, 1.0, 0.0, "Contrast2012"),
    FieldSpec("highlights", -100.0, 100.0, 1.0, 0.0, "Highlights2012"),
    FieldSpec("shadows", -100.0, 100.0, 1.0, 0.0, "Shadows2012"),
    FieldSpec("whites", -100.0, 100.0, 1.0, 0.0, "Whites2012"),
    FieldSpec("blacks", -100.0, 100.0, 1.0, 0.0, "Blacks2012"),
    FieldSpec("vibrance", -100.0, 100.0, 1.0, 0.0, "Vibrance"),
    FieldSpec("saturation", -100.0, 100.0, 1.0, 0.0, "Saturation"),
)

# 「效果」面板（ACR 的 0..100 / 0..150 刻度）。
EFFECT_FIELDS: tuple[FieldSpec, ...] = (
    FieldSpec("chroma_nr", 0.0, 100.0, 1.0, 0.0, "ColorNoiseReduction"),
    FieldSpec("luma_nr", 0.0, 100.0, 1.0, 30.0, "LuminanceSmoothing"),
    FieldSpec("sharpen", 0.0, 150.0, 1.0, 0.0, "Sharpness"),
)

ALL_FIELDS: tuple[FieldSpec, ...] = BASIC_FIELDS + EFFECT_FIELDS
BY_NAME: dict[str, FieldSpec] = {spec.name: spec for spec in ALL_FIELDS}


def clamp_value(name: str, value: float) -> float:
    """按面板规格夹取并对齐步进（避免 5600.0000001 这种值在 UI 上抖）。"""
    spec = BY_NAME[name]
    v = float(np.clip(float(value), spec.lo, spec.hi))
    if spec.step > 0.0:
        steps = round((v - spec.lo) / spec.step)
        v = spec.lo + steps * spec.step
    return float(round(float(np.clip(v, spec.lo, spec.hi)), 6))


# ---------------------------------------------------------------- 参数对象
@dataclass
class EditParams:
    """一张照片的**全部**编辑参数。

    分两类：

    A. **面板参数**（`BASIC_FIELDS + EFFECT_FIELDS` 里的 13 个）——
       数值就是 ACR 刻度，UI 直接绑，写 XMP 直接映射。
    B. **私有的拟合层**（`knots` / `hue_layer` / `sat_gains` / `curve_points`）——
       前三个由相机 JPEG 拟合出来（ACR 表达不了），只走 `acb:` JSON 通道；
       `curve_points` 是用户的点曲线，能映射到 `ToneCurvePV2012`。
       **默认 None = 不叠**；它们不是"用户参数"，用户改的是 A 类。
    """

    # ---- A. 面板参数（顺序 = ACR「基本」面板顺序）----
    temperature: float = 5500.0
    tint: float = 0.0
    exposure: float = 0.0
    contrast: float = 0.0
    highlights: float = 0.0
    shadows: float = 0.0
    whites: float = 0.0
    blacks: float = 0.0
    vibrance: float = 0.0
    saturation: float = 0.0
    # ---- A2. 效果 ----
    chroma_nr: float = 0.0
    # 默认 30（用户 2026-10-19 拍板）。理由：相机 JPEG 是"先降噪再锐化"，我们的 RAW
    # 解码没有任何降噪 ⇒ 肤色/背景细颗粒是相机的 2.7 倍（实测 `_MG_4407`：1.579 vs
    # 0.579），在脸上就是用户说的"一块一块"。30 = 预览颗粒接近相机、1:1 仍保留约
    # 80% 结构锐度；0.8 会把织物纹理抹平（`build/_noise_ab_struct.png`）。
    # ⚠ 侧车里存过 `LuminanceSmoothing=0` 的老编辑仍然是 0（尊重用户存下来的值），
    #   默认值只影响"新打开的、没有侧车的图"。
    luma_nr: float = 30.0
    sharpen: float = 0.0
    # ---- B. 私有的观感基线（不进 crs:）----
    # 影调基线：`(x 线性 0..1, y 编码 0..1)`，由 `tone.estimate_tone_curve` 产出。
    knots: tuple[list[float], list[float]] | None = None
    # 观感层：`(dh[12], gains[12×3])`，见 `tone.estimate_hue_layer`。
    hue_layer: tuple[list[float], list[list[float]]] | None = None
    # 3D LUT 观感层（相机匹配，见 `acb/edit/look_lut.py`）：`(n,n,n,3)` float32，
    # **编码域进、编码域出**。与 `hue_layer` **二选一**：有 LUT 就用 LUT（表达力更强，
    # 能改"逐颜色的明度"），没有就退回 hue 层（拟合被闸门拒绝时的兜底）。
    # ⚠ **不进 `to_json` / 侧车**：它是"解码结果 + 相机 JPEG"的确定性函数，开图时
    #   重拟即可（1–3 s，后台线程）；写进 XMP 会膨胀约 125 KB。
    look_lut: np.ndarray | None = None
    # LUT 的 LP/HP 拆分半径。0 = 让管线按**当前渲染长边**自动算（预览 2048→4、
    # 16 bit 导出 6000→12，同一物理尺度）；分块渲染由 `render_region` 按全图长边填。
    look_lut_radius: int = 0
    # 旧的 5 明度带饱和度增益（老 AI 参数会写它；与 hue_layer 二选一）。
    sat_gains: list[float] | None = None
    # 用户曲线：`{曲线类型: [[x, y], ...]}`（0..255，x 严格升序）。
    # 键见 `CURVE_KEYS`；`None` 或空 dict = 全部恒等。**唯一真源**，UI 不许另存一份。
    # `curve_points` 是 `curves["LTL"]` 的兼容别名（见下面的 property）。
    curves: dict[str, list[list[int]]] | None = None
    # HSL 8 段：`{段: [色相, 饱和度, 明亮度]}`，每项 -100..100（ACR 刻度），
    # 段名见 `HSL_BANDS`；`None` 或全 0 = 恒等。**唯一真源**。
    hsl: dict[str, list[float]] | None = None
    # 白平衡基准：拍摄时的估计色温（读 EXIF/机内），UI 用它把"as-shot"显示成具体 K。
    as_shot_temperature: float | None = None
    as_shot_tint: float = 0.0

    # ------------------------------------------------------------------ 曲线
    # ---- 兼容别名：`curve_points` == 主控曲线 `curves["LTL"]` ----
    @property
    def curve_points(self) -> list[list[int]] | None:
        """主控曲线的点列（旧名字）。读 = `curves["LTL"]`，写 = 更新它。"""
        if not self.curves:
            return None
        return self.curves.get(PRIMARY_CURVE) or None

    @curve_points.setter
    def curve_points(self, value: list[list[int]] | None) -> None:
        self.set_curve(PRIMARY_CURVE, value)

    def curve_for(self, key: str) -> list[list[int]] | None:
        """取某一种曲线的点列（没设置过 = None）。"""
        if not self.curves:
            return None
        return self.curves.get(key) or None

    def set_curve(self, key: str, value: list[list[int]] | None) -> None:
        """写某一种曲线。`key` 必须在 `CURVE_KEYS` 里（防止拼错键静默丢数据）。"""
        if key not in CURVE_KEYS:
            raise KeyError(key)
        cur = dict(self.curves or {})
        if value:
            pts = sorted(([int(p[0]), int(p[1])] for p in value
                          if len(p) >= 2), key=lambda p: p[0])
            if len(pts) >= 2:
                cur[key] = pts
            else:
                cur.pop(key, None)
        else:
            cur.pop(key, None)
        self.curves = cur or None

    def has_curves(self) -> bool:
        return bool(self.curves)

    # ------------------------------------------------------------------ HSL 8 段
    def hsl_value(self, band: str, kind: str) -> float:
        """取某段某项的值（没设置过 = 0）。"""
        if band not in HSL_BANDS or kind not in HSL_KINDS:
            raise KeyError(f"{band}/{kind}")
        row = (self.hsl or {}).get(band)
        if not row:
            return 0.0
        return float(row[HSL_KINDS.index(kind)])

    def set_hsl(self, band: str, kind: str, value: float) -> None:
        """写某段某项。整段三项都为 0 时把该段从 dict 里删掉（保持"恒等即空"）。"""
        if band not in HSL_BANDS or kind not in HSL_KINDS:
            raise KeyError(f"{band}/{kind}")
        cur = {b: list(v) for b, v in (self.hsl or {}).items()}
        row = cur.get(band, [0.0, 0.0, 0.0])
        row[HSL_KINDS.index(kind)] = float(np.clip(value, -100.0, 100.0))
        if any(abs(v) > 1e-9 for v in row):
            cur[band] = row
        else:
            cur.pop(band, None)
        self.hsl = cur or None

    def hsl_is_identity(self) -> bool:
        """8 段全 0（= 面板没被动过）。"""
        if not self.hsl:
            return True
        return all(abs(float(v)) <= 1e-9 for row in self.hsl.values() for v in row)

    # ------------------------------------------------------------------ 校验
    def clamped(self) -> "EditParams":
        """返回夹取到面板范围的副本（不就地改，方便做缓存键比较）。"""
        out = EditParams(**{f.name: getattr(self, f.name) for f in fields(self)})
        for spec in ALL_FIELDS:
            setattr(out, spec.name, clamp_value(spec.name, getattr(self, spec.name)))
        return out

    def is_default(self) -> bool:
        """所有面板参数都在默认值（不含私有层）—— 用于判断"参数是否被用户动过"。"""
        return all(abs(getattr(self, s.name) - s.default) < 1e-9 for s in ALL_FIELDS)

    def has_look(self) -> bool:
        return (self.hue_layer is not None or self.sat_gains is not None
                or self.knots is not None or self.curve_points is not None)

    # ------------------------------------------------------------------ 便捷
    def effect_amount(self) -> tuple[float, float, float]:
        """效果三项 → 管线要的 0..1（ACR 刻度 ÷ 100/150，与旧 UI 口径一致）。"""
        return (self.chroma_nr / 100.0, self.luma_nr / 100.0,
                min(1.0, self.sharpen / 100.0))

    def knots_array(self) -> tuple[np.ndarray, np.ndarray] | None:
        if self.knots is None:
            return None
        x, y = self.knots
        return (np.asarray(x, dtype=np.float64), np.asarray(y, dtype=np.float64))

    def hue_layer_array(self) -> tuple[np.ndarray, np.ndarray] | None:
        if self.hue_layer is None:
            return None
        dh, gains = self.hue_layer
        return (np.asarray(dh, dtype=np.float64), np.asarray(gains, dtype=np.float64))

    def sat_gains_array(self) -> np.ndarray | None:
        if self.sat_gains is None:
            return None
        return np.asarray(self.sat_gains, dtype=np.float64)

    # ------------------------------------------------------------------ 白平衡基准
    def base_temperature(self) -> float:
        return float(self.as_shot_temperature or 5500.0)

    def wb_is_identity(self) -> bool:
        """白平衡是否等于「as-shot」（= 不改）。"""
        return (abs(self.temperature - self.base_temperature()) < 0.5
                and abs(self.tint - self.as_shot_tint) < 0.5)

    # ------------------------------------------------------------------ crs 通道
    def to_crs_params(self) -> dict[str, Any]:
        """→ `writer.apply_params()` 吃的 `{crs 字段名: 值}`。

        ⚠ 只写**非默认值**：0 是默认，写进去会覆盖用户在 ACR 里已有的设置
          （与「没拟合出曲线就不写恒等曲线」同一条道理）。
        ⚠ `Temperature/Tint` 只在用户**真的动过白平衡**时才写；writer 会把
          `WhiteBalance` 自动置 `Custom`（As Shot 状态下 ACR 忽略这两个值）。
        """
        out: dict[str, Any] = {}
        for spec in ALL_FIELDS:
            if spec.crs is None:
                continue
            value = float(getattr(self, spec.name))
            if abs(value - float(spec.default)) < 1e-9:
                continue
            if spec.name in ("temperature", "tint") and self.wb_is_identity():
                continue
            out[spec.crs] = int(round(value)) if spec.integer else round(value, 2)
        # HSL 8 段：同样**只写非 0 段**（0 是默认值，写进去会覆盖用户在 ACR 里的设置）
        for band, row in (self.hsl or {}).items():
            suffix = HSL_CRS_SUFFIX.get(band)
            if not suffix:
                continue
            for kind, value in zip(HSL_KINDS, row):
                v = int(round(float(value)))
                if v == 0:
                    continue
                out[f"{HSL_CRS_PREFIX[kind]}{suffix}"] = v
        return out

    @classmethod
    def from_crs_params(cls, params: dict[str, Any]) -> "EditParams":
        """从侧车读回的 crs 字段 → 参数对象（缺的用默认值）。"""
        rev = {spec.crs: spec for spec in ALL_FIELDS if spec.crs}
        out = cls()
        for crs_name, spec in rev.items():
            if crs_name not in params:
                continue
            try:
                setattr(out, spec.name, clamp_value(spec.name, float(params[crs_name])))
            except (TypeError, ValueError):
                continue
        # HSL 8 段（ACR 的 HueAdjustmentRed 等）
        for crs_name, field in HSL_BY_CRS.items():
            if crs_name not in params:
                continue
            try:
                out.set_hsl(field.band, field.kind, float(params[crs_name]))
            except (TypeError, ValueError):
                continue
        return out

    # ------------------------------------------------------------------ 私有 JSON
    def to_json(self) -> str:
        """→ 写进 XMP `acb:` 命名空间的 JSON（紧凑；不含 NaN）。"""
        payload: dict[str, Any] = {"v": PARAMS_VERSION}
        for spec in ALL_FIELDS:
            payload[spec.name] = round(float(getattr(self, spec.name)), 6)
        payload["as_shot_temperature"] = (None if self.as_shot_temperature is None
                                          else round(float(self.as_shot_temperature), 1))
        payload["as_shot_tint"] = round(float(self.as_shot_tint), 2)
        payload["knots"] = None if self.knots is None else [
            [float(v) for v in self.knots[0]],
            [float(v) for v in self.knots[1]],
        ]
        payload["hue_layer"] = None if self.hue_layer is None else [
            [float(v) for v in self.hue_layer[0]],
            [[float(v) for v in row] for row in self.hue_layer[1]],
        ]
        payload["sat_gains"] = (None if self.sat_gains is None
                                else [float(v) for v in self.sat_gains])
        payload["curves"] = (None if not self.curves else
                             {k: [[int(p[0]), int(p[1])] for p in pts]
                              for k, pts in self.curves.items()})
        # HSL 8 段：只存非 0 段（恒等 = null），与"恒等即空"的约定一致
        payload["hsl"] = (None if self.hsl_is_identity() else
                          {b: [float(round(v, 3)) for v in row]
                           for b, row in (self.hsl or {}).items()})
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))

    @classmethod
    def from_json(cls, text: str) -> "EditParams | None":
        """`to_json` 的逆。**任何异常都返回 None**（坏 JSON 不该让打开照片失败）。"""
        try:
            data = json.loads(text)
        except (TypeError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        version = data.get("v")
        if not isinstance(version, int) or version > PARAMS_VERSION:
            return None          # 更高版本 = 未来写的，不猜语义
        out = cls()
        for spec in ALL_FIELDS:
            if spec.name in data:
                try:
                    setattr(out, spec.name, clamp_value(spec.name, float(data[spec.name])))
                except (TypeError, ValueError):
                    continue
        try:
            if data.get("as_shot_temperature") is not None:
                out.as_shot_temperature = float(data["as_shot_temperature"])
            if data.get("as_shot_tint") is not None:
                out.as_shot_tint = float(data["as_shot_tint"])
            knots = data.get("knots")
            if isinstance(knots, list) and len(knots) == 2:
                kx, ky = knots
                if (isinstance(kx, list) and isinstance(ky, list)
                        and len(kx) == len(ky) and len(kx) >= 2):
                    out.knots = ([float(v) for v in kx], [float(v) for v in ky])
            layer = data.get("hue_layer")
            if isinstance(layer, list) and len(layer) == 2:
                dh, gains = layer
                if isinstance(dh, list) and isinstance(gains, list) and dh and gains:
                    out.hue_layer = ([float(v) for v in dh],
                                     [[float(v) for v in row] for row in gains])
            gains5 = data.get("sat_gains")
            if isinstance(gains5, list) and gains5:
                out.sat_gains = [float(v) for v in gains5]
            curves = data.get("curves")
            if isinstance(curves, dict):
                for key, curve in curves.items():
                    if key not in CURVE_KEYS or not isinstance(curve, list):
                        continue          # 未知键：未来版本写的，不猜
                    pts = [[int(p[0]), int(p[1])] for p in curve
                           if isinstance(p, (list, tuple)) and len(p) >= 2]
                    if len(pts) >= 2:
                        out.set_curve(key, pts)
            else:
                # v1 兼容：单条 `curve_points` = 主控曲线
                curve = data.get("curve_points")
                if isinstance(curve, list) and curve:
                    pts = [[int(p[0]), int(p[1])] for p in curve
                           if isinstance(p, (list, tuple)) and len(p) >= 2]
                    if len(pts) >= 2:
                        out.curve_points = pts
            # HSL 8 段（P1）：`{"red": [h, s, l], ...}`
            hsl = data.get("hsl")
            if isinstance(hsl, dict):
                for band, row in hsl.items():
                    if band not in HSL_BANDS or not isinstance(row, (list, tuple)):
                        continue
                    for kind, value in zip(HSL_KINDS, row):
                        try:
                            out.set_hsl(band, kind, float(value))
                        except (TypeError, ValueError):
                            continue
        except (TypeError, ValueError):
            return None
        return out

    # ------------------------------------------------------------------ 差异
    def diff(self, other: "EditParams") -> dict[str, float]:
        """两个参数对象之间**面板参数**的差异（只报非零项）—— 自检/日志用。"""
        out: dict[str, float] = {}
        for spec in ALL_FIELDS:
            delta = float(getattr(self, spec.name)) - float(getattr(other, spec.name))
            if abs(delta) > 1e-9:
                out[spec.name] = delta
        return out

    def approx_equal(self, other: "EditParams | None", tol: float = 1e-6) -> bool:
        """语义相等（带容差）。**保存→重开**的判据用它，而不是 `==`。

        为什么不要求逐位相等：`to_json` 会把私有层圆到 6–8 位小数（307 点曲线
        全精度写进 XMP 要 12 KB）。1e-6 的差异在编码域只有 0.00026 个码值，
        **渲染结果逐像素相同**，但存成文本能小一个数量级。
        """
        if other is None:
            return False
        for spec in ALL_FIELDS:
            if abs(float(getattr(self, spec.name))
                   - float(getattr(other, spec.name))) > tol:
                return False
        if (self.as_shot_temperature is None) != (other.as_shot_temperature is None):
            return False
        if (self.as_shot_temperature is not None
                and abs(self.as_shot_temperature - other.as_shot_temperature) > 0.5):
            return False
        if abs(self.as_shot_tint - other.as_shot_tint) > tol:
            return False
        if (self.knots is None) != (other.knots is None):
            return False
        if self.knots is not None:
            kx0, ky0 = self.knots
            kx1, ky1 = other.knots
            if len(kx0) != len(kx1) or len(ky0) != len(ky1):
                return False
            if (not np.allclose(np.asarray(kx0), np.asarray(kx1), atol=tol)
                    or not np.allclose(np.asarray(ky0), np.asarray(ky1), atol=tol)):
                return False
        if (self.hue_layer is None) != (other.hue_layer is None):
            return False
        if self.hue_layer is not None:
            dh0, g0 = self.hue_layer
            dh1, g1 = other.hue_layer
            if not np.allclose(np.asarray(dh0), np.asarray(dh1), atol=tol):
                return False
            if np.asarray(g0).shape != np.asarray(g1).shape:
                return False
            if not np.allclose(np.asarray(g0), np.asarray(g1), atol=tol):
                return False
        if (self.sat_gains is None) != (other.sat_gains is None):
            return False
        if self.sat_gains is not None and not np.allclose(
                np.asarray(self.sat_gains), np.asarray(other.sat_gains), atol=tol):
            return False
        # 曲线：逐键逐点精确比较（点都是整数，不存在浮点误差）
        mine = {k: v for k, v in (self.curves or {}).items() if v}
        theirs = {k: v for k, v in (other.curves or {}).items() if v}
        return mine == theirs


# ---------------------------------------------------------------- 管线桥接
def pipeline_kwargs(params: EditParams) -> dict[str, Any]:
    """`EditParams` → `render_preview` / `render_16bit` 的关键字参数。

    ⚠ 这是**唯一**允许把参数摊平成 kwargs 的地方（历史脚本还在用旧签名）。
      新增参数时：先加到 `EditParams`，再改这里，再改管线 —— 三处一起改，
      不要散落到调用方。
    """
    chroma_nr, luma_nr, sharpen = params.effect_amount()
    return {
        "exposure_ev": float(params.exposure),
        "knots": params.knots_array(),
        "sat_gains": params.sat_gains_array(),
        "hue_layer": params.hue_layer_array(),
        # 3D LUT 观感层（与 hue 层二选一；None ⇒ 管线自动退回 hue 层/恒等）。
        # ⚠ `look_lut_radius` 只在分块路径需要显式给；0 时让管线按渲染长边算。
        "look_lut": params.look_lut,
        "look_lut_radius": int(params.look_lut_radius) or None,
        "chroma_nr": chroma_nr,
        "luma_nr": luma_nr,
        "sharpen": sharpen,
        # 新增四组：白平衡 / 影调五项 / 色度（饱和 + 自然饱和）/ 用户点曲线。
        # 管线在缺省时视为恒等，所以老脚本不需要改。
        # ⚠ `curve_points` 也走这里（而不是让 UI 单独传）：**只有一座桥**，
        #   否则每个新参数都要在 UI 里再补一次透传 —— 那正是 P0 要消灭的散落。
        #   以后曲线升级成 dict（RGB 三通道）时，把这里的值换成 dict 即可，
        #   管线签名同步改成 `dict | list`，调用方不动。
        "wb": wb_adjustment(params),
        "tone": tone_adjustment(params),
        "chroma": chroma_adjustment(params),
        "curve_points": params.curve_points,
        # 六条曲线（LTL 之外的五条由管线在 Lab / 细节段里消费）。
        "curves": params.curves,
        # HSL 8 段（P1）：`{段: [色相, 饱和度, 明亮度]}`，全 0 时管线整段跳过。
        "hsl": params.hsl,
    }


def wb_adjustment(params: EditParams) -> dict[str, float]:
    """白平衡 → 管线要的 `{temperature, tint, base_temperature}`。

    恒等条件：`temperature == base` 且 `tint == 0` ⇒ 管线一个矩阵都不乘。
    """
    return {
        "temperature": float(params.temperature),
        "tint": float(params.tint),
        "base_temperature": params.base_temperature(),
    }


def tone_adjustment(params: EditParams) -> dict[str, float]:
    """影调五项 → 管线要的 0..1 归一化量（ACR 刻度 ÷ 100）。

    `whites/blacks` 是**端点**，`highlights/shadows` 是**两端**，`contrast` 是
    绕中灰的整体对比 —— 四者在编码域组合成一条单调 S 形（见 pipeline
    `_user_tone_lut`）。
    """
    return {
        "contrast": float(params.contrast) / 100.0,
        "highlights": float(params.highlights) / 100.0,
        "shadows": float(params.shadows) / 100.0,
        "whites": float(params.whites) / 100.0,
        "blacks": float(params.blacks) / 100.0,
    }


def chroma_adjustment(params: EditParams) -> dict[str, float]:
    """饱和度/自然饱和度 → 管线要的色度增益参数（在 Lab 的 a*/b* 上生效）。"""
    return {
        "saturation": float(params.saturation) / 100.0,
        "vibrance": float(params.vibrance) / 100.0,
    }


# ---------------------------------------------------------------- 兼容层
def params_from_legacy(
    *,
    exposure_ev: float = 0.0,
    knots: Any = None,
    sat_gains: Any = None,
    hue_layer: Any = None,
    chroma_nr: float = 0.0,
    luma_nr: float = 0.0,
    sharpen: float = 0.0,
) -> EditParams:
    """老调用点（scripts / eval 工具）的关键字参数 → `EditParams`。

    这是**过渡用**：新代码一律构造 `EditParams` 再走 `pipeline_kwargs`。
    保留它是因为 `tools/` 下十几个诊断脚本在用旧签名，一次性改完不划算。
    """
    def _lists(value: Any) -> Any:
        if value is None:
            return None
        if isinstance(value, np.ndarray):
            return value.tolist()
        if isinstance(value, (list, tuple)):
            return [_lists(v) for v in value]
        return value

    return EditParams(
        exposure=float(exposure_ev),
        knots=(_lists(knots[0]), _lists(knots[1])) if knots else None,
        sat_gains=_lists(sat_gains),
        hue_layer=((_lists(hue_layer[0]), _lists(hue_layer[1]))
                   if hue_layer else None),
        chroma_nr=float(chroma_nr) * 100.0,
        luma_nr=float(luma_nr) * 100.0,
        sharpen=float(sharpen) * 100.0,
    )


__all__ = [
    "PARAMS_VERSION",
    "FieldSpec",
    "BASIC_FIELDS",
    "EFFECT_FIELDS",
    "ALL_FIELDS",
    "BY_NAME",
    "clamp_value",
    "EditParams",
    "pipeline_kwargs",
    "wb_adjustment",
    "tone_adjustment",
    "chroma_adjustment",
    "params_from_legacy",
]
