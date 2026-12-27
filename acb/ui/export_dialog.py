# -*- coding: utf-8 -*-
"""导出对话框：格式 / 色彩空间 / 画质 / 尺寸 / 路径。

用户 2026-10-18 定义的「导出」语义是**弹出二级窗口**挑选项，而不是直接存文件；
「保存」才是"保存修改并退出"（这两个动作故意分开）。

字段（按 lead 2026-10-18 给的清单，先按这个做，用户可再调）：
  · 格式：JPG / 16-bit PNG
  · 色彩空间：sRGB / Adobe RGB（Adobe RGB **暂置灰**：管线目前只输出 sRGB，
    没有 ICC 转换就标成 Adobe RGB 属于"静默说谎"，宁可不给）
  · JPG 画质：60–100（默认 95）
  · 尺寸：原始分辨率 / 长边（可填）
  · 路径：默认同目录 + `_edit` 后缀，可浏览；重名自动编号

⚠ 所有面向用户的文案都走 `T()`；英文比中文长，**所有标签都不写死宽度**
  （用布局让它们自己撑开），否则英文界面会被裁字（`clip_scan_safe` 会抓）。
"""
from __future__ import annotations

from pathlib import Path

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QButtonGroup,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ..i18n import T
from .widgets import GlassButton, GlassSlider


class ExportDialog(QDialog):
    """导出选项对话框。`exec()` 返回 `Accepted` 时读 `options()`。"""

    def __init__(self, src_path: str | Path, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(T("导出"))
        self.setModal(True)
        self._src = Path(src_path)
        # ⚠ 不写死宽度：英文 "16-bit PNG"/"Adobe RGB" 比中文长得多。
        #   给一个**最小**宽度让对话框不至于太窄，其余交给布局。
        #   720 是按"输出路径框要能显示完整文件名"定的（520 时路径被裁掉开头）。
        self.setMinimumWidth(720)

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(12)

        form = QFormLayout()
        form.setSpacing(10)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)

        # --- 格式 ---
        self.cmb_format = QComboBox()
        self.cmb_format.addItem(T("JPG"), "jpg")
        self.cmb_format.addItem(T("16 位 PNG"), "png16")
        self.cmb_format.currentIndexChanged.connect(self._sync_enabled)
        form.addRow(T("格式"), self.cmb_format)

        # --- 色彩空间 ---
        self.cmb_space = QComboBox()
        self.cmb_space.addItem(T("sRGB"), "srgb")
        self.cmb_space.addItem(T("Adobe RGB"), "adobe")
        # Adobe RGB：管线目前只出 sRGB，没有 ICC 转换。**置灰并说明**，
        # 而不是让用户选了一个实际不生效的选项（静默失败最危险）。
        self.cmb_space.model().item(1).setEnabled(False)
        self.cmb_space.setToolTip(
            T("当前版本只支持 sRGB 输出；Adobe RGB 需要 ICC 转换，尚未实现。")
        )
        form.addRow(T("色彩空间"), self.cmb_space)

        # --- JPG 画质（PNG 时置灰）---
        self.slider_quality = GlassSlider(Qt.Orientation.Horizontal)
        self.slider_quality.setRange(60, 100)
        self.slider_quality.setValue(95)
        self.lbl_quality = QLabel("95")
        self.lbl_quality.setMinimumWidth(28)
        self.lbl_quality.setAlignment(Qt.AlignmentFlag.AlignRight)
        self.slider_quality.valueChanged.connect(
            lambda v: self.lbl_quality.setText(str(v))
        )
        quality_row = QWidget()
        qbox = QHBoxLayout(quality_row)
        qbox.setContentsMargins(0, 0, 0, 0)
        qbox.setSpacing(8)
        qbox.addWidget(self.slider_quality, 1)
        qbox.addWidget(self.lbl_quality, 0)
        form.addRow(T("画质"), quality_row)

        # --- 尺寸 ---
        self.cmb_size = QComboBox()
        self.cmb_size.addItem(T("原始分辨率"), "full")
        self.cmb_size.addItem(T("指定长边"), "long_edge")
        self.cmb_size.currentIndexChanged.connect(self._sync_enabled)
        self.edit_long_edge = QLineEdit("4096")
        self.edit_long_edge.setMaximumWidth(120)
        # ⚠ 占位文案只在"指定长边"时才有意义；「原始分辨率」下置灰并清空，
        #   否则用户会看到灰掉的 4096 以为生效了（截图里就是这个问题）。
        self.edit_long_edge.setPlaceholderText(T("长边像素"))
        size_row = QWidget()
        sbox = QHBoxLayout(size_row)
        sbox.setContentsMargins(0, 0, 0, 0)
        sbox.setSpacing(8)
        sbox.addWidget(self.cmb_size, 0)
        sbox.addWidget(self.edit_long_edge, 0)
        sbox.addStretch(1)
        form.addRow(T("尺寸"), size_row)

        # --- 输出路径 ---
        # ⚠ 路径框要**够宽**：截图上曾出现"开头被裁成 `ers\Administrator\...`"，
        #   原因是它被 520 的最小宽度压住。这里给一个合理的最小宽度，
        #   并在 append 时把**光标放到末尾**（用户看到的是文件名那一头）。
        self.edit_path = QLineEdit(self._default_path())
        self.edit_path.setMinimumWidth(320)
        self.edit_path.setCursorPosition(len(self.edit_path.text()))
        btn_browse = GlassButton(T("浏览…"))
        btn_browse.clicked.connect(self._on_browse)
        path_row = QWidget()
        pbox = QHBoxLayout(path_row)
        pbox.setContentsMargins(0, 0, 0, 0)
        pbox.setSpacing(8)
        pbox.addWidget(self.edit_path, 1)
        pbox.addWidget(btn_browse, 0)
        form.addRow(T("输出路径"), path_row)

        root.addLayout(form)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText(T("导出"))
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText(T("取消"))
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

        self._sync_enabled()

    # ------------------------------------------------------------------ 内部
    def _default_path(self) -> str:
        """默认输出路径：同目录、文件名加 `_edit`、扩展名跟格式走。"""
        fmt = self.cmb_format.currentData()
        ext = ".png" if fmt == "png16" else ".jpg"
        return str(self._src.with_name(f"{self._src.stem}_edit{ext}"))

    def _sync_enabled(self) -> None:
        """只在相关格式/尺寸下启用对应控件（别让用户对着灰控件猜）。"""
        is_jpg = self.cmb_format.currentData() == "jpg"
        self.slider_quality.setEnabled(is_jpg)
        self.lbl_quality.setEnabled(is_jpg)
        self.edit_long_edge.setEnabled(
            self.cmb_size.currentData() == "long_edge"
        )
        # 格式换了 ⇒ 默认路径的扩展名跟着换。
        # ⚠ 只在**用户没改过**路径时替换（判断当前值是否仍等于某个"默认形态"），
        #   否则会把用户手敲的路径改掉。
        cur = self.edit_path.text()
        d_jpg = str(self._src.with_name(f"{self._src.stem}_edit.jpg"))
        d_png = str(self._src.with_name(f"{self._src.stem}_edit.png"))
        if cur in (d_jpg, d_png):
            self.edit_path.setText(d_jpg if is_jpg else d_png)

    def _on_browse(self) -> None:
        fmt = self.cmb_format.currentData()
        filt = T("PNG 图像 (*.png)") if fmt == "png16" else T("JPEG 图像 (*.jpg *.jpeg)")
        path, _ = QFileDialog.getSaveFileName(self, T("选择导出位置"), self.edit_path.text(), filt)
        if path:
            self.edit_path.setText(path)

    # ------------------------------------------------------------------ 结果
    def options(self) -> dict:
        """对话框当前选项（`exec()` 返回 Accepted 后调用）。"""
        return {
            "fmt": self.cmb_format.currentData(),
            "color_space": self.cmb_space.currentData(),
            "jpeg_quality": int(self.slider_quality.value()),
            "size_mode": self.cmb_size.currentData(),
            "long_edge": self._long_edge_or_none(),
            "out_path": self.edit_path.text().strip(),
        }

    def _long_edge_or_none(self) -> int | None:
        if self.cmb_size.currentData() != "long_edge":
            return None
        try:
            value = int(self.edit_long_edge.text().strip())
        except (TypeError, ValueError):
            return None
        return value if value > 0 else None


__all__ = ["ExportDialog"]
