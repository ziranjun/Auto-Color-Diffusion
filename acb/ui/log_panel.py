# -*- coding: utf-8 -*-
"""实时日志面板。

硬约束 #13：界面日志区只显示 INFO 及以上，DEBUG 仅落文件。
这条规则的落实分两处：
    1. logging_setup.UiLogSignalHandler 在 handler 层过滤掉 DEBUG（源头）；
    2. 本面板再次按级别着色，并且对 DEBUG 直接忽略（双保险，
       防止将来有人误加了其它 DEBUG 来源的 handler）。
"""

from __future__ import annotations
from ..i18n import T, TF

import logging
from collections import deque

from .widgets import (
    SEMANTIC_DARK,
    SEMANTIC_LIGHT,
    TEXT_ON_DARK,
    TEXT_ON_LIGHT,
    GlassButton,
)

from PyQt6.QtWidgets import (
    QHBoxLayout,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

# 日志区最大行数。
# 依据：QPlainTextEdit 在数万行时滚动与重绘会明显卡顿；
# 20000 行足以覆盖一整天的重度批量工作（按每张 10 行估算 ≈ 2000 张），
# 超出后从头部丢弃最老的日志——文件日志仍然保留完整记录。
MAX_LOG_LINES = 20000

# 各级别的显示颜色：**跟随主题**（由 level_color() 计算）。
# 【为什么不再是一张静态色表】原表是白底黑字的深色系 —— 深色主题下
# INFO 的 #000000 在 #2C2C2C 上完全看不见（实测）。颜色统一从 widgets
# 的语义令牌取；换主题时 set_dark() 会整体重渲染已有日志。
def level_color(level: int, dark: bool) -> str:
    """某一日志级别在当前主题下的显示色。"""
    palette = SEMANTIC_DARK if dark else SEMANTIC_LIGHT
    text = TEXT_ON_DARK if dark else TEXT_ON_LIGHT
    if level >= logging.CRITICAL:
        return "#FF7D93" if dark else "#7A0018"
    if level >= logging.ERROR:
        return palette["err"]
    if level >= logging.WARNING:
        return palette["warn"]
    if level >= logging.INFO:
        return text
    return "#A8A8A8" if dark else "#808080"   # DEBUG（界面本就不显示，兜底）

LEVEL_NAMES = {
    logging.DEBUG: "DEBUG",
    logging.INFO: "INFO",
    logging.WARNING: "WARN",
    logging.ERROR: "ERROR",
    logging.CRITICAL: "CRIT",
}


class LogPanel(QWidget):
    """带清空/复制按钮的日志面板。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        # 记录 (level, 已转义文本)，换主题时按新颜色整体重渲染。
        # deque 的 maxlen 与 QPlainTextEdit 的 maximumBlockCount 保持一致：
        # 超出后两边同时从头部丢弃，重渲染不会多出早就该滚掉的行。
        self._records: deque[tuple[int, str]] = deque(maxlen=MAX_LOG_LINES)
        self._dark = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)

        self.text = QPlainTextEdit()
        self.text.setReadOnly(True)
        self.text.setMaximumBlockCount(MAX_LOG_LINES)
        # 等宽字体让"字段名=值"这类内容对齐，便于扫读。
        self.text.setStyleSheet("QPlainTextEdit { font-family: Consolas, 'Courier New', monospace; }")
        self.text.setPlaceholderText(T("运行日志（只显示 INFO 及以上；DEBUG 详情在日志文件里）"))

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        # ⚠⚠ 必须是 `GlassButton`：普通 `QPushButton` 只拿到 QSS 里那条通用白底，
        #   没有自绘玻璃（用户 2026-10-27 已四次报到这类漏改）。
        self.btn_copy = GlassButton(T("复制全部"))
        self.btn_clear = GlassButton(T("清空"))
        buttons.addWidget(self.btn_copy)
        buttons.addWidget(self.btn_clear)

        layout.addWidget(self.text, 1)
        layout.addLayout(buttons)

        self.btn_clear.clicked.connect(self.clear)
        self.btn_copy.clicked.connect(self._copy_all)

    def append(self, message: str, level: int = logging.INFO) -> None:
        """追加一行日志（主线程调用）。

        本方法**只能**在主线程调用。工作线程通过 pyqtSignal 把消息
        发到主线程后再调用它（硬约束 #9）。
        """
        if level < logging.INFO:
            # 双保险：DEBUG 不进界面。
            return
        # HTML 转义，避免日志里的 < > & 破坏显示（用户路径里可能有这些字符）。
        safe = (
            message.replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
            .replace("\n", "<br>")
        )
        self._records.append((int(level), safe))
        self._append_html(int(level), safe)

    def _append_html(self, level: int, safe: str) -> None:
        color = level_color(level, self._dark)
        name = LEVEL_NAMES.get(level, "INFO")
        self.text.appendHtml(
            TF('<span style="color:{0};">[{1}] {2}</span>', color, name, safe)
        )

    def set_dark(self, dark: bool) -> None:
        """主题切换：换到新配色并把**已有日志**重新渲染一遍。

        只更新"以后新写的行"是不够的 —— 用户切主题后往回看，
        旧行还是旧配色的颜色，可能和背景融在一起读不出来。
        """
        dark = bool(dark)
        if dark == self._dark:
            return
        self._dark = dark
        self.text.clear()
        for level, safe in self._records:
            self._append_html(level, safe)

    def clear(self) -> None:
        self.text.clear()
        self._records.clear()

    def _copy_all(self) -> None:
        from PyQt6.QtWidgets import QApplication

        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(self.text.toPlainText())

    def line_count(self) -> int:
        return len(self._records)
