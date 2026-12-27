# -*- coding: utf-8 -*-
"""参考图的色彩空间：识别嵌入 JPEG 的 Adobe RGB 并转成 sRGB。

为什么必须做
------------
用户 2026-10-18 报"所有佳能 RAW 颜色偏得离谱"。根因实测：**佳能可以把嵌入 JPEG
存成 Adobe RGB**（`MakerNotes.ColorSpace` 与嵌入 JPEG 自己的 EXIF `ColorSpace=2`）：

    _G4A1439.CR3  Canon EOS R5m2  Adobe RGB   ← 我们一直当 sRGB
    _MG_4407.CR3  Canon EOS 850D  Adobe RGB
    IMG_2509.CR3  Canon EOS 850D  sRGB

把 Adobe RGB 的数值当 sRGB 解，画面会**明显更艳、色相也偏**；而这份参考图正是
我们拟合影调与饱和度的**真值** ⇒ 拟合会朝错误方向拉，越调越偏。
（这正是实施流程 2.12「G-REF 硬门禁」里那条：判定不出就不能默认按 sRGB 蒙混。）

实现选择
--------
· **识别**：直接读嵌入 JPEG 自己的 EXIF `ColorSpace`（0xA001，2 = Adobe RGB）。
  用 Pillow 读元数据约 0.2 ms；不用 exiftool（300–986 ms，会把首帧收益吃光）。
· **转换**：用闭式矩阵 + 幂函数，不依赖 ICC 文件（项目里虽有
  `assets/icc/AdobeRGB1998-compatible.icc`，但闭式实现能直接作用于 float 数组，
  不需要 8 bit 往返）。
"""
from __future__ import annotations

import io

import numpy as np

# Adobe RGB (1998)：D65 白点，gamma = 563/256。
ADOBE_GAMMA = 563.0 / 256.0

# 线性 RGB ↔ XYZ(D65)。数值取自 IEC 61966-2-1 / Adobe RGB 规范。
SRGB_TO_XYZ_D65 = np.array(
    [
        [0.4124564, 0.3575761, 0.1804375],
        [0.2126729, 0.7151522, 0.0721750],
        [0.0193339, 0.1191920, 0.9503041],
    ]
)
ADOBE_TO_XYZ_D65 = np.array(
    [
        [0.5767309, 0.1855540, 0.1881852],
        [0.2973769, 0.6273491, 0.0752741],
        [0.0270343, 0.0706872, 0.9911085],
    ]
)
XYZ_TO_SRGB_D65 = np.linalg.inv(SRGB_TO_XYZ_D65)

# Adobe RGB 线性 → sRGB 线性（一次乘完，省一次中间转换）
ADOBE_LINEAR_TO_SRGB_LINEAR = XYZ_TO_SRGB_D65 @ ADOBE_TO_XYZ_D65


def read_jpeg_color_space(data: bytes) -> str:
    """读 JPEG 的 EXIF `ColorSpace`。返回 `"AdobeRGB"` 或 `"sRGB"`。

    读不到/不认识的取值一律当 sRGB（绝大多数相机默认如此），但**调用方应当先
    尽量判定**——默认值只是兜底，不是结论（见实施流程 2.12 的 G-REF 门禁）。
    """
    try:
        from PIL import Image

        with Image.open(io.BytesIO(data)) as image:
            exif = image.getexif()
            value = exif.get(0xA001) if exif else None
        if value == 2:
            return "AdobeRGB"
    except Exception:  # noqa: BLE001 —— 读不到就是 sRGB，不该影响打开
        pass
    return "sRGB"


def _srgb_decode(encoded: np.ndarray) -> np.ndarray:
    v = np.clip(encoded, 0.0, 1.0)
    return np.where(v <= 0.04045, v / 12.92, ((v + 0.055) / 1.055) ** 2.4)


def _srgb_encode(linear: np.ndarray) -> np.ndarray:
    v = np.clip(linear, 0.0, 1.0)
    return np.where(v <= 0.0031308, v * 12.92, 1.055 * np.power(v, 1.0 / 2.4) - 0.055)


def adobe_rgb_to_srgb(encoded: np.ndarray) -> np.ndarray:
    """Adobe RGB 编码值 0–1 → sRGB 编码值 0–1（float 数组，可整图一次算完）。

    超出 sRGB 色域的部分会被裁到 [0,1]——参考图本来就只有 8 bit，
    裁剪只会发生在极少数高饱和像素上，比"整图按错误空间拟合"的代价小得多。
    """
    lin = np.power(np.clip(encoded, 0.0, 1.0), ADOBE_GAMMA)
    return _srgb_encode(lin @ ADOBE_LINEAR_TO_SRGB_LINEAR.T)


__all__ = ["read_jpeg_color_space", "adobe_rgb_to_srgb", "SRGB_TO_XYZ_D65"]
