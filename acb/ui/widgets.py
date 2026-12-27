# -*- coding: utf-8 -*-
"""复用控件。

重点：文件选择对话框的后缀筛选（硬约束 #17）
------------------------------------------------
Qt 的 QFileDialog.setNameFilters 在 Windows 上对后缀是**大小写敏感**的
（不敏感的是文件系统，不是筛选器字符串）。
真实相机产出的扩展名绝大多数是**大写**（.CR3 / .NEF / .ARW / .DNG），
因此如果只写小写模式，用户会看到"文件夹里明明有照片，对话框里却是空的"。

本模块同时做两件事来保证这件事落地：
    1. 生成筛选器时**大小写两套后缀都列出**（12 种格式 × 2 = 24 个模式）；
    2. 提供「显示所有文件」兜底选项，万一某台机器上的 Qt 行为异常，
       用户仍能通过"所有文件"选到目标。

另一个重点：输出质量滑块（QualitySlider）
------------------------------------------------
质量值的**唯一权威表示是 Photoshop 的 0–12 刻度**，因此界面直接用滑块暴露这
13 档，不再经过 libjpeg 语义的档位名中转。原因见 constants 里 PS_JPEG_QUALITY_MIN
的注释（档位名与真实产出会对不上）。
"""

from __future__ import annotations
from ..i18n import T, TF, caption_sep

from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

import logging
import math
import os
import sys

from PyQt6.QtCore import (
    QEasingCurve,
    QEvent,
    QObject,
    QPoint,
    QPointF,
    QRect,
    QRectF,
    QSize,
    Qt,
    QTimer,
    QVariantAnimation,
    pyqtSignal,
)
from PyQt6.QtGui import (
    QAction,
    QBrush,
    QColor,
    # ⚠ `QCursor` 是 `install_glass_tooltip_filter` 取光标位置用的。
    #   2026-10-18 漏了这一个导入 ⇒ 悬停缩略图时 `NameError`，PyQt6 未捕获异常
    #   直接 fail-fast（退出码 0xC0000409，正是本项目反复排查的那个崩溃签名）。
    #   编译门禁（compileall）**抓不到**未定义名，只有真正触发 ToolTip 事件才会炸。
    QCursor,
    QFont,
    QFontMetrics,
    QImage,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QRadialGradient,
)
from PyQt6.QtWidgets import (
    QAbstractButton,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QMenuBar,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSlider,
    QSpinBox,
    QStyle,
    QStyleFactory,
    QStyleOption,
    QStyledItemDelegate,
    QProxyStyle,
    QVBoxLayout,
    QWidget,
)

from ..constants import (
    DEFAULT_PS_JPEG_QUALITY,
    LOW_QUALITY_WARN_BADGE,
    PS_JPEG_QUALITY_MAX,
    PS_JPEG_QUALITY_MIN,
    RAW_EXTENSIONS,
    all_suffixes_for_dialog,
    clamp_ps_quality,
    describe_low_quality_warning,
    describe_ps_quality,
    is_very_low_quality,
)

# 白名单后缀的展示文本（大写形式，给用户看）。
_SUFFIX_DISPLAY = " ".join(ext.upper() for ext in RAW_EXTENSIONS)

# 文字四周的呼吸位（px）。QSS 里 QLabel 的左右内边距用的就是这个值。
#
# 【为什么必须留】CJK 字形的墨迹几乎顶到笔起点：实测“就绪”在 125% 缩放下，
# 最左那一列只有 2 个抗锯齿像素，而且**正好压在控件第 0 像素列上**。
# 墨迹总量并没有丢（把绘制起点从 0 挪到 1.2px，墨量恒为 156），
# 但看上去就像最左边那一笔被削掉了（用户反馈过）。
# 留一点呼吸位，墨迹就不会贴着控件边界画。
LABEL_TEXT_PADDING = 2

# 间距网格（4 的倍数）。新调整的布局 / 对话框统一从这里取值，
# 避免"每处一个手写数字"导致的疏密不一。
SPACE_XS = 4
SPACE_S = 8
SPACE_M = 12
SPACE_L = 16


def fit_label_width(label: QLabel, *, padding: int = 12) -> None:
    """把标签的最小宽度设成"文字实测宽度 + 余量"。

    为什么必须给下限：英文文案比中文长得多（"Output Color Space" vs "输出色彩空间"），
    而 QLabel 的默认最小宽度接近 0 —— 布局一紧张就把它挤到几十像素，文字被硬裁。
    必须用**实测**而不是写死数字：字体跟着主题变（见 QualitySlider.refresh_caption）。
    """
    metrics = QFontMetrics(label.font())
    label.setMinimumWidth(metrics.horizontalAdvance(label.text()) + padding)


def quality_caption(value: int, *, compact: bool) -> str:
    """滑块上方那一行说明文字（含极低画质的警示徽标）。

    【为什么单独抽出来】"画什么文字"与"需要多宽"必须来自同一处：
    分开写就会出现"宽度按旧文案算、文字按新文案画"，于是又截断。

    极低画质那几档**只写徽标 + 数值**：徽标已经说明很危险了，
    再拼上"极限压缩"会把这一行撑到 234px，结果最重要的警示反倒被截断。
    完整警告（含后果与“这个值是合法的”）放在悬停说明里。
    """
    if is_very_low_quality(value):
        return (
            f"{T(LOW_QUALITY_WARN_BADGE)}{caption_sep()}"
            f"{value} / {PS_JPEG_QUALITY_MAX}"
        )
    return describe_ps_quality(value, compact=compact)


def _caption_required_width(font: QFont, *, compact: bool) -> int:
    """这一行在**所有档位**下需要的最大宽度（实测像素，不是字符数）。

    量字体而不是量字符：换字体、改缩放比例、改文案都不用动代码。
    本项目就吃过写死宽度的亏 —— 原先写 150，而 12 档（正好是默认值）需要 156，
    一打开程序就能看到"12 / 12　最高质…"。

    极低画质那几档要按**加粗**字体量：那个状态的内联样式把字重改了，
    加粗后更宽，按常规字重量出来的宽度会不够（这个也踩过）。
    """
    bold = QFont(font)
    bold.setBold(True)
    regular_metrics = QFontMetrics(font)
    bold_metrics = QFontMetrics(bold)
    widest = 0
    for value in range(PS_JPEG_QUALITY_MIN, PS_JPEG_QUALITY_MAX + 1):
        text = quality_caption(value, compact=compact)
        metrics = bold_metrics if is_very_low_quality(value) else regular_metrics
        widest = max(widest, metrics.horizontalAdvance(text))
    # 再加 QSS 给 QLabel 的左右内边距：内边距是**控件宽度**的一部分，
    # 不计进来的话，算出来的是“文字刚好放得下”的宽度，实际还会短 4px 而被截断。
    return widest + 2 * LABEL_TEXT_PADDING


def raw_file_filter() -> str:
    """构造 QFileDialog 的筛选器字符串。

    形态：RAW 照片 (*.cr3 *.CR3 *.cr2 *.CR2 ...);;所有文件 (*)
    """
    patterns = " ".join(all_suffixes_for_dialog())
    return TF("RAW 照片 ({0});;所有文件 (*)", patterns)


def choose_raw_files(parent: QWidget | None = None, start_dir: str = "") -> list[Path]:
    """打开"添加照片"文件选择框，返回选中的路径。"""
    files, _ = QFileDialog.getOpenFileNames(
        parent,
        TF("选择 RAW 照片（支持：{0}）", _SUFFIX_DISPLAY),
        start_dir,
        raw_file_filter(),
    )
    return [Path(f) for f in files]


def choose_directory(parent: QWidget | None = None, caption: str = T("选择文件夹"), start_dir: str = "") -> Path | None:
    """选择一个文件夹。"""
    directory = QFileDialog.getExistingDirectory(parent, T(caption), start_dir)
    return Path(directory) if directory else None


def choose_xmp_and_raw_pairs(parent: QWidget | None = None, start_dir: str = "") -> list[Path]:
    """训练模式：选择 RAW 或 XMP 文件（配对逻辑由 pipeline 负责）。"""
    patterns = " ".join(all_suffixes_for_dialog() + ["*.xmp", "*.XMP"])
    files, _ = QFileDialog.getOpenFileNames(
        parent,
        T("选择训练样本（RAW 与其同名的 XMP 旁侧文件）"),
        start_dir,
        TF(
            "RAW 与 XMP ({0});;RAW 照片 ({1});;XMP 设置 (*.xmp *.XMP);;所有文件 (*)",
            patterns,
            " ".join(all_suffixes_for_dialog()),
        ),
    )
    return [Path(f) for f in files]


def paint_control_glass(
    widget: QWidget,
    painter: QPainter,
    *,
    radius: float,
    veil: int | None = None,
    hover: bool = False,
    pressed: bool = False,
    params: GlassParams | None = None,
    tint: QColor | None = None,
) -> None:
    """控件的玻璃底：按状态微调薄纱（hover 略亮、按下更透 —— 模拟“压下去”。

    `tint` 不为空时薄纱换成该颜色（强调色玻璃：开始 / 保存 / 清空）。

    ✱ `TIER_CONTROL` / `CONTROL_VEIL_LIGHT` / 两个 delta 都在文件后面定义：
      这里是**调用时**才解析，所以本函数可以放在控件类旁边（见下面的类）。
    """
    base = CONTROL_VEIL_LIGHT if veil is None else veil
    if not _current_dark:
        if pressed:
            base = max(0, base + PRESS_VEIL_DELTA)
        elif hover:
            base = min(255, base + HOVER_VEIL_DELTA)
    else:
        # 深色主题下薄纱走 `veil_dark`，但着色玻璃（tint）仍然要看 hover / 按下
        if pressed:
            base = max(0, base + PRESS_VEIL_DELTA)
        elif hover:
            base = min(255, base + HOVER_VEIL_DELTA)
    paint_liquid_glass(
        painter,
        widget.rect(),
        dark=_current_dark,
        radius=radius,
        backdrop=window_backdrop(widget),
        origin=widget_backdrop_origin(widget),
        tint_alpha=base,
        tint_color=tint,
        owner=widget,
        params=params if params is not None else TIER_CONTROL,
    )


class _ShadowHosted:
    """给“投影由容器代画”的控件用（`GlassButton` / `Card` / `GlassBar`）。

    ⚠⚠ 投影是**父容器**在它的 `paintEvent` 里铺的（见 `paint_float_shadows`）。
      于是控件一移位置 / 改尺寸，**父容器不会自动重绘** —— 旧位置的投影就留在原地，
      用户看到的是“按钮右边还有一块阴影残留”（2026-10-27 训练模式切页后报到）。
      这里把四个事件都接上：几何或可见性一变，就请求宿主重绘一次。
      `update()` 是异步且会合并的，布局里有几十个按钮也不会重绘风暴。
    """

    def _refresh_shadow_host(self) -> None:
        host = self.parentWidget()
        if host is not None:
            host.update()

    def moveEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        super().moveEvent(event)
        self._refresh_shadow_host()

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        super().resizeEvent(event)
        self._refresh_shadow_host()

    def showEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        super().showEvent(event)
        self._refresh_shadow_host()

    def hideEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        super().hideEvent(event)
        self._refresh_shadow_host()


class GlassButton(_ShadowHosted, QPushButton):
    """有液态玻璃底的按钮（QSS 只负责文字 / 图标 / 内边距）。

    ⚠ `#seg` 不自绘：它有自己的 pill（`GlassSeg` 画）。
    ⚠⚠ `#primary` / `#danger` **现在也自绘**了（用户 2026-10-27：“把蓝色的开始按钮做液态玻璃”）：
      它们的底色改成**着色玻璃**（`tint` = 强调色），QSS 里那两条纯色块已改成 transparent。
      薄纱 alpha 要够高（`ACCENT_VEIL_LIGHT`），否则 `on_accent` 文字对比度不够。
    ⚠ 薄纱用 `BUTTON_VEIL_LIGHT`（178，比卡片 150 亮 = 凸起），
      与**输入类**的 `CONTROL_VEIL_LIGHT`（64，凹陷）分开 —— 混用会让按钮看上去只剩一圈描边。
    """

    RADIUS = 8
    _SKIP = ("seg",)

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        # QSS 靠这个属性给透明底（见 `fluent_qss` 里的 `QPushButton[glass="true"]`）。
        self.setProperty("glass", True)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, False)

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        # 玻璃不可用（DWM 合成关掉 / 远程桌面）时不自绘：交给 QSS 的实色回退。
        if self.objectName() not in self._SKIP and glass_enabled():
            tint = self._tint()
            painter = QPainter(self)
            paint_control_glass(
                self,
                painter,
                radius=float(self.RADIUS),
                veil=self._veil(tint),
                hover=self.underMouse(),
                pressed=self.isDown(),
                # ⚠ 着色（强调）按钮用**收窄软体积层**的那一档：见 `TIER_BUTTON_ACCENT`。
                params=TIER_BUTTON_ACCENT if tint is not None else TIER_BUTTON,
                tint=tint,
            )
            painter.end()
        super().paintEvent(event)

    def _tint(self) -> QColor | None:
        """强调色 / 危险色的着色玻璃；禁用态不着色（回到中性玻璃 + 变灰文字）。"""
        if not self.isEnabled():
            return None
        name = self.objectName()
        if name == "primary":
            return QColor(ACCENT_TINT_DARK if _current_dark else ACCENT_TINT)
        if name == "danger":
            return QColor(DANGER_TINT_DARK if _current_dark else DANGER_TINT)
        return None

    def _veil(self, tint: QColor | None) -> int:
        if tint is None:
            return BUTTON_VEIL_LIGHT if self.isEnabled() else CONTROL_VEIL_LIGHT
        if self.objectName() == "primary":
            # ⚠⚠ 与开关/滑块/分段 pill **同一个 alpha** —— 同色号 + 同 alpha，
            #   四处的合成结果才一致（用户 2026-10-13：“三个蓝色的颜色不一致”）。
            #   文字色相应跟着这张底色走，见 `GLASS_BLUE_ON_*`。
            return GLASS_BLUE_ALPHA
        return DANGER_VEIL_LIGHT


class FlatIconButton(GlassButton):
    """贴在玻璃面上的**扁平图标按钮**：自己不画玻璃，只在悬停 / 按下时铺一层薄纱。

    用户 2026-10-18（指着照片条上的收起箭头）：“这里不需要液态UI了，直接把按钮
    放在下面那层液态玻璃上就行” —— 原来用 `GlassButton`，它在卡片玻璃上又叠一块
    自己的玻璃，看起来像"玻璃上贴了一块"。

    ⚠ 继承 `GlassButton` 而不是裸 `QPushButton`：仓库门禁
      `tools/gui_smoke_test.py::test_buttons_are_glass` 会扫**所有** `QPushButton`，
      要求是自绘玻璃类；本类只是把"自绘玻璃"换成"自绘薄纱"，继承关系不断。
    ⚠ 只铺薄纱、不画圆角边框/高光：那两样正是"又一块玻璃"的来源。
    """

    RADIUS = 8

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        if self.underMouse() or self.isDown():
            painter = QPainter(self)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
            radius = min(rect.width(), rect.height()) / 2.0
            if _current_dark:
                fill = QColor(255, 255, 255, 34 if self.isDown() else 22)
            else:
                fill = QColor(0, 0, 0, 34 if self.isDown() else 18)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QBrush(fill))
            painter.drawRoundedRect(rect, radius, radius)
            painter.end()
        # 只画图标 / 文字；**不调 GlassButton.paintEvent** = 不画玻璃。
        QPushButton.paintEvent(self, event)


class GlassInput(QLineEdit):
    """有液态玻璃底的输入框（QSS 只负责文字 / 占位符 / 光标 / 内边距）。

    ⚠ 绘制时机：**在控件自己的 paintEvent 里先画玻璃、再 super().paintEvent()**。
      不能用“控件下面的透明子控件”（Qt 先画父后画子，子层会盖住文字）。
    """

    RADIUS = 8

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.setProperty("glass", True)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, False)

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        painter = QPainter(self)
        paint_control_glass(self, painter, radius=float(self.RADIUS))
        painter.end()
        super().paintEvent(event)


class GlassCombo(QComboBox):
    """有液态玻璃底的下拉框（下拉箭头由 `GlassStyle` 自绘）。"""

    RADIUS = 8

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.setProperty("glass", True)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, False)

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        painter = QPainter(self)
        paint_control_glass(self, painter, radius=float(self.RADIUS))
        painter.end()
        super().paintEvent(event)


class GlassSpin(QSpinBox):
    """有液态玻璃底的数字框（上下箭头由 `GlassStyle` 自绘）。"""

    RADIUS = 8

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.setProperty("glass", True)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, False)

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        painter = QPainter(self)
        paint_control_glass(self, painter, radius=float(self.RADIUS))
        painter.end()
        super().paintEvent(event)


class GlassDoubleSpin(QDoubleSpinBox):
    """有液态玻璃底的**小数**数字框（与 `GlassSpin` 同款外观）。

    ⚠ 为什么单独要一个：`GlassSpin` 继承的是 **`QSpinBox`（整数框）**，它
      **没有 `setDecimals()`**（那是 `QDoubleSpinBox` 的方法）—— 2026-10-18 实测
      踩过一次：`AttributeError: 'GlassSpin' object has no attribute 'setDecimals'`。
      需要小数（曝光 ±5.00、HSL 角度等）一律用这个。
    """

    RADIUS = 8

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.setProperty("glass", True)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, False)

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        painter = QPainter(self)
        paint_control_glass(self, painter, radius=float(self.RADIUS))
        painter.end()
        super().paintEvent(event)


class GlassSlider(QSlider):
    """液态玻璃滑块：凹槽轨道 + **玻璃透镜旋钮** + 刻度（**全自绘**）。

    为什么必须自绘：`QSlider` 是全界面**唯一没有任何样式**的控件（QSS 里从来没写过
    `QSlider` 规则 → 走的是一套灰蓝凸起的原生外观），与玻璃界面完全不搭。

    ⚠⚠ 用户 2026-10-12 给了一张参考图，要求把「输出质量」做成那样：
      一颗**比轨道大一圈的玻璃透镜**，靠**边缘高光 + 底部浮动阴影**表现出立体感，
      并且**轨道从透镜里"穿过去"**（透镜里那段被放大/鼓起）。
    做法（对照参考图的三件事）：
      · **透镜**：胶囊形（比轨道高，高光/阴影才放得下），竖直渐变的白玻璃 + 顶部受光；
      · **边缘高光**：一圈亮白描边 + 外侧柔光（`drop-shadow` 的等价物）；
      · **浮动阴影**：透镜下方一层径向柔影（不是硬边暗环 —— 硬环看着像"贴纸"）；
      · **轨道穿过透镜**：把轨道**在透镜的裁剪里重画一遍**，并绕透镜中心做
        **竖直放大 1.35×** ⇒ 那一小段鼓起 = 透镜的放大效果（见 `_draw_lens` 的说明）。
    ⚠ 交互（拖拽/点击/键盘）全部交回 Qt，只接管绘制 —— 自己实现命中测试很容易把
      键盘与无障碍一起弄坏。
    """

    GROOVE_H = 8.0        # 轨道（凹槽）高
    LENS_W = 22.0         # 透镜宽（> 轨道高 ⇒ 看着像一颗透镜而不是一颗珠子）
    LENS_H = 18.0         # 透镜高
    LENS_ZOOM = 1.35      # 透镜内轨道的竖直放大倍数（"鼓起来"的程度）

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        #: **可选的轨道纯色**（HSL 面板用：每行滑杆染成该色带的淡色）。
        #: ⚠ 默认 `None` ⇒ **现有外观逐像素不变**（这条有视觉回归兜着）。
        #: 只影响 `_draw_track` 的"已选区间"填充色，其它一律不动。
        self._track_color: QColor | None = None
        #: 双极模式：从**中心**往把手方向填充（−100…+100 这类参数必须的）。
        #: 默认 False ⇒ 从左端起填充（旧行为，逐像素不变）。
        self._bipolar: bool = False

    def set_track_color(self, color: QColor | None) -> None:
        """设置轨道纯色（`None` = 恢复默认玻璃蓝）。**只改填充色，不动行为。**"""
        self._track_color = QColor(color) if color is not None else None
        self.update()

    def track_color(self) -> QColor | None:
        return self._track_color

    def set_bipolar(self, enabled: bool) -> None:
        """双极填充：从轨道**中心**往把手方向填（零点在正中）。

        ⚠ 只改 `_draw_track` 里"已选区间"的矩形算法；默认 False 时走原来的
          从左端起填充 ⇒ 老控件逐像素不变。
        """
        self._bipolar = bool(enabled)
        self.update()

    def sizeHint(self) -> QSize:                                            # noqa: N802
        """⚠ 自绘的旋钮比默认的高光/阴影要占地方 —— 必须自己报最小高度。

        否则默认 `QSlider` 的 sizeHint 只有 16px（实测），透镜会被上下各切掉一截
        （用户看到的就是"旋钮被压扁"）。
        """
        base = super().sizeHint()
        return QSize(base.width(), max(base.height(), int(self.LENS_H) + 4))

    def minimumSizeHint(self) -> QSize:                                     # noqa: N802
        return self.sizeHint()

    # ---- 绘制 -------------------------------------------------------------
    def _lens_rect(self, center_x: float) -> QRectF:
        cy = self.height() / 2.0
        return QRectF(
            center_x - self.LENS_W / 2.0,
            cy - self.LENS_H / 2.0,
            self.LENS_W,
            self.LENS_H,
        )

    def _draw_track(
        self, painter: QPainter, groove: QRectF, ratio: float, *, dark: bool,
        zoom: float = 1.0, lens_center: QPointF | None = None,
    ) -> None:
        """画轨道（凹槽 + 已选区间）。`zoom`/`lens_center` 非空时按透镜做竖直放大。

        ⚠⚠ **这就是"轨道从透镜里穿过去"的实现**：把轨道绕透镜中心竖直放大
        （`zoom`），已选区间的边界也走同一个映射 —— 于是透镜里那一小段会"鼓起来"，
        与参考图里那条蓝条在玻璃球里变粗、变亮是一致的。
        这就是 shuding/liquid-glass 的 `ix * scaled + 0.5` 在**单轴上的等价物**
        （他的 `scaled` 把采样点朝中心缩放；这里只有一根横向的条，
         竖直方向缩放就是全部可见效果）。
        """
        r = groove
        if lens_center is not None and zoom != 1.0:
            cy = lens_center.y()
            r = QRectF(
                groove.left(),
                cy + (groove.top() - cy) * zoom,
                groove.width(),
                groove.height() * zoom,
            )
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(0, 0, 0, 40) if not dark else QColor(0, 0, 0, 90))
        painter.drawRoundedRect(r, r.height() / 2.0, r.height() / 2.0)
        painter.setPen(
            QPen(QColor(255, 255, 255, 70) if not dark else QColor(255, 255, 255, 34), 1.0)
        )
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawLine(
            QPointF(r.left() + 2.0, r.bottom() + 0.5),
            QPointF(r.right() - 2.0, r.bottom() + 0.5),
        )
        if self._bipolar:
            # **双极填充**：零点在轨道正中，从中心往把手方向填。
            # ⚠ 只有显式 `set_bipolar(True)` 时才走这条；默认 False 完全走旧路径
            #   （老控件逐像素不变，有视觉回归兜着）。
            mid_x = groove.left() + groove.width() / 2.0
            head_x = groove.left() + groove.width() * ratio
            left = min(mid_x, head_x)
            chosen = QRectF(left, r.top(), max(0.0, abs(head_x - mid_x)), r.height())
            # 零点竖线（1px 短竖线，标出"这里是 0"）
            painter.setPen(QPen(QColor(120, 120, 130, 210), 1.0))
            painter.drawLine(QPointF(mid_x, groove.top() - 2.0),
                             QPointF(mid_x, groove.bottom() + 2.0))
            painter.setPen(Qt.PenStyle.NoPen)
        else:
            chosen = QRectF(
                r.left(), r.top(),
                max(0.0, groove.left() + groove.width() * ratio - r.left()), r.height(),
            )
        if chosen.width() > 1.0 and self._track_color is not None:
            # **纯色轨道**（HSL 面板）：只换填充色，几何完全同上。
            base = QColor(self._track_color)
            base.setAlpha(210)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(base)
            painter.drawRoundedRect(chosen, chosen.height() / 2.0, chosen.height() / 2.0)
        elif chosen.width() > 1.0:
            # ⚠⚠ 取色 = `GLASS_BLUE`（唯一的“液态玻璃蓝”），**带 alpha**：
            #   原来这里是不透明的 `ACCENT_HOVER→ACCENT`（#1A6FC4→#005FB8）——
            #   同屏时它比开关那块淡蓝玻璃**深很多**，用户 2026-10-13 就是报这个。
            #   和开关用同一个 alpha ⇒ 合成到底色上的结果一致 ⇒ 看上去就是同一个蓝。
            base = QColor(GLASS_BLUE)
            c_hi, c_lo = base.lighter(112), QColor(base)
            c_hi.setAlpha(GLASS_BLUE_ALPHA)
            c_lo.setAlpha(GLASS_BLUE_ALPHA)
            grad = QLinearGradient(chosen.topLeft(), chosen.bottomLeft())
            grad.setColorAt(0.0, c_hi)
            grad.setColorAt(1.0, c_lo)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QBrush(grad))
            painter.drawRoundedRect(chosen, chosen.height() / 2.0, chosen.height() / 2.0)

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        dark = _current_dark
        span = max(1, self.maximum() - self.minimum())
        ratio = (self.value() - self.minimum()) / span
        cy = self.height() / 2.0
        half = self.LENS_W / 2.0
        groove = QRectF(
            half, cy - self.GROOVE_H / 2.0,
            max(4.0, self.width() - 2 * half), self.GROOVE_H,
        )
        handle_x = groove.left() + groove.width() * ratio
        lens = self._lens_rect(handle_x)

        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        # --- 刻度（画在轨道下面，先画）---
        if self.tickPosition() != QSlider.TickPosition.NoTicks and self.tickInterval() > 0:
            steps = span // max(1, self.tickInterval())
            painter.setPen(
                QPen(QColor(0, 0, 0, 46) if not dark else QColor(255, 255, 255, 40), 1.0)
            )
            for i in range(int(steps) + 1):
                x = groove.left() + groove.width() * (i / max(1, steps))
                painter.drawLine(
                    QPointF(x, groove.bottom() + 3.0), QPointF(x, groove.bottom() + 7.0)
                )

        # ⚠⚠⚠ **不要在这里画“透镜外面的阴影 / 外发光”**（用户 2026-10-13：
        #   “你每次在做胶囊效果时都会留下错误的阴影残留！”）。
        #   透镜 18px 高、控件只有 22px ⇒ 上下各 2px 余量，任何外突的柔影都会被
        #   Qt **硬裁到控件矩形**（旧代码：阴影椭圆 ry=7.2、外发光 ry=12.96 都超过
        #   底边/顶边 ⇒ 切成直角残留，实测边界 alpha 高达 101）。
        #   ⇒ 立体感全靠**透镜内部**：顶部受光带 + 下缘暗带（厚度）+ 内侧一圈边缘光。
        #   判据：`build/probe_capsule_leak.py`。

        # --- ① 轨道（透镜**之外**的部分）---
        self._draw_track(painter, groove, ratio, dark=dark)

        # --- ③ 透镜本体：先画"被放大的轨道"，再叠半透明玻璃 ---
        active = self.isSliderDown() or self.underMouse()
        lens_path = QPainterPath()
        lens_path.addRoundedRect(lens, self.LENS_H / 2.0, self.LENS_H / 2.0)
        painter.save()
        painter.setClipPath(lens_path)
        # 把轨道在透镜里重画一遍（竖直放大）—— 这就是"穿过去"的效果
        self._draw_track(
            painter, groove, ratio, dark=dark,
            zoom=self.LENS_ZOOM, lens_center=lens.center(),
        )
        # 玻璃体：竖直渐变的白玻璃 + 顶部受光（跟玻璃面板同一套语汇）
        # ⚠ 浅色下**不能是纯白**（236 → 222）：卡片本来就是近白，纯白透镜会“浮白”
        #   看不出边界；压一点灰，才有“一块玻璃”的体积。（参考图也是这个道理。）
        face_a = 222 if not dark else 96
        if dark and active:
            face_a = 132
        body = QLinearGradient(QPointF(0.0, lens.top()), QPointF(0.0, lens.bottom()))
        body.setColorAt(0.0, QColor(255, 255, 255, min(255, face_a + 16)))
        body.setColorAt(0.55, QColor(255, 255, 255, face_a))
        body.setColorAt(1.0, QColor(246, 249, 252, max(0, face_a - 14)))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QBrush(body))
        painter.drawRect(lens)
        # 顶部受光带（四要素里的②）
        sheen = QLinearGradient(QPointF(0.0, lens.top()), QPointF(0.0, lens.top() + 7.0))
        sheen.setColorAt(0.0, QColor(255, 255, 255, 190 if not dark else 120))
        sheen.setColorAt(1.0, QColor(255, 255, 255, 0))
        painter.setBrush(QBrush(sheen))
        painter.drawRect(lens)
        # 下缘厚度带（凸起的东西“上面亮、下面暗”）—— 原版那个浮动阴影的替代。
        thick = QLinearGradient(QPointF(0.0, lens.bottom() - 5.0), QPointF(0.0, lens.bottom()))
        thick.setColorAt(0.0, QColor(0, 0, 0, 0))
        thick.setColorAt(1.0, QColor(0, 0, 0, 58 if not dark else 84))
        painter.setBrush(QBrush(thick))
        painter.drawRect(lens)
        # 内侧一圈边缘光（外发光在 22px 高的控件里放不下 ⇒ 改成贴着内侧的亮环，
        # 与上面那圈外侧白描边合成“棱线 + 厚度圈”，跟面板是同一套语汇）。
        inner = lens.adjusted(1.6, 1.6, -1.6, -1.6)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(QColor(255, 255, 255, 118 if not dark else 84), 1.6))
        painter.drawRoundedRect(inner, inner.height() / 2.0, inner.height() / 2.0)
        painter.restore()

        # --- ④ 外缘白描边（贴透镜路径，只探出 0.75px，控件上下各有 2px 余量）---
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(
            QPen(QColor(255, 255, 255, 250) if not dark else QColor(255, 255, 255, 120), 1.5)
        )
        rim = lens.adjusted(0.75, 0.75, -0.75, -0.75)
        painter.drawRoundedRect(rim, rim.height() / 2.0, rim.height() / 2.0)
        # ⚠ 浅色下再加**一圈极淡的暗边**：亮边压在白卡片上会“浮白”
        #   （与 `draw_panel_edge` 同一条道理：亮边必须配一条暗边才立得起来）。
        if not dark:
            painter.setPen(QPen(QColor(0, 0, 0, 40), 1.0))
            painter.drawRoundedRect(lens, self.LENS_H / 2.0, self.LENS_H / 2.0)
        painter.end()


class SliderSpin(QWidget):
    """「滑块 + 可编辑数值框」双通道控件 —— **本项目所有可调参数的标准形态**。

    用户 2026-10-18 立的长期规则（原话）：
      「调整曝光不能只做滑块，还需要能够通过修改数值，滑块拖动的最小单位是 0.05，
        **以后的调整设计都要按照这个规则来**」
    ⇒ HSL、色温/色调、曲线控制点、降噪、镜头校正……**凡是可调项一律用它**，
      不要在页面里手工拼滑块 + QLabel。

    设计要点（每条都对应一个真实的坑）
    ----------------------------------
    · **滑块走整数刻度**：`QSlider` 只有整数，直接按 0.05 步进会有浮点误差；
      内部把"0.05 一档"编码成 **1 个整数刻度**（`steps_per_unit=20`，见 `step`），
      真值 = `刻度 × step`。这样吸附是**精确**的，不会累积 0.0500001。
    · **数值框不边敲边夹**：用户打 `-0.3` 时，敲到 `-` 或 `-0.` 的中间态若被立刻
      clamp，光标会跳、打不下去。所以只在 **回车 / 失焦** 时才解析并夹到合法范围
      （`_commit_text`）。
    · **双向同步但不回环**：滑块→数值框时 `blockSignals(True)`；数值框→滑块时
      同样屏蔽。`valueChanged` 只在**用户真正改变值**时发一次（不管从哪边来）。
    · **固定宽度**：数值框宽度按"最长可能文本"定死，否则位数变化会把滑块挤得一跳一跳
      （`+0.00` ↔ `-10.00`）。
    · 数值框显示带符号两位小数（`+1.25` / `-0.35`），与 ACR 习惯一致。
    """

    # 真值（浮点）变化 —— 已经吸附到 `step` 的整数倍
    valueChanged = pyqtSignal(float)

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        minimum: float = -5.0,
        maximum: float = 5.0,
        step: float = 0.05,
        value: float = 0.0,
        decimals: int = 2,
        label: str = "",
        signed: bool | None = None,
    ) -> None:
        super().__init__(parent)
        self._min = float(minimum)
        self._max = float(maximum)
        self._step = float(step) if step > 0 else 0.05
        self._decimals = int(decimals)
        # 数值框是否显示正号：曝光是 ±EV，`+1.25` 有意义；降噪/锐化是 0–100，
        # `+40` 只是噪音。缺省按 "有负数区间才加号" 自动判断。
        self._signed = (self._min < 0.0) if signed is None else bool(signed)

        # 刻度总数：把 [min, max] 按 step 切成整数格。
        # ⚠ 用 round 而不是 int：0.05 这类二进制不精确的值，`(max-min)/step`
        #   可能算出 199.99999，`int()` 会少一格。
        self._steps = max(1, int(round((self._max - self._min) / self._step)))
        self._decimals = max(0, self._decimals)

        outer = QHBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(8)

        if label:
            self.lbl_name = QLabel(label)
            # 参数名定宽，让同页多个参数的滑块**左端对齐**（对齐才有"表"的感觉）。
            self.lbl_name.setFixedWidth(56)
            outer.addWidget(self.lbl_name, 0)

        self.slider = GlassSlider(Qt.Orientation.Horizontal)
        self.slider.setRange(0, self._steps)
        # singleStep = 1 格 = 一个 `step`（0.05）—— **这就是"最小单位 0.05"**。
        self.slider.setSingleStep(1)
        # pageStep = 20 格 = 1.0 个单位，翻页键才有意义
        self.slider.setPageStep(max(1, int(round(1.0 / self._step))))

        self.spin = GlassDoubleSpin()
        self.spin.setDecimals(self._decimals)
        self.spin.setRange(self._min, self._max)
        self.spin.setSingleStep(self._step)
        # 去界按钮用符号与 ACR 一致，但不带上下箭头的"步进器"感
        # （ACR 的数值框就是纯可编辑的框）。保留 QDoubleSpinBox 以复用玻璃样式。
        self.spin.setButtonSymbols(QDoubleSpinBox.ButtonSymbols.NoButtons)
        self.spin.setAlignment(Qt.AlignmentFlag.AlignRight)
        # ⚠ 固定宽度：位数变化（+0.00 ↔ -5.00）不能把滑块挤得一跳一跳。
        #   55px 是"带符号 + 两位小数"在 13px 字体下的实测宽度（四号字留余量）。
        self.spin.setFixedWidth(64)

        outer.addWidget(self.slider, 1)
        outer.addWidget(self.spin, 0)

        self._blocked = False
        self.slider.valueChanged.connect(self._on_slider_changed)
        # ⚠ 用 `editingFinished`（回车 / 失焦）而不是 `valueChanged`：
        #   边敲边解析会让 "-0.3" 敲到 "-" 时就被夹成 0，光标乱跳。
        self.spin.editingFinished.connect(self._on_spin_committed)

        self.set_value(value, notify=False)

    # ------------------------------------------------------------------ 值
    def step(self) -> float:
        return self._step

    def value(self) -> float:
        """当前真值（已吸附到 `step` 的整数倍）。"""
        return round(self._min + self.slider.value() * self._step, self._decimals)

    def set_value(self, value: float, *, notify: bool = False) -> None:
        """程序化设值（**不触发** `valueChanged`，除非 `notify=True`）。"""
        steps = self._value_to_steps(value)
        self._blocked = True
        try:
            self.slider.setValue(steps)
            self._sync_spin_text()
        finally:
            self._blocked = False
        if notify:
            self.valueChanged.emit(self.value())

    def _value_to_steps(self, value: float) -> int:
        """真值 → 整数刻度（吸附到最近的 step 格）。"""
        v = max(self._min, min(self._max, float(value)))
        steps = int(round((v - self._min) / self._step))
        return max(0, min(self._steps, steps))

    def _set_steps(self, steps: int) -> None:
        steps = max(0, min(self._steps, int(steps)))
        if steps == self.slider.value():
            return
        self._blocked = True
        try:
            self.slider.setValue(steps)
            self._sync_spin_text()
        finally:
            self._blocked = False
        self.valueChanged.emit(self.value())

    def _sync_spin_text(self) -> None:
        """把滑块的值写到数值框（屏蔽信号，避免回环）。

        ⚠ 显示带符号（`+0.00` / `-1.25`），与 ACR 一致。`QDoubleSpinBox` 自己没有
          "正数强制加号"的选项（`setPrefix("+")` 会给负数也加号），所以用
          `textFromValue` 走一遍格式化后再塞回去。
        ⚠ 有没有负数区间决定要不要加号（见 `_signed`）：0–100 的降噪/锐化不加号。
        """
        self.spin.blockSignals(True)
        try:
            v = self.value()
            # 先让 QDoubleSpinBox 按其 decimals 格式化，再按需补正号
            text = self.spin.textFromValue(v)
            if self._signed and not text.startswith("-") and not text.startswith("+"):
                text = "+" + text
            self.spin.lineEdit().setText(text)
        finally:
            self.spin.blockSignals(False)

    # ---------------------------------------------------------------- 事件
    def _on_slider_changed(self, steps: int) -> None:
        if self._blocked:
            return
        self._sync_spin_text()
        self.valueChanged.emit(self.value())

    def _on_spin_committed(self) -> None:
        """回车 / 失焦：解析数值并**在这里**夹到合法范围 + 吸附到 step。"""
        text = self.spin.text().strip()
        try:
            raw = float(text.replace(",", ".")) if text else 0.0
        except ValueError:
            raw = self.value()          # 解析不了：恢复成当前值（不静默改成 0）
        if self._blocked:
            return
        self._set_steps(self._value_to_steps(raw))
        # 无论值有没有变，都把文本规整成 "+0.00" 的显示形态
        self._sync_spin_text()


class _SegPill(QWidget):
    """分段控件里那枚**会滑动**的白色 pill（放在容器里、`lower()` 到按钮底下）。

    ⚠ 为什么不做成“选中项自己画”：那样两个按钮各画各的，切换时只能淡出+淡入，
      没有“一块滑块滑过去”的观感（用户 2026-10-27：“切换动画变成像滑块一样”）。
      画在容器的一个子控件上，位置就能真正地动起来，而且天然在文字底下。
    ⚠ 必须 `WA_TransparentForMouseEvents`：否则它会抢走按钮的点击。
    ⚠ 形状是**胶囊**（半径 = 高度/2，用户 2026-10-27：“想要胶囊一样的滑块效果”）：
      不要写固定圆角 —— 字体 / 缩放一变高度就变，固定值就不再是胶囊。
    """

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        # ⚠⚠ 用户 2026-10-13：“把模式切换的那个**滑块**也做成蓝色液态玻璃”。
        #   取色 = `GLASS_BLUE`（与开关 / 滑块轨道 / 强调按钮**同色号**），
        #   立体感全部画在 pill 自己矩形内（顶部受光 + 下缘厚度带 + 一圈淡边）——
        #   容器只给它 2px 余量，任何外投影都会被 Qt 硬裁成直角残留（§7 硬约束 31）。
        base = QColor(GLASS_BLUE)
        grad = QLinearGradient(QPointF(0.0, 0.0), QPointF(0.0, float(self.height())))
        c_hi, c_lo = base.lighter(124), base.darker(108)
        c_hi.setAlpha(GLASS_BLUE_ALPHA + 20)
        c_lo.setAlpha(GLASS_BLUE_ALPHA + 20)
        grad.setColorAt(0.0, c_hi)
        grad.setColorAt(1.0, c_lo)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        radius = min(rect.width(), rect.height()) / 2.0   # 胶囊
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QBrush(grad))
        painter.drawRoundedRect(rect, radius, radius)
        # 下缘厚度带：pill 是“凸起”的那一层（上面亮、下面暗），
        # ⚠ 画在**自己矩形之内**（胶囊容器只有 2px 余量，任何外投影都会被硬裁成直角残留）。
        thick = QLinearGradient(QPointF(0.0, rect.bottom() - 4.0), QPointF(0.0, rect.bottom()))
        thick.setColorAt(0.0, QColor(0, 0, 0, 0))
        thick.setColorAt(1.0, QColor(0, 0, 0, 46 if _current_dark else 26))
        painter.setBrush(QBrush(thick))
        painter.drawRoundedRect(rect, radius, radius)
        # 参考图里那种按钮都有一圈很淡的边：胶囊在白底容器上光靠白底会“涸不开”。
        # ⚠ 蓝色底上要**亮边**（淡蓝 + 深灰边会像“褪色的实心块”）。
        painter.setBrush(Qt.BrushStyle.NoBrush)
        edge = QColor(255, 255, 255, 110) if _current_dark else QColor(255, 255, 255, 130)
        painter.setPen(QPen(edge, 1.0))
        painter.drawRoundedRect(rect, radius, radius)
        painter.end()


def paint_menubar_item_pill(painter: QPainter, widget: QWidget, rect: QRect) -> None:
    """菜单带条目底下那块液态玻璃 pill（用户 2026-10-27：“每个菜单选项做成第三层卡片的液态玻璃”）。

    ⚠⚠ **为什么不在 `GlassStyle.drawControl(CE_MenuBarItem)` 里做**（我先试的就是那个）：
      QSS 里一有 `QMenuBar::item` 规则，`QStyleSheetStyle` 就**自家绘制**这个元素，
      根本不会转发给我们的 `QProxyStyle` —— 实测那个钩子被调到 **0 次**（加了计数验证）。
      所以改成在 `GlassMenuBar.paintEvent` 里先画 pill、再调 `super().paintEvent()` 画文字。
    """
    # 竖直方向各收 1px：pill 比条目格矮一点，看着才像“浮起来的小块”而不是填格。
    # ⚠ 必须是 **QRect（整数）**：玻璃引擎内部会用它建 `QImage` / `QRect`
    #   （只收 int），传 `QRectF` 会在 paintEvent 里 TypeError → 进程 0xC0000409。
    pill = QRect(rect).adjusted(0, 1, 0, -1)
    if pill.width() < 4 or pill.height() < 4:
        return
    # 形状 = **胶囊**（用户 2026-10-27：要像参考图里那两个按钮）
    radius = pill.height() / 2.0
    # 先铺一层小投影（就是参考图里按钮下面那层淡影）：
    # 投影必须由**菜单栏自己**画（它是父级，先画后装子内容），pill 自己画会被裁。
    paint_panel_shadow(
        painter,
        pill,
        owner=widget,
        radius=radius,
        dpr=widget.devicePixelRatioF() or 1.0,
        dark=_current_dark,
        pad=8,
        offset=2,
        alpha=72 if _current_dark else 30,
    )
    paint_liquid_glass(
        painter,
        pill,
        dark=_current_dark,
        radius=radius,
        backdrop=window_backdrop(widget),
        origin=widget.mapTo(widget.window(), rect.topLeft()),
        tint_alpha=MENUBAR_PILL_VEIL_LIGHT if not _current_dark else None,
        owner=widget,
        params=TIER_MENUBAR_ITEM,
    )


class GlassMenuBar(QMenuBar):
    """菜单栏：悬停 / 展开的条目底下有一块液态玻璃 pill。

    - 悬停：`actionAt()` 自己跟踪（`paintEvent` 里把 hover 与展开合起来看）；
    - 展开：`activeAction()` 非空 → 菜单开着时 pill 就一直亮着；
    - pill 画在**文字之前** → 天然在文字 / 图标下面（不会盖住字）。
    ⚠ 条目之间的间距（用户要求加大）仍然由 QSS `QMenuBar::item` 的 padding / margin 控制。
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._hover_action: QAction | None = None
        self._open_action: QAction | None = None
        self.setMouseTracking(True)

    def addMenu(self, menu):  # noqa: N802 - Qt 命名
        """把每个下拉菜单的“将要弹出 / 已关闭”接进来：菜单开着时条目 pill 一直亮着。

        ⚠ 为什么不直接读 `activeAction()`：实测**弹窗接管之后它就被清空了**
          （程序化 popup 时读到 None）——而系统菜单栏的行为是“菜单开着，条目一直高亮”。
        ⚠ 这里接的是 `addMenu(QMenu)` 这个重载（`_add_menu` 传的是 QMenu 对象），
          不是 `addMenu(str)`；返回值原样透传。
        """
        action = super().addMenu(menu)
        if action is not None:
            try:
                menu.aboutToShow.connect(lambda a=action: self._set_open(a))
                menu.aboutToHide.connect(lambda a=action: self._set_open(None))
            except Exception:
                pass
        return action

    def _set_open(self, action: QAction | None) -> None:
        self._open_action = action
        self.update()

    def _lit_action(self) -> QAction | None:
        """当前该亮着的条目：展开中的优先，其次悬停。

        ⚠ 刻意**不看 `activeAction()`**：它由键盘/程序化激活设置，并且会**一直留着** ——
          实测截图里出现过某个条目（“安全”）一直亮着的情况。悬停与展开这两个信号
          都由我们自己维护，行为确定。
        """
        for candidate in (self._open_action, self._hover_action):
            if candidate is not None and not candidate.isSeparator():
                return candidate
        return None

    def mouseMoveEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        act = self.actionAt(event.position().toPoint())
        if act is not self._hover_action:
            self._hover_action = act
            self.update()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        if self._hover_action is not None:
            self._hover_action = None
            self.update()
        super().leaveEvent(event)

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        if _current_glass:
            act = self._lit_action()
            if act is not None:
                rect = self.actionGeometry(act)
                if rect.isValid() and rect.width() > 2:
                    painter = QPainter(self)
                    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
                    paint_menubar_item_pill(painter, self, rect)
                    painter.end()
        super().paintEvent(event)


class GlassSegGroup(QWidget):
    """分段控件的容器：管那枚会滑动的 pill（输出 / 训练模式切换）。

    - 切换时 `QVariantAnimation` 把 pill 从旧位置滑到新位置（`DURATION` 150ms、OutCubic）；
    - 首次显示 / 改变尺寸（换语言、缩放）直接**就位**，不要从 0 飞过去；
    - 子项是 `GlassSeg`；它们自己不再画选中 pill（见 `GlassSeg.paintEvent`）。
    - 滑动轴由 `VERTICAL` 决定：默认横向；`GlassSegRail` 把它设成竖向（2026-10-17）。
    """

    DURATION = 150
    # 滑动轴：False = 横向（输出/训练模式）；True = 竖向（左侧模式胶囊 `GlassSegRail`）。
    # ⚠ 只影响 pill 的**插值轴与落位**；容器胶囊的绘制与子项接入两条路完全共用。
    VERTICAL = False

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("segGroup")
        self._pill = _SegPill(self)
        self._pill.hide()
        self._end_rect = QRect()
        # ⚠ 用集合记已接过的子项：`showEvent` 与 `childEvent` 两条路都会进
        self._connected: set[int] = set()
        self._anim = QVariantAnimation(self)
        self._anim.setDuration(self.DURATION)
        self._anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._anim.valueChanged.connect(self._on_anim)

    # ---- 子项接入 ---------------------------------------------------------
    def childEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        super().childEvent(event)
        if event.type() == QEvent.Type.ChildAdded:
            # ⚠⚠ `childEvent` 会在 `super().__init__()` **期间**就被调用（Qt 自己往里加子对象），
            #   那时 `_pill` / `_connected` 还不存在 —— 直接访问就是 AttributeError →
            #   paintEvent/事件里抛异常 → 进程 0xC0000409 崩。所以这里一律用 getattr 兜。
            if getattr(self, "_connected", None) is not None:
                self._hook_child(event.child())
            pill = getattr(self, "_pill", None)
            if pill is not None:
                pill.lower()   # ⚠ 保持在最底层，别盖住按钮

    def _hook_child(self, child) -> None:
        """把一个 `GlassSeg` 子项接上（幂等）。

        ⚠⚠ 不能只靠 `childEvent`：实测按钮是被 `layout.addWidget()` 重父过来的，
          `childEvent` 这两条路里**有一条没进**（接手事件根本没触发），
          结果切换时 pill 一动不动。所以 `showEvent` 里再扫一遍子项兑底。
        """
        if not isinstance(child, GlassSeg):
            return
        key = id(child)
        if key in self._connected:
            return
        self._connected.add(key)
        child.toggled.connect(self._on_child_toggled)

    def _hook_children(self) -> None:
        for child in self.children():
            self._hook_child(child)

    def _on_child_toggled(self, checked: bool) -> None:
        if checked:
            self._travel(animate=True)

    # ---- 几何 -------------------------------------------------------------
    def _target(self) -> QRect | None:
        for child in self.children():
            if isinstance(child, GlassSeg) and child.isChecked():
                return child.geometry()
        return None

    def _apply(self, rect: QRect) -> None:
        self._pill.setGeometry(rect)
        self._pill.show()
        self._pill.raise_()   # 再压一下：必须在按钮之下
        self._pill.lower()
        self._pill.update()

    def _travel(self, *, animate: bool) -> None:
        target = self._target()
        if target is None:
            self._pill.hide()
            return
        self._anim.stop()
        if not animate or not self.isVisible() or self._pill.geometry().isEmpty():
            self._apply(target)
            return
        # ⚠ 动画的是**整个矩形**（x / y / 宽 / 高），不是单一坐标（2026-10-17）：
        #   横向模式切换两格等宽时看不出区别，但「RAW 编辑页的 7 个页签」**不等宽**
        #   （内容定宽），只插值 x 会让滑块宽度在起步瞬间"跳"一下。QRect 是可以被
        #   QVariantAnimation 插值的类型（实测 valueChanged 逐帧给 QRect）。
        self._anim.setStartValue(self._pill.geometry())
        self._anim.setEndValue(target)
        self._end_rect = target
        self._anim.start()

    def _on_anim(self, value) -> None:
        if isinstance(value, QRect):
            self._apply(value)
            return
        # 旧式数值（只有矩形无法插值时的退路；正常不会走到）。
        pos = int(round(float(value)))
        if self.VERTICAL:
            rect = QRect(self._end_rect.x(), pos, self._end_rect.width(), self._end_rect.height())
        else:
            rect = QRect(pos, self._end_rect.y(), self._end_rect.width(), self._end_rect.height())
        self._apply(rect)

    def showEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        super().showEvent(event)
        self._hook_children()   # 兑底：此刻子项肯定都建好了（见 `_hook_child` 的 ⚠⚠）
        self._travel(animate=False)

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        """自绘**胶囊**容器 + 滑块的投影。

        ⚠⚠ 容器底色**不能交给 QSS**（2026-10-27 实测）：`QWidget#segGroup` 这条规则
          在本机对 Python 子类 `GlassSegGroup` **不生效** —— 实测容器
          `WA_StyledBackground=False`、底色像素仍是卡片的 `#ffffff`、
          `#seg:checked` 的 `font-weight: 600` 也没生效。后果就是用户看到的
          “胶囊的两头不够圆”（可见的其实是别的东西，容器根本没画）。
          所以底色 + 边框一律在这里自绘，**半径 = min(w,h)/2**，两端必定是半圆。
        ⚠ 滑块是子控件，它的投影必须由容器画（自己画会被裁）。
        """
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        radius = min(rect.width(), rect.height()) / 2.0   # 胶囊
        # ① 容器底：一层冷色薄雾（浅） / 一层白雾（深）—— 白滑块坐上去才看得见。
        fill = (QColor(255, 255, 255, 24) if _current_dark
                else QColor(120, 140, 170, 26))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QBrush(fill))
        painter.drawRoundedRect(rect, radius, radius)
        # ② 滑块的**立体感靠在它自己内部的厚度带**，这里不画外投影。
        # ⚠⚠⚠ 原来这里有一块 `paint_panel_shadow(pad=7, offset=2)`（用户 2026-10-13：
        #   “你每次在做胶囊效果时都会留下错误的阴影残留！”）。真因：容器只给按钮
        #   `setContentsMargins(2,2,2,2)` ⇒ pill 离容器边缘只有 **2px**，
        #   而那块投影要 **7px** —— 超出的部分被 Qt **硬裁**在容器边界上，
        #   就是一条直角灰边。
        #   ✱ 推论（一般规律，别再试）：**柔影需要真实空间**，而控件只能在**自己的
        #     矩形内**绘制 ⇒ 要么给控件留出 pad 级别的内边距，要么交给有余量的
        #     祖先去画（卡片/窗口）。没余量就**不要画外投影**。
        #   守门：`build/probe_capsule_leak.py`（含分段控件余量检查）。
        # ③ 容器自己的亮边（玻璃边缘）——也走胶囊
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(QColor(255, 255, 255, 200 if not _current_dark else 70), 1.0))
        painter.drawRoundedRect(rect, radius, radius)
        painter.end()

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        super().resizeEvent(event)
        # 尺寸变了（语言 / 缩放）：动画没意义，直接对齐。
        if self._anim.state() != QVariantAnimation.State.Running:
            self._travel(animate=False)


class GlassSeg(QPushButton):
    """分段控件（输出/训练模式）里的一个项：玻璃底 + 选中时的白色 pill。

    ⚠ 选中的 pill 由**容器**（`GlassSegGroup`）画，这样它才能滑动（见那里的说明）。
      这里只画自己的玻璃底与悬停薄纱。
    ⚠ 数值沿用原 `seg_pill`（浅 0.92→0.66 / 深 0.30→0.16），保证观感不变。
    ⚠ `#seg` 的 QSS 背景现在是透明的，但 **1px 边框必须留着**（选中态才有定义，
      而且边框宽度是尺寸的一部分 —— 抽掉就会让“输”字被裁）。
    """

    RADIUS = 6

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        # ⚠⚠ 用**属性选择器**（QSS `QPushButton[segItem="true"]`），不要只靠 objectName 的 `#seg`：
        #   2026-10-27 实测按 objectName 的那条规则对 Python 子类 `GlassSeg` **不生效**，
        #   于是它落到了通用 `QPushButton {{ background-color: btn_fill }}` 上 ——
        #   每个条目都带一块白底、圆角 8，用户看到的就是“胶囊的两头不够圆”。
        #   本仓库别处（`[glass="true"]` / `[runAction="true"]`）一直在用属性选择器。
        self.setProperty("segItem", True)

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        # 选中项的底就是容器那枚滑过来的 pill，自己再画一层就把它盖住了（也滑不起来）。
        # ⚠⚠ **未选中且没悬停时不要画玻璃底**（2026-10-27 改成胶囊后发现）：每个条目都
        #   带一块白底时，整个控件看上去是“两个各自独立的按钮”，而不是
        #   “一个容器 + 一枚会滑过去的滑块” —— 用户要的是后者。
        lit = self.underMouse() or self.isDown()
        if lit and not self.isChecked():
            painter = QPainter(self)
            # 悬停玻璃也走**胶囊**（半径 = 半高），跟滑块的形状一致。
            paint_control_glass(
                self,
                painter,
                radius=min(self.width(), self.height()) / 2.0,
                veil=PANEL_VEIL_LIGHT,
                hover=True,
                pressed=self.isDown(),
            )
            painter.end()
        super().paintEvent(event)


class GlassSegRail(GlassSegGroup):
    """**竖向**分段胶囊：左侧控件槽里的「R / 主界面」切换（用户 2026-10-17）。

    用户原话：“红框处做一个像输入/输出切换的胶囊滑块，只是变成上下切换，
    上面是 R（预留一个空白页），下面是软件图标把黑底扣掉之后的样子”。

    与横向 `GlassSegGroup` 只差**滑动轴**（`VERTICAL = True`，pill 沿 y 滑过去），
    容器胶囊、悬停玻璃、子项接入一律复用。

    ⚠ 尺寸是**写死的**（宽 44 × 高 48 一格）：槽只有 `LEFT_RAIL_WIDTH`(48px) 宽，
      条目再按 sizeHint 撑开就会把 `R` / 图标挤出胶囊；而且这格不随语言变化
      （文字只有 "R"，图标是图片）⇒ 不需要像横向模式按钮那样按语言实测宽度。
    ⚠ 条目里**不要**留 QSS 的 `padding: 5px 14px`（横向模式按钮的呼吸位）：
      44px 宽里左右各 14px 就只剩 16px，28px 的图标会被裁。调用方负责清零 padding。
    """

    VERTICAL = True

    SEGMENT_W = 44
    SEGMENT_H = 48
    PAD = 2          # 与横向 `GlassSegGroup` 的 `setContentsMargins(2,2,2,2)` 同值
    GAP = 2          # 与横向的 `setSpacing(2)` 同值

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        # 容器总尺寸 = 两格 + 上下内边距 + 中间间距（宽度 = 一格 + 左右内边距 = 48）。
        self.setFixedSize(
            self.SEGMENT_W + self.PAD * 2,
            self.SEGMENT_H * 2 + self.PAD * 2 + self.GAP,
        )


class GlassSwitch(QCheckBox):
    """液态玻璃开关（iOS 那种「轨道 + 会滑过去的玻璃圆钮」）。

    用户 2026-10-12：“把「输出」的开关做成这种滑块式的液态玻璃风格，但是要把绿色
    改成蓝色” —— 参考图是一枚绿色胶囊开关；这里的“打开”轨道用**强调蓝**
    （浅 `ACCENT` #005FB8 / 深 `ACCENT_DARK` #60CDFF），与全局强调色一致。

    【为什么继承 QCheckBox】
      · 调用方与自检到处在用 `setChecked / isChecked / toggled / setEnabled /
        text / setToolTip`（`main_window` 里 6 处、`gui_smoke_test` 里十几处），
        继承它**一行调用代码都不用改**；
      · `tools/text_clip_scan.py` 是按 `isinstance(QAbstractButton)` +
        `isCheckable()` 走 `CT_CheckBox` 量“文字要多少宽度”的 —— 换成
        `QAbstractButton` 就会走 `CT_PushButton`，量出来的宽度不再匹配。
    ⚠⚠ `paintEvent` **全自绘**（不调 `super().paintEvent`），于是：
      · `QCheckBox::indicator` 的 QSS 与 `GlassStyle._draw_box` 都不再参与；
      · 文字必须**自己画**（不然这个控件旁边就没有“输出”两个字了）；
      · `sizeHint` 必须自己按 `fontMetrics` 量 —— 宽度随语言变（中/英），
        量少了 `text_clip_scan` 会当场报“文字被裁”。
    ⚠ 圆钮用 `QVariantAnimation` 滑过去（150ms OutCubic，与 `GlassSegGroup` 同一手感）；
      首次显示 / 改尺寸时**直接就位**，不要从 0 飞过去。
    ⚠ 尺寸走常量而不是“让 QSS 撑”：轨道宽高比 40:22 接近参考图；圆钮直径 = 轨道高 - 2×内缩。
    """

    TRACK_W = 40
    TRACK_H = 22
    KNOB_PAD = 2          # 圆钮与轨道边缘的间隙 → 圆钮直径 = TRACK_H - 2×KNOB_PAD
    GAP = 9               # 轨道与文字的间距
    PAD_RIGHT = 2         # 文字右侧余量：防止亚像素舍入把最后一笔切掉
    # ⚠⚠ **四边内边距（必须有）**：键盘焦点圈是画在轨道**外面**的
    #   （`track.adjusted(-2,-2,2,2)`，线宽 1.6 ⇒ 最多探出 2.8px），
    #   而轨道以前是贴着控件左/上/下边的 ⇒ 焦点圈被 Qt 硬裁，Tab 过来时
    #   只看得到右边一条竖线（和阴影残留是同一类缺陷，见
    #   `build/probe_capsule_leak.py`）。所以轨道四边各留 3px。
    PAD = 3
    DURATION = 150

    def __init__(self, text: str = "", parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        # ⚠ 用**属性选择器**（跟 `[glass="true"]` / `[segItem="true"]` 一个套路）：
        #   本仓库实测过，按 objectName 或裸类名的 QSS 规则对 Python 子类会失效。
        self.setProperty("glassSwitch", True)
        self._progress = 1.0 if self.isChecked() else 0.0
        self._anim = QVariantAnimation(self)
        self._anim.setDuration(self.DURATION)
        self._anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._anim.valueChanged.connect(self._on_anim)
        self.toggled.connect(self._on_toggled)
        # 焦点圈**只在键盘 Tab 过来时**画：鼠标点一下就在开关周围留一圈蓝框很怪
        # （其它控件都没有这种“点一下就戴个圈”的行为）。
        self._focus_from_keyboard = False

    # ---- 尺寸 -------------------------------------------------------------
    def text_hint_width(self) -> int:
        """整块控件需要多宽（轨道 + 间距 + 文字）。

        ⚠⚠ 这个名字是**给 `tools/text_clip_scan.py` 用的约定**：那个扫描器对
          `QAbstractButton` 默认走 `QStyle.sizeFromContents(CT_CheckBox)`，
          量的是“系统 indicator + QSS spacing + 文字” —— 而本控件**全自绘**，
          QSS 那套完全不参与，于是会量出一个偏小的值（＝真被裁也扫不出来）。
        """
        return self.sizeHint().width()

    def sizeHint(self) -> QSize:                                            # noqa: N802
        fm = QFontMetrics(self.font())
        text_w = fm.horizontalAdvance(self.text()) if self.text() else 0
        text_part = self.GAP + text_w + self.PAD_RIGHT if text_w else 0
        return QSize(
            self.PAD + self.TRACK_W + text_part + self.PAD,
            max(self.TRACK_H, fm.height()) + 2 * self.PAD,
        )

    def minimumSizeHint(self) -> QSize:                                     # noqa: N802
        return self.sizeHint()

    # ---- 动画 -------------------------------------------------------------
    def _on_toggled(self, checked: bool) -> None:
        target = 1.0 if checked else 0.0
        # ⚠ 不可见 / 还没上屏时**直接就位**：否则首帧会看到圆钮从左边飞过去。
        if not self.isVisible() or self._progress == target:
            self._progress = target
            self.update()
            return
        self._anim.stop()
        self._anim.setStartValue(float(self._progress))
        self._anim.setEndValue(target)
        self._anim.start()

    def _on_anim(self, value) -> None:
        self._progress = float(value)
        self.update()

    def showEvent(self, event) -> None:                                     # noqa: N802
        super().showEvent(event)
        self._anim.stop()
        self._progress = 1.0 if self.isChecked() else 0.0
        self.update()

    def resizeEvent(self, event) -> None:                                   # noqa: N802
        super().resizeEvent(event)
        self.update()

    def enterEvent(self, event) -> None:                                    # noqa: N802
        super().enterEvent(event)
        self.update()   # 悬停要把轨道提亮一点（见 paintEvent）

    def leaveEvent(self, event) -> None:                                    # noqa: N802
        super().leaveEvent(event)
        self.update()

    def focusInEvent(self, event) -> None:                                  # noqa: N802
        super().focusInEvent(event)
        reason = event.reason()
        self._focus_from_keyboard = reason in (
            Qt.FocusReason.TabFocusReason,
            Qt.FocusReason.BacktabFocusReason,
            Qt.FocusReason.ShortcutFocusReason,
        )
        self.update()

    def focusOutEvent(self, event) -> None:                                 # noqa: N802
        super().focusOutEvent(event)
        self._focus_from_keyboard = False
        self.update()

    def mousePressEvent(self, event) -> None:                               # noqa: N802
        self._focus_from_keyboard = False
        super().mousePressEvent(event)

    # ---- 绘制 -------------------------------------------------------------
    def paintEvent(self, event) -> None:                                    # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        dark = _current_dark
        on = self._progress
        ty = max(0.0, (self.height() - self.TRACK_H) / 2.0)
        track = QRectF(float(self.PAD), ty, float(self.TRACK_W), float(self.TRACK_H))
        radius = self.TRACK_H / 2.0        # 胶囊
        path = QPainterPath()
        path.addRoundedRect(track, radius, radius)

        painter.save()
        if not self.isEnabled():
            painter.setOpacity(0.45)

        # ⚠⚠⚠ **这里千万不要再画“控件外面的浮动阴影”**（用户 2026-10-13：
        #   “你每次在做胶囊效果时都会留下错误的阴影残留！”）。
        #   Qt 会把子控件的绘制**硬裁到它自己的矩形**，而这个控件高 22px、胶囊就把
        #   22px 占满了 —— 任何比胶囊大的柔影（旧代码是 rx=TRACK_W×0.62、下缘还超出
        #   底边 10px 的椭圆）都会被切成**直角灰块**，在卡片上就是一块“方形阴影残留”。
        #   要做到“真的浮在卡片上”，除非给控件留出 ~15px 内边距（跨层），
        #   而那是布局代价 ⇒ **改为把阴影画在胶囊**内部**：凸起的东西上面亮、下面暗，
        #   下缘一道暗带就是它自己的厚度**（与 `draw_panel_edge_v2` 的“厚度带”同一条道理）。
        #   判据：`build/probe_capsule_leak.py`（控件最外 1px 上、形状之外的 alpha 必须 ≤ 4）。

        # ② 槽：中性冷玻璃。悬停提亮一档（“能按”的反馈，与其它玻璃控件一致）。
        slot_a = (52 if dark else 88) + (18 if self.underMouse() and self.isEnabled() else 0)
        slot = QColor(198, 208, 224, slot_a) if not dark else QColor(255, 255, 255, slot_a)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QBrush(slot))
        painter.drawPath(path)
        # 槽上沿压一道极淡的暗：读起来才是“陷进去的凹槽”，而不是贴上去的一块色斑。
        painter.setClipPath(path)
        inner = QLinearGradient(QPointF(0.0, track.top()), QPointF(0.0, track.top() + 7.0))
        inner.setColorAt(0.0, QColor(0, 0, 0, 46 if not dark else 66))
        inner.setColorAt(1.0, QColor(0, 0, 0, 0))
        painter.setBrush(QBrush(inner))
        painter.drawRect(track)
        painter.setClipping(False)

        # ② 打开态的强调蓝玻璃：**叠在槽上**、透明度 = 动画进度 ⇒ 与圆钮同步渐变。
        # ⚠⚠ 用户 2026-10-12：“更想要「玻璃感的淡蓝」（更透、更像一块蓝玻璃）”
        #   ⇒ **不是**不透明的色块：身后那块底透得上来；再叠顶部白色受光带 + 一圈亮边
        #     + 下缘厚度带 ⇒ 读起来是“一块蓝玻璃”。
        # ⚠ 用户 2026-10-13：“三个蓝色的颜色不一致” ⇒ 取色改成 `GLASS_BLUE`
        #   （与滑块已选轨道、强调按钮**同色号**），alpha 也提高了一大截：
        #   原来的 118/148 合成到近白卡片上会变成一块**粉蓝**，与同屏的 #4E7CA1 轨
        #   摆在一起就是两个蓝。现在用 `GLASS_BLUE_ALPHA`，同屏对比看不出色差。
        if on > 0.001:
            painter.save()
            painter.setOpacity(painter.opacity() * on)
            # ⚠⚠ 取色 = `GLASS_BLUE`（**唯一**的“液态玻璃蓝”，见它的定义）：
            #   上端略亮、下端就是这个色号 —— 同色号的两个明度，不再引入第三个蓝。
            base = QColor(GLASS_BLUE)
            c_hi = base.lighter(118)
            c_lo = QColor(base)
            glass_a = GLASS_BLUE_ALPHA      # ← “淡蓝玻璃”的关键：半透明（身后透得上来）
            c_hi.setAlpha(glass_a)
            c_lo.setAlpha(glass_a)
            grad = QLinearGradient(QPointF(0.0, track.top()), QPointF(0.0, track.bottom()))
            grad.setColorAt(0.0, c_hi)
            grad.setColorAt(1.0, c_lo)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QBrush(grad))
            painter.drawPath(path)
            # 玻璃的顶部受光：一条贴着上沿的白色亮带（“液态玻璃”四要素里的②）。
            painter.setClipPath(path)
            sheen = QLinearGradient(QPointF(0.0, track.top()), QPointF(0.0, track.top() + 9.0))
            sheen.setColorAt(0.0, QColor(255, 255, 255, 132 if not dark else 96))
            sheen.setColorAt(1.0, QColor(255, 255, 255, 0))
            painter.setBrush(QBrush(sheen))
            painter.drawRect(track)
            # 下缘厚度带（原“浮动阴影”的替代，见上面 ⚠⚠⚠）：
            # 凸起的玻璃球/胶囊是“上面受光、下面吸光”⇒ 下缘一道暗带 = 厚度。
            # ⚠ 跟 `sheen` 一样在 `setClipPath(path)` 里 ⇒ 不可能溢到胶囊外。
            thick = QLinearGradient(
                QPointF(0.0, track.bottom() - 5.0), QPointF(0.0, track.bottom())
            )
            thick.setColorAt(0.0, QColor(0, 0, 0, 0))
            thick.setColorAt(1.0, QColor(0, 0, 0, 60 if not dark else 86))
            painter.setBrush(QBrush(thick))
            painter.drawRect(track)
            painter.setClipping(False)
            painter.restore()

        # ③ 轨道自己的描边：跟背景几乎同色时，靠这条线才看得出“这里有一条槽”。
        # ⚠ 打开态的描边改成**亮边**（参考里那块蓝玻璃的“边缘高光”）：淡蓝底 + 白边
        #   才是玻璃；淡蓝底 + 深灰边会像“褪色的实心块”。
        painter.setBrush(Qt.BrushStyle.NoBrush)
        if on > 0.5:
            mix = min(1.0, (on - 0.5) * 2.0)
            base_edge = QColor(255, 255, 255, 128) if dark else QColor(255, 255, 255, 210)
            closed_edge = QColor(255, 255, 255, 96) if dark else QColor(0, 0, 0, 26)
            edge = QColor(
                int(closed_edge.red() + (base_edge.red() - closed_edge.red()) * mix),
                int(closed_edge.green() + (base_edge.green() - closed_edge.green()) * mix),
                int(closed_edge.blue() + (base_edge.blue() - closed_edge.blue()) * mix),
                int(closed_edge.alpha() + (base_edge.alpha() - closed_edge.alpha()) * mix),
            )
        else:
            edge = QColor(255, 255, 255, 96) if dark else QColor(0, 0, 0, 26)
        painter.setPen(QPen(edge, 1.0))
        painter.drawPath(path)

        # ③ 轨道自己的描边：跟背景几乎同色时，靠这条线才看得出“这里有一条槽”。
        painter.setBrush(Qt.BrushStyle.NoBrush)
        edge = QColor(255, 255, 255, 96) if dark else QColor(0, 0, 0, 26)
        painter.setPen(QPen(edge, 1.0))
        painter.drawPath(path)

        # ④ 圆钮：先投影（投影必须**夹在胶囊里** —— 它比胶囊高 1px，不夹就会在
        #    控件上下边缘被硬裁出一条直角残留），再画球。
        knob_d = float(self.TRACK_H - 2 * self.KNOB_PAD)
        kx = track.left() + self.KNOB_PAD + on * (self.TRACK_W - 2.0 * self.KNOB_PAD - knob_d)
        krect = QRectF(kx, track.top() + self.KNOB_PAD, knob_d, knob_d)
        shadow = QRadialGradient(
            QPointF(krect.center().x(), krect.center().y() + 1.0),
            knob_d / 2.0 + 1.0,
        )
        shadow.setColorAt(0.0, QColor(0, 0, 0, 70 if not dark else 110))
        shadow.setColorAt(0.62, QColor(0, 0, 0, 36 if not dark else 60))
        shadow.setColorAt(1.0, QColor(0, 0, 0, 0))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QBrush(shadow))
        painter.setClipPath(path)
        painter.drawEllipse(
            QPointF(krect.center().x(), krect.center().y() + 1.0),
            knob_d / 2.0 + 1.0, knob_d / 2.0 + 1.0,
        )
        painter.setClipping(False)
        ball = QLinearGradient(QPointF(0.0, krect.top()), QPointF(0.0, krect.bottom()))
        ball.setColorAt(0.0, QColor(255, 255, 255, 255))
        ball.setColorAt(1.0, QColor(238, 241, 245, 250))
        painter.setBrush(QBrush(ball))
        painter.drawEllipse(krect)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(QColor(0, 0, 0, 28) if not dark else QColor(255, 255, 255, 46), 1.0))
        painter.drawEllipse(krect)

        # ⑤ 文字（自绘 paintEvent 不调基类 ⇒ 必须自己画，见类注释的 ⚠⚠）。
        text = self.text()
        if text:
            fm = QFontMetrics(self.font())
            tx = track.right() + self.GAP
            trect = QRectF(
                tx, 0.0, max(0.0, self.width() - tx - self.PAD - self.PAD_RIGHT),
                float(self.height()),
            )
            if self.isEnabled():
                painter.setPen(QColor(theme_text_color()))
            else:
                painter.setPen(QColor(TEXT_DISABLED_DARK if dark else TEXT_DISABLED_LIGHT))
            painter.drawText(
                trect,
                int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                fm.elidedText(text, Qt.TextElideMode.ElideNone, int(trect.width())),
            )
        # ⑥ 键盘焦点圈（自绘控件默认没有焦点提示，Tab 过来会“不知道在哪”）。
        if self.hasFocus() and self._focus_from_keyboard:
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(QColor(GLASS_BLUE), 1.6))
            r = track.adjusted(-2.0, -2.0, 2.0, 2.0)
            painter.drawRoundedRect(r, r.height() / 2.0, r.height() / 2.0)
        painter.restore()
        painter.end()


class SecretLineEdit(GlassInput):
    """密钥输入框。

    行为（硬约束 #3）：
        - 未填时用 placeholder 展示掩码形式（sk-****xxxx）；
        - 输入时用密码回显模式，避免肩窥；
        - 提供「显示」切换，便于用户核对粘贴是否正确。
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setEchoMode(QLineEdit.EchoMode.Password)
        self.setPlaceholderText(self._default_placeholder())
        self._toggle_button: QPushButton | None = None

    def _default_placeholder(self) -> str:
        """未填密钥时的占位提示。

        构造与「删除密钥后恢复」两处共用同一句：以前是手抄两份，
        改一处忘一处就会出现"删掉密钥后提示还写着已保存"这类状态不一致。
        """
        return T("粘贴 API 密钥（只存系统密钥链，不写配置文件）")

    def attach_toggle(self, button: QPushButton) -> None:
        """把一个按钮绑定为"显示/隐藏"切换。"""
        self._toggle_button = button
        button.setCheckable(True)
        button.toggled.connect(self._on_toggle)

    def _on_toggle(self, checked: bool) -> None:
        self.setEchoMode(
            QLineEdit.EchoMode.Normal if checked else QLineEdit.EchoMode.Password
        )
        if self._toggle_button is not None:
            self._toggle_button.setText(T("隐藏") if checked else T("显示"))

    def show_masked_placeholder(self, masked: str) -> None:
        """把已保存的密钥以掩码形式展示在 placeholder 里。

        刻意**不**把真实密钥填进输入框：输入框内容可能被"复制到剪贴板"
        或屏幕共享泄露，而 placeholder 只是提示"这里已有一个密钥"。
        用户若想替换，直接在框里输入新值即可。
        """
        self.setPlaceholderText(TF('已保存密钥：{0}（留空表示继续使用）', masked))
        self.clear()

    def clear_masked_placeholder(self) -> None:
        """把 placeholder 恢复成"没有已保存密钥"的原始文案。

        删除密钥后必须调用它：否则输入框还写着「已保存密钥：sk-****a1b2」，
        而实际上密钥已经被删掉了 —— 用户会以为删除没生效。
        界面上的每一处提示都必须与真实状态一致（本项目的老规矩）。
        """
        self.setPlaceholderText(self._default_placeholder())
        self.clear()


class LabeledPathPicker(QWidget):
    """一行：[标签] [路径输入框] [浏览按钮]。"""

    def __init__(
        self,
        label: str,
        button_text: str = T("浏览…"),
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        self._label = QLabel(label)
        self._label.setMinimumWidth(88)
        fit_label_width(self._label)
        self.edit = GlassInput()
        self.edit.setPlaceholderText(T("留空则使用默认位置"))
        self.button = GlassButton(T(button_text))
        # 宽度按**文字实测**给下界，不写死：英文的 "Browse…" 比中文的 "浏览…" 宽，
        # 写死 80px 在英文下就会把省略号那截切掉（本项目在"显示/保存"两个按钮上踩过）。
        self.button.setMinimumWidth(
            QFontMetrics(self.button.font()).horizontalAdvance(self.button.text()) + 28
        )

        layout.addWidget(self._label)
        layout.addWidget(self.edit, 1)
        layout.addWidget(self.button)


class QualitySlider(QWidget):
    """输出 JPG 质量滑块：直接使用 Photoshop 的 0–12 刻度。

    【为什么是滑块而不是四档下拉】这是本项目做过的一次重要修正：
        原方案的下拉是 libjpeg 语义的四档（低/中/高/最高），需要再映射到
        Photoshop 的 0–12。但 PS 只有 13 档，四档压进去后必然有档位撞车、
        产出完全相同的文件；而真实的 libjpeg q100 在 PS 里根本无法表达
        （上限 12 约等于 libjpeg 97），于是"最高"这个档位名与实际产出对不上。
        改成直接暴露 0–12 后，用户选什么、Photoshop 就得到什么。

    控件构成：一行"数值 + 定性描述 + libjpeg 等效值"的实时文字，加一根带刻度的
    滑块。文字一律由 constants.describe_ps_quality() 生成，**不在这里复制一份
    文案**——以前就是界面文案与常量表两份数据，改了常量表界面就开始说谎。
    """

    # 值变化信号（转发内部 QSlider 的）。
    # 界面层要"记住用户选的输出质量"，但不应该去戳内部属性 self.slider ——
    # 那是实现细节，一旦以后换控件就会静默失效。这里开一个正式出口。
    valueChanged = pyqtSignal(int)

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        compact: bool = False,
    ) -> None:
        super().__init__(parent)
        # compact=True 用于"与开始按钮同一行"的底栏：那里空间紧张，
        # 说明文字与滑块都收窄、并且不画刻度。
        self._compact = compact

        # 说明文字。最小宽度在 refresh_caption() 里按**当前字体**实测后设置，
        # 不能只在这里算一次：构造时主题（QSS 里的 font-family）还没装上，
        # 量到的是默认字体，主题一装字体就变，原先算好的宽度就不够了。
        self._caption = QLabel()

        self.slider = GlassSlider(Qt.Orientation.Horizontal)
        self.slider.setRange(PS_JPEG_QUALITY_MIN, PS_JPEG_QUALITY_MAX)
        self.slider.setValue(DEFAULT_PS_JPEG_QUALITY)
        # 每一档画一个刻度：13 档跨度不大，全部标出比只标端点更有指导性。
        # 紧凑模式不画刻度：底栏高度有限，刻度线反而显得拥挤。
        if not compact:
            self.slider.setTickPosition(QSlider.TickPosition.TicksBelow)
            self.slider.setTickInterval(1)
        # singleStep / pageStep 都设为 1：默认 pageStep 是 10，
        # 按一下方向键或翻页键会直接跳十档，在 0–12 的尺度上等于跳过整个区间。
        self.slider.setSingleStep(1)
        self.slider.setPageStep(1)
        # 紧凑模式下滑块只要 96px：底栏那一行同时挤着四个控件，
        # 滑块给得太多就会把说明文字挤到显示不全（反过来说，滑块本身
        # 是 stretch 的，窗口宽时它会自己变长，不差这一点最小宽度）。
        self.slider.setMinimumWidth(96 if compact else 240)
        self.slider.setToolTip(
            TF('Photoshop 的 JPEG 质量刻度，范围 {0}–{1}；数值越大画质越高、文件越大。{2} 是 Photoshop 的上限。', PS_JPEG_QUALITY_MIN, PS_JPEG_QUALITY_MAX, PS_JPEG_QUALITY_MAX)
        )
        self.slider.valueChanged.connect(self._refresh_caption)
        self.slider.valueChanged.connect(self.valueChanged.emit)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(2)
        layout.addWidget(self._caption)
        layout.addWidget(self.slider)

        self._refresh_caption(self.slider.value())

    def value(self) -> int:
        """当前 Photoshop 质量刻度（0–12）。"""
        return self.slider.value()

    def setValue(self, value: int) -> None:  # noqa: N802 —— 跟随 Qt 的驼峰命名
        """设置质量值。超出 0–12 会被**夹紧**而不是抛异常。

        夹紧而非报错，是因为这个值可能来自用户手写的命令行参数或旧配置文件，
        为了一个越界数字直接让程序失败，体验上得不偿失；实际使用的值会打印在日志里。
        """
        self.slider.setValue(clamp_ps_quality(value))

    def _refresh_caption(self, value: int) -> None:
        """滑块移动时刷新说明文字；极低画质时标红并加警示前缀。

        为什么这里只标红、不弹模态框：滑块是连续控件，用户从 12 拖到 0
        会逐档经过每一个值，在 valueChanged 里弹框会让拖动直接卡死
        （而且是连续弹十几次）。真正的拦截放在"开始导出"那一步，
        一次任务只问一次。
        """
        text = quality_caption(value, compact=self._compact)
        # 完整说明（含 libjpeg 等效值）放 tooltip：主文案为了放得下已经把
        # 括号里的内容去掉了，信息不能就这么丢掉。
        full = describe_ps_quality(value)
        # 最小宽度必须**在这里**校正（而不是只在构造时算一次）：
        # 字体可能已经变了（主题刚装上 / 换了主题）。值没变就不重复设，
        # 否则每拖一下滑块都会触发一次布局重排。
        needed = _caption_required_width(self._caption.font(), compact=self._compact)
        if needed != self._caption.minimumWidth():
            self._caption.setMinimumWidth(needed)
        if is_very_low_quality(value):
            self._caption.setText(text)
            # 警示色走语义令牌（随主题变）：原先写死浅色主题的 #c0392b，
            # 深色主题下这段加粗警示几乎看不清。refresh_caption() 会在
            # 换主题时重新走一遍这里，把颜色换成新主题的值。
            self._caption.setStyleSheet(
                TF('color: {0}; font-weight: bold;', semantic_color("err"))
            )
            # 这一行放不下完整警告，悬停时给出全文。
            self._caption.setToolTip(describe_low_quality_warning(value))
        else:
            self._caption.setText(text)
            # 必须显式清空：内联样式会一直粘在控件上，
            # 否则用户把滑块拖回高档后标签仍然是红的。
            self._caption.setStyleSheet("")
            self._caption.setToolTip(full)

    def caption_text(self) -> str:
        """当前说明文字（含可能的警示徽标）。"""
        return self._caption.text()

    def refresh_caption(self) -> None:
        """按当前值重新刷一遍说明文字（同时校正它需要的最小宽度）。

        对外暴露，是因为**换主题后必须再调一次**：QSS 里的 font-family 会改变
        字体，字体一变，"文字需要多宽"就变了。构造时量到的是默认字体，
        不重算的话换完主题又会截断。
        """
        self._refresh_caption(self.slider.value())

    def caption_visible_width(self) -> int:
        """说明文字真正能被看到的宽度（把**父级裁剪**算进去）。

        自己沿父链求交集，而不用 `visibleRegion()`：
        窗口还没 `show()` 时 visibleRegion() 是空的，于是每一档都会被判成
        "被裁"——自检会误报（这个假结论又白跑了一轮）。
        沿父链求交集不依赖窗口是否已显示。
        """
        window = self._caption.window()
        rect = QRect(
            self._caption.mapTo(window, QPoint(0, 0)), self._caption.size()
        )
        parent = self._caption.parentWidget()
        while parent is not None:
            rect = rect.intersected(
                QRect(parent.mapTo(window, QPoint(0, 0)), parent.size())
            )
            parent = parent.parentWidget()
        return max(0, rect.width())

    def caption_fits(self) -> bool:
        """当前说明文字是否**真的**能完整显示。

        用户反馈的"输出质量滑块在 12 时显示不完整"就靠这一条守住。
        """
        metrics = QFontMetrics(self._caption.font())
        return metrics.horizontalAdvance(self._caption.text()) <= self.caption_visible_width()

    def caption_tooltip(self) -> str:
        """当前说明文字的悬停提示。"""
        return self._caption.toolTip()

    def is_warning_shown(self) -> bool:
        """当前是否真的处于警示视觉状态（徽标 + 红字样式都生效）。

        暴露成方法而不是让调用方去读 _caption 的样式字符串，是为了把
        "警示长什么样"这件事只定义在这一处。自检脚本只关心"警示显示了没有"，
        不应因为以后换了主题色就跟着改。
        """
        return (
            T(LOW_QUALITY_WARN_BADGE) in self._caption.text()
            and semantic_color("err") in self._caption.styleSheet()
        )


# 阶段结果状态 → 语义色类别。原先这里直接写死三个浅色主题的十六进制值，
# 深色主题下"全部完成"的深绿在 #202020 底上几乎看不清 —— 现在统一走
# 语义令牌（SEMANTIC_LIGHT / SEMANTIC_DARK），换主题时 MainWindow
# 会重新取值并重刷（见 _refresh_semantic_styles）。
_STAGE_STATE_KINDS: dict[str, str] = {
    "ok": "ok",          # 全部成功
    "failed": "err",     # 有失败
    "stopped": "warn",   # 用户主动停止，不是错误，不该用红色
}


def stage_state_color(state: str) -> str:
    """阶段结果状态对应的语义色；未知状态返回空串（= 用默认正文色）。"""
    kind = _STAGE_STATE_KINDS.get(state)
    return semantic_color(kind) if kind else ""

# 置顶条目的视觉标识。
#
# 为什么要"星号 + 加粗"两样一起用：★ (U+2605) 依赖 Windows 的字符回退
# （Qt6 在 Windows 上走 DirectWrite，会逐字符找有该字形的字体）才画得出来。
# 万一某个环境下回退失败，加粗仍然能让用户一眼看出哪几条是置顶的——
# 标识退化但不丢失。只靠一个特殊字符的话，缺字形就完全看不出置顶了。
PIN_PREFIX = "★ "


def pinned_font(base: QFont) -> QFont:
    """置顶条目用的字体（加粗），与 PIN_PREFIX 配合构成置顶标识。"""
    font = QFont(base)
    font.setBold(True)
    return font


def heading_font() -> QFont:
    """区段标题字体：加粗、略大。白底黑字主题下靠字重区分层级。

    踩坑记录：`QFont()` 默认构造出来的对象**没有设定字号**，
    此时 `pointSize()` 返回 **-1**（Qt 用 -1 表示"跟随系统默认"）。
    直接写 `setPointSize(font.pointSize() + 1)` 就会变成 `setPointSize(0)`，
    Qt 会打印 `QFont::setPointSize: Point size <= 0 (-1), must be greater than 0`，
    而且字体实际不会变大——等于白写还刷屏。
    正确做法是先判断字号有效再 +1；无效时不动字号，只保留加粗。
    """
    font = QFont()
    font.setBold(True)
    current_size = font.pointSize()
    if current_size > 0:
        font.setPointSize(current_size + 1)
    return font


def elide_middle(text: str, limit: int = 60) -> str:
    """中间省略的长路径显示。"""
    if len(text) <= limit:
        return text
    keep = (limit - 3) // 2
    return TF('{0}...{1}', text[:keep], text[-keep:])


def make_status_badge(text: str, kind: str = "ok") -> QLabel:
    """生成一个状态徽标（● + 语义色），用于环境 / 密钥这类"状态行"。

    kind 取 'ok' / 'warn' / 'err'；颜色随主题（语义令牌）。
    ● 前缀是把"状态点"降级成文字的稳定画法：不依赖图标资源，
    在缺字形的环境里最差也只是少一个圆点，不影响信息本身。
    """
    label = QLabel(TF('● {0}', text))
    label.setWordWrap(True)
    label.setStyleSheet(TF('color: {0};', semantic_color(kind)))
    return label


# ============================================================================
# Windows 11 Fluent 主题（浅色 / 深色）
# ============================================================================
# 设计要点：
#   - 强调色用 Win11 官方蓝 #005FB8；
#   - 圆角：控件 8 / 卡片 14 / 弹窗 12；分层靠“色差 + 边缘高光 + 柔和投影”；
#   - 字体优先 Segoe UI Variable，回退到系统无衬线。
# QSS 无法表达 box-shadow，卡片的柔和投影由 `Card` 自己画（小图模糊后铺在后面；
# **不要**用 QGraphicsDropShadowEffect —— 它会让逐像素透明窗口里的文字“撕裂”）。
# --- Fluent 2 强调色（Win11 官方默认值；见 UI_DESIGN.md §1.1）----------------
# 浅色 #005FB8 / 深色 #60CDFF；深色下按钮文字用黑色（WinUI 的 onAccent 规范）。
ACCENT = "#005FB8"            # 浅色主题填充
ACCENT_HOVER = "#1A6FC4"      # 悬停略深
ACCENT_PRESSED = "#003E92"    # 按下更深
ACCENT_DARK = "#60CDFF"       # 深色主题填充
ACCENT_DARK_HOVER = "#78D6FF"
ACCENT_DARK_PRESSED = "#4CC2FF"
ON_ACCENT_LIGHT = "#FFFFFF"
ON_ACCENT_DARK = "#000000"

# --- 语义色令牌（浅 / 深两套）---------------------------------------------
# 所有"状态色"（成功 / 警告 / 错误）必须从这里取。这些值原先散落在
# main_window / log_panel / connection_dialog / widgets 里二十多处，
# 而且全是浅色主题的深色值 —— 深色模式下几乎不可读。
# 内联 setStyleSheet 的颜色不会被全局 QSS 覆盖，所以换主题时由
# MainWindow._refresh_semantic_styles() / LogPanel.set_dark() 重新刷一遍。
SEMANTIC_LIGHT = {
    "ok": "#0A7A0A",     # 深绿：成功 / 正常
    "warn": "#B26A00",   # 琥珀：需要注意（密钥未存、重复密钥、主动停止）
    "err": "#B00020",    # 深红：错误 / 需处理
}
SEMANTIC_DARK = {
    "ok": "#6CCB5F",     # WinUI 深色成功色
    "warn": "#E8B339",
    "err": "#FF99A4",    # WinUI 深色错误色
}

# 正文色（QSS 与内联样式共用同一组值，避免"两处各写一份、改一处忘一处"）。
TEXT_ON_LIGHT = "#1B1B1B"
TEXT_ON_DARK = "#FFFFFF"
# 禁用态文字色：`fluent_qss` 的 `disabled_fg` 与自绘控件（`GlassSwitch` 等）**共用**
# 这两个值 —— 以前自绘控件里是另写一份十六进制，两边会漂。
TEXT_DISABLED_LIGHT = "#A0A0A0"
TEXT_DISABLED_DARK = "#6E6E6E"

# 当前主题（由 apply_theme 维护）。widgets 里的颜色工具读它，
# 调用方不需要到处传 dark 标志。
_current_dark = False
# 玻璃是否已开 —— 卡片 / 对话框靠它决定画不画玻璃。
# ⚠⚠ **它不再等于“DWM 模糊背景可用”**（2026-10-12 解耦）：自绘玻璃（边缘折射 /
#   薄纱 / 棱线）**根本不依赖 DWM**；DWM 只决定“身后那层桌面能不能看”。
_current_glass = False
# ⚠⚠ DWM 的模糊背景材质（Mica / Acrylic）是否**确认**已生效 —— 由
#   `enable_window_backdrop()` 写入。这是“窗口底该多不透明”的**唯一**依据：
#     有  → 窗口逐像素透明 + 留透光，让模糊过的桌面参与进来；
#     没有 → 窗口不透明（**必须**是 255：非逐像素透明的窗口会**忽略 alpha**，
#            半透明底会按预乘色画出来 = 发灰发暗），风景全部由 `build_backdrop` 自己画。
#   ✱ 用户 2026-10-12 报的就是这个：“DWM 未生效 → 浅色模式下液态效果不明显”。
_dwm_backdrop = False
# 文字色：QSS 与可读性自查（build/probe_contrast.py）**共用同一份真值**。
TEXT_SECONDARY_LIGHT = "#454545"
TEXT_SECONDARY_DARK = "#D8D8D8"


def is_dark_theme() -> bool:
    """当前是否深色主题（以 apply_theme 最近一次调用为准）。"""
    return _current_dark


def theme_text_color() -> str:
    """当前主题的正文色。"""
    return TEXT_ON_DARK if _current_dark else TEXT_ON_LIGHT


def on_accent_color() -> str:
    """强调色底上的前景色（强调色按钮的文字**与图标**）。

    ⚠ 图标不能一律用 `theme_text_color()`：深色主题的“开始”按钮是亮青底，
      若图标也用正文色（黑色）就变成黑图标压深蓝底 —— 实测只有 2.4:1，
      用户截图里那个“几乎看不清的播放键”就是这么来的。

    ⚠⚠ 强调**按钮**（`#primary`）现在**不用它**了：那张底已改成 `GLASS_BLUE`
      （#4E7CA1），文字/图标色跟底走 → 看 `on_glass_blue_color()`。
      本函数据旧服务“坐在 `ACCENT` 令牌底上”的场合（选中项 / 勾选框填充等）。
    """
    return ON_ACCENT_DARK if _current_dark else ON_ACCENT_LIGHT


def on_glass_blue_color() -> str:
    """`GLASS_BLUE` 着色玻璃上的文字 / 图标色（强调按钮用）。

    ⚠⚠ **必须跟底色重新算**：`GLASS_BLUE`（#4E7CA1）是**中亮度**色 ——
      白字压在上面的上限只有 **4.45:1**（连 4.5 阈值都不到）。
      浅色主题下玻璃合成出的底更亮（约 #6E94B2）⇒ 用**深字**（实测 5.8:1）；
      深色主题下合成出的底更暗（约 #486E8D）⇒ 用**白字**（实测 5.5:1）。
      两边刚好和 `on_accent_color()` **反过来**，不要混用。
    """
    return GLASS_BLUE_ON_DARK if _current_dark else GLASS_BLUE_ON_LIGHT


def semantic_color(kind: str) -> str:
    """语义色：'ok' / 'warn' / 'err'；未知 kind 回退到正文色。"""
    palette = SEMANTIC_DARK if _current_dark else SEMANTIC_LIGHT
    return palette.get(kind, theme_text_color())


# --- 液态玻璃（Liquid Glass，UI_DESIGN.md §4.3）----------------------------
# 苹果的液态玻璃**不是“加个高斯模糊”**，它是「反射 + 折射 + 动态变形」。
# 四件套（四缺一一都不像）：
#   ① 背景模糊 —— 磨砂，身后的内容被虚化；
#   ② **边缘折射** —— 只有**边缘**有膨胀/变形，中间不变形（最关键的特征）；
#   ③ 边缘高光 —— 上/左亮、下/右淡的 1px 高光，玻璃的“厚度”；
#   ④ 浮动阴影 —— 面板看起来浮在背景之上。
# Qt 没有 SVG 的 feDisplacementMap，但同一件事可以自己做：把身后那块背景
# 按小网格重采样，**靠近边缘的格子往外偏** —— 边缘就把框外的内容“吸”进来，
# 看上去就是一块厚玻璃的边缘（中间那一大块照原样画，不动）。

# 环境背景（“可折射的风景”）：底色 + 几团**很淡**的色斑。
# ✱ 浓度是刻意压低的：用户要的是我们的“简”调性，不是彩色泛光；
#   而且色斑越淡，正文的对比度越稳（可读性优先）。
# ✱ 2026-10-11 用户定调：“软件最底层液态玻璃效果要做的比其他都明显”
#   + “图层位置越底下越需要更透”，所以窗口底一路收到最透的一层。
# ✱ 2026-10-27 用户：“最底层感觉还是不够明显” → 收到 118 / 148。
#   它上面**永远有卡片 / 状态栏自己的玻璃板**承住文字（实测：没有任何正文
#   直接坐在窗口底上），所以可以放心透。
#
# 窗口底该多不透明 —— **唯一**依据是身后有没有东西可看（用户 2026-10-12 的根因）。
# ⚠⚠⚠ 用户报的“DWM 在我的实机上未生效”其实是**我们自己刷的漆把材质盖死了**：
#   带壁纸时这里写死 226（89% 不透明）⇒ 材质只剩 11%，看不见 ⇒
#   用户“完全看不到桌面，无论壁纸怎么切都一样”（这个观察完全正确）。
#   而实测（截屏 A/B，`build/probe_dwm_order.py` / `tools/dwm_diag.py`）：
#   属性 38 = 3 在 show 之前设、之后设**都真的在画**（显示/隐藏差异 48.5 灰阶），
#   连“透明效果 = 关”都不影响它 ⇒ 问题一直在**我们这一层**，不在 DWM。
#   ⇒ 想让桌面真的透出来，就得把**壁纸那一层**降到材质的可见阈值以下：
#     浅色 **170** 留 33%（旧的 226 只留 11% = 等于没透）。
# ⚠⚠ 壁纸层 alpha 按主题分开，不是随便定的（`build/probe_contrast.py`，两轮都量）：
#     · 浅色 170：文字 11.1 / 6.2 ✓（余量很大）—— 深色文字坐在亮窗上，越透越亮越好；
#     · 深色 **226 不能降**：降到 170 时，白桌面下深色主题的亮字只剩 **4.2 / 3.0** ✗
#       （门限 7 / 4.5）—— 亮桌面透上来会把深色卡片整体提亮。
#   ⇒ 想再看透一点，得先把深色卡片的薄纱加重（那是审美决定，先问用户）。
_WALL_ALPHA = {False: 170, True: 226}
# ⚠⚠ 基线薄纱（无壁纸时的窗口底）：2026-10-12 用户要“桌面透过来更明显”
#   （有壁纸时他选择保持现状，只动这里）→ 118/148 收到 **96/128**。
#   ⚠ 这也是“可读性关键数”：此前实测 148→140 就让深色主题在白桌面下
#     正文 7.1 → 6.9（门限 ≥7）。所以这次**同步把深色玻璃板加重**来补
#     （`GlassParams.veil_dark` 的 alpha 150 → 190，只影响深色下的卡片/对话框/输入），
#     并且改完必须跑 `build/probe_contrast.py` 两轮（无壁纸/有壁纸）验收。
# ⚠⚠⚠ V1.2.1（2026-10-14）浅色 96 → **75**。用户原话：“这个底层背景还是看不清后面的
#   东西，不像个玻璃”，参照物是他满意的二级弹窗（“那个二级界面的底层做的就挺好”）。
#   根因不是“不够透”而是**我们自己在刷漆**：
#     ① 96（浅色）= 37% 的近白色糊在真桌面上 —— 而 DWM 材质只做**透明**、不做模糊
#        （棋盘探针 `build/p132_glass_backdrop_probe.py`：高频 MTF=1.00、透过率 100%），
#        所以那是一层“看得清的透明色膜”而不是“毛玻璃”；
#     ② 再叠 5 团色斑 + 一条白色斜光带（`_AMBIENT` / `_AMBIENT_STREAK`）——
#        桌面自己的颜色被我们的淡彩替掉，所以“看不清后面是什么”；
#     ③ 卡片是半透的（`CARD_VEIL_LIGHT`）⇒ 这层白纱**连卡片内部一起洗白**。
#   真机对照（`build/p132_ba_left_grid.png`）：降到 75 + 自绘风景让位
#   （`_AMBIENT_DWM_SCALE`）后，身后的内容明显更清楚。
#   深色 **128 不动**：桌面偏暗时它与 75 看不出差别，而亮桌面下亮字余量很小
#   （见 `_WALL_ALPHA` 那段）；改它必须拿 `probe_contrast` 说话。
# ⚠⚠⚠ V1.2.1 还试过“自己抓屏 + 模糊”当窗口底（与弹窗同源），**在真实使用中是错的**：
#   我们只能在窗口不可见时抓屏 ⇒ 窗口底显示的是**上一次抓的画面** ——
#   切到别的应用再回来，窗口底还停在**旧的**那个界面上
#   （用户 2026-10-14：“这背景现在都不会动了，一直是这样黑黑的，停在上一个界面的背景上”）。
#   已回退。窗口底**只能**靠 DWM 让身后桌面**实时**透上来（弹窗是短生命周期才适用抓屏）。
_BASE_TINT = {False: (247, 248, 250, 75), True: (24, 24, 27, 128)}
# 深色主题下窗口底的**目标亮度**（见 `_wallpaper_scrim_alpha`）：亮色正文要读得清，
# 背景就不能太亮 —— 亮壁纸会被压到这个亮度。62 时深色+亮壁纸 6.3:1（差一点），
# 玻璃板加重（190）到 6.7 仍差一点 ⇒ 收到 54：配合加重的玻璃板过了 7
# （实测见 build/probe_contrast.py 的两轮输出；暗壁纸完全不受影响）。
_DARK_BASE_TARGET_LUM = 54.0
_SOLID_TINT = {False: (247, 247, 247, 255), True: (32, 32, 32, 255)}
# ✱ 色斑是“给玻璃折射的风景”（参考文章：背景没内容，折射就看不出来）。
#   2026-10-11 实测：alpha 16–34 时 band28/strength24 的折射差值只有 0.40 灰阶，
#   所以整体抬到 2 倍左右；2026-10-27 再抬一档（用户要“最底层更明显”）。
#   仍然保持无图案、不抢内容。
_AMBIENT = {
    False: (
        (0.06, 0.00, 0.60, (86, 156, 255, 70)),
        (0.94, 0.04, 0.52, (156, 120, 255, 60)),
        (0.80, 0.98, 0.62, (255, 176, 112, 50)),
        (0.04, 0.90, 0.56, (86, 214, 196, 44)),
        # ⚠ 2026-10-27 用户：“默认背景的染色只在右下角明显，左上角也要有同样效果”。
        #   原因：左上那团蓝 (0.06,0.00) 落得太靠角（中心在 y=0），一半被窗口边缘截掉；
        #   而右下那团 (0.80,0.98) 虽然也靠角，但半径 0.62 大、又叠了光带。
        #   这里补一团**与右下同强度同尺寸**、但把中心往里挪的左上色斑（镜像对称）。
        (0.14, 0.10, 0.62, (255, 176, 112, 50)),
    ),
    True: (
        (0.08, -0.02, 0.60, (86, 132, 255, 72)),
        (0.98, 0.08, 0.56, (150, 96, 255, 60)),
        (0.74, 1.04, 0.62, (255, 148, 96, 46)),
        (0.02, 0.88, 0.56, (60, 190, 190, 48)),
        # ⚠ 深色主题这一团刻意比浅色**弱得多**（16 vs 50）：深色下背景一被提亮，
        #   表头/正文的亮色文字对比度就掉 —— 实测 46 压到 6.8、26 压到 7.0（零余量）、
        #   16 回到 7.2（阈值 7）。改这个数**必须**跑 `build/probe_contrast.py`。
        (0.14, 0.10, 0.62, (255, 148, 96, 16)),
    ),
}# 斜向光带（左上→右下）：参考里“光在玻璃里走”的观感，也是折射可看的内容。
_AMBIENT_STREAK = {False: (255, 255, 255, 62), True: (255, 255, 255, 42)}


# 没有 DWM 模糊材质时，自己画的色斑要**再明显一档**：身后既不能看（没模糊）也不算风景，
# 而折射要有内容才看得出来（用户：“最底层要更明显”）。
# ⚠ 深色**不动**：深色下背景一提亮，亮色文字对比度就掉（实测 46 → 6.8，门限 7）。
_AMBIENT_SELF_SCALE = {False: 1.6, True: 1.0}

# 反过来：**有** DWM 材质（身后真的能看到桌面）且没设应用壁纸时，我们自画的“假风景”
# （色斑 + 斜光带）要让位 —— 真桌面就是最好的风景，再叠一层淡彩只会把桌面糊成一片
# （用户 V1.2.1：“这个底层背景还是看不清后面的东西”）。
# ⚠ 只是**减弱**不是取消：折射/边缘高光在这种近乎无图案的底上仍要有一点起伏
#   （“最底层要更明显”那条要求还在），且色斑仍参与卡片的采样。
_AMBIENT_DWM_SCALE = {False: 0.30, True: 0.45}


def _wallpaper_scrim_alpha(wallpaper: QImage) -> int:
    """深色主题下给壁纸盖一层黑纱的 alpha（0 = 完全不动）。

    ⚠⚠ 为什么需要它（2026-10-12 量出来的**旧问题**）：深色主题的正文是**亮色字**，
      壁纸一亮，卡片就被提亮、亮字对比度直接崩 —— `build/probe_contrast.py` 新加的
      “设了壁纸”那一轮里，默认壁纸 + 纯白桌面下深色主题只剩 **正文 4.0 : 1**
      （门限 7）。这条路径以前**根本没量过**（探针只跑无壁纸），所以一直没人发现。
    ✱ 做法 = **把窗口底按亮度归一化到一个目标值**（不是“亮就压一点”）：
      暗主题的背景本来就该是暗的 —— 亮壁纸被压到这个目标，亮字才有对比度。
      暗壁纸（≤ 目标）一点都不动；浅色主题完全不走这条路
      （深色字坐在亮背景上，越亮越好，实测余量 11.1 / 6.2）。
    """
    import numpy as np

    arr = _array_u8_from_image(wallpaper)
    if arr is None:
        return 0
    step = max(1, arr.shape[0] // 64)
    lum = float(arr[::step, ::step, :3].astype(np.float32).mean())
    if lum <= _DARK_BASE_TARGET_LUM:
        return 0
    # alpha 混合后基底亮度 ≈ (1-s)·lum，令它等于目标亮度。
    share = 1.0 - _DARK_BASE_TARGET_LUM / max(1.0, lum)
    return int(min(210.0, share * 255.0))


def _window_surface_alpha(glass: bool, dark: bool, has_wall: bool) -> int:
    """窗口底该多不透明 —— **唯一**依据是身后有没有东西可看（用户 2026-10-12 的根因）。

      · 有 DWM 模糊材质 → 留透光（`_BASE_TINT` 的 alpha），让模糊过的桌面参与进来；
      · 没有（系统关掉「透明效果」/ 旧系统 / 远程会话 / 没能设上）→ 身后是**没模糊的
        桌面**，透上去只会把浅色主题洗成一块发白的平板 ⇒ 自己把风景画全（**必须 255**）。

    ⚠⚠ 这里的 255 不是审美选择而是**硬要求**：`WA_TranslucentBackground` 没开时
      窗口不是逐像素透明的，Windows 会**忽略 alpha** 直接拿预乘 RGB 画 ——
      半透底会变成发灰发暗的一块（真踩过）。
    ⚠ 带壁纸时旧值是固定 226（89% 不透明）—— 那**把 DWM 材质整个盖死了**，
      所以用户“完全看不到桌面”。那条是我们自己刷的漆，不是系统的问题。
    """
    if not glass:
        return int(_SOLID_TINT[bool(dark)][3])
    if not _dwm_backdrop:
        return 255
    return int(_WALL_ALPHA[bool(dark)]) if has_wall else int(_BASE_TINT[bool(dark)][3])


def build_backdrop(
    size: QSize, dark: bool, glass: bool, wallpaper: QImage | None = None
) -> QImage:
    """窗口 / 对话框的“环境背景”：不透明纯色（回退）、底色 + 色斑 + 光带，或**用户壁纸**。

    为什么要自己画风景：液态玻璃要“有东西可折射”才看得出来。用户的桌面是纯色
    时，DWM 的模糊背景等于没有 —— 色斑（或壁纸）就是给玻璃准备的风景。

    `wallpaper` 不为空时走 **C 档**（用户 2026-10-11 选定）：壁纸当背景层、色斑只留
    很淡一层（避免脏），并且壁纸层基本不透明 —— 它本身已经是风景了。

    ⚠⚠⚠ V1.2.1（2026-10-14）曾有 `behind` / `force_opaque` 两个参数（“实时模糊的
      身后桌面”），**已随该方案整体移除**（用户：“变回以前那种背景吧，延迟很高”）。
      结论留档见 `main_window.py` 文件头的注释块。

    ⚠ **alpha 必须最后统一乘**，不能把色斑直接叠在带 alpha 的底色上：
      底色 a=145 上再叠一层 a=54 的色斑，alpha 会累加到 ~200 —— 桌面就透不上来了。
      实测就是三张不同壁纸（白/黑/照片）量出的对比度**完全一致**（＝背景没参与），
      而用户要的恰恰是“最底层最透”。所以：先用不透明色合成风景，再整体乘透明度。
    """
    w, h = max(1, size.width()), max(1, size.height())
    img = QImage(w, h, QImage.Format.Format_ARGB32_Premultiplied)
    r0, g0, b0, a0 = _BASE_TINT[bool(dark)] if glass else _SOLID_TINT[bool(dark)]
    has_wall = wallpaper is not None
    # 窗口底实际要刷成多不透明（见 `_window_surface_alpha` 的“为什么必须是 255”）。
    a0 = _window_surface_alpha(glass, bool(dark), has_wall)
    if has_wall:
        # ⚠ 壁纸**两种模式都生效**（不限于玻璃模式）：它是用户明确设置的背景，
        #   而在纯色回退模式下窗口本来就不透明，直接铺壁纸反而更好。
        #   （实测踩过：只在 glass 下生效时，offscreen/回退模式下"加了壁纸但背景没变"。）
        img.fill(QColor(r0, g0, b0, 255))
        painter = QPainter(img)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        painter.drawImage(QRect(0, 0, w, h), wallpaper)
        painter.end()
        # ⚠ 壁纸是“背景层”，不是“玻璃里的内容”。但**不能**把窗口底刷成不透明：
        #   刷成 226（89%）时 DWM 的模糊桌面只剩 11%，用户根本看不见
        #   （“无论壁纸怎么切都一样”）—— 现在走 `_WALL_ALPHA`（170，留 33%）。
    else:
        img.fill(QColor(r0, g0, b0, 255 if glass else a0))
    if glass:
        painter = QPainter(img)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        if dark and has_wall:
            # 过亮的壁纸先压一层黑纱（见 `_wallpaper_scrim_alpha`）——
            # 必须在色斑**之前**：环境光斑是“打在玻璃上的光”，不该被压暗。
            scrim = _wallpaper_scrim_alpha(wallpaper)
            if scrim:
                painter.fillRect(0, 0, w, h, QColor(0, 0, 0, scrim))
        span = max(w, h)
        blob_scale = 0.35 if has_wall else 1.0
        streak_scale = 0.5 if has_wall else 1.0
        if not _dwm_backdrop:
            # 没有 DWM → 风景全是我们自己画的，色斑得自己撑起来。
            blob_scale *= _AMBIENT_SELF_SCALE[bool(dark)]
        elif not has_wall:
            # 有 DWM 材质且没设壁纸 → 自绘假风景让位一档
            # （V1.2.1：再叠一层淡彩只会把桌面糊成一片，用户：“看不清后面的东西”）。
            blob_scale *= _AMBIENT_DWM_SCALE[bool(dark)]
            streak_scale *= _AMBIENT_DWM_SCALE[bool(dark)]
        for rx, ry, rr, (cr, cg, cb, ca) in _AMBIENT[bool(dark)]:
            grad = QRadialGradient(QPointF(rx * w, ry * h), max(1.0, rr * span))
            alpha = int(ca * blob_scale)
            grad.setColorAt(0.0, QColor(cr, cg, cb, alpha))
            grad.setColorAt(0.55, QColor(cr, cg, cb, int(alpha * 0.45)))
            grad.setColorAt(1.0, QColor(cr, cg, cb, 0))
            painter.fillRect(0, 0, w, h, QBrush(grad))
        streak = QLinearGradient(QPointF(0.0, 0.0), QPointF(float(w), float(h)))
        sr, sg, sb, sa = _AMBIENT_STREAK[bool(dark)]
        sa = int(sa * streak_scale)   # 有壁纸 / 身后是真桌面时都只留一部分
        streak.setColorAt(0.0, QColor(sr, sg, sb, 0))
        streak.setColorAt(0.42, QColor(sr, sg, sb, sa))
        streak.setColorAt(0.58, QColor(sr, sg, sb, 0))
        painter.fillRect(0, 0, w, h, QBrush(streak))
        painter.end()
        # 风景已经合成好了，最后整体乘一层透明度（这样桌面才透得上来）。
        opaque = QImage(img)
        img.fill(Qt.GlobalColor.transparent)
        fade = QPainter(img)
        fade.setOpacity(a0 / 255.0)
        fade.drawImage(0, 0, opaque)
        fade.end()
    return img


def window_tint(dark: bool, glass: bool) -> QColor:
    """窗口底色（自检用）：玻璃模式带 alpha，否则是不透明回退。

    ⚠ 返回的是**实际**要刷的 alpha：身后没有 DWM 材质时玻璃模式也是不透明的
      （见 `_window_surface_alpha`）—— 自检必须看到这个真实值。
    """
    r, g, b, _a = (_BASE_TINT if glass else _SOLID_TINT)[bool(dark)]
    return QColor(r, g, b, _window_surface_alpha(glass, dark, False))


def paint_window_glass_edges(painter: QPainter, rect: QRect, *, dark: bool) -> None:
    """窗口**最外层**的玻璃感：顶部一条亮唇 + 底部一条暗唇。

    为什么要单独给窗口加这个（用户 2026-10-27：“最底层感觉还是不够明显”）：
    窗口底原来只是一层带色斑的**平铺色** —— 它没有四要素里的 ③ 边缘明暗对比，
    所以看着像“填色”而不像玻璃。顶亮底暗这一对唇边，是把“这是一块玻璃片”
    说清楚的最小代价。

    ⚠ 窗口里**做不了**的：自绘折射。窗口是**原生**的（保留 Snap Layouts / 系统
      阴影），既没有圆角，也拿不到“框外”的像素（框外是桌面，Qt 读不到）——
      而折射恰恰需要“框外的内容”。所以这一层只做 高光 + 明暗 + 更透，
      真正的折射交给卡片 / 面板 / 控件那几层。
    """
    w, h = rect.width(), rect.height()
    if w <= 2 or h <= 2:
        return
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
    lip_a = 110 if dark else 150
    lip = QLinearGradient(0.0, 0.0, float(w), 0.0)
    lip.setColorAt(0.0, QColor(255, 255, 255, lip_a))
    lip.setColorAt(0.55, QColor(255, 255, 255, int(lip_a * 0.32)))
    lip.setColorAt(1.0, QColor(255, 255, 255, 0))
    painter.fillRect(QRect(0, 0, w, 1), QBrush(lip))
    shade_a = 58 if dark else 38
    shade = QLinearGradient(0.0, 0.0, float(w), 0.0)
    shade.setColorAt(0.0, QColor(0, 0, 0, 0))
    shade.setColorAt(0.5, QColor(0, 0, 0, shade_a))
    shade.setColorAt(1.0, QColor(0, 0, 0, 0))
    painter.fillRect(QRect(0, h - 1, w, 1), QBrush(shade))
    # 左唇：跟顶唇同色的一半强度（左右对称会让玻璃显得平）
    left = QLinearGradient(0.0, 0.0, 0.0, float(h))
    left.setColorAt(0.0, QColor(255, 255, 255, int(lip_a * 0.55)))
    left.setColorAt(0.5, QColor(255, 255, 255, 0))
    painter.fillRect(QRect(0, 1, 1, h - 2), QBrush(left))
    painter.restore()


def _box_axis0(arr, r: int):
    """沿**轴 0** 做精确滑动窗口均值（前缀和，O(n)）。边界用边缘像素延拓。

    ⚠ 三个性能细节（都是实测出来的，冷渲染门限 60ms 很紧）：
      1. 只做轴 0：水平方向由调用方 **转置** 后再进来（C 连续数组沿轴 1 做 cumsum
         是跨步访问，慢 3 倍以上）；
      2. 用切片相减 + 原地运算，避免 `np.take` / 中间大数组；
      3. 只传 3 个通道（patch 是不透明的，alpha 恒为 255，不用模糊）。
    """
    import numpy as np

    n = arr.shape[0]
    k = 2 * r + 1
    pad = np.empty((n + 2 * r,) + arr.shape[1:], dtype=np.float32)
    pad[:r] = arr[:1]
    pad[r : r + n] = arr
    pad[r + n :] = arr[-1:]
    cum = np.cumsum(pad, axis=0, dtype=np.float32)
    out = cum[k - 1 :].copy()
    out[1:] -= cum[: n - 1]
    out *= 1.0 / k
    return out


def blur_image(img: QImage, factor: int = 16, passes: int = 2) -> QImage:
    """盒式模糊（可分离盒），**真正的邻域平均**。

    `passes=2`（默认）＝两轮梯形核（近似高斯），给**弹窗/卡片**这些含照片纹理的小图；
    `passes=1` ＝单轮盒（σ = factor/√12，与旧"缩 1/N"实现同款），
    给**窗口底**这种大面积低频图 —— 桌面没有 1px 级细节要保，单轮视觉无差、成本减半。

    ⚠⚠ 为什么不能用“缩到 1/N 再插值放大”（用户 2026-10-27 两次报「马赛克」）：
      **插值放大消除不了粗层的折痕** —— 从 1/N 放回原尺寸，画面上会留下
      **N 像素尺度的格子**（实测 factor=8 的产物放大 6 倍：8px 的方格清清楚楚）。
      我先后试过“一次缩到 1/N 再放大”和“高斯金字塔（逐级减半/加倍）”，
      **两种都留格子** —— 因为两者最后都要靠双线性插值放大，插值只是把低分辨率画面
      切成小格，并不会把折痕抹平。
      现在改成对**每个像素求邻域均值**（numpy 前缀和，O(n)）：结构上不可能出现格子。

    ⚠⚠ **默认（两轮）r = factor×0.354：σ 与旧"缩 1/N"实现对齐。**
      我第一版写 `r = factor/4` + 2 轮 → σ = 0.204·factor（factor 16 → 3.65），
      比旧实现（4.6）**锐 26%** → 玻璃里的照片纹理更抢眼（用户同时反馈过“更明显”）。
      ✱ 前缀和实现下**半径不影响速度**（cumsum 成本与窗口宽度无关），所以这个校正不要钱。
      ✱ 已知取舍：单轮盒的阻带衰减不如两轮（`probe_artifacts` 的“细网格”尖峰比会高一些）。
    ⚠⚠ **单轮别用在含照片纹理的小图上**（2026-10-27 用户报的"输入框里的马赛克"）：
      单轮盒的核是矩形 ⇒ 会把照片细节平均成**方块状斑块**。两轮 ⇒ 核变成梯形/近似高斯，
      同样 σ 下不再有方块感。窗口底那种低频大图没有这个问题。

    ⚠⚠ 只模糊**真的在变化**的通道（见下方 `moving`）：阴影位图是「黑色剪影 +
      alpha 定浓淡」，漏掉 alpha 会把它变成**硬边方块**（用户报过“阴影部分你也修出问题来了”）。
    ✱ 成本：passes × 2 轴的前缀和；走 `refracted_patch` / `_panel_shadow_cache` 缓存，
      只在尺寸/主题/背景变化时付（冷渲染见 `build/probe_perf.py`）。
    """
    if factor < 2 or img.width() < 4 or img.height() < 4:
        return img
    try:
        import numpy as np
    except Exception:  # pragma: no cover - 理论上不会发生（requirements 里是硬依赖）
        return img
    r = max(1, int(round(factor * 0.354)))   # 2 轮、σ 与旧"缩 1/N"实现对齐
    r = max(1, min(r, max(1, min(img.width(), img.height()) // 3)))
    conv = img.convertToFormat(QImage.Format.Format_RGBA8888)
    w, h = conv.width(), conv.height()
    raw = conv.constBits().asstring(conv.sizeInBytes())
    quad = np.frombuffer(raw, dtype=np.uint8).reshape(
        h, conv.bytesPerLine() // 4, 4
    )[:, :w]
    # ⚠⚠ 只模糊**真的在变化**的通道（不是写死"只模糊 RGB"！）：
    #   阴影位图是「黑色剪影 + **alpha** 决定浓淡」，只模糊 RGB 会让 alpha 保持硬边 →
    #   投影变成一个**硬边方块**（用户 2026-10-27 报的"阴影部分你也修出问题来了"，
    #   就是这条写死的规则造成的）。反过来，玻璃补丁是不透明的（alpha 恒 255），
    #   模糊 alpha 与不模糊**完全等价**、却白花 25% 时间 —— 所以按数据自动决定：
    #   · alpha 恒定 + RGB 变化 → 只算 3 个通道（玻璃补丁，快）；
    #   · RGB 恒定 + alpha 变化 → 只算 1 个通道（阴影剪影，更快）；
    #   · 都变化 → 4 个通道（数学上正确的做法）。
    #   ⚠ 严格说带 alpha 的图应先用**预乘**数值再模糊，否则边缘会有轻微 halo；
    #     本项目的图只有"全不透明"和"剪影"两种，都落在上面的前两档，不受影响。
    moving = [
        c for c in range(4) if int(quad[:, :, c].max()) != int(quad[:, :, c].min())
    ]
    if not moving:  # 纯色图：模糊前后一样
        return img.copy()
    arr = quad[:, :, moving].astype(np.float32)
    # ☑ 盒式模糊：默认**两轮**（r = factor×0.354，核近似高斯）；
    #   `passes=1` 单轮只给**低频大图**（窗口底）——见函数头的选择指南。
    # ⚠⚠ 弹窗/控件**必须保持两轮**（2026-10-27 用户报的"输入框里的马赛克"）：
    #   单轮盒的核是矩形 ⇒ 会把照片细节平均成**方块状斑块**。
    for _ in range(max(1, passes)):
        arr = _box_axis0(arr, r)
        arr = np.ascontiguousarray(arr.transpose(1, 0, 2))
        arr = np.ascontiguousarray(_box_axis0(arr, r).transpose(1, 0, 2))
    out = np.empty((h, w, 4), dtype=np.uint8)
    out[:] = quad  # 不变的那些通道原样搬回（alpha 恒定的补丁走这里）
    out[:, :, moving] = np.clip(arr + 0.5, 0, 255).astype(np.uint8)
    return QImage(
        np.ascontiguousarray(out).tobytes(), w, h, QImage.Format.Format_RGBA8888
    ).copy()


def _edge_offset(
    x: float,
    y: float,
    w: float,
    h: float,
    band: float,
    strength: float,
    bulge: float = 1.0,
):
    """边缘折射的单点位移：离边越近偏得越多（band 处为 0，边缘最大），中间为 0。

    方向 = 沿着**最近那条边的法线**（只改一个轴）。`bulge > 1` 时最外 2px 再多偏一点，
    这就是 iOS 那个“外轮廓液脓膨胀”的观感来源（参考文章反复强调的特征）。
    """
    left, right, top, bottom = x, w - x, y, h - y
    nearest = min(left, right, top, bottom)
    if nearest >= band:
        return 0.0, 0.0
    k = (band - nearest) / band
    mag = strength * k * k
    if bulge != 1.0 and nearest <= 2.0:
        mag *= bulge
    if nearest == left:
        return -mag, 0.0
    if nearest == right:
        return mag, 0.0
    if nearest == top:
        return 0.0, -mag
    return 0.0, mag


def _array_u8_from_image(img: QImage):
    """QImage → uint8 `(H, W, 4)` 的 ndarray **只读视图**（RGBA8888，已剪掉行宽 padding）。

    `constBits().asstring()` 会把像素拷进一个 bytes 对象，numpy 视图以它为 base →
    该 bytes 在本视图存活期间不会被回收，安全。
    """
    import numpy as np

    conv = img.convertToFormat(QImage.Format.Format_RGBA8888)
    need = conv.height() * conv.bytesPerLine()
    raw = conv.constBits().asstring(conv.sizeInBytes())
    if len(raw) < need or conv.width() <= 0 or conv.height() <= 0:
        return None
    return np.frombuffer(raw, dtype=np.uint8).reshape(
        conv.height(), conv.bytesPerLine() // 4, 4
    )[:, : conv.width()]


# 折射位移的实现方式：`"sdf"` = SDF 径向场（2026-10-12 起默认，参考 shuding/liquid-glass）；
# `"axis"` = 旧的轴对齐位移（四角有缝，只留给 A/B 试片）。
_REFRACTION_MODE = "sdf"
# P2：背景亮度对薄纱的影响幅度（±6%）。刻意小 —— 薄纱是可读性的主杠杆。
_LIGHT_VEIL_GAIN = 0.12


def draw_refracted(
    painter: QPainter,
    rect: QRect,
    src: QImage,
    *,
    band: int = 16,
    strength: float = 11.0,
    tile: int | None = None,
    bulge: float = 1.0,
    rim_bias: float = 0.0,
    chroma: float = 0.0,
    mode: str | None = None,
    radius: float = 0.0,
) -> None:
    """把 src（比 rect 四周各大 band 像素）按边缘折射画进 rect。

    **2026-10-12 起默认走 SDF 径向位移**（参考 `shuding/liquid-glass` 与
    `wxperia/liquid-glass-vue`）：
      位移方向 = **从像素指向面板中心**，大小由「圆角矩形有符号距离场」决定。
      参考里的核心就 6 行 ——
        `d = roundedRectSDF(ix, iy, …); scaled = smoothStep(0,1,smoothStep(0.8,0,d-0.15))`
        `texture(ix * scaled + 0.5, iy * scaled + 0.5)`

    ⚠⚠ **为什么必须换成径向**（旧实现是**轴对齐**的）：旧版把左/右边带**横向**位移、
      上/下边带**纵向**位移 ⇒ 在四个角上位移方向**突变 90°**，对角线上会留下一条
      肉眼可见的接缝（用户报过一次；我当时记为待办“四角 SDF 位移场”，这两个参考
      给的正是它的正解）。径向场是**处处连续**的标量场（一切对中心的各向异性缩放），
      不存在这个突变。

    ⚠⚠ **绝不能再退回“把边带切成几段、每段一次 `drawImage`”**（2026-10-27 用户：
      “马赛克是**图片被模糊后条带样错位**导致的”—— 诊断完全正确）：分段实现里每段的
      **源矩形尺寸 ≠ 目标尺寸**（要装下位移差）→ 每段其实是一次**独立拉伸重采样**，
      而 1~2px 高的条带之间**没有跨条带的滤波** → 放大后就是一条条**错位的条带**。
      逐像素插值时，每个输出像素只由相邻两个源像素混合而来 → 不可能出现条带。

    ✱ 三条不变量（别删）：
      1. **单调性**：`(p-c)·(1-k)` 必须随 p 单调，否则边缘会出现“折返”——同一条
         内容被画两遍，看着像一条硬缝。
         ⚠ 准确的界不是“内拉 ≤ band”，而是由 `fall` 的**最大斜率**定：
           `d(sx)/dx = 1 − k·fall − 内拉·|fall'|`，smoothstep 的 max|fall'| = 1.5/band
           ⇒ 严格单调要求 `内拉 < band / 1.5 ≈ 0.67·band`。
         当前取 `0.8·band`（**故意的**，略超）：实测残余折返只有 **−0.3 px/px**
         （见 build/probe_sdf_verify.py 的 [B] 项），而折返宽度不到一个像素 ——
         看不见；换成 0.67 则边缘折射要弱 17%，得不偿失。要重新权衡就去看那个试片。
      2. 每个像素**只画一次**：先整块无位移拷一遍，再只覆写四条环带；
      3. **位移是朝内的** ⇒ 采样点永远落在 patch 内部，不会越界。
    ✱ `tile`（旧的段数）已经用不到了，保留参数只为调用方兼容。
    """
    if (mode or _REFRACTION_MODE) == "axis":
        return _draw_refracted_axis(
            painter, rect, src, band=band, strength=strength, bulge=bulge, rim_bias=rim_bias
        )
    return _draw_refracted_sdf(
        painter,
        rect,
        src,
        band=band,
        strength=strength,
        bulge=bulge,
        rim_bias=rim_bias,
        chroma=chroma,
        radius=radius,
    )


def _draw_refracted_sdf(
    painter: QPainter,
    rect: QRect,
    src: QImage,
    *,
    band: int,
    strength: float,
    bulge: float,
    rim_bias: float,
    chroma: float,
    radius: float = 0.0,
) -> None:
    """径向位移的实现（见 `draw_refracted` 的说明）。

    ⚠⚠ **性能是硬约束**（冷渲染门限 60ms，第一版实测 65.1ms 超了）。这里的每一条都是
      为了把它压回去，别"顺手改回去"：
        · 只在**环带**上算（`fall > 0` 的那一圈）—— 中间那块是直接拷过来的；
        · 用 `sqrt` 而不是 `np.hypot`（后者在 numpy 里慢好几倍）；
        · 除号换成**预算好的倒数**（`1/hx`），环带里每像素省两次除法；
        · 采样只取 **RGB 三通道**（patch 是不透明的，alpha 恒 255，不用算）；
        · 色差只对**边缘子集**做（先把下标取出来再算，而不是整圈算完再挑）。
    """
    w, h = rect.width(), rect.height()
    band = max(2, int(band))
    import numpy as np  # 本地 import：只在真正要画折射时才需要

    arr = _array_u8_from_image(src)
    if arr is None or arr.shape[0] < h + 2 * band or arr.shape[1] < w + 2 * band:
        return
    # 基准 = **无位移**的整块拷贝（`src` 四周各大 band ⇒ 对位是 arr[band+y, band+x]）
    # ⚠⚠ **必须是连续内存**（`ascontiguousarray`）：`arr` 是 QImage 缓冲的视图，
    #   `arr[:, :, :3]` 那种非连续视图上的花式索引会退化成逐元素 strided gather
    #   —— 实测就是这一条把冷渲染从 40 抬到 65ms 的。连续之后回来了。
    out = np.ascontiguousarray(arr[band : band + h, band : band + w])
    src3 = np.ascontiguousarray(arr[:, :, :3])

    cx, cy = (w - 1) / 2.0, (h - 1) / 2.0
    hx, hy = max(1.0, w / 2.0), max(1.0, h / 2.0)
    # 单轴最大内拉（像素）：既是"强度"的实际含义，也是单调性上限。
    # ⚠ 0.8 是**故意的**略超（严格界 ≈ band/1.5，见 `draw_refracted` 不变量 1）：
    #   实测残余折返 −0.3px/px、折返宽度不到 1px ⇒ 看不见；改成 0.67 会把边缘折射
    #   削弱 17%。实测（build/probe_sdf_verify.py）：中心行最大内拉 18.7px
    #   （depth ≥ 6.5 处的理论值 19.3，差值是边缘高光那层 ~5% 的 alpha 造成）。
    limit = 0.8 * band
    pull = min(float(strength), limit)
    kx_unit = pull / hx
    ky_unit = pull / hy
    rr = max(0.0, min(float(radius), min(hx, hy) - 1.0))

    # ---- 环带索引（四条；角上重复无害 —— 这是**赋值**不是混合，同值覆盖）----
    b = int(min(band, max(1, w // 2), max(1, h // 2)))
    ys_parts: list = []
    xs_parts: list = []
    yy, xx = np.meshgrid(np.arange(h), np.arange(0, b), indexing="ij")
    ys_parts.append(yy.ravel()); xs_parts.append(xx.ravel())
    if w - b > b:
        yy, xx = np.meshgrid(np.arange(h), np.arange(w - b, w), indexing="ij")
        ys_parts.append(yy.ravel()); xs_parts.append(xx.ravel())
    if w - 2 * b > 0:
        for y0, y1 in ((0, b), (max(b, h - b), h)):
            if y1 > y0:
                yy, xx = np.meshgrid(np.arange(y0, y1), np.arange(b, w - b), indexing="ij")
                ys_parts.append(yy.ravel()); xs_parts.append(xx.ravel())
    if not ys_parts:
        return
    ys = np.concatenate(ys_parts).astype(np.int32)
    xs = np.concatenate(xs_parts).astype(np.int32)
    dx = (xs - cx).astype(np.float32)
    dy = (ys - cy).astype(np.float32)

    # ---- 圆角矩形 SDF（内负外正）→ 环带权重 ----
    # `rr` = 调用方给的**真实**圆角半径。⚠ 第一版我用 `min(hx,hy)-1` 近似 ——
    # 那是个「体育场」形状（圆角半径半个面板），环带在四角处的宽度全错，
    # 而环带宽度错 = 四角的折射强度错。
    qx = np.abs(dx) - (hx - rr)
    qy = np.abs(dy) - (hy - rr)
    px = np.maximum(qx, 0.0)
    py = np.maximum(qy, 0.0)
    d = np.minimum(np.maximum(qx, qy), 0.0) - rr
    nz = (px > 0.0) | (py > 0.0)          # 只有四角那一小块需要开方
    if bool(nz.any()):
        d[nz] += np.sqrt(px[nz] * px[nz] + py[nz] * py[nz])
    depth = -d
    t = np.clip((band - depth) * (1.0 / band), 0.0, 1.0)
    fall = t * t * (3.0 - 2.0 * t)          # smoothstep：边缘 1 → 深入 band 处 0
    if rim_bias:
        # 光源方向性：左上（dx<0, dy<0）更鼓、右下更平。这是**连续标量场**，不会留缝。
        direction = (dx * (1.0 / hx) + dy * (1.0 / hy)) * -0.5
        fall *= 1.0 + rim_bias * 0.5 * direction
    if bulge != 1.0:
        rim = np.clip(1.0 - depth * 0.25, 0.0, 1.0)
        fall *= 1.0 + (bulge - 1.0) * rim

    def _sample(sxg, syg):
        """双线性采样 patch 的 **RGB**（坐标已含 band 偏移），返回 float32 `(n, 3)`。"""
        x0 = np.floor(sxg).astype(np.int32)
        y0 = np.floor(syg).astype(np.int32)
        np.clip(x0, 0, src3.shape[1] - 2, out=x0)
        np.clip(y0, 0, src3.shape[0] - 2, out=y0)
        fx = (sxg - x0).astype(np.float32)[:, None]
        fy = (syg - y0).astype(np.float32)[:, None]
        p00 = src3[y0, x0].astype(np.float32)
        p01 = src3[y0, x0 + 1].astype(np.float32)
        p10 = src3[y0 + 1, x0].astype(np.float32)
        p11 = src3[y0 + 1, x0 + 1].astype(np.float32)
        top = p00 + (p01 - p00) * fx
        bot = p10 + (p11 - p10) * fx
        return top + (bot - top) * fy

    sx = cx + dx * (1.0 - fall * kx_unit)
    sy = cy + dy * (1.0 - fall * ky_unit)
    vals = _sample(sx + band, sy + band)
    # ---- P1 色差（参考 wxperia/liquid-glass-vue）：**只在边缘**让 R/B 多偏一点 ----
    if chroma > 0.0:
        edge = np.nonzero(fall > 0.35)[0]
        if edge.size:
            for channel, sign in ((0, 1.0), (2, -1.0)):
                m = 1.0 + sign * chroma
                ex = cx + dx[edge] * (1.0 - fall[edge] * kx_unit * m)
                ey = cy + dy[edge] * (1.0 - fall[edge] * ky_unit * m)
                vals[edge, channel] = _sample(ex + band, ey + band)[:, channel]
    np.clip(vals + 0.5, 0.0, 255.0, out=vals)
    # 一次性写回 RGBA（连续 (n,4) → 走到 numpy 的快路径）；alpha 恒 255（patch 不透明）
    vals4 = np.empty((vals.shape[0], 4), dtype=np.uint8)
    vals4[:, :3] = vals.astype(np.uint8)
    vals4[:, 3] = 255
    out[ys, xs] = vals4

    painter.drawImage(
        rect.topLeft(),
        QImage(
            np.ascontiguousarray(out).tobytes(), w, h, QImage.Format.Format_RGBA8888
        ).copy(),
    )


def _draw_refracted_axis(
    painter: QPainter,
    rect: QRect,
    src: QImage,
    *,
    band: int,
    strength: float,
    bulge: float,
    rim_bias: float,
) -> None:
    """**旧的轴对齐位移**（已被 SDF 径向场取代，只留给 A/B 试片对照）。

    它是“左/右带横移、上/下带纵移”的：四个角上位移方向突变 90°，对角线上有接缝
    —— 正是用户 2026-10-12 让我参考 shuding/liquid-glass 的原因。**不要接线**。
    """
    w, h = rect.width(), rect.height()
    band = max(2, int(band))
    limit = max(1.0, float(band) - 1.0)
    import numpy as np  # 本地 import：这个函数在热路径上，但只在真正要画折射时才需要

    def _m(depth: float, scale: float = 1.0) -> float:
        """该深度处的**位移大小**（无符号；离边越近越大）。

        `scale` 用于引入**光源方向性**：左上受光面的边缘向外鼓得更明显，
        右下背光面相对更平，从而增强玻璃透镜感。

        ⚠ `bulge`（"液态膨胀"）**必须平滑过渡**，不能写成 `depth <= 2` 的硬乘 ——
          那会在 depth=2 处留下一个位移突变（控制档实测跳 3.6px = 一条肉眼可见的
          错位线，与用户报的"条带样错位"同类）。这里改成在 0..4px 之间线性衰减。
        """
        k = max(0.0, (band - depth) / band)
        value = strength * k * k * scale
        if bulge != 1.0:
            value *= 1.0 + (bulge - 1.0) * min(1.0, max(0.0, (4.0 - depth) / 4.0))
        return min(value, limit)

    arr = _array_u8_from_image(src)
    if arr is None or arr.shape[0] < h + 2 * band or arr.shape[1] < w + 2 * band:
        return
    # 基准 = **无位移**的整块拷贝：`src` 比 rect 四周各大 band，所以对位是
    # `arr[band + y, band + x]`。中间区与"没被边带覆写"的像素都直接用它
    # （每个像素只写一次，不会重复叠 alpha）。
    out = arr[band : band + h, band : band + w].copy()

    def _pick(v0, v1, f):
        """在两条源行/列之间线性插值（f ∈ [0, 1)）—— 位移场的连续性就靠它。"""
        return np.clip(
            v0.astype(np.float32) * (1.0 - f) + v1.astype(np.float32) * f + 0.5,
            0.0,
            255.0,
        ).astype(np.uint8)

    # 左右边带：**逐列**位移，跑满高度（四角归它们）
    # 光源从左上来：左缘（side=0）更鼓，右缘（side=1）更平。
    for i in range(min(band, w)):
        if w - 1 - i <= i:
            break
        for side in (0, 1):
            x = i if side == 0 else w - 1 - i
            scale = 1.0 + (rim_bias * 0.5 if side == 0 else -rim_bias * 0.5)
            shift = _m(float(i), scale=scale)
            sx = (band + x - shift) if side == 0 else (band + x + shift)
            x0 = int(sx)
            if x0 < 0 or x0 + 1 >= arr.shape[1]:
                continue
            out[:, x] = _pick(
                arr[band : band + h, x0], arr[band : band + h, x0 + 1], sx - x0
            )

    # 上下边带：**逐行**位移，只跑 `band..w-band`（避开四角，不重复绘制）
    # 光源从左上来：上缘（side=0）更鼓，下缘（side=1）更平。
    if w - 2 * band > 0:
        for i in range(min(band, h)):
            if h - 1 - i <= i:
                break
            for side in (0, 1):
                y = i if side == 0 else h - 1 - i
                scale = 1.0 + (rim_bias * 0.5 if side == 0 else -rim_bias * 0.5)
                shift = _m(float(i), scale=scale)
                sy = (band + y - shift) if side == 0 else (band + y + shift)
                y0 = int(sy)
                if y0 < 0 or y0 + 1 >= arr.shape[0]:
                    continue
                out[y, band : w - band] = _pick(
                    arr[y0, band : w - band], arr[y0 + 1, band : w - band], sy - y0
                )

    painter.drawImage(
        rect.topLeft(),
        QImage(
            np.ascontiguousarray(out).tobytes(), w, h, QImage.Format.Format_RGBA8888
        ).copy(),
    )


# ------------------------------------------------------- 液态玻璃的光学参数
@dataclass(frozen=True)
class GlassParams:
    """一档液态玻璃的全部光学参数（`UI_DESIGN.md` §4.3 的参数表就是这个类）。

    ✱ 这些数互相牽制（薄纱越大越不透、折射越强轮廓越鼓），也是“像不像玻璃”的
      全部决定因素。**改之前先跑 `build/glass_variants.py` 出试片**，别凭感觉调。
    ✱ 默认值 = 本轮改版**之前**的行为（band 16 / strength 11 / 无镜面 / 无暗边）——
      试片定参数之前，不要动 `TIER_DEFAULT` 的数值。
    """

    veil: int = 118                       # 浅色薄纱 alpha（0-255），越大越不透
    # ⚠⚠ 深色薄纱 alpha 150 → **205**（2026-10-12）：窗口底加透（148→128）后，
    #   深色下亮色文字的对比度就压在“卡片底够不够暗”上了 —— 把玻璃板本身加重来补。
    #   190 还差一步（白桌面下 6.9:1，门限 7），205 过线（7.3:1）。
    #   只影响深色主题的卡片 / 对话框 / 输入（按钮 / 菜单条目有自己的档，见下面）。
    veil_dark: tuple = (58, 58, 64, 205)  # 深色薄纱 rgba
    blur: int = 16                        # 模糊因子：越大越磨砂（≤1 = 不模糊=高透）
    band_ratio: float = 0.0               # >0 时 band = clamp(min(w,h)*ratio, min, max)
    band_min: int = 16
    band_max: int = 32
    strength_ratio: float = 0.0           # >0 时 strength = band * ratio
    strength_fixed: float = 11.0          # ratio>0 时忽略
    bulge: float = 1.0                    # 最外 2px 的位移倍数（>1 = 轮廓膨胀）
    ring: int = 8                         # 折射网格边长（越小越顺滑、越费）
    chroma: float = 0.0                   # 边缘色差强度（R/B 通道多偏一点）0..0.15
    specular: float = 0.0                 # 镜面高光强度 0..1
    edge_dark: float = 0.0                # 内侧暗边（吸收边）强度 0..1
    rim_scale: float = 1.0                # 边缘高光强度倍数
    inner_shadow: float = 0.0             # 内侧阴影（玻璃厚度）0..1
    rim_bias: float = 0.0                 # 折射方向性：>0 时受光面更鼓、背光面更平
    # 边缘**软体积层**的带宽倍数（1.0 = 默认）。着色玻璃（强调按钮）用 ~0.35：
    # 饱和填充下那圈白边会显形，而它的内边界圆角 = radius − band ⇒ 收窄才不会
    # 让“蓝填充的圆角比外框方”（见 `_edge_soft_band` 的 ⚠⚠）。
    soft_scale: float = 1.0


# 当前生效档位 = **用户 2026-10-11 圈定的“折射档 6”**
# （试片：build/glass_samples_light.png / _dark.png；实测见 build/probe_refraction.py）
# 实测：浅色边缘差 9.23（阈值 8）、深色 5.22；中间区 0.00（只折边缘、中间不变形）。
TIER_DEFAULT = GlassParams(
    band_ratio=0.34,
    band_min=12,
    band_max=28,
    strength_ratio=1.1,
    bulge=1.4,
    specular=0.9,
    edge_dark=1.0,
    ring=6,
    inner_shadow=0.55,
    rim_bias=0.18,
    # 边缘色差：用户 2026-10-12 选了“要，但要克制”。
    # ⚠ 这个量是「R/B 的位移量相对基础位移的差异比例」：0.06 在边缘约 0.5~1px，
    #   放大才看得出极淡的红/蓝边 —— 再大就开始像屏幕没对齐了。
    chroma=0.06,
)

# **独立顶层弹窗**（对话框 / 消息框）那一档：光学参数与卡片档**完全一样**，
#   只把薄纱加重（`TIER_POPUP`，定义在各薄纱常量之后）。
#   为什么必须比卡片重：弹窗的风景是**任意屏幕内容**（可能是纯黑窗口，也可能是
#   全白窗口），身后**没有**“窗口底”垫一层（卡片有：窗口底先铺过一遍，所以卡片
#   150 也够）。

# 各面板的**浅色**薄纱值（0-255）。深色一律走 `GlassParams.veil_dark`。
# ✱ 层级规则（用户 2026-10-11 定）：**越靠底层的越透**。
#   窗口底 118 / 148 → 悬浮栏 165 → 卡片 150 → 子面板 80 → 控件 64。
# ✱ 2026-10-27 用户从四档试片（`build/samples_v2_light.png`）里圈了 **C 档**：
#   卡片 170→150、控件 80→64、子面板 96→80（= 更透、更像玻璃），
#   同时把投影加重（浅 52→74 / 深 104→126、模糊 8→10）来补“悬浮感”。
#   实测正文对比度：浅 11.5:1 / 深 ≈11.2:1（阈值 7）—— 四档里余量仍然充足。
CARD_VEIL_LIGHT = 150    # 卡片
BAR_VEIL_LIGHT = 165     # 悬浮栏（菜单带）
PANEL_VEIL_LIGHT = 80    # 卡内悬浮子面板（InnerBar）—— 用户认可的“玻璃上的玻璃”
DIALOG_VEIL_LIGHT = 150  # 对话框 / 消息框**基准**薄纱（实际值按身后亮度自适应，见下）
# ⚠⚠ 弹窗的薄纱**不能**沿用卡片的固定值（用户 2026-10-14 报弹窗玻璃出错后定）：
#   卡片身后有“窗口底”垫一层，弹窗身后是**任意屏幕内容** —— 两个极端：
#     · 纯黑窗口（浅色主题 worst case）：固定 152 只有 6.0:1（不到 7）
#     · 全白窗口（深色主题 worst case）：固定 205 ⇒ 8.2:1 ✓
#   ⚠⚠⚠ 第二轮（用户：“那些二级界面…液态效果没以前强了”）：固定 190/215 虽然可读性满分，
#     但弹窗看上去就是一块**磨砂白板**（A/B 见 `build/p131_ab_strip.png`，最左那块几乎
#     看不出身后有什么）。而固定 150 在纯黑窗口上只有 5.2:1。
#   ⇒ 两者兼得：**薄纱跟着身后亮度自适应**（往正文色的反方向推）：
#       · 浅色主题（**深字**）：身后越暗 → 薄纱越厚
#       · 深色主题（**白字**）：身后越亮 → 薄纱越厚
#     基准 150/205 + 摆幅 110（夹在 90~245）：
#       纯黑背景 → 浅色 205 ⇒ 8.9:1 ✓（仍过 7:1 门限）
#       白/亮背景 → 浅色 95 ⇒ 14:1 ✓ 但**明显更透**（这就是用户要的“液态感”）
#   量测：`build/p131_popup_contrast.py`（6 张极端背景全 ≥7）
#        + `build/p131_popup_veil_sweep.py`（固定值的扫描曲线，用于定摆幅）。
DIALOG_VEIL_DARK = 205
POPUP_VEIL_SWING = 110
POPUP_VEIL_MIN = 90
POPUP_VEIL_MAX = 245
CONTROL_VEIL_LIGHT = 64  # **输入类**控件（凹陷玻璃：比卡片暗、比卡片透）
# ⚠⚠ 按钮**不能**跟输入用同一个薄纱（用户 2026-10-27：“方框问题仍然存在 / 没有悬浮感”）：
#   输入是“凹进卡片”的，应该比卡片**暗**；按钮是“凸出卡片”的，应该比卡片**亮**。
#   把按钮改成自绘玻璃时误用了控件的 64 → 按钮跟输入一样透，于是看上去只剩一圈描边。
#   178 > 卡片 150 → 按钮明显比卡片亮 = “浮在卡片上”。
BUTTON_VEIL_LIGHT = 178
# ⚠⚠ 2026-10-27 用户：“减淡开始按钮的蓝色”。减到多少不是随意定的：
#   浅色主题的 on-accent 是**白字**，底色越淡对比度越低 —— 实测
#     230 → 底 #186dbd，白字 4.86:1 ✅
#     196 → 底 #3881c3，白字 4.12:1 ❌（低于 4.5 阀值）
#     222 → 底 #1f72bf，白字 **4.73:1** ✅  ← 这是“还能保住可达性的最淡值”
#   深色主题的 on-accent 是**黑字**，越淡对比度越高 → 可以放心更淡（196）。
#   ⚠ 想再淡一档就得把白字改成深色字（`on_accent`），那是个设计决策，先问用户。
ACCENT_VEIL_LIGHT = 234
ACCENT_VEIL_DARK = 196
# ⚠ 危险按钮**不能**跟 primary 同 alpha：它的文字是红字（QSS `color: danger`），
#   底色也调红到 230 的话红字压在红底上 = 对比度崩。所以危险只用一层淡红雾。
DANGER_VEIL_LIGHT = 30
# 菜单带条目悬停时的玻璃 pill（用户 2026-10-27：“每个菜单选项做成第三层卡片的液态玻璃”）：
# 菜单带自己的薄纱是 165，pill 要 205 —— 在带上也读得出是“浮起来的一小块玻璃”。
MENUBAR_PILL_VEIL_LIGHT = 205
# 菜单带条目 pill 的圆角（用户 2026-10-27 要**胶囊**）：实际绘制时按 `pill.height()/2` 算，
# 这个常量只给 QSS `QMenuBar::item` 用（它的背景是透明的，仅为了视觉一致）。
MENUBAR_ITEM_RADIUS = 8
# 着色玻璃的取色。
# ⚠⚠⚠ **「液态玻璃蓝」= 蓝色填充的唯一色号**（用户 2026-10-13：“三个蓝色的颜色不一致，
#   同意改成 #4e7ca1 并写进规范”）。以前是四个不同的蓝（令牌 #005FB8、按钮 #1A6BAE、
#   开关 #005FB8@58%、滑块 #1A6FC4→#005FB8），同屏对比就能看出来。
#   现在**这四处必须同色**（改一处就得改另外三处，`UI_DESIGN.md` §1 令牌表）：
#     ① `GlassSwitch` 打开态的胶囊；② `GlassSlider` 已选轨道；
#     ③ 强调色玻璃按钮（`ACCENT_TINT`）；④ `_SegPill` 分段选中 pill。
#   每处保留自己的**透明度/受光/厚度**（那是材料差异，不是配色差异）：
#     填充 alpha 越接近 255、合成后的底色越接近这个色号本身。
#   ⚠ 设计令牌 `ACCENT`（焦点框 / 选中 / 勾选框填充）**不动** —— 那是“线”的强调色。
GLASS_BLUE = "#4E7CA1"
# 蓝色玻璃的填充 alpha：开关胶囊、分段 pill、**强调按钮**。
# 取值是“同屏对比看不出与 #4E7CA1 是两个色”的下限（合成到近白卡片上：
# 210 ⇒ 底 ≈ #6E94B2，再低就开始发白）。
# ⚠⚠ **四处必须用同一个 alpha**，否则同样的色号会合成出四个不同的蓝
#   （实测：按钮用 234 而其它用 210 时，通道差 31~55）。
GLASS_BLUE_ALPHA = 210
# 着色玻璃按钮上的文字色（`QPushButton#primary` 的 color）：
#   浅色主题的底是浅蓝 ⇒ 深字 5.8:1；深色主题的底是深蓝 ⇒ 白字 5.5:1。
#   ⚠ 这就是用户 2026-10-13 选了 #4E7CA1 的**必然结果**：它是**中亮度**色，
#     白字上限只有 4.45:1（连 4.5 都不到），所以浅色主题必须换成深字。
GLASS_BLUE_ON_LIGHT = "#0A1720"
GLASS_BLUE_ON_DARK = "#FFFFFF"
# ⚠ `ACCENT_TINT` 就是上面那个色号（按钮玻璃取色）。
#   亮度在可达性上是硬约束：浅色主题是**白字**，底色越淡对比度越低 —— 实测
#     #1A6BAE + 薄纱 234 → 底 #2c76b3，白字 4.83:1 ✅
#     #4E7CA1 + 薄纱 234 → 实测见 `probe_contrast` 的“控件文字”一项（必须 ≥4.5）
ACCENT_TINT = GLASS_BLUE
ACCENT_TINT_DARK = GLASS_BLUE      # 深色主题也是它（黑字压在上面对比度更高）
DANGER_TINT = "#C42B1C"
DANGER_TINT_DARK = "#FF99A4"
# 弹出菜单（QMenu）。它压在**内容**之上（卡片 / 表格 / 壁纸），而且整块都是文字，
# 所以取“比卡片再不透一点”——可读性优先，但仍然看得见玻璃与折射。
MENU_VEIL_LIGHT = 176

# 独立顶层弹窗（对话框 / 消息框）的光学档：与卡片档只差**薄纱与模糊**。
# ⚠ 定义在这里而不是 `TIER_DEFAULT` 旁边：`DIALOG_VEIL_*` 就在上面几行，
#   模块是自上而下执行的，放前面会 NameError。
#
# 模糊量为什么要比卡片重得多（用户 2026-10-14：“部分设置的左上角会有不明黑影”）：
#   弹窗身后是**任意屏幕内容**，而弹窗又大、内容又密（主界面的深色文字 / 彩色块）。
#   按卡片那档 16（σ≈4.6px）模糊完，那些东西**还认得出形状** —— 实测：
#   “关于 / 恢复出厂设置”左上角那道灰带，就是主界面「风格 ★ 标准」的灰边与紫色块
#   透过来的（快照 A/B + 竖剖：把 `_shot` 清掉重画，灰带立刻消失 ⇒ 它来自身后真内容，
#   不是错位、也不是我们画的伪影）。用户看到的就是"不明黑影"。
#   玻璃的观感应该是"身后是虚的" ⇒ 用 σ≈9px 把内容化成柔和的色晕。
#   ⚠ 32 是第二轮 A/B（`build/p131_ab_strip.png`）选的：56 太糊（看不出结构 = 不像玻璃），
#     16 则能看到字的轮廓（像污渍）。
#   ⚠ 前缀和盒式模糊的成本与半径**无关**，所以调大它不要钱。
POPUP_BLUR = 32
TIER_POPUP = replace(
    TIER_DEFAULT,
    veil=DIALOG_VEIL_LIGHT,
    veil_dark=(58, 58, 64, DIALOG_VEIL_DARK),
    blur=POPUP_BLUR,
)

# 弹出菜单的几何。⚠ 三者必须一起改：
#   · 菜单是**独立顶层弹窗**，绘制同样被裁到窗口矩形内 → 必须自己留一圈画出投影；
#   · QSS 里 `QMenu { padding: MENU_SHADOW_PAD }` 让条目区整体内缩同样的距离，
#     于是条目区正好等于自绘的那块玻璃面板（见 `GlassMenu` 与 `fluent_qss`）。
MENU_RADIUS = 14
MENU_SHADOW_PAD = 12
MENU_SHADOW_OFFSET = 5
# 弹窗**窗口本身**的圆角 = 面板圆角 + 投影留白。为什么不是 MENU_RADIUS：
#   弹窗现在整窗铺满（见 `GlassMenu._opaque_base`），外形由 QSS 的 border-radius
#   给窗口上 mask 决定 —— 用 14 的话外沿会比里面的面板更"方"，看着像被剪掉一圈。
MENU_MASK_RADIUS = MENU_RADIUS + MENU_SHADOW_PAD
# 弹出菜单的投影比卡片更重：它是“浮在内容之上”的一层，投影是四要素里的第四个，
# 浅色下卡片那个 52 的投影压在内容上几乎看不出来（实测下沿只暗 3 个灰阶）。
MENU_SHADOW_ALPHA_LIGHT = 96
MENU_SHADOW_ALPHA_DARK = 140
# 弹窗整窗那块“身后风景”的模糊量（`GlassMenu._snapshot_base`）。
# ⚠ 为什么是 0：裁剪已按**设备像素 `round()`**（与系统摆放窗口的取整一致），
#   实测对齐偏移就是 0 → 副本与真实内容逐像素相同，**边界天然看不出来**。
#   早先因为 `int()` 取整差一个设备像素而必须模糊，而模糊本身又会在弹窗边界留下一圈
#   “模糊 vs 清晰”的台阶 —— 用户 2026-10-27 报的“下拉有一条细框”就是它。
#   ✱ 若某台机器上真的出现 1px 偏移，再把它调成 2 兜底（代价就是那圈台阶）。
MENU_BASE_BLUR = 0


def _refraction_geometry(
    w: int, h: int, params: GlassParams
) -> tuple[int, float, float, float]:
    """把 band / strength / rim_bias 从“按尺寸缩放”的规则里算出来。

    参考实现里折射带宽度是跟随器件尺寸的（5px 是人家那个小组件的比例）；
    固定 16px 在大卡片上几乎看不出来，在小按钮上又会吃掉半个高度。
    """
    if params.band_ratio > 0:
        band = int(max(params.band_min, min(params.band_max, min(w, h) * params.band_ratio)))
    else:
        band = int(params.band_min)
    band = max(2, band)
    strength = band * params.strength_ratio if params.strength_ratio > 0 else params.strength_fixed
    # ⚠⚠ **位移绝不能超过 band** —— 采样补丁 `src` 只比 rect 四周各**大 band**，
    #   位移一旦超过它，`draw_refracted` 就会拿着**越界**的源矩形去 drawImage：
    #   实测会 0xC0000005（访问冲突），而且表面上看是“时崩时过”的谜题：
    #   · 玻璃面数量越多越容易碰到 → 铺多了就变成必崩；
    #   · 加一层事件过滤器/追踪改变时序后又“好了”；
    #   · 把玻璃绘制整体短路就完全不崩。
    #   档 6 的 strength_ratio=1.1 × 膨胀 1.4 = 1.54×band，正好越过这条线。
    #
    # 若启用了方向性位移（rim_bias>0），受光面会被放大 (1 + rim_bias*0.5) 倍，
    # 所以先把基础 strength 压低，保证放大后仍不超过 band*0.9。
    max_scale = 1.0 + max(0.0, params.rim_bias) * 0.5
    strength = min(float(strength), band * 0.9 / max(max_scale, 1e-6))
    return band, strength, float(params.bulge), float(params.rim_bias)


def _ring_luminance(img: QImage, band: int) -> float:
    """面板**外圈**背景的平均亮度 0..1（P2 的“材质响应身下的内容”用它）。

    取的是折射补丁（比面板四周各大 band）的边圈 —— 也就是玻璃“看得见”的那片内容。
    """
    import numpy as np

    arr = _array_u8_from_image(img)
    if arr is None or arr.size == 0:
        return 0.5
    b = max(2, min(int(band), max(1, min(arr.shape[0], arr.shape[1]) // 2)))
    tot = 0.0
    n = 0
    for part in (arr[:b], arr[-b:], arr[:, :b], arr[:, -b:]):
        v = (
            part[:, :, 0].astype(np.float32) * 0.299
            + part[:, :, 1].astype(np.float32) * 0.587
            + part[:, :, 2].astype(np.float32) * 0.114
        )
        tot += float(v.sum())
        n += int(v.size)
    return tot / max(1, n) / 255.0


def mean_luminance(img: QImage | None) -> float:
    """整幅图的平均亮度 0..1（**自适应薄纱**用它，见 `_paint_popup_glass`）。

    ⚠ 与 `_ring_luminance` 的区别：那个只看**外圈**（卡片 P2 用它调 ±6%），
      这里要的是"弹窗整块身后有多亮"，所以抽稀采样整幅图。
    ⚠⚠ **要在裁剪时算一次、挂在控件上**（`_backdrop_lum`）：pixelColor 是 Python 调用，
      每帧全图采样会给重绘加几毫秒（hover 都会重绘）。见 `_GlassPopupBase.backdrop_image`。
    """
    if img is None or img.isNull():
        return 0.5
    tot = 0.0
    n = 0
    step = 16
    for y in range(0, img.height(), step):
        for x in range(0, img.width(), step):
            c = img.pixelColor(x, y)
            if c.alpha() < 200:      # 透明像素不参与（拿不到快照时的边角）
                continue
            tot += (0.2126 * c.redF() + 0.7152 * c.greenF() + 0.0722 * c.blueF())
            n += 1
    return tot / n if n else 0.5


def refracted_patch(
    owner: QWidget,
    rect: QRect,
    params: GlassParams,
    backdrop: QImage | None,
    origin: QPoint | None,
    radius: float = 0.0,
) -> QImage | None:
    """算出“框外内容 → 模糊 → 边缘折射”后那张与 rect 等大的图（带缓存）。

    为什么要缓存：网格位移是 Python 循环（一张卡片几百到上千次 blit），
    每次重绘都跑会拖慢界面。但它在“控件尺寸 + 背景内容 + 参数”不变时是**确定性**的，
    所以可以整块缓存。
    ✱ 缓存挂在 **owner 控件** 上：跟控件一起销毁，绝不活过 `QApplication`
      （模块级缓存会在解释器退出时按错的顺序析构 → 0xC0000005，已经踩过）。
    """
    if backdrop is None or origin is None or rect.width() <= 0 or rect.height() <= 0:
        return None
    band, strength, bulge, rim_bias = _refraction_geometry(rect.width(), rect.height(), params)
    # ⚠⚠ 试过“整条链路都改到设备像素”（想让画回屏幕是 1:1）—— **已回退**：
    #   补丁面积 ×1.56、模糊成本同比例上升，实测冷渲染 41 → **81ms**（门限 60）
    #   而“条纹”指标并没改善（用户报的输入框区域依然一样）。
    #   ⇒ 先不动它；若要再试，前提是先把**条纹到底来自哪一层**定死。
    dpr = 1.0
    rect_dev = rect
    # ⚠⚠ **键里必须带 origin**（控件在窗口里的位置）！
    #   曾经漏了它：两个**同尺寸但位置不同**的控件（例如一排按钮、几个下拉框）
    #   会共用同一张补丁 —— 把 A 位置的背景贴到 B 位置上，补丁的矩形边界就成了
    #   肉眼可见的“像素块/色斑”。背景是极淡色斑时到处一样所以看不出来，
    #   一旦用户加了壁纸（背景有结构）就立刻暴露（用户 2026-10-11 反馈）。
    #
    # ⚠⚠⚠ **“背景身份”不要用 `backdrop.cacheKey()`**（V1.2.1 教训，“非常卡”的元凶）：
    #   曾做过“实时身后桌面”（每 500ms 从新抓屏裁背景）——`QImage.copy()` 一定产生
    #   新 cacheKey，哪怕内容逐像素相同 ⇒ 本函数的调用方是**每个玻璃控件**的
    #   paintEvent ⇒ 键一变，**全部 50+ 个控件的补丁缓存同时失效重算** ⇒ 每次背景
    #   刷新都是一次全界面重算。该方案已整体移除（用户：“延迟很高”），
    #   但这里**保留防复发断言**：背景身份仍用 cacheKey（现在背景只在主题/尺寸/壁纸
    #   变化时重建，cacheKey 稳定）——以后若再引入“定时重建背景”的方案，
    #   必须先解决这个键（例如 owner 背景代号 int），否则必然复现“非常卡”。
    key = (
        origin.x(),
        origin.y(),
        rect.width(),
        rect.height(),
        (id(backdrop), backdrop.cacheKey()),
        params,
        band,
        round(strength, 3),
        round(rim_bias, 3),
        round(float(radius), 2),   # ⚠ 圆角半径进 SDF ⇒ 必须进键（同一尺寸不同圆角 = 不同环带）
        round(dpr, 3),   # ⚠ 现在 rect/band 都是设备像素，dpr 必须进键，否则换显示器会拿错补丁
    )
    cache = getattr(owner, "_glass_patch_cache", None)
    if cache is None:
        cache = {}
        owner._glass_patch_cache = cache  # noqa: SLF001 - 挂在控件上的小缓存
    hit = cache.get(key)
    if hit is not None:
        return hit
    # 往外多取 band，边缘折射才有“框外的内容”可吸。
    # ⚠ `QRect` 只收 int：调用方（比如菜单带条目 pill）会传 `QRectF`，
    #   直接拿 float 建 QRect 会 `TypeError: argument 3 has unexpected type 'float'`，
    #   而异常发生在 paintEvent 里 → 进程 0xC0000409 崩。这里一律取整。
    want = QRect(
        int(round(origin.x())) - band,
        int(round(origin.y())) - band,
        int(round(rect.width())) + 2 * band,
        int(round(rect.height())) + 2 * band,
    )
    got = want.intersected(backdrop.rect())
    if got.width() <= 0 or got.height() <= 0:
        return None
    patch = backdrop.copy(got)
    if got != want:
        # 贴边（窗口边上的卡片）：用最外一列/行像素把缺的部分拉平。
        patch = _expand_to(patch, got, want)
    out = QImage(
        max(1, rect.width()), max(1, rect.height()), QImage.Format.Format_ARGB32_Premultiplied
    )
    out.fill(Qt.GlobalColor.transparent)
    p = QPainter(out)
    p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
    draw_refracted(
        p, rect, patch, band=band, strength=strength, tile=params.ring, bulge=bulge,
        rim_bias=rim_bias, chroma=params.chroma, radius=radius,
    )
    p.end()
    # ⚠⚠ **模糊必须在扭曲之后**（2026-10-27 第二轮修正）：
    #   旧顺序是「先模糊裁剪 → 再扭曲」。扭曲会**非均匀拉伸**内容（边缘带放大约 2×），
    #   于是边缘的模糊半径也被放大到 ~2 倍 —— 中间清晰、边缘糊成一团，
    #   中间与边带交界处还有一条"糊度台阶"。用户说的两张卡片"厚度和光线效果都不好"，
    #   这是直接原因之一。
    #   iOS 的做法相反：**材料级模糊是全场均匀的**，只有*内容*被位移（透镜效果）。
    #   所以：先 `draw_refracted` 把内容位移好，再对**结果**整体模糊一次。
    #   ✱ 顺带更快：模糊的图从「rect + 2×band」缩到「rect」，像素少一圈。
    if params.blur > 1:
        out = blur_image(out, params.blur)
    # ---- P2：把“身下的内容有多亮”挂在控件上（跟补丁缓存同生共死，见上面的说明）----
    # ⚠ 用**补丁**（位移前、模糊前）而不是 out：那层模糊会把边缘内容抹平，
    #   亮度就不代表“面板外圈实际看到的风景”了。
    owner._glass_light = _ring_luminance(patch, band)  # noqa: SLF001 - 挂在控件上的小缓存
    if len(cache) > 6:  # 防窗口反复改尺寸时无限涨
        cache.clear()
    cache[key] = out
    return out


def draw_specular(
    painter: QPainter, target: QRectF, radius: float, *, dark: bool, params: GlassParams
) -> None:
    """镜面高光：左上一条“热线” + 一圈向内衰减的柔光带。

    ⚠ **已不参与界面绘制**（2026-10-27 换成 `draw_panel_edge` 的单渐变边缘）。
      保留只为 `draw_panel_edge_stacked`（A/B 试片的“旧”那一行）还能跑。

    对应 iOS 实测参数里的“镜面反射透明度 0.2~0.5”（这里就是 `params.specular`）。
    ✱ 白底上只画白亮边等于没画 —— 它必须和 `draw_edge_dark` 成对出现。
    """
    if params.specular <= 0:
        return
    peak = max(0.0, min(1.0, params.specular))
    grad = QLinearGradient(target.topLeft(), target.bottomRight())
    # ⚠ **F 档（用户 2026-10-27 圈定）**：原来的光带太窄（最宽 7px），读起来只是一圈亮线；
    #   加宽到 14px、层数 5 层、峰值提高 —— 左上亮起来的那一大片才是 iOS 那种“玻璃受光”。
    if dark:
        stops = ((0.0, 190), (0.22, 92), (0.55, 26), (1.0, 0))
    else:
        stops = ((0.0, 255), (0.22, 165), (0.55, 58), (1.0, 0))
    for pos, alpha in stops:
        grad.setColorAt(pos, QColor(255, 255, 255, int(alpha * peak)))
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setBrush(Qt.BrushStyle.NoBrush)
    # 同一路径叠几条越来越宽的笔 + 逐层降透明度 = 一条从边缘向内衰减的光带。
    # ⚠ 层数直接决定**每帧**的成本（这些笔不缓存，每重绘都要重画）：
    #   5 层时热重绘 2.62ms 超了 2ms 门限 → 定稿 4 层（渐变与颜色不变，只少一层衰减）。
    for width, weight in ((9.0, 0.20), (1.4, 1.0)):
        painter.setOpacity(weight)
        painter.setPen(QPen(QBrush(grad), width))
        inset = width / 2.0
        painter.drawRoundedRect(
            target.adjusted(inset, inset, -inset, -inset),
            max(0.5, radius - inset),
            max(0.5, radius - inset),
        )
    painter.setOpacity(1.0)
    painter.restore()


def draw_edge_dark(
    painter: QPainter, target: QRectF, radius: float, *, dark: bool, params: GlassParams
) -> None:
    """内侧暗边（吸收边）：在折射圈里侧压一道很淡的暗线。

    ⚠ **已不参与界面绘制**（同 `draw_specular`，见它的说明）。

    为什么当初必须有：参考实现的玻璃是“亮边 + 暗边”同时存在的；只有白亮边时，
    浅色主题的白底 + 白卡片会把整块玻璃“洗没”（实测就是这个现象）。
    """
    if params.edge_dark <= 0:
        return
    strength = max(0.0, min(1.0, params.edge_dark))
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setBrush(Qt.BrushStyle.NoBrush)
    # ⚠ **F 档（用户 2026-10-27 圈定）**：吸收边必须**有方向** —— 从左上（0）到右下最重，
    #   与左上光源反向。玻璃的“厚度”感主要来自这对明暗的**方向一致性**；
    #   原来是一圈均匀 1.2px 暗线，读起来只是“描边”，不是厚度。
    grad = QLinearGradient(target.topLeft(), target.bottomRight())
    peak = 62 if dark else 46
    grad.setColorAt(0.0, QColor(0, 0, 0, 0))
    grad.setColorAt(0.45, QColor(0, 0, 0, int(peak * 0.35 * strength)))
    grad.setColorAt(1.0, QColor(0, 0, 0, int(peak * strength)))
    for width, weight in ((8.0, 0.45), (2.0, 1.0)):
        painter.setOpacity(weight)
        painter.setPen(QPen(QBrush(grad), width))
        inset = 1.6 + width / 2.0
        painter.drawRoundedRect(
            target.adjusted(inset, inset, -inset, -inset),
            max(1.0, radius - inset),
            max(1.0, radius - inset),
        )
    painter.setOpacity(1.0)
    painter.restore()


def draw_thickness_ring(
    painter: QPainter, target: QRectF, radius: float, *, dark: bool, params: GlassParams
) -> None:
    """玻璃厚度圈（F 档）：紧贴内侧的一圈极淡亮线，模拟玻璃棱的折射亮边。

    ⚠ **已不参与界面绘制**（同 `draw_specular`）：它和 `draw_edge_dark` 是一对
      “异色”描边（外暗内亮），正是用户说的“多个层叠上去的”的典型来源。

    ⚠ 它跟 `draw_edge_dark` 是**一对**：暗边在外（更深）、亮线在内（更浅），
      两条线之间夹出的那条带就是眼睛读到的“玻璃有多厚”。
    """
    if params.edge_dark <= 0:
        return
    peak = 78 if dark else 96
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    grad = QLinearGradient(target.topLeft(), target.bottomRight())
    grad.setColorAt(0.0, QColor(255, 255, 255, peak))
    grad.setColorAt(0.5, QColor(255, 255, 255, int(peak * 0.35)))
    grad.setColorAt(1.0, QColor(255, 255, 255, int(peak * 0.12)))
    painter.setBrush(Qt.BrushStyle.NoBrush)
    for width, weight in ((1.4, 1.0),):
        painter.setOpacity(weight)
        painter.setPen(QPen(QBrush(grad), width))
        inset = 2.0 + width / 2.0
        painter.drawRoundedRect(
            target.adjusted(inset, inset, -inset, -inset),
            max(0.5, radius - inset),
            max(0.5, radius - inset),
        )
    painter.setOpacity(1.0)
    painter.restore()


# 边缘渐变**中线**的“底子”暗度（alpha）：不是 0，而是一层极淡的暗。
# 为什么要有它：纯白 / 纯色背景上，如果一条边都没有“底子”，玻璃就与背景糊成一片
# （旧实现靠那条 uniform 黑描边干这事 —— 但它是“异色”，正是层叠感的来源之一）。
# 现在它被包在**同一个渐变**里，所以不会多出一层。
# ⚠ 别加大：超过 ~20 就在背景上看得见一圈“暗边”了（用户 2026-10-27 报过“方框”）。
_EDGE_FLOOR_LIGHT = 14
_EDGE_FLOOR_DARK = 12


def _edge_pens() -> tuple[tuple[float, float], ...]:
    """棱线 / 体积的笔宽与权重（共用一条渐变，所以只看得出是**一层**）。

    最外一笔（1.3px，权重 1）就是“棱线”，越往里笔越宽、权重越低 = 向内的体积衰减。
    ✱ 4 笔 = 旧实现 8 笔的一半，**热重绘反而更快**（实测见 build/probe_perf.py）。
    """
    return ((12.0, 0.10), (6.5, 0.20), (3.0, 0.45), (1.3, 1.0))


def draw_panel_edge(
    painter: QPainter, target: QRectF, radius: float, *, dark: bool, params: GlassParams
) -> None:
    """一块玻璃的**边缘**：一条「棱线 → 体积」的单向渐变，**只有一层**。

    ⚠⚠⚠ 用户 2026-10-27：“你对于液态玻璃的边缘这种处理让人感觉像是多个层叠上去的，
      处理的不好（界面上很多这种边缘）。”

    【为什么看起来像“多个叠上去的”】
      旧实现是**六组、共八笔**描边摊在这里，而且**不同色、不同方向**：
        · 镜面高光 2 笔 —— 白（左上 → 右下淡出）
        · 边缘高光 1 笔 —— 白 → **黑**（左上 → 右下）
        · 吸收边   2 笔 —— 黑（左上 → 右下加重）
        · 厚度圈   1 笔 —— 白（**四周均匀**）
        · 极细描边 1 笔 —— 黑（**四周均匀**）
        · 底缘内高光 1 笔 —— 白（**只在下方**）
      更要命的是**笔的 inset 互相只差 0~1px**（0.5 / 0.7 / 0.7 / 2.6 / 2.7），
      在 1.25 倍设备像素下混叠成「黑-白-黑」的平行细线组。
      实测剖面（`build/probe_edge_real.py`，浅色主题**主按钮**上缘，设备像素）：
        旧：`106 110 → **208 209** → 115 115 115 → 114 114 → 102 98 98`
            ← 一条亮线 + 一条暗线 = 两条，中间还回落到 115
        新：`112 112 → **199 179 145 139 118** → 117 117 → 106 104 104`
            ← 一条单调斜坡 = 一条（峰值没丢：209 → 199）
      参考实现（inspira-ui `liquid-glass`）的边缘只有**一层**：一圈 inset 阴影
      （四层模糊半径但**同色同向**）+ 背景位移透镜（我们的 `draw_refracted` 就是它）。
      **同色同向的多笔会并成一层；异色异向的多笔才会分层。** 这就是差别所在。

    【现在怎么做】
      · 棱线与体积**共用同一个 `QLinearGradient`**（白·左上 → 极淡黑·中线 → 黑·右下），
        只按“宽度 ↓ / 权重 ↓”分层 —— 同色同向 ⇒ 眼睛读到的是一条连续的棱。
      · **方向上必须有明暗**（左上受光、右下吸光）：玻璃的“厚度”来自这对方向一致的明暗，
        不是来自描边。所以渐变里同时有白有黑，但**都在这同一个渐变里**。
      · 中线留一点**极淡的暗**（`_EDGE_FLOOR`）当“底子”：这样在纯色/纯白背景上，
        任何一条边都不会“消失”（旧实现靠那条 uniform 的黑描边干这事 —— 它是“异色”，
        正是层叠感的来源之一）。

    ✱ 参数只从 `params` 读：`specular`（白）/ `edge_dark`（黑）/ `rim_scale`（白倍数）。
      按钮档 `edge_dark = 0` ⇒ 黑端全透明 = 纯受光的凸起玻璃，与卡片区分开。

    ✱ 试片：`build/probe_edge_real.py`（真实窗口 A/B）、`build/probe_edge_model.py`（合成）。
    """
    if params.specular <= 0 and params.edge_dark <= 0:
        return
    spec = max(0.0, min(1.4, params.specular))
    dark_amt = max(0.0, min(1.4, params.edge_dark))
    white = (200.0 if dark else 255.0) * (spec / 1.15) * params.rim_scale
    black = (92.0 if dark else 54.0) * dark_amt
    floor = 0.0 if black <= 0.0 else (_EDGE_FLOOR_DARK if dark else _EDGE_FLOOR_LIGHT)
    grad = QLinearGradient(target.topLeft(), target.bottomRight())
    grad.setColorAt(0.00, QColor(255, 255, 255, int(min(255.0, white))))
    grad.setColorAt(0.30, QColor(255, 255, 255, int(min(255.0, white * 0.42))))
    grad.setColorAt(0.48, QColor(255, 255, 255, 0))
    grad.setColorAt(0.50, QColor(0, 0, 0, int(floor)))
    grad.setColorAt(0.74, QColor(0, 0, 0, int(min(255.0, max(floor, black * 0.38)))))
    grad.setColorAt(1.00, QColor(0, 0, 0, int(min(255.0, black))))
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setBrush(Qt.BrushStyle.NoBrush)
    for width, weight in _edge_pens():
        painter.setOpacity(weight)
        painter.setPen(QPen(grad, width))
        inset = width / 2.0
        painter.drawRoundedRect(
            target.adjusted(inset, inset, -inset, -inset),
            max(0.5, radius - inset),
            max(0.5, radius - inset),
        )
    painter.setOpacity(1.0)
    painter.restore()



# ---- 边缘“软体积层”的几何：**必须随控件大小收缩** ----
# ⚠⚠⚠ 2026-10-28 用户：“所有的液态地方都出现中间更黑的情况”。
#   实测（`build/probe_edge_band.py`，设备像素 1.25 倍）根因就在这里：
#   软体积层原来是一根**固定 11px 宽的笔**。卡片（几百 px）上它只是一圈 11px 的
#   柔和内晕 —— 正常；但控件只有 34~42px 高，**上下两根 11px 笔就盖住了大半个面**，
#   而且笔的颜色来自那条「左上白 → 右下黑」的对角渐变 ⇒ 同一个控件里
#   左半边被刷白、右半边被刷黑，笔的内缘还留下一条**硬台阶**（笔宽是均匀的，
#   没法自己做衰减）。眼睛读到的就是“中间更黑 + 一块一块叠上去”。
#   ⇒ 三处修正：
#     ① 带宽按短边比例收缩（`_edge_soft_band`）——小控件不再被盖住大半；
#     ② 软层改成**羽化同心环填充**（`_edge_soft_rings`），内缘 alpha 收敛到 0；
#     ③ 软层用**自己的、更弱的渐变**（`_SOFT_*`）：大面积的“白→黑”是最容易
#        被读成“一块斜的脏斑”的东西，所以白/黑的方向差只留一点点，
#        **强方向感交给那根 1.3px 的棱线**（线宽是屏幕空间的，不随面板缩放）。
#   ✱ 尺度：卡片档（短边 300+）band = 11px，与改前同宽，但内缘不再有台阶；
#      34px 高的控件 band ≈ 5.4px（≤ 16% 短边）。
#   ✱ 实测（同一探针 A 表，合成底板 L=60）：
#       改前 卡片第 2~10 行**整片 75~76**（一条 11px 的平顶光晕），第 14 行直接掉回 60
#            → 一条硬台阶；小控件 42px 高，上下两条 11px 笔把 52% 的高度刷了。
#       改后 卡片 88 → 79 → 72 → 65 → 61 → 60（平滑衰减），小控件只有贴着边 6px 受影响。
_SOFT_BAND_MAX = 11.0
_SOFT_BAND_RATIO = 0.16
_SOFT_BAND_MIN = 2.0
# 羽化剖面的峰值（`f(d) = _SOFT_PEAK · (1 - d/band)^1.5`，再乘 `_SOFT_STOPS_*` 的 alpha）。
_SOFT_PEAK = 0.34
# 软层自己的渐变（比棱线弱得多，且白/黑两端都收在画面边缘附近）。
_SOFT_STOPS_DARK = (
    (0.00, 255, 255, 255, 168),
    (0.22, 255, 255, 255, 104),
    (0.45, 255, 255, 255, 30),
    (0.50, 255, 255, 255, 0),
    (0.55, 0, 0, 0, 0),
    (0.78, 0, 0, 0, 22),
    (1.00, 0, 0, 0, 56),
)
_SOFT_STOPS_LIGHT = (
    (0.00, 255, 255, 255, 150),
    (0.22, 255, 255, 255, 92),
    (0.45, 255, 255, 255, 26),
    (0.50, 255, 255, 255, 0),
    (0.55, 0, 0, 0, 0),
    (0.78, 0, 0, 0, 16),
    (1.00, 0, 0, 0, 40),
)


def _edge_soft_band(width: float, height: float, scale: float = 1.0) -> float:
    """软体积层的带宽（逻辑 px）：按短边比例收缩，小控件不再被整块刷白/刷黑。

    ⚠⚠ `scale`（`GlassParams.soft_scale`）是给**着色玻璃**用的：软体积层是
      “向内吃 band 像素”的同心环，而内边界的圆角半径 = `radius − band`
      ⇒ 32px 高的按钮上 band 5.1、圆角 8 ⇒ 内边界圆角只剩 **2.9**，
      于是**蓝色填充的圆角看起来比外框方很多**（用户 2026-10-13：
      “开始按钮的边缘是不是有点问题”）。中性玻璃同色看不出来，
      饱和填充下就是一圈厚度不均的白边。收窄软层即可。
    """
    band = min(width, height) * _SOFT_BAND_RATIO * max(0.0, float(scale))
    return max(_SOFT_BAND_MIN, min(_SOFT_BAND_MAX, band))


def _edge_soft_rings(band: float) -> list[tuple[float, float, float]]:
    """羽化软体积层：`(外距, 内距, 不透明度)` 同心环，从最外环到最内环。

    ⚠ 为什么是**同心环填充**而不是「若干根细笔」：细笔每根只有 ~1.7px 宽、
      相邻两根几乎不重叠 ⇒ 一个像素最多被 1~2 根盖到，**累积不出一条衰减剖面**
      （实测：峰值只剩 27/255，等于没有体积感）。
      同心环互不重叠，像素的不透明度就是它所在那一环的值 —— 可以精确实现
      `f(d) = P·(1 - d/band)^1.5` 这条从峰值平滑衰减到 **0** 的剖面。
      ✱ 内缘收敛到 0 才是关键：单根均匀笔（改前那根 11px 的笔）到内缘是**硬台阶**，
        小控件上就是用户看到的“一块一块叠上去 / 中间更黑”。
    """
    steps = max(2, min(6, int(round(band / 2.0))))
    step = band / steps
    return [
        (i * step, (i + 1) * step, _SOFT_PEAK * max(0.0, 1.0 - (i + 0.5) / steps) ** 1.5)
        for i in range(steps)
    ]


def _draw_soft_volume(
    painter: QPainter, target: QRectF, radius: float, *, dark: bool, scale: float = 1.0
) -> None:
    """软体积层：贴着边缘往内衰减的一圈光（同色同向，内缘 alpha = 0）。

    `scale` 见 `_edge_soft_band`（着色玻璃用更窄的一圈）。
    """
    soft = _soft_gradient(target, dark=dark)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QBrush(soft))
    for d0, d1, alpha in _edge_soft_rings(
        _edge_soft_band(target.width(), target.height(), scale)
    ):
        if alpha <= 0.0:
            continue
        path = QPainterPath()
        path.setFillRule(Qt.FillRule.OddEvenFill)
        path.addRoundedRect(*_ring_rect(target, radius, d0))
        path.addRoundedRect(*_ring_rect(target, radius, d1))
        painter.setOpacity(alpha)
        painter.drawPath(path)
    painter.setOpacity(1.0)


def _ring_rect(target: QRectF, radius: float, inset: float):
    """圆角矩形按 `inset` 内缩，并保证圆角半径同步收缩（角是同心圆弧才不会变形）。"""
    r = max(0.5, radius - inset)
    return target.adjusted(inset, inset, -inset, -inset), r, r


def _soft_gradient(target: QRectF, *, dark: bool) -> QLinearGradient:
    grad = QLinearGradient(target.topLeft(), target.bottomRight())
    for pos, r, g, b, a in _SOFT_STOPS_DARK if dark else _SOFT_STOPS_LIGHT:
        grad.setColorAt(pos, QColor(r, g, b, a))
    return grad


def draw_panel_edge_v2(
    painter: QPainter, target: QRectF, radius: float, *, dark: bool, params: GlassParams
) -> None:
    """液态玻璃边缘 v2：**羽化软体积层 + 细棱线 + 内侧阴影**。

    与 `draw_panel_edge` 的区别：
      - 柔和的“体积层”从**一根固定 11px 的笔**改成**羽化同心环**（同色同向，`_SOFT_*`），
        内缘 alpha 收敛到 0 ⇒ 既不会叠出多道同心线，也不会留下内缘台阶。
      - 带宽按控件短边收缩（`_edge_soft_band`）⇒ 小控件不会被整块刷白/刷黑。
      - 追加 **inner_shadow**：在面板内部从右下向左上淡出，模拟玻璃片受光后
        背光侧的厚度阴影。

    参数从 `params` 读取：`specular`（白）/`edge_dark`（黑）/`rim_scale`（白倍数）/
    `inner_shadow`（厚度阴影）。

    ✱ 本函数的结果是**与背景无关**的（只取决于尺寸/圆角/主题/参数），所以
      `paint_liquid_glass` 会把它整块缓存在 `edge_overlay` 里 —— 改这里的画法时
      记得同步改那份缓存键（已经带了本函数对象，A/B 换钩子会自动失效）。
    """
    spec = max(0.0, min(1.4, params.specular))
    dark_amt = max(0.0, min(1.4, params.edge_dark))
    rim = max(0.0, params.rim_scale)
    white = (200.0 if dark else 255.0) * (spec / 1.15) * rim
    black = (92.0 if dark else 54.0) * dark_amt
    floor = (_EDGE_FLOOR_DARK if dark else _EDGE_FLOOR_LIGHT) if dark_amt > 0 else 0.0

    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

    # ---- 内侧阴影：玻璃厚度 ----
    # ⚠⚠ 用户 2026-10-12 反馈：内侧阴影在面板中央残留暗色，整张玻璃“中间更黑”。
    #   原因是渐变从 bottomRight → center 淡出，但 center 附近仍有约 25% 的残留峰值，
    #   叠加在面板中下部形成可见暗斑。
    # 修正：把阴影限制在更窄的边带内（距边 ≤ 25% 最小边），并用二次缓出让中心完全干净。
    # ⚠ `painter.setClipping(False)` 会连**调用方的圆角裁剪**一起清掉
    #   （`paint_liquid_glass` 开头就 setClipPath 过），所以这里必须 save/restore。
    if params.inner_shadow > 0.0:
        shadow_peak = 36 if dark else 30
        shadow_band = min(target.width(), target.height()) * 0.25
        painter.save()
        path = QPainterPath()
        path.addRoundedRect(target, radius, radius)
        painter.setClipPath(path)
        shadow = QRadialGradient(
            target.bottomRight(), shadow_band, target.bottomRight()
        )
        shadow.setColorAt(0.0, QColor(0, 0, 0, int(shadow_peak * params.inner_shadow)))
        shadow.setColorAt(0.45, QColor(0, 0, 0, int(shadow_peak * params.inner_shadow * 0.12)))
        shadow.setColorAt(1.0, QColor(0, 0, 0, 0))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QBrush(shadow))
        painter.drawRoundedRect(target, radius, radius)
        painter.restore()

    # ---- 边缘：白（左上）→ 透明（中）→ 黑（右下）----
    grad = QLinearGradient(target.topLeft(), target.bottomRight())
    grad.setColorAt(0.00, QColor(255, 255, 255, int(min(255.0, white))))
    grad.setColorAt(0.18, QColor(255, 255, 255, int(min(255.0, white * 0.65))))
    grad.setColorAt(0.38, QColor(255, 255, 255, int(min(255.0, white * 0.22))))
    grad.setColorAt(0.50, QColor(255, 255, 255, 0))
    grad.setColorAt(0.52, QColor(0, 0, 0, int(floor)))
    grad.setColorAt(0.72, QColor(0, 0, 0, int(min(255.0, max(floor, black * 0.42)))))
    grad.setColorAt(1.00, QColor(0, 0, 0, int(min(255.0, black))))

    # ① 软体积层（羽化同心环）：从边缘往里衰减到 0，不留台阶。
    #    ⚠ 用的是 `_soft_gradient`（弱方向差），不是下面那根棱线的强方向渐变：
    #      大面积的白→黑会被读成“一块斜的脏斑”，方向感交给棱线就够了。
    _draw_soft_volume(painter, target, radius, dark=dark, scale=params.soft_scale)
    # ② 棱线：屏幕空间里的 1.3px 细线（不随控件大小变 —— 它就是“玻璃的边”本身）。
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.setOpacity(1.0)
    painter.setPen(QPen(grad, 1.3))
    painter.drawRoundedRect(
        target.adjusted(0.65, 0.65, -0.65, -0.65),
        max(0.5, radius - 0.65),
        max(0.5, radius - 0.65),
    )
    painter.restore()


# 当前 `paint_liquid_glass` 使用的边缘绘制函数。探针可以通过修改这个钩子做 A/B。
_draw_panel_edge_fn = draw_panel_edge_v2


def edge_overlay(
    painter: QPainter,
    owner: QWidget | None,
    rect: QRect,
    radius: float,
    params: GlassParams,
    *,
    dark: bool,
) -> tuple[QImage, QRectF] | None:
    """把边缘层预先画进一张位图并缓存，返回 `(位图, 目标矩形)`（**按设备像素出图**）。

    ⚠ 为什么要缓存：羽化同心环要画 4~6 条路径。实测（`build/probe_edge_band.py` C 表）
      每帧现画在 493x722 的卡片上要 **1.9ms**、整窗重绘 15 → 23ms；而边缘层
      **只取决于尺寸/圆角/主题/参数**（与背景内容无关），所以可以整块缓存 ——
      缓存命中时一帧只剩一次 `drawImage`（0.29ms），比改前那两根笔（0.44ms）还快。
      ✱ 缓存挂在 **owner 控件**上，跟控件一起销毁（同 `refracted_patch`：模块级缓存
        会在解释器退出时按错的顺序析构 → 0xC0000005，踩过）。

    ⚠⚠ **位图必须按物理像素出，而且回贴时必须 1:1**：
      屏幕是 1.25 倍时，若按逻辑像素出图再贴，那根 1.3px 的棱线会被**放大插值**成
      一条糊线（实测：贴出来的棱线直接少了 40 灰阶、底边整条没了）。
      这里用 `combinedTransform()` 量出物理尺寸 `(pw, ph)`，画的时候
      `translate(相位) + scale(sx, sy)`、贴的时候
      `drawImage(dst=(pw/sx, ph/sy) 逻辑坐标, src=(0,0,pw,ph) 图像像素)` ——
      两边乘起来正好是恒等变换，**没有任何重采样**。
      与“直接画”逐像素比：**顶层弹窗逐位相同（0）**；窗口里的子控件峰值 ≤22、
      且只有 2.9% 的像素有差（都在贴边 1~2px 的抗锯齿上，均差 0.03~0.21）——
      差异来自逻辑尺寸 34 × 1.25 = 42.5 这种**半个物理像素**的边界，Qt 自己
      在子控件那条路径上也是各自取整的。

    ⚠ 缓存键里带 **`_draw_panel_edge_fn` 本身**：A/B 探针换钩子时必须失效，
      否则探针量到的是上一版的位图（会得出"边缘没变"的错误结论）。
    """
    if owner is None or rect.width() <= 0 or rect.height() <= 0:
        return None
    # ⚠ `combinedTransform()` 才是「逻辑 → **物理像素**」的映射（含 devicePixelRatio）：
    #   本机 1.25 倍屏下 `transform().m11()` 是 1.0，而控件真正的**抗锯齿栅格是 1.25**。
    #   早期版本按 `transform()` 出图（栅格 1.0），贴回去时棱线被插值糊掉
    #   （实测棱线峰值 169 → 134、底边整条消失），必须用这个。
    t = painter.combinedTransform()
    sx = t.m11() or 1.0
    sy = t.m22() or 1.0
    ox, oy = t.dx(), t.dy()                    # 面板左上角的物理像素位置（可能带小数）
    snap_x, snap_y = round(ox), round(oy)
    fx, fy = ox - snap_x, oy - snap_y          # 亚像素相位：位图里必须复现它
    # ⚠ 用 `ceil`（不是 `round`）算物理尺寸：34px 高 × 1.25 = **42.5** —— 取整会砍掉
    #   最后半行，底边那条棱线就直接没了（实测贴出来的底棱少 20~40 灰阶）。
    #   多出来的那一列/一行会被控件自己的裁剪吃掉，正好等价于"半覆盖"。
    pw = max(1, math.ceil(ox + rect.width() * sx) - snap_x)
    ph = max(1, math.ceil(oy + rect.height() * sy) - snap_y)
    key = (
        pw,
        ph,
        round(radius, 2),
        bool(dark),
        params,
        _draw_panel_edge_fn,
        round(fx, 3),
        round(fy, 3),
    )
    cache = getattr(owner, "_glass_edge_cache", None)
    if cache is None:
        cache = {}
        owner._glass_edge_cache = cache  # noqa: SLF001 - 挂在控件上的小缓存
    hit = cache.get(key)
    if hit is None:
        img = QImage(pw, ph, QImage.Format.Format_ARGB32_Premultiplied)
        img.fill(Qt.GlobalColor.transparent)
        p = QPainter(img)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        # ⚠ 先平移亚像素相位、再缩放：位图里的抗锯齿与"直接画"逐像素一致。
        p.translate(fx, fy)
        p.scale(sx, sy)
        target = QRectF(0, 0, rect.width(), rect.height())
        # 圆角裁剪：与"直接画在 painter 上"那条路径完全一致（棱线外半像素会被裁掉）。
        clip_to_round_rect(p, target, radius)
        _draw_panel_edge_fn(p, target, radius, dark=dark, params=params)
        p.end()
        if len(cache) > 4:  # 尺寸连续变化时别无限涨
            cache.clear()
        cache[key] = hit = img
    # src 用**图像像素**、dst 用逻辑坐标：dst = pw/sx ⇒ 乘上 sx 后正好 1:1，零重采样。
    return hit, QRectF(-fx / sx, -fy / sy, pw / sx, ph / sy)


def draw_panel_edge_stacked(
    painter: QPainter, target: QRectF, radius: float, *, dark: bool, params: GlassParams
) -> None:
    """**旧的八笔边缘堆叠**（已被 `draw_panel_edge` 取代，只留给 A/B 试片对照）。

    保留它的意义是“能复现用户报的那个现象” —— `build/probe_edge_real.py` 拿它当
    “旧”那一行。**不要接线到界面上**。

    ⚠⚠⚠ **单独抽出来的原因**（2026-10-27 用户：“你对于液态玻璃的边缘这种处理让人感觉
      像是多个层叠上去的，处理的不好（界面上很多这种边缘）”）：
      这一段原来是**六组、共八笔**描边摊在 `paint_liquid_glass` 里，而且它们
      **不同色、不同方向**：
        · 镜面高光 2 笔 —— 白（左上 → 右下淡出）
        · 边缘高光 1 笔 —— 白 → **黑**（左上 → 右下）
        · 吸收边   2 笔 —— 黑（左上 → 右下加重）
        · 厚度圈   1 笔 —— 白（**四周均匀**）
        · 极细描边 1 笔 —— 黑（**四周均匀**）
        · 底缘内高光 1 笔 —— 白（**只在下方**）
      更要命的是**笔的 inset 互相只差 0~1px**（0.5 / 0.7 / 0.7 / 2.6 / 2.7），
      在 1.25 倍设备像素下直接混叠成「黑-白-黑-白」的平行细线组 —— 眼睛读到的
      就是“好几个圆角矩形叠在一起”，而不是一块玻璃。
    ✱ 参考实现（inspira-ui `liquid-glass`）的边缘只有**一层**：一圈 inset 阴影
      （四层模糊半径但**同色同向**）+ 背景位移透镜。
      **同色同向的多笔会并成一层；异色异向的多笔才会分层。** 这就是差别所在。
    """
    # 镜面高光（iOS 的“镜面反射透明度”）：左上热线 + 向内衰减的光带。
    draw_specular(painter, target, radius, dark=dark, params=params)

    # 边缘高光：上/左亮 → 下/右淡（玻璃的“厚度”）。
    rim = QLinearGradient(target.topLeft(), target.bottomRight())
    if dark:
        rim.setColorAt(0.0, QColor(255, 255, 255, int(78 * params.rim_scale)))
        rim.setColorAt(0.45, QColor(255, 255, 255, int(26 * params.rim_scale)))
        rim.setColorAt(1.0, QColor(255, 255, 255, int(10 * params.rim_scale)))
    else:
        rim.setColorAt(0.0, QColor(255, 255, 255, int(240 * params.rim_scale)))
        rim.setColorAt(0.45, QColor(255, 255, 255, int(130 * params.rim_scale)))
        rim.setColorAt(1.0, QColor(0, 0, 0, int(16 * params.rim_scale)))
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.setPen(QPen(QBrush(rim), 1.4))
    painter.drawRoundedRect(target.adjusted(0.7, 0.7, -0.7, -0.7), radius, radius)

    # 内侧暗边（吸收边）：跟“亮边”成对存在，白底上玻璃才立得起来。
    draw_edge_dark(painter, target, radius, dark=dark, params=params)

    # 玻璃厚度圈（F 档，用户 2026-10-27 圈定）：紧贴内侧的极淡亮线，
    # 与上面的吸收边成对 —— 两条线夹出的那条带就是“玻璃的厚度”。
    draw_thickness_ring(painter, target, radius, dark=dark, params=params)

    # 极细描边：跟背景色几乎一样时，卡片靠这条线才看得出是“一块卡片”
    # （实测：卡片 254 vs 窗口底 247、两卡之间又都是浅色 → 不给描边时两张卡片会糊成一整块）。
    hair = QColor(255, 255, 255, 26) if dark else QColor(0, 0, 0, 30)
    painter.setPen(QPen(hair, 1.0))
    painter.drawRoundedRect(target.adjusted(0.5, 0.5, -0.5, -0.5), radius, radius)

    # 下缘内高光：只贴下缘那一小条，表示玻璃的“厚度”。
    # ✱ 原来这里是**整卡高度**的底部内阴影，实测把卡片下缘压得比窗口底还暗
    #   （量到 241 vs 247）—— 看起来就像“卡上又叠了一条”且**只在底部**（用户反馈过）。
    #   卡片要浮在背景**之上**，所以下缘只能变亮不能变暗。
    inner_band = min(30.0, target.height() * 0.07)
    inner = QLinearGradient(0.0, target.bottom() - inner_band, 0.0, target.bottom())
    inner.setColorAt(0.0, QColor(255, 255, 255, 0))
    inner.setColorAt(1.0, QColor(255, 255, 255, 22 if dark else 34))
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QBrush(inner))
    painter.drawRoundedRect(target, radius, radius)


def paint_window_background(painter: QPainter, rect: QRect, backdrop: QImage) -> None:
    """用 `CompositionMode_Source` 铺窗口底：覆盖而不是混合，alpha 不会越积越高。

    这一条是“不重影”的关键：逐像素透明窗口重绘时 Qt 不擦底，若用默认的 SourceOver
    混合，同一块区域每重绘一次都会再叠一遍 alpha（文字抗锯齿边缘越叠越重）。

    ⚠⚠ **必须开 `SmoothPixmapTransform`**（2026-10-27 用户报的“马赛克”真因）：
      `backdrop` 是**逻辑分辨率**（如 1560×980）建的，而屏幕是 **1.25 倍设备像素**
      （1950×1225）⇒ 这一笔必然是**放大**。Qt 的 `SmoothPixmapTransform` **默认是关的**，
      关着就是**最近邻放大** → 整块背景（壁纸/色斑）被放大成 1~2px 的不规则像素块
      = 一眼看到的马赛克。而它在**所有玻璃之下、铺满整窗**，所以：
        · 改折射/模糊怎么都没用（那些都在它上面）；
        · 把壁纸源图变得更平滑时，只会让这些块“变糊” —— 用户原话：
          “只是图片变不清晰导致马赛克也变糊了而已”（完全正确）。
      ✱ 玻璃面板自己那一层一直是开的（`paint_liquid_glass` 里设了），
        所以背景比玻璃更“块”—— 这个不对称本身就是线索。

    ⚠⚠ **用完必须还原合成模式**（用户在试片里踩到）：`Source` 模式不是“混合”而是
      “覆盖”，此后**任何 α=0 的绘制都会变成擦除**（清成透明）。
      `draw_panel_edge` 的底缘内高光用的就是 α=0 → α=34 的渐变刷子，
      在 Source 模式下一整块面板会被它“擦黑”。
      真机上每个控件都有自己的 `paintEvent`（新 painter，状态是新的）所以看不出问题 ——
      但只要在同一个 painter 上连着铺完背景再画玻璃（试片、截图、离屏渲染）就会中招。
    """
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
    painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
    painter.drawImage(QPointF(0.0, 0.0), backdrop)
    painter.restore()


def glass_enabled() -> bool:
    """当前是否真的开了玻璃（拿不到模糊背景时是假 —— 那就走不透明回退）。"""
    return _current_glass


def window_backdrop(widget: QWidget) -> QImage | None:
    """取 widget 所在窗口的环境背景（窗口/对话框自己提供 `backdrop_image()`）。"""
    getter = getattr(widget.window(), "backdrop_image", None)
    return getter() if callable(getter) else None


def widget_backdrop_origin(widget: QWidget) -> QPoint:
    """widget 左上角在**它所在窗口的背景图**里的坐标。

    ⚠ 大多数窗口的背景图就是客户区（原点偏移 0）—— 但**独立顶层弹窗**
      （对话框 / 消息框）用的是"抓屏快照外扩一圈"的图（见 `_GlassPopupBase`）：
      那张图的 (0,0) 落在窗口的 (-SNAPSHOT_MARGIN,-SNAPSHOT_MARGIN)。
      偏移必须由窗口自己报（`backdrop_origin()`），**不能在调用点写死**，
      否则弹窗里每个控件的玻璃都会错位一整圈（背景贴到别处）。
    """
    win = widget.window()
    getter = getattr(win, "backdrop_origin", None)
    offset = getter() if callable(getter) else None
    origin = widget.mapTo(win, QPoint(0, 0))
    return origin + offset if isinstance(offset, QPoint) else origin


def clip_to_round_rect(painter: QPainter, rect: QRectF, radius: float) -> None:
    path = QPainterPath()
    path.addRoundedRect(rect, radius, radius)
    painter.setClipPath(path)


def _expand_to(img: QImage, got: QRect, want: QRect) -> QImage:
    """把 `img`（= backdrop 的 got 区域）贴到 want 大小的画布上，缺的边用最外一列/行拉平。

    卡片贴着窗口边时，"框外"的采样数据是没有的 —— 用边缘像素拉伸最自然，
    也不会在玻璃边缘留一条透明缝。
    """
    out = QImage(want.size(), QImage.Format.Format_ARGB32_Premultiplied)
    out.fill(Qt.GlobalColor.transparent)
    ox, oy = got.left() - want.left(), got.top() - want.top()
    img_w, img_h = img.width(), img.height()
    painter = QPainter(out)
    painter.drawImage(QPoint(ox, oy), img)
    # ⚠⚠ 四条拉伸带要**跑满整条边**（含四个角），不能只盖 `img` 那一段 ——
    #   旧写法留下的**角上缺口是透明的**（alpha=0、RGB=0），而折射/模糊只取 RGB
    #   ⇒ 那些缺口会变成**不透明黑**（用户 2026-10-14 报的"左上角不明黑影"就是它：
    #   弹窗在 showEvent 之后又被 Qt 居中挪了一次，最终位置落在快照之外，
    #   于是左上角整块成了缺口）。实测单测：`build/p131_crop_unit.py`
    #   旧实现"右下溢出"留 196 个半透明采样点、"左上溢出"留 64 个。
    if ox > 0:
        painter.drawImage(
            QRect(0, 0, ox, want.height()), img, QRect(0, 0, 1, img_h)
        )
    if oy > 0:
        painter.drawImage(
            QRect(0, 0, want.width(), oy), img, QRect(0, 0, img_w, 1)
        )
    right_gap = want.width() - (ox + img_w)
    if right_gap > 0:
        painter.drawImage(
            QRect(ox + img_w, 0, right_gap, want.height()), img, QRect(img_w - 1, 0, 1, img_h)
        )
    bottom_gap = want.height() - (oy + img_h)
    if bottom_gap > 0:
        painter.drawImage(
            QRect(0, oy + img_h, want.width(), bottom_gap), img, QRect(0, img_h - 1, img_w, 1)
        )
    painter.end()
    return out


def paint_liquid_glass(
    painter: QPainter,
    rect: QRect,
    *,
    dark: bool,
    radius: float,
    backdrop: QImage | None = None,
    origin: QPoint | None = None,
    band: int | None = None,
    strength: float | None = None,
    tint_alpha: int | None = None,
    tint_color: QColor | None = None,
    owner: QWidget | None = None,
    params: GlassParams | None = None,
) -> None:
    """在 rect 上画一块液态玻璃：背景采样 → 模糊 → **边缘折射** → 薄纱 → **镜面高光**
    → 边缘高光 → 描边 → 内侧暗边 → 下缘内高光。

    `backdrop` 是窗口 / 对话框自己那张环境背景（`build_backdrop`），
    `origin` 是 rect 在 backdrop 坐标系里的左上角。拿不到 backdrop（组件不在
    自绘玻璃窗口里）时就退化成一层纯玻璃薄纱，不会画出脏底。

    `params` = 光学参数档位（见 `GlassParams`）；`band`/`strength`/`tint_alpha` 是
    单次调用的临时覆盖（试片用）。`owner` 只用于挂折射位图缓存。
    """
    p = params if params is not None else TIER_DEFAULT
    target = QRectF(rect)
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
    clip_to_round_rect(painter, target, radius)

    if backdrop is not None and origin is not None:
        # ⚠ 档位 6 的 ring=4（位移网格 4px）：Python 循环每张卡片上千次 blit，
        #   必须走位图缓存，否则重绘会明显卡（实测数据见 build/probe_perf.py）。
        cache_owner = owner
        patch = (
            refracted_patch(cache_owner, rect, p, backdrop, origin, radius)
            if cache_owner is not None and band is None and strength is None
            else None
        )
        if patch is not None:
            painter.drawImage(rect.topLeft(), patch)
        else:
            band_c, strength_c, bulge_c, rim_bias_c = _refraction_geometry(
                rect.width(), rect.height(), p
            )
            if band is not None:
                band_c = int(band)
            if strength is not None:
                strength_c = float(strength)
            want = QRect(
                origin.x() - band_c,
                origin.y() - band_c,
                rect.width() + 2 * band_c,
                rect.height() + 2 * band_c,
            )
            got = want.intersected(backdrop.rect())
            live = backdrop.copy(got)
            if live.isNull():
                # 面板**整块落在窗口之外**（弹出菜单可以弹到窗口外）：没有可采样的
                # 风景，`_expand_to` 拿到空图会算出负宽/负高 —— 直接退化成纯薄纱。
                live = None
            elif got != want:
                # 贴边（窗口边上的卡片）：用最外一列/行像素把缺的部分拉平。
                live = _expand_to(live, got, want)
            if live is not None:
                if p.blur > 1:
                    live = blur_image(live, p.blur)
                draw_refracted(
                    painter,
                    rect,
                    live,
                    band=band_c,
                    strength=strength_c,
                    tile=p.ring,
                    bulge=bulge_c,
                    rim_bias=rim_bias_c,
                    chroma=p.chroma,
                    radius=radius,
                )

    # 薄纱：让文字有对比度，同时保留玻璃的透光感。
    # ✱ 两个数都是拿可读性自查（build/probe_contrast.py）量出来的，别随手加大 ——
    #   太大就没玻璃感（看着像白板，用户反馈过），太小文字对比度不够。
    #
    # ---- P2：材质响应身下的内容（背景亮度 → 薄纱）----
    # 参考 shuding/liquid-glass 的 `overLight`（按背景明暗翻转玻璃内部渐变），
    # 这里做了一个刻意收敛的版本：**只调薄纱一个量**，而且只 ±6%。
    #   为什么只调薄纱：它是可读性的主杠杆（对比度门禁全靠它）。
    #   背景亮 → 略加强：亮处不叠薄纱的话文字会“糊白”、对比度会掉；
    #   背景暗 → 略减弱：暗处本来就够对比度，减一点更透、更像玻璃。
    # ⚠⚠ 不要去调**边缘层**：`edge_overlay` 是整块位图缓存的，它的缓存键里
    #   根本没有背景内容（边缘层与背景无关是那个缓存成立的前提）。
    #   要把亮度接进边缘层，得把亮度加进缓存键 —— 换壁纸就会全量失效，代价太大。
    light = getattr(owner, "_glass_light", None)
    vgain = 1.0 if light is None else 1.0 + _LIGHT_VEIL_GAIN * (float(light) - 0.5)
    if dark:
        if tint_color is not None:
            c = QColor(tint_color)
            a = p.veil_dark[3] if tint_alpha is None else tint_alpha
            c.setAlpha(max(0, min(255, int(round(a * vgain)))))
            painter.fillRect(target, c)
        else:
            c = QColor(*p.veil_dark)
            c.setAlpha(max(0, min(255, int(round(p.veil_dark[3] * vgain)))))
            painter.fillRect(target, c)
    elif tint_color is not None:
        c = QColor(tint_color)
        a = p.veil if tint_alpha is None else tint_alpha
        c.setAlpha(max(0, min(255, int(round(a * vgain)))))
        painter.fillRect(target, c)
    else:
        a = p.veil if tint_alpha is None else tint_alpha
        painter.fillRect(
            target, QColor(255, 255, 255, max(0, min(255, int(round(a * vgain)))))
        )

    # 边缘：羽化软体积层 + 棱线 + 内侧阴影。
    # 走位图缓存（见 `edge_overlay`）：边缘层与背景内容无关 ⇒ 可以整块缓存，
    # 命中时一帧只剩一次 drawImage（比"每帧画 6 条羽化环"快 6 倍以上）。
    cached = edge_overlay(painter, owner, rect, radius, p, dark=dark)
    if cached is not None:
        img, dst = cached
        painter.drawImage(dst, img, QRectF(0.0, 0.0, img.width(), img.height()))
    else:
        _draw_panel_edge_fn(painter, target, radius, dark=dark, params=p)
    painter.restore()


def dwm_backdrop_ok() -> bool:
    """身后是否**确认**有 DWM 的模糊材质（Acrylic / Mica）在画。

    ⚠ 它不是“能不能画玻璃” —— 自绘玻璃与 DWM 无关。它只决定窗口底该多不透明。
    """
    return _dwm_backdrop


def _log_backdrop(reason: str) -> None:
    """把“玻璃背景走哪条路、为什么”写进日志。

    ⚠⚠ 这一行是本轮（用户 2026-10-12）能定位问题的**唯一**手段：现象发生在
      用户机器上，而我们这边（offscreen / 不同的系统设置）复现不出来。
    """
    log = logging.getLogger("acb.ui.widgets")
    if _dwm_backdrop:
        log.info(T("玻璃背景：DWM 模糊材质已生效 —— %s"), reason)
    else:
        log.info(
            T(
                "玻璃背景：DWM 模糊材质不可用 —— %s；窗口底改为自绘不透明背景"
                "（液态玻璃由自绘层提供，不依赖 DWM）"
            ),
            reason,
        )


def enable_window_backdrop(window) -> bool:
    """尽力给窗口上一层 DWM 模糊背景材质（Mica / Acrylic），并**确认它真的生效**。

    返回 True = 身后确实有模糊材质可看（窗口切逐像素透明、窗口底留透光用）；
    返回 False ≠ “不能开玻璃”：自绘玻璃不依赖 DWM，只是风景要自己画全
    （见 `build_backdrop` / `_window_surface_alpha`）。

    ⚠⚠ 2026-10-12 重写。旧版有三个毛病，合起来就是用户报的
      “DWM 未生效，导致浅色模式下液态效果不明显”：
        ① **从不检查返回值**：`DwmSetWindowAttribute` 失败也返回 True，
           于是我们一边把窗口切成逐像素透明、一边以为身后有模糊材质 ——
           实际身后是**没模糊过的桌面**，浅色主题那层 46% 近白薄纱盖上去
           就是一块发白的平板（＝“液态效果不明显”）。
        ② **只试了属性 38**：那是 Win11 **22H2（22621）**才有的；21H2（22000~22620）
           只有那两个未公开的老属性（1029 / 17）。而旧版的门槛只卡到 22000。
        ③ **没看系统的「透明效果」开关，也没管远程会话**：这两种情况下
           Windows 一律不画材质，属性设了也白设。
      ✱ 现在它不再决定“开不开玻璃”，只决定“窗口底多不透明”（两件事解耦）。

    ✱ `ACB_BACKDROP=self|dwm` 可强制走哪一条（诊断 / 在真机上 A/B 用）。
    """
    global _dwm_backdrop
    _dwm_backdrop = False
    forced = (os.environ.get("ACB_BACKDROP") or "").strip().lower()
    if forced == "self":
        _log_backdrop(T("被 ACB_BACKDROP=self 强制为自绘背景"))
        return False
    if forced == "dwm":
        # 诊断用：**假装**材质可用 —— 光把窗口切成逐像素透明、不设材质，
        # 正是旧版在用户机器上的实际状态，用来复现“没材质却按有材质画”的症状。
        _dwm_backdrop = True
        window.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        _log_backdrop(T("被 ACB_BACKDROP=dwm 强制假定材质可用（诊断用）"))
        return True
    try:
        import ctypes

        from PyQt6.QtWidgets import QApplication

        # offscreen / minimal 平台下 winId() 是假句柄，喂给 DWM 会 0xC0000005。
        if QApplication.instance() is None or QApplication.platformName() != "windows":
            _log_backdrop(T("offscreen / minimal 平台（没有真实窗口句柄）"))
            return False
        build = int(sys.getwindowsversion().build or 0)
        if build < 22000:
            _log_backdrop(TF("Windows 内部版本 {0} < 22000（没有 Mica/Acrylic）", build))
            return False
        # ⚠⚠ **不要拿「透明效果」开关 / 远程会话当硬门槛**：
        #   实测（`tools/dwm_diag.py` + `build/probe_dwm_order.py`，截屏 A/B 判据）
        #   在本机「透明效果 = 0（关）」的情况下，属性 38 = 3 **照样真的在画**
        #   （显示/隐藏差异 48.5 灰阶）。我第一版把它当门槛，结果把本来能用的
        #   材质关掉了，且日志里会写一句错的原因。
        #   ⇒ 只信“设得上 + 读回”：那是真正的判据。开关状态只在诊断工具里报告。

        dwmapi = ctypes.WinDLL("dwmapi")
        hwnd = int(window.winId())

        class _Margins(ctypes.Structure):
            _fields_ = [
                ("left", ctypes.c_int),
                ("right", ctypes.c_int),
                ("top", ctypes.c_int),
                ("bottom", ctypes.c_int),
            ]

        def _set(attr: int, value: int) -> int:
            v = ctypes.c_int(int(value))
            return int(
                dwmapi.DwmSetWindowAttribute(
                    ctypes.c_void_p(hwnd),
                    ctypes.c_uint(attr),
                    ctypes.byref(v),
                    ctypes.sizeof(v),
                )
            )

        def _get(attr: int) -> int | None:
            v = ctypes.c_int(-1)
            hr = int(
                dwmapi.DwmGetWindowAttribute(
                    ctypes.c_void_p(hwnd),
                    ctypes.c_uint(attr),
                    ctypes.byref(v),
                    ctypes.sizeof(v),
                )
            )
            return int(v.value) if hr == 0 else None

        # 候选材质，越新越优先：
        #   38 = DWMWA_SYSTEMBACKDROP_TYPE：3 = Acrylic（模糊更强，更像玻璃）、2 = Mica；
        #   1029 = DWMWA_MICA_EFFECT（未公开，Win11 21H2 用）；
        #   17   = DWMWA_USE_HOSTBACKDROPBRUSH（未公开，旧式 Acrylic，需配合边框延伸）。
        candidates: list[tuple[int, int, str]] = []
        if build >= 22621:
            candidates.append((38, 3, T("Acrylic（属性 38 = 3）")))
            candidates.append((38, 2, T("Mica（属性 38 = 2）")))
        candidates.append((1029, 1, T("Mica（未公开属性 1029）")))
        candidates.append((17, 1, T("旧式 Acrylic（未公开属性 17）")))

        failures: list[str] = []
        for attr, value, name in candidates:
            hr = _set(attr, value)
            # ⚠⚠ **必须读回确认**：文档都说“HRESULT = 0 就是设上了”，但实测在
            #   不支持的系统上它也可能返回 0。读回才是证据。
            back = _get(attr)
            if hr == 0 and (back is None or back == value):
                _dwm_backdrop = True
                # **把材质铺到标题栏**：不自绘标题栏（C2）的前提下，唯一的办法是让
                # DWM 把整个窗口（含非客户区）都当成 frame，材质就盖住标题栏了 ——
                # 否则标题栏是系统实色、客户区是玻璃，两者看着“格格不入”（用户反馈）。
                dwmapi.DwmExtendFrameIntoClientArea(
                    ctypes.c_void_p(hwnd), ctypes.byref(_Margins(-1, -1, -1, -1))
                )
                window.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
                _log_backdrop(TF("{0}（读回 {1}）", name, "n/a" if back is None else back))
                return True
            failures.append(f"{name}: HRESULT={hr} / 读回={back}")
        _log_backdrop(TF("候选材质全部失败：{0}", "；".join(failures)))
        return False
    except Exception as exc:
        _log_backdrop(TF("调 DWM 时抛异常：{0}", exc))
        return False


def fluent_qss(dark: bool, glass: bool = False) -> str:
    """生成 Fluent / 玻璃风格样式表。dark=True 为深色模式。

    glass=True：窗口底由 `MainWindow.paintEvent` 画成半透明玻璃（DWM 模糊背景透上来），
    卡片 / 输入框 / 按钮 / 表格都改成带 alpha 的“玻璃层” + 1px 边缘高光。
    弹窗（QMenu / QToolTip）与对话框**仍是独立的原生窗口**，没有模糊背景，
    所以它们用不透明的近似色（`menu_bg` / `dialog_bg`）—— 给它们 alpha 会露出脏底。
    """
    if dark:
        base = "#202020"
        card = "rgba(255, 255, 255, 28)" if glass else "#2B2B2B"
        text = TEXT_ON_DARK
        subtext = TEXT_SECONDARY_DARK
        border = "rgba(255, 255, 255, 34)" if glass else "#3D3D3D"
        border_subtle = "rgba(255, 255, 255, 20)" if glass else "#333333"
        border_strong = "rgba(255, 255, 255, 58)" if glass else "#4D4D4D"
        input_bg = "rgba(255, 255, 255, 16)" if glass else "#2B2B2B"
        hover = "rgba(255, 255, 255, 30)" if glass else "#2F2F2F"
        pressed = "rgba(255, 255, 255, 18)" if glass else "#333333"
        subtle = "rgba(255, 255, 255, 24)" if glass else "#2A2A2A"
        rim = "rgba(255, 255, 255, 40)"          # 玻璃边缘高光
        table_grid = "rgba(255, 255, 255, 18)" if glass else "#333333"
        selection_bg = "rgba(96, 205, 255, 46)" if glass else "#0F2E45"
        scroll_bg = "transparent"
        scroll_handle = "#5A5A5A"
        disabled_fg = TEXT_DISABLED_DARK
        disabled_bg = "rgba(255, 255, 255, 14)" if glass else "#2A2A2A"
        focus_bg = "rgba(255, 255, 255, 28)" if glass else "#2E2E2E"
        seg_checked_bg = "rgba(255, 255, 255, 40)" if glass else "#3D3D3D"
        menu_bg = "#2B2B2D"                      # 弹窗：不透明（独立窗口，没模糊背景）
        dialog_bg = "#202020"
        accent = ACCENT_DARK
        accent_hover = ACCENT_DARK_HOVER
        accent_pressed = ACCENT_DARK_PRESSED
        on_accent = ON_ACCENT_DARK
        # ⚠ 着色玻璃按钮上的文字色跟**它的底**走（不是跟设计令牌）：
        #   玻璃模式的底 = `GLASS_BLUE`（#4E7CA1，中亮度）⇒ 深色主题下白字 5.5:1 ✓；
        #   无玻璃回退的底 = `ACCENT_DARK`（#60CDFF，亮青）⇒ 黑字。
        on_primary = GLASS_BLUE_ON_DARK if glass else on_accent
        danger = "#FF99A4"        # 危险动作按钮（清空 / 移除）的文字与描边
        danger_hover = "#3A262A"  # 危险按钮悬停底色（暗红雾）
        danger_fill = "rgba(255, 120, 130, 0.10)"
        danger_rim = "rgba(255, 120, 130, 0.42)"
        veil = "rgba(255, 255, 255, 0.08)"
        veil_strong = "rgba(255, 255, 255, 0.13)"
        # 弹出菜单：玻璃与投影由 `GlassMenu` 自绘，QSS 只留透明 + 一圈留白。
        menu_fill = "transparent"
        menu_rim = "none"
        # ⚠ 选中态在深色下必须**压暗**，不能提亮：菜单文字是白字，把底提亮
        #   （曾经用 rgba(255,255,255,0.13)）实测对比度只有 6.2（阈值 7）。
        menu_item_sel = "rgba(0, 0, 0, 0.20)"
        menu_sep = "rgba(255, 255, 255, 0.14)"
    else:
        base = "#F7F7F7"
        card = "rgba(255, 255, 255, 206)" if glass else "#FFFFFF"
        text = TEXT_ON_LIGHT
        subtext = TEXT_SECONDARY_LIGHT
        border = "rgba(0, 0, 0, 28)" if glass else "#E0E0E0"
        border_subtle = "rgba(0, 0, 0, 18)" if glass else "#EDEDED"
        border_strong = "rgba(0, 0, 0, 52)" if glass else "#C8C8C8"
        input_bg = "rgba(255, 255, 255, 172)" if glass else "#FFFFFF"
        hover = "rgba(255, 255, 255, 224)" if glass else "#F5F5F5"
        pressed = "rgba(0, 0, 0, 24)" if glass else "#EBEBEB"
        subtle = "rgba(0, 0, 0, 26)" if glass else "#F5F5F5"
        rim = "rgba(255, 255, 255, 220)"
        table_grid = "rgba(0, 0, 0, 16)" if glass else "#EDEDED"
        selection_bg = "rgba(0, 95, 184, 42)" if glass else "#EBF3FB"
        scroll_bg = "transparent"
        scroll_handle = "#C4C4C4"
        disabled_fg = TEXT_DISABLED_LIGHT
        disabled_bg = "rgba(255, 255, 255, 34)" if glass else "#FAFAFA"
        focus_bg = "rgba(255, 255, 255, 215)" if glass else "#FDFEFF"
        seg_checked_bg = "rgba(255, 255, 255, 214)" if glass else "#FFFFFF"
        menu_bg = "#FCFCFC"
        dialog_bg = "#F7F7F7"
        accent = ACCENT
        accent_hover = ACCENT_HOVER
        accent_pressed = ACCENT_PRESSED
        on_accent = ON_ACCENT_LIGHT
        # ⚠ 同理（浅色）：玻璃模式的底 = #4E7CA1 ⇒ 白字只有 **4.5:1（无余量）**，
        #   必须换深字（实测実渲笔画 5.8:1 ✓）；无玻璃回退的底 = #005FB8 ⇒ 白字。
        on_primary = GLASS_BLUE_ON_LIGHT if glass else on_accent
        danger = "#C42B1C"
        danger_hover = "#FBEAE8"
        danger_fill = "rgba(196, 43, 28, 0.08)" if glass else "transparent"
        danger_rim = "rgba(196, 43, 28, 0.38)" if glass else danger
        veil = "rgba(0, 0, 0, 0.06)"
        veil_strong = "rgba(0, 0, 0, 0.10)"
        menu_fill = "transparent"
        menu_rim = "none"
        menu_item_sel = "rgba(0, 0, 0, 0.075)"
        menu_sep = "rgba(0, 0, 0, 0.10)"

    # 玻璃材质：QSS 拿不到“身后那块背景”（那是卡片自己画的），所以控件层面用
    # **极轻的纵向渐变 + 白色描边**模拟薄玻璃：上亮下暗 = 玻璃的厚度感。
    if glass and not dark:
        # 浅色玻璃层：**更透**的纵向渐变（上亮下淡）+ 亮边缘。之前太白太实，
        # 看上去就是白板按钮、根本没有玻璃感（用户反馈）。
        input_fill = ("qlineargradient(x1:0, y1:0, x2:0, y2:1, "
                      "stop:0 rgba(255,255,255,0.46), stop:1 rgba(255,255,255,0.24))")
        btn_fill = ("qlineargradient(x1:0, y1:0, x2:0, y2:1, "
                    "stop:0 rgba(255,255,255,0.95), stop:1 rgba(255,255,255,0.72))")
        btn_hover = ("qlineargradient(x1:0, y1:0, x2:0, y2:1, "
                     "stop:0 rgba(255,255,255,1.0), stop:1 rgba(255,255,255,0.88))")
        btn_press = "rgba(215,222,234,0.45)"
        table_fill = "rgba(255,255,255,0.08)"
        track_fill = "rgba(120,132,152,0.24)"
        # 状态栏自己的玻璃板：窗口底是最透的一层（alpha 145），文字直接坐上去会在
        # 深色壁纸下不可读（实测 4.5/2.5，阈值 7/4.5）。参考里的做法是
        # “**任何文字都坐在一块玻璃板 / 卡片上**”。
        status_fill = "rgba(255, 255, 255, 0.78)"
        seg_fill = "rgba(120, 140, 170, 0.18)"
        seg_pill = ("qlineargradient(x1:0, y1:0, x2:0, y2:1, "
                    "stop:0 rgba(255,255,255,0.92), stop:1 rgba(255,255,255,0.66))")
        popup_fill = ("qlineargradient(x1:0, y1:0, x2:0, y2:1, "
                      "stop:0 #FDFDFE, stop:1 #F4F5F9)")
        popup_rim = "rgba(255, 255, 255, 0.92)"
        rim_soft = "rgba(255,255,255,0.85)"
        primary_fill = ("qlineargradient(x1:0, y1:0, x2:0, y2:1, "
                        f"stop:0 {ACCENT_HOVER}, stop:1 {ACCENT})")
        primary_rim = "rgba(255,255,255,0.50)"
        table_header_fill = "rgba(255, 255, 255, 0.30)"   # 浅色表头：白字→白底加重才对
    elif glass:
        input_fill = ("qlineargradient(x1:0, y1:0, x2:0, y2:1, "
                      "stop:0 rgba(0,0,0,0.22), stop:1 rgba(0,0,0,0.10))")
        btn_fill = ("qlineargradient(x1:0, y1:0, x2:0, y2:1, "
                    "stop:0 rgba(255,255,255,0.30), stop:1 rgba(255,255,255,0.16))")
        btn_hover = ("qlineargradient(x1:0, y1:0, x2:0, y2:1, "
                     "stop:0 rgba(255,255,255,0.42), stop:1 rgba(255,255,255,0.26))")
        btn_press = "rgba(255,255,255,0.10)"
        # ⚠⚠ 表头底（2026-10-12）：窗口底加透后，深色下表头“渲染笔画”对比度
        #   卡在 6.9:1（门限 7）。深色下文字是**白字** ⇒ 底要**压暗**才对
        #   （我用白色加重试过：0.05→0.16 反而 6.9→4.0，方向反了）。
        table_fill = "rgba(255,255,255,0.05)"
        table_header_fill = "rgba(0, 0, 0, 0.20)"
        track_fill = "rgba(255,255,255,0.18)"
        # 状态栏自己的玻璃板：⚠ 窗口底是最透的一层（alpha 145），文字直接坐上去会在
        # 深色壁纸下不可读（实测黑壁纸 4.5/2.5 —— 阈值 7/4.5）。参考里的做法是
        # “**任何文字都坐在一块玻璃板 / 卡片上**”，所以状态栏也得有自己的一块。
        status_fill = "rgba(30, 30, 34, 0.74)"
        seg_fill = "rgba(255,255,255,0.09)"
        seg_pill = ("qlineargradient(x1:0, y1:0, x2:0, y2:1, "
                    "stop:0 rgba(255,255,255,0.30), stop:1 rgba(255,255,255,0.16))")
        popup_fill = ("qlineargradient(x1:0, y1:0, x2:0, y2:1, "
                      "stop:0 #303033, stop:1 #262629)")
        popup_rim = "rgba(255, 255, 255, 0.18)"
        rim_soft = "rgba(255,255,255,0.24)"
        primary_fill = ("qlineargradient(x1:0, y1:0, x2:0, y2:1, "
                        f"stop:0 {ACCENT_DARK_HOVER}, stop:1 {ACCENT_DARK})")
        primary_rim = "rgba(255,255,255,0.34)"
    else:
        input_fill = input_bg
        btn_fill = card
        btn_hover = hover
        btn_press = pressed
        table_fill = input_bg
        track_fill = subtle
        status_fill = "transparent"   # 非玻璃回退：底色本来就不透明，不需要额外板
        seg_fill = subtle
        # ⚠ 已死：`seg_pill` / `seg_checked_bg` 现在**没有任何地方插值**（grep `{seg_pill}` = 0 处）。
        #   选中 pill 由 `_SegPill.paintEvent` 自绘（用户 2026-10-27 要“真的滑过去” +
        #   2026-10-13 改成蓝色液态玻璃）。留着只为少一次改动风险，**别拿它当取色来源**。
        seg_pill = seg_checked_bg
        popup_fill = menu_bg
        popup_rim = border
        rim_soft = border
        primary_fill = accent
        primary_rim = accent
        table_header_fill = table_fill
        # 非玻璃回退：菜单没有自绘层，只能用**不透明**的圆角盒（独立窗口没模糊背景）。
        menu_fill = menu_bg
        menu_rim = f"1px solid {border}"
        menu_item_sel = veil
        menu_sep = border_subtle

    return f"""
QWidget {{
    font-family: "Segoe UI Variable", "Segoe UI", system-ui, sans-serif;
    font-size: 13px;
    color: {text};
}}
/* 窗口底由 `MainWindow.paintEvent` 用 CompositionMode_Source 画（玻璃薄纱 / 纯色回退）：
   中央区、菜单带、状态栏都透明，让那一层底透上来（也避免每块各自画一层出现深浅缝）。 */
#appRoot {{
    background-color: transparent;
}}
QStatusBar {{
    background-color: {status_fill};
}}
QFrame#card {{
    /* 卡片自己画液态玻璃（widgets.Card.paintEvent）：QSS 只给圆角 / 透明。 */
    background-color: transparent;
    border: 0;
    border-radius: 14px;
}}
QLabel {{
    /* 左右各留一点呼吸位：CJK 字形墨迹顶到笔起点，贴着控件边界时
       最左那一列会被抗锯齿压成 2 个像素，看起来像被切掉（用户反馈过）。
       数值与 widgets.LABEL_TEXT_PADDING 保持一致。 */
    padding-left: 2px;
    padding-right: 2px;
}}
QLabel#cardTitle {{
    font-size: 15px;
    font-weight: 600;
    color: {text};
}}
QLabel#hintLabel {{
    color: {subtext};
}}
QLabel#envLabel {{
    color: {subtext};
    font-size: 12px;
}}
/* --- 菜单带（UI_DESIGN.md §4.2；方案 C1）---------------------------------
   应用名与版本号已在**原生标题栏**上，这里只放菜单（同一个事实不出现两次）。
   底色 = 窗口底色、**不画分隔线**：菜单带与下面的内容应当是一整块面，
   加一条线反而像两条割开的横带（用户反馈“与菜单栏割裂”）。 */
QWidget#menuStrip {{
    background-color: {base if not glass else 'transparent'};
    border: 0;
}}
QLineEdit, QPlainTextEdit, QTextEdit, QComboBox, QSpinBox, QDoubleSpinBox {{
    background-color: {input_fill};
    color: {text};
    border: 1px solid {rim_soft};
    border-radius: 8px;
    padding: 6px 8px;
    selection-background-color: {accent};
    selection-color: {on_accent};
}}
QLineEdit:hover, QPlainTextEdit:hover, QTextEdit:hover, QComboBox:hover, QSpinBox:hover, QDoubleSpinBox:hover {{
    border-color: {border_strong};
}}
QLineEdit:focus, QPlainTextEdit:focus, QTextEdit:focus, QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus {{
    border: 1px solid {accent};
    background-color: {focus_bg};
}}
QComboBox::drop-down {{
    border: 0;
    width: 24px;
    background: transparent;
}}
/* 上下按钮 / 下拉箭头：
   ⚠⚠ **不要在这里写数字框上下按钮的子控件规则**（踩过一次，2026-10-27）。
   只要 QSS 定义了那个子控件，`QStyleSheetStyle` 就接管它的绘制：底色回到基样式的
   **不透明凸起方块**（浅色下就是一块白），而我们的 `GlassStyle` 也拿不到画箭头的机会
   —— 用户看到的就是"并发数调整按钮消失了（只剩一块白 + 一条竖线）"。
   现在改成：几何与箭头全部由 `GlassStyle.subControlRect / drawComplexControl` 自绘。
   ✱ 同理，指示器 / 箭头的子控件规则也一律不写（自检里有一条断言盯着这几类规则名）。 */
QSpinBox {{ }}
QPushButton {{
    background-color: {btn_fill};
    color: {text};
    border: 1px solid {rim_soft};
    border-radius: 8px;
    padding: 6px 12px;
    min-height: 20px;
}}
QPushButton:hover {{ background-color: {btn_hover}; border-color: {rim_soft}; }}
QPushButton:focus {{ border-color: {accent}; }}
QPushButton:pressed {{ background-color: {btn_press}; border-color: {rim_soft}; }}
QPushButton:disabled {{ color: {disabled_fg}; background-color: {disabled_bg}; border-color: {border_subtle}; }}
/* 玻璃按钮（`widgets.GlassButton`）：底色与描边由 self-paint 负责，QSS 只管文字/图标/内边距。
   ⚠ 保留 **1px 透明边框**：边框宽度是控件尺寸的一部分，抽掉就会少 2px
   —— 底栏宽度是实测校准的（见 `text_clip_scan` 与 gui 自检的“质量说明放得下”）。 */
QPushButton[glass="true"] {{
    background-color: transparent;
    border: 1px solid transparent;
}}
/* 玻璃输入类（`GlassInput` / `GlassCombo` / `GlassSpin` / `GlassPlainEdit`）同理：
   底色与描边由 self-paint 负责，QSS 只管文字、占位符、内边距、选中色。
   ⚠ 也是保留 1px 透明边框（尺寸不变）；:hover / :focus 的边框色规则比这条特异，
     所以悬停/聚焦的描边仍然生效。 */
QLineEdit[glass="true"], QComboBox[glass="true"], QSpinBox[glass="true"],
QDoubleSpinBox[glass="true"], QPlainTextEdit[glass="true"], QTextEdit[glass="true"] {{
    background-color: transparent;
    border: 1px solid transparent;
}}
/* 禁用态一律走"变灰"表达（不隐藏、不改布局宽度）。
   必须给 :disabled 显式配色：QSS 里写死的 color 不受调色板禁用组影响，
   少了这几条，控件被 setEnabled(False) 之后颜色一点不变（用户根本看不出来）。 */
QLabel:disabled, QCheckBox:disabled {{ color: {disabled_fg}; }}
QComboBox:disabled, QLineEdit:disabled, QSpinBox:disabled, QDoubleSpinBox:disabled,
QPlainTextEdit:disabled, QTextEdit:disabled {{
    color: {disabled_fg};
    background-color: {disabled_bg};
    border-color: {border};
}}
/* 强调色按钮（开始 / 保存）：底色改成**着色玻璃**，由 `GlassButton.paintEvent` 自绘
   （见 `ACCENT_VEIL_LIGHT` / `ACCENT_TINT`）—— 所以这里必须透明，否则会盖住玻璃。
   边框保留 1px transparent：尺寸/内边距算法不能变（改了会引发布局微调）。 */
QPushButton#primary {{
    background-color: {'transparent' if glass else primary_fill};
    color: {on_primary};
    border: 1px solid {'transparent' if glass else primary_rim};
    font-weight: 600;
}}
QPushButton#primary:hover {{ background-color: {'transparent' if glass else accent_hover}; }}
QPushButton#primary:pressed {{ background-color: {'transparent' if glass else accent_pressed}; }}
/* 禁用：不着色（玻璃回到中性 + 变灰），只留文字。 */
QPushButton#primary:disabled {{ background-color: {'transparent' if glass else disabled_bg}; border-color: {'transparent' if glass else border_subtle}; color: {disabled_fg}; }}
/* 底栏四个运行按钮：英文文案更长（"Only failed" vs "只跑失败"），
   左边还有「输出格式 / 尾缀」和按钮图标要宽度 —— 左右内边距收到 6px
   （按 text_clip_scan 英文扫描实测校准；再宽就把尾缀标签挤到被裁）。
   用属性选择器是为了**不改 objectName** —— btn_start 还带着 #primary 的强调色。 */
QPushButton[runAction="true"] {{ padding: 6px 6px; }}
/* 纯图标按钮（＋）：文字是空串，按图标 + 呼吸位定宽，
   避免继承文字按钮的左右内边距而显得空荡。 */
QPushButton[iconOnly="true"] {{ padding: 6px 9px; min-width: 18px; }}
/* 危险动作（清空 / 移除选中 / 删除）：也是自绘玻璃，只是薄纱换成一层淡红雾
   （`DANGER_VEIL_LIGHT = 30`）—— alpha 不能再高，否则红字压在红底上对比度崩。 */
QPushButton#danger {{ color: {danger}; border: 1px solid {'transparent' if glass else danger_rim}; background-color: {'transparent' if glass else danger_fill}; }}
QPushButton#danger:hover {{ background-color: {'transparent' if glass else danger_hover}; }}
QPushButton#danger:pressed {{ background-color: {'transparent' if glass else danger_fill}; }}
QProgressBar {{
    border: 0;
    border-radius: 3px;
    background-color: {track_fill};
    text-align: center;
    color: {subtext};
}}
QProgressBar::chunk {{
    /* 极轻的纵向渐变（顶 accentHover、底 accent）：有质感但不喧哗。 */
    background-color: qlineargradient(x1:0, y1:0, x2:0, y2:1,
        stop:0 {accent_hover}, stop:1 {accent});
    border-radius: 3px;
}}
QTableWidget, QListWidget {{
    background-color: {table_fill};
    border: 1px solid {rim_soft};
    border-radius: 10px;
    gridline-color: {table_grid};
    selection-background-color: {selection_bg};
    selection-color: {text};
}}
QTableWidget::item {{ padding: 4px 6px; }}
QTableWidget::item:hover {{ background-color: {subtle}; }}
QHeaderView::section {{
    /* ⚠⚠ 表头别用次级灰、也别留透明底（用户 2026-10-27 点名"文件/状态 不太清晰"）：
       旧写法是 `background: transparent` + `color: 次级灰` → 12px 半粗的灰字直接坐在
       卡片玻璃上，深色下实测只有 **5.9:1**（阈值 7）、浅色 7.1:1 也是刚过线。
       表头属于"标题级"文字：给自己一块底 + 用正文色。
       ⚠ 底色**按主题分**（`table_header_fill`）：浅色是深字 → 白底加重；
         深色是白字 → **黑底压暗**（用白底反而把白字洗掉，实测 6.9 → 4.0，方向反了）。 */
    background-color: {table_header_fill};
    color: {text};
    border: 0;
    border-bottom: 1px solid {border};
    padding: 6px;
    font-size: 12px;
    font-weight: 600;
}}
QCheckBox {{ spacing: 8px; color: {text}; }}
/* 分段控件（输出 / 训练模式）：外层浅底容器 + 选中项为白卡片（UI_DESIGN.md §2.2）。
   ⚠⚠ 容器底色与边框**都由 `GlassSegGroup.paintEvent` 自绘**（胶囊，半径 = 半高），
      这里保持 transparent 以免双重绘制。
   ⚠⚠⚠ 这一段曾经整块失效，两次都是注释被写坏（QSS 注释**不能嵌套**、也不能少开头）：
      第一次是注释少了个开头标记，第二次是我在注释正文里写了字面量的注释起止符 ——
      后者会**再开一层注释**，第一个结束符只关掉内层，外层一直开着 →
      **从这里往后的 QSS 全被丢弃**（Qt 不报任何警告），于是条目落回通用
      `QPushButton` 的白底 + 圆角 8（用户报的“胶囊两头不够圆”）。
      gui 自检里已加“注释必须成对”的断言盯这件事。 */
QWidget#segGroup {{
    background-color: transparent;
    border: 0;
}}
QPushButton#seg, QPushButton[segItem="true"] {{
    background-color: transparent;
    /* ✱ 基础态也得是 1px：选中态本来就有 1px 边框，基础态 border:0 的话，
       一选中内容盒就少 2px（而 sizeHint 不变→布局不会重算），“输”字被吃掉就是这个。
       ⚠ 字重与内边距**不要动**：两态同字重 + padding +1 会让整行变宽、
         把相邻控件挤到被裁（实测 `text_clip_scan` 报 4 处）。 */
    border: 1px solid transparent;
    /* 胶囊（= 容器 18 / 滑块半高），三者一致才不会漏圆角 */
    border-radius: 18px;
    padding: 5px 14px;
    color: {subtext};
}}
QPushButton#seg:hover, QPushButton[segItem="true"]:hover {{ background-color: transparent; color: {text}; }}
QPushButton#seg:checked, QPushButton[segItem="true"]:checked {{
    /* ⚠⚠ 选中态**不要**可见边框（2026-10-27 用户：“选中哪个就哪个带框”）：
      QSS 的 `border-radius` 一旦超过高度的一半就会被忽略 → 画出来是个**方角框**。
      选中由容器里那枚 **`_SegPill` 蓝色液态玻璃胶囊**定义，不需要再描边。
      ⚠ 但 1px 宽度必须留着且两态一致（边框宽度是尺寸的一部分，抽掉/变宽会引发布局位移）。 */
    background-color: transparent;
    border: 1px solid transparent;
    color: {text};
}}
QMenuBar {{ background-color: transparent; color: {text}; border: 0; padding: 0; }}
/* 条目左右各 8px、上下 6px，条目 margin 2px（2026-10-27 开始是 13px / 2px，
   用户当时要求加大间距）。
   2026-10-13 收到 8px：**几何硬约束** —— 用户要求“菜单带玻璃与左侧照片卡片同宽同位置”
   （左缘 16 / 右缘 509 / 宽 493 @1280 窗口），菜单行能分到 481px：
   实测菜单自然宽 = `QMenuBar::item` 每条 2×(内边距+margin) + 文字 286 + 42（Qt 固定开销），
   ⇒ 13px/2px = 538（装不下）、11px/2px = 510、10px/2px = 496、9px/2px = 482、**8px/2px = 468**（✓）。
   ⇒ 内边距+margin 每条最多 10px，8+2 是“留足余量（13px）且间距尽量大（4px 间隙）”的解。
   ⚠ 改这两个数之前先看这个约束：`MENU_STRIP_ROW_PAD_H` 与 `_sync_menu_strip_width()`
     的退路判定全靠它；英文菜单宽得多，英文下会自动退回“卡片区整行”（不裁字）。
   ⚠ 底与悬停**都是 transparent**：悬停/按下的玻璃 pill 由 `GlassStyle.drawControl`
     （`CE_MenuBarItem`）自绘，QSS 只要一给不透明背景就会把它盖住。 */
QMenuBar::item {{ background: transparent; padding: 6px 8px; border-radius: 8px; margin: 0 2px; }}
QMenuBar::item:selected {{ background-color: transparent; }}
QMenuBar::item:pressed {{ background-color: transparent; }}
/* 弹出菜单：玻璃面 + 边缘折射 + 边缘高光 + 浮动投影，由 `widgets.GlassMenu` **自绘**
   （菜单是独立顶层弹窗，它得自己把“身后那块环境背景”裁出来 —— 见 `_glass_source`）。
   ⚠ `padding` 必须 == `MENU_SHADOW_PAD`：外圈那一圈是留给投影的透明边，
     条目区被它整体内缩，正好落在自绘的那块玻璃面板上；两者不等条目就会画到玻璃外。 */
QMenu {{
    background-color: {menu_fill};
    color: {text};
    border: {menu_rim};
    border-radius: {MENU_MASK_RADIUS}px;
    padding: {MENU_SHADOW_PAD}px;
}}
QMenu::item {{ padding: 7px 26px 7px 12px; border-radius: 8px; }}
QMenu::item:selected {{ background-color: {menu_item_sel}; }}
QMenu::item:disabled {{ color: {disabled_fg}; }}
QMenu::separator {{ height: 1px; background: {menu_sep}; margin: 6px 4px; }}
/* 下拉框弹出的列表：⚠ 容器是 Qt 的**私有类** `QComboBoxPrivateContainer`，它继承了
   下拉框玻璃组那条 `background-color: transparent` —— 于是容器自己没底、连下面视图
   的底也被带成透明，露出**未擦除的后备缓冲区（纯黑）**。用户 2026-10-11 报的
   “所有下拉菜单全黑 / 都有黑边”就是这个（它跟 QMenu 无关，一直存在，只是没人盯）。
   ⚠ 必须**显式**给底：不能指望调色板继承 —— 弹窗窗口不像主窗口那样逐像素透明合成。 */
QComboBoxPrivateContainer {{ background-color: {menu_bg}; border: 0; }}
QComboBox QAbstractItemView {{ background-color: {menu_bg}; border: 0; outline: 0; }}
QDialog {{ background-color: {dialog_bg}; }}
QScrollBar:vertical {{ background: {scroll_bg}; width: 10px; border: 0; margin: 0; }}
QScrollBar::handle:vertical {{ background: {scroll_handle}; border-radius: 5px; min-height: 28px; }}
QScrollBar::handle:vertical:hover {{ background: {accent}; }}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
QScrollBar:horizontal {{ background: {scroll_bg}; height: 10px; border: 0; margin: 0; }}
QScrollBar::handle:horizontal {{ background: {scroll_handle}; border-radius: 5px; min-width: 28px; }}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {{ width: 0; }}
QToolTip {{
    background-color: {popup_fill};
    color: {text};
    border: 1px solid {popup_rim};
    border-radius: 10px;
    padding: 8px 10px;
}}
"""


def apply_theme(app, dark: bool, glass: bool = False) -> None:
    """把整个应用的样式切成浅色 / 深色（并记录当前主题供语义色使用）。

    glass=True 时卡片 / 控件走玻璃层（见 `fluent_qss`）。
    同时确保两件全局装饰已装好：自绘样式（复选框/箭头）与水滴动效过滤器。
    """
    global _current_dark, _current_glass
    _current_dark = bool(dark)
    _current_glass = bool(glass)
    ensure_glass_style(app)
    ensure_water_drop(app)
    app.setStyleSheet(fluent_qss(dark, glass=glass))


# ------------------------------------------------------------------ 水滴动效
class DropOverlay(QWidget):
    """一枚“水滴”：按钮按下时从指针位置荡开一圈涟漪，播完自己删掉。

    iOS 26 的液态玻璃是“活的”——按下去玻璃像水一样从触点荡开。做成**一个透明
    子控件**而不是 QGraphicsEffect，原因见 `paint_floating_glass` 的注释
    （graphics effect 会把宿主含文字一起渲进离屏位图，在逐像素透明窗口里
    文字会被混合两次 → “文字撕裂”）。

    · `WA_TransparentForMouseEvents`：不吃点击，按钮照常工作；
    · 动画结束 `deleteLater()`：不残留控件（自检用例盯着这一点）。
    """

    def __init__(
        self,
        parent: QWidget,
        origin: QPointF,
        *,
        radius: float = 8.0,
        dark: bool | None = None,
        duration: int = 420,
    ) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setGeometry(parent.rect())
        self._origin = QPointF(origin)
        self._radius = max(2.0, float(radius))
        self._dark = _current_dark if dark is None else bool(dark)
        self._t = 0.0
        # 扩散到最远的角：保证一圈就荡满整块按钮。
        corners = (
            QPointF(0.0, 0.0),
            QPointF(float(self.width()), 0.0),
            QPointF(0.0, float(self.height())),
            QPointF(float(self.width()), float(self.height())),
        )
        self._spread = max(
            ((c.x() - self._origin.x()) ** 2 + (c.y() - self._origin.y()) ** 2) ** 0.5
            for c in corners
        )
        anim = QVariantAnimation(self)
        anim.setStartValue(0.0)
        anim.setEndValue(1.0)
        anim.setDuration(duration)
        anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        anim.valueChanged.connect(self._on_tick)
        anim.finished.connect(self.deleteLater)
        anim.start()
        self._anim = anim

    def restart(self, origin: QPointF) -> None:
        """从新的触点重新荡一圈（连点时复用这一枚，不再新建控件）。

        ⚠ 为何不新建：旧的那枚得先离开控件树才“不堆叠”，而 `setParent(None)`
        会把它变成**游离的顶层窗口** —— 其它代码（自检的几何/裁切扫描）对它
        `mapTo(窗口)` 就会报 `parent must be in parent hierarchy`，还会误判文字被切。
        复用同一枚既没这个问题，也省掉每次点击都建/删控件。
        """
        self._origin = QPointF(origin)
        self._t = 0.0
        self.setGeometry(self.parentWidget().rect())
        corners = (
            QPointF(0.0, 0.0),
            QPointF(float(self.width()), 0.0),
            QPointF(0.0, float(self.height())),
            QPointF(float(self.width()), float(self.height())),
        )
        self._spread = max(
            ((c.x() - self._origin.x()) ** 2 + (c.y() - self._origin.y()) ** 2) ** 0.5
            for c in corners
        )
        self._anim.stop()
        self._anim.start()
        self.update()

    def progress(self) -> float:
        """当前进度 0..1（自检用例用它确认“动画确实在跑”）。"""
        return self._t

    def _on_tick(self, value) -> None:
        self._t = float(value)
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        t = self._t
        r = self._radius + t * self._spread
        fade = max(0.0, 1.0 - t) ** 1.4
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        # 裁进按钮的圆角形状：涟漪不会溢出圆角。
        clip = QPainterPath()
        clip.addRoundedRect(QRectF(self.rect()), self._radius, self._radius)
        painter.setClipPath(clip)
        painter.setPen(Qt.PenStyle.NoPen)
        # 水渍 / 亮斑的芯。
        ink = QColor(255, 255, 255) if self._dark else QColor(0, 0, 0)
        core = QRadialGradient(self._origin, max(1.0, r))
        c0 = QColor(ink)
        c0.setAlphaF(0.16 * fade)
        c1 = QColor(ink)
        c1.setAlphaF(0.06 * fade)
        c2 = QColor(ink)
        c2.setAlphaF(0.0)
        core.setColorAt(0.0, c0)
        core.setColorAt(0.72, c1)
        core.setColorAt(1.0, c2)
        painter.setBrush(QBrush(core))
        painter.drawEllipse(self._origin, r, r)
        # 一道涌起来的亮边（水波的“高光”）。
        ring = QColor(255, 255, 255)
        ring.setAlphaF((0.42 if self._dark else 0.30) * fade)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(ring, 1.4))
        painter.drawEllipse(self._origin, r, r)
        painter.end()


def spawn_water_drop(widget: QAbstractButton, pos: QPointF | None = None) -> DropOverlay:
    """在按钮上洒一枚水滴；已有一枚就**从新触点重头荡**（连点不堆叠、不建新控件）。"""
    if pos is None:
        pos = QPointF(widget.width() / 2.0, widget.height() / 2.0)
    existing = widget.findChildren(DropOverlay)
    if existing:
        existing[0].restart(pos)
        return existing[0]
    return DropOverlay(widget, pos)


class WaterDropFilter(QObject):
    """全局事件过滤器：任何按钮被按下就在它身上荡一圈涟漪。

    做成过滤器是为了**一处都不用改调用点**（主窗口里有几十个按钮）。
    """

    def eventFilter(self, obj, event) -> bool:  # noqa: N802 - Qt 命名
        if (
            event.type() == QEvent.Type.MouseButtonPress
            and isinstance(obj, QAbstractButton)
            and obj.isEnabled()
        ):
            pos = getattr(event, "position", None)
            try:
                point = pos() if callable(pos) else QPointF(obj.rect().center())
            except TypeError:  # pragma: no cover - 老接口兜底
                point = QPointF(obj.rect().center())
            spawn_water_drop(obj, point)
        return False


def ensure_water_drop(app) -> None:
    """装一次水滴过滤器（重复调不会叠加）。"""
    _register_shutdown_hook()
    if getattr(app, "_water_drop_filter", None) is not None:
        return
    filt = WaterDropFilter(app)
    app.installEventFilter(filt)
    app._water_drop_filter = filt  # noqa: SLF001 - 挂在应用上的单一实例


# ------------------------------------------------------- 自绘指示器 / 箭头
class GlassStyle(QProxyStyle):
    """把系统原生的复选框 / 单选按钮 / 下拉箭头 / 旋转箭头换成自绘。

    这是“所有风格排查”名单里最后两块系统原生元素（UI_DESIGN.md §2.10）。
    ⚠ 三个决定：
      · 不用 QSS 的 `::indicator`（那要配图片，还得管三态 + 禁用 + DPR）；
      · 只接管这几个 primitive，其余全部转发基类（风险最小）；
      · 全部用**路径**画、不建 QPixmap —— 不会踩“带 DPR 的位图被二次缩放”的坑。
    """

    def drawPrimitive(self, element, option, painter, widget=None) -> None:  # noqa: N802
        prim = QStyle.PrimitiveElement
        if element in (prim.PE_IndicatorCheckBox, prim.PE_IndicatorItemViewItemCheck):
            self._draw_box(option, painter)
            return
        if element == prim.PE_IndicatorRadioButton:
            self._draw_radio(option, painter)
            return
        if element in (prim.PE_IndicatorArrowDown, prim.PE_IndicatorSpinDown):
            self._draw_chevron(option, painter, down=True)
            return
        if element in (prim.PE_IndicatorArrowUp, prim.PE_IndicatorSpinUp):
            self._draw_chevron(option, painter, down=False)
            return
        super().drawPrimitive(element, option, painter, widget)

    def drawControl(self, element, option, painter, widget=None) -> None:  # noqa: N802
        """（保留）菜单带条目的 pill 钩子 —— 但**在带 QSS 的情况下不会被调用**。

        ⚠ 实测：QSS 里一有 `QMenuBar::item` 规则，`QStyleSheetStyle` 就自家画 `CE_MenuBarItem`，
          不会转发到本样式（加了计数验证：调用 **0 次**）。真正生效的是
          `GlassMenuBar.paintEvent` → `paint_menubar_item_pill`。这里留着是为了
          万一将来 QSS 不再有那条规则时还有个正确的茬（无 QSS 时会走到这里）。
        """
        ce = QStyle.ControlElement
        if element == ce.CE_MenuBarItem and widget is not None and _current_glass:
            st = QStyle.StateFlag
            lit = bool(option.state & (st.State_Selected | st.State_Sunken))
            if lit and option.rect.width() > 2:
                paint_menubar_item_pill(painter, widget, option.rect)
        super().drawControl(element, option, painter, widget)

    # ---- 数字框的上下按钮（`GlassSpin`）-----------------------------------
    # 为什么不写在 QSS 里：见 `fluent_qss` 里那段 ⚠⚠（QSS 一定义子控件，
    # QStyleSheetStyle 就抢走绘制 → 底变回不透明方块、我们也画不上箭头）。
    # 所以几何与箭头都在样式里自绘 —— 自己画/自己量，两边必然一致（点击区也跟着对）。
    SPIN_BTN_W = 18

    @staticmethod
    def _is_glass_spin(widget) -> bool:
        return widget is not None and bool(widget.property("glass")) and isinstance(
            widget, QSpinBox
        )

    def subControlRect(self, control, option, sub_control, widget=None):  # noqa: N802
        cc, sc = QStyle.ComplexControl, QStyle.SubControl
        if control == cc.CC_SpinBox and self._is_glass_spin(widget):
            r = option.rect
            w = self.SPIN_BTN_W
            half = max(1, (r.height() - 2) // 2)
            if sub_control == sc.SC_SpinBoxUp:
                return QRect(r.right() - w + 1, r.top() + 1, w - 1, half)
            if sub_control == sc.SC_SpinBoxDown:
                return QRect(
                    r.right() - w + 1,
                    r.top() + 1 + (r.height() - 2 - half),
                    w - 1,
                    half,
                )
            if sub_control == sc.SC_SpinBoxEditField:
                return QRect(r.left() + 1, r.top() + 1, max(1, r.width() - w - 2), r.height() - 2)
        return super().subControlRect(control, option, sub_control, widget)

    def drawComplexControl(self, control, option, painter, widget=None) -> None:  # noqa: N802
        cc, sc = QStyle.ComplexControl, QStyle.SubControl
        if control == cc.CC_SpinBox and self._is_glass_spin(widget):
            # 边框与底色由 `GlassSpin.paintEvent` 自己画（玻璃），这里只画两个按钮：
            # 悬停/按下给一层薄纱（否则鼠标移上去什么反馈都没有），再画箭头。
            painter.save()
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            active = int(option.activeSubControls) if option is not None else 0
            for sc_up, down in ((sc.SC_SpinBoxUp, False), (sc.SC_SpinBoxDown, True)):
                rect = self.subControlRect(cc.CC_SpinBox, option, sc_up, widget)
                if rect.isEmpty():
                    continue
                hot = bool(active & int(sc_up)) or (
                    bool(option.state & QStyle.StateFlag.State_MouseOver)
                    and widget.underMouse()
                    and rect.contains(widget.mapFromGlobal(widget.cursor().pos()))
                )
                if hot:
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(
                        QColor(255, 255, 255, 54) if _current_dark else QColor(0, 0, 0, 26)
                    )
                    painter.drawRoundedRect(QRectF(rect).adjusted(0.5, 0.5, -0.5, -0.5), 5.0, 5.0)
            painter.restore()
            for sc_up, down in ((sc.SC_SpinBoxUp, False), (sc.SC_SpinBoxDown, True)):
                rect = self.subControlRect(cc.CC_SpinBox, option, sc_up, widget)
                if not rect.isEmpty():
                    self._draw_chevron_rect(option, painter, rect, down=down)
            return
        super().drawComplexControl(control, option, painter, widget)

    def _draw_chevron_rect(self, option, painter: QPainter, rect: QRect, *, down: bool) -> None:
        """在指定矩形里画箭头（`_draw_chevron` 用的是 `option.rect`，这里换个矩形）。"""
        copy = QStyleOption(option) if option is not None else QStyleOption()
        copy.rect = rect
        self._draw_chevron(copy, painter, down=down)

    # ---- 细节 ----
    @staticmethod
    def _on(option) -> bool:
        return bool(option.state & QStyle.StateFlag.State_On)

    @staticmethod
    def _enabled(option) -> bool:
        return bool(option.state & QStyle.StateFlag.State_Enabled)

    @staticmethod
    def _accent(dark: bool) -> QColor:
        return QColor(ACCENT_DARK if dark else ACCENT)

    def _draw_box(self, option, painter: QPainter) -> None:
        rect = option.rect
        side = float(min(rect.width(), rect.height()))
        box = QRectF(
            rect.center().x() - side / 2.0 + 0.5,
            rect.center().y() - side / 2.0 + 0.5,
            side - 1.0,
            side - 1.0,
        )
        dark = _current_dark
        on = self._on(option)
        enabled = self._enabled(option)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        if on:
            fill = self._accent(dark)
            if not enabled:
                fill.setAlphaF(0.45)
            painter.setBrush(QBrush(fill))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawRoundedRect(box, 4.0, 4.0)
            mark = QColor(QColor(ON_ACCENT_DARK if dark else ON_ACCENT_LIGHT))
            if not enabled:
                mark.setAlphaF(0.55)
            path = QPainterPath()
            path.moveTo(box.left() + box.width() * 0.24, box.top() + box.height() * 0.52)
            path.lineTo(box.left() + box.width() * 0.43, box.top() + box.height() * 0.71)
            path.lineTo(box.left() + box.width() * 0.77, box.top() + box.height() * 0.31)
            pen = QPen(mark, max(1.5, box.width() * 0.13))
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(pen)
            painter.drawPath(path)
        else:
            fill = QColor(255, 255, 255, 46) if dark else QColor(255, 255, 255, 150)
            edge = QColor(255, 255, 255, 70) if dark else QColor(0, 0, 0, 60)
            if not enabled:
                fill.setAlphaF(fill.alphaF() * 0.5)
                edge.setAlphaF(edge.alphaF() * 0.6)
            painter.setBrush(QBrush(fill))
            painter.setPen(QPen(edge, 1.0))
            painter.drawRoundedRect(box, 4.0, 4.0)
        painter.restore()

    def _draw_radio(self, option, painter: QPainter) -> None:
        rect = option.rect
        side = float(min(rect.width(), rect.height()))
        outer = QRectF(
            rect.center().x() - side / 2.0 + 0.5,
            rect.center().y() - side / 2.0 + 0.5,
            side - 1.0,
            side - 1.0,
        )
        dark = _current_dark
        on = self._on(option)
        enabled = self._enabled(option)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        if on:
            ring = self._accent(dark)
            if not enabled:
                ring.setAlphaF(0.45)
            painter.setPen(QPen(ring, max(1.5, side * 0.14)))
            painter.drawEllipse(outer.adjusted(side * 0.07, side * 0.07, -side * 0.07, -side * 0.07))
            dot = QRectF(0, 0, side * 0.42, side * 0.42)
            dot.moveCenter(outer.center())
            painter.setBrush(QBrush(ring))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawEllipse(dot)
        else:
            fill = QColor(255, 255, 255, 46) if dark else QColor(255, 255, 255, 150)
            edge = QColor(255, 255, 255, 70) if dark else QColor(0, 0, 0, 60)
            if not enabled:
                fill.setAlphaF(fill.alphaF() * 0.5)
                edge.setAlphaF(edge.alphaF() * 0.6)
            painter.setBrush(QBrush(fill))
            painter.setPen(QPen(edge, 1.0))
            painter.drawEllipse(outer)
        painter.restore()

    def _draw_chevron(self, option, painter: QPainter, *, down: bool) -> None:
        rect = option.rect
        w = float(min(rect.width(), rect.height()))
        cx, cy = rect.center().x() + 0.0, rect.center().y() + 0.0
        span = max(3.6, w * 0.30)
        tip = max(1.6, w * 0.20)
        path = QPainterPath()
        path.moveTo(cx - span, cy - tip * (0.6 if down else -0.6))
        path.lineTo(cx, cy + tip * (1.0 if down else -1.0))
        path.lineTo(cx + span, cy - tip * (0.6 if down else -0.6))
        color = QColor(TEXT_SECONDARY_DARK if _current_dark else TEXT_SECONDARY_LIGHT)
        if not self._enabled(option):
            color.setAlphaF(0.45)
        elif option.state & QStyle.StateFlag.State_MouseOver:
            color = QColor(TEXT_ON_DARK if _current_dark else TEXT_ON_LIGHT)
        pen = QPen(color, max(1.3, w * 0.11))
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(pen)
        painter.drawPath(path)
        painter.restore()


def ensure_glass_style(app) -> None:
    """装一次自绘样式（QProxyStyle 不能套自己，否则无限递归）。

    ⚠ **必须自己 create 一个 base，不能 wrap `app.style()`**：`QProxyStyle(base)`
    会**接管 base 的所有权**，而 `app.style()` 那个对象归 QApplication 所有
    —— 两边都以为自己该 delete，退出时双重释放，实测就是 **0xC0000005 访问冲突**
    （自检退出码变成 -1073741819）。用 `QStyleFactory.create()` 拿一个**新实例**给
    代理持有，所有权就清晰了。
    """
    if getattr(app, "_glass_style", None) is not None:
        # ⚠ 守卫必须看**自己记的那份实例**，不能判 `isinstance(app.style(), GlassStyle)`：
        #   装上样式后 `app.style()` 是 QStyleSheetStyle（不是 GlassStyle），
        #   于是每次 `apply_theme`（**每次切主题**）都会再 `setStyle` 一次 ——
        #   那会销毁旧样式并把全窗口重新 polish，是概率性 0xC0000005 的温床
        #   （实测：切主题十几次的 text_clip_scan 崩，而尺寸固定的 gui 自检从不崩）。
        return
    if isinstance(app.style(), GlassStyle):
        return
    _register_shutdown_hook()
    base = QStyleFactory.create(app.style().objectName() or "")
    if base is None:
        base = QStyleFactory.create("Fusion")
    proxy = GlassStyle(base)
    app.setStyle(proxy)
    # ⚠ 装上之后 `app.style()` 会是 **QStyleSheetStyle**（QSS 把当前 style 包了一层，
    #   它的 Python 类型只能报到最近的基类）；所以实例得自己记一份，
    #   自检要断言“自绘样式到底有没有装”就靠这个。
    app._glass_style = proxy  # noqa: SLF001 - 挂在应用上的单一实例
    app._glass_style_base_name = base.objectName()  # noqa: SLF001 - 退出时还原用


def shutdown_ui(app) -> None:
    """退出前把全局装饰**按装上时的逆序**拆干净。

    ⚠ 实测：不拆的话自检进程在解释器退出时会 **0xC0000005 访问冲突**
    （所有用例都通过、退出码却是 -1073741819，而且因为 GC 时机不定表现为时有时无）。
    拆干净之后退出码稳定为 0。真实启动路径（`run_app`）与自检都该调；
    `atexit` 还会兜底一次（见 `_register_shutdown_hook`），所以一次性脚本也安全。
    """
    filt = getattr(app, "_water_drop_filter", None)
    if filt is not None:
        app.removeEventFilter(filt)
        app._water_drop_filter = None  # noqa: SLF001
    proxy = getattr(app, "_glass_style", None)
    if proxy is not None:
        # 交给 Qt 去换（它会连旧的 QStyleSheetStyle 一起释放）——
        # ⚠ 别拿 `proxy.baseStyle()` 去 setStyle：那个对象归 proxy 所有，
        #   换过去再析构 proxy 就是双重释放。
        name = getattr(app, "_glass_style_base_name", "") or ""
        app._glass_style = None  # noqa: SLF001
        fresh = QStyleFactory.create(name)
        if fresh is not None:
            app.setStyle(fresh)


def _shutdown_ui_on_exit() -> None:
    """`atexit` 兜底：即使调用方忘了 `shutdown_ui`，退出前也把装饰拆干净。"""
    try:
        from PyQt6.QtWidgets import QApplication

        app = QApplication.instance()
        if app is not None:
            shutdown_ui(app)
    except Exception:  # pragma: no cover - 退出路径不能再抛
        pass


def _register_shutdown_hook() -> None:
    """注册一次 `atexit` 兜底（重复调不会重注册）。"""
    global _SHUTDOWN_HOOK_REGISTERED
    if _SHUTDOWN_HOOK_REGISTERED:
        return
    _SHUTDOWN_HOOK_REGISTERED = True
    import atexit

    atexit.register(_shutdown_ui_on_exit)


_SHUTDOWN_HOOK_REGISTERED = False


FLUENT_LIGHT_QSS = fluent_qss(False)
FLUENT_DARK_QSS = fluent_qss(True)
# 兼容旧引用：旧代码里 `LIGHT_THEME_QSS` 就是"默认浅色主题"。
LIGHT_THEME_QSS = FLUENT_LIGHT_QSS


class Card(_ShadowHosted, QFrame):
    """液态玻璃卡片：背景模糊 + 边缘折射 + 边缘高光 + 浮动阴影（UI_DESIGN.md §4.3）。

    底色 / 描边由自己画（QSS 里 `QFrame#card` 保持透明），因为玻璃要看**身后那块背景**
    （窗口的环境渐变）—— 这正是 QSS 做不到的部分。
    布局通过 `card.body`（QVBoxLayout）往里加内容。
    """

    RADIUS = 14

    def __init__(self, title: str | None = None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("card")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, False)

        # 16 / 14：4px 网格（§1.3），组间距 12。
        self.body = QVBoxLayout(self)
        self.body.setContentsMargins(16, 14, 16, 14)
        self.body.setSpacing(12)

        if title:
            label = QLabel(title)
            label.setObjectName("cardTitle")
            self.body.addWidget(label)

    def refresh_material(self) -> None:
        """主题切换后重刷材质（阴影浓度跟着深浅变 → 父窗口那块缓存会自己失效）。"""
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        painter = QPainter(self)
        paint_floating_glass(
            self,
            painter,
            radius=float(self.RADIUS),
            tint_alpha=CARD_VEIL_LIGHT if not _current_dark else 0,
            shadow=False,  # 阴影由窗口统一画（子控件自绘会被 Qt 裁掉）
        )
        painter.end()
        # 卡内还可能嵌着悬浮子面板（底栏那一排）：它们的阴影必须由**卡片**画，
        # 否则同样会被裁到子控件矩形里（详见 `_PANEL_SHADOW_CACHE` 上方说明）。
        # 卡片先画它自己的玻璃 → 这里补子面板的阴影 → 子面板最后自己画上去。
        painter = QPainter(self)
        paint_float_shadows(self, painter)
        painter.end()


# ⚠ 面板阴影**不能**由面板自己画：Qt 会把子控件的绘制**裁剪到它自己的矩形**，
#   于是 `drawPixmap(-pad, -pad, shadow)` 几乎全被裁掉 —— 只有圆角缺口的三角里
#   残留一块脏班（实测卡片下角 (201,201,201)，而卡片外全是纯背景 (247,247,247)）。
#   用户看到的就是“左下/右下角不正常 + 没有悬浮感”。所以：面板只画玻璃，
#   阴影由 **父窗口** 在面板背后统一画（`paint_panel_shadow`）。
#
# ⚠⚠ 缓存必须挂在**面板控件自己**（`_panel_shadow_cache`），不能用模块级字典：
#   `QPixmap` 依赖 Qt 的 GUI 后端，活过 `QApplication` 就会在解释器退出时按错的
#   顺序析构 —— 实测 **0xC0000005 访问冲突**，而且因为 GC 时机不定，
#   它表现为**随机**崩（同一份代码同样的用例，一次退出码 0、一次 -1073741819）。
#   挂在控件上就跟控件一起销毁，时机确定。
_PANEL_SHADOW_CACHE_LIMIT = 12


def _panel_shadow_pixmap(
    owner: QWidget,
    size: QSize,
    radius: float,
    dark: bool,
    dpr: float,
    pad: int,
    offset: int,
    alpha: int | None = None,
) -> QImage:
    """一块面板的柔和阴影位图（小图 → 模糊），缓存在 `owner` 上。

    `alpha` = 阴影黑度（None = 卡片 / 悬浮栏的默认 52/104）。弹出菜单要更“浮”，
    所以自己传一个更重的值（见 `GlassMenu`）。

    ⚠⚠ 全程只用 **QImage**，绝不用 `QPixmap`（函数名里的 pixmap 是历史遗留）：
      · `QPixmap` 依赖 Qt 的 GUI 后端，**在 paintEvent 里创建它**会在
        offscreen 等场景下直接 **0xC0000005 访问冲突**（纯 C++ 侧，没有 Python 栈）。
        本项目这个崩溃追了一整轮：玻璃面越多越容易踩、改动尺寸/换主题时必现、
        装个事件过滤器改变时序又能“治好”—— 都是因为它。
      · QImage 是纯栅格数据、不碰后端，缓存与销毁都安全。
      回归锁：`tools/clip_scan_safe.py`（会反复改尺寸 + 切主题，最敏感）。
    """
    alpha = (126 if dark else 74) if alpha is None else int(alpha)
    key = (size.width(), size.height(), float(radius), bool(dark), dpr, pad, offset, alpha)
    cache = getattr(owner, "_panel_shadow_cache", None)
    if cache is None:
        cache = {}
        owner._panel_shadow_cache = cache  # noqa: SLF001 - 挂在面板上的小缓存
    hit = cache.get(key)
    if hit is not None:
        return hit
    img = QImage(
        max(1, int((size.width() + 2 * pad) * dpr)),
        max(1, int((size.height() + 2 * pad) * dpr)),
        QImage.Format.Format_ARGB32_Premultiplied,
    )
    img.setDevicePixelRatio(dpr)
    img.fill(Qt.GlobalColor.transparent)
    p = QPainter(img)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor(0, 0, 0, alpha))
    p.drawRoundedRect(
        QRectF(pad, pad + offset, size.width(), size.height()), radius, radius
    )
    p.end()
    # ⚠ 模糊半径由 8 提到 10（用户圈的 C 档）：投影散得更开一点，“浮起来”的感觉更足。
    blurred = blur_image(img, 10)
    # ⚠⚠⚠ **必须先把 devicePixelRatio 补回来再抠图**（2026-10-12 用户：“菜单出现错误阴影”）：
    #   `blur_image` 会把 DPR 抹掉（返回 1:1 位图）。旧写法在**补回 DPR 之前**抠图，
    #   于是抠图矩形（逻辑坐标）被当成**设备像素**解释 —— 1.25 倍屏上整块抠图区域
    #   缩小到 1/1.25，**右边和下面各留出一条没被抠掉的实心阴影带**，而且左/上方向
    #   反而多抠出去几个设备像素（阴影被“咬”掉一块）。
    #   卡片上一直没暴露：玻璃补丁是不透明的，把面板内的阴影全盖住了；
    #   菜单面板小（pad=12）+ 抠图错位 3~6 设备像素就落在**面板外**的可见区 ⇒ 露馅。
    blurred.setDevicePixelRatio(dpr)
    # ⚠⚠ 必须把**面板自身那块圆角矩形**从阴影里抠掉，但**不能向外扩 1px**
    #   （2026-10-27 用户"方框出现在每一条边"的真因）：
    #   阴影在面板外侧本来是平滑淡出的，旧写法把抠图矩形扩到 `pad-1 / +2`，
    #   于是 pad-1 那一列变成 36 → **0** 的硬台阶，渲染出来就是贴着面板的一圈亮框。
    #   抠图矩形 = **面板矩形**（`(pad, pad) + size`）：玻璃面板会不透明地盖住这一块，
    #   面板底/右之外 `offset` px 的"露边"是**故意的**（阴影向下偏移的经典观感，
    #   而且它在模糊之后本来就是平滑渐变）—— 抠成实体矩形反而会在面板正下方
    #   挖出一条无影的亮缝。抠掉的台阶正好落在面板边缘**底下**（面板 AA 盖住）。
    cut = QPainter(blurred)
    cut.setCompositionMode(QPainter.CompositionMode.CompositionMode_Clear)
    cut.setPen(Qt.PenStyle.NoPen)
    cut.setBrush(Qt.GlobalColor.black)
    cut.drawRoundedRect(
        QRectF(pad, pad, size.width(), size.height()), radius, radius
    )
    cut.end()
    if len(cache) > _PANEL_SHADOW_CACHE_LIMIT:  # 防窗口反复改尺寸时无限涨
        cache.clear()
    cache[key] = blurred
    return blurred


def paint_panel_shadow(
    painter: QPainter,
    rect: QRect,
    *,
    owner: QWidget,
    radius: float,
    dpr: float,
    dark: bool | None = None,
    pad: int = 26,
    offset: int = 7,
    alpha: int | None = None,
) -> None:
    """在 `rect` 位置画一块面板阴影（**由父窗口调**，见上面的说明）。"""
    if rect.width() <= 0 or rect.height() <= 0:
        return
    img = _panel_shadow_pixmap(
        owner,
        rect.size(),
        radius,
        _current_dark if dark is None else dark,
        dpr,
        pad,
        offset,
        alpha=alpha,
    )
    painter.drawImage(rect.x() - pad, rect.y() - pad, img)


def paint_float_shadows(parent: QWidget, painter: QPainter) -> None:
    """父窗口把自家所有悬浮面板（**只有卡片**）的阴影先铺一遍。

    必须在 `paintEvent` 的**背景之后、子控件之前**调 —— 父画完才轮到子控件，
    这样阴影就在面板背后而不是盖在面板上。
    """
    dpr = parent.devicePixelRatioF() or 1.0
    # (类型, pad, offset, 浅色 alpha, 深色 alpha)
    # ⚠⚠ **只给卡片投影，按钮与悬浮栏一律不投影**（2026-10-27 用户两轮反馈后定稿）。
    #   来龙去脉（别再把它加回来）：
    #     · 用户当时说“所有三级卡片没有悬浮感”，我理解成“每一层都要有投影”，
    #       于是给按钮（9/2/30/64）和悬浮栏（26/7/74/126）也铺了投影 —— **过度实现**。
    #     · 后果：按钮周围一圈灰晕、卡内子面板/菜单带下面一条灰带。
    #       用户对照旧截图后明确说：“**不是柔不柔和的问题，是原本就不应该有**”。
    #     · 逐像素核对存档 `build/shot_c2_light.png`（加投影之前的版本）：
    #       所有按钮周围干净、菜单带下面也没有灰带 —— 证明这两档是后加的，确实不该有。
    #   ✱ 悬浮感靠的是**卡片自身**（亮边 + 下缘内高光 + 卡片投影）与控件的
    #     **凹/凸薄纱差**（`BUTTON_VEIL_LIGHT` 178 vs `CONTROL_VEIL_LIGHT` 64），
    #     不需要给每个按钮再压一层投影。
    kinds = ((Card, 26, 7, 74, 126),)
    # ⚠⚠ 用 `parent.children()` 而不是 `findChildren()`：后者要递归遍历子树，
    #   而每重绘（含 hover）都会走到这里。直接遍历自己的子级更便宜，
    #   语义也更对：谁的孩子谁负责（子面板里的按钮由子面板自己铺）。
    #   ✱ 我一度以为换成 children() 能治好 `menu_crash_probe` 的 0xC0000005，
    #     后来做了 6 次 A/B：开着进 6/6 崩、全关掉也是 5/6 崩 —— 那个崩溃是
    #     **既有且与本次改动无关**的环境性偶发（详见 memory 里的记录），别再来回改。
    for child in parent.children():
        for kind, pad, offset, a_light, a_dark in kinds:
            if not isinstance(child, kind):
                continue
            if not child.isVisible() or child.width() <= 4:
                continue
            tl = child.mapTo(parent, QPoint(0, 0))
            paint_panel_shadow(
                painter,
                QRect(tl.x(), tl.y(), child.width(), child.height()),
                owner=child,
                radius=float(getattr(child, "RADIUS", 14)),
                dpr=dpr,
                pad=pad,
                offset=offset,
                alpha=a_dark if _current_dark else a_light,
            )
            break


def paint_floating_glass(
    widget: QWidget,
    painter: QPainter,
    *,
    radius: float,
    tint_alpha: int | None = None,
    shadow: bool = True,
    shadow_pad: int = 26,
    shadow_offset: int = 7,
    backdrop: bool = True,
    params: GlassParams | None = None,
) -> None:
    """一块**悬浮**的液态玻璃面板：模糊背景 + 边缘折射 + 亮边 + 内高光。

    卡片 / 对话框 / 悬浮栏都走这里 —— 四处各写一通很容易只改到一处。

    阴影默认 `shadow=True` 只给**顶层窗口**（对话框）用；子控件（卡片 / 悬浮栏）
    必须传 `shadow=False`，否则自绘阴影会被 Qt 裁进圆角缺口
    （详见 `_PANEL_SHADOW_CACHE` 上方的说明）。
    ⚠ 不用 `QGraphicsDropShadowEffect`：它会把面板（**含文字**）先渲进离屏位图
    再叠加，在逐像素透明窗口里文字会被混合两次 —— 用户看到的“文字撕裂”就是这么来的。
    """
    if shadow:
        dpr = widget.devicePixelRatioF() or 1.0
        paint_panel_shadow(
            painter,
            QRect(-shadow_pad, -shadow_pad, widget.width(), widget.height()),
            owner=widget,
            radius=radius,
            dpr=dpr,
            pad=shadow_pad,
            offset=shadow_offset,
        )
    paint_liquid_glass(
        painter,
        widget.rect(),
        dark=_current_dark,
        radius=radius,
        backdrop=window_backdrop(widget) if backdrop else None,
        origin=widget_backdrop_origin(widget),
        tint_alpha=tint_alpha,
        owner=widget,
        params=params,
    )


class GlassBar(_ShadowHosted, QWidget):
    """一条**悬浮**的液态玻璃栏（菜单带用）。

    iOS 26 的工具栏是“浮”在内容之上的：四周留空、圆角、带阴影 —— 而不是一条与窗口
    同宽同色的横带（用户反馈“没有悬浮感”）。

    卡内嵌的底栏（`InnerBar`）继承它，只覆盖几个材质参数 —— 同一套绘制、两个档位。
    """

    RADIUS = 13
    TINT_LIGHT = BAR_VEIL_LIGHT
    SHADOW_PAD = 20
    SHADOW_OFFSET = 5

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("glassBar")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, False)

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        painter = QPainter(self)
        paint_floating_glass(
            self,
            painter,
            radius=float(self.RADIUS),
            tint_alpha=self.TINT_LIGHT if not _current_dark else 0,
            shadow=False,  # 阴影由父级（窗口 / 卡片）统一画
            shadow_pad=self.SHADOW_PAD,
            shadow_offset=self.SHADOW_OFFSET,
        )
        # ⚠ 栏内那些按钮的投影必须由**本栏**再铺一遍：父级（卡片）铺的会被本栏的
        #   玻璃面盖住（本栏在卡片之后绘制）—— 这就是“子面板里按钮没有悬浮感”的原因。
        paint_float_shadows(self, painter)
        painter.end()


class InnerBar(GlassBar):
    """**卡内**的悬浮玻璃子面板（底部那一排控件用）。

    卡片里那几行原来直接贴在卡片底上，看着“就是卡片的一部分、没有层次”。
    抬成一块微微浮起的小玻璃板：比卡片暗一点、圆角大一点、带自己的阴影 ——
    和 iOS 里的“玻璃上的玻璃”是同一件事。
    """

    RADIUS = 12
    TINT_LIGHT = PANEL_VEIL_LIGHT
    SHADOW_PAD = 16
    SHADOW_OFFSET = 4

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("innerBar")
        # ⚠ 左右内边距只能给 4：底栏那几行是按“卡片正文宽度”实测校准过的
        #   （英文训练页的「Suffix -1」标签就差 1px 被裁，是 text_clip_scan --lang en 抓到的），
        #   面板每吃掉 1px 宽度都会让某个标签少 1px，实测 6+6 时差 1px、4+4 才有余量。
        self.body = QVBoxLayout(self)
        self.body.setContentsMargins(4, 10, 4, 10)
        self.body.setSpacing(8)


# ------------------------------------------------------- 控件级玻璃（第二层）
# 控件（按钮 / 输入框 / 下拉 / 数字框）用「**自绘玻璃底 + QSS 文字**」两层叠：
#   ① 控件自己的 paintEvent 先画玻璃（折射/镜面/暗边都在 `paint_liquid_glass` 里）；
#   ② 再调 `super().paintEvent()` 让 QSS 画文字与图标（QSS 里背景已设透明）。
# ⚠ 不能用“控件下面的透明子控件”来画：Qt **先画父、后画子**，子层会盖住文字。
# ⚠ QSS 必须保留 `border: 1px solid transparent`：边框宽度属于控件尺寸，抽掉就少 2px，
#   而底栏宽度是实测校准过的（`text_clip_scan` + gui 自检的“质量说明放得下”会当场抓到）。
# 小控件用**更小更密**的折射：参考里交互元素是“高透玻璃”（模糊很低、边缘折射比例更大）。
TIER_CONTROL = GlassParams(
    blur=8,
    band_ratio=0.5,
    band_min=4,
    band_max=12,
    strength_ratio=1.2,
    bulge=1.4,
    specular=0.85,
    edge_dark=0.8,
    ring=3,
    inner_shadow=0.65,
    rim_bias=0.12,
)
# **凸起按钮**档（用户 2026-10-27：“方框问题仍然存在 / 增强悬浮感”）：
#   与输入类的区别就是 `edge_dark = 0` —— 那条**均匀的内侧暗边**正是“描边盒子”的来源。
#   凸起的东西应该是“上面亮、下面暗”（由 `paint_liquid_glass` 的边缘高光渐变负责），
#   而不是四周一圈黑线。镜面高光略调强一点，让它更像一层活玻璃。
TIER_BUTTON = GlassParams(
    veil_dark=(255, 255, 255, 26),
    blur=8,
    band_ratio=0.5,
    band_min=4,
    band_max=12,
    strength_ratio=1.2,
    bulge=1.4,
    specular=1.2,
    edge_dark=0.0,
    ring=3,
    inner_shadow=0.35,
    rim_bias=0.22,
)
# **着色玻璃**（强调）按钮档：与 `TIER_BUTTON` 只差一个 `soft_scale`。
#   ⚠⚠ 为什么必须单独一档（用户 2026-10-13：“开始按钮的边缘是不是有点问题”）：
#     软体积层是向**内**衰减的一圈白（band = 短边×0.16），它的**内边界圆角
#     = radius − band**：32px 高的按钮上 band 5.1、圆角 8 ⇒ 内边界圆角只剩 2.9
#     ⇒ **蓝色填充的圆角看上去比外框方得多**，而且白边在四角厚、在直边薄。
#     中性玻璃同色看不出来；饱和填充下一眼就是“边缘有问题”。
#     收窄到 0.35（band → 2.0 的下限）⇒ 内边界圆角 6.0，白边变成均匀细圈。
TIER_BUTTON_ACCENT = GlassParams(
    veil_dark=(255, 255, 255, 26),
    blur=8,
    band_ratio=0.5,
    band_min=4,
    band_max=12,
    strength_ratio=1.2,
    bulge=1.4,
    specular=1.2,
    edge_dark=0.0,
    ring=3,
    inner_shadow=0.35,
    rim_bias=0.22,
    soft_scale=0.35,
)
# 菜单带条目的悬停 pill（很矮：~28px）—— band 得跟着变小，否则折射带会把整个 pill 吃掉。
TIER_MENUBAR_ITEM = GlassParams(
    veil_dark=(255, 255, 255, 46),
    blur=8,
    band_ratio=0.42,
    band_min=3,
    band_max=9,
    strength_ratio=1.2,
    bulge=1.4,
    specular=1.15,
    edge_dark=0.0,
    ring=3,
    inner_shadow=0.25,
    rim_bias=0.15,
)
# 弹出菜单：介于卡片与控件之间 —— 块头小（band 上限比卡片小，不然 12px 的边圈
# 会吃掉整个条目的高度），但边缘折射比例更大（小面板上要看得出来）。
# ⚠ 深色薄纱**不能**用 `GlassParams` 的默认值 (58,58,64,150)：菜单里全是文字，
#   压在深色内容上会读不清，所以比卡片更实一点。
# ✱ band 的选定靠实测（`build/probe_menu_tier.py`，零薄纱、基线同 band/blur/ring）：
#   band=12 → 浅 5.13 / 深 8.89；band=18 → 4.23 / 6.97；band=28 → 3.67 / 5.40
#   （同一量法下**卡片档在卡片尺寸上只有 2.61 / 4.21**）。小面板上 band 越小，
#   位移的条带越密、越看得出来 —— 所以菜单取 16，比卡片明显、又不至于把面板
#   整个变成"边圈"。⚠ `strength_ratio > 0.9` 会被 `_refraction_geometry` 夹到 0.9×band，
#   所以这个字段调了也没用，真正起作用的是 band 与 bulge。
TIER_MENU = GlassParams(
    veil_dark=(32, 32, 36, 184),
    blur=10,
    band_ratio=0.34,
    band_min=12,
    band_max=16,
    strength_ratio=1.2,
    bulge=1.5,
    specular=1.1,
    edge_dark=1.0,
    ring=6,
    inner_shadow=0.50,
    rim_bias=0.15,
)
# 打开/选中态：更透（参考：“切换状态时是一块高透玻璃，而非磨砂玻璃”）
HOVER_VEIL_DELTA = 14
PRESS_VEIL_DELTA = -18


def snapshot_screen(region: QRect, screen=None) -> tuple[QImage, QRect] | None:
    """把 `region`（**全局逻辑坐标**）那一块屏幕拍下来。返回 (快照, 快照覆盖的全局矩形)。

    ⚠ 只能在**真实平台**用：offscreen / 无窗口系统下 `grabWindow` 拿不到东西，
      这里直接返回 None（调用方走回退路径）。

    ⚠⚠ V1.2.1 曾有 `_exclude` 机制（抓屏前把某些窗口设为 WDA_EXCLUDEFROMCAPTURE、
      抓完恢复 —— 给主窗口“实时身后桌面”用），**已随该方案整体移除**
      （用户：“变回以前那种背景吧，延迟很高”）。留档见 `main_window.py` 文件头。
    """
    # 局部 import：跟本文件其它几处保持一致（模块顶层不引 QApplication）。
    from PyQt6.QtWidgets import QApplication

    if QApplication.platformName() != "windows":
        return None
    if screen is None:
        app = QApplication.instance()
        screen = app.primaryScreen() if app is not None else None
    if screen is None:
        return None
    region = region.intersected(screen.geometry())
    if region.width() <= 0 or region.height() <= 0:
        return None
    shot = screen.grabWindow(
        0, region.x(), region.y(), region.width(), region.height()
    ).toImage()
    if shot.isNull():
        return None
    return shot, region


def crop_snapshot(shot: QImage, region: QRect, target: QRect) -> QImage | None:
    """从整屏快照 `shot`（覆盖全局矩形 `region`）里裁出 `target`（全局逻辑坐标）那块。

    ⚠⚠ 取整要**分别对两个绝对位置**做（`round(a*dpr) - round(b*dpr)`），
      不能对（差值 × dpr）做：系统摆放窗口时是把"绝对逻辑坐标"各自 round 到设备像素
      的（`QHighDpi::toNativePixels`），dpr=1.25 下两种算法差 **1 个设备像素** ——
      那 1px 落在内容边缘上就是一条缝（菜单那次实测差 8~9 灰阶）。
    """
    if shot is None or region is None:
        return None
    dpr = shot.devicePixelRatio() or 1.0
    want = QRect(
        0, 0, max(1, int(target.width() * dpr)), max(1, int(target.height() * dpr))
    )
    src = QRect(
        round(target.x() * dpr) - round(region.x() * dpr),
        round(target.y() * dpr) - round(region.y() * dpr),
        want.width(),
        want.height(),
    )
    got = src.intersected(shot.rect())
    if got.isEmpty():
        return None
    piece = shot.copy(got)
    if got != src:
        # 拍不到的部分（窗口贴到屏幕边 / 超出拍摄区）：用最外一列/行拉平，
        # 否则那一块就是"没画到" → 在弹窗里就是纯黑。
        piece = _expand_to(piece, got.translated(-src.left(), -src.top()), want)
    piece.setDevicePixelRatio(dpr)
    return piece


class _GlassPopupBase:
    """**独立顶层弹窗**（对话框 / 消息框）的玻璃底：快照取景 + 整窗铺满 + 圆角玻璃面。

    【为什么单独一套】弹窗是独立顶层窗口：
      · `window_backdrop()` 拿不到主窗口那张环境图（那是主窗口私有的）；
      · 自己造一张环境底（`build_backdrop`）更不行 —— 里面既没有壁纸、也没有身后的
        卡片，于是弹窗看起来是一块**惨白的浮板**，跟身后的真实环境完全脱节
        （用户 2026-10-14 报的"所有第二级弹窗的液态玻璃效果出错"就是这个）。
      · 唯一能让弹窗的玻璃与身后内容一致的做法 = **弹出之前把屏幕拍下来**，
        拿它当玻璃的风景（弹出菜单 2026-10-27 已经这么做了，见 `GlassMenu`）。

    子类要做三件事：
      ① `__init__` 里调 `_init_popup_glass()`；
      ② `showEvent` 里（`super().showEvent()` **之前**）调 `_grab_popup_backdrop()`；
      ③ `paintEvent` 里调 `_paint_popup_glass()`。
    """

    #: 面板圆角（对话框比卡片圆 —— Liquid Glass 的对话框很圆）
    RADIUS = 18
    #: 快照在窗口四周**多留的边**：折射带要在窗口外采样真内容，
    #: 只靠窗口内的像素会退化成"拉伸边缘像素"，边缘折射就看不出东西了。
    SNAPSHOT_MARGIN = 48

    def _init_popup_glass(self) -> None:
        # ⚠⚠ 透明属性必须**在构造时**设好，不能等 showEvent 里再设：
        #   `setVisible(True)` 是"先创建原生窗口 → 再发 QShowEvent"，
        #   在 showEvent 里设已经晚了 —— 窗口没带 WS_EX_LAYERED 建出来，
        #   没画到的像素在屏幕上就是**纯黑**。
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self._shot: QImage | None = None
        self._shot_rect: QRect | None = None
        self._backdrop: QImage | None = None
        self._backdrop_key: tuple | None = None
        self._backdrop_off = QPoint(0, 0)
        self._backdrop_lum = 0.5      # 身后内容的平均亮度（自适应薄纱用，见 `_paint_popup_glass`）

    # ------------------------------------------------------------------ 取景
    def _grab_popup_backdrop(self) -> None:
        """在弹窗**画第一帧之前**把屏幕拍下来。

        ⚠⚠ 时机实测过（`build/p131_grabtest.py`）：`showEvent` 里窗口虽然**已经建好**，
          但**一帧都还没画过** —— 此刻抓屏拿到的仍是"没有这个弹窗"的画面 ✓。
          （反例：一个从没画过的 `WA_TranslucentBackground` 窗口在屏幕上确实是**纯黑**
           矩形，所以"抓到黑盒"不能用来判定时机错了 —— 要看抓到的是不是身后内容。）
        ⚠ 每次显示都要重拍（`_drop_backdrop()` 会清缓存）：身后可能已经变了
          （另一个弹窗叠上来 / 主界面切了页 / 壁纸换了）。
        """
        self._shot = None
        self._shot_rect = None
        self._drop_backdrop()
        if not glass_enabled():
            return
        margin = self.SNAPSHOT_MARGIN
        region = self.geometry().adjusted(-margin, -margin, margin, margin)
        # ⚠⚠ **必须把父窗口矩形也并进来**：弹窗在 `showEvent` **之后**还会被 Qt 摆一次
        #   位置（居中到父窗口）。实测：`showEvent` 时窗口在 (600,465)，最终落在
        #   (390,328) —— 差了 210px！只按当时的几何抓，最终位置就落在快照之外，
        #   裁剪会出现"没人填"的透明区 ⇒ 折射只取 RGB ⇒ 那一块变成**不透明黑**
        #   （用户 2026-10-14 报的"左上角不明黑影"）。弹窗基本都居中在父窗口上，
        #   所以"父窗口矩形 ± margin"能稳稳盖住它（与弹出菜单的做法同源）。
        parent = self.parentWidget()
        if isinstance(parent, QWidget) and parent.isVisible():
            base = QRect(parent.mapToGlobal(QPoint(0, 0)), parent.size())
            region = region.united(base.adjusted(-margin, -margin, margin, margin))
        got = snapshot_screen(region)
        if got is not None:
            self._shot, self._shot_rect = got

    def _drop_backdrop(self) -> None:
        self._backdrop = None
        self._backdrop_key = None
        self._backdrop_off = QPoint(0, 0)

    def backdrop_image(self) -> QImage:
        """玻璃的风景 = 窗口矩形**外扩 `SNAPSHOT_MARGIN`** 的那块快照。

        ⚠ 外扩是必须的：`paint_liquid_glass` 会采 `rect ± band` 那一圈。
        ⚠ 窗口几何一变（消息框展开"显示详情"就会长高）要重新裁 —— 缓存键带几何。
        """
        key = (self.geometry().getRect(), id(self._shot))
        if self._backdrop is not None and self._backdrop_key == key:
            return self._backdrop
        margin = self.SNAPSHOT_MARGIN
        target = QRect(self.mapToGlobal(QPoint(0, 0)), self.size()).adjusted(
            -margin, -margin, margin, margin
        )
        piece = crop_snapshot(self._shot, self._shot_rect, target)
        if piece is None:
            # 拿不到快照（offscreen / 截图失败）：退回自己造的环境底 ——
            # 至少不会画出脏底，而且所有自检都跑在这条路径上（可复现）。
            self._drop_backdrop()
            self._backdrop = build_backdrop(
                self.size(), _current_dark, _current_glass
            )
            self._backdrop_key = key
            self._backdrop_lum = mean_luminance(self._backdrop)
            return self._backdrop
        self._backdrop = piece
        self._backdrop_off = QPoint(margin, margin)
        self._backdrop_key = key
        # ⚠ 自适应薄纱要用的"身后有多亮"**跟着裁剪图一起算**（一次），
        #   不要放 `paintEvent` 里每帧全图采样。
        self._backdrop_lum = mean_luminance(piece)
        return self._backdrop

    def backdrop_origin(self) -> QPoint:
        """窗口左上角在 `backdrop_image()` 里的坐标（见 `widget_backdrop_origin`）。"""
        if self._backdrop_key is None:
            self.backdrop_image()
        return self._backdrop_off

    # ------------------------------------------------------------------ 绘制
    def _paint_popup_glass(self, painter: QPainter, *, radius: float | None = None) -> None:
        """整窗画一块玻璃（对话框 / 消息框共用）。

        ⚠ 阴影不在这里画：顶层窗口的绘制同样被裁到窗口矩形内（只有圆角缺口会留脏斑），
          投影交给系统窗口阴影（DWM）—— 与卡片"父窗口代画"是两回事。
        """
        r = float(self.RADIUS if radius is None else radius)
        w, h = max(1, self.width()), max(1, self.height())
        rect = QRect(0, 0, w, h)
        if not glass_enabled():
            # 无玻璃回退：**不透明**圆角面板（与主窗口的纯色回退同一套色）。
            tint = window_tint(_current_dark, _current_glass)
            tint.setAlpha(255)
            painter.save()
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            clip_to_round_rect(painter, QRectF(rect), r)
            painter.fillRect(rect, tint)
            painter.restore()
            return
        # ① 先**整窗铺满**快照：圆角之外那几块像素如果没人画，屏幕上就是**纯黑**
        #    （弹窗不合成逐像素 alpha；实测一个没画过的弹窗窗口就是一块黑矩形）。
        #    铺的内容 == 屏幕原来的样子 ⇒ 圆角缺口天然看不出来。
        # ⚠ 多铺 1 逻辑像素：125% 缩放下 w 逻辑像素 = 1.25w 设备像素，按整数原点
        #   只盖到 .5 → 最右/最下一列只覆盖半格 → 一条黑线（菜单那边踩过）。
        base = crop_snapshot(
            self._shot,
            self._shot_rect,
            QRect(self.mapToGlobal(QPoint(0, 0)), self.size()),
        )
        if base is not None:
            painter.drawImage(QRectF(0.0, 0.0, w + 1.0, h + 1.0), base)
        # ② 再画玻璃面：薄纱 → 边缘折射 → 高光（风景就是那块快照，与身后逐像素对齐）。
        #    薄纱**按身后亮度自适应**（用户 2026-10-14：“二级界面的液态效果没以前强了”）：
        #      固定 190 时弹窗是一块"磨砂白板"；固定 150 又在纯黑窗口上读不清。
        #      现在往**正文色的反方向**推：身后越暗（浅色主题/深字）→ 越厚；
        #      深色主题（白字）反过来。亮背景因此能用到 ~95 的薄纱 ⇒ 明显更透。
        #    ⚠ `paint_liquid_glass` 在**深色**主题下只认 `veil_dark` —— 想显式给一个
        #      alpha 就必须同时给 `tint_color`（否则 tint_alpha 被忽略）。
        backdrop = self.backdrop_image()
        # ⚠ 亮度是 `backdrop_image()` 里算好缓存的（每帧全图采样会白花几毫秒）
        lum = getattr(self, "_backdrop_lum", 0.5)
        delta = (0.5 - lum) if not _current_dark else (lum - 0.5)
        veil = int(
            max(POPUP_VEIL_MIN, min(POPUP_VEIL_MAX, DIALOG_VEIL_LIGHT if not _current_dark
                                    else DIALOG_VEIL_DARK) + POPUP_VEIL_SWING * delta)
        )
        paint_liquid_glass(
            painter,
            rect,
            dark=_current_dark,
            radius=r,
            backdrop=backdrop,
            origin=self._backdrop_off,
            tint_alpha=veil,
            tint_color=QColor(*TIER_POPUP.veil_dark[:3]) if _current_dark else None,
            owner=self,
            params=TIER_POPUP,
        )


class GlassDialog(_GlassPopupBase, QDialog):
    """液态玻璃对话框：与主窗口同一套材质（背景模糊 + 边缘折射 + 高光 + 浮动阴影）。

    对话框是**独立顶层窗口**，所以：
      · 玻璃的"风景"= **弹出之前那张屏幕快照**（见 `_GlassPopupBase`）；
      · 自己开 DWM 模糊背景（`enable_window_backdrop`）—— 拿不到就是纯色回退；
      · 圆角开得比卡片大（Liquid Glass 的对话框很圆），四角透明。
    """

    RADIUS = 18

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._init_popup_glass()

    def showEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        # 只试一次：拿不到模糊背景就固定走纯色，免得每次显示都去敲 DWM。
        if not getattr(self, "_backdrop_tried", False):
            self._backdrop_tried = True
            if _current_glass:
                enable_window_backdrop(self)
        self._grab_popup_backdrop()
        if self._shot is None:
            # 拿不到快照（offscreen / 截图失败）→ 清掉，`backdrop_image` 走环境底回退。
            self._drop_backdrop()
        super().showEvent(event)
        # 对话框也是独立顶层窗口：同样抹掉系统圆角 / 1px 边框
        # （否则对话框四边也会有那条系统框线，和弹窗一样）。
        apply_popup_chrome(self)

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        painter = QPainter(self)
        self._paint_popup_glass(painter, radius=float(self.RADIUS))
        painter.end()


# ------------------------------------------------- 玻璃消息框（V1.2.1）
# Qt 标准按钮 → 我们自己的玻璃按钮。文字**不自己写**：`QMessageBox` 的标准按钮文字
# 来自 Qt 的 .qm 翻译（`acb/ui/i18n.py` 装了 qtbase_zh_CN.qm），自己再写一份必然分叉。
_STANDARD_TEXT_CACHE: dict[int, str] = {}

#: 我们的 `setStandardButtons` 按这个顺序创建按钮（= Qt 的按钮排布顺序）。
_STANDARD_ORDER = (
    QMessageBox.StandardButton.Ok,
    QMessageBox.StandardButton.Save,
    QMessageBox.StandardButton.SaveAll,
    QMessageBox.StandardButton.Open,
    QMessageBox.StandardButton.Yes,
    QMessageBox.StandardButton.YesToAll,
    QMessageBox.StandardButton.Apply,
    QMessageBox.StandardButton.Reset,
    QMessageBox.StandardButton.RestoreDefaults,
    QMessageBox.StandardButton.Discard,
    QMessageBox.StandardButton.No,
    QMessageBox.StandardButton.NoToAll,
    QMessageBox.StandardButton.Abort,
    QMessageBox.StandardButton.Retry,
    QMessageBox.StandardButton.Ignore,
    QMessageBox.StandardButton.Close,
    QMessageBox.StandardButton.Cancel,
    QMessageBox.StandardButton.Help,
)
#: 标准按钮 → 角色（与 Qt 内部那张表一致；`_q_buttonClicked` 靠它决定默认/取消行为）。
_STANDARD_ROLES = {
    QMessageBox.StandardButton.Ok: QMessageBox.ButtonRole.AcceptRole,
    QMessageBox.StandardButton.Save: QMessageBox.ButtonRole.AcceptRole,
    QMessageBox.StandardButton.SaveAll: QMessageBox.ButtonRole.AcceptRole,
    QMessageBox.StandardButton.Open: QMessageBox.ButtonRole.AcceptRole,
    QMessageBox.StandardButton.Yes: QMessageBox.ButtonRole.YesRole,
    QMessageBox.StandardButton.YesToAll: QMessageBox.ButtonRole.YesRole,
    QMessageBox.StandardButton.Apply: QMessageBox.ButtonRole.ApplyRole,
    QMessageBox.StandardButton.Reset: QMessageBox.ButtonRole.ResetRole,
    QMessageBox.StandardButton.RestoreDefaults: QMessageBox.ButtonRole.ResetRole,
    QMessageBox.StandardButton.Discard: QMessageBox.ButtonRole.DestructiveRole,
    QMessageBox.StandardButton.No: QMessageBox.ButtonRole.NoRole,
    QMessageBox.StandardButton.NoToAll: QMessageBox.ButtonRole.NoRole,
    QMessageBox.StandardButton.Abort: QMessageBox.ButtonRole.RejectRole,
    QMessageBox.StandardButton.Retry: QMessageBox.ButtonRole.AcceptRole,
    QMessageBox.StandardButton.Ignore: QMessageBox.ButtonRole.AcceptRole,
    QMessageBox.StandardButton.Close: QMessageBox.ButtonRole.RejectRole,
    QMessageBox.StandardButton.Cancel: QMessageBox.ButtonRole.RejectRole,
    QMessageBox.StandardButton.Help: QMessageBox.ButtonRole.HelpRole,
}


def standard_button_text(flag) -> str:
    """Qt 标准按钮的**本地化**文字（从 Qt 自己的 `QMessageBox` 里取，不自己翻译）。"""
    key = int(flag)
    text = _STANDARD_TEXT_CACHE.get(key)
    if text is None:
        probe = QMessageBox()   # ⚠ 故意用 Qt 的类：我们的子类覆盖了 setStandardButtons
        QMessageBox.setStandardButtons(probe, flag)
        btn = probe.button(flag)
        text = btn.text() if btn is not None else ""
        probe.deleteLater()
        _STANDARD_TEXT_CACHE[key] = text
    return text


class GlassMessageBox(_GlassPopupBase, QMessageBox):
    """液态玻璃的**消息框**（用户 2026-10-14：所有第二级弹窗都要有液态玻璃）。

    原来这些弹窗是 `QMessageBox` —— 一个**不透明**的系统窗口（QSS 那条
    `QDialog { background-color }` 给它一块死灰底），跟主界面的玻璃完全不是一套材质。

    为什么继承 `QMessageBox` 而不是自己搭一个：
      · 调用点有 40 多处，用的全是它的 API（图标 / 详细文字 / 自定义按钮 /
        `clickedButton()` / 标准按钮 / 静态 helper）；只换绘制与按钮外观，业务逻辑一行不动；
      · 布局、尺寸、键盘（Enter/Esc）、详细文字的折叠展开都是 Qt 现成的，重写一遍必出错。
    改的只有三件事：① 透明窗口 + 自绘玻璃底；② 按钮换成 `GlassButton`；
      ③ 静态 helper（`warning` / `information` / `question` / `critical` / `about`）。
    """

    RADIUS = 16

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._init_popup_glass()
        self._std_buttons: dict[int, QPushButton] = {}
        self._adopted: list[tuple[QPushButton, QPushButton]] = []
        self._exec_result = 0

    # --------------------------------------------------------------- 按钮
    def addButton(self, button, role=None):
        """把 Qt 造的普通按钮换成自绘玻璃按钮（QSS 里那条白底按钮不切题）。

        ⚠ 必须返回**我们自己造的那个按钮**：调用点用
          `box.clickedButton() is btn_xxx` 判断用户点了哪个。
        """
        if isinstance(button, str):
            glass = GlassButton(button)
            QMessageBox.addButton(self, glass, role)
            self._register_button(glass, role)
            return glass
        QMessageBox.addButton(self, button, role)
        self._register_button(button, role)
        return None

    def setStandardButtons(self, buttons) -> None:
        for flag in _STANDARD_ORDER:
            if not (flag & buttons):
                continue
            role = _STANDARD_ROLES.get(flag, QMessageBox.ButtonRole.AcceptRole)
            glass = GlassButton(standard_button_text(flag))
            QMessageBox.addButton(self, glass, role)
            self._std_buttons[int(flag)] = glass
            self._register_button(glass, role)

    def _register_button(self, button: QAbstractButton, role) -> None:
        """接上"取消键"：Qt 只为它自己造的按钮自动挑 Esc 目标，自造的要显式指定。

        （没有这一条，确认框就**按 Esc 关不掉**了 —— 用户会觉得程序卡住。）
        """
        if role == QMessageBox.ButtonRole.RejectRole and self.escapeButton() is None:
            QMessageBox.setEscapeButton(self, button)

    def setDefaultButton(self, button) -> None:
        if isinstance(button, QMessageBox.StandardButton):
            glass = self._std_buttons.get(int(button))
            if glass is not None:
                QMessageBox.setDefaultButton(self, glass)
                return
        QMessageBox.setDefaultButton(self, button)

    # ------------------------------------------------- Qt 自己造的按钮（"显示详情…"）
    def setDetailedText(self, text: str) -> None:
        QMessageBox.setDetailedText(self, text)
        # ⚠ 详情按钮是 Qt 在这一步造的、并且它自己也把按钮塞进 `QDialogButtonBox`；
        #   但按钮盒/布局可能还没建好（能不能拿到 `buttonRole` 取决于顺序），
        #   所以推迟一拍再做 —— 那时窗口已经显示完，位置与角色都定了。
        QTimer.singleShot(0, self._adopt_qt_buttons)

    def _adopt_qt_buttons(self) -> None:
        """把 Qt 自己造的按钮也换成玻璃的 —— 现在只有「显示详情…」。

        它由 `QMessageBox::setDetailedText` 内部创建（普通 QPushButton，只能拿到
        QSS 那条白底胶囊），并且 Qt 把它连到了**私有槽** `_q_showDetailsButton`
        （Python 侧调不到）。做法：
          ① 原按钮**留在按钮盒里**当执行器（保持它的连接与布局占位不动），
             但把它的**外观抹掉**（透明底 + 透明字）——
             ⚠ 不能 hide()：布局会少一格，代理就成了浮在空处的孤儿；
             ⚠ 也不能让它继续画：它是**不透明**的白胶囊，会从半透明的玻璃底下透出来。
          ② 玻璃代理**只做按钮盒的子控件**（几何跟住原按钮），**不能**用 `addButton`
             加进按钮盒 —— 那样它的点击会走 `QDialogButtonBox::clicked` →
             `QMessageBox::_q_buttonClicked` → `done()`，实测**一点「显示详情」就把
             对话框关掉**（Qt 自己的详情按钮之所以没事，是因为它被 Qt 特判放行了）。
          ③ 代理被点时转发 `original.click()`（= Qt 自己的那条路径，实测不会误关）。
        整段是"尽力而为"：任何一步失败就留 Qt 原样，绝不为了好看牺牲可用性。
        """
        try:
            adopted: list[int] = [id(o) for o, _ in self._adopted]
            for btn in self.findChildren(QPushButton):
                if isinstance(btn, GlassButton) or not btn.text():
                    continue
                if id(btn) in adopted or self.buttonRole(btn) is None:
                    continue
                box = btn.parentWidget()
                if box is None:
                    continue
                btn.setStyleSheet(
                    "background: transparent; border: 1px solid transparent;"
                    " color: transparent;"
                )
                glass = GlassButton(btn.text(), box)
                glass.setObjectName("adoptedGlassButton")
                btn.installEventFilter(self)

                def _forward(checked: bool = False, original=btn) -> None:
                    original.click()

                def _sync_text(original=btn, mirror=glass) -> None:
                    try:
                        mirror.setText(original.text())
                    except RuntimeError:      # C++ 对象已销毁（窗口已经关了）
                        pass

                glass.clicked.connect(_forward)
                # ⚠ 文字是**点完之后**才被 Qt 改的（显示详情 ⇄ 隐藏详情），要等一拍再同步。
                glass.clicked.connect(lambda *_: QTimer.singleShot(0, _sync_text))
                self._adopted.append((btn, glass))
            self._sync_adopted_geometry()
        except Exception:      # noqa: BLE001 - 外观问题不该拦住弹框
            log.warning(T("「显示详情」按钮换成玻璃失败，保留 Qt 原样"), exc_info=True)

    def _sync_adopted_geometry(self) -> None:
        """让玻璃代理盖在原按钮上。

        ⚠⚠ 新造的子控件**默认是隐藏的**（Qt 规矩），不显式 `show()` 就是"按钮不见了"
          —— 第一版就踩了这个坑：原按钮被我抹成透明、代理没显示，于是整个
          「显示详情…」凭空消失。这里同时镜像**可见性**（Qt 在展开详情后自己会把
          原按钮藏起来，代理要跟着藏），而不是无脑 show。
        """
        for original, glass in self._adopted:
            try:
                visible = original.isVisible()
                glass.setVisible(visible)
                if not visible:
                    continue
                glass.setGeometry(original.geometry())
                glass.raise_()
            except RuntimeError:       # C++ 对象已销毁
                pass

    def eventFilter(self, obj, event) -> bool:  # noqa: N802 - Qt 命名
        # 原按钮被重新布局（展开/收起详情、窗口缩放）时，代理要跟着挪。
        if self._adopted and event.type() in (
            QEvent.Type.Move, QEvent.Type.Resize, QEvent.Type.Show,
        ):
            for original, _ in self._adopted:
                if obj is original:
                    self._sync_adopted_geometry()
                    break
        return super().eventFilter(obj, event)

    def _standard_result_for(self, clicked) -> int | None:
        """点了哪个自造按钮 → 对应的标准按钮值（没有对应就 None）。"""
        for flag, glass in self._std_buttons.items():
            if glass is clicked:
                return flag
        return None

    def _exec_modal(self) -> int:
        """真·进模态循环。

        ⚠ 单独一层只是为了给自检留一个**安全的接缝**：offscreen 下真的进模态会永久挂死，
          而把桩打在 `QDialog.exec` 上会动到 Qt 自己的类（它的 `exec` 是类型自有的
          描述符，删/改都容易留后患）。桩我们自己这一层就不会碰到 Qt。
        """
        return QDialog.exec(self)

    def exec(self) -> int:
        """`exec()` 的返回值要按**标准按钮**报（Qt 只认它自己造的按钮）。

        ⚠⚠ 我们换成了自造按钮 ⇒ Qt 的 `done()` 只能拿到 `NoButton(0)`，
          而调用点写的是 `box.exec() == int(StandardButton.Yes)`（删密钥的二次确认）
          —— 不自己还原，那个判断会永远为假（那就是"删不掉密钥"的静默故障）。
        """
        result = self._exec_modal()
        mapped = self._standard_result_for(self.clickedButton())
        self._exec_result = result if mapped is None else mapped
        return self._exec_result

    # --------------------------------------------------------------- 生命周期
    def showEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        if not getattr(self, "_backdrop_tried", False):
            self._backdrop_tried = True
            if _current_glass:
                enable_window_backdrop(self)
        self._grab_popup_backdrop()
        if self._shot is None:
            self._drop_backdrop()
        super().showEvent(event)
        apply_popup_chrome(self)
        # 「显示详情…」是 `setDetailedText` 时造的，也可能是在显示之后才设的 → 两头都试一次。
        self._adopt_qt_buttons()

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        # ⚠ 不调 super()：QSS 那条 `QDialog { background-color }` 会画一块不透明底
        #   （原来 QMessageBox 之所以是死灰盒，就是它）。
        painter = QPainter(self)
        self._paint_popup_glass(painter, radius=float(self.RADIUS))
        painter.end()

    # --------------------------------------------------------------- 静态 helper
    @staticmethod
    def _static(parent, icon, title, text, buttons=None, default=None) -> int:
        box = GlassMessageBox(parent)          # type: ignore[arg-type]
        box.setIcon(icon)
        if title:
            box.setWindowTitle(title)
        box.setText(text)
        box.setStandardButtons(
            QMessageBox.StandardButton.Ok if buttons is None else buttons
        )
        if default is not None:
            box.setDefaultButton(default)
        return box.exec()

    @staticmethod
    def information(parent, title, text, buttons=None, default=None) -> int:
        return GlassMessageBox._static(
            parent, QMessageBox.Icon.Information, title, text, buttons, default
        )

    @staticmethod
    def warning(parent, title, text, buttons=None, default=None) -> int:
        return GlassMessageBox._static(
            parent, QMessageBox.Icon.Warning, title, text, buttons, default
        )

    @staticmethod
    def critical(parent, title, text, buttons=None, default=None) -> int:
        return GlassMessageBox._static(
            parent, QMessageBox.Icon.Critical, title, text, buttons, default
        )

    @staticmethod
    def question(parent, title, text, buttons=None, default=None) -> int:
        return GlassMessageBox._static(
            parent, QMessageBox.Icon.Question, title, text, buttons, default
        )

    @staticmethod
    def about(parent, title, text) -> int:
        return GlassMessageBox._static(
            parent, QMessageBox.Icon.Information, title, text
        )



class GlassMenu(QMenu):
    """液态玻璃弹出菜单（菜单栏那七个下拉 + 下拉条目的右键菜单都走它）。

    **为什么 QMenu 得单独一套**：菜单是**独立顶层弹窗**，它的“身后”不是自己的环境
      背景，而是**主窗口背景里它正对着的那一块** —— 所以直接拿 owner 的
      `backdrop_image()` 按坐标裁一块出来（`_glass_source`）。这跟卡片 / 控件取景
      是同一个套路，只是坐标系要从「父控件 mapTo」换成「屏幕 → owner mapFrom」。

    ⚠ 三层结构与卡片**不同**：菜单窗口矩形要比玻璃面板大一圈（`SHADOW_PAD`）
      —— 顶层窗口的绘制同样被裁到窗口矩形内，不留边投影就画不出去（卡片那边是靠
      父窗口代画，弹窗没有父窗口可代画）。QSS 的 `QMenu { padding: 12px }` 让条目区
      内缩同样的距离，于是条目区正好落在玻璃面板上（见 `fluent_qss` 的说明）。

    ⚠ 菜单**不能**用 `QGraphicsDropShadowEffect`：它会把整个弹窗（含文字）先渲进
      离屏位图再叠加，在逐像素透明窗口里文字会被混合两次（对话框那边量过一次，
      用户看到的就是“文字撕裂”）。
    """

    RADIUS = MENU_RADIUS
    SHADOW_PAD = MENU_SHADOW_PAD
    SHADOW_OFFSET = MENU_SHADOW_OFFSET

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        # ⚠⚠ **透明属性必须在构造时设好，不能等 showEvent 里再设**。
        #   Qt 的 `setVisible(True)` 是「先创建原生窗口 → 再发 QShowEvent」
        #   （`show_helper()` 里 create()，之后才 sendEvent），所以 showEvent 里设已经晚了：
        #   窗口没带 WS_EX_LAYERED 建出来，透明区就按“未擦除的后备缓冲区”显示成**纯黑**。
        #   用户看到的“菜单外一圈黑边”就是这个 —— 面板是自绘的所以只有那一圈黑。
        #   对照：`GlassDialog` 就是在 __init__ 里设的，所以对话框一直正常。
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        # ⚠ 必须**自己记住** owner：菜单的 `window()` 是它自己（顶层弹窗），
        #   跟 `window_backdrop(widget)` 那套拿不到主窗口的背景图。
        self._glass_owner = parent.window() if isinstance(parent, QWidget) else None
        # 弹窗整窗的“底”：弹出**之前**拍的那张屏幕快照（见 `_grab_screen_behind`）。
        self._shot: QImage | None = None
        self._shot_rect: QRect | None = None
        self.aboutToShow.connect(self._grab_screen_behind)
        self.aboutToShow.connect(self._apply_popup_chrome)
        self.aboutToHide.connect(self._drop_snapshot)

    def _apply_popup_chrome(self) -> None:
        """弹出**之前**就抹掉系统给弹窗画的边框 / 圆角（用户看到的“四边一圈框线”）。

        时机：`aboutToShow` 里句柄已经建好、窗口还没映射 —— 此时设属性，DWM 会在映射时采纳。
        ⚠ 实测放在 `showEvent` 或首帧里设都会被覆盖掉（仍然能抓到 `#c3c4c7` 的边线），
          所以这里再配上首帧后的递增延时重试兜底。
        """
        self._popup_chrome_done = False
        apply_popup_chrome(self)

    def showEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        # 属性已在 __init__ 设好（见那里的 ⚠⚠）。这里只在玻璃开着时**再确认一下**
        # （换主题后重新弹出的菜单）：非玻璃档**不改回 False** —— 那时 QSS 给的是
        # 不透明底、整窗被盖满，留着属性不会露黑底；改回 False 反而要重建窗口。
        if _current_glass:
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        super().showEvent(event)

    def _drop_snapshot(self) -> None:
        """关掉后把快照丢掉（它可能很大，而且下次弹出要重新拍）。"""
        self._shot = None
        self._shot_rect = None

    def _grab_screen_behind(self) -> None:
        """弹出**之前**把菜单可能出现的那块屏幕拍下来（弹窗整窗的底）。

        ⚠⚠ 为什么非要自己拍（用户 2026-10-27 报的"菜单外一圈黑边"）：
          这些弹窗窗口**不合成逐像素 alpha**。同一台机器上主窗口的玻璃能成立，
          是因为它走的是 **DWM Acrylic**（`DwmSetWindowAttribute(38,3)` +
          `DwmExtendFrameIntoClientArea`），而不是 Qt 的逐像素透明路径；
          弹窗两者都没有 → “没画到”的像素在屏幕上就是**纯黑**（实测那圈 alpha=0，
          而阴影本身是好的：最深处只有 alpha≈41 的淡灰）。
          于是整窗必须铺满 —— 而铺什么才看不出接缝？只能是**屏幕原来的样子**。
          （旧版菜单之所以没有这个问题：QSS 把**整个**矩形都涂了不透明色。）

        ⚠ 时机：`aboutToShow` 早于窗口映射（实测 `isVisible()` 还是 False）——
          此刻拍到的还是"弹窗之前"的画面 ✓；**但那时 geometry 还没定**
          （实测是 (0,0)），所以这里只拍一块**够大**的区域，
          真正裁剪留到 `paintEvent` 里按最终位置做（见 `_snapshot_base`）。
        """
        self._shot = None
        self._shot_rect = None
        # 排查开关（`tools/gui_smoke_test.py` 的右键崩溃子进程探针会用到它做 A/B）：
        # 设 ACB_NO_MENU_SNAPSHOT=1 就退回环境背景兜底，不拍屏幕。
        if os.environ.get("ACB_NO_MENU_SNAPSHOT"):
            return
        # 局部 import：跟本文件其它几处保持一致的写法（模块级不引 QApplication）。
        from PyQt6.QtWidgets import QApplication

        if QApplication.platformName() != "windows":
            return          # offscreen / 无窗口系统：拍不到，退回环境背景
        app = QApplication.instance()
        screen = self.screen() or (app.primaryScreen() if app is not None else None)
        if screen is None:
            return
        owner = self._glass_owner if isinstance(self._glass_owner, QWidget) else None
        if owner is not None and owner.isVisible():
            base = QRect(owner.mapToGlobal(QPoint(0, 0)), owner.size())
        else:
            base = screen.geometry()
        # 菜单也可能弹到主窗口之外（贴屏边时）。外扩 80px 够用；
        # 整屏抓实测 47ms，这个范围 ~20ms。
        got = snapshot_screen(base.adjusted(-80, -80, 80, 80), screen)
        if got is None:
            return
        self._shot, self._shot_rect = got

    def _snapshot_base(self, rect: QRect) -> QImage | None:
        """从快照里裁出 `rect`（控件坐标）那块 —— 就是弹窗身后的风景。

        ⚠⚠ **必须模糊**（用户 2026-10-27：“没发现撕裂吗？”）：
          快照是"弹窗出现之前"那一帧，与弹窗窗口**在屏幕上的实际落点**之间
          总可能有 **1px 级**的取整差（DPR 1.25 下 `x*1.25` 的小数部分会让
          `int()` 与 Qt 内部取整差一个设备像素）。差 1px 在**平坦**区域看不出来，
          但**内容边缘**（横线、文字）正好跨在弹窗边界上时就会错开一条缝 = 撕裂。
          模糊之后缝里的内容一软，1px 级的错位就看不出来了 ——
          而且"玻璃后面的东西是虚的"本来就该如此（磨砂）。
        """
        shot, region = self._shot, self._shot_rect
        if shot is None or region is None:
            return None
        target = QRect(self.mapToGlobal(rect.topLeft()), rect.size())
        piece = crop_snapshot(shot, region, target)
        if piece is not None and MENU_BASE_BLUR > 1:
            piece = blur_image(piece, MENU_BASE_BLUR)
            piece.setDevicePixelRatio(shot.devicePixelRatio() or 1.0)
        return piece

    def _glass_source(self, panel: QRect) -> tuple[QImage | None, QPoint | None]:
        """菜单**背后**那一块环境背景：owner 的背景图 + 面板在 owner 里的左上角。"""
        owner = self._glass_owner
        getter = getattr(owner, "backdrop_image", None)
        if not callable(getter):
            return None, None
        backdrop = getter()
        if backdrop is None:
            return None, None
        # 面板左上角的**全局**坐标 → owner 客户区坐标。菜单弹到窗口外时这里会算出
        # 负值 / 超界，`paint_liquid_glass` 用边缘像素拉平（`_expand_to`），
        # 整块在外就退化成纯薄纱（不会崩）。
        origin = owner.mapFromGlobal(self.mapToGlobal(panel.topLeft()))
        # ⚠ owner 若是**对话框**（连接页里的下拉 / 右键菜单），它的背景图是
        #   外扩过一圈的抓屏快照（`_GlassPopupBase`）—— 原点要跟着平移，
        #   否则菜单里的玻璃会取到错位的风景。
        getoff = getattr(owner, "backdrop_origin", None)
        if callable(getoff):
            off = getoff()
            if isinstance(off, QPoint):
                origin += off
        return backdrop, origin

    def _opaque_base(self, backdrop: QImage | None, origin: QPoint | None) -> QImage:
        """弹窗**整窗**的不透明底的**兜底**：环境背景图，拿不到就用窗口底色。

        ⚠ 首选是 `_snapshot_base`（屏幕快照 = 真正的“身后风景”）；
          这条只是拿不到快照（offscreen / 截图失败）时的降级 —— 它是**有接缝的**：
          环境背景里没有卡片 / 菜单带那些内容，所以弹窗周围会显出一圈色差。
          宁可这样也不要黑边。
        """
        size = self.size()
        if backdrop is not None and origin is not None:
            want = QRect(origin, size)
            got = want.intersected(backdrop.rect())
            if not got.isEmpty():
                src = backdrop.copy(got)
                # 贴边（弹到窗口外）：用最外一列/行像素把缺的部分拉平，
                # 否则那一块就是"没画到"→ 又是黑的。
                return src if got == want else _expand_to(src, got, want)
        tint = window_tint(_current_dark, _current_glass)
        tint.setAlpha(255)
        out = QImage(max(1, size.width()), max(1, size.height()),
                     QImage.Format.Format_ARGB32_Premultiplied)
        out.fill(tint)
        return out

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        if not glass_enabled():
            # 非玻璃：走原来的不透明圆角盒（QSS 负责），别把透明属性留在身上。
            super().paintEvent(event)
            return
        pad = self.SHADOW_PAD
        panel = QRect(0, 0, max(1, self.width() - 2 * pad), max(1, self.height() - 2 * pad))
        painter = QPainter(self)
        # ① 先把**整窗**铺满（不透明底）—— 见 `_grab_screen_behind` 的 ⚠⚠。
        #    首选屏幕快照（= 真正的“身后风景”，没有接缝），拿不到再退回环境背景。
        backdrop, origin = self._glass_source(self.rect())
        base = self._snapshot_base(self.rect())
        # ⚠⚠ 铺满要**多给 1 逻辑像素**：125% 缩放下 150 逻辑像素 = 187.5 设备像素，
        #   按 (0,0) 原点画只盖到 187.5 → 最右一列只覆盖半格 → 屏幕上就是**一条纯黑**
        #   （弹窗不合成逐像素 alpha，"没画到" = 黑）。以前这条黑边正好被 **DWM 的窗口边框**
        #   盖住，把边框抹掉（`apply_popup_chrome`）之后就露出来了 —— 实测右边那一列
        #   从 `#b1b2b2` 变成 `#000000`，跳变 242 灰阶。拉伸 1px 只有 0.7%，看不出来。
        img = base if base is not None else self._opaque_base(backdrop, origin)
        painter.drawImage(QRectF(0.0, 0.0, self.width() + 1.0, self.height() + 1.0), img)
        # ② 再画投影与玻璃面板：平移到面板原点，后面都用「面板本地坐标」——
        #    `refracted_patch` 要求 rect 从 (0,0) 开始（它按 rect.size() 建图）。
        painter.translate(pad, pad)
        paint_panel_shadow(
            painter,
            panel,
            owner=self,
            radius=float(self.RADIUS),
            dpr=self.devicePixelRatioF() or 1.0,
            pad=pad,
            offset=self.SHADOW_OFFSET,
            alpha=MENU_SHADOW_ALPHA_DARK if _current_dark else MENU_SHADOW_ALPHA_LIGHT,
        )
        paint_liquid_glass(
            painter,
            panel,
            dark=_current_dark,
            radius=float(self.RADIUS),
            backdrop=backdrop,
            origin=None if origin is None else origin + QPoint(pad, pad),
            tint_alpha=MENU_VEIL_LIGHT if not _current_dark else None,
            owner=self,
            params=TIER_MENU,
        )
        painter.end()
        # 玻璃已经铺在下面了，这里只让 QSS 画条目文字 / 选中薄纱 / 分隔线。
        super().paintEvent(event)
        # 系统边框 / 圆角在这里再抹一次（showEvent 里设会被覆盖，见那里的注释）。
        # `_popup_chrome_done` 保证每次弹出只做两轮：首帧 + 一次延时重试。
        if not getattr(self, "_popup_chrome_done", True):
            self._popup_chrome_done = True
            apply_popup_chrome(self)
            # ⚠ 只能用两参数形式：PyQt6 没有 `singleShot(ms, 上下文对象, 函数)` 这个重载
            #   （实测直接 TypeError → paintEvent 抛异常 → 进程 0xC0000409 崩）。
            #   重试到 600ms：DWM 在某些时序下会把窗口边框重新套上（实测弹完 200ms 后再设才生效）。
            #   菜单若已销毁，`apply_popup_chrome` 里的 try/except 接住 RuntimeError。
            for delay in (60, 180, 400, 650):
                QTimer.singleShot(delay, lambda: apply_popup_chrome(self))


def apply_mica(window) -> bool:
    """尽力给窗口套上 Windows 11 的 Mica 云母背景。返回是否成功。

    ⚠ **当前未接线**（`run_app` 不再调它）：云母要看得见，窗口表面必须带 alpha，
    而那会带来文字重影与底色发灰（见 UI_DESIGN.md §4.3 的玻璃实现）。
    保留这个函数是为了将来做 C2（自绘标题栏）时再试一次。

    DwmSetWindowAttribute 是 Windows 11（build ≥ 22000）的半公开 API，
    旧系统没有它。这里用 ctypes 直调，任何一步失败都静默降级为纯色背景。
    成功之后，调用方应把主窗口中央控件的背景设为透明，让云母透出来；
    卡片保持不透明，保证文字可读。
    """
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        from ctypes import wintypes

        build = int(sys.getwindowsversion().build or 0)
        if build < 22000:
            return False

        # 未导出的常量：DWMWA_SYSTEMBACKDROP_TYPE = 38；DWMSBT_MAINWINDOW = 2。
        dwmapi = ctypes.WinDLL("dwmapi")
        hwnd = int(window.winId())
        dwmapi.DwmSetWindowAttribute(
            wintypes.HWND(hwnd),
            ctypes.c_uint(38),
            ctypes.byref(ctypes.c_int(2)),
            ctypes.sizeof(ctypes.c_int),
        )
        return True
    except Exception:
        return False


def apply_popup_chrome(window) -> bool:
    """让**系统别给弹窗画边框 / 圆角**（用户 2026-10-27：“菜单框线仍未消除”）。

    实测（`build/probe_menu_real.py` 抓真实屏幕）：
      · 我们自己的渲染里边界像素是**均匀的**（`menu.grab()` 里 `0..4` 全同色）；
      · 但屏幕上**四边各有一条 1px 灰线，正好压在弹窗窗口外缘**：
        左 `x=31:#f7f9fd → 32:#c3c4c7 → 33:#f7f9fd`（单像素跳变 **53** 灰阶）、
        上 `y=33:#b8babb`（60）、右 `x=219:#b1b2b2`（65）、下 `y=178:#c1c3c5`（40）。
      所以它是**系统画在窗口装饰层上的**，不是我们画的 —— 主窗口早就设了
      `DWMWA_BORDER_COLOR(34)`，弹窗从来没设过，只有弹窗有这条框。

    设置的属性（旧系统没有的会静默失败）：
      · 34 BORDER_COLOR = 0xFFFFFFFE (COLOR_NONE)：抹掉那 1px 系统边框。

    ⚠ 不要顺手去设 33（圆角偏好）：实测它会把窗口框架重新套一遍，
      边框又回到默认的灰线（用户看到的那圈框就是它）。只设 34 就够，别动其它。
      验证：把 34 临时设成纯红 `0x000000FF`，屏幕上那条 1px 线会变红 → 确认是它在画；
      再设成 `0xFFFFFFFE` 后，该位置的颜色与周边完全一致（线消失）。

    ⚠ 必须在**原生句柄存在之后**调（`showEvent` 里），且只在真正的 windows 平台插件下动
      DWM —— offscreen 的 `winId()` 是假句柄，喂给 DwmSetWindowAttribute 直接 0xC0000005。
    """
    if sys.platform != "win32":
        return False
    try:
        import ctypes

        # ⚠⚠ `QApplication` 必须**在函数里**导入：本模块顶层没有它
        #   （`apply_window_chrome` 也是这么写的）。漏了就是 `NameError` →
        #   被下面的 except 吞掉 → 函数一直返回 False，而屏幕上那条系统边框照样在
        #   （我为此白跑了好几轮实测，别再把这段 import 删了）。
        from PyQt6.QtWidgets import QApplication

        if QApplication.instance() is None or QApplication.platformName() != "windows":
            return False

        # ⚠ 用 `ctypes.windll.dwmapi` + `c_void_p(hwnd)` 这个**已验证可用**的写法：
        #   之前用 `WinDLL("dwmapi")` + `wintypes.HWND(...)` 实测返回非 0（调用失败），
        #   同一个句柄换回这种写法就 hr=0。别改回去。
        hwnd = int(window.winId())
        border = ctypes.c_uint(0xFFFFFFFE)  # DWMWA_COLOR_NONE
        hr = ctypes.windll.dwmapi.DwmSetWindowAttribute(
            ctypes.c_void_p(hwnd),
            ctypes.c_uint(34),
            ctypes.byref(border),
            ctypes.sizeof(border),
        )
        window._popup_chrome_hr = int(hr)  # noqa: SLF001 - 诊断用（探针会打印）
        return hr == 0
    except Exception as exc:  # pragma: no cover - 旧系统 / 非 DWM 环境
        try:
            window._popup_chrome_hr = f"异常: {exc!r}"  # noqa: SLF001
        except Exception:
            pass
        return False


def apply_window_chrome(window, dark: bool) -> bool:
    """把**原生标题栏**也套进主题（UI_DESIGN.md §4.2，方案 C1）。

    设置的 DWM 属性（旧系统没有的会静默失败，观感降级为系统默认）：
      · 20 IMMERSIVE_DARK_MODE —— 深色主题下把标题栏画成深色（Win10 1809+）；
      · 35 CAPTION_COLOR / 36 TEXT_COLOR —— 标题栏底色与文字色随主题（Win11 22000+）；
      · 34 BORDER_COLOR —— 窗口边框色随主题。

    ⚠ 调用点必须在**原生窗口句柄存在之后**（`run_app` 里 `apply_mica` 之后）或
    主题切换时；不要在 `MainWindow.__init__` 里调 —— 提前创建句柄会破坏
    `set_app_user_model_id()` 的任务栏身份（它必须早于任何窗口创建）。
    """
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        from ctypes import wintypes

        # ⚠ 只在**真正的 windows 平台插件**下动 DWM：自检与 tools/*.py 用
        #   QT_QPA_PLATFORM=offscreen 运行，那时 `winId()` 给的是假句柄，
        #   把它喂给 DwmSetWindowAttribute 会直接触发 0xC0000005 访问冲突
        #   （实测：tools/text_clip_scan.py 崩过）。
        from PyQt6.QtWidgets import QApplication

        if QApplication.instance() is None or QApplication.platformName() != "windows":
            return False

        dwmapi = ctypes.WinDLL("dwmapi")
        hwnd = wintypes.HWND(int(window.winId()))

        immersive = ctypes.c_int(1 if dark else 0)
        dwmapi.DwmSetWindowAttribute(
            hwnd, ctypes.c_uint(20), ctypes.byref(immersive), ctypes.sizeof(immersive)
        )
        if _current_glass:
            # 玻璃开着时标题栏已经由 DWM 铺上同一块材质（`DwmExtendFrameIntoClientArea`）——
            # 但实测在部分版本上标题栏仍是系统底色，所以这里再显式给一组**与玻璃同调**
            # 的颜色（而不是系统默认的浅灰），免得上下两截“格格不入”（用户反馈）。
            caption = 0x002A2422 if dark else 0x00F4EFED  # COLORREF = 0x00BBGGRR
            text_color = 0x00FFFFFF if dark else 0x001B1B1B
            window_border = 0x00403A3A if dark else 0x00E8E0DC
            for attribute, color in ((35, caption), (36, text_color), (34, window_border)):
                value = ctypes.c_uint(color)
                dwmapi.DwmSetWindowAttribute(
                    hwnd, ctypes.c_uint(attribute), ctypes.byref(value), ctypes.sizeof(value)
                )
            return True
        # COLORREF 是 0x00BBGGRR —— 本组全是灰阶，字节序不影响结果。
        caption = 0x00202020 if dark else 0x00F3F3F3
        text_color = 0x00FFFFFF if dark else 0x001B1B1B
        window_border = 0x003D3D3D if dark else 0x00E0E0E0
        for attribute, color in ((35, caption), (36, text_color), (34, window_border)):
            value = ctypes.c_uint(color)
            dwmapi.DwmSetWindowAttribute(
                hwnd, ctypes.c_uint(attribute), ctypes.byref(value), ctypes.sizeof(value)
            )
        return True
    except Exception:
        return False


# ============================================================================
# 玻璃 tooltip（用户 2026-10-18：“缩略图 tooltip 是黑底方块，跟玻璃风格完全不搭”）
# ============================================================================
class GlassToolTip(QWidget):
    """**自绘**的玻璃 tooltip —— 替代 Qt 原生 `QToolTip`。

    为什么不能只改 QSS
    ------------------
    全局 QSS 里**本来就有** `QToolTip { background-color: ...; border-radius: 10px; }`
    （见 `fluent_qss`），但实测 `QToolTip.palette()` 在深色主题下仍是
    **`Window=#ffffe1`（Windows 系统默认淡黄）** —— 说明**原生 tooltip 窗口不吃 QSS**。
    它在 Windows 上是一个独立的 `WS_POPUP` 窗口，样式由系统主题决定，
    所以"改 QSS"这条路在这里是死路（那条 QSS 对其它控件仍有意义，保留）。

    做法
    ----
    普通的 `QWidget` + `Qt.ToolTip` 窗口类型 + 无边框 + 半透明背景，
    用 `paint_floating_glass` 画**与卡片同一套**玻璃（圆角 / 描边 / 高光 / 阴影），
    文字用主题正文色。`paint_floating_glass` 是卡片 / 对话框 / 悬浮栏共用的那一份，
    所以这里不会出现"tooltip 另调一套颜色"的问题。

    ⚠ 与 `_GlassPopupBase` 的区别：那个是**对话框**（要抓屏快照当背景），
      开销大（一次全屏截图）。tooltip 出现得极其频繁（悬停即出），
      **不能**每次抓屏 —— 这里用 `backdrop=False`（不模糊身后内容，
      只有玻璃面 + 描边 + 内高光），视觉上仍是同一族的玻璃，
      但开销只有一次自绘。
    """

    RADIUS = 10
    PAD_X = 10
    PAD_Y = 6
    #: 光标右下偏移，与系统 tooltip 习惯一致（别正好压在指针上）
    OFFSET = QPoint(14, 20)

    _instance: "GlassToolTip | None" = None

    def __init__(self) -> None:
        super().__init__(None, Qt.WindowType.ToolTip | Qt.WindowType.FramelessWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        # ⚠ 透明属性必须在**构造时**设（与 `_GlassPopupBase` 同一条坑：
        #   在 showEvent 里设已经晚了，窗口没带 WS_EX_LAYERED，没画到的地方是纯黑）。
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self._text = ""

    # ---------------------------------------------------------------- 单例
    @classmethod
    def instance(cls) -> "GlassToolTip":
        if cls._instance is None:
            cls._instance = GlassToolTip()
        return cls._instance

    # ---------------------------------------------------------------- 显示
    @classmethod
    def show_text(cls, global_pos: QPoint, text: str) -> None:
        """在 `global_pos`（通常是光标位置）附近显示 `text`。空文本 = 隐藏。"""
        if not text:
            cls.hide_now()
            return
        tip = cls.instance()
        tip._text = text
        tip._relayout()
        screen = QApplication.screenAt(global_pos) or QApplication.primaryScreen()
        pos = global_pos + cls.OFFSET
        if screen is not None:
            # 别跑出屏幕右/下边
            geo = screen.availableGeometry()
            if pos.x() + tip.width() > geo.right():
                pos.setX(max(geo.left(), global_pos.x() - tip.width() - 8))
            if pos.y() + tip.height() > geo.bottom():
                pos.setY(max(geo.top(), global_pos.y() - tip.height() - 8))
        tip.move(pos)
        tip.show()
        tip.raise_()
        tip.update()

    @classmethod
    def hide_now(cls) -> None:
        if cls._instance is not None:
            cls._instance.hide()

    # ------------------------------------------------------------ 布局/绘制
    def _relayout(self) -> None:
        metrics = self.fontMetrics()
        rect = metrics.boundingRect(
            0, 0, 520, 4000, int(Qt.TextFlag.TextWordWrap), self._text
        )
        self.resize(rect.width() + 2 * self.PAD_X, rect.height() + 2 * self.PAD_Y)

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        # 与卡片同族的一份玻璃（不抓屏、不模糊：tooltip 出现太频繁）
        paint_floating_glass(
            self, painter, radius=float(self.RADIUS),
            tint_alpha=CARD_VEIL_LIGHT if not _current_dark else 0,
            shadow=False, backdrop=False,
        )
        painter.setPen(QColor(theme_text_color()))
        painter.drawText(
            self.rect().adjusted(self.PAD_X, self.PAD_Y, -self.PAD_X, -self.PAD_Y),
            int(Qt.TextFlag.TextWordWrap) | int(Qt.AlignmentFlag.AlignLeft)
            | int(Qt.AlignmentFlag.AlignVCenter),
            self._text,
        )
        painter.end()


def install_glass_tooltip_filter(widget: QWidget, text: Callable[[], str]) -> None:
    """给 `widget` 装上**玻璃 tooltip**（替代原生 `setToolTip`）。

    `text` 是个**取文本的函数**（不是固定字符串）：照片条的名字来自缩略图对象，
    拖到一半可能变；用回调能保证每次悬停都拿到当下正确的值。

    实现：`ToolTip` 事件由 Qt 在悬停时发给控件 ⇒ 我们在 `event()` 里截住它，
    自己弹 `GlassToolTip`、并**返回 True** 吞掉原事件（不让原生 tooltip 出来）。
    离开/按下时 Qt 会发 `Leave` / `ToolTip` 空串，那时隐藏。
    """
    def _event_filter(widget_ref, event) -> bool:
        try:
            kind = event.type()
        except RuntimeError:
            return False
        if kind == QEvent.Type.ToolTip:
            pos = QCursor.pos()
            GlassToolTip.show_text(pos, text() or "")
            return True
        if kind in (QEvent.Type.Leave, QEvent.Type.Hide,
                    QEvent.Type.MouseButtonPress):
            GlassToolTip.hide_now()
        return False

    class _Filter(QObject):
        def eventFilter(self, obj, event):  # noqa: N802 - Qt 命名
            return _event_filter(widget, event)

    flt = _Filter(widget)
    widget.installEventFilter(flt)
    # ⚠ 必须挂住引用：`QObject` 被 GC 掉过滤器就失效了（本项目的经典坑）。
    _TOOLTIP_FILTERS.append(flt)

    # ⚠⚠ 表必须随控件析构**减员**。照片条每次重建（打开/切换/保存/取消）都会给
    #   N 个缩略图各装一个过滤器，**只加不减**就是一条稳定泄漏：`_Filter` 的闭包
    #   还攥着已被删除的 widget 引用。用户"打开一批 → 逐张编辑保存"的日常流程
    #   一天能重建几十次，实测一次重建 +21 项、永不释放。
    def _forget(*_args) -> None:
        try:
            _TOOLTIP_FILTERS.remove(flt)
        except (ValueError, RuntimeError):
            pass

    widget.destroyed.connect(_forget)


_TOOLTIP_FILTERS: list = []
