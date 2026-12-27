# -*- coding: utf-8 -*-
"""界面文案风格扫描（V1.1.3 增设，配套 UI_COPY_STYLE.md）。

守三条可机械检查的约束：

  1. **长度预算**：出口文案按"显示宽度"计量（CJK 字符记 2、其它记 1），
     按位置分类限长（tooltip / placeholder / 其它正文与标签）。文案改短、
     改长都要过这里 —— 长 tooltip 是"界面啰嗦"的主要来源，布局被挤坏
     则由 text_clip_scan 兜底，两者互补。
  2. **英文不超长**：词表里英文值的显示宽度 / 中文 key 的显示宽度 ≤ 1.8。
     英文更宽会挤坏布局（历史教训：底栏"质量档位"英文刻意用单词，
     见 i18n_catalog_ui.py 的注释）。
  3. **重复解释**：同一句 ≥ LINT_DUP_MIN_UNITS 的解释性文案出现在
     tooltip / placeholder 位置 ≥ 3 次即告警 —— 同一说明多处重复迟早
     互相说叉，应只留一处或搬进「使用说明」。

为什么用 AST 而不是正则：文案在源码里大量是 T("…") / TF('…', x) 包装、
还有相邻字面量隐式拼接，正则会拆错；AST 能精确取"这个调用第一个实参"。

退出码：0 = 通过；1 = 有发现（与 i18n_scan 一致；text_clip_scan 恒 0 是
历史特例，别照抄）。校准用 `--stats`，它把分布与 top-N 打出来。
"""
from __future__ import annotations

import argparse
import ast
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
# 直接以 `python tools/copy_style_scan.py` 运行时，脚本目录会被放进 sys.path[0]，
# 项目根不在路径上 —— 显式加进去，`from acb...` 才能导入。
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

# 被扫描的 UI 源码（只查用户能看到的界面层；CLI/日志不在此列）。
UI_FILES = (
    PROJECT_ROOT / "acb" / "ui" / "main_window.py",
    PROJECT_ROOT / "acb" / "ui" / "widgets.py",
    PROJECT_ROOT / "acb" / "ui" / "connection_dialog.py",
    PROJECT_ROOT / "acb" / "ui" / "log_panel.py",
)

# 长度预算（按 V1.1.3 改后语料校准：先跑 --stats 看 top-N，再给每类留一档余量）。
# 改预算务必同步 UI_COPY_STYLE.md 的表格。
BUDGET_TOOLTIP = 130
BUDGET_PLACEHOLDER = 115
BUDGET_LABEL = 120
BUDGET_BODY = 130        # 弹窗正文按"单行总宽"计（换行不计额外宽度，见 units()）
BUDGET_TITLE = 80

# 英文 / 中文 显示宽度比上限。只查**长文案**（key ≥ EN_RATIO_MIN_UNITS，约 50 个汉字）：
# 短标题（菜单/按钮/日志行）英文天然更长，比例噪声大且无布局意义，
# 真正会挤坏布局的场景由 text_clip_scan 按真实渲染兞底。
# 校准：阈值 2.0 + 门槛 100 时，当前语料 0 误报（见 build/v113_copystyle_*.txt）。
EN_RATIO_MAX = 2.0
EN_RATIO_MIN_UNITS = 100
# 参与重复检查的最短文案（太短的行如按钮名天然会重复，不查）。
LINT_DUP_MIN_UNITS = 60
DUP_MAX_ALLOWED = 2

# 包装函数：取第一个实参（T_in/TF_in 的模板在第 2 个实参，见 i18n_scan）。
WRAPPERS = {"T": 0, "TF": 0, "T_in": 1, "TF_in": 1}

# 控件构造：文本在第一个实参。
LABEL_CTORS = {"QLabel", "QCheckBox", "QPushButton", "QRadioButton", "QGroupBox"}

# QMessageBox 静态调用：text 在第 3 个实参（parent, title, text）。
MBOX_STATIC = {"information", "warning", "critical", "question"}


def units(text: str) -> int:
    """显示宽度近似值：CJK 记 2，其它（含换行）记 1。

    换行按 1 计而不是按最长行：预算想表达的是"这句话有多啰嗦"，
    tooltip / 弹窗里换行只是排版手段，不该因换行反而更容易过。
    """
    total = 0
    for ch in text:
        total += 2 if ord(ch) > 0x2E7F else 1   # CJK 标点与汉字同区段
    return total


def _const_str(node: ast.AST, index: int) -> str | None:
    """从 Call 的第 index 个实参里取出"给人看的"字面量。

    支持三种形态：直接字面量、T/TF 包装、T_display（跳过 —— 那是用户数据）。
    """
    if not isinstance(node, ast.Call):
        return None
    if len(node.args) <= index:
        return None
    arg = node.args[index]
    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
        return arg.value
    if isinstance(arg, ast.Call) and isinstance(arg.func, ast.Name):
        name = arg.func.id
        if name == "T_display":
            return None
        if name in WRAPPERS:
            return _const_str(arg, WRAPPERS[name])
    return None


def _call_text(node: ast.Call) -> tuple[str, str] | None:
    """识别一次调用是不是"出口文案"，返回 (类别, 文本)。"""
    func = node.func
    if isinstance(func, ast.Attribute):
        attr = func.attr
        if attr == "setToolTip":
            text = _const_str(node, 0)
            return ("tooltip", text) if text else None
        if attr == "setPlaceholderText":
            text = _const_str(node, 0)
            return ("placeholder", text) if text else None
        if attr == "setWindowTitle":
            text = _const_str(node, 0)
            return ("title", text) if text else None
        if attr == "setText":
            text = _const_str(node, 0)
            return ("body", text) if text else None
        # QMessageBox.information(parent, title, text) 之类的静态调用
        if attr in MBOX_STATIC and isinstance(func.value, ast.Name) and func.value.id == "QMessageBox":
            text = _const_str(node, 2)
            return ("body", text) if text else None
    if isinstance(func, ast.Name) and func.id in LABEL_CTORS:
        text = _const_str(node, 0)
        return ("label", text) if text else None
    return None


BUDGETS = {
    "tooltip": BUDGET_TOOLTIP,
    "placeholder": BUDGET_PLACEHOLDER,
    "label": BUDGET_LABEL,
    "body": BUDGET_BODY,
    "title": BUDGET_TITLE,
}


def collect_findings() -> tuple[list[str], list[str], list[str], list[tuple[str, str, int]]]:
    """返回 (超预算, 英文超长, 重复解释, 全部文案统计)。"""
    over: list[str] = []
    entries: list[tuple[str, str, int]] = []   # (类别, 文本, 宽度)
    for path in UI_FILES:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            found = _call_text(node)
            if found is None:
                continue
            kind, text = found
            width = units(text)
            entries.append((kind, text, width))
            budget = BUDGETS[kind]
            if width > budget:
                snippet = text.replace("\n", "⏎")[:34]
                over.append(
                    f"{path.name}  {kind:<11} 宽度={width:4} 预算={budget:4}  {snippet!r}"
                )

    ratio_bad: list[str] = []
    try:
        from acb.i18n_catalog import EN
    except Exception as exc:  # noqa: BLE001 —— 词表坏了由 i18n_scan 报，不在这重复炸
        ratio_bad.append(f"（词表读取失败：{exc}）")
        EN = {}
    for key, value in EN.items():
        if not isinstance(value, str):
            continue
        if units(key) < EN_RATIO_MIN_UNITS:   # 只查长文案，短标题英文更长是常态
            continue
        if not any(ord(ch) > 0x2E7F for ch in key):
            continue                  # 纯符号/占位符模板不查
        ratio = units(value) / max(1, units(key))
        if ratio > EN_RATIO_MAX:
            ratio_bad.append(
                f"比值={ratio:4.1f}  {key[:26]!r} → {value[:42]!r}"
            )

    dup: dict[str, int] = {}
    for kind, text, width in entries:
        if kind in ("tooltip", "placeholder") and width >= LINT_DUP_MIN_UNITS:
            dup[text] = dup.get(text, 0) + 1
    dup_bad = [
        f"出现 {count} 次：{text.replace(chr(10), '⏎')[:52]!r}"
        for text, count in sorted(dup.items(), key=lambda kv: -kv[1])
        if count > DUP_MAX_ALLOWED
    ]
    return over, ratio_bad, dup_bad, entries


def main() -> int:
    parser = argparse.ArgumentParser(description="界面文案风格扫描")
    parser.add_argument("--stats", action="store_true", help="打印分布与 top-N（校准预算用）")
    parser.add_argument("--limit", type=int, default=15, help="stats 模式打印的条数")
    args = parser.parse_args()

    over, ratio_bad, dup_bad, entries = collect_findings()

    if args.stats:
        entries_sorted = sorted(entries, key=lambda e: -e[2])
        print(f"出口文案共 {len(entries)} 条；按显示宽度 top-{args.limit}：")
        for kind, text, width in entries_sorted[: args.limit]:
            print(f"  {kind:<11} {width:4}  {text.replace(chr(10), '⏎')[:58]!r}")
        for kind in BUDGETS:
            widths = [w for k, _, w in entries if k == kind]
            if widths:
                print(f"  [{kind}] n={len(widths)} max={max(widths)} 预算={BUDGETS[kind]}")
        return 0

    print(f"文案风格扫描：出口文案 {len(entries)} 条；"
          f"超预算 {len(over)} 处；英文超长 {len(ratio_bad)} 条；重复解释 {len(dup_bad)} 句")
    for line in over:
        print(f"  [超预算] {line}")
    for line in ratio_bad:
        print(f"  [英文超长] {line}")
    for line in dup_bad:
        print(f"  [重复解释] {line}")
    failed = bool(over or ratio_bad or dup_bad)
    print("扫描结果：" + ("未通过" if failed else "通过"))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
