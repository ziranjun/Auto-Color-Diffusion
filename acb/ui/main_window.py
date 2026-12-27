# -*- coding: utf-8 -*-
"""主窗口（硬约束 #8 的控件清单 + #9 的线程纪律）。

界面清单（逐条对应硬约束 #8）
    ☑ 添加照片            → 添加文件 / 添加文件夹 / 清空
    ☑ 提示词输入框        → QPlainTextEdit
    ☑ 模型下拉            → QComboBox（条目来自 connections.yaml 的连接，
                            模型 id 由各连接的 /models 拉取后缓存在 discovered_models.json）
    ☑ API key 输入        → 掩码输入框 + 保存按钮 + 状态标签（keyring 有值时只显示掩码）
    ☑ 风格下拉            → QComboBox（来自 styles/ 目录）
    ☑ 输出色彩空间        → sRGB / Adobe RGB(1998) / Display P3
    ☑ 输出图片质量        → Photoshop 刻度 0–12 的滑块（12 = 最高，0 = 极低）
    ☑ 输出目录            → 路径选择 + 「输出到源目录同层」勾选
    ☑ 进度条 + 实时日志区
    ☑ 开始 / 停止（停止 = 跳过剩余请求，已完成的保留）
    ☑ 模式切换开关        → 输出模式 / 训练模式
另外按硬约束 #6 补充了界面入口：续跑、只跑失败、清除失败记录。

本文件是**唯一**允许操作控件的模块（硬约束 #9）。
所有耗时任务的实现都在 pipeline 层，通过 workers.BaseWorker 在 QThread 中执行。
"""

from __future__ import annotations

import logging
import os
import sys
import threading
import time
import traceback
from pathlib import Path

from PyQt6.QtCore import QEvent, QEasingCurve, QObject, QProcess, QPropertyAnimation, QPoint, QRect, QSize, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QAction, QActionGroup, QColor, QFontMetrics, QImage, QMouseEvent, QPainter, QPixmap
from PyQt6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMenuBar,
    QPlainTextEdit,
    QProgressBar,
    QScrollArea,
    QSpinBox,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .. import APP_DISPLAY_NAME, __version__, process_age
from .. import cleanup
from .. import i18n
from .. import preferences
from ..ai.adapter import AdapterLike, ModelAdapter
from ..ai.client import RequestBudget, forget_endpoint_limit
from ..ai.offline import build_offline_adapter
from ..cache import ThumbCache
from ..config import (
    PROVIDER_LABELS,
    ConnectionSpec,
    ModelsConfig,
    connection_key_env,
    connections_path,
    delete_connection,
    detect_provider_from_key,
    load_discovered_models,
    load_models_config,
    model_sort_key,
    save_discovered_models,
    set_endpoint_limits,
    upsert_connection,
)
from ..constants import (
    BUDGET_MULTIPLIER,
    DEBUG_ONLY_STYLE_NAMES,
    DRY_RUN_LIMIT,
    COLOR_SPACE_CHOICES,
    DEFAULT_EXPORT_FORMAT,
    DEFAULT_PS_JPEG_QUALITY,
    DEFAULT_WORKERS,
    EXPORT_FORMATS,
    KIMI_PROVIDER_ID,
    KIMI_TIER_LIMITS,
    MAX_ATTEMPTS_PER_FILE,
    MODEL_REFRESH_COOLDOWN_S,
    RAW_EXTENSIONS,
    THUMB_LONG_EDGE,
    THUMB_QUALITY,
    TRAIN_MIN_SAMPLES_WARN,
    clamp_ps_quality,
    describe_low_quality_warning,
    describe_ps_quality,
    is_lossless_format,
    is_very_low_quality,
    normalize_export_suffix,
)
from ..errors import AcbError
from ..i18n import (
    LANGUAGE_CHOICES,
    LANGUAGE_MENU_TITLE,
    T,
    TF,
    T_display,
    T_in,
    TF_in,
    get_language,
    normalize_language,
    set_language,
)
from ..keyring_store import KeyStore, key_problem, mask, normalize_api_key
from ..logging_setup import get_logger, setup_logging
from ..paths import (
    app_icon_png_large_path,
    config_dir,
    ensure_runtime_dirs,
    logs_dir,
    require_windows,
    styles_dir,
)
from ..pipeline.job import JobState
from ..pipeline.output_mode import JobCallbacks, OutputOptions, OutputResult, run_output_mode
from ..pipeline.style_profile import (
    is_autopilot_style_name,
    ensure_seed_styles,
    is_seed_style,
    list_styles,
    load_style_profile,
    style_file_for,
)
from ..pipeline.train_mode import TrainOptions, TrainResult, discover_pairs, run_train_mode
from ..ps import photoshop
from ..raw.exiftool import VERSION_QUICK_TIMEOUT_S, VERSION_TIMEOUT_S, ExiftoolRunner
from ..raw.icc import (
    color_space_needs_display_p3,
    describe_optional_profiles,
    ensure_icc_assets,
    install_display_p3_profile,
)
from .log_panel import LogPanel
from .raw_page import (
    LEFT_COLUMN_STRETCH,
    RIGHT_COLUMN_STRETCH,
    RawPage,
    ScopeHistogram,
    VectorScope,
)
from .i18n import configure_qt_translations, ensure_ui_language
from .icon import apply_window_icon, load_app_icon, load_app_mark, set_app_user_model_id
from .connection_dialog import ConnectionDialog
from .glyphs import make_icon
from .wallpaper import (
    clear_wallpaper,
    has_wallpaper,
    image_filter as wallpaper_filter,
    load_scaled as load_wallpaper,
    set_wallpaper,
)
from .widgets import (
    PIN_PREFIX,
    Card,
    GlassBar,
    GlassButton,
    GlassCombo,
    GlassDialog,
    # ⚠⚠ 本文件里所有「弹窗」都走**自绘玻璃**的消息框（V1.2.1）：
    #   它继承自 `QMessageBox`，所以 `QMessageBox.Icon.Warning` /
    #   `StandardButton.Yes` / `addButton` / `clickedButton` / 静态 helper 全部照旧可用。
    #   之所以在这里改名（而不是改 40 多处调用点）：调用点要的是"一个能弹框的东西"，
    #   把外观的改动限制在 import 这一行，业务逻辑就一行都不用动。
    #   ⚠ 静态 helper 也一并换掉了（否则 `QMessageBox.warning` 弹出来的还是死灰盒）。
    GlassMessageBox as QMessageBox,
    GlassInput,
    GlassMenu,
    GlassMenuBar,
    GlassSeg,
    GlassSegGroup,
    GlassSegRail,
    GlassSwitch,
    GlassSpin,
    InnerBar,
    LabeledPathPicker,
    install_glass_tooltip_filter,
    QualitySlider,
    SecretLineEdit,
    apply_theme,
    apply_window_chrome,
    build_backdrop,
    choose_directory,
    choose_raw_files,
    choose_xmp_and_raw_pairs,
    elide_middle,
    enable_window_backdrop,
    fit_label_width,
    heading_font,
    paint_float_shadows,
    paint_window_background,
    paint_window_glass_edges,
    pinned_font,
    semantic_color,
    shutdown_ui,
    stage_state_color,
    on_accent_color,
    on_glass_blue_color,
    theme_text_color,
)
from .workers import ModelsFetchWorker, OutputWorker, TrainWorker

log = get_logger("ui.main")

# 窗口默认尺寸。
# 依据：控件较多，1100×780 能在 1080p 屏幕上完整显示而不需要滚动，
# 同时为日志区留下足够的垂直空间（日志是本工具排障的主要手段）。
WINDOW_WIDTH = 1280
WINDOW_HEIGHT = 790

# ⚠⚠⚠ V1.2.1 曾经做过"窗口底 = 实时模糊的身后桌面"（抓屏 + WDA_EXCLUDEFROMCAPTURE +
#   500ms 定时刷新），**已按用户要求整体移除**（2026-10-14："算了，还是变回以前那种
#   背景吧，这个感觉延迟很高的样子"）。当时的结论留档，防止以后再踩：
#   · DWM 的 Acrylic（属性 38=3）在本机**不合成客户区**：把窗口底设成 α=0 +
#     WS_EX_LAYERED + DwmEnableBlurBehindWindow 后窗内仍是 237 白（真桌面 40）
#     —— `build/p134_alpha_zero.py`；所以"透出桌面"只能自己拍屏；
#   · 自己拍屏必须用 `WDA_EXCLUDEFROMCAPTURE` 排除自己（OBS 同一机制），但它有四个
#     实测代价：系统截屏拍不到主窗口 / 二级弹窗快照缺主窗口（边缘黑边）/
#     DWM 慢速合成路径 / 透明区域错位露清晰桌面 —— 只在抓屏 20ms 里开也修不干净；
#   · 抓屏+模糊+全窗重绘（500ms 一轮）给用户的体感就是"背景延迟很高"；
#   · 全部玻璃控件的补丁缓存键含背景代号 ⇒ 背景一变全界面重算（"非常卡"）。
#   ⇒ 现在回到：**自绘环境背景（底色 + 色斑 + 光带 / 壁纸）+ 半透明窗口底**
#     （`_BASE_TINT` 浅 75 / 深 128），身后那层 DWM 材质能透多少算多少。

# 「关于」对话框里图标的边长（逻辑像素）。
# 依据：QMessageBox **不会**缩放你塞进去的位图 —— 直接给 512 的图，它会按原尺寸
# 占满左侧，正文被挤成一条窄栏（用户实测反馈）。72px 与系统“信息”图标同一量级。
ABOUT_ICON_SIZE = 72

# 16px 网格（`UI_DESIGN.md` §1.3）：卡片区与对话框的左右边距。
# ⚠ 菜单带**不**用它对齐右边缘 —— 菜单带玻璃的右边缘要么对齐卡片区右边缘，
#   要么按 `_sync_menu_strip_width()` 对齐“照片卡片”的右边缘（用户 2026-10-13）。
GRID_MARGIN = 16

# R 页顶部三块观察面板（色彩矢量图 / 直方图 / 蒙版）的尺寸。
# 用户 2026-10-18：“三个框扩大，上部与菜单栏的上部对齐” ⇒ 它们搬进**菜单带那一行**
# （菜单玻璃只占左边、右边空着），顶端与菜单玻璃齐平；高度从 140 提到 170。
# ⚠ 菜单带会被撑高到 `RAW_PANEL_HEIGHT + 14`，R 页整体下移（右栏因此省下这块给参数面板）。
RAW_PANEL_HEIGHT = 170
RAW_PANELS_MARGIN_V = 7 + 7   # 与 `_build_menu_strip` 里 outer 的上下边距一致
MENU_STRIP_TOP_MARGIN = 7     # 菜单带外层布局的上边距（菜单玻璃的顶边就是它）
# R 页右栏顶部要空出的高度 = 面板底边(7+170) + 间距 12 − 页面顶部在窗口里的 y(菜单带 48 + 根布局上边距 12)
RAW_PANEL_INSET = MENU_STRIP_TOP_MARGIN + RAW_PANEL_HEIGHT + 12 - (48 + 12)

# 左侧控件槽（用户 2026-10-17：“把这个卡片的左边缘往右移一点，我要在空出来的空间里
# 加一个控件”｜同轮选定的两条口径：预留 64px、菜单带留在原位）。
#
#   16px 窗口左边距 │ 48px 控件槽 │ 16px 呼吸位（根布局 spacing）│ ← 照片卡片左缘
#
# ⇒ 卡片左缘右移 64px = LEFT_RAIL_WIDTH + 根布局 spacing；**卡片右缘一个像素都不动**
#   （算法见 `_sync_photos_card_width()`，原因写在它的 docstring 里）。
# ⇒ 槽是一个**真实控件**（`self._left_rail`），不是"把 margin 调大"：以后控件直接
#   塞进这个容器即可，布局一行都不用再改；空槽不画任何东西（QWidget 没有背景规则，
#   窗口底直接透上来，不留色块）。
# ⚠ 别把这里改成负值 / 0 的"关闭开关"：`_sync_photos_card_width()` 与
#   `tools/gui_smoke_test.py::test_menu_strip` 都按这个值算几何。
LEFT_RAIL_WIDTH = 48

# 左侧竖向模式胶囊的两个页面（= `QStackedWidget` 的下标，也是 `QButtonGroup` 的 id）。
# 顺序刻意与视觉顺序**相反**（视觉上 R 在上、图标在下；主界面是默认页 = 0），
# 这样 `_page_stack.setCurrentIndex(id)` 可以直接接 `idClicked`，不用再查表。
RAIL_PAGE_MAIN = 0   # 图标那格：现在的界面（照片 + 调色助手）
RAIL_PAGE_RAW = 1    # “R” 那格：预留的空白页（用户 2026-10-17：“我要新增东西”）

# 菜单带（`#menuStrip`）几何。
# **玻璃右缘与左侧「照片」卡片右缘齐平；左缘固定 = 窗口左边距**（2026-10-17 改口径）。
#   历史：2026-10-13 用户要求“右侧边缘缩短到与照片卡片齐平” + “玻璃左缘一起对齐到卡片
#   左边缘” ⇒ 当时是**玻璃矩形 == 卡片矩形**。2026-10-17 用户在卡片左侧要加控件、
#   并选了“卡片左缘右移 / 菜单带留在原位” ⇒ 左缘回到 `MENU_STRIP_LEFT_INSET`，
#   右缘继续跟着卡片右缘走。因为卡片左缘让出的 64px 全部从卡片宽度里扣掉、
#   卡片右缘不动 ⇒ **玻璃本身的矩形与 2026-10-13 定稿时一模一样**
#   （1280 窗口：x 16 / 宽 493 / 右缘 509）—— 菜单宽度账本因此不用重算。
# 左内边距/宽度都是一等运行时值，由 `_sync_menu_strip_width()` 按卡片的实际几何同步。
# 这两个常量只是**同步之前的**初始值 + 布局的呼吸位。
# `MENU_STRIP_ROW_PAD_H` = 内层 `row` 的左右内边距之和（菜单文字所需的额外宽度）——
#   ⚠ 它和 `QMenuBar::item` 的内边距一起决定装不装得下，改一个就要重算（见 UI_DESIGN §7-34）。
MENU_STRIP_LEFT_INSET = GRID_MARGIN
MENU_STRIP_RIGHT_MIN = 16
MENU_STRIP_ROW_PAD_H = 6 + 6


class _ScopeFooter(QWidget):
    """示波器卡片底部的一行小字（**自绘，不是 QLabel**）。

    ⚠ 为什么不用 QLabel：现有布局断言要求三块面板里 `findChildren(QLabel)`
      为空（面板标题文字当年被用户要求删掉，那条守着不回退）。
      用自绘控件既不违反它，又能把"肤色 x% / 圈刻度"放在圆外。
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._text = ""
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

    def setText(self, text: str) -> None:  # noqa: N802 - 对齐 QLabel API
        if text == self._text:
            return
        self._text = text
        self.update()

    def text(self) -> str:
        return self._text

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        if not self._text:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(self.rect())
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(237, 237, 240, 210))
        painter.drawRoundedRect(rect, 3.0, 3.0)
        font = painter.font()
        font.setPixelSize(9)
        painter.setFont(font)
        painter.setPen(QColor(70, 70, 78))
        painter.drawText(rect, int(Qt.AlignmentFlag.AlignLeft)
                         | int(Qt.AlignmentFlag.AlignVCenter), self._text)
        painter.end()


class MainWindow(QMainWindow):
    """主窗口。"""

    # 把 logging 的消息转到主线程的信号（不能用回调直接改控件：回调可能来自工作线程）。
    sig_log_bridge = pyqtSignal(str, int)
    # exiftool 后台探测的结果（见 _start_exiftool_probe）。
    # 用信号而不是直接回写控件：探测跑在线程里（硬约束 #9）。
    sig_exiftool_probed = pyqtSignal(object)

    def __init__(self) -> None:
        super().__init__()

        # 平台检查放在最前面：非 Windows 直接抛错并给出明确提示。
        require_windows()

        # 标题栏只放产品名 + 版本号：描述性副标题（"—— AI 批量调色辅助工具"）
        # 已按 UI_DESIGN.md §4.4 移除 —— Win11 / Apple 应用的标题栏一律极简；
        # 完整描述保留在「关于」对话框、启动横幅与 README 里。
        self.setWindowTitle(TF("Auto Color Diffusion  v{0}", __version__))
        self.resize(WINDOW_WIDTH, WINDOW_HEIGHT)
        # 窗口图标（圆角风格，由 tools/make_icon.py 生成）。
        # 取不到素材时它返回 False 且什么都不做 —— 缺图标不该拦住启动，
        # 自检会断言"图标确实装上了"，把缺素材变成一条明确的失败。
        self._icon_applied = apply_window_icon(self)
        # 玻璃背景（UI_DESIGN.md §4.3）：在 show() 之前开。
        # ⚠⚠ 自绘玻璃不依赖 DWM（2026-10-12 解耦）：DWM 只决定窗口底能不能看见桌面，
        #   开不成时走“自绘不透明背景”，液态效果照旧。见 `_enable_glass`。
        self._glass = False
        # DWM 模糊材质是否**确认**生效（由 `_enable_glass` 写入，只为日志/关于页）。
        self._dwm_backdrop = False
        # 菜单栏由我们**自己持有**（见 menuBar() 的说明）：App Header 方案下
        # Qt 的 `QMainWindow::menuBar()` 会新建一个空菜单栏并顶替 header。
        self._menu_bar: QMenuBar | None = None

        # R 页三块观察面板：{Card: 显示名} 与 {Card: (独立小窗, 窗内卡片)}（双击弹出用）
        self._panel_names: dict[QWidget, str] = {}
        self._panel_dialogs: dict[QWidget, tuple[GlassDialog, QWidget]] = {}

        # --- 运行时状态 ---
        self._sources: list[Path] = []
        self._models_config: ModelsConfig | None = None
        self._key_store = KeyStore()
        self._job_state = JobState()
        # 这里**不探测**（probe=False）：探测要调 exiftool 进程，正常 0.1–0.2 秒，
        # 但机器忙时会卡住，而此刻 setup_logging() 还没执行 —— 一旦卡住，
        # 卡的是"窗口还没出现"这段时间，而**告警只写到 stderr**，文件日志里
        # 查不到任何原因（用户 2026-09-26 实测：重启后 exiftool 失效且无解释）。
        # 真正的探测在 _check_environment() 里做，那时日志已经就绪。
        self._exiftool = ExiftoolRunner(probe=False)
        # 环境自检的徒标/问题（_on_exiftool_probed 要拿它重渲染状态行）。
        self._env_badges: list[str] = []
        # 上一次 Photoshop 探测结论（开始任务前会重探一次，见 _ensure_photoshop_ready）。
        self._ps_available: bool = False
        self._env_problems: list[str] = []
        # 语义色状态：最近一次的状态类别。主题切换时要用它们重刷内联颜色
        # （内联 setStyleSheet 不会被全局 QSS 覆盖，见 _refresh_semantic_styles）。
        self._key_status_kind: str | None = None
        self._stage_state: str | None = None
        # 进度条动画（展示层平滑；真值与钳制语义看 _progress_target）。
        self._progress_anim: QPropertyAnimation | None = None
        self._progress_target: int = 0
        # exiftool 后台重试是否已在跑（避免同时开多个线程）。
        self._exiftool_probing = False
        self._worker: OutputWorker | TrainWorker | None = None
        # 模型列表拉取线程：必须**一直持有引用**，否则 QThread 被 GC 后信号就断了
        # （而且子类线程被销毁时仍可能在跑 → 进程级崩溃）。列表用于处理
        # "上一次还没拉完，用户又存了一次密钥"的情况（见 _start_model_discovery）。
        self._models_fetch_worker: ModelsFetchWorker | None = None
        self._models_fetch_workers: list[ModelsFetchWorker] = []
        # 「切换服务商时后台刷新模型列表」的节流状态（2026-10-15，用户要求
        # "官方上新模型后软件要能及时显示"）：
        #   · _models_refresh_at      每条连接上次刷新的时刻（含失败的 ——
        #                             否则一个坏端点会被每次切换反复敲打）；
        #   · _models_refresh_inflight 正在拉的那几家（防止连点两次开出两个线程）。
        # 只存内存、不落盘：冷却只是"别把切换变成联网操作"的节流，
        # 重启程序重新数，不影响任何正确性。
        self._models_refresh_at: dict[str, float] = {}
        self._models_refresh_inflight: set[str] = set()
        # --- 用户偏好（尾缀 / 格式 / 主题 / 置顶项）---
        # 必须在 _build_ui() **之前**读出来：界面要按上次的选择预填控件。
        # 这正是用户提的痛点 —— 每次开程序都得重新输一遍尾缀。
        self._prefs = preferences.load_preferences()
        # 界面语言：必须在这里定下来 —— 上面这行之后的所有界面文案都按它决定。
        # 用偏好文件而不是环境变量：与主题同构，切换后重启即生效（见 _on_language_selected）。
        set_language(self._prefs.get("language"))
        # 当前主题：False=浅色，True=深色（「外观」菜单切换）。
        self._dark = self._prefs.get("theme") == "dark"
        # 环境背景（玻璃要“有东西可折射”）：懒构建 + 缓存，换主题 / 改尺寸时失效。
        self._backdrop: QImage | None = None

        ensure_runtime_dirs()
        # 最近一次成功产出的输出目录，用于「打开输出目录」按钮。
        # 声明在 __init__ 而不是类体末尾：放在类体末尾虽然能跑，
        # 但会让"这个实例属性在哪初始化"变得难以检索。
        self._last_output_dir: Path | None = None
        # 本次运行的脚本产物目录（manifest.json / export_batch.jsx / run_export.bat）。
        # 单独记一份，是因为它和出片目录现在是**两个不同的地方**：
        # 脚本在软件数据目录下的 runs/<运行标识>/ 里，出片目录里只有 JPG。
        self._last_script_dir: Path | None = None
        # 本次是否需要用户手动补跑导出（自动调用 Photoshop 没成功）。
        # 这个标志决定了两件事：完成对话框里要不要给「打开脚本目录」按钮，
        # 以及退出清理时要不要保留那个脚本目录（见 _cleanup_on_exit）。
        self._manual_export_needed = False
        # 当前打开着的下拉条目菜单（见 _open_item_menu）。
        # 用 popup() 异步弹出时必须自己保活，否则会被 GC 掉。
        self._item_menu: QMenu | None = None
        # 下拉右键的事件过滤器。必须留 Python 引用：PyQt 只靠 C++ 父子关系
        # 管不住 Python 侧的重写方法，包装对象被 GC 后 eventFilter 就不再被调用。
        self._menu_filters: list[QObject] = []

        # --- 界面 ---
        # 按当前语言配置 Qt 自带文案（中文装 .qm；英文保持 Qt 默认英文）。
        # 放在这里而不是只在 run_app 里装：任何会建主窗口的入口（app.py、
        # 自检脚本、以后新增的入口）都自动覆盖，不会出现"新入口漏装/误装翻译
        # → 右键菜单语言不对"这种漏项。幂等，重复调用没有代价。
        ensure_ui_language()
        self._build_ui()
        self._apply_theme(dark=self._dark)

        # --- 日志（必须在界面建好之后，才能把消息显示到日志区）---
        self.sig_log_bridge.connect(self._on_log_bridge)
        self.sig_exiftool_probed.connect(self._on_exiftool_probed)
        setup_logging(logs_dir(), ui_callback=self._logging_callback)

        log.info("=" * 72)
        log.info(T("Auto Color Diffusion v%s 启动（Python %s）"), __version__, sys.version.split()[0])
        log.info(T("日志目录：%s"), logs_dir())
        # 启动耗时：排查"重启很慢"时第一个要看的就是这行
        # （它能直接区分"解释器/导入慢"与"某个探测卡住"）。
        log.debug(T("启动耗时：从进程启动到界面就绪 %.2f 秒"), process_age())

        # --- 启动清理（用户 2026-09-26 裁决）---
        # 只做一件事：侧车备份保留 7 天，每次启动检查一次（见 cleanup.run_startup_cleanup）。
        # 放在这里的理由：日志已经就绪（清理结果要能查得到），界面还没 show
        # （不会卡住用户操作）；它内部不抛异常，失败只记一条警告。
        cleanup.run_startup_cleanup()
        log.info(
            T("界面约定：缩略图长边 %d px、q%d（仅供 AI 判断，不参与出片）；"
            "默认输出质量 %s"),
            THUMB_LONG_EDGE,
            THUMB_QUALITY,
            describe_ps_quality(DEFAULT_PS_JPEG_QUALITY),
        )

        # --- 环境自检 ---
        self._check_environment()

    # ========================================================================
    # 界面构建：左「照片」卡片 + 右「调色助手」卡片 + 菜单栏
    # ========================================================================

    def _build_ui(self) -> None:
        central = QWidget()
        central.setObjectName("appRoot")
        self.setCentralWidget(central)
        root = QHBoxLayout(central)
        # 16px 网格（UI_DESIGN.md §1.3）；上边距 12 是因为 App Header 自带高度。
        root.setContentsMargins(GRID_MARGIN, 12, GRID_MARGIN, 16)
        root.setSpacing(16)

        # --- 左侧控件槽（用户 2026-10-17）---
        # 照片卡片左缘往右让出 64px（= LEFT_RAIL_WIDTH 48 + spacing 16），
        # 空出来的位置上放**竖向模式胶囊**（R / 主界面），见 `_build_left_rail()`。
        # 以后还要往这一列加控件，直接往 `self._left_rail` 的布局里加即可。
        self._left_rail = self._build_left_rail()
        root.addWidget(self._left_rail, 0)

        photos_card = self._build_photos_card()
        assistant_card = self._build_assistant_card()
        # ⚠ 留住引用：菜单带玻璃的宽度要跟着照片卡片的**实际几何**走
        #   （见 `_sync_menu_strip_width()` —— 卡片宽度是布局按 4 : 6 算的，不是常量）。
        self._photos_card = photos_card
        # 固定两栏最小宽度：右侧底栏（选项 + 按钮）较宽，给它留够空间；
        # 同时避免切换模式时左右比例跟着跳（用户反馈过）。
        photos_card.setMinimumWidth(360)
        assistant_card.setMinimumWidth(540)

        # --- 页面栈：0 = 主界面（两张卡片）、1 = “R” 预留页 ---
        # 为什么用 `QStackedWidget`：左侧胶囊要能“切走整个工作区”，
        # 而胶囊自己**在页外**（始终可见，否则切过去就回不来了）。
        self._main_page = QWidget()
        self._main_page.setObjectName("mainPage")
        main_box = QHBoxLayout(self._main_page)
        main_box.setContentsMargins(0, 0, 0, 0)
        main_box.setSpacing(16)
        # ⚠ stretch 4 : 6 只在**控件槽之后**的剩余宽度上生效；照片卡片再收紧
        #   一个宽度上限（= 4 份 − 64），右缘因此不动。见 `_sync_photos_card_width()`。
        main_box.addWidget(photos_card, 4)
        main_box.addWidget(assistant_card, 6)

        # “R” 页：RAW 编辑页的**界面骨架**（用户 2026-10-17 给的卡片布局草图）：
        # 预览卡片 + 信息卡片 + 7 个页签胶囊 + 参数面板卡片，见 `acb/ui/raw_page.py`。
        # 该页的所有按钮目前只发 `sig_hint`（骨架阶段：给状态栏提示，不假装能用）。
        self._raw_page = RawPage()
        # 右栏顶部留出三块观察面板的高度带（面板是窗口浮层，见 `_build_raw_panels`）
        self._raw_page.set_right_inset(RAW_PANEL_INSET)
        self._raw_page.sig_hint.connect(self._on_raw_page_hint)
        # 示波器统计更新 → 两张观察卡片重绘（task-8）
        self._raw_page.sig_scopes_changed.connect(self._on_scopes_changed)
        # 全屏预览时把窗口右上角的三块观察面板一起收起（否则它们会盖住预览/动作条）。
        self._raw_page.sig_full_preview.connect(self._on_raw_full_preview_changed)
        self._raw_page_layout = self._raw_page.layout()

        self._page_stack = QStackedWidget()
        self._page_stack.setObjectName("pageStack")
        self._page_stack.addWidget(self._main_page)   # RAIL_PAGE_MAIN == 0
        self._page_stack.addWidget(self._raw_page)    # RAIL_PAGE_RAW == 1
        self._page_stack.setCurrentIndex(RAIL_PAGE_MAIN)
        root.addWidget(self._page_stack, 1)

        # 胶囊切换 → 换页。`idClicked` 给的 id 就是上面 addButton 时登记的栈下标。
        self._rail_group.idClicked.connect(self._on_rail_page_clicked)

        # 隐藏对话框（由菜单触发）。必须在 _build_menu_bar 之前建好，
        # 因为菜单里的动作会引用这些按钮与面板。
        self._adv_dialog = self._build_advanced_dialog()
        self._log_dialog = self._build_log_dialog()
        self._help_dialog = self._build_help_dialog()

        # 顶部菜单带（含菜单栏），见 UI_DESIGN.md §4.2（方案 C1）。
        self._build_menu_strip()

    def _build_left_rail(self) -> QWidget:
        """左侧控件槽：竖向「R / 主界面」模式胶囊（用户 2026-10-17）。

        用户原话：“红框处做一个像输入/输出切换的胶囊滑块，只是变成上下切换，
        上面是 R（预留一个空白页，我要新增东西），下面是软件图标把黑底扣掉之后的样子
        （切换到的就是目前这个界面）”。

        结构：`leftRail`（48px 固定宽）
              └ 顶部 `GlassSegRail`（竖向分段胶囊，复用横向模式切换那套：蓝色液态
                玻璃滑块、150ms 滑动、悬停薄纱）
                  ├ 「R」   → `RAIL_PAGE_RAW`（空白预留页）
                  └ 图标    → `RAIL_PAGE_MAIN`（当前界面）
              └ 其余空间留空（后续控件直接往这里加）

        ⚠ 条目是**固定尺寸**（44×48）：这一列只有 48px，条目再按 sizeHint 撑开就会
          把「R」/ 图标挤出胶囊；两格内容都不随语言变（"R" 是字母、图标是图片），
          所以不需要像横向模式按钮那样按语言实测宽度。
        ⚠ 横向分段按钮的 QSS 内边距（5×14）在这里必须清零，否则 44px 宽里内容只剩
          16px，28px 的图标会被裁掉。内联样式只覆盖 padding，颜色/边框仍走全局 QSS。
        """
        rail = QWidget()
        rail.setObjectName("leftRail")
        rail.setFixedWidth(LEFT_RAIL_WIDTH)
        box = QVBoxLayout(rail)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(0)

        group = GlassSegRail()
        self._rail_capsule = group

        # 上格：「R」= 预留页（将来放 RAW 编辑那一套）
        self.rb_raw = GlassSeg("R")
        # 下格：软件图标（扣掉黑底的标记）= 现在的界面
        self.rb_main = GlassSeg("")
        for rb in (self.rb_raw, self.rb_main):
            rb.setCheckable(True)
            rb.setFixedSize(GlassSegRail.SEGMENT_W, GlassSegRail.SEGMENT_H)
            rb.setStyleSheet("padding: 0px;")
            rb.setCursor(Qt.CursorShape.PointingHandCursor)

        # 「R」的字号：走 QSS 的 13px 在 44px 胶囊里太小（用户 2026-10-17：“R字太小了，增大”），
        # 单独给字号/字重。30px 在 44×48 里上下各余 ~11px，和 28px 的图标视觉重量相当；
        # 再大（>34）就会顶到胶囊边。
        raw_font = self.rb_raw.font()
        raw_font.setPixelSize(30)
        raw_font.setBold(True)
        self.rb_raw.setFont(raw_font)
        self.rb_raw.setToolTip(T("RAW 编辑（预留）"))

        # 图标：优先用**去黑底**的标记（`assets/icon/app-mark.png`）；
        # 素材没生成时退回原始窗口图标（黑底方块，丑但可点），再不行退回字母。
        mark = load_app_mark() or load_app_icon()
        if mark is not None:
            self.rb_main.setIcon(mark)
            self.rb_main.setIconSize(QSize(28, 28))
        else:
            self.rb_main.setText("AC")
        self.rb_main.setToolTip(T("照片批处理（当前界面）"))

        seg_box = QVBoxLayout(group)
        seg_box.setContentsMargins(GlassSegRail.PAD, GlassSegRail.PAD,
                                  GlassSegRail.PAD, GlassSegRail.PAD)
        seg_box.setSpacing(GlassSegRail.GAP)
        seg_box.addWidget(self.rb_raw)
        seg_box.addWidget(self.rb_main)

        box.addWidget(group, 0, Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop)

        # --- 视图工具（放大 / 缩小 / 平移）：只在 R 页显示 ---
        # 用户草图把它们画在导轨里（蓝块），保留：它们是**视图工具**，贴在画布左侧、
        # 不占正文宽度；48px 的槽正好一行一个 44×44 的图标按钮。
        # ⚠ 必须跟着页面显隐（`_on_rail_page_clicked`）：主界面没有画布，
        #   留着这三个按钮会像是坏掉的。
        self._raw_tools = QWidget(rail)
        self._raw_tools.setObjectName("rawTools")
        tools_box = QVBoxLayout(self._raw_tools)
        tools_box.setContentsMargins(0, 0, 0, 0)
        tools_box.setSpacing(8)
        self.btn_zoom_in = GlassSeg("")
        self.btn_zoom_out = GlassSeg("")
        self.btn_pan = GlassSeg("")
        # 三个按钮 → 工具名（ACR 式模态工具，用户 2026-10-18 要求）
        self._raw_tool_map = {
            self.btn_zoom_in: "zoom_in",
            self.btn_zoom_out: "zoom_out",
            self.btn_pan: "pan",
        }
        for btn, tip in (
            (self.btn_zoom_in, T("放大工具")),
            (self.btn_zoom_out, T("缩小工具")),
            (self.btn_pan, T("抓手工具")),
        ):
            # ⚠ `setCheckable(True)` 是必要的（Qt 才会维护 checked 状态），
            #   但它**没有视觉** —— `#seg` 在 QSS 里背景是 transparent，
            #   选中态由容器里的滑动胶囊定义。所以选中标识靠我们**自绘**
            #   （见 `GlassSegRail`/`_SegPill` 之外这里用的 `_paint_tool_checked`）。
            btn.setCheckable(True)
            btn.setAutoExclusive(False)   # 互斥由我们自己管（要允许"全不选"）
            btn.setFixedSize(GlassSegRail.SEGMENT_W, GlassSegRail.SEGMENT_W)
            btn.setStyleSheet("padding: 0px;")
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            # ⚠ 必须是**玻璃 tooltip**：原生 QToolTip 在 Windows 上是系统窗口、
            #   不吃 QSS，会退回黑底方块（用户报过）。
            install_glass_tooltip_filter(btn, lambda b=btn: self._tool_tooltip(b))
            btn.clicked.connect(self._on_view_tool_clicked)
            tools_box.addWidget(btn)
        # 选中态自绘：accent 淡底 + 圆角（不新增图片资源）
        for btn in self._raw_tool_map:
            btn.installEventFilter(self)
        # ⚠⚠ `eventFilter` 是**按对象**安装的：`self.installEventFilter(self)`
        #   才让 MainWindow 收到**发给自己的**键事件（Esc / 空格）。
        #   少了这一句，`eventFilter` 只对三个按钮生效 —— 用户在画布上按 Esc
        #   时窗口收不到（画布只有 ClickFocus，也没转发上来）。
        self.installEventFilter(self)
        self._raw_tools.setVisible(False)
        box.addSpacing(16)
        box.addWidget(self._raw_tools, 0, Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop)
        box.addStretch(1)

        # 互斥 + id：id 直接就是 `_page_stack` 的下标（见 RAIL_PAGE_* 常量）。
        # ⚠ 连接放在 `_build_ui()` 里（那时 `_page_stack` 才存在）。
        self._rail_group = QButtonGroup(self)
        self._rail_group.setExclusive(True)
        self._rail_group.addButton(self.rb_raw, RAIL_PAGE_RAW)
        self._rail_group.addButton(self.rb_main, RAIL_PAGE_MAIN)
        self.rb_main.setChecked(True)
        return rail

    def _on_rail_page_clicked(self, page: int) -> None:
        """左侧胶囊点了哪一格就切到哪一页（id = `QStackedWidget` 下标）。"""
        stack = getattr(self, "_page_stack", None)
        if stack is None or not 0 <= page < stack.count():
            return
        stack.setCurrentIndex(page)
        # 视图工具只属于 R 页（主界面没有画布，留着会像坏按钮）。
        tools = getattr(self, "_raw_tools", None)
        if tools is not None:
            tools.setVisible(page == RAIL_PAGE_RAW)
        # 顶部三块观察面板同理：只在 R 页出现（它们浮在窗口右上角，见 `_build_raw_panels`），
        # 而且**全屏预览时要隐藏**（否则会盖住预览和动作条）。
        host = getattr(self, "_raw_panels_host", None)
        if host is not None:
            page_obj = getattr(self, "_raw_page", None)
            full = bool(page_obj is not None and page_obj.is_full_preview())
            show = (page == RAIL_PAGE_RAW) and not full
            host.setVisible(show)
            if show:
                self._sync_raw_panels_geometry()

    def _place_vs_footer(self) -> None:
        """把矢量图卡底部那行字摆到卡片底部（它是覆盖层，不参与布局）。"""
        footer = getattr(self, "_vs_footer", None)
        card = getattr(self, "_vectorscope_card", None)
        if footer is None or card is None:
            return
        h = footer.sizeHint().height()
        footer.setGeometry(8, max(0, card.height() - h - 4),
                           max(0, card.width() - 16), h)

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        super().resizeEvent(event)
        self._place_vs_footer()

    def _on_scopes_changed(self) -> None:
        """`RawPage` 算完示波器统计 → 两张卡片各取自己要的那份重绘（task-8）。

        ⚠ 只**分发**、不计算：`compute_scopes` 约 130 ms，已经在 `RawPage` 的
          去抖段里算过一次了；这里再算一遍就是白白多花 130 ms。
        ⚠ 无图时 `_scopes is None` ⇒ 两张卡片都进空状态（不残留旧图形）。
        """
        page = getattr(self, "_raw_page", None)
        scope = getattr(page, "_scopes", None) if page is not None else None
        vs = getattr(self, "_vectorscope", None)
        if vs is not None:
            vs.set_scope(scope)
        # 底部一行：肤色占比 + 同心圆刻度（都不再画在圆内）
        footer = getattr(self, "_vs_footer", None)
        if footer is not None:
            if scope is None or vs is None:
                footer.setText("")
            else:
                try:
                    from acb.edit.scopes import vector_ring_values

                    rings = "/".join(f"{v:g}" for v in vector_ring_values())
                    st = vs.skin_stats()
                    share = (st or {}).get("share", 0.0)
                    footer.setText(
                        T("肤色 {0}").format(f"{share:.0%}")
                        + "   " + T("圈 {0}").format(rings))
                except Exception:  # noqa: BLE001
                    footer.setText("")
            self._place_vs_footer()
        hist = getattr(self, "_histogram", None)
        if hist is not None:
            hist.set_scope(scope)
        # 弹出的小窗里也有同款控件（`_pop_out_panel`），一并刷新
        for _dlg, _card in getattr(self, "_panel_dialogs", {}).values():
            for child in _card.findChildren(ScopeHistogram):
                child.set_scope(scope)
            for child in _card.findChildren(VectorScope):
                child.set_scope(scope)

    def _on_raw_page_hint(self, message: str) -> None:
        """R 页骨架里的按钮点了一下：把「尚未接入」显示在状态栏（不弹框、不打断）。"""
        self.statusBar().showMessage(message, 4000)

    # ------------------------------------------------- 视图工具（ACR 式模态）
    def _tool_tooltip(self, btn) -> str:
        """按钮的 tooltip 随选中态变化（选中的那个提示"再点一次取消"）。"""
        name = self._raw_tool_map.get(btn, "none")
        labels = {
            "zoom_in": T("放大工具"),
            "zoom_out": T("缩小工具"),
            "pan": T("抓手工具"),
        }
        base = labels.get(name, "")
        if btn.isChecked():
            return T("{0}（已选中，再点一次取消）").format(base)
        return T("{0}：点一下选中，再在画面上单击或拖动").format(base)

    def _on_view_tool_clicked(self) -> None:
        """导轨视图工具：**点 = 选中该工具，再点一次 = 取消**（ACR 式模态）。

        用户 2026-10-18 原话：「没办法点了之后变成这个功能然后在图片上放大/缩小/
        移动，然后再点击这个选项取消使用这个功能（像ACR一样）」。
        动机是给蒙版让路：画蒙版时滚轮=画笔大小、左键拖动=画，必须能随时切到
        缩放/平移工具，否则冲突。
        """
        page = getattr(self, "_raw_page", None)
        sender = self.sender()
        target = self._raw_tool_map.get(sender, "none")
        if page is None:
            return
        current = page.canvas.tool()
        new_tool = "none" if current == target else target
        page.set_view_tool(new_tool)
        self._sync_tool_buttons(new_tool)

    def _sync_tool_buttons(self, tool: str) -> None:
        """把三个按钮的 checked 态同步成 `tool`（互斥且可空），并重绘制。"""
        for btn, name in self._raw_tool_map.items():
            want = (name == tool)
            if btn.isChecked() != want:
                btn.blockSignals(True)
                btn.setChecked(want)
                btn.blockSignals(False)
            btn.update()

    def _filter_view_tool(self, obj, event) -> bool:
        # ⚠ 快速出口：绝大多数事件与我们无关，别每次都去查 `_page_stack` /
        #   走散落分支（`self.installEventFilter(self)` 之后 MainWindow 会收到
        #   **所有**事件，包括主界面控件的高频 Paint/UpdateRequest）。
        kind = event.type()
        if (obj not in self._raw_tool_map
                and kind not in (QEvent.Type.KeyPress, QEvent.Type.KeyRelease)):
            return False
        """视图工具按钮选中态自绘 + 窗口级 Esc/空格。

        ⚠⚠ **不要写成独立的 `eventFilter`**：本类里有**三处** `eventFilter`
          （自绘/观察面板/其它），Python 只保留**最后一个**——多写一处就等于
          前面那几处静默失效（本次实测：加在 705 行的版本被 2222 行的覆盖，
          Esc 完全没反应，查了 3 轮才发现）。所以这里做成私有方法，
          由**唯一的** `eventFilter` 在开头调用。
        """
        # --- 视图工具按钮的选中态自绘 + 悬停提示 ---
        if obj in self._raw_tool_map:
            if kind == QEvent.Type.Paint:
                self._paint_tool_checked(obj)
            elif kind == QEvent.Type.Enter:
                self.statusBar().showMessage(self._tool_tooltip(obj), 3000)
        # --- Esc / 空格：**窗口级**，因为画布只有 ClickFocus（lead 指出）---
        #   用户点完导轨按钮后焦点在按钮上，canvas.keyPressEvent 收不到键。
        if kind in (QEvent.Type.KeyPress, QEvent.Type.KeyRelease):
            page = getattr(self, "_raw_page", None)
            stack = getattr(self, "_page_stack", None)
            on_raw = stack is not None and stack.currentIndex() == RAIL_PAGE_RAW
            if page is not None and on_raw:
                key = event.key()
                if kind == QEvent.Type.KeyPress and key == Qt.Key.Key_Escape:
                    if page.canvas.tool() != "none":
                        page.set_view_tool("none")
                        self._sync_tool_buttons("none")
                        event.accept()
                        return True
                elif key == Qt.Key.Key_Space:
                    # ⚠ 必须忽略自动重复：否则一直按住会反复切换。
                    if not event.isAutoRepeat():
                        page.canvas.set_space_held(kind == QEvent.Type.KeyPress)
                    # ⚠ 必须吞掉：否则焦点在按钮上时，空格会"激活按钮"
                    event.accept()
                    return True
        return False

    def _paint_tool_checked(self, btn) -> None:
        """给视图工具按钮**自绘选中态**（accent 淡底 + 圆角）。

        ⚠ 为什么不能只靠 `setCheckable(True)`：`GlassSeg` 的 QSS 里 `#seg` 背景是
          transparent，平时的选中态由**容器里的滑动胶囊**（`_SegPill`）表现。
          这三个按钮是**独立**放在导轨里的，没有胶囊 ⇒ checked 了也看不出来。
          这里直接用半透明 accent 画一个圆角底（复用现有颜色，不新增图片资源）。
        """
        if not btn.isChecked():
            return
        from PyQt6.QtGui import QColor, QPainter

        from .widgets import ACCENT

        painter = QPainter(btn)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        base = QColor(ACCENT)
        base.setAlpha(56)                       # 淡底：不盖住图标，只做"选中"提示
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(base)
        rect = btn.rect().adjusted(3, 3, -3, -3)
        radius = 10.0
        painter.drawRoundedRect(rect, radius, radius)
        painter.end()

    def _on_raw_placeholder_clicked(self) -> None:
        """R 页其它预留按钮的兜底提示（视图工具已不走这条）。"""
        self._on_raw_page_hint(T("RAW 编辑模块尚未接入，这里是预留按钮。"))

    def _build_photos_card(self) -> QWidget:
        """左侧卡片：文件列表 + 细进度条 + 环境小结。"""
        card = Card(T("照片"))

        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        self.btn_add_files = GlassButton(T("添加照片"))
        self.btn_add_dirs = GlassButton(T("添加文件夹"))
        self.btn_add_pairs = GlassButton(T("添加训练样本"))
        self.btn_add_pairs.setVisible(False)
        # 「移除选中」只从待处理列表里拿掉，**不碰磁盘上的文件**。
        # 标签刻意用"移除"而不是"删除"：选错一张时用户最怕的是误删原片，
        # 这个词必须让人一眼放心。
        self.btn_remove_selected = GlassButton(T("移除选中"))
        self.btn_remove_selected.setToolTip(
            T("把列表里选中的照片移出待处理队列（按住 Ctrl / Shift 可多选）。\n"
            "只改列表，**不会删除或修改磁盘上的任何文件**。")
        )
        # ⚠ 强调色按钮也必须是 `GlassButton`：它的底色是**自绘的着色玻璃**，
        #   QSS 里 `#primary` / `#danger` 的 background 已经改成 transparent ——
        #   用普通 QPushButton 的话会变成“透明底 + 没有玻璃”的空盒子
        #   （2026-10-27 亲眼看到开始按钮变成淡灰空壳，就是这么来的）。
        self.btn_clear_files = GlassButton(T("清空"))
        self.btn_clear_files.setObjectName("danger")
        for btn in (self.btn_add_files, self.btn_add_dirs, self.btn_add_pairs):
            buttons.addWidget(btn)
        buttons.addStretch(1)
        buttons.addWidget(self.btn_remove_selected)
        buttons.addWidget(self.btn_clear_files)
        card.body.addLayout(buttons)

        self.table = QTableWidget(0, 2)
        self.table.setHorizontalHeaderLabels([T("文件"), T("状态")])
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        # UI_DESIGN.md §2.6：无网格线（靠行线区分）、行高 32、行 hover 需要鼠标跟踪。
        self.table.setShowGrid(False)
        self.table.setMouseTracking(True)
        self.table.verticalHeader().setDefaultSectionSize(32)
        header = self.table.horizontalHeader()
        if header is not None:
            header.setStretchLastSection(True)
            header.resizeSection(0, 260)
        card.body.addWidget(self.table, 1)

        self.lbl_file_summary = QLabel(T("尚未添加文件。"))
        self.lbl_file_summary.setObjectName("hintLabel")
        self.lbl_file_summary.setWordWrap(True)
        card.body.addWidget(self.lbl_file_summary)

        # 细进度条：放在照片列表底下，不占太多空间。
        progress_row = QHBoxLayout()
        progress_row.setSpacing(8)
        self.lbl_stage = QLabel(T("就绪"))
        self.lbl_stage.setMinimumWidth(110)
        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.setFixedHeight(6)
        self.progress.setTextVisible(False)
        # 进度文字：主显示是百分比（0–100%）；"已完成 / 总数"挪到悬停提示，
        # 行上保持简洁（全量计数在完成对话框与小节行里还有）。
        self.lbl_progress_text = QLabel("0%")
        progress_row.addWidget(self.lbl_stage, 1)
        progress_row.addWidget(self.progress, 3)
        progress_row.addWidget(self.lbl_progress_text)
        card.body.addLayout(progress_row)

        self.lbl_env = QLabel(T("环境自检中…"))
        self.lbl_env.setObjectName("envLabel")
        self.lbl_env.setWordWrap(True)
        card.body.addWidget(self.lbl_env)

        # 版本号已搬到顶部 App Header 的版本 pill（UI_DESIGN.md §4.2，唯一一处）：
        # 用户反馈问题时一样能一眼报出版本，卡片底部则少一行噪音；
        # 文本仍从 acb/__init__.py 的 __version__ 派生，没有第二份真值。

        self.btn_remove_selected.clicked.connect(self._on_remove_selected)
        self.btn_add_files.clicked.connect(self._on_add_files)
        self.btn_add_dirs.clicked.connect(self._on_add_dirs)
        self.btn_clear_files.clicked.connect(self._on_clear_files)
        self.btn_add_pairs.clicked.connect(self._on_add_pairs)
        return card

    def _build_assistant_card(self) -> QWidget:
        """右侧卡片：AI 聊天框式的「调色助手」。"""
        card = Card(T("调色助手"))

        # 工作模式：分段控件（两个互斥按钮）。
        # 用可勾选的 QPushButton + QButtonGroup 实现互斥，而不是 QRadioButton：
        # QRadioButton 左侧总会画一个圆形指示器，在"分段控件"的视觉里是多余的。
        mode_row = QHBoxLayout()
        mode_row.setSpacing(8)
        self.rb_output = GlassSeg(T("输出模式"))
        self.rb_train = GlassSeg(T("训练模式"))
        # 分段控件：外层浅底容器 + 选中项为白卡片（UI_DESIGN.md §2.2）。
        # 包一层容器是为了让"两个互斥按钮"看起来像一个整体控件（Win11 SelectorBar）。
        # ⚠ 必须是 `GlassSegGroup`（不是裸 QWidget）：选中 pill 由容器持有并**滑动**，
        #   两个按钮各画各的就没法做出位移（用户 2026-10-27：“切换动画像滑块一样”）。
        seg_group = GlassSegGroup()
        # 自检要断言「并发数那一组与模式切换同行」，存个引用（它不再是模式按钮的父了）。
        self._seg_container = seg_group
        seg_box = QHBoxLayout(seg_group)
        seg_box.setContentsMargins(2, 2, 2, 2)
        seg_box.setSpacing(2)
        for rb in (self.rb_output, self.rb_train):
            rb.setObjectName("seg")
            rb.setCheckable(True)
            seg_box.addWidget(rb)
        mode_row.addWidget(seg_group)
        self._seg_group = QButtonGroup(self)
        self._seg_group.setExclusive(True)
        self._seg_group.addButton(self.rb_output)
        self._seg_group.addButton(self.rb_train)
        self.rb_output.setChecked(True)
        self.rb_output.toggled.connect(self._on_mode_changed)
        mode_row.addStretch(1)

        # --- 并发数（原「高级设置 → 性能」里的「同时处理几张」）---
        # 【为什么搬出来】它是“跑完有几张红 / 想快点出片”时第一个要动的旋钮，
        #   埋在高级设置里用户根本不会去那儿找（2026-10-04 用户要求搬）。
        # 【为什么放在模式切换这一行】它和「模型 / 密钥」是同一类东西：
        #   **两种模式都生效**（训练模式也要抽预览、也要并发），而输出页/训练页
        #   是 QStackedWidget 的两页 —— 放进任意一页，切到另一页就看不见了。
        #   这一行右边本来就空着，正好填上，且**不占额外高度**
        #   （底栏每多一行都要从提示词框里抽走 ~40px）。
        # 【只搬它】「最大请求数」是**成本护栏**（出事才会去改一次），
        #   留在高级设置里；两者不是同一类旋钮。
        # 【只有一个控件】输出与训练读的是同一份值（见 _collect_output_options
        #   与 _on_start 的训练分支），**不再复制第二个控件** ——
        #   两个真值来源迟早会出现“两边不一致”（与 _build_ai_settings 同一条理由）。
        self._out_workers_options = QWidget()
        workers_box = QHBoxLayout(self._out_workers_options)
        workers_box.setContentsMargins(0, 0, 0, 0)
        workers_box.setSpacing(8)
        self.lbl_workers_caption = QLabel(T("并发数"))
        workers_box.addWidget(self.lbl_workers_caption)
        self.spin_workers = GlassSpin()
        self.spin_workers.setRange(1, 16)
        self.spin_workers.setValue(DEFAULT_WORKERS)
        self.spin_workers.setToolTip(
            TF('并发上限，默认 {0}：实际并发 = min(本值, 账户档位, 程序学到的限流值)。\n调大更快但更易撞限流（撞到自动减半重试）；输出与训练共用。', DEFAULT_WORKERS)
        )
        workers_box.addWidget(self.spin_workers)
        mode_row.addWidget(self._out_workers_options)
        card.body.addLayout(mode_row)

        # 模型与密钥是**两种模式共用**的设置（训练模式同样要调用 AI），
        # 所以放在 option_stack 之外 —— 否则切到训练模式时整页被换掉，
        # 用户会看到"要选模型、要填密钥，但控件不见了"。
        card.body.addWidget(self._build_ai_settings())

        self.option_stack = QStackedWidget()
        self.option_stack.addWidget(self._build_output_page())
        self.option_stack.addWidget(self._build_train_page())
        card.body.addWidget(self.option_stack, 1)

        # 底栏分两行：第一行是出片选项，第二行是运行按钮。
        #
        # 为什么不是挤在一行：加上"格式"与"尾缀"两个控件后，
        # 选项 + 四个按钮的最小宽度合计已超过 1000px，在 1280 宽的窗口里
        # 硬排一行会把左右两栏的比例顶变形（用户反馈过尺寸跳变）。
        # 选项紧贴在按钮正上方，操作动线不变。
        # 底栏第 1 行：「输出」总开关 + 输出位置。
        #
        # 【为什么「输出」必须在最前】它决定的是"到底出不出片"，
        # 后面的输出目录 / 色彩空间 / 质量 / 格式 / 尾缀全是它的从属设置。
        # 以前输出目录在它上面（而且还在高级设置里），看上去像两组互不相干的设置。
        #
        # 【为什么输出位置挤在开关这行而不是单独一行】底栏每多一行就要从
        # 提示词框里抽走约 40px；开关只有 50px 宽，右边本來就空着。
        # 宽度实测：开关 50 + 位置 268 + 子目录 154 + 间距 ≈ 590px，
        # 而 1280 窗口给右侧卡片的是 ~700px，有余量（硬排一行会被压到
        # 硬裁，这个亏吃过）。
        switch_row = QHBoxLayout()
        switch_row.setSpacing(8)

        self._out_switch_options = QWidget()
        switch_box = QHBoxLayout(self._out_switch_options)
        switch_box.setContentsMargins(0, 0, 0, 0)
        switch_box.setSpacing(8)

        # 「输出」开关：勾选 = 写完 XMP 后自动调用 Photoshop 导出。
        # 【为什么从高级设置挪到这里】它是每次都要看一眼的开关 ——
        # 不勾选就只写 XMP、不导图，藏在高级设置里很容易出现"跑完了怎么没图"的困惑。
        # 而且原来那句说明写死了"导出 JPG"，现在还能导 PNG，已经不准确了。
        self.chk_run_ps = GlassSwitch(T("输出"))
        self.chk_run_ps.setChecked(True)
        self.chk_run_ps.setToolTip(
            T("勾选 = 写完 XMP 后自动调用 Photoshop 导出照片；\n"
            "取消 = 只写 XMP（后面整排输出设置会一并变灰）。")
        )
        # 没勾「输出」时，后面所有输出设置都无从谈起，灰掉。
        # 「灰掉而不是隐藏」是本项目一贯的做法：隐藏会改变底栏宽度，
        # 左右两栏的比例就会跟着跳（用户反馈过）。
        self.chk_run_ps.toggled.connect(self._refresh_output_options_state)
        switch_box.addWidget(self.chk_run_ps)

        # 输出位置：也从「高级设置」里搬出来（用户要求）。
        # 与「输出」开关同一个道理：这是每次导出前都要看一眼的东西；
        # 它一旦不对，产出就跑到了自己找不到的地方（"跑完了没图"里
        # 有一半其实是跑到别的目录去了）。
        self.picker_output = LabeledPathPicker(T("输出目录"))
        self.picker_output.setToolTip(
            T("留空 = 与源 RAW 同目录（默认）；填写 = 全部导出到该目录。")
        )
        self.picker_output.button.clicked.connect(self._on_pick_output_dir)
        switch_box.addWidget(self.picker_output, 1)

        self.chk_export_subdir = QCheckBox(T("输出到 _export 子目录"))
        self.chk_export_subdir.setToolTip(
            T("勾上 = 导出到 <源目录>/_export/ 子目录（此时左边的输出目录被忽略）。")
        )
        self.chk_export_subdir.toggled.connect(self._on_export_subdir_toggled)
        switch_box.addWidget(self.chk_export_subdir)

        switch_row.addWidget(self._out_switch_options, 1)
        card.body.addLayout(switch_row)

        # 底栏第 2 行：色彩空间与质量。
        options_row = QHBoxLayout()
        options_row.setSpacing(8)

        self._out_quick_options = QWidget()
        quick = QHBoxLayout(self._out_quick_options)
        quick.setContentsMargins(0, 0, 0, 0)
        quick.setSpacing(8)

        # 这两个说明标签保留引用：它们跟着同排控件一起变灰。
        # QLabel 不会因为旁边的控件被禁用而自己变灰，必须显式 setEnabled。
        self.lbl_color_space = QLabel(T("输出色彩空间"))
        quick.addWidget(self.lbl_color_space)
        self.cmb_color_space = GlassCombo()
        self.cmb_color_space.addItems(list(COLOR_SPACE_CHOICES))
        self.cmb_color_space.setToolTip(
            T("导出图用的色彩空间。sRGB 兼容性最好；Adobe RGB / Display P3 色域更广。")
        )
        self._calibrate_color_space_width()
        quick.addWidget(self.cmb_color_space)

        self.lbl_quality = QLabel(T("输出质量"))
        quick.addWidget(self.lbl_quality)
        self.slider_quality = QualitySlider(compact=True)
        quick.addWidget(self.slider_quality, 1)
        options_row.addWidget(self._out_quick_options, 1)

        # 输出格式 + 文件名尾缀（两者都放在按钮那一行的左边）。
        self._out_suffix_options = QWidget()
        suffix_box = QHBoxLayout(self._out_suffix_options)
        suffix_box.setContentsMargins(0, 0, 0, 0)
        # 4 而不是 6：英文下这一行是全场最紧的一行（见 edit_suffix 处的注释），
        # 组内 3 个间隙各省 2px，刚好把尾缀标签从被裁边缘拉回来。
        suffix_box.setSpacing(4)
        # 格式挪到这一行：上一行要留给「输出 / 色彩空间 / 质量」，
        # 挤在一起会把质量说明文字压到显示不全（用户反馈过）。
        self.lbl_format = QLabel(T("输出格式"))
        suffix_box.addWidget(self.lbl_format)
        self.cmb_format = GlassCombo()
        # 下拉里只写格式代号。曾经带过"JPG（体积小，最通用）"这种括号说明，
        # 但下拉宽度有限，说明文字会被省略号截掉，反而看不清选的是哪个格式。
        # 两种格式的区别写在下面的 tooltip 里，需要时悬停即可看到。
        for fmt in EXPORT_FORMATS:
            self.cmb_format.addItem(fmt, fmt)
        self.cmb_format.setToolTip(
            T("JPG：体积小、最通用（画质由「输出质量」定）；PNG：无损、文件更大。")
        )
        suffix_box.addWidget(self.cmb_format)

        # 标签自己显示**实际会用的**尾缀：用户填 "edit" 时一眼能看出程序会补 "-"，
        # 填了非法字符也能立刻看到被剔除后的结果。
        self.lbl_suffix = QLabel()
        suffix_tip = (
            T("导出文件名 = 原文件名 + 尾缀。留空 = -1；填 edit 得「文件名-edit.jpg」。\n"
            "重复导出自动加序号（不会写成 -edit-edit）；填的内容会被记住。")
        )
        self.lbl_suffix.setToolTip(suffix_tip)
        suffix_box.addWidget(self.lbl_suffix)
        self.edit_suffix = GlassInput()
        # 66 而不是 110：英文下这一行（格式 + 尾缀 + 四个按钮 + **按钮图标**）
        # 在 1280 窗口里很紧，而尾缀框里的内容（"-1"、"-edit"）远短于 66px，
        # 多出来的宽度全部让给左边那个会显示"实际尾缀"的标签。
        # （从 90 收到 66 是加图标后按 text_clip_scan 实测两次校准的。）
        self.edit_suffix.setMinimumWidth(66)
        self.edit_suffix.setPlaceholderText(T("留空 = -1"))
        self.edit_suffix.setToolTip(suffix_tip)
        suffix_box.addWidget(self.edit_suffix)

        card.body.addLayout(options_row)

        # 底栏最下面那一行（尾缀 + 四个运行按钮）抬成一块**卡内悬浮子面板**
        # （`InnerBar`）：层次变成 卡片 → 内容 → 悬浮操作条，不再“贴在卡片底上”。
        # ⚠ 只包这一行：上面两行（输出开关 / 出片选项）的宽度是按**卡片正文宽度**
        #   实测校准过的（英文下「质量说明」刚好放得下），面板的左右内边距会把它们
        #   顶出卡片、文案被裁 —— gui 自检的“英文界面 … 质量说明放得下”就是盯着它的。
        self._out_action_panel = InnerBar(card)
        card.body.addWidget(self._out_action_panel)

        action_row = QHBoxLayout()
        # 6 而不是 8：与 suffix_box 同理，把宽度留给英文下最紧的「格式 / 尾缀」组。
        action_row.setSpacing(6)
        # 文件名尾缀放在**按钮这一行的左边**，而不是挤在上一行。
        # 上一行同时排着「色彩空间 / 格式 / 输出质量」三组控件，再加尾缀的话
        # 整行最小宽度需求是 863px，而 1280 窗口只能给它 736px —— 于是每个控件
        # 都被压到最小宽以下，说明文字被**硬裁**（用户反馈的"输出质量后面
        # 显示不全"根子就在这里，光删括号不够）。按钮这一行的左半边本来是空的。
        action_row.addWidget(self._out_suffix_options)
        action_row.addStretch(1)
        self.btn_resume = GlassButton(T("续跑"))
        self.btn_only_failed = GlassButton(T("只跑失败"))
        self.btn_stop = GlassButton(T("停止"))
        self.btn_stop.setEnabled(False)
        # ⚠ 同「清空」：底色由 `GlassButton` 自绘（`ACCENT_VEIL_LIGHT` 的着色玻璃），
        #   QSS 只负责文字颜色与内边距。改成普通 QPushButton 会失去玻璃。
        self.btn_start = GlassButton(T("开始"))
        self.btn_start.setObjectName("primary")
        # 这四个按钮排在同一行，右边还有「格式 / 尾缀」。英文文案比中文长
        # （"Only failed" vs "只跑失败"），默认内边距会把尾缀标签挤到被裁；
        # 用属性选择器单独给它们更小的左右内边距（QSS 在 widgets.fluent_qss）。
        # 这四个按钮排在同一行，右边还有「格式 / 尾缀」。英文文案比中文长
        # （"Only failed" vs "只跑失败"），默认内边距会把尾缀标签挤到被裁；
        # 用属性选择器单独给它们更小的左右内边距（QSS 在 widgets.fluent_qss）。
        for btn in (self.btn_resume, self.btn_only_failed, self.btn_stop, self.btn_start):
            btn.setProperty("runAction", True)
        action_row.addWidget(self.btn_resume)
        action_row.addWidget(self.btn_only_failed)
        action_row.addWidget(self.btn_stop)
        action_row.addWidget(self.btn_start)
        self._out_action_panel.body.addLayout(action_row)

        self.cmb_format.currentIndexChanged.connect(self._on_export_format_changed)
        # textChanged 而不是 editingFinished：用户可能填完就直接点「开始」，
        # 焦点没离开输入框就触发不了 editingFinished，那样偏好就丢了一次。
        self.edit_suffix.textChanged.connect(self._on_suffix_edited)
        # 其余常用选项也一并记住（用户要求：下次打开带出上次的选择）。
        # 模型与风格的回填在 _populate_models / _reload_styles 里做 ——
        # 那时两个下拉还都是空的，没东西可填。
        self.cmb_color_space.currentIndexChanged.connect(self._on_color_space_changed)
        self.slider_quality.valueChanged.connect(self._on_quality_changed)
        self.cmb_style.currentIndexChanged.connect(self._on_style_changed)
        # 按上次的选择预填控件（用户要求：下次打开自动带出）。
        self._apply_preferences_to_widgets()
        # 底栏选项的可用状态要在控件齐备后算一次（「输出」未勾选时后面全灰）。
        self._refresh_output_options_state()

        self._create_tool_actions()

        # 【开始】= 全量重跑：【不跳过】已完成文件，会重新请求 API。
        # 【续跑】= 跳过已完成的，只补跑缺的。
        self.btn_start.setToolTip(
            T("全部重新处理（含已完成文件，会重新请求 API）；只补缺的用「续跑」。")
        )
        self.btn_resume.setToolTip(
            T("跳过已完成文件（不重复请求 API），只补未完成的；全部重跑用「开始」。")
        )
        self.btn_only_failed.setToolTip(
            T("只处理上次失败过、且没达到永久跳过阈值的文件。")
        )
        self.btn_start.clicked.connect(lambda: self._on_start(resume=False, only_failed=False))
        self.btn_stop.clicked.connect(self._on_stop)
        self.btn_resume.clicked.connect(lambda: self._on_start(resume=True, only_failed=False))
        self.btn_only_failed.clicked.connect(lambda: self._on_start(resume=True, only_failed=True))
        return card

    def _build_output_page(self) -> QWidget:
        """输出模式页：风格 / 模型 / 密钥 / 提示词。"""
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 6, 0, 0)
        layout.setSpacing(8)

        row = QHBoxLayout()
        row.setSpacing(8)
        row.addWidget(QLabel(T("风格")))
        self.cmb_style = GlassCombo()
        # 【为什么给它一个“最少够看几个字”的下限，而不是让它按最长选项撞开】
        # QComboBox 默认的最小宽是按**最长选项**算的，而风格名可以很长
        # （用户自定义的风格名）。风格名一长，整行的最小宽就会超过窗口，
        # 而这行右边还有「刷新」按钮。12 个字符是“够看清一个风格名”的量
        # （中英文字体各自实测）；真放不下时下拉会把当前项截断显示，
        # 完整内容在悬停提示与下拉列表里。
        self.cmb_style.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.cmb_style.setMinimumContentsLength(12)
        self.cmb_style.setToolTip(
            TF('模仿哪种调色风格；不选 = 内置保守默认。右键条目可置顶 / 删除；{0} = 已置顶。', PIN_PREFIX.strip())
        )
        row.addWidget(self.cmb_style, 1)
        self.btn_reload_styles = GlassButton(T("刷新"))
        # 不写死宽度：写死的是**控件**宽，而文字实际需要多宽取决于字体，
        # 字体一变就会把文字截掉（“显示”“保存”写死 48px 就是这么被截的）。
        # 按钮宽由 QSS 的 padding + 文字实测宽度自动得出。
        row.addWidget(self.btn_reload_styles)
        layout.addLayout(row)
        # 置顶/删除改成"右键列表条目"（用户要求），不再常驻按钮。
        self._install_item_menu(self.cmb_style, "style")

        lbl_prompt = QLabel(T("想要什么效果（可与风格叠加；留空 = 按风格）"))
        # 英文文案比中文长一倍左右，不换行就会被硬裁（扫描器会报出来）。
        lbl_prompt.setWordWrap(True)
        # 存成属性：self-check 要断言"它不许被上面的弹性撑高"（它只有 18px 高，
        # 撑高之后文字仍在顶部，看上去就是一块莫名的空白）。
        self.lbl_prompt = lbl_prompt
        layout.addWidget(lbl_prompt)
        self.txt_prompt = QPlainTextEdit()
        # 【为什么这里只设下限、**不设上限**（用户全屏截图反馈「空出一大块」）】
        # 卡片纵向多出来的高度必须**全部**由提示词框吸收 —— 它是这一页唯一的
        # “该长高”的控件（`addWidget(..., 1)` 的弹性就是给它的）。
        # 旧代码写了 `setMaximumHeight(240)`：框一顶到 240 就没处可去了，而
        # **QLabel 的默认竖向策略是 Preferred（可以长高）**，于是 Qt 把剩下的
        # 空间全给了上面那个标签 —— 标签的文字照旧画在顶上，多出来的高度就是
        # 用户看到的、「风格」行与「想要什么效果」之间那一大块空白。
        # 实测（build/probe_layout_gap_out.txt）：1400×980 标签被撑到 136px，
        # 1400×1225 被撑到 288px（自然高度只有 18px）。
        # 上限一去掉，弹性有处可去，标签自然回到 18px。
        self.txt_prompt.setMinimumHeight(140)
        self.txt_prompt.setPlaceholderText(
            T("用大白话描述这批照片想调成什么样，例如：\n"
            "“海边日落，保留暖调，肤色别过饱和。”\n"
            "留空 = 按风格走；与风格冲突以此为准。")
        )
        layout.addWidget(self.txt_prompt, 1)

        self.btn_reload_styles.clicked.connect(self._reload_styles)
        return page

    def _build_ai_settings(self) -> QWidget:
        """模型 + 密钥：**输出与训练两种模式共用**，所以放在模式页之外。

        为什么必须共用同一份控件，而不是各放一份：
          - 训练模式要调用 AI 归纳风格，**同样需要模型与密钥**
            （见 _on_start 的 TrainOptions 分支，adapter 是必填参数）；
          - 如果把它们放进输出模式页，切到训练模式时整页会被 QStackedWidget 换掉，
            用户看到的是"要选模型、要填密钥，但控件消失"，只能自己猜
            "是不是得先切回输出模式配一次"；
          - 复制两份则是两个真值来源，迟早出现"两边不一致"。
        """
        box = QWidget()
        layout = QVBoxLayout(box)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        row_provider = QHBoxLayout()
        # 说明标签也要留引用：离线调试时整组一起变灰（标签灰了，用户才知道
        # "这一整块都停用了"，而不是以为只是某个下拉坏了）。
        self.lbl_conn_caption = QLabel(T("连接"))
        row_provider.addWidget(self.lbl_conn_caption)
        self.cmb_provider = GlassCombo()
        self.cmb_provider.setToolTip(
            T("显示「名字 @ 域名」—— 域名就是请求实际发往的地方。\n"
            "「＋」新建连接（中转站 / 本地网关 / 第二把密钥都走这里）；右键条目可删除。")
        )
        self.cmb_provider.currentIndexChanged.connect(self._on_provider_changed)
        row_provider.addWidget(self.cmb_provider, 1)
        # 图标按钮：＋ 由程序化图标绘制（见 _apply_action_icons），
        # 不再用文本 "＋" —— 全角加号的字形在不同字体下粗细/位置不一。
        self.btn_new_connection = GlassButton("")
        self.btn_new_connection.setProperty("iconOnly", True)
        self.btn_new_connection.setToolTip(
            T("新建连接：官方端点挑「预设」自动填地址；中转站 / 本地服务填 base_url 即可。")
        )
        self.btn_new_connection.clicked.connect(self._on_new_connection)
        row_provider.addWidget(self.btn_new_connection)
        layout.addLayout(row_provider)
        self._install_item_menu(self.cmb_provider, "connection")

        row_model = QHBoxLayout()
        self.lbl_model_caption = QLabel(T("模型"))
        row_model.addWidget(self.lbl_model_caption)
        self.cmb_model = GlassCombo()
        self.cmb_model.setToolTip(
            TF('AI 模型（本连接真实接受的 id）。右键条目可置顶 / 移除；{0} = 已置顶。\n预设在 {1}，你的连接在 {2}。', PIN_PREFIX.strip(), config_dir() / 'models.yaml', config_dir() / 'connections.yaml')
        )
        row_model.addWidget(self.cmb_model, 1)
        # 手动入口：服务商没有 /models 接口、或想用列表外的模型时，点这里填 id。
        # 纯图标按钮（同「新建连接」）。
        self.btn_add_model = GlassButton("")
        self.btn_add_model.setProperty("iconOnly", True)
        self.btn_add_model.setToolTip(
            T("手动添加模型 id（服务商没有 /models 接口、或想用列表外的模型时）；id 原样传给 API 并会记住。")
        )
        self.btn_add_model.clicked.connect(self._on_add_model_manually)
        row_model.addWidget(self.btn_add_model)
        # 手动刷新：官方上新了模型，点这里立刻重拉这条连接的列表
        # （切换/启动会自动刷，但程序长开 + 从不切换的人需要主动入口）。
        self.btn_refresh_models = GlassButton("")
        self.btn_refresh_models.setProperty("iconOnly", True)
        self.btn_refresh_models.setToolTip(
            T("手动重新拉取这条连接可调用的模型列表（官方上新了模型就点这里）；不会改动你选中的模型。")
        )
        self.btn_refresh_models.clicked.connect(self._on_refresh_models_clicked)
        row_model.addWidget(self.btn_refresh_models)
        layout.addLayout(row_model)
        self._install_item_menu(self.cmb_model, "model")

        # 能力红字：**只在“模型看不到图”时出现**（结果精度真的会降）。
        # 输出格式（json_schema / json_object）属于实现细节，只进日志与 tooltip ——
        # 用户明确要求过不要把这块当日志区用。
        #
        # 2026-09-24 追加一类：**你会因此白等/被限流、且只有你能决定**的事
        # （Kimi 账户档位 → 限速），见 _kimi_tier_hint_html()。它必须是可点的，
        # 因为程序猜不出你的档位（官方没有查档位的接口）。
        self.lbl_model_hint = QLabel("")
        self.lbl_model_hint.setWordWrap(True)
        # 颜色走语义令牌：内联样式不会被全局 QSS 覆盖，换主题时由
        # _refresh_semantic_styles() 重刷（不然深色下这段红字几乎看不清）。
        self.lbl_model_hint.setStyleSheet(TF('color: {0};', semantic_color("err")))
        # 富文本 + 链接：默认是纯文本、点了没反应 —— 必须显式打开链接交互，
        # 并且**不要** setOpenExternalLinks（那会把 href 当网址丢给浏览器）。
        self.lbl_model_hint.setTextInteractionFlags(Qt.TextInteractionFlag.LinksAccessibleByMouse)
        self.lbl_model_hint.setOpenExternalLinks(False)
        self.lbl_model_hint.linkActivated.connect(self._on_model_hint_link)
        layout.addWidget(self.lbl_model_hint)

        row_key = QHBoxLayout()
        self.lbl_key_caption = QLabel(T("密钥"))
        row_key.addWidget(self.lbl_key_caption)
        self.edit_key = SecretLineEdit()
        row_key.addWidget(self.edit_key, 1)
        self.btn_show_key = GlassButton(T("显示"))
        self.edit_key.attach_toggle(self.btn_show_key)
        row_key.addWidget(self.btn_show_key)
        self.btn_save_key = GlassButton(T("保存"))
        self.btn_save_key.setToolTip(
            T("保存到系统密钥链（Windows 凭据管理器），绝不写入配置文件；界面只显示掩码。")
        )
        row_key.addWidget(self.btn_save_key)
        # 「删除」：让用户能管理已保存的密钥（用户明确要求：删除需要二次确认）。
        # 放在输入框同一行，是因为它是"这个账户的密钥"上的动词，
        # 与「保存」「显示」属于同一件事的三个动作。
        # ⚠⚠ 必须是 `GlassButton`：普通 `QPushButton` 不会自绘玻璃，而且 QSS
        #   只给通用 `QPushButton` 一层白底 + 圆角 8 —— 用户看到的就是
        #   “这个删除按钮没做任何效果”（2026-10-27 第三次因漏改报到）。
        self.btn_delete_key = GlassButton(T("删除"))
        # 破坏性动作走 danger：淡红玻璃 + 红字（与文件列表的「清空」同一套）。
        # `GlassButton._tint()` 认这个 objectName，QSS 的 `#danger` 给红字。
        self.btn_delete_key.setObjectName("danger")
        self.btn_delete_key.setToolTip(
            T("删除当前连接已保存的密钥（先弹确认）。\n"
            "⚠ 不影响同名环境变量：若存在，程序仍会读它（删除后的提示会说明怎样彻底停用）。")
        )
        row_key.addWidget(self.btn_delete_key)
        layout.addLayout(row_key)

        self.lbl_key_status = QLabel("")
        self.lbl_key_status.setObjectName("hintLabel")
        self.lbl_key_status.setWordWrap(True)
        layout.addWidget(self.lbl_key_status)

        self.cmb_model.currentIndexChanged.connect(self._on_model_changed)
        self.btn_save_key.clicked.connect(self._on_save_key)
        self.btn_delete_key.clicked.connect(self._on_delete_key)
        return box

    def _build_train_page(self) -> QWidget:
        """训练模式页：说明 + 风格命名。

        【为什么这里很短 —— 用户两次反馈】
        1. 命名框以前是个 120–240px 高的多行 QPlainTextEdit，而它**只用来起个名字**，
           于是占满一页、还和上下两句说明挤在一起（文字看着像重叠）。
          → 改成单行 QLineEdit，高度交给它自己。
        2. “样本少于 N 张会提示… ”这一类**行为说明**不该常驻界面：
           真发生时程序会弹提示 + 写日志，把规则事先贴在脸上只会变成噪声。
          → 界面只留“你要做什么”（放成对样本、起个名字），规则留在代码与文档里。
        """
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 6, 0, 0)
        layout.setSpacing(8)

        info = QLabel(
            T("训练模式：添加若干「RAW + 它的 XMP」成对样本，程序读你已有的调色设置，归纳成你的专属风格。")
        )
        info.setWordWrap(True)
        info.setObjectName("hintLabel")
        layout.addWidget(info)

        layout.addWidget(QLabel(T("给这个风格起个名字")))
        # 单行输入：它只负责命名（用户明确要求“没有必要这么大”）。
        self.edit_style_name = GlassInput()
        self.edit_style_name.setPlaceholderText(T("例如「海边暖调人像」"))
        layout.addWidget(self.edit_style_name)

        # 三步说明：训练页内容本来就少，之前只放一句说明时，卡片下半截会空出
        # 一大片 —— 看上去就像凭空多了一个空框（用户反馈的那条“框线”）。
        # 这里把“怎么做”写清，空区被内容填住，页尾的弹性留白才是真的留白。
        # 三条**各自一个 QLabel**：copy_style_scan 按单个控件量预算，
        # 挤成一个多行标签会一次性超预算（实测 173 > 120）。
        steps = QWidget()
        steps_box = QVBoxLayout(steps)
        steps_box.setContentsMargins(0, 0, 0, 0)
        steps_box.setSpacing(4)
        for line in (
            T("1. 添加成对样本：一批「RAW + 它的 XMP」"),
            T("2. 起个名字并保存：风格存在 styles 目录（文件 → 打开风格文件夹）"),
            T("3. 「模型 / 密钥」与「并发数」两种模式共用；保存后即可在输出模式选用"),
        ):
            step = QLabel(line)
            step.setWordWrap(True)
            step.setObjectName("hintLabel")
            steps_box.addWidget(step)
        steps.setToolTip(T("训练与输出共用上方的「模型 / 密钥」与「并发数」。"))
        layout.addWidget(steps)
        # 弹性留白放在**最后**：页尾空出的一片才是真正的留白；
        # 之前弹性在输入框与说明之间 —— 中间会空出一条被卡片边框围起来的“半截框”，
        # 大窗口下说明甚至会被顶出可视区。
        layout.addStretch(1)
        return page

    # --- 菜单栏与隐藏区 -----------------------------------------------------

    def menuBar(self) -> QMenuBar:  # noqa: N802 - 故意遮蔽 Qt 同名方法
        """返回菜单带里那一个 QMenuBar（UI_DESIGN.md §4.2，方案 C1）。

        为何必须遮蔽：`setMenuWidget` 之后菜单部件不再是 QMenuBar，此时 Qt 的
        `QMainWindow::menuBar()` 会**新建一个空菜单栏并把它换成菜单部件** ——
        实测结果是 App Header 被顶掉、菜单全消失（自检里 "菜单=[]" 就是这么来的）。
        自检与工具全靠 `window.menuBar().actions()` 读菜单结构，所以这里直接
        返回真正在用的那一个（由 `_build_menu_bar` 创建并保存）。
        """
        return self._menu_bar  # type: ignore[return-value] - 由 _build_menu_bar 保证非 None

    def _build_menu_bar(self) -> None:
        """App Header 里的菜单栏：文件 / 外观 / Language / 安全 / 高级设置 / 日志 / 帮助。

        分组原则（用户 2026-09-24 明确要求，之前把"运维型"动作全塞进「工具」，
        结果"打开输出目录"和"删除密钥"挤在同一个菜单里，危险动作与日常动作混在一起）：
          · 文件     —— 打开**产物**目录（输出目录 / 风格文件夹）；
          · 外观     —— 主题；
          · Language —— 界面语言（用户 2026-09-26 要求，插在「外观」与「安全」之间）；
          · 安全     —— 碰凭据的动作单独一组（删除密钥是危险动作，不该混在别处）；
          · 高级设置 —— 设置类动作（打开设置 / 恢复出厂设置 / 重新自检）；
          · 日志     —— 排障时会用到的一整组（看日志 / 打开日志目录 / 清失败记录 / 清缓存）。
          · 帮助     —— 使用说明（各 tooltip 精简后移出的行为细节都在这里）与关于。

        ⚠ 「Language」这个菜单标题、以及它下面的「简体中文」「English」两个条目，
        **在任何语言下都保持原样**（用户明确要求）—— 它们不经过 T()，
        否则英文用户在最需要找到这个菜单的时候反而认不出它。

        ⚠ 「打开脚本目录」已**不在菜单里**（用户裁决）：它只对"自动导出失败、需要手动补跑"
        这一个场景有意义，而那个场景下完成对话框里会**当场给出**按钮（见 _show_completion_dialog）。
        把入口从菜单里去掉，是为了别让一个几乎只用一次的目录混进日常菜单。
        """
        # ⚠ 不调 `self.menuBar()`：那一调用会落到 Qt 的 C++ 实现上，而此刻菜单
        #   部件已被换成了自绘 App Header —— Qt 会另建一个**空**菜单栏并把它
        #   装为菜单部件（实测：header 被顶掉）。显式建一个并自己持有。
        # ⚠ 用 `GlassMenuBar`（不是裸 QMenuBar）：条目悬停 / 菜单展开时那块液态玻璃 pill
        #   由它自己在 paintEvent 里画（QSS 只能给一层纯色 —— 用户 2026-10-27 要求
        #   “每个菜单选项做成第三层卡片的液态玻璃”）。
        bar = GlassMenuBar(self)
        self._menu_bar = bar

        m_file = self._add_menu(bar, T("文件"))
        m_file.addAction(T("打开输出目录"), self.btn_open_output.click)
        m_file.addAction(T("打开风格文件夹"), self.btn_open_styles.click)

        m_appear = self._add_menu(bar, T("外观"))
        self._act_light = m_appear.addAction(T("浅色模式"))
        self._act_dark = m_appear.addAction(T("深色模式"))
        self._act_light.setCheckable(True)
        self._act_dark.setCheckable(True)
        self._act_light.setChecked(True)
        group = QActionGroup(self)
        group.addAction(self._act_light)
        group.addAction(self._act_dark)
        self._act_light.triggered.connect(lambda: self._apply_theme(dark=False))
        self._act_dark.triggered.connect(lambda: self._apply_theme(dark=True))

        # --- 壁纸（用户 2026-10-11：外观 → 添加图片当模糊背景，必须有删除）---
        #
        # 【为什么壁纸是“液态感”的根】折射是位移，背景越平越看不出来：在项目自带的
        # 环境色斑上实测边缘折射差值只有 0.40 灰阶。用户自己的照片天生有结构。
        m_appear.addSeparator()
        self._act_add_wallpaper = m_appear.addAction(
            T("添加壁纸…"), self._on_add_wallpaper
        )
        self._act_clear_wallpaper = m_appear.addAction(
            T("移除壁纸"), self._on_clear_wallpaper
        )
        self._act_add_wallpaper.setToolTip(
            T("选一张图片当玻璃背景（会复制进数据目录，原图删了也不影响）")
        )
        self._sync_wallpaper_actions()

        # --- 语言（标题与两个条目的文字恒定，见上面的 ⚠）---
        self._lang_group = QActionGroup(self)
        m_lang = self._add_menu(bar, LANGUAGE_MENU_TITLE)
        self._lang_actions: dict[str, QAction] = {}
        for code, label in LANGUAGE_CHOICES:
            action = m_lang.addAction(label)
            action.setCheckable(True)
            self._lang_group.addAction(action)
            self._lang_actions[code] = action
        self._sync_language_actions()
        for code, action in self._lang_actions.items():
            # 默认参数绑定当前 code：不绑定的话 lambda 会捕获同一个循环变量。
            action.triggered.connect(lambda _checked=False, c=code: self._on_language_selected(c))

        # 密钥删除管理：连接有 12 条、每条一个密钥槽，逐个切连接再删太麻烦，
        # 所以给一个"列出所有已保存的密钥"的入口（每条删前都要确认）。
        m_safe = self._add_menu(bar, T("安全"))
        m_safe.addAction(T("删除已保存的密钥…"), self._on_manage_keys)

        m_adv = self._add_menu(bar, T("高级设置"))
        m_adv.addAction(T("打开高级设置…"), self._open_advanced_dialog)
        m_adv.addAction(T("恢复出厂设置…"), self._on_restore_factory_settings)
        m_adv.addAction(T("重新自检"), self.btn_recheck.click)

        m_log = self._add_menu(bar, T("日志"))
        m_log.addAction(T("查看运行日志…"), self._open_log_dialog)
        m_log.addAction(T("打开日志目录"), self.btn_open_logs.click)
        m_log.addAction(T("清除失败记录"), self.btn_clear_failures.click)
        m_log.addAction(T("清除缩略图缓存"), self.btn_clear_cache.click)

        m_help = self._add_menu(bar, T("帮助"))
        m_help.addAction(T("使用说明"), self._open_help_dialog)
        m_help.addAction(T("关于"), self._show_about)

    @staticmethod
    def _add_menu(bar: QMenuBar, title: str) -> GlassMenu:
        """在菜单栏上挂一个**液态玻璃**下拉菜单，返回它（供 addAction 用）。

        ⚠ 不能写 `bar.addMenu(T("文件"))`：那样 Qt 会自己 new 一个原生 QMenu，
          玻璃面 / 折射 / 投影那一套就全用不上了（自检里有断言盯着菜单的类）。
          自己 new 一个 `GlassMenu` 再 `addMenu(menu)` 才能拿到我们那个类。
       ⚠ 菜单的 parent 必须给**菜单栏**：`GlassMenu` 靠 `parent.window()`
          找主窗口来取“身后那块背景”，挂在菜单栏上才能一路走到主窗口。
        """
        menu = GlassMenu(bar)
        menu.setTitle(title)
        bar.addMenu(menu)
        return menu

    # --- 语言切换 ---------------------------------------------------------

    def _sync_language_actions(self) -> None:
        """让勾选态反映**当前**语言（启动时 / 点了同一项时都调）。"""
        current = get_language()
        for code, action in getattr(self, "_lang_actions", {}).items():
            action.setChecked(code == current)

    def _on_language_selected(self, language: str) -> None:
        """Language 菜单被点击：写偏好 + 提示重启（V1.1.0 的既定策略）。

        为什么不做即时重译：Qt 没有整体重译机制，逐控件重译要为上百个控件
        维护重译路径，漏一个就是半中半英（见 acb/i18n.py 的模块说明）。
        """
        normalized = self._apply_language_choice(language)
        if normalized is None:
            # 选的就是当前语言（或点了已经勾上的那一项）：只把勾选态摆正。
            self._sync_language_actions()
            return
        self._prompt_restart_for_language(normalized)

    def _apply_language_choice(self, language: str) -> str | None:
        """把语言写入偏好；返回新语言代码，"没有变化"时返回 None。

        拆成纯逻辑方法是为了让自检**绕开模态框**直接调它（项目里既有的做法）。
        ⚠ 刻意**不**调用 set_language()：本进程的界面文案已经烘死，
          就地改状态只会让"提示框的语言"与"实际界面"错位；
          新语言由下次启动读偏好生效。
        """
        normalized = normalize_language(language)
        if normalized == get_language():
            return None
        self._remember("language", normalized)
        log.info(T("界面语言已改为 %s（重启后生效）"), i18n.language_display_name(normalized))
        return normalized

    def _prompt_restart_for_language(self, language: str) -> None:
        """提示"重启后生效"并提供「立即重启」。

        ⚠ 文案（包括两个按钮）用**目标语言**，而**不是**当前界面的语言：
          选 English 时就应该看到 "Restart now / Later"，选回简体中文时
          就应该看到中文 —— 这是用户 2026-09-26 明确要求的。
          文案由模块级函数 language_restart_prompt() 提供，便于自检断言。
        """
        title, text, restart_label, later_label = language_restart_prompt(language)
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Information)
        box.setWindowTitle(title)
        box.setText(text)
        btn_restart = box.addButton(restart_label, QMessageBox.ButtonRole.AcceptRole)
        box.addButton(later_label, QMessageBox.ButtonRole.RejectRole)
        box.exec()
        if box.clickedButton() is btn_restart:
            self._restart_app(language)

    def _restart_app(self, language: str) -> None:
        """重启程序（先拉起新进程，再正常关窗）。

        用户实测反馈过"点了重启以为失败了"：所以这里
          · 日志里留下一行"正在重启：<命令行>"（事后能对上时间线）；
          · 界面上立刻把阶段文字改成"正在重启…"并强制重绘一次 ——
            让人知道刚刚那一下点中了，而不是"没反应"。
        启动失败时如实告知（不能"点了没反应"）。
        """
        program, args = restart_command()
        log.info(T("正在重启：%s"), " ".join([program, *args]))
        try:
            started = QProcess.startDetached(program, args)
            if isinstance(started, tuple):        # 老版本 PyQt 返回 (bool, pid)
                started = bool(started[0])
        except Exception as exc:  # noqa: BLE001 - 重启失败不该让程序崩
            log.warning(T("自动重启失败：%s"), exc)
            started = False
        if not started:
            QMessageBox.warning(self, T_in(language, "界面语言"),
                                T_in(language, "无法自动重启，请手动重新打开程序。"))
            return
        # 立刻给个看得见的反馈（这一句只在本进程还活着的时候显示）。
        self.lbl_stage.setText(T_in(language, "正在重启…"))
        self.statusBar().showMessage(T_in(language, "正在重启…"), 0)
        QApplication.processEvents()
        # 走正常的关闭流程：保存偏好 / 清理临时文件 / 等待工作线程退出。
        self.close()

    def _create_tool_actions(self) -> None:
        """创建那些"只由菜单触发"的按钮（不放进任何布局）。

        保留为实例属性，是因为运行逻辑（_set_running、_on_output_finished 等）
        与自检脚本都直接引用它们；菜单里的动作只是转发一次 click()。
        """
        self.btn_recheck = GlassButton(T("重新自检"), self)
        self.btn_clear_failures = GlassButton(T("清除失败记录"), self)
        self.btn_clear_cache = GlassButton(T("清除缩略图缓存"), self)
        self.btn_open_output = GlassButton(T("打开输出目录"), self)
        self.btn_open_script = GlassButton(T("打开脚本目录"), self)
        self.btn_open_logs = GlassButton(T("打开日志目录"), self)
        self.btn_open_styles = GlassButton(T("打开风格文件夹"), self)

        # 必须显式 hide()：它们是以主窗口为父对象创建的普通子控件，
        # 不隐藏就会以默认尺寸画在窗口左上角（盖在照片卡片上），
        # 菜单调用的只是它们的 click() 信号。
        for btn in (self.btn_recheck, self.btn_clear_failures, self.btn_clear_cache,
                    self.btn_open_output, self.btn_open_script, self.btn_open_logs,
                    self.btn_open_styles):
            btn.hide()

        self.btn_recheck.clicked.connect(self._check_environment)
        self.btn_clear_failures.clicked.connect(self._on_clear_failures)
        self.btn_clear_cache.clicked.connect(self._on_clear_cache)
        self.btn_open_output.clicked.connect(self._on_open_output)
        self.btn_open_script.clicked.connect(self._on_open_script)
        self.btn_open_logs.clicked.connect(lambda: self._open_path(logs_dir()))
        # 用户要"用资源管理器看一眼 / 备份一份 / 手改 models.yaml"时得有个直达入口。
        # styles 目录里是训练出来的风格，config 目录里就是 models.yaml（模型与接口地址）。
        # 这两个目录都允许被清空重建，所以这里不做存在性检查，直接 mkdir + 打开。
        self.btn_open_styles.clicked.connect(lambda: self._open_path(styles_dir()))

        # 尚未跑过任务之前，这些"打开"按钮没有目标。
        self.btn_open_output.setEnabled(False)
        self.btn_open_script.setEnabled(False)
        self.btn_open_script.setToolTip(
            T("本次运行的脚本目录（manifest / jsx / bat）。关闭程序时会自动清理，要手动补跑请先操作。")
        )

    def _build_advanced_dialog(self) -> QDialog:
        """高级设置对话框（像 PS 的「首选项」，日常用不到，留默认即可）。"""
        dialog = GlassDialog(self)
        dialog.setWindowTitle(T("高级设置"))
        dialog.setMinimumWidth(560)

        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(16, 14, 16, 16)
        layout.setSpacing(10)

        hint = QLabel(T("以下选项都有安全默认值，日常使用无需改动。"))
        hint.setObjectName("hintLabel")
        hint.setWordWrap(True)
        layout.addWidget(hint)

        # 「输出位置」（输出目录 / _export 子目录）曾经在这里，
        # 现在搬到了主界面的输出模式页：它是每次导出都要看一眼的东西，
        # 藏在“高级设置”里会被当成“程序不支持自选输出位置”。

        # --- 性能 ---
        perf_title = QLabel(T("性能"))
        perf_title.setObjectName("cardTitle")
        layout.addWidget(perf_title)

        # 「并发数」（原「同时处理几张」）**已不在**这里：2026-10-04 用户要求搬到主界面
        # （最上面「输出模式 / 训练模式」那一行的右侧，输出与训练两种模式共用）。
        # 留在高级设置里的是「最大请求数」—— 它是成本护栏，
        # 日常不需要看见它，但真出事时必须找得到。
        row_perf = QHBoxLayout()
        self.lbl_max_requests_caption = QLabel(T("最大请求数"))
        row_perf.addWidget(self.lbl_max_requests_caption)
        self.spin_max_requests = GlassSpin()
        self.spin_max_requests.setRange(0, 100000)
        self.spin_max_requests.setValue(0)
        self.spin_max_requests.setToolTip(
            TF('0 = 自动（文件数 × {0}，含重试）。⚠ 填的是**请求次数**上限、不是张数（重试也计入）；超出会停止并告警。', BUDGET_MULTIPLIER)
        )
        row_perf.addWidget(self.spin_max_requests)
        row_perf.addStretch(1)
        layout.addLayout(row_perf)

        self.chk_use_cache = QCheckBox(T("使用缩略图缓存"))
        self.chk_use_cache.setChecked(True)
        self.chk_use_cache.setToolTip(T("命中缓存时跳过提取与压缩，明显更快。"))
        layout.addWidget(self.chk_use_cache)

        self.chk_high_fidelity = QCheckBox(T("高保真模式"))
        self.chk_high_fidelity.setToolTip(
            T("跳过嵌入式预览、用 rawpy 直接解码：更慢，但更接近 ACR 的中性观感。\n"
            "TIFF / HEIF 本来就是直解，不受此开关影响。")
        )
        layout.addWidget(self.chk_high_fidelity)

        # --- 行为 ---
        act_title = QLabel(T("行为"))
        act_title.setObjectName("cardTitle")
        layout.addWidget(act_title)

        self.chk_dng_sidecar = QCheckBox(
            T("DNG 也生成旁侧 .xmp 文件（默认写入文件内部；勾选此项可能被 ACR 忽略）")
        )
        layout.addWidget(self.chk_dng_sidecar)

        # 「离线调试」= 原「离线模拟」+ 原「演练模式」合并成一个开关（用户要求）。
        #
        # 【为什么要合并】它们本来就是同一个意图的两半："在不烧钱、不碰整批照片的前提下，
        # 把整条链路走通看一遍"。分成两个勾选框时，很容易只勾一个，得到半吊子状态：
        #   · 只勾离线模拟 → 不烧钱，但 100 张全跑（写满一堆假参数）；
        #   · 只勾演练模式 → 只跑 3 张，但真的在调 API（每一步都在花钱）。
        # 合并之后只有"是否进入调试态"这一个问题，两个行为一起生效。
        #
        # 语义（写清楚，免得"置灰但没生效"这类老问题重演）：
        #   · 不联网、不需要密钥（走 OfflineAdapter，结果全是写死的假数据）；
        #   · 只处理前 3 张；出片目录走 _export_dryrun（与正式产物绝不混放）；
        #   · **仍然会写 XMP**（用户明确要保留这条验证路径），所以内容都是假的，
        #     绝不能用于交付 —— 日志与每条结果的说明里都会标注「[离线调试]」。
        self.chk_offline = QCheckBox(
            TF('离线调试（不调用 AI，只跑前 {0} 张假结果）', DRY_RUN_LIMIT)
        )
        self.chk_offline.setToolTip(
            TF('调试用：不联网、不需要密钥；只处理前 {0} 张，出片到 _export_dryrun，XMP 为假数据勿交付。\n'
               '完整说明见「帮助 → 使用说明」。', DRY_RUN_LIMIT)
        )
        self.chk_offline.toggled.connect(self._refresh_ai_options_state)
        layout.addWidget(self.chk_offline)

        row_close = QHBoxLayout()
        row_close.addStretch(1)
        btn_close = GlassButton(T("关闭"))
        btn_close.clicked.connect(dialog.accept)
        row_close.addWidget(btn_close)
        layout.addLayout(row_close)

        return dialog

    def _open_advanced_dialog(self) -> None:
        self._adv_dialog.exec()

    def _build_log_dialog(self) -> QDialog:
        """日志查看对话框（日常隐藏，排障时从「日志」菜单打开）。"""
        dialog = GlassDialog(self)
        dialog.setWindowTitle(T("运行日志"))
        dialog.resize(760, 480)

        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(8)

        self.log_panel = LogPanel()
        layout.addWidget(self.log_panel, 1)

        row = QHBoxLayout()
        row.addStretch(1)
        btn_open_dir = GlassButton(T("打开日志目录"))
        btn_open_dir.clicked.connect(lambda: self._open_path(logs_dir()))
        row.addWidget(btn_open_dir)
        btn_close = GlassButton(T("关闭"))
        btn_close.clicked.connect(dialog.accept)
        row.addWidget(btn_close)
        layout.addLayout(row)

        return dialog

    def _open_log_dialog(self) -> None:
        self._log_dialog.exec()

    # --- 「使用说明」（各 tooltip 精简后移出的行为细节都收在这里）----------------

    def _help_content(self) -> list[tuple[str, list[str]]]:
        """「使用说明」的内容：分节标题 + 段落。

        这里承接各 tooltip 精简时移出的**行为细节**（并发上限的规则、密钥的
        去处与删除边界、离线调试的真实后果等）—— 界面上只留一句核心，
        需要全文时来这里找；信息只搬家，不丢失。
        """
        return [
            (
                T("连接与密钥"),
                [
                    T("连接 = 端点（base_url）+ 密钥 + 一个名字。内置的十几家是「出厂连接」；"
                      "中转站、本地 Ollama / vLLM、同一家的第二把密钥，都用「＋」新建 —— 它们都是 OpenAI 兼容接口。"),
                    T("密钥只保存在 Windows 凭据管理器（或环境变量）里，绝不写入配置文件，界面只能掩码显示。"
                      "删除密钥只动凭据管理器与本会话内存；同名的系统环境变量不受影响，删除后的提示会说明怎么彻底停用。"),
                ],
            ),
            (
                T("模型与档位"),
                [
                    T("模型下拉里的每一项都是这条连接真实接受的 id：预设由程序提供（升级时自动补齐），"
                      "你手动添加的存在 connections.yaml，二者都可在列表里右键置顶 / 移除。"),
                    T("有账户档位的服务商（如 Kimi）只影响限速，程序猜不到档位 —— 提示出现时按实际情况选一次，"
                      "选择会写入连接配置，之后可随时改回。"),
                ],
            ),
            (
                T("并发与成本"),
                [
                    T("「并发数」只是你的上限：实际并发 = min(并发数, 账户档位, 程序从 429 里学到的限流值)。"
                      "调大更快但更容易撞限流 / 超时，撞到时程序会自动减半重试。"),
                    TF('带图请求每张要上万 token；成本敏感时用「高级设置 → 最大请求数」兜底：'
                       '0 = 自动（文件数 × {0}，含重试），超出即停止并告警。', BUDGET_MULTIPLIER),
                ],
            ),
            (
                T("输出与导出"),
                [
                    T("「输出」勾选 = 写完 XMP 后自动调用 Photoshop 导出；不勾选 = 只写 XMP"
                      "（适合先写设置、稍后用 Camera Raw 手动处理的工作流）。"),
                    T("输出目录留空 = 与源 RAW 同目录；也可指定目录或勾选「输出到 _export 子目录」。"
                      "文件名 = 原文件名 + 尾缀（默认 -1，重复导出自动加序号，不会出现 -edit-edit）。"),
                    T("JPG 画质由「输出质量」滑块决定（Photoshop 的 0–12 刻度）；PNG 无损、忽略滑块。"),
                ],
            ),
            (
                T("训练模式"),
                [
                    T("添加若干「RAW + 它的 XMP」成对样本：程序读你已有的调色设置，区分「你自己调的」"
                      "与「相机 / 镜头默认的」，归纳成你的专属风格。"),
                    T("训练与输出共用上方的「模型 / 密钥」与顶部的「并发数」；结果存为 styles 目录下的 json 文件，"
                      "保存后即可在输出模式选用。"),
                ],
            ),
            (
                T("离线调试与高级设置"),
                [
                    TF('离线调试：不发任何网络请求、不需要密钥，只处理前 {0} 张，出片落到 _export_dryrun。'
                       '仍然会写 XMP，但全是假数据，切勿用于交付；期间连接 / 模型 / 密钥整组停用。', DRY_RUN_LIMIT),
                    T("高级设置里的每一项都有安全默认值：缩略图缓存（命中则跳过提取与压缩）、"
                      "高保真模式（更慢更接近 ACR 中性观感；TIFF / HEIF 不受影响）、DNG 旁侧 .xmp、最大请求数。"),
                ],
            ),
        ]

    def _build_help_dialog(self) -> QDialog:
        """「使用说明」对话框（帮助菜单打开，内容滚动显示）。"""
        dialog = GlassDialog(self)
        dialog.setWindowTitle(T("使用说明"))
        dialog.resize(720, 560)

        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(16, 14, 16, 16)
        layout.setSpacing(10)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        content = QWidget()
        body = QVBoxLayout(content)
        body.setContentsMargins(2, 2, 10, 2)
        body.setSpacing(8)
        for title, paragraphs in self._help_content():
            heading = QLabel(title)
            heading.setFont(heading_font())
            body.addWidget(heading)
            for para in paragraphs:
                label = QLabel(para)
                label.setWordWrap(True)
                label.setObjectName("hintLabel")
                # 段落里可能出现 "<风格名>" 这类尖括号文本：强制纯文本，
                # 否则 Qt 会按富文本猜解，把尖括号内容吞掉。
                label.setTextFormat(Qt.TextFormat.PlainText)
                label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
                body.addWidget(label)
        body.addStretch(1)
        scroll.setWidget(content)
        layout.addWidget(scroll, 1)

        row = QHBoxLayout()
        row.addStretch(1)
        btn_close = GlassButton(T("关闭"))
        btn_close.clicked.connect(dialog.accept)
        row.addWidget(btn_close)
        layout.addLayout(row)
        return dialog

    def _open_help_dialog(self) -> None:
        self._help_dialog.exec()

    def _calibrate_text_label_widths(self) -> None:
        """按文字实测重新给底栏标签定下限宽度（英文文案更长，不给定下限就会被挤到几十像素）。

        与 `_calibrate_color_space_width` 同属"字体一变就必须重算"的一类：
        主题 QSS 会换 font-family，而在 __init__ 里量到的是默认字体。
        """
        for name in (
            "lbl_color_space", "lbl_quality", "lbl_format", "lbl_suffix",
            "lbl_workers_caption", "lbl_max_requests_caption",
        ):
            label = getattr(self, name, None)
            if label is not None:
                fit_label_width(label)
        # 进度文字按"100%"的实测宽度**锁死**下限：它每个文件都会变
        # （9% → 10% → 100%），不锁宽的话进度条会被数字位数来回挤伸缩。
        progress_label = getattr(self, "lbl_progress_text", None)
        if progress_label is not None:
            metrics = QFontMetrics(progress_label.font())
            progress_label.setMinimumWidth(metrics.horizontalAdvance("100%") + 12)

    def _calibrate_color_space_width(self) -> None:
        """把色彩空间下拉的最小宽压到"最长选项 + 箭头"的实测值。

        `QComboBox` 默认的最小宽是按**最长选项**算的（实测 237px）。底栏那一行
        同时排着三个标签 + 两个下拉 + 说明文字 + 滑块，按默认值算整行最小宽会
        到 897px，超过 1280 窗口能给它的 736px —— 于是每个控件都被压到最小宽
        以下，说明文字被**硬裁**。用户反馈的"XX 质量后面显示不全"就是这么来的。
        这里实测一个够用的最小值，把空间还给说明文字。
        """
        metrics = QFontMetrics(self.cmb_color_space.font())
        longest = max(COLOR_SPACE_CHOICES, key=metrics.horizontalAdvance)
        # +48：下拉箭头 + 左右内边距 + 边框的余量（QSS 里给的是 6px 内边距加圆角）。
        self.cmb_color_space.setMinimumWidth(metrics.horizontalAdvance(longest) + 48)

    def _apply_theme(self, dark: bool) -> None:
        """切换浅色 / 深色，并记住选择。"""
        from PyQt6.QtWidgets import QApplication

        self._dark = dark
        # 换主题要重建环境背景，并让卡片按新主题重刷材质（阴影色只能代码给）。
        self._backdrop = None
        apply_theme(QApplication.instance(), dark, glass=self._glass)
        # 主题里的 font-family 会换字体，而底栏那几个宽度都是按字体**实测**出来的，
        # 所以换完主题必须重新校准一次，否则一换主题就重新出现文字被截断。
        self._calibrate_color_space_width()
        self._calibrate_text_label_widths()
        self.slider_quality.refresh_caption()
        self._refresh_semantic_styles()
        self._apply_action_icons()
        for card in self.findChildren(Card):
            card.refresh_material()
        self.update()
        self._apply_window_chrome()
        self._act_light.setChecked(not dark)
        self._act_dark.setChecked(dark)
        self._remember("theme", "dark" if dark else "light")

    def backdrop_image(self) -> QImage:
        """窗口的环境背景（底色 + 色斑 + 光带；有用户壁纸时以壁纸为背景层）
        ——玻璃控件拿它当“身后的风景”。

        懒构建 + 按尺寸/主题/壁纸缓存：折射每次重绘都要读它，现算会很卡。
        `self._backdrop = None` 可强制重建。

        ⚠⚠⚠ V1.2.1（2026-10-14）曾经在这里做过“实时模糊的身后桌面”（抓屏 +
          WDA_EXCLUDEFROMCAPTURE + 定时刷新），**已按用户要求整体移除**
          （“算了，还是变回以前那种背景吧，这个感觉延迟很高的样子”）。
          结论留档见文件头的注释块。
        """
        if self._backdrop is None or self._backdrop.size() != self.size():
            self._backdrop = build_backdrop(
                self.size(), self._dark, self._glass, load_wallpaper(self.size())
            )
        return self._backdrop

    def _on_add_wallpaper(self) -> None:
        """外观 → 添加壁纸：选图 → 复制进数据目录 → 重建背景。"""
        path, _ = QFileDialog.getOpenFileName(
            self, T("选择一张图片作为玻璃背景"), "", wallpaper_filter()
        )
        if not path:
            return
        if set_wallpaper(Path(path)) is None:
            QMessageBox.warning(
                self, T("壁纸"), T("这张图片读不出来，请换一张。")
            )
            return
        self._backdrop = None
        self.update()
        self._sync_wallpaper_actions()

    def _on_clear_wallpaper(self) -> None:
        """外观 → 移除壁纸（删副本，回到自带的色斑背景）。"""
        clear_wallpaper()
        self._backdrop = None
        self.update()
        self._sync_wallpaper_actions()

    def _sync_wallpaper_actions(self) -> None:
        """「移除壁纸」只在真有壁纸时可点（菜单项不允许出现“点了没反应”的状态）。"""
        has = has_wallpaper()
        self._act_clear_wallpaper.setEnabled(has)
        self._act_add_wallpaper.setText(T("更换壁纸…") if has else T("添加壁纸…"))

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        """窗口底：整块环境背景（不透明回退时就是纯色）+ 各悬浮面板的阴影。

        ⚠ 必须用 `paint_window_background`（CompositionMode_Source）：逐像素透明窗口
        重绘时 Qt 不擦底，用默认混合会让同一块区域反复叠 alpha —— 文字就会“重影”。
        ⚠ 卡片 / 悬浮栏的**阴影必须在这里画**：Qt 会把子控件的绘制裁剪到它自己的矩形，
        面板自己画的阴影只会残留在圆角缺口里（用户反馈的“左下/右下角不正常”）。
        父窗口先画 → 子控件后画，阴影自然落在面板背后。
        """
        painter = QPainter(self)
        paint_window_background(painter, self.rect(), self.backdrop_image())
        # 背景是 Source 模式画的，阴影要换回常规混合叠上去。
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)
        if self._glass:
            # 最外层的玻璃唇（顶亮底暗）：窗口底是一层平铺色，没有这一对唇边
            # 就只是"填色"；有了它才读得出"一块玻璃片"。
            paint_window_glass_edges(painter, self.rect(), dark=self._dark)
            # 纯色回退是降级模式，不画阴影（offscreen 自检会在窗口留白采样底色）。
            paint_float_shadows(self, painter)
        painter.end()

    def _enable_glass(self) -> bool:
        """在 `show()` **之前**调：开玻璃模式，并尽力给窗口上 DWM 模糊背景材质。

        ⚠ 不能放在 `__init__`：`set_app_user_model_id()` 必须早于任何窗口创建，
        而这一调会创建原生窗口（`winId()`）。`run_app` 里两者顺序是有讲究的。

        ⚠⚠ 2026-10-12 改成**玻璃模式与 DWM 解耦**。旧版是
          `if not enable_window_backdrop(self): return False` —— 一旦 DWM 没设上，
          `self._glass` 就保持 False，**整块界面退回不透明纯色**，一点液态效果都没有。
          但自绘玻璃（边缘折射 / 薄纱 / 棱线 / 浮动阴影）**根本不依赖 DWM**：
          DWM 只决定“身后那层桌面能不能看”。所以在用户机器上
          “DWM 未生效”变成了“浅色模式下液态效果不明显”这个大得多的现象。
        ✱ 现在：玻璃**一律开**；只有窗口表面分两条路（见 `widgets._window_surface_alpha`）：
            · DWM 生效 → 逐像素透明 + 窗口底留透光（模糊过的桌面参与进来）；
            · DWM 不可用 → 窗口不透明，风景全部由 `build_backdrop` 自己画。

        返回 DWM 材质是否生效（只为日志 / 自检；**不再是“能不能画玻璃”**）。
        """
        self._dwm_backdrop = bool(enable_window_backdrop(self))
        self._glass = True
        # 重新套一次主题：玻璃模式下卡片 / 控件的颜色要换成带 alpha 的玻璃层。
        self._apply_theme(dark=self._dark)
        self.update()
        return self._dwm_backdrop

    def _refresh_semantic_styles(self) -> None:
        """换主题后重刷所有"内联语义色"（QSS 覆盖不到的地方）。

        这些控件的颜色是用 setStyleSheet 直接写上的，全局 QSS 换主题
        不会覆盖它们；不主动重算的话，切到深色后还留着浅色主题的深色值
        （在深色底上几乎不可读）。这里只重刷**颜色**，不动文字内容。
        """
        if hasattr(self, "lbl_env"):
            self.lbl_env.setStyleSheet(
                TF('color: {0};', semantic_color("err" if self._env_problems else "ok"))
            )
        if hasattr(self, "lbl_model_hint"):
            self.lbl_model_hint.setStyleSheet(TF('color: {0};', semantic_color("err")))
        if hasattr(self, "lbl_key_status") and self._key_status_kind is not None:
            self._set_key_status_style(self._key_status_kind)
        if self._stage_state:
            self._set_stage_state(self.lbl_stage.text(), self._stage_state)
        log_panel = getattr(self, "log_panel", None)
        if log_panel is not None:
            log_panel.set_dark(self._dark)

    def _apply_action_icons(self) -> None:
        """把程序化图标装到关键动作按钮上（颜色随主题重画）。

        图标由 acb.ui.glyphs 用 QPainter 现画：无外部资源、无字体依赖，
        深色主题下重画成浅色 —— 与按钮文字同色，视觉上是一个整体。
        主题切换时 _apply_theme 会再调一次这里。
        """
        color = theme_text_color()
        dpr = self.devicePixelRatioF()
        icon_size = QSize(16, 16)
        targets = (
            (self.btn_start, "play"),
            (self.btn_stop, "stop"),
            (self.btn_add_files, "photo"),
            (self.btn_add_dirs, "folder"),
            (self.btn_reload_styles, "refresh"),
            (self.btn_new_connection, "plus"),
            (self.btn_add_model, "plus"),
            (self.btn_refresh_models, "refresh"),
        )
        for button, name in targets:
            # ✱ 强调色按钮上的图标要跟着**那张底**走，不是正文色：
            #   深色图标压在蓝底上对比度只有 2.4:1（用户截图里那个看不清的播放键）。
            #   ⚠⚠ 2026-10-13：强调玻璃的底已改成 `GLASS_BLUE`（#4E7CA1，中亮度）⇒
            #     图标/文字改用 `on_glass_blue_color()`（浅色深字 / 深色白字），
            #     与 QSS `#primary {{ color: ... }}` 同源；危险按钮仍用 `on_accent`。
            if button.objectName() == "primary":
                c = on_glass_blue_color()
            elif button.objectName() == "danger":
                c = on_accent_color()
            else:
                c = color
            button.setIcon(make_icon(name, c, dpr=dpr))
            button.setIconSize(icon_size)

        # 导轨里的视图工具（2026-10-17）：图标更大（22px），因为它们是**纯图标按钮**
        # （没有文字可读），16px 在 44×44 的格子里太小。
        tool_icon_size = QSize(22, 22)
        for button, name in (
            (self.btn_zoom_in, "zoom_in"),
            (self.btn_zoom_out, "zoom_out"),
            (self.btn_pan, "pan"),
        ):
            button.setIcon(make_icon(name, color, dpr=dpr))
            button.setIconSize(tool_icon_size)

        # R 页里的纯图标按钮（全屏预览开关）：图标随"是否全屏"换，颜色随主题换。
        raw_page = getattr(self, "_raw_page", None)
        if raw_page is not None and hasattr(raw_page, "apply_icons"):
            raw_page.apply_icons(color, dpr)

    def _apply_window_chrome(self) -> None:
        """把**原生标题栏**套进当前主题（UI_DESIGN.md §4.2，方案 C1：深色标题栏 + 染色）。

        ⚠ 用 `windowHandle()` 判空：`__init__` 阶段还没有原生窗口，提前调 `winId()`
        会创建句柄，从而破坏 `set_app_user_model_id()` 的任务栏身份（必须早于
        任何窗口创建）。首次应用在 `run_app` 里 `apply_mica` 之后。
        """
        if self.windowHandle() is None:
            return
        apply_window_chrome(self, self._dark)

    def _build_menu_strip(self) -> None:
        """窗口顶部：一条**悬浮**的液态玻璃菜单栏（UI_DESIGN.md §4.2，方案 C1）。

        只放菜单：应用名与版本号已经在**原生标题栏**上（`setWindowTitle`）。
        外层的 `#menuStrip` 只是“占位 + 让四周露出背景”，真正的玻璃在里面的
        `GlassBar`（圆角 + 阴影 = 悬浮感；iOS 26 的工具栏就是浮在内容之上的）。

        用 `setMenuWidget` 铺在 QMainWindow 的菜单区 —— 原生窗口框架不动，
        保住 Snap Layouts / 系统阴影 / 边框缩放 / 高对比度。菜单栏对象仍是
        `self.menuBar()` 返回的那一个（见 `menuBar()` 的说明）。
        """
        strip = QWidget()
        strip.setObjectName("menuStrip")
        # 48px：栏本身 34px + 上下留白（悬浮感就来自这圈留白）。
        strip.setFixedHeight(48)
        self._menu_strip = strip
        outer = QHBoxLayout(strip)
        # ⚠⚠ 玻璃与左侧「照片」卡片**同宽同位置**（用户 2026-10-13：先要“右侧边缘缩短到
        #   与照片卡片齐平”，再要“玻璃左缘一起对齐到卡片左边缘”）：
        #   · 左/宽都是运行时值，由 `_sync_menu_strip_width()` 按卡片实际几何设；
        #     这里的常量只是同步之前的初始值（否则首帧会看到满宽玻璃）。
        #   · 装不下菜单时（英文 / 窄窗口）退回“卡片区整行”，不裁字。
        outer.setContentsMargins(
            MENU_STRIP_LEFT_INSET, 7, MENU_STRIP_RIGHT_MIN, 7
        )
        outer.setSpacing(0)

        bar = GlassBar()
        # 菜单带玻璃的 x / 宽度靠这份引用在运行时同步（见 `_sync_menu_strip_width`）。
        self._menu_glass_bar = bar
        row = QHBoxLayout(bar)
        # 条目容器自己的呼吸位：6+6 = 12（与 `MENU_STRIP_ROW_PAD_H` 必须一致）。
        row.setContentsMargins(6, 0, 6, 0)
        row.setSpacing(0)
        self._build_menu_bar()
        # 垂直居中给 sizeHint 高度：否则菜单栏会被拉满，hover 高亮块变成一根长条。
        row.addWidget(self.menuBar(), 0, Qt.AlignmentFlag.AlignVCenter)
        row.addStretch(1)
        # ⚠ 必须显式左对齐：宽度改成固定值后，布局多出来的空间会落在玻璃右侧 ——
        #   不加对齐就看不出错，但一旦有人把 margin 改成 0，玻璃会跳中间。
        #   2026-10-18 起还加了 `AlignTop`：R 页的三块观察面板会让整条菜单带变高，
        #   不加顶对齐菜单玻璃会掉到整条的垂直中间。
        outer.addWidget(
            bar, 0,
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop,
        )

        # --- R 页的三块观察面板（用户 2026-10-18：“三个框扩大，上部与菜单栏的上部对齐”）
        # ⚠ 它们是**窗口的浮层子控件**（不参与布局），不是菜单带的布局项：
        #   菜单带只有 48px，而面板要 `RAW_PANEL_HEIGHT`(170)；放进布局会把整条撑高、
        #   把窗口最小高度顶大（实测切到 R 页窗口会长高 100+px，像“跳一下”）。
        #   ⇒ 由 `_sync_raw_panels_geometry()` 摆到右上角（顶端与菜单玻璃齐平），
        #     `raise_()` 浮在菜单带与中央区之上；R 页右栏用顶部留白给它让位。
        self._raw_panels_host = self._build_raw_panels()
        self._raw_panels_host.setParent(self)
        self._raw_panels_host.setVisible(False)   # 只在 R 页显示

        self.setMenuWidget(strip)

    def _sync_raw_panels_geometry(self) -> None:
        """把三块观察面板摆到窗口右上角：**顶端与菜单玻璃齐平**、宽度 = R 页右栏宽。

        位置来源 = R 页右栏控件的实际几何（`_raw_page._right_column`）⇒ 窗口一改、
        页面比例一变，面板宽度自动跟着右栏走，左右边缘永远与页签胶囊/参数面板对齐。
        """
        host = getattr(self, "_raw_panels_host", None)
        page = getattr(self, "_raw_page", None)
        if host is None or page is None:
            return
        central = self.centralWidget()
        if central is not None and central.layout() is not None:
            central.layout().activate()
        right_col = page._right_column
        pos = right_col.mapTo(self, QPoint(0, 0))
        host.setGeometry(pos.x(), MENU_STRIP_TOP_MARGIN,
                         right_col.width(), RAW_PANEL_HEIGHT)
        host.raise_()

    def _build_raw_panels(self) -> QWidget:
        """R 页顶部的三块观察面板（色彩矢量图 / 直方图 / 正在编辑的蒙版）。

        ⚠ 界面上**不写标题**（用户 2026-10-18：“只是让你把字写进代码注释里”）；
          用途只记在这里。三块都是无标题玻璃卡：
            · `_vectorscope_card` —— 色彩矢量图，**正方形**（边长 = `RAW_PANEL_HEIGHT`）；
            · `_histogram_card`   —— 直方图，占剩余宽度的 3/5；
            · `_mask_card`        —— 正在编辑的蒙版，占 2/5。
        ⚠ 双击任意一块 → 弹出独立小窗（`_pop_out_panel`），主界面这一格隐藏、其余两块
          自动变宽（“框消失变成独立二级界面，其他地方可以变大”）。
        """
        host = QWidget()
        host.setObjectName("rawPanelsHost")
        row = QHBoxLayout(host)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(12)

        self._vectorscope_card = Card()
        self._vectorscope_card.setFixedSize(RAW_PANEL_HEIGHT, RAW_PANEL_HEIGHT)
        self._vectorscope_card.body.setContentsMargins(10, 8, 10, 10)
        # 自绘矢量图（task-8）：只画，不算 —— 数据由 `RawPage._scopes` 提供。
        self._vectorscope = VectorScope()
        # ⚠ 不要再 addStretch：它与控件抢竖向空间，控件只拿到 sizeHint(76px)
        #   ⇒ 圆形靶被压成扁条（2026-10-18 实测）。控件自己已设 Expanding。
        self._vectorscope_card.body.addWidget(self._vectorscope, 1)
        # ⚠ "肤色 x%" 与"圈刻度"两行字**移到卡片底部**：画在圆内不论放哪个方向
        #   都会压住主色点/肤色扇形/密度（用户三次截图否决）。
        # ⚠⚠ 必须用**自绘控件**而不是 `QLabel`：
        #   现有布局断言要求三块面板里 `findChildren(QLabel)` 为空
        #   （面板标题文字当年被要求删掉，这条守着不回退）。
        self._vs_footer = _ScopeFooter()
        self._vs_footer.setObjectName("hintLabel")
        # ⚠ 卡片只有 170px 宽，默认 13px 字号会把两段文字裁掉（实测）。
        #   显式 9px + 允许换行 ⇒ 两行都能看到。
        self._vs_footer.setStyleSheet("font-size: 9px;")
        # ⚠⚠ **不能**加进 body 布局：卡片是 170×170 方卡，footer 一占高度
        #   矢量图就被压成 150×129（实测，破坏"必须是正方形"的布局断言）。
        #   ⇒ 用**覆盖层**贴在卡片底部，不参与布局。
        self._vs_footer.setParent(self._vectorscope_card)
        self._vs_footer.setAttribute(
            Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

        row.addWidget(self._vectorscope_card, 0)

        self._histogram_card = Card()
        # 自绘直方图（task-8）
        self._histogram = ScopeHistogram()
        self._histogram_card.body.addWidget(self._histogram, 1)
        self._mask_card = Card()
        for card, stretch in ((self._histogram_card, 3), (self._mask_card, 2)):
            card.setFixedHeight(RAW_PANEL_HEIGHT)
            card.body.setContentsMargins(10, 8, 10, 10)
            row.addWidget(card, stretch)
        # ⚠ 只有**蒙版**卡是空的，需要 stretch 把内容顶上去；直方图卡里放了控件，
        #   再加 stretch 就会与控件的 Expanding 抢竖向空间（实测被压成 76px 高）。
        self._mask_card.body.addStretch(1)

        for card, name in (
            (self._vectorscope_card, T("色彩矢量图")),
            (self._histogram_card, T("直方图")),
            (self._mask_card, T("蒙版")),
        ):
            card.setToolTip(TF("双击弹出独立窗口观察（{0}）", name))
            card.installEventFilter(self)
            self._panel_names[card] = name
        host.setFixedHeight(RAW_PANEL_HEIGHT)
        return host

    def _panel_of(self, obj):
        """事件过滤器用：把收到的对象映射回三块观察面板之一（没有就 None）。"""
        for card in self._panel_names:
            if obj is card:
                return card
        return None

    def eventFilter(self, obj, event):  # noqa: N802 - Qt 命名
        # ⚠ 视图工具 / Esc / 空格 统一交给 `_filter_view_tool`（见它的说明：
        #   本类有多处 eventFilter，只有最后定义的那个生效）。
        if self._filter_view_tool(obj, event):
            return True
        # 双击观察面板 → 弹出独立窗口（用户 2026-10-18）
        if event.type() == QEvent.Type.MouseButtonDblClick:
            if obj in self._panel_names:
                self._pop_out_panel(obj)
                return True
            # 双击独立小窗（或它里面那块卡）→ 面板回到主界面
            for dlg, popup_card in self._panel_dialogs.values():
                if obj is dlg or obj is popup_card:
                    dlg.close()
                    return True
        return super().eventFilter(obj, event)

    def _pop_out_panel(self, card) -> None:
        """双击面板：主界面这一格隐藏，弹出独立玻璃小窗观察；关闭小窗后复位。

        ⚠ 不搬运控件（跨窗口 reparent 容易把 Card 的宿主阴影/快照搞乱），
          而是**新建一个等尺寸的玻璃卡**放进对话框；主界面那块 `setVisible(False)`，
          其余两块按 stretch 自动变宽。
        """
        name = self._panel_names.get(card, "")
        card.setVisible(False)
        dialog = GlassDialog(self)
        dialog.setWindowTitle(name)
        box = QVBoxLayout(dialog)
        box.setContentsMargins(14, 14, 14, 14)
        popup_card = Card()
        box.addWidget(popup_card, 1)
        # 双击小窗（或里面那块卡）→ 面板回到主界面（用户 2026-10-18）
        popup_card.setToolTip(T("双击返回主界面"))
        popup_card.installEventFilter(self)
        dialog.installEventFilter(self)
        size = card.size()
        dialog.resize(max(360, size.width()), max(300, size.height()))
        self._panel_dialogs[card] = (dialog, popup_card)
        dialog.finished.connect(lambda _code, c=card: self._restore_panel(c))
        dialog.show()
        self._sync_raw_panel_inset()

    def _restore_panel(self, card) -> None:
        """独立小窗关闭 → 主界面那一格重新出现。"""
        entry = self._panel_dialogs.pop(card, None)
        if entry is not None:
            dialog, _popup = entry
            dialog.deleteLater()
        card.setVisible(True)
        self._sync_raw_panel_inset()

    def _on_raw_full_preview_changed(self, on: bool) -> None:
        """全屏预览开关联动：面板浮层跟着收起/恢复（用户 2026-10-18）。"""
        host = getattr(self, "_raw_panels_host", None)
        if host is None:
            return
        if on:
            host.setVisible(False)
        else:
            # 退出全屏预览：只有当前就在 R 页时才恢复显示
            stack = getattr(self, "_page_stack", None)
            on_raw = bool(stack is not None and stack.currentIndex() == RAIL_PAGE_RAW)
            host.setVisible(on_raw)
            if on_raw:
                self._sync_raw_panels_geometry()

    def _sync_raw_panel_inset(self) -> None:
        """按"主界面还剩几块观察面板"调整 R 页右栏的顶部留白。

        用户 2026-10-18：“在三个框都被点出来之后，下面的界面怎么没有上移？”
        ⇒ 三块**全部**弹成独立小窗时，顶部那 129px 的留白没有意义了，要归零，
          页签胶囊 + 参数面板整体上移（预览不动）；只要还剩一块在窗口里，
          留白就保持 `RAW_PANEL_INSET`（面板还占着那块高度）。

        ⚠ 判据用 `isHidden()`（**显式**隐藏 = 被弹出），不能用 `isVisible()`：
          切到「主界面」时宿主整个不可见，`isVisible()` 会把三块都算成"弹出"。
        """
        page = getattr(self, "_raw_page", None)
        if page is None:
            return
        any_in_window = any(not card.isHidden() for card in self._panel_names)
        page.set_right_inset(RAW_PANEL_INSET if any_in_window else 0)

    def _sync_photos_card_width(self) -> None:
        """照片卡片宽度 = 原本 4 : 6 里的 **4 份减去左侧控件槽让出的宽度**。

        为什么必须是"减在 4 份里"，而不是"多塞一个固定宽的槽位让 4 : 6 自己分"：
        那样让出的 64px 会按 4 : 6 **摊到两张卡片**上 —— 照片卡片右缘会跟着
        往右跑 38px、助手卡片也被压窄 38px，跟用户要的"**只把左边缘往右移**"
        完全不是一回事（右缘一动，菜单带玻璃的右缘对齐也跟着变）。
        ⇒ 这里给照片卡片一个**宽度上限**（4/10 − 48 − 16），多出来的余量全部
          落给 `stretch=6` 的助手卡片，于是助手卡片矩形**一个像素都不变**，
          照片卡片只有左缘右移 64、右缘原地不动（1280 窗口：80..509，宽 429）。

        ⚠ 下限与 `setMinimumWidth(360)` 取大：窗口被拖到最小尺寸时，
          `4 份 − 64` 会小于 360，硬设会得到 max < min 的怪状态（Qt 会静默改写
          最小值并让布局打架）。取大之后最窄窗口由布局最小值兜住。
        """
        card = getattr(self, "_photos_card", None)
        central = self.centralWidget()
        if card is None or central is None or central.layout() is None:
            return
        root = central.layout()
        margins = root.contentsMargins()
        content = central.width() - margins.left() - margins.right()
        share = (content - root.spacing()) * 4 / 10
        cap = int(round(share - (LEFT_RAIL_WIDTH + root.spacing())))
        cap = max(card.minimumWidth(), cap)
        if card.maximumWidth() != cap:
            card.setMaximumWidth(cap)

    def _sync_menu_strip_width(self) -> None:
        """菜单带玻璃：**右缘对齐照片卡片右缘、左缘固定在窗口左边距**。

        · 2026-10-13（用户）：“把菜单栏的右侧边缘缩短到与照片卡片齐平的位置” +
          “我要的是与左边卡片的边缘对齐” + “玻璃左缘一起对齐到卡片左边缘”
          ⇒ 当时的口径是**玻璃矩形 == 卡片矩形**（1280 窗口：16..509 / 宽 493）。
        · 2026-10-17（用户）：照片卡片左侧要加控件、并在同一轮选了
          “卡片左缘右移 64px / 菜单带留在原位”
          ⇒ 左缘回到 `MENU_STRIP_LEFT_INSET`（= `GRID_MARGIN`），右缘**继续**跟着
            卡片右缘走。因为让出的 64px 全部从照片卡片宽度里扣掉、右缘不动，
            **玻璃矩形与 2026-10-13 定稿时一模一样**（1280 窗口：16..509 / 宽 493）
            —— 菜单宽度账本（§7-34）一个数都不用重算。
          ⇒ 视觉上玻璃现在比卡片在左边多出 64px，那 64px 正是控件槽的位置。

        为什么必须运行时同步：卡片矩形是布局按 4 : 6 伸缩比 + 两个 `minimumWidth`
        算出来的（不是常量，窗口一改就变）⇒ 只有在布局跑完之后**量它的几何**才准。

        ⚠ 下限 = 菜单文字所需宽度（英文菜单比中文宽得多）：装不下就退回“卡片区整行”，
        宁可长得不一样也**不能把菜单裁掉**（`tools/clip_scan_safe.py` 双语门禁盯着）。
        1280 窗口（中文）实测：玻璃宽 493、菜单行可用 481、菜单自然宽 468 ⇒ 装得下。
        """
        bar = getattr(self, "_menu_glass_bar", None)
        card = getattr(self, "_photos_card", None)
        strip = getattr(self, "_menu_strip", None)
        if bar is None or card is None or strip is None:
            return
        central = self.centralWidget()
        if central is not None and central.layout() is not None:
            # 保证卡片几何是**本次尺寸**下的最终值（resize 里布局可能还没跑）。
            central.layout().activate()
        # 左缘固定（2026-10-17）：卡片左缘已经从 16 让到了 16 + 64，玻璃不跟。
        left = MENU_STRIP_LEFT_INSET
        outer = strip.layout()
        if outer is not None and outer.contentsMargins().left() != left:
            m = outer.contentsMargins()
            outer.setContentsMargins(left, m.top(), m.right(), m.bottom())
        # 与卡片右缘齐平的宽度：卡片左缘不再是 16，所以只能按**右缘**推宽度。
        # ⚠ 卡片现在住在 `_page_stack` 的页里（2026-10-17），`geometry()` 是**页内坐标**
        #   ⇒ 必须先 mapTo(central) 再和菜单带（窗口坐标）比，否则会差出 64px
        #   （页的起点 = 16 + 槽 48 + 间距 16）。
        card_right = card.geometry().right() + 1
        if central is not None:
            card_right = card.mapTo(central, card.rect().topRight()).x() + 1
        plate = card_right - left
        # 菜单在「卡片右缘」内装不下（英文菜单宽得多）⇒ **按菜单自然宽度收**，
        # 不再拉满整行（2026-10-18，用户：“英文模式下怎么菜单栏还是那么长？”）。
        # 旧行为是退到“卡片区整行 16..1264”，英文下那条玻璃几乎横贯窗口，很怪。
        # ⚠ 仍然**不裁字**：宽度下限 = 菜单 sizeHint + 12；只有窗口窄到连这个都放不下时，
        #   才退到最后一条路（可用整行），此时宁可长也不能裁。
        need = self.menuBar().sizeHint().width() + MENU_STRIP_ROW_PAD_H
        if plate < need:
            full_row = max(60, strip.width() - left - MENU_STRIP_RIGHT_MIN)
            target = min(need, full_row)
        else:
            target = plate
        if bar.width() != target:
            bar.setFixedWidth(target)

        # R 页顶部三块观察面板：位置/宽度跟着 R 页右栏走（见 `_sync_raw_panels_geometry`）。
        self._sync_raw_panels_geometry()

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        super().resizeEvent(event)
        self._sync_photos_card_width()
        self._sync_menu_strip_width()

    def moveEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        super().moveEvent(event)

    def showEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        super().showEvent(event)
        # 首个 `resizeEvent` 不一定晚于第一次布局（窗口尺寸可能是构造时给的）
        # ⇒ show 时再补一次，避免首帧看到按“旧宽度”画的玻璃 / 卡片。
        self._sync_photos_card_width()
        self._sync_menu_strip_width()
    def _set_key_status_style(self, kind: str | None) -> None:
        """密钥状态行的语义色（None = 清除内联样式，用默认正文色）。

        状态行的颜色必须经这里设置（而不是各处手写十六进制值）：
        内联 setStyleSheet 不会被全局 QSS 覆盖，色值散落各处时，换主题
        就会出现"浅色主题的深色文字留在深色背景上"。这里顺便记住最近一次
        kind，供 _refresh_semantic_styles() 在换主题时重刷。
        """
        self._key_status_kind = kind
        self.lbl_key_status.setStyleSheet(
            "" if kind is None else TF('color: {0};', semantic_color(kind))
        )

    # ========================================================================
    # 日志桥
    # ========================================================================

    def _logging_callback(self, message: str, level: int) -> None:
        """由 logging handler 在工作线程中调用。

        这里**只发信号**，不触碰控件——信号会被 Qt 排队到主线程，
        由 _on_log_bridge 在主线程序列里执行（硬约束 #9）。
        """
        self.sig_log_bridge.emit(message, int(level))

    def _on_log_bridge(self, message: str, level: int) -> None:
        """主线程槽：把日志写进界面并同步状态栏。

        状态栏只放**首行摘要**：以前把整条日志（160 字符）塞进去，
        长句在状态栏里滚动时像第二块日志区，反而没人看。
        完整内容在日志面板与日志文件里。
        """
        self.log_panel.append(message, level)
        first_line = message.strip().split("\n", 1)[0]
        if len(first_line) > 80:
            first_line = first_line[:79] + "…"
        self.statusBar().showMessage(first_line)

    # ========================================================================
    # 环境自检
    # ========================================================================

    def _check_environment(self) -> None:
        """检查 exiftool / Photoshop / keyring / 模型配置 / 风格目录。"""
        problems: list[str] = []
        badges: list[str] = []

        # --- exiftool（硬约束 #10：启动时必须检测）---
        # 只做**快速**探测（5 秒）：正常 0.1–0.2 秒就返回，窗口照常立刻出现。
        # 超时**不判死** —— 用户 2026-09-26 实测：「立即重启」之后 `-ver`
        # 连卡两次 15 秒，界面直接显示"exiftool 失效"，还把安装指引
        # 算到了用户头上。所以超时走后台重试，状态行先说"检测中"。
        self._exiftool = ExiftoolRunner(timeout=VERSION_QUICK_TIMEOUT_S)
        if self._exiftool.available:
            badges.append(TF('exiftool {0}', self._exiftool.status.version))
            log.info(T("exiftool 可用：%s"), self._exiftool.status.path)
        elif self._exiftool.status.timed_out:
            badges.append(T("exiftool（检测中…）"))
            log.warning(T("exiftool 未响应（启动探测超时），已转入后台重试。"))
            self._start_exiftool_probe()
        else:
            problems.append("exiftool")
            log.warning(T("exiftool 不可用。%s"), self._exiftool.status.install_guide())

        # --- Photoshop ---
        # probe(refresh=True)：启动时一定要重探（结果不可跨进程信任，
        # 而且用户很可能就是"装完 Photoshop 再打开程序"）。
        ps_ok, ps_message = photoshop.probe(refresh=True)
        self._ps_available = bool(ps_ok)
        if ps_ok:
            badges.append(T("Photoshop 可用"))
        else:
            problems.append("Photoshop")
            log.warning("%s\n%s", ps_message, photoshop.manual_guidance(None))

        # --- keyring ---
        if self._key_store.keyring_available:
            badges.append(T("密钥链可用"))
        else:
            problems.append(T("密钥链"))
            log.warning(self._key_store.unavailable_message())

        # --- 模型配置 ---
        try:
            self._models_config = load_models_config()
        except AcbError as exc:
            problems.append(T("模型配置"))
            log.error(str(exc))
            self._models_config = None
        else:
            self._populate_models()
            # 启动就对当前连接刷一次模型列表：覆盖"只用同一家、从不切换连接"
            # 的人（切换信号一辈子不触发）。走后台线程，不给启动关键路径加时间。
            self._startup_model_refresh()

        # --- 风格目录 ---
        ensure_seed_styles()
        self._reload_styles()

        # --- ICC 资源 ---
        # 补齐程序自己生成的 sRGB / Adobe RGB 等效 profile（随包分发的那两份在
        # assets/icc/ 里；这里负责"文件缺失或目录只读"时的自愈）。
        # 它内部不抛异常：色彩管理绝不能拦住程序启动。
        try:
            for icc_file in ensure_icc_assets():
                log.info(T("已补齐 ICC 资源：%s"), icc_file)
            # 把"哪一份 profile 最终被采用"写进日志：出片颜色不对时，
            # 第一个要看的就是这一行（而不是靠猜）。
            icc_report = describe_optional_profiles()
            if T("缺失") in icc_report:
                log.warning(T("色彩管理资源不齐全：\n%s"), icc_report)
            else:
                log.debug(T("色彩管理资源齐全：\n%s"), icc_report)
            # 输出色彩空间选了 Display P3 → 顺手把自制的等效 profile 装进 Adobe 的
            # 用户级色彩目录。**时机是有讲究的**：Photoshop 的 `convertProfile()` 只认
            # "已安装的 profile 名"，而本机系统色彩目录里通常没有 Display P3；
            # PS 只在**自己启动时**扫描色彩目录，所以必须在它被拉起之前装好
            # （本程序是自己 Dispatch Photoshop 的，正常流程下用户不用手动重启）。
            if color_space_needs_display_p3(self.cmb_color_space.currentText()):
                _installed, _why = install_display_p3_profile()
                log.info(T("Display P3：%s"), _why)
        except Exception as exc:                     # pragma: no cover - 兜底
            log.warning(T("检查 ICC 资源失败（不影响运行）：%s"), exc)

        # --- 断点状态 ---
        stats = self._job_state.stats()
        log.info(
            T("断点状态：已完成 %d 个，失败 %d 个（其中永久跳过 %d 个）。"),
            stats["done"],
            stats["failed"],
            stats["permanent_skip"],
        )

        # 状态行的构造与渲染分开：后台重试回来时要按同样规则重画一次
        # （见 _render_env_status / _on_exiftool_probed）。
        self._env_badges = badges
        self._env_problems = problems
        self._render_env_status()

        # 最后统一把"离线调试"的联动状态算一次：高级设置里的那个勾选框
        # 到这一步才存在（_build_adv_dialog 在 _build_ui 里建）。
        # 启动时它是未勾选的，所以这里主要是把风格下拉里"内置基准风格不可选"
        # 这件事确定下来，而不是靠 _reload_styles 里那次早期调用碰巧算对。
        self._refresh_ai_options_state()

    def _render_env_status(self) -> None:
        """把环境自检的徒标/问题画到状态行。

        抽出来是因为它有两个调用时机：_check_environment（自检完成）
        与 _on_exiftool_probed（后台探测回来、把"检测中…"换成真实版本号）。
        """
        text = " | ".join(self._env_badges) if self._env_badges else T("环境自检完成")
        if self._env_problems:
            text += TF('\u3000⚠ 需处理：{0}（详见日志）', '、'.join(self._env_problems))
        self.lbl_env.setText(text)
        self.lbl_env.setStyleSheet(
            TF('color: {0};', semantic_color("err" if self._env_problems else "ok"))
        )

    # --- exiftool 探测（不能在启动路径上阻塞）--------------------------------

    def _start_exiftool_probe(self, attempts: int = 2) -> None:
        """在后台线程里重探 exiftool（启动探测超时后的补救）。

        为什么用线程而不是同步重探：探测本身就可能卡住（用户实测卡满 15 秒），
        放主线程就是"界面卡死"。daemon 线程 + 信号回主线程，卡住时最多是
        这个后台线程自己不结束，界面照常能用；daemon 也保证退出时不等它。

        两次之间隔 4 秒：刚重启完那几秒机器最忙，稍等一下往往就正常了。
        只有**超时**才值得重试：找不到 / 返回值异常重试一百次也一样。
        """
        if self._exiftool_probing:
            return
        self._exiftool_probing = True

        def _work() -> None:
            runner = self._exiftool
            for index in range(max(1, attempts)):
                try:
                    runner = ExiftoolRunner(timeout=VERSION_TIMEOUT_S)
                except Exception:  # noqa: BLE001 - 后台线程里绝不能抛出去
                    log.warning(T("exiftool 后台探测异常：%s"), traceback.format_exc())
                    break
                if runner.available or not runner.status.timed_out:
                    break
                if index + 1 < attempts:
                    time.sleep(4)
            try:
                self.sig_exiftool_probed.emit(runner)
            except RuntimeError:
                pass            # 窗口已经销毁（用户关了程序）：结果没地方送了，忽略

        threading.Thread(target=_work, name="exiftool-probe", daemon=True).start()

    def _on_exiftool_probed(self, runner) -> None:
        """后台探测结果回到主线程：可用就替换 runner 并刷新状态行。"""
        self._exiftool_probing = False
        if not getattr(runner, "available", False):
            log.warning(T("exiftool 不可用。%s"), runner.status.install_guide())
            if "exiftool" not in self._env_problems:
                self._env_problems.append("exiftool")
                self._render_env_status()
            return
        self._exiftool = runner
        log.info(T("exiftool 可用：%s"), runner.status.path)
        label = TF('exiftool {0}', runner.status.version)
        pending = T("exiftool（检测中…）")
        self._env_badges = [label if item == pending else item for item in self._env_badges]
        if label not in self._env_badges:
            self._env_badges.append(label)
        self._env_problems = [item for item in self._env_problems if item != "exiftool"]
        self._render_env_status()

    def _ensure_exiftool_ready(self) -> None:
        """真正要用 exiftool 之前补一次同步探测。

        只在"上次判定是超时"时才做：那说明 exiftool 本身没问题，只是当时
        进程起不来。用户点「开始处理」时机器已经静下来了（重启刚结束那几秒
        才最容易卡），这一次几乎都能成功 —— 否则就会因为一次超时
        白丢 DNG 内嵌 XMP 与 dexthum 预览。
        """
        if self._exiftool.available or not self._exiftool.status.timed_out:
            return
        log.info(T("开始处理前重试一次 exiftool 探测（上次是超时）"))
        self._on_exiftool_probed(ExiftoolRunner(timeout=VERSION_TIMEOUT_S))

    def _refresh_photoshop_badge(self, ok: bool) -> None:
        """把状态行里的 Photoshop 徒标/问题项刷成最新结论。"""
        labels = {T("Photoshop 可用"), "Photoshop"}
        self._env_badges = [item for item in self._env_badges if item not in labels]
        self._env_problems = [item for item in self._env_problems if item not in labels]
        if ok:
            self._env_badges.append(T("Photoshop 可用"))
        else:
            self._env_problems.append("Photoshop")
        self._render_env_status()

    def _ensure_photoshop_ready(self) -> None:
        """开始任务前重新探测一次 Photoshop，并把结论变化写进日志/状态行。

        【为什么必须重探 —— 真实反馈】用户在程序**运行期间**装好了 Photoshop，
        然后在同一个会话里重跑：程序仍然报"未检测到 Photoshop COM 组件"，
        他只能得出"装了也没用"的结论。
        原因是探测结果（不可用）是在进程启动时算出来就存下的，
        而安装 Photoshop 只改注册表，程序并不知道该重算。
        探测只是一次注册表读取（微秒级、**不会启动 Photoshop**），
        所以在这里重探一次：不需要重启程序、也不需要用户知道有「重新自检」这个按钮。
        """
        try:
            ok, message = photoshop.probe(refresh=True)
        except Exception as exc:                       # pragma: no cover - 兜底
            log.warning(T("开始前重探 Photoshop 失败（不影响运行）：%s"), exc)
            return
        if ok == bool(self._ps_available):
            return
        self._ps_available = bool(ok)
        self._refresh_photoshop_badge(ok)
        if ok:
            log.info(T("Photoshop 现在可用了（开始前重探到，无需重启程序）：%s"), message)
        else:
            log.warning(T("开始前重探：Photoshop 又不可用了。\n%s"), message)

    @staticmethod
    def _connection_display(name: str, base_url: str) -> str:
        """连接在下拉里的显示文本：「名字 @ 域名」。

        为什么把域名也显示出来：出错的根源往往是"请求发到了哪"，
        而"服务商"这个名字（比如 DeepSeek）在用户把 base_url 指向中转站之后
        就已经是**假信息**了。域名不会撒谎。
        """
        host = base_url.split("//", 1)[-1].split("/", 1)[0] or base_url
        return TF('{0} @ {1}', name, host)

    def _populate_providers(self) -> None:
        """把**连接**填进「连接」下拉（保留当前选择）。

        方法名沿用旧名：偏好文件里的模型键（"deepseek::deepseek-v4-pro"）与
        整套自检都建立在"连接 id == 出厂服务商 id"这个对应关系上，不改名可以
        让已有的偏好与测试继续有效。
        """
        assert self._models_config is not None
        current = self._current_provider()
        # 还没选过时，按"上次记住的模型"推导它属于哪条连接（下次打开带出）。
        if current is None:
            remembered = str(self._prefs.get("model") or "") or None
            if remembered:
                current = self._models_config.provider_of(remembered)
        self.cmb_provider.blockSignals(True)
        self.cmb_provider.clear()
        for key, conn in self._models_config.connections.items():
            name = conn.name or T_display(PROVIDER_LABELS.get(key, conn.label)) or key
            self.cmb_provider.addItem(self._connection_display(name, conn.base_url), key)
        idx = self.cmb_provider.findData(current) if current else -1
        self.cmb_provider.setCurrentIndex(idx if idx >= 0 else 0)
        self.cmb_provider.blockSignals(False)

    def _current_provider(self) -> str | None:
        """当前「服务商」下拉选中的 provider id。"""
        if not hasattr(self, "cmb_provider"):
            return None
        data = self.cmb_provider.currentData()
        return str(data) if data else None

    def _on_provider_changed(self) -> None:
        """切换服务商：模型下拉只显示该服务商的模型，并刷新密钥状态。"""
        if self._models_config is None:
            return
        self._populate_models()
        # 官方上新了模型要能及时看到（2026-10-15 用户要求）：切到哪家，
        # 就在后台把哪家的 /models 重拉一次（带节流，见 _maybe_refresh_models）。
        # 放在 _populate_models 之后：先让界面立刻可用，网络在后台慢慢来。
        self._maybe_refresh_models(self._current_provider())

    def _populate_models(self) -> None:
        """填充模型下拉：只显示当前服务商的模型；隐藏项不出现，置顶项排前面。"""
        assert self._models_config is not None

        self._populate_providers()
        provider = self._current_provider()

        hidden = set(preferences.get_list("hidden_models"))
        pinned = preferences.get_list("pinned_models")
        entries = [
            (key, label)
            for key, label in self._models_config.choices()
            if key not in hidden
            and (provider is None or self._models_config.provider_of(key) == provider)
        ]
        by_key = dict(entries)
        # 置顶项按"用户点置顶的顺序"排前面，其余按配置文件里的顺序跟在后面。
        #
        # ⚠ 第二个条件必须是 `k not in ordered_keys`（或等价的 `k not in pinned`），
        # **不能**是 `k not in by_key`。曾经写错成后者：by_key 正是从 entries 建出来的，
        # 所以那个条件对每一项都为假 → 这个列表恒为空 →
        # **除非先置顶过某个模型，否则下拉里一个模型都不显示**。
        # 后果：用户打开程序看到空的「模型」下拉，既选不了模型也存不了密钥，
        # 而且什么都不报错 —— 因为配置里的 active 仍然生效，
        # CLI 与真机端到端测试全都正常，只有界面这一条路是坏的。
        ordered_keys = [k for k in pinned if k in by_key]
        # 再把"这个连接在配置里声明的默认模型"按**配置里的顺序**排前面。
        #
        # 为什么需要这一段：下面的兜底顺序是 choices()（**按条目名字母序**），
        # 而字母序跟"推荐用哪个"完全无关 ——
        # `qwen-vl-max` 会排在 `qwen3-vl-plus` 前面（'-' 的字符码小于 '3'），
        # 于是切到「千问」时自动选中那个更旧的模型，
        # 而配置里明明把 Qwen3-VL 系列写在前面并注明了官方依据。
        # 后果不是报错，而是用户以为什么都没发生：
        # 程序照旧能用，只是用的模型比配置推荐的旧一代。
        if provider is not None:
            conn = self._models_config.connections.get(provider)
            for model_id in (conn.default_models if conn is not None else []):
                key = TF('{0}::{1}', provider, model_id)
                if key in by_key and key not in ordered_keys:
                    ordered_keys.append(key)
        # 其余（拉取到的模型列表可能上百条）按"代次从新到旧、同代次按名字"排。
        # 不能用字母序：'-' 的码点小于 '3'，`qwen-vl-max` 会跑到 `qwen3-vl-plus`
        # 前面（静默选中旧一代），而带上版本号的名字以后只会越来越多。
        # 规则与理由见 config.model_sort_key。
        ordered_keys += sorted(
            (k for k, _ in entries if k not in ordered_keys),
            key=lambda key: model_sort_key(key.split("::", 1)[-1]),
        )

        pinned_set = set(pinned)
        # 刷新前先把当前选中项记下来（下面 clear() 之后就问不到了）。
        previous = self._current_model_key()
        self.cmb_model.blockSignals(True)
        self.cmb_model.clear()
        for key in ordered_keys:
            row = self.cmb_model.count()
            marked = key in pinned_set
            self.cmb_model.addItem(
                TF('{0}{1}', PIN_PREFIX, by_key[key]) if marked else by_key[key], key
            )
            if marked:
                # 置顶标识 = ★ 前缀 + 加粗（为何两者并用见 widgets.PIN_PREFIX 的注释）
                self.cmb_model.setItemData(
                    row, pinned_font(self.cmb_model.font()), Qt.ItemDataRole.FontRole
                )
            # 悬停提示：这一项是哪个连接、走哪个 base_url、输出/上下文上限各是多少 ——
            # 下拉里只显示模型 id，不靠 tooltip 用户分不清 deepseek-flash 和 gpt-4o 是哪家的；
            # 上限放在这里是因为它直接决定“单次能不能装下结果”与“会花多少钱”。
            spec = self._models_config.models.get(key)
            if spec is not None:
                conn_name = self._models_config.connection_name(key)
                caps = T("视觉=支持") if spec.supports_vision else T("视觉=不支持（走 caption 降级）")
                if spec.supports_json_schema:
                    fmt = "json_schema"
                elif getattr(spec, "supports_json_object", False):
                    fmt = "json_object"
                else:
                    fmt = T("无（提示词 + 本地校验）")
                self.cmb_model.setItemData(
                    row,
                    TF('{0} · {1}\nmodel id: {2}\n请求形状: {3}\n{4}；输出格式: {5}\n输出上限: {6} token；上下文: {7} token', conn_name, spec.base_url, spec.model, spec.api_style, caps, fmt, spec.max_output_tokens, spec.max_context),
                    Qt.ItemDataRole.ToolTipRole,
                )
        # 选中优先级：
        #   1) 刷新前的选中项（用户手动选过，要在刷新/置顶/删除后保留）
        #   2) 上次记住的模型（启动时就是靠这一条"带出上次的选择"）
        #   3) models.yaml 里的 active
        #   4) 第一项
        # 每一档都要 findData 判存在：模型可能被隐藏、或从配置里删掉了。
        remembered = str(self._prefs.get("model") or "") or None
        index = -1
        for candidate in (previous, remembered, self._models_config.active):
            if candidate:
                index = self.cmb_model.findData(candidate)
                if index >= 0:
                    break
        if index < 0 and provider is not None:
            # 兜底也别用"列表第一项"：那一项是字母序的偶然结果。
            # first_model_of_provider 会优先挑**支持视觉**的那个（见它的 docstring），
            # 这正是本工具所有链路的前提。
            first = self._models_config.first_model_of_provider(provider)
            if first is not None:
                index = self.cmb_model.findData(first[0])
        if index < 0:
            index = 0
        if index >= 0:
            self.cmb_model.setCurrentIndex(index)
        self.cmb_model.blockSignals(False)

        if hidden:
            log.info(
                T("已按你的设置隐藏 %d 个模型（高级设置 → 恢复出厂设置 可找回）。"),
                len(hidden),
            )
        self._on_model_changed()

    def _model_to_select_after_refresh(self, provider_key: str) -> tuple[str, object] | None:
        """拉取/保存密钥后该选中哪个模型 —— **先尊重用户已选的那个**。

        为什么不能无条件自动切换到“能看图的那个”：
        用户可能就是为了便宜、为了纯文本、为了别的特性而故意选了 V4 Pro。
        每次拉取模型都把选择改回去，用户只会觉得“我选的模型怎么老是被换掉”，
        而且很难排查。所以规则是：
          1. 当前选中的模型仍属于这条连接且在列表里 → **保留不动**；
          2. 否则（没选过 / 选中的已被删掉 / 切到别的连接）才用
             `first_model_of_provider`（它会优先挑支持视觉的那个）。
        """
        if self._models_config is None:
            return None
        current = self._current_model_key()
        if current:
            spec = self._models_config.models.get(current)
            if spec is not None and spec.provider == provider_key:
                return current, spec
        return self._models_config.first_model_of_provider(provider_key)

    def _current_model_key(self) -> str | None:
        data = self.cmb_model.currentData()
        return str(data) if data else None

    def _current_spec(self):
        if self._models_config is None:
            return None
        key = self._current_model_key()
        if key is None:
            return None
        return self._models_config.models.get(key)

    def _on_model_changed(self) -> None:
        """模型切换时刷新密钥状态（不同模型用不同的 key_env）。"""
        # 顺手记住选中的模型（下次打开自动带出）。
        # 只在配置确实加载成功时记：配置读失败时下拉是空的，
        # 此时写回空值会把手里的有效选择白白抹掉。
        if self._models_config is not None:
            self._remember("model", self._current_model_key() or "")

        spec = self._current_spec()
        if spec is None:
            # 两种"空"要分开说：配置根本没读起来 vs 读起来了但一条连接都没有模型。
            if self._models_config is not None and not self._models_config.models:
                self.lbl_key_status.setText(
                    T("还没有可用模型：在「连接」里选一条、填上密钥保存，"
                    "程序会自动拉取它能调用的模型；也可以点右边的「＋」新建连接。")
                )
            else:
                self.lbl_key_status.setText(T("未加载模型配置"))
            self._set_key_status_style("err")
            if hasattr(self, "lbl_model_hint"):
                self.lbl_model_hint.clear()
            return

        existing = self._key_store.get(spec.key_env)
        if existing:
            source = T("系统密钥链") if self._key_store.keyring_available else T("环境变量")
            dup = self._duplicate_key_hint(spec)
            self.lbl_key_status.setText(
                TF('已找到密钥 {0}（来源：{1}，账户名 {2}）。如需替换，请在输入框中填入新值后点「保存」。', mask(existing), source, spec.key_env) + dup
            )
            self._set_key_status_style("warn" if dup else "ok")
            self.edit_key.show_masked_placeholder(mask(existing))
            if dup:
                log.warning(
                    T("连接「%s」与其它连接共用了同一把密钥（账户 %s）——%s"),
                    self._models_config.connection_name(self._current_model_key() or ""),
                    spec.key_env,
                    dup.strip(),
                )
        else:
            hint = T("（点击「保存」写入系统密钥链）") if self._key_store.keyring_available else (
                T("（密钥链不可用，本次会话仅在内存中保存，重启需重输）")
            )
            self.lbl_key_status.setText(
                TF('未找到密钥（账户名 {0}）。请填写后保存。{1}', spec.key_env, hint)
            )
            self._set_key_status_style("warn")

        # 能力提示（红字）：**只留“会让结果变差、而你必须知情”的那一条**。
        #
        # 用户反馈（两轮）：不要把这个红字区当日志用。规则：
        #   · 看不到图 → 精度真的会降，与用户期望相反 → **必须红字**；
        #   · 不支持 json_schema → 只是实现细节（程序已用 json_object +
        #     本地强校验兜底，用户无需做任何事），读起来却像“你的模型有缺陷”，
        #     而这是**服务端**的能力、用户无能为力 → 只进日志。
        #     （能力详情本来就已经写在模型下拉的 tooltip 里。）
        # 实测事实（DeepSeek 官方页面）：deepseek-v4-pro 不支持图像理解，
        # deepseek-flash 支持 —— 同目录下同模不同能力，所以判断必须看**模型**，
        # 不能只看服务商（见 config.ModelOverride）。
        caps = []
        if not spec.supports_vision:
            caps.append(
                T("该模型不支持图片输入，将走 caption 降级通道（只看本地统计量，"
                "精度低于看图判断）")
            )
        # Kimi 档位提示：**每次切到 Kimi 都重新算一遍**，不记"已忽略"——
        # 用户可能今天才充值升级，那时他要看到"改回 Tier1"那个入口。
        tier_html = self._kimi_tier_hint_html(spec)
        if hasattr(self, "lbl_model_hint"):
            if caps or tier_html:
                # 用 <br> 拼富文本：只要含一个标签，QLabel 就按富文本渲染，
                # 纯文本那几段（caps）照样正常显示。
                self.lbl_model_hint.setText("<br>".join(caps + ([tier_html] if tier_html else [])))
            else:
                self.lbl_model_hint.clear()

        # 输出格式那条只写日志（排查格式问题时看日志，或悬停在模型下拉上看 tooltip）。
        if not spec.supports_json_schema:
            using = (
                T("json_object + 本地强校验")
                if getattr(spec, "supports_json_object", False)
                else T("提示词 + 本地强校验")
            )
            log.info(T("模型「%s」不支持 json_schema，将用 %s。"), spec.label, using)
        if caps:
            log.warning(T("模型「%s」：%s"), spec.label, "；".join(caps))
        if tier_html:
            log.info(
                T("Kimi 档位：当前按 %s 限速（并发 %s / 每分钟 %s 次）。"),
                "Tier0" if (spec.max_concurrency, spec.max_rpm) == KIMI_TIER_LIMITS["tier0"]
                else "Tier1",
                spec.max_concurrency if spec.max_concurrency is not None else T("不限"),
                spec.max_rpm if spec.max_rpm is not None else T("不限"),
            )

    def _kimi_tier_hint_html(self, spec) -> str:
        """Kimi 档位提示（富文本）；不是 Kimi 就返回空串。

        【为什么必须存在】官方按**累计充值额**限速：Tier0（未充值）并发 1 /
        RPM 3，Tier1（¥50）并发 15 / RPM 100。而官方**没有**任何查询档位的
        接口（实测：/v1/users/me/balance 只回三个余额字段；对话响应里也没有
        ratelimit 头），程序不可能替你判断。于是：
          · 出厂默认写 Tier1 —— 否则充过钱的用户白等（实测 Tier0 下 4 并发
            18 张只成 1 张，其余全是 429）；
          · 未充值的用户点一下即切 Tier0，不必先自己撞几次 429 才知道。

        【为什么每次切到 Kimi 都要重新显示】用户可能今天才充值升级，
        那时他要看到“改回 Tier1”那个入口 —— 所以这里**不记**任何
        “已忽略”状态，完全由当前生效的限速值决定显示哪一种。

        【为什么不直接读账户】因为读不到（见上）。只认两个值：恰好等于
        Tier0 的额度 → 认为他选了 Tier0；其余一律按 Tier1 提示。
        """
        if not self._is_kimi_spec(spec):
            return ""
        t0 = KIMI_TIER_LIMITS["tier0"]
        t1 = KIMI_TIER_LIMITS["tier1"]
        if (spec.max_concurrency, spec.max_rpm) == t0:
            return (
                TF('当前按 Kimi <b>Tier0</b> 限速（并发 {0} / 每分钟 {1} 次）。若你已充值升级（Tier1 起：并发 {2} / 每分钟 {3} 次），<a href="kimi-tier1">点此改回 Tier1</a>。', t0[0], t0[1], t1[0], t1[1])
            )
        return (
            TF('注意：Kimi 按「累计充值额」分档 —— 未充值的账户（Tier0）只允许 <b>并发 {0} / 每分钟 {1} 次</b>，而当前按 Tier1（并发 {2} / 每分钟 {3} 次）跑，会反复 429。请注意，若权益为 Tier0，<a href="kimi-tier0">请点击此处切换为 Tier0</a>。', t0[0], t0[1], t1[0], t1[1])
        )

    @staticmethod
    def _is_kimi_spec(spec) -> bool:
        """这个模型是不是走 Kimi（自建连接指向 api.moonshot.cn 也算）。"""
        if getattr(spec, "provider", "") == KIMI_PROVIDER_ID:
            return True
        base = str(getattr(spec, "base_url", "") or "").lower()
        return "moonshot" in base or "kimi.com" in base

    def _on_model_hint_link(self, href: str) -> None:
        """红字里的链接被点击（目前只有 Kimi 档位那两个）。"""
        if href not in ("kimi-tier0", "kimi-tier1"):
            log.info(T("忽略了未知的提示链接：%s"), href)
            return
        spec = self._current_spec()
        if spec is None or self._models_config is None:
            return
        tier = "tier0" if href == "kimi-tier0" else "tier1"
        concurrency, rpm = KIMI_TIER_LIMITS[tier]
        conn_id = self._current_provider() or spec.provider
        try:
            path = set_endpoint_limits(
                self._models_config.providers,
                conn_id,
                concurrency=concurrency,
                rpm=rpm,
            )
            # 同时作废上次从 429 学到的限流值：否则"配置与记忆取更严"会把刚选的
            # Tier1 又压回 1 个并发 —— 用户看到的就是"点了没用"。
            # 他若选错了（账户其实仍是 Tier0），下一个 429 会重新学回来（自愈）。
            forgotten = forget_endpoint_limit(
                spec.base_url, reason=TF('用户在界面上选择了 {0}', tier.upper())
            )
        except AcbError as exc:
            log.error(T("写入 Kimi 限速失败：%s"), exc)
            self.lbl_model_hint.setText(TF('写入限速失败：{0}', exc))
            return
        # 配置变了必须**重新加载**：内存里的 spec 还是旧值，不重载界面会显示
        # 跟文件不一致的状态（点一下没反应，用户会以为点错了）。
        self._models_config = load_models_config()
        self._populate_models()
        log.info(
            T("Kimi 限速已改为 %s（并发 %d / 每分钟 %d 次），写入 %s。"),
            tier.upper(),
            concurrency,
            rpm,
            path,
        )
        self.lbl_key_status.setText(
            TF('已把限速改为 Kimi {0}（并发 {1} / 每分钟 {2} 次），写入连接配置（下次启动仍然有效）', tier.upper(), concurrency, rpm)
            + (T("；上次学到的限流值已作废，立即按新档位跑。") if forgotten else "。")
        )
        self._set_key_status_style("ok")

    def _duplicate_key_hint(self, spec) -> str:
        """两条连接共用**同一把**密钥时，返回一句提醒（否则返回空串）。

        【为什么要有这个提醒 —— 用户的真实困惑】
        用户提问："为什么连接切换 openai 和 deepseek，用的是同一个 key？"
        实测答案：**不是程序复用了一把 key**，而是那两个账户槽里存的本来就是同一个值
        （`DEEPSEEK_API_KEY` 与 `OPENAI_API_KEY` 逐字符相同，掩码都是 sk-****a8de）。
        密钥是按连接的 key_env 各存各的，"看起来一样"只是因为数据一样。

        但这件事**必须让程序自己说出来**：
          - 两条连接共用一把密钥 → 一起失效、一起计费、计费归属也看不出来；
          - 不说的话，用户只能从掩码猜，很容易误判成程序 bug（这次就是）。

        代价：每条连接的 key_env 都要读一次密钥链（实测本机 12 条共 **1.3 ms**，
        只在切换模型/连接时执行，可以接受）。
        """
        if self._models_config is None or not spec.key_env:
            return ""
        current = self._key_store.get(spec.key_env)
        if not current:
            return ""       # 当前连接根本没密钥，谈不上"共用"
        same: list[str] = []
        for cid, conn in self._models_config.connections.items():
            if conn.key_env == spec.key_env:
                continue
            if self._key_store.get(conn.key_env) == current:
                same.append(conn.name or cid)
        if not same:
            return ""
        names = "、".join(TF('「{0}」', n) for n in same)
        return (
            TF('\u3000⚠ 与连接{0}用的是同一把密钥（同一个账户的额度与限流）；要给另一家单独的密钥，请用「＋」新建一条连接再填。', names)
        )

    # ------------------------------------------------------------------
    # 离线调试（原来的「离线模拟」+「演练模式」合并）
    # ------------------------------------------------------------------

    def _offline_debug_on(self) -> bool:
        """当前是否处于「离线调试」。

        防御性地写 hasattr：这个开关住在高级设置对话框里，
        而 _reload_styles 在启动早期就会被调用一次（那时控件可能还没建）。
        """
        chk = getattr(self, "chk_offline", None)
        return bool(chk is not None and chk.isChecked())

    def _refresh_ai_options_state(self) -> None:
        """离线调试时把「连接 / 模型 / 密钥」整组停用（单一真值来源）。

        【为什么必须停用，而不是留着让它被忽略】
        离线调试不联网、不需要密钥，这三组控件对结果**没有任何影响**。
        留着可点的控件会让人以为"选的模型/填的密钥会起作用" ——
        本项目在"看起来能用但其实被忽略"这件事上已经吃过亏
        （见 _refresh_output_options_state 里"置灰 ≠ 丢弃值"的注释）。
        这里的语义是明确的：置灰 = 不参与，且不会去读写任何密钥。

        顺带刷新风格下拉：内置基准风格只在离线调试下可选（见 _reload_styles）。
        """
        offline = self._offline_debug_on()
        widgets = (
            getattr(self, "cmb_provider", None),
            getattr(self, "btn_new_connection", None),
            getattr(self, "cmb_model", None),
            getattr(self, "btn_add_model", None),
            getattr(self, "edit_key", None),
            getattr(self, "btn_show_key", None),
            getattr(self, "btn_save_key", None),
            getattr(self, "btn_delete_key", None),
            getattr(self, "lbl_conn_caption", None),
            getattr(self, "lbl_model_caption", None),
            getattr(self, "lbl_key_caption", None),
        )
        for widget in widgets:
            if widget is not None:
                widget.setEnabled(not offline)

        if offline:
            # 状态行留给"解释"：整片变灰时用户需要一句为什么。
            if hasattr(self, "lbl_model_hint"):
                self.lbl_model_hint.clear()
            if hasattr(self, "lbl_key_status"):
                self.lbl_key_status.setText(
                    TF('离线调试中：连接 / 模型 / 密钥已停用（不需要它们）；只跑前 {0} 张，XMP 为假数据。', DRY_RUN_LIMIT)
                )
                self._set_key_status_style("warn")
        elif hasattr(self, "lbl_key_status"):
            self._on_model_changed()      # 回到真实的密钥/能力显示
            if hasattr(self, "lbl_key_status"):
                self._set_key_status_style(None)   # 让 _on_model_changed 的颜色生效
        # 风格下拉的可选性随之变化（内置基准风格只在离线调试下可选）。
        if hasattr(self, "cmb_style"):
            self._reload_styles()

    def _is_debug_only_style(self, name: str) -> bool:
        """这个风格是不是「内置基准风格」（只该在离线调试里选）。

        ⚠ 判定**按名字**（DEBUG_ONLY_STYLE_NAMES），不能按"是不是种子文件"：
        种子文件有两个，用途完全不同 ——
          · default_neutral 是中性回退，日常应该选「（不选，使用内置默认策略）」，
            所以只在离线调试下可选（避免被误当成训练成果）；
          · 「AI自主决策」是**给日常用的功能**（用户明确要求），任何模式下都要能选。
        早期写的是 is_seed_style(...)，一旦加入第二个内置风格就会把它一起灰掉。
        """
        return str(name or "").strip() in DEBUG_ONLY_STYLE_NAMES

    def _on_save_key(self) -> None:
        """保存密钥（硬约束 #3：绝不写入配置文件或代码）。

        用户填了自己的 API key 后，程序先**尽力识别它属于哪个服务商**
        （见 config.detect_provider_from_key），识别出来就把密钥存到该服务商的
        账户名下，并把「模型」下拉自动切到该服务商 —— 于是 DeepSeek 的
        V4 Pro / V4.1 Flash 会在保存密钥后直接出现在选项里（用户要求）。
        识别不出来时回退到"当前选中模型所在的服务商"。
        """
        spec = self._current_spec()
        # 规范化：把粘贴带入的引号/空白/Bearer 前缀清掉；
        # 全角字符与中间空格这种"一定是拷错了"的形状直接拦住。
        # 实测教训：夹杂一个全角字符时服务端只回 401，用户会去查余额与权限，
        # 而问题其实在自己复制的那串字符里。
        secret, cleanup_notes = normalize_api_key(self.edit_key.text())
        problem = key_problem(secret)
        if problem:
            QMessageBox.warning(self, T("密钥看起来不对"), problem)
            return
        if cleanup_notes:
            log.info(T("保存密钥前清理了粘贴杂质：%s"), "、".join(cleanup_notes))
        if not secret:
            QMessageBox.information(self, T("未输入"), T("输入框为空，未做任何改动。"))
            return
        if self._models_config is None:
            QMessageBox.warning(self, T("无法保存"), T("尚未加载模型配置，请先检查 config/models.yaml。"))
            return

        detected = detect_provider_from_key(secret)
        # 识别结果必须存在于「服务商」目录里才采纳；否则（比如 sk-ant- 对应
        # 的 Anthropic 没在目录里）回退到显式选择 —— 否则会弹"没有该服务商的
        # 模型"的模态框把界面卡死。
        if detected is not None and self._models_config is not None \
                and detected not in self._models_config.connections:
            detected = None
        # 识别结果（形态确定，如 AIza / sk-ant- / sk-ws / <id>.<secret>）优先，
        # 否则用「服务商」下拉里的显式选择；两者都没有才报错。
        provider = detected or self._current_provider()
        if provider is None and spec is not None and spec.provider:
            provider = spec.provider
        if provider is None:
            QMessageBox.warning(
                self,
                T("未选择服务商"),
                T("无法判断这个密钥属于哪家服务商。\n"
                "请在「服务商」下拉里选择一家，再保存。"),
            )
            return

        # 若识别出的服务商和当前选择不同，把「服务商」下拉切过去
        # （触发 _on_provider_changed → 模型列表重建为该服务商的模型）。
        if provider != self._current_provider():
            idx = self.cmb_provider.findData(provider)
            if idx >= 0:
                self.cmb_provider.setCurrentIndex(idx)

        # 保存密钥后要选中哪个模型：
        # 已经选过这条连接里的模型 → 保留用户的选择；
        # 没选过 / 选的是别家的 → 用 first_model_of_provider（优先支持视觉的）。
        target = self._model_to_select_after_refresh(provider)
        if target is None:
            QMessageBox.warning(
                self,
                T("没有该服务商的模型"),
                TF('模型配置里没有服务商「{0}」的模型。', T(PROVIDER_LABELS.get(provider, provider))),
            )
            return

        target_key, target_spec = target
        try:
            persisted = self._key_store.set(target_spec.key_env, secret)
        except ValueError as exc:
            QMessageBox.warning(self, T("密钥无法保存"), str(exc))
            return
        # 说清"到底存在哪"：只在内存时绝不能说成"已保存" ——
        # 否则用户重启后密钥不见了，而程序从没提醒过（真实缺陷）。
        if persisted:
            log.info(T("密钥已保存到系统密钥链（%s = %s）。"), target_spec.key_env, mask(secret))
            cleanup_note = TF('（{0}）', '、'.join(cleanup_notes)) if cleanup_notes else ""
            saved_line = (
                TF('密钥已保存到系统密钥链（账户名 {0}，{1}）{2}。', target_spec.key_env, mask(secret), cleanup_note)
            )
            saved_kind = "ok"
        else:
            log.warning(
                T("密钥未能写入系统密钥链，仅在本次会话内存中保存（%s = %s）。"),
                target_spec.key_env,
                mask(secret),
            )
            saved_line = (
                TF('⚠ 密钥链不可用（或写入失败），密钥只在**本次会话**有效（账户名 {0}，{1}），关闭程序后需重输。', target_spec.key_env, mask(secret))
            )
            saved_kind = "warn"

        # 自动切到该服务商的第一个模型，让"识别 → 切换可用模型"生效。
        if self._current_model_key() != target_key:
            index = self.cmb_model.findData(target_key)
            if index >= 0:
                self.cmb_model.setCurrentIndex(index)

        self.edit_key.clear()
        self._on_model_changed()

        conn = self._models_config.connections.get(provider)
        name = (conn.name or T_display(PROVIDER_LABELS.get(provider, provider))) if conn else provider
        host = target_spec.base_url.split("//", 1)[-1].split("/", 1)[0]
        if detected:
            self.lbl_key_status.setText(
                TF('已自动识别为「{0}」，{1}正在从 {2} 拉取可调用的模型……', name, saved_line, host)
            )
        else:
            self.lbl_key_status.setText(
                TF('连接「{0}」：{1}正在从 {2} 拉取可调用的模型……', name, saved_line, host)
            )
        self._set_key_status_style(saved_kind)
        log.info(T("连接「%s」密钥已保存，模型切换到「%s」。"), name, target_spec.label)

        # 拉取该服务商真实可调用的模型列表（后台线程，不冻结界面）。
        self._start_model_discovery(provider, secret)


    # ------------------------------------------------------------------
    # 密钥的删除管理（用户要求：删除需要二次确认）
    # ------------------------------------------------------------------

    def _key_sources_text(self, account: str) -> str:
        """把"这把密钥现在从哪来"翻成人话（界面提示用）。"""
        found = self._key_store.sources(account)
        parts = []
        if found.get("memory"):
            parts.append(T("本次会话内存"))
        if found.get("keyring"):
            parts.append(T("系统密钥链（凭据管理器）"))
        if found.get("env"):
            parts.append(TF('环境变量 {0}', account))
        return " + ".join(parts) if parts else T("（没有找到）")

    def _delete_key_confirm_summary(self, name: str, account: str, secret: str) -> str:
        """确认框**正文**（要点）。完整说明在「显示详情」里 —— 见 _confirm_delete_key。"""
        found = self._key_store.sources(account)
        text = (
            TF('要删除连接「{0}」的密钥吗？', name)
            + "\n"
            + TF('账户名：{0}（当前值 {1}；来源：{2}）', account, mask(secret), self._key_sources_text(account))
            + "\n"
            + T("删除后：密钥链条目被移除、无法撤销；照片、风格与其它设置不受影响。")
        )
        if found.get("env"):
            text += "\n" + TF('⚠ 同名环境变量 {0} 仍在提供密钥，删除后程序仍会读它（详见「显示详情」）。', account)
        return text

    def _delete_key_confirm_text(self, name: str, account: str, secret: str) -> str:
        """确认框的**完整说明**（折叠详情）。自检仍用它断言"该说的都说了"。"""
        found = self._key_store.sources(account)
        lines = [
            TF('要删除连接「{0}」的密钥吗？', name),
            "",
            TF('账户名：{0}', account),
            TF('当前值：{0}', mask(secret)),
            TF('来源：{0}', self._key_sources_text(account)),
            "",
            T("删除后："),
            T("  · 程序立刻不再使用它（本次会话的内存副本也会一起清掉）；"),
            T("  · 系统密钥链（凭据管理器）里的条目会被移除，**无法撤销**"
            "（要恢复只能重新粘贴一次密钥）；"),
            T("  · 你的照片、训练好的风格、模型与其它设置都不受影响。"),
        ]
        if found.get("env"):
            lines += [
                "",
                TF('⚠ 注意：检测到同名环境变量 {0} 也在提供密钥。环境变量是你在系统里设的，程序无权修改 —— 删除之后程序仍会读到它。要彻底停用，请在系统环境变量里删掉那一条。', account),
            ]
        return "\n".join(lines)

    def delete_key_for(self, connection_id: str) -> tuple[bool, str]:
        """删除某条连接的密钥，返回 (是否真的删了东西, 给用户看的说明)。

        **业务逻辑单独成方法**：自检直接调它，不经过模态确认框
        （QMessageBox 在 offscreen 下会真的阻塞并挂死自检，本项目已经栽过一次）。
        调用方负责"确认"这一步（见 _confirm_and_delete_key）。
        """
        if self._models_config is None:
            return False, T("尚未加载模型配置，无法删除密钥。")
        conn = self._models_config.connections.get(connection_id)
        if conn is None:
            return False, TF('没有找到连接「{0}」。', connection_id)
        account = conn.key_env
        name = conn.name or PROVIDER_LABELS.get(connection_id, connection_id)

        before = self._key_store.sources(account)
        if not any(before.values()):
            return False, TF('连接「{0}」（账户 {1}）目前没有已保存的密钥，无需删除。', name, account)

        self._key_store.delete(account)
        after = self._key_store.sources(account)
        if any(after.values()):
            # 只剩环境变量这一种可能（memory/keyring 都清掉了）。
            env_left = T("环境变量") if after.get("env") else T("未知来源")
            log.warning(T("账户 %s 的密钥已删除，但仍由%s提供。"), account, env_left)
            return True, (
                TF('已删除连接「{0}」在密钥链与本会话内存里的密钥（账户 {1}）；但**同名的环境变量 {2} 仍在提供密钥**，程序会继续用它 —— 要彻底停用请在系统环境变量里删除该变量，然后重启程序。', name, account, account)
            )
        log.info(T("连接「%s」的密钥已删除（账户 %s）。"), name, account)
        return True, (
            TF('已删除连接「{0}」的密钥（账户 {1}）。要再次使用请重新粘贴密钥并保存。', name, account)
        )

    def _confirm_and_delete_key(self, connection_id: str) -> None:
        """确认 → 删除 → 刷新界面（两个入口共用这一段）。"""
        if self._models_config is None:
            QMessageBox.warning(self, T("无法删除"), T("尚未加载模型配置。"))
            return
        conn = self._models_config.connections.get(connection_id)
        if conn is None:
            QMessageBox.warning(self, T("无法删除"), TF('没有找到连接「{0}」。', connection_id))
            return
        account = conn.key_env
        name = conn.name or PROVIDER_LABELS.get(connection_id, connection_id)
        secret = self._key_store.get(account)
        if not secret:
            QMessageBox.information(
                self,
                T("没有可删除的密钥"),
                TF('连接「{0}」（账户 {1}）目前没有已保存的密钥。', name, account),
            )
            return

        if not self._confirm_delete_key(
            self._delete_key_confirm_summary(name, account, secret),
            self._delete_key_confirm_text(name, account, secret),
        ):
            self.lbl_key_status.setText(T("已取消：没有删除任何密钥。"))
            self._set_key_status_style("warn")
            return

        ok, message = self.delete_key_for(connection_id)
        self._on_model_changed()          # 先按真实状态刷新（含 placeholder）
        if not ok:
            self.lbl_key_status.setText(message)
            self._set_key_status_style("warn")
            return
        if self._key_store.get(account):
            # 还有来源（环境变量）→ 输入框的"已保存密钥"占位仍然成立，不能清掉。
            self._set_key_status_style("warn")
        else:
            self.edit_key.clear_masked_placeholder()
            self._set_key_status_style("ok")
        self.lbl_key_status.setText(message)

    def _confirm_delete_key(self, text: str, detail: str = "") -> bool:
        """删除前的二次确认（默认按钮是「否」）。

        默认按钮必须是"否"：这两个按钮上回车/空格就生效，
        而删除密钥不可撤销 —— 手快的人会连按两次回车把密钥删掉。
        完整说明（来源清单、逐条后果、环境变量警告）放「显示详情」折叠区，
        正文只留要点 —— QMessageBox 正文过长会把对话框撑得又宽又乱。
        """
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle(T("确认删除密钥"))
        box.setText(text)
        if detail:
            box.setDetailedText(detail)
        box.setStandardButtons(
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
        )
        box.setDefaultButton(QMessageBox.StandardButton.No)
        return box.exec() == int(QMessageBox.StandardButton.Yes)

    def _on_delete_key(self) -> None:
        """「删除」按钮：删除**当前连接**的密钥。"""
        provider = self._current_provider()
        if provider is None:
            QMessageBox.information(
                self, T("未选择连接"), T("请先在「连接」下拉里选一条，再删除它的密钥。")
            )
            return
        self._confirm_and_delete_key(provider)

    def _on_manage_keys(self) -> None:
        """「安全」菜单：列出**所有已保存密钥**的连接，选一条删除。

        为什么要这个入口：12 条出厂连接各有独立密钥槽，
        "逐个切连接再点删除"既慢又容易删错账户。
        """
        from PyQt6.QtWidgets import QInputDialog

        if self._models_config is None:
            QMessageBox.warning(self, T("无法删除"), T("尚未加载模型配置。"))
            return
        rows: list[tuple[str, str]] = []
        for cid, conn in self._models_config.connections.items():
            if any(self._key_store.sources(conn.key_env).values()):
                host = conn.base_url.split("//", 1)[-1].split("/", 1)[0]
                rows.append((TF('{0} @ {1}（账户 {2}）', conn.name or cid, host, conn.key_env), cid))
        if not rows:
            QMessageBox.information(
                self, T("没有已保存的密钥"), T("当前没有任何连接保存了密钥，无需删除。")
            )
            return
        labels = [label for label, _ in rows]
        chosen, accepted = QInputDialog.getItem(
            self,
            T("删除已保存的密钥"),
            T("选择要删除密钥的连接（每一把都会先弹确认框）："),
            labels,
            0,
            False,
        )
        if not accepted or not chosen:
            return
        self._confirm_and_delete_key(rows[labels.index(str(chosen))][1])

    # ------------------------------------------------------------------
    # 连接（端点 + 密钥 + 备注名）
    # ------------------------------------------------------------------

    def _on_new_connection(self) -> None:
        """「＋」：弹对话框收集输入，再交给 _create_connection 落地。"""
        if self._models_config is None:
            QMessageBox.warning(
                self, T("无法新建"), T("尚未加载模型配置，请先检查 config/models.yaml。")
            )
            return
        dialog = ConnectionDialog(self._models_config.providers, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        self._create_connection(**dialog.values())

    def _create_connection(
        self,
        name: str,
        base_url: str,
        api_key: str = "",
        preset: str = "",
    ) -> str | None:
        """把一条新连接落地：写 connections.yaml → 存密钥 → 刷新下拉 → 拉模型。

        返回新连接的 id（失败返回 None）。**对话框之外没有别的入口**，
        所以自检可以绕过模态框直接调它（`QDialog.exec()` 在 offscreen 下会挂死）。
        """
        if self._models_config is None:
            return None
        presets = self._models_config.providers
        name = (name or "").strip()
        base_url = (base_url or "").strip()
        if not name or not base_url:
            QMessageBox.warning(self, T("信息不全"), T("连接名与 base_url 都必须填写。"))
            return None
        if name in self._models_config.connections:
            QMessageBox.warning(
                self,
                T("名字重复"),
                TF('已经有叫「{0}」的连接了。换一个名字 ——\n同名会覆盖掉原来那条连接的设置。', name),
            )
            return None

        template = presets.get(preset) if preset else None
        try:
            conn = ConnectionSpec(
                name=name,
                # 预设只提供"能力参数与兜底模型"：base_url 以用户填的为准（它就是事实来源）。
                label=template.label if template else name,
                base_url=base_url,
                endpoint_path=template.endpoint_path if template else "/chat/completions",
                models_endpoint=template.models_endpoint if template else "/models",
                api_style=template.api_style if template else "openai",
                key_env=connection_key_env(name),
                supports_vision=template.supports_vision if template else True,
                # 中转站/网关能力未知 → 保守取 False，走"提示词 + 本地强校验"降级通道。
                # 比反过来（谎称支持、结果服务端不认）安全得多。
                supports_json_schema=template.supports_json_schema if template else False,
                max_context=template.max_context if template else 128_000,
                max_output_tokens=template.max_output_tokens if template else 4096,
                temperature_output=template.temperature_output if template else 0.6,
                temperature_train=template.temperature_train if template else 0.2,
                image_max_bytes=template.image_max_bytes if template else 1_500_000,
                request_timeout_s=template.request_timeout_s if template else 60,
                default_models=list(template.default_models) if template else [],
                preset=preset,
            )
        except AcbError as exc:
            QMessageBox.warning(self, T("无法新建连接"), str(exc))
            return None
        except Exception as exc:  # pydantic ValidationError 等
            QMessageBox.warning(self, T("无法新建连接"), TF('{0}: {1}', type(exc).__name__, exc))
            return None

        try:
            conn_id = upsert_connection(presets, conn)
        except AcbError as exc:
            QMessageBox.warning(self, T("无法写入连接文件"), str(exc))
            return None

        if api_key:
            # 与「保存密钥」同一条规范化 + 拦截规则：能存进去的，必须是能用的。
            normalized, cleanup_notes = normalize_api_key(api_key)
            problem = key_problem(normalized)
            if problem:
                QMessageBox.warning(self, T("密钥无法保存"), problem)
                # 不要拿着一把明显不对的密钥去拉模型列表：
                # 那只会多一条 401 噪音，把真正的问题（复制错了）盖过去。
                api_key = ""
            else:
                if cleanup_notes:
                    log.info(T("新建连接时清理了粘贴杂质：%s"), "、".join(cleanup_notes))
                api_key = normalized
                try:
                    saved = self._key_store.set(conn.key_env, api_key)
                except ValueError as exc:
                    saved = False
                    QMessageBox.warning(self, T("密钥无法保存"), str(exc))
                log.info(
                    T("连接「%s」密钥已保存到 %s（账户名 %s）%s"),
                    name,
                    T("系统密钥链") if saved else T("本次会话内存"),
                    conn.key_env,
                    mask(api_key),
                )

        # 重载配置 → 下拉里出现新连接 → 选中它 → 选它的第一个模型
        self._models_config = load_models_config()
        self._populate_models()
        idx = self.cmb_provider.findData(conn_id)
        if idx >= 0:
            self.cmb_provider.setCurrentIndex(idx)      # 触发 _on_provider_changed
        first = self._model_to_select_after_refresh(conn_id)
        if first is not None:
            index = self.cmb_model.findData(first[0])
            if index >= 0:
                self.cmb_model.setCurrentIndex(index)

        host = base_url.split("//", 1)[-1].split("/", 1)[0]
        if api_key:
            self.lbl_key_status.setText(
                TF('已新建连接「{0}」（{1}，账户名 {2}）。正在拉取它能调用的模型……', name, host, conn.key_env)
            )
            self._start_model_discovery(conn_id, api_key)
        else:
            self.lbl_key_status.setText(
                TF('已新建连接「{0}」（{1}）。填上密钥保存后即可拉取模型列表。', name, host)
            )
        self._set_key_status_style("ok")
        log.info(T("已新建连接「%s」→ %s（账户名 %s）"), name, base_url, conn.key_env)
        return conn_id

    def _on_delete_connection(self, conn_id: str | None = None) -> None:
        """删除一条连接（密钥保留，见 config.delete_connection 的说明）。"""
        if self._models_config is None:
            return
        cid = conn_id or self._current_provider()
        conn = self._models_config.connections.get(str(cid)) if cid else None
        if conn is None:
            QMessageBox.information(self, T("未选择连接"), T("请先在下拉里选一条连接。"))
            return
        if len(self._models_config.connections) <= 1:
            # 兜底：删光了界面就没有任何模型可选，等于把自己锁在门外。
            QMessageBox.information(
                self,
                T("至少保留一条连接"),
                T("这是最后一条连接了。想换端点的话，直接新建一条新的即可。"),
            )
            return
        host = conn.base_url.split("//", 1)[-1].split("/", 1)[0]
        answer = QMessageBox.question(
            self,
            T("确认删除连接"),
            TF('删除连接「{0}」（{1}）？\n只删这一条；密钥与其它连接不受影响。\n回到出厂列表：高级设置 → 恢复出厂设置。', conn.name or cid, host),
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            delete_connection(self._models_config.providers, str(cid))
        except AcbError as exc:
            QMessageBox.warning(self, T("删除失败"), str(exc))
            return
        self._models_config = load_models_config()
        self._populate_models()
        self.lbl_key_status.setText(TF('已删除连接「{0}」。', conn.name or cid))
        self._set_key_status_style("warn")

    # --- 恢复出厂设置 -------------------------------------------------------

    #: 偏好键 → 人话（弹框里逐条列给用户看，不能说内部键名）。
    _PREFERENCE_LABELS: dict[str, str] = {
        "export_suffix": T("输出文件名尾缀"),
        "export_format": T("输出格式（JPG / PNG）"),
        "theme": T("界面主题（浅色 / 深色）"),
        "color_space": T("输出色彩空间"),
        "quality": T("输出质量"),
        "style": T("上次选用的风格"),
        "model": T("上次选用的连接 / 模型"),
        "pinned_models": T("置顶的模型"),
        "hidden_models": T("被移除（隐藏）的模型"),
        "pinned_styles": T("置顶的风格"),
    }

    def _changed_preferences(self) -> list[str]:
        """列出"当前值 != 出厂默认"的偏好项（中文名，供弹框逐条展示）。"""
        current = preferences.load_preferences()
        changed: list[str] = []
        for key, default in preferences.DEFAULTS.items():
            if current.get(key, default) != default:
                changed.append(self._PREFERENCE_LABELS.get(key, key))
        return changed

    def _restore_hidden_models(self) -> int:
        """把之前被移除（隐藏）的模型全部放回下拉。返回放回的数量。

        纯逻辑、不弹框（弹框版本只由「恢复出厂设置」这一条路走）——
        这样它既能在恢复出厂设置里复用，也能被自检直接调用。
        """
        hidden = preferences.get_list("hidden_models")
        if not hidden:
            return 0
        preferences.set_list("hidden_models", [])
        self._populate_models()
        log.info(T("已恢复 %d 个被隐藏的模型。"), len(hidden))
        return len(hidden)

    def _factory_key_accounts(self) -> list[str]:
        """恢复出厂设置要清空密钥的账户名（连接 + 预设，去重保序）。

        ⚠ 必须在**删连接文件之前**调用：自建连接的账户名是 `conn:<备注名>`，
        只存在于连接文件里 —— 文件一删，这些账户名就再也枚举不出来了，
        密钥会永久留在凭据管理器里（用户以为"恢复出厂设置"已经把它清掉了）。
        """
        accounts: list[str] = []
        if self._models_config is None:
            return accounts
        candidates = list(self._models_config.connections.values()) + list(
            self._models_config.providers.values()
        )
        for conn in candidates:
            env = str(getattr(conn, "key_env", "") or "")
            if env and env not in accounts:
                accounts.append(env)
        return accounts

    def _factory_reset_plan(self) -> dict[str, object]:
        """收集"恢复出厂设置会重置什么"的事实。

        单独成方法有两个用处：① 弹框文案与真正执行读**同一份事实**，
        不会出现"文案说会删、实际没删"；② 全为空时可以明确说"已经全是出厂设置"，
        而不是让用户连点两次确认才发现什么都没发生。
        """
        accounts = self._factory_key_accounts()
        saved = [
            account
            for account in accounts
            if self._key_store.sources(account)["memory"]
            or self._key_store.sources(account)["keyring"]
        ]
        cache = ThumbCache()
        return {
            "conn_file": connections_path(),
            "hidden": preferences.get_list("hidden_models"),
            "changed": self._changed_preferences(),
            "key_accounts": accounts,
            "saved_keys": saved,
            "failures": len(self._job_state.failure_summary()),
            "cache_files": cache.stats()[0],
            "cache": cache,
        }

    def _on_restore_factory_settings(self) -> None:
        """恢复出厂设置：连接 + 密钥 + 失败记录 + 缓存 + 隐藏模型 + 界面偏好一起重置。

        **为什么要两次确认**（用户 2026-09-24 明确要求"警示 + 二次确认"）：
        这是全程序**唯一会一次性丢掉多项用户设置**的动作，而且它藏在「高级设置」里，
        误触的代价与隔壁的"清除缩略图缓存"完全不是一个量级。
        所以第一步弹的是**后果清单**（会说清丢什么、绝不碰什么），
        第二步才是"你真的确定吗，不能撤销"；两次的默认按钮都是「取消」，
        直接回车不会误放行（与极低画质确认框同一个套路）。

        2026-09-24 追加（用户要求"把已保存的密钥、失败记录、缩略图缓存也列进来"）：
        「恢复出厂」现在是**真的回到出厂**，而不是只把连接与偏好弄回去 ——
        否则用户会以为密钥已经清了、失败记录已经不挡路了，实际并没有。

        ⚠ 一条硬边界（写在弹框里，也在日志里）：
          **styles/ 里训练出来的风格文件绝不动** —— 那是用户花 API 钱训出来的成果，
          不属于"设置"，删掉是不可挽回的损失。
        """
        if self._worker is not None and self._worker.isRunning():
            QMessageBox.information(
                self, T("任务进行中"), T("请先停止当前任务，再恢复出厂设置。")
            )
            return

        plan = self._factory_reset_plan()
        if not any(
            (
                plan["conn_file"].is_file(),      # type: ignore[union-attr]
                plan["hidden"],
                plan["changed"],
                plan["saved_keys"],
                plan["failures"],
                plan["cache_files"],
            )
        ):
            QMessageBox.information(self, T("无需恢复"), T("当前已经全是出厂设置，没有可恢复的内容。"))
            return

        if not self._confirm_factory_settings_warning(plan):
            log.info(T("用户在恢复出厂设置的警示框里选择了取消，未做任何改动。"))
            return
        if not self._confirm_factory_settings_again():
            log.info(T("用户在恢复出厂设置的二次确认里选择了取消，未做任何改动。"))
            return

        problems: list[str] = []
        # 1) 密钥：必须排在删连接文件之前（理由见 _factory_key_accounts）。
        removed_keys = 0
        leftover_env: list[str] = []
        for account in plan["key_accounts"]:      # type: ignore[union-attr]
            before = self._key_store.sources(account)
            if before["memory"] or before["keyring"]:
                self._key_store.delete(account)
                removed_keys += 1
            # 删完再查一次：环境变量里的同名密钥**程序删不掉**（那是用户在系统里设的），
            # 必须如实说出来，否则用户会以为密钥已经没了。
            if self._key_store.sources(account)["env"]:
                leftover_env.append(account)
        # 2) 连接文件 → 回到出厂连接
        conn_file = plan["conn_file"]
        if conn_file.is_file():                   # type: ignore[union-attr]
            try:
                conn_file.unlink()
            except OSError as exc:
                problems.append(TF('连接文件删除失败（{0}）', exc))
        # 3) 隐藏的模型 + 界面偏好
        restored = self._restore_hidden_models()
        # 偏好整体写回默认值：**写一份新的默认字典**而不是"删文件"，
        # 这样"恢复出厂"之后 preferences.json 仍然是一份可读的、自解释的配置，
        # 而且旧版本留下的、早已不支持的键（例如已移除的导出格式）会被一并清掉。
        preferences.save_preferences(dict(preferences.DEFAULTS))
        self._prefs = preferences.load_preferences()
        # 4) 失败记录（含"永久跳过"档案 —— 不清掉的话这些文件下一跑仍然不会处理）
        cleared_failures = self._job_state.clear_failures()
        # 5) 缩略图缓存
        removed_cache = plan["cache"].clear()     # type: ignore[union-attr]

        # 界面要跟着变：先刷新需要重算的下拉（模型/风格按默认值重选），
        # 再把偏好回填到控件，最后把主题切回浅色。
        self._models_config = load_models_config()
        self._populate_models()
        self._reload_styles()
        self._apply_preferences_to_widgets()
        self._apply_theme(dark=False)
        # 密钥已经删了，输入框上那条"已保存密钥：sk-****"的掩码提示必须抹掉，
        # 否则界面还在说"这里存着密钥"（与真实状态相反）。
        self.edit_key.clear_masked_placeholder()
        self._on_model_changed()

        summary = (
            TF('已恢复出厂设置：连接回到出厂、密钥清除 {0} 条、失败记录清除 {1} 条、缩略图缓存清除 {2} 个文件、隐藏模型放回 {3} 个、界面偏好重置 {4} 项。', removed_keys, cleared_failures, removed_cache, restored, len(plan['changed']))  # type: ignore[arg-type]
        )
        if leftover_env:
            summary += (
                T("⚠ 下列密钥由**同名环境变量**提供，程序无权删除：")
                + "、".join(leftover_env)
                + T("（要彻底停用请去系统里删掉这些环境变量）")
            )
        if problems:
            summary += "；" + "；".join(problems)
            log.warning(T("%s（用户操作：高级设置 → 恢复出厂设置）"), summary)
            QMessageBox.warning(self, T("部分未完成"), "\n".join(problems))
        else:
            log.info(T("%s（用户操作：高级设置 → 恢复出厂设置）"), summary)
        self.log_panel.append(
            summary + T("（styles/ 里训练出来的风格文件未改动）"),
            logging.WARNING if (problems or leftover_env) else logging.INFO,
        )
        self.lbl_key_status.setText(T("已恢复出厂设置（密钥已删除，需要重新粘贴；风格文件保留）。"))
        self._set_key_status_style("warn")

    def _factory_settings_warning_summary(self, plan: dict[str, object]) -> str:
        """第一步确认框的**正文**（要点）；完整清单在「显示详情」里。"""
        return (
            T("恢复出厂设置会重置：连接列表、隐藏模型、界面偏好、失败记录与缩略图缓存，")
            + TF('并删除已保存的 API 密钥（{0} 条，无法恢复）。', len(plan["saved_keys"]))  # type: ignore[arg-type]
            + T("\n不会动：训练出来的风格文件、照片与 XMP、models.yaml。\n此操作不能撤销。")
        )

    def _factory_settings_warning_text(self, plan: dict[str, object]) -> str:
        """恢复出厂设置的警示文案（纯函数，便于自检断言"该说的都说了"）。

        内容分两段，缺一段都不行：**会重置什么**（用户要看的后果）+ **不会动什么**
        （用户最担心的事：我训出来的风格还在不在）。
        """
        will_reset: list[str] = []
        if plan["conn_file"].is_file():           # type: ignore[union-attr]
            will_reset.append(T("• 连接列表：删除自定义连接文件，回到出厂的那几条"))
        if plan["saved_keys"]:
            will_reset.append(
                TF('• 已保存的 API 密钥：{0} 条会直接删除、无法恢复，之后要重新粘贴（环境变量里的密钥程序删不掉，会单独说明）', len(plan['saved_keys']))
            )
        if plan["hidden"]:
            will_reset.append(
                TF('• 被移除的模型：{0} 个全部放回下拉', len(plan['hidden']))   # type: ignore[arg-type]
            )
        if plan["changed"]:
            will_reset.append(
                T("• 界面偏好：") + "、".join(plan["changed"])            # type: ignore[arg-type]
            )
        if plan["failures"]:
            will_reset.append(
                TF('• 失败记录：{0} 条全部清除（含「永久跳过」档案，清掉后这些文件会重新进入待处理队列）', plan['failures'])
            )
        if plan["cache_files"]:
            will_reset.append(
                TF('• 缩略图缓存：{0} 个文件删除（下次运行重新提取，更慢但结果不变）', plan['cache_files'])
            )

        return (
            T("这会重置下列内容：\n")
            + "\n".join(will_reset)
            + T("\n\n不会动的东西：\n"
            "• styles/ 里训练出来的风格文件（那是你的成果，不属于设置）\n"
            "• 你的照片、XMP 旁侧文件、models.yaml 配置\n\n"
            "重置后需要重新粘贴 API 密钥、重新选一次模型与风格。此操作不能撤销。")
        )

    def _confirm_factory_settings_warning(self, plan: dict[str, object]) -> bool:
        """恢复出厂设置的**第一步**：把后果清单摆出来，返回用户是否要继续。"""
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle(T("恢复出厂设置"))
        # 文案里不含 Markdown 星号：QMessageBox 默认按纯文本画，星号会原样显示出来。
        box.setText(self._factory_settings_warning_summary(plan))
        box.setDetailedText(self._factory_settings_warning_text(plan))
        btn_go = box.addButton(T("继续（还要再确认一次）"), QMessageBox.ButtonRole.AcceptRole)
        btn_cancel = box.addButton(T("取消"), QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(btn_cancel)
        box.exec()
        return box.clickedButton() is btn_go

    def _confirm_factory_settings_again(self) -> bool:
        """恢复出厂设置的**第二步**：真·二次确认（默认仍是取消）。"""
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Critical)
        box.setWindowTitle(T("再次确认"))
        box.setText(
            T("确认恢复到出厂设置？\n"
            "密钥会被删除且无法恢复，连接与偏好会重置。此操作不能撤销。")
        )
        btn_yes = box.addButton(T("确认重置"), QMessageBox.ButtonRole.AcceptRole)
        btn_no = box.addButton(T("取消"), QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(btn_no)
        box.exec()
        return box.clickedButton() is btn_yes

    def _start_model_discovery(
        self,
        provider_key: str,
        secret: str,
        *,
        refresh: bool = False,
        announce_unchanged: bool = False,
    ) -> None:
        """后台拉取这条连接可调用的模型列表（保存密钥 / 新建连接后自动触发）。

        ⚠ 必须查 **connections** 而不是 providers：自建连接的 base_url 可能指向
        中转站或内网网关，拿预设的官方地址去拉列表会拉到别人家的模型清单
        （而且大概率还是 401）。找不到连接时才退回预设。

        refresh=True 是「切换/启动/手动按钮」触发的被动刷新（见
        _maybe_refresh_models）：走的是**同一条**网络通路与测试接缝，但成功/失败
        落到不同的槽 —— 保存密钥后的那次要"重建下拉 + 自动选中第一个"，而被动
        刷新**绝不能**动用户已选中的模型（用户原则：程序不许替用户做主）。
        announce_unchanged 只在手动按钮（force）时为 True：列表没变也要说一句
        "已是最新"，否则用户不知道按钮有没有生效；自动路径保持静默。
        自检里普遍存在的 `window._start_model_discovery = lambda *a, **k: None`
        桩因此同时盖住所有路（不会在自检里发网络请求）。
        """
        if self._models_config is None:
            return
        provider = self._models_config.connections.get(provider_key) \
            or self._models_config.providers.get(provider_key)
        if provider is None:
            return
        # 保活：worker 必须持有 Python 引用，否则被 GC 后信号就断了。
        # ⚠ 不能只存一个属性：用户连存两次密钥时第二次会把第一次的引用覆盖掉，
        #   那个线程就没人持有了（QThread 被 GC → 原生崩溃）。全部挂进列表，
        #   线程一结束就从列表里移除。
        worker = ModelsFetchWorker(provider_key, provider, secret, self)
        self._models_fetch_worker = worker          # 兼容旧引用（排查/自检）
        self._models_fetch_workers.append(worker)
        if refresh:
            self._models_refresh_inflight.add(provider_key)
        if refresh:
            worker.sig_models.connect(
                lambda pk, ids, a=announce_unchanged: self._on_models_refreshed(pk, ids, a)
            )
        else:
            worker.sig_models.connect(self._on_models_discovered)
        worker.sig_error.connect(
            self._on_models_refresh_error if refresh else self._on_models_fetch_error
        )

        def _on_fetch_done(
            w: ModelsFetchWorker = worker,
            pk: str = provider_key,
            r: bool = refresh,
        ) -> None:
            if r:
                self._models_refresh_inflight.discard(pk)
            if w in self._models_fetch_workers:
                self._models_fetch_workers.remove(w)

        worker.finished.connect(_on_fetch_done)
        worker.start()

    def _maybe_refresh_models(
        self, provider_key: str | None, *, force: bool = False
    ) -> str | None:
        """（必要时）后台重拉一条连接的模型列表（官方上新了能及时看到）。

        【为什么需要】模型列表原来只在**保存密钥**那一刻拉一次 /models，之后
        固化在 discovered_models.json —— 服务商上新模型后程序永远不知道，
        用户只能重新保存一次密钥或手动「＋」加 id（2026-10-15 用户要求改进）。

        触发点有三处：切换连接（_on_provider_changed）、程序启动
        （_startup_model_refresh，覆盖"一直用同一家、从不切换"的人）、
        「模型」行的手动刷新按钮（force=True，绕过冷却）。

        返回 None 表示已（或不应）发起刷新；返回字符串是**没发请求的原因**，
        供手动入口显示 —— 自动路径忽略返回值，保持静默。闸门：
          1. 这条连接**有密钥**（没有密钥的连接拉了也是 401）；
          2. 距上次刷新超过 MODEL_REFRESH_COOLDOWN_S（失败也算 —— 否则一个
             坏端点会被每次切换反复敲打；重启程序后冷却重新数）。
             force=True（手动按钮）跳过这一条：用户点了就是明确意图；
          3. 这家没有正在拉取中的线程（连点两次只开一个）;
          4. 不在「离线调试」模式下（那个模式按定义不发网络请求）。
        刻意**静默**：不弹窗、不改密钥状态行（见 _on_models_refresh_error），
        列表没变化时连状态行都不动 —— 被动刷新不该制造存在感。
        """
        if not provider_key or self._models_config is None:
            return T("尚未加载模型配置。")
        conn = self._models_config.connections.get(provider_key)
        if conn is None:
            return None
        name = self._models_config.connection_name(provider_key)
        if provider_key in self._models_refresh_inflight:
            return TF('正在拉取「{0}」的模型列表…', name)
        if self._offline_debug_on():
            return T("离线调试模式下不访问网络，退出该模式后再刷新。")
        now = time.monotonic()
        if not force:
            last = self._models_refresh_at.get(provider_key)
            if last is not None and (now - last) < MODEL_REFRESH_COOLDOWN_S:
                return None        # 冷却窗口内：日常情形，静默用缓存列表
        secret = self._key_store.get(conn.key_env)
        if not secret:
            return T("这条连接还没有保存密钥，先填好密钥再刷新。")
        # 先记时刻再发请求：把"这次"也算进冷却，连点/快速来回切都只发一次。
        self._models_refresh_at[provider_key] = now
        self._start_model_discovery(
            provider_key, secret, refresh=True, announce_unchanged=force
        )
        return None

    def _on_models_refreshed(
        self, provider_key: str, model_ids: list[str], announce_unchanged: bool = False
    ) -> None:
        """后台刷新成功：列表**有变化**才应用，且绝不改动用户选中的模型。

        announce_unchanged（手动按钮才有）：列表没变也要说一句"已是最新"，
        否则用户点了按钮却看不到任何反应，只会以为按钮是坏的。
        """
        try:
            cached = load_discovered_models().get(provider_key) or []
            if list(model_ids) == list(cached):
                name = (
                    self._models_config.connection_name(provider_key)
                    if self._models_config else provider_key
                )
                if announce_unchanged:
                    self.lbl_key_status.setText(
                        TF('「{0}」的模型列表已是最新（{1} 个模型）。', name, len(model_ids))
                    )
                    self._set_key_status_style("ok")
                else:
                    log.debug(T("连接「%s」的模型列表没有变化（%d 个）。"), name, len(model_ids))
                return
            before = set(cached)
            after = set(model_ids)
            added = [m for m in model_ids if m not in before]
            removed = [m for m in cached if m not in after]
            save_discovered_models(provider_key, model_ids)
            self._models_config = load_models_config()
            # _populate_models 自带"保留当前选中项"的逻辑（刷新前先记下 key），
            # 所以这里**不需要**也无法替用户挑模型 —— 新模型只是多出现在下拉里。
            self._populate_models()
            name = self._models_config.connection_name(provider_key)
            added_text = "、".join(added[:4]) + (T("…") if len(added) > 4 else "")
            self.lbl_key_status.setText(
                TF('「{0}」的模型列表已更新：新增 {1} 个（{2}）、下架 {3} 个；下拉已刷新，你选中的模型保持不变。',
                   name, len(added), added_text if added else T("无"), len(removed))
            )
            self._set_key_status_style("ok")
            log.info(
                T("已刷新连接「%s」的模型列表：新增 %s，下架 %s。"),
                name,
                added_text or T("无"),
                "、".join(removed) or T("无"),
            )
        except Exception as exc:  # noqa: BLE001 —— 被动刷新失败不能影响正在用的程序
            log.error(T("应用刷新到的模型列表失败：%s"), exc)

    def _on_models_refresh_error(self, message: str) -> None:
        """后台刷新失败：只进日志（文件 + 日志面板），**不动密钥状态行**。

        【为什么与 _on_models_fetch_error 不同】保存密钥后的那次拉取失败
        要立刻让用户知道（他刚贴了密钥，正等着看到模型）；而切换触发的
        刷新是被动的，每切一次都可能失败 —— 往密钥状态行里写警告，
        用户会以为自己的密钥出了问题，其实那可能只是网络抖了一下。
        日志里说得足够清楚，想排查的人能找到。
        """
        log.warning(T("后台刷新模型列表失败（不影响当前使用）：%s"), message)

    def _on_refresh_models_clicked(self) -> None:
        """「模型」行的手动刷新按钮：立刻重拉当前连接的模型列表。

        与被动刷新的三点不同（其余闸门 —— 单飞 / 离线调试 / 有密钥 —— 相同）：
          · **绕过 10 分钟冷却**（force=True）：用户点了就是明确意图，
            "我 5 分钟前才刷过"不该挡住他；
          · 列表没变也要在状态行说一句"已是最新"（announce_unchanged），
            否则按钮点了没反应 = 用户以为按钮坏了；
          · 闸门拦下时（无密钥 / 离线调试 / 正在拉取中）**把原因写上状态行** ——
            手动操作必须有回应，静默是给自动路径的规矩，不是给按钮的。
        """
        reason = self._maybe_refresh_models(self._current_provider(), force=True)
        if reason:
            self.lbl_key_status.setText(reason)
            self._set_key_status_style("warn")

    def _startup_model_refresh(self) -> None:
        """启动时对**当前选中的连接**做一次被动刷新。

        【为什么只有切换连接还不够 —— 用户 2026-10-15 指出的盲点】
        刷新挂在「切换连接」上，可很多人只用同一家、从不切换 —— 那条信号
        一辈子不触发，新模型照样看不见。启动刷一遍正好补上：每天打开程序
        就拿到最新列表，不用任何操作。冷却在内存里、重启即清零，
        所以这个"每次启动一次"的频率就是它的天然节流。
        """
        self._maybe_refresh_models(self._current_provider())

    def _on_models_discovered(self, provider_key: str, model_ids: list[str]) -> None:
        """/models 拉取成功：存盘 → 重建下拉 → 选中该服务商第一个模型。"""
        try:
            save_discovered_models(provider_key, model_ids)
            # 刚拉取过 → 计入刷新冷却：用户紧接着手动切换服务商时，
            # 不必再为同一家立刻发一次一模一样的请求。
            self._models_refresh_at[provider_key] = time.monotonic()
            # 把「服务商」下拉指到刚拉取的那家：模型下拉按服务商过滤，
            # 不指过去的话，刚拉到的模型会被当前服务商的过滤条件挡住（自检抓过）。
            if hasattr(self, "cmb_provider"):
                self.cmb_provider.blockSignals(True)
                idx = self.cmb_provider.findData(provider_key)
                if idx >= 0:
                    self.cmb_provider.setCurrentIndex(idx)
                self.cmb_provider.blockSignals(False)
            self._models_config = load_models_config()
            self._populate_models()
            first = self._model_to_select_after_refresh(provider_key)
            if first is not None and first[0] != self._current_model_key():
                idx = self.cmb_model.findData(first[0])
                if idx >= 0:
                    self.cmb_model.setCurrentIndex(idx)
                    # 说明清楚“为什么替你换了模型”——否则用户只会觉得
                    # “我选的模型怎么老是被改掉”，而这是最难排查的一类抱怨。
                    log.info(
                        T("拉取模型列表后自动选中「%s」（你还没选过这条连接的模型，"
                        "或原来选中的已不在列表里）。想改回自己选：在下拉里点一下即可。"),
                        first[1].label,
                    )
            name = self._models_config.connection_name(provider_key)
            self.lbl_key_status.setText(
                TF('已拉取连接「{0}」可调用的模型（{1} 个），下拉已更新。', name, len(model_ids))
            )
            self._set_key_status_style("ok")
        except Exception as exc:  # noqa: BLE001 —— 拉取成功后应用失败不能让保存白做
            log.error(T("应用拉取到的模型列表失败：%s"), exc)
            self.lbl_key_status.setText(TF('模型列表已拉到，但应用失败：{0}', exc))
            self._set_key_status_style("err")

    def _on_models_fetch_error(self, message: str) -> None:
        """/models 拉取失败：回退兜底模型，并提示手动入口。"""
        log.warning(T("拉取模型列表失败：%s"), message)
        self.lbl_key_status.setText(
            TF('拉取模型列表失败（{0}）。已用配置里的兜底模型；若服务商没有 /models 接口，点「模型」右侧的「＋」手动添加。', message)
        )
        self._set_key_status_style("warn")
        try:
            self._models_config = load_models_config()   # 用 default_models 兜底
            self._populate_models()
        except Exception as exc:  # noqa: BLE001
            log.error(T("回退兜底模型失败：%s"), exc)

    def _on_add_model_manually(self) -> None:
        """手动添加模型 id（服务商没有 /models 接口时用）。"""
        from PyQt6.QtWidgets import QInputDialog

        if self._models_config is None:
            QMessageBox.warning(self, T("无法添加"), T("尚未加载模型配置。"))
            return
        provider_key = self._models_config.provider_of(self._current_model_key() or "")
        if not provider_key:
            provider_key = next(iter(self._models_config.connections), "")
        provider = self._models_config.connections.get(provider_key)
        if provider is None:
            QMessageBox.warning(
                self, T("无法添加"), T("当前没有可用的连接，请先在「连接」里新建一条。")
            )
            return
        conn_name = provider.name or T_display(PROVIDER_LABELS.get(provider_key, provider_key))

        model_id, ok = QInputDialog.getText(
            self,
            T("手动添加模型"),
            TF('给连接「{0}」填一个模型 id：\n（会原样传给 API；填错会得到 404 之类的报错）', conn_name),
        )
        model_id = (model_id or "").strip()
        if not ok or not model_id:
            return

        existing = load_discovered_models()
        ids = list(existing.get(provider_key) or provider.default_models)
        if model_id not in ids:
            ids.append(model_id)
        save_discovered_models(provider_key, ids)
        self._models_config = load_models_config()
        self._populate_models()
        idx = self.cmb_model.findData(TF('{0}::{1}', provider_key, model_id))
        if idx >= 0:
            self.cmb_model.setCurrentIndex(idx)
        self.lbl_key_status.setText(TF('已添加模型「{0}」并选中。', model_id))
        self._set_key_status_style("ok")

    def _reload_styles(self) -> None:
        """刷新风格下拉。

        第一项固定为「（不选，使用内置默认策略）」——对应问题 e 的默认行为。
        """
        # 用 data（风格名）而不是 text 记住原选中项：置顶会让文本多出 "★ " 前缀，
        # 按文本找会以为"这一项没了"，把用户的选择默默重置掉。
        current = self.cmb_style.currentData()
        pinned = set(preferences.get_list("pinned_styles"))
        names = preferences.reorder_by_pinned(list_styles(), list(pinned))
        offline = self._offline_debug_on()
        # 重建期间屏蔽信号：clear() 会发出 currentIndexChanged(-1)，
        # 不屏蔽的话 _on_style_changed 会当场把刚记住的风格写成空字符串。
        self.cmb_style.blockSignals(True)
        self.cmb_style.clear()
        self.cmb_style.addItem(T("（不选，使用内置默认策略）"), None)
        for name in names:
            row = self.cmb_style.count()
            marked = name in pinned
            debug_only = self._is_debug_only_style(name)
            self.cmb_style.addItem(
                TF('{0}{1}', PIN_PREFIX, T_display(name)) if marked else T_display(name), name
            )
            if marked:
                self.cmb_style.setItemData(
                    row, pinned_font(self.cmb_style.font()), Qt.ItemDataRole.FontRole
                )
            if debug_only:
                # 内置基准风格：**只在离线调试下可选**（用户要求）。
                # 用 model().item().setEnabled(False) 而不是 removeItem：
                # 用户要能"看见它在那儿、但点不了"，删掉反而会让人以为风格丢了。
                item = self.cmb_style.model().item(row)
                if item is not None:
                    item.setEnabled(offline)
                    item.setToolTip(
                        T("内置的中性基准风格（调试用），只在勾选「离线调试」时可选；日常请选「（不选，使用内置默认策略）」。")
                    )
            elif is_autopilot_style_name(name):
                # 「AI自主决策」：程序内置、任何模式下都能选、删不掉。
                item = self.cmb_style.model().item(row)
                if item is not None:
                    item.setToolTip(
                        T("程序内置的「AI自主决策」：不套用个人风格，由模型按每张照片决定调整方向与幅度。\n"
                        "「不限制」仅指审美方向；字段白名单等本地校验照旧。")
                    )
        # 选中优先级：刷新前的选中项 → 上次记住的风格 → 「不选」占位项。
        # 记得的那一个可能已经被删掉了，所以必须 findData 判存在。
        remembered = str(self._prefs.get("style") or "") or None
        index = -1
        for candidate in (current, remembered):
            if candidate:
                index = self.cmb_style.findData(candidate)
                if index >= 0:
                    break
        index = index if index >= 0 else 0
        # 不在离线调试时，**不能**让选中项停在"只该调试时可选"的风格上 ——
        # 无论它是"刷新前的选中项"还是"记忆值"。否则界面上会出现一个灰掉却
        # 仍然生效的选择，那比"不能选"更糟：用户以为没在用，实际正在用它。
        if not offline and index > 0:
            chosen = self.cmb_style.itemData(index)
            if isinstance(chosen, str) and self._is_debug_only_style(chosen):
                index = 0
        self.cmb_style.setCurrentIndex(index)
        self.cmb_style.blockSignals(False)
        # 屏蔽信号期间落的选中项要显式落盘一次。
        self._on_style_changed()
        log.info(T("已加载 %d 个风格文件（目录：%s）。"), self.cmb_style.count() - 1, styles_dir())


    # ========================================================================
    # 用户偏好与"整理列表"（移除 / 置顶 / 删除）
    # ========================================================================

    def _remember(self, key: str, value) -> None:
        """把一条偏好写回磁盘。值没变就不写，避免每次启动都白写一遍文件。"""
        if self._prefs.get(key) == value:
            return
        self._prefs[key] = value
        preferences.update_preferences(**{key: value})

    def _apply_preferences_to_widgets(self) -> None:
        """把偏好里的"导出格式 / 尾缀"填回控件。

        启动时调用一次。**必须与 _remember 成对使用**：
        _remember 负责"控件 → 磁盘"，本方法负责"磁盘 → 控件"，
        两者合起来才是用户要的"下次打开还记得上次填的尾缀"。
        """
        # 语言：只把勾选态与偏好文件对齐（语言本体在 __init__ 里就已装载，
        # 切换后需重启才真正生效 —— 见 _on_language_selected）。
        self._sync_language_actions()

        saved_format = str(self._prefs.get("export_format") or DEFAULT_EXPORT_FORMAT)
        index = self.cmb_format.findData(saved_format)
        if index < 0:
            # 旧版本写下的格式可能已经不存在了 —— 例如 TIFF 在 1.0.0 里被移除
            # （Photoshop 2026 的脚本 DOM 没有 TIFFSaveOptions）。
            # 必须**显式**回到默认项，而不是"什么都不做"：什么都不做只是碰巧
            # 在启动时为 JPG，一旦此方法在别处被调用就会把当前选中留在别的格式上。
            fallback = self.cmb_format.findData(DEFAULT_EXPORT_FORMAT)
            index = fallback if fallback >= 0 else 0
            if index >= 0:
                self.cmb_format.setCurrentIndex(index)
            log.warning(
                T("偏好里的导出格式 %r 已不再支持，已回退到 %s。"),
                saved_format,
                self._current_export_format(),
            )
        else:
            self.cmb_format.setCurrentIndex(index)
        self.edit_suffix.setText(str(self._prefs.get("export_suffix") or ""))

        # --- 色彩空间与输出质量 ---
        # 这两个控件在启动时已经建好并填过值，所以直接回填即可。
        # （模型与风格的下拉此刻还是空的，它们的回填在 _populate_models /
        #   _reload_styles 里做。）
        saved_space = str(self._prefs.get("color_space") or "")
        if saved_space:
            space_index = self.cmb_color_space.findText(saved_space)
            if space_index >= 0:
                self.cmb_color_space.setCurrentIndex(space_index)
            else:
                log.warning(
                    T("偏好里的色彩空间 %r 已不在可选列表里，保持 %s。"),
                    saved_space,
                    self.cmb_color_space.currentText(),
                )
        saved_quality = self._prefs.get("quality")
        if isinstance(saved_quality, int) and not isinstance(saved_quality, bool):
            self.slider_quality.setValue(clamp_ps_quality(saved_quality))

        self._on_export_format_changed()
        # 上面 setText 若与当前文本相同就不会触发 textChanged，
        # 所以标签必须显式刷一次，否则启动时它会是空的。
        self._on_suffix_edited()

    def _current_export_format(self) -> str:
        data = self.cmb_format.currentData()
        return str(data) if data else DEFAULT_EXPORT_FORMAT

    def _current_export_suffix(self) -> str:
        return self.edit_suffix.text().strip()

    def _on_color_space_changed(self) -> None:
        """记住选中的输出色彩空间（下次打开带出）。"""
        self._remember("color_space", self.cmb_color_space.currentText())

    def _on_quality_changed(self, value: int) -> None:
        """记住选中的输出质量。"""
        self._remember("quality", int(value))

    def _on_style_changed(self) -> None:
        """记住选中的风格（空字符串 = 「不选，使用内置默认策略」）。"""
        data = self.cmb_style.currentData()
        self._remember("style", str(data) if data else "")

    def _on_export_format_changed(self) -> None:
        """格式变化时记住选择，并把对无损格式无意义的画质滑块灰掉。"""
        fmt = self._current_export_format()
        self._remember("export_format", fmt)

        # 灰掉而不是藏起来：藏起来会改变底栏宽度，左右两栏比例就会跟着跳。
        # 具体灰度由 _refresh_output_options_state 与「输出」勾选状态合并后决定。
        self._refresh_output_options_state()
        log.info(
            T("导出格式：%s%s"),
            fmt,
            T("（无损，画质设置不参与）") if is_lossless_format(fmt) else "",
        )

    def _on_suffix_edited(self) -> None:
        """尾缀变化时立刻记住，并把"实际会用的尾缀"回显在标签上。"""
        raw = self.edit_suffix.text()
        self._remember("export_suffix", raw)
        self.lbl_suffix.setText(TF('尾缀 {0}', normalize_export_suffix(raw)))

    def _on_remove_selected(self) -> None:
        """把表格里选中的行移出待处理列表。**不碰磁盘上的任何文件**。"""
        rows = sorted(
            {index.row() for index in self.table.selectedIndexes()}, reverse=True
        )
        if not rows:
            QMessageBox.information(
                self,
                T("未选中"),
                T("请先在列表里选中要移除的照片（按住 Ctrl 或 Shift 可以多选）。"),
            )
            return

        for row in rows:
            self.table.removeRow(row)

        # 以表格为准重建 _sources，保证两者永远一致。
        # 比"按路径从 _sources 里删"更稳：路径大小写、相对/绝对差异都不会漏删。
        remaining: list[Path] = []
        for row in range(self.table.rowCount()):
            item = self.table.item(row, 0)
            if item is not None:
                remaining.append(Path(item.toolTip()))
        self._sources = remaining

        self._update_file_summary()
        log.info(
            T("已从列表移除 %d 个文件（当前共 %d 个；磁盘上的文件未做任何改动）。"),
            len(rows),
            len(self._sources),
        )

    # ------------------------------------------------------------------
    # 下拉条目的右键菜单（置顶 / 取消置顶 / 删除）
    # ------------------------------------------------------------------

    def _install_item_menu(self, combo: QComboBox, kind: str) -> None:
        """给下拉装上"右键条目"菜单。kind = "model" / "style"。

        【为什么改成右键，而不是常驻两个按钮】置顶与删除是"偶尔用一次"的整理动作，
        常驻按钮会挤掉下拉的宽度，而且它们只能作用在**当前选中项**上 ——
        你得先选对再去点按钮，很容易作用到隔壁那一项上去。
        右键直接作用在"你正指着的那一项"，意图明确，也不用先改变当前选择。

        代价是右键菜单不可见，所以两处 tooltip 里都写明了"右键列表条目"这个用法。

        ⚠ 这里**没有**用 `customContextMenuRequested` 信号，而是用事件过滤器，
        原因见 _ComboItemMenuFilter 的文档字符串（这是一个真实的闪退教训）。
        """
        # 过滤器对象挂在 combo 上（C++ 父子），同时存进实例列表保 Python 引用。
        item_filter = _ComboItemMenuFilter(self, combo, kind)
        self._menu_filters.append(item_filter)
        view = combo.view()
        for target in (view, view.viewport(), combo):
            target.installEventFilter(item_filter)

    def _build_item_menu(self, combo: QComboBox, kind: str, row: int):
        """为第 row 项构造右键菜单；行号非法时返回 None。

        拆成"构造"与"弹出"两步，是为了让自检能检查菜单内容而**不真的弹窗**：
        `QMenu.exec` 会阻塞，在 offscreen 下会把整个自检挂死
        （QMessageBox 那次已经栽过一次，终端都失去响应）。
        """
        if row < 0 or row >= combo.count():
            return None
        value = combo.itemData(row)
        menu = GlassMenu(self)

        if value is None:
            # 风格的「（不选，使用内置默认策略）」是占位项，不是文件、也不能置顶。
            # 给一句灰掉的说明，总比弹出一个空菜单让人以为程序坏了。
            placeholder = menu.addAction(T("这是「不选」占位项，不能置顶或删除"))
            placeholder.setEnabled(False)
            return menu

        if kind == "connection":
            # 连接不做"置顶/隐藏"（数量少，且删除有真实后果），只给一个删除入口。
            menu.addAction(T("删除这条连接…"), lambda: self._delete_item(kind, value))
            return menu

        pinned_key = "pinned_models" if kind == "model" else "pinned_styles"
        is_pinned = value in preferences.get_list(pinned_key)
        menu.addAction(
            T("取消置顶") if is_pinned else T("置顶"),
            lambda: self._toggle_pin(kind, value),
        )
        menu.addAction(
            T("删除（仅从下拉移除，可恢复）") if kind == "model" else T("删除（会删掉风格文件）"),
            lambda: self._delete_item(kind, value),
        )
        return menu

    def _open_item_menu(self, combo: QComboBox, kind: str, row: int, global_pos) -> None:
        """弹出右键菜单。

        ⚠ 这里**必须用 popup()，不能用 exec()**。这是本项目付出过一次"闪退"代价的。

        `QMenu.exec()` 会开一个**嵌套事件循环**。而右键发生时，栈上还压着
        QComboBox 弹窗容器的 grabs 与它自己的事件处理 —— 在嵌套循环里去抢 grab，
        会跟已经在收尾的那个弹窗撞上，实测直接报 **0xC0000005 访问冲突**。
        因为进程是被系统直接终止的，Python 层根本没机会记日志，
        所以用户看到的是"右键一下就毫无征兆地消失"，日志里一行都没有。

        `popup()` 是异步的（立即返回，不嵌套事件循环），这一整类重入问题从根上消失。
        代价是菜单对象必须自己保活，否则会被 GC 掉 —— 参见 _item_menu。
        """
        menu = self._build_item_menu(combo, kind, row)
        if menu is None:
            return
        # ⚠ 这里**故意不调 combo.hidePopup()**：下拉列表要保持展开。
        #
        # 用户反馈过：右键后菜单弹出来了，但选项列表"缩回去"了 ——
        # 那是之前为了避开两个 popup 抢 grab而主动收的，属于多余动作。
        # 实际实测（走真实 QContextMenuEvent + 真的弹菜单 + 真的点菜单项）：
        #   · 不主动收 → 列表与菜单同时可见，选置顶后列表**就地重排并显示 ★**，
        #     选删除后那一项就从展开的列表里消失；全程不崩。
        #   · 菜单关闭后列表仍在；点外部时两者一起关。
        # 大前提是右键事件已经被 _ComboItemMenuFilter 吃掉（Qt 不再自己处理弹窗），
        # 否则两个 popup 的 grabs 还是会撞。
        # 上一份菜单如果还挂着，先让它体面退场（菜单以 self 为父，不倒手会越积越多）。
        if self._item_menu is not None:
            self._item_menu.deleteLater()
        self._item_menu = menu
        menu.popup(global_pos)

    def _toggle_pin(self, kind: str, value) -> None:
        """菜单里的「置顶 / 取消置顶」：转给已有的处理器（它们有确认与日志）。"""
        if kind == "model":
            self._on_pin_model(str(value))
        else:
            self._on_pin_style(str(value))

    def _delete_item(self, kind: str, value) -> None:
        """菜单里的「删除」：转给已有的处理器（它们负责确认框与边界检查）。"""
        if kind == "model":
            self._on_delete_model(str(value))
        elif kind == "connection":
            self._on_delete_connection(str(value))
        else:
            self._on_delete_style(str(value))

    def _on_pin_model(self, key: str | None = None) -> None:
        """把某个模型置顶；已置顶则取消。不传 key 时作用于当前选中项。"""
        if key is None:
            key = self._current_model_key()
        if key is None:
            QMessageBox.information(self, T("未选择模型"), T("请先在下拉里选一个模型。"))
            return
        _, pinned = preferences.toggle_pinned("pinned_models", key)
        self._populate_models()
        index = self.cmb_model.findData(key)
        if index >= 0:
            self.cmb_model.setCurrentIndex(index)
        log.info(T("模型「%s」%s。"), key, T("已置顶") if pinned else T("已取消置顶"))

    def _on_delete_model(self, key: str | None = None) -> None:
        """把某个模型从下拉里移除（**不改 models.yaml**，随时可恢复）。"""
        if key is None:
            key = self._current_model_key()
        spec = None
        if key is not None and self._models_config is not None:
            spec = self._models_config.models.get(key)
        if key is None or spec is None:
            QMessageBox.information(self, T("未选择模型"), T("请先在下拉里选一个模型。"))
            return

        hidden = preferences.get_list("hidden_models")
        if key in hidden:
            QMessageBox.information(
                self, T("已经移除过了"), TF('模型「{0}」已在隐藏列表里。', spec.label)
            )
            return

        answer = QMessageBox.question(
            self,
            T("确认移除模型"),
            TF('从下拉列表里移除「{0}」？\n\n• models.yaml **不会被修改**，随时可以用「高级设置 → 恢复出厂设置」找回；\n• 已保存的 API 密钥也会保留。', spec.label),
        )
        if answer != QMessageBox.StandardButton.Yes:
            return

        preferences.set_list("hidden_models", hidden + [key])
        self._populate_models()
        log.info(T("模型「%s」已从下拉中移除（配置未改动，可恢复）。"), key)

    def _on_pin_style(self, name: str | None = None) -> None:
        """把某个风格置顶；已置顶则取消。不传 name 时作用于当前选中项。"""
        if name is None:
            data = self.cmb_style.currentData()
            if not data:
                QMessageBox.information(
                    self, T("未选择风格"), T("「不选，使用内置默认策略」这一项不能置顶。")
                )
                return
            name = str(data)
        _, pinned = preferences.toggle_pinned("pinned_styles", name)
        self._reload_styles()
        index = self.cmb_style.findData(name)
        if index >= 0:
            self.cmb_style.setCurrentIndex(index)
        log.info(T("风格「%s」%s。"), name, T("已置顶") if pinned else T("已取消置顶"))

    def _on_delete_style(self, name: str | None = None) -> None:
        """删除某个风格文件（真的删掉 styles/<名字>.json）。

        不传 name 时作用于当前选中项。
        """
        if name is None:
            data = self.cmb_style.currentData()
            if not data:
                QMessageBox.information(
                    self, T("未选择风格"), T("请先在下拉里选一个要删除的风格。")
                )
                return
            name = str(data)

        target = style_file_for(str(name))
        if target is None:
            QMessageBox.warning(
                self, T("找不到文件"), TF('没有找到风格「{0}」对应的文件，可能已被手动删除。', name)
            )
            self._reload_styles()
            return

        if is_seed_style(target):
            if is_autopilot_style_name(name):
                QMessageBox.information(
                    self,
                    T("这是程序自带的风格"),
                    TF('「{0}」是程序内置的风格，删了下次启动也会恢复，所以不提供删除。\n想要自己的风格：用训练模式产出一份即可（那份可以删）。', name),
                )
            else:
                QMessageBox.information(
                    self,
                    T("这是程序自带的风格"),
                    TF('「{0}」是程序自带的内置基准风格（调试用），删了下次启动会恢复，不提供删除。\n日常请选「（不选，使用内置默认策略）」。', name),
                )
            return

        answer = QMessageBox.question(
            self,
            T("确认删除风格"),
            TF('永久删除这个风格文件？\n\n{0}\n\n此操作不可撤销（要恢复只能重新训练）。', target),
        )
        if answer != QMessageBox.StandardButton.Yes:
            return

        try:
            target.unlink()
        except OSError as exc:
            QMessageBox.warning(self, T("删除失败"), TF('无法删除文件：\n{0}', exc))
            return

        # 顺手把它从置顶列表里摘掉，不然会留下一个指向不存在风格的置顶项。
        preferences.set_list(
            "pinned_styles",
            [x for x in preferences.get_list("pinned_styles") if x != name],
        )
        self._reload_styles()
        log.info(T("已删除风格文件：%s"), target)

    def _about_text(self) -> str:
        """「关于」的正文（唯一真值来源：对话框与自检都读它，避免两处各写一份）。

        内容由用户 2026-09-24 给定（作者、反馈与赞助入口），**逐字照抄**：
        这是他的对外联络方式，不该由我改写措辞（英文那两句也保持原样）。
        版本号从 `__version__` 派生，避免"发版忘了改关于对话框"。
        """
        return (
            f"{APP_DISPLAY_NAME} V{__version__}\n"
            "Author：ZIRAN\n"
            "Bilibili：https://space.bilibili.com/1999530739\n"
            "rednote：https://www.xiaohongshu.com/user/profile/649dfbe8000000001001c834\n"
            "Github：https://github.com/ziranjun/Auto-Color-Diffusion\n"
            "afdian：https://afdian.com/a/ZIRAN2391\n"
            "You can give feedback on the app in these. I'll check it as quickly as possible.\n"
            "Thank you for your using.You can sponsor me in Github or afdian if you like, "
            "thank you very much."
        )

    def _about_icon_pixmap(self) -> QPixmap | None:
        """「关于」用的图标位图：按 ABOUT_ICON_SIZE 逻辑像素缩好；取不到素材返回 None。

        为什么必须缩：QMessageBox 拿到位图后**不会替你缩放** —— 把 512×512 的图
        直接塞进去，它会按原尺寸占满整个左侧，正文被挤成一条窄栏（用户实测反馈）。
        高 DPI 下按 devicePixelRatio 取更大的物理像素再缩，边上不会发糊。
        """
        path = app_icon_png_large_path()
        if not path.is_file():
            return None
        try:
            pixmap = QPixmap(str(path))
            if pixmap.isNull():
                return None
            ratio = self.devicePixelRatioF() or 1.0
            side = max(1, int(round(ABOUT_ICON_SIZE * ratio)))
            pixmap = pixmap.scaled(
                side,
                side,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            pixmap.setDevicePixelRatio(ratio)
            return pixmap
        except Exception:          # noqa: BLE001 - 图标问题不该拦住弹框
            log.warning(T("「关于」图标加载失败，回退到系统默认图标"), exc_info=True)
            return None

    def _show_about(self) -> None:
        """关于对话框。

        标题行与链接做成**可点的**：这几行就是给人去打开的（反馈、赞助），
        纯文本会逼用户手抄 URL。QMessageBox 内部就是一个 QLabel，但它不会把
        linkActivated 转成"用系统浏览器打开"，所以要显式打开
        `openExternalLinks`（Qt 默认是 False，不设的话点了没反应）。
        """
        import re

        box = QMessageBox(self)
        box.setWindowTitle(TF('关于 {0}', APP_DISPLAY_NAME))
        # 图标要**先缩好**再塞进去（原因见 _about_icon_pixmap）。
        icon = self._about_icon_pixmap()
        if icon is not None:
            box.setIconPixmap(icon)
        else:
            box.setIcon(QMessageBox.Icon.Information)
        box.setTextFormat(Qt.TextFormat.RichText)
        # 先按纯文本拼（把换行变成 <br>），再把 http(s) 链接包成 <a>。
        # URL 里没有 & 与 <，所以不需要额外转义；真出现时下面的正则也不会误伤别的字符。
        body = self._about_text().replace("\n", "<br>")
        body = re.sub(
            r"(https?://[^\s<]+)",
            r'<a href="\1">\1</a>',
            body,
        )
        box.setText(body)
        for label in box.findChildren(QLabel):
            label.setOpenExternalLinks(True)
        box.setTextInteractionFlags(Qt.TextInteractionFlag.TextBrowserInteraction)
        box.exec()

    # ========================================================================
    # 文件列表
    # ========================================================================

    def _on_mode_changed(self) -> None:
        """模式切换（硬约束 #8 的模式切换开关）。"""
        training = self.rb_train.isChecked()
        self.option_stack.setCurrentIndex(1 if training else 0)
        self.btn_add_files.setVisible(not training)
        self.btn_add_dirs.setVisible(not training)
        self.btn_add_pairs.setVisible(training)
        # 训练模式下这些控件**灰掉而不是隐藏**：隐藏会改变底栏宽度，
        # 左右两栏的比例就会跟着跳（用户反馈过）。灰掉既能表达"用不到"，
        # 又不改变布局宽度。
        #
        # 具体灰哪些交给 _refresh_output_options_state 统一算 —— 底栏选项
        # 有两个禁用来源（训练模式 / 没勾「输出」），各写各的会互相覆盖。
        self.btn_resume.setEnabled(not training)
        self.btn_only_failed.setEnabled(not training)
        self.btn_clear_failures.setEnabled(not training)
        self._refresh_output_options_state()
        log.info(T("已切换到%s。"), T("训练模式") if training else T("输出模式"))

    def _refresh_output_options_state(self) -> None:
        """统一计算底栏各控件的可用状态（禁用 = 变灰，不改变布局宽度）。

        【为什么必须集中在一处算】底栏选项有两个禁用来源：
          1) 训练模式用不到输出选项；
          2) 没勾「输出」（只写 XMP 不导图）时，后面的输出位置/色彩空间/质量/
             格式/尾缀全都无从谈起。
        两处各写各的 setEnabled，后执行的那个就会把前一个的结论覆盖掉 ——
        实际表现就是"没勾输出却点亮了"或"训练模式下反而亮着"这种自相矛盾。

        “输出”勾选框本身**永远不会因为自己没勾而变灰**，否则用户再也点不回来。

        【置灰与"值还在被读"的关系】置灰只表示"现在不能改"，不代表值被丢弃：
        未勾「输出」时任务仍会读到这些控件的**当前值**去生成 Photoshop 脚本，
        但那个脚本不会被执行（run_photoshop=False），所以对产出没有任何影响。
        真正需要"置灰就必须忽略其值"的只有 _export 子目录那一处
        （见 _collect_output_options 与 _on_export_subdir_toggled）。
        """
        training = self.rb_train.isChecked()
        exporting = self.chk_run_ps.isChecked()
        wants_export = (not training) and exporting

        self.chk_run_ps.setEnabled(not training)
        # 输出位置整块一起灰（picker_output 是复合控件，禁用它会连
        # 标签 / 输入框 / 浏览按钮一起灰），子目录勾选框同理。
        for widget in (self.picker_output, self.chk_export_subdir,
                       self.lbl_color_space, self.cmb_color_space,
                       self.lbl_quality, self._out_suffix_options):
            widget.setEnabled(wants_export)

        # 画质滑块还有第二个禁用来源：无损格式（PNG）下画质设置不参与。
        lossless = is_lossless_format(self._current_export_format())
        self.slider_quality.setEnabled(wants_export and not lossless)
        if wants_export and lossless:
            self.slider_quality.setToolTip(
                TF('{0} 是无损格式，画质设置对它没有影响（文件体积由压缩方式决定）。', self._current_export_format())
            )
        else:
            # 恢复滑块自身的画质说明（极低画质时是警示全文）。
            self.slider_quality.refresh_caption()

    def _on_add_files(self) -> None:
        start = str(self._sources[-1].parent) if self._sources else ""
        paths = choose_raw_files(self, start)
        if paths:
            self._add_sources(paths)

    def _on_add_pairs(self) -> None:
        start = str(self._sources[-1].parent) if self._sources else ""
        paths = choose_xmp_and_raw_pairs(self, start)
        if paths:
            self._add_sources(paths)

    def _on_add_dirs(self) -> None:
        start = str(self._sources[-1].parent) if self._sources else ""
        directory = choose_directory(self, T("选择包含 RAW 的文件夹（会递归扫描子目录）"), start)
        if directory:
            self._add_sources([directory])

    def _add_sources(self, paths: list[Path]) -> None:
        """把路径加入列表（按绝对路径去重）。"""
        existing = {str(p.resolve()).lower() for p in self._sources}
        added = 0
        for path in paths:
            try:
                key = str(path.resolve()).lower()
            except OSError:
                continue
            if key in existing:
                continue
            existing.add(key)
            self._sources.append(path)
            added += 1
            self._append_table_row(path)
        self._update_file_summary()
        log.info(T("已添加 %d 个路径（当前共 %d 个）。"), added, len(self._sources))

    def _append_table_row(self, path: Path) -> None:
        """在文件表里追加一行。

        踩坑记录：这里曾经写成 `elide_middle(name, 70)`，而 `name` 是未定义的变量
        （正确的是 `path.name`）。因为函数参数就叫 `path`，写错成 `name` 时
        Python 不会在导入期报错，只在**运行时**抛 NameError，
        表现为"一添加图片就闪退"——而且异常发生在 Qt 的槽函数里，
        若没接住就成了静默崩溃。
        现在补上了 GUI 级自检（tools/gui_smoke_test.py）来覆盖这类问题。
        """
        row = self.table.rowCount()
        self.table.insertRow(row)
        # 表格列显示文件名（中间省略以适配列宽），完整路径放进 tooltip。
        name_item = QTableWidgetItem(elide_middle(path.name, 70))
        name_item.setToolTip(str(path))
        status_item = QTableWidgetItem(T("待处理"))
        self.table.setItem(row, 0, name_item)
        self.table.setItem(row, 1, status_item)

    def _on_clear_files(self) -> None:
        self._sources.clear()
        self.table.setRowCount(0)
        self._update_file_summary()
        log.info(T("已清空文件列表。"))

    def _update_file_summary(self) -> None:
        supported = " ".join(ext.upper() for ext in RAW_EXTENSIONS)
        # 照片条的数据源 = 「已打开/已添加的图片列表」（`_sources`）。
        # ⚠ 用户 2026-10-18：“有的文件夹里有几千张，一扫软件就炸了” ⇒ 照片条
        #   **不再扫目录**，只显示这里注入的列表（详见 `RawPage.set_strip_sources`）。
        #   挂在这个函数里是因为它是 `_add_sources` / `_on_clear_files` 唯一的汇聚点，
        #   不会漏掉某条增删路径。
        raw_page = getattr(self, "_raw_page", None)
        if raw_page is not None:
            raw_page.set_strip_sources(list(self._sources))
        if not self._sources:
            self.lbl_file_summary.setText(TF('尚未添加文件。支持的后缀：{0}', supported))
            return
        self.lbl_file_summary.setText(
            TF('共 {0} 个路径。支持的后缀：{1}（大小写不敏感，文件夹会递归扫描）', len(self._sources), supported)
        )

    def _set_item_status(self, filename: str, status: str) -> None:
        """按文件名更新表格状态列（主线程调用）。"""
        for row in range(self.table.rowCount()):
            item = self.table.item(row, 0)
            if item is not None and item.toolTip().endswith(filename):
                status_item = self.table.item(row, 1)
                if status_item is not None:
                    status_item.setText(status)
                return

    # ========================================================================
    # 输出目录
    # ========================================================================

    def _on_pick_output_dir(self) -> None:
        directory = choose_directory(self, T("选择输出目录"), self.picker_output.edit.text())
        if directory:
            self.picker_output.edit.setText(str(directory))

    def _on_export_subdir_toggled(self, checked: bool) -> None:
        """勾选「输出到 _export 子目录」后，自定义输出目录框置灰。

        这里是"置灰 + 真正忽略输入框内容"（见 _collect_output_options）：
        只置灰而仍然读取里面的文字，会让勾选看起来生效、实际却被旧路径覆盖，
        这种"控件灰了但代码还在用它的值"是最难排查的一类不一致。
        """
        self.picker_output.edit.setEnabled(not checked)
        self.picker_output.button.setEnabled(not checked)

    # ========================================================================
    # 参数收集
    # ========================================================================

    def _collect_common(self) -> tuple[AdapterLike | None, str]:
        """收集模型与密钥，返回 (adapter, 错误消息)。"""
        spec = self._current_spec()
        if spec is None:
            return None, T("请先在 config/models.yaml 中配置模型（当前未加载）。")

        # 离线调试：必须在**要密钥之前**返回，否则没有可用密钥时会弹出输入框，
        # 把"想在不联网的情况下测试"这件事直接堵死（而这正是它存在的理由）。
        if self.chk_offline.isChecked():
            return build_offline_adapter(spec), ""

        # 优先用输入框里刚填的；否则从 keyring / 环境变量取。
        typed = self.edit_key.text().strip()
        if typed:
            self._key_store.set(spec.key_env, typed)
            self.edit_key.clear()
            self._on_model_changed()

        api_key = self._key_store.get(spec.key_env)
        if not api_key:
            # 硬约束 #3：仅在 keyring 中无值时弹出输入框。
            from PyQt6.QtWidgets import QInputDialog

            text, ok = QInputDialog.getText(
                self,
                T("需要 API 密钥"),
                TF('模型「{0}」需要密钥（账户名 {1}）。\n密钥只会存入系统密钥链，绝不写入任何文件。', spec.label, spec.key_env),
                QLineEdit_EchoMode_Password(),
            )
            if not ok or not text.strip():
                return None, T("未提供 API 密钥，已取消。")
            self._key_store.set(spec.key_env, text.strip())
            self._on_model_changed()
            api_key = text.strip()

        # 预算对象在这里先给一个占位；run_output_mode 会用实际文件数重建。
        adapter = ModelAdapter(spec, api_key, RequestBudget(limit=1))
        return adapter, ""

    def _collect_output_options(self, resume: bool, only_failed: bool) -> OutputOptions:
        output_dir_text = self.picker_output.edit.text().strip()
        # 勾了「输出到 _export 子目录」就说明用户要的是默认规则，忽略输入框里的
        # 残留路径；否则填了就用填的（显式指定永远优先，见 export_dir_for）。
        if self.chk_export_subdir.isChecked():
            output_dir = None
        else:
            output_dir = Path(output_dir_text) if output_dir_text else None
        style_name = self.cmb_style.currentData()
        style_data = load_style_profile(str(style_name)) if style_name else None

        return OutputOptions(
            sources=list(self._sources),
            prompt=self.txt_prompt.toPlainText(),
            style_name=str(style_name) if style_name else None,
            style_data=style_data,
            color_space=self.cmb_color_space.currentText(),
            export_format=self._current_export_format(),
            export_suffix=self._current_export_suffix(),
            ps_quality=self.slider_quality.value(),
            output_dir=output_dir,
            # 勾选框描述的是"非默认行为"，所以这里要取反。
            output_to_source_dir=not self.chk_export_subdir.isChecked(),
            recursive=True,
            resume=resume,
            only_failed=only_failed,
            dry_run=self.chk_offline.isChecked(),
            workers=self.spin_workers.value(),
            max_requests=self.spin_max_requests.value() or None,
            use_cache=self.chk_use_cache.isChecked(),
            prefer_raw_decode=self.chk_high_fidelity.isChecked(),
            dng_sidecar=self.chk_dng_sidecar.isChecked(),
            run_photoshop=self.chk_run_ps.isChecked(),
        )

    # ========================================================================
    # 开始 / 停止
    # ========================================================================

    def _confirm_low_quality(self, quality: int) -> bool:
        """弹一次极低画质确认框；返回 True 表示用户确认继续。

        为什么不用 QMessageBox.warning 的默认 Yes/No：那套按钮文字来自 Qt 的
        翻译文件，本程序没有加载中文翻译，会显示成英文 Yes/No，
        与全中文界面不一致。因此显式建按钮。

        默认按钮刻意设为「返回修改质量」：用户直接回车不会误放行，
        想继续必须刻意去点「仍然使用」。
        """
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle(T("确认极低画质"))
        box.setText(describe_low_quality_warning(quality))
        btn_continue = box.addButton(T("仍然使用（继续）"),
                                     QMessageBox.ButtonRole.AcceptRole)
        btn_back = box.addButton(T("返回修改质量"),
                                 QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(btn_back)
        box.exec()

        if box.clickedButton() is btn_continue:
            # 用户知情后仍选择继续：必须留痕，事后查日志能看出这是有意为之，
            # 而不是程序算错了档位。
            log.warning(T("用户确认按极低画质（PS 刻度 %d）继续导出。"), quality)
            return True

        log.warning(T("用户在极低画质确认框里选择返回，本次导出已取消。"))
        return False

    def _on_start(self, *, resume: bool, only_failed: bool) -> None:
        if self._worker is not None and self._worker.isRunning():
            QMessageBox.information(self, T("任务进行中"), T("已有任务正在运行，请先停止或等待完成。"))
            return

        if not self._sources:
            QMessageBox.warning(self, T("未添加文件"), T("请先点击「添加照片」或「添加文件夹」。"))
            return

        training = self.rb_train.isChecked()
        style_name_value = self.edit_style_name.text().strip()
        if training and not style_name_value:
            QMessageBox.warning(
                self, T("需要风格命名"), T("训练模式需要给风格起个名字（用于保存 style_profile.json）。")
            )
            return

        adapter, error = self._collect_common()
        if adapter is None:
            QMessageBox.warning(self, T("无法开始"), error)
            self.log_panel.append(error, logging.WARNING)
            return

        # 极低画质必须显式确认一次，不允许静默放行。
        # 放在这里而不是滑块里，有两个原因：
        #   1. 滑块拖动会逐档经过这些值，在那里弹框会让控件无法使用；
        #   2. 这里一次任务只问一次，正好符合"确认"的语义。
        # 训练模式不产出 JPG，与画质无关，所以跳过。
        if not training and is_very_low_quality(self.slider_quality.value()):
            if not self._confirm_low_quality(self.slider_quality.value()):
                return

        # 真正要用 exiftool 之前补一次探测：启动时若只是**超时**，
        # 到这一步机器已经静下来了，这次几乎都能成功（见 _ensure_exiftool_ready）。
        self._ensure_exiftool_ready()

        # Photoshop 同理，而且更常见：用户往往是"用了一次→发现没装 PS→装上→马上再跑"。
        # 不在这里重探的话，他会看到"装了 Photoshop 还是说没检测到"（真实反馈）。
        self._ensure_photoshop_ready()

        self._set_running(True)
        self._reset_progress()

        if training:
            opts = TrainOptions(
                recursive=True,
                use_cache=self.chk_use_cache.isChecked(),
                prefer_raw_decode=self.chk_high_fidelity.isChecked(),
                workers=self.spin_workers.value(),
            )
            style_name = self.edit_style_name.text().strip()
            sources = list(self._sources)
            exiftool = self._exiftool

            def job(callbacks: JobCallbacks, cancel_event: threading.Event) -> TrainResult:
                pairs = discover_pairs(sources, recursive=opts.recursive)
                log.info(T("发现 %d 个训练样本对。"), len(pairs))
                return run_train_mode(
                    pairs,
                    opts,
                    adapter=adapter,
                    exiftool=exiftool,
                    callbacks=callbacks,
                    style_name=style_name,
                    cancel_event=cancel_event,
                )

            worker: OutputWorker | TrainWorker = TrainWorker(job, self)
            worker.sig_finished.connect(self._on_train_finished)
        else:
            opts = self._collect_output_options(resume=resume, only_failed=only_failed)
            job_state = self._job_state
            exiftool = self._exiftool

            def job(callbacks: JobCallbacks, cancel_event: threading.Event) -> OutputResult:
                return run_output_mode(
                    opts,
                    adapter=adapter,
                    exiftool=exiftool,
                    job_state=job_state,
                    callbacks=callbacks,
                    cancel_event=cancel_event,
                )

            worker = OutputWorker(job, self)
            worker.sig_finished.connect(self._on_output_finished)

        # 管线日志**不再**单独接到面板：它现在通过日志系统（文件 handler +
        # UiLogSignalHandler）同时进文件与面板，两处一致（见 workers._emit_log）。
        # 以前只接 sig_log → 面板，于是文件日志里没有任何管线消息 ——
        # 实测踩到：3 个文件被永久跳过，日志里连“跳过”都没有。
        worker.sig_progress.connect(self._on_progress)
        worker.sig_stage.connect(self.lbl_stage.setText)
        worker.sig_item.connect(self._set_item_status)
        worker.sig_error.connect(self._on_worker_error)
        worker.finished.connect(lambda: self._set_running(False))

        self._worker = worker
        mode = T("训练模式") if training else T("输出模式")
        log.info("=" * 72)
        # 把本次的运行模式说清楚。用户曾被"跳过已完成的文件"搞糊涂过，
        # 所以这里不写含糊的"（续跑）"，而是直接说明会不会重新请求 API。
        if training:
            mode_note = ""
        elif only_failed:
            mode_note = T("（只跑失败：其余一律跳过）")
        elif resume:
            mode_note = T("（续跑：跳过已完成的文件，不重复请求 API）")
        else:
            mode_note = T("（全量：已完成的文件也会重新请求 API）")
        log.info(T("开始%s%s"), mode, mode_note)
        worker.start()

    def _on_stop(self) -> None:
        if self._worker is not None and self._worker.isRunning():
            self._worker.stop()
            self.btn_stop.setEnabled(False)
            self.lbl_stage.setText(T("正在停止…"))

    def _set_running(self, running: bool) -> None:
        self.btn_start.setEnabled(not running)
        self.btn_resume.setEnabled(not running and not self.rb_train.isChecked())
        self.btn_only_failed.setEnabled(not running and not self.rb_train.isChecked())
        self.btn_clear_failures.setEnabled(not running and not self.rb_train.isChecked())
        self.btn_add_files.setEnabled(not running)
        self.btn_add_dirs.setEnabled(not running)
        self.btn_add_pairs.setEnabled(not running)
        self.btn_clear_files.setEnabled(not running)
        self.btn_stop.setEnabled(running)
        self.btn_recheck.setEnabled(not running)

    # --- 完成回调（均在主线程） --------------------------------------------

    def _reset_progress(self) -> None:
        """进度归零（任务开始 / 没有总任务时）。

        动画也要停掉：从 100% 往回"倒放"看起来像进度在倒退，
        比直接归零更让人困惑。
        """
        if self._progress_anim is not None:
            self._progress_anim.stop()
        self._progress_target = 0
        self.progress.setValue(0)
        self.lbl_progress_text.setText("0%")
        self.progress.setToolTip("")
        self.lbl_progress_text.setToolTip("")

    def _animate_progress_to(self, percent: int) -> None:
        """把进度条平滑推到 percent（200ms 缓动）。

        每次先停上一段、从**当前显示值**接着走：直接 setValue 会在
        大跨步时"跳一下"，而 stop + 重定向就是标准的平滑跟随。
        """
        if self._progress_anim is None:
            self._progress_anim = QPropertyAnimation(self.progress, b"value", self)
            self._progress_anim.setDuration(200)
            self._progress_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        current = self.progress.value()
        if current == percent:
            return
        self._progress_anim.stop()
        self._progress_anim.setStartValue(current)
        self._progress_anim.setEndValue(percent)
        self._progress_anim.start()

    def _on_progress(self, done: int, total: int) -> None:
        if total <= 0:
            self._reset_progress()
            return
        # 钳制在这里一次完成（判定语义，与动画无关；自检断言看 _progress_target）：
        # done>total（去重后可能发生）→ 100；done<0 → 0。
        percent = max(0, min(100, int(done * 100 / total)))
        self._progress_target = percent
        count = TF('{0} / {1}', done, total)
        self.progress.setToolTip(count)
        self.lbl_progress_text.setToolTip(count)
        self.lbl_progress_text.setText(TF('{0}%', percent))
        self._animate_progress_to(percent)

    def _set_stage_state(self, text: str, state: str) -> None:
        """把阶段文字设成醒目的状态样式（加粗 + 语义色）。

        为什么需要：原来只是把一个小标签从「正在…」改成「已完成」，
        字号与颜色都不变，用户根本注意不到（真实反馈过）。
        """
        self.lbl_stage.setText(text)
        self._stage_state = state
        color = stage_state_color(state)
        self.lbl_stage.setStyleSheet(
            TF('color: {0}; font-weight: bold;', color) if color else ""
        )

    def _show_completion_dialog(self, result: OutputResult) -> None:
        """处理结束后弹一次汇总对话框。

        为什么用对话框而不是只刷日志：批量任务结束时用户往往已经切到别的窗口，
        日志区的变化根本看不到。对话框是唯一"一定会被看见"的提示。

        手动出片的详细指引放进 setDetailedText（折叠区）而不是正文，
        这样正文保持简短可读，需要时展开即可，不用连弹两个对话框。
        """
        if result.stopped:
            title = T("已停止")
            icon = QMessageBox.Icon.Warning
        elif result.failed:
            title = T("处理结束（有失败）")
            icon = QMessageBox.Icon.Warning
        else:
            title = T("处理完成")
            icon = QMessageBox.Icon.Information

        # summary_text() 已经包含输出目录 / Photoshop 状态 / Token 用量 / 请求预算，
        # 这里只补一条它没有的：日志到底写在哪。
        lines = [result.summary_text()]
        if result.ps_log_path:
            lines.append(TF('详细日志：{0}', result.ps_log_path))

        # 判定只在 _on_output_finished 里做一次，这里直接复用，
        # 避免两处各写一遍条件而慢慢分叉。
        needs_manual = self._manual_export_needed

        box = QMessageBox(self)
        box.setIcon(icon)
        box.setWindowTitle(title)
        box.setText("\n".join(lines))
        if needs_manual:
            # 传真实路径，指引里才能给出"日志在哪"而不是一句占位文字。
            box.setDetailedText(
                photoshop.manual_guidance(
                    result.script_dir,
                    log_path=result.ps_log_path,
                    jsx_path=result.jsx_path,
                )
            )
        open_btn = None
        if self._last_output_dir is not None:
            open_btn = box.addButton(T("打开输出目录"), QMessageBox.ButtonRole.ActionRole)
        # 只有"需要手动补跑"时才给脚本目录按钮：平时那个目录对用户没有意义，
        # 多一个按钮只会让人犹豫该点哪个。
        script_btn = None
        if needs_manual and self._last_script_dir is not None:
            script_btn = box.addButton(T("打开脚本目录"), QMessageBox.ButtonRole.ActionRole)
        box.addButton(T("确定"), QMessageBox.ButtonRole.AcceptRole)
        box.exec()
        clicked = box.clickedButton()
        if open_btn is not None and clicked is open_btn:
            self._on_open_output()
        elif script_btn is not None and clicked is script_btn:
            self._on_open_script()

    def _on_output_finished(self, result: OutputResult) -> None:
        if result.stopped:
            self._set_stage_state(T("已停止（已完成的已保留）"), "stopped")
        elif result.failed:
            self._set_stage_state(TF('完成，但有 {0} 张失败', result.failed), "failed")
        else:
            self._set_stage_state(TF('全部完成（{0} 张）', result.done), "ok")
        # 走 logger 而不是只 append 面板：这一行是**事后排查的唯一线索**
        # （用户回头问“为什么少处理了几张”时，日志里必须有这张清单）。
        log.info("%s", result.summary_text())

        if result.warnings:
            log.warning(T("本次共有 %d 条告警，请查看上方日志或日志文件。"), len(result.warnings))

        stats = self._job_state.stats()
        if stats["failed"]:
            rows = self._job_state.failure_summary()
            preview = "；".join(
                TF('{0}({1} 次{2})', Path(path).name, count, T(', 永久跳过') if perm else '')
                for path, count, _err, perm in rows[:5]
            )
            log.warning(
                T("失败清单（最多显示 5 条）：%s。同一文件累计失败 %d 次将永久跳过"
                "（**任何模式下都不会再处理**），可用「清除失败记录」重置。"),
                preview,
                MAX_ATTEMPTS_PER_FILE,
            )

        if result.jsx_path:
            self._last_output_dir = result.export_dir
            self._last_script_dir = result.script_dir
        self.btn_open_output.setEnabled(self._last_output_dir is not None)
        self.btn_open_script.setEnabled(self._last_script_dir is not None)

        # 自动导出没成功 = 用户需要手动补跑 → 脚本目录要留着，
        # 完成对话框里也要直接给出打开它的按钮。
        # 手动跑导出必须用刚生成的 manifest，不能沿用上一次的（内容早已不同）。
        # 只看结构化字段，**不看文案**：
        # 失败时的状态文本是"完成（成功 0/1，失败 1）"，含"成功"二字，
        # 用子串匹配会把判断骗反，进而把唯一能看原因的 runs/ 目录删掉。
        self._manual_export_needed = bool(
            result.ps_ok is False and not result.stopped and result.script_dir
        )

        # 完成提示必须醒目：小标签的变化用户注意不到（真实反馈过）。
        self._show_completion_dialog(result)

    def _on_train_finished(self, result: TrainResult) -> None:
        if result.stopped:
            # 用户自己按的停止：不是失败，不需要他查日志；只需告诉他风格没保存。
            self._set_stage_state(T("已停止（风格未保存）"), "stopped")
            self.log_panel.append(
                T("训练已停止：**不会再发送请求，风格档案未保存**（磁盘上是原来的那份）。"),
                logging.WARNING,
            )
            return

        if result.profile is None:
            # 训练失败时不能显示"训练完成"：磁盘上留着上一版的风格文件，
            # 用户很容易以为训练生效了，然后奇怪"为什么风格一点没变"
            #（实测踩到：44 个样本的归纳请求读超时，风格文件还是两天前那份）。
            self._set_stage_state(T("训练失败（风格未保存）"), "failed")
            self.log_panel.append(
                T("训练失败：**风格档案未保存**（磁盘上仍是上一版，"
                  "直接用它跑输出不会带上这次的样本）。"),
                logging.ERROR,
            )
            return

        self._set_stage_state(T("训练完成"), "ok")

        if result.usage:
            # 与输出模式一样把用量摆出来：一次归纳要把全部样本的参数明细 + 缩略图
            # 一次发上去，是单次最贵的一发 —— 以前这一发在日志里完全看不到花费。
            self.log_panel.append(TF('训练用量：{0}', result.usage), logging.INFO)

        self.log_panel.append(
            TF('风格档案已生成：样本 {0} 个，统计字段 {1} 个，风格规则 {2} 条，排除字段 {3} 个。', result.sample_count, len(result.profile.get('param_ranges') or {}), len(result.profile.get('text_rules') or []), len(result.profile.get('ignore_fields') or [])),
            logging.INFO,
        )
        if result.saved_path:
            self.log_panel.append(TF('保存位置：{0}', result.saved_path), logging.INFO)
            self._reload_styles()
            index = self.cmb_style.findText(str(result.profile.get("name") or ""))
            if index >= 0:
                self.cmb_style.setCurrentIndex(index)

        if result.insufficient_samples:
            QMessageBox.warning(
                self,
                T("样本不足"),
                TF('样本不足，结果可能不稳定。\n建议至少提供 {0} 个样本后重新训练。', TRAIN_MIN_SAMPLES_WARN),
            )

    def _on_worker_error(self, message: str) -> None:
        self.lbl_stage.setText(T("出错"))
        self.log_panel.append(message, logging.ERROR)
        # 正文只放首行摘要，完整报错（可能上千字符）放「显示详情」折叠区：
        # 长文直接进正文会把对话框撑得又宽又乱。
        first_line = message.strip().split("\n", 1)[0]
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Critical)
        box.setWindowTitle(T("任务出错"))
        box.setText(first_line)
        box.setDetailedText(message)
        box.exec()

    # ========================================================================
    # 辅助按钮
    # ========================================================================

    def _on_clear_failures(self) -> None:
        """清除失败记录（硬约束 #18 的逃生舱）。"""
        rows = self._job_state.failure_summary()
        if not rows:
            QMessageBox.information(self, T("无需清除"), T("当前没有失败记录。"))
            return
        permanent = sum(1 for _p, _c, _e, perm in rows if perm)
        answer = QMessageBox.question(
            self,
            T("确认清除"),
            TF('将清除 {0} 条失败记录（其中 {1} 条已永久跳过）。\n清除后这些文件会重新进入待处理队列。是否继续？', len(rows), permanent),
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        count = self._job_state.clear_failures()
        # 这是用户可感知的状态变更（直接决定下一跑会不会重试那些文件），
        # 因此进日志系统而不是只发面板——事后对账时以日志为准。
        log.info(T("已清除 %d 条失败记录（用户操作：日志 → 清除失败记录）。"), count)

    def _on_clear_cache(self) -> None:
        cache = ThumbCache()
        count, total = cache.stats()
        if count == 0:
            QMessageBox.information(self, T("无需清除"), T("缩略图缓存为空。"))
            return
        answer = QMessageBox.question(
            self,
            T("确认清除缩略图缓存"),
            TF(
                "将删除 {0} 个缓存文件（约 {1} MB）。\n"
                "清除后下次运行需要重新提取并压缩缩略图（更慢，但结果不变）。是否继续？",
                count,
                f"{total / 1024 / 1024:.1f}",
            ),
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        removed = cache.clear()
        self.log_panel.append(TF('已清除缩略图缓存（{0} 个文件）。', removed), logging.INFO)

    def _on_open_output(self) -> None:
        if self._last_output_dir is not None:
            self._open_path(self._last_output_dir)

    def _on_open_script(self) -> None:
        """打开本次运行的脚本目录（manifest / jsx / bat 都在里面）。

        _open_path 会先 mkdir 再 startfile，所以目录被清掉也不会报错——
        但那样用户会看到一个空目录且完全不知道发生了什么，
        所以这里先自己判一次并说清楚原因。
        """
        if self._last_script_dir is None:
            return
        if not self._last_script_dir.is_dir():
            self.log_panel.append(
                TF('脚本目录已不存在（退出时已自动清理）：{0}\n需要手动补跑导出的话，请重新跑一次，并在关闭程序之前完成。', self._last_script_dir),
                logging.WARNING,
            )
            return
        self._open_path(self._last_script_dir)

    def _open_path(self, path: Path) -> None:
        """用资源管理器打开目录（Windows 专用）。"""
        try:
            path.mkdir(parents=True, exist_ok=True)
            os.startfile(str(path))  # type: ignore[attr-defined]  # 仅 Windows 有
        except Exception as exc:
            # 同时进文件日志："点菜单没反应"这类反馈靠界面面板事后是查不到的。
            log.warning(T("无法打开目录 %s：%s"), path, exc)
            self.log_panel.append(TF('无法打开目录 {0}：{1}', path, exc), logging.WARNING)

    # ========================================================================
    # 生命周期
    # ========================================================================

    def _detach_menu_filters(self) -> None:
        """关窗前摘掉下拉右键的事件过滤器。

        【为什么必须显式摘 —— 实测数据】把右键菜单装到第三个下拉（「连接」）之后，
        `tools/menu_crash_probe.py open` 在 8 次里有 3 次以 0xC0000005 结束，
        而且发生在**窗口关闭后的进程收尾阶段**（stdout 里 PROBE_OK 已经打出来了）；
        不装那个过滤器时 6/6 次退出码都是 0。

        过滤器是以 combo 为 C++ 父对象的 QObject：窗口销毁时 C++ 侧先把它删掉，
        而 Python 侧（self._menu_filters 里的引用）还活着 —— 收尾阶段一旦碰到
        已被销毁的 QObject 包装，就是访问冲突（本项目的老朋友，见
        _ComboItemMenuFilter 的文档字符串）。
        显式 removeEventFilter + 脱离父子关系，把这个顺序问题消掉。
        """
        for flt in list(getattr(self, "_menu_filters", [])):
            try:
                combo = getattr(flt, "_combo", None)
                targets = []
                if combo is not None:
                    view = combo.view()
                    targets = [view, view.viewport(), combo]
                for target in targets:
                    target.removeEventFilter(flt)
                flt.setParent(None)     # 交给 Python 管理，避免 C++ 父先被销毁
            except RuntimeError:
                pass                    # 底层对象已经没了：忽略
        self._menu_filters = []

    def closeEvent(self, event) -> None:  # noqa: N802  （Qt 接口）
        """关闭窗口时安全收尾：请求停止并等待线程结束。

        不等待就直接退出会导致 QThread 被销毁时仍在运行，
        Qt 会打印 "QThread: Destroyed while thread is still running"
        并可能直接崩溃。
        """
        # 先摘掉事件过滤器（见 _detach_menu_filters 的实测说明）
        self._detach_menu_filters()

        forced_close = False
        if self._worker is not None and self._worker.isRunning():
            self._worker.stop()
            if not self._worker.wait(15000):
                forced_close = True
                self.log_panel.append(
                    T("工作线程未能在 15 秒内退出（可能正在等待网络响应），将强制关闭。"),
                    logging.WARNING,
                )

        # 模型列表拉取线程同样要等：它以窗口为 parent，窗口一销毁，
        # C++ 侧对象先没，Python 侧还在跑的 QThread 就变成
        # “Destroyed while thread is still running”（实测过这类原生崩溃）。
        # 它的 run() 是一次轻量 HTTP GET，最多等 8 秒。
        for fetch in list(self._models_fetch_workers):
            if fetch.isRunning() and not fetch.wait(8000):
                log.warning(T("模型列表拉取线程未在 8 秒内结束，关闭时不再等待。"))

        # 强制关闭时不清理：此时工作线程还活着，Photoshop 可能正在导出、
        # 正往本次运行的脚本目录里写日志。那种状态下删文件既是干扰，
        # 也可能把唯一能解释失败原因的日志删掉。
        self._cleanup_on_exit(
            skip_reason=T("工作线程未正常退出，跳过清理以免干扰仍在进行的导出")
            if forced_close
            else None
        )
        super().closeEvent(event)

    def _cleanup_on_exit(self, skip_reason: str | None = None) -> None:
        """退出前清掉本次会话产生的临时文件。

        清理范围与安全边界见 acb/cleanup.py 的模块注释（白名单 + 根锚定 +
        拒绝链接）：缩略图缓存、XMP 中转临时文件、本程序每次运行的脚本目录
        （manifest.json / export_batch.jsx / run_export.bat 与 Photoshop 日志）。
        **风格档案 / 断点记录 / 模型配置 / 用户照片一律不动。**

        整体包在 try 里：关闭流程绝不能因为清理失败而卡住或弹错。
        """
        if skip_reason:
            log.warning(T("退出清理：%s"), skip_reason)
            return
        try:
            # 本次导出**没成功**时保留脚本目录：用户可能还要双击
            # run_export.bat 手动补跑，把脚本删掉等于断了他的后路。
            # 成功时不保留 —— 脚本已经跑完，留着只是垃圾。
            keep = (
                self._last_script_dir
                if self._manual_export_needed and self._last_script_dir is not None
                else None
            )
            report = cleanup.cleanup_session_junk(keep_run_dir=keep)
            if report.touched or report.errors:
                level = logging.WARNING if report.errors else logging.INFO
                message = TF('退出清理：{0}', report.describe())
                log.log(level, message)
                self.log_panel.append(message, level)
            # 必须在最后调用：它会关掉日志 handler（见该函数注释）。
            cleanup.delete_app_logs(report)
        except Exception as exc:  # noqa: BLE001 - 关闭阶段不能抛
            log.warning(T("退出清理出错（已忽略，不影响关闭）：%s"), exc)


def QLineEdit_EchoMode_Password():
    """延迟导入 QLineEdit 的密码回显枚举。

    单独抽成函数，避免在模块导入期就把 QtWidgets 的枚举取出来
    （在某些 PyQt6 版本 + 打包组合下，模块级枚举访问会因绑定顺序问题失败）。
    """
    from PyQt6.QtWidgets import QLineEdit as _QLineEdit

    return _QLineEdit.EchoMode.Password


class _ComboItemMenuFilter(QObject):
    """下拉列表里右键 → 弹出「置顶 / 删除」菜单（用事件过滤器实现）。

    【为什么不直接用 `customContextMenuRequested` 信号】这是付出过一次闪退代价的结论。

    走信号那条路时，Qt 会先把右键事件走完它**自己**的弹窗处理：QComboBox 的下拉
    是一个 Qt::Popup，身上带着鼠标/键盘 grab；而我们紧接着要在同一段调用里再弹一个
    菜单（无论 `QMenu.exec()` 还是 `popup()`），两个 popup 的 grabs 就会撞在一起 ——
    实测直接报 **0xC0000005 访问冲突**。进程是被系统直接终止的，Python 层根本没
    机会记日志，所以现象是"右键一下就毫无征兆地消失"，日志里一行都没有。

    事件过滤器可以直接 **return True 把事件吃掉**：Qt 的默认弹窗处理根本不会发生，
    之后再把菜单推迟到下一轮事件循环里弹，两条路不再交叉。

    踩坑提示：这个崩溃**无法用"直接调函数"式的测试复现**（手动 emit 信号不崩），
    必须是真实的事件派发才行 —— 所以对应的回归守卫是
    `tools/menu_crash_probe.py`（在**子进程**里发真实 QContextMenuEvent，看退出码）。
    """

    def __init__(self, window: "MainWindow", combo: QComboBox, kind: str) -> None:
        super().__init__(combo)
        self._window = window
        self._combo = combo
        self._kind = kind

    def eventFilter(self, obj, event):  # noqa: N802  （Qt 接口）
        # QComboBox 的弹窗容器把"在条目上**松开**鼠标"当成"选中这一项"，
        # 于是自己调 hidePopup() —— **右键也一样**。
        # 用户反馈的"右键后选项列表缩回去"就是这个，跟我们的代码无关，是 Qt 的行为。
        # （排查启示：只发一个 ContextMenu 事件是复现不出来的，
        #   必须补上真实的 MouseButtonPress / Release —— 上一版探针就漏了这两个，
        #   于是"修复"了一个根本没被观察到的现象。）
        # 所以把右键的按下/松开也吃掉，容器收不到就不会收列表。
        # 注：ContextMenu 事件是操作系统合成的，不依赖 Qt 的鼠标事件，
        # 所以吃掉它们不会影响右键菜单本身。
        if event.type() in (QEvent.Type.MouseButtonPress,
                            QEvent.Type.MouseButtonRelease):
            return isinstance(event, QMouseEvent) and event.button() == Qt.MouseButton.RightButton

        if event.type() != QEvent.Type.ContextMenu:
            return False

        if obj is self._combo:
            # 下拉未展开时在下拉框本身上右键：作用在当前选中项（省一次展开）
            row = self._combo.currentIndex()
            global_pos = self._combo.mapToGlobal(event.pos())
        else:
            row, global_pos = self._row_at_event(event)
            if row < 0:
                # 点在条目之间的空白处：吃掉事件但不弹菜单，
                # 免得莫名其妙作用到别的条目上
                return True

        QTimer.singleShot(
            0, lambda: self._window._open_item_menu(
                self._combo, self._kind, row, global_pos
            )
        )
        return True          # 吃掉事件：Qt 不再走它自己的弹窗处理

    def _row_at_event(self, event) -> tuple[int, object]:
        """把弹窗里的右键位置换算成 (行号, 屏幕坐标)。行号 -1 表示没点在条目上。"""
        view = self._combo.view()
        pos = event.pos()
        index = view.indexAt(pos)
        if not index.isValid():
            return -1, None
        return index.row(), view.viewport().mapToGlobal(pos)


def _install_exception_guard(window: "MainWindow") -> None:
    """把"槽函数里未捕获的 Python 异常"从"直接闪退"变成"可读的报错弹窗"。

    为什么必须装这个（这是本项目真实踩过的坑）：
        PyQt ≥ 5.5 的默认行为是——当 Python 异常逃逸出 Qt 槽函数时，
        PyQt 先打印 traceback，然后调用 qFatal() **直接终止进程**。
        于是用户看到的是"程序毫无征兆地消失"，而不是一个能读的错误。

        真实案例：main_window._append_table_row 里误用了未定义变量
        （`elide_middle(name, 70)` 应为 `path.name`），导致"一添加图片就闪退"，
        栈顶只留下一行孤零零的 NameError。定位成本极高，而它本可以是一个弹窗。

        修复方式：替换 sys.excepthook（PyQt 会调用它，替换后不再走 qFatal）。
        同时替换 threading.excepthook：工作线程里的未捕获异常原本也只是
        静默打印到 stderr，GUI 模式下 stderr 不可见，等于丢失。

    注意：这只影响 Python 层的异常。程序自身的错误处理（失败记账、
    failed.json、逐张 try/except）不受影响——它们本来就该被捕获。
    这里是最后一道安全网，用来兜住"我没预料到的编程错误"。
    """

    def handle(exc_type, exc_value, exc_tb) -> None:
        # Ctrl+C 保持默认行为（正常打印），不弹窗打断调试。
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc_value, exc_tb)
            return

        detail = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        log.error(T("界面回调发生未捕获异常（已拦截，程序继续运行）：\n%s"), detail)

        try:
            box = QMessageBox(window)
            box.setIcon(QMessageBox.Icon.Critical)
            box.setWindowTitle(T("发生内部错误（程序未退出）"))
            box.setText(
                TF('界面里出现未预期的错误（已拦截，程序继续运行）：\n{0}: {1}\n完整调用栈在日志文件里；详见「显示详情」。', exc_type.__name__, exc_value)
            )
            box.setDetailedText(detail)
            box.exec()
        except Exception:
            # 连弹窗都失败（例如 Qt 已在销毁过程中）时，至少日志里已经留下了记录。
            pass

    sys.excepthook = handle

    def threading_handle(args) -> None:
        handle(args.exc_type, args.exc_value, args.exc_traceback)

    threading.excepthook = threading_handle  # type: ignore[assignment]


def language_restart_prompt(language: str) -> tuple[str, str, str, str]:
    """「重启后生效」提示框的四段文案：(标题, 正文, 立即重启, 稍后)。

    ⚠ 全部用**目标语言**，不看当前界面语言 —— 用户 2026-09-26 明确要求：
      切到 English 时两个按钮要是 "Restart now / Later"，切回简体中文时要是中文。
      唯一例外是语言名本身（"简体中文" / "English" 恒定不译，见 LANGUAGE_CHOICES）。

    抽成模块级函数是为了让 GUI 自检能直接断言它（模态框 exec() 会把自检卡住）。
    """
    name = i18n.language_display_name(language)
    return (
        T_in(language, "界面语言"),
        TF_in(language,
              "界面语言已改为 {0}，重新启动后生效。\n\n"
              "点「立即重启」后本程序会自动关闭并重新打开；通常几秒，\n"
              "若系统此刻较忙（或刚退出旧进程）可能要十几秒，请稍候。",
              name),
        T_in(language, "立即重启"),
        T_in(language, "稍后"),
    )


def restart_command() -> tuple[str, list[str]]:
    """"立即重启"要执行的命令行（打包与开发两种跑法）。

    · 打包后（PyInstaller）：`sys.frozen` 为真，直接重新执行 exe，无参数；
    · 开发时：用当前解释器重新跑入口脚本（`sys.argv[0]`，正常就是 app.py）。

    抽成模块级函数是为了让自检能单独验它（不去真的起进程）。
    """
    if getattr(sys, "frozen", False):
        return sys.executable, []
    script = Path(sys.argv[0]).resolve()
    return sys.executable, [str(script)]


def _qt_argv(argv: list[str]) -> list[str]:
    """把 argv 里**属于我们自己**的同名选项摘掉，再交给 Qt。

    【为什么 —— 实测撞到的】`QApplication` 会自己先解析 `-style` / `--style`
    （Qt 的风格选项），而 `--style` 正好是**我们的**风格名选项。GUI 模式下
    两者同名，Qt 会把风格名当成 Qt 风格去加载，于是控制台上出现
    `QApplication: invalid style override 'AI自主决策' passed, ignoring it.`
    —— 用户看到的是"程序对我的参数报了句看不懂的警告"。

    只摘我们自己那几个与 Qt 撞名的键（当前只有 `--style`），
    Qt 自己的单横线选项（`-style Fusion` / `-platform offscreen`）照旧可用。
    """
    out = [argv[0]] if argv else []
    skip_next = False
    for item in argv[1:]:
        if skip_next:
            skip_next = False
            continue
        if item == "--style":
            skip_next = True       # 连它的值一起摘掉
            continue
        if item.startswith("--style="):
            continue
        out.append(item)
    return out


def run_app(argv: list[str] | None = None) -> int:
    """程序化启动入口（供 app.py 调用）。"""
    from PyQt6.QtWidgets import QApplication

    # AppUserModelID 必须在**创建 QApplication 之前**设：Windows 用它决定
    # "哪些窗口属于同一个应用"与任务栏上显示谁的图标，设晚了对本进程已建的窗口不生效。
    set_app_user_model_id()
    app = QApplication(_qt_argv(argv if argv is not None else sys.argv))
    app.setApplicationName("Auto Color Diffusion")
    # 给 QApplication 也装一份图标：窗口没建出来之前弹出的对话框
    #（以及任务栏预览）会取它。取不到就跳过 —— 缺图标不该拦住启动。
    app_icon = load_app_icon()
    if app_icon is not None:
        app.setWindowIcon(app_icon)
    # 中文化 Qt 自带文案（输入框右键菜单、QInputDialog 的 OK/Cancel 等）。
    # 必须在构造窗口之前装：窗口构造时就会建出输入框，菜单文案在弹出时才取，
    # 但确定/取消这类被缓存的文案要早装才不会漏。
    # 语言在装翻译之前定下来（正常路径由 app.py 调过；这里兜底是因为
    # run_app 也可能被别的入口直接调用）。
    i18n.init_language_from_preferences()
    configure_qt_translations(app)
    window = MainWindow()
    # 必须在 show() 之前安装：否则首次交互时抛出的异常仍会走 qFatal 闪退。
    _install_exception_guard(window)
    # 玻璃背景（DWM Acrylic + 逐像素透明 + CompositionMode_Source 薄纱）：
    # 在 show() 之前开。开不成 DWM 也**照样是玻璃**（自绘背景）。
    # ⚠ 它内部会创建原生窗口，所以必须在 set_app_user_model_id() 之后调。
    window._enable_glass()
    window.show()
    # 原生标题栏也套进主题（C1，UI_DESIGN.md §4.2）—— 必须在窗口句柄存在之后调。
    window._apply_window_chrome()
    code = app.exec()
    # 退出前**先显式销毁窗口**，再拆全局装饰（顺序有讲究，2026-10-17 实测）：
    #   CPython 退出时"局部变量 window 与 app 谁先析构"没有保证。一旦 QApplication
    #   先走，窗口里按钮上的图标（QPixmap / QIcon）会在 GUI 单例已销毁之后才释放
    #   ⇒ 0xC0000005（`tools/menu_crash_probe.py` 从"PROBE_OK 之后崩"坐实；
    #   显式销毁后 8/8 干净）。装了左侧模式胶囊之后窗口的图标对象变多，这条顺序
    #   问题才稳定暴露，所以在这里钉死：窗口先走，全局装饰后拆。
    try:
        window.setParent(None)
        window.deleteLater()
        from PyQt6.QtCore import QCoreApplication

        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
    except Exception:      # noqa: BLE001 - 收尾失败不该挡住退出
        pass
    # 退出前把全局装饰（水滴过滤器 / 自绘样式）拆干净：
    # 不拆时解释器退出可能 0xC0000005（见 widgets.shutdown_ui 的说明）。
    shutdown_ui(app)
    return code
