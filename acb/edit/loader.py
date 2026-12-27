# -*- coding: utf-8 -*-
"""参考图与首帧加载：从 RAW 里取出**相机自己渲染的那份 JPEG**，按显示尺寸解码并摆正。

为什么是这条路（不是"先解 RAW"）
--------------------------------
用户的目标是「相机屏幕上看到的 vs 软件解码出来的，差异尽量小」。而**相机嵌入的
JPEG 就是相机带着它自己的全部处理（含逐传感器制造校正）渲染出来的**——它是唯一
同时具备"真值性"和"零成本"的参照。本机实测（best-of-5）：

    文件                 取字节    全尺寸解码   按显示尺寸解码
    R5 II 8192x5464      1.8 ms    298.4 ms     80.4 ms  (1800x1200)
    850D  6000x4000      0.5 ms    126.4 ms     46.7 ms  (1350x900)
    A7R3A 1616x1080      0.2 ms     18.8 ms     21.6 ms  (1347x900)
    对照：完整 RAW 解码（半尺寸 postprocess）              903 ms（45MP 外推）

⚠ **"取字节"不等于"能显示"**：`extract_thumb()` 只把 JPEG 字节拎出来，
真正解码成像素是另一个量级。所以首帧必须**按目标尺寸解码**（`QImageReader.
setScaledSize`，JPEG 原生支持 1/2·1/4·1/8 缩放），而不是先全解再缩。

⚠ **方向必须摆正**：`extract_thumb()` 返回的是**文件里原样存的** JPEG，
不带任何旋转。本机四个样本的嵌入 JPEG 各自带 EXIF Orientation
（8/6/8/8，与 RAW 一致），用 `QImageReader.setAutoTransform(True)` 一步摆正
（实测 20–310 ms 里已含这一步，额外开销可忽略）。
**不要为了方向去调 exiftool**（300–986 ms）——那会把首帧收益全部吃掉。

⚠ **参考图的色彩空间不在本模块判定**（这是 `G-REF` 门禁的事，见实施流程 2.12）：
嵌入 JPEG 通常**没有 ICC**，机型色彩空间要从 MakerNotes 的 `ColorSpace` 读
（exiftool，慢）或按规范默认 sRGB。本模块只负责"把像素取出来并摆正"，
**不臆测色彩空间**——由调用方带着 `G-REF` 的结论来用。
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path

import rawpy
from PyQt6.QtCore import QBuffer, QByteArray, QSize
from PyQt6.QtGui import QImage, QImageReader


@dataclass(frozen=True)
class FirstFrame:
    """一次首帧加载的结果（全部字段都是实测值，便于界面上"说得清"）。"""

    path: Path
    image: QImage            # 已按 EXIF 摆正、已按目标尺寸解码
    thumb_bytes: int         # 嵌入 JPEG 的字节数
    decoded_size: tuple[int, int]   # 摆正后的像素尺寸
    elapsed_ms: float        # 从开文件到拿到 QImage 的总耗时
    color_space: str = "sRGB"       # 嵌入 JPEG 自己的 EXIF ColorSpace（"sRGB"/"AdobeRGB"）

    @property
    def portrait(self) -> bool:
        return self.decoded_size[1] > self.decoded_size[0]


def _decode_jpeg(data: bytes, long_edge: int | None) -> QImage | None:
    """把 JPEG 字节按 `long_edge`（长边像素）解码，并按 EXIF 摆正。

    `long_edge=None` 表示全尺寸（拟合/导出需要原分辨率时才用，代价见模块头实测）。
    """
    ba = QByteArray(data)
    buf = QBuffer(ba)
    buf.open(QBuffer.OpenModeFlag.ReadOnly)
    reader = QImageReader(buf)
    reader.setAutoTransform(True)          # ← 按嵌入 JPEG 自己的 EXIF 摆正
    if long_edge is not None and long_edge > 0:
        size = reader.size()               # 解码前就能问到原始尺寸（不用解像素）
        # ⚠ `size()` 是**未摆正**的尺寸；setAutoTransform 之后输出会转置，
        #   所以这里先按"未摆正"的长边算缩放，Qt 转置后长边仍等于 long_edge。
        if size.isValid() and max(size.width(), size.height()) > long_edge:
            scale = long_edge / float(max(size.width(), size.height()))
            w = max(1, round(size.width() * scale))
            h = max(1, round(size.height() * scale))
            reader.setScaledSize(QSize(w, h))
    img = reader.read()
    if img.isNull():
        return None
    return img


def _embedded_jpeg(path: Path) -> bytes | None:
    """取文件里的嵌入 JPEG 字节；rawpy 打不开时退到 TIFF 直读。

    ⚠ 为什么要这条后备：ACR 的「渲染 DNG」是 **JPEG XL 压缩的 LinearRaw**，
      LibRaw 0.22.1 在 unpack 阶段就放弃（`extract_thumb` 抛
      `LibRawOutOfOrderCallError`）。但这类文件 IFD0 里仍有一张 171×256 的 JPEG
      （`Compression=7`），是文件里**唯一**带 ACR 观感的参考图 —— 有它，
      影调拟合才能工作；没有它，管线只能退回"朴素 sRGB 编码"。

    只有 rawpy 抛异常时才走 TIFF 直读：正常文件的 `extract_thumb` 更快、
    而且能拿到**最大**那张预览（DNG 可能有多个预览 IFD）。
    """
    try:
        with rawpy.imread(str(path)) as raw:
            thumb = raw.extract_thumb()
        if thumb.format != rawpy.ThumbFormat.JPEG:
            return None
        return bytes(thumb.data)
    except Exception:  # noqa: BLE001 —— 换成直读后备；拿不到就返回 None
        try:
            from .dng_linear import embedded_jpeg

            return embedded_jpeg(path)
        except Exception:  # noqa: BLE001
            return None


def load_thumb_frame(path: str | Path, *, long_edge: int = 135) -> QImage | None:
    """只取**缩略图**：嵌入 JPEG → 已按 EXIF 摆正的 `QImage`（长边 = `long_edge`）。

    与 `load_first_frame` 的差别只有两点，都是为了照片条：
      ① **不读 ColorSpace**（省 ~8 ms/张）—— 缩略图只负责"认出是哪张"，
         不参与拟合，色彩空间对它没有意义；
      ② 不构造 `FirstFrame`，直接返回 `QImage`。

    `long_edge` 要由调用方按**设备像素**给出（`round(54 * dpr)`，本机 dpr 2.5
    ⇒ 135），且必须由调用方从 widget 取好再传进来（worker 线程不能碰 widget）。

    ⚠ 为什么走 `_decode_jpeg`（`QImageReader.setScaledSize`）而不是
      `QImage.fromData()` 再 `scaled()`：嵌入 JPEG 是 **8192×5464 全尺寸**
      （实测 18 张 4.5–6.2 MB/张）。`setScaledSize` 让 Qt 在 DCT 抽样后直接
      输出目标尺寸，实测 **24.2 ms/张（18 张 467.6 ms）**；`fromData` 全解
      （8192×5464）再缩是 **116 ms/张**，慢 4.4 倍。
      ⚠ `setScaledSize(135)` 的返回值**就是 90×135**，不是 1024 的中间图
        （实测），所以**不需要再补一次 `scaled()`**。

    ⚠ 线程：本函数会在后台 `QThread` 里被调用，**只返回 `QImage`**（跨线程安全）。
      不要在这里返回 `QPixmap`/`QIcon` —— GUI 对象在非 GUI 线程构造会崩。
      每次调用都在函数内部新建自己的 `QImageReader`（它不跨线程复用）。
    """
    p = Path(path)
    data = _embedded_jpeg(p)
    if data is None:
        return None
    return _decode_jpeg(data, long_edge)


def load_first_frame(path: str | Path, *, long_edge: int = 1600) -> FirstFrame | None:
    """取一张 RAW 的首帧（相机渲染的嵌入 JPEG），按 `long_edge` 解码并摆正。

    返回 `None` 表示"这张文件里没有可用的嵌入 JPEG"——调用方应当**点名**
    （本项目最危险的失败模式是静默），而不是悄悄显示空白。

    为什么默认长边 1600：R 页预览卡片在 1280 窗口下约 678px 宽、
    最大化时约 1058px；1600 已经覆盖高 DPI（2× 屏 = 2116 物理px 时仍够）。
    拟合层另有一路 `long_edge=512`（拟合只需 256px，见实施流程 2.9）。
    """
    p = Path(path)
    t0 = time.perf_counter()
    data = _embedded_jpeg(p)
    if data is None:
        # 少数文件只给位图缩略图（非 JPEG），或 LibRaw 与 TIFF 直读都拿不到预览。
        return None
    img = _decode_jpeg(data, long_edge)
    if img is None:
        return None
    # ⚠ 嵌入 JPEG 可能是 **Adobe RGB**（用户实测：R5m2 与部分 850D 都是）。
    #   这份图是拟合影调/饱和度的真值，色彩空间判错就会"越调越偏"。
    #   读它自己的 EXIF ColorSpace（约 0.2 ms）；不用 exiftool（300–986 ms）。
    from .colorspace import read_jpeg_color_space

    return FirstFrame(
        path=p,
        image=img,
        thumb_bytes=len(data),
        decoded_size=(img.width(), img.height()),
        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
        color_space=read_jpeg_color_space(data),
    )
