"""裁切扫描的**安全门禁**：`text_clip_scan.py` 本身是已知会偶发 0xC0000005 的。

为什么要包一层：这个工具在本项目里长期有"偶发访问冲突"的记录（所以才有"必须走
`cmd /c`"的约定）。它作为发布门禁时，一次偶发崩溃会把"0 处被裁"变成一句崩溃，
于是要么被忽略、要么浪费一整轮排查。

做法：子进程跑，退出码 3221225477（0xC0000005）就**重跑一次**，并把重跑次数打印
出来 —— 不隐藏问题（看得见它崩过），但也不让偶发噪声冒充"结论"。

用法：python tools/clip_scan_safe.py [zh|en]（默认两个都跑）
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCAN = ROOT / "tools" / "text_clip_scan.py"
CRASH = 3221225477  # 0xC0000005
EXPECT = "共发现 0 处文字被切"


def run_once(lang: str) -> tuple[int, str]:
    # ⚠ 直接 spawn（不经 cmd）：路径含空格 + `cmd /c` 的引号写法两种都踩过坑
    #   （cmd 报“找不到指定的路径”），而中文结论又会因为管道编码变成乱码。
    #   所以判定**只看退出码**：0=无被裁；3221225477=崩溃；
    #   其它非 0=工具自己判定有被裁（或真失败）。
    #
    # ⚠⚠ 2026-10-18 更正：这里的崩溃**曾经是确定性 bug**，不是"偶发"。
    #   `tools/text_clip_scan.py::visible_width` 对**已脱层**的父节点调用
    #   `parent.mapTo(window, ...)`，PyQt6 会直接
    #   `QWidget::mapTo(): parent must be in parent hierarchy` → 0xC0000005，
    #   整个扫描进程崩掉。修法是遍历时先 `window.isAncestorOf(parent)`，脱层就停。
    #   ⇒ 下面那个"重试 3 次"只是**安全网**，不再承担"掩盖真 bug"的角色；
    #   若它开始频繁重试，先去看 `text_clip_scan.py` 是不是又被塞了脱层控件。
    env = dict(os.environ)
    env.setdefault("PYTHONUTF8", "1")
    proc = subprocess.run(
        [sys.executable, str(SCAN), "--lang", lang],
        capture_output=True, encoding="utf-8", errors="replace",
        cwd=str(ROOT), timeout=900, env=env,
    )
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def main(argv: list[str] | None = None) -> int:
    langs = (argv or sys.argv[1:]) or ["zh", "en"]
    # 重试 3 次只是安全网（历史上它掩盖过一个确定性崩溃，见 `run_once` 的 ⚠⚠）。
    max_retry = 3
    failed = []
    for lang in langs:
        code, out = run_once(lang)
        retried = 0
        while code == CRASH and retried < max_retry:
            retried += 1
            print(f"[{lang}] 第 {retried} 次崩溃（0xC0000005）→ 重试；"
                  f"若反复出现请查 text_clip_scan.visible_width 的父链遍历")
            code, out = run_once(lang)
        ok = code == 0
        note = f"（重试 {retried} 次）" if retried else ""
        print(f"[{'通过' if ok else '失败'}] 文字被裁扫描 lang={lang}{note} "
              f"rc={code}" + ("（有被裁或工具自身失败）" if code not in (0, CRASH) else ""))
        if not ok:
            failed.append(lang)
            tail = "\n".join(out.strip().splitlines()[-6:])
            print("        最后几行：")
            for line in tail.splitlines():
                print(f"        {line}")
    if failed:
        print(f"\n安全门禁失败：{failed}")
        return 1
    print("\n安全门禁通过：中/英文均 0 处文字被裁")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
