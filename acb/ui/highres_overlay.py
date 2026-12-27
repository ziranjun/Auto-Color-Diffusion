# -*- coding: utf-8 -*-
"""1:1 高分辨率叠加层：把全分辨率块**盖在**画布上，替换掉"2048 放大"的糊图。

为什么是叠加层而不是改画布
--------------------------
`acb/edit/canvas.py` 归主控会话维护（缩放/平移/适应窗口都在那里，且刚修过
`_fit_mode` 的 bug）。这里**完全不碰它**：只做一个透明子控件盖在画布上，
用 `canvas.image_rect_in_widget()` / `canvas.zoom()` 这两个**公开**方法算出
"图像像素 → 控件像素"的映射，自己画块。画布照常负责缩放/拖动/事件。

边界条件（必须清楚，否则会画出"错位的图"）
------------------------------------------
· 只在 `zoom > 1`（真正放大到比 1:1 还大，或等于 1:1）时才工作；≤ 适应窗口时
  叠加层**完全隐藏**，用户看到的就是那张跟手的 2048 预览。
· 画布把 2048 预览按 `zoom` 缩放显示；叠加层按 `zoom` 把**全分辨率**像素画上去
  —— 两者几何一致（同一个 `_offset` 与 `zoom`），所以叠加看不到跳变。
· 只在"块已就绪"的地方绘制；没就绪的地方**露出下面的 2048 放大部分**作为占位
  （用户先看到糊的，约 0.3 s 后变清晰，而不是先白后图）。
"""
from __future__ import annotations

from PyQt6.QtCore import QPoint, QRect, Qt, pyqtSignal
from PyQt6.QtGui import QColor, QImage, QPainter
from PyQt6.QtWidgets import QWidget

from ..edit.fullres import MAX_CACHED_TILES, TILE_EDGE, FullResLoader, TileRenderer

# 进入 1:1 的判定：画布倍率 ≥ 这个值就开始加载全分辨率。
# ⚠ 必须是 **≤ 1.0**：`actual_size()`（用户点 1:1）给的是 **zoom = 1.0**，
#   2048 预览要放大到 1.0 才等于"预览的 1:1"——那时已经明显糊了。
#   先写的 1.2 会让"点 1:1 却不加载"（实测踩过）。
# 0.8 的理由：从适应窗口（0.33）到 1:1（1.0）之间，用户在 0.8 时已经能看出糊，
# 提前 20% 预载，等真正拉到 1:1 时块已经在了，体感是"一放手就清晰"。
PRELOAD_ZOOM = 0.8


class HighResOverlay(QWidget):
    """盖在画布上的 1:1 渲染层。由 `RawPage` 负责创建/喂参数/释放。"""

    # (状态文本) —— 已解码中 / 已就绪 / 失败；由上层转成 i18n 状态栏提示
    sig_status = pyqtSignal(str)

    def __init__(self, canvas, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._canvas = canvas
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setVisible(False)

        # --- 全分辨率数据（271 MB，必须能彻底释放）---
        self._cam = None
        self._matrix = None
        self._src_path = ""
        self._token = 0
        self._loader: FullResLoader | None = None
        self._renderer: TileRenderer | None = None
        # 块缓存：key = (x0, y0)，value = QImage（**不存 QPixmap**：GUI 资源析构坑）
        self._tiles: dict[tuple[int, int], QImage] = {}
        self._tile_order: list[tuple[int, int]] = []
        # 渲染参数（GUI 线程取好传进来）
        self._params: dict = {}
        self._pending_seq = -1

    # ------------------------------------------------------------------ 状态
    def has_full_res(self) -> bool:
        return self._cam is not None

    def is_loading(self) -> bool:
        return self._loader is not None and self._loader.isRunning()

    def tile_count(self) -> int:
        return len(self._tiles)

    def image_size(self) -> tuple[int, int] | None:
        if self._cam is None:
            return None
        h, w = self._cam.shape[:2]
        return (w, h)

    # -------------------------------------------------------------- 生命周期
    def load(self, path: str, params: dict) -> None:
        """对 `path` 启动全分辨率解码（同一路径不重复解）。"""
        self._params = dict(params)
        if path == self._src_path and (self._cam is not None or self.is_loading()):
            return                          # 同一张、已解好或在解：不重来
        self.release()
        self._src_path = str(path)
        self._token += 1
        loader = FullResLoader(self._token, path)
        loader.sig_ready.connect(self._on_full_res_ready)
        loader.sig_failed.connect(self._on_full_res_failed)
        loader.finished.connect(loader.deleteLater)
        self._loader = loader
        self.sig_status.emit("loading")
        loader.start()

    def release(self) -> None:
        """**释放 271 MB** —— 退出 1:1 / 换图 / 关闭时必须调用。

        ⚠ 三个东西都要断干净，否则内存不还：
          ① `self._cam`（271 MB）—— 置 None 后由 GC 回收；
          ② `TileRenderer` 持有同一个 ndarray 的引用 ⇒ 必须先停线程再置 None；
          ③ 块缓存（每块 0.75 MB × 40）。
        """
        for worker in (self._loader, self._renderer):
            if worker is None:
                continue
            try:
                worker.requestInterruption()
                worker.wait(3000)
            except RuntimeError:
                pass                        # 已 deleteLater 销毁
        self._loader = None
        self._renderer = None
        self._cam = None
        self._matrix = None
        self._tiles.clear()
        self._tile_order.clear()
        self._src_path = ""
        self.setVisible(False)
        self._force_gc()

    @staticmethod
    def _force_gc() -> None:
        """立刻回收那 271 MB（不等循环自己来）。"""
        import gc

        gc.collect()

    # ---------------------------------------------------------------- 回调
    def _on_full_res_ready(self, token: int, cam, matrix) -> None:
        if token != self._token:
            return                          # 过期（已换图）：连同 cam 一起丢弃
        self._cam = cam
        self._matrix = matrix
        renderer = TileRenderer(
            self._token, cam, matrix,
            exposure_ev=self._params.get("exposure_ev", 0.0),
            knots=self._params.get("knots"),
            sat_gains=self._params.get("sat_gains"),
            hue_layer=self._params.get("hue_layer"),
        )
        renderer.sig_tile.connect(self._on_tile)
        renderer.sig_failed.connect(self._on_render_failed)
        renderer.finished.connect(renderer.deleteLater)
        self._renderer = renderer
        renderer.start()
        self.sig_status.emit("ready")
        self.sync_geometry()

    def _on_full_res_failed(self, token: int, message: str) -> None:
        if token != self._token:
            return
        self.sig_status.emit("failed")
        self._src_path = ""

    def _on_render_failed(self, token: int, message: str) -> None:
        if token != self._token:
            return
        self.sig_status.emit("failed")

    def _on_tile(self, token: int, seq: int, x0: int, y0: int, image) -> None:
        if token != self._token:
            return
        if seq != self._pending_seq:
            return                          # 旧批次：用户已经移走了，丢掉
        key = (x0, y0)
        self._tiles[key] = image
        self._tile_order.append(key)
        # LRU 上限：平移很多次时不能无限攒
        while len(self._tile_order) > MAX_CACHED_TILES:
            old = self._tile_order.pop(0)
            self._tiles.pop(old, None)
        self.update()

    def set_params(self, **kwargs) -> None:
        """编辑参数变了（拖曝光等）：更新参数并**清空块缓存**重渲。"""
        self._params.update(kwargs)
        if self._renderer is None:
            return
        self._tiles.clear()
        self._tile_order.clear()
        # 重建 renderer 太重；直接改它的 kwargs 更省事（同一 token、同一 cam）。
        self._renderer._kwargs = dict(
            exposure_ev=self._params.get("exposure_ev", 0.0),
            knots=self._params.get("knots"),
            sat_gains=self._params.get("sat_gains"),
            hue_layer=self._params.get("hue_layer"),
        )
        self.update()
        self.request_visible_tiles()

    # ---------------------------------------------------------------- 几何
    def sync_geometry(self) -> None:
        """跟随画布尺寸/位置（父控件布局变化时由上层调用）。"""
        if self._canvas is None:
            return
        self.setGeometry(self._canvas.rect())
        self.request_visible_tiles()

    def _image_to_widget(self) -> tuple[float, float, float]:
        """(offset_x, offset_y, zoom) —— 图像像素 → 控件像素的仿射参数。"""
        rect = self._canvas.image_rect_in_widget()
        zoom = float(self._canvas.zoom())
        return float(rect.x()), float(rect.y()), zoom

    def visible_blocks(self) -> list[tuple[int, int]]:
        """当前视口覆盖到哪些 (x0, y0) 块（按图像像素坐标、块对齐）。"""
        if self._cam is None:
            return []
        ox, oy, zoom = self._image_to_widget()
        if zoom <= 0:
            return []
        h, w = self._cam.shape[:2]
        # 视口矩形 → 图像像素矩形
        left = (-ox) / zoom
        top = (-oy) / zoom
        right = (self.width() - ox) / zoom
        bottom = (self.height() - oy) / zoom
        x0 = int(max(0, left // TILE_EDGE) * TILE_EDGE)
        y0 = int(max(0, top // TILE_EDGE) * TILE_EDGE)
        x1 = int(min(w, (right // TILE_EDGE + 1) * TILE_EDGE))
        y1 = int(min(h, (bottom // TILE_EDGE + 1) * TILE_EDGE))
        blocks = []
        for by in range(y0, max(y0 + 1, y1), TILE_EDGE):
            for bx in range(x0, max(x0 + 1, x1), TILE_EDGE):
                blocks.append((bx, by))
        return blocks

    def request_visible_tiles(self) -> None:
        """告诉渲染线程"当前可见的块"（缺哪个就渲哪个）。"""
        if self._renderer is None:
            return
        blocks = self.visible_blocks()
        missing = [b for b in blocks if b not in self._tiles]
        if not missing:
            return
        self._pending_seq = self._renderer.request(missing)

    # ---------------------------------------------------------------- 绘制
    def paintEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        if self._cam is None or not self._tiles:
            return
        ox, oy, zoom = self._image_to_widget()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, zoom < 1.0)
        for (bx, by), image in self._tiles.items():
            if image is None or image.isNull():
                continue
            target = QRect(
                round(ox + bx * zoom),
                round(oy + by * zoom),
                max(1, round(image.width() * zoom)),
                max(1, round(image.height() * zoom)),
            )
            if not target.intersects(self.rect()):
                continue
            painter.drawImage(target, image)
        painter.end()


__all__ = ["HighResOverlay", "PRELOAD_ZOOM"]
