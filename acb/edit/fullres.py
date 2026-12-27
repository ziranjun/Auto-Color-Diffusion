# -*- coding: utf-8 -*-
"""1:1 分块渲染：把**全分辨率** RAW 按可见区块渲染出来，替换掉"2048 预览放大"的糊图。

为什么需要它
------------
预览路径 `decode_linear_srgb()` 只解到 2048 长边（跟手，每帧 ~19 ms）。用户一旦
放大到 1:1 或更大，看到的就是**2048 被插值放大**的结果 —— 实测 1:1 全分辨率
区域的高频能量（Laplacian）是 2048 平滑放大的 **16.6 倍**，肉眼差别非常明显。

内存与线程（这是本模块的全部设计约束）
--------------------------------------
· 全分辨率相机原生 `uint16`：45MP 实测 **1311 ms / 271 MB**（RSS +272 MB）；
· **绝不能保留两份**：切图必须先释放旧的（否则切 5 张就吃 1.3 GB）；
· 解码在后台线程；**渲染块**也在后台线程（单块 512² 约 30 ms，在主线程会掉帧）。

与预览的颜色关系
----------------
每块都走 `pipeline.render_region()` —— 它内部是 `linear_from_camera` + `render_preview`，
**与整幅预览同一条路径**（已验证带符号偏差 ≤1.5/255）。本模块**不自己拼矩阵/曲线**，
只负责"切哪一块、什么时候切、放在哪"。

⚠ `render_region` 的参数在 GUI 线程取好再传进来（与 `ExportJob` 同样的规矩）：
  编辑参数（曝光/曲线/观感层）随时可能被用户改，线程里不能读 widget。
"""
from __future__ import annotations

import threading
from pathlib import Path

import numpy as np
from PyQt6.QtCore import QThread, pyqtSignal

# 每次渲染的最大块边长（像素）。512² 实测 30 ms；再大主线程搬运/绘制就吃力，
# 再小则块数太多、每个块都有一次切片+矩阵乘的固定开销。
TILE_EDGE = 512
# 缓存多少块（LRU）。每块 512² RGB ≈ 0.75 MB，40 块 ≈ 30 MB —— 平移时命中率很高。
MAX_CACHED_TILES = 40


class FullResLoader(QThread):
    """在后台把一张 RAW 解成**全分辨率相机原生 uint16**（271 MB，必须在单独线程）。

    只有一个职责：`decode_camera_native()`。解完发 `sig_ready(token, cam, matrix)`；
    调用方**必须**在换图/退出 1:1 时把引用丢掉（`del` + `gc.collect()`），
    这就是"释放 270 MB"的落地点。
    """

    sig_ready = pyqtSignal(int, object, object)     # (token, cam_u16, matrix)
    sig_failed = pyqtSignal(int, str)

    def __init__(self, token: int, path: str | Path, parent=None) -> None:
        super().__init__(parent)
        self._token = int(token)
        self._path = str(path)

    def run(self) -> None:  # noqa: D401 - Qt 约定
        try:
            from .pipeline import decode_camera_native

            cam, matrix = decode_camera_native(self._path)
        except Exception as exc:  # noqa: BLE001 —— 失败必须让用户看见
            self.sig_failed.emit(self._token, f"{type(exc).__name__}: {exc}")
            return
        self.sig_ready.emit(self._token, cam, matrix)


class TileRenderer(QThread):
    """后台按请求渲染若干块（`render_region`），逐块回传。

    请求队列是**最新优先**的：用户拖动/平移时不断产生新的可见区域，
    旧区域没渲完也没关系 —— 每块带 `seq`，调用方只收最新的那批。
    """

    # (token, seq, x0, y0, QImage)
    sig_tile = pyqtSignal(int, int, int, int, object)
    # (token, 错误说明)
    sig_failed = pyqtSignal(int, str)

    def __init__(
        self,
        token: int,
        cam: np.ndarray,
        matrix: np.ndarray,
        *,
        exposure_ev: float = 0.0,
        knots=None,
        sat_gains=None,
        hue_layer=None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._token = int(token)
        self._cam = cam
        self._matrix = matrix
        self._kwargs = dict(
            exposure_ev=float(exposure_ev),
            knots=knots,
            sat_gains=sat_gains,
            hue_layer=hue_layer,
        )
        self._seq = 0
        self._pending: list[tuple[int, int, int]] = []   # (seq, x0, y0)
        self._lock = threading.Lock()

    def request(self, blocks: list[tuple[int, int]]) -> int:
        """排入一批块（`(x0, y0)` 列表），返回本次的 `seq`。

        ⚠ 只保留**最新一批**：`self._pending` 每次整体替换。用户连拖时中间那些
          区域根本不会再显示，渲了也是白烧 CPU。
        """
        with self._lock:
            self._seq += 1
            self._pending = [(self._seq, x0, y0) for (x0, y0) in blocks]
            return self._seq

    def _take(self):
        with self._lock:
            if not self._pending:
                return None
            return self._pending.pop(0)

    def run(self) -> None:  # noqa: D401 - Qt 约定
        from .pipeline import render_region

        h, w = self._cam.shape[:2]
        while True:
            if self.isInterruptionRequested():
                return
            item = self._take()
            if item is None:
                # 没有待渲的块：睡一会儿再看（不占 CPU；退出由中断标志驱动）
                self.msleep(15)
                continue
            seq, x0, y0 = item
            x1 = min(w, x0 + TILE_EDGE)
            y1 = min(h, y0 + TILE_EDGE)
            if x1 <= x0 or y1 <= y0:
                continue
            try:
                img = render_region(
                    self._cam, self._matrix, (x0, y0, x1, y1), **self._kwargs
                )
            except Exception as exc:  # noqa: BLE001
                self.sig_failed.emit(self._token, f"{type(exc).__name__}: {exc}")
                return
            self.sig_tile.emit(self._token, seq, x0, y0, img)


__all__ = ["FullResLoader", "TileRenderer", "TILE_EDGE", "MAX_CACHED_TILES"]
