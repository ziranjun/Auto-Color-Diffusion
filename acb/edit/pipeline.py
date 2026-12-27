# -*- coding: utf-8 -*-
"""显影管线（第一段）：RAW → 线性 sRGB → 曝光 → 显示编码。

这一段是整个编辑器的地基。它刻意**只做已经拍板、且能被实测证伪的部分**，
把"基线影调"和"相机一致性层"留成显式空缺（下一步接），因为那两块要靠
DCP / 逐图拟合，现在还没有接入。

管线（前四步，全程 float32，可逆）
----------------------------------
    ① 解码：`rawpy.postprocess(output_color=raw, output_bps=16, half_size=True,
       use_camera_wb=True, highlight_mode=2, no_auto_bright=1, adjust_maximum_thr=0)`
       ⇒ **相机原生 RGB**（不过矩阵、不过色调曲线、不自动加亮、不软裁高光）
    ② 白平衡：**交给 LibRaw**（`use_camera_wb=True`）—— 见下方"踩过的坑"
    ③ 相机 → **线性 sRGB**：**自己乘矩阵**（不用 LibRaw 的 sRGB 路径，那条会把负瓣
       和高光一起裁掉，不可逆）。矩阵 =
       `XYZ_TO_SRGB_D65 @ BRADFORD_D50_TO_D65 @ inv(M3) @ diag(M3 @ D50)`
    ④ 曝光：线性域乘 `2**EV`
    ⑤ 显示编码：LUT（sRGB OETF）。**这是临时的基线影调**，见"已知空缺"。

⚠⚠⚠ 根因（2026-10-18 定位，曾长期无解）：**工作空间必须先换成 sRGB 再编码**
--------------------------------------------------------------------------
之前的工作空间是 RIMM（= ROMM / ProPhoto 原色，D50 白点），但 `render_preview`
里**只套了 sRGB 传递函数、没有做原色换算** —— 等于把 ProPhoto 的数值当成 sRGB
数值直接显示。后果是**常数单向的色相旋转 + 饱和度高比例丢失**：

    18 张实测（vs 相机 JPEG，中位有符号色相误差 dhue）
        RIMM 数值当 sRGB 显示 → **+15.6°**（18/18 全为正，+2°…+31°）
        先换到线性 sRGB 再编码 → **+1.0°**（符号散布 −6°…+15°）
    同一批图的色相误差**全为正**就是"少做了一步线性变换"的指纹：
    少乘一个常数矩阵 ⇒ 每个色相都朝同一方向转同样的角度。

另一个**易错点**：sRGB 的 XYZ 矩阵是 **D65** 参考的，而 RIMM/ROMM 是 **D50**。
直接 `XYZ_TO_SRGB_D65 @ ROMM_TO_XYZ` 会少一次色适应（Bradford），
让每张图固定偏暖（实测线性 sRGB 的 R/B = 1.64，真值 1.06；补色适应后 1.01）。

**为什么干脆不用 RIMM 工作空间**：输出去向只有 8 bit sRGB，而本条管线的影调是
"保比例的整体缩放"，在线性域换原色与最后换**等价**；改成 sRGB 还额外修好了两处
隐性错误——`build_luma_lut` / `render_preview` 里的亮度系数
`0.2126/0.7152/0.0722` 是 **sRGB** 的，套在 ProPhoto 数值上本来就不对，
`estimate_tone_curve` 也在这条亮度上拟合。代价是超出 sRGB 色域的极端饱和色
在解码处被逐通道裁平（预览用 8 bit，无论如何装不下）。

⚠⚠ 踩过的坑：WB 被做了两遍（2026-10-18 实测）
---------------------------------------------
我起初以为 `output_color=raw` 不套白平衡，于是又乘了一次
`camera_whitebalance` 归一化增益 —— 结果通道严重失衡：
R=0.0041 / G=**0.0008** / B=0.0040（G 被压到 R/B 的 1/5）。
**实测判据**：同一文件 `use_camera_wb=False` 得通道均值 `[0.195, 0.176, 0.155]`，
`use_camera_wb=True` 得 `[0.195, 0.195, 0.192]` ⇒ **WB 已经由 LibRaw 应用**。

⚠⚠ 踩的第二个坑：矩阵没补"D50 响应"（同一个 bug 的另一半）
----------------------------------------------------------
`rgb_xyz_matrix` 是 **XYZ(D50) → 相机**，且**归一化成绿通道 = 1**：
`M3 @ D50 = [0.5466, 1.0001, 0.6103]`（佳能 R5II）。
也就是说它描述的是**未做 WB 的原始响应**。而 `use_camera_wb=True` 之后的值
已经是"白点 = [1,1,1]"的形态，直接套 `inv(M3)` 会得到错误的色相（G 只有 R/B 的一半）。
正解是**先乘回 D50 响应**：

    XYZ = inv(M3) @ (cam_wb ⊙ (M3 @ D50))
    linear_sRGB = XYZ_TO_SRGB_D65 @ BRADFORD_D50_TO_D65 @ XYZ

**实测（跨品牌同一约定，这是硬证据）**：
    Canon R5II  中性像素 68.3% → [0.2149, 0.2152, 0.2149]（三通道极差 0.0003）
    Sony A7R3A  中性像素 33.9% → [0.1550, 0.1513, 0.1552]
    中性像素判定 = 相机 RGB 三通道极差 < 0.02 且亮度在 0.05–0.7。
    （上表的数值是在 RIMM 工作空间里量的；换成线性 sRGB 后中性仍中性，
      只是三通道的**绝对量级**不同，判据看极差而不是绝对值。）

为什么"下采样在矩阵之前"是对的
------------------------------
白平衡与矩阵都是**线性**运算，BOX 下采样是加权平均，二者可交换。所以在相机空间
先缩小再乘矩阵与先乘矩阵再缩小**数学等价**，但内存差一个量级（45MP 半尺寸
float32 要 127 MB，缩到 1600 长边后 ~20 MB）。

为什么用 LUT 做显示编码
-----------------------
逐点 `np.power` 在 1.7 MP×3 上要 **~70 ms**（拖动会顿）。改成
"曝光烘进 65536 项 LUT + 一次 `np.take`" 后实测 **~15 ms**，
且**曝光变化不需要重建整张图**——这直接决定滑杆跟不跟手。

已知空缺（下一步接，不要当成 bug）
----------------------------------
· **基线影调**目前就是 sRGB OETF —— 没有 S 形、没有高光滚降。所以画面会
  **偏平、暗部偏闷**（实测观感确实如此），这是刻意的：真正的基线影调要么来自
  Camera Matching DCP 的 `ProfileToneCurve`（128 结点），要么来自逐图拟合。
· **ICC / DCP 的 LookTable 与 ForwardMatrix 未参与**。
· **镜头校正**没有；**降噪 / 锐化**已实现（色度降噪 + 明度降噪 + 亮度锐化，
  见 `render_preview` 的 `chroma_nr` / `luma_nr` / `sharpen`，默认全 0 = 不做）。
· **预览会裁掉 >1 的高光**（u16 缓存放不下）；导出走 float32 时不裁。

⚠ 两个静默陷阱（本项目已踩过）
------------------------------
· `output_bps=32` 会**静默返回 uint16**（不是 float）⇒ 一律用 16 再看 dtype。
· `Image.fromarray(arr16, mode="RGB")` 会**静默降 8 bit** ⇒ 预览只产 uint8，
  16 bit 导出另走手写 PNG（见实施流程 2.7）。
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import functools

import numpy as np
import rawpy
from PIL import Image
from PyQt6.QtGui import QImage

from ..i18n import T
from .tone import HUE_BAND_L
from .wb import is_identity as wb_is_identity
from .wb import wb_gains

# XYZ 白点：D50 用于相机矩阵的中性归一（见模块头实测），D65 是 sRGB 的参考白。
D50_XYZ = np.array([0.96422, 1.0, 0.82521], dtype=np.float64)
D65_XYZ = np.array([0.95047, 1.0, 1.08883], dtype=np.float64)

# Bradford 色适应 D50 → D65。**这一步不能省**：sRGB 的 XYZ 矩阵是 D65 参考的，
# 而 DNG/相机矩阵的 D50 约定是 D50 参考的；直接相乘会漏掉一次色适应 ⇒ 整张图
# 固定偏暖。实测（IMG_2509）：漏掉时线性 sRGB 的 R/B = 1.644，补上后 1.011
# （相机 JPEG 真值 1.060）；中位 dE76 7.23 → 3.24。
_MA_BRADFORD = np.array(
    [
        [0.8951, 0.2664, -0.1614],
        [-0.7502, 1.7135, 0.0367],
        [0.0389, -0.0685, 1.0296],
    ],
    dtype=np.float64,
)
BRADFORD_D50_TO_D65 = (
    np.linalg.inv(_MA_BRADFORD)
    @ np.diag((_MA_BRADFORD @ D65_XYZ) / (_MA_BRADFORD @ D50_XYZ))
    @ _MA_BRADFORD
)

# 预览下采样的长边。R 页画布在 1280 窗口下约 645×516、最大化约 1058 宽；
# 2048 是为了**放大时禁得起看**（1600 在 1:1 以上明显发虚/发块，用户 2026-10-18 反馈）。
# 每帧渲染随面积线性增长：实测 1600→11–14 ms，2048 见 `tools` 的基准。
# ⚠ 真正的 1:1 像素级查看需要"按可见区域分块渲染"，那是下一步；这里先保证预览够清。
PREVIEW_LONG_EDGE = 2048

# 显示编码 LUT 的项数。65536 = 16 bit 全域，与线性缓存的量化网格一一对应，
# 所以**没有插值误差**（与 DPP 的 gamma_y 表同为 65536 项）。
TONE_LUT_SIZE = 65536

# sRGB ↔ XYZ(D65) 与白点：色相层要在 Lab 里做（色相旋转在 RGB 里没有对应）。
_SRGB_TO_XYZ = np.array(
    [
        [0.4124564, 0.3575761, 0.1804375],
        [0.2126729, 0.7151522, 0.0721750],
        [0.0193339, 0.1191920, 0.9503041],
    ]
)
_XYZ_TO_SRGB = np.linalg.inv(_SRGB_TO_XYZ)
_D65 = D65_XYZ.astype(np.float32)

_SRGB_KNEE = 0.0031308


@dataclass(frozen=True)
class LinearImage:
    """**线性 sRGB** 场景参考图。

    `rgb` 是 float32（保真、给导出/16 bit 用），`u16` 是同一份数据的 16 bit 量化
    （给预览的 LUT 快路径用，负数与 >1 已在量化时裁掉）。
    """

    rgb: np.ndarray                   # float32 H×W×3，线性 sRGB
    u16: np.ndarray                   # uint16 H×W×3，rgb 的量化版（预览快路径）
    matrix: np.ndarray | None = None  # 相机→线性 sRGB 的有效矩阵（3×3，留档可复现）

    @property
    def size(self) -> tuple[int, int]:
        return int(self.rgb.shape[1]), int(self.rgb.shape[0])


def _downsample_camera_rgb(arr: np.ndarray, long_edge: int) -> np.ndarray:
    """把 uint16 相机 RGB（0–65535）用 BOX 缩小到长边 `long_edge`，返回 **float32**。

    ⚠⚠ **不能** `Image.fromarray(arr, mode="RGB")`：PIL 的 `RGB` 是 **8 bit**，
    传 uint16 进去会**静默降级**（实测：均值 0.1948 → 0.0014，正好小 150 倍），
    而且不报错。本项目 §9 记过同类陷阱。
    ⇒ 逐通道走 `mode="F"`（float32）再缩，最后叠回去。BOX = 面积平均，
    在**线性**空间里缩小不产生振铃/过冲（Lanczos 会，且会把负瓣和高光搅进来）。
    """
    h, w = arr.shape[:2]
    longest = max(w, h)
    if longest <= long_edge:
        return arr.astype(np.float32)
    scale = long_edge / float(longest)
    size = (max(1, round(w * scale)), max(1, round(h * scale)))
    planes = [
        np.asarray(
            Image.fromarray(arr[..., i].astype(np.float32), mode="F").resize(
                size, Image.Resampling.BOX
            ),
            dtype=np.float32,
        )
        for i in range(3)
    ]
    return np.stack(planes, axis=-1)


def srgb_oetf(linear: np.ndarray) -> np.ndarray:
    """线性 [0,1] → sRGB 编码 [0,1]（逐点，零依赖）。"""
    v = np.clip(linear, 0.0, None)      # 编码前才裁负值：矩阵负瓣在这一步结束
    return np.where(
        v <= _SRGB_KNEE,
        v * 12.92,
        1.055 * np.power(np.maximum(v, _SRGB_KNEE), 1.0 / 2.4) - 0.055,
    )


def exposure_gain(ev: float) -> float:
    """曝光（EV）→ 线性增益。0 EV = 1.0；+1 EV = 2.0。"""
    return float(2.0 ** float(ev))


def _pick_camera_matrix(raw) -> tuple[np.ndarray, bool]:
    """取相机矩阵，返回 `(matrix, is_libraw_cmatrix)`。

    ⚠⚠ **DNG 的 `rgb_xyz_matrix` 是全零**（实测 DJI 的 DNG 全是零矩阵），
      直接用它会让解码抛错、界面只剩那张 960×540 的嵌入预览 —— 用户 2026-10-18 报的
      "锯齿大、禁不起放大、拖曝光没反应"三个症状就是这么同时来的。

    ⚠⚠ **两条路的矩阵约定完全不同，不能混用**（2026-10-18 第二次修正，前一版判反了）：
      · `rgb_xyz_matrix`（LibRaw，CR3/ARW）= **XYZ(D50)→相机、未做 WB 的原始响应**，
        `M3 @ D50 = [0.5466, 1.0001, 0.6103]` ⇒ 必须补 `diag(M3 @ D50)` + Bradford 色适应；
      · `color_matrix`（DNG）= **LibRaw 的 `cmatrix`：相机 → 线性 sRGB(D65)、白点保持**。
        **它本身就是成品矩阵，直接乘即可** —— 求逆 / 加 Bradford / 加 diag 全都会弄坏：
        实测求逆后中性面元 B/G 变成 **1.29**（蓝紫 +29%）、全图彩度 **1.58×**、
        dE76 11.96→13.78。这就是用户报的"DJI 色彩又不对了"。
      判定它是 cmatrix 的三条硬判据（见 `camera_to_linear_srgb_matrix`）：
        行和精确=1 / `cmatrix @ AsShotNeutral ≠ [1,1,1]` / 与文件里的 CM1、CM2 都不相等。
      ⇒ 这个布尔量**不是**"白平衡做没做"，而是"这是不是 LibRaw 的 cmatrix"。
      ⚠ 实测 `camera_whitebalance` 是真实值（`[2.369873, 1, 1.578369]`，其倒数逐位等于
        DNG 的 `AsShotNeutral`），WB 已由 LibRaw 正确归一 —— 别再往这条路上找补。
      代价：DNG 的 `CameraCalibration` / `AnalogBalance` rawpy 不暴露，这一路是**近似**。
    """
    m = np.asarray(getattr(raw, "rgb_xyz_matrix", np.zeros((3, 3))), dtype=np.float64)
    if m.size >= 9 and not np.all(m[:3, :3] == 0) and np.all(np.isfinite(m[:3, :3])):
        return m, False
    c = np.asarray(getattr(raw, "color_matrix", np.zeros((3, 3))), dtype=np.float64)
    if c.size >= 9 and not np.all(c[:3, :3] == 0) and np.all(np.isfinite(c[:3, :3])):
        return c, True
    raise RuntimeError(
        T("这张文件没有可用的相机矩阵（rgb_xyz_matrix 与 color_matrix 都为空），无法显影。")
    )


def _resolve_camera_matrix(path: Path, raw) -> np.ndarray:
    """决定用哪个「相机→线性 sRGB」矩阵。

    **DNG 优先走按规范解析的那一份**（`acb/edit/dng_color.py`：解析 ColorMatrix1/2
    + CalibrationIlluminant + AsShotNeutral，按 DNG SDK 用 **mired 空间**插值出
    as-shot 矩阵）。理由：`rawpy.color_matrix` 是 LibRaw 内部的 `cmatrix`，实测它
    ≈ **纯 CM2(D65)**、**不随拍摄光源变化** —— 依赖它是依赖未文档化的内部行为。

    ⚠ 解析失败一律**回退**到 `rawpy.color_matrix`（返回 `None` 是约定），绝不因为
      读不到 tag 就让本来能显影的 DNG 打不开。

    ⚠⚠ 别指望这一步能修好 `DJI_20260222074305_0027_D.DNG` 残留的 dhue +24°：
      实测 t 从 0 扫到 1，dhue 只从 +22.9 走到 +18.0；对参考图反解最优 3×3 仍有
      +10.5° ⇒ **那不是矩阵问题**（根因是机内 look 的按色相饱和度增强 + 该图在
      相机空间的中性 R/G 就已经偏到 0.918）。本函数只解决"规范正确性"。
    """
    m, is_cmatrix = _pick_camera_matrix(raw)
    if is_cmatrix:
        try:
            from .dng_color import dng_camera_to_srgb

            spec = dng_camera_to_srgb(path)
        except Exception:  # noqa: BLE001 —— 解析失败必须能回退，不能拖垮打开
            spec = None
        if spec is not None:
            arr = np.asarray(spec, dtype=np.float64)
            if arr.shape == (3, 3) and np.all(np.isfinite(arr)) and abs(np.linalg.det(arr)) > 1e-9:
                return arr
    return camera_to_linear_srgb_matrix(m, is_libraw_cmatrix=is_cmatrix)


def camera_to_linear_srgb_matrix(
    rgb_xyz: np.ndarray, *, is_libraw_cmatrix: bool = False
) -> np.ndarray:
    """构造 相机→**线性 sRGB** 的 3×3。两条路**约定完全不同，不要混用**。

    两步缺一不可（**仅限** `is_libraw_cmatrix=False`，即 LibRaw `rgb_xyz_matrix` 那一路）：

    **① 补 `diag(M3 @ D50)`** —— 它描述的是**未做 WB 的原始响应**，而我们的输入已经
    WB（白点=[1,1,1]）。少乘这一项会让色相整体偏掉（实测中性像素变成 [0.440,0.206,0.459]）。

    **② 补 Bradford D50→D65 色适应** —— 输入矩阵是 D50 参考的，sRGB 是 D65 参考的。
    少乘这一项 ⇒ 整张图固定偏暖（实测 R/B = 1.644 vs 真值 1.060）。

    ⚠⚠ `is_libraw_cmatrix=True`（DNG）这一路**完全不要推导**，见下方实测（2026-10-18 定位）：
      `rawpy.color_matrix` 不是"XYZ→相机"，而是 **LibRaw 的 `cmatrix`：相机 → 线性 sRGB
      (D65)、且白点保持**。硬证据（三个独立判据）：
        ① 它三行的行和**精确等于 1.000000** —— 这正是"中性进则中性出"的白点保持特征；
        ② `cmatrix @ AsShotNeutral = [0.043, 1.20, 0.463] ≠ [1,1,1]` —— 说明它**不折
           AsShotNeutral**，而是假设输入已经是 WB 后的"中性=[1,1,1]"（正是我们喂的形态）；
        ③ DNG 自己 tag 里 `CM2 @ XYZ(D65) = [0.4171, 1, 0.6834]` ≈ `AsShotNeutral
           [0.4220, 1, 0.6336]`，且 rawpy 给的矩阵与 CM1/CM2 都不等 ⇒ 它是 LibRaw 加工过的，
           不是文件里那个 ColorMatrix。
      旧实现在这一路求了逆（`XYZ_TO_SRGB @ Bradford @ inv(c)`）⇒ 中性面元 B/G 变成 **1.290**
      （蓝紫 +29%）、全图彩度 **1.58×**、C* 中位数 9.6（相机 3.3）。这正是用户 2026-10-18 报的
      "DJI 解码色彩又不对了"。改成直接返回 `m3` 后 dE76 13.78 → **11.96**。
    """
    m3 = np.asarray(rgb_xyz, dtype=np.float64)[:3, :3]
    if not np.all(np.isfinite(m3)) or abs(np.linalg.det(m3)) < 1e-9:
        raise RuntimeError(T("相机矩阵不可用（行列式≈0），无法建立相机到工作空间的转换。"))
    if is_libraw_cmatrix:
        # DNG：LibRaw 已经给的就是「相机 → 线性 sRGB(D65)、白点保持」的成品矩阵。
        # 逆它 / 加 Bradford / 加 diag 全部会弄坏（三者各自实测：dE 15.80 起、色相偏 54~74°）。
        return m3.copy()
    white_response = m3 @ D50_XYZ
    if np.any(white_response <= 0):
        raise RuntimeError(T("相机矩阵可疑：D50 响应出现非正值，无法建立中性归一。"))
    to_srgb = _XYZ_TO_SRGB @ BRADFORD_D50_TO_D65
    return to_srgb @ np.linalg.inv(m3) @ np.diag(white_response)


def _decode_linear_dng_fallback(
    path: Path, long_edge: int, libraw_error: BaseException | None
) -> LinearImage:
    """rawpy 打不开（或不该交给它）时的"线性 DNG 直读"后备（ACR → DNG 工作流）。

    背景：ACR 18.7 的「渲染 DNG」把主图存成 **JPEG XL 压缩的 LinearRaw**
    （`Compression=52546`，DNG 1.7 新增）。LibRaw 0.22.1 不认识这个压缩码 ——
    `imread` 能返回对象、`sizes` 也可读，但 `postprocess` **立刻**（实测 0 ms）
    抛 `LibRawFileUnsupportedError`。所以"先试 rawpy"几乎不花时间。

    ⚠ 还有一类文件**轮不到 rawpy**：`dng_linear.is_rendered_linear_dng()` 为真的
      "渲染 DNG"（LinearRaw + LinearizationTable + 无 AsShotNeutral）。它的数据在
      Rec.2020（码流 ICC），tag 里的 ColorMatrix 仍描述原相机 ⇒ 交给 LibRaw 必错。
      这类文件由调用方在进 rawpy **之前**就分流到这里（此时 `libraw_error=None`）。

    ⚠ 只有**确认是线性 DNG** 才走这条路；普通 RAW 解不开时必须把 LibRaw 的原始
      错误原样抛出去，否则真正的"文件坏了"会被一句"不是线性 DNG"盖住
      （本项目最危险的失败模式是静默）。
    """
    from .dng_linear import LinearDngError, decode_native, inspect

    try:
        info = inspect(path)
    except Exception:  # noqa: BLE001 —— 头部解析失败 = 不是我们能接的文件
        info = None
    if info is None:
        message = (T("这张文件不是线性 DNG（主图不是 LinearRaw 三通道）。")
                   if libraw_error is None
                   else T("LibRaw 无法解码这张文件：{0}").format(libraw_error))
        raise RuntimeError(message) from libraw_error
    try:
        native_u16, matrix = decode_native(path, info=info)
    except LinearDngError as exc:
        # 消息已由 dng_linear 组织成人话（含压缩方式 / 该在 ACR 里怎么选）
        raise RuntimeError(str(exc)) from exc
    cam_small = _downsample_camera_rgb(native_u16, long_edge)
    return linear_from_camera(cam_small, matrix)


def decode_linear_srgb(path: str | Path, *, long_edge: int = PREVIEW_LONG_EDGE) -> LinearImage:
    """解码一张 RAW 到**线性 sRGB**（float32 + u16 缓存），**不做任何影调**。

    这是"打开一张图"的**一次性成本**（实测 R5II ~390 ms，含半尺寸解码与缩减）。
    之后所有滑杆都只在这份缓存上重算 LUT 与 `np.take`，不再碰解码。

    ⚠ LibRaw 解不开时**不直接失败**：再试一次「线性 DNG 直读」
    （`acb/edit/dng_linear.py`，ACR 的 JPEG XL 渲染 DNG 只能走这条）。两条路
    返回**同一种** `LinearImage`，后面的影调/颜色/分块代码完全不知道差别。
    """
    p = Path(path)
    try:
        from .dng_linear import is_rendered_linear_dng as _is_rendered

        # 渲染 DNG（LinearRaw + 线性化表 + 无 AsShotNeutral）：**不能**交给 LibRaw，
        # 见 `_decode_linear_dng_fallback` 第二段 ⚠。其余文件一律先走 rawpy。
        _rendered = bool(_is_rendered(p))
    except Exception:  # noqa: BLE001 —— 头部探测失败就按普通文件走 rawpy
        _rendered = False
    if _rendered:
        return _decode_linear_dng_fallback(p, long_edge, None)
    try:
        with rawpy.imread(str(p)) as raw:
            # ⚠ 矩阵必须在 `with` **内**解析：`_resolve_camera_matrix` 要读 `raw` 的属性，
            #   出了 with 之后 rawpy 对象已关闭，读属性抛 RuntimeError（踩过）。
            matrix = _resolve_camera_matrix(p, raw)
            cam_rgb = raw.postprocess(
                output_color=rawpy.ColorSpace.raw,   # 相机原生 RGB：不过矩阵、不过曲线
                output_bps=16,
                half_size=False,              # 全解 → 下游 BOX 缩到预览尺寸（2026-10-19 改）
                # ⚠ 为什么不用 `half_size=True`：LibRaw 的 half_size **不是平均**，
                #   而是每 2×2 只取一个像素（点采样）⇒ 预览颗粒比全解高 **25%**
                #   （实测肤色高频 RMS 1.579 → 1.182），dE 也被撑大 2.1
                #   （11.10 → 8.98）；而**1:1 查看本来就走全解**（`render_region`），
                #   于是"缩略图比放大后更脏"这个反直觉的不一致一并修掉。
                #   代价：开图解码 116 → 591 ms（会话缓存命中时仍 ~122 ms）。
                use_camera_wb=True,           # ← WB 由 LibRaw 做（别自己再乘一遍！）
                no_auto_bright=True,          # 关掉自动加亮（不可逆）
                highlight_mode=2,             # 保留高光（不软裁）
                adjust_maximum_thr=0.0,       # 不按最大值缩放（会破坏线性）
                # 方向交给 LibRaw（按 `sizes.flip`）——⚠ 必须与首帧一致：
                # 首帧走 `QImageReader.setAutoTransform`（嵌入 JPEG 的 EXIF），
                # 这里用 -1（auto）让 LibRaw 读同一份方向信息。实测两者都给出竖幅
                # （R5II 2744×4111 / 首帧 1067×1600），否则替换画面时会横竖颠倒。
                user_flip=-1,
            )
    except Exception as libraw_error:  # noqa: BLE001 —— 只在"线性 DNG"时才接管
        return _decode_linear_dng_fallback(p, long_edge, libraw_error)

    if cam_rgb.dtype != np.uint16:
        # 防静默降级：`output_bps=32` 会悄悄返回 uint16，这里只接受 u16。
        # ⚠ 这条消息会经 `显影失败：{0}` 显示到界面上 ⇒ 必须走 T()（i18n 门禁会抓）。
        raise RuntimeError(T("解码输出类型异常（{0}），不是 16 位整型。").format(cam_rgb.dtype))

    cam_small = _downsample_camera_rgb(np.ascontiguousarray(cam_rgb), long_edge)
    return linear_from_camera(cam_small, matrix)


def linear_from_camera(cam_u16: np.ndarray, matrix: np.ndarray) -> LinearImage:
    """**相机原生 uint16 → 线性 sRGB**（矩阵 + 保色相压高光 + 16 bit 量化）。

    单独抽出来是为了 1:1 分块渲染：全分辨率只保留相机原生 `uint16`（45MP ≈ 258 MB），
    按可见矩形切片后**再调这个函数**。这样分块与整幅预览走的是**同一段换算**，
    放大缩小颜色不会跳（两条路径各写一份必然漂）。

    ⚠ 逆矩阵（相机→线性）是逐像素线性的，所以"先切片再换算"与"先换算再切片"
    结果完全相同 —— 这是分块能成立的数学前提。
    """
    lin = np.asarray(cam_u16, dtype=np.float32) / np.float32(65535.0)
    rgb = lin @ np.asarray(matrix, dtype=np.float32).T
    rgb = np.ascontiguousarray(rgb, dtype=np.float32)
    # **保色相**把 >1 压回（2026-10-18）：部分文件线性值能到 1.5+，一旦逐通道 clip，
    # 先撞顶的通道被砍平、其余继续涨 ⇒ 色度被洗掉（"有颜色的高光变灰"）+ 硬边。
    # 按每像素最大通道整像素等比缩放，色相与色度比不变。这是"clip to white"的最小
    # 正确形式；真正的高光重建/滚降属于后续阶段（见管线对标规划）。
    peak = rgb.max(axis=-1, keepdims=True)
    over = peak > 1.0
    if bool(over.any()):
        rgb = np.where(over, rgb / np.maximum(peak, np.float32(1e-6)), rgb)
        rgb = np.ascontiguousarray(rgb, dtype=np.float32)
    # 16 bit 量化：负值在这里结束（输出 8 bit，装不下负瓣）。
    # ⚠ 换到 sRGB 工作空间后负瓣会**变多**（超出 sRGB 色域的极端饱和色）。逐通道裁 0
    #   会小幅偏色；真正的处理是后续阶段的"感知色域映射"（管线对标规划 stage C）。
    u16 = np.clip(rgb * 65535.0 + 0.5, 0.0, 65535.0).astype(np.uint16)
    return LinearImage(rgb=rgb, u16=np.ascontiguousarray(u16), matrix=matrix)


def decode_camera_native(path: str | Path) -> tuple[np.ndarray, np.ndarray]:
    """**全分辨率**只解「相机原生 uint16」+ 相机→线性 sRGB 矩阵。给 1:1 分块渲染用。

    为什么不是解成线性：45MP 若存 float32 线性要 **~1.1 GB**（rgb + u16 两份），
    实测全解还要 1182 ms。而相机原生 uint16 只要 **258 MB**，矩阵是逐像素线性的，
    切片后再乘即可 —— 颜色与整幅预览完全一致（见 `linear_from_camera`）。

    ⚠ 叫它的人要清楚这是**重操作**（实测 R5m2 45MP：1182 ms / 258 MB），必须放后台线程。

    ⚠ 线性 DNG（ACR 的 JPEG XL 渲染 DNG）走 `dng_linear.decode_native`：返回的
      `uint16` 已经是过完 LinearizationTable / 黑白电平的**源空间线性值**，
      矩阵是「源空间 → 线性 sRGB」。分块渲染因此与整幅预览仍逐像素一致。
    """
    p = Path(path)
    try:
        from .dng_linear import is_rendered_linear_dng as _is_rendered

        _rendered = bool(_is_rendered(p))   # 同 decode_linear_srgb：渲染 DNG 不给 LibRaw
    except Exception:  # noqa: BLE001
        _rendered = False
    if _rendered:
        from .dng_linear import decode_native

        return decode_native(p)
    try:
        with rawpy.imread(str(p)) as raw:
            m, is_cmatrix = _pick_camera_matrix(raw)
            cam = raw.postprocess(
                output_color=rawpy.ColorSpace.raw,
                output_bps=16,
                half_size=False,              # ← 与预览相反：这里要全分辨率
                use_camera_wb=True,
                no_auto_bright=True,
                highlight_mode=2,
                adjust_maximum_thr=0.0,
                user_flip=-1,                 # 与预览用同一份方向信息，否则分块会错位
            )
            if cam.dtype != np.uint16:
                raise RuntimeError(T("解码输出类型异常（{0}），不是 16 位整型。").format(cam.dtype))
            matrix = _resolve_camera_matrix(p, raw)
    except Exception as libraw_error:  # noqa: BLE001 —— 只在"线性 DNG"时才接管
        from .dng_linear import LinearDngError, decode_native, inspect

        try:
            info = inspect(p)
        except Exception:  # noqa: BLE001
            info = None
        if info is None:
            raise RuntimeError(
                T("LibRaw 无法解码这张文件：{0}").format(libraw_error)
            ) from libraw_error
        try:
            return decode_native(p, info=info)
        except LinearDngError as exc:
            raise RuntimeError(str(exc)) from exc
    return np.ascontiguousarray(cam), matrix


def render_region(
    cam_u16: np.ndarray,
    matrix: np.ndarray,
    rect: tuple[int, int, int, int],
    **kwargs,
) -> QImage:
    """从**全分辨率相机原生**数据渲染一个矩形区域（1:1 查看用）。

    `rect` = `(x0, y0, x1, y1)`，像素坐标，**右开区间**（与 numpy 切片一致）。
    其余关键字参数原样转给 `render_preview`（曝光/影调曲线/色相层/降噪/锐化），
    所以分块与整幅预览的颜色逐像素一致。

    ⚠⚠ **降噪/锐化是空间算子**（明度降噪等效支撑 ~20 px、锐化 ~5 px）。直接按 rect
    切片渲染，块边界上会出现接缝（边缘复制当成真实边界）。所以只要 `luma_nr` /
    `sharpen` > 0，就**多渲染一圈 margin 再把中间裁回来**：块内像素看到的都是真实
    邻居，接缝消失。默认全 0 时 margin=0，与历史路径**逐位相同**。
    """
    x0, y0, x1, y1 = rect
    h, w = cam_u16.shape[:2]
    # LUT 的 LP/HP 半径必须按**全图长边**算（6000→12），不能按块的边长算（512→1）：
    # 按块算会让 1:1 查看与整幅预览的颜色不一致（一放大就跳色）。这里补一次。
    if kwargs.get("look_lut") is not None and kwargs.get("look_lut_radius") is None:
        from .lookfit import look_lut_radius
        kwargs["look_lut_radius"] = look_lut_radius(max(h, w))
    x0 = max(0, min(int(x0), w)); x1 = max(0, min(int(x1), w))
    y0 = max(0, min(int(y0), h)); y1 = max(0, min(int(y1), h))
    if x1 <= x0 or y1 <= y0:
        raise RuntimeError(T("渲染区域为空（{0}），请检查取景矩形。").format(str(rect)))
    margin = _region_margin(kwargs)
    if margin > 0:
        tx0, ty0 = max(0, x0 - margin), max(0, y0 - margin)
        tx1, ty1 = min(w, x1 + margin), min(h, y1 + margin)
        tile = np.ascontiguousarray(cam_u16[ty0:ty1, tx0:tx1, :3])
        img = render_preview(linear_from_camera(tile, matrix), **kwargs)
        return img.copy(x0 - tx0, y0 - ty0, x1 - x0, y1 - y0)
    tile = np.ascontiguousarray(cam_u16[y0:y1, x0:x1, :3])
    return render_preview(linear_from_camera(tile, matrix), **kwargs)


def _region_margin(kwargs: dict) -> int:
    """`render_region` 为避免空间算子接缝要向外多渲染的像素数（默认 0）。"""
    if _clamp01(kwargs.get("luma_nr", 0.0)) > 0.0:
        return 4 * int(LUMA_NR_R) * int(LUMA_NR_DS) + 4      # 系数支撑 ×2 + 放大
    if _clamp01(kwargs.get("sharpen", 0.0)) > 0.0:
        return 4 * int(SHARPEN_RADIUS) + 4
    return 0


def build_tone_lut(
    exposure_ev: float = 0.0,
    size: int = TONE_LUT_SIZE,
    knots: tuple[np.ndarray, np.ndarray] | None = None,
) -> np.ndarray:
    """把「曝光 × 基线影调」烘成一张 `uint8` LUT（长度 `size`，输入是 16 bit 线性）。

    `knots` = Camera Matching DCP 的 `ProfileToneCurve`（见 `acb/edit/tone.py`）。
    给了就用厂商曲线（**它的输出已经含编码**，所以不再串 sRGB）；没给就退回
    `srgb_oetf`——那时画面会偏平偏暗，这是已知空缺而不是 bug。
    """
    gain = np.float32(exposure_gain(exposure_ev))
    x = (np.arange(size, dtype=np.float32) / np.float32(size - 1) * gain)
    xc = np.clip(x, 0.0, 1.0).astype(np.float64)
    if knots is None:
        enc = srgb_oetf(xc)
    else:
        kx, ky = knots
        enc = np.interp(xc, kx, ky)
    return np.clip(enc * 255.0 + 0.5, 0.0, 255.0).astype(np.uint8)


_USER_TONE_SIZE = 257
_USER_TONE_GRID = np.linspace(0.0, 1.0, _USER_TONE_SIZE, dtype=np.float64)


def _bell(y: np.ndarray, center: float, width: float) -> np.ndarray:
    """平滑钟形权重（0..1）：`exp(-((y-center)/width)^2)`，用于分区影调调整。"""
    return np.exp(-((y - center) / width) ** 2)


def _smoothstep(lo: float, hi: float, x: np.ndarray) -> np.ndarray:
    t = np.clip((x - lo) / max(hi - lo, 1e-9), 0.0, 1.0)
    return t * t * (3.0 - 2.0 * t)


@functools.lru_cache(maxsize=64)
def _user_tone_lut_cached(key: tuple[float, float, float, float, float]) -> np.ndarray:
    contrast, highlights, shadows, whites, blacks = key
    x = _USER_TONE_GRID
    # ① 对比：绕中灰的线性拉伸（正 = 两端拉开）
    y = 0.5 + (x - 0.5) * (1.0 + 0.55 * contrast)
    # ② 高光/阴影：分区提亮/压暗（±100 对应 ±0.22 编码值，肉眼明显但不炸）
    y = y + highlights * 0.22 * _bell(y, 0.78, 0.22)
    y = y + shadows * 0.22 * _bell(y, 0.22, 0.22)
    # ③ 白色/黑色：端点附近整体抬压（±100 对应 ±0.12 编码值）
    y = y + whites * 0.12 * _smoothstep(0.55, 1.0, np.clip(y, 0.0, 1.0))
    y = y + blacks * 0.12 * (1.0 - _smoothstep(0.0, 0.45, np.clip(y, 0.0, 1.0)))
    y = np.clip(y, 0.0, 1.0)
    # ④ 强制单调：ACR 的滑杆组合也必须给出非递减曲线，否则渐变上会出现反转条带。
    return np.maximum.accumulate(y)


def user_tone_lut(tone: dict | None) -> np.ndarray | None:
    """影调五项 → 编码域 `encoded → encoded` 的 257 点 LUT；全 0 时返回 None。

    `tone` 来自 `params.tone_adjustment()`（ACR 刻度 ÷ 100）。
    """
    if not tone:
        return None
    key = tuple(round(float(tone.get(k, 0.0)), 4)
                for k in ("contrast", "highlights", "shadows", "whites", "blacks"))
    if all(abs(v) < 1e-6 for v in key):
        return None
    return _user_tone_lut_cached(key)


def monotone_cubic_eval(
    xs: np.ndarray,
    ys: np.ndarray,
    query: np.ndarray,
) -> np.ndarray:
    """**单调三次 Hermite**（Fritsch–Carlson / PCHIP）在 `query` 上求值。

    为什么不用 `np.interp`（折线）：用户 2026-10-18 明确要求「达芬奇那种平滑过渡，
    不是 ACR 的两点一直线」——折线在控制点处一阶导数突变，画面上表现为**断层**：
    渐变（天空、皮肤、背景虚化）跨过控制点时会出现一条可见的亮度台阶。
    单调三次的每条线段是三次多项式，一阶导数在控制点两侧**连续**，所以过渡平滑。

    为什么不用自然三次样条：自然样条会**过冲**（overshoot）——在两个相近控制点后面
    甩出一个反向鼓包，等于在平滑渐变里凭空造出一条亮/暗带，而且它不保证单调。
    Fritsch–Carlson 用"加权调和平均"定切线（`w1/w2` 用的 2:1 权重），并对端点切线
    做符号/幅度钳制，**数学上保证不改变单调性**。

    端点切线用单侧差分再加钳制（与 scipy 的 PCHIP 端点公式同源），否则首尾两段会
    出现过冲 —— 那是画面上最容易被看出来的地方（高光/暗部端点）。
    """
    x = np.asarray(xs, dtype=np.float64)
    y = np.asarray(ys, dtype=np.float64)
    q = np.clip(np.asarray(query, dtype=np.float64), x[0], x[-1])
    n = x.size
    h = np.diff(x)
    delta = np.diff(y) / h
    m = np.zeros(n)
    # 内部点：单调性保持的加权调和平均
    for i in range(1, n - 1):
        if delta[i - 1] * delta[i] <= 0.0:
            m[i] = 0.0
        else:
            w1 = 2.0 * h[i] + h[i - 1]
            w2 = h[i] + 2.0 * h[i - 1]
            m[i] = (w1 + w2) / (w1 / delta[i - 1] + w2 / delta[i])
    # 端点：单侧差分 + 防过冲钳制
    m[0] = _pchip_end_slope(h[0], h[1] if n > 2 else h[0],
                            delta[0], delta[1] if n > 2 else delta[0])
    m[-1] = _pchip_end_slope(h[-1], h[-2] if n > 2 else h[-1],
                             delta[-1], delta[-2] if n > 2 else delta[-1])
    # 定位区间并求 Hermite 值
    idx = np.clip(np.searchsorted(x, q, side="right") - 1, 0, n - 2)
    t = (q - x[idx]) / h[idx]
    t2 = t * t
    t3 = t2 * t
    h00 = 2.0 * t3 - 3.0 * t2 + 1.0
    h10 = t3 - 2.0 * t2 + t
    h01 = -2.0 * t3 + 3.0 * t2
    h11 = t3 - t2
    return (h00 * y[idx] + h10 * h[idx] * m[idx]
            + h01 * y[idx + 1] + h11 * h[idx] * m[idx + 1])


def _pchip_end_slope(h0: float, h1: float, d0: float, d1: float) -> float:
    """PCHIP 的单侧端点切线（含防过冲钳制）。"""
    if d0 == 0.0:
        return 0.0
    m = ((2.0 * h0 + h1) * d0 - h0 * d1) / (h0 + h1)
    if m * d0 <= 0.0:
        return 0.0
    if d0 * d1 < 0.0 and abs(m) > abs(3.0 * d0):
        return 3.0 * d0
    return m


def curve_lut(curve_points: list | None) -> np.ndarray | None:
    """用户点曲线（0..255 的 (x, y) 点列）→ 编码域 257 点 LUT；恒等时返回 None。

    ⚠ 插值用**单调三次**（`monotone_cubic_eval`），不是折线 —— 理由见该函数
      docstring（用户要"达芬奇那种平滑"）。
    ⚠ 点列必须按 x 升序（`params.EditParams.curve_points` 的约定）；这里不排序。
    """
    if not curve_points or len(curve_points) < 2:
        return None
    pts = np.asarray(curve_points, dtype=np.float64)
    xs = pts[:, 0] / 255.0
    ys = pts[:, 1] / 255.0
    if np.any(np.diff(xs) <= 0.0):
        return None                      # x 不严格升序：宁可不生效，也不要静默错位
    lut = monotone_cubic_eval(xs, ys, _USER_TONE_GRID)
    if np.allclose(lut, _USER_TONE_GRID, atol=1e-6):
        return None
    # 单调三次本身保证单调；这里再兜一次（浮点边界 + 端点钳制后的极端情况）
    return np.maximum.accumulate(np.clip(lut, 0.0, 1.0))


# ---------------------------------------------------------------- 六条曲线（LTL/STS/CTC/LTS/LTC/CTS）
# 用户 2026-10-18 定稿（C = **对比度**，不是色相）：
#   · 同量曲线（LTL / STS / CTC）：中性线 = **对角线**（x=y 无改动，y 是同单位输出值）
#   · 跨量曲线（LTS / LTC / CTS）：中性线 = **水平中线 y=128**（y 映射成倍率：
#     128→1.0×、0→0×、255→2.0×）—— 达芬奇那种"跨量曲线默认是一条横线"的手感。
#   · LTL 已经在 `build_luma_lut` 里合成（编码域 y→y），这里处理另外五条。
#
# 「对比度」的逐像素定义（关键决定）：**局部对比度 = |Y − 低通(Y)|**
#   对比度是全局量，曲线横轴必须是"每个像素自己带的数"。局部细节振幅就是
#   「这块地方有多强的细节」：平坦天空 ≈0、密集树叶 ≈ 大。于是
#     LTC = 按亮度调细节强度、CTC = 按细节强度调细节、CTS = 按细节强度调饱和度。
CONTRAST_SCALE = 16.0
#: 局部对比度算子的低通半径（5×5）。与色相层的 LP/HP 同半径，手感一致。
CONTRAST_RADIUS = 2
#: 局部对比度 → 0..255 索引时的上限（超过就按 255 取）。
CONTRAST_MAX = 255.0


def _curve_lut_256(points) -> np.ndarray:
    """曲线点列（0..255，x 严格升序）→ 256 项查表，**同一份单调三次插值**。"""
    pts = np.asarray(points, dtype=np.float64)
    q = np.arange(256, dtype=np.float64)
    return np.clip(monotone_cubic_eval(pts[:, 0], pts[:, 1], q), 0.0, 255.0)


def _curve_is_identity(points, kind: str) -> bool:
    """这条曲线是否等于中性线（对角线 / 水平中线）—— 是的话整段跳过（逐位不变）。"""
    if not points or len(points) < 2:
        return True
    pts = np.asarray(points, dtype=np.float64)
    if kind == "diagonal":
        return bool(np.all(np.abs(pts[:, 1] - pts[:, 0]) <= 1e-9))
    return bool(np.all(np.abs(pts[:, 1] - 128.0) <= 1e-9))


def _gain_from_lut(lut: np.ndarray, kind: str) -> np.ndarray:
    """曲线查表 → **倍率表**（0..255 → 0..3）。对角线型按 y/x，中线型按 y/128。"""
    if kind == "diagonal":
        x = np.arange(256, dtype=np.float64)
        gain = np.ones(256, dtype=np.float64)
        # x=0 处用 1..2 的斜率（0/0 无定义；整条对角线时斜率也是 1）
        gain[1:] = lut[1:] / x[1:]
    else:
        gain = lut / 128.0
    return np.clip(gain, 0.0, 3.0).astype(np.float32)


#: 每条曲线属于哪种中性线（与 `params.CURVE_NEUTRAL` 同源；这里只用于增益换算）。
_CURVE_KIND = {
    "STS": "diagonal", "CTC": "diagonal", "LTS": "midline",
    "LTC": "midline", "CTS": "midline",
}


def curve_gain_tables(curves: dict | None) -> dict[str, np.ndarray]:
    """`EditParams.curves` → 需要的倍率表（恒等/缺省的键**不出现**）。"""
    out: dict[str, np.ndarray] = {}
    if not curves:
        return out
    for key, kind in _CURVE_KIND.items():
        pts = curves.get(key)
        if not pts or _curve_is_identity(pts, kind):
            continue
        out[key] = _gain_from_lut(_curve_lut_256(pts), kind)
    return out


def contrast_measure(y: np.ndarray) -> np.ndarray:
    """**局部对比度**（0..255 float32）：`|Y − 5×5 低通(Y)| × CONTRAST_SCALE × 255`。"""
    lp = _box_axis_fast(y, CONTRAST_RADIUS, 0)
    lp = _box_axis_fast(lp, CONTRAST_RADIUS, 1)
    cm = np.abs(y - lp) * np.float32(CONTRAST_SCALE * 255.0)
    return np.clip(cm, 0.0, CONTRAST_MAX)


def build_luma_lut(
    exposure_ev: float = 0.0,
    size: int = TONE_LUT_SIZE,
    knots: tuple[np.ndarray, np.ndarray] | None = None,
    tone: dict | None = None,
    curve_points: list | None = None,
) -> np.ndarray:
    """「曝光 × 基线影调 × 用户影调 × 用户点曲线」→ **线性亮度**的 LUT（float32）。

    ⚠⚠ 为什么必须作用在**亮度**上，而不是逐通道查表（2026-10-18 定位到的根因）：
      逐通道套非线性曲线会**旋转色相**。实测同一批图：
          只走矩阵 + sRGB 编码（不套曲线）→ dhue = **−1.7°**
          套上逐通道曲线                → dhue = **+11.5°**（全为正）
      两者唯一差别就是曲线，而色相偏转正好在两个机型上都是 +15° —— 这是原理性的，
      换曲线形状（含 ACES filmic）都改不掉。正解是 Canon DPP / ACES 的做法：
      **曲线只作用在亮度上，RGB 按同一比例缩放**（比例不变 ⇒ 色相不变）。
    """
    gain = np.float32(exposure_gain(exposure_ev))
    x = np.arange(size, dtype=np.float32) / np.float32(size - 1) * gain
    xc = np.clip(x, 0.0, 1.0).astype(np.float64)
    if knots is None:
        # 没有拟合曲线时退回 sRGB 编码形状（当作"亮度→线性"的近似），仅作兜底。
        y = srgb_oetf(xc)
    else:
        kx, ky = knots
        y = np.interp(xc, kx, ky)
    # 用户影调（对比/高光/阴影/白/黑）与点曲线都作用在**编码域**，串在基线之后。
    # 两者都只是"把 y 再映射一遍"，所以可以直接合成进同一条 LUT（零额外开销）。
    user = user_tone_lut(tone)
    if user is not None:
        y = np.interp(y, _USER_TONE_GRID, user)
    curve = curve_lut(curve_points)
    if curve is not None:
        y = np.interp(y, _USER_TONE_GRID, curve)
    return np.clip(y, 0.0, 1.0).astype(np.float32)


_ENCODE_LUT: np.ndarray | None = None


def _encode_table() -> np.ndarray:
    """线性 0–1（16 bit 量化）→ sRGB 编码 uint8 的查表（惰性构建一次）。"""
    global _ENCODE_LUT
    if _ENCODE_LUT is None:
        grid = np.linspace(0.0, 1.0, TONE_LUT_SIZE, dtype=np.float64)
        _ENCODE_LUT = np.clip(srgb_oetf(grid) * 255.0 + 0.5, 0.0, 255.0).astype(np.uint8)
    return _ENCODE_LUT


def _apply_sat_gains_f(rgb_255: np.ndarray, gains: np.ndarray) -> np.ndarray:
    """`_apply_sat_gains` 的**算术核心**：输入输出都是 float32（0–255 编码域），**不量化**。

    拆出这一层是为了 16 bit 导出：如果只给 8 bit 精度披一层 16 bit 的壳，那是静默
    欺骗（实测 16 bit 唯一值只有 **163**，等于 8 bit）。8 bit 预览走 `_apply_sat_gains`
    （末端截断），16 bit 导出走本函数（保留小数）。

    ⚠ 用整数化算带号（`luma/51` 取整）= 免掉 `np.digitize` 的查找/排序开销。
      带边界是等距的 0/0.2/0.4/0.6/0.8/1.0，在 0–255 上正好是 0/51/102/153/204/255。
    ⚠ 全部走 **float32 + 原地运算**：这段在每帧热路径上（2048 长边约 840 万个数），
      用 float64 或让 numpy 反复分配临时数组会直接从 20 ms 涨到 250 ms
      （2026-10-18 实测：第一版每帧 **251.7 ms**，优化后见下方基准）。
    保亮度：`out = Y + g·(rgb − Y)`——只改饱和度，不动明度（影调已单独拟合，
    不能再被这一层搅动）。
    """
    lut = np.asarray(gains, dtype=np.float32)
    src = np.asarray(rgb_255, dtype=np.float32)
    r = src[..., 0]
    g = src[..., 1]
    b = src[..., 2]
    y = r * np.float32(0.2126) + g * np.float32(0.7152) + b * np.float32(0.0722)
    # 带号用 intp 索引（numpy 对 uint8 索引数组会先内部转换，实测更慢）。
    band = (y * np.float32(1.0 / 51.0)).astype(np.intp)
    np.minimum(band, len(lut) - 1, out=band)
    k = lut[band]                      # 每像素增益
    # out = k·C + (1−k)·Y（等价于 Y + k·(C−Y)，但少一遍减法）
    offset = y * (np.float32(1.0) - k)
    out = np.empty_like(src)
    for channel, source in enumerate((r, g, b)):
        target = out[..., channel]
        np.multiply(source, k, out=target)
        np.add(target, offset, out=target)
    np.clip(out, np.float32(0.0), np.float32(255.0), out=out)
    return out


def _apply_sat_gains(rgb_u8: np.ndarray, gains: np.ndarray) -> np.ndarray:
    """8 bit 预览出口：核心 + **末端截断**（与历史行为逐字节一致）。"""
    return _apply_sat_gains_f(np.asarray(rgb_u8, dtype=np.float32), gains).astype(np.uint8)


_HUE_LUTS: dict | None = None

# 明度带边界换算到 Lab 的 `f(t)` 域：`L* = 116·f − 16` ⇒ `f = (L*+16)/116`。
# 这样取带号只要拿已经算好的 `f1` 做两次比较，**不必先算 L***（几乎免费）。
# 边界本身是 `tone.HUE_BAND_L` 的唯一真源，不在这里另抄一份数字。
_HUE_BAND_F = tuple((float(edge) + 16.0) / 116.0 for edge in HUE_BAND_L)

# 低彩度闸门（2026-10-18）：色相层的增益与旋转按**输入彩度**渐变放行。
#
# 为什么必须有：增益是"把我们的彩度往相机 JPEG 拉"，但**低彩度像素的 C\* 基本就是
# 噪声本身**。18 张实测（2048 长边）：暗部（L*<25）C* 中位 2.3–14.5、逐图中位约 4；
# 同一批图暗部 a*/b* 的高频残差 std 中位 3.3。对这些像素乘 2.6 等于把彩噪放大
# 2.6 倍 —— 用户 2026-10-18 报的"人像彩噪明显"就是它（`_MG_4407` 暗部彩噪残差
# 5.61 → 7.47，+33%）。
#
# ⚠ **阈值不能直接设在逐像素 C\* 上**：`_G4A1590`（雾天城市）整幅 C* 只有 5–12，
# 和 `_MG_4407` 暗部噪声的 C*（约 4）用同一个绝对阈值分不开 —— 实测直接闸门
# (6,13) 会把 `_G4A1590` 的增益整幅关掉（C* 比 1.01 → 0.56、dE 5.10 → 6.63）。
# 所以先做 **4×4 块均值**再算 C*：随机噪声被平均掉（块内 σ/4，实测块 C*
# 中位 0.2–0.9），而真实的低饱和色（雾/灰墙）在块均值里几乎不变。
# 阈值取块均值 C* ≤ 2 完全不动、≥ 6 全量放行、两端 smoothstep。
HUE_GATE_C_LO = 2.0
HUE_GATE_C_HI = 6.0
HUE_GATE_BLOCK = 4             # 块均值边长（像素）

# 色相层的 LP/HP 拆分（2026-10-18）：增益与旋转**只作用在低频色度**，高频原样通过。
#
# 为什么必须拆（用户报"人像彩噪"，闸门治不了）：
#   闸门按 C* 放行，而**皮肤并不低彩度**（C*≈20），所以那一整块皮肤的每个像素的
#   a*/b* 都被乘了 g（实测 `_MG_4407` 皮肤 σ 5.15 → 6.61、绿网 5.75 → 7.49）。
#   把增益压回 1.65 也治不好（σ 7.62 vs 7.41）——因为噪声和真实颜色**在同一批
#   像素里**，按 C* 分不开，只能按**频率**分：
#       高频 = 细节 + 噪声（不该放大）      低频 = 真实颜色（该放大）
#   所以 out = T(LP) + HP：噪声落在 HP 里，不受 g 影响。
#
# 核的选择（`HUE_LPHP_RADIUS`/`HUE_LPHP_PASSES`，可分离 box，移位累加实现）：
#   混色宽度 = 2·半径（px）。实测（`build/_lphp_edge.py` + `build/_lphp_1to1.py`）：
#       核        混色宽度  皮肤 σ(1:1)  绿网 σ(1:1)  皮肤 σ(预览)
#       逐像素 r=0   0 px     7.870       7.665       6.606
#       3×3   r=1    2 px     6.713       6.862       5.007
#       5×5   r=2    4 px     5.931       6.264       4.834
#       7×7   r=3    6 px     —           —           4.785
#   ⇒ 取 **5×5（r=2）**：3×3 只把皮肤压到 6.71（目标 6.0，−14.7%）不达标；5×5 到
#     5.93（−24.6%）达标；7×7 再多只降 1%，混色却更宽。
#   ⚠ **混色 4 px 是这条路的代价**（>3 px 的软线）。试过"两尺度 + 强色边守卫"
#     （真实色边处退回 3×3、判据按本图彩噪 σ 定）：`mix>2 Lab` 的列数**一个都没少**
#     （大色边的偏差本来就要横跨 4 列才衰减到 2 Lab 以下），σ 只多 0.4% ⇒ 未采用。
HUE_LPHP_RADIUS = 2
HUE_LPHP_PASSES = 1
# 低通是否也只作用于闸门（False = 闸门仍用旧的 4×4 块均值）
HUE_LPHP_GATE_FROM_LP = False


def _box_blur_axis(x: np.ndarray, r: int, axis: int) -> np.ndarray:
    """沿一个轴做 `(2r+1)` 抽头 box 均值（**边缘复制**）。

    两条实现，按半径选：
      · `r ≤ 2`：**移位累加**（2·r 次整块加法，无前缀和）—— numpy 的
        `cumsum(axis=0)` 是跨行访问（2048×1367 实测单趟 ~24 ms），移位加法只要 ~5 ms。
      · `r > 2`：边缘 pad + 前缀和，一趟 O(N)。
    两者都与 `build/_noise_metrics._box1d` **逐位一致**（单元测试 maxdiff 0.0，
    含 2×4 / 3×17 这类比核还小的退化输入）。
    """
    if r <= 0:
        return x
    n = x.shape[axis]
    r2 = 2 * r
    if r <= 2 and n > r2 + 1:
        acc = np.array(x, dtype=np.float32, copy=True)
        first = [slice(None)] * x.ndim
        first[axis] = 0
        last = [slice(None)] * x.ndim
        last[axis] = n - 1
        x0 = np.expand_dims(x[tuple(first)], axis)
        xn = np.expand_dims(x[tuple(last)], axis)
        for k in range(1, r + 1):
            # 左移：把 x[i+k] 加到 i
            a = [slice(None)] * x.ndim
            a[axis] = slice(0, n - k)
            b = [slice(None)] * x.ndim
            b[axis] = slice(k, n)
            acc[tuple(a)] += x[tuple(b)]
            # 右端（窗口越过 n−1 的 k 个位置）按边缘复制补 x[n−1]
            a[axis] = slice(n - k, n)
            acc[tuple(a)] += xn
            # 右移：把 x[i−k] 加到 i
            a[axis] = slice(k, n)
            b[axis] = slice(0, n - k)
            acc[tuple(a)] += x[tuple(b)]
            # 左端按边缘复制补 x[0]
            a[axis] = slice(0, k)
            acc[tuple(a)] += x0
        acc *= np.float32(1.0 / (2 * r + 1))
        return acc
    pad = [(0, 0)] * x.ndim
    pad[axis] = (r, r)
    xp = np.pad(x, pad, mode="edge")
    c = np.cumsum(xp, axis=axis, dtype=np.float32)
    zshape = list(c.shape)
    zshape[axis] = 1
    c = np.concatenate([np.zeros(zshape, np.float32), c], axis=axis)
    hi = [slice(None)] * x.ndim
    hi[axis] = slice(r2 + 1, r2 + 1 + n)
    lo = [slice(None)] * x.ndim
    lo[axis] = slice(0, n)
    out = c[tuple(hi)]
    out -= c[tuple(lo)]
    out *= np.float32(1.0 / (2 * r + 1))
    return out


def _box_blur_2d(x: np.ndarray, r: int, passes: int) -> np.ndarray:
    """可分离 box 低通（`passes` 次），返回新数组；`r <= 0` 时原样返回。"""
    y = x
    for _ in range(max(0, int(passes))):
        y = _box_blur_axis(y, r, 0)
        y = _box_blur_axis(y, r, 1)
    return y


def _chroma_lowpass(a: np.ndarray, b: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """色度低通：返回 `(a_LP, b_LP)`，核由 `HUE_LPHP_RADIUS/PASSES` 决定。

    ⚠ **混色宽度**（实测，`build/_lphp_edge.py`，合成阶跃色边）：
      `r=1`(3×3) 2 px / `r=2`(5×5) **4 px** / `r=3`(7×7) 6 px；`passes=2` 更平滑但
      **宽度按支撑相加**（2×5×5 = 8 px）。人眼对色边敏感，所以取多宽的核是
      "降噪 vs 色边"的**真实二选一**，本轮实测结论：
        · 3×3（混色 2 px）只能把皮肤 σ 从 7.870 压到 6.713（−14.7%）—— **不达标**；
        · 5×5（混色 4 px）压到 **5.931**（−24.6%）—— 达标，故取 5×5。
      试过"两尺度 + 强色边守卫"（窄核守色边、宽核守噪声，判据按本图 σ 定）：
      `mix>2 Lab` 的列数**一个都没少**（大色边的偏差本来就要横跨 4 列才衰减到 2 Lab
      以下），σ 只多 0.4%，不值得那 10 ms 与一层复杂度 ⇒ 未采用。

    ⚠ 逐通道分开算（不 stack 成 (H,W,2)）：16 bit 导出是全分辨率 45MP，
      叠成两通道 + padding + cumsum 会多占 ~1.1 GB（会 OOM）。
    """
    r = int(HUE_LPHP_RADIUS)
    p = int(HUE_LPHP_PASSES)
    if r <= 0 or p <= 0:
        return a, b
    return _box_blur_2d(a, r, p), _box_blur_2d(b, r, p)


def _hue_luts() -> dict:
    """色相层用的查表（惰性构建一次，共 ~0.8 MB）。

    为什么要查表：这一层每帧要作用在 280 万像素上，原始实现直接调 `**2.4`、
    `np.cbrt`、`np.arctan2`、`np.cos/sin`、`**3`、`**1/2.4` 六个超越函数，
    实测 **518–929 ms/帧**（2048 长边），拖动停手后要等近 1 秒。
    全部换成查表 + 把"逐像素质点三角"换成 12 项常数表后 **260 ms**，输出等价
    （逐像素平均差 0.019/255，>2 的像素 0.04%，只在扇区边界上跳变）。
    """
    global _HUE_LUTS
    if _HUE_LUTS is None:
        n = 65536
        d = 6.0 / 29.0
        # f(t)：Lab 的立方根段 + 小值线性段（合并进一张表，省掉逐像素 np.where）
        tg = np.linspace(-0.1, 2.0, n)
        f_lut = np.where(tg > d ** 3, np.cbrt(np.maximum(tg, 0.0)),
                         tg / (3 * d * d) + 4.0 / 29.0).astype(np.float32)
        ug = np.linspace(-0.5, 2.0, n)
        inv_lut = np.where(ug > d, ug ** 3,
                           3 * d * d * (ug - 4.0 / 29.0)).astype(np.float32)
        u8 = np.arange(256, dtype=np.float64) / 255.0
        dec = np.where(u8 <= 0.04045, u8 / 12.92,
                       ((u8 + 0.055) / 1.055) ** 2.4).astype(np.float32)
        # 16 bit 出口用的**浮点**编码/解码表（8 bit 的表会先把输入量化，导出就没精度了）
        g16 = np.linspace(0.0, 1.0, n, dtype=np.float64)
        dec16 = np.where(g16 <= 0.04045, g16 / 12.92,
                         ((g16 + 0.055) / 1.055) ** 2.4).astype(np.float32)
        enc16 = np.where(
            g16 <= 0.0031308, g16 * 12.92,
            1.055 * np.power(np.maximum(g16, 0.0031308), 1.0 / 2.4) - 0.055
        ).astype(np.float32)
        k_f = np.float32((n - 1) / 2.1)
        k_u = np.float32((n - 1) / 2.5)
        d65 = _D65.astype(np.float32)
        # 把「除以白点 × 映射到表索引」并进矩阵：`idx_f = lin @ m1s + b_f`。
        # 原先是 `xyz = lin @ m1` 之后再做一次 3 通道乘 — 每帧多 33 MB 的临时数组（实测 ~10 ms）。
        m1 = _SRGB_TO_XYZ.T.astype(np.float32)
        m1s = (m1 * (k_f / d65)[None, :]).astype(np.float32)
        # 同理把 `xyz2 *= d65` 并进 m2（逆变换侧）。
        m2 = _XYZ_TO_SRGB.T.astype(np.float32)
        m2s = (m2 * d65[:, None]).astype(np.float32)
        _HUE_LUTS = {
            "f": f_lut,
            "inv": inv_lut,
            "dec": dec,
            "dec16": dec16,
            "enc16": enc16,
            "enc": _encode_table(),          # 直接出 uint8，省掉最后的乘加裁
            "k_f": k_f, "b_f": np.float32(0.1 * (n - 1) / 2.1),
            "k_u": k_u, "b_u": np.float32(0.5 * (n - 1) / 2.5),
            "m1": m1s,
            "m2": m2s,
            "d65": d65,
            "six_over_pi": np.float32(6.0 / np.pi),
            # 扇区号由 arctan2 直接算（∈ (−6,6]），+6 后是 0..12；再映射回 0..11
            "sector_map": ((np.arange(13) + 6) % 12).astype(np.intp),
            "limit": np.float32(n - 1),
        }
    return _HUE_LUTS


# ------------------------------------------------------------ 显示色度降噪
#
# 为什么要有**独立**的这一段（2026-10-18，用户报"人像彩噪"）：
# 色相层给彩度乘 g（实测 1.0–2.6）⇒ 彩噪按 g 一起被放大。LP/HP 拆分已经让
# "矩阵作用不到高频"，但**放大器不止一个**：WB / 曝光 / 饱和度层都在放大彩度
# 噪声，1:1 看仍有细颗粒与低频色斑。RawLab 把它做成**饱和度之后的独立显示
# 降噪段**（`color-contract.md:104-121`：… → HSL → 显示色度降噪 → 细节 → …），
# 算法是 **guided filter、Lab 域**（OpenCV 在它那里的**唯一**用途）；DPP 则把它
# 拆成**独立的 blot 算子**（`bApplyBlot` / `BlotSwitch` / `BlotColor` /
# `PBR_YNR_BLOT_SUB_T`），与亮度降噪 YNR 不是一个开关。
#
# 本实现按这两条事实落地：
#   · **只动 a\*/b\***，L\* 逐位不变（引导图 = L\*，输出不重建亮度）⇒ 明暗纹理
#     （建筑窗格、树叶）一个像素都不动；
#   · **两段尺度**：细颗粒（**系数**在 1/2 分辨率上算，r=1 ⇒ 等效 2 px）+
#     色斑/blot（1/4 分辨率，r=6 ⇒ 等效 ~24 px，低强度、只给低频修正），
#     两段各有自己的强度 —— 对应 DPP 的"blot 独立算子"；
#   · **强度自适应**：按**本图实测**彩噪 σ_ab（a/b 减 1 px box 的残差，4× 抽样）
#     在 `CHROMA_NR_NOISE_LO/HI` 之间 smoothstep 定强，不是常量。18 张的 σ 分布
#     见 `build/_chroma_nr_stats.py`。
#
# ⚠ **近似声明**：只有**系数**在低分辨率上算（He & Sun 2015 的 fast guided
#   filter 思路），`q = mean_a·I + mean_b` 里的 I 仍是全分辨率 L\* ⇒ 1–2 px 的
#   亮度结构照样参与引导。误差实测见报告（vs 全分辨率版本，逐像素 RMS/max）。
# ⚠ 只在**色相层被调用时**执行：`--no-look` 口径必须逐项不变
#   （基线 1.89 / 1.60 / 10.26 / +1.2）。它的定位本来就是"修观感层放大的彩噪"。
CHROMA_NR_ENABLED = False
# ⚠ **默认关闭（2026-10-18 主控裁决）**，原因三条，别随手改回 True：
#   ① 用户报的是「**加了观感层之后**彩噪变明显」—— 这是**我们自己引入的回归**。
#      `HUE_LPHP_RADIUS` 的 LP/HP 拆分已经把它治好了（增益只作用低频，高频噪声
#      不再被放大），实测皮肤 σ 7.803 → 4.834（`build/_lphp_probe.py`）。
#      再叠一层降噪属于"改需求"，不是"修回归"。
#   ② 降噪必须覆盖 **2–8px** 频段（实测占彩噪能量 65–74%），而那正是细节所在；
#      做不好会糊掉树皮/窗格。它应该作为**独立功能**（像 ACR 的「减少杂色」
#      滑杆、RawLab 的显示色度降噪段）由用户控制，而不是观感层后面默认开。
#   ③ 代价太大：第一版 **+466 ms**；优化到"只有系数降分辨率"后 **+167 ms**
#      （2048×1367，`build/_chroma_nr_bench.py`），而 LP/HP 已经把彩噪增量
#      压掉了，这笔时间不值得花。要开就用
#      `python build/_nr_on.py tools/eval_tone.py …` 复现开启后的全部数字。
#   保留代码是因为定位/算法都可能复用（「减少杂色」滑杆已经接上，见下）。
# ⚠ 2026-10-18 起这个常量**不再是总开关**：`render_preview(chroma_nr=0..1)` 是用户
#   滑杆（UI 0–100 ÷ 100），常量只在 `chroma_nr=None`（历史脚本/老调用）时作为默认值。
#   UI 传 0 就是关；传 1 等价于旧的 `CHROMA_NR_ENABLED=True`。
CHROMA_NR_R_FINE = 1            # 细颗粒半径（**1/2 分辨率**像素 ⇒ 等效 2 px）
CHROMA_NR_R_BLOT = 6            # 色斑半径（1/4 分辨率 ⇒ 等效 ~24 px）
CHROMA_NR_EPS_FINE_L = 2.0      # 细尺度 eps，**L\* 单位**（引导图在 f 域）
CHROMA_NR_EPS_BLOT_L = 8.0      # 色斑尺度 eps（更大 ⇒ 只在很平的地方抹）
CHROMA_NR_BLOT_SHARE = 0.4      # 色斑段强度 / 细颗粒段强度
CHROMA_NR_STRENGTH_MAX = 0.60   # 上限（留 40% 残差，防"塑料感"）
CHROMA_NR_NOISE_LO = 1.5        # σ_ab 低于此：不降噪（干净图不动）
CHROMA_NR_NOISE_HI = 5.0        # 高于此：满强度
CHROMA_NR_BLOT_GUARD = 1.0      # blot 的"细尺度已改动量"护栏（Lab 单位）
CHROMA_NR_RENORM = True         # 去噪后按本图 mean C* 补回（只抬不压；见函数内 ⚠）
CHROMA_NR_RENORM_POWER = 0.5    # 补回比例：1=全额（mean 会顶到上限）/ 0=不补（Crat 跌破 0.90）

_NR_INV116 = np.float32(1.0 / 116.0)


def _box_axis_fast(x: np.ndarray, r: int, axis: int) -> np.ndarray:
    """`(2r+1)` 抽头 box（边缘复制）。**小半径走移位累加**。

    numpy 的 `cumsum(axis=0)` 在 C 序数组上是跨行访问（2048×1367 实测单趟
    ~24 ms，axis=1 只要 ~6 ms）；r ≤ 2 时 3–5 次移位加法更便宜。
    大半径（blot 段）仍走 cumsum —— 移位次数会随 r 线性涨。
    """
    if r <= 0:
        return x
    n = x.shape[axis]
    if r <= 2:
        acc = x.copy()
        for k in range(1, r + 1):
            if axis == 0:
                acc[:-k] += x[k:]
                acc[-k:] += x[-1]
                acc[k:] += x[:-k]
                acc[:k] += x[0]
            else:
                acc[:, :-k] += x[:, k:]
                acc[:, -k:] += x[:, -1:]
                acc[:, k:] += x[:, :-k]
                acc[:, :k] += x[:, :1]
        acc *= np.float32(1.0 / (2 * r + 1))
        return acc
    return _box_blur_axis(x, r, axis)


def _box2_fast(x: np.ndarray, r: int) -> np.ndarray:
    return _box_axis_fast(_box_axis_fast(x, r, 0), r, 1)


def _down2(x: np.ndarray) -> np.ndarray:
    """2×2 面积平均（奇数尾行/列丢掉，边缘效应 <1 px）。"""
    h, w = x.shape[:2]
    h2, w2 = h // 2, w // 2
    if h2 < 1 or w2 < 1:
        return x
    v = x[: h2 * 2, : w2 * 2]
    return (v[0::2, 0::2] + v[1::2, 0::2] + v[0::2, 1::2] + v[1::2, 1::2]) * np.float32(0.25)


def _up2(x: np.ndarray, shape: tuple[int, int], smooth: bool = True) -> np.ndarray:
    """整数倍放大到 `shape`：最近邻 + （可选）一次 3 抽头 `[1,1,1]/3`（边缘复制）。

    ⚠ 不用 PIL 的 float 双线性：0.7 MP → 2.8 MP 的 `mode="F"` resize 实测比
      "repeat + 两趟 3 抽头" 慢 3–4 倍（见报告的性能表）。色斑段的输出本身就
      是低频，`smooth=False`（纯 repeat）也看不出块。
    """
    h, w = shape
    ih, iw = x.shape[:2]
    if ih == h and iw == w:
        return x
    ry = max(1, int(round(h / max(ih, 1))))
    rx = max(1, int(round(w / max(iw, 1))))
    y = np.repeat(np.repeat(x, ry, axis=0), rx, axis=1)
    if y.shape[0] < h or y.shape[1] < w:
        y = np.pad(
            y,
            ((0, max(0, h - y.shape[0])), (0, max(0, w - y.shape[1]))),
            mode="edge",
        )
    if y.shape[0] != h or y.shape[1] != w:
        y = y[:h, :w]
    if not smooth:
        return y
    return _box_axis_fast(_box_axis_fast(y, 1, 0), 1, 1)


def _guided_coeffs(
    guide: np.ndarray, src: np.ndarray, r: int, eps: float
) -> tuple[np.ndarray, np.ndarray]:
    """guided filter 的系数图 `(mean_a, mean_b)`（在输入的分辨率上）。

    `q = mean_a·I + mean_b`；把系数和"作用分辨率"分开，是为了在 1/2 分辨率上
    算系数、再乘**全分辨率**的 I —— 这样 1–2 px 的亮度结构仍然参与引导，
    不会像"整幅降采样再放大"那样把彩度细节一起糊掉（实测 abHF −70%）。
    """
    m_g = _box2_fast(guide, r)
    m_gg = _box2_fast(guide * guide, r)
    m_p = _box2_fast(src, r)
    m_gp = _box2_fast(guide * src, r)
    var = m_gg - m_g * m_g
    cov = m_gp - m_g * m_p
    ak = cov / (var + np.float32(eps))
    bk = m_p - ak * m_g
    return _box2_fast(ak, r), _box2_fast(bk, r)


def _guided_filter_fast(
    guide: np.ndarray, src: np.ndarray, r: int, eps: float, ds: int = 1
) -> np.ndarray:
    """He 的 guided filter（`q = mean_a·I + mean_b`）；`ds>1` 时系数在 1/ds 分辨率算。"""
    if ds > 1:
        g = _down2(guide)
        p = _down2(src)
    else:
        g, p = guide, src
    ma, mb = _guided_coeffs(g, p, r, eps)
    if ds > 1:
        ma = _up2(ma, guide.shape[:2], smooth=False)
        mb = _up2(mb, guide.shape[:2], smooth=False)
    return ma * guide + mb


def _chroma_noise_sigma(a: np.ndarray, b: np.ndarray) -> float:
    """本图彩噪 σ（Lab 单位）：a/b 减 1 px box 的残差，4× 抽样。"""
    sa = a[::4, ::4]
    sb = b[::4, ::4]
    if sa.size < 64:
        return 0.0
    ra = sa - _box2_fast(sa, 1)
    rb = sb - _box2_fast(sb, 1)
    return float(np.sqrt(((ra * ra + rb * rb) * np.float32(0.5)).mean()))


def _smoothstep01(x: float, lo: float, hi: float) -> float:
    t = (float(x) - float(lo)) / max(float(hi) - float(lo), 1e-6)
    t = min(max(t, 0.0), 1.0)
    return t * t * (3.0 - 2.0 * t)


def _display_chroma_nr(
    a: np.ndarray,
    b: np.ndarray,
    f1: np.ndarray,
    *,
    strength: float | None = None,
    amount: float = 1.0,
) -> tuple[np.ndarray, np.ndarray]:
    """显示色度降噪：两段 guided filter（颗粒 / blot），**只改 a\\*/b\\***。

    `f1` = (L*+16)/116（引导图，色相层里已算好）。返回新数组（float32）。
    `strength` 缺省时按 `_chroma_noise_sigma` 实测值在 NOISE_LO/HI 间 smoothstep。
    `amount` = 用户滑杆（0..1）的**线性比例**：乘在自适应强度上 ⇒ 100 = 改造前
    `CHROMA_NR_ENABLED=True` 的满强度，50 = 一半，0 = 恒等（调用方通常直接跳过）。
    """
    if strength is None:
        sigma = _chroma_noise_sigma(a, b)
        strength = _smoothstep01(sigma, CHROMA_NR_NOISE_LO, CHROMA_NR_NOISE_HI) * float(
            CHROMA_NR_STRENGTH_MAX
        )
    strength = float(min(max(strength, 0.0), 1.0)) * float(min(max(amount, 0.0), 1.0))
    if strength <= 0.0:
        return a, b
    eps_fine = np.float32(CHROMA_NR_EPS_FINE_L) * _NR_INV116
    eps_fine = float(eps_fine * eps_fine)
    eps_blot = np.float32(CHROMA_NR_EPS_BLOT_L) * _NR_INV116
    eps_blot = float(eps_blot * eps_blot)

    # 计算域：**系数**在 1/2 分辨率上算（He & Sun 的 fast guided filter），
    # 但 `q = mean_a·I + mean_b` 里的 **I 仍是全分辨率 L\*** ⇒ 1–2 px 的亮度结构
    # 照样参与引导（"整幅降采样再放大"实测 abHF −70%，不能那么做）。
    shape = a.shape[:2]
    fd = _down2(f1)
    ad = _down2(a)
    bd = _down2(b)

    # ① 细颗粒：L* 引导，r=1（1/2 分辨率）⇒ 全分辨率等效 2 px。
    ma, mb = _guided_coeffs(fd, ad, int(CHROMA_NR_R_FINE), eps_fine)
    qa = _up2(ma, shape, smooth=False) * f1 + _up2(mb, shape, smooth=False)
    del ma, mb
    ma, mb = _guided_coeffs(fd, bd, int(CHROMA_NR_R_FINE), eps_fine)
    qb = _up2(ma, shape, smooth=False) * f1 + _up2(mb, shape, smooth=False)
    del ma, mb

    # ② 色斑（blot）：1/4 分辨率（等效 ~12 px），只在**细尺度判为平坦**处叠加。
    #    它只提供**低频修正** `ba − qa`，所以不会把细颗粒又糊回来。
    if CHROMA_NR_BLOT_SHARE > 0.0:
        r_blot = max(1, int(CHROMA_NR_R_BLOT))
        a4 = _down2(ad)
        b4 = _down2(bd)
        f4 = _box2_fast(_down2(fd), r_blot)
        qa4 = _down2(_down2(qa))
        qb4 = _down2(_down2(qb))
        ba4 = _guided_filter_fast(f4, a4, r_blot, eps_blot)
        bb4 = _guided_filter_fast(f4, b4, r_blot, eps_blot)
        # 护栏：细尺度改动量超过 GUARD 的地方判为"有真实色边"，不再往大尺度抹。
        flat4 = np.abs(qa4 - a4) + np.abs(qb4 - b4)
        wgt = np.float32(1.0) / (
            np.float32(1.0)
            + (flat4 * np.float32(1.0 / max(CHROMA_NR_BLOT_GUARD, 1e-6))) ** 2
        )
        s4 = np.float32(strength * CHROMA_NR_BLOT_SHARE) * wgt
        qa += _up2(s4 * (ba4 - qa4), shape, smooth=False)
        qb += _up2(s4 * (bb4 - qb4), shape, smooth=False)
        del a4, b4, f4, qa4, qb4, ba4, bb4, flat4, wgt, s4

    out_a = a + np.float32(strength) * (qa - a)
    out_b = b + np.float32(strength) * (qb - b)

    # ③ **色度均值归一**：去噪会削掉"噪声撑起来的"那一份 C*，18 张实测全图
    #    mean C* 掉 3–9% ⇒ 会破 `Crat ≥ 0.90` 门禁（基线中位 0.92，余量只有 2%）。
    #    按本图 mean C* 的比例补回（**只抬不压**），补的是**平滑后的**色度场，
    #    不是把噪声加回去。
    #    ⚠ 指数 `RENORM_POWER < 1`：全额补回会把 `mean`（整幅 RGB 均值漂移）顶到
    #      1.85 的上限（`_MG_4407` 1.37→2.10），而相机 JPEG 本身也是降过噪的 ——
    #      只补一半是「既不被判去饱和、也不把噪声撑出来的彩度当真理」的折中。
    if CHROMA_NR_RENORM:
        st = 4
        c0 = np.hypot(a[::st, ::st], b[::st, ::st]).mean()
        c1 = np.hypot(out_a[::st, ::st], out_b[::st, ::st]).mean()
        if float(c1) > 1e-6 and float(c0) > 1e-6:
            ratio = float(c0 / c1)
            k = float(np.clip(ratio ** float(CHROMA_NR_RENORM_POWER), 1.0, 1.15))
            if k > 1.001:
                out_a *= np.float32(k)
                out_b *= np.float32(k)
    return out_a.astype(np.float32), out_b.astype(np.float32)


# --------------------------------------------------------------- 明度降噪 / 锐化
#
# 顺序（照 ACR，**不能换**）：
#
#     线性 → 矩阵 → 影调曲线 → 编码 → 观感层(色相/饱和) → 色度降噪
#          → **明度降噪** → **锐化** → 输出
#
# 降噪必须在锐化之前：USM 是"高频 × 增益"，先锐化等于把噪声也放大一遍，
# 后面的降噪会把锐化出来的过冲当细节保住（降噪器只认识"局部方差大"）。
#
# 两条铁律（用户 2026-10-18 的要求，也是 ACR 的做法）：
#   · **明度降噪只动亮度**：只在 Y 上滤波，再把 `Y'/Y` 的比例**整像素**乘回 RGB。
#     逐通道滤波会让三个通道各自被平滑不同的量 ⇒ 边缘两侧出现彩边。
#   · **锐化也只作用在亮度上**：RGB 逐通道 USM 同样会产生色边（ACR 也是亮度锐化）。
#
# 为什么沿用 guided filter（不引入双边/小波）：色度降噪已经把 He 的 guided filter
# 落地并验证过（`_guided_coeffs` / `_up2`），**零新依赖**，而且它的性质正是这里要的
# —— 平坦区 a→0 退化成局部均值（降噪），强边缘处 a→1 原样通过（保边）。
# 明度侧用**自引导**（guide = src = Y）。
#
# 三个用户参数都是 0..1（UI 的 0–100 ÷ 100），**默认 0 ⇒ 根本不进这个函数**，
# 所以默认渲染与改造前逐位相同（`build/_fx_verify.py` 逐字节比对）。
LUMA_NR_R = 2                  # 系数在 1/2 分辨率上算，r=2 ⇒ 全分辨率 ~10 px 支撑
LUMA_NR_DS = 2                 # 系数降采样倍数（2 = 省一半以上的 box 时间）
LUMA_NR_EPS_K = 2.5            # eps = (K·σ_est)²：σ 按**本图实测**，干净图自动少动
LUMA_NR_EPS_MIN = 1.0 / 255.0  # eps 下限，防 σ_est≈0 时把平坦区抹成塑料
# ⚠ 2026-10-19 修正（子智能体实测，`build/_noise_lab.py`）：上面三个常量把降噪**夹死**了 ——
#   实测本图 σ_est = 5.92/255，而 `eps = clip(σ·2.5 = 14.8, ≤ EPS_MAX=6)/255` ⇒ 被上限截断，
#   guided filter 的系数 a 中位只有 0.435（只去掉约一半细颗粒）；更糟的是边缘掩膜：
#   本图的 |∇Y| 中位 **7.6/255 已经超过 EDGE_LO=6/255** ⇒ 61% 的像素掩膜已打开、平均
#   keep=0.28，剂量被掩膜吃掉。结果：`luma_nr` 推到 1.0 也只降 22% 噪声（1.579→1.231），
#   离相机 0.579 差 2 倍 ⇒ **滑杆形同虚设**（这就是"调了没反应"的真因）。
#   改：EPS_MAX 6→20/255 让 eps 真正随 σ 走；掩膜 LO/HI 抬到噪声梯度之上。
#   `luma_nr=0` 的默认渲染**逐位不变**（`_apply_detail_f` 在 ln=0 且无锐化/细节曲线时直接返回）。
LUMA_NR_EPS_MAX = 20.0 / 255.0  # 上限（原 6/255：把 2.4–3.3 倍于噪声的 eps 截断了）
LUMA_NR_SHADOW_FLOOR = 1.0 / 255.0   # 比这更暗的像素不按比例回写（会放大底噪）
# 边缘保护（"边缘不动"的硬要求）：guided filter 本身在 1–2 px 的**细线/纹理**上
# 会把它们当噪声抹掉（实测 1:1 绿网梯度只剩 59%）。所以在滤波结果上再乘一个
# `(1 − edge_weight)`：强梯度处原样保留 Y，平坦区照常降噪。
# 这不是"给指标开后门"——边缘附近的噪声本来就不显眼，ACR 的细节保护也是同一个取舍。
# ⚠ 掩膜阈值必须**高于噪声本身的梯度**，否则掩膜把降噪全挡掉（见上面的实测 7.6/255）。
LUMA_NR_EDGE_LO = 16.0 / 255.0
LUMA_NR_EDGE_HI = 40.0 / 255.0

SHARPEN_RADIUS = 1             # 3×3 box ×2 趟（σ≈1.2 px）——1:1 的细节尺度
SHARPEN_AMOUNT = 1.2           # sharpen=1 时的 USM 增益（ACR 100 大约也是这个量级）

# 「自然饱和度」的低彩度权重满值：C* 到这个值以后就完全保护（不再被 Vibrance 影响）。
# 取 60：皮肤（C*≈20）全额受益、饱和的绿叶/蓝天（C*≥60）基本不动 —— 这正是
# ACR Vibrance "保护已经饱和的颜色" 的语义。
VIBRANCE_C_FULL = 60.0
# 边缘遮罩（ACR 的 masking）：**固定值，不暴露第四个滑杆**（用户只要三个）。
# 平坦区的 |∇Y| 基本就是噪声本身（1:1 实测 σ≈2–4/255），LO 以上才开始锐化、
# HI 以上全量 ⇒ 噪声区被挡掉、真实边缘照常锐化。
SHARPEN_MASK_LO = 3.0 / 255.0
SHARPEN_MASK_HI = 12.0 / 255.0

_LUMA_W = np.array([0.2126, 0.7152, 0.0722], dtype=np.float32)

_IDENTITY_LOOK: tuple[np.ndarray, np.ndarray] | None = None


def _clamp01(x) -> float:
    """用户参数（0..1）夹到合法区间。`None`/布尔按旧语义兜底，坏值一律当 0。"""
    if x is None:
        return 0.0
    if isinstance(x, bool):
        return 1.0 if x else 0.0
    try:
        v = float(x)
    except (TypeError, ValueError):
        return 0.0
    if not np.isfinite(v):
        return 0.0
    return float(min(max(v, 0.0), 1.0))


def _chroma_amount(chroma_nr) -> float:
    """`chroma_nr` 用户参数 → 色度降噪的**强度比例**（1.0 = 已验证的满强度）。

    `None` 保留旧语义（跟 `CHROMA_NR_ENABLED` 常量走），让 `build/` 里的历史脚本
    与老的 `chroma_nr=True/False` 调用不用改；新的 UI 一律传 0..1 的浮点。
    """
    if chroma_nr is None:
        return 1.0 if CHROMA_NR_ENABLED else 0.0
    return _clamp01(chroma_nr)


def _apply_look_lut_f(rgb01: np.ndarray, lut: np.ndarray,
                      radius: int | None = None) -> np.ndarray:
    """3D LUT 观感层（相机匹配）：编码域 0–1 进、编码域 0–1 出。

    ⚠ 必须用 `apply_look_lut_preserve_detail`（LUT 只作用于**低频色度**、高频原样
      加回），不能用逐像素 `apply_look_lut`：逐像素版会把高频色噪一起乘以映射的
      局部斜率，实测全分辨率 dE 反而比现状差（6.575 vs 6.425）；低频版同时赢
      全分辨率（5.749）与低通（2.058 vs 3.645）。见 `build/_lut_out/lut_report.md`。

    与 `hue_layer` 的关系：两者**二选一**，都在同一位置（影调之后、用户色度之前）。
    LUT 表达力更强（能改"逐颜色的明度"），hue 层是拟合被拒时的兜底。
    """
    from .look_lut import apply_look_lut_preserve_detail

    return np.clip(apply_look_lut_preserve_detail(rgb01, lut, radius=radius), 0.0, 1.0)


def _apply_look_lut_u8(rgb_u8: np.ndarray, lut: np.ndarray,
                       radius: int | None = None) -> np.ndarray:
    """8 bit 预览出口：转浮点做 LUT，再量化回 u8（与浮点出口共用同一段数学）。"""
    arr = np.asarray(rgb_u8, dtype=np.float32) / np.float32(255.0)
    out = _apply_look_lut_f(arr, lut, radius) * np.float32(255.0) + np.float32(0.5)
    return np.clip(out, 0.0, 255.0).astype(np.uint8)


def _identity_look() -> tuple[np.ndarray, np.ndarray]:
    """恒等观感层（dh=0、gains=1）。

    `hue_layer=None` 但用户开了色度降噪时用它：复用 `_apply_hue_layer_f` 同一趟
    Lab 往返（**不复制一份数学**，否则两条路会各自漂移），恒等变换在 8 bit 网格上
    逐位还原（dec16/enc16 都是 65536 项，输入落在 i×257 的整数网格上）。
    """
    global _IDENTITY_LOOK
    if _IDENTITY_LOOK is None:
        _IDENTITY_LOOK = (np.zeros(12, np.float32), np.ones((12, 3), np.float32))
    return _IDENTITY_LOOK


def _luma_noise_sigma(y: np.ndarray) -> float:
    """本图亮度噪声 σ（编码域 0–1）：`Y − 3×3 box` 的高频残差，4× 抽样。

    用于把 guided filter 的 eps 定在"噪声之上、纹理之下"：平坦区局部方差 ≈ σ²，
    ε 取 (2.5σ)² ⇒ 它们全被判为噪声；真实边缘的方差比它大一个量级以上。
    """
    s = y[::4, ::4]
    if s.size < 256:
        return 0.0
    r = s - _box2_fast(s, 1)
    return float(np.sqrt((r * r).mean()))


def _luma_nr(y: np.ndarray, amount: float, grad: np.ndarray | None = None) -> np.ndarray:
    """明度降噪：自引导 guided filter，**只处理 Y 一个平面**。

    系数仍按 `ds=2` 在 1/2 分辨率上算（省一半时间），但 `q = a·Y + b` 里的 Y
    是全分辨率的 ⇒ 1–2 px 的亮度结构照样参与引导，不会像"整幅缩小再放大"那样
    把细节糊成一团。`smooth=True`：系数放大时过一遍 3 抽头，避免块状台阶。

    `grad` 可由调用方传入（`_apply_detail_f` 里锐化的遮罩要用同一份梯度），
    省掉一次全幅梯度计算（2048×1367 实测 ~15 ms）。
    """
    ln = _clamp01(amount)
    if ln <= 0.0:
        return y
    sigma = _luma_noise_sigma(y)
    eps_u8 = float(np.clip(sigma * LUMA_NR_EPS_K, LUMA_NR_EPS_MIN, LUMA_NR_EPS_MAX))
    eps = eps_u8 * eps_u8
    q = _guided_filter_fast(y, y, int(LUMA_NR_R), eps, ds=int(LUMA_NR_DS))
    span = np.float32(max(LUMA_NR_EDGE_HI - LUMA_NR_EDGE_LO, 1e-6))
    keep = ((_luma_gradient(y) if grad is None else grad) - np.float32(LUMA_NR_EDGE_LO)) / span
    np.clip(keep, 0.0, 1.0, out=keep)
    keep *= (np.float32(3.0) - np.float32(2.0) * keep) * keep      # smoothstep
    # 强边缘：keep→1 ⇒ 乘 0，Y 原样；平坦区：keep→0 ⇒ 全量降噪。
    out = y + (np.float32(ln) * (np.float32(1.0) - keep)) * (q - y)
    return out.astype(np.float32)


def _luma_gradient(y: np.ndarray) -> np.ndarray:
    """|∂x| + |∂y|（前向差分，边界补 0）。给锐化的边缘遮罩与指标用。"""
    gx = np.zeros_like(y)
    gx[:, 1:] = np.abs(y[:, 1:] - y[:, :-1])
    gy = np.zeros_like(y)
    gy[1:, :] = np.abs(y[1:, :] - y[:-1, :])
    gx += gy
    return gx


def _sharpen_luma(
    y: np.ndarray, amount: float, grad: np.ndarray | None = None
) -> np.ndarray:
    """亮度 unsharp mask（可分离 box 差分）+ **固定边缘遮罩**。

    `out = Y + A·amount·mask·(Y − blur)`；`mask` 是 |∇Y| 的 smoothstep：
    平坦区（噪声）mask≈0 ⇒ 不会被锐化放大，真实边缘 mask→1 ⇒ 过冲正常出现。
    `grad` 可由调用方复用（边缘位置在降噪前后不变，见 `_apply_detail_f`）。
    """
    sh = _clamp01(amount)
    if sh <= 0.0:
        return y
    blur = _box_blur_2d(y, int(SHARPEN_RADIUS), 2)
    detail = y - blur
    span = np.float32(max(SHARPEN_MASK_HI - SHARPEN_MASK_LO, 1e-6))
    m = ((_luma_gradient(y) if grad is None else grad) - np.float32(SHARPEN_MASK_LO)) / span
    np.clip(m, 0.0, 1.0, out=m)
    m *= (np.float32(3.0) - np.float32(2.0) * m) * m      # smoothstep
    gain = np.float32(SHARPEN_AMOUNT * sh) * m
    gain *= detail
    return (y + gain).astype(np.float32)


# ---------------------------------------------------------------- HSL 8 段（P1）
# ACR「HSL / 颜色」面板：8 个色段 × 色相/饱和度/明亮度 三个滑杆。
# 段中心用 **ACR/HSL 的度数值**（红 0、橙 30、黄 60、绿 120、浅绿 180、蓝 240、
# 紫 270、洋红 300）—— 它描述的是"用户心里的那个颜色"，不是 Lab 色相。
# 段与段之间用**平滑三角权重**并归一化（Σw=1）：像素不会被硬切到某一格，
# 渐变上不会出现色带（与 12 扇区色相层同一个思路）。
HSL_BAND_CENTERS: tuple[tuple[str, float], ...] = (
    ("red", 0.0), ("orange", 30.0), ("yellow", 60.0), ("green", 120.0),
    ("aqua", 180.0), ("blue", 240.0), ("purple", 270.0), ("magenta", 300.0),
)
#: 色相滑杆 ±100 → 色相旋转 ±30°（ACR 的量级；合成多个段时取加权和）
HSL_HUE_RANGE_DEG = 30.0
#: 亮度滑杆 ±100 → HSL 明度 ±0.35（0..1 编码域）
HSL_LUM_RANGE = 0.35


def _rgb_to_hsl(rgb: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """编码 RGB（0–1）→ `(h 度, s 0–1, l 0–1)`。向量化，无除法陷阱。"""
    r = rgb[..., 0]
    g = rgb[..., 1]
    b = rgb[..., 2]
    mx = np.maximum(np.maximum(r, g), b)
    mn = np.minimum(np.minimum(r, g), b)
    d = mx - mn
    l = (mx + mn) * np.float32(0.5)
    denom = np.maximum(np.float32(1.0) - np.abs(2.0 * l - np.float32(1.0)),
                       np.float32(1e-6))
    s = np.where(d > 1e-8, d / denom, np.float32(0.0))
    safe_d = np.maximum(d, np.float32(1e-8))
    h = np.zeros_like(mx)
    # 三段 where：以哪个通道最大决定扇区（d=0 时无所谓，h 保持 0）
    is_r = (mx == r)
    is_g = (mx == g) & ~is_r
    is_b = ~(is_r | is_g)
    h = np.where(is_r, ((g - b) / safe_d) % np.float32(6.0), h)
    h = np.where(is_g, ((b - r) / safe_d) + np.float32(2.0), h)
    h = np.where(is_b, ((r - g) / safe_d) + np.float32(4.0), h)
    h = np.where(d > 1e-8, h * np.float32(60.0), np.float32(0.0))
    return h, np.clip(s, 0.0, 1.0), np.clip(l, 0.0, 1.0)


def _hsl_to_rgb(h: np.ndarray, s: np.ndarray, l: np.ndarray) -> np.ndarray:
    """`(h 度, s, l)` → 编码 RGB（0–1）。标准 HSL→RGB，向量化。"""
    c = (np.float32(1.0) - np.abs(2.0 * l - np.float32(1.0))) * s
    hp = (h % np.float32(360.0)) / np.float32(60.0)
    x = c * (np.float32(1.0) - np.abs((hp % np.float32(2.0)) - np.float32(1.0)))
    z = np.zeros_like(c)
    seg = np.floor(hp).astype(np.int32) % 6
    r = np.select([seg == 0, seg == 1, seg == 2, seg == 3, seg == 4, seg == 5],
                  [c, x, z, z, x, c])
    g = np.select([seg == 0, seg == 1, seg == 2, seg == 3, seg == 4, seg == 5],
                  [x, c, c, x, z, z])
    b = np.select([seg == 0, seg == 1, seg == 2, seg == 3, seg == 4, seg == 5],
                  [z, z, x, c, c, x])
    m = l - c * np.float32(0.5)
    return np.clip(np.stack([r + m, g + m, b + m], axis=-1), 0.0, 1.0)


def _hsl_band_weights(h_deg: np.ndarray) -> np.ndarray:
    """每个色段的平滑权重，`(H, W, 8)`，**沿段维归一化**（Σ=1）。

    段间半宽取"到相邻段的距离"再放宽 1.5 倍 —— 得到首尾相接、局部只落在 2 段上
    的三角窗；归一化后不会出现"权重和 <1 导致颜色变淡"。
    """
    n = len(HSL_BAND_CENTERS)
    centers = np.asarray([c for _k, c in HSL_BAND_CENTERS], dtype=np.float32)
    gaps = np.empty(n, dtype=np.float32)
    for i in range(n):
        prev = (centers[i] - centers[i - 1]) % np.float32(360.0)
        nxt = (centers[(i + 1) % n] - centers[i]) % np.float32(360.0)
        gaps[i] = max(float(prev), float(nxt)) * 0.5
    weights = np.empty(h_deg.shape + (n,), dtype=np.float32)
    for i in range(n):
        delta = np.abs((h_deg - centers[i] + np.float32(180.0))
                       % np.float32(360.0) - np.float32(180.0))
        half = np.float32(max(gaps[i] * 1.5, 1.0))
        weights[..., i] = np.clip(np.float32(1.0) - delta / half, 0.0, 1.0)
    total = weights.sum(axis=-1, keepdims=True)
    return weights / np.maximum(total, np.float32(1e-6))


def _hsl_tables(hsl) -> tuple[np.ndarray, np.ndarray, np.ndarray] | None:
    """`EditParams.hsl` → `(Δhue 度, 饱和增益, 明度偏移)` 三个 `(8,)` 数组；恒等返回 None。"""
    if not hsl:
        return None
    from .params import HSL_BANDS, HSL_KINDS   # 局部导入：避免 edit 层循环依赖

    d_hue = np.zeros(len(HSL_BANDS), dtype=np.float32)
    gain_s = np.ones(len(HSL_BANDS), dtype=np.float32)
    d_lum = np.zeros(len(HSL_BANDS), dtype=np.float32)
    nonzero = False
    for i, band in enumerate(HSL_BANDS):
        row = hsl.get(band)
        if not row:
            continue
        hue_v, sat_v, lum_v = (float(row[0]), float(row[1]), float(row[2])) \
            if len(row) >= 3 else (0.0, 0.0, 0.0)
        if abs(hue_v) > 1e-9:
            d_hue[i] = hue_v / 100.0 * HSL_HUE_RANGE_DEG
            nonzero = True
        if abs(sat_v) > 1e-9:
            gain_s[i] = max(0.0, 1.0 + sat_v / 100.0)
            nonzero = True
        if abs(lum_v) > 1e-9:
            d_lum[i] = lum_v / 100.0 * HSL_LUM_RANGE
            nonzero = True
    if not nonzero:
        return None
    return d_hue, gain_s, d_lum


def apply_hsl(rgb01: np.ndarray, hsl) -> np.ndarray:
    """按 HSL 8 段调整（编码域 in → 编码域 out）。**全 0 时原样返回**。

    `hsl` 形状见 `params.EditParams.hsl`；这里只做"显示域"的 HSL 调整：
      · 色相：旋转加权和（±30°）；
      · 饱和度：乘增益（0 → 去饱和，2 → 加倍）；
      · 明度：按 HSL 的 l 加偏移（±0.35），不是 Lab L*——ACR 的「明亮度」滑杆
        在 HSL 模型里也是改 l，接近但不等价，属"大致对齐"可接受范围。
    """
    tables = _hsl_tables(hsl)
    if tables is None:
        return rgb01
    d_hue, gain_s, d_lum = tables
    h, s, l = _rgb_to_hsl(np.asarray(rgb01, dtype=np.float32))
    w = _hsl_band_weights(h)
    hue_shift = w @ d_hue
    s_gain = w @ gain_s
    lum_shift = w @ d_lum
    h2 = (h + hue_shift) % np.float32(360.0)
    s2 = np.clip(s * s_gain, 0.0, 1.0)
    l2 = np.clip(l + lum_shift, 0.0, 1.0)
    return _hsl_to_rgb(h2, s2, l2)


def _hsl_active(hsl) -> bool:
    """`hsl` 是否有任何非 0 项（决定要不要进 HSL 往返；全 0 ⇒ 一个像素都不动）。"""
    return _hsl_tables(hsl) is not None


def _apply_detail_f(
    rgb01: np.ndarray,
    *,
    luma_nr: float = 0.0,
    sharpen: float = 0.0,
    curve_tables: dict | None = None,
) -> np.ndarray:
    """**明度降噪 + 细节曲线 + 锐化**的算术核心（输入输出都是编码域 float32 `0–1`）。

    只改亮度：先在 Y 上做（降噪 → 细节曲线 → 锐化），再按 `Y'/Y` 的比例整像素乘回 RGB。
    比例回写保持三通道之比 ⇒ 色相不变、色度只随亮度整体缩放（这就是亮度锐化
    与逐通道锐化的区别）。sRGB 编码近似幂函数，比例回写在色度上的偏差 <0.1 Lab。

    `curve_tables` 里的 `LTC` / `CTC` 作用于亮度的**高频分量**：
    `Y' = Y + HP·(g−1)` —— 只改细节振幅、不动低频（否则就等于在暗部/纹理区
    偷偷改亮度，那叫"亮度"不叫"对比度"）。g 由 LTC（按亮度）与 CTC（按局部
    对比度）相乘得到；两者都等于中性线时表**不会出现在 dict 里** ⇒ 恒等路径
    一个像素都不动。
    """
    ln = _clamp01(luma_nr)
    sh = _clamp01(sharpen)
    has_detail_curve = bool(curve_tables) and any(
        key in curve_tables for key in ("LTC", "CTC"))
    if ln <= 0.0 and sh <= 0.0 and not has_detail_curve:
        return rgb01
    src = np.asarray(rgb01, dtype=np.float32)
    y0 = src @ _LUMA_W
    # 梯度只算一次：降噪的边缘保护与锐化的遮罩用的是**同一批边缘**（保边是硬要求，
    # 降噪前后边缘位置不变）⇒ 省一次全幅梯度（1:1 45MP 上更明显）。
    grad = _luma_gradient(y0)
    y1 = y0
    if ln > 0.0:
        y1 = _luma_nr(y1, ln, grad=grad)
    if has_detail_curve:
        # 高频分解只做一次，LTC / CTC 共用（两者都是"按某个逐像素量缩放高频振幅"）
        lp = _box_axis_fast(y0, CONTRAST_RADIUS, 0)
        lp = _box_axis_fast(lp, CONTRAST_RADIUS, 1)
        hp = y0 - lp
        gain_detail: np.ndarray | None = None
        t_ltc = curve_tables.get("LTC") if curve_tables else None
        if t_ltc is not None:
            gain_detail = t_ltc[
                np.clip(y0 * np.float32(255.0), 0, 255).astype(np.int32)]
        t_ctc = curve_tables.get("CTC") if curve_tables else None
        if t_ctc is not None:
            cm = np.clip(np.abs(hp) * np.float32(CONTRAST_SCALE * 255.0),
                         0.0, CONTRAST_MAX)
            gc = t_ctc[np.clip(cm, 0, 255).astype(np.int32)]
            gain_detail = gc if gain_detail is None else gain_detail * gc
        if gain_detail is not None:
            np.clip(gain_detail, 0.0, 3.0, out=gain_detail)
            y1 = y1 + hp * (gain_detail - np.float32(1.0))
            np.clip(y1, 0.0, 1.0, out=y1)
    if sh > 0.0:
        y1 = _sharpen_luma(y1, sh, grad=grad)
    floor = np.float32(LUMA_NR_SHADOW_FLOOR)
    gain = y1 / np.maximum(y0, floor)
    # 近黑像素原样（gain=1）：按比例回写在 Y→0 处会把底噪放大成色斑。
    np.copyto(gain, np.float32(1.0), where=(y0 <= floor))
    out = src * gain[..., None]
    np.clip(out, 0.0, 1.0, out=out)
    return out          # src 已是 float32 ⇒ 不再 astype（省一次 33 MB 拷贝）


def _apply_hue_layer_f(
    rgb01: np.ndarray,
    dh: np.ndarray,
    gains: np.ndarray,
    *,
    chroma_nr: float | None = None,
    chroma: dict | None = None,
    curve_tables: dict | None = None,
) -> np.ndarray:
    """`_apply_hue_layer` 的**算术核心**：输入输出都是 float32 编码域 `0–1`，**不量化**。

    拆出这一层是为了 16 bit 导出（8 bit 出口会先把输入量化成 256 级，导出就没精度了）。
    8 bit 预览走 `_apply_hue_layer`（末端取整），16 bit 导出走本函数。

    为什么必须有这一层：我们的拟合此前只修影调，**从不修色相**，而相机是用
    PictureStyle 渲染的（那本身就是一套色相偏移 + 饱和度提升）。

    ⚠ **色相旋转只能在 Lab 里做**（RGB 里没有对应操作），所以这一层每帧要一次
      逐像素 Lab 往返。**不进拖动热路径**：只由 `raw_page` 的 160 ms 去抖定时器
      在停手后补一帧（见 `render_preview` 与 `raw_page._color_timer`）。

    实现要点（性能，见 `_hue_luts`）：每个扇区内的变换在 (a, b) 平面上是**线性**的
    —— `a' = g(cos dh·a + sin dh·b)`、`b' = g(cos dh·b − sin dh·a)` —— 所以逐像素
    只需要两次 12 项查表，不需要 cos/sin。原先的 `hue −= dh[sector]` 是等价的。

    ⚠ **低彩度闸门**（`HUE_GATE_C_LO/HI`）：上面的变换按一个 `smoothstep(C*_in)`
      权重向恒等矩阵淡入淡出 —— 低彩度像素的 C* 基本就是噪声本身，全量施加
      等于把彩噪按 g 倍放大（实测 `_MG_4407` 暗部 +33%、皮肤 +49%）。权重用
      **4×4 块均值的 C*** 算（噪声被平均掉、真实低饱和色保留），w=0 处逐位恒等。

    ⚠ **扇区/明度带软过渡**：扇区由硬指派改成相邻两扇区按 `ts` 线性插值，
      明度带在边界 ±5 L* 内按 `tb` 插值 —— 两者都在 (a,b) 平面上做**矩阵**插值，
      所以变换在整个色相环上连续（硬指派时相邻扇区 dh 差可达 44°，平滑渐变跨过
      边界会留一条可见色带）。

    ⚠ **LP/HP 拆分**（`HUE_LPHP_RADIUS/PASSES`）：矩阵只作用在**低频色度**上，
      高频原样加回（`out = T(LP) + HP`）。这是"彩噪被增益放大"的**唯一**正确解法：
      噪声与真实颜色混在同一批像素里，按 C* 分不开（皮肤 C*≈20，闸门全额放行），
      只能按频率分。平坦色块上 LP≡(a,b) ⇒ 与逐像素版本**逐位相等**（实测），
      所以它不改变任何"应该被放大"的东西，只放过真正的高频细节/噪声。
      实测（5×5，`_MG_4407`，1:1 全分辨率）：皮肤 σ **7.870 → 5.931**（−24.6%）、
      绿网 **7.665 → 6.264**（−18.3%），而"仅影调"的底噪是 5.565/5.543 ⇒ 色相层
      引入的放大从 **+41.4% 降到 +6.6%**（残余是 0.1 Hz 以下那部分，见
      `build/_lphp_probe.py` 的极坐标 PSD：67% 的彩噪功率在 0.15 cyc/px 以上）。
      代价 +18 ms（`_apply_hue_layer_f` 2048×1367：448.8 → 467.1 ms）。

    `gains` 形状：`(12,)` = 每扇区一个统一增益（旧行为）；`(12, 3)` = 扇区 × 明度带
    （L* 0–25 / 25–60 / 60–∞，边界见 `tone.HUE_BAND_L`）。**两种都接受**，
    所以 `estimate_hue_layer` 的返回形状变化不会让 UI（原样透传）崩。
    """
    lut = _hue_luts()
    n1 = lut["limit"]
    # 浮点输入 ⇒ 用 65536 项的表；量化到 1/65535 后与 8 bit 表的取值完全一致
    # （`i/255 × 65535 = i×257` 是整数，所以两条路在 8 bit 网格上无差）。
    dec_i = np.clip(np.asarray(rgb01, dtype=np.float32) * n1, 0.0, n1).astype(np.int32)
    lin = np.take(lut["dec16"], dec_i)                     # 编码 → 线性 float32
    # 除以白点 + 映射到 f 表索引已经并进 m1（见 `_hue_luts`），这里只剩一次矩阵乘 + 加偏置
    idx_f = lin @ lut["m1"]
    idx_f += lut["b_f"]
    np.clip(idx_f, 0.0, n1, out=idx_f)
    f = np.take(lut["f"], idx_f.astype(np.int32))
    f1 = f[..., 1]                                         # fy = (L+16)/116，不必算 L
    a = np.float32(500.0) * (f[..., 0] - f1)
    b = np.float32(200.0) * (f1 - f[..., 2])
    # 扇区号：arctan2 → 0..11（省掉 degrees 与浮点取模）。`secf` 的小数位给软过渡用。
    secf = np.arctan2(b, a)
    secf *= lut["six_over_pi"]
    secf += np.float32(6.0)
    sec = secf.astype(np.int32)
    np.clip(sec, 0, 12, out=sec)
    sector = lut["sector_map"][sec]
    ts = secf - sec.astype(np.float32)              # 扇区内位置 0–1（sec=12 时 ts=0）
    dhr = np.radians(np.asarray(dh, dtype=np.float32))
    g = np.asarray(gains, dtype=np.float32)
    n_bands = g.shape[-1] if (g.ndim == 2 and g.shape[-1] > 1) else 1
    g3 = g if n_bands > 1 else g.reshape(-1)[:, None]

    # 系数表：**扇区 × 明度带** 的复系数 `ga + 1j·gs`（一个复数装两个系数，gather 次数减半）。
    #  · 第 12 个扇区复制第 0 个 ⇒ 扇区插值 `+n_bands` 就能回绕，不用 min/clip；
    #  · 末尾多留一格保护项 ⇒ 最高明度带再 +1 时读到 0（那一项的权重也恒为 0）。
    coef = (g3 * np.cos(dhr)[:, None]) + 1j * (g3 * np.sin(dhr)[:, None])
    tab = np.zeros(13 * n_bands + 1, dtype=np.complex64)
    tab[: 12 * n_bands] = coef.astype(np.complex64).ravel()
    tab[12 * n_bands: 13 * n_bands] = tab[:n_bands]        # 扇区 12 = 扇区 0

    # LP/HP 拆分：**变换只吃低频色度**，高频（细节 + 噪声）原样通过。
    #   out = T(LP) + HP = T(a,b) − (T − I)(HP)
    # 所以"噪声被 g 放大"这件事从原理上消失：噪声在 HP 里，矩阵作用不到它。
    # 代价是色边附近 LP 是两侧颜色的混合 ⇒ 那一小段里的增益/旋转是"打了折"的
    # （混色宽度见 `_chroma_lowpass` ⚠）。因为 HP 原样加回，色边本身**不被糊**。
    split = int(HUE_LPHP_RADIUS) > 0 and int(HUE_LPHP_PASSES) > 0
    la = lb = None
    if split:
        la, lb = _chroma_lowpass(a, b)

    # 低彩度闸门的输入用 **4×4 块均值的 C\***：逐像素 C* 在低彩度处就是噪声本身，
    # 块均值把随机噪声平均掉（σ/4），真实低饱和色几乎不变（见常量处实测）。
    hh, ww = a.shape
    bs = int(HUE_GATE_BLOCK)
    w = 1.0
    if HUE_LPHP_GATE_FROM_LP and la is not None:
        # 变体：闸门直接用**低频 C\***（噪声已经在 HP 里，不必再块均值；而且是
        # 空间连续的，块边界上不会有台阶）。
        c_lp = np.hypot(la, lb)
        span = np.float32(1.0 / max(HUE_GATE_C_HI - HUE_GATE_C_LO, 1e-6))
        ws = (c_lp - np.float32(HUE_GATE_C_LO)) * span
        np.clip(ws, 0.0, 1.0, out=ws)
        ws *= (np.float32(3.0) - np.float32(2.0) * ws) * ws
        w = ws
        del c_lp
    elif hh >= bs and ww >= bs:
        h4 = (hh // bs) * bs
        w4 = (ww // bs) * bs
        ca = a[:h4, :w4].reshape(h4 // bs, bs, w4 // bs, bs).mean(axis=(1, 3))
        cb = b[:h4, :w4].reshape(h4 // bs, bs, w4 // bs, bs).mean(axis=(1, 3))
        c_blk = np.hypot(ca, cb)
        span = np.float32(1.0 / max(HUE_GATE_C_HI - HUE_GATE_C_LO, 1e-6))
        ws = (c_blk - np.float32(HUE_GATE_C_LO)) * span
        np.clip(ws, 0.0, 1.0, out=ws)
        ws *= (np.float32(3.0) - np.float32(2.0) * ws) * ws      # smoothstep
        w = np.repeat(np.repeat(ws, bs, axis=0), bs, axis=1)
        if w.shape != (hh, ww):
            w = np.pad(w, ((0, hh - h4), (0, ww - w4)), mode="edge")

    # 明度带：用**连续的带坐标** `bc ∈ [0, n_bands-1]`（每个边界贡献一段 ±5 L* 的斜坡），
    # `band = ⌊bc⌋`、`tb = bc − band`。纯算术，不做逐像素布尔赋值 —— 后者在 280 万像素上
    # 实测要 68 ms，是整个函数里最贵的一步。
    band = None
    tb = None
    if n_bands > 1:
        bc = np.zeros(f1.shape, dtype=np.float32)
        half = np.float32(5.0 / 116.0)                       # ±5 L* 换算到 f 域
        inv2h = np.float32(116.0 / 10.0)
        for edge in _HUE_BAND_F[: n_bands - 1]:
            t = (f1 - (np.float32(edge) - half)) * inv2h
            np.clip(t, 0.0, 1.0, out=t)
            bc += t
        band = bc.astype(np.int32)
        tb = bc - band.astype(np.float32)
        ots = np.float32(1.0) - ts
        otb = np.float32(1.0) - tb
        base = sector.astype(np.int32) * n_bands + band
        i10 = base + n_bands                                  # 相邻扇区（12 已复制 → 回绕）
        v = tab[base]
        v *= ots * otb
        tmp = tab[base + 1]                                   # 相邻明度带（同扇区 s0）
        tmp *= ots * tb
        v += tmp
        tmp = tab[i10]
        tmp *= ts * otb
        v += tmp
        tmp = tab[i10 + 1]
        tmp *= ts * tb
        v += tmp
        del tmp
    else:
        # 向后兼容：老的 `(12,)` 形状（扇区统一增益），只有扇区插值
        base = sector.astype(np.int32)
        v = tab[base]
        v *= np.float32(1.0) - ts
        tmp = tab[base + 1]
        tmp *= ts
        v += tmp
        del tmp

    # 闸门 = 把矩阵向恒等矩阵淡入淡出（矩阵的线性插值 ⇒ 与扇区/明度带插值可交换）。
    # 直接作用在结果上（a2 = a + w·(M·a − a)）比先做复数淡入再拆实部少两次 22 MB 的复数运算。
    ga = v.real
    gs = v.imag
    if la is not None:
        # 低频乘以矩阵，高频原样加回（`a2 += a; a2 -= la` 等价于 `+HP`，省一次临时数组）
        a2 = ga * la
        a2 += gs * lb
        a2 += a
        a2 -= la
        b2 = ga * lb
        b2 -= gs * la
        b2 += b
        b2 -= lb
        del la, lb
    else:
        a2 = ga * a + gs * b
        b2 = ga * b - gs * a
    a2 -= a
    a2 *= w
    a2 += a
    b2 -= b
    b2 *= w
    b2 += b

    # ---------------------------------------------------------- 用户色度（饱和度 / 自然饱和度）
    # 位置：观感层之后、显示色度降噪之前。复用同一趟 Lab 往返（独立再做一次要 ~100 ms）。
    # · 饱和度：a*/b* 统一乘 `1 + sat`（±100 ⇒ ×0 / ×2）
    # · 自然饱和度：只抬**低彩度**像素，越饱和越保护（ACR 的 Vibrance 语义）
    sat = float(chroma.get("saturation", 0.0)) if chroma else 0.0
    vib = float(chroma.get("vibrance", 0.0)) if chroma else 0.0
    if abs(sat) > 1e-9 or abs(vib) > 1e-9:
        gain_c: np.float32 | np.ndarray = np.float32(1.0 + sat)
        if abs(vib) > 1e-9:
            # 低彩度权重：C* = 0 时 1、C* ≥ VIBRANCE_C_FULL 时 0。
            c_star = np.hypot(a2, b2)
            w_vib = 1.0 - np.clip(c_star / np.float32(VIBRANCE_C_FULL), 0.0, 1.0)
            gain_c = gain_c + np.float32(vib) * w_vib
        if isinstance(gain_c, np.ndarray):
            np.clip(gain_c, 0.0, 3.0, out=gain_c)
        else:
            gain_c = np.float32(np.clip(float(gain_c), 0.0, 3.0))
        a2 *= gain_c
        b2 *= gain_c

    # ---------------------------------------------------------- 曲线：STS / LTS / CTS
    # 都在同一趟 Lab 往返里做（独立再开一趟要 ~100 ms）。
    #   LTS 亮度→饱和度：按**输入亮度**查倍率表（0..255 索引）
    #   STS 饱和→饱和  ：按**输入 C\***（0..100 → 0..255）查倍率（对角线型，增益 = y/x）
    #   CTS 对比→饱和度：按**局部对比度**查倍率（中线型，增益 = y/128）
    # ⚠ 三条都是"乘性"的，且中性线时表里全是 1.0 —— 而 `curve_gain_tables` 在
    #   曲线等于中性线时**根本不会给出这张表**，所以恒等路径逐位不变。
    if curve_tables:
        y_enc = np.asarray(rgb01, dtype=np.float32) @ _LUMA_W
        gain_curve: np.ndarray | None = None
        t_lts = curve_tables.get("LTS")
        if t_lts is not None:
            gain_curve = t_lts[np.clip(y_enc * np.float32(255.0), 0, 255).astype(np.int32)]
        t_sts = curve_tables.get("STS")
        if t_sts is not None:
            c_in = np.hypot(a, b)                      # 输入 C*（0..100 量级）
            gs = t_sts[np.clip(c_in * np.float32(2.55), 0, 255).astype(np.int32)]
            gain_curve = gs if gain_curve is None else gain_curve * gs
        t_cts = curve_tables.get("CTS")
        if t_cts is not None:
            cm = contrast_measure(y_enc)
            gc = t_cts[np.clip(cm, 0, 255).astype(np.int32)]
            gain_curve = gc if gain_curve is None else gain_curve * gc
        if gain_curve is not None:
            np.clip(gain_curve, 0.0, 3.0, out=gain_curve)
            a2 *= gain_curve
            b2 *= gain_curve

    # ---------------------------------------------------------- 显示色度降噪
    # 位置：色相层（12 扇区旋转 × 明度带增益 × 低彩度闸门）**之后**、明度降噪之前。
    # 复用同一趟 Lab 往返：独立做一次 RGB→Lab 实测要多 ~100 ms（2048 长边）。
    # 强度由用户参数 `chroma_nr`（0..1）线性缩放自适应强度；0 时整段不执行。
    nr_amount = _chroma_amount(chroma_nr)
    if nr_amount > 0.0 and CHROMA_NR_STRENGTH_MAX > 0.0:
        a2, b2 = _display_chroma_nr(a2, b2, f1, amount=nr_amount)

    fx = f1 + a2 * np.float32(1.0 / 500.0)
    fz = f1 - b2 * np.float32(1.0 / 200.0)
    inv_i = np.empty_like(f)
    inv_i[..., 0] = fx
    inv_i[..., 1] = f1
    inv_i[..., 2] = fz
    inv_i *= lut["k_u"]
    inv_i += lut["b_u"]
    np.clip(inv_i, 0.0, n1, out=inv_i)
    xyz2 = np.take(lut["inv"], inv_i.astype(np.int32))
    lin2 = xyz2 @ lut["m2"]                                # d65 已经并进 m2
    # ⚠ 已知问题（2026-10-18 实测，本层**不**处理）：增益/旋转会把一部分像素推出
    #   sRGB 色域（蓝天高光段 30–55%、`_G4A1641` 整幅 14%），末端逐通道 clip 会改变
    #   色相。试过"保亮度向中性轴收缩"的色域压缩：dE 5.23→5.34、`_G4A1590` 的
    #   C* 比 0.91→0.84（跌破 0.85 门禁）⇒ **撤回**，留给后续独立的色域映射阶段。
    enc_i = np.clip(lin2 * np.float32(65535.0), 0.0, n1).astype(np.int32)
    return np.take(lut["enc16"], enc_i)                    # 编码域 float32（0–1）


def _apply_hue_layer(
    rgb_u8: np.ndarray,
    dh: np.ndarray,
    gains: np.ndarray,
    *,
    chroma_nr: float | None = None,
    chroma: dict | None = None,
    curve_tables: dict | None = None,
) -> np.ndarray:
    """8 bit 预览出口：核心 + **末端取整**（与历史行为逐字节一致）。"""
    arr = np.asarray(rgb_u8, dtype=np.float32) / np.float32(255.0)
    out = (_apply_hue_layer_f(arr, dh, gains, chroma_nr=chroma_nr, chroma=chroma,
                             curve_tables=curve_tables)
           * np.float32(255.0) + np.float32(0.5))
    return np.clip(out, 0.0, 255.0).astype(np.uint8)


def render_preview(
    image: LinearImage,
    *,
    exposure_ev: float = 0.0,
    knots: tuple[np.ndarray, np.ndarray] | None = None,
    sat_gains: np.ndarray | None = None,
    hue_layer: tuple[np.ndarray, np.ndarray] | None = None,
    chroma_nr: float = 0.0,
    luma_nr: float = 0.0,
    sharpen: float = 0.0,
    wb: dict | None = None,
    tone: dict | None = None,
    chroma: dict | None = None,
    curve_points: list | None = None,
    curves: dict | None = None,
    hsl: dict | None = None,
    look_lut: np.ndarray | None = None,
    look_lut_radius: int | None = None,
) -> QImage:
    """线性 sRGB → 预览 `QImage`（8 bit）。**不含解码**，可在滑杆拖动时每帧调用。

    `knots`     : 基线影调曲线（本图拟合或 DCP），见 `acb/edit/tone.py`；
    `sat_gains` : 颜色层（5 个明度带饱和度增益），闸门不过时传 `None`。

    **细节参数（用户滑杆 0–100 ÷ 100，全部默认 0 ⇒ 与历史输出逐位相同）**：
    `chroma_nr` : 色度降噪（ACR「颜色」），0..1，只改 a*/b*（L* 逐位不变）；
    `luma_nr`   : 明度降噪（ACR「明亮度」），0..1，只改亮度 Y；
    `sharpen`   : 锐化（ACR「锐化」），0..1，只锐化亮度 + 固定边缘遮罩。

    **P0 新增的四组（`acb/edit/params.py` 出来的）**，缺省/全 0 时**一个字节都不改**：
    `wb`         白平衡 `{temperature, tint, base_temperature}`（线性域对角增益）；
    `tone`       影调五项 `{contrast, highlights, shadows, whites, blacks}`（÷100）；
    `chroma`     色度      `{saturation, vibrance}`（÷100，作用在 a*/b*）；
    `curve_points` 用户点曲线 `[(x, y), ...]`（0..255，编码域）。

    顺序：白平衡 → 曝光/基线影调/用户影调/点曲线（同一条 LUT）→ 观感层 → 用户色度
          → 色度降噪 → 明度降噪 → 锐化。
          （降噪必须在锐化之前，见上方常量处注释。）
    色度降噪原本嵌在 `_apply_hue_layer` 里（复用同一趟 Lab 往返）；没有观感层时
    用**恒等观感层**走同一条路，所以 `--no-look` 也能单独降彩噪。

    `QImage` 直接引用 numpy 的缓冲，所以**必须** `copy()`——否则数组被回收后
    Qt 还在画它（悬垂指针，崩法随机且难查；本项目 §9 记过同类）。
    """
    luma_lut = build_luma_lut(exposure_ev, knots=knots, tone=tone,
                              curve_points=curve_points)
    encode = _encode_table()

    lin = np.asarray(image.u16, dtype=np.float32) / np.float32(65535.0)
    # ⓪ 白平衡：线性域对角增益（恒等时整段跳过 —— 一个乘法都不做）
    if not wb_is_identity(wb):
        lin = lin * wb_gains(float(wb["base_temperature"]), float(wb["temperature"]),
                             float(wb.get("tint", 0.0)))
    # ① 先做标准的逐通道 sRGB 编码（相机也是这么编码的）
    out = encode[np.clip(lin * np.float32(65535.0), 0.0, 65535.0).astype(np.uint16)]
    # ② 目标：把**亮度**拉到曲线规定的编码值（`knots` 的输入是线性、输出是编码）
    y_lin = (lin[..., 0] * np.float32(0.2126)
             + lin[..., 1] * np.float32(0.7152)
             + lin[..., 2] * np.float32(0.0722))
    y_idx = np.clip(y_lin * np.float32(65535.0), 0.0, 65535.0).astype(np.uint16)
    target = luma_lut[y_idx]                       # 0–1 编码域的亮度目标
    # ③ 在**编码域**按比例缩放 RGB ⇒ 比例不变、色相不变，亮度精确落到目标
    y_enc = (out[..., 0].astype(np.float32) * np.float32(0.2126)
             + out[..., 1].astype(np.float32) * np.float32(0.7152)
             + out[..., 2].astype(np.float32) * np.float32(0.0722)) / np.float32(255.0)
    scale = target / np.maximum(y_enc, np.float32(1e-4))
    out = np.clip(out.astype(np.float32) * scale[..., None], 0.0, 255.0).astype(np.uint8)
    if sat_gains is not None:
        out = _apply_sat_gains(out, sat_gains)
    curve_tables = curve_gain_tables(curves)
    chroma_tables = {k: v for k, v in curve_tables.items()
                     if k in ("STS", "LTS", "CTS")}
    detail_tables = {k: v for k, v in curve_tables.items()
                     if k in ("CTC", "LTC")}
    need_chroma_work = (_chroma_amount(chroma_nr) > 0.0 or _has_chroma(chroma)
                        or bool(chroma_tables))
    if look_lut is not None:
        # 3D LUT 观感层（相机匹配）。之后若还有色度工作（降彩噪/饱和度/色度曲线），
        # 用**恒等观感层**复用它那一趟 Lab 往返 —— 不能因为换了观感层就把这些丢掉。
        out = _apply_look_lut_u8(out, look_lut, look_lut_radius)
        if need_chroma_work:
            ih, ig = _identity_look()
            out = _apply_hue_layer(out, ih, ig, chroma_nr=chroma_nr, chroma=chroma,
                                   curve_tables=chroma_tables)
    elif hue_layer is not None:
        out = _apply_hue_layer(out, hue_layer[0], hue_layer[1],
                               chroma_nr=chroma_nr, chroma=chroma,
                               curve_tables=chroma_tables)
    elif need_chroma_work:
        # 没有观感层但还有色度工作（降彩噪 / 饱和度 / 色度曲线）：
        # 用恒等观感层复用同一趟 Lab 往返。
        ih, ig = _identity_look()
        out = _apply_hue_layer(out, ih, ig, chroma_nr=chroma_nr, chroma=chroma,
                               curve_tables=chroma_tables)
    if _hsl_active(hsl):
        # HSL 8 段：在编码域做一次 HSL 往返（全 0 时整段跳过，逐位不变）
        out = np.clip(apply_hsl(out.astype(np.float32) / np.float32(255.0), hsl)
                      * np.float32(255.0) + np.float32(0.5),
                      0.0, 255.0).astype(np.uint8)
    if (_clamp01(luma_nr) > 0.0 or _clamp01(sharpen) > 0.0
            or detail_tables):
        # 细节段：临时进浮点，**只量化这一次**（与 16 bit 出口共用 `_apply_detail_f`）。
        detail = _apply_detail_f(
            out.astype(np.float32) / np.float32(255.0), luma_nr=luma_nr,
            sharpen=sharpen, curve_tables=detail_tables
        )
        out = np.clip(detail * np.float32(255.0) + np.float32(0.5), 0.0, 255.0).astype(np.uint8)
    out = np.ascontiguousarray(out.astype(np.uint8))
    h, w = out.shape[:2]
    qimg = QImage(out.data, w, h, 3 * w, QImage.Format.Format_RGB888)
    return qimg.copy()   # 脱离 numpy 缓冲（见上面 ⚠）


def _has_chroma(chroma: dict | None) -> bool:
    """`chroma` 里是否有非零的饱和度/自然饱和度（决定要不要走 Lab 往返）。"""
    if not chroma:
        return False
    return (abs(float(chroma.get("saturation", 0.0))) > 1e-9
            or abs(float(chroma.get("vibrance", 0.0))) > 1e-9)


def _encode_table_f() -> np.ndarray:
    """线性 0–1（16 bit 量化网格）→ sRGB **编码值 float32**（不量化）。给 16 bit 出口用。"""
    return _hue_luts()["enc16"]


def render_16bit(
    image: LinearImage,
    *,
    exposure_ev: float = 0.0,
    knots: tuple[np.ndarray, np.ndarray] | None = None,
    sat_gains: np.ndarray | None = None,
    hue_layer: tuple[np.ndarray, np.ndarray] | None = None,
    chroma_nr: float = 0.0,
    luma_nr: float = 0.0,
    sharpen: float = 0.0,
    wb: dict | None = None,
    tone: dict | None = None,
    chroma: dict | None = None,
    curve_points: list | None = None,
    curves: dict | None = None,
    hsl: dict | None = None,
    look_lut: np.ndarray | None = None,
    look_lut_radius: int | None = None,
) -> np.ndarray:
    """线性 sRGB → **16 bit** 编码 RGB（`uint16` H×W×3）。与 `render_preview` 同一套算法。

    ⚠⚠ **为什么单独有一条 16 bit 出口**（2026-10-18）：`_apply_sat_gains` /
      `_apply_hue_layer` 原先输入输出都是 `uint8`，于是"16 bit 导出"只等于把 8 bit
      结果左移 8 位 —— 实测 16 bit **唯一值只有 163 个**，披着 16 bit 的壳，是静默欺骗。
      现在这两个层的算术核心（`*_f`）保留浮点，8 bit 预览只是"末端量化"的薄包装，
      所以两条出口**共用一份算法**，不会各自漂移。

    与 `render_preview` 的差别**只在量化位置**：本函数全程浮点、最后量化一次，
    所以 `out16 >> 8` 与 8 bit 结果最多差 **1 级**（逐像素，肉眼不可见）。

    用途：导出 16 bit PNG（`acb/ui` 的导出流程）—— 需要后期调色余量时才有意义。
    """
    luma_lut = build_luma_lut(exposure_ev, knots=knots, tone=tone,
                              curve_points=curve_points)
    encode_f = _encode_table_f()
    w_luma = np.array([0.2126, 0.7152, 0.0722], dtype=np.float32)

    lin = np.asarray(image.u16, dtype=np.float32) / np.float32(65535.0)
    # ⓪ 白平衡（与 8 bit 出口同一份增益；恒等时跳过）
    if not wb_is_identity(wb):
        lin = lin * wb_gains(float(wb["base_temperature"]), float(wb["temperature"]),
                             float(wb.get("tint", 0.0)))
    idx = np.clip(lin * np.float32(65535.0), 0.0, 65535.0).astype(np.uint16)
    out = np.take(encode_f, idx)                 # ① 逐通道 sRGB 编码（浮点，不量化）
    y_lin = lin @ w_luma
    y_idx = np.clip(y_lin * np.float32(65535.0), 0.0, 65535.0).astype(np.uint16)
    target = luma_lut[y_idx]                     # ② 曲线规定的编码域亮度目标
    y_enc = out @ w_luma
    scale = target / np.maximum(y_enc, np.float32(1e-4))
    out = np.clip(out * scale[..., None], 0.0, 1.0)   # ③ 按比例缩放（保色相）
    if sat_gains is not None:
        out = np.clip(_apply_sat_gains_f(out * np.float32(255.0), sat_gains)
                      / np.float32(255.0), 0.0, 1.0)
    curve_tables = curve_gain_tables(curves)
    chroma_tables = {k: v for k, v in curve_tables.items()
                     if k in ("STS", "LTS", "CTS")}
    detail_tables = {k: v for k, v in curve_tables.items()
                     if k in ("CTC", "LTC")}
    need_chroma_work = (_chroma_amount(chroma_nr) > 0.0 or _has_chroma(chroma)
                        or bool(chroma_tables))
    if look_lut is not None:
        # 同 render_preview：LUT 走浮点出口（16 bit 全程不量化），色度工作仍用恒等观感层
        out = _apply_look_lut_f(out, look_lut, look_lut_radius)
        if need_chroma_work:
            ih, ig = _identity_look()
            out = _apply_hue_layer_f(out, ih, ig, chroma_nr=chroma_nr, chroma=chroma,
                                     curve_tables=chroma_tables)
    elif hue_layer is not None:
        out = _apply_hue_layer_f(out, hue_layer[0], hue_layer[1],
                                 chroma_nr=chroma_nr, chroma=chroma,
                                 curve_tables=chroma_tables)
    elif need_chroma_work:
        ih, ig = _identity_look()
        out = _apply_hue_layer_f(out, ih, ig, chroma_nr=chroma_nr, chroma=chroma,
                                 curve_tables=chroma_tables)
    if _hsl_active(hsl):
        # HSL 8 段（16 bit 出口：全程浮点，最后才量化）
        out = np.clip(apply_hsl(out, hsl), 0.0, 1.0)
    # 明度降噪 → 细节曲线 → 锐化（全程浮点，与 8 bit 出口共用 `_apply_detail_f`）
    if (_clamp01(luma_nr) > 0.0 or _clamp01(sharpen) > 0.0 or detail_tables):
        out = np.clip(_apply_detail_f(out, luma_nr=luma_nr, sharpen=sharpen,
                                      curve_tables=detail_tables), 0.0, 1.0)
    return np.clip(out * np.float32(65535.0) + np.float32(0.5), 0.0, 65535.0).astype(np.uint16)
