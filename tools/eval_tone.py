# -*- coding: utf-8 -*-
"""Batch tone evaluation: compare our render against the camera JPEG, per file.

Why this tool (2026-10-18)
--------------------------
Earlier tuning failed repeatedly because the metric did not match what the user saw.
This tool turns the acceptance criteria into a batch-runnable table so changes are
decided by data, not by one-by-one eyeballing.

Criteria (all vs the camera JPEG; smaller is better)
----------------------------------------------------
1. clip  : difference in percent of pixels reaching 255 (counted on the MAX channel).
2. mean  : whole-image mean drift (0-255 scale).
3. dE76  : overall colour difference (dE76; comparable across our own versions only).
4. dhue  : SIGNED median hue error in degrees. Must be signed -- an absolute value
           cannot tell a systematic rotation apart from symmetric noise.

dE76 的**标尺**（2026-10-18 实测，18 张；别把它当成"越低越好"的无底洞）
-------------------------------------------------------------------
相机 JPEG 是**成品渲染**（机内预设 + 锐化 + 降噪 + 镜头校正），任何"从 RAW 解出来"
的结果与它之间都有结构性差异。同一批图、同一指标：

    LibRaw 自带 sRGB 管线（no_auto_bright）  平均 dE76 = 22.12
    LibRaw 自带 sRGB 管线（auto_bright）     平均 dE76 = 15.49
    本管线                                   平均 dE76 = **10.23**（18/18 优于 LibRaw）

⇒ `LIMIT_DE76 = 6.0` 是**理想值**，不是可达门限；它主要受"是否复刻机内 picture
style 的饱和度/对比"影响，而不受色彩正确性影响。判断色彩是否走对，看 **dhue**
（有符号）和 `--no-curve` 下的 dhue（只测色彩、不混影调）。

Usage:
    python tools/eval_tone.py --dir "<folder>" [--limit 8] [--glob *.CR3]
Read-only: no writes, no rendering changes.
"""
from __future__ import annotations

import argparse
import glob
import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np
from PyQt6.QtWidgets import QApplication

from acb.edit.colorspace import adobe_rgb_to_srgb
from acb.edit.loader import load_first_frame
from acb.edit.pipeline import decode_linear_srgb, render_preview
from acb.edit.tone import estimate_hue_layer, estimate_tone_curve

LIMIT_CLIP_PP = 2.0
LIMIT_MEAN = 1.0
LIMIT_DE76 = 6.0
LIMIT_DHUE = 8.0
LIMIT_DBLACK = 8.0   # 黑场（p0.1 分位）允许偏差，单位 0–255 级；只提示不判 FAIL

app = QApplication.instance() or QApplication([])
_EXIFTOOL = None


def true_color_space(path: str, fallback: str) -> str:
    """Read MakerNotes `ColorSpace` via exiftool.

    The embedded JPEG has neither ICC nor EXIF ColorSpace (Canon records Adobe RGB
    only in MakerNotes), so `load_first_frame` always reports sRGB. Measuring against
    a wrongly decoded reference produces a one-directional hue rotation -- exactly
    the +15 deg systematic offset seen in the first evaluation table.
    """
    global _EXIFTOOL
    # 佳能命名规则（用户 2026-10-18 提供）：默认 sRGB 用 `IMG_*` 等；
    # **Adobe RGB 的文件名前面带下划线**（`_MG_`、`_G4A`）。这条是零成本的强信号，
    # 用作交叉校验：exiftool 读得到就以它为准，读不到就用这条兜底。
    guess = "AdobeRGB" if os.path.basename(path).startswith("_") else "sRGB"
    if _EXIFTOOL is None:
        from acb.raw.exiftool import ExiftoolRunner

        _EXIFTOOL = ExiftoolRunner()
    try:
        tags = _EXIFTOOL.read_tags(Path(path), ["ColorSpace"])
        value = (tags.get("ColorSpace") or "").strip().lower()
        if "adobe" in value:
            return "AdobeRGB"
        if "srgb" in value:
            return "sRGB"
    except Exception:  # noqa: BLE001 - fall back to the naming rule
        pass
    return guess


def qimage_to_rgb01(image) -> np.ndarray:
    conv = image.convertToFormat(image.Format.Format_RGB888)
    ptr = conv.constBits()
    ptr.setsize(conv.sizeInBytes())
    buf = np.frombuffer(bytes(ptr.asstring(conv.sizeInBytes())), dtype=np.uint8)
    rows = buf.reshape(conv.height(), conv.bytesPerLine())
    rows = rows[:, : conv.width() * 3].reshape(conv.height(), conv.width(), 3)
    return rows.astype(np.float64) / 255.0


def srgb_to_lab(rgb01: np.ndarray) -> np.ndarray:
    v = np.clip(rgb01, 0, 1)
    lin = np.where(v <= 0.04045, v / 12.92, ((v + 0.055) / 1.055) ** 2.4)
    m = np.array([[0.4124564, 0.3575761, 0.1804375],
                  [0.2126729, 0.7151522, 0.0721750],
                  [0.0193339, 0.1191920, 0.9503041]])
    xyz = lin @ m.T
    t = xyz / np.array([0.95047, 1.0, 1.08883])
    d = 6.0 / 29.0
    f = np.where(t > d ** 3, np.cbrt(t), t / (3 * d * d) + 4.0 / 29.0)
    return np.stack([116 * f[..., 1] - 16,
                     500 * (f[..., 0] - f[..., 1]),
                     200 * (f[..., 1] - f[..., 2])], axis=-1)


def evaluate(path: str, use_curve: bool = True, use_look: bool = True) -> dict[str, float] | None:
    frame = load_first_frame(path, long_edge=2048)
    if frame is None:
        return None
    ref = qimage_to_rgb01(frame.image)
    if true_color_space(path, frame.color_space) != "sRGB":
        ref = adobe_rgb_to_srgb(ref)

    linear = decode_linear_srgb(path)
    if use_curve:
        knots = estimate_tone_curve(linear.rgb, ref)
        if knots is None:
            return None
        # ⚠⚠ 必须把**观感层（12 扇区色相 + 12×3 饱和度增益）也叠上**，否则测的不是
        #   用户在 UI 里看到的画面。2026-10-18 由子智能体发现：本工具此前**从不叠**
        #   这一层，导致"我方 C* 只有相机 0.50"这类结论是在一个用户根本看不到的
        #   渲染上量出来的（UI 实际是 0.80）。
        #   估色的输入必须与应用的输入同源（都是「仅影调」的渲染），顺序不可颠倒。
        ours_img = render_preview(linear, exposure_ev=0.0, knots=knots)
        if use_look:
            hue_layer = estimate_hue_layer(qimage_to_rgb01(ours_img), ref)
            if hue_layer is not None:
                ours_img = render_preview(
                    linear, exposure_ev=0.0, knots=knots, hue_layer=hue_layer
                )
        ours = qimage_to_rgb01(ours_img)
    else:
        # 「跳过影调曲线」对照：工作空间**已经是线性 sRGB**，所以只做 sRGB 编码即可。
        # 用来判断色相偏差来自曲线（逐通道非线性会旋转色相）还是来自更上游。
        lin = np.clip(linear.rgb, 0.0, None)
        enc = np.where(lin <= 0.0031308, lin * 12.92,
                       1.055 * np.power(lin, 1.0 / 2.4) - 0.055)
        ours = np.clip(enc, 0.0, 1.0)

    from acb.edit.tone import _resize_rgb_float

    n = min(ref.shape[0], ours.shape[0])
    m = min(ref.shape[1], ours.shape[1])
    ref_s = _resize_rgb_float(ref, (m, n))
    ours_s = _resize_rgb_float(ours, (m, n))

    def clip_pct(a: np.ndarray) -> float:
        return 100.0 * float(np.mean(np.max(a, axis=-1) >= 254.0 / 255.0))

    clip = abs(clip_pct(ours_s) - clip_pct(ref_s))
    mean_drift = abs(ours_s.mean() - ref_s.mean()) * 255.0

    # ---------------------------------------------------------------- 黑场（2026-10-18 新增）
    # ⚠ 本工具此前**只量化白色溢出**（clip 只看 ≥254/255），而用户报的
    #   「黑色部分也有溢出」在这张表里根本不会体现 —— 这正是它潜伏这么久的原因。
    #   黑场用**分位数**（0.1% 与 1% 处的最大通道值），它只依赖直方图，
    #   所以几何错位（DNG 预览做过 WarpRectilinear 校正）也照样可比。
    def dark_level(a: np.ndarray, q: float) -> float:
        return float(np.percentile(np.max(a, axis=-1), q)) * 255.0

    dblack = abs(dark_level(ours_s, 0.1) - dark_level(ref_s, 0.1))
    dblack1 = abs(dark_level(ours_s, 1.0) - dark_level(ref_s, 1.0))

    lab_o = srgb_to_lab(ours_s)
    lab_r = srgb_to_lab(ref_s)
    de = float(np.sqrt(((lab_o - lab_r) ** 2).sum(-1)).mean())

    c_r = np.hypot(lab_r[..., 1], lab_r[..., 2])
    h_o = (np.degrees(np.arctan2(lab_o[..., 2], lab_o[..., 1])) + 360.0) % 360.0
    h_r = (np.degrees(np.arctan2(lab_r[..., 2], lab_r[..., 1])) + 360.0) % 360.0
    sel = (c_r > 12) & (lab_r[..., 0] > 15) & (lab_r[..., 0] < 95)
    signed = ((h_o - h_r + 180.0) % 360.0) - 180.0
    if int(sel.sum()) > 500:
        dhue = float(np.median(signed[sel]))
        spread = float(np.percentile(np.abs(signed[sel]), 75))
    else:
        dhue = float("nan")
        spread = float("nan")
    # 黑场超标**不直接判 FAIL**（历史基线没有这一项，避免整表变色），
    # 但会在 verdict 里点名 —— 修复前 DNG 的 p0.1 偏差是 **89 级**，修复后 1 级。
    black_note = ""
    if max(dblack, dblack1) > LIMIT_DBLACK:
        black_note = " ?BLACK(%.0f/%.0f)" % (dblack, dblack1)
    return {"clip": clip, "mean": mean_drift, "de76": de, "dhue": dhue, "spread": spread,
            "dblack": dblack, "dblack1": dblack1, "black_note": black_note}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dir", required=True)
    parser.add_argument("--glob", default="*.CR3")
    parser.add_argument("--limit", type=int, default=8)
    parser.add_argument("--no-look", action="store_true",
                        help="skip the fitted look layer (hue/saturation)")
    parser.add_argument("--no-curve", action="store_true",
                        help="skip the tone curve (matrix + sRGB encode only)")
    args = parser.parse_args()

    files = sorted(glob.glob(os.path.join(args.dir, args.glob)))[: args.limit]
    if not files:
        print("no files matched")
        return 1

    print("%-16s %7s %7s %7s %10s %8s %7s  %s"
          % ("file", "clip_pp", "mean", "dE76", "dhue_signed", "spread", "dblack", "verdict"))
    rows = []
    for path in files:
        try:
            result = evaluate(path, use_curve=not args.no_curve, use_look=not args.no_look)
        except Exception as exc:  # noqa: BLE001 - one bad file must not stop the batch
            print("%-16s  failed: %s" % (os.path.basename(path)[:16], type(exc).__name__))
            continue
        if result is None:
            print("%-16s  no reference" % os.path.basename(path)[:16])
            continue
        ok = (
            result["clip"] <= LIMIT_CLIP_PP
            and result["mean"] <= LIMIT_MEAN
            and result["de76"] <= LIMIT_DE76
            and (np.isnan(result["dhue"]) or abs(result["dhue"]) <= LIMIT_DHUE)
        )
        rows.append(result)
        print("%-16s %7.2f %7.2f %7.2f %+10.1f %8.1f %7.1f  %s" % (
            os.path.basename(path)[:16], result["clip"], result["mean"],
            result["de76"], result["dhue"], result["spread"], result["dblack"],
            ("PASS" if ok else "FAIL") + result["black_note"]))

    if not rows:
        return 1
    print("\nsummary (%d files): clip %.2fpp / mean %.2f / dE76 %.2f / dhue %+.1f deg"
          % (len(rows),
             float(np.mean([r["clip"] for r in rows])),
             float(np.mean([r["mean"] for r in rows])),
             float(np.mean([r["de76"] for r in rows])),
             float(np.nanmean([r["dhue"] for r in rows]))))
    print("black: dblack(p0.1) 中位 %.1f 级（>%.0f 会标 ?BLACK）"
          % (float(np.median([r["dblack"] for r in rows])), LIMIT_DBLACK))
    print("limits: clip<=%.1fpp  mean<=%.1f  dE76<=%.1f  |dhue|<=%.0f deg"
          % (LIMIT_CLIP_PP, LIMIT_MEAN, LIMIT_DE76, LIMIT_DHUE))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
