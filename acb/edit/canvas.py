# -*- coding: utf-8 -*-
"""图像画布：把一张 `QImage` 画在控件中央，支持 适应窗口 / 1:1 / 缩放 / 拖拽平移。

【为什么自绘，而不是 `QLabel.setPixmap`】
1. **性能**：`QLabel` 每帧换图要走 `QPixmap.fromImage`——本机实测 1K/2K/4K =
   0.46 / 1.83 / **6.74** ms；而 `QPainter.drawImage` 是 0.06 / 0.06 / 0.05 ms
   **且与分辨率无关**。这一条是整个编辑器"拖动跟手"的地基（见第四轮实测）。
2. **缩放/平移只在必要时重采样**：`QLabel` 每次都由 Qt 重新拉伸，控制不了。
3. **可扩展**：后面要在画布上叠蒙版轮廓、曲线、裁切框——`QLabel` 没有绘制层。

【坐标约定（改之前先读）】
  · `_zoom`   图像像素 → 控件逻辑像素 的倍率（1.0 = 1:1）；
  · `_offset` 图像**左上角**在控件里的位置（逻辑 px）；
  · 以光标为锚点缩放（`_zoom_about`）——否则滚轮缩放时画面会往左上角乱跑，
    这是图像编辑器的通病，必须在第一版就做对。
  · 平移用**拖拽时累积的增量**（不重算命中点），否则"按下点 − 偏移"的误差会累积成漂移。

【与项目硬约束的关系】
  · 本控件**没有任何按钮**（避免触发"按钮全量"自检用例）——导航按钮在 R 页导轨上，
    由 `RawPage` 转调本控件的 `zoom_in/zoom_out/fit/actual_size`；
  · 本控件**没有面向用户的文案**（状态提示走 `sig_hint` → 状态栏），故不牵动 i18n。
"""
from __future__ import annotations

import time

from PyQt6.QtCore import QPoint, QPointF, QRect, QRectF, Qt, pyqtSignal
from PyQt6.QtGui import QImage, QPainter, QWheelEvent
from PyQt6.QtWidgets import QWidget

# 缩放上下限：0.05 = 缩到 1/20（看清整幅构图），8.0 = 放到 800%（看清像素）。
ZOOM_MIN = 0.05
ZOOM_MAX = 8.0
# 滚轮每格的缩放系数。1.25 是图像软件的常用手感（每格换 25%）。
WHEEL_STEP = 1.25
# 相对 1:1 的判定容差：浮点比较不能用 ==，否则"回到 1:1"永远判不中。
ONE_TO_ONE_EPS = 1e-3

#: 平移信号的最小间隔（秒）—— 拖拽是高频事件，别把渲染线程打爆
MOVE_EMIT_INTERVAL = 0.08


class ImageCanvas(QWidget):
    """把 `QImage` 画在中央的最小画布。

    对外接口：
      · `set_image(img)`     换图（`None` = 清空回到空状态）；首张自动适应窗口；
      · `clear()`            回到空状态；
      · `fit_to_view()`      适应窗口（整幅可见）；
      · `actual_size()`      1:1（一个图像像素 = 一个逻辑像素）；
      · `zoom_in()/zoom_out()` 以视图中心为锚点缩放；
      · `set_zoom(z, anchor=None)` 直接设倍率；
      · `has_image()` / `zoom()` / `image()` 查询；
      · `sig_view_changed(float)` 倍率变化（R 页可据此更新提示）。
    """

    sig_view_changed = pyqtSignal(float)
    #: **平移**信号（2026-10-18 P0）：`sig_view_changed` 只在缩放时发，
    #:  平移不发 ⇒ 1:1 叠加层永远不知道视口移到了没渲染的区域。
    sig_view_moved = pyqtSignal()
    # 视图工具变化（`"none"` / `"zoom_in"` / `"zoom_out"` / `"pan"`）。
    # R 页据此更新的状态提示；导轨按钮也可据此同步自己的 checked 态。
    sig_tool_changed = pyqtSignal(str)

    #: 合法工具名（**互斥且可空**：`none` = 传统行为，滚轮缩放 + 左键拖动平移）
    TOOLS: tuple[str, ...] = ("none", "zoom_in", "zoom_out", "pan")
    #: 单击判定阈值（逻辑 px）：按下到松手位移 ≤ 这个值算"单击"，> 算拖动。
    #   4px 是桌面软件的常见值 —— 手抖 1–2px 不该被当成拖动。
    CLICK_SLOP = 4

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("imageCanvas")
        # 画布自己不做背景（卡片已经是玻璃），但必须**接收鼠标**才能拖拽。
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, False)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)

        self._image: QImage | None = None
        self._zoom: float = 1.0
        self._last_move_emit: float = 0.0
        self._offset: QPointF = QPointF(0.0, 0.0)
        # 拖拽平移的临时状态（鼠标三键里只用左键；中键也支持，符合图像软件习惯）。
        self._dragging = False
        self._drag_last: QPoint = QPoint()
        # --- 视图工具（ACR 式模态工具，用户 2026-10-18 要求）---
        # 三态 + 可空：`none` 时完全是传统行为（滚轮缩放、左键拖动平移）。
        # 选了 zoom_in/zoom_out/pan 之后，左键变成"执行这个工具"，
        # 再点一次同一按钮或按 Esc 回到 `none`。
        self._tool: str = "none"
        # 本次左键按下的起点与累计位移（用来区分"单击"与"拖动"）
        self._press_pos: QPoint = QPoint()
        self._press_button = None
        self._moved_px: int = 0
        # 拖动过程中是否真的开始平移了（只有越过了 `CLICK_SLOP` 才开始）
        self._pan_started = False
        # 空格 = **临时平移**（松开恢复原工具，行业习惯，给蒙版预留）
        self._space_held = False
        # 滚轮角色：`"zoom"`（默认，画布自己缩放）| `"custom"`（由蒙版层等消费）。
        # ⚠ 现在**只留接口**，默认行为一字不改；蒙版模式置 custom 后画布不再缩放。
        self._wheel_role: str = "zoom"
        # 「视野模式」：True = 当前是**适应窗口**模式，False = 用户手动定过视野。
        #
        # ⚠⚠ 这个标志踩过一次坑（2026-10-18 用户报"窗口全屏时图片不随之放大"）：
        #   旧实现叫 `_need_fit`，`fit_to_view()` 结尾把它置 **False** —— 于是**第一次
        #   适应窗口之后它就永远为假**，`resizeEvent` 只走 `_clamp_offset()`，
        #   倍率再也不重算 ⇒ 窗口/全屏放大时画面不跟着放大。
        #   根因是同一个布尔量被当成了两种意思：①"换图后还没适应过"（一次性）
        #   与 ②"当前处于适应窗口模式"（持续状态）。两者冲突时以②为准。
        #   ⇒ 语义定为**模式**：`fit_to_view()` 保持为 True，只有用户主动缩放
        #   （`set_zoom` / `actual_size`）才置 False。
        self._fit_mode = True

    # ------------------------------------------------------------------ 数据
    def image(self) -> QImage | None:
        return self._image

    def has_image(self) -> bool:
        return self._image is not None and not self._image.isNull()

    def set_image(self, image: QImage | None) -> None:
        """换图。`None` 等价于 `clear()`（R 页空状态就是这么切的）。"""
        if image is None or image.isNull():
            self.clear()
            return
        self._image = image
        if self._fit_mode:
            self.fit_to_view()
        else:
            # 视野不动，但要保证图仍在可视区内（换尺寸不同来源的图时）。
            self._clamp_offset()
            self.update()

    def clear(self) -> None:
        self._image = None
        self._zoom = 1.0
        self._offset = QPointF(0.0, 0.0)
        self._fit_mode = True
        self.sig_view_changed.emit(self._zoom)
        self.update()

    # ------------------------------------------------------------------ 视野
    def zoom(self) -> float:
        return self._zoom

    def fit_to_view(self) -> None:
        """适应窗口：整幅可见，居中。留 `MARGIN` 的呼吸位，避免图贴死在边框上。"""
        if not self.has_image():
            return
        assert self._image is not None
        avail_w = max(1, self.width() - 2 * self.MARGIN)
        avail_h = max(1, self.height() - 2 * self.MARGIN)
        iw = max(1, self._image.width())
        ih = max(1, self._image.height())
        self._set_zoom_raw(min(avail_w / iw, avail_h / ih))
        self._center()
        # ⚠ 这里**要**把模式置回「适应窗口」：用户点"适应窗口"就是在声明这个意图，
        #   此后窗口尺寸变化要跟着重算（见 `__init__` 的说明与 `resizeEvent`）。
        #   （反例：只"不清"它是不够的 —— 用户先 1:1 再点适应，模式会停在手动态。）
        self._fit_mode = True
        self.update()

    def actual_size(self) -> None:
        """1:1：一个图像像素 = 一个逻辑像素。"""
        if not self.has_image():
            return
        self._set_zoom_raw(1.0)
        self._center()
        self._fit_mode = False
        self.update()

    def zoom_in(self) -> None:
        self.set_zoom(self._zoom * WHEEL_STEP)

    def zoom_out(self) -> None:
        self.set_zoom(self._zoom / WHEEL_STEP)

    def set_zoom(self, zoom: float, anchor: QPointF | None = None) -> None:
        """以 `anchor`（控件坐标，缺省 = 视图中心）为锚点缩放。"""
        if not self.has_image():
            return
        anchor = anchor if anchor is not None else QPointF(self.width() / 2.0, self.height() / 2.0)
        old = self._zoom
        new = self._clamp_zoom(zoom)
        if abs(new - old) < 1e-9:
            return
        # 锚点在图像坐标里的位置在缩放前后必须保持不变：
        #   img_pt = (anchor - offset) / old_zoom
        #   new_offset = anchor - img_pt * new_zoom
        img_x = (anchor.x() - self._offset.x()) / old
        img_y = (anchor.y() - self._offset.y()) / old
        self._set_zoom_raw(new)
        self._offset = QPointF(anchor.x() - img_x * new, anchor.y() - img_y * new)
        self._clamp_offset()
        self._fit_mode = False
        self.update()

    # 适应窗口时四周留出的呼吸位（逻辑 px）。16 的网格倍数，与卡片内边距同族。
    MARGIN = 16

    def _emit_view_moved(self) -> None:
        """平移后通知上层（**带节流**：拖拽时每帧都发会把渲染线程打爆）。

        ⚠ 节流用单调时钟，不依赖 Qt 定时器 —— 拖拽是高频事件，
          定时器反而会引入延迟。
        """
        now = time.monotonic()
        if now - self._last_move_emit < MOVE_EMIT_INTERVAL:
            return
        self._last_move_emit = now
        self.sig_view_moved.emit()

    def _clamp_zoom(self, zoom: float) -> float:
        return max(ZOOM_MIN, min(ZOOM_MAX, float(zoom)))

    def _set_zoom_raw(self, zoom: float) -> None:
        self._zoom = self._clamp_zoom(zoom)
        self.sig_view_changed.emit(self._zoom)

    def _center(self) -> None:
        if not self.has_image():
            return
        assert self._image is not None
        w = self._image.width() * self._zoom
        h = self._image.height() * self._zoom
        self._offset = QPointF((self.width() - w) / 2.0, (self.height() - h) / 2.0)

    def _clamp_offset(self) -> None:
        """别把图拖到完全看不见（允许露边，但不能整幅跑出视口）。

        规则：图像至少要有 `KEEP_VISIBLE` 个像素留在视口内；比视口小的方向直接居中。
        """
        if not self.has_image():
            return
        assert self._image is not None
        w = self._image.width() * self._zoom
        h = self._image.height() * self._zoom
        keep = 48.0
        if w <= self.width():
            self._offset.setX((self.width() - w) / 2.0)
        else:
            self._offset.setX(min(self.width() - keep, max(keep - w, self._offset.x())))
        if h <= self.height():
            self._offset.setY((self.height() - h) / 2.0)
        else:
            self._offset.setY(min(self.height() - keep, max(keep - h, self._offset.y())))
        # ⚠ 平移后必须通知上层：1:1 叠加层要为新视口请求瓦片（P0 修复）。
        self._emit_view_moved()

    # ------------------------------------------------------------------ 绘制
    def paintEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        painter = QPainter(self)
        try:
            if not self.has_image():
                return
            assert self._image is not None
            w = self._image.width() * self._zoom
            h = self._image.height() * self._zoom
            target = QRectF(self._offset.x(), self._offset.y(), w, h)
            # ⚠⚠ **画布这一层永远开平滑**（2026-10-18 P0 修复）。
            #
            # 原来的写法是「恰好 1:1 时关掉平滑，让用户看到真实像素」—— 这条约定
            # **只对"像素就是图像像素"的那一层成立**，也就是 `HighResOverlay`
            # （全分辨率瓦片）。但画布上装的是 **2048 预览层**（实测 1367×2048，
            # 只有原图 1/3 边长）：
            #   · zoom=1.0 时最近邻放大 3 倍 ⇒ 3×3 方块；2.5x 屏上 ≈7.5 设备像素，
            #     与用户截图里"约 8 个设备像素的方块噪点"完全吻合；
            #   · 叠加层还没渲染好 / 平移进未渲染区时，露出的就是这层马赛克。
            # 所以"1:1 看真实像素"必须由叠加层负责，**画布这层无条件平滑**。
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
            painter.drawImage(target, self._image)
        finally:
            # ⚠ `QPainter` 不 end 会带着未提交的绘制状态析构 —— 本项目 §9 记过
            #   这类崩法（退出期析构顺序），一律显式 end。
            painter.end()

    # ------------------------------------------------------------------ 工具
    def tool(self) -> str:
        """当前视图工具：`none` / `zoom_in` / `zoom_out` / `pan`。"""
        return self._tool

    def set_tool(self, name: str) -> None:
        """切入某个视图工具（`none` = 回到默认行为）。

        ⚠ 移动端/桌面图像软件的**模态工具**语义：选了"放大"之后，左键点击画布
          才缩放；拖动仍是平移；再点同一个按钮（或 Esc）退出。
          这是给**蒙版**让路 —— 蒙版模式下滚轮=画笔大小、左键拖动=画，
          必须能随时切到缩放/平移，否则冲突（用户 2026-10-18 原话）。

        ⚠ 切工具**不动视野**：不缩放、不居中、不改 `_fit_mode`。
          用户选的工具是"接下来怎么操作"，不是"现在把图怎么摆"。
        """
        if name not in self.TOOLS:
            name = "none"
        if name == self._tool:
            return
        self._tool = name
        # 换工具时把拖拽状态清干净：否则拖到一半换工具，松手事件会落到新工具头上
        self._dragging = False
        self._pan_started = False
        self._press_button = None
        self._apply_tool_cursor()
        self.sig_tool_changed.emit(self._tool)

    def set_wheel_role(self, role: str) -> None:
        """滚轮归属：`"zoom"`（默认）| `"custom"`（蒙版层等自己消费）。

        ⚠ **只留接口**：默认 `"zoom"` 与改动前行为完全一致。
          蒙版模式把它置 `"custom"` 后，画布不再处理滚轮（事件交给父/蒙版层）。
        """
        self._wheel_role = "custom" if role == "custom" else "zoom"

    def wheel_zooms(self) -> bool:
        return self._wheel_role == "zoom"

    def set_space_held(self, held: bool) -> None:
        """空格按下/松开 —— 按下期间左键拖动 = 临时平移（松开恢复原工具）。"""
        held = bool(held)
        if held == self._space_held:
            return
        self._space_held = held
        self._apply_tool_cursor()

    def _apply_tool_cursor(self) -> None:
        """按当前（含空格临时态）工具设置光标。"""
        if self._space_held:
            shape = Qt.CursorShape.OpenHandCursor
        elif self._tool == "zoom_in":
            shape = Qt.CursorShape.CrossCursor
        elif self._tool == "zoom_out":
            shape = Qt.CursorShape.CrossCursor
        elif self._tool == "pan":
            shape = Qt.CursorShape.OpenHandCursor
        else:
            shape = Qt.CursorShape.ArrowCursor
        self.setCursor(shape)

    def _effective_tool(self) -> str:
        """实际生效的工具：空格按住时**临时变成 pan**（松开自动恢复）。"""
        return "pan" if self._space_held else self._tool

    # ------------------------------------------------------------------ 交互
    def wheelEvent(self, event: QWheelEvent) -> None:  # noqa: N802 - Qt 命名
        # ⚠ 滚轮归属可被外部接管（蒙版模式：滚轮=画笔大小）。
        #   默认 `"zoom"`，行为与改动前**逐行相同**。
        if self._wheel_role != "zoom":
            event.ignore()
            return
        if not self.has_image():
            return
        steps = event.angleDelta().y() / 120.0
        if steps == 0:
            return
        self.set_zoom(self._zoom * (WHEEL_STEP ** steps), QPointF(event.position()))
        event.accept()

    def mousePressEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        if not self.has_image():
            return
        button = event.button()
        if button not in (Qt.MouseButton.LeftButton, Qt.MouseButton.MiddleButton):
            return
        # 记录按下点：用来区分"单击"（执行工具动作）与"拖动"（平移）。
        self._press_pos = event.position().toPoint()
        self._press_button = button
        self._moved_px = 0
        self._pan_started = False
        # 中键 = **任何工具下都平移**（逃生口，与改动前一致）。
        if button == Qt.MouseButton.MiddleButton:
            self._begin_pan()
        event.accept()

    def _begin_pan(self, trigger_pos: QPoint | None = None) -> None:
        """进入平移态。`trigger_pos` 非空时**补上阈值内丢掉的位移**。

        ⚠⚠ 为什么必须补（lead 2026-10-18 指出）：若从"跨阈值的那一点"才开始
          累加增量，图会**永久落后光标 4px**（阈值内的那段位移被吞了）。
          正确做法是跨阈值时先 `offset += (pos − press_pos)`，把前 4px 一次补上，
          之后照旧用增量累加 ⇒ **图始终在光标下，用户感觉不到阈值的存**。
        """
        self._dragging = True
        self._pan_started = True
        if trigger_pos is not None:
            delta = trigger_pos - self._press_pos
            self._offset += QPointF(delta.x(), delta.y())
            self._clamp_offset()
            self._drag_last = trigger_pos
        else:
            self._drag_last = self._press_pos
        # 拖拽中一律"握住"手型（zoom 工具下也是 —— 拖动时确实在平移）
        self.setCursor(Qt.CursorShape.ClosedHandCursor)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        if not self.has_image() or self._press_button is None:
            return
        pos = event.position().toPoint()
        if not self._dragging:
            # 还没开始平移：**逻辑像素**的曼哈顿距离越过阈值才启动。
            # ⚠ 用 `event.position()`（逻辑 px）算，不要拿 `globalPosition()` 的差
            #   再除 dpr —— 那会把 4 变成 ~1.6 逻辑像素，微抖就误判成拖动。
            self._moved_px = max(
                self._moved_px,
                (pos - self._press_pos).manhattanLength(),
            )
            if self._moved_px <= self.CLICK_SLOP:
                event.accept()
                return
            # 越过阈值 ⇒ 这一下是"拖动"，任何工具下都平移；**补上前 4px**
            self._begin_pan(trigger_pos=pos)
            self.update()
            event.accept()
            return
        delta = pos - self._drag_last
        self._drag_last = pos
        # 用"本次与上次的增量"累加，而不是"按下点 − 当前位置"：
        # 后者在边界 clamp 之后会把误差攒起来，松手再按就开始漂。
        self._offset += QPointF(delta.x(), delta.y())
        self._clamp_offset()
        self.update()
        event.accept()

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        """双击 = 适应窗口（图像软件的通用约定，**任何工具下都保留**）。"""
        if self.has_image() and event.button() == Qt.MouseButton.LeftButton:
            self.fit_to_view()
            event.accept()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        was_dragging = self._dragging
        button = self._press_button
        moved = self._moved_px
        press_pos = QPoint(self._press_pos)
        self._dragging = False
        self._pan_started = False
        self._press_button = None
        self._moved_px = 0
        self._apply_tool_cursor()
        if button is None or not self.has_image():
            return
        if was_dragging:
            # 拖动结束：只复原光标，不做工具动作（拖动 ≠ 单击）
            event.accept()
            return
        # 没拖动 = 单击：只有左键、且位移在阈值内才执行工具动作
        if (button == Qt.MouseButton.LeftButton
                and moved <= self.CLICK_SLOP):
            self._run_click_action(QPointF(press_pos))
        event.accept()

    def _run_click_action(self, anchor: QPointF) -> None:
        """左键**单击**时执行当前工具的动作（`none`/`pan` 下什么都不做）。

        ⚠ `set_zoom(zoom, anchor)` 保证**锚点不动**：缩放前后该控件坐标对应的
          图像坐标不变（这就是"以点击点为中心放大"的定义）。
        """
        tool = self._effective_tool()
        if tool == "zoom_in":
            self.set_zoom(self._zoom * WHEEL_STEP, anchor)
        elif tool == "zoom_out":
            self.set_zoom(self._zoom / WHEEL_STEP, anchor)
        # none / pan：单击不做事（pan 靠拖动）

    def keyPressEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        if event.key() == Qt.Key.Key_Escape:
            # Esc = 退出当前工具，回到默认行为
            self.set_tool("none")
            event.accept()
            return
        if event.key() == Qt.Key.Key_Space and not event.isAutoRepeat():
            self.set_space_held(True)
            event.accept()
            return
        super().keyPressEvent(event)

    def keyReleaseEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        if event.key() == Qt.Key.Key_Space and not event.isAutoRepeat():
            self.set_space_held(False)
            event.accept()
            return
        super().keyReleaseEvent(event)

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        """窗口变大/变小时**不要**自动改倍率（用户放的视野是他的意图），
        只在「适应窗口模式」下把视野重算一遍。

        ⚠⚠ 2026-10-18 修：旧版这里判的是 `_need_fit`，而 `fit_to_view()` 会把它
          清成 False ⇒ 第一次适应窗口之后**永远不再重算**，窗口/全屏变大时图片
          不跟着放大（用户报的 bug）。现在判的是**模式**，适应窗口期间 resize
          会持续重算倍率。
        """
        super().resizeEvent(event)
        if not self.has_image():
            return
        if self._fit_mode:
            self.fit_to_view()
        else:
            self._clamp_offset()
            self.update()

    # ------------------------------------------------------------------ 辅助
    def image_rect_in_widget(self) -> QRect:
        """图像在控件里的矩形（整数化）。自检/后续叠加层定位用。"""
        if not self.has_image():
            return QRect()
        assert self._image is not None
        return QRect(
            round(self._offset.x()),
            round(self._offset.y()),
            round(self._image.width() * self._zoom),
            round(self._image.height() * self._zoom),
        )
