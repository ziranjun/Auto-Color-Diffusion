# -*- coding: utf-8 -*-
"""导出成片：把**当前编辑参数**应用到全分辨率 RAW，写成 JPG 或 16-bit PNG。

为什么必须是后台线程
--------------------
`decode_camera_native()` 全分辨率 45MP 实测 **1262 ms / 270 MB**（`uint16`），
再加上分块渲染与编码，一次导出要 3–6 秒。放在 GUI 线程里窗口会整段冻死。
这里的线程模型与 `worker.py` 一致：latest-wins（按 `token` 丢弃过期结果）、
**绝不 `terminate()`**（见 `worker.py` 的说明）。

两种格式的两条渲染路径（为什么不能共用一条）
--------------------------------------------
· **JPG（8 bit）**：分块调 `pipeline.render_region()` —— 它内部就是
  `linear_from_camera` + `render_preview`，与预览**同一条路径**，颜色天然一致。
· **PNG（16 bit）**：分块调 `linear_from_camera` + `pipeline.render_16bit()` ——
  与 `render_preview` **同一套算术核心**（`_apply_*_f`），只是不在中途量化。
  ⚠ 所以 `(png16 >> 8)` 与 JPG **不是逐位相等**，实测 max 差 2–3 级、
  平均 0.67/255；这不是 bug —— 16 bit 的意义就在于不再中途量化。
  验收口径按 lead 定的：报 max / mean / >1 占比，**不把 maxdiff≠0 当失败**。

⚠ 16-bit RGB PNG **必须手写 chunk**（`Image.fromarray(u16, mode="RGB")` 会静默降
  8 bit：实测均值 0.1948→0.0014；三个 `I;16` 平面 `merge("RGB")` 直接抛
  `ValueError: mode mismatch`）。而且 **Pillow 读不回 16-bit RGB PNG**
  （`Image.open().mode` 永远是 `'RGB'`），校验必须用本项目自带的
  `read_png16()`（按规范自己解），不要用 Pillow 回读。
"""
from __future__ import annotations

import struct
import zlib
from pathlib import Path

import numpy as np
from PyQt6.QtCore import QThread, pyqtSignal

from ..i18n import T

# 分块高度：45MP 一次 `render_region` 会同时持有多个 float32 中间数组
# （H×W×3 × 4 B），按 2048 高的横条切能把峰值内存压到可控范围。
# 块之间**没有重叠**：`render_region` 是逐像素的（矩阵是线性的、LUT 是逐点的、
# 色相层是查表+线性变换），所以拼起来与整幅一次渲染完全相同。
TILE_HEIGHT = 2048


def overlap() -> int:
    """分块时上下各多渲多少行（消除空间算子的块边界接缝）。

    「效果」三项里有两个是**空间算子**（会读到邻居像素）：
        · 明度降噪 = guided filter，支撑范围约 **20 px**；
        · 锐化     = USM，支撑范围约 **8 px**。
    所以分块直接按 `TILE_HEIGHT` 切、拼起来会在块边界出现一条"接缝"
    （边界行少了上半/下半的邻居 ⇒ 处理强度与内部不同）。

    取两者的较大者再留余量 ⇒ **24 px**。与 `pipeline.render_region` 在 1:1
    查看路径用的 margin 同源（那边 20/8），保证"导出 == 屏幕上看到的"。

    ⚠ 这段重叠只在**上下方向**需要：两条路径都是按整幅宽度（x 从 0 到 w）
      切横条，左右不存在块边界。
    """
    return 24


# --------------------------------------------------------------------------
# 16-bit PNG 手写（本项目唯一可信的 16 bit 写出路径）
# --------------------------------------------------------------------------
def _png_chunk(tag: bytes, data: bytes) -> bytes:
    """一个 PNG chunk：长度 + 类型 + 数据 + CRC32（都给大端）。"""
    return (struct.pack(">I", len(data)) + tag + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))


def write_png16(path: str | Path, arr16: np.ndarray) -> int:
    """把 `uint16 H×W×3` 写成真正的 16 bit RGB PNG（color_type=2, bit_depth=16）。

    返回写出的字节数。**不要**用 Pillow 写 —— 见模块头的说明。

    实现要点：
      · 每行的过滤字节固定用 **0（None）**：过滤能减小体积，但过滤器是**逐字节**
        作用在有符号的差值上，对 16 bit 大端数据写错会静默改像素。导出优先保正确。
        （实测 45MP 用 None 约 60–130 MB，可接受；后续想优化再加 filter。）
      · 大端：PNG 规定多字节样本是**大端**，numpy 侧用 `>u2` 转一次。
    """
    a = np.ascontiguousarray(arr16, dtype=">u2")
    if a.ndim != 3 or a.shape[2] != 3:
        # 开发者内部错误（不是面向用户的文案）：走英文，不进 i18n 目录，
        # 也不会出现在界面上 —— 只有代码写错才会触发。
        raise ValueError("write_png16 expects a H x W x 3 uint16 array")
    hh, ww = a.shape[:2]
    # 每行 = 1 个过滤字节 + 3·W 个 2 字节样本
    raw = b"".join(b"\x00" + a[y].tobytes() for y in range(hh))
    ihdr = struct.pack(">IIBBBBB", ww, hh, 16, 2, 0, 0, 0)   # 16 bit, truecolor
    png = (b"\x89PNG\r\n\x1a\n"
           + _png_chunk(b"IHDR", ihdr)
           + _png_chunk(b"IDAT", zlib.compress(raw, 6))
           + _png_chunk(b"IEND", b""))
    p = Path(path)
    p.write_bytes(png)
    return len(png)


def read_png16(path: str | Path) -> np.ndarray:
    """按 PNG 规范**自己解**一个 16 bit RGB PNG，返回 `uint16 H×W×3`。

    ⚠ 为什么不用 Pillow 回读：`Image.open()` 对 16 bit RGB PNG 返回的是
      `mode='RGB'` / `uint8`（Pillow 不支持 16 bit 彩色读），**静默降到 8 bit**。
      本函数是导出后校验位深的唯一可信手段。

    只支持本项目自己写出的那种：8 位深以外一律抛错、过滤类型只接受 0。
    """
    data = Path(path).read_bytes()
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("not a PNG file")
    pos = 8
    width = height = depth = ctype = None
    idat = bytearray()
    while pos < len(data):
        ln = struct.unpack(">I", data[pos:pos + 4])[0]
        tag = data[pos + 4:pos + 8]
        body = data[pos + 8:pos + 8 + ln]
        pos += 12 + ln
        if tag == b"IHDR":
            width, height, depth, ctype = struct.unpack(">IIBB", body[:10])
        elif tag == b"IDAT":
            idat += body
        elif tag == b"IEND":
            break
    if depth != 16 or ctype != 2:
        raise ValueError(
            f"not a 16-bit RGB PNG (bit_depth={depth}, color_type={ctype})")
    raw = zlib.decompress(bytes(idat))
    stride = width * 3 * 2
    out = np.zeros((height, width, 3), dtype=np.uint16)
    for y in range(height):
        row = raw[y * (stride + 1):(y + 1) * (stride + 1)]
        if row[0] != 0:
            raise ValueError(
                f"row {y} uses filter {row[0]}; this reader only supports 0")
        out[y] = np.frombuffer(row[1:], dtype=">u2").reshape(width, 3)
    return out


# --------------------------------------------------------------------------
# 导出任务
# --------------------------------------------------------------------------
class ExportJob(QThread):
    """在后台把一张 RAW 按当前编辑参数导出成全分辨率 JPG / 16-bit PNG。

    参数全部**在 GUI 线程取好再传进来**（线程里不碰任何 widget）：
      `exposure_ev` / `knots` / `sat_gains` / `hue_layer` 就是 `RawPage` 当前
      渲染预览用的那一组 —— 保证"导出 == 屏幕上看到的那张"。
    """

    # (token, 已完成块数, 总块数) —— 进度提示用
    sig_progress = pyqtSignal(int, int, int)
    # (token, 输出路径, 耗时 ms, 文件字节数)
    sig_done = pyqtSignal(int, str, int, int)
    # (token, 错误说明) —— 失败必须让用户看见，不能静默
    sig_failed = pyqtSignal(int, str)
    # (token) —— 用户取消；调用方据此恢复按钮（**不发 sig_done/failed**）
    sig_cancelled = pyqtSignal(int)

    def __init__(
        self,
        token: int,
        src_path: str | Path,
        out_path: str | Path,
        *,
        fmt: str,
        exposure_ev: float = 0.0,
        knots=None,
        sat_gains=None,
        hue_layer=None,
        look_lut=None,
        chroma_nr: float = 0.0,
        luma_nr: float = 0.0,
        sharpen: float = 0.0,
        jpeg_quality: int = 95,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._token = int(token)
        self._src = str(src_path)
        self._out = str(out_path)
        self._fmt = fmt                         # "jpg" | "png16"
        self._exposure_ev = float(exposure_ev)
        self._knots = knots
        self._sat_gains = sat_gains
        self._hue_layer = hue_layer
        self._look_lut = look_lut
        # 「效果」三项（0..1）。**默认全 0 = 与加这三个参数之前逐像素相同**。
        self._chroma_nr = float(chroma_nr)
        self._luma_nr = float(luma_nr)
        self._sharpen = float(sharpen)
        self._quality = int(jpeg_quality)

    def run(self) -> None:  # noqa: D401 - Qt 约定
        import time

        t0 = time.perf_counter()
        try:
            from .pipeline import decode_camera_native, linear_from_camera, render_region

            # ① 全分辨率相机原生 uint16（45MP 实测 1262 ms / 270 MB）
            cam, matrix = decode_camera_native(self._src)
            h, w = cam.shape[:2]
            total = max(1, (h + TILE_HEIGHT - 1) // TILE_HEIGHT)

            # 公共参数（两条路径同名同义）
            kw = dict(
                exposure_ev=self._exposure_ev,
                knots=self._knots,
                sat_gains=self._sat_gains,
                hue_layer=self._hue_layer,
                look_lut=self._look_lut,
                chroma_nr=self._chroma_nr,
                luma_nr=self._luma_nr,
                sharpen=self._sharpen,
            )
            # 降噪/锐化是**空间算子**（支撑范围：明度降噪 ~20px、锐化 ~8px）⇒
            # 分块必须**上下各多渲 `overlap()` 行**，渲完裁掉再拼，否则块边界有接缝。
            # 全 0 时它们不生效 ⇒ 重叠白渲也**不影响结果**（逐像素仍与原来相同），
            # 只是多花一点时间；所以这里不做"全 0 就关掉重叠"的条件分支
            # —— 少一个分支就少一个两条路径不一致的机会。
            pad = overlap()

            if self._fmt == "png16":
                from .pipeline import render_16bit

                out16 = np.empty((h, w, 3), dtype=np.uint16)
                done = 0
                for y0 in range(0, h, TILE_HEIGHT):
                    if self.isInterruptionRequested():
                        self.sig_cancelled.emit(self._token)
                        return
                    y1 = min(h, y0 + TILE_HEIGHT)
                    # ① 带重叠切片（夹到图内）
                    ey0 = max(0, y0 - pad)
                    ey1 = min(h, y1 + pad)
                    tile = np.ascontiguousarray(cam[ey0:ey1, :, :3])
                    rendered = render_16bit(linear_from_camera(tile, matrix), **kw)
                    # ② 裁掉重叠部分，只取本块负责的那几行
                    out16[y0:y1] = rendered[y0 - ey0: y0 - ey0 + (y1 - y0)]
                    done += 1
                    self.sig_progress.emit(self._token, done, total)
                nbytes = write_png16(self._out, out16)
            else:
                # JPG：分块 render_region → 拼成 uint8 → Pillow 存
                from PIL import Image

                out8 = np.empty((h, w, 3), dtype=np.uint8)
                done = 0
                for y0 in range(0, h, TILE_HEIGHT):
                    if self.isInterruptionRequested():
                        self.sig_cancelled.emit(self._token)
                        return
                    y1 = min(h, y0 + TILE_HEIGHT)
                    qimg = render_region(cam, matrix, (0, y0, w, y1), **kw)
                    out8[y0:y1] = self._qimage_to_np(qimg)
                    done += 1
                    self.sig_progress.emit(self._token, done, total)
                Image.fromarray(np.ascontiguousarray(out8), mode="RGB").save(
                    self._out, format="JPEG", quality=self._quality, subsampling=0
                )
                nbytes = Path(self._out).stat().st_size
        except Exception as exc:  # noqa: BLE001 —— 任何失败都不该让进程退出
            # ⚠ 必须发 `sig_failed`：只 `raise` 的话 Qt 会把异常吞掉，
            #   界面上表现为"导出按钮点了没反应"（本项目最危险的静默失败）。
            self.sig_failed.emit(self._token, f"{type(exc).__name__}: {exc}")
            return
        elapsed = int(round((time.perf_counter() - t0) * 1000.0))
        self.sig_done.emit(self._token, self._out, elapsed, nbytes)

    @staticmethod
    def _qimage_to_np(qimg) -> np.ndarray:
        """`QImage`(RGB888) → `uint8 H×W×3`。

        ⚠ 必须按 `bytesPerLine()` 切：Qt 每行可能有对齐填充，直接
          `reshape(h, w, 3)` 会错行（本项目 §9 记过同类）。
        """
        w, h = qimg.width(), qimg.height()
        ptr = qimg.constBits()
        ptr.setsize(h * qimg.bytesPerLine())
        arr = np.frombuffer(bytes(ptr), dtype=np.uint8).reshape(h, qimg.bytesPerLine())
        return arr[:, : w * 3].reshape(h, w, 3).copy()


def next_available_path(base: Path, suffix: str, ext: str) -> Path:
    """`base + suffix + ext`；已存在则自动编号 `_2`、`_3`…（**绝不覆盖**）。

    ⚠ 这是导出"绝不覆盖原 RAW、也不覆盖既有成片"的落地点：RAW 本身不会撞名
      （扩展名不同），但用户可能对同一张图导出多次 —— 那时编号比覆盖安全。
    """
    candidate = base.with_name(f"{base.stem}{suffix}{ext}")
    n = 2
    while candidate.exists():
        candidate = base.with_name(f"{base.stem}{suffix}_{n}{ext}")
        n += 1
    return candidate


__all__ = ["ExportJob", "write_png16", "read_png16", "next_available_path", "TILE_HEIGHT"]
