# -*- coding: utf-8 -*-
"""程序化绘制的界面小图标（16px 线性风）。

【为什么不用图片资源 / 图标字体 —— 两条都踩过或预判过】
  · 图片资源要过打包链（acb.spec 的 datas、check_package 的必需文件清单），
    每多一份资源就多一层"开发有、打包丢"的风险面；
  · 图标字体（Segoe Fluent Icons / Segoe MDL2 Assets）在目标机器上
    不保证存在，缺字形时会退化成方框 —— 置顶条的 ★ 就为此写过回退方案。
  · 这几个图标都很简单（三角 / 方块 / 加号 / 文件夹轮廓），QPainter
    直接画即可，颜色还能跟着主题走 —— 与 acb/ui/icon.py 画窗口图标同一思路。

绘制风格：细描边（1.5px、圆头圆角）+ 必要的实心块；坐标全部在 16×16 的
逻辑画布上写死，由 make_icon() 按目标尺寸与 devicePixelRatio 统一缩放，
125% / 150% 缩放下不发糊。
"""
from __future__ import annotations

import math

from PyQt6.QtCore import QPointF, QRectF, Qt
from PyQt6.QtGui import QColor, QIcon, QPainter, QPainterPath, QPen, QPixmap

# 绘制坐标参照的逻辑画布边长（像素）。
GLYPH_SIZE = 16


def _stroke_pen(color: QColor, width: float = 1.5) -> QPen:
    pen = QPen(color)
    pen.setWidthF(width)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    return pen


def _draw_play(painter: QPainter, color: QColor) -> None:
    """开始：实心播放三角。"""
    path = QPainterPath()
    path.moveTo(4.5, 3.5)
    path.lineTo(12.5, 8.0)
    path.lineTo(4.5, 12.5)
    path.closeSubpath()
    painter.fillPath(path, color)


def _draw_stop(painter: QPainter, color: QColor) -> None:
    """停止：圆角方块。"""
    path = QPainterPath()
    path.addRoundedRect(QRectF(4.0, 4.0, 8.0, 8.0), 1.5, 1.5)
    painter.fillPath(path, color)


def _draw_photo(painter: QPainter, color: QColor) -> None:
    """添加照片：相框 + 山 + 太阳。"""
    painter.setPen(_stroke_pen(color))
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.drawRoundedRect(QRectF(2.5, 3.5, 11.0, 9.0), 1.6, 1.6)
    mountain = QPainterPath()
    mountain.moveTo(4.3, 11.6)
    mountain.lineTo(6.9, 8.6)
    mountain.lineTo(8.9, 10.6)
    mountain.lineTo(11.6, 7.3)
    painter.drawPath(mountain)
    painter.setBrush(color)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.drawEllipse(QPointF(5.7, 6.3), 1.1, 1.1)


def _draw_folder(painter: QPainter, color: QColor) -> None:
    """添加文件夹：带折角的文件夹轮廓。"""
    painter.setPen(_stroke_pen(color))
    painter.setBrush(Qt.BrushStyle.NoBrush)
    path = QPainterPath()
    path.moveTo(2.5, 12.3)
    path.lineTo(2.5, 4.2)
    path.lineTo(6.3, 4.2)
    path.lineTo(7.6, 5.9)
    path.lineTo(13.5, 5.9)
    path.lineTo(13.5, 12.3)
    path.closeSubpath()
    painter.drawPath(path)


def _draw_refresh(painter: QPainter, color: QColor) -> None:
    """刷新：圆环弧 + 箭头。"""
    painter.setPen(_stroke_pen(color))
    painter.setBrush(Qt.BrushStyle.NoBrush)
    center = 8.0
    radius = 5.0
    start_deg = 65.0
    span_deg = 245.0
    painter.drawArc(
        QRectF(center - radius, center - radius, radius * 2, radius * 2),
        int(start_deg * 16),
        int(span_deg * 16),
    )
    # 箭头画在弧的结束端，方向取逆时针切线（视觉上就是"转起来"的方向）。
    end = math.radians(start_deg + span_deg)
    ex = center + radius * math.cos(end)
    ey = center - radius * math.sin(end)
    tangent = end + math.pi / 2
    dx, dy = math.cos(tangent), -math.sin(tangent)
    nx, ny = -dy, dx
    size = 2.6
    arrow = QPainterPath()
    arrow.moveTo(ex + dx * size, ey + dy * size)
    arrow.lineTo(ex + nx * size * 0.8, ey + ny * size * 0.8)
    arrow.lineTo(ex - nx * size * 0.8, ey - ny * size * 0.8)
    arrow.closeSubpath()
    painter.fillPath(arrow, color)


def _draw_plus(painter: QPainter, color: QColor) -> None:
    """新建：加号。"""
    painter.setPen(_stroke_pen(color, 1.8))
    painter.drawLine(QPointF(8.0, 3.2), QPointF(8.0, 12.8))
    painter.drawLine(QPointF(3.2, 8.0), QPointF(12.8, 8.0))


def _draw_zoom(painter: QPainter, color: QColor, *, plus: bool) -> None:
    """放大 / 缩小：放大镜 + 中间的正负号（RAW 编辑页的左栏工具，2026-10-17）。"""
    painter.setPen(_stroke_pen(color, 1.5))
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.drawEllipse(QPointF(6.9, 6.9), 4.6, 4.6)
    painter.drawLine(QPointF(10.4, 10.4), QPointF(13.6, 13.6))
    painter.setPen(_stroke_pen(color, 1.5))
    painter.drawLine(QPointF(4.9, 6.9), QPointF(8.9, 6.9))
    if plus:
        painter.drawLine(QPointF(6.9, 4.9), QPointF(6.9, 8.9))


def _draw_zoom_in(painter: QPainter, color: QColor) -> None:
    _draw_zoom(painter, color, plus=True)


def _draw_zoom_out(painter: QPainter, color: QColor) -> None:
    _draw_zoom(painter, color, plus=False)


def _draw_fullscreen(painter: QPainter, color: QColor, *, inward: bool) -> None:
    """全屏预览 / 退出全屏：四个角的括号（向外 = 进入全屏，向内 = 退出）。

    比"四向箭头"更像"全屏"：括号四角是系统/浏览器里全屏图标的标准画法，
    而且和相邻的「平移」四向箭头一眼就能分开。
    """
    painter.setPen(_stroke_pen(color, 1.5))
    for sx in (-1, 1):
        for sy in (-1, 1):
            if inward:
                # 括号靠近中心、开口朝外（= 收回来）
                x0, y0 = 8 + sx * 2.4, 8 + sy * 2.4
                painter.drawLine(QPointF(x0, y0), QPointF(8 + sx * 5.9, y0))
                painter.drawLine(QPointF(x0, y0), QPointF(x0, 8 + sy * 5.9))
            else:
                # 括号贴外角、开口朝内（= 撑开）
                x0, y0 = 8 + sx * 5.9, 8 + sy * 5.9
                painter.drawLine(QPointF(x0, y0), QPointF(8 + sx * 2.4, y0))
                painter.drawLine(QPointF(x0, y0), QPointF(x0, 8 + sy * 2.4))


def _draw_fullscreen_enter(painter: QPainter, color: QColor) -> None:
    _draw_fullscreen(painter, color, inward=False)


def _draw_fullscreen_exit(painter: QPainter, color: QColor) -> None:
    _draw_fullscreen(painter, color, inward=True)


def _draw_chevron(painter: QPainter, color: QColor, *, up: bool) -> None:
    """收起 / 展开（照片条）：一枚朝上或朝下的折角。"""
    painter.setPen(_stroke_pen(color, 1.7))
    if up:
        painter.drawLine(QPointF(4.2, 9.8), QPointF(8.0, 6.0))
        painter.drawLine(QPointF(8.0, 6.0), QPointF(11.8, 9.8))
    else:
        painter.drawLine(QPointF(4.2, 6.2), QPointF(8.0, 10.0))
        painter.drawLine(QPointF(8.0, 10.0), QPointF(11.8, 6.2))


def _draw_chevron_up(painter: QPainter, color: QColor) -> None:
    _draw_chevron(painter, color, up=True)


def _draw_chevron_down(painter: QPainter, color: QColor) -> None:
    _draw_chevron(painter, color, up=False)


def _draw_pan(painter: QPainter, color: QColor) -> None:
    """平移：四向箭头（比"手掌"在 16px 下更容易认 —— 手掌的指缝会糊成一团）。"""
    painter.setPen(_stroke_pen(color, 1.4))
    painter.drawLine(QPointF(8.0, 3.6), QPointF(8.0, 12.4))
    painter.drawLine(QPointF(3.6, 8.0), QPointF(12.4, 8.0))

    def head(tip: QPointF, dx: float, dy: float) -> None:
        # 箭头 = 尖端 + 两条 45° 后掠线
        size = 2.2
        painter.drawLine(tip, QPointF(tip.x() - dx * size - dy * size * 0.9,
                                      tip.y() - dy * size - dx * size * 0.9))
        painter.drawLine(tip, QPointF(tip.x() - dx * size + dy * size * 0.9,
                                      tip.y() - dy * size + dx * size * 0.9))

    head(QPointF(8.0, 3.0), 0.0, -1.0)
    head(QPointF(8.0, 13.0), 0.0, 1.0)
    head(QPointF(3.0, 8.0), -1.0, 0.0)
    head(QPointF(13.0, 8.0), 1.0, 0.0)




_GLYPHS = {
    "play": _draw_play,
    "stop": _draw_stop,
    "photo": _draw_photo,
    "folder": _draw_folder,
    "refresh": _draw_refresh,
    "plus": _draw_plus,
    "zoom_in": _draw_zoom_in,
    "zoom_out": _draw_zoom_out,
    "pan": _draw_pan,
    "fullscreen": _draw_fullscreen_enter,
    "fullscreen_exit": _draw_fullscreen_exit,
    "chevron_up": _draw_chevron_up,
    "chevron_down": _draw_chevron_down,
}


def make_icon(
    name: str,
    color: str,
    *,
    size: int = GLYPH_SIZE,
    dpr: float = 1.0,
) -> QIcon:
    """渲染一个图标。name 见 _GLYPHS；color 由调用方按当前主题给。

    ⚠ devicePixelRatio 必须**画完以后**再设（实测踩过，用户报"图标被遮盖"）：
    Qt6 的 QPainter 会对带 DPR 的 QPixmap 自动再叠一次缩放 —— 画前设 DPR、
    又手动 scale(dpr)，等于缩放乘两次（1.25 屏上图标右下被裁掉一块，
    看起来就像被文字/边框遮住）。正确顺序：先按物理像素画好（手动 scale
    含 dpr）→ 最后 setDevicePixelRatio 只用于显示侧缩放。
    """
    drawer = _GLYPHS[name]
    dpr = max(1.0, float(dpr))
    physical = max(1, int(round(size * dpr)))
    pixmap = QPixmap(physical, physical)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    try:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        scale = size / GLYPH_SIZE * dpr
        painter.scale(scale, scale)
        drawer(painter, QColor(color))
    finally:
        painter.end()
    pixmap.setDevicePixelRatio(dpr)
    return QIcon(pixmap)
