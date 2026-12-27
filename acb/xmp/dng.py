# -*- coding: utf-8 -*-
"""内嵌 XMP 的读写（硬约束 #1 的例外集合：DNG / TIFF）。

硬约束原文（针对 DNG）：
    DNG：XMP 已嵌入文件内部，ACR 优先读取嵌入元数据，旁侧 .xmp 可能被忽略
    或产生冲突。因此对 .dng 一律采用「读出嵌入 XMP → 修改 → 写回文件内部」策略，
    不得生成 .dng.xmp 旁侧文件；
    若用户坚持要旁侧文件，须在界面弹出警告并记录 warn。

【V1.1.0：TIFF 走同一条通道】2026-09-26 真机实测（Photoshop 2026 + ACR）：
把 `crs:Exposure2012=+1.50` 写进 TIFF 的 XMP 包，Photoshop 打开该 TIFF 时会
自动经 ACR 应用（导出亮度均值 120.2 → 168.6）；而写旁侧文件不是这条通道。
所以本模块的实现（整包往返 + 写后核对）对 TIFF 同样适用，只是文案里的格式名
按实际后缀算（`_kind()`）。

技术实现：必须借助 exiftool 做"整包往返"
----------------------------------------
DNG/TIFF 都是 TIFF 容器，XMP 以 tag 形式嵌在文件内部。Python 侧没有可靠的
纯 Python 方案能安全地就地替换这段可变长数据（会牵动 IFD 偏移），
因此必须用 exiftool：
    读：exiftool -b -xmp file.dng          → 输出完整 XMP 包字节
    改：用 writer.apply_params 在内存里改 XML
    写：exiftool -tagsfromfile new.xmp -xmp file.dng

为什么必须"整包"而不是逐字段写：
    exiftool 也支持 -XMP:Exposure2012=0.35 这样的逐字段写，但那会丢失
    蒙版、曲线、历史记录等复杂嵌套结构（exiftool 无法表达 rdf:Seq 嵌套）。
    只有整包往返才能保证用户的既有修图成果不被破坏。

安全设计
--------
写回时**不传** -overwrite_original，因此 exiftool 会自动把原文件备份为
<原名>_original。这是 DNG 改写的天然回滚点：用户一旦发现效果不对，
把 *_original 改回原名即可完全恢复。
README 中会强制提示"操作前请自行备份重要原片"。
"""

from __future__ import annotations
from ..i18n import T, TF

from pathlib import Path

from ..logging_setup import get_logger
from ..raw.exiftool import ExiftoolRunner
from . import fields as F
from . import reader as R
from . import writer as W
from .validator import CRS_PREFIX as _CRS_PREFIX

log = get_logger("xmp.dng")

# 蒙版在 `applied` 清单里的前缀（见 writer.render_xmp：
# `applied.extend(f"蒙版:{name}" for name in written)`）。
# 核对的特殊性见 write_embedded 里那段说明：蒙版是**子元素**，不是属性。
_MASK_PREFIX = T("蒙版:")

# 私有参数包（`acb:Params`）在 `applied` 清单里的前缀（见 writer.render_xmp）。
# ⚠ 这里**不加 T()**、也不写任何说明性后缀：它同时被当作"名字前缀"参与核对分流。
#   早先 writer 里写成「acb:Params（私有参数包）」，核对拿它当 crs 字段去找
#   `crs:acb:Params（私有参数包）=` ⇒ 必然找不到 ⇒ **所有 DNG 保存都判失败**。
#   现在：前缀分流到这里跳过，改由下面的 JSON 往返校验负责。
_APP_PARAMS_PREFIX = "acb:"


def _xml_escape(value: str) -> str:
    """按 XML 属性值转义（核对写回的字节时用来对齐两种写法）。"""
    return (
        value.replace("&", "&amp;").replace("<", "&lt;")
        .replace(">", "&gt;").replace('"', "&quot;")
    )


class DngWriteError(Exception):
    """DNG 内嵌 XMP 写入失败。"""


def read_embedded(raw_path: Path, exiftool: ExiftoolRunner) -> bytes | None:
    """读出 DNG 内部嵌入的 XMP 包；没有则返回 None。"""
    if not exiftool.available:
        return None
    return exiftool.read_xmp_packet(raw_path)


def write_embedded(
    raw_path: Path,
    params: dict,
    curves: dict[str, list] | None = None,
    *,
    exiftool: ExiftoolRunner,
    allow_sidecar_fallback: bool = False,
    camera_profile: str | None = None,
    profile_note: str = "",
    program_fields: dict | None = None,
    masks: list[dict] | None = None,
    orientation: str | None = None,
    policy_warning: bool = True,
    keep_backup: bool = True,
    replace_mask_sync_ids: frozenset[str] | None = None,
    known_mask_sync_ids: frozenset[str] | None = None,
    origin: str = "ai",
    app_params=None,
) -> W.XmpWriteResult:
    """按「读出 → 修改 → 写回文件内部」流程处理（DNG / TIFF）。

    参数：
        origin —— 写入来源（默认 `"ai"`，保持既有调用者行为不变）：
            · `"ai"`   = AI 批量写入 ⇒ `ai_writable=False` 的字段照旧跳过；
            · `"user"` = 用户手动「保存」⇒ **不因 `ai_writable` 跳过**。
            见 `writer.apply_params` 的说明（2026-10-18 决策）。
        allow_sidecar_fallback —— exiftool 不可用时是否退化为写旁侧文件。
            默认 False：因为硬约束 #1 明确要求 DNG 不得生成旁侧文件，
            且旁侧文件在 DNG 上"可能被忽略或产生冲突"，
            静默退化会让用户以为设置生效了、实际没有——这是更糟的结果。
            只有当用户在界面上主动选择"仍要旁侧文件"时才置 True，
            此时会附带显式警告。
        camera_profile —— **仅在没有内嵌 XMP、需要新建一份时**才写进去，
            与侧车路径同一条规则（见 writer.write_sidecar）。
        policy_warning —— 是否附上"会改写你的原片 + exiftool 生成 *_original 备份"
            那句提醒。**HEIF 的中转 TIFF 要传 False**：那份 TIFF 是我们自己建的
            临时件，说"改写了你的原片"会让人误以为原 HEIF 被动了。
        keep_backup —— 是否让 exiftool 留一份 <原名>_original。
            **只对"我们自己刚生成的临时件"传 False**（HEIF 的中转 TIFF）：
            那份文件本来就在 `state\\_tmp_xmp\\` 里、退出时整目录清掉，
            给它留副本纯属浪费 —— 8192×5464 的 8 位 TIFF 约 130 MB，
            一批两百张就白占 26 GB。用户的原片（DNG / TIFF / HEIF）
            永远走默认值 True，也就是永远留有回滚点。
    """
    warnings: list[str] = []
    if policy_warning:
        warnings.extend(W.validate_dng_policy(raw_path, force_sidecar_for_dng=allow_sidecar_fallback))

    # --- exiftool 不可用的处理 ----------------------------------------------
    if not exiftool.available:
        if allow_sidecar_fallback:
            # 用户已明确知情并选择旁侧文件路径：写 .dng.xmp 并显式告警。
            sidecar_target = W.embedded_sidecar_path_for(raw_path)
            # 蒙版 ID 照常带回（与主路径一致）：这份侧车如果被 ACR 采用（或用户手工转正），
            # 下一轮要靠登记认出"哪些蒙版是本程序写的"；丢在这里 = 以后认领不到。
            data, applied, skipped, extra, mask_ids = W.render_xmp(
                params, curves, None, program_fields=program_fields,
                masks=masks, orientation=orientation,
                replace_mask_sync_ids=replace_mask_sync_ids,
        origin=origin,
                known_mask_sync_ids=known_mask_sync_ids,
                app_params=app_params,
            )
            sidecar_target.write_bytes(data)
            warnings.append(
                "exiftool 不可用，无法改写 DNG 内嵌 XMP，已按你的选择生成旁侧文件 "
                f"{sidecar_target.name}。注意 ACR 对 DNG 会优先读取内嵌元数据，"
                "该旁侧文件很可能不生效。"
            )
            log.warning(T("%s：exiftool 不可用，降级写出旁侧文件 %s"), raw_path.name, sidecar_target.name)
            return W.XmpWriteResult(
                mode="sidecar",
                target=sidecar_target,
                warnings=warnings + extra,
                applied_fields=applied,
                skipped_fields=skipped,
                mask_sync_ids=tuple(mask_ids),
            )
        raise DngWriteError(
            TF('{0}：这是 DNG 文件，其 XMP 嵌入在文件内部，必须使用 exiftool 才能安全改写，但当前未检测到 exiftool。\n请安装 exiftool（见程序启动时的安装指引）后重试；\n或在界面上勾选「DNG 也生成旁侧 .xmp 文件」以知情接受该文件可能不生效。', raw_path.name)
        )

    # --- 读出嵌入 XMP -------------------------------------------------------
    embedded = read_embedded(raw_path, exiftool)
    base: R.XmpDocument | None = None
    if embedded:
        try:
            base = R.XmpDocument(embedded, source=f"{raw_path.name}!<embedded-xmp>")
            log.debug(T("%s：读出内嵌 XMP %d 字节，含 %d 段 rdf:Description"),
                      raw_path.name, len(embedded), len(base.descriptions))
        except Exception as exc:
            # 内嵌 XMP 解析失败时**不能**覆盖它：可能含我们无法理解的扩展结构。
            raise DngWriteError(
                TF('{0} 的内嵌 XMP 无法解析（{1}）。\n为避免破坏其中的蒙版/曲线等结构，本次已跳过该文件。如需强制重写，请先用 exiftool 导出内嵌 XMP 并人工确认。', raw_path.name, exc)
            ) from exc
    else:
        warnings.append(f"{raw_path.name} 没有内嵌 XMP，将新建一份写入文件内部。")

    # --- 修改 ---------------------------------------------------------------
    data, applied, skipped, extra, mask_ids = W.render_xmp(
        params, curves, base, camera_profile, program_fields=program_fields,
        masks=masks, orientation=orientation,
        replace_mask_sync_ids=replace_mask_sync_ids,
        origin=origin,
        known_mask_sync_ids=known_mask_sync_ids,
        app_params=app_params,
    )
    warnings.extend(extra)

    # --- 写回文件内部 -------------------------------------------------------
    ok, note = exiftool.write_xmp_packet(
        raw_path, data, overwrite_original=not keep_backup
    )
    if not ok:
        log.error(T("%s：DNG 内嵌 XMP 写回失败：%s"), raw_path.name, note)
        raise DngWriteError(TF('{0}：{1}', raw_path.name, note))

    # --- 写回之后必须**读回来核对** -----------------------------------------
    # exiftool 返回码 0 不等于"我们的字段进去了"：
    #   · 它可能只是重写了一遍文件（内容没变）；
    #   · 也可能因为容器里 XMP 槽位/偏移问题把包弄丢。
    # 旧代码写完就报成功，于是"参数没生效"要等用户在 ACR 里发现。
    # 这里改成：把刚写的包读回来，逐个确认本次**应用过的字段名**都在里面。
    # 只查字段名不查值：值可能被 exiftool 正规化（+0.30 / 0.3）。
    back = read_embedded(raw_path, exiftool)
    text = (back or b"").decode("utf-8", "replace")
    # 只查**属性型**字段：曲线（ToneCurvePV2012 及其三通道）是 `rdf:Seq` 元素，
    # 在 XML 里写成子元素而不是 `crs:xxx="..."`，用属性形式去查会**假失败**
    # （实测：写得好好的被自己的核对判成失败，反而把文件计入失败账本）。
    # 曲线的正确性由侧车往返用例与 `validate_file()` 负责。
    #
    # 【2026-09-24 修第二个同类假失败：蒙版】用户实测「完成 18 张，失败 2 张」，
    # 而失败原因写的是「内嵌 XMP 写后核对失败：3 个字段没进文件（蒙版:linear:…）」——
    # 实际上蒙版**已经写进去了**（下一轮“续跑”里程序自己报了“该文件已有蒙版组”）。
    # 根因：蒙版写成 <crs:MaskGroupBasedCorrections> 里的子元素，不存在
    # `crs:蒙版:linear:天空…=` 这种属性，而旧核对把 applied 里的每一项都当属性去查。
    # 现在蒙版改用 CorrectionName="… " 核对（名字里可能带 & " < >，两边都按转义比对）。
    missing: list[str] = []
    for name in applied:
        if name in F.CURVE_FIELDS:
            continue
        if name.startswith(_MASK_PREFIX):
            display = name.split(":", 2)[2] if name.count(":") >= 2 else name
            if f'CorrectionName="{display}"' not in text and f'CorrectionName="{_xml_escape(display)}"' not in text:
                missing.append(name)
            continue
        if name.startswith(_APP_PARAMS_PREFIX):
            # 私有通道（`acb:Params`）**不能**按属性名查：它的值是一段 JSON，
            # 属性名就是 `acb:Params`，字符串级比对只会证明"名字在"，证明不了
            # "参数对"。所以跳到这里，由下面单独的 JSON 往返校验负责。
            continue
        if f"{_CRS_PREFIX}{name}=" not in text:
            missing.append(name)

    # --- 私有通道单独核对：真的能解析回来，且与本次写进去的参数**语义相等** ---
    # 这是比"名字在不在"强得多的判据：exiftool 可能在写回时重新序列化 XMP，
    # 我们的自定义命名空间属性有被丢掉/转义坏的风险（未知命名空间是它的灰色地带）。
    if app_params is not None:
        got = None
        try:
            from .app_params import read_app_params
            from .reader import XmpDocument

            got = read_app_params(XmpDocument(back or b"", source=str(raw_path)))
        except Exception as exc:  # noqa: BLE001 —— 解析失败就是没写进去/写坏了
            log.debug(T("%s：私有参数包读回解析失败：%s"), raw_path.name, exc)
        if got is None:
            missing.append("acb:Params（私有参数包缺失或无法解析）")
        elif not app_params.approx_equal(got):
            missing.append("acb:Params（私有参数包内容不一致）")
    if missing:
        log.error(
            T("%s：内嵌 XMP 写后核对失败，缺失 %d 个字段（%s）"),
            raw_path.name, len(missing), "、".join(missing[:6]),
        )
        raise DngWriteError(
            TF('{0} 的内嵌 XMP 写回后核对失败：{1} 个字段没进文件（例如 {2}）。\n参数写进去了但没生效，比直接报错更难查，所以这里按失败处理。\n原文件已由 exiftool 备份为 {3}_original，可直接改回原名恢复。', raw_path.name, len(missing), missing[0], raw_path.name)
        )

    backup = raw_path.with_name(raw_path.name + "_original")
    log.info(T("DNG 内嵌 XMP 已更新：%s（应用 %d 个字段）；%s"), raw_path.name, len(applied), note)

    return W.XmpWriteResult(
        mode="embedded",
        target=raw_path,
        warnings=warnings,
        applied_fields=applied,
        skipped_fields=skipped,
        backup=backup if backup.exists() else None,
        camera_profile=camera_profile if base is None else None,
        camera_profile_note=(profile_note if base is None else T("已有内嵌 XMP，相机配置保持原值")),
        created_new=base is None,
        mask_sync_ids=tuple(mask_ids),
    )
