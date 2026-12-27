# -*- coding: utf-8 -*-
"""`acb:` 私有命名空间：我们自己的**完整参数**在 XMP 里的落点（P0「两个通道」）。

为什么需要（用户 2026-10-18 定案：**出图真源是我们自己的管线** ⇒ 大致对齐）
------------------------------------------------------------------------
ACR 的 `crs:` 只能表达它自己的参数集：8 段 HSL、线性/径向蒙版、固定算法的降噪。
而我们的观感层是 **12 扇区 × 3 明度带**、基线曲线 307 点带 C1 肩部 —— 这些
**塞不进 crs:**，硬压成 8 段会掉画质（今天 dE 8.65 的相当一部分是这层挣来的）。

所以分两条通道：
· `crs:`  —— 只写 ACR 能准确解释的子集（曝光/白平衡/影调/饱和度/效果/曲线点）；
· `acb:`  —— 写 `EditParams.to_json()` 的**完整参数**，我们自己的往返无损。

安全性：ACR 读到未知命名空间是**静默忽略**（不会报错、不判损坏）；XMP 规范也要求
工具保留不认识的命名空间属性。所以这条通道对 ACR 是无害的。

落点：写进 `rdf:Description` 的一个**属性**（`acb:Params`），值是一段 JSON 文本。
不用结构化 XMP 属性是为了"一次读写、不用拼接命名空间树"，而且 JSON 自带版本号
（`EditParams.to_json` 里的 `"v"`）。
"""
from __future__ import annotations

import xml.etree.ElementTree as ET

from ..edit.params import EditParams
from . import namespaces as NS

#: `rdf:Description` 上的属性名（Clark 记法）。
PARAMS_ATTR = NS.qname("acb", "Params")
#: 写过的工具版本，纯诊断用（不参与解析）。
TOOL_ATTR = NS.qname("acb", "Tool")


def write_app_params(doc, params: EditParams) -> bool:
    """把 `params` 以 JSON 形式写进 `doc` 的主 `rdf:Description`。返回是否写入。"""
    desc = _primary_description(doc)
    if desc is None:
        return False
    desc.set(PARAMS_ATTR, params.to_json())
    return True


def read_app_params(doc) -> EditParams | None:
    """从 `doc` 读回 `acb:Params`。**没有/坏了都返回 None**（回退到 crs: 通道）。"""
    desc = _primary_description(doc)
    if desc is None:
        return None
    text = desc.get(PARAMS_ATTR)
    if not text:
        return None
    return EditParams.from_json(text)


def _primary_description(doc):
    """拿 XMP 的主 `rdf:Description`（复用 writer 里那份逻辑，避免两处实现漂移）。"""
    try:
        from .writer import _primary_description as _impl
    except ImportError:       # pragma: no cover - 循环导入的兜底
        return None
    return _impl(doc)


def strip_app_params(root: ET.Element) -> None:
    """删掉所有 `acb:Params` 属性（只在"清空重写"场景用，例如用户重置参数）。"""
    for elem in root.iter():
        elem.attrib.pop(PARAMS_ATTR, None)


__all__ = ["PARAMS_ATTR", "TOOL_ATTR", "write_app_params", "read_app_params",
           "strip_app_params"]
