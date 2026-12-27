"""用户壁纸（外观 → 添加壁纸）：给液态玻璃提供「可折射的风景」。

【为什么需要它 —— 实测结论】
折射是**位移**，背景越平越看不出来。在本项目自己那 4 团极淡的环境色斑上实测：
band 28 / strength 24 的边缘折射差值只有 **0.40 灰阶** —— 也就是说
"折射看不见"的主因是**背景没有内容**，不是强度不够。用户自己的照片在 10–40px
尺度上天生有结构，所以「添加壁纸」才是液态感的根（用户 2026-10-11 选定的 A+C 方案）。

【存放策略】
**复制**进应用数据目录，不引用原路径 —— 原文件被移动/删除后背景不会"花掉"。
存进来之前先按 MAX_SIDE 缩一次：省磁盘，也省每次建背景的内存。

【没有壁纸时】由 `widgets.build_backdrop` 走 A 档（把环境色斑做到"能看出来"）。
"""
from __future__ import annotations

import shutil
from pathlib import Path

from PyQt6.QtCore import QSize, Qt
from PyQt6.QtGui import QImage, QImageReader

from ..i18n import T, TF
from ..logging_setup import get_logger
from ..paths import data_root

log = get_logger("ui.wallpaper")

# 支持的图片后缀（QFileDialog 的筛选器与目录扫描共用一处，避免两处不一致）
IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".tif", ".tiff")
# 存进来的最大边长：4K 壁纸缩到 2560 已经足够（它只会被模糊后当背景用）
MAX_SIDE = 2560


def _smooth_halve_to(image: QImage, limit: int) -> QImage:
    """把图**逐级平滑减半**收到 `limit` 以内：每步缩比 ≤2，避免 aliasing。

    ⚠ 为什么不能一步到位地平滑缩：一次 6× 平滑缩在数学上是对的，但 Qt 的
      `scaled(Smooth)` 是双线性采样、一次跨越大倍率时**采样点覆盖不到所有源像素**，
      仍会丢细节；逐级 ≤2× 每步都近似「2×2 box 平均」，质量稳定。
    """
    while max(image.width(), image.height()) > limit * 2:
        image = image.scaled(
            max(1, image.width() // 2),
            max(1, image.height() // 2),
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
    if max(image.width(), image.height()) > limit:
        image = image.scaled(
            limit,
            limit,
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
    return image


def _read_scaled(path: Path, limit: int) -> QImage:
    """加载并缩小一张图（最多 `limit` 边长）。失败返回 null 图。

    ⚠⚠ **优先走 Pillow 全解码 + 高质量重采样**（2026-10-27 用户：
      “只有在用 C 盘那张图才会出现锯齿，我猜是你压缩的问题” —— 猜得完全对）：
      Qt 的 `QImageReader.setScaledSize` 缩读是**最近邻**（整数跳行/跳列）。
      16384 → 8192 就是**丢掉一半像素**，锯齿一旦产生，后面再怎么平滑缩小也补不回来。
      我一度把缩比从 3.2× 压到 ≤2× —— 那**仍然是最近邻**；更坑的是我当时拿
      “自己生成的参考”当基准，而那份参考**同样**有这一步 ⇒ “逐位一致”什么都没证明。
      ☑ Pillow 能把 16384×9216 解成 RGB ≈ 453MB（实测这台机器可以），再做
      逐级 BOX 减半 + 最后一步 LANCZOS ⇒ **全程没有最近邻环节**。
        它只在“添加壁纸”时跑一次，慢一点完全可以接受。
      ☑ 失败（没装 Pillow / 内存不足）→ 退回 Qt 路径（缩比 ≤2），不至于用不了。
    """
    heavy = _heavy_resample(path, limit)
    if heavy is not None and not heavy.isNull():
        return heavy
    return _read_scaled_qt(path, limit)


def _heavy_resample(path: Path, limit: int) -> QImage | None:
    """Pillow 全解码 + 逐级 BOX 减半 + 末步 LANCZOS。失败返回 None（调用方退回 Qt）。"""
    try:
        from PIL import Image  # type: ignore[import-not-found]
    except Exception:  # pragma: no cover - Pillow 是硬依赖，理论上不会缺
        return None
    try:
        Image.MAX_IMAGE_PIXELS = None  # 大图不当“解码炸弹”拒掉（尺寸我们自己控）
        with Image.open(path) as im:
            im = im.convert("RGB")
            w, h = im.size
            if max(w, h) > limit:
                step = 1
                while max(w, h) // (step * 2) >= limit * 2:
                    step *= 2
                if step > 1:
                    im = im.reduce(step)   # box 平均，每步覆盖所有源像素
                w, h = im.size
                ratio = limit / float(max(w, h))
                tw = max(1, int(round(w * ratio)))
                th = max(1, int(round(h * ratio)))
                im = im.resize((tw, th), Image.Resampling.LANCZOS)
                w, h = tw, th
            data = im.tobytes("raw", "RGB")
    except Exception as exc:  # noqa: BLE001 - 退化到 Qt 路径，不让它拦住添加壁纸
        log.warning(T("壁纸重采样失败，改用解码器缩读：%s"), exc)
        return None
    img = QImage(data, w, h, 3 * w, QImage.Format.Format_RGB888).copy()
    return img.convertToFormat(QImage.Format.Format_RGB32)


def _read_scaled_qt(path: Path, limit: int) -> QImage:
    """Qt 备用路径：解码器缩读（**最近邻**）+ 逐级平滑。缩比 ≤2，且绝不请求放大。"""
    reader = QImageReader(str(path))
    reader.setAutoTransform(True)   # 跟 EXIF 方向（手机竖拍的照片）
    source = reader.size()          # 只读头部，不解码像素
    if source.isValid() and source.width() > 0 and source.height() > 0:
        src_max = max(source.width(), source.height())
        if src_max > limit:
            first = max(limit, (src_max + 1) // 2)   # 缩比 ≤2
            reader.setScaledSize(
                source.scaled(first, first, Qt.AspectRatioMode.KeepAspectRatio)
            )
    # ⚠⚠ Qt6 的 `QImageReader` 有一个**默认 256MB 的分配上限**（防解码炸弹），
    #   它是按**原尺寸**算的 —— 用户那张 16384×9216 的 PNG 按原尺寸要 604MB，
    #   于是**即使设了 `setScaledSize` 也直接被拒**（`Unable to read image data`，
    #   0.01 秒返回空图，看起来就像“文件不是有效图片”）。
    old_limit = QImageReader.allocationLimit()
    try:
        if old_limit:
            QImageReader.setAllocationLimit(0)
        image = reader.read()
    finally:
        if old_limit:
            QImageReader.setAllocationLimit(old_limit)
    if image.isNull():
        # 把解码器的原因也带上（原来只有一句“不是有效图片？”，没法排查）
        log.warning(
            T("壁纸读不出来（不是有效图片？）：%s"),
            f"{path}（{reader.errorString()}）",
        )
        return image
    return _smooth_halve_to(image, limit)


def wallpaper_dir() -> Path:
    """壁纸存放目录（`<数据目录>/wallpaper`）。"""
    return data_root() / "wallpaper"


def wallpaper_path() -> Path | None:
    """当前壁纸文件（没有就返回 None）。只看**第一张**：目录由我们独占管理。"""
    directory = wallpaper_dir()
    if not directory.is_dir():
        return None
    for item in sorted(directory.iterdir()):
        if item.is_file() and item.suffix.lower() in IMAGE_SUFFIXES:
            return item
    return None


def has_wallpaper() -> bool:
    return wallpaper_path() is not None


def image_filter() -> str:
    """QFileDialog 的筛选器（文案走 i18n，与目录扫描共用一处后缀列表）。"""
    patterns = " ".join(f"*{suffix}" for suffix in IMAGE_SUFFIXES)
    return TF("图片 ({0});;所有文件 (*)", patterns)


def set_wallpaper(source: Path) -> Path | None:
    """把用户选的图按 MAX_SIDE **边读边缩**后复制进数据目录。

    ⚠ 先读一张缩图校验：用户可能选到后缀对但内容坏的文件，直接复制进去会让之后
      每次启动都读一张坏图（背景变纯色 + 每次都打日志）。
    ⚠⚠ 用 `_read_scaled` 而不是 `QImage(source)`：大图（如 16384×9216）整张解码会
      分配失败，以前这种**完全合法的巨图**会被当成“不是有效图片”拒掉。
    """
    image = _read_scaled(source, MAX_SIDE)
    if image.isNull():
        return None
    clear_wallpaper()
    directory = wallpaper_dir()
    try:
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / f"wallpaper{(source.suffix or '.png').lower()}"
        if not image.save(str(target)):
            image = image.convertToFormat(QImage.Format.Format_RGB32)
            if not image.save(str(target)):
                shutil.copyfile(source, target)  # 存不了（格式不支持写）就原样复制
    except OSError as exc:
        log.warning(T("壁纸保存失败：%s"), exc)
        return None
    log.info(T("已设置壁纸：%s（%d×%d）"), target.name, image.width(), image.height())
    return target


def clear_wallpaper() -> bool:
    """删除壁纸文件（「移除壁纸」）。返回是否真的删掉了东西。"""
    directory = wallpaper_dir()
    if not directory.is_dir():
        return False
    removed = False
    for item in directory.iterdir():
        try:
            if item.is_file():
                item.unlink()
                removed = True
        except OSError as exc:  # 被占用/无权限：别让它拦住整个操作
            log.warning(T("删除壁纸失败：%s（%s）"), item, exc)
    if removed:
        log.info(T("已移除壁纸"))
    return removed


def load_scaled(size: QSize) -> QImage | None:
    """按窗口尺寸取一张「裁切填满」的壁纸；没有/读不出来就返回 None（走 A 档色斑）。

    ⚠ 同样用 `_read_scaled`：它是**每次建背景**都要跑的代码，整张解码既吃内存又慢。
      这里按「能盖住窗口」的尺寸读（`KeepAspectRatioByExpanding` 的等效做法）：
      先算出“宽盖满”与“高盖满”哪个可行，再让解码器直接缩到那个尺寸。
    """
    path = wallpaper_path()
    if path is None or size.width() <= 0 or size.height() <= 0:
        return None
    reader = QImageReader(str(path))
    reader.setAutoTransform(True)
    source = reader.size()
    if source.isValid() and source.width() > 0 and source.height() > 0:
        # 按“盖满窗口”的比例算目标尺寸（两张算一张，取更大的那边）
        ratio = max(size.width() / source.width(), size.height() / source.height())
        target = QSize(
            max(size.width(), int(source.width() * ratio) + 1),
            max(size.height(), int(source.height() * ratio) + 1),
        )
        # ⚠⚠ **不做缩读**（2026-10-27）：副本最大 2560 边长，原尺解码只有 ~15MB，
        #   而缩读是**最近邻** ⇒ 就是用户看到的“锯齿”。这里直接原尺寸解码，
        #   下面的 SmoothTransformation 负责盖满窗口 + 居中裁剪。
        src_max = max(source.width(), source.height())
        tgt_max = max(target.width(), target.height())
        if src_max > 4096:   # 万一用户自己往壁纸目录里放了巨图：退回缩读（缩比 ≤2）
            first = max(tgt_max, (src_max + 1) // 2)
            reader.setScaledSize(
                source.scaled(first, first, Qt.AspectRatioMode.KeepAspectRatio)
            )
    image = reader.read()
    if image.isNull():
        log.warning(
            T("壁纸文件损坏，本次忽略：%s"),
            f"{path}（{reader.errorString()}）",
        )
        return None
    # 解码器给的是“盖满”的尺寸（可能比窗口大一点/小一点），再规范一次。
    # ⚠ 用平滑缩小：上一步的 2× 是最近邻读出来的，这里才把方块抹平。
    if image.width() > size.width() * 1.5 or image.height() > size.height() * 1.5:
        image = image.scaled(
            size,
            Qt.AspectRatioMode.KeepAspectRatioByExpanding,
            Qt.TransformationMode.SmoothTransformation,
        )
    if image.width() < size.width() or image.height() < size.height():
        image = image.scaled(
            size,
            Qt.AspectRatioMode.KeepAspectRatioByExpanding,
            Qt.TransformationMode.SmoothTransformation,
        )
    left = max(0, (image.width() - size.width()) // 2)
    top = max(0, (image.height() - size.height()) // 2)
    return image.copy(left, top, min(size.width(), image.width()), min(size.height(), image.height()))
