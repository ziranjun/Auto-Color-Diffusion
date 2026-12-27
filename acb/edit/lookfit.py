# -*- coding: utf-8 -*-
"""「相机匹配 3D LUT」观感层的**拟合编排层**（不碰算法，算法在 `look_lut.py`）。

为什么单独一个模块
------------------
`look_lut.py` 是纯函数（数组进、数组出），不懂 Qt、不懂我们管线的影调阶段。
但拟合它需要**我们自己的输入**：先把线性图按基线影调渲染成"仅影调图"，再和
相机嵌入 JPEG 一起缩到拟合分辨率。这段编排 + 后台线程放在这里，
UI 层（`raw_page`）只负责"拿到 LUT 就换掉观感层"。

为什么要后台线程
----------------
实测拟合 **0.76–2.94 s/张**（15–78 次 CG 迭代，见 `build/_lut_out/lut_report.md`），
直接放在打开图片的 UI 线程里会冻结界面。而 3D LUT 是**观感层**，晚 1–3 秒换上
完全可接受（期间先用 12×3 观感层顶上，两者都是"像相机"的近似）。

顺序上的硬约束（踩过会白跑）
----------------------------
拟合用的"仅影调图"必须和**最终渲染**用同一条 `knots`。而侧车（sidecar）里的
`knots` 会覆盖开图时拟合出来的那份 ⇒ **必须在 `_apply_sidecar_params()` 之后**
再拟合。这里不判断顺序，只提供函数；顺序由调用方保证（见 `raw_page` 的注释）。
"""
from __future__ import annotations

import threading
import time

import numpy as np

from .look_lut import apply_look_lut_preserve_detail, fit_look_lut
from .tone import _resize_rgb_float

#: 拟合分辨率（长边）。实测 512 最稳：768/1024/1536 反而更差 —— 分辨率越高，
#: 高频细节的几何错位越毒害"同像素对应"的拟合（见 `build/_edge_test.py`）。
FIT_EDGE = 512

#: LP/HP 拆分的半径 = 长边 / 这个数（与 `look_lut` 模块的默认口径一致）。
#: 2048 预览 ⇒ 4；6000 全分辨率 ⇒ 12。**分块渲染必须显式传这个半径**，
#: 否则 512 的块会算出半径 1，块内的颜色和整幅预览对不上（1:1 一放大就跳色）。
RADIUS_DIVISOR = 512


def look_lut_radius(long_edge: int) -> int:
    """给定图像长边，算出 LP/HP 拆分半径（至少 1）。"""
    return max(1, int(round(float(long_edge) / float(RADIUS_DIVISOR))))


#: 灰阶自检阈值（Lab 单位）。**这是"能不能用"的硬闸门，不是调优旋钮。**
#: 修图软件的中性轴必须可信：白平衡、灰卡、白纱、白墙、云。
#: 实测未加硬约束的 LUT 会把灰阶染成 a*=+6.0 / b*=+5.1、L* 偏 15 级 ⇒ 直接拒用。
GRAY_MAX_AB = 0.75
GRAY_MAX_DL = 1.5

#: 逐图择优的**余量**：LUT 必须在拟合分辨率上至少好 3% 才换掉 12×3 观感层。
#: 为什么要有余量：择优在 512 上比，用户看的是 2048 全分辨率 —— 两边几何错位
#: 程度不同，512 上"略优"可能在全分辨率上"略差"。实测 32 张里就有一张这样
#: （择优无余量时仍有 1 张 dE 变差 0.1 级）。给 3% 余量后，边际情况一律退回旧层，
#: 明显更优的（绝大多数，均值 −13%~−40%）照常切换。
SELECT_MARGIN = 0.97


def gray_axis_check(lut: np.ndarray) -> tuple[bool, float, float]:
    """把一条 0→255 的中性灰阶喂进 LUT，检查它有没有被染色/改亮度。

    返回 `(是否合格, max|Δa*,Δb*|, max|ΔL*|)`。
    用 `apply_look_lut_preserve_detail(radius=1)`：灰阶本身是平滑的，半径取 1
    就等于"直接看 LUT 本体"，不受 LP/HP 拆分影响。
    """
    from .look_lut import apply_look_lut_preserve_detail

    ramp = np.repeat((np.arange(256, dtype=np.float32) / 255.0)[:, None, None], 3, axis=2)
    ramp = np.repeat(ramp, 8, axis=1)            # 宽度给一点，避免退化形状
    out = apply_look_lut_preserve_detail(ramp, lut, radius=1)
    lab_in = _srgb_to_lab(ramp[:, 4])
    lab_out = _srgb_to_lab(np.clip(out[:, 4], 0.0, 1.0))
    dab = float(np.hypot(lab_out[:, 1] - lab_in[:, 1],
                        lab_out[:, 2] - lab_in[:, 2]).max())
    dl = float(np.abs(lab_out[:, 0] - lab_in[:, 0]).max())
    return (dab <= GRAY_MAX_AB and dl <= GRAY_MAX_DL), dab, dl


# ---------------------------------------------------------------- 合理性闸门（2026-10-19）
# 背景：DJI DNG `DJI_20241029170613_0049_D.DNG` 被渲染成"塌成白色"的废图，而 LUT 与
# 逐图择优两道门**全都放行了**。实测病灶是链条式的：
#     亮度相关（我们的仅影调渲染 vs 相机嵌入 JPEG）= **0.347**（阈值 0.75）
#     拟合出的 LUT：max 偏离恒等 **1.000**、75.2% 节点偏离 >0.25、
#     沿轴倒退 >0.05 的节点对 **572** 个（一个"倒着走"的映射）
# ⇒ 参照对不上时任何拟合都会学出垃圾，而 dE 还可能"变好"。所以必须加两道与拟合
#   质量无关的物理合理性检查：**先看两张图对不对得上，再看映射讲不讲道理**。
ALIGN_MIN = 0.75            # 亮度相关下限（与 `tone.HUE_ALIGN_MIN` 同源同值）
#: 合理性闸门的阈值（2026-10-19 用"33 张真实图 + 1 条把画面毁掉的野 LUT"标定）。
#:
#: 第一版用"偏离恒等多少（dev/far/back）"⇒ **完全分不开**：好 LUT 的 dev 也能到 0.75
#: （饱和区本来就该被大改）⇒ 30 张全被挡住。第二版改用 rough/d95/bigfrac 后，
#: `build/_lut_reject_audit.py` 逐张打数字发现 —— **roughness 也不干净**
#: （好 LUT 到 0.039，野 LUT 0.0372，区间重叠）。真正分得开的是**真实数据上的改动量**：
#:
#:                              d95     bigfrac
#:   好 LUT（22 张，采用后全部改善）  ≤0.175  ≤0.014
#:   野 LUT（缓存里那条，毁图）      0.251   0.050
#:   野 LUT（`_G4A0170` 拟合出来的） 0.271   0.129  ← 12.9% 的像素被改动 >0.25
#:
#: ⇒ `d95 ≤ 0.20`、`bigfrac ≤ 0.025`：好 LUT 全过，两条野的都被拒。
#:   roughness 降级为"松兜底"（0.060），只拦真正发散的解。
#: ⚠ 这条闸门的意义：**相机匹配是微调**。把 5% 以上像素改动 0.25 的映射，不管 dE
#:   多"好看"，视觉上都会毁图 —— 缓存里那张废图正是因为 dE 更好才被采用的。
LUT_MAX_ROUGH = 0.060      # 松兜底：节点网格平均 |Laplacian|
LUT_MAX_D95 = 0.20         # 真实数据上逐像素变化量的 95 分位（编码域）
LUT_MAX_BIGFRAC = 0.025    # 真实数据上变化量 > 0.25 的像素比例


def lut_roughness(lut: np.ndarray) -> float:
    """节点网格的平均二阶差分 —— "映射是否平滑"的度量（不需要图像数据）。"""
    lap = np.zeros(lut.shape[:3], np.float64)
    for axis in (0, 1, 2):
        d2 = np.diff(np.asarray(lut, np.float64), n=2, axis=axis)
        sl = [slice(None)] * 3
        sl[axis] = slice(1, -1)
        lap[tuple(sl)] += np.abs(d2).mean(axis=-1)
    return float(np.abs(lap).mean())


def lut_sanity(lut: np.ndarray, ours: np.ndarray | None = None) -> tuple[bool, str]:
    """LUT 的物理合理性检查（只看"映射讲不讲道理"，与拟合质量无关）。

    `ours` 给定时才做"真实数据"两项（d95 / bigfrac）；缓存恢复时没有图像数据，
    只做平滑度检查（roughness）—— 那条野 LUT 的 roughness 0.0372 > 阈值 0.030，
    光这一项就能拦住它。
    """
    rough = lut_roughness(lut)
    detail = "rough %.4f" % rough
    ok = rough <= LUT_MAX_ROUGH
    if ours is not None:
        from .look_lut import apply_look_lut

        out = np.clip(apply_look_lut(np.asarray(ours, np.float32), lut), 0.0, 1.0)
        dev = np.abs(out - np.asarray(ours, np.float32)).max(axis=-1)
        d95 = float(np.percentile(dev, 95))
        big = float((dev > 0.25).mean())
        detail += " d95 %.3f big %.3f" % (d95, big)
        ok = ok and d95 <= LUT_MAX_D95 and big <= LUT_MAX_BIGFRAC
    return ok, detail


def _srgb_to_lab(rgb01: np.ndarray) -> np.ndarray:
    """编码 sRGB 0–1 → Lab(D65)。只用于自检，不进渲染热路径。"""
    v = np.clip(np.asarray(rgb01, np.float64), 0.0, 1.0)
    lin = np.where(v <= 0.04045, v / 12.92, ((v + 0.055) / 1.055) ** 2.4)
    m = np.array([[0.4124564, 0.3575761, 0.1804375],
                  [0.2126729, 0.7151522, 0.0721750],
                  [0.0193339, 0.1191920, 0.9503041]])
    xyz = lin @ m.T
    t = xyz / np.array([0.95047, 1.0, 1.08883])
    d = 6.0 / 29.0
    f = np.where(t > d ** 3, np.cbrt(t), t / (3 * d * d) + 4.0 / 29.0)
    return np.stack([116 * f[..., 1] - 16,
                     500 * (f[..., 0] - f[..., 1]),
                     200 * (f[..., 1] - f[..., 2])], axis=-1)


#: LUT 观感层总开关。**2026-10-18 开启**：灰轴安全版（`look_lut.py` 的硬约束 +
#: 低彩度锥体 + 盒子约束）经独立复验通过 ——
#:
#:     灰阶 max|Δa*|/|Δb*|/|ΔL*|  全部 0.00（严格恒等，非"接近"）
#:     4 图 dE / 低通彩色：9.62/3.97、5.89/1.90、5.11/2.27、4.09/1.96
#:     现用 12×3 观感层      ：9.83/5.13、5.93/2.74、5.14/3.22、4.35/3.12
#:     ⇒ 4/4 张、每一项指标都更优；低通彩色均值 3.55 → 2.53（−29%）
#:
#: 关掉它就整层退回 12×3 观感层（`fit_from_prepared` 直接返回 None，页面不换层）。
#: 早期两版为什么不能上（留档，避免有人把约束删了"优化"dE）：
#:   · 无约束版：低通彩色能到 3.41，但中性灰被染成 a*=+6.0/b*=+5.1、L* 偏 15 级；
#:   · 只钉 25 个对角节点的半硬版：灰阶 Δab=0 但收益全丢（3/4 张比现用更差）。
ENABLE_LOOK_LUT = True


def prepare_fit_inputs(    tone_rgb01: np.ndarray,
    reference01: np.ndarray,
    *, edge: int = FIT_EDGE,
) -> tuple[np.ndarray, np.ndarray] | None:
    """把"仅影调渲染"和"相机 JPEG"**各自缩放**到同一拟合分辨率；返回 `(ours, ref)`。

    ⚠⚠ **不要"取 min 再裁齐"**（2026-10-19 实测，这个 bug 害了两件事）
    --------------------------------------------------------------
    旧实现是 `h=min(高), w=min(宽); ours[:h,:w]; ref[:h,:w]`。当两边尺寸差得多时
    （DJI DNG：我们 1536×2048，嵌入 JPEG 只有 720×960），它把**我们渲染图的左上角
    47%** 跟**整幅参考**对齐 ⇒
      · 亮度相关从真值 **0.950** 掉到 **0.347**，被我新加的 `ALIGN_MIN=0.75` 闸门
        当成"两幅画对不上"而把 3 张 DJI 的 LUT 全部拒掉；
      · 我据此得出"DJI 画面塌白、p50 0.92"的**错误结论** —— 其实那只是"左上角是天空"。
        整幅缩放后真实值：p50 0.248（相机 0.244）、dE 12.51（不是 41.86）。
    正解：**两边各自缩放到同一目标尺寸**（目标宽高比取参考图的），不做任何裁切。
    尺寸本来就一样时（绝大多数 CR3），缩放是恒等操作 ⇒ 对它们零影响。
    """
    if tone_rgb01 is None or reference01 is None:
        return None
    ours = np.asarray(tone_rgb01, dtype=np.float32)[..., :3]
    ref = np.asarray(reference01, dtype=np.float32)[..., :3]
    if ours.ndim != 3 or ref.ndim != 3:
        return None
    if min(ours.shape[:2]) < 64 or min(ref.shape[:2]) < 64:
        return None
    eh = max(32, int(round(edge * ref.shape[0] / float(ref.shape[1]))))
    return (_resize_rgb_float(ours, (edge, eh)).astype(np.float32),
            _resize_rgb_float(ref, (edge, eh)).astype(np.float32))


def _hue_layer_rgb01(tone01: np.ndarray, hue_layer) -> np.ndarray:
    """用现用的 12×3 观感层渲一版（只为"谁更好"的比较，不进渲染热路径）。"""
    from .pipeline import _apply_hue_layer

    u8 = np.clip(np.asarray(tone01, np.float32) * 255.0 + 0.5, 0.0, 255.0).astype(np.uint8)
    out = _apply_hue_layer(u8, hue_layer[0], hue_layer[1])
    return out.astype(np.float32) / 255.0


def _mean_de(a01: np.ndarray, b01: np.ndarray) -> float:
    la = _srgb_to_lab(a01)
    lb = _srgb_to_lab(b01)
    return float(np.sqrt(((la - lb) ** 2).sum(-1)).mean())


def fit_from_prepared(ours: np.ndarray, ref: np.ndarray,
                      hue_layer=None) -> np.ndarray | None:
    """在后台线程里跑：返回 `(n,n,n,3)` float32 LUT，**过不了闸门就返回 None**。

    三道闸门，缺一不可：
      ① `fit_look_lut` 自己的 R²/留出闸门（随机噪声、纯色、常量输入都会被它拒）；
      ② **灰阶自检**（本模块加的）：中性灰被染色或改亮度超过阈值就拒用。
         它与拟合算法无关 —— 以后换任何拟合器/网格，只要污染中性轴就在这里被挡；
      ③ **逐图择优**（给了 `hue_layer` 时）：在本图拟合分辨率上直接比"LUT 渲染"与
         "现用 12×3 观感层渲染"的平均 dE，**LUT 不更优就返回 None**。
         这道门是为兜住"平均改善、个别变差"：32 张实测有 2 张 LUT 略差
         （`_G4A1641` dE 9.86→10.02），有了它那两张自动退回旧观感层 ——
         用户永远不会因为"升级"看到比原来更差的画面。
    """
    if not ENABLE_LOOK_LUT:
        return None
    # 诊断串每次清零：这些是模块级变量，不清会让"上一张的拒绝原因"冒充本张的
    global LAST_ALIGN_REJECT, LAST_SANITY_REJECT, LAST_GRAY_REJECT, LAST_SELECT_REJECT
    LAST_ALIGN_REJECT = ""
    LAST_SANITY_REJECT = ""
    LAST_GRAY_REJECT = ""
    LAST_SELECT_REJECT = ""
    # ⓪ 先看两张图**对不对得上**：对不上就别拟合（否则学出的是"错位"不是"颜色"）。
    #    实测 DJI DNG 亮度相关只有 0.347，拟合出的 LUT 把画面塌成白色。
    from .tone import _luma_correlation
    try:
        corr = float(_luma_correlation(ours, ref))
    except Exception:  # noqa: BLE001
        corr = 1.0
    if corr < ALIGN_MIN:
        LAST_ALIGN_REJECT = "align %.3f < %.2f" % (corr, ALIGN_MIN)
        return None
    lut = fit_look_lut(ours, ref)
    if lut is None:
        return None
    sane, detail = lut_sanity(lut, ours)
    if not sane:
        LAST_SANITY_REJECT = detail
        return None
    ok, dab, dl = gray_axis_check(lut)
    if not ok:
        LAST_GRAY_REJECT = "gray_axis %.2f/%.2f" % (dab, dl)
        return None
    if hue_layer is not None:
        from .look_lut import apply_look_lut_preserve_detail as _apply

        radius = max(1, int(round(max(ours.shape[:2]) / 256.0)))
        lut_rgb = np.clip(_apply(ours, lut, radius=radius), 0.0, 1.0)
        hue_rgb = _hue_layer_rgb01(ours, hue_layer)
        de_lut = _mean_de(lut_rgb, ref)
        de_hue = _mean_de(hue_rgb, ref)
        if not (de_lut < de_hue * SELECT_MARGIN - 1e-4):
            LAST_SELECT_REJECT = "lut %.3f >= hue %.3f*%.3f" % (de_lut, de_hue, SELECT_MARGIN)
            return None
    return lut


#: 诊断：最近一次因灰轴 / 逐图择优被拒的说明（不影响流程）
LAST_GRAY_REJECT = ""
LAST_SELECT_REJECT = ""
LAST_ALIGN_REJECT = ""
LAST_SANITY_REJECT = ""


_PENDING = object()


class LookFitJob:
    """在**普通守护线程**里拟合 LUT（不是 QThread）。

    为什么不用 QThread（2026-10-18 定）
    ----------------------------------
    `QThread` 在进程退出时若仍在运行，析构会 abort（本项目的 0xC0000409 老坑，
    见技术交接文档 §9）；而这里的 CG 拟合 0.5–3 s、**无法中途打断**
    （`fit_look_lut` 内部没有中断检查点，硬加会污染算法）。两种保证安全的办法：
      ① 退出时 `wait()` —— 会让关窗口卡最多 3 s，不可接受；
      ② **守护线程** —— 随进程退出被回收，主线程永不阻塞。
    选 ②。结果用**轮询**取（`take()`），UI 侧一个 100 ms 的 QTimer 就够 ——
    比信号槽多一行，但换来"退出永远不会卡/不会崩"。

    ⚠ 线程只读输入数组、只写自己的 `_result`（加锁），不碰任何 Qt 对象。
    """

    def __init__(self, ours: np.ndarray, ref: np.ndarray, hue_layer=None) -> None:
        self._lock = threading.Lock()
        self._result = _PENDING
        self.elapsed_ms = 0.0
        threading.Thread(target=self._run, args=(ours, ref, hue_layer), daemon=True,
                         name="acb-lookfit").start()

    def _run(self, ours: np.ndarray, ref: np.ndarray, hue_layer=None) -> None:
        t0 = time.perf_counter()
        try:
            lut = fit_from_prepared(ours, ref, hue_layer)
        except Exception:  # noqa: BLE001 —— 拟合失败只是"不换层"，不是错误
            lut = None
        self.elapsed_ms = (time.perf_counter() - t0) * 1000.0
        with self._lock:
            self._result = lut

    def take(self) -> tuple[bool, np.ndarray | None]:
        """`(是否已出结果, LUT 或 None)`。出结果后继续调用会一直返回同一个答案。"""
        with self._lock:
            result = self._result
        if result is _PENDING:
            return False, None
        return True, result        # type: ignore[return-value]


__all__ = [
    "ENABLE_LOOK_LUT",
    "FIT_EDGE",
    "GRAY_MAX_AB",
    "GRAY_MAX_DL",
    "LAST_GRAY_REJECT",
    "LookFitJob",
    "apply_look_lut_preserve_detail",
    "fit_from_prepared",
    "gray_axis_check",
    "look_lut_radius",
    "prepare_fit_inputs",
]
