# -*- coding: utf-8 -*-
"""后台解码线程：把"打开一张 RAW"的 380 ms 挪出 GUI 线程。

为什么要线程
------------
`decode_linear_srgb()` 实测 **379–406 ms**（45MP 半尺寸解码 + BOX 缩减）。
放在 GUI 线程里，窗口会**冻住近半秒**（连"取消"都点不动），这在编辑器里不可接受。
而**滑杆不在这里**：曝光重渲染只要 **11–14 ms**，直接在 GUI 线程跑反而更简单、
更跟手（少一次跨线程拷贝 QImage）。

"最新一次有效"（latest wins）
----------------------------
用户可能连续拖入好几张图。每次 `open_raw` 递增一个 `token`，旧线程的结果
**照样会回来，但按 token 丢弃**——不去 `terminate()` 线程：`terminate()` 会在
任意点杀死 Python 线程（可能正好在 numpy 释放缓冲时），崩法极难查。
丢弃比杀死安全得多，代价只是多算一次（最多几百毫秒的后台 CPU）。

⚠ QThread 实例必须被调用方**持有引用**（`self._loader`）：Python 侧被 GC 掉的
  QThread 还在跑，会导致 "QThread: Destroyed while thread is still running" 直接崩。
"""
from __future__ import annotations

from pathlib import Path

from PyQt6.QtCore import QThread, pyqtSignal

from .pipeline import PREVIEW_LONG_EDGE, LinearImage, decode_linear_srgb


class LinearImageLoader(QThread):
    """在后台把一张 RAW 解码成线性 sRGB。"""

    # (token, LinearImage) —— token 供调用方判断"这是不是最新一次请求"
    sig_done = pyqtSignal(int, object)
    # (token, 错误说明) —— 解码失败要让用户看见，不能静默空白
    sig_failed = pyqtSignal(int, str)
    # (token, 色彩空间 "sRGB"/"AdobeRGB") —— **先发**，解码之前就要用它对参考图做转换
    sig_color_space = pyqtSignal(int, str)

    def __init__(
        self,
        token: int,
        path: str | Path,
        long_edge: int = PREVIEW_LONG_EDGE,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._token = int(token)
        self._path = str(path)
        self._long_edge = int(long_edge)

    def _read_color_space(self) -> str:
        """读 MakerNotes 的 `ColorSpace`（佳能的 Adobe RGB 只记在这里，嵌入 JPEG 里没有）。

        ⚠ 为什么必须读：用户实测 `_G4A1439.CR3` 等一批佳能文件的嵌入 JPEG 是
          **Adobe RGB**，而我们拿它当 sRGB 当真值拟合 ⇒ 越调越艳（"颜色偏得离谱"）。
          嵌入 JPEG 自身**无 ICC、无 EXIF ColorSpace**，所以只能走 exiftool；
          放在这个后台线程里做，不阻塞首帧（exiftool 约 300 ms）。
        """
        try:
            global _EXIFTOOL
            if _EXIFTOOL is None:
                from ..raw.exiftool import ExiftoolRunner

                _EXIFTOOL = ExiftoolRunner()
            if not getattr(_EXIFTOOL, "available", False):
                return "sRGB"
            tags = _EXIFTOOL.read_tags(Path(self._path), ["ColorSpace"])
            value = (tags.get("ColorSpace") or "").strip().lower()
            if "adobe" in value:
                return "AdobeRGB"
        except Exception:  # noqa: BLE001 —— 读不到就按 sRGB（绝大多数默认），不该拦住解码
            return "sRGB"
        return "sRGB"

    def run(self) -> None:  # noqa: D401 - Qt 约定
        try:
            space = self._read_color_space()
            self.sig_color_space.emit(self._token, space)
            image = decode_linear_srgb(self._path, long_edge=self._long_edge)
        except Exception as exc:  # noqa: BLE001 —— 任何解码失败都不该让进程退出
            self.sig_failed.emit(self._token, f"{type(exc).__name__}: {exc}")
            return
        self.sig_done.emit(self._token, image)


class ThumbnailLoader(QThread):
    """照片条：在后台把**一批** RAW 的缩略图逐张解出来。

    为什么是"一批"而不是"一次一张"
    ------------------------------
    照片条要的是**同一个文件夹里的全部缩略图**。如果每张开一个线程，18 张就是
    18 个线程 + 18 次启动开销；而且切图时会把整批重来。所以这里一个线程跑一批，
    按顺序逐张 emit —— 每解出一张界面就能画一张（`sig_thumb` 逐张发）。
    实测 18 张 CR3：**467.6 ms**（中位 24.2 ms/张）。

    三种"优先级"分别由谁负责（lead 2026-10-18 定的分工）
    ---------------------------------------------------
    · **当前图优先**：构造时传 `current_index`，线程先解那一张，再按顺序补齐；
    · **同文件夹切图不重启**：调用方调 `set_current_index()` —— 线程不会重启，
      正在解的那张解完继续，只是"当前图"变了（下次建批次时才会生效）；
    · **换文件夹才重建**：调用方发现目录变了才新建一个 `ThumbnailLoader`。

    latest-wins：换**文件夹**时调用方递增 `token`，旧线程的结果照样回来但按 token
    丢弃（**不要 `terminate()`**，理由同 `LinearImageLoader`：terminate 会在任意点
    杀死 Python 线程，可能正好在 numpy/Qt 释放缓冲，崩法极难查）。同一文件夹内
    切图**不改 token**。

    ⚠ QThread 实例必须被调用方**持有引用**，否则 Python 侧 GC 掉它而线程还在跑
      ⇒ "QThread: Destroyed while thread is still running" 直接崩。
    """

    # (token, index, QImage) —— index 是该图在 `paths` 里的下标
    sig_thumb = pyqtSignal(int, int, object)
    # (token, 解出的张数, 总张数) —— 整批跑完
    sig_finished = pyqtSignal(int, int, int)

    def __init__(
        self,
        token: int,
        paths: list[str | Path],
        long_edge: int,
        current_index: int = 0,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._token = int(token)
        self._paths = [str(p) for p in paths]
        self._long_edge = int(long_edge)
        self._current = int(current_index)

    def set_current_index(self, index: int) -> None:
        """记下"当前图"（同一文件夹内切图用）。线程**不重启**，已解的照旧发回来。"""
        self._current = int(index)

    def _order(self) -> list[int]:
        """解码顺序：当前图优先，其余按文件顺序（当前图不重复解）。"""
        total = len(self._paths)
        first = self._current if 0 <= self._current < total else 0
        return [first] + [i for i in range(total) if i != first]

    def run(self) -> None:  # noqa: D401 - Qt 约定
        from .loader import load_thumb_frame

        total = len(self._paths)
        done = 0
        for idx in self._order():
            if self.isInterruptionRequested():
                break
            try:
                img = load_thumb_frame(self._paths[idx], long_edge=self._long_edge)
            except Exception:  # noqa: BLE001 —— 单张失败不该拖垮整条
                continue
            if img is not None and not img.isNull():
                done += 1
                self.sig_thumb.emit(self._token, idx, img)
        self.sig_finished.emit(self._token, done, total)


# exiftool 运行器（懒创建、进程内复用：探测一次约几百毫秒，不能每条都建）。
_EXIFTOOL = None


__all__ = ["LinearImageLoader", "LinearImage", "ThumbnailLoader"]
