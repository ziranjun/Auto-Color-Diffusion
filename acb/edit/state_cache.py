# -*- coding: utf-8 -*-
"""RAW 编辑页的**磁盘状态缓存**：切回一张打开过的图，不再重新解码/拟合/渲染。

为什么要有它（2026-10-18 实测）
------------------------------
一次"切回某张图"的真实成本（2048 长边，`build/_switch_cost.py`）：

    解码线性 366–388 ms + 拟合影调 110–152 ms + 拟合观感层 167–197 ms
    + 渲染预览 780–809 ms  ≈ **1.45–1.52 s**

而接上 3D LUT 观感层之后还要再加 **0.76–2.94 s** 的拟合 ⇒ 单次切换 3–4.5 s。
这些结果**与用户参数无关**（解码结果、拟合层、以及"零参数时的预览"），
天然适合缓存；参数一变只需重渲（~800 ms），不必重解。

规则（用户 2026-10-18 定）
--------------------------
**打开并渲染过的就缓存；总量超过上限就丢最久未用的。** 容量与缓存盘由用户
以后在设置里选，本模块不写死：

    preferences.json  "preview_cache_dir"       空/缺 = 默认 <数据目录>/cache/preview
                      "preview_cache_limit_gb"  0/缺 = 默认 2 GB

失效规则（三条，缺一不可）
--------------------------
1. **键 = (绝对路径, mtime_ns, 字节数)** —— 文件被覆盖/替换/另存，键就变；
2. **保存后显式 `invalidate_path()`** —— 有些写回会保留 mtime，不能只靠键；
3. **`CACHE_FORMAT_VERSION`** —— 渲染语义变了（比如换观感层、改曲线口径）必须
   手工加一，否则旧缓存会带着旧画面冒充新画面。**这是本模块唯一的"版本纪律"。**

为什么预览存成 PNG 而不是直接存 QImage
---------------------------------------
本模块不 import Qt（能在没有界面线程的测试里跑）。调用方 `QImage.fromData(png)`
即可；PNG 编码比重新渲染（780 ms）便宜一个数量级。

⚠ 线程：`store()` 会写几十 MB，**不要在 UI 线程里调**；用 `CacheWriter` 线程。
`load()` 只读，实测 ~60–120 ms（PNG 解码是调用方的事），可以在 UI 线程调。
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

#: 渲染语义版本。**改了任何影响预览像素的东西（影调拟合/观感层/曲线口径/编码）
#: 就必须 +1**，否则老缓存会把旧画面当成新画面显示（这种 bug 极难察觉）。
#:
#: v2（2026-10-19）：用户报"图被渲染成废图"。取证结论：**缓存把一版坏掉的 3D LUT
#: 冻结了**（该 LUT 的 roughness 0.0372 > 阈值 0.030，渲染时把天空/树木改得面目全非），
#: 而缓存恢复时**不做任何校验**就照用 ⇒ 即使代码已修好，打开的仍是那张废图。
#: 处置：升版本作废全部旧条目 + 在 `load()` 里加"恢复的 LUT 必须过平滑度闸门"。
CACHE_FORMAT_VERSION = 2

#: 拟合层版本。**`tone.py` / `look_lut.py` / `lookfit.py` 的算法一变就 +1**：
#: 老条目的拟合层（影调曲线 / 12×3 观感层 / LUT）会被丢弃并重拟，但**解码结果与
#: 相机参考图仍然复用**（这两样与算法无关，且重算代价最大）。
FIT_VERSION = 2

#: 默认上限（GB）。用户设置项：`preview_cache_limit_gb`。
DEFAULT_LIMIT_GB = 2.0

_META = "meta.json"
_USED = ".used"

#: **是否为"仅本次会话"缓存（用户 2026-10-19 拍板：B 方案）。**
#:
#: 语义：编辑器是**交互式**工作，缓存只为"在几张图之间来回切"服务；关掉软件就该干净，
#: 不该留下任何可能过期的渲染结果。因此：
#:   · 进程第一次构造缓存时**清空**上次残留（崩溃/断电留下的也算 —— 清理在启动做，
#:     不依赖退出时的钩子）；
#:   · 进程退出时（`atexit`）再清一次；
#:   · 目录仍在 `<数据目录>/cache/preview`（或用户设置的盘），只是**内容不进下一次会话**。
#:
#: ⚠ 这与 **AI 批量调色的缓存是两套策略**：那一套要求 7 天过期（跨会话复用、按天淘汰）；
#:   这一套是会话级。两处不要混用同一个目录 —— 混用会导致"编辑器退出时把 AI 的缓存
#:   也清掉"或反之。AI 缓存的目录/清理策略见 `acb/cache.py`。
SESSION_ONLY = True

#: 进程内只做一次会话清理与一次退出清理（多个 `PreviewCache` 实例不会互删）。
_SESSION_STARTED: set[str] = set()
_ATEXIT_HOOKED = False


def _begin_session(root: Path) -> None:
    """进程内首次构造缓存时：清空残留 + 挂退出清理（best-effort，失败不影响编辑）。"""
    global _ATEXIT_HOOKED
    try:
        key = str(Path(root).resolve()).lower()
    except Exception:  # noqa: BLE001
        key = str(root)
    if key in _SESSION_STARTED:
        return
    _SESSION_STARTED.add(key)
    # ① 清掉上次会话的残留（含崩溃留下的）
    try:
        if Path(root).exists():
            for child in Path(root).iterdir():
                if child.is_dir():
                    shutil.rmtree(child, ignore_errors=True)
    except OSError:
        pass
    # ② 挂一个"退出即清"的钩子。atexit 在正常退出会上；强杀/断电走 ① 的启动清理。
    if not _ATEXIT_HOOKED:
        _ATEXIT_HOOKED = True
        import atexit as _atexit

        def _cleanup() -> None:  # pragma: no cover - 只在进程退出时跑
            for started in list(_SESSION_STARTED):
                try:
                    path = Path(started)
                    if path.exists():
                        for child in path.iterdir():
                            if child.is_dir():
                                shutil.rmtree(child, ignore_errors=True)
                except OSError:
                    pass

        _atexit.register(_cleanup)


# --------------------------------------------------------------------------- 路径
def cache_root() -> Path:
    """缓存根目录：偏好里的 `preview_cache_dir` 优先，否则 `<数据目录>/cache/preview`。

    读偏好失败（文件损坏/权限）**一律回退默认**，不让缓存把程序拖挂。
    """
    try:
        from ..preferences import get_str  # 延迟导入：纯逻辑测试不需要它
        custom = str(get_str("preview_cache_dir", "") or "").strip()
    except Exception:  # noqa: BLE001
        custom = ""
    if custom:
        try:
            return Path(custom).expanduser().resolve() / "preview"
        except Exception:  # noqa: BLE001
            pass
    try:
        from ..paths import cache_dir
        return cache_dir() / "preview"
    except Exception:  # noqa: BLE001
        return Path(os.environ.get("TEMP", ".")) / "acb_preview_cache"


def limit_bytes() -> int:
    """上限字节数：偏好里的 `preview_cache_limit_gb`，缺省 2 GB。

    ⚠ 偏好模块目前只有 `get_str/get_int`（没有 float 版）⇒ 用字符串读再解析；
      读不到/解析失败一律回退默认值（缓存配置坏掉不该影响编辑）。
    """
    gb = DEFAULT_LIMIT_GB
    try:
        from ..preferences import get_str
        raw = str(get_str("preview_cache_limit_gb", "") or "").strip()
        value = float(raw) if raw else 0.0
        if value > 0:
            gb = value
    except Exception:  # noqa: BLE001
        pass
    return int(gb * (1024 ** 3))


def _norm_path(value: str | Path) -> str:
    """路径归一（大小写/短名/相对路径统一）。

    ⚠ 必须在这里统一，不能只在一侧 resolve：Windows 上 `%TEMP%` 是 8.3 短名
      （`ADMINI~1`），而 `Path.resolve()` 给出长名 —— 两侧不归一会导致
      `invalidate_path()` 静默匹配不上（自测 3a 就是这么炸的）。
    """
    try:
        return os.path.normcase(os.path.abspath(str(value))).lower()
    except Exception:  # noqa: BLE001
        return str(value).lower()


def entry_key(path: str | Path) -> tuple[str, tuple[int, int]]:
    """`(缓存键, (mtime_ns, size))`。键只由**文件身份**决定，与用户参数无关。"""
    p = Path(path)
    try:
        st = p.stat()
        stamp = (int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        stamp = (0, 0)
    raw = "%s|%d|%d" % (_norm_path(p), stamp[0], stamp[1])
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]
    return digest, stamp


def refit_key(path: str | Path) -> tuple[str, tuple[int, int]]:
    """拟合层键 = 文件身份 + 影调/观感层的**输入口径**版本。

    与预览键分开是必要的：拟合层只依赖"解码结果 + 相机 JPEG"，与曝光/曲线等
    用户参数无关 ⇒ 用户狂拖滑杆不会让拟合缓存失效。
    """
    digest, stamp = entry_key(path)
    return hashlib.sha256(("%s|v%d" % (digest, CACHE_FORMAT_VERSION)).encode()).hexdigest()[:20], stamp


# --------------------------------------------------------------------------- 状态
@dataclass
class PreviewState:
    """一张图"与用户参数无关"的全部重量级结果。"""

    key: str
    path: str
    stamp: tuple[int, int]
    linear_rgb: np.ndarray | None = None          # float32 HxWx3 线性 sRGB
    matrix: np.ndarray | None = None              # 相机→线性 sRGB（留档）
    reference_u8: np.ndarray | None = None        # uint8 HxWx3 相机 JPEG（已转 sRGB）
    knots: tuple[np.ndarray, np.ndarray] | None = None
    hue_layer: tuple[np.ndarray, np.ndarray] | None = None
    look_lut: np.ndarray | None = None
    look_lut_radius: int = 0
    preview_png: bytes | None = None              # 零参数预览（可选）
    preview_sig: str = ""                         # 该预览对应的参数签名
    extra: dict = field(default_factory=dict)

    def size_bytes(self) -> int:
        total = len(self.preview_png or b"")
        for arr in (self.linear_rgb, self.matrix, self.reference_u8, self.look_lut):
            if arr is not None:
                total += arr.nbytes
        for layer in (self.knots, self.hue_layer):
            if layer:
                total += sum(a.nbytes for a in layer if isinstance(a, np.ndarray))
        return total


# --------------------------------------------------------------------------- 缓存
class PreviewCache:
    """磁盘 LRU 缓存。一个条目一个目录，条目内按用途分文件。

    ```
    <root>/<键前2位>/<键>/
        meta.json     路径/stamp/knots/hue_layer/参数签名/格式版本
        linear.npy    解码结果（float32）
        ref.npy       相机 JPEG（uint8，重新拟合用）
        lut.npy       3D LUT（可选）
        preview.png   零参数预览（可选）
        .used         访问时间标记（LRU 依据）
    ```
    """

    def __init__(self, root: Path | None = None, limit: int | None = None,
                 *, session_only: bool | None = None) -> None:
        self._root = Path(root) if root is not None else cache_root()
        self._limit = int(limit) if limit is not None else limit_bytes()
        self._lock = threading.RLock()
        self._mem: dict[str, PreviewState] = {}      # 热层：本次会话已用过的
        self._mem_limit = 2                          # 内存里最多压两张（~70 MB）
        if SESSION_ONLY if session_only is None else session_only:
            _begin_session(self._root)

    # ---------------------------------------------------------------- 读取
    def entry_dir(self, key: str) -> Path:
        return self._root / key[:2] / key

    def load(self, key: str) -> PreviewState | None:
        """读一个条目（内存热层 → 磁盘）。版本不符/文件缺失一律当未命中。"""
        with self._lock:
            hot = self._mem.get(key)
            if hot is not None:
                self._touch_disk(key)
                return hot
        directory = self.entry_dir(key)
        meta_path = directory / _META
        if not meta_path.exists():
            return None
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 —— 半截 JSON 当未命中
            return None
        if int(meta.get("version", 0)) != CACHE_FORMAT_VERSION:
            return None

        def npy(name: str):
            f = directory / name
            return np.load(f, allow_pickle=False) if f.exists() else None

        state = PreviewState(
            key=key,
            path=str(meta.get("path", "")),
            stamp=tuple(meta.get("stamp", (0, 0))),   # type: ignore[arg-type]
            linear_rgb=npy("linear.npy"),
            matrix=npy("matrix.npy"),
            reference_u8=npy("ref.npy"),
            look_lut=npy("lut.npy"),
            look_lut_radius=int(meta.get("look_lut_radius", 0)),
            preview_sig=str(meta.get("preview_sig", "")),
        )
        if state.linear_rgb is None:
            return None
        # ---- 拟合层版本：算法变了就丢掉拟合层（解码结果与参考图仍复用）----
        fit_ok = int(meta.get("fit_version", 0)) == FIT_VERSION
        if not fit_ok:
            return state
        knots = meta.get("knots")
        if isinstance(knots, list) and len(knots) == 2:
            state.knots = (np.asarray(knots[0], np.float64), np.asarray(knots[1], np.float64))
        layer = meta.get("hue_layer")
        if isinstance(layer, list) and len(layer) == 2:
            state.hue_layer = (np.asarray(layer[0], np.float32),
                               np.asarray(layer[1], np.float32))
        # ---- LUT 必须过闸门才允许复用（用户报"缓存里冻结了一张坏 LUT"就是这里）----
        if state.look_lut is not None:
            try:
                from .lookfit import lut_sanity
                ok, _detail = lut_sanity(state.look_lut)      # 无图像数据 ⇒ 只查平滑度
            except Exception:  # noqa: BLE001 —— 校验器本身出错就别冒险
                ok = False
            if not ok:
                state.look_lut = None
                state.look_lut_radius = 0
        png = directory / "preview.png"
        if png.exists() and state.preview_sig:
            try:
                state.preview_png = png.read_bytes()
            except OSError:
                state.preview_png = None
        # 预览图与拟合层同生共死：拟合层被丢/被换，旧预览就不能再贴
        if state.look_lut is None and (directory / "lut.npy").exists():
            state.preview_png = None
            state.preview_sig = ""
        self._touch_disk(key)
        with self._lock:
            self._remember(state)
        return state

    def _remember(self, state: PreviewState) -> None:
        self._mem[state.key] = state
        while len(self._mem) > self._mem_limit:
            oldest = next(iter(self._mem))
            if oldest == state.key:
                break
            self._mem.pop(oldest, None)

    def _touch_disk(self, key: str) -> None:
        try:
            marker = self.entry_dir(key) / _USED
            marker.touch(exist_ok=True)
        except OSError:
            pass

    # ---------------------------------------------------------------- 写入
    def store(self, state: PreviewState) -> bool:
        """原子写入一个条目（先写临时目录再改名），然后按上限淘汰。"""
        directory = self.entry_dir(state.key)
        tmp = directory.with_name(directory.name + ".tmp")
        try:
            directory.parent.mkdir(parents=True, exist_ok=True)
            if tmp.exists():
                shutil.rmtree(tmp, ignore_errors=True)
            tmp.mkdir(parents=True)
            if state.linear_rgb is not None:
                np.save(tmp / "linear.npy", np.ascontiguousarray(state.linear_rgb, np.float32))
            if state.matrix is not None:
                np.save(tmp / "matrix.npy", np.ascontiguousarray(state.matrix, np.float32))
            if state.reference_u8 is not None:
                np.save(tmp / "ref.npy", np.ascontiguousarray(state.reference_u8, np.uint8))
            if state.look_lut is not None:
                np.save(tmp / "lut.npy", np.ascontiguousarray(state.look_lut, np.float32))
            if state.preview_png:
                (tmp / "preview.png").write_bytes(state.preview_png)
            meta = {
                "version": CACHE_FORMAT_VERSION,
                "fit_version": FIT_VERSION,
                "path": _norm_path(state.path),
                "stamp": list(state.stamp),
                "look_lut_radius": int(state.look_lut_radius),
                "preview_sig": state.preview_sig,
                "knots": None if state.knots is None
                else [np.asarray(state.knots[0]).tolist(), np.asarray(state.knots[1]).tolist()],
                "hue_layer": None if state.hue_layer is None
                else [np.asarray(state.hue_layer[0]).tolist(),
                      np.asarray(state.hue_layer[1]).tolist()],
                "saved_at": int(time.time()),
            }
            (tmp / _META).write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
            (tmp / _USED).touch()
            if directory.exists():
                shutil.rmtree(directory, ignore_errors=True)
            tmp.rename(directory)
        except Exception:  # noqa: BLE001 —— 缓存写不进去不能影响编辑
            shutil.rmtree(tmp, ignore_errors=True)
            return False
        with self._lock:
            self._remember(state)
        self.evict()
        return True

    def update_fits(self, key: str, *, look_lut: np.ndarray | None = None,
                    look_lut_radius: int | None = None) -> bool:
        """补齐/更新一个已有条目的**拟合层**（LUT 是后到的，不能整条重写）。"""
        with self._lock:
            hot = self._mem.get(key)
        directory = self.entry_dir(key)
        if hot is None and not (directory / _META).exists():
            return False
        try:
            if hot is not None:
                if look_lut is not None:
                    hot.look_lut = look_lut
                if look_lut_radius is not None:
                    hot.look_lut_radius = int(look_lut_radius)
            if look_lut is not None:
                np.save(directory / "lut.npy", np.ascontiguousarray(look_lut, np.float32))
            if look_lut_radius is not None and (directory / _META).exists():
                meta = json.loads((directory / _META).read_text(encoding="utf-8"))
                meta["look_lut_radius"] = int(look_lut_radius)
                (directory / _META).write_text(json.dumps(meta, ensure_ascii=False),
                                               encoding="utf-8")
            self._touch_disk(key)
        except Exception:  # noqa: BLE001
            return False
        return True

    def store_preview(self, key: str, png: bytes, signature: str) -> bool:
        """只更新"零参数预览"（用户没改参数时可直接贴图，省一次 800 ms 渲染）。"""
        directory = self.entry_dir(key)
        if not (directory / _META).exists():
            return False
        try:
            (directory / "preview.png").write_bytes(png)
            meta = json.loads((directory / _META).read_text(encoding="utf-8"))
            meta["preview_sig"] = signature
            (directory / _META).write_text(json.dumps(meta, ensure_ascii=False),
                                           encoding="utf-8")
            self._touch_disk(key)
        except Exception:  # noqa: BLE001
            return False
        with self._lock:
            hot = self._mem.get(key)
            if hot is not None:
                hot.preview_png = png
                hot.preview_sig = signature
        return True

    # -------------------------------------------------------------- 失效/淘汰
    def invalidate_path(self, path: str | Path) -> int:
        """删掉某个**源文件**的所有条目（保存后必须调；不能只靠 mtime）。"""
        target = _norm_path(path)
        removed = 0
        for meta_path in self._iter_meta():
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                continue
            if _norm_path(str(meta.get("path", ""))) == target:
                shutil.rmtree(meta_path.parent, ignore_errors=True)
                with self._lock:
                    self._mem.pop(meta_path.parent.name, None)
                removed += 1
        return removed

    def _iter_meta(self):
        if not self._root.exists():
            return
        for bucket in self._root.iterdir():
            if not bucket.is_dir():
                continue
            for entry in bucket.iterdir():
                meta = entry / _META
                if meta.exists():
                    yield meta

    def entries(self) -> list[tuple[Path, int, float]]:
        """`[(条目目录, 字节数, 最后使用的 mtime)]`。"""
        out = []
        for meta_path in self._iter_meta():
            directory = meta_path.parent
            total = 0
            for child in directory.iterdir():
                try:
                    total += child.stat().st_size
                except OSError:
                    pass
            marker = directory / _USED
            try:
                used = marker.stat().st_mtime
            except OSError:
                try:
                    used = meta_path.stat().st_mtime
                except OSError:
                    used = 0.0
            out.append((directory, total, used))
        return out

    def total_bytes(self) -> int:
        return sum(size for _, size, _ in self.entries())

    def evict(self) -> int:
        """按"最久未用"淘汰，直到总量 ≤ 上限。**至少留一个条目**（刚存的不能被删）。"""
        removed = 0
        items = self.entries()
        total = sum(size for _, size, _ in items)
        if total <= self._limit:
            return 0
        for directory, size, _ in sorted(items, key=lambda x: x[2]):
            if total <= self._limit:
                break
            if len(items) - removed <= 1:
                break
            shutil.rmtree(directory, ignore_errors=True)
            with self._lock:
                self._mem.pop(directory.name, None)
            total -= size
            removed += 1
        return removed

    def clear(self) -> int:
        removed = 0
        for directory, _, _ in self.entries():
            shutil.rmtree(directory, ignore_errors=True)
            removed += 1
        with self._lock:
            self._mem.clear()
        return removed

    def stats(self) -> dict:
        items = self.entries()
        return {
            "root": str(self._root),
            "entries": len(items),
            "bytes": sum(size for _, size, _ in items),
            "limit_bytes": self._limit,
        }


__all__ = [
    "CACHE_FORMAT_VERSION",
    "DEFAULT_LIMIT_GB",
    "PreviewCache",
    "PreviewState",
    "cache_root",
    "entry_key",
    "limit_bytes",
    "refit_key",
]
