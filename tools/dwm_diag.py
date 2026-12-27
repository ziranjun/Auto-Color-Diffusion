# -*- coding: utf-8 -*-
"""DWM 模糊背景（Mica / Acrylic）诊断。

用户 2026-10-12：“DWM 在你的 offscreen 上生效，但在我的实机测试中未生效，
导致浅色模式下液态效果不明显。”

现象发生在**用户机器**上，我们这边（offscreen / 不同的系统设置）复现不出来 ——
所以这个工具的唯一目的就是：把“到底哪一步不行”变成一行可粘贴的事实。

用法：
    .venv\\Scripts\\python.exe tools\\dwm_diag.py              # 全部检查（含 8 秒目视窗口）
    .venv\\Scripts\\python.exe tools\\dwm_diag.py --no-window   # 只出数据，不用人看

它做四件事：
  ① 报环境 / 系统版本 / 系统设置 / DWM 当前值；
  ② 逐个候选材质（38=3 Acrylic、38=2 Mica、1029、17）试设，**每次都读回确认**；
  ③ 调**产品代码里那个** `enable_window_backdrop()`，把它的日志原样打出来
     —— 那一行就是 app 启动时会写进日志面板的东西；
  ④ **客观判定**：拿一张“内部全透明”的窗口做 A/B 截屏 ——
     有材质时身后是被模糊过的画面（与隐藏窗口时**不同**），
     没材质时身后是**没模糊的**桌面（与隐藏窗口时**一样**）。
     这一步不需要人眼，能直接给出“到底有没有在画”。
"""

from __future__ import annotations

import argparse
import ctypes
import logging
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PyQt6.QtCore import QPoint, QRect, Qt, QTimer  # noqa: E402
from PyQt6.QtGui import QColor, QFont, QImage, QPainter, QPen  # noqa: E402
from PyQt6.QtWidgets import QApplication, QWidget  # noqa: E402

# DWMWA_* 常量（38 / 1029 / 17 都是我们要试的候选；11 / 12 只为打印当前值）
ATTR_BACKDROP = 38          # DWMWA_SYSTEMBACKDROP_TYPE（Win11 22H2 / 22621 起）
ATTR_MICA_LEGACY = 1029     # DWMWA_MICA_EFFECT（未公开，Win11 21H2 用）
ATTR_HOSTBRUSH = 17         # DWMWA_USE_HOSTBACKDROPBRUSH（未公开，旧式 Acrylic）
ATTR_CAPTION_COLOR = 35
ATTR_DARK_MODE = 20
DWMSBT_NONE, DWMSBT_MAINWINDOW, DWMSBT_TRANSIENTWINDOW, DWMSBT_TABBEDWINDOW = 1, 2, 3, 4
BACKDROP_NAMES = {1: "None", 2: "Mica", 3: "Acrylic", 4: "Tabbed"}


def section(title: str) -> None:
    print()
    print("=" * 72)
    print(title)
    print("=" * 72)


def hr_text(hr: int) -> str:
    """把 HRESULT 说人话（0 = S_OK）。"""
    if hr == 0:
        return "0 (S_OK)"
    if hr == -2147024809:  # 0x80070057
        return f"{hr} (E_INVALIDARG —— 这个属性系统不认)"
    return f"{hr:#010x}" if hr < 0 else str(hr)


def env_report() -> None:
    section("① 环境")
    print(f"Python      : {sys.version.split()[0]}  ({sys.executable})")
    try:
        from PyQt6.QtCore import QT_VERSION_STR, PYQT_VERSION_STR

        print(f"Qt / PyQt6  : {QT_VERSION_STR} / {PYQT_VERSION_STR}")
    except Exception as exc:  # pragma: no cover - 极端环境
        print(f"Qt 版本读不到：{exc}")
    print(f"平台插件    : {QApplication.platformName()}")
    print(f"ACB_BACKDROP: {os.environ.get('ACB_BACKDROP') or '(未设)'}")
    primary = QApplication.primaryScreen()
    if primary is not None:
        geo = primary.geometry()
        print(
            f"主屏        : {geo.width()}x{geo.height()} 逻辑  DPR={primary.devicePixelRatio()} "
            f"（设备像素 {round(geo.width() * primary.devicePixelRatio())}"
            f"x{round(geo.height() * primary.devicePixelRatio())}）"
        )
    print(f"屏幕数量    : {len(QApplication.screens())}")


def system_report() -> int:
    section("② 系统")
    ver = sys.getwindowsversion()
    build = int(ver.build or 0)
    print(f"Windows     : {ver.major}.{ver.minor} build {build}  (platform={ver.platform})")
    print(f"Win11       : {'是' if build >= 22000 else '否'}")
    print(
        f"属性 38 可用: {'是（22621+）' if build >= 22621 else '否 —— 21H2 只有未公开的 1029 / 17'}"
    )
    try:
        remote = bool(ctypes.windll.user32.GetSystemMetrics(0x1000))  # SM_REMOTESESSION
    except Exception:
        remote = False
    print(f"远程会话    : {'是（RDP 下 DWM 不画模糊材质）' if remote else '否'}")

    # 节电模式会让 Windows 关掉 Acrylic
    try:
        class _Status(ctypes.Structure):
            _fields_ = [
                ("ACLineStatus", ctypes.c_ubyte),
                ("BatteryFlag", ctypes.c_ubyte),
                ("BatteryLifePercent", ctypes.c_ubyte),
                ("SystemStatusFlag", ctypes.c_ubyte),
                ("BatteryLifeTime", ctypes.c_ulong),
                ("BatteryFullLifeTime", ctypes.c_ulong),
            ]

        st = _Status()
        ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(st))
        print(
            f"节电模式    : {'开（Acrylic 会被系统关掉）' if st.SystemStatusFlag else '关'}"
            f"  电池 {st.BatteryLifePercent}%"
        )
    except Exception as exc:
        print(f"电源状态读不到：{exc}")

    section("③ 系统设置（注册表）")
    for name, key, value in (
        (
            "透明效果",
            r"SOFTWARE\Microsoft\Windows\CurrentVersion\Themes\Personalize",
            "EnableTransparency",
        ),
        (
            "应用浅色主题",
            r"SOFTWARE\Microsoft\Windows\CurrentVersion\Themes\Personalize",
            "AppsUseLightTheme",
        ),
    ):
        try:
            import winreg

            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as k:
                v, _t = winreg.QueryValueEx(k, value)
            extra = ""
            if value == "EnableTransparency" and not int(v):
                extra = "   ← ★ 关掉它，Windows 不画任何 Mica / Acrylic"
            print(f"{name:<12}: {v}{extra}")
        except Exception as exc:
            print(f"{name:<12}: 读不到（{type(exc).__name__}）")
    return build


def dwm_report(hwnd: int) -> None:
    section("④ DWM 当前值 / 逐个候选尝试")
    dwmapi = ctypes.WinDLL("dwmapi")
    enabled = ctypes.c_int(-1)
    try:
        hr = int(dwmapi.DwmIsCompositionEnabled(ctypes.byref(enabled)))
        print(f"DwmIsCompositionEnabled: hr={hr_text(hr)} value={enabled.value}")
    except Exception as exc:
        print(f"DwmIsCompositionEnabled 失败：{exc}")

    def get_attr(attr: int) -> tuple[int, int | None]:
        v = ctypes.c_int(-999)
        hr = int(
            dwmapi.DwmGetWindowAttribute(
                ctypes.c_void_p(hwnd), ctypes.c_uint(attr), ctypes.byref(v), ctypes.sizeof(v)
            )
        )
        return hr, (int(v.value) if hr == 0 else None)

    def set_attr(attr: int, value: int) -> int:
        v = ctypes.c_int(int(value))
        return int(
            dwmapi.DwmSetWindowAttribute(
                ctypes.c_void_p(hwnd), ctypes.c_uint(attr), ctypes.byref(v), ctypes.sizeof(v)
            )
        )

    print()
    print(f"{'属性':<26} {'set(HRESULT)':<28} 读回")
    for attr, value, name in (
        (ATTR_BACKDROP, DWMSBT_TRANSIENTWINDOW, f"38 = 3 Acrylic"),
        (ATTR_BACKDROP, DWMSBT_MAINWINDOW, f"38 = 2 Mica"),
        (ATTR_MICA_LEGACY, 1, f"1029 = 1 Mica(旧)"),
        (ATTR_HOSTBRUSH, 1, f"17 = 1 HostBrush(旧)"),
    ):
        hr = set_attr(attr, value)
        got_hr, back = get_attr(attr)
        shown = (
            f"{back} ({BACKDROP_NAMES.get(back, '?')})"
            if attr == ATTR_BACKDROP and back in BACKDROP_NAMES
            else str(back)
        )
        print(
            f"{name:<26} {hr_text(hr):<28} {shown}"
            f"{'' if got_hr == 0 else f'  [读回失败 hr={hr_text(got_hr)}]'}"
        )
    # 收尾：还原成“无材质”，免得把后面 A/B 的判定带偏
    set_attr(ATTR_BACKDROP, DWMSBT_NONE)
    print()
    print("（已把属性 38 还原成 None，便于后面的 A/B 判定）")


def product_path_report(window: QWidget) -> None:
    """调**产品代码里那个**函数，把它的日志原样打出来。"""
    section("⑤ 产品代码的判断（app 启动时写的就这一行）")
    from acb.ui.widgets import enable_window_backdrop

    logger = logging.getLogger("acb.ui.widgets")
    logger.setLevel(logging.INFO)

    class _Show(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            print(f"  [日志] {record.getMessage()}")

    handler = _Show()
    logger.addHandler(handler)
    try:
        ok = enable_window_backdrop(window)
        print(f"  enable_window_backdrop() -> {ok}")
        print(f"  （True = 身后有模糊材质；False = 走自绘不透明背景）")
    finally:
        logger.removeHandler(handler)


def blur_probe() -> str:
    """客观判定：窗口“内部全透明”时，身后到底有没有被模糊。

    原理：alpha=0 的区域，**有材质**时 DWM 画的是模糊过的画面，
    **没有材质**时透出的是**没模糊的**桌面。所以把窗口隐藏/显示各截一次屏，
    比较同一块区域：
        · 明显不同 → 有东西在画（材质生效）
        · 完全一样 → 什么也没画（材质没生效）
    再补一个“这块区域本身够不够有细节”的检查 —— 桌面是纯色时两种情况都不变，
    判不出来（此时结论标为“无法判定”，而不是“没生效”）。
    """
    section("⑥ 客观判定（A/B 截屏：身后到底有没有被模糊）")
    import numpy as np

    screen = QApplication.primaryScreen()
    if screen is None:
        return "无屏幕"
    geo = screen.geometry()
    dpr = screen.devicePixelRatio()
    w, h = 520, 360
    x = max(0, (geo.width() - w) // 2)
    y = max(0, (geo.height() - h) // 2)

    def grab() -> QImage:
        pm = screen.grabWindow(0, x, y, w, h)
        img = pm.toImage().convertToFormat(QImage.Format.Format_RGBA8888)
        a = np.frombuffer(img.constBits().asstring(img.sizeInBytes()), dtype=np.uint8)
        a = a.reshape(img.height(), img.bytesPerLine() // 4, 4)[:, : img.width(), :3]
        return a.astype(np.float32).mean(axis=2)

    win = QWidget()
    win.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint)
    win.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
    win.setGeometry(x, y, w, h)
    win.show()
    win.raise_()

    # ⚠⚠ **必须直接、绕过产品代码地强设材质**，否则测出来的是“我们没去要”，
    #   而不是“Windows 不画” —— 这两个是完全不同的结论。
    forced_hr: list[str] = []
    try:
        dwmapi = ctypes.WinDLL("dwmapi")
        hwnd = int(win.winId())

        class _Margins(ctypes.Structure):
            _fields_ = [
                ("left", ctypes.c_int),
                ("right", ctypes.c_int),
                ("top", ctypes.c_int),
                ("bottom", ctypes.c_int),
            ]

        dwmapi.DwmExtendFrameIntoClientArea(
            ctypes.c_void_p(hwnd), ctypes.byref(_Margins(-1, -1, -1, -1))
        )
        v = ctypes.c_int(DWMSBT_TRANSIENTWINDOW)
        hr = int(
            dwmapi.DwmSetWindowAttribute(
                ctypes.c_void_p(hwnd), ctypes.c_uint(ATTR_BACKDROP),
                ctypes.byref(v), ctypes.sizeof(v),
            )
        )
        rb = ctypes.c_int(-999)
        hr2 = int(
            dwmapi.DwmGetWindowAttribute(
                ctypes.c_void_p(hwnd), ctypes.c_uint(ATTR_BACKDROP),
                ctypes.byref(rb), ctypes.sizeof(rb),
            )
        )
        forced_hr.append(
            f"强行 38=3 → HRESULT={hr_text(hr)}，读回={rb.value if hr2 == 0 else '失败'}"
        )
    except Exception as exc:
        forced_hr.append(f"强行 38=3 失败：{exc}")

    from acb.ui.widgets import dwm_backdrop_ok, enable_window_backdrop

    enable_window_backdrop(win)
    win.repaint()
    QApplication.processEvents()
    QTimer.singleShot(350, lambda: None)
    app = QApplication.instance()
    if app is not None:
        app.processEvents()

    with_win = grab()
    win.hide()
    QApplication.processEvents()
    without = grab()
    win.deleteLater()

    # 内缩 8px 避开窗口边缘的圆角/阴影
    m = 8
    a, b = with_win[m:-m, m:-m], without[m:-m, m:-m]
    diff = float(np.abs(a - b).mean())
    detail = float(b.std())
    print(f"  窗口区域      : {w}x{h} @ ({x},{y})  DPR={dpr}")
    for line in forced_hr:
        print(f"  {line}")
    print(f"  显示/隐藏差异 : {diff:.2f} 灰阶（同一块区域）")
    print(f"  桌面细节(std) : {detail:.1f}")
    if detail < 3.0:
        verdict = "无法判定（这块桌面太素，模糊与不模糊看不出区别——换张有细节的桌面再试）"
    elif diff >= 1.5:
        verdict = "★ 材质**在画**（身后是模糊过的画面）"
    else:
        verdict = "★ 材质**没在画**（身后就是没模糊的桌面）"
    print(f"  enable_window_backdrop() 自报: {dwm_backdrop_ok()}")
    print(f"  结论：{verdict}")
    if diff < 1.5 and detail >= 3.0:
        print(
            "  ⇒ 属性设得上、读回也对，但**画面没变** ⇒ Windows 侧把材质关掉了。\n"
            "     最常见：设置 → 个性化 → 颜色 → 「透明效果」关着（见 ③）。"
        )
    return verdict


def visual_window() -> None:
    section("⑦ 目视窗口（8 秒后自动关闭）")
    print("请盯住屏幕上那块带红框的区域，回答三个问题：")
    print("  A 能看到桌面壁纸吗？     看不到 → 窗口不透明（材质/自绘都没透光）")
    print("  B 桌面是模糊的吗？       清晰 → 材质没生效；模糊 → 材质生效 ✅")
    print("  C 整个窗口是一片发白/发灰的平板吗？是 → 就是用户报的“液态效果不明显”")
    screen = QApplication.primaryScreen()
    geo = screen.geometry() if screen is not None else QRect(0, 0, 1200, 800)
    w, h = 560, 300
    win = QWidget()
    win.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint)
    win.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
    win.setGeometry(
        max(0, (geo.width() - w) // 2), max(0, (geo.height() - h) // 2 + 220), w, h
    )

    def paint(_event=None) -> None:
        p = QPainter(win)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setPen(QPen(QColor(255, 0, 64), 2))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRect(1, 1, w - 2, h - 2)
        f = QFont()
        f.setPointSize(11)
        p.setFont(f)
        p.setPen(QColor(255, 255, 255))
        p.drawText(
            QRect(12, 12, w - 24, h - 24),
            int(Qt.AlignmentFlag.AlignTop | Qt.TextFlag.TextWordWrap),
            "这一块**没有任何底色**（alpha = 0）。\n"
            "• 看到桌面且是模糊的  → DWM 材质生效 ✅\n"
            "• 看到桌面但很清晰    → 材质没生效\n"
            "• 是一片纯色/黑/白    → 窗口根本没透明",
        )
        p.end()

    win.paintEvent = paint  # type: ignore[method-assign]
    from acb.ui.widgets import enable_window_backdrop

    enable_window_backdrop(win)
    win.show()
    win.raise_()
    QTimer.singleShot(8000, lambda: (win.close(), QApplication.instance().quit()))


def main() -> int:
    parser = argparse.ArgumentParser(description="DWM 模糊背景诊断")
    parser.add_argument("--no-window", action="store_true", help="不弹目视窗口")
    args = parser.parse_args()

    app = QApplication(sys.argv)
    print("Auto Color Diffusion —— DWM 模糊背景诊断")
    print("把这一整屏输出粘贴回去即可。")

    env_report()
    build = system_report()

    holder = QWidget()
    holder.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
    holder.setGeometry(0, 0, 320, 200)
    holder.show()          # 需要真实句柄（winId）才能测属性
    app.processEvents()
    dwm_report(int(holder.winId()))

    product_path_report(holder)
    holder.close()

    verdict = blur_probe()
    print()
    print("=" * 72)
    print(f"总结：build={build}  属性38可用={'是' if build >= 22621 else '否'}  判定={verdict}")
    print("=" * 72)

    if not args.no_window:
        visual_window()
        app.exec()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
