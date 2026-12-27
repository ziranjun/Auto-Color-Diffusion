# -*- coding: utf-8 -*-
"""RAW 编辑页（左侧竖向胶囊的「R」页）—— **界面骨架**（用户 2026-10-17 给的布局草图）。

卡片布局（黄块 = 卡片、蓝块 = 待定控件，用户在草图里就是这么标的）：

    ┌ 左栏（宽 4）────────────────────────────┐ ┌ 右栏（宽 6）──────────────────┐
    │ [添加 RAW][导入 JPG]      [取消][完成][导出] │ │ 信息卡片（文件 / 直方图）       │
    │ ┌ 预览卡片（图像画布）──────────────────┐ │ │ 页签胶囊（7 个，带滑动滑块）    │
    │ │                                      │ │ │ ┌ 参数面板卡片 ──────────────┐ │
    │ │        （空状态：尚未打开照片）        │ │ │ │  每个页签一页（暂空）       │ │
    │ └──────────────────────────────────────┘ │ │ └────────────────────────────┘ │
    └────────────────────────────────────────┘ └───────────────────────────────┘

【为什么这样放用户"不确定"的那几个控件】（对应草图里的蓝色块）
  · `添加 RAW / 导入 JPG`：留在草图的位置（左栏顶部）—— 它们是**这一页的入口**，
    放别处都会离预览更远；
  · `取消 / 完成 / 导出`：草图放在 48px 左导轨里（竖排文字，每格只能塞两个字），
    实际放到**同一行的右端** —— 与 Windows 应用"底部/右上角收尾按钮"的惯例一致，
    而且左导轨只有 48px，竖排三个动作会把它挤满、还得和模式胶囊抢位置；
  · `放大 / 缩小 / 平移`：留在左导轨（模式胶囊下方，纯图标）—— 它们是**视图工具**，
    贴着画布、不占正文空间，图标在 48px 宽度里正好一行一个。
  ⇒ 本页只做**骨架与分组**：按钮已接好"给出提示"的兜底（`sig_hint`），
    真正的加载/显影/导出逻辑随 `acb/edit/` 一起接。

【尺寸约定】沿用 `UI_DESIGN.md`：16px 网格、卡片圆角 14（`Card.RADIUS`）、
卡片间距 16、页签胶囊内边距 2 / 间距 2、按钮高 ~34。
"""
from __future__ import annotations

import hashlib
import logging
import math
import struct
import threading
from pathlib import Path

import numpy as np
from PyQt6.QtCore import (
    QBuffer,
    QIODevice,
    QPointF,
    QRect,
    QRectF,
    QSize,
    Qt,
    QTimer,
    pyqtSignal,
)
from PyQt6.QtGui import (
    QLinearGradient,
    QColor,
    QImage,
    QImageReader,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPen,
)
from PyQt6.QtWidgets import (
    QToolButton,
    QButtonGroup,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from ..edit.canvas import ImageCanvas
from ..edit.loader import load_first_frame
from ..edit.colorspace import adobe_rgb_to_srgb
from ..edit.params import (
    ALL_FIELDS,
    BASIC_FIELDS,
    BY_NAME,
    EFFECT_FIELDS,
    HSL_BANDS,
    HSL_FIELDS,
    HSL_KINDS,
    EditParams,
    clamp_value,
    pipeline_kwargs,
)
from ..edit.pipeline import LinearImage, render_preview
from ..edit.state_cache import PreviewCache, PreviewState, entry_key
from ..edit.tone import estimate_hue_layer, estimate_tone_curve
from ..edit.lookfit import LookFitJob, prepare_fit_inputs


def lookfit_enabled() -> bool:
    """LUT 观感层是否启用（开关在 `acb/edit/lookfit.py::ENABLE_LOOK_LUT`）。

    单独一层函数而不是直接 import 常量：UI 侧要能在运行期读到**最新值**（测试会
    monkeypatch），而 `from ... import X` 拿到的是导入那一刻的快照。
    """
    from ..edit import lookfit as _lookfit
    return bool(getattr(_lookfit, "ENABLE_LOOK_LUT", False))
from ..edit.worker import LinearImageLoader, ThumbnailLoader
from ..i18n import T
from ..xmp.reader import read_xmp_file
from .highres_overlay import PRELOAD_ZOOM, HighResOverlay
from .widgets import (
    Card,
    FlatIconButton,
    GlassButton,
    GlassSeg,
    GlassSegGroup,
    GlassSlider,
    SliderSpin,
    ACCENT,
    install_glass_tooltip_filter,
    theme_text_color,
)

# 面板标签（中文照 ACR）。**只放文案，不放范围/步进** —— 那些在
# `acb/edit/params.py` 的 BASIC_FIELDS / EFFECT_FIELDS 里（唯一真源）。
BASIC_LABELS: dict[str, str] = {
    "temperature": "色温",
    "tint": "色调",
    "exposure": "曝光",
    "contrast": "对比",
    "highlights": "高光",
    "shadows": "阴影",
    "whites": "白色",
    "blacks": "黑色",
    "vibrance": "自然饱和度",
    "saturation": "饱和度",
}

EFFECT_LABELS: dict[str, str] = {
    "chroma_nr": "色度降噪",
    "luma_nr": "明度降噪",
    "sharpen": "锐化",
}

log = logging.getLogger(__name__)

# HSL 8 色带的中文名（ACR 面板顺序，数据契约在 `HSL_BANDS`）
HSL_BAND_LABELS: dict[str, str] = {
    "red": "红",
    "orange": "橙",
    "yellow": "黄",
    "green": "绿",
    "aqua": "青",
    "blue": "蓝",
    "purple": "紫",
    "magenta": "洋红",
}

# 色带**代表色**（画色块用）。取 Lab 色相在 L*≈60、中等色度处，
# 与 ACR 的色块观感接近；不是 HSV 值。
HSL_BAND_HUE_DEG: dict[str, float] = {
    "red": 35.0,
    "orange": 60.0,
    "yellow": 95.0,
    "green": 140.0,
    "aqua": 195.0,
    "blue": 290.0,
    "purple": 315.0,
    "magenta": 340.0,
}

HSL_KIND_LABELS: dict[str, str] = {
    "hue": "色相",
    "sat": "饱和度",
    "lum": "明亮度",
}

EFFECT_TIPS: dict[str, str] = {
    "chroma_nr": "减少彩色噪点（不影响明暗细节）",
    "luma_nr": "减少明暗噪点（会略微损失细节）",
    "sharpen": "增强边缘与细节（可弥补降噪的细节损失）",
}


def _as_lists(value):
    """ndarray / tuple → 纯 list（`EditParams` 的私有层按 list 序列化）。

    ⚠ `to_json()` 会 `json.dumps`，numpy 的 ndarray 与 float32 都**不是**
      JSON 可序列化对象 —— 不清成 list 会在保存时报
      `TypeError: Object of type ndarray is not JSON serializable`。
    """
    if value is None:
        return None
    if hasattr(value, "tolist"):
        return value.tolist()
    if isinstance(value, (list, tuple)):
        return [_as_lists(v) for v in value]
    return value

# 参数页签：顺序与用户草图一致（基础 / 效果 / 曲线 / 颜色分级 / HSL / 镜头校正 / 蒙版）。
# ⚠ 英文标签刻意用**短词**（Basic / Effects / Curve / Color / HSL / Lens / Mask）：
#   右栏 44% 宽（1280 窗口 ≈ 467px）÷ 7 格 ≈ 64px，长词会被裁；
#   完整名字在 ACR 里也是这几个短词。
RAW_TABS: tuple[str, ...] = (
    "基础",
    "效果",
    "曲线",
    "颜色分级",
    "HSL",
    "镜头校正",
    "蒙版",
)

# 左栏 / 右栏的伸缩比（58 : 42，用户 2026-10-17 第二轮：“照片预览面板太小了……
# 调色能看清图片效果是最重要的”）。1280 窗口：预览 ≈ 678px、右栏 ≈ 490px；
# 窗口最大化（1920）时预览 ≈ 1058px。
# ⚠ 右栏不能再窄：7 个页签（英文 Basic/FX/Curve/Color/HSL/Lens/Mask）合计 464px，
#   右栏 490px 只剩 26px 余量（padding 5/5 已按英文实测定死，见 `_build_right_column`）。
LEFT_COLUMN_STRETCH = 58
RIGHT_COLUMN_STRETCH = 42

# 照片条缩略图的**逻辑**高度（用户设计值 54）。⚠ 实际取图要按设备像素：
# `round(54 * dpr)` —— 本机 dpr 2.5 ⇒ 135。54 逻辑 px 在 2.5× 屏上占 135 个设备像素，
# 用 `long_edge=54` 取图在真机上就是糊的（lead 2026-10-18 定）。
STRIP_THUMB_H = 54


class StripThumb(QWidget):
    """照片条里的一枚缩略图（自绘：图片 + 选中描边）。

    为什么不用 `QLabel + QPixmap`：选中态要在图**四周**描一圈强调色描边，
    用 `QLabel` 就只有 `setStyleSheet(border:...)` 一种办法，而内联 QSS 的 border
    会把图片挤进内容区、且圆角在图上是硬切。自绘一遍 `drawImage` + `drawRoundedRect`
    反而更短，也能贴着现有的 14px 圆角走。

    ⚠ 本控件**只持 `QImage`、不持任何 `QPixmap`**：`QPixmap` 是 GUI 资源，析构时机
      不受我们控制（`deleteLater()` 由事件循环决定），一旦落到 GUI 单例已销毁的
      时刻就是随机 0xC0000409（详见 `paintEvent` 的说明）。
    """

    def __init__(self, index: int, name: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.index = int(index)
        self.name = name
        self._image: QImage | None = None
        self._selected = False
        self._hover = False
        self.setFixedHeight(STRIP_THUMB_H)
        # 宽度按 3:2 先占位，真的图到了再按图自己的宽高比收缩（见 `set_image`）。
        self.setFixedWidth(round(STRIP_THUMB_H * 1.5))
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        # ⚠ 用**玻璃 tooltip**，不用 `setToolTip()`（用户 2026-10-18：“缩略图 tooltip
        #   是黑底方块，跟玻璃风格完全不搭”）。原生 `QToolTip` 是 Windows 系统
        #   弹窗，**不吃 QSS**（实测深色主题下 palette 仍是 `#ffffe1`），
        #   所以只能在事件层拦截、自己弹 `GlassToolTip`。
        install_glass_tooltip_filter(self, lambda: self.name)

    # ---- 数据
    def set_image(self, image: QImage) -> None:
        """放图：按**本控件高度**等比缩到逻辑尺寸，并记下 dpr 供绘制时用。"""
        if image is None or image.isNull():
            return
        dpr = self.devicePixelRatioF() or 1.0
        target_h = self.height()
        scaled = image.scaledToHeight(
            target_h, Qt.TransformationMode.SmoothTransformation
        )
        self._image = scaled
        # 宽度跟着图自己的宽高比走（竖幅就窄、横幅就宽），不再钉死 3:2。
        w = max(1, round(scaled.width() * target_h / max(1, scaled.height())))
        self.setFixedWidth(w)
        self.update()

    def has_image(self) -> bool:
        return self._image is not None

    def set_selected(self, on: bool) -> None:
        if self._selected == bool(on):
            return
        self._selected = bool(on)
        self.update()

    def is_selected(self) -> bool:
        return self._selected

    # ---- 交互
    def enterEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        self._hover = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        self._hover = False
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        """自绘：图片 + 选中/悬停描边。

        ⚠⚠ **刻意不用 `QPixmap`**（第一版缓存了 `QPixmap.fromImage()` 的副本）：
          `QPixmap` 是**GUI 资源**，它的析构必须发生在 GUI 线程且 GUI 单例还活着。
          本页会反复重建控件（`set_strip_sources` 每次都 `deleteLater()` 旧的），
          而 `deleteLater()` 的析构时机由事件循环决定 —— 一旦落到
          "窗口已析构 / QApplication 已退出"的时刻，就是 **0xC0000409
          （STATUS_STACK_BUFFER_OVERRUN，Qt 的快速失败）**，且**随机**：
          实测 15 次里约 1–2 次，且没有任何 Python traceback。
          （本项目 §9-53 记过同族事故：退出期析构 QPixmap 撞已销毁 GUI 单例。）
          ⇒ 改成**直接 `drawImage`**：`QImage` 跨线程安全、不依赖 GUI 单例，
          控件的 Python 侧字段里也不再有 GUI 资源。代价是每次绘制多一次
          `drawImage`（比 `drawPixmap` 慢一点点，缩略图这个尺寸完全无感）。
        """
        from PyQt6.QtGui import QColor, QPainter, QPen

        from .widgets import ACCENT, theme_text_color

        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        rect = self.rect()
        radius = 6.0
        image = self._image
        if image is not None and not image.isNull():
            painter.save()
            painter.setClipRect(rect)
            painter.drawImage(rect, image)
            painter.restore()
            # 选中 / 悬停：在图片**外侧**描一圈（用内缩 1px 的框，避免被控件边界裁掉）。
            ring = rect.adjusted(1, 1, -1, -1)
            if self._selected:
                painter.setPen(QPen(QColor(theme_text_color()), 2.0))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawRoundedRect(ring, radius, radius)
            elif self._hover:
                painter.setPen(QPen(QColor(theme_text_color()), 1.0))
                painter.setOpacity(0.45)
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawRoundedRect(ring, radius, radius)
        else:
            # 还没解出来（或这张解不出）：画一个极淡的底，不要黑洞也不要假框。
            painter.setPen(Qt.PenStyle.NoPen)
            c = QColor(theme_text_color())
            c.setAlpha(18)
            painter.setBrush(c)
            painter.drawRoundedRect(rect.adjusted(0, 0, -1, -1), radius, radius)
        painter.end()


# 示波器两张卡**共用**的绘图区配色（同底色/同圆角 = 同一视觉体系）。
# ⚠ 定义在类外：`ScopeHistogram` 在 `VectorScope` **之前**定义，
#   类内直接写 `VectorScope.BG` 会在**运行时**才求值并 NameError（踩过一次）。
_SCOPE_BG = QColor(237, 237, 240)
_SCOPE_TEXT = QColor(70, 70, 78)
_SCOPE_GRID = QColor(90, 90, 100, 70)
_SCOPE_RADIUS = 8.0


class BandGradient(QWidget):
    """一条**水平色带渐变**（HSL 面板每行滑杆下面的那条）。

    ⚠ 为什么单独做一个控件而不是给 `GlassSlider` 刷 QSS：
      `GlassSlider` 是**全自绘**的（`paintEvent` 自己画轨道+透镜旋钮），
      QSS 的 `background` 对它**完全无效** —— 第一版写
      `qlineargradient` 进 stylesheet，截图里轨道还是灰的（白写一次）。
      而它的 `_draw_track` 在 `widgets.py`（公共控件，不在本任务写入范围）
      ⇒ 在滑杆**下面**垫一条自绘渐变条，视觉等价、且不动公共控件。

    ACR 的做法就是每行滑杆的轨道本身是那条颜色；垫一条在正下方
    在 5px 内视觉上等同于"轨道染了色"，而实现风险最小。
    """

    def __init__(self, c0, c1, c2, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        # ⚠ 参数是 **RGB 三元组**；传 "rgb(...)" 字符串会让 `QColor` 解析失败
        #   并静默变黑（Qt6 实测 isValid()==False）。
        self._colors = (QColor(*c0), QColor(*c1), QColor(*c2))
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(self.rect()).adjusted(0, 0, 0, 0)
        grad = QLinearGradient(rect.left(), 0.0, rect.right(), 0.0)
        grad.setColorAt(0.0, self._colors[0])
        grad.setColorAt(0.5, self._colors[1])
        grad.setColorAt(1.0, self._colors[2])
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(grad)
        painter.drawRoundedRect(rect, rect.height() / 2.0, rect.height() / 2.0)
        painter.end()


class _BandDot(QWidget):
    """4px 小圆点（HSL 面板里标"这个色带改过"）。自绘，保证是正圆。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._on = False
        self._color = QColor(200, 200, 200)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

    def set_on(self, on: bool) -> None:
        self._on = bool(on)
        self.update()

    def set_color(self, color) -> None:
        self._color = QColor(color)
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        if not self._on:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(self._color)
        cx = self.width() / 2.0
        cy = self.height() / 2.0
        painter.drawEllipse(QPointF(cx, cy), 4.0, 4.0)
        painter.end()


class ScopeHistogram(QWidget):
    """直方图（自绘）：RGB 三通道叠加 + 亮度填充。

    ⚠ 只**画**，不**算**：数据来自 `acb.edit.scopes.compute_scopes`（约 130 ms），
      由 `RawPage` 在"停手后补色那一帧"算好塞进来。**绝不在 paintEvent 里统计像素**
      —— 2M 像素的 Lab 换算放进重绘会让整个界面掉帧。

    ⚠ 口径不能自己实现：`luma` 是编码域 Rec.709、"chroma" 是 Lab C*、
      "contrast" 是 `|Y−5×5低通(Y)|×16×255` —— 这些都在 `scopes.py` 里。
      自己再写一份必然与曲线/管线的横轴对不上（"直方图与曲线对不上"）。
    """

    #: 纵轴压缩：`sqrt` 而非线性。单张照片常有某个尖峰（纯黑/纯白大片），
    #: 线性纵轴会把其余部分压成一条线，什么也看不出来。
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("scopeHistogram")
        # ⚠ 必须 Expanding：卡片 body 是竖向布局，默认 Preferred 只会拿到 sizeHint(76px)，
        #   直方图会被压成卡片顶部一条（2026-10-18 实测 170px 卡片里只有 76px 高）。
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self._scope: dict | None = None

    def set_scope(self, scope: dict | None) -> None:
        """灌入统计结果（`None` = 空状态，**必须清干净**，不能残留旧图形）。"""
        self._scope = scope
        self.update()

    def has_data(self) -> bool:
        return bool(self._scope)

    @staticmethod
    def _smooth(hist) -> np.ndarray:
        """1-2-1 平滑：直方图本身是噪声很大的统计量，不平滑画出来是一片毛刺。"""
        h = np.asarray(hist, dtype=np.float64)
        if h.size < 3:
            return h
        out = h.copy()
        out[1:-1] = (h[:-2] + 2.0 * h[1:-1] + h[2:]) / 4.0
        return out

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = self.rect()
        # ① 深色绘图区（与 VectorScope 同一个 BG）+ 圆角裁剪
        bg_path = QPainterPath()
        bg_path.addRoundedRect(QRectF(rect.adjusted(1, 1, -1, -1)), 8.0, 8.0)
        painter.save()
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(_SCOPE_BG)
        painter.drawPath(bg_path)
        painter.restore()
        painter.save()
        painter.setClipPath(bg_path)
        if not self._scope:
            # 空状态：浅灰底上用深灰（可读、不抢）
            painter.setPen(_SCOPE_TEXT)
            painter.drawText(rect, int(Qt.AlignmentFlag.AlignCenter),
                             T("打开照片后显示直方图"))
            painter.restore()
            painter.end()
            return

        scope = self._scope
        # 上限取所有曲线里的最大值（三条共用同一纵轴才可比）
        # ⚠ 深底上的配色：三通道用**亮色**（暗红/暗绿在 #1a1a1f 上看不清）
        # ⚠ 浅灰底上三通道要用**饱和中深色**（亮色在浅底上发白看不见）
        series = {
            "r": (self._smooth(scope.get("r", [])), QColor(0xD6, 0x45, 0x45)),
            "g": (self._smooth(scope.get("g", [])), QColor(0x2F, 0x9A, 0x4F)),
            "b": (self._smooth(scope.get("b", [])), QColor(0x3A, 0x6C, 0xCC)),
        }
        luma = self._smooth(scope.get("luma", []))
        # 纵轴上限取 **P99.5**，不是最大值：单张照片常有纯黑/纯白大片，
        # 用最大值当上限会把其余分布压成一条贴底直线（实测 `_G4A0751` 的
        # 近白尖峰就是这样，整张直方图几乎只剩右边一根针）。这与矢量图
        # 密度取 P99 是同一个道理，也是 ACR/达芬奇的通行做法。
        pool = np.concatenate([arr for arr, _c in series.values()] + [luma])
        nz = pool[pool > 0]
        cap = float(np.percentile(nz, 99.5)) if nz.size else 1.0
        peak = max(1.0, float(np.sqrt(max(cap, 1.0))))

        inner = rect.adjusted(0, 0, -1, -1)
        w = max(1, inner.width())
        h = max(1, inner.height())

        # ① 亮度填充（垫底：半透明的白/黑，跟着主题走）
        if len(luma):
            path = QPainterPath()
            path.moveTo(inner.left(), inner.bottom())
            for i in range(256):
                x = inner.left() + w * i / 255.0
                y = inner.bottom() - h * (float(np.sqrt(luma[i])) / peak)
                path.lineTo(x, y)
            path.lineTo(inner.right(), inner.bottom())
            path.closeSubpath()
            # ⚠ 浅灰底上填充要用**中灰低 alpha**：白色填充会变成一层白雾看不出形状
            fill = QColor(136, 136, 140, 60)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(fill)
            painter.drawPath(path)

        # ② RGB 三通道叠加线
        for arr, color in series.values():
            if not len(arr):
                continue
            path = QPainterPath()
            for i in range(256):
                x = inner.left() + w * i / 255.0
                y = inner.bottom() - h * (float(np.sqrt(arr[i])) / peak)
                if i == 0:
                    path.moveTo(x, y)
                else:
                    path.lineTo(x, y)
            painter.setPen(QPen(color, 1.2))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawPath(path)
        painter.restore()
        painter.end()


class VectorScope(QWidget):
    """色彩矢量图（ACR 风格自绘）：深色绘图区 + 彩虹色环 + 六主色彩点 +
    虚线辐射 + 按色相着色的密度（"彩色星云"）+ 肤色参考。

    ⚠⚠ 三条硬约束（都是踩过的坑）：
      ① **颜色与角度只能来自 `acb.edit.scopes`** —— `PRIMARY_MARKS` 给六主色的
         Lab 色相角、`ring_rgb()` 给整圈色环、`lab_to_srgb()` 给密度着色。
         自己拿 HSV / `QConicalGradient` 去套色相环 ⇒ 青、品红区会指错方向
         （我们在密度矩阵上已经吃过一次转置的亏，那次"图有数据但方向全错"）。
      ② **密度着色图与色环只构建一次**（`set_scope` / 主题切换时），
         `paintEvent` 只 `drawImage` 现成的缓存 —— paint 里做像素运算会让
         每帧重绘都算一遍，且将来加打印/导出会莫名变慢。
      ③ **绘图区在浅色主题下也必须保持深色**：这是示波器的语义 ——
         彩色信息在浅玻璃底上根本看不清（用户就是要 ACR 那种观感）。
         卡片外壳仍然跟随主题，只有这块画布是深色。

    坐标换算（Lab → 屏幕）：
        a* 向右为正、b* 向上为正 ⇒ x = cx + cos(h)·r、y = cy − sin(h)·r。
      Qt 的 `arcTo`：0° 在 3 点，**正角度 = 逆时针（视觉向上）** ⇒ Lab 色相
      可以直接当起始角用（2026-10-18 真踩过：多翻一次符号导致扇形跑到反方向）。
    """

    #: 绘图区背景 —— **浅灰**（用户 2026-10-18 最终定案，覆盖此前"深底"方案）。
    #: 深浅两套主题下都保持这个浅灰：与玻璃卡片和整体 UI 统一。
    BG = _SCOPE_BG
    #: 网格/同心圆（比底深一档，中灰）
    GRID = _SCOPE_GRID
    #: 字母/文字（深灰，不用纯黑，避免生硬）
    TEXT = _SCOPE_TEXT
    #: 色环外圈描边（浅色段如黄/青不加描边会和底糊掉）
    RING_EDGE = QColor(90, 90, 100, 130)
    #: 绘图区圆角
    BG_RADIUS = 8.0
    #: 色环宽度（px）
    RING_W = 3.5
    #: 密度归一化后的 gamma（0.45 与之前一致）
    DENSITY_GAMMA = 0.35
    #: 密度着色用的明度（L*）。
    #: ⚠ 用户 2026-10-18 反馈"各个颜色太浅太不明显" ⇒ 从 55 调回 **62**
    #:   （55 在浅灰底上太暗发闷，看着不像"彩色星云"）。
    DENSITY_L = 62.0

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("vectorScope")
        # ⚠ 必须 Expanding：否则卡片 body 里的 stretch 会把它压成 150×76 的扁条。
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self._scope: dict | None = None
        self._skin: dict | None = None
        #: 密度着色 RGBA 图（`set_scope` / 换档时构建一次）
        self._density_img: QImage | None = None
        #: 显示放大倍数 = `scopes.vector_zoom()`（**固定 2×**，用户 2026-10-18 拍板：
        #: 不做档位切换）。**只影响显示位置，不改统计口径** —— 不加这档低饱和区
        #: 永远挤在正中间看不见（用户从 ACR 截图看出它用了 2×）。
        from ..edit.scopes import vector_zoom

        self._zoom = float(vector_zoom())

    # ------------------------------------------------------------------ 数据
    def set_scope(self, scope: dict | None) -> None:
        self._scope = scope
        self._skin = None
        self._density_img = None
        if scope:
            try:
                from ..edit.scopes import vectorscope_skin_stats

                self._skin = vectorscope_skin_stats(scope)
            except Exception:  # noqa: BLE001
                self._skin = None
            try:
                self._density_img = self._build_density_image(scope)
            except Exception:  # noqa: BLE001
                log.warning(T("矢量图密度着色失败"))
                self._density_img = None
        self.update()

    def has_data(self) -> bool:
        return bool(self._scope)

    def skin_stats(self) -> dict | None:
        return self._skin

    def density_image(self) -> QImage | None:
        """密度着色图（自检/用例读；`None` = 无数据或构建失败）。"""
        return self._density_img

    # ------------------------------------------------------------ 密度着色
    def _build_density_image(self, scope: dict) -> QImage | None:
        """128×128 密度 → RGBA 图：**每个 bin 按它自己的 Lab 色相着色**。

        bin 的 (列, 行) → (a*, b*) 归一化 → 色相角 + 半径
        → `lab_to_srgb([L=70, C=半径*100, h])` 取色，alpha ∝ 强度。
        归一化上限取 **P99**（取最大值会被单个最密点压黑整张图）。
        """
        import math as _m

        import numpy as np

        from ..edit.scopes import lab_to_srgb

        vec = scope.get("vectorscope")
        if vec is None:
            return None
        arr = np.asarray(vec, dtype=np.float64)
        n = arr.shape[0]
        if not n:
            return None
        nz = arr[arr > 0]
        if not nz.size:
            return None
        cap = float(np.percentile(nz, 99)) or 1.0

        ys, xs = np.mgrid[0:n, 0:n]
        a_norm = (xs + 0.5) / n * 2.0 - 1.0        # 列 → a*
        b_norm = (ys + 0.5) / n * 2.0 - 1.0        # 行 → b*
        base_radius = np.hypot(a_norm, b_norm)
        # ⚠ **只放大显示，不改统计口径**：bin 的 (a,b) 是真实的色度，
        #   半径 * zoom 只是把它摆到更大的圆上。超过 1.0 夹到外圈（示波器语义：
        #   超出量程）。`vectorscope_skin_stats` 的 chroma_frac 仍是 C*/100，
        #   这里乘 zoom 不能反馈回统计。
        radius = np.clip(base_radius * self._zoom, 0.0, 1.0)
        hue = np.degrees(np.arctan2(b_norm, a_norm))
        hue = np.where(hue < 0.0, hue + 360.0, hue)

        # 只算非零 bin 的颜色（空 bin 是绝大多数）
        mask = arr > 0
        lab = np.empty((int(mask.sum()), 3), dtype=np.float64)
        r_m = radius[mask]
        h_m = hue[mask]
        # 颜色用**真实**色度（放大只改位置，不改颜色，否则高低档位颜色会变）
        c_m = np.clip(base_radius[mask] * 100.0, 0.0, 140.0)
        rad_m = np.radians(h_m)
        lab[:, 0] = self.DENSITY_L
        lab[:, 1] = c_m * np.cos(rad_m)
        lab[:, 2] = c_m * np.sin(rad_m)
        rgb = lab_to_srgb(lab)                       # 0..1（已夹色域）

        alpha = np.clip((arr[mask] / cap) ** self.DENSITY_GAMMA, 0.0, 1.0)

        out = np.zeros((n, n, 4), dtype=np.uint8)
        out[..., 0][mask] = (np.clip(rgb[:, 0], 0, 1) * 255.0 + 0.5).astype(np.uint8)
        out[..., 1][mask] = (np.clip(rgb[:, 1], 0, 1) * 255.0 + 0.5).astype(np.uint8)
        out[..., 2][mask] = (np.clip(rgb[:, 2], 0, 1) * 255.0 + 0.5).astype(np.uint8)
        # ⚠⚠ 用户 2026-10-18 明确反馈"各个颜色太浅太不明显"：
        #   上一版为了"浅底不糊"把 alpha 压到 0.72 起步、上限 200，
        #   结果密度**几乎看不见**（截图里只有中间一团淡影）。
        #   现在改为：gamma 更缓（0.35，让中低密度也够明显）+ alpha 拉满，
        #   并用 **P99 而不是 P99.9** 做归一化上限，让主体分布占满动态范围。
        a8 = np.clip(alpha, 0.0, 1.0)
        # 最低可见度抬高：即使很稀的 bin 也要看得见（示波器的"星云"就是靠这个）
        visible = 0.30 + 0.70 * a8
        out[..., 3][mask] = (np.clip(visible, 0, 1) * 255.0 + 0.5).astype(np.uint8)
        # ⚠⚠ **必须上下翻转**（2026-10-18 纯色探针抓到的真 bug）：
        #   `scopes.vectorscope` 的**第 0 行 = b* 最小**（蓝方向），
        #   而 Lab 的 b* 正方向朝**上**（黄方向）；`drawImage` 把第 0 行画在
        #   **最上方** ⇒ 密度整张图上下**镜像**。
        #   症状：纯红图的密度点跑到 M 方向、纯蓝图跑到 C 方向 —— 与主色点、
        #   色环、肤色扇形全对不上（用户看到的"点、环、密度各说各话"）。
        #   翻转后：第 0 行（b 最小）画在最下方 = b 轴正方向朝上 = 与 Lab 一致。
        out = out[::-1].copy()
        return QImage(out.data, n, n, 4 * n,
                      QImage.Format.Format_RGBA8888).copy()

    # ------------------------------------------------------------ 色环缓存
    def _ring_image(self) -> QImage:
        """彩虹色环（`ring_rgb(360)` 逐度一段）。**类级缓存**，只建一次。"""
        cached = getattr(VectorScope, "_RING_CACHE", None)
        if cached is not None:
            return cached
        import numpy as np

        from ..edit.scopes import ring_rgb

        colors = ring_rgb(360)
        # 极坐标环：宽 360（度）× 高 1，靠 `drawImage` 铺到环带上再缩放
        img = np.zeros((1, 360, 4), dtype=np.uint8)
        for i in range(360):
            # ⚠ 屏幕角是顺时针增大的（y 向下），而 Lab 色相逆时针增大 ⇒
            #   用 359-i 让它与"drawLine 用 y=cy−sin"这套换算对齐。
            img[0, i, 0:3] = colors[(359 - i) % 360]
            img[0, i, 3] = 255
        qimg = QImage(img.data, 360, 1, 4 * 360,
                      QImage.Format.Format_RGBA8888).copy()
        VectorScope._RING_CACHE = qimg
        return qimg

    # ------------------------------------------------------------------ 绘制
    def _geom(self):
        """返回 (cx, cy, r_max, plot_rect)。"""
        rect = self.rect()
        side = min(rect.width(), rect.height())
        cx = rect.center().x() + 0.5
        cy = rect.center().y() + 0.5
        # 留出环宽 + 一点点，让色环贴在外圈
        r_max = max(4.0, side / 2.0 - self.RING_W - 6.0)
        return cx, cy, r_max, rect

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        cx, cy, r_max, rect = self._geom()
        scope = self._scope

        # ① **深色绘图区**（卡片外壳仍是玻璃；只有这块画布是深色）
        painter.save()
        bg_path = QPainterPath()
        bg_path.addRoundedRect(QRectF(rect.adjusted(1, 1, -1, -1)),
                               self.BG_RADIUS, self.BG_RADIUS)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(self.BG)
        painter.drawPath(bg_path)
        painter.restore()

        # 之后全部裁剪在圆角里，避免色环/密度溢出
        painter.save()
        painter.setClipPath(bg_path)

        # ② 密度（彩色星云）—— 现成缓存，直接 drawImage
        if self._density_img is not None:
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
            painter.drawImage(
                QRectF(cx - r_max, cy - r_max, r_max * 2.0, r_max * 2.0),
                self._density_img)

        # ③ 肤色参考区（密度之上、网格之下）
        self._paint_skin_zone(painter, cx, cy, r_max)

        # ④ 同心圆 + 十字（低 alpha 灰白，深底上要够淡）
        faint = self.GRID
        painter.setPen(QPen(faint, 1))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        # ⚠ 同心圆的 C* 刻度**必须跟着档位变**：1× 是 25/50/75/100，
        #   2× 是 12.5/25/37.5/50。写死标签会让用户按错误的色度读数。
        #   值来自 `scopes.vector_ring_values()`（唯一真源）。
        try:
            from ..edit.scopes import vector_ring_values

            ring_vals = tuple(vector_ring_values(self._zoom))
        except Exception:  # noqa: BLE001
            ring_vals = (12.5, 25.0, 37.5, 50.0)
        for idx, c in enumerate(ring_vals, start=1):
            rr = r_max * (idx / 4.0)          # 四圈等距：与刻度值一一对应
            painter.drawEllipse(QPointF(cx, cy), rr, rr)
            # ⚠ 不画刻度数字：卡片只有 ~150px，四个数字无论放哪个方向
            #   都会和主色点/肤色扇区/密度打架（用户否决了三个方案）。
            #   刻度值改在绘图区左侧一行汇总（见下方 drawText "圈 ..."）。
            painter.setPen(QPen(faint, 1))
            painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(self.GRID, 1, Qt.PenStyle.DashLine))
        painter.drawLine(QPointF(cx - r_max, cy), QPointF(cx + r_max, cy))
        painter.drawLine(QPointF(cx, cy - r_max), QPointF(cx, cy + r_max))

        # ⑤ 虚线辐射 + 六主色彩点 + 同色字母
        self._paint_primaries(painter, cx, cy, r_max)

        # ⑥ 彩虹色环（贴外圈）
        self._paint_ring(painter, cx, cy, r_max)

        # ⑦ 肤色参考线 + 指示点 + 人形图标
        self._paint_skin_marker(painter, cx, cy, r_max, r_max)
        self._paint_skin_person(painter, cx, cy, r_max)

        # ⑧ 空状态提示 —— **画在圆心上方的空白区**（半径 0.28~0.5 之间的环内，
        #   那里没有任何字母/圆点/色环）。第一版放在 `cy + r_max*0.34` 会压住
        #   M、B 两个字母（它们就在下半圈），截图看得很明显。
        if not scope:
            # ⚠ 提示要放在**圆心附近那块唯一空着的地方**（半径 < ~0.4·r_max 内
            #   没有字母也没有色环）。用 r_max 做宽度会横穿整个圆、压住 Y/G/R——
            painter.setPen(_SCOPE_TEXT)
            font = painter.font()
            font.setPointSizeF(max(6.5, font.pointSizeF() - 2.0))
            painter.setFont(font)
            # 换行成两行，塞进圆心小方块里
            box = min(r_max * 1.15, 96.0)
            painter.drawText(
                QRectF(cx - box / 2.0, cy - r_max * 0.30, box, r_max * 0.60),
                int(Qt.AlignmentFlag.AlignHCenter) | int(Qt.AlignmentFlag.AlignVCenter)
                | int(Qt.TextFlag.TextWordWrap),
                T("打开照片后显示矢量图"))

        painter.restore()
        painter.end()

    # ------------------------------------------------------- 色环 / 主色点
    def _paint_ring(self, painter, cx, cy, r_max) -> None:
        """彩虹色环：逐度一条径向线段（1° 一段，宽 `RING_W`）。

        ⚠ 不用 `QConicalGradient`：它的角度约定与 Lab 色相不一致，青/品红区
          会对不上（正是 task-10 红线里点名的坑）。逐段画最稳。
        """
        img = self._ring_image()
        if img is None:
            return
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(Qt.PenStyle.NoPen)
        w = painter.transform()
        del w
        # 用 360 条细扇形：以 `drawImage` 铺一张 360×1 的条带做不到环形，
        # 这里改用 360 个极小 `drawEllipse` 太慢 ⇒ 用 QPainterPath 的环形扇区。
        import math as _m

        from ..edit.scopes import ring_rgb

        colors = ring_rgb(360)
        r_in = r_max + 2.0
        r_out = r_max + 2.0 + self.RING_W
        step = 360.0 / 360.0
        for i in range(360):
            # Lab 色相 θ → 屏幕 (cx+cosθ·r, cy−sinθ·r)：θ 增大 = 视觉逆时针（向上）
            a0 = _m.radians(i * step)
            a1 = _m.radians((i + 1) * step)
            rr, gg, bb = colors[i % 360]   # 与 cos/sin 同一映射（y 翻转已在 sin 里）
            path = QPainterPath()
            path.moveTo(cx + _m.cos(a0) * r_in, cy - _m.sin(a0) * r_in)
            path.lineTo(cx + _m.cos(a0) * r_out, cy - _m.sin(a0) * r_out)
            path.lineTo(cx + _m.cos(a1) * r_out, cy - _m.sin(a1) * r_out)
            path.lineTo(cx + _m.cos(a1) * r_in, cy - _m.sin(a1) * r_in)
            path.closeSubpath()
            painter.setBrush(QColor(int(rr), int(gg), int(bb)))
            painter.drawPath(path)
        # ⚠ 外圈描一道 1px 深灰：浅色段（黄/青）在浅灰底上会和背景糊掉
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(self.RING_EDGE, 1.0))
        painter.drawEllipse(QPointF(cx, cy), r_out, r_out)
        painter.drawEllipse(QPointF(cx, cy), r_in, r_in)
        painter.restore()

    def _paint_primaries(self, painter, cx, cy, r_max) -> None:
        """六颗彩色圆点 + 同色字母 + 圆心虚线辐射（位置用 Lab 色相角）。"""
        import math as _m

        from ..edit.scopes import PRIMARY_MARKS

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        font = painter.font()
        base_pt = font.pointSizeF()
        label_pt = max(7.0, base_pt - 1.0)
        for label, hue_deg, rgb in PRIMARY_MARKS:
            rad = _m.radians(float(hue_deg))
            # ⚠ 半径分层，避免"字母压在圆点上"（第一版就糊成一团）：
            #   色环 r_max+2…+5.5；圆点 r_max-7；字母 r_max-22
            dot_r = r_max - 7.0
            px = cx + _m.cos(rad) * dot_r
            py = cy - _m.sin(rad) * dot_r
            color = QColor(int(rgb[0]), int(rgb[1]), int(rgb[2]))

            # ① 圆心 → 圆点的虚线辐射
            pen = QPen(self.GRID, 1.0, Qt.PenStyle.DashLine)
            pen.setDashPattern([3.0, 4.0])
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawLine(QPointF(cx, cy), QPointF(px, py))

            # ② 圆点（带一圈深色描边，保证在彩色密度上也看得见）
            painter.setPen(QPen(QColor(0, 0, 0, 160), 1.0))
            painter.setBrush(color)
            painter.drawEllipse(QPointF(px, py), 3.6, 3.6)

            # ③ 字母（同色，放在圆点更外侧）
            font2 = painter.font()
            font2.setPointSizeF(label_pt)
            font2.setBold(True)
            painter.setFont(font2)
            painter.setPen(color)
            lr = r_max - 22.0
            lx = cx + _m.cos(rad) * lr
            ly = cy - _m.sin(rad) * lr
            painter.drawText(QRectF(lx - 8, ly - 8, 16, 16),
                             int(Qt.AlignmentFlag.AlignCenter), str(label))
        painter.restore()

    # ------------------------------------------------------------ 肤色参考
    #: 肤色区填充（暖橙，低 alpha 不压住密度）
    #: 浅灰底上扇形 alpha 略降（不盖住密度）
    SKIN_FILL = QColor(255, 170, 96, 34)
    SKIN_EDGE = QColor(255, 150, 70, 150)
    #: 浅灰底上的肤色标记用**深橙**（浅橙会看不见）
    SKIN_MARK = QColor(214, 118, 30, 245)

    def _paint_skin_zone(self, painter, cx, cy, r_max) -> None:
        """`zone_hue_deg ± zone_half_deg` 的环形扇形（内半径到满量程）。

        ⚠ Qt 的 `arcTo`：0° 在 3 点、**正角度 = 逆时针（视觉向上）**
          ⇒ Lab 色相可**直接**当起始角，不要翻符号（翻过就线和面反向）。
        """
        skin = self._skin
        if not skin:
            return
        try:
            from ..edit.scopes import SKIN_R_MIN_FRAC

            hue = float(skin["zone_hue_deg"])
            half = float(skin["zone_half_deg"])
        except Exception:  # noqa: BLE001
            return
        # ⚠ 统计口径的 chroma_frac 是 C*/100（0..1，**不乘 zoom**）；
        #   显示时要把"真实 C* 对应的半径"换算到当前放大档：
        #   真实色度 c 显示在 c*zoom 处 ⇒ 外圈 r_max 对应真实 c = 1/zoom。
        r_in = r_max * float(SKIN_R_MIN_FRAC)
        rect_outer = QRectF(cx - r_max, cy - r_max, r_max * 2, r_max * 2)
        rect_inner = QRectF(cx - r_in, cy - r_in, r_in * 2, r_in * 2)
        painter.save()
        outer = QPainterPath()
        outer.moveTo(cx, cy)
        outer.arcTo(rect_outer, hue - half, half * 2.0)
        outer.closeSubpath()
        inner = QPainterPath()
        inner.addEllipse(QPointF(cx, cy), r_in, r_in)
        ring = outer.subtracted(inner)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(self.SKIN_FILL)
        painter.drawPath(ring)
        painter.setPen(QPen(self.SKIN_EDGE, 1))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        for edge in (hue - half, hue + half):
            rad = math.radians(edge)
            painter.drawLine(
                QPointF(cx + math.cos(rad) * r_in, cy - math.sin(rad) * r_in),
                QPointF(cx + math.cos(rad) * r_max, cy - math.sin(rad) * r_max))
        painter.restore()

    def _paint_skin_marker(self, painter, cx, cy, r_max, _r) -> None:
        """肤色虚线 + 指示点 + 半径引线 + 小字占比。"""
        skin = self._skin
        if not skin:
            return
        try:
            zone_hue = float(skin["zone_hue_deg"])
            hue = float(skin.get("hue_deg") or zone_hue)
            frac = float(skin.get("chroma_frac") or 0.0)
            share = float(skin.get("share") or 0.0)
        except Exception:  # noqa: BLE001
            return
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rad = math.radians(zone_hue)
        end = QPointF(cx + math.cos(rad) * r_max, cy - math.sin(rad) * r_max)
        pen = QPen(self.SKIN_MARK, 1.3, Qt.PenStyle.DashLine)
        pen.setDashPattern([4.0, 3.0])
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawLine(QPointF(cx, cy), end)

        a_rad = math.radians(hue)
        # ⚠ frac 是真实 C*/100（统计口径，**不含 zoom**）⇒ 显示半径要乘 zoom，
        #   超过外圈就夹住（示波器语义：超出量程）。
        pr = max(2.0, r_max * min(1.0, float(frac) * self._zoom))
        px = cx + math.cos(a_rad) * pr
        py = cy - math.sin(a_rad) * pr
        painter.setPen(QPen(self.GRID, 0.9))
        painter.drawLine(QPointF(cx, cy), QPointF(px, py))
        painter.setPen(QPen(QColor(120, 60, 10, 220), 1.0))
        painter.setBrush(QColor(255, 255, 255, 245))
        painter.drawEllipse(QPointF(px, py), 3.2, 3.2)
        painter.setBrush(self.SKIN_MARK)
        painter.drawEllipse(QPointF(px, py), 1.6, 1.6)

        font = painter.font()
        font.setPixelSize(9)
        painter.setFont(font)
        # ⚠ 浅灰底上用**深褐**（原浅橙在浅底上几乎看不见）。
        # ⚠ 位置也从"圆心中下方"改到**右上 45° 之外的右下空档**：原来和
        #   左下那排刻度挤在一起（截图里叠成"肤色 2%12.5"）。
        painter.setPen(QColor(150, 80, 20, 240))
        # ⚠⚠ "肤色 x%" 已经移到**卡片底部**（`_paint_footer`）—— 画在圆内四个方向
        #   都会和圆点/扇形/密度打架（用户三次截图否决）。
        painter.restore()

    def _paint_skin_person(self, painter, cx, cy, r_max) -> None:
        """色环上肤色方向的**人形线框**（头=圆、肩=弧，纯矢量几笔）。"""
        import math as _m

        skin = self._skin
        if not skin:
            return
        try:
            hue = float(skin["zone_hue_deg"])
        except Exception:  # noqa: BLE001
            return
        rad = _m.radians(hue)
        # 放在色环外侧一点
        dist = r_max + self.RING_W + 9.0
        px = cx + _m.cos(rad) * dist
        py = cy - _m.sin(rad) * dist
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        pen = QPen(self.SKIN_MARK, 1.3)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        # 头：小圆（相对图标中心偏上）
        painter.drawEllipse(QPointF(px, py - 3.2), 2.4, 2.4)
        # 肩：一段向下开口的弧
        path = QPainterPath()
        path.moveTo(px - 4.2, py + 4.6)
        path.quadTo(px, py + 0.2, px + 4.2, py + 4.6)
        painter.drawPath(path)
        painter.restore()


class PointCurveEditor(QWidget):
    """点曲线编辑器（自绘）：网格 + 对角线参考 + 4 个角手柄 + 可拖动控制点。

    task-7 要求的行为：
      · **拖动**已有控制点改 y（x 不能越过相邻点；两个端点 x 固定 0 / 255）；
      · 空白处**双击**加点（y 取当前曲线在该 x 的值）；
      · 点中控制点**右键**删点（至少保留 2 个）；
      · 画布坐标 ↔ 曲线坐标（0..255）用 `_to_curve` / `_to_widget` 互转。

    ⚠⚠ **不持有曲线的权威副本**：`points()` 返回的就是外部传进来的那份数据；
      每次 `paintEvent` 都用 `self._points`（由 `set_points` 从 `_params` 灌入）。
      真源永远是 `RawPage._params.curve_points`，本类只是视图 + 输入。
    ⚠ 拖动时节流：`sig` 只按 `THROTTLE_MS` 发，避免每像素重渲（45 ms 默认）。
      节流用"记最新值 + 单次定时器"，**松手时一定补发最后一帧**，否则
      快速拖完松手可能丢掉最后一点位置。
    """

    pointsChanged = pyqtSignal(object)      # list[[x,y]] 或 None
    selectionChanged = pyqtSignal()

    #: 拖动重渲节流（task-7：30–60 ms 之间）
    THROTTLE_MS = 45
    #: 控制点半径（逻辑 px）
    DOT_R = 4.5
    #: 命中选中点的半径（比 DOT_R 大，好点中）
    HIT_R = 10.0
    #: 画布四周内边距（给手柄留位置）
    PAD = 10

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("pointCurveEditor")
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        # 唯一可见状态：点列表 + 选中下标（都不是"真源"，只是视图状态）
        self._points: list[list[int]] = []
        self._sel = -1
        self._drag_index = -1
        #: 参考线形态：False = 对角线（恒等），True = **水平中线**（y=128 恒等）
        #: 由 `RawPage` 按曲线类型设置，见 `_curve_neutral_is_center`。
        self._neutral_center = False
        #: 示波器统计（背景直方图用）；`None` = 无数据
        self._scope = None
        self._pending: list[list[int]] | None = None
        self._throttle = QTimer(self)
        self._throttle.setSingleShot(True)
        self._throttle.setInterval(self.THROTTLE_MS)
        self._throttle.timeout.connect(self._flush)

    # ------------------------------------------------------------------ 数据
    def set_points(self, points) -> None:
        """从 `_params.curve_points` 灌入（`None` = 恒等）。**不发信号**。"""
        self._points = [] if not points else [[int(p[0]), int(p[1])] for p in points]
        if self._sel >= len(self._points):
            self._sel = -1
        self.update()

    def points(self) -> list[list[int]] | None:
        """当前点列表（空 = None，表示恒等）。"""
        return [list(p) for p in self._points] if self._points else None

    def selected(self) -> int:
        return self._sel

    def set_scope(self, scope) -> None:
        """灌入示波器统计（曲线页背景直方图用）。

        ⚠ 背景直方图**跟着曲线类型换**（`CURVE_HIST_KEY`）：LTL/LTS/LTC → 亮度、
          STS → 饱和度、CTC/CTS → 局部对比度。数据换了必须重画。
        """
        self._scope = scope
        self.update()

    def set_neutral_center(self, center: bool) -> None:
        """设置参考线形态（对角线 / 水平中线）。"""
        self._neutral_center = bool(center)
        self.update()

    def set_selected(self, index: int) -> None:
        self._sel = int(index) if 0 <= int(index) < len(self._points) else -1
        self.update()

    # ------------------------------------------------------------ 坐标换算
    def _plot_rect(self) -> QRect:
        return self.rect().adjusted(self.PAD, self.PAD, -self.PAD, -self.PAD)

    def _to_curve(self, pos) -> tuple[int, int]:
        """控件坐标 → 曲线坐标（0..255，y 向上为正）。"""
        r = self._plot_rect()
        w = max(1, r.width() - 1)
        h = max(1, r.height() - 1)
        x = int(round((pos.x() - r.left()) / w * 255.0))
        y = int(round((r.bottom() - pos.y()) / h * 255.0))
        return max(0, min(255, x)), max(0, min(255, y))

    def _to_widget(self, x: float, y: float) -> QPointF:
        r = self._plot_rect()
        w = max(1, r.width() - 1)
        h = max(1, r.height() - 1)
        return QPointF(r.left() + x / 255.0 * w, r.bottom() - y / 255.0 * h)

    def _sample_curve_path(self, pts) -> QPainterPath:
        """把控制点画成**平滑**路径 —— 与管线用**同一个** `monotone_cubic_eval`。

        ⚠⚠ 为什么必须调管线的函数而不是自己插值：用户要的是"过渡平滑、不易断层"，
          而渲染侧用的就是 PCHIP 单调三次。如果界面画折线/别的插值，
          用户看到的曲线形状就和实际出图不一致 —— **所见非所得**。
        """
        from ..edit.pipeline import monotone_cubic_eval

        try:
            xs = np.asarray([float(p[0]) for p in pts], dtype=np.float64)
            ys = np.asarray([float(p[1]) for p in pts], dtype=np.float64)
            # 采样密度：横向每 1.5 逻辑 px 一个点，足够贴合视觉曲线
            r = self._plot_rect()
            n = max(64, min(512, int(max(1, r.width()) / 1.5)))
            qx = np.linspace(xs[0], xs[-1], n)
            qy = monotone_cubic_eval(xs, ys, qx)
            path = QPainterPath(self._to_widget(float(qx[0]), float(qy[0])))
            for x, y in zip(qx[1:], qy[1:]):
                path.lineTo(self._to_widget(float(x), float(y)))
            return path
        except Exception:  # noqa: BLE001 —— 画不出平滑线也别让整页崩
            path = QPainterPath(self._to_widget(pts[0][0], pts[0][1]))
            for x, y in pts[1:]:
                path.lineTo(self._to_widget(x, y))
            return path

    def _hit(self, pos) -> int:
        """命中哪个控制点（-1 = 没命中）。"""
        best, best_d = -1, self.HIT_R
        for i, (px, py) in enumerate(self._points):
            p = self._to_widget(px, py)
            d = ((p.x() - pos.x()) ** 2 + (p.y() - pos.y()) ** 2) ** 0.5
            if d <= best_d:
                best, best_d = i, d
        return best

    def _curve_y_at(self, x: int) -> int:
        """当前曲线在 `x` 处的值（**单调三次**，与渲染/绘制同一套公式）。

        ⚠ 恒等时**不是** `return x`：中线型（LTS/LTC/CTS）的恒等是 `y=128`，
          返回 x 会让双击加的第一个点落在对角线上 —— 见 `mouseDoubleClickEvent`
          里那段 ⚠⚠（那会让 x=0 处增益变 0、把平坦区饱和度清零）。
        """
        pts = self._points
        if not pts:
            return 128 if self._neutral_center else x
        if x <= pts[0][0]:
            return pts[0][1]
        if x >= pts[-1][0]:
            return pts[-1][1]
        for i in range(len(pts) - 1):
            x0, y0 = pts[i]
            x1, y1 = pts[i + 1]
            if x0 <= x <= x1:
                if x1 == x0:
                    return y0
                t = (x - x0) / (x1 - x0)
                return int(round(y0 + t * (y1 - y0)))
        return x

    # ------------------------------------------------------------------ 绘制
    def paintEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        text = QColor(theme_text_color())
        r = self._plot_rect()

        # ⓪ **背景直方图**（先画，垫在所有东西下面）
        #   ⚠ 数据 = `CURVE_HIST_KEY[当前类型]` 对应的那张（亮度/饱和度/局部对比度）；
        #     这是"每种曲线显示对应合适的背景直方图"（用户 2026-10-18）。
        #   ⚠ 顺序不能变：直方图 → 网格 → 参考线 → 曲线 → 控制点。
        #     反过来会让直方图盖住网格和曲线，读不出来。
        self._paint_histogram(painter, text, r)

        # ① 网格（4×4）
        grid = QColor(text)
        grid.setAlpha(36)
        painter.setPen(QPen(grid, 1))
        for i in range(1, 4):
            gx = r.left() + r.width() * i / 4.0
            gy = r.top() + r.height() * i / 4.0
            painter.drawLine(QPointF(gx, r.top()), QPointF(gx, r.bottom()))
            painter.drawLine(QPointF(r.left(), gy), QPointF(r.right(), gy))

        # ② 恒等参考线：对角线型画对角线，中线型画**水平中线**
        #   ⚠ 这是"看起来对不对"的关键 —— CTS 若画成对角线，用户会以为没生效。
        ref = QColor(text)
        ref.setAlpha(70 if self._neutral_center else 56)
        pen = QPen(ref, 1, Qt.PenStyle.DashLine)
        painter.setPen(pen)
        if self._neutral_center:
            painter.drawLine(self._to_widget(0, 128), self._to_widget(255, 128))
        else:
            painter.drawLine(self._to_widget(0, 0), self._to_widget(255, 255))

        # ③ 曲线本体 —— **用与管线同一套单调三次**采样，保证"界面画的 == 渲染用的"
        #   ⚠ 用户明确要求"过渡平滑，不易断层"，不能画折线；而如果界面画折线、
        #     渲染用三次，就是典型的"所见非所得"（用户会以为程序画错了）。
        accent = QColor(ACCENT)
        if self._points:
            pts = self._points
        elif self._neutral_center:
            pts = [[0, 128], [255, 128]]      # 中线型恒等 = 一条水平线
        else:
            pts = [[0, 0], [255, 255]]        # 对角线型恒等
        path = self._sample_curve_path(pts)
        painter.setPen(QPen(accent, 2))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawPath(path)

        # ④ 控制点（选中的画大一圈 + 实心）
        for i, (x, y) in enumerate(self._points):
            p = self._to_widget(x, y)
            is_sel = (i == self._sel)
            painter.setPen(QPen(accent, 1.5))
            painter.setBrush(accent if is_sel else QColor(255, 255, 255, 235))
            rr = self.DOT_R + (1.5 if is_sel else 0.0)
            painter.drawEllipse(p, rr, rr)

        # ⑤ 角手柄（四个角的方形小标记，暗示端点可拖）
        handle = QColor(text)
        handle.setAlpha(70)
        painter.setPen(QPen(handle, 1))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        for cx, cy in ((0, 0), (0, 255), (255, 0), (255, 255)):
            p = self._to_widget(cx, cy)
            painter.drawRect(QRectF(p.x() - 3, p.y() - 3, 6, 6))
        painter.end()

    def _hist_key(self) -> str:
        """当前类型对应的直方图键 —— 由 `RawPage` 写入 `_hist_key_cache`。"""
        return getattr(self, "_hist_key_cache", "luma")

    def set_hist_key(self, key: str) -> None:
        """曲线类型切换时由 `RawPage` 调用：换背景直方图数据源并重画。"""
        self._hist_key_cache = key
        self.update()

    def _paint_histogram(self, painter: QPainter, text: QColor, r) -> None:
        """在绘图区画半透明背景直方图（数据来自 `acb.edit.scopes`）。

        ⚠ **不在 paintEvent 里算统计** —— 这里只读 `self._scope` 里已经算好的数组。
        """
        scope = self._scope
        if not scope:
            return
        hist = scope.get(self._hist_key())
        if hist is None or not len(hist):
            return
        h = np.asarray(hist, dtype=np.float64)
        # 1-2-1 平滑（与 `ScopeHistogram` 同一处理，避免毛刺）
        if h.size >= 3:
            sm = h.copy()
            sm[1:-1] = (h[:-2] + 2.0 * h[1:-1] + h[2:]) / 4.0
            h = sm
        nz = h[h > 0]
        peak = float(np.sqrt(nz.max())) if nz.size else 0.0
        if peak <= 0:
            return
        path = QPainterPath()
        path.moveTo(r.left(), r.bottom())
        for i in range(256):
            x = r.left() + r.width() * i / 255.0
            y = r.bottom() - r.height() * 0.62 * (float(np.sqrt(h[i])) / peak)
            path.lineTo(x, y)
        path.lineTo(r.right(), r.bottom())
        path.closeSubpath()
        fill = QColor(text)
        fill.setAlpha(28)
        painter.save()
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(fill)
        painter.drawPath(path)
        painter.restore()

    # ------------------------------------------------------------------ 交互
    def _emit(self, points) -> None:
        self.pointsChanged.emit(points)
        self.selectionChanged.emit()

    def _flush(self) -> None:
        """节流定时器到点：把最新值发出去。"""
        if self._pending is None:
            return
        pending = self._pending
        self._pending = None
        self._emit(pending)

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if not self.hasFocus():
            self.setFocus(Qt.FocusReason.MouseFocusReason)
        pos = event.position()
        idx = self._hit(pos)
        if event.button() == Qt.MouseButton.RightButton:
            # 右键删点（至少保留 2 个）
            if idx >= 0 and len(self._points) > 2:
                new = [[int(p[0]), int(p[1])] for p in self._points]
                del new[idx]
                self._points = new
                self._sel = -1
                self.update()
                self._emit(self.points())
            event.accept()
            return
        if event.button() == Qt.MouseButton.LeftButton:
            if idx >= 0:
                self._sel = idx
                self._drag_index = idx
                self.selectionChanged.emit()
                self.update()
            else:
                self._sel = -1
                self.selectionChanged.emit()
                self.update()
            event.accept()

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        """空白处双击 = 加点（y 取当前曲线在该 x 的值）。"""
        if event.button() != Qt.MouseButton.LeftButton:
            return
        pos = event.position()
        if self._hit(pos) >= 0:
            return                      # 双击已有点 = 不做事（避免误加）
        x, _y = self._to_curve(pos)
        # 端点已存在时不给在端点加（x 必须严格升序、且已占位）
        existing = {int(p[0]) for p in self._points}
        if x in existing or not (0 < x < 255):
            event.accept()
            return
        y = self._curve_y_at(x)
        new = [[int(p[0]), int(p[1])] for p in self._points]
        # 恒等态双击：先放两个端点作为基础，再插入新点。
        # ⚠⚠ 端点必须按**该曲线的中性线**给：
        #   对角线型（LTL/STS/CTC）= [[0,0],[255,255]]；
        #   中线型（LTS/LTC/CTS）  = [[0,128],[255,128]]。
        #   早先这里写死成对角线，于是在 CTS 上双击一次就得到
        #   `[[0,0],[128,~128],[255,255]]` —— 管线把中线型的 y 当**倍率**（y/128），
        #   等于 x=0 处增益 0（平坦区饱和度被清零）、x=255 处增益 2（过饱和）。
        #   典型的"所见非所得"，且用户完全不知道为什么。
        if not new:
            new = ([[0, 128], [255, 128]] if self._neutral_center
                   else [[0, 0], [255, 255]])
        new.append([x, y])
        new.sort(key=lambda p: p[0])
        self._points = new
        self._sel = next(i for i, p in enumerate(new) if p[0] == x)
        self.update()
        self._emit(self.points())
        event.accept()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if self._drag_index < 0 or self._drag_index >= len(self._points):
            return
        pos = event.position()
        _x, y = self._to_curve(pos)
        i = self._drag_index
        new = [[int(p[0]), int(p[1])] for p in self._points]
        new[i][1] = y
        # x 只在中间点上可动，且不得越过相邻点（保持**严格升序**）
        if 0 < i < len(new) - 1:
            x = self._to_curve(pos)[0]
            lo = new[i - 1][0] + 1
            hi = new[i + 1][0] - 1
            if lo <= hi:
                new[i][0] = max(lo, min(hi, x))
        self._points = new
        self.update()
        # 节流：只记最新值，由定时器统一发（松手时 flush 保证不丢最后一帧）
        self._pending = self.points()
        if not self._throttle.isActive():
            self._throttle.start()
        event.accept()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if self._drag_index >= 0:
            self._drag_index = -1
            # 松手必发最后一帧（节流可能还在等）
            self._throttle.stop()
            self._flush()
            event.accept()


class RawPage(QWidget):
    """RAW 编辑页骨架：预览画布 + 参数面板 + 页签胶囊 + 顶部动作条。

    对外接口（后续接逻辑用）：
      · `tab_stack`：7 个页签的 `QStackedWidget`，每页是一个空 `QWidget`，
        页内布局 `page.layout()` 可直接加控件；
      · `sig_hint(str)`：骨架里的按钮被点时发出——主窗口接过去显示在状态栏，
        **不让按钮看起来像坏的**（功能尚未接）。
    """
    #: 示波器统计更新（直方图/矢量图卡片据此重绘）。
    sig_scopes_changed = pyqtSignal()

    sig_hint = pyqtSignal(str)
    # 全屏预览开关的变化（主窗口据此隐藏窗口右上角的三块观察面板浮层，
    # 否则全屏预览时它们会盖住预览和动作条 —— 用户 2026-10-18 指出）。
    sig_full_preview = pyqtSignal(bool)

    # --- 照片条尺寸（用户 2026-10-17 设计：预览卡片下方"可出可缩"的缩略图栏）---
    # 高度 = 内容逐项相加（**每一项都要算，漏一项就会出现"底部被切掉"**）：
    #   卡片正文内边距 6+8 + 间距 6 + **标题行 34**（实测：24 的按钮 + 行内上下呼吸位）
    #   + 滚动区 = 缩略图 54 + 横向滚动条 **10**（见 `STRIP_SCROLLBAR_H`）
    #   ⇒ 6+8+6+34+(54+10) = **118**。
    # ⚠ 历史（两次都栽在"漏算一项"，记下来别重犯）：
    #   ① 最初只算 head + 54 ≈ 98 就取 100，**漏掉横向滚动条** ⇒ 视口只有 42，
    #      缩略图底部被切（用户报"照片条显示不完整"）；
    #   ② 改成 116 时把标题行估成 24、滚动条估成 14（两个都估错，恰好抵消成 114+2），
    #      实测**仍差 2px**（视口 52 < 54）—— 因为标题行真实高度是 **34**。
    #   ⇒ 现在 118，实测视口 **54**（正好等于缩略图高）。
    #   断言见 `gui_smoke_test`：`viewport().height() >= STRIP_THUMB_H`。
    #   收起时只留标题行：正文 6+8 + 标题行 34 + 描边 2 = 50。
    STRIP_HEIGHT = 118
    STRIP_COLLAPSED_HEIGHT = 50
    # 横向滚动条高度 —— **实测 10**（全局 QSS `QScrollBar:horizontal { height: 10px }`，
    # 见 `widgets.py:4450`）。算进 `STRIP_HEIGHT`；改那个 QSS 就要同步改这里。
    STRIP_SCROLLBAR_H = 10

    # 页签字号按**右栏宽度**分档（用户 2026-10-18：“全屏状态下字体可读性太低了”）：
    #   右栏 ≥ 620px（窗口 ≈ 1600 起）→ 15px；≥ 900px → 16px；否则 13px。
    # ⚠ 13px 是 1280 窗口下英文 7 个页签刚好放得下的值（合计 464px / 可用 491px），
    #   所以**不能**在所有宽度上都用大字；变宽后英文自然放得下大字号。
    TAB_FONT_STEPS: tuple[tuple[int, int], ...] = ((900, 16), (620, 15), (0, 13))

    # ⚠ `ENABLE_FITTED_LOOK` **只控制观感层（12 扇区色相）**；影调曲线不受它影响
    #   （2026-10-18 修正：之前曲线估计也写在这个 if 里，一关就等于**整条相机匹配全丢**，
    #    应用实际渲染的是裸 sRGB 编码 —— 与 `tools/eval_tone.py` 测的完全不是一张图）。
    # 2026-10-18 数据变更：色彩空间 bug 修好、影调滚降修好之后**重测**，结论反转 ——
    #   色相层单独使用显著改善（18 张：dE76 10.23→9.21、dhue +1.0°→+0.1°、
    #   clip 2.16→1.74、mean 1.64→1.23）。
    # ⚠ **不要和饱和度层（`estimate_color_layer`）同时开**：两层都在同一条基线上拟合，
    #   叠加会重复校正（实测 dE76 反而 9.21→11.57）。色相层本身已含逐扇区饱和度增益。
    ENABLE_FITTED_LOOK = True

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("rawPage")
        # 全屏预览：右栏整体收起，预览吃满整页（用户 2026-10-17 批准）。
        self._full_preview = False
        # 照片条：默认展开（用户设计里它是常驻的一条）。
        self._strip_collapsed = False
        # --- 照片条的真实缩略图（2026-10-18）---
        # `_strip_dir`：当前批次对应的文件夹（换文件夹才重建批次，同文件夹切图不重启）；
        # `_strip_paths`：该文件夹里扫到的 RAW 路径（顺序 = 显示顺序）；
        # `_strip_token`：latest-wins 判活（**只在换文件夹时递增**）；
        # `_strip_cells`：下标 → `StripThumb` 控件；
        # `_strip_images`：下标 → `QImage`（切回来时直接用，别重取）。
        self._strip_dir: str = ""
        self._strip_paths: list[str] = []
        self._strip_token = 0
        self._strip_cells: dict[int, StripThumb] = {}
        self._strip_images: dict[int, QImage] = {}
        self._strip_loader = None
        self._strip_current_index = -1
        # --- 当前打开的源文件路径（导出 / 保存要用）---
        # ⚠ 与 `_current_name`（只给画布显示）分开：导出需要**完整路径**。
        self._current_path: str = ""
        # --- 导出任务（与缩略图线程分开，各自一个 token）---
        self._export_job = None
        self._export_token = 0
        # --- 保存状态（2026-10-18 接通 XMP 保存）---
        # `_dirty`：打开之后有没有**未保存的改动**。取消时据此决定要不要确认。
        # 只由「用户改参数」置真、由「保存成功 / 打开新图 / 取消」置假。
        self._dirty = False
        # 上次保存写到哪（侧车 .xmp 或原文件本身），供提示与自检读取。
        self._last_save_target: Path | None = None
        # 「程序化设值」标记：读侧车 / 复位时设 True，避免把非用户改动算成 `_dirty`。
        self._applying_program = False
        # ==================== 参数唯一真源（task-6，2026-10-18）====================
        # `_params` 是 `acb.edit.params.EditParams`，**一张照片的全部参数**：
        #   面板参数 13 个（BASIC_FIELDS + EFFECT_FIELDS）+ 私有拟合层
        #   （knots / hue_layer / sat_gains / curve_points）+ as-shot 色温。
        #
        # ⚠⚠ 所有散落字段（`_exposure_ev` / `_tone_knots` / `_hue_layer` /
        #   `_sat_gains` / `_effect_*`）现在都是它的**镜像**（见下方 property 的定义），
        #   一律不要直接赋值 —— 那是旧结构，会与 `_params` 脱节。
        #   写参数只走 `_set_param()`（夹取 + 置脏 + 去抖渲染）。
        self._params = EditParams()
        # 「效果」页三项的旧镜像（外部脚本可能还在读；保留但不再独立存储）。
        # 右栏顶部留白：给窗口右上角的三块观察面板让位（主窗口用 `set_right_inset` 设）。
        self._right_inset = 0
        # 显影会话：`_linear` 是解码后的线性 sRGB（由后台线程填入），
        # `_load_token` 用来丢弃过期的解码结果（latest wins，见 `acb/edit/worker.py`）。
        self._linear = None
        self._load_token = 0
        self._loader = None
        # ============ 磁盘状态缓存（`acb/edit/state_cache.py`）============
        # 为什么要有它（2026-10-18 实测）：切回一张打开过的图，当前要重做
        #   解码 366–388 ms + 拟合 110–152 ms + LUT 拟合 167–197 ms + 渲染 780–809 ms
        #   ≈ **1.45–1.52 s**（接上 3D LUT 后还要加 0.76–2.94 s）。
        # 命中规则见 `PreviewCache` 的模块注释（键 = 绝对路径 + mtime_ns + size）。
        # ⚠ 写盘一律走**守护线程**：QThread 在退出时还在跑会 abort（0xC0000409 老坑），
        #   而守护线程随进程退出被回收，主线程永不等待。
        self._cache = PreviewCache()
        # 当前这张图的缓存键（`entry_key` 的 digest）与 (mtime_ns, size)；空 = 还没记下。
        self._cache_key = ""
        self._cache_stamp: tuple[int, int] = (0, 0)
        # 正在写盘的守护线程（只用来查 `is_alive()`，**从不 join**）+ 串行队列。
        self._cache_writer = None
        self._cache_jobs: list = []
        self._cache_lock = threading.Lock()
        # as-shot 色温的会话内缓存：exiftool 每次要 spawn 一个 Perl 进程（实测 302 ms），
        # 而同一文件的拍摄色温不会变 ⇒ 切回同一张图时不该再付这 300 ms。
        # 键 = `entry_key()` 的 digest（已含 mtime/size ⇒ 文件变了自动失效）。
        self._as_shot_cache: dict[str, float | None] = {}
        # LUT 是**后到的**：`update_fits` 要等写盘线程把条目落稳，否则会被
        # `store()` 的"临时目录改名"覆盖掉（见 `_queue_cache_lut`）。
        self._pending_lut: tuple[str, np.ndarray] | None = None
        self._pending_lut_timer = QTimer(self)
        self._pending_lut_timer.setSingleShot(True)
        self._pending_lut_timer.setInterval(150)
        self._pending_lut_timer.timeout.connect(self._flush_pending_lut)
        # 本次显影对应的缓存键（LUT 到货时用它写回**启动拟合那一张**的条目）
        self._look_key = ""
        # 3D LUT 观感层（相机匹配）的后台拟合：token 丢弃过期结果，worker 必须持引用
        # （Python 侧被 GC 掉而 QThread 还在跑 ⇒ "Destroyed while running" 崩溃）。
        self._look_token = 0
        self._look_job = None
        self._look_elapsed_ms = 0.0
        # 轮询后台 LUT 拟合（守护线程，见 `lookfit.LookFitJob`）
        self._look_timer = QTimer(self)
        self._look_timer.setInterval(100)
        self._look_timer.timeout.connect(self._poll_look_fit)
        # 上次显影失败的原因（空 = 没失败）。滑杆在没缓存时点不动，必须**说清为什么**，
        # 否则用户看到的就是"拖了没反应"（2026-10-18 用户报过）。
        self._linear_error = ""
        # 相机自己渲染的那份 JPEG（首帧）—— 它是**拟合基线影调的真值**，
        # 不随显示替换而改变，所以单独留一份引用。
        self._reference = None
        # 参考图自己的色彩空间：佳能可以把嵌入 JPEG 存成 Adobe RGB（实测 R5m2 就是）。
        # 当成 sRGB 用会让拟合朝"更艳"的方向跑偏（用户 2026-10-18 报的颜色离谱）。
        self._reference_space = "sRGB"
        # 色相层：12 个色相扇区的（色相旋转, 饱和度增益）；闸门不过时为 `None`。
        # 这是对"像相机"贡献最大的一层（实测留出 ΔE 可减半），但要在 Lab 里做，慢。
        self._hue_layer = None
        # 颜色层是"停手后再叠"的：它每帧要 ~125 ms（颜色层是逐像素的保亮度运算，
        # numpy 在 840 万个数上就是这么多），拖动时叠上去会明显卡顿。
        # 做法：拖动期间只渲染影调（~19 ms，跟手），停手 160 ms 后再补上颜色层。
        # 用户看到的是"松手后画面颜色更准一点"，而不是"拖不动"。
        self._color_timer = QTimer(self)
        self._color_timer.setSingleShot(True)
        self._color_timer.setInterval(160)
        self._color_timer.timeout.connect(lambda: self._render_linear(with_color=True))

        # ---- 示波器统计（task-8）：直方图 / 矢量图 / 曲线背景 ----
        # ⚠⚠ `compute_scopes` 约 **130 ms**（2048×1367）：**绝不能**在 paintEvent 里算，
        #   也不能每次滑杆移动都算。挂在"补色那一帧"之后再延迟 150 ms 算一次：
        #   拖动期间完全不碰，停手后用户几乎察觉不到。
        self._scopes: dict | None = None
        self._scope_timer = QTimer(self)
        self._scope_timer.setSingleShot(True)
        self._scope_timer.setInterval(150)
        self._scope_timer.timeout.connect(self._refresh_scopes)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(16)

        body = QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(16)
        root.addLayout(body, 1)

        body.addLayout(self._build_left_column(), LEFT_COLUMN_STRETCH)
        # ⚠ 右栏必须是**独立 QWidget**（不是 addLayout）—— 全屏预览要把它整体
        #   `setVisible(False)`，布局项（QLayout）没有可见性可言。
        self._right_column = self._build_right_column()
        body.addWidget(self._right_column, RIGHT_COLUMN_STRETCH)

        # 页签字号随窗口宽度分档（见 `TAB_FONT_STEPS`）。
        self._tab_font_px = 0
        self._sync_tab_font()

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        super().resizeEvent(event)
        self._sync_tab_font()

    def _sync_tab_font(self) -> None:
        """按右栏当前宽度给 7 个页签挑字号（窗口越大字越大）。

        ⚠ 用 `self.width()` 估算右栏宽（而不是读 `_right_column.width()`）：
          全屏预览时右栏被隐藏，宽度会是 0/旧值，字号就会错误地缩回去。
        ⚠ 字号只能走**内联样式**：全局 QSS 的 `QWidget { font-size: 13px }`
          优先级高于 `setFont()`，设了也不生效。
        """
        page_width = max(0, self.width())
        right_est = int((page_width - 16) * RIGHT_COLUMN_STRETCH
                        / (LEFT_COLUMN_STRETCH + RIGHT_COLUMN_STRETCH))
        size = 13
        for limit, candidate in self.TAB_FONT_STEPS:
            if right_est >= limit:
                size = candidate
                break
        if size == self._tab_font_px:
            return
        self._tab_font_px = size
        for tab in self._tab_buttons.buttons():
            tab.setStyleSheet(f"padding: 5px 5px; font-size: {size}px;")
        # 胶囊高度跟着字号走（13 → 38、15 → 40、16 → 41）。
        self.tab_group.setFixedHeight(size + 25)

    # ------------------------------------------------------------------ 左栏
    def _build_left_column(self) -> QVBoxLayout:
        """左栏：顶部动作条 + 预览卡片。"""
        column = QVBoxLayout()
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(12)

        # --- 顶部动作条（草图里的蓝色按钮）---
        # 添加/导入在左；取消/完成/导出在右（见模块头「为什么这样放」）。
        actions = QHBoxLayout()
        actions.setContentsMargins(0, 0, 0, 0)
        actions.setSpacing(8)
        self.btn_add_raw = GlassButton(T("添加RAW"))
        self.btn_add_raw.setObjectName("primary")
        self.btn_add_raw.setToolTip(T("打开一张 RAW 开始编辑"))
        self.btn_import_jpg = GlassButton(T("导入JPG"))
        self.btn_import_jpg.setToolTip(T("把 JPG/PNG 作为参考图导入"))
        actions.addWidget(self.btn_add_raw)
        actions.addWidget(self.btn_import_jpg)
        actions.addStretch(1)
        # 全屏预览开关（2026-10-17 用户批准）：纯图标 34×34，右栏收起/展开。
        # 放在动作条而不是导轨：导轨是"视图工具"（放大/缩小/平移），这个开关
        # 属于"整个页面怎么摆"，和取消/完成/导出是同一类。
        self.btn_full_preview = GlassButton("")
        self.btn_full_preview.setFixedSize(34, 34)
        self.btn_full_preview.setToolTip(T("全屏预览（收起右侧面板）"))
        self.btn_full_preview.clicked.connect(self._toggle_full_preview)
        actions.addWidget(self.btn_full_preview)
        # 三个收尾动作（用户 2026-10-18 明确语义）：
        #   · 取消 = **丢弃修改并退出**（不保存）
        #   · 保存 = **保存修改并退出**
        #   · 导出 = 弹出**二级窗口**挑格式/色彩空间/画质/路径
        # ⚠ 「保存」以前叫「完成」；用户改叫「保存」是因为它的语义就是保存并退出。
        self.btn_cancel = GlassButton(T("取消"))
        self.btn_cancel.setToolTip(T("放弃本次修改并退出（不保存）"))
        self.btn_done = GlassButton(T("保存"))
        self.btn_done.setObjectName("primary")
        self.btn_done.setToolTip(T("保存本次修改并退出"))
        self.btn_export = GlassButton(T("导出"))
        self.btn_export.setToolTip(T("导出成片（JPG / 16 位 PNG）"))
        for btn in (self.btn_cancel, self.btn_done, self.btn_export):
            actions.addWidget(btn)
        column.addLayout(actions)

        # --- 预览卡片（图像画布）---
        self.preview_card = Card()
        self.preview_card.setMinimumHeight(240)

        # 空状态（两行提示）必须装在**独立 QWidget** 里才能整块收起：
        # 直接往 `preview_card.body` 塞 QLabel 再隐藏的话，布局里的 stretch
        # 会让"空状态"半死半活地占位，画布拿不到全部空间。
        self._empty_state = QWidget()
        empty_box = QVBoxLayout(self._empty_state)
        empty_box.setContentsMargins(0, 0, 0, 0)
        empty_box.setSpacing(6)
        empty_box.addStretch(1)
        self.lbl_preview_title = QLabel(T("尚未打开照片"))
        self.lbl_preview_title.setObjectName("cardTitle")
        self.lbl_preview_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_preview_hint = QLabel(T("添加 RAW 或导入 JPG 开始编辑"))
        self.lbl_preview_hint.setObjectName("hintLabel")
        self.lbl_preview_hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        # ⚠ 必须自动换行：`QLabel` 不换行时**最小宽度 = 整句宽度**，英文那句 550px
        #   会把预览卡片的最小宽度顶到 582 —— 再叠上信息卡片的 685，整个 R 页
        #   最小宽度 1292 > 1280 ⇒ 英文界面下窗口被强行撑大（2026-10-17 实测）。
        self.lbl_preview_hint.setWordWrap(True)
        empty_box.addWidget(self.lbl_preview_title)
        empty_box.addWidget(self.lbl_preview_hint)
        empty_box.addStretch(1)

        # 画布：真正显示图像的地方（`acb/edit/canvas.py`）。空状态时隐藏。
        self.canvas = ImageCanvas()
        self.canvas.setVisible(False)
        self._current_name = ""
        # 1:1 高分辨率叠加层（2026-10-18）：放大到 > `PRELOAD_ZOOM` 时，在画布上
        # 盖一层**全分辨率**渲染的块，替换掉"2048 预览放大"的糊图。
        # ⚠ 它是**独立子控件**、不参与画布布局，画布的缩放/平移逻辑一行不改
        #   （`canvas.py` 归主控维护）。几何靠 `canvas.image_rect_in_widget()`。
        self._highres = HighResOverlay(self.canvas, self.canvas)
        self._highres.sig_status.connect(self._on_highres_status)
        # 画布倍率变了 ⇒ 决定要不要开/关 1:1，以及请求哪几块。
        self.canvas.sig_view_changed.connect(self._on_canvas_zoom_changed)
        # ⚠⚠ **平移也要请求瓦片**（2026-10-18 P0）：原来只在缩放时同步几何，
        #   平移进未渲染区域就露出下面的 2048 预览 —— 用户截图里那条
        #   **水平直缝**就是块覆盖边界。
        self.canvas.sig_view_moved.connect(self._on_canvas_view_moved)

        self.preview_card.body.addWidget(self._empty_state, 1)
        self.preview_card.body.addWidget(self.canvas, 1)
        column.addWidget(self.preview_card, 1)

        # --- 照片条（多图预览/切换，可收起；用户 2026-10-17 设计）---
        self.strip_card = self._build_strip()
        column.addWidget(self.strip_card, 0)

        # 五个动作都接真逻辑（2026-10-18）；
        # 「取消 / 保存 / 导出」的语义见上面按钮处与各自的方法。
        self.btn_add_raw.clicked.connect(self._on_add_raw)
        self.btn_import_jpg.clicked.connect(self._on_import_reference)
        self.btn_cancel.clicked.connect(self._on_cancel_clicked)
        self.btn_done.clicked.connect(self._on_save_clicked)
        self.btn_export.clicked.connect(self._on_export_clicked)
        return column

    # ------------------------------------------------------------- 照片条
    def _build_strip(self) -> Card:
        """照片条：预览卡片**下方**的一条缩略图栏（用户设计稿，只做外观）。

        - 收起 / 展开：标题行右端的箭头按钮把缩略图区藏起来、卡片高度收到
          `STRIP_COLLAPSED_HEIGHT`（预览卡片随之变高）；
        - 缩略图区现在**是空的**（用户 2026-10-18：“照片条里不需要有那些预留的
          液态玻璃框”）——只留一个横向容器 `_strip_body_layout`，接图像加载后把
          真缩略图插进来；"点一张切一张"的逻辑同样等那时再做；
        - 放在左栏内部（不是浮层）：这样全屏预览时它跟着预览一起变宽。
        """
        card = Card()
        card.setFixedHeight(self.STRIP_HEIGHT)
        card.body.setContentsMargins(12, 6, 12, 8)
        card.body.setSpacing(6)

        head = QHBoxLayout()
        head.setContentsMargins(0, 0, 0, 0)
        head.setSpacing(8)
        self.lbl_strip_title = QLabel(T("照片条"))
        self.lbl_strip_title.setObjectName("hintLabel")
        self.lbl_strip_count = QLabel(T("尚未添加照片"))
        self.lbl_strip_count.setObjectName("hintLabel")
        head.addWidget(self.lbl_strip_title, 0)
        head.addWidget(self.lbl_strip_count, 0)
        head.addStretch(1)
        # 收起/展开箭头：用**扁平**图标按钮（`FlatIconButton`），直接贴在照片条的
        # 玻璃上 —— 用户 2026-10-18：“这里不需要液态UI了，直接把按钮放在下面那层
        # 液态玻璃上就行”（原来它自带一块玻璃，像玻璃上又贴了一块）。
        self.btn_strip_toggle = FlatIconButton("")
        self.btn_strip_toggle.setFixedSize(24, 24)
        self.btn_strip_toggle.setToolTip(T("收起照片条"))
        self.btn_strip_toggle.clicked.connect(self._toggle_strip)
        head.addWidget(self.btn_strip_toggle, 0)
        card.body.addLayout(head)

        # 缩略图区（2026-10-18 接入真实缩略图）：
        # 横向 `QScrollArea` 包一层——18 张缩略图一排放不下，必须有横向滚动，
        # 否则 `QHBoxLayout` 会把它们压扁到看不见。
        # ⚠ 这里**不放**任何占位玻璃框（用户 2026-10-18 明确不要）；没图时就是空的。
        # ⚠⚠ 透明度三件套（2026-10-18 用户报"照片条那块白底太丑"）：
        #   只写 `QScrollArea { background: transparent }` **不管用** —— 真正画出
        #   白底的是 `QScrollArea.viewport()`（它的子 QWidget），而这个选择器只命中
        #   控件本身。三处都要做，少一个都还是白的：
        #     ① QSS 选择器写全（含 viewport 那层 `QScrollArea > QWidget > QWidget`）；
        #     ② 内容容器 `_strip_body` 自身透明 + WA_TranslucentBackground；
        #     ③ viewport 关掉 `autoFillBackground`。
        self._strip_scroll = QScrollArea()
        self._strip_scroll.setWidgetResizable(True)
        self._strip_scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        self._strip_scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded
        )
        self._strip_scroll.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self._strip_scroll.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self._strip_scroll.setStyleSheet(
            "QScrollArea { background: transparent; border: none; }"
            # ⚠ viewport 是 `QScrollArea > QWidget`，而滚动内容又在它下面一层 ⇒
            #   这条 `> QWidget > QWidget` 才是 viewport/内容容器的背景。
            "QScrollArea > QWidget > QWidget { background: transparent; }"
        )
        self._strip_body = QWidget()
        self._strip_body.setStyleSheet("background: transparent;")
        self._strip_body.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self._strip_body.setAutoFillBackground(False)
        self._strip_body_layout = QHBoxLayout(self._strip_body)
        self._strip_body_layout.setContentsMargins(0, 0, 0, 0)
        self._strip_body_layout.setSpacing(8)
        self._strip_body_layout.addStretch(1)
        self._strip_scroll.setWidget(self._strip_body)
        # ③ viewport 自己也要关掉自动填充（它在 `setWidget` 之后才稳定存在，
        #    所以放在这里再做一次；QSS 那条与这一句是两条独立的保险）。
        vp = self._strip_scroll.viewport()
        vp.setAutoFillBackground(False)
        vp.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        card.body.addWidget(self._strip_scroll, 1)
        return card

    def _toggle_strip(self) -> None:
        self.set_strip_collapsed(not self._strip_collapsed)

    def set_strip_collapsed(self, collapsed: bool) -> None:
        """收起 = 只留标题行；展开 = 恢复 `STRIP_HEIGHT`。"""
        self._strip_collapsed = bool(collapsed)
        # 收起时藏滚动区（它才是真正占高度的那个），高度回到 `STRIP_COLLAPSED_HEIGHT`。
        self._strip_scroll.setVisible(not self._strip_collapsed)
        self.strip_card.setFixedHeight(
            self.STRIP_COLLAPSED_HEIGHT if self._strip_collapsed else self.STRIP_HEIGHT
        )
        self.btn_strip_toggle.setToolTip(
            T("展开照片条") if self._strip_collapsed else T("收起照片条")
        )
        self.apply_icons()

    def is_strip_collapsed(self) -> bool:
        return self._strip_collapsed

    # -------------------------------------------------- 照片条：真实缩略图
    # ⚠⚠ 数据源是「**本次会话已打开/已添加的图片列表**」，**不扫文件夹**
    #   （用户 2026-10-18：“有的文件夹里有几千张，一扫软件就炸了”）。
    #   曾经扫的是同目录（`iterdir` + 后缀过滤），对几千张的目录会：
    #   建几千个 `StripThumb` 控件 + 解几千张图 ⇒ 内存与布局都崩。
    #   现在列表由主窗口注入（`set_strip_sources()`），照片条只负责显示。
    RAW_SUFFIXES: tuple[str, ...] = (
        ".cr3", ".cr2", ".arw", ".nef", ".nrw", ".dng",
        ".raf", ".orf", ".rw2", ".rwl", ".pef", ".srw",
    )
    # 照片条最多显示多少张（超出只显示前 N + 「还有 M 张」）：
    # 每张约 67–90px 宽、一个控件，200 张已是 1.4 万像素的横向内容，
    # 再多对"预览/切换"也没有意义，反而是内存与布局负担。
    STRIP_MAX_VISIBLE = 200

    def set_strip_sources(self, paths: list[str | Path]) -> None:
        """由主窗口注入「已打开/已添加」的图片列表（照片条的唯一数据源）。

        主窗口在 `_add_sources()` / `_on_clear_files()` 之后调用这里。
        **去重**（按 resolve 后的小写路径）且**保序**（保持用户添加顺序）。
        """
        seen: set[str] = set()
        cleaned: list[str] = []
        for p in paths:
            try:
                key = str(Path(p).resolve()).lower()
            except OSError:
                key = str(p).lower()
            if key in seen:
                continue
            seen.add(key)
            cleaned.append(str(p))
        if cleaned == self._strip_paths:
            return                      # 没变化：不重建（避免每次添加都闪一下）
        self._strip_paths = cleaned
        self._strip_token += 1
        self._strip_images.clear()
        self._rebuild_strip_cells()
        if self._strip_current_index >= len(cleaned):
            self._strip_current_index = -1
        self._select_strip_index(self._strip_current_index)
        self._update_strip_count()
        self._start_strip_load()

    def _sync_strip(self, path: str) -> None:
        """打开 `path` 后刷新照片条：**只改选中态**，列表由主窗口注入。

        ⚠ 这里**不再扫任何目录**（见类上方的说明）。如果这张图还不在列表里
        （例如 `open_raw()` 被直接调用、没经过主窗口的添加流程），就把它
        **追加**进去 —— 保证"当前打开的这张一定在条上"。
        """
        target = str(Path(path).resolve()) if Path(path).exists() else str(path)
        if self._index_of(target) < 0:
            self.set_strip_sources(list(self._strip_paths) + [path])
        idx = self._index_of(target)
        if idx >= 0:
            self._strip_current_index = idx
            self._set_loader_current_index(idx)
        self._select_strip_index(self._strip_current_index)
        self._ensure_strip_thumb_visible(self._strip_current_index)
        self._update_strip_count()

    def _index_of(self, path: str) -> int:
        """`path` 在 `_strip_paths` 里的下标；找不到返回 -1。"""
        target = str(Path(path).resolve()) if Path(path).exists() else str(path)
        for i, p in enumerate(self._strip_paths):
            try:
                if str(Path(p).resolve()) == target:
                    return i
            except OSError:
                continue
        return -1

    def _rebuild_strip_cells(self) -> None:
        """清空缩略图区，按 `_strip_paths` 重建单元格（此时都还没有图）。

        ⚠ **上限保护**：只建前 `STRIP_MAX_VISIBLE` 个控件，超出的不建
        （但 `_strip_paths` 保留全集，计数照实报「还有 M 张」）。
        用户 2026-10-18：“有的文件夹里有几千张，一扫软件就炸了”。
        """
        for cell in self._strip_cells.values():
            self._strip_body_layout.removeWidget(cell)
            cell.setParent(None)
            cell.deleteLater()
        self._strip_cells.clear()
        # stretch 要留在最后：先摘掉，重建完再补。
        while self._strip_body_layout.count():
            item = self._strip_body_layout.takeAt(0)
            if item is None:
                break
        shown = self._strip_paths[: self.STRIP_MAX_VISIBLE]
        for i, p in enumerate(shown):
            cell = StripThumb(i, Path(p).name, self._strip_body)
            cell.mousePressEvent = (  # type: ignore[method-assign]
                lambda _ev, idx=i: self._on_strip_clicked(idx)
            )
            self._strip_body_layout.addWidget(cell, 0)
            self._strip_cells[i] = cell
            # 已经取过的图（切回来时）直接贴上，别再重取（lead 要求）。
            cached = self._strip_images.get(i)
            if cached is not None:
                cell.set_image(cached)
        # 超出上限：在末尾补一个**文字提示**（不是缩略图控件，不占图位）。
        overflow = len(self._strip_paths) - len(shown)
        if overflow > 0:
            self.lbl_strip_overflow = QLabel(T("还有 {0} 张未显示").format(overflow))
            self.lbl_strip_overflow.setObjectName("hintLabel")
            self._strip_body_layout.addWidget(self.lbl_strip_overflow, 0)
        self._strip_body_layout.addStretch(1)

    def _stop_strip_loader(self) -> None:
        """把在跑的缩略图线程**彻底收掉**（先断信号，再请求中断并同步 wait）。

        ⚠ 为什么崩溃、为什么这样修（2026-10-18 实测随机 0xC0000409）：
          线程每张图 24 ms；`set_strip_sources([])` 会把 `StripThumb` 控件全部
          `deleteLater()`，而旧线程仍在往那些**已析构的控件**发 `sig_thumb`
          ⇒ 访问冲突（无 traceback，随机）。
          **根治**的是第一步 `disconnect()`：信号一断，线程即使还在跑也碰不到控件；
          第二步 `requestInterruption() + wait()` 是**兜底**，保证线程尽快退出、
          不残留后台空转（也避免同一时刻两个 loader 同时跑）。
          实测等待代价（21 张、GUI 线程同步等）：刚开始解 **47 ms**、解到一半
          **17 ms**、已解完 **0.6 ms** —— 远低于"会让人觉得卡"的量级（200 ms）。
          上限 5000 ms 只防死锁，正常永远走不到。
        """
        loader = self._strip_loader
        self._strip_loader = None
        if loader is None:
            return
        # ① 先断信号 —— 这才是"已删控件被访问"的根因。
        for name in ("sig_thumb", "sig_finished"):
            try:
                getattr(loader, name).disconnect()
            except (RuntimeError, TypeError):
                pass                    # 已销毁 / 没连过：都无妨
        # ② 再让它退出（兜底）。
        try:
            if loader.isRunning():
                loader.requestInterruption()
                loader.wait(5000)
        except RuntimeError:
            pass                        # 已被 deleteLater 销毁：无事可做

    def _start_strip_load(self) -> None:
        """起一个后台批次解缩略图。列表变化时旧批次按 token 丢弃。"""
        # ⚠ 列表被清空也必须**先收掉旧线程**：否则旧线程还在往已经删掉的
        #   `StripThumb` 控件发 `sig_thumb`（`_on_strip_thumb` 里 `cell` 已析构）
        #   ⇒ 崩溃。这是 2026-10-18 那次随机 0xC0000409 的直接触发路径
        #   （测试里 `_on_clear_files()` 紧接着 `_on_add_files()`）。
        if not self._strip_paths:
            self._stop_strip_loader()
            return
        dpr = self.devicePixelRatioF() or 1.0
        long_edge = max(1, round(STRIP_THUMB_H * dpr))
        # ⚠⚠ 先**彻底收掉**旧线程，再起新的。两个坑叠在一起（2026-10-18 实测）：
        #   ① `deleteLater()` 之后 `self._strip_loader` 是**悬空引用**，再取属性就抛
        #      `RuntimeError: wrapped C/C++ object has been deleted`；
        #   ② 更严重的是**跨线程竞态**：旧线程还在 `run()` 里跑（每张 24 ms × N），
        #      新线程又起来，两个 `QThread` 同时对同一个 `QImage` 列表发信号；
        #      若此时列表被清空/重建，命中就是 **0xC0000409**（随机、无 traceback）。
        #   ⇒ 这里 `requestInterruption()` + `wait(5000)` **同步等它退出**。
        #     代价：切列表时最多等正在解的那一张（~50 ms）；实测整批也才 600 ms，
        #     而正确性远比这点延迟重要。退出时线程仍受 5 s 上限保护，不会卡死界面。
        self._stop_strip_loader()
        worker = ThumbnailLoader(
            self._strip_token,
            self._strip_paths[: self.STRIP_MAX_VISIBLE],
            long_edge,
            current_index=max(0, self._strip_current_index),
        )
        worker.sig_thumb.connect(self._on_strip_thumb)
        worker.sig_finished.connect(self._on_strip_finished)
        worker.finished.connect(worker.deleteLater)
        # ⚠ 必须持引用：Python 侧被 GC 掉而线程还在跑 ⇒ 直接崩。
        self._strip_loader = worker
        worker.start()

    def _on_strip_thumb(self, token: int, index: int, image) -> None:
        if token != self._strip_token:
            return                      # 过期批次：丢弃（不 terminate，见 worker.py）
        self._strip_images[index] = image
        cell = self._strip_cells.get(index)
        if cell is not None:
            cell.set_image(image)
        self._update_strip_count()

    def _on_strip_finished(self, token: int, done: int, total: int) -> None:
        if token != self._strip_token:
            return
        self._update_strip_count()
        self._ensure_strip_thumb_visible(self._strip_current_index)

    def _set_loader_current_index(self, index: int) -> None:
        """把"当前图"下标提给在跑的缩略图线程（**同一个列表内切图**用）。

        ⚠ 线程可能已经 `deleteLater()` 被销毁 ⇒ 必须捕获 `RuntimeError`，
          否则切图时偶发崩（`wrapped C/C++ object ... has been deleted`）。
        """
        loader = self._strip_loader
        if loader is None:
            return
        try:
            loader.set_current_index(index)
        except (RuntimeError, AttributeError):
            self._strip_loader = None

    def _select_strip_index(self, index: int) -> None:
        for i, cell in self._strip_cells.items():
            cell.set_selected(i == index)

    def _on_strip_clicked(self, index: int) -> None:
        """点一张缩略图 ⇒ 走**现有打开流程**，不另起一条路径。

        ⚠ 要按后缀分流：RAW 走 `open_raw`（嵌入 JPEG + 管线显影），
          普通图片走 `open_image`。用户 2026-10-18 要求 RAW 与 JPG 能混选导入，
          所以照片条里**两种都在**，一律 `open_raw` 的话点 JPG 会打不开。
        """
        if not (0 <= index < len(self._strip_paths)):
            return
        if index == self._strip_current_index:
            return                      # 点自己：不重开
        path = self._strip_paths[index]
        if Path(path).suffix.lower() in self.RAW_SUFFIXES:
            self.open_raw(path)
        else:
            self.open_image(path)

    def _ensure_strip_thumb_visible(self, index: int) -> None:
        """把选中那枚滚进可见区（18 张一排放不下）。"""
        cell = self._strip_cells.get(index)
        if cell is None or self._strip_collapsed:
            return
        try:
            self._strip_scroll.ensureWidgetVisible(cell, 24, 0)
        except (RuntimeError, AttributeError):
            pass

    def _update_strip_count(self) -> None:
        """标题行右边的计数：`12 / 18`（已就绪 / 总数）。"""
        total = len(self._strip_paths)
        if total <= 0:
            self.lbl_strip_count.setText(T("尚未添加照片"))
            return
        ready = sum(1 for c in self._strip_cells.values() if c.has_image())
        # 只统计**实际会显示**的那前 N 张（超出的不解图，见 `_rebuild_strip_cells`）。
        shown = min(total, self.STRIP_MAX_VISIBLE)
        if ready < shown:
            self.lbl_strip_count.setText(
                T("正在载入缩略图 {0}/{1}").format(ready, shown)
            )
        else:
            # 用户 2026-10-18 改语义：照片条显示的是「**已打开**的照片」，
            # 不是目录里的全部（不扫文件夹）。
            self.lbl_strip_count.setText(T("已打开 {0} 张").format(total))

    # 供自检读取（不碰真实像素值，只报结构）
    def strip_paths(self) -> list[str]:
        return list(self._strip_paths)

    def strip_thumb_count(self) -> int:
        return sum(1 for c in self._strip_cells.values() if c.has_image())

    def set_right_inset(self, px: int) -> None:
        """右栏顶部留白 = 窗口右上角三块观察面板的高度带（主窗口设定）。

        面板是**窗口浮层**（不在这页的布局里），但视觉上压在右栏上方 ⇒ 右栏内容
        必须从它下面开始，否则页签胶囊会被面板盖住。
        """
        self._right_inset = max(0, int(px))
        if getattr(self, "_right_column", None) is not None:
            m = self._right_column.layout().contentsMargins()
            self._right_column.layout().setContentsMargins(
                0, self._right_inset, m.right(), m.bottom()
            )

    # ------------------------------------------------------------------ 右栏
    def _build_right_column(self) -> QWidget:
        """右栏：页签胶囊 + 参数面板卡片（包成独立控件，便于全屏预览收起）。

        ⚠ 顶部三块观察面板（色彩矢量图/直方图/蒙版）**不在这一栏**：2026-10-18 用户
          要把它们“上部与菜单栏的上部对齐” ⇒ 已搬进菜单带那一行
          （`MainWindow._build_raw_panels()`），右栏因此整块让给了参数面板。
        """
        holder = QWidget()
        holder.setObjectName("rawRightColumn")
        column = QVBoxLayout(holder)
        # 顶部留白 = 给窗口右上角的三块观察面板让位（`set_right_inset` 设定；
        # 面板是窗口浮层、不在这栏里，但视觉上压在这栏的上方）。
        column.setContentsMargins(0, self._right_inset, 0, 0)
        column.setSpacing(12)

        # --- 页签胶囊（与「输出/训练模式」同一套：容器 + 会滑动的蓝色 pill）---
        self.tab_group = GlassSegGroup()
        self._tab_buttons = QButtonGroup(self)
        self._tab_buttons.setExclusive(True)
        tab_box = QHBoxLayout(self.tab_group)
        tab_box.setContentsMargins(2, 2, 2, 2)
        tab_box.setSpacing(2)

        self.tab_stack = QStackedWidget()
        for index, label in enumerate(RAW_TABS):
            tab = GlassSeg(T(label))
            tab.setCheckable(True)
            # 横向模式按钮的 QSS 是 `padding: 5px 14px`（那是给 2 个宽按钮的）；
            # 7 个页签要挤在 ~490px 的右栏里 ⇒ 收到 5px。
            # ⚠ 这两个数按**英文实测**定：7 个页签 sizeHint 合计 464px，右栏 490px。
            # 只清 padding（颜色/边框仍走全局 QSS）。
            tab.setStyleSheet("padding: 5px 5px;")
            self._tab_buttons.addButton(tab, index)
            # 页签**内容定宽**，余量用等距的 spacer 摊开（不是把按钮拉宽）：
            # 中文 4 字与英文 "Curve"/"Color" 宽度差 3 倍，等宽分配在英文下会裁字
            # （实测 "Effects" 就要 91px、7 等分每格只有 ~70px）；
            # 而整条胶囊又应该铺满右栏（草图如此）⇒ 在页签之间插 stretch，
            # 让 7 个标签**均匀散开**、胶囊铺满。
            # `GlassSegGroup` 的滑块按**整个矩形**插值（2026-10-17 改），
            # 所以宽度不等的页签之间滑动也是平滑的。
            if index:
                tab_box.addStretch(1)
            tab_box.addWidget(tab, 0)

            page = QWidget()
            page_box = QVBoxLayout(page)
            # 页内留白 = 卡片正文的呼吸位；以后往 `page.layout()` 里加滑杆/下拉即可。
            page_box.setContentsMargins(0, 0, 0, 0)
            page_box.setSpacing(12)
            self.tab_stack.addWidget(page)
        # 页签内容：0=基础、1=效果、2=曲线；其余仍空。
        self._build_basic_page(self.tab_stack.widget(0))
        self._build_effects_page(self.tab_stack.widget(1))
        self._build_curve_page(self.tab_stack.widget(2))
        self._build_hsl_page(self.tab_stack.widget(4))   # 4 = HSL
        tab_box.addStretch(1)   # 余量全给右侧空白（页签保持内容定宽）
        self._tab_buttons.button(0).setChecked(True)
        self._tab_buttons.idClicked.connect(self.tab_stack.setCurrentIndex)
        self.tab_group.setFixedHeight(38)
        column.addWidget(self.tab_group, 0)

        # --- 参数面板卡片 ---
        self.panel_card = Card()
        self.panel_card.body.setContentsMargins(16, 14, 16, 14)
        self.panel_card.body.addWidget(self.tab_stack, 1)
        column.addWidget(self.panel_card, 1)
        return holder

    # ------------------------------------------------- 打开 / 导入（`acb/edit`）
    # ⚠ 文件对话框的过滤器**必须写成 `T("字面量")`**：`tools/i18n_scan.py` 只认字面量，
    #   写成 `T(常量)` 它会看不见 ⇒ 英文界面下过滤器留在中文且门禁不报
    #   （2026-10-18 实测到的一次真漏网）。要改过滤器就改这两处的字面量并补目录。

    # ⚠⚠ 两个导入按钮的过滤器**必须分开**（用户 2026-10-18 纠正）：
    #   「拍 RAW 时常同时产生 JPG，分开才能只导其中一类，提高效率」。
    #   原来的"统一混选"是**错的**：点「添加 RAW」也会看到 JPG，违背了分按钮的初衷。
    #   · 添加 RAW → 只含 `RAW_SUFFIXES` 白名单（**绝不含 jpg/png**）
    #   · 导入 JPG → 只含 jpg/jpeg/png
    #   两个过滤器都写成**字面量**并走 `T()`：`i18n_scan` 只认字面量（见上方说明）。
    #   多选仍然保留（Ctrl / Shift 一次导多张），只是各自只选自己那一类。
    ADD_RAW_FILTER = (
        "RAW 文件 (*.cr3 *.cr2 *.arw *.nef *.nrw *.dng *.raf *.orf *.rw2 *.rwl "
        "*.pef *.srw);;所有文件 (*)"
    )
    IMPORT_IMAGE_FILTER = "图像文件 (*.jpg *.jpeg *.png);;所有文件 (*)"

    def _on_add_raw(self) -> None:
        """「添加 RAW」：**只能选 RAW**（多选），一次导入多张。

        用户 2026-10-18：文件对话框原来只能选一张，要多选（Ctrl / Shift）；
        且 RAW 与 JPG 必须**分开**（见 `ADD_RAW_FILTER` 的说明）。

        行为：
          · 全部路径先进**已打开列表**（主窗口 `_sources` → 照片条），
            所以状态栏会看到「已打开 N 张」；
          · 选中的**第一张**走完整打开流程（显示在画布上），其余留在列表里；
          · **逐个报告失败**：哪张没打开、为什么，绝不只是"打开了第一张"了事。
        """
        dialog_filter = T(self.ADD_RAW_FILTER)
        paths, _ = QFileDialog.getOpenFileNames(self, T("打开 RAW（可多选）"), "", dialog_filter)
        if not paths:
            return
        # ⚠ 过滤是**双保险**：文件对话框允许"所有文件 (*)"，用户仍可能手选到 JPG；
        #   这里再按白名单过滤一次，保证这条入口**只收 RAW**。
        picked = [p for p in paths if self._is_raw(p)]
        if not picked:
            self.sig_hint.emit(T("这里只能添加 RAW 文件；JPG/PNG 请用「导入JPG」。"))
            return
        self.open_many(picked)

    @classmethod
    def _is_raw(cls, path: str | Path) -> bool:
        """按 `RAW_SUFFIXES` 白名单判断是不是 RAW（大小写不敏感）。"""
        return Path(path).suffix.lower() in cls.RAW_SUFFIXES

    def open_many(self, paths: list[str]) -> tuple[int, list[tuple[str, str]]]:
        """批量导入：全部进列表，第一张打开；返回 `(成功数, [(文件名, 原因)])`。

        可被自检直接调用（绕开文件对话框），所以逻辑与对话框分开。
        """
        paths = [str(p) for p in paths]
        if not paths:
            return 0, []
        # ① 先全部并进照片条的列表（去重在 `set_strip_sources` 里做）
        merged = list(self._strip_paths) + [p for p in paths if p not in self._strip_paths]
        self.set_strip_sources(merged)
        # ② 第一张走完整打开流程；其余留在列表里
        failures: list[tuple[str, str]] = []
        opened = 0
        for index, path in enumerate(paths):
            name = Path(path).name
            is_raw = Path(path).suffix.lower() in self.RAW_SUFFIXES
            if index == 0:
                if is_raw:
                    ok = self.open_raw(path)
                else:
                    ok = self.open_image(path)
                if ok:
                    opened += 1
                else:
                    # `open_raw` / `open_image` 内部已 emit 具体原因；这里只记名字
                    failures.append((name, ""))
            else:
                # 其余不进画布，但要**确认文件真实存在**（不存在就是真失败）
                if not Path(path).exists():
                    failures.append((name, T("文件不存在")))
                else:
                    opened += 1
        # ③ 结果汇报（一条汇总；有失败再逐条点名）
        total = len(paths)
        if not failures:
            self.sig_hint.emit(T("已导入 {0} 张（当前共 {1} 张）").format(opened, len(self._strip_paths)))
        else:
            detail = "；".join(
                (f"{n}（{r}）" if r else n) for n, r in failures[:5]
            )
            more = "" if len(failures) <= 5 else T("（另有 {0} 张）").format(len(failures) - 5)
            self.sig_hint.emit(
                T("已导入 {0}/{1} 张；失败：{2}{3}").format(opened, total, detail, more)
            )
        return opened, failures

    def open_image(self, path: str) -> bool:
        """打开一张普通图片（JPG/PNG/…）作为当前编辑对象。

        ⚠ 这与「导入 JPG」不同：那个是当**参考图**（只显示，不参与显影）。
          这里是把它当**主图**打开 —— 用户要求 RAW 与 JPG 能一起多选导入。
        """
        reader = QImageReader(str(path))
        reader.setAutoTransform(True)
        image = reader.read()
        if image.isNull():
            self.sig_hint.emit(T("无法读取 {0}。").format(Path(path).name))
            return False
        self._current_path = str(path)
        self._highres.release()
        self._linear = None
        self._linear_error = ""
        self._dirty = False
        self._tone_knots = None
        self._sat_gains = None
        self._hue_layer = None
        self._show_image(image, Path(path).name)
        self.sig_hint.emit(
            T("已打开 {0}（{1}×{2}）").format(Path(path).name, image.width(), image.height())
        )
        return True

    def open_raw(self, path: str) -> bool:
        """打开一张 RAW：**先显示相机嵌入的那份 JPEG**（几十毫秒），我们的显影随后替换。

        返回 `False` 表示该文件没有可用的嵌入预览 —— 此时已在状态栏**点名**，
        不做"显示空白但当作成功"（本项目最危险的失败模式就是静默）。
        """
        name = Path(path).name
        frame = load_first_frame(path, long_edge=1600)
        if frame is None:
            self.sig_hint.emit(T("{0} 里没有可用的嵌入预览，暂时无法显示。").format(name))
            return False
        # 记下完整路径：导出 / 保存需要（`_show_image` 只收显示名）。
        self._current_path = str(path)
        # 打开新图 ⇒ 上一张的"未保存改动"概念不再适用。
        self._dirty = False
        # ⚠ 换图必须**先释放上一张的全分辨率缓冲（271 MB）**，否则切 5 张就吃 1.3 GB。
        #   放在最前面是因为解码要 1.3 s，早释放早腾出内存。
        self._highres.release()
        self._show_image(frame.image, name)
        self.sig_hint.emit(
            T("已打开 {0}（{1}×{2}，{3} ms）").format(
                name, frame.decoded_size[0], frame.decoded_size[1],
                int(round(frame.elapsed_ms)),
            )
        )
        # 首帧已经显示（几十毫秒），现在后台做真正的解码与显影（约 380 ms）。
        # ⚠ 先清掉上一张的线性缓存：否则后台结果回来前，拖滑杆会把**旧图**
        #   渲染到新图的位置上（画面闪一下别人的照片，很难查）。
        self._linear = None
        self._linear_error = ""
        self._tone_knots = None
        self._sat_gains = None
        self._hue_layer = None
        self._reference = frame.image
        self._reference_space = frame.color_space
        # 首帧显示也要按正确色彩空间转换：Adobe RGB 的数值直接当 sRGB 显示会明显偏艳。
        display = frame.image
        if frame.color_space != "sRGB":
            try:
                display = self._qimage_from_rgb01(
                    adobe_rgb_to_srgb(self._qimage_to_rgb01(frame.image))
                )
            except Exception:  # noqa: BLE001 —— 转不了就按原样显示，不该打不开
                display = frame.image
            self.sig_hint.emit(
                T("这张的嵌入 JPEG 是 {0}，已转换后作为拟合参考。").format(frame.color_space)
            )
        self._start_linear_load(path)
        # 照片条：同目录的缩略图（换文件夹才重建批次，同文件夹切图只改选中）
        try:
            self._sync_strip(path)
        except Exception:  # noqa: BLE001 —— 缩略图条失败不该让打开失败
            self._strip_paths = [str(path)]
            self._update_strip_count()
        # ⚠ 侧车参数**不在这里读**：读回来的面板值必须写在"拟合层已经进 `_params`"
        #   之后，否则会被拟合流程覆盖、或者反过来把侧车的观感层冲掉。
        #   真正的读取点在 `_on_linear_done` 末尾（`_apply_sidecar_params`）。
        return True

    def _on_import_reference(self) -> None:
        """「导入JPG」：只能选 **jpg/jpeg/png**（多选），一次导入多张。

        用户 2026-10-18 纠正：这个按钮是**独立入口**，与「添加 RAW」分开——
        拍 RAW 时常同时产生 JPG，分开才能只导其中一类。
        ⇒ 过滤器只含 jpg/jpeg/png（去掉了原来的 tif/tiff/webp），标题改「导入JPG」，
          并且从单选改成**多选**（原来只能选一张）。

        第一张显示在画布上（作为参考图/主图），其余进"已打开列表"，失败逐个报告。
        """
        dialog_filter = T(self.IMPORT_IMAGE_FILTER)
        paths, _ = QFileDialog.getOpenFileNames(self, T("导入JPG"), "", dialog_filter)
        if not paths:
            return
        # 双保险：对话框有"所有文件 (*)"，这里再按后缀过滤一次。
        picked = [p for p in paths if Path(p).suffix.lower() in (".jpg", ".jpeg", ".png")]
        if not picked:
            self.sig_hint.emit(T("这里只能导入 JPG/PNG；RAW 请用「添加RAW」。"))
            return
        # 全部并进"已打开列表"，第一张打开
        merged = list(self._strip_paths) + [p for p in picked if p not in self._strip_paths]
        self.set_strip_sources(merged)
        failures: list[tuple[str, str]] = []
        opened = 0
        for index, path in enumerate(picked):
            if index == 0:
                if self.open_image(path):
                    opened += 1
                else:
                    failures.append((Path(path).name, ""))
            else:
                if Path(path).exists():
                    opened += 1
                else:
                    failures.append((Path(path).name, T("文件不存在")))
        total = len(picked)
        if not failures:
            self.sig_hint.emit(
                T("已导入 {0} 张（当前共 {1} 张）").format(opened, len(self._strip_paths))
            )
        else:
            detail = "；".join((f"{n}（{r}）" if r else n) for n, r in failures[:5])
            more = "" if len(failures) <= 5 else T("（另有 {0} 张）").format(len(failures) - 5)
            self.sig_hint.emit(
                T("已导入 {0}/{1} 张；失败：{2}{3}").format(opened, total, detail, more)
            )

    def _show_image(self, image: QImage, name: str) -> None:
        """把一张图放进画布，并收起空状态。

        ⚠ **适应窗口必须延后到下一轮事件循环**：这里刚 `setVisible(True)` 并隐藏
          空状态，Qt 还没重排布局 —— 此时 `canvas.width()/height()` 仍是旧尺寸，
          `fit_to_view()` 会按错误的可用空间算倍率（实测 0.2800，正确是 0.3025，
          画面因此没铺满）。`singleShot(0)` 在那次布局之后执行，一次就对。
        """
        self.canvas.set_image(image)
        self.canvas.setVisible(True)
        self._empty_state.setVisible(False)
        self._current_name = name
        QTimer.singleShot(0, self.canvas.fit_to_view)

    # --------------------------------------------- 显影（`acb/edit/pipeline`）
    # ---------------------------------------------------------- 参数唯一真源
    # 旧结构里的散落字段 ⇒ 全部做成 `_params` 的**只读镜像**。
    #
    # ⚠⚠ 为什么保留它们：`tools/gui_smoke_test.py` 里有十几个老用例、
    #   以及导出/1:1/自检路径都在读 `page._exposure_ev` / `page._tone_knots`。
    #   一次性全改风险太大（改塌就是一片红）。做成 property 之后：
    #     · 读：拿到的是 `_params` 的当前值（真源）；
    #     · 写：**直接写进 `_params`**（不再有第二份存储，也就不会脱节）。
    #   新代码应当直接用 `self._params`。
    @property
    def _exposure_ev(self) -> float:
        return float(self._params.exposure)

    @_exposure_ev.setter
    def _exposure_ev(self, value: float) -> None:
        self._params.exposure = clamp_value("exposure", value)

    @property
    def _tone_knots(self):
        return self._params.knots_array()

    @_tone_knots.setter
    def _tone_knots(self, value) -> None:
        # ⚠ `EditParams` 没有 `set_knots()`；私有层是普通 dataclass 字段，
        #   直接赋值即可（`knots_array()` 负责转 ndarray 给管线）。
        self._params.knots = _as_lists(value)

    @property
    def _hue_layer(self):
        return self._params.hue_layer_array()

    @_hue_layer.setter
    def _hue_layer(self, value) -> None:
        self._params.hue_layer = _as_lists(value)

    @property
    def _sat_gains(self):
        return self._params.sat_gains_array()

    @_sat_gains.setter
    def _sat_gains(self, value) -> None:
        self._params.sat_gains = _as_lists(value)

    @property
    def _effect_chroma_nr(self) -> float:
        return float(self._params.chroma_nr)

    @_effect_chroma_nr.setter
    def _effect_chroma_nr(self, value: float) -> None:
        self._params.chroma_nr = clamp_value("chroma_nr", value)

    @property
    def _effect_luma_nr(self) -> float:
        return float(self._params.luma_nr)

    @_effect_luma_nr.setter
    def _effect_luma_nr(self, value: float) -> None:
        self._params.luma_nr = clamp_value("luma_nr", value)

    @property
    def _effect_sharpen(self) -> float:
        return float(self._params.sharpen)

    @_effect_sharpen.setter
    def _effect_sharpen(self, value: float) -> None:
        self._params.sharpen = clamp_value("sharpen", value)

    def _set_param(self, name: str, value: float) -> None:
        """**唯一的参数写入口**：夹取 → 写 `_params` → 置脏 → 去抖重渲染。

        ⚠ 滑杆回调只调这里，**绝不**在里面重新拟合 `knots`/`hue_layer`
          （拟合层是打开照片时一次性灌进 `_params` 的；重新拟合等于把用户的
          调整覆盖掉，而且很慢）。
        """
        if name not in BY_NAME:
            return
        setattr(self._params, name, clamp_value(name, value))
        if not self._applying_program:
            self._dirty = True
        self._render_linear()

    def _apply_params_to_ui(self) -> None:
        """把 `_params` 的 13 个面板值刷到滑杆上（**不发信号**，避免回环）。

        ⚠ `notify=False` 是必须的：`set_value(notify=True)` 会回调
          `_on_basic_changed`，把刚设的值再"置脏"一次 —— 打开照片/撤销时
          会让 `_dirty` 立刻变 True（用户以为没动过其实已脏）。
        """
        self._applying_program = True
        try:
            for spec in ALL_FIELDS:
                control = getattr(self, spec.name, None)
                if control is None:
                    continue
                control.set_value(float(getattr(self._params, spec.name)))
            # 曲线编辑器也跟着 `_params.curve_points` 走（**不另存状态**）。
            editor = getattr(self, "curve_editor", None)
            if editor is not None:
                key = getattr(self, "_curve_key", self.CURVE_TYPES[0][0])
                editor.set_neutral_center(self._curve_neutral_is_center(key))
                editor.set_points(self._curve_get(key))
                editor.set_selected(-1)
                self._curve_sel = -1
                self._sync_curve_readout()
        finally:
            self._applying_program = False

    def _build_basic_page(self, page: QWidget) -> None:
        """「基础」页：**10 个真参数**（ACR「基本」面板的顺序）。

        温度 / 色调 / 曝光 / 对比 / 高光 / 阴影 / 白色 / 黑色 / 自然饱和度 / 饱和度

        ⚠⚠ **范围 / 步进 / 默认值一律从 `BASIC_FIELDS` 读**（`acb/edit/params.py`），
          绝不在 UI 里抄数字：那是范围/步进的**唯一真源**，抄一份就会出现
          "滑杆到 100 而 XMP 写 150"这种两处漂移（task-6 红线）。
        ⚠ 用户 2026-10-18 长期规则：每个可调参数都必须「滑块 + 可编辑数值框」
          ⇒ 一律用 `SliderSpin`，不要在页面里手搓"滑块 + QLabel"。
        """
        box = page.layout()
        for spec in BASIC_FIELDS:
            control = SliderSpin(
                minimum=spec.lo, maximum=spec.hi, step=spec.step,
                value=spec.default, decimals=(2 if not spec.integer else 0),
                label=T(BASIC_LABELS.get(spec.name, spec.name)),
            )
            control.slider.setToolTip(T(self._field_tooltip(spec)))
            control.spin.setToolTip(T("可直接键入数值，回车或移开焦点后生效"))
            box.addWidget(control)
            setattr(self, spec.name, control)
            # ⚠ 用默认参数把名字绑进闭包（否则循环变量捕获成最后一个）。
            control.valueChanged.connect(
                lambda value, name=spec.name: self._on_basic_changed(name, value)
            )
        box.addStretch(1)
        # --- 兼容旧接口（自检 / 导出 / 1:1 都在用） ---
        # 旧的「曝光」控件现在就是 BASIC_FIELDS 里那个 `exposure`；保留别名。
        self.exposure = self.exposure
        self.slider_exposure = self.exposure.slider

    def _field_tooltip(self, spec) -> str:
        """按字段规格拼一句提示（范围/步进从 spec 取，不写死）。"""
        if spec.name == "temperature":
            return "色温（K）：越低越冷、越高越暖；等于拍摄色温时不改动画面"
        if spec.name == "tint":
            return "色调：负偏绿、正偏洋红"
        if spec.name == "exposure":
            return "调整整体曝光，范围 ±5 EV，最小步进 0.05"
        if spec.name == "vibrance":
            return "自然饱和度：只增强低饱和的颜色，肤色更自然"
        if spec.name == "saturation":
            return "饱和度：所有颜色的饱和程度"
        # ⚠ 占位符用命名参数而不是位置参数：中文语序与英文不同，
        #   定位 {} 会让译文无法调整顺序。
        # ⚠⚠ 字段名**也要走 `T()` 单独翻**，不能把中文标签直接拼进模板 ——
        #   否则英文界面下会渲染成 `Contrast：范围 -100 到 100，步进 1`
        #   （真正的整句译文匹配不上模板，英文界面用例会报"渲染时缺词"）。
        return T("{name}：范围 {lo} 到 {hi}，步进 {step}").format(
            name=T(BASIC_LABELS.get(spec.name, spec.name)),
            lo=self._fmt_num(spec.lo), hi=self._fmt_num(spec.hi),
            step=self._fmt_num(spec.step),
        )

    @staticmethod
    def _fmt_num(value: float) -> str:
        """整数去掉小数点尾巴（100 而不是 100.0）——提示文案用。"""
        return str(int(value)) if float(value).is_integer() else str(value)

    def _on_basic_changed(self, name: str, value: float) -> None:
        """「基础」页任一滑杆变化 ⇒ 走统一写入口。"""
        self._set_param(name, value)

    # =============================================== 点曲线编辑器（task-7）
    # ============================================ HSL 8 色带面板（task-11）
    # ============================================ HSL 8 色带面板（ACR 式）
    # ============================================ HSL 8 色带面板（ACR 定案版）
    #
    # ⚠⚠ 这一版是**用户否决两版之后**的定案规格（lead 2026-10-18 转述，逐条照做）：
    #   用户原话「这设计……是给人用的？我怎么看不懂」。
    #
    #   **看懂不了的三条根因**（全部已消除）：
    #     ① 每条带有 **3 根彩色横条**，只有中间带白点那根能拖，另两根纯装饰
    #        —— 视觉权重一样高，无从判断"哪根能动"。⇒ **装饰条全删**。
    #     ② 数值框飞到面板最右边（离滑杆很远）⇒ 紧贴滑杆右侧、间距 6px。
    #     ③ 双极参数**从左端起填充**，读起来像进度条 ⇒ 改为**从中心填充** + 零点竖线。
    #
    #   定案规格：
    #     [色名 红]  [====●----]  [-10]
    #     色名 44px 定宽、用该带色着色；滑杆是**唯一**彩色元素（轨道 = 该带淡色纯色，
    #     不是渐变、不垫任何额外 widget）；数值框 56px 定宽紧贴；行高 32、行间 4；
    #     整页可滚动。已改动 ⇒ 色名右侧 4px 小圆点（不用边框，会和轨道混）。
    #     「全部」= 3 列 × 8 行，列头色相/饱和度/明亮度，每行**只留一个色名**。

    def _build_hsl_page(self, page: QWidget) -> None:
        """「HSL」页：8 色带 × (色相/饱和度/明亮度)，ACR 定案布局。"""
        from PyQt6.QtWidgets import QScrollArea

        box = page.layout()

        # ---- ① 顶部标签：色相 / 饱和度 / 明亮度 / 全部 ----
        self._hsl_view = "all"
        head = QHBoxLayout()
        head.setContentsMargins(0, 0, 0, 0)
        head.setSpacing(14)
        self._hsl_view_buttons: dict[str, QToolButton] = {}
        for key, label in (("hue", "色相"), ("sat", "饱和度"),
                           ("lum", "明亮度"), ("all", "全部")):
            btn = QToolButton()
            btn.setText(T(label))
            btn.setCheckable(True)
            btn.setAutoExclusive(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setStyleSheet(
                "QToolButton { background: transparent; border: none;"
                " border-bottom: 2px solid transparent; padding: 4px 2px;"
                " font-size: 12px; }"
                " QToolButton:checked { border-bottom: 2px solid #005FB8;"
                " font-weight: 600; }")
            btn.clicked.connect(lambda _c=False, k=key: self._on_hsl_view(k))
            self._hsl_view_buttons[key] = btn
            head.addWidget(btn, 0)
        head.addStretch(1)
        box.addLayout(head)

        # ---- ② 列头（只在「全部」模式可见）----
        self._hsl_col_header = QWidget()
        ch = QHBoxLayout(self._hsl_col_header)
        ch.setContentsMargins(0, 0, 0, 0)
        ch.setSpacing(6)
        spacer = QWidget()
        spacer.setFixedWidth(44 + 8)        # 与色名列对齐
        ch.addWidget(spacer, 0)
        self._hsl_col_labels: dict[str, QLabel] = {}
        for kind in HSL_KINDS:
            lbl = QLabel(T(HSL_KIND_LABELS.get(kind, kind)))
            lbl.setObjectName("hintLabel")
            # ⚠ 26px 会把"色相/饱和度/明亮度"裁成"色相/饱和/明亮"（实测）。
            #   用**最小宽度**而不是固定宽度，让它按内容自适应。
            lbl.setMinimumWidth(26)
            self._hsl_col_labels[kind] = lbl
            ch.addWidget(lbl, 0)
            ch.addStretch(1)
        box.addWidget(self._hsl_col_header)

        # ---- ③ 8 行（可滚动）----
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setStyleSheet(
            "QScrollArea { background: transparent; border: none; }"
            "QScrollArea > QWidget > QWidget { background: transparent; }")
        inner = QWidget()
        inner.setStyleSheet("background: transparent;")
        rows = QVBoxLayout(inner)
        rows.setContentsMargins(0, 0, 0, 0)
        rows.setSpacing(4)                  # 行间 4px（定案）

        self._hsl_rows: dict[str, dict[str, SliderSpin]] = {}
        self._hsl_names: dict[str, QLabel] = {}
        self._hsl_markers: dict[str, QLabel] = {}
        self._hsl_cells: dict[str, QWidget] = {}
        for band in HSL_BANDS:
            row = QWidget()
            row.setFixedHeight(32)          # 行高 32（定案）
            rh = QHBoxLayout(row)
            rh.setContentsMargins(0, 0, 0, 0)
            # ⚠ `SliderSpin` 内部滑块与数值框之间**本身有 8px 间距**，
            #   外层再给 6 就变成 ~10px（lead 量出来的观感偏差）。
            #   ⇒ 外层间距收到 2，让"滑杆→数值框"的**视觉间距**落在 6px。
            rh.setSpacing(2)

            rgb = self._band_color(band)
            name = QLabel(T(HSL_BAND_LABELS.get(band, band)))
            name.setFixedWidth(44)          # 色名定宽 44（定案）
            name.setStyleSheet(
                "color: rgb({0},{1},{2}); font-size: 12px; font-weight: 600;"
                .format(rgb[0], rgb[1], rgb[2]))
            name.setToolTip(T("双击把这个色带的三个值归零"))
            name.mouseDoubleClickEvent = lambda _e, b=band: self._on_hsl_reset(b)
            name.setCursor(Qt.CursorShape.PointingHandCursor)
            rh.addWidget(name, 0, Qt.AlignmentFlag.AlignVCenter)
            self._hsl_names[band] = name

            # 「已改动」小圆点（4px，该带色）—— 紧跟色名右侧。
            # ⚠ 用自绘 QWidget 而不是 QLabel+QSS：QLabel 上
            #   `qradialgradient` 会被拉成竖椭圆（实测截图），且难居中。
            dot = _BandDot()
            dot.setFixedSize(10, 32)
            rh.addWidget(dot, 0, Qt.AlignmentFlag.AlignVCenter)
            self._hsl_markers[band] = dot

            self._hsl_rows[band] = {}
            self._hsl_cells[band] = row
            for spec in HSL_FIELDS:
                if spec.band != band:
                    continue
                ctl = SliderSpin(
                    minimum=spec.lo, maximum=spec.hi, step=spec.step,
                    value=spec.default, decimals=0, label="",
                )
                ctl.spin.setFixedWidth(56)      # 数值框定宽 56（定案）
                # ⚠ 滑杆是**唯一**的彩色元素：轨道 = 该带代表色的淡色纯色。
                #   **不垫任何渐变条/装饰 widget**（用户看不懂的根源就是装饰条）。
                tint = QColor(rgb[0], rgb[1], rgb[2])
                ctl.slider.set_track_color(tint)
                # 双极参数（−100…+100）：**从中心填充** + 零点竖线
                if spec.lo < 0.0 < spec.hi:
                    ctl.slider.set_bipolar(True)
                ctl.slider.setToolTip(T(HSL_BAND_LABELS.get(band, band)))
                self._hsl_rows[band][spec.kind] = ctl
                rh.addWidget(ctl.slider, 1, Qt.AlignmentFlag.AlignVCenter)
                rh.addWidget(ctl.spin, 0, Qt.AlignmentFlag.AlignVCenter)
                ctl.valueChanged.connect(
                    lambda v, b=band, k=spec.kind: self._on_hsl_changed(b, k, v))
            rows.addWidget(row)
        rows.addStretch(1)
        scroll.setWidget(inner)
        box.addWidget(scroll, 1)

        self._refresh_hsl_visibility()
        self._load_hsl_into_controls()

    # ---------------------------------------------------------------- HSL
    def _on_hsl_view(self, key: str) -> None:
        """切换顶部标签：色相 / 饱和度 / 明亮度 / 全部（只改可见性）。"""
        self._hsl_view = key
        self._refresh_hsl_visibility()

    def _refresh_hsl_visibility(self) -> None:
        """按当前标签显示对应的滑杆列。

        ⚠ 24 个控件常驻，切换是纯显隐，**不重建**（重建会丢焦点/丢未提交的键入值）。
        """
        view = getattr(self, "_hsl_view", "all")
        all_mode = (view == "all")
        hdr = getattr(self, "_hsl_col_header", None)
        if hdr is not None:
            hdr.setVisible(all_mode)
        for band, kinds in getattr(self, "_hsl_rows", {}).items():
            for kind, ctl in kinds.items():
                show = all_mode or view == kind
                ctl.setVisible(show)
                ctl.spin.setVisible(show)
                ctl.slider.setVisible(show)
        self._refresh_hsl_marks()

    def _refresh_hsl_marks(self) -> None:
        """「已改动」标记：色名右侧 4px 小圆点（该带色），改过才显示。

        ⚠ 用**自绘** `_BandDot`（不是 QLabel + QSS）：
          QSS 的 `qradialgradient` 在固定尺寸 QLabel 上会被拉成竖椭圆。
        """
        for band, dot in getattr(self, "_hsl_markers", {}).items():
            modified = self._band_is_modified(band)
            dot.set_on(modified)
            if modified:
                rgb = self._band_color(band)
                dot.set_color(QColor(rgb[0], rgb[1], rgb[2]))
                dot.setToolTip(T("这个色带已改动"))
            else:
                dot.setToolTip("")

    def _load_hsl_into_controls(self) -> None:
        """把 `_params.hsl` 刷到 24 个滑杆（**不发信号**）。"""
        self._applying_program = True
        try:
            for band, kinds in getattr(self, "_hsl_rows", {}).items():
                for kind, ctl in kinds.items():
                    ctl.set_value(float(self._params.hsl_value(band, kind)))
        finally:
            self._applying_program = False
        self._refresh_hsl_marks()

    def _on_hsl_changed(self, band: str, kind: str, value: float) -> None:
        """某个滑杆变了 → 写 `set_hsl`（整带归零会自动从 dict 移除）。"""
        try:
            self._params.set_hsl(band, kind, float(value))
        except Exception:  # noqa: BLE001
            log.warning(T("写入 HSL 失败：%s"), kind)
            return
        if not self._applying_program:
            self._dirty = True
        self._refresh_hsl_marks()
        self._render_linear()

    def _on_hsl_reset(self, band: str) -> None:
        """重置某个带：三个值全归零（真的走 `set_hsl` ⇒ 恒等即空）。"""
        for kind in HSL_KINDS:
            try:
                self._params.set_hsl(band, kind, 0.0)
            except Exception:  # noqa: BLE001
                pass
        self._load_hsl_into_controls()
        if not self._applying_program:
            self._dirty = True
        self._render_linear()
        self.sig_hint.emit(T("已重置「{0}」色带。").format(
            T(HSL_BAND_LABELS.get(band, band))))

    def _band_is_modified(self, band: str) -> bool:
        """该带是否改过（任一值非 0）。"""
        for kind in HSL_KINDS:
            if abs(float(self._params.hsl_value(band, kind))) > 1e-9:
                return True
        return False

    def _band_color(self, band: str):
        """色带代表色 → **RGB 三元组**。

        ⚠ 返回三元组而不是 `"rgb(...)"` 字符串：`QColor("rgb(...)")` 在 Qt6 里
          **解析失败并静默变黑**（实测 `isValid()==False`），坑过一次。
        """
        import math as _m

        import numpy as np

        try:
            from ..edit.scopes import lab_to_srgb

            h = HSL_BAND_HUE_DEG.get(band, 0.0)
            rad = _m.radians(h)
            lab = np.array([[62.0, 48.0 * _m.cos(rad), 48.0 * _m.sin(rad)]])
            rgb = lab_to_srgb(lab)[0]
            return (int(round(float(rgb[0]) * 255)),
                    int(round(float(rgb[1]) * 255)),
                    int(round(float(rgb[2]) * 255)))
        except Exception:  # noqa: BLE001
            return (136, 136, 136)


    # ==================================== 曲线页（6 种曲线，表驱动 · task-7 v2）
    # ⚠⚠ **千万不要把 6 种曲线写成 6 个 if 分支**：以后加一种（或改 `C` 的含义）
    #   必须只是往这张表里加/改一项。用户原始需求 6 种：
    #     LTL = 亮度对亮度、STS = 饱和度对饱和度、CTC = 对比度对对比度、
    #     LTS = 亮度对饱和度、LTC = 亮度对对比度、CTS = 对比度对饱和度
    #   ⚠ `C` 到底指"对比度"还是达芬奇那套的 Hue，**用户还没最终确认**
    #     （lead 2026-10-18 说明）⇒ 标题写在表里，改一个字就行，不动逻辑。
    # ⚠ **C = 对比度（Contrast）**（用户 2026-10-18 明确确认："CTS其实是对比度
    #   对饱和度，其余的 C 也一样"，并**否掉了色相**）。
    #   逐像素版的"对比度" = 局部对比度 `|Y − 低通(Y)|`（高频振幅），见 lead 的实现。
    #   中性线：前三个（LTL/STS/CTC）是对角线（x=y 即恒等）；
    #           后三个（LTS/LTC/CTS）是**水平中线**（y=128 即恒等，映射成倍率）。
    #   键与含义的唯一真源在 `acb.edit.params.CURVE_KEYS` / `CURVE_AXES`，
    #   这里只提供**显示文案**（表驱动：加一种 = 往这里加一行，逻辑不动）。
    CURVE_TYPES: tuple[tuple[str, str], ...] = (
        ("LTL", "亮度对亮度"),
        ("STS", "饱和度对饱和度"),
        ("CTC", "对比度对对比度"),
        ("LTS", "亮度对饱和度"),
        ("LTC", "亮度对对比度"),
        ("CTS", "对比度对饱和度"),
    )

    def _curve_neutral_is_center(self, key: str) -> bool:
        """该曲线类型的"什么都不改"是不是**水平中线**（y=128）。

        - 对角线型（LTL / STS / CTC）：x=y 时恒等 ⇒ 参考线画对角线。
        - 中线型（LTS / LTC / CTS）：y=128 时恒等（y 映射成倍率 128→1.0×）
          ⇒ 参考线画**水平中线**。与达芬奇"跨量曲线默认一条水平中线"一致。

        ⚠ 这是"看起来对不对"的关键：如果 CTS 画成对角线，用户会以为没生效。
        """
        try:
            from ..edit.params import CURVE_AXES

            _x_axis, y_axis = CURVE_AXES[key]
        except Exception:  # noqa: BLE001
            return False
        # 输出轴与输入轴同类 ⇒ 对角线恒等；不同类 ⇒ 中线恒等。
        # `hue_shift` 也是"偏移量"语义（中线）。
        return _x_axis != y_axis


    def _curve_get(self, key: str) -> list[list[int]] | None:
        """读某一种曲线（`None` = 恒等）。**走 `EditParams.curve_for`**。"""
        try:
            pts = self._params.curve_for(key)
        except Exception:  # noqa: BLE001 —— 旧版 EditParams 没有 curve_for
            pts = getattr(self._params, "curve_points", None) if key == "LTL" else None
        return [list(p) for p in pts] if pts else None

    def _curve_set(self, key: str, points: list[list[int]] | None) -> None:
        """写**某一种**曲线（别的键原样保留）。**走 `EditParams.set_curve`**。

        ⚠ `set_curve` 在键非法时抛 `KeyError`（lead 有意为之：防止拼错静默丢数据）；
          UI 的键来自 `CURVE_TYPES` 表，不会拼错，但这里仍兜一下。
        """
        clean = None
        if points:
            pts = sorted(([int(p[0]), int(p[1])] for p in points), key=lambda p: p[0])
            dedup: list[list[int]] = []
            for p in pts:
                if dedup and p[0] <= dedup[-1][0]:
                    continue          # x 必须**严格**升序
                dedup.append(p)
            clean = dedup if len(dedup) >= 2 else None
        try:
            self._params.set_curve(key, clean)
        except Exception:  # noqa: BLE001
            log.warning(T("写入曲线失败：%s"), key)

    def _build_curve_page(self, page: QWidget) -> None:
        """「曲线」页：**6 种曲线的分段胶囊 + 一个共用的点曲线编辑器**。

        用户要求（2026-10-18）：
          · 6 种曲线用「胶囊 + 滑块」切换（复用 `GlassSegGroup` 那套，不另造控件）；
          · 插值必须**平滑**（达芬奇那种），不是 ACR 的折线。

        ⚠ 切换类型**只换数据、不重建控件**：编辑区只有一个，
          `_curve_key` 记当前类型，切过去就 `set_points(_curve_get(key))`。
          这样"切走再切回来点还在"是**结构保证**的（数据在 `_params` 里）。
        """
        box = page.layout()

        # ---- 顶部 6 段胶囊（与页签/输出模式同一套：容器 + 滑动蓝 pill）----
        self.curve_group = GlassSegGroup()
        self._curve_buttons = QButtonGroup(self)
        self._curve_buttons.setExclusive(True)
        seg_box = QHBoxLayout(self.curve_group)
        seg_box.setContentsMargins(2, 2, 2, 2)
        seg_box.setSpacing(2)
        for index, (key, label) in enumerate(self.CURVE_TYPES):
            btn = GlassSeg(T(label))
            btn.setCheckable(True)
            # 6 段挤在右栏 ~490px 里：收到 4px（与 7 个页签同样的问题）。
            btn.setStyleSheet("padding: 4px 4px;")
            self._curve_buttons.addButton(btn, index)
            if index:
                seg_box.addStretch(1)
            seg_box.addWidget(btn, 0)
        # 默认停在第一段（LTL，也是兼容别名的那个；对角线型）
        self._curve_key: str = self.CURVE_TYPES[0][0]
        self._curve_buttons.button(0).setChecked(True)
        self._curve_buttons.idClicked.connect(self._on_curve_type_clicked)
        self.curve_group.setFixedHeight(34)
        box.addWidget(self.curve_group, 0)

        # ---- 共用编辑区 ----
        self.curve_editor = PointCurveEditor()
        self.curve_editor.pointsChanged.connect(self._on_curve_points_changed)
        self.curve_editor.selectionChanged.connect(self._sync_curve_readout)
        self.curve_editor.setMinimumHeight(200)
        self.curve_editor.set_neutral_center(
            self._curve_neutral_is_center(self._curve_key))
        box.addWidget(self.curve_editor, 1)

        # ---- 底部读数行 ----
        info = QHBoxLayout()
        info.setContentsMargins(0, 0, 0, 0)
        info.setSpacing(8)
        self.lbl_curve_count = QLabel("")
        self.lbl_curve_count.setObjectName("hintLabel")
        info.addWidget(self.lbl_curve_count, 0)

        from PyQt6.QtWidgets import QSpinBox

        self.spin_curve_x = QSpinBox()
        self.spin_curve_x.setRange(0, 255)
        self.spin_curve_x.setPrefix(T("输入") + " ")
        self.spin_curve_x.setFixedWidth(92)
        self.spin_curve_x.setToolTip(T("选中控制点的输入值（0–255）；端点固定"))
        self.spin_curve_x.valueChanged.connect(self._on_curve_x_typed)

        self.spin_curve_y = QSpinBox()
        self.spin_curve_y.setRange(0, 255)
        self.spin_curve_y.setPrefix(T("输出") + " ")
        self.spin_curve_y.setFixedWidth(92)
        self.spin_curve_y.setToolTip(T("选中控制点的输出值（0–255）"))
        self.spin_curve_y.valueChanged.connect(self._on_curve_y_typed)

        info.addWidget(self.spin_curve_x, 0)
        info.addWidget(self.spin_curve_y, 0)
        info.addStretch(1)

        self.btn_curve_reset = GlassButton(T("重置"))
        self.btn_curve_reset.setToolTip(T("把当前这一种曲线重置为恒等（不写 XMP）"))
        self.btn_curve_reset.clicked.connect(self._on_curve_reset)
        info.addWidget(self.btn_curve_reset, 0)
        box.addLayout(info)

        self._curve_sel = -1            # 选中点下标（-1 = 无）
        self._sync_curve_readout()

    def _on_curve_type_clicked(self, index: int) -> None:
        """切换到另一种曲线：**只换数据**，控件不重建。"""
        if not 0 <= index < len(self.CURVE_TYPES):
            return
        key = self.CURVE_TYPES[index][0]
        if key == self._curve_key:
            return
        self._curve_key = key
        self._curve_sel = -1
        # ⚠ 从 `_params` 重新读（不是从编辑器里拿）—— 保证切回来时看到的是
        #   真源里的数据，也在结构上避免"切类型把数据冲掉"。
        self.curve_editor.set_neutral_center(self._curve_neutral_is_center(key))
        # ⚠ **换背景直方图数据源**（不是只换标题）：LTL/LTS/LTC→亮度、
        #   STS→饱和度、CTC/CTS→局部对比度。缺这句就会出现
        #   "切到 STS 了但背景还是亮度直方图"——数据与曲线对不上。
        self.curve_editor.set_hist_key(self._curve_hist_key())
        self.curve_editor.set_points(self._curve_get(key))
        self.curve_editor.set_selected(-1)
        self._sync_curve_readout()

    # ---------------------------------------------------------- 曲线：写入口
    def _on_curve_points_changed(self, points) -> None:
        """编辑器 → `_params`（当前那一种，**唯一真源**）。"""
        self._curve_set(self._curve_key, points)
        if not self._applying_program:
            self._dirty = True
        self._render_linear()
        self._sync_curve_readout()

    def _sync_curve_readout(self) -> None:
        """更新点数与选中点坐标显示（不发信号，避免回环）。"""
        points = self._curve_get(self._curve_key)
        count = len(points) if points else 0
        if count:
            self.lbl_curve_count.setText(T("控制点：{0} 个").format(count))
        else:
            self.lbl_curve_count.setText(T("未修改（恒等曲线）"))
        sel = self._curve_sel
        has_sel = bool(points) and 0 <= sel < len(points)
        for spin in (self.spin_curve_x, self.spin_curve_y):
            spin.blockSignals(True)
        try:
            self.spin_curve_x.setEnabled(has_sel)
            self.spin_curve_y.setEnabled(has_sel)
            if has_sel:
                x, y = int(points[sel][0]), int(points[sel][1])
                self.spin_curve_x.setValue(x)
                self.spin_curve_y.setValue(y)
                # 端点 x 固定 0 / 255，不允许键入改（改了会破坏升序）
                self.spin_curve_x.setEnabled(not (sel == 0 or sel == len(points) - 1))
        finally:
            for spin in (self.spin_curve_x, self.spin_curve_y):
                spin.blockSignals(False)
        if getattr(self, "curve_editor", None) is not None:
            self.curve_editor.set_selected(sel)

    def _on_curve_x_typed(self, value: int) -> None:
        """键盘改选中点的 x（夹到相邻两点之间，保持严格升序）。"""
        points = self._curve_get(self._curve_key)
        sel = self._curve_sel
        if not points or not (0 <= sel < len(points)):
            return
        if sel == 0 or sel == len(points) - 1:
            return                      # 端点 x 固定
        lo = int(points[sel - 1][0]) + 1
        hi = int(points[sel + 1][0]) - 1
        x = max(lo, min(hi, int(value)))
        new = [[int(p[0]), int(p[1])] for p in points]
        new[sel][0] = x
        self._on_curve_points_changed(new)
        self._curve_sel = sel           # 改完下标不变（x 变了但顺序没变）
        self._sync_curve_readout()

    def _on_curve_y_typed(self, value: int) -> None:
        """键盘改选中点的 y。"""
        points = self._curve_get(self._curve_key)
        sel = self._curve_sel
        if not points or not (0 <= sel < len(points)):
            return
        new = [[int(p[0]), int(p[1])] for p in points]
        new[sel][1] = max(0, min(255, int(value)))
        self._on_curve_points_changed(new)

    def _on_curve_reset(self) -> None:
        """重置 = **只把这**一种曲线恢复恒等（不写恒等曲线进 XMP）。"""
        self._curve_sel = -1
        self._on_curve_points_changed(None)
        self.curve_editor.set_selected(-1)
        self.curve_editor.update()
        self.sig_hint.emit(T("已重置当前曲线（恒等）。"))


    def _build_effects_page(self, page: QWidget) -> None:
        """「效果」页：色度降噪 / 明度降噪 / 锐化（用户 2026-10-18 要求）。

        用户原话：「放在"效果"面板里，可以分一下色度和明度降噪，同时给一个锐化
        选项以弥补细节损失（ACR 就是这么做的）」—— 这正是 ACR「细节」面板的
        三件套，也对应 XMP 里现成的三个字段：
            ColorNoiseReduction / LuminanceSmoothing / Sharpness

        ⚠ 范围/步进同样从 `EFFECT_FIELDS` 读（`sharpen` 的上限是 **150**，
          不是 100 —— 抄错就会把 100 当成顶）。
        ⚠ 三项都写 `EditParams`，单位是 **0..100（锐化 0..150）**；
          `pipeline_kwargs` 负责 ÷100 / ÷150 归一化，UI 不用管。
        """
        box = page.layout()
        for spec in EFFECT_FIELDS:
            control = SliderSpin(
                minimum=spec.lo, maximum=spec.hi, step=spec.step,
                value=spec.default, decimals=0, signed=False,
                label=T(EFFECT_LABELS.get(spec.name, spec.name)),
            )
            control.slider.setToolTip(T(EFFECT_TIPS.get(spec.name, spec.name)))
            control.spin.setToolTip(T("可直接键入数值，回车或移开焦点后生效"))
            box.addWidget(control)
            setattr(self, spec.name, control)
            control.valueChanged.connect(
                lambda value, name=spec.name: self._set_param(name, value)
            )
        box.addStretch(1)

    # `render_preview` 当前**实际**支持的效果参数（每次启动时探一次）。
    # ⚠ 2026-10-18：约定是 `chroma_nr/luma_nr/sharpen: float`，但管线那边目前
    #   只落了 `chroma_nr: bool`。UI 必须**按实际签名传**，否则 TypeError 会让整张
    #   画面渲染失败（比"参数被忽略"糟得多）。管线补齐后这里自动生效，UI 不用改。
    _EFFECT_PARAMS = ("chroma_nr", "luma_nr", "sharpen")

    def _effect_kwargs(self) -> dict:
        """把三项转成 `render_preview` 的关键字参数（**0 值一律不传**）。

        ⚠⚠ 为什么 0 值不能传：lead 的硬要求 ① —— 默认值下画面必须与加面板之前
          **逐像素相同**。即使管线把 0 实现成"恒等"，传进去也会走一遍额外的
          normalize/分支（浮点路径可能不同）。最稳的做法是**根本不传**。
        """
        from ..edit.pipeline import render_preview as _rp

        supported = self._supported_effect_params(_rp)
        if not supported:
            return {}
        out: dict = {}
        for name in ("chroma_nr", "luma_nr", "sharpen"):
            # ⚠ **从控件直接读**，不要读 `_effect_*` 缓存字段 ——
            #   `set_value(notify=False)`（程序化设值/读侧车）不会触发
            #   `_on_effect_changed`，缓存字段就不会更新，导致"滑块显示 45、
            #   传出去还是 0"（2026-10-18 实测踩过）。控件本身才是唯一真源。
            control = getattr(self, name, None)
            value = float(control.value()) if control is not None else 0.0
            if value <= 0.0:
                continue                    # 0 = 不传（默认画面逐像素不变）
            if name not in supported:
                continue                    # 管线还没实现这个参数：跳过
            out[name] = value / 100.0       # UI 0–100 → 管线 0–1
        return out

    @classmethod
    def _supported_effect_params(cls, fn) -> frozenset[str]:
        """`fn`（`render_preview`）的签名里**真正存在**的那几个效果参数名。"""
        import inspect

        try:
            params = inspect.signature(fn).parameters
        except (TypeError, ValueError):
            return frozenset()
        return frozenset(p for p in cls._EFFECT_PARAMS if p in params)

    def _render_linear(self, *, with_color: bool = False) -> QImage | None:
        """用**已解码的线性缓存**重渲染（纯影调约 19 ms）。

        `with_color=True` 时叠加颜色层（约 +105 ms）。**拖动期间不叠**，
        由 `_color_timer` 在停手后再补一帧（见 `__init__` 的说明）。

        ⚠ 参数**全部来自 `self._params`**（唯一真源），经 `pipeline_kwargs()`
          摊平 —— 这是 `acb/edit/params.py` 指定的唯一摊平点，不要在调用方
          手写 `exposure_ev=...` 这种，否则新增参数时这里会漏。
        ⚠ `with_color=False` 时把拟合层置空：拖动期间只出影调（现有机制）。
        返回值 = 真正上屏的那一帧 `QImage`（没渲染出来是 `None`）—— 预览缓存要用它
        编码 PNG，所以**不要**再自己猜"画布上现在是什么"（渲染失败时画布是旧图）。
        """
        if self._linear is None:
            # ⚠ 不能静默 return：用户拖滑杆看不到任何变化，会以为软件坏了。
            if self._linear_error:
                self.sig_hint.emit(T("这张图还无法显影：{0}").format(self._linear_error))
            else:
                self.sig_hint.emit(T("正在解码这张图，请稍候再拖。"))
            return None
        try:
            kwargs = pipeline_kwargs(self._params)
            if not with_color:
                kwargs["sat_gains"] = None
                kwargs["hue_layer"] = None
                # 拖拽热路径上同样不叠相机匹配 LUT：LP/HP 拆分 + 三线性查表
                # 单帧约 500 ms，放进拖动里会明显卡手（与观感层同一处理）。
                kwargs["look_lut"] = None
            # ⚠ `curve_points` **也在 `pipeline_kwargs` 里**（lead 2026-10-18 定）：
            #   "只有一座桥" —— UI 不单独透传任何参数，否则每加一个参数就要在
            #   UI 里补一行。以后曲线升级成 dict 时这里一个字都不用改。
            image = render_preview(self._linear, **kwargs)
        except Exception as exc:  # noqa: BLE001 —— 渲染失败不该让界面崩
            self.sig_hint.emit(T("渲染失败：{0}").format(exc))
            return None
        self._present_image(image, with_color=with_color)
        return image

    def _present_image(self, image: QImage, *, with_color: bool) -> None:
        """把一帧**已经拿到的**图放上画布并收尾（渲染 / 预览缓存贴图共用）。

        ⚠ 缓存命中时贴的是 PNG 解码出来的图，它必须与 `render_preview()` 的产物
          走**同一段上屏逻辑**（尺寸变化重新适应窗口、示波器、1:1 层），否则
          "命中"与"未命中"在缩放/示波器上会不一样。
        """
        # ⚠ 尺寸变了要重新适应窗口：首帧（1600 长边）换成管线渲染（2048 长边）时，
        #   若沿用原倍率，画面会**突然变大、溢出卡片**（用户 2026-10-18 报的
        #   "过 1 秒图片放大了，还得手动缩小"就是这个）。只在尺寸变化时重算，
        #   所以拖滑杆时不会打断用户的缩放。
        #
        # ⚠⚠ 但**只在"适应窗口模式"下才重算**（lead 2026-10-18 指出）：
        #   用户打开图后 1 秒内就滚轮/单击放大，渲染落地的那一瞬间如果无条件
        #   `fit_to_view()`，会把他的视野**硬拉回适应窗口** —— 手感上像"图自己
        #   弹回去"。`_fit_mode` 的语义是"**当前是适应窗口模式**"（不是一次性
        #   标志，见 `canvas.py` 头注释）；用户主动缩放过它已经是 False，
        #   此时 `set_image()` 内部只走 `_clamp_offset()`，视野保留。
        previous = self.canvas.image()
        size_changed = previous is None or (
            previous.width(), previous.height()
        ) != (image.width(), image.height())
        self.canvas.set_image(image)
        self.canvas.setVisible(True)
        self._empty_state.setVisible(False)
        if size_changed and self.canvas._fit_mode:
            self.canvas.fit_to_view()
        # 拖动期间只出影调（跟手）；停手 160 ms 后再补观感层。
        if not with_color and (self._hue_layer is not None or self._sat_gains is not None):
            self._color_timer.start()
        # 示波器统计：只在**完整帧**（含颜色层）之后算，再延迟 150 ms。
        # ⚠ 拖动期间 `with_color=False` ⇒ 不启动；`_color_timer` 到点后补的那一帧
        #   才 `with_color=True` ⇒ 那时才排一次统计。这样热路径上一次都不算。
        if with_color:
            self._scope_timer.start()
        # 1:1 层跟着更新（拖曝光时块要用新参数重渲）。
        if self._highres.isVisible():
            self._sync_highres()

    # ==================================== 磁盘状态缓存（`acb/edit/state_cache.py`）
    # 三条不变量（改这里之前先看）：
    #   ① 命中与未命中的**渲染语义必须逐像素一致** ⇒ 恢复时只还原"解码结果 + 拟合层"，
    #      不重新实现任何渲染逻辑（`_finish_linear_load` 是两条路唯一的后续路径）；
    #   ② 写盘**永远在守护线程**（QThread 退出时会 abort，见 0xC0000409 老坑），
    #      且**从不 join**（关窗口/换图都不等）；
    #   ③ 任何缓存异常（磁盘满/无权限/半截文件）都**静默降级**为正常打开。
    def _preview_signature(self) -> str:
        """对"影响像素的一切"做 sha256（用户参数 + 拟合层**内容字节**）。

        ⚠⚠ **绝不能**用 `id()` / `hash()`：那些跨会话会变，而缓存要跨会话命中。
          全部走确定性的字节序列。
        ⚠ 精度必须与**落盘精度**一致，否则"存进去的签名"和"命中时算出的签名"
          永远对不上（预览缓存等于没有）：
            · `knots` 走 JSON（Python float = float64）⇒ 按 float64 取字节；
            · `hue_layer` / `look_lut` 在 `PreviewCache` 里按 **float32** 存取 ⇒ 按 float32 取字节。
        """
        try:
            params = self._params
            if params is None:
                return ""
            h = hashlib.sha256()
            h.update(b"acb-preview-v1")
            # ① 13 个面板参数（顺序 = ALL_FIELDS，避免字典顺序影响）
            for spec in ALL_FIELDS:
                h.update(spec.name.encode("ascii"))
                h.update(struct.pack("<d", float(getattr(params, spec.name))))
            # ② 白平衡基准（as-shot）：它决定"恒等"参考点 ⇒ 影响像素
            h.update(struct.pack("<d", float(params.as_shot_temperature or 0.0)))
            h.update(struct.pack("<d", float(params.as_shot_tint or 0.0)))
            # ③ 拟合层：按**内容字节**
            for tag, layer in (("knots", params.knots_array()),
                               ("hue", params.hue_layer_array())):
                h.update(tag.encode("ascii"))
                if layer is None:
                    h.update(b"\x00")
                    continue
                h.update(b"\x01")
                for arr in (layer[0], layer[1]):
                    a = np.ascontiguousarray(arr, dtype=np.float64)
                    h.update(struct.pack("<q", int(a.size)))
                    h.update(a.tobytes())
            lut = params.look_lut
            h.update(b"lut")
            if lut is None:
                h.update(b"\x00")
            else:
                a = np.ascontiguousarray(lut, dtype=np.float32)
                h.update(b"\x01")
                h.update(struct.pack("<q", int(a.size)))
                h.update(a.tobytes())
            h.update(struct.pack("<i", int(params.look_lut_radius or 0)))
            # ④ 用户曲线 / HSL / 旧饱和度层（都属于"影响像素的用户数据"）
            h.update(repr(sorted((params.curves or {}).items())).encode("utf-8"))
            h.update(repr(sorted((params.hsl or {}).items())).encode("utf-8"))
            h.update(repr(params.sat_gains).encode("utf-8"))
            # ⑤ 分辨率：预览是按"渲染长边"算 LUT 半径的，尺寸不同结果不同
            rgb = getattr(self._linear, "rgb", None)
            if rgb is not None and getattr(rgb, "ndim", 0) == 3:
                h.update(struct.pack("<ii", int(rgb.shape[1]), int(rgb.shape[0])))
            return h.hexdigest()
        except Exception as exc:  # noqa: BLE001 —— 签名算不出来只是"不缓存预览"
            log.debug("preview signature failed: %s", exc)
            return ""

    @staticmethod
    def _encode_png(image: QImage) -> bytes:
        """`QImage` → PNG 字节（无损 ⇒ 贴图与重渲染逐像素相同）。

        ⚠ PNG 编码留在**调用线程**（Qt 图像对象不跨线程使用），只有写盘进线程。
        """
        if image is None or image.isNull():
            return b""
        buf = QBuffer()
        if not buf.open(QIODevice.OpenModeFlag.WriteOnly):
            return b""
        try:
            if not image.save(buf, "PNG"):
                return b""
            return bytes(buf.data())
        finally:
            buf.close()

    def _try_restore_preview(self, state, signature: str) -> bool:
        """预览缓存命中就直接贴图（**跳过这次渲染**）。任何失败都返回 `False`。

        判据：签名一致（= 参数与拟合层都没变）且 PNG 能解码。
        ⚠ 失败**必须静默**降级成正常渲染 —— 图片打不开比慢 800 ms 严重得多。
        """
        try:
            png = getattr(state, "preview_png", None)
            if not png or not signature:
                return False
            if state.preview_sig != signature:
                return False
            image = QImage.fromData(png)
            if image is None or image.isNull():
                return False
        except Exception as exc:  # noqa: BLE001
            log.debug("preview cache decode failed: %s", exc)
            return False
        # ⚠ 必须统一成 `render_preview()` 的格式（RGB888）：PNG 解出来是 RGB32
        #   （4 字节/像素、多一个 alpha 字节），**像素一样但字节布局不同** ——
        #   任何按 `constBits()` 取字节的调用方（示波器/自检 hash/写盘）都会看到
        #   不同的东西，等于"同一张图两种内存形态"。转一次约 5 ms，换确定性。
        if image.format() != QImage.Format.Format_RGB888:
            image = image.convertToFormat(QImage.Format.Format_RGB888)
        self._present_image(image, with_color=True)
        return True

    def _reference_quantized(self) -> np.ndarray | None:
        """参考图（相机 JPEG，已转 sRGB）→ uint8（缓存里省 4 倍空间）。"""
        try:
            ref = self._reference_rgb01()
            if ref is None:
                return None
            return np.ascontiguousarray(
                np.clip(ref * 255.0 + 0.5, 0.0, 255.0).astype(np.uint8))
        except Exception as exc:  # noqa: BLE001
            log.debug("reference quantize failed: %s", exc)
            return None

    def _store_state_async(self, key: str, image: QImage, signature: str) -> None:
        """把"与用户参数无关"的重结果写进缓存（**守护线程**，失败静默）。

        存什么（见 `state_cache.PreviewState`）：线性图 + 矩阵 + 参考图(uint8)
        + knots + hue_layer + look_lut。**LUT 此刻通常还没到**（异步拟合 0.76–2.94 s），
        所以先存 `look_lut=None`，到货后再用 `update_fits()` 补进同一个条目。
        """
        linear = self._linear
        if not key or linear is None:
            return
        try:
            params = self._params
            state = PreviewState(
                key=key,
                path=str(self._current_path),
                stamp=tuple(getattr(self, "_cache_stamp", (0, 0))),
                linear_rgb=linear.rgb,
                matrix=linear.matrix,
                reference_u8=self._reference_quantized(),
                knots=None if params is None else params.knots_array(),
                hue_layer=None if params is None else params.hue_layer_array(),
                look_lut=None if params is None else params.look_lut,
                look_lut_radius=0,
            )
        except Exception as exc:  # noqa: BLE001
            log.debug("cache state build failed: %s", exc)
            return
        png = b""
        if signature:
            try:
                png = self._encode_png(image)
            except Exception as exc:  # noqa: BLE001 —— 编码失败只是"没有预览缓存"
                log.debug("preview png encode failed: %s", exc)
                png = b""
        cache = self._cache

        def _job() -> None:
            try:
                if not cache.store(state):
                    return
                if png:
                    cache.store_preview(key, png, signature)
            except Exception:  # noqa: BLE001 —— 写不进去不能影响编辑
                pass

        self._queue_cache_write(_job)

    def _store_preview_async(self, key: str, image: QImage, signature: str) -> None:
        """只更新"某个已有条目"的零参数预览（LUT 到货后重渲的那一帧）。

        ⚠ 编码在调用线程、写盘在守护线程；编码失败/条目不存在都静默跳过。
        """
        if not key or not signature or image is None or image.isNull():
            return
        try:
            png = self._encode_png(image)
        except Exception as exc:  # noqa: BLE001
            log.debug("preview png encode failed: %s", exc)
            return
        if not png:
            return
        cache = self._cache

        def _job() -> None:
            try:
                cache.store_preview(key, png, signature)
            except Exception:  # noqa: BLE001
                pass

        self._queue_cache_write(_job)

    def _queue_cache_write(self, job) -> None:
        """把一次写盘动作排进**串行**的守护线程（同一时刻只有一个写者）。

        为什么要串行：`store()` 是"临时目录 → 改名"，`store_preview()` /
        `update_fits()` 则是往**已有目录**里改文件 + 改 `meta.json`。两者并发会
        互相踩（改名的目录被删、meta 被覆盖成半截）。一个队列 + 一个线程就够了。
        ⚠ 线程**从不 join**：窗口关闭/换图时不等它（守护线程随进程退出被回收）。
        """
        with self._cache_lock:
            self._cache_jobs.append(job)
            writer = self._cache_writer
            if writer is not None and writer.is_alive():
                return
            writer = threading.Thread(
                target=self._drain_cache_jobs, daemon=True, name="acb-cache-writer")
            self._cache_writer = writer
            writer.start()

    def _drain_cache_jobs(self) -> None:
        """守护线程主体：串行执行排队的写盘动作。"""
        while True:
            with self._cache_lock:
                if not self._cache_jobs:
                    # ⚠ 必须**在锁内**把自己置空再退出：否则"我刚决定退出、还没真正
                    #   结束"的窗口里，`_queue_cache_write` 会看到 `is_alive() == True`
                    #   而不起新线程 —— 那条任务就永远压在队列里了（静默丢写）。
                    self._cache_writer = None
                    return
                job = self._cache_jobs.pop(0)
            try:
                job()
            except Exception:  # noqa: BLE001 —— 单个条目写失败不影响后面的
                pass

    def _queue_cache_lut(self, key: str, lut: np.ndarray) -> None:
        """LUT 到货 ⇒ 补进同一个条目（`update_fits`），**不整条重写**。

        ⚠ 必须等"这张图的写盘"落稳再补：`store()` 会先删旧目录再改名，此刻
          `update_fits` 写进去的 `lut.npy` 会随着旧目录一起被删掉。所以这里排队，
          由 `_flush_pending_lut` 在写者空闲后执行（150 ms 轮询一次，不阻塞界面）。
        """
        self._pending_lut = (key, np.ascontiguousarray(lut, dtype=np.float32))
        self._flush_pending_lut()

    def _flush_pending_lut(self) -> bool:
        """写者空闲就把待补的 LUT 排进去；否则让定时器再等一轮。"""
        item = self._pending_lut
        if item is None:
            self._pending_lut_timer.stop()
            return True
        writer = self._cache_writer
        if writer is not None and writer.is_alive():
            if not self._pending_lut_timer.isActive():
                self._pending_lut_timer.start()
            return False
        key, lut = item
        self._pending_lut = None
        self._pending_lut_timer.stop()
        cache = self._cache

        def _job() -> None:
            try:
                cache.update_fits(key, look_lut=lut)
            except Exception:  # noqa: BLE001
                pass

        self._queue_cache_write(_job)
        return True

    # ---------------------------------------------------- 示波器（task-8）
    def _refresh_scopes(self) -> None:
        """算一次直方图 / 矢量图统计（约 130 ms），并存进 `self._scopes`。

        ⚠ 口径**全部来自 `acb.edit.scopes`**：自己再写一份 Lab/对比度换算，
          必然与曲线横轴、管线实现漂移（界面上就是"直方图与曲线对不上"）。
        ⚠ 没图时**必须清空**（`None`），否则卡片会残留上一张的图形。
        """
        image = self.canvas.image()
        if image is None or image.isNull():
            self._scopes = None
            self._push_scopes()
            return
        try:
            from ..edit.scopes import compute_scopes

            converted = image.convertToFormat(QImage.Format.Format_RGB888)
            ptr = converted.constBits()
            ptr.setsize(converted.sizeInBytes())
            buf = np.frombuffer(bytes(ptr.asstring(converted.sizeInBytes())),
                                dtype=np.uint8)
            rows = buf.reshape(converted.height(), converted.bytesPerLine())
            rgb = rows[:, :converted.width() * 3].reshape(
                converted.height(), converted.width(), 3)
            self._scopes = compute_scopes(rgb)
        except Exception as exc:  # noqa: BLE001 —— 统计失败不该让界面崩
            log.warning(T("示波器统计失败：%s"), exc)
            self._scopes = None
        self._push_scopes()

    def _push_scopes(self) -> None:
        """把 `_scopes` 分发给曲线页背景 + 两个观察卡片（由主窗口转发）。"""
        editor = getattr(self, "curve_editor", None)
        if editor is not None:
            editor.set_scope(self._scopes)
        self.sig_scopes_changed.emit()

    def _curve_hist_key(self) -> str:
        """当前曲线类型对应的背景直方图键（`CURVE_HIST_KEY`）。"""
        try:
            from ..edit.scopes import CURVE_HIST_KEY

            return CURVE_HIST_KEY.get(getattr(self, "_curve_key", "LTL"), "luma")
        except Exception:  # noqa: BLE001
            return "luma"

    def _curve_histogram(self):
        """当前曲线类型要画的背景直方图数组（无数据时 `None`）。"""
        if not self._scopes:
            return None
        return self._scopes.get(self._curve_hist_key())

    def _start_linear_load(self, path: str) -> None:
        """启动显影：**先查磁盘缓存**，命中就直接恢复（约 0.2 s）；否则后台解码（约 380 ms）。

        ⚠ 命中判断必须在**启动后台解码线程之前** —— 否则线程照跑，缓存一点用没有。
        """
        self._load_token += 1
        token = self._load_token
        # 键 = (绝对路径, mtime_ns, size)：文件被覆盖/替换/另存就自然失效。
        try:
            key, stamp = entry_key(path)
        except Exception:  # noqa: BLE001 —— 算不出键只影响缓存，不影响打开
            key, stamp = "", (0, 0)
        self._cache_key = key
        self._cache_stamp = stamp
        if key and self._restore_from_cache(token, key):
            return
        worker = LinearImageLoader(self._load_token, path)
        worker.sig_done.connect(self._on_linear_done)
        worker.sig_failed.connect(self._on_linear_failed)
        worker.sig_color_space.connect(self._on_reference_space)
        worker.finished.connect(worker.deleteLater)
        # ⚠ 必须持有引用：Python 侧被 GC 掉而线程还在跑 ⇒ "Destroyed while running" 崩溃。
        self._loader = worker
        worker.start()

    @staticmethod
    def _linear_image_from_rgb(rgb, matrix=None) -> LinearImage:
        """缓存里的 float 线性 → `LinearImage`（u16 按**同一口径**量化）。

        ⚠⚠ 缓存的 `rgb` 已经是 `linear_from_camera()` 的产物：**高光保色相归一
          （>1 按像素峰值等比压回）已经做过了，这里绝不能再来一次** ——
          再压一次会让同一张图的高光比重新打开时更暗，而且与未命中路径不一致。
          所以只复现它**最后一步**的量化，表达式逐字照抄，保证 u16 逐位相同：
          `np.clip(rgb * 65535.0 + 0.5, 0.0, 65535.0).astype(np.uint16)`
        """
        arr = np.ascontiguousarray(np.asarray(rgb, dtype=np.float32))
        if arr.ndim != 3 or arr.shape[2] < 3:
            raise ValueError("linear_rgb expected HxWx3")
        if arr.shape[2] != 3:
            arr = np.ascontiguousarray(arr[..., :3], dtype=np.float32)
        u16 = np.clip(arr * 65535.0 + 0.5, 0.0, 65535.0).astype(np.uint16)
        return LinearImage(
            rgb=arr,
            u16=np.ascontiguousarray(u16),
            matrix=None if matrix is None else np.asarray(matrix, dtype=np.float32),
        )

    def _restore_from_cache(self, token: int, key: str) -> bool:
        """命中缓存 ⇒ 直接从磁盘恢复（**不解码、不拟合**）。返回是否命中。

        命中判据由 `acb/edit/state_cache.py` 负责（键含 mtime/size、格式版本一致、
        线性图非空）。**这里任何异常都静默降级为正常解码** —— 缓存只是加速器，
          不能成为"打不开图"的新失败面（磁盘满 / 半截文件 / 权限）。
        """
        try:
            state = self._cache.load(key)
        except Exception as exc:  # noqa: BLE001 —— 缓存坏了就当没命中
            log.debug("preview cache load failed: %s", exc)
            return False
        if state is None or state.linear_rgb is None:
            return False
        try:
            image = self._linear_image_from_rgb(state.linear_rgb, state.matrix)
        except Exception as exc:  # noqa: BLE001 —— 载荷不合法同样当没命中
            log.debug("preview cache payload invalid: %s", exc)
            return False
        if token != self._load_token:
            return False
        self._finish_linear_load(image, cached_state=state)
        return True

    def _on_linear_done(self, token: int, image) -> None:
        if token != self._load_token:
            return          # 过期结果：丢弃（不 terminate，见 `worker.py` 的说明）
        self._finish_linear_load(image)

    def _finish_linear_load(self, image, cached_state=None) -> None:
        """拿到线性图之后的**全部后续逻辑**（后台解码 / 缓存命中**共用这一段**）。

        ⚠⚠ 为什么必须只有一份：两条路要干的事**完全一样** —— 构造 `EditParams`
          → 灌拟合层 → 白平衡 → 读侧车 → LUT → 面板 → 渲染。复制一份"恢复版"
          必然与这里漂移，那正是"缓存命中后画面和重新打开不一样"这类最难查的 bug。
          `cached_state` 只决定**拟合层从哪儿来**：
            · `None`     → 本图现场拟合（影调 / 12×3 观感层 / LUT）；
            · 非 `None`  → 直接用缓存里的 `knots` / `hue_layer` / `look_lut`，
                           **跳过三条拟合**（那是 0.3–3 s 的纯浪费）。
        """
        self._linear = image
        self._linear_error = ""
        hit = cached_state is not None
        # 换图 ⇒ 上一张的 LUT 拟合结果必须作废。token 只是保险，**这里必须清掉 job**：
        # 命中路径不再启动新 job，若不清，100 ms 轮询会把**上一张**的 LUT 贴到这张图上。
        self._look_token += 1
        self._look_job = None
        self._look_timer.stop()
        # ============ 参数唯一真源的**建立点**（task-6，lead 指定的顺序）============
        # 顺序必须是：解码 → 拟合 knots/hue → 构造 EditParams → 才允许用户动滑杆。
        # ⚠ 拟合层是 `_params` 的一部分（不是"另一份状态"）：如果先让用户动滑杆
        #   再拟合，拟合结果会把用户的调整覆盖掉；反过来如果滑杆回调里重新拟合，
        #   用户的调整同样会被冲掉。所以**只在这里拟合一次**，之后滑杆回调只
        #   `setattr(self._params, name, value)`。
        # ⚠ 保留用户已有的面板参数（读侧车/上一个打开流程设的），只重置拟合层：
        #   直接 `EditParams()` 会把用户刚读进来的对比度等冲成默认。
        previous_params = self._params
        new_params = EditParams()
        for spec in ALL_FIELDS:
            if previous_params is not None:
                setattr(new_params, spec.name, float(getattr(previous_params, spec.name)))
        new_params.as_shot_temperature = getattr(
            previous_params, "as_shot_temperature", None) if previous_params else None
        new_params.as_shot_tint = getattr(previous_params, "as_shot_tint", 0.0) \
            if previous_params else 0.0
        # 点曲线是**用户数据**，不随拟合重置。
        if previous_params is not None:
            new_params.curve_points = previous_params.curve_points
        self._params = new_params
        # 基线影调：从**本图的线性值**与**相机 JPEG** 估一条单调传递函数。
        # 估不出来就退回裸 sRGB 曲线（`knots=None`）——那时画面偏平，属已知降级。
        self._tone_knots = None
        self._sat_gains = None
        self._hue_layer = None
        if hit:
            # ① 拟合层直接取缓存 ⇒ **不重拟合**（影调 / 观感层 / LUT 三条全跳过）。
            #    `reference01` 留在 None：命中时不需要参考图，连 `_reference_rgb01()`
            #    的那 20–30 ms 换算也省掉（它只服务拟合）。
            try:
                if cached_state.knots is not None:
                    self._params.knots = _as_lists(cached_state.knots)
                if cached_state.hue_layer is not None:
                    self._params.hue_layer = _as_lists(cached_state.hue_layer)
            except Exception as exc:  # noqa: BLE001 —— 拟合层坏了就退化成"没拟合层"
                log.debug("cached fits unusable: %s", exc)
            reference01 = None
        else:
            reference01 = self._reference_rgb01()
            # ① 基线影调曲线：**不受 `ENABLE_FITTED_LOOK` 控制**。没有它，画面就是裸 sRGB
            #    编码（偏平、与相机差得远），而相机匹配的核心就在这条曲线上。
            if reference01 is not None:
                try:
                    self._tone_knots = estimate_tone_curve(image.rgb, reference01)
                except Exception:  # noqa: BLE001 —— 估不出曲线不该让打开失败
                    self._tone_knots = None
            if self.ENABLE_FITTED_LOOK and reference01 is not None \
                    and self._tone_knots is not None:
                # ② 观感层（12 扇区色相 + 逐扇区饱和度增益）。
                # 要拿"我们按拟合曲线渲染出来的图"当输入，所以先渲一次再估。
                # ⚠ **必须用 EV=0**：相机 JPEG 对应相机默认曝光，而侧车可能存着用户上次的
                #   曝光（实测 850D 是 -1.05 EV）。按当前曝光去比就是把压暗的图跟正常曝光的
                #   参考图对齐 —— 闸门会正确拒绝、观感层永远不生效（2026-10-18 实测到）。
                #   观感层是"渲染的属性"，与用户选多少曝光无关，所以固定在 EV=0 估。
                # ⚠ **估的输入必须等于应用的输入**：只叠影调（不叠饱和度层）⇒ 这里也只拿
                #   影调渲染去估。两层叠加会重复校正（实测 dE76 9.21→11.57）。
                try:
                    ours = render_preview(image, exposure_ev=0.0, knots=self._tone_knots)
                    self._hue_layer = estimate_hue_layer(
                        self._qimage_to_rgb01(ours), reference01
                    )
                except Exception:  # noqa: BLE001
                    self._hue_layer = None
        # 拟合层灌进 `_params` 之后，再按 as-shot 色温初始化白平衡（**恒等**）。
        self._init_white_balance()
        # ③ 再读侧车：用户上次存的参数（含曲线/观感层）覆盖掉默认值。
        #    ⚠ 顺序不能颠倒：侧车里的观感层是"用户上次看到的样子"，
        #      必须在拟合完成之后覆盖，否则会被本次拟合结果盖掉。
        #    ⚠ 命中时这一步**照常做**：滑杆值是用户数据，缓存里没有。
        self._apply_sidecar_params(self._current_path)
        if hit:
            # ④ LUT 观感层也直接取缓存 —— **不再启动拟合**（否则又白跑 0.76–2.94 s）。
            try:
                if cached_state.look_lut is not None:
                    self._params.look_lut = np.asarray(
                        cached_state.look_lut, dtype=np.float32)
                    self._params.look_lut_radius = int(cached_state.look_lut_radius or 0)
            except Exception as exc:  # noqa: BLE001
                log.debug("cached look lut unusable: %s", exc)
        else:
            # ④ 3D LUT 观感层（相机匹配）：**必须在侧车之后**才开始 —— LUT 与影调曲线
            #    耦合，而侧车里的 `knots` 会覆盖开图时拟合的那份；顺序错了拟合出来的
            #    LUT 会对着"另一条曲线"的渲染去匹配，颜色越修越偏。
            #    拟合 0.76–2.94 s ⇒ 后台线程；到货前先用 12×3 观感层顶上
            #    （两者都是"像相机"的近似），到货后再换（见 `_poll_look_fit`）。
            self._start_look_fit(reference01)
        # 面板滑杆跟上 `_params`（不发信号，避免把"打开"算成"改动"）。
        self._apply_params_to_ui()
        signature = self._preview_signature()
        # 预览缓存：签名 = "影响像素的一切"。对得上就直接贴图，**省掉这次渲染**。
        if hit and self._try_restore_preview(cached_state, signature):
            return
        rendered = self._render_linear(with_color=True)
        if rendered is None:
            return
        if hit:
            # 状态本来就在盘上（命中），只有"这次渲染"的预览可能需要更新。
            self._store_preview_async(self._cache_key, rendered, signature)
        else:
            self._store_state_async(self._cache_key, rendered, signature)

    # ---- 3D LUT 观感层（相机匹配）
    def _start_look_fit(self, reference01) -> None:
        """后台拟合 LUT 观感层。输入 = **EV=0 的仅影调渲染** + 相机 JPEG。

        ⚠ 用 EV=0 的理由与 `estimate_hue_layer` 完全相同：观感层是"渲染的属性"，
          与用户选多少曝光无关；按当前曝光去比会把压暗的图跟正常曝光的参考对齐。
        ⚠ 影调渲染（174 ms）放在 UI 线程做、"拟合"放后台：`render_preview` 返回
          `QImage`，跨线程使用 Qt 对象不是好习惯；而拟合只需要两个小数组（512²）。
        """
        if not self.ENABLE_FITTED_LOOK or reference01 is None:
            return
        if not lookfit_enabled():
            return          # LUT 观感层总开关关着：连"仅影调渲染 + 起线程"都不做
        if self._linear is None or self._tone_knots is None:
            return
        try:
            tone = render_preview(self._linear, exposure_ev=0.0, knots=self._tone_knots)
            inputs = prepare_fit_inputs(self._qimage_to_rgb01(tone), reference01)
        except Exception:  # noqa: BLE001 —— 拟合输入准备失败就保持 12×3 观感层
            inputs = None
        if inputs is None:
            return
        self._look_token += 1
        # 记下"这次拟合是为哪张图"：LUT 是 0.76–2.94 s 后才到的，期间用户可能已经切图。
        # 到货时按这个键写缓存（`update_fits`），而不是按"当前的"键 —— 否则会把 A 的
        # LUT 补进 B 的条目，B 下次命中就带着别人的观感层。
        self._look_key = self._cache_key
        # 带上现用的观感层：后台会在"同图"上比较 LUT 与它的 dE，LUT 不更优就退回旧层
        # （逐图择优闸门，见 `lookfit.fit_from_prepared` 的第三道门）。
        self._look_job = LookFitJob(inputs[0], inputs[1], self._hue_layer)
        if not self._look_timer.isActive():
            self._look_timer.start()

    def _poll_look_fit(self) -> None:
        """轮询后台拟合结果（100 ms 一次）。出结果就换层，被拒就保持现状。

        为什么用轮询而不是信号槽：见 `lookfit.LookFitJob` 的注释 —— 拟合跑在
        **守护线程**里（QThread 退出时还在跑会 abort；而这段 CG 拟合 0.5–3 s
        无法中途打断）。轮询让退出永远不用等、也不会崩。
        """
        job = self._look_job
        if job is None:
            self._look_timer.stop()
            return
        done, lut = job.take()
        if not done:
            return
        self._look_timer.stop()
        self._look_job = None
        self._look_elapsed_ms = job.elapsed_ms
        if lut is None:
            # 闸门拒绝（拟合不可信 / 中性轴不合格）= **正常降级**，继续用 12×3 观感层
            return
        if self._params is None or self._linear is None:
            return
        self._params.look_lut = lut
        self._params.look_lut_radius = 0        # 0 = 管线按渲染长边自动算
        rendered = self._render_linear(with_color=True)
        if self._highres.isVisible():
            self._sync_highres()
        # LUT 是**后到的**：它不在开图那次 `store()` 里 ⇒ 补进同一个条目，不整条重写。
        # ⚠ 只有"还是这张图、且用户没改过参数"时才补：否则预览签名对不上，写进去
        #   也是永远命中不了的垃圾（4–6 MB）。状态（LUT）本身与用户参数无关，照补。
        key = self._look_key
        if not key or key != self._cache_key:
            return
        self._queue_cache_lut(key, lut)
        if rendered is not None and not self._dirty:
            self._store_preview_async(key, rendered, self._preview_signature())

    # ---- as-shot 色温
    #: exiftool 里可能承载"拍摄色温"的 tag（按优先级）。与
    #: `acb/ai/guardrails.py::AS_SHOT_TAG_ORDER` 同源，但这里**不 import 那个模块**
    #: （它挂着 AI 校验链路的依赖，UI 层只为一个 tag 名去拉一整套不划算）。
    AS_SHOT_TAGS: tuple[str, ...] = (
        "ColorTemperature", "Temperature", "LightSourceTemperature",
    )

    def _init_white_balance(self) -> None:
        """读拍摄色温并把白平衡设成**恒等**（temperature = as_shot，tint = 0）。

        ⚠ "恒等"是硬要求：打开照片时画面必须与"没有白平衡这几个参数"时
          **逐像素相同**。管线的恒等条件是 `temperature == base_temperature`
          且 `tint == 0`（见 `acb/edit/params.py::wb_adjustment`）。
          读不到 as-shot 就让 `as_shot_temperature = None`，管线按 5500 当基准，
          而我们把 `temperature` 也设成 5500 ⇒ 依然恒等。
        """
        as_shot = self._read_as_shot_temperature()
        self._params.as_shot_temperature = as_shot
        self._params.as_shot_tint = 0.0
        self._params.temperature = clamp_value(
            "temperature", 5500.0 if as_shot is None else as_shot)
        self._params.tint = 0.0

    def _read_as_shot_temperature(self) -> float | None:
        """用 exiftool 读拍摄色温；读不到返回 `None`（**不猜**）。

        ⚠ 结果按 `entry_key()`（路径 + mtime + 大小）在**会话内**缓存：exiftool 每次
          要 spawn 一个 Perl 进程（本机实测 **302 ms**），而拍摄色温不随编辑变化。
          切回同一张图时再付这 300 ms，会把"缓存命中 ≈ 0.2 s"直接顶到 0.5 s ——
          缓存省下的大头（解码+拟合+渲染 1.4 s）就被这一项吃掉 1/5。
        ⚠ 只缓存**确定的结果**：拿到的色温、以及"本机没有 exiftool"（这两者不会变）。
          超时/解析失败**不缓存**（那是暂时性失败，不该被永久记住）。
        """
        path = self._current_path
        if not path:
            return None
        try:
            key, _stamp = entry_key(path)
        except Exception:  # noqa: BLE001
            key = ""
        if key and key in self._as_shot_cache:
            return self._as_shot_cache[key]
        value, cacheable = self._probe_as_shot_temperature(path)
        if cacheable and key:
            self._as_shot_cache[key] = value
        return value

    def _probe_as_shot_temperature(self, path: str) -> tuple[float | None, bool]:
        """真正去问 exiftool。返回 `(色温或 None, 该结果是否可以记住)`。"""
        try:
            from subprocess import run as _run

            # 复用项目已有的探测（缓存过，不会每次都扫盘）
            from ..paths import find_exiftool

            exe = find_exiftool()
            if exe is None:
                return None, True      # 本机没有 exiftool：本会话内不会突然出现
            args = [str(exe), "-n", "-s", "-s", "-s"]
            for tag in self.AS_SHOT_TAGS:
                args.append("-" + tag)
            args.append(str(path))
            proc = _run(args, capture_output=True, text=True, timeout=8)
            if proc.returncode != 0:
                return None, False
            for line in (proc.stdout or "").splitlines():
                line = line.strip()
                if not line or line in ("-", "0"):
                    continue
                try:
                    value = float(line)
                except ValueError:
                    continue
                if 1000.0 <= value <= 100000.0:
                    return value, True
        except Exception:  # noqa: BLE001 —— 读不到就当没有，绝不阻塞打开
            return None, False
        return None, False

    @staticmethod
    def _qimage_from_rgb01(arr: np.ndarray) -> QImage:
        """float32 RGB 0–1 → `QImage`（8 bit）。"""
        u8 = np.ascontiguousarray(np.clip(arr * 255.0 + 0.5, 0.0, 255.0).astype(np.uint8))
        h, w = u8.shape[:2]
        return QImage(u8.data, w, h, 3 * w, QImage.Format.Format_RGB888).copy()

    def _reference_rgb01(self) -> np.ndarray | None:
        """参考图（相机 JPEG）→ float RGB 0–1，**已按它自己的色彩空间转到 sRGB**。

        ⚠ 这是拟合的真值入口。佳能可以把嵌入 JPEG 存成 Adobe RGB（实测 R5m2 与部分
          850D 都是），当 sRGB 用会让拟合朝"更艳"的方向跑，越调越偏。
        """
        if self._reference is None:
            return None
        arr = self._qimage_to_rgb01(self._reference)
        if self._reference_space == "AdobeRGB":
            return adobe_rgb_to_srgb(arr)
        return arr

    @staticmethod
    def _qimage_to_rgb01(image: QImage) -> np.ndarray:
        """`QImage` → float32 RGB 0–1（参考图本身就是 8 bit，按 8 bit 读）。"""
        converted = image.convertToFormat(QImage.Format.Format_RGB888)
        ptr = converted.constBits()
        ptr.setsize(converted.sizeInBytes())
        buf = np.frombuffer(bytes(ptr.asstring(converted.sizeInBytes())), dtype=np.uint8)
        rows = buf.reshape(converted.height(), converted.bytesPerLine())
        rows = rows[:, : converted.width() * 3].reshape(
            converted.height(), converted.width(), 3
        )
        return rows.astype(np.float32) / np.float32(255.0)

    def _on_reference_space(self, token: int, space: str) -> None:
        """后台线程报来参考图的色彩空间（比解码先到，所以拟合时就已经是正确的）。

        ⚠ 佳能可以把嵌入 JPEG 存成 Adobe RGB，而嵌入 JPEG **自身没有 ICC、也没有
           EXIF ColorSpace**（只记在 MakerNotes 里）⇒ 只能靠 exiftool 在后台读。
          这里收到后顺便把**已显示的首帧**也换成正确色彩空间，避免前几百毫秒偏色。
        """
        if token != self._load_token or space == self._reference_space:
            return
        self._reference_space = space
        if self._reference is not None and space != "sRGB" and self._linear is None:
            try:
                self.canvas.set_image(
                    self._qimage_from_rgb01(
                        adobe_rgb_to_srgb(self._qimage_to_rgb01(self._reference))
                    )
                )
            except Exception:  # noqa: BLE001
                pass

    def _on_linear_failed(self, token: int, message: str) -> None:
        if token != self._load_token:
            return
        self._linear = None
        self._linear_error = message
        self.sig_hint.emit(T("显影失败：{0}").format(message))

    # ------------------------------------------------- XMP 侧车（读回已存参数）
    @staticmethod
    def _candidate_sidecars(raw_path: Path) -> list[Path]:
        """XMP 侧车的候选路径，顺序与 `acb/xmp/writer.py:sidecar_path_for` 一致：

        普通 RAW 用 `同名.xmp`；DNG 用的是**内嵌 XMP**，侧车名是 `<原名>.DNG.xmp`。
        两者都试，命中即用。
        """
        return [raw_path.with_suffix(".xmp"), Path(str(raw_path) + ".xmp")]

    def _apply_sidecar_exposure(self, path: str) -> None:
        """读侧车里的 `crs:Exposure2012` 并套到滑杆上（读不到就**归零**）。

        ⚠ 为什么读不到必须归零：否则打开一张没有侧车的图时，会把上一张的曝光带过来，
          而界面上没有任何提示 —— 用户会以为"这张图的参数就是这样"。
        """
        raw_path = Path(path)
        document = None
        sidecar: Path | None = None
        for cand in self._candidate_sidecars(raw_path):
            if not cand.is_file():
                continue
            try:
                document = read_xmp_file(cand)
                sidecar = cand
                break
            except Exception:  # noqa: BLE001 —— 侧车坏了不该拦住宿主照片
                document = None
        ev = 0.0
        if document is not None:
            try:
                raw_ev = document.crs_raw().get("Exposure2012")
                if raw_ev is not None:
                    ev = float(raw_ev)
            except Exception:  # noqa: BLE001 —— 值写坏了就当没有
                ev = 0.0
        ev = max(-5.0, min(5.0, ev))
        # 「效果」三项也读回来（字段名见 `_collect_edit_params` 的说明）。
        # ⚠ 用 `_applying_program` 包住：读侧车是程序化设值，不算用户改动。
        self._applying_program = True
        try:
            for attr, field_name, top in (
                ("chroma_nr", "ColorNoiseReduction", 100.0),
                ("luma_nr", "LuminanceSmoothing", 100.0),
                ("sharpen", "Sharpness", 100.0),   # UI 上限 100（XMP 允许 150）
            ):
                control = getattr(self, attr, None)
                if control is None:
                    continue
                saved = 0
                if document is not None:
                    try:
                        raw_v = document.crs_raw().get(field_name)
                        if raw_v is not None:
                            saved = float(raw_v)
                    except Exception:  # noqa: BLE001 —— 值写坏了就当 0
                        saved = 0.0
                control.set_value(max(0.0, min(top, saved)))
        finally:
            self._applying_program = False
        # 用 `SliderSpin` 的接口设值（会**吸附到 0.05 格**并同步数值框），
        # 且 `notify=True` 会触发一次 `_on_exposure_changed` → `_render_linear`
        # （此时缓存可能还没好，那一支会给出"正在解码"的提示，正好）。
        # ⚠ 以前写的是 `slider_exposure.setValue(int(ev*100))` —— 那是"100 格/EV"
        #   的旧刻度；`SliderSpin` 是 **20 格/EV**（0.05 一档），直接搬会大 5 倍。
        # ⚠ 用 `_applying_program` 包住：读侧车是**程序化设值**，不能算成用户改动
        #   （否则一打开就显示"有未保存修改"）。
        self._applying_program = True
        try:
            self.exposure.set_value(ev, notify=True)
        finally:
            self._applying_program = False
        self._dirty = False             # 刚读回来的状态就是"没有未保存改动"
        if sidecar is not None and abs(ev) > 0.005:
            self.sig_hint.emit(
                T("已读取侧车参数：{0}（曝光 {1} EV）").format(sidecar.name, f"{ev:+.2f}")
            )

    def _apply_sidecar_params(self, path: str) -> None:
        """读侧车里的**完整参数**并灌进 `_params`（task-6 的主入口）。

        两级回退（lead 2026-10-18 指定）：
          ① `acb:Params` 私有通道（`read_app_params`）—— 无损，含拟合层与曲线；
          ② `EditParams.from_crs_params(doc.crs_raw())` —— 只有 ACR 子集。
        都没有 ⇒ 保持 `_params` 现状（全默认 + 打开时拟合出来的 knots/hue）。

        ⚠ 为什么读不到必须归零：否则打开一张没有侧车的图时，会把上一张的参数
          带过来，而界面上没有任何提示 —— 用户会以为"这张图的参数就是这样"。
          所以**面板参数**在没侧车时一律复位到默认（拟合层另行由打开流程灌）。
        ⚠ 必须在 `_on_linear_done` 拟合完之后调用：拟合层是 `_params` 的一部分，
          反过来（先读侧车再拟合）会把侧车里的观感层冲掉。
        """
        raw_path = Path(path)
        document = None
        sidecar: Path | None = None
        # 注意候选路径不止 `.xmp`（大写扩展名 / ACR 的另一种命名），沿用原探测。
        for cand in self._candidate_sidecars(raw_path):
            if not cand.is_file():
                continue
            try:
                document = read_xmp_file(cand)
                sidecar = cand
                break
            except Exception:  # noqa: BLE001 —— 侧车坏了不该拦住宿主照片
                document = None
        loaded: EditParams | None = None
        if document is not None:
            loaded = self._readback_app_params(document)
            if loaded is None:
                try:
                    crs = document.crs_raw()
                except Exception:  # noqa: BLE001
                    crs = {}
                if crs:
                    try:
                        loaded = EditParams.from_crs_params(crs)
                    except Exception:  # noqa: BLE001
                        loaded = None
        self._applying_program = True
        try:
            if loaded is None:
                # 没有侧车 ⇒ 面板参数回到默认（拟合层保留！）。
                for spec in ALL_FIELDS:
                    setattr(self._params, spec.name, float(spec.default))
                # 白平衡回到恒等（as-shot）
                self._params.temperature = clamp_value(
                    "temperature", self._params.base_temperature())
                self._params.tint = 0.0
            else:
                # 侧车有的就覆盖；**拟合层只在侧车没带时才保留**（带了就用侧车的，
                # 否则用户上次的观感层调不回来）。
                for spec in ALL_FIELDS:
                    setattr(self._params, spec.name,
                            float(getattr(loaded, spec.name)))
                if loaded.as_shot_temperature is not None:
                    self._params.as_shot_temperature = loaded.as_shot_temperature
                if loaded.knots is not None:
                    self._params.knots = loaded.knots
                if loaded.hue_layer is not None:
                    self._params.hue_layer = loaded.hue_layer
                if loaded.sat_gains is not None:
                    self._params.sat_gains = loaded.sat_gains
                if loaded.curve_points:
                    self._params.curve_points = loaded.curve_points
            self._apply_params_to_ui()
        finally:
            self._applying_program = False
        self._dirty = False             # 刚读回来的状态就是"没有未保存改动"
        if sidecar is not None:
            self.sig_hint.emit(
                T("已读取侧车参数：{0}（曝光 {1} EV）").format(
                    sidecar.name, f"{self._params.exposure:+.2f}")
            )

    # 导轨视图工具（`main_window` 把「放大 / 缩小」按钮指到这里）。
    # ⚠ 这三条是**一次性动作**（双击适应窗口、其它入口用），
    #   与「模态工具」（`set_view_tool`）是两回事，不要混。
    def zoom_in(self) -> None:
        self.canvas.zoom_in()
        self._sync_highres()
    def zoom_out(self) -> None:
        self.canvas.zoom_out()
        self._sync_highres()

    def fit_view(self) -> None:
        self.canvas.fit_to_view()
        self._sync_highres()

    # 模态视图工具（用户 2026-10-18 要求，ACR 式：选中 → 在图上操作 → 再点取消）
    _VIEW_TOOL_HINTS = {
        "zoom_in": "放大工具：在画面上单击放大（拖动仍是平移），再点一次取消",
        "zoom_out": "缩小工具：在画面上单击缩小（拖动仍是平移），再点一次取消",
        "pan": "抓手工具：在画面上拖动平移，再点一次取消",
        "none": "已退出视图工具，恢复默认（滚轮缩放、拖动平移）",
    }

    def set_view_tool(self, tool: str) -> None:
        """切换画布的模态视图工具，并在状态栏说明当前状态。

        ⚠ 只转调画布 + 给提示，**不改任何编辑参数**（与设置页签无关）。
        """
        self.canvas.set_tool(tool)
        hint = self._VIEW_TOOL_HINTS.get(self.canvas.tool())
        if hint:
            self.sig_hint.emit(T(hint))

    # ------------------------------------------------------------ 1:1 分块渲染
    def _on_canvas_view_moved(self) -> None:
        """画布**平移** ⇒ 让 1:1 叠加层为新视口请求瓦片。

        ⚠ 之前只有 `sig_view_changed`（缩放）会走到 `sync_geometry()`，
          平移完全不通知叠加层 ⇒ 移出已渲染区域后，那一半视口露出的就是
          2048 预览层的最近邻放大（用户看到的马赛克 + 水平直缝）。
        """
        try:
            self._highres.sync_geometry()
        except Exception:  # noqa: BLE001
            pass

    def _on_canvas_zoom_changed(self, zoom: float) -> None:
        """画布倍率变化 ⇒ 决定 1:1 叠加层开不开、请求哪几块。

        ⚠ 只有 `zoom > PRELOAD_ZOOM` 才启动全分辨率（271 MB 的解码不能随便触发）；
          缩回去立刻隐藏叠加层，但**不释放**——用户往往在 1:1 附近来回看，
          每次进出都重解 1.3 s 无法接受。释放发生在**换图 / 取消 / 关闭**时。
        """
        self._sync_highres()

    def _sync_highres(self) -> None:
        if self._linear is None or not self._current_path:
            self._highres.setVisible(False)
            return
        zoom = float(self.canvas.zoom())
        if zoom <= PRELOAD_ZOOM:
            # 缩小回适应窗口：叠加层隐藏（露出下面那张跟手的 2048 预览）。
            self._highres.setVisible(False)
            return
        params = dict(
            exposure_ev=self._exposure_ev,
            knots=self._tone_knots,
            sat_gains=self._sat_gains,
            hue_layer=self._hue_layer,
            # 1:1 分块也要用同一个 LUT：否则放大后颜色与整幅预览不一致（跳色）。
            # 半径不用在这里算 —— `render_region` 会按**全图长边**补（块边长是 512，
            # 按块算会得到半径 1，画面上就是"放大后颜色变了"）。
            look_lut=self._params.look_lut,
        )
        if self._highres._src_path != self._current_path:
            self._highres.load(self._current_path, params)
        else:
            # 同一张：只更新参数（拖曝光时块要重渲）与可见区域。
            self._highres.set_params(**params)
        self._highres.sync_geometry()
        self._highres.setVisible(True)
        self._highres.update()

    def _on_highres_status(self, status: str) -> None:
        """1:1 层状态 → 状态栏（用户必须知道"正在解全分辨率"这件事）。"""
        if status == "loading":
            self.sig_hint.emit(T("正在解码全分辨率图像（1:1 查看）…"))
        elif status == "ready":
            size = self._highres.image_size()
            if size:
                self.sig_hint.emit(
                    T("全分辨率已就绪（{0}×{1}），放大查看即为真实像素").format(
                        size[0], size[1]
                    )
                )
        elif status == "failed":
            # 失败就老实退回 2048 放大（不是空白），并说明。
            self._highres.setVisible(False)
            self.sig_hint.emit(T("全分辨率解码失败，已退回预览缩放显示。"))

    def release_highres(self) -> None:
        """释放全分辨率缓冲（**换图 / 取消 / 关闭时调用**，约 271 MB）。"""
        self._highres.release()

    # ------------------------------------------------------------------ 行为
    def _on_placeholder_clicked(self) -> None:
        """骨架阶段遗留的兜底：不做事，但**必须给回应**（否则像坏按钮）。

        2026-10-18 起三个收尾按钮都接了真逻辑，这里只剩极端情况的兜底。
        """
        self.sig_hint.emit(T("RAW 编辑模块尚未接入，这里是预留按钮。"))

    # ------------------------------------------------- 取消 / 保存 / 导出
    def _on_cancel_clicked(self) -> None:
        """取消 = **丢弃本次修改并退出**（用户 2026-10-18 定义）。

        与保存状态联动（task-4 要求）：
          · **有未保存改动** → 弹确认「放弃未保存的修改？」（可选：保存/放弃/继续编辑）
          · **没有改动** → 直接丢弃退出，不打扰用户
        """
        from PyQt6.QtWidgets import QMessageBox

        if self._dirty:
            box = QMessageBox(self)
            box.setWindowTitle(T("放弃未保存的修改？"))
            # ⚠ 用 `TF` 风格的 `.format` 走 T：这里的文案是**带格式**的，
            #   i18n 扫描认 `T("字面量")`，所以整句必须写成字面量。
            box.setText(T("这张照片有未保存的修改。"))
            box.setInformativeText(T("保存后退出，还是直接放弃这些修改？"))
            btn_save = box.addButton(T("保存并退出"), QMessageBox.ButtonRole.AcceptRole)
            btn_discard = box.addButton(T("放弃修改"), QMessageBox.ButtonRole.DestructiveRole)
            box.addButton(T("继续编辑"), QMessageBox.ButtonRole.RejectRole)
            box.exec()
            clicked = box.clickedButton()
            if clicked is btn_save:
                self._on_save_clicked()     # 走同一条保存路径（含读回校验）
                return
            if clicked is not btn_discard:
                return                      # 继续编辑 / 关掉对话框：什么都不做
        self._finish_current_edit(kind="discarded")
        self.sig_hint.emit(T("已放弃本次修改。"))

    def _on_save_clicked(self) -> None:
        """保存 = **把当前编辑参数写回侧车/内嵌 XMP，然后结束这张图的编辑**。

        ⚠⚠ 「已保存」**必须以磁盘读回成功为准**：写完之后重新 `read_xmp_file()`
          读一遍，比对刚写的值。只看"函数没抛异常"是不够的 —— 那正是本项目
          反复强调的静默失败面（ACR 静默忽略未知字段 / 写了个没人读的文件）。
          读回不一致就**按失败报**，并说明不一致在哪。
        ⚠ **失败时不移除**：停在这张图上让用户能看到错误并重试 ——
          "看起来结束了但其实没存"比报错严重得多。
        """
        if not self._current_path:
            self.sig_hint.emit(T("还没有打开照片，无从保存。"))
            return
        result = self.save_edits()
        if result is None:
            return
        ok, message = result
        self.sig_hint.emit(message)
        if not ok:
            return                          # 写盘失败：**不移除**，停在当前这张
        # 保存成功后**必须作废这张图的缓存**（在移除/切图之前）：
        # 有些写回会保留 mtime ⇒ 键 (路径, mtime_ns, size) 不变，缓存会把
        # "保存前的解码/拟合/预览"当成有效内容继续用，等于保存没生效。
        # ⚠ 只在这一支做：保存失败时文件没变，缓存仍然是对的。
        try:
            self._cache.invalidate_path(self._current_path)
        except Exception as exc:  # noqa: BLE001 —— 失效不了只是"下次可能用旧缓存"
            log.debug("cache invalidate failed: %s", exc)
        # ⚠ 再排一次"排队版"失效：如果开图那次的 `store()`（33 MB，后台线程）
        #   还没跑完，它会在这之后把条目**重新建出来** —— 同步删一次不够。
        #   队列是 FIFO 单写者，所以它一定排在所有已入队的写之后、新写之前。
        saved_path = self._current_path
        cache = self._cache

        def _invalidate_job() -> None:
            try:
                cache.invalidate_path(saved_path)
            except Exception:  # noqa: BLE001
                pass

        self._queue_cache_write(_invalidate_job)
        # 内存里的热层也有这张图（`_mem`），别让它在同一次会话里继续命中。
        self._cache_key = ""
        self._pending_lut = None
        self._finish_current_edit(kind="saved")

    def _finish_current_edit(self, *, kind: str) -> None:
        """结束当前这张图的编辑 —— **并把它从照片条移除**（用户 2026-10-18 定义）。

        `kind`：
          · `"saved"`     —— 已保存（调用方保证**已经**保存成功才调这里）
          · `"discarded"` —— 丢弃本次修改

        用户原话：「点击"取消"后图片没有从照片条中移除」「点击"完成"时也不会移除」。
        ⇒ 「已打开」= **正在编辑**；编辑结束（保存或取消）就不该再挂在照片条上。

        行为（按 lead 2026-10-18 定的四步）：
          1. （保存路径由调用方先做完 `save_edits()`，失败时**不会**走到这里）
          2. 从已打开列表里**移除当前这张**
          3. 还有图 ⇒ **切到邻近一张**（优先下一张，没有就上一张）；空了 ⇒ 回空状态
          4. `_dirty` 复位、右侧参数、缩略图选中态同步

        ⚠⚠ 三条必须守住的：
          ① **保存失败不移除**（在 `_on_save_clicked` 里 `return`，走不到这里）；
          ② **取消不删已保存的数据**：这里只移除"已打开列表"里的条目、
             绝不碰磁盘上的侧车 `.xmp` / 内嵌 XMP —— 之前存过的东西必须还在；
          ③ **先收掉缩略图 loader 再移控件**：否则线程会往已析构的
             `StripThumb` 发 `sig_thumb` ⇒ 随机 0xC0000409（踩过一次，见
             `_stop_strip_loader` 的说明）。
        """
        path = self._current_path
        paths = list(self._strip_paths)
        index = self._index_of(path) if path else -1

        # ③ 先收掉给这张图服务的后台工作（缩略图线程 + 全分辨率缓冲），
        #    **再**动控件 —— 顺序反了就是那次随机崩溃。
        self._stop_strip_loader()
        self._highres.release()

        # ② 只改"已打开列表"，**不碰磁盘**（侧车/内嵌 XMP 原样保留）。
        if index >= 0:
            remaining = paths[:index] + paths[index + 1:]
        else:
            remaining = [p for p in paths if p != path]
        self._current_path = ""
        self._dirty = False
        self.set_strip_sources(remaining)

        if remaining:
            # ③ 切到邻近一张：优先原位置的下一张（列表已缩短，同一 index 即是下一张）
            next_index = min(index, len(remaining) - 1) if index >= 0 else 0
            self._strip_current_index = next_index
            self._select_strip_index(next_index)
            self._ensure_strip_thumb_visible(next_index)
            target = remaining[next_index]
            # 复用现有打开流程；失败就老实报（`open_raw` / `open_image` 内部会点名）
            if self._is_raw(target):
                self.open_raw(target)
            else:
                self.open_image(target)
            self._update_strip_count()
            return

        # ④ 列表空了 ⇒ 回空状态（画布清空 + 参数复位由 `reset_editing` 负责）
        self._strip_current_index = -1
        self._select_strip_index(-1)
        self.reset_editing()
        self._update_strip_count()
        self.sig_hint.emit(
            T("已结束 {0} 的编辑，没有其它照片了。").format(Path(path).name)
            if path else T("没有更多照片了。")
        )

    def _collect_edit_params(self) -> tuple[dict, dict]:
        """把当前内存里的编辑参数整理成 `writer` 要的 `(params, curves)`。

        · `params`  → `crs:` 字段字典（数值型）
        · `curves`  → 曲线（`tone_curve` 等），由 `writer` 自己序列化

        ⚠ 只写**真的被用户改过/真的存在**的参数。没拟合出曲线时不写曲线，
          而不是写一条恒等曲线 —— 后者会覆盖用户在 ACR 里的设置。

        ⚠ task-6 之后**参数全部来自 `self._params`**（唯一真源），`to_crs_params()`
          已经实现了"只写非默认值"的规则（包括 Temperature/Tint 只在真的动过
          白平衡时才写），所以这里不再手写字段名 —— 手写一遍就会与
          `acb/edit/params.py` 的字段映射漂移。
        """
        # ① crs 通道：只写 ACR 能解释、且与默认值不同的项。
        params: dict = dict(self._params.to_crs_params())
        # ⚠ 曝光**总是**写：0 也是有意义的值，且侧车读回靠它（历史上依赖这条）。
        params["Exposure2012"] = round(float(self._params.exposure), 2)
        # ② 曲线通道（与 `EditParams.curve_points` 是**同一份数据**）：
        points = self._params.curve_points
        if not points:
            points = self._collect_curve_points()
        curves: dict = {}
        if points is not None and len(points) >= 2:
            # ⚠⚠ 键名**必须**是 `writer.F.CURVE_FIELDS` 里的这个名字
            #   （`ToneCurvePV2012`），不是自编的 `tone_curve` ——
            #   写成不认识的名字时 writer 会把它塞进 `skipped_fields` 并**正常返回**，
            #   结果就是"保存成功但没有曲线"（2026-10-18 实测踩过一次）。
            curves["ToneCurvePV2012"] = [list(p) for p in points]
        return params, curves

    def _collect_curve_points(self) -> list[list[int]] | None:
        """把影调曲线 knots 转成 ACR 的 0..255 整数点，**x 严格递增**。

        ⚠⚠ 为什么要去重（2026-10-18）：
          `tone.py` 的高光肩部改成 C1 立方 Hermite 后，knots 从 **257 加密到 307**
          （肩部多 48 点，让肩部形状更精确）。而 XMP 的 `crs:ToneCurvePV2012`
          是 **0..255 整数域** ⇒ 307 个点投影到 256 个整数格时必然重叠。
          实测（`_G4A1439.CR3`）：**51 个重复 x、集中在 84–93 的肩部区**，
          同一 x 下 y 最多差 **4 级**。ACR 的曲线点语义要求 x 严格递增，
          带重复 x 的曲线属于「看起来存进去了、读回来行为未定义」的类型。

        **去重策略 = 同一整数 x 的 y 取平均**（不是取第一个/最后一个）。
        实测三种策略相对"连续 307 点曲线在整数 x 上的真值"的偏差：

            取平均      max|Δ| = 1.196 级   mean|Δ| = 0.0985 级   ← 选这个
            保留最后    max|Δ| = 2.213 级   mean|Δ| = 0.1406 级
            保留第一个  max|Δ| = 2.464 级   mean|Δ| = 0.1387 级

        肩部是非线性段（值/斜率都在变），取平均最接近该 x 处的**真实中值**；
        取端点会把整段肩部系统性拉向某一侧。≤1.2 级在 8 bit 上看不出。
        """
        knees = self._tone_knots
        if knees is None:
            return None
        try:
            kx, ky = knees
            bucket: dict[int, list[int]] = {}
            for x, y in zip(kx, ky):
                xi = int(round(float(x) * 255.0))
                yi = int(round(float(y) * 255.0))
                bucket.setdefault(xi, []).append(yi)
            if not bucket:
                return None
            points = [
                [xi, int(round(sum(v) / len(v)))]
                for xi, v in sorted(bucket.items())
            ]
            return points if len(points) >= 2 else None
        except Exception as exc:  # noqa: BLE001 —— 曲线写不出去不该拦住曝光
            # ⚠⚠ **必须留痕**：这里返回 None 的后果是"保存成功但曲线没写进去"
            #   —— 本项目最危险的失败形态。2026-10-18 真踩过一次：我把变量名
            #   从 `knots` 改成 `knees` 只改了赋值行，函数体里还用旧名字 ⇒
            #   `NameError` 被这条 bare except 吞掉 ⇒ 曲线**静默不写**，
            #   门禁只报"曲线=无曲线"，查了很久才定位到改名。
            #   教训：`except Exception` 里至少要 log，否则等于自己制造静默失败。
            log.warning(T("影调曲线转 XMP 点失败：%s: %s"), type(exc).__name__, exc)
            return None

    @staticmethod
    def _readback_app_params(doc) -> "EditParams | None":
        """从读回的 XMP 文档里取 `acb:Params`（私有通道）；没有返回 `None`。"""
        try:
            from ..xmp.app_params import read_app_params

            return read_app_params(doc)
        except Exception:  # noqa: BLE001 —— 私有通道坏了不该让保存直接抛
            return None

    def _load_params_from_sidecar(self, raw_path: Path) -> "EditParams | None":
        """打开照片时读回已保存的参数（**先私有通道，再 crs 通道**）。

        task-6 要求的两级回退：
          ① `read_app_params(doc)` —— 我们自己的完整 JSON（无损，含拟合层/曲线）；
          ② `EditParams.from_crs_params(doc.crs_raw())` —— 只有 ACR 能解释的子集
             （别人用 ACR 改过、或旧版本写的侧车会走这条）。
        都没有 ⇒ `None`（调用方用拟合出的 knots/hue 构造）。
        """
        try:
            from ..xmp.reader import read_xmp_file

            target = raw_path.with_suffix(".xmp")
            if not target.is_file():
                return None
            doc = read_xmp_file(target)
        except Exception:  # noqa: BLE001 —— 读不到就当没有
            return None
        app = self._readback_app_params(doc)
        if app is not None:
            return app
        try:
            crs = doc.crs_raw()
        except Exception:  # noqa: BLE001
            return None
        if not crs:
            return None
        try:
            return EditParams.from_crs_params(crs)
        except Exception:  # noqa: BLE001
            return None

    def save_edits(self) -> tuple[bool, str] | None:
        """把编辑参数写到磁盘并**读回校验**。返回 `(成功?, 给用户的提示)`。

        返回 `None` 表示"根本没尝试"（没有打开的照片）。

        两条写入通道（由 `acb/xmp/writer.py` 的分工决定，本函数不自己判断格式）：
          · DNG / TIFF：`acb.xmp.dng.write_embedded()` —— 写回**文件内部**，
            并让 exiftool 留 `*_original` 备份（用户原片永远有回滚点）；
          · 其它 RAW：`acb.xmp.writer.write_sidecar()` —— 写同名 `.xmp`。
        """
        from ..xmp import dng as xmp_dng
        from ..xmp import writer as xmp_writer

        raw_path = Path(self._current_path)
        if not raw_path.is_file():
            return False, T("保存失败：找不到源文件 {0}").format(raw_path.name)
        params, curves = self._collect_edit_params()
        result = None
        try:
            if xmp_writer.is_embedded_mode(raw_path):
                # DNG/TIFF：内嵌写回。exiftool 不可用会直接抛（不静默退化为旁侧）。
                from ..raw.exiftool import ExiftoolRunner

                runner = ExiftoolRunner()
                if not getattr(runner, "available", False):
                    return False, T("保存失败：{0} 内嵌写回需要 exiftool，但没找到它。").format(
                        raw_path.name)
                # ⚠ `origin="user"`：用户手动保存 ⇒ 不受 `ai_writable` 白名单限制。
                #   （那是"AI 是否允许自动改"的判据，不该拦用户 —— 2026-10-18 决策）
                # ⚠ `app_params=self._params`：**私有通道**，把完整参数（含拟合层
                #   与曲线）写进 `acb:Params`，`crs:` 只放 ACR 能解释的子集。
                result = xmp_dng.write_embedded(
                    raw_path, params, curves, exiftool=runner, origin="user",
                    app_params=self._params,
                )
            else:
                result = xmp_writer.write_sidecar(
                    raw_path, params, curves, origin="user",
                    app_params=self._params,
                )
        except xmp_writer.XmpWriteRefusedError as exc:
            # writer **主动拒绝**（例如 HEIF）。必须原样转述原因，不能吞。
            return False, T("保存被拒绝：{0}").format(exc)
        except PermissionError:
            return False, T("保存失败：没有写入权限（{0}）。").format(raw_path.name)
        except Exception as exc:  # noqa: BLE001 —— 任何失败都要报给用户
            return False, T("保存失败：{0}: {1}").format(type(exc).__name__, exc)

        # ---- 读回校验（这是"真的保存了"的唯一证据）----
        target = Path(result.target) if getattr(result, "target", None) else None
        if target is None or not target.is_file():
            return False, T("保存失败：写入后找不到目标文件 {0}").format(
                target.name if target else "?")
        # ⚠⚠ **必须检查"写到的还是不是原定目标"**：`write_sidecar` 在目标不可写时
        #   会**静默改写**成 `<name>.new` 并正常返回（实测只读 .xmp 就触发）。
        #   若不查这一步，用户会看到"已保存"，实际 ACR 永远不会读那个 `.new`
        #   —— 典型的静默失败。这里把它当**失败**报出来，并说明落到了哪。
        expected = xmp_writer.sidecar_path_for(raw_path)
        if not xmp_writer.is_embedded_mode(raw_path) and target != expected:
            return False, T(
                "保存未生效：目标侧车不可写，写到了 {0}（ACR 不会读这个文件）。"
                "请检查 {1} 是否只读或被占用。"
            ).format(target.name, expected.name)
        try:
            readback = read_xmp_file(target)
            got = readback.crs_raw().get("Exposure2012")
            got_ev = float(got) if got is not None else None
        except Exception as exc:  # noqa: BLE001 —— 读不回来 = 写入无效
            return False, T("保存失败：写入后无法读回（{0}）。").format(
                f"{type(exc).__name__}: {exc}")
        want_ev = params["Exposure2012"]
        if got_ev is None or abs(got_ev - want_ev) > 0.011:
            return False, T("保存失败：读回值与写入值不一致（写入 {0:+.2f}，读回 {1}）。").format(
                want_ev, "无" if got_ev is None else f"{got_ev:+.2f}")
        # ⚠⚠ `writer` 对**不认识的字段名**是"塞进 skipped_fields 并正常返回"，
        #   不是抛异常（实测：曲线键写成 `tone_curve` 时曲线**完全没写进去**，
        #   但 save_edits 返回成功）。所以这里必须**主动检查**：
        #   我们要写的东西，一个都不许被跳过。
        skipped = list(getattr(result, "skipped_fields", []) or [])
        if skipped:
            return False, T("保存不完整：以下字段被写入器跳过（{0}）。").format(
                "、".join(str(s) for s in skipped[:5]))
        # 曲线：写了就必须能读回来（且 x 严格递增 —— ACR 的曲线点语义要求）
        # ⚠ 曲线**不在** `crs_raw()` 里（那是标量属性的字典）；元素型曲线要用
        #   `XmpDocument.curves()`。用错接口会得到"读回为空"的假失败（实测踩过）。
        if "ToneCurvePV2012" in curves:
            try:
                all_curves = readback.curves()
                got_curve = all_curves.get("ToneCurvePV2012")
            except Exception:  # noqa: BLE001
                got_curve = None
            if not got_curve:
                return False, T("保存失败：影调曲线没有写进 XMP（读回为空）。")
            xs = [int(p[0]) for p in got_curve if len(p) >= 2]
            if len(xs) >= 2 and any(xs[i] >= xs[i + 1] for i in range(len(xs) - 1)):
                return False, T("保存失败：读回的影调曲线 x 不是严格递增。")

        # ---- 私有通道 `acb:Params` 的读回校验（task-6 新增）----
        # ⚠ `crs:` 只放 ACR 能解释的子集；**拟合层 + 曲线 + 面板全量**走私有 JSON。
        #   如果它没写进去，重开时观感层就丢了 —— 而这**不会**让上面的
        #   `skipped_fields` 报警（那是 crs 通道的检查）。所以单独验一遍。
        embedded = self._readback_app_params(readback)
        if embedded is None:
            return False, T("保存失败：完整参数（acb:Params）没有写进 XMP。")
        if not self._params.approx_equal(embedded):
            return False, T("保存失败：完整参数读回与内存不一致（请检查磁盘是否可写）。")

        self._last_save_target = target
        self._dirty = False
        mode_note = T("已内嵌写入原文件") if getattr(result, "mode", "") == "embedded" else T("已写侧车")
        curve_note = ""
        if "ToneCurvePV2012" in curves:
            curve_note = T("，曲线 {0} 点").format(len(curves["ToneCurvePV2012"]))
        return True, T("已保存（{0}：{1}，曝光 {2:+.2f}{3}）").format(
            mode_note, target.name, want_ev, curve_note)

    def _on_export_clicked(self) -> None:
        """导出 = 弹**二级窗口**挑选项，再在后台导出（用户 2026-10-18 定义）。

        导出进行中时这个按钮变成「**取消导出**」——45MP 要 5–11 秒，
        不给取消入口用户会以为卡死。
        """
        from .export_dialog import ExportDialog

        if self._export_job is not None:
            self.cancel_export()
            return
        if not self._current_path:
            self.sig_hint.emit(T("还没有打开照片，无从导出。"))
            return
        dialog = ExportDialog(self._current_path, self)
        if dialog.exec() != dialog.DialogCode.Accepted:
            return
        opts = dialog.options()
        self.export_to(
            opts["out_path"],
            fmt=opts["fmt"],
            jpeg_quality=opts["jpeg_quality"],
            long_edge=opts["long_edge"],
        )

    def reset_editing(self) -> None:
        """把编辑状态清空（取消 / 换图时用）。照片条的"已打开列表"**不受影响**。"""
        # 先放掉全分辨率缓冲（271 MB），再清其它。
        self._highres.release()
        self._linear = None
        self._linear_error = ""
        self._tone_knots = None
        self._sat_gains = None
        self._hue_layer = None
        self._reference = None
        self._exposure_ev = 0.0
        self._current_name = ""
        self._current_path = ""
        # 缓存键跟着当前图走：清掉，避免"_cache_key 还指着上一张"导致 LUT 补错条目。
        self._cache_key = ""
        self._cache_stamp = (0, 0)
        self._look_key = ""
        self._pending_lut = None
        if self._pending_lut_timer.isActive():
            self._pending_lut_timer.stop()
        if getattr(self, "exposure", None) is not None:
            # `notify=False`（默认）= 只复位显示，**不发信号** —— 否则会触发一次
            # 重渲染（此时 `_linear` 已是 None，只会白白弹一句"正在解码"）。
            self.exposure.set_value(0.0)
        # 「效果」三项同样复位到 0（默认值 = 不参与渲染）。
        for name in ("chroma_nr", "luma_nr", "sharpen"):
            control = getattr(self, name, None)
            if control is not None:
                control.set_value(0.0)
            setattr(self, f"_effect_{name}", 0.0)
        self.canvas.set_image(None)
        self.canvas.setVisible(False)
        self._empty_state.setVisible(True)

    def export_to(
        self,
        out_path: str,
        *,
        fmt: str = "jpg",
        jpeg_quality: int = 95,
        long_edge: int | None = None,
    ) -> str | None:
        """后台导出成片（`fmt` = `"jpg"` / `"png16"`）。完成/失败都经 `sig_hint` 报。

        返回实际写入路径（重名时已换成带编号的），未启动则返回 `None`。

        ⚠ 导出**必须带当前所有编辑参数** —— 用与预览同一组
          `_exposure_ev` / `_tone_knots` / `_sat_gains` / `_hue_layer`，
          否则"导出和屏幕上看的不一样"。
        """
        from ..edit.export_worker import ExportJob, next_available_path

        if not self._current_path:
            self.sig_hint.emit(T("还没有打开照片，无从导出。"))
            return None
        if self._linear is None:
            # 线性缓存还没就绪 ⇒ 曲线也没估，导出颜色会和预览不同。宁可拒绝并说明。
            self.sig_hint.emit(T("这张图还在解码中，请等预览稳定后再导出。"))
            return None
        out = Path(out_path)
        want_ext = ".png" if fmt == "png16" else ".jpg"
        if out.suffix.lower() not in (".jpg", ".jpeg", ".png"):
            out = out.with_suffix(want_ext)
        out = next_available_path(out, "", out.suffix)
        self._export_token += 1
        job = ExportJob(
            self._export_token,
            self._current_path,
            out,
            fmt=fmt,
            exposure_ev=self._exposure_ev,
            knots=self._tone_knots,
            sat_gains=self._sat_gains,
            hue_layer=self._hue_layer,
            # 16 bit 导出也要用同一个 LUT（否则导出与预览颜色不一致）。
            # 半径不传：`render_region` 按**全图长边**自动补（6000→12），
            # 与预览的 2048→4 是同一物理尺度。
            look_lut=self._params.look_lut,
            **{k: v for k, v in self._effect_kwargs().items()
               if k in ("chroma_nr", "luma_nr", "sharpen")},
            jpeg_quality=jpeg_quality,
        )
        job.sig_progress.connect(self._on_export_progress)
        job.sig_done.connect(self._on_export_done)
        job.sig_failed.connect(self._on_export_failed)
        job.sig_cancelled.connect(self._on_export_cancelled)
        job.finished.connect(job.deleteLater)
        # ⚠ 必须持引用（同 `_strip_loader`）：GC 掉线程而它还在跑会崩。
        self._export_job = job
        # 导出期间：按钮变「取消导出」（**可点**）。45MP 要 5–11 秒，
        # 这段时间没有取消入口会让人以为卡死（lead 2026-10-18 指出）。
        self.btn_export.setEnabled(True)
        self.btn_export.setText(T("取消导出"))
        self.sig_hint.emit(T("正在导出…"))
        job.start()
        return str(out)

    def is_exporting(self) -> bool:
        return self._export_job is not None

    def cancel_export(self) -> None:
        """取消正在进行的导出（请求中断；线程在下一块边界退出）。

        ⚠ 不 `terminate()`：理由同 `acb/edit/worker.py`（会在任意点杀死线程）。
          每块 2048 行、实测单块 1–2 s，所以点下去最多等一块就停。
          已写了一半的文件由线程自己负责删（见 `_on_export_cancelled`）。
        """
        job = self._export_job
        if job is None:
            return
        try:
            job.requestInterruption()
        except RuntimeError:
            self._export_job = None
        self.sig_hint.emit(T("正在取消导出…"))

    def _reset_export_button(self) -> None:
        self._export_job = None
        self.btn_export.setEnabled(True)
        self.btn_export.setText(T("导出"))

    def _on_export_progress(self, token: int, done: int, total: int) -> None:
        if token != self._export_token:
            return
        self.sig_hint.emit(T("正在导出 {0}/{1}…").format(done, total))

    def _on_export_done(self, token: int, path: str, elapsed_ms: int, nbytes: int) -> None:
        if token != self._export_token:
            return
        self._reset_export_button()
        self.sig_hint.emit(
            T("已导出 {0}（{1} ms，{2} MB）").format(
                Path(path).name, elapsed_ms, round(nbytes / (1024 * 1024), 1)
            )
        )

    def _on_export_failed(self, token: int, message: str) -> None:
        if token != self._export_token:
            return
        self._reset_export_button()
        self.sig_hint.emit(T("导出失败：{0}").format(message))

    def _on_export_cancelled(self, token: int) -> None:
        """用户取消：删掉写了一半的文件（否则留下一个打不开的残片）。"""
        if token != self._export_token:
            return
        job = self._export_job
        self._reset_export_button()
        if job is not None:
            try:
                Path(job._out).unlink(missing_ok=True)
            except OSError:
                pass
        self.sig_hint.emit(T("已取消导出。"))


    # ---------------------------------------------------------- 全屏预览
    def is_full_preview(self) -> bool:
        return self._full_preview

    def set_full_preview(self, on: bool) -> None:
        """全屏预览：右栏整体收起，预览吃满整页（用户 2026-10-17 批准）。

        ⚠ 右栏是独立 QWidget（不是布局项）就是为了这里能 `setVisible(False)`；
          收起后左栏拿到整行宽度（HBox 的 stretch 不再被分摊）。
        ⚠ 按钮图标要跟着状态换（进入 = 四角向外，退出 = 四角向内）——
          纯图标按钮没有文字，图标本身就是状态。
        """
        self._full_preview = bool(on)
        self._right_column.setVisible(not self._full_preview)
        self.btn_full_preview.setToolTip(
            T("退出全屏预览") if self._full_preview else T("全屏预览（收起右侧面板）")
        )
        self.apply_icons()
        # 通知主窗口：窗口右上角的三块观察面板浮层要不要一起收起。
        self.sig_full_preview.emit(self._full_preview)

    def _toggle_full_preview(self) -> None:
        self.set_full_preview(not self._full_preview)

    def apply_icons(self, color: str | None = None, dpr: float | None = None) -> None:
        """给纯图标按钮装/重装图标（主窗口换主题时会调）。

        `color` 缺省取当前主题正文色；`dpr` 缺省取本控件的屏幕缩放。
        """
        from PyQt6.QtCore import QSize

        from .glyphs import make_icon
        from .widgets import theme_text_color

        text_color = color or theme_text_color()
        ratio = dpr if dpr is not None else (self.devicePixelRatioF() or 1.0)
        name = "fullscreen_exit" if self._full_preview else "fullscreen"
        self.btn_full_preview.setIcon(make_icon(name, text_color, dpr=ratio))
        self.btn_full_preview.setIconSize(QSize(16, 16))

        # 照片条的收起/展开箭头：展开时朝上（点=收起），收起时朝下（点=展开）。
        chevron = "chevron_down" if self._strip_collapsed else "chevron_up"
        self.btn_strip_toggle.setIcon(make_icon(chevron, text_color, dpr=ratio))
        self.btn_strip_toggle.setIconSize(QSize(14, 14))

    def active_tab(self) -> int:
        """当前页签下标（自检与后续逻辑用）。"""
        return self.tab_stack.currentIndex()

    def set_tab(self, index: int) -> None:
        """程序化切换页签（同时把胶囊的 pill 滑过去）。"""
        button = self._tab_buttons.button(index)
        if button is not None:
            button.setChecked(True)
        self.tab_stack.setCurrentIndex(index)
