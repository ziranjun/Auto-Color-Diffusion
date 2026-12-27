# 液态玻璃界面规则（Liquid Glass UI Rules）

> 起草：2026-10-13。**用途**：①以后给本程序加新 UI 时按本文"照抄"；②把液态玻璃设计移植到其他项目时按本文"快速复刻"。
>
> **真值来源与关系**（冲突时以代码为准，然后同步改文档）：
> | 资料 | 内容 | 注释 |
> |---|---|---|
> | `UI_DESIGN.md` | 设计令牌 + 全部硬约束（37 条）+ 每处数值的"为什么" | 改界面先改它 |
> | 本文件 | 引擎/参数/坑/自检的**工程移植手册**（从代码 + 历次事故总结） | 你正在读 |
> | `acb/ui/widgets.py` | 全部玻璃实现（~5400 行，参数在文件顶部/中部常量区） | 最终事实 |
> | `acb/ui/main_window.py` | 宿主：窗口底、菜单带、主题切换、退出清理 | — |
>
> **阅读顺序**：§0 速览 → 做新组件看 §3 + §7 → 改动参数看 §2 + §6 → 移植看 §8。
> **改任何参数前**：先跑对应该参数的探针（§6.2），再改；改完把探针 + 门禁全跑一遍。

---

## 0. 一页速览（先读这个）

### 0.1 四要素（缺一个就不像玻璃）

1. **背景模糊** —— 采样身后的背景，真·邻域平均（§1.3）；
2. **边缘折射** —— **只有边缘**变形、中间**逐像素不变**（§1.4）；
3. **边缘高光 + 内侧阴影** —— 左上受光、右下吸光，**同一层渐变**（§1.5，硬约束：一块玻璃的边缘只能有一层）；
4. **浮动阴影** —— 面板"浮"在背景上；**只有卡片档**画投影，而且由**父容器**代画（§2.4）。

### 0.2 层级与"用什么画"

| 层 | 绘制者 | 档位/薄纱 | 备注 |
|---|---|---|---|
| 窗口底 | `MainWindow.paintEvent` → `paint_window_background` | `_BASE_TINT` 75/128 + **自抓屏模糊的身后桌面** | 最透的一层；上面永远有板承文字 |
| 窗口玻璃唇 | `paint_window_glass_edges` | 顶亮/底暗/左唇 | 窗口做不了折射（原生、无框外像素） |
| 菜单带 | `GlassBar`（`paint_floating_glass`） | `BAR_VEIL_LIGHT=165` | 与照片卡片同宽同位（运行时同步） |
| 卡片 | `Card.paintEvent` | `CARD_VEIL_LIGHT=150`，`TIER_DEFAULT` | **唯一画浮动阴影的层** |
| 卡内子面板 | `InnerBar(GlassBar)` | `PANEL_VEIL_LIGHT=80` | "玻璃上的玻璃" |
| 输入类 | `GlassInput/Combo/Spin` | `CONTROL_VEIL_LIGHT=64` | **凹**：比卡片暗、比卡片透 |
| 按钮 | `GlassButton` | `BUTTON_VEIL_LIGHT=178` | **凸**：比卡片亮 |
| 强调按钮 | `GlassButton(#primary)` | `ACCENT_VEIL_LIGHT=234` | 着色玻璃（`GLASS_BLUE`） |
| 弹窗菜单 | `GlassMenu` | `MENU_VEIL_LIGHT=176` | 独立顶层窗口，整窗铺满（§3.4） |
| 对话框 | `GlassDialog` | 基准 150（自适应 90~245） | 独立顶层窗口；风景 = **弹出前抓的屏**（§3.5） |
| 消息框 | `GlassMessageBox` | 同上（`TIER_POPUP`） | 继承 `QMessageBox`（保留全部 API），只换绘制与按钮 |

### 0.3 最高频事故 TOP 10（详见 §5 / §4）

1. `paintEvent` 里抛异常 = **进程直接崩（0xC0000409）**，异常守卫救不了；
2. QSS 里写了 `::indicator` / `::down-arrow` 等**子控件规则** → 自绘全失效（按钮消失）；
3. QSS 注释写坏一处 → **它之后的规则全部静默失效**（"胶囊两头不圆"）；
4. 子控件自绘的柔光超出自己的矩形 → 被 Qt **硬裁成直角残留**（"每次都留下阴影残留"）；
5. 弹窗有"没人画"的像素 → 屏幕上就是**纯黑**（下拉全黑 / 菜单黑边）；
6. DWM 给弹窗画的 1px 边框没抹掉 → 一圈"圆角方框"；
7. **"马赛克"真因** = 背景铺窗口底那一笔没开 `SmoothPixmapTransform`（最近邻放大）；
8. 缓存键漏 `origin` / 缓存挂在模块级 → 背景贴错位置 / 退出 0xC0000005；
9. 深色下"提亮底"或"白字压亮底" → 对比度跌破 7:1 / 4.5:1；
10. 用 `win.grab()` 的逻辑坐标去索引截图 → 量到的是别处（**截图是设备像素，要 ×dpr**）。

### 0.4 验收门槛速查（数字来源见 §6）

| 项 | 门槛 |
|---|---|
| 正文对比度（玻璃上） | **≥ 7:1**（浅/深 × 无/有壁纸 两轮） |
| 次级文字 | **≥ 4.5:1** |
| 着色玻璃上的控件文字 | **≥ 4.5:1** |
| 四处玻璃蓝一致性 | 最大通道差 **≤ 40**（带壁纸轮只打印） |
| 文字裁切（zh/en 各宽度） | **0 处** |
| 卡片冷渲染 | **< 90ms**；热重绘 **< 2ms** |
| 边缘软层（`probe_edge_band`） | 带宽占比 **≤ 22%** 且内缘跳变 **≤ 12 灰阶** |
| 自绘控件外沿残留（`probe_capsule_leak`） | 形状外 alpha **≤ 4** |
| 饱和按钮边缘（`probe_primary_edge`） | 内缩 3px 内"明显偏白"像素 = **0** |
| 折射（`probe_sdf_verify`） | 中间区差 **0.00**、位移场单调（≥ −0.48px/px）、四角接缝 P99.9 **≈1.5px** |

---

## 1. 架构与渲染管线

### 1.1 单块玻璃的渲染管线（`paint_liquid_glass`，widgets.py）

```python
# 实际顺序（简化）——顺序本身是几十年踩坑的结果，别重排：
painter.save()
painter.setRenderHint(Antialiasing, True)
painter.setRenderHint(SmoothPixmapTransform, True)     # ⚠ 默认关！漏了=最近邻放大
clip_to_round_rect(painter, target, radius)            # 圆角裁剪

patch = refracted_patch(owner, rect, params, backdrop, origin, radius)
#   ↑ 内部：取 rect 外扩 band 的背景 → draw_refracted（SDF 逐像素位移+双线性）
#          → 然后才 blur_image（⚠ "位移之后模糊"，不是先模糊再位移）→ 整块缓存
painter.drawImage(rect.topLeft(), patch)

fillRect(target, veil)     # 薄纱：让文字有对比度；亮度按背景 ±6%（_LIGHT_VEIL_GAIN）
                           # （tint_color 不为空时 = 着色玻璃，如强调按钮）

edge_overlay / _draw_panel_edge_fn(painter, target, radius, dark, params)
#   ↑ 边缘层：软体积环 + 1.3px 棱线 + 内侧阴影；走位图缓存（键含尺寸/圆角/主题/参数）
painter.restore()
```

**口诀译版**：取身后 →（位移→模糊）→ 薄纱 → 边缘。每一笔都从**身后的背景**来；没有背景（弹窗弹到窗口外 / 组件不在玻璃窗口里）就退化成**纯薄纱**，不画脏底。

### 1.2 应用侧绘制顺序（宿主）

- `run_app`：`set_app_user_model_id()` → `MainWindow()` → `_enable_glass()`（**会创建原生窗口；必须在 set_app_user_model_id 之后、show() 之前**）→ `show()` → `_apply_window_chrome()`。
- `MainWindow.paintEvent`（顺序固定）：
  1. `paint_window_background`（`CompositionMode_Source` + `SmoothPixmapTransform`，用完 `restore`）；
  2. `paint_window_glass_edges`（窗口那对"玻璃唇"）；
  3. `paint_float_shadows(self, painter)`（**背景之后、子控件之前** → 阴影自然落在面板背后）；
  4. `super().paintEvent()`（子控件上场）。
- 主题切换：`_apply_theme` 重刷语义色 / 图标 / DWM 染色；玻璃薄纱颜色随 `_current_dark` 全局量切换（不必重建缓存，键里带 `dark`）。
- 退出：`shutdown_ui(app)`（拆全局事件过滤器与 QProxyStyle、断开连接）；`run_app` 与 `tools/gui_smoke_test.py` 末尾显式调，另有 `atexit` 兜底。**别删**——不拆会按错顺序析构 → 0xC0000005。

### 1.3 模糊 `blur_image`（硬规则）

```python
# 真·邻域平均 = numpy 前缀和的【2 轮可分离盒式模糊】：
r = max(1, round(factor * 0.354))   # 2 轮 ⇒ σ = factor/√12，与旧"缩 1/N"实现对齐
# · 两轴都在【轴 0】上做 cumsum（水平方向先转置再进来）——沿轴 1 的 cumsum 是跨步访问，慢 3 倍
# · 只模糊"真的在变化"的通道：RGB+alpha 都变→4 通道；只有 alpha 变（阴影剪影）→1 通道；
#   只有 RGB 变（不透明玻璃补丁）→3 通道
# · 半径不影响速度（cumsum 与窗口宽无关），所以半径随便调、不要钱
```

**禁止**：
- ❌ "缩到 1/N 再插值放大"（留 N 像素格子 = 用户报的"马赛克"；金字塔版同样留格子）；
- ❌ 单轮盒（核是矩形 → 方块状斑块 = "输入框里的马赛克"；**必须 2 轮**）；
- ❌ `QPainter` 整数位移叠 N 份凑平均（SourceOver 的 alpha 只到 ~0.65 → 发白）；
- ❌ 写死"只模糊 RGB、alpha 原样搬回"——**阴影位图（黑剪影 + alpha 定浓淡）会变硬边方块**。按通道自动判定。

### 1.4 折射（SDF 径向位移，`_REFRACTION_MODE="sdf"`）

物理：对**背景采样图**做"指向面板中心"的位移，位移量由**圆角矩形 SDF** 决定。

```python
# 核心（每一步都是规则）：
t = clip((band - depth) / band, 0, 1)
fall = smoothstep(t)                    # 边缘 1 → 深入 band 处 0；处处连续的标量场
pull = min(strength, 0.8 * band)        # ⚠ 0.8 是故意的略超单调界(band/1.5)；
#                                          实测残余折返 −0.3px/px、宽度 <1px 看不见；
#                                          改 0.67 会把边缘折射削弱 17%——别"理论正确"回去
sx = cx + dx * (1 - fall * pull/hx)     # 目标像素 → 小数源坐标
sy = cy + dy * (1 - fall * pull/hy)
vals = bilinear_sample(src_rgb, sx+band, sy+band)   # ⚠ 逐像素双线性！不许分段 drawImage
```

**五条不变量（删/改会出事故）**：
1. **位移 < band**（采样补丁只比 rect 大 band；超了就是越界 → 曾表现为"时崩时过"的 0xC0000005）；
2. **每个像素只写一次**（先整块无位移拷贝，再只覆写四条边带；上/下只跑 `band..w-band`）；
3. **中间区位移严格为 0**——"原样"= `patch[band+y, band+x]`（⚠ 旧代码写成 `patch[y,x]`，整块面板错位 band 像素（卡片档 28px），在边带/中间交界处留一条 77 灰阶硬跳变 = 用户看到的"线条"）；
4. `np.ascontiguousarray` **必须**（非连续视图上花式索引退化为逐元素 gather，40→65ms 就是它）；
5. 采样**只取 RGB**（补丁不透明，alpha 恒 255）；色差（`chroma=0.06`）只对 `fall > 0.35` 的**边缘子集**做。

**为什么不能用"分段 + drawImage"**（白试过两轮）：每段源矩形尺寸≠目标尺寸 → 每段独立拉伸重采样，1~2px 条带之间没有跨带滤波，且 **Qt 会把小数源矩形按段取整** → 位移被逐段量化 → 放大后就是"条带样错位"。（用户原话："**马赛克是图片被模糊后条带样错位导致的**"——完全正确。）

### 1.5 边缘模型 v2.1（`draw_panel_edge_v2`）

一块玻璃的边缘**只能有一层**：
> **同色同向的多笔会并成一层；异色异向的多笔必然分层。**
> 旧实现 6 组 8 笔、异色异向、inset 只差 0~1px → 1.25× 下混成"黑-白-黑"平行线组（用户："像是多个层叠上去的"）。

**当前画法**（三件，全部走 `edge_overlay` 位图缓存）：

```python
# ① 软体积层 = 羽化同心环（不是一根固定笔！）
band = max(2.0, min(11.0, min(w, h) * 0.16 * soft_scale))   # 随短边收缩
# 剖面：alpha(d) = 0.34 * (1 - d/band) ** 1.5，内缘收敛到 0（无硬台阶）
# ⚠ 为什么固定 11px 笔不行：34~42px 高的控件上下两根就把 26%~32% 短边刷满，
#   且笔色取自"左上白→右下黑"对角渐变 → 左半刷白右半刷黑 = "中间更黑"
# ② 棱线 = 屏幕空间 1.3px 细线（不随控件缩放）——方向感的唯一来源
# ③ 内侧阴影 = 右下角径向渐变（半径 = 短边×25%，峰值 30/36×inner_shadow，二次缓出到 0）
#    ⚠ 曾有"整卡高度"的底部内阴影 → 卡片下缘比背景还暗（"重叠/没有悬浮感"）
#    —— 卡片要浮在背景之上，下缘只能变亮不能变暗
```

**方向与底子**：白·左上 → 极淡黑·中线（`_EDGE_FLOOR_*` 14/12 防纯白底上边消失）→ 黑·右下，**同一渐变对象**；`edge_dark=0` 的档（按钮）= 纯受光凸起玻璃。

**软层的"内边界圆角"问题（着色玻璃必读）**：软层是向内吃 `band` 像素的同心环 → **内边界圆角 = radius − band**。32px 高按钮 band≈5.4、圆角 8 → 内边界圆角只剩 2.6 → **蓝色填充的圆角看起来比外框方**（用户 8× 截图一眼看出）。⇒ 着色档 `TIER_BUTTON_ACCENT.soft_scale=0.35`（band→2.0，内圆角 6.0，白边均匀）。

**位图缓存的三个技术点**（`edge_overlay`，都是实测坑）：
1. 出图尺寸用 **`painter.combinedTransform()`**（含 DPR）算物理像素；用 `transform()`（m11=1.0）会让 1.3px 棱线被放大插值糊掉（峰值 169→134、底边整条消失）；
2. 尺寸用 **`ceil`**（34×1.25=42.5，取整砍掉半行 → 底棱消失）；回贴时复现**亚像素相位** `translate(fx, fy)`；
3. 键里带 **`_draw_panel_edge_fn` 本身**（A/B 探针换钩子时必须失效）。

### 1.6 缓存规则（两类缓存，通用纪律）

```python
# 折射补丁（refracted_patch）键——漏一个就会出可见 bug：
key = (origin.x(), origin.y(),          # ⚠⚠ 必须带位置！曾漏 → 同尺寸不同位置的控件
       rect.width(), rect.height(),     #    共用补丁 → A 处背景贴到 B 处 = 像素方块
       backdrop.cacheKey(), params, band, round(strength,3),
       round(rim_bias,3), round(float(radius),2),  # 圆角进 SDF ⇒ 必须进键
       round(dpr,3))                    # 换显示器/DPR 必须失效
```

**通用纪律**：
- 缓存一律挂在**控件**（`owner._glass_patch_cache` / `owner._glass_edge_cache` / `owner._panel_shadow_cache`），**绝不放模块级字典** —— 模块级缓存活过 `QApplication`，析构顺序错 → 0xC0000005（随机崩，GC 时机不定）；
- 尺寸连续变化要设上限（>4 / >12 清空）；
- 做 A/B 实验：`[w] + w.findChildren(QWidget)` 把所有控件的缓存都清掉，并**用计数器证明 blur_image 真被调用了**（曾因为只清窗口级缓存，三种实现给出逐字节相同截图，白跑两轮）。

---

## 2. 参数总表（当前代码值；改前先读 UI_DESIGN.md §4.6 的"为什么"）

### 2.1 薄纱（veil，浅色 alpha 0-255；深色见 2.2 的 `veil_dark`）

| 层 | 常量 | 值 | 备注 |
|---|---|---|---|
| 窗口底（玻璃，无壁纸） | `_BASE_TINT` | 浅 (247,248,250,**75**) / 深 (24,24,27,**128**) | 最透；上面永远有板承字；**身后层 = 我们自抓屏 + 模糊**（V1.2.1，§2.3） |
| 窗口底（壁纸层） | `_WALL_ALPHA` | 浅 **170** / 深 **226** | 浅色留 33% 桌面；深色不能降（白桌面下对比度 4.2 ✗） |
| 窗口底（纯色回退） | `_SOLID_TINT` | (247,247,247,255) / (32,32,32,255) | 非逐像素透明窗口会忽略 alpha ⇒ **必须 255** |
| 卡片 | `CARD_VEIL_LIGHT` | **150** | 用户从四档试片圈定的 C 档 |
| 菜单带 | `BAR_VEIL_LIGHT` | 165 | 悬浮栏 |
| 卡内子面板 | `PANEL_VEIL_LIGHT` | **80** | "玻璃上的玻璃" |
| 对话框 | `DIALOG_VEIL_LIGHT` | 基准 150 / 深 205，**自适应 ±110** | 独立窗口；身后是任意屏幕内容（§3.5） |
| 输入类（凹） | `CONTROL_VEIL_LIGHT` | **64** | 比卡片暗、比卡片透 |
| 按钮（凸） | `BUTTON_VEIL_LIGHT` | **178** | 比卡片亮 = 浮在卡片上；⚠ 千万别复用 64 |
| 强调按钮 | `ACCENT_VEIL_LIGHT/DARK` | 234 / 196 | 浅色白字（234 是可达性最淡值）；深色黑字可更淡 |
| 危险按钮 | `DANGER_VEIL_LIGHT` | **30** | 红字压红底会崩，只能一层淡红雾 |
| 菜单带条目 pill | `MENUBAR_PILL_VEIL_LIGHT` | 205 | 比菜单带 165 亮 = 浮起一小块 |
| 弹出菜单 | `MENU_VEIL_LIGHT` | 176 | 整块是文字，取更不透 |
| hover / 按下 | `HOVER_VEIL_DELTA` / `PRESS_VEIL_DELTA` | +14 / −18 | 按下更透（模拟压下去） |

**层级原则**：越靠底层的越透（窗口底 75/128 → 卡片 150 → 子面板 80 → 控件 64 只是在“玻璃之间的玻璃”里更透）。**任何文字都必须坐在玻璃板/卡片上**（状态栏、表头都有自己的板：`status_fill` / `table_fill`，三个 QSS 分支都要定义）。

### 2.2 GlassParams 光学档位表（`widgets.py` 常量区）

| 档位 | 用途 | blur | band = clamp(短边×ratio, min, max) | strength | bulge | specular | edge_dark | ring | inner_shadow | rim_bias | 备注 |
|---|---|---|---|---|---|---|---|---|---|---|---|
| `TIER_DEFAULT` | 卡片/面板/对话框 | 16 | 0.34, 12..28 | 1.1×band | 1.4 | 0.9 | 1.0 | 6 | 0.55 | 0.18 | chroma 0.06；`veil_dark=(58,58,64,205)` |
| `TIER_CONTROL` | 输入类 | 8 | 0.5, 4..12 | 1.2×band | 1.4 | 0.85 | **0.8** | 3 | 0.65 | 0.12 | 一圈均匀暗边 = "凹进" |
| `TIER_BUTTON` | 按钮（凸） | 8 | 0.5, 4..12 | 1.2×band | 1.4 | 1.2 | **0.0** | 3 | 0.35 | 0.22 | 去掉暗边；`veil_dark=(255,255,255,26)` |
| `TIER_BUTTON_ACCENT` | 强调按钮 | 同按钮 | 同 | 同 | 同 | 同 | 同 | 同 | 同 | 同 | **`soft_scale=0.35`**（§1.5） |
| `TIER_MENUBAR_ITEM` | 菜单带 pill | 8 | 0.42, 3..9 | 1.2×band | 1.4 | 1.15 | 0.0 | 3 | 0.25 | 0.15 | 矮（~28px）→ band 跟着小 |
| `TIER_MENU` | 弹出菜单 | 10 | 0.34, 12..16 | 1.2×band* | 1.5 | 1.1 | 1.0 | 6 | 0.50 | 0.15 | `veil_dark=(32,32,36,184)`；*strength>0.9 会被夹到 0.9×band |

**glossary（改参数时的心智模型）**：薄纱↑=更不透明；blur↑=更磨砂；band↑=折射带更宽；strength↑=位移更强；bulge↑=最外圈"液态膨胀"；specular↑=高光更白；edge_dark↑="凹"的描边感；ring↓=位移网格更细更顺滑但更贵；inner_shadow↑=背光厚度更沉；rim_bias↑=受光/背光差异（左上更鼓、右下更平）；soft_scale↓=软体积层收窄（着色填充用）；chroma↑=边缘红/蓝分离（0.06 已接近上限，再大像屏幕没对齐）。

### 2.3 背景与窗口底（`build_backdrop` / `_window_surface_alpha`）

- **风景 = 底色 + 5 团很淡的色斑（`.06/.94/.80/.04/.14` 处）+ 一道斜向光带**；色斑是给折射"可看的内容"。
  - 浅色光斑 α：70/60/50/44 + 左上镜像 50；深色：72/60/46/48 + 左上镜像 **16**（深色这团必须很弱：46→表头 6.8 不达标，16→7.1 ✓）；
  - 光带：浅 (255,255,255,62) / 深 (255,255,255,42)；壁纸时色斑只留 35%、光带减半；
  - 无 DWM 时自绘风景放大：浅 ×1.6 / 深 ×1.0（深色提亮会掉对比度）。
- **窗口底身后的桌面 = 自绘风景 + 半透明窗口底**（V1.2.1 **最终**；“实时抓屏+模糊”已整体移除）：
  ⚠⚠⚠ **为什么放弃“实时抓屏”**（用户：“算了，还是变回以前那种背景吧，这个感觉延迟很高的样子”）：
    抓屏+模糊+全窗重绘（500ms 一轮）体感延迟高；`refracted_patch` 缓存键含背景身份 ⇒
    背景一变**全部 50+ 玻璃控件重算**（“非常卡”，要用 owner 背景代号 + 块均值容差 +
    连续两轮确认才压得住）；WDA_EXCLUDEFROMCAPTURE 有四个副作用（系统截屏拍不到主窗口 /
    弹窗快照缺主窗口⇒黑边 / DWM 慢路径 / 错位露清晰桌面）。
    完整结论留档在 `acb/ui/main_window.py` 文件头 —— 以后再想试先读它。
  ✱ 现在的做法：**自绘环境背景**（`build_backdrop`：底色+色斑+光带/壁纸）+
    半透明窗口底（`_BASE_TINT` 浅 **75**/深 128）+ `_AMBIENT_DWM_SCALE` 让位。
  ℹ 留档的实测事实（仍成立）：DWM Acrylic 在本机**不合成客户区**（α=0 + WS_EX_LAYERED +
    BlurBehind 后窗内仍 237 白，`build/p134_alpha_zero.py`；棋盘 MTF=1.00）——
    所以窗口底“看不见桌面”是**平台能力边界**，不是 bug。
- **alpha 必须最后统一乘**（`setOpacity`）：先叠色斑再乘会被再乘一遍，桌面就透不上来了。
- **窗口底透明度只由"身后有没有东西可看"决定**（`_window_surface_alpha`）：无玻璃 → 255；无 DWM 材质 → **255（硬要求）**；有材质 → `_BASE_TINT`/`_WALL_ALPHA`。
- **深色 + 亮壁纸**：先盖一层"按亮度归一化"的黑纱（`_DARK_BASE_TARGET_LUM=54`），否则白桌面下正文只有 4.0:1。
- 纯色回退（offscreen / 旧系统 / DWM 失败）：`_glass=False` + `SOLID_TINT(alpha 255)`；**测试与 `tools/*.py` 都跑在这条回退路径上**，探针必须能同时覆盖两条。

### 2.4 阴影

| 项 | 值 |
|---|---|
| 卡片投影（唯一一档） | pad **26** / offset **+7** / alpha 浅 **74** 深 **126** / blur **10** |
| 弹窗菜单投影 | alpha 浅 96 / 深 140（更重，"浮在内容之上"） |
| 快照整窗底图 | `MENU_BASE_BLUR=0`（对齐精确后不要模糊） |

- **只有卡片画浮动阴影**。按钮 / 悬浮栏 / 子面板**一律不投影**（曾加过又删除：按钮周围灰晕、"不是柔不柔和，是原本就不应该有"）。悬浮感 = 卡片自身（亮边 + 下缘内高光 + 投影）+ 控件凹/凸薄纱差（178 vs 64）。
- **面板阴影绝不能自己画**（Qt 把子控件绘制裁到自己矩形 → 只有圆角缺口残一块脏斑）；由**父容器**在背景之后、子控件之前画（`paint_float_shadows`，只遍历 `parent.children()`）。
- 阴影位图**全程 QImage，绝不用 QPixmap**（paintEvent 里建 QPixmap → 0xC0000005）；抠掉面板自身时**不要向外扩 1px**（外扩会在面板外留一条 α36→0 的硬台阶 = "方框"）；`blur_image` 会**抹掉 DPR**，补回 DPR 必须在抠图**之前**（否则 1.25 屏上右/下漏 2~6 设备像素实心阴影 = "菜单错误阴影"）。
- **几何一变要请宿主重绘**：`_ShadowHosted` 混入（move/resize/show/hide → `parentWidget().update()`），否则切页后旧投影留在原地。

### 2.5 弹窗 / 菜单几何（`GlassMenu` / `GlassDialog`）

| 项 | 值 | 必须成对 |
|---|---|---|
| 菜单面板圆角 | `MENU_RADIUS=14` | — |
| 投影留白 | `MENU_SHADOW_PAD=12` | **QSS `QMenu { padding }` 必须 == 12**（条目区才落在自绘玻璃面上） |
| 窗口 mask 圆角 | `MENU_MASK_RADIUS=26` | = 面板 14 + 留白 12 |
| 整窗底图 | 屏幕原样快照（`aboutToShow` 抓屏） | 拿不到 → 环境背景 → 纯色 |
| 对话框 / 消息框的整窗底 | 屏幕原样快照（`showEvent` 里抓，`_GlassPopupBase`） | 拿不到 → `build_backdrop()`（原点归零） |
| 快照外扩 | `_GlassPopupBase.SNAPSHOT_MARGIN=48` | **取景原点 = (48,48)**，必须走 `backdrop_origin()`（详见 §3.5） |
| 弹窗薄纱 | 基准 浅 150 / 深 205，**实际值按身后亮度自适应**（±`POPUP_VEIL_SWING`=110） | 极端背景能加厚到 205/245（≥7:1），亮背景只用 ~95~130（更透） |
| 弹窗模糊 | `POPUP_BLUR=32`（σ≈9px；卡片档是 16） | 身后是主界面内容，模糊不够就认得出形状（§3.5-6） |
| 系统边框 | `DWMWA_BORDER_COLOR(34) = 0xFFFFFFFE` | `apply_popup_chrome()`；**只设 34、别动 33** |

- **弹窗是独立顶层窗口**：没有父窗口代画阴影（自己留 pad 画）；没有 DWM Acrylic；"没画到的像素"在屏幕上就是**纯黑** ⇒ **整窗铺满**，铺"屏幕原来的样子"（快照；拿环境背景会显出一圈色板；纯色兜底）。
- 底图裁剪按**设备像素**：`round(tl×dpr) − round(region×dpr)`（不能对 `(tl−region)×dpr` 取整，dpr=1.25 差 1 设备像素 → 内容边缘撕裂）。
- 整窗底图按 **`(0,0,w+1,h+1)`** 画（125% 下 150 逻辑=187.5 设备，按 (0,0) 画最右一列没画到 = 纯黑）。
- 深色菜单选中态**压暗**（`rgba(0,0,0,.20)` → 11.3:1），**不要提亮**（提亮只有 6.2 ✗）。
- **面板圆角一览**：卡片 14（`Card.RADIUS`）/ 悬浮栏 13 / 卡内子面板 12 / 对话框 18 / 菜单 14（+留白 12 ⇒ 窗口 mask 26）。

### 2.6 蓝色填充（"液态玻璃蓝"唯一色号）

| 项 | 值 |
|---|---|
| 色号 | `GLASS_BLUE = "#4E7CA1"`（**四处唯一**：开关打开态胶囊 / 滑块已选轨道 / 强调按钮 / 分段选中 pill） |
| 填充 alpha | `GLASS_BLUE_ALPHA = 210`（pill 230）——**alpha 也必须一致**，否则仍合成出不同的蓝 |
| 文字色 | 浅色 `GLASS_BLUE_ON_LIGHT="#0A1720"`（深字 16.8:1）/ 深色 `#FFFFFF`（10.9:1） |
| ⚠ 陷阱 | `#4E7CA1` 是中亮度色 → **白字上限只有 4.45:1**（不到 4.5）⇒ 浅色主题必须深字；**与 `onAccent`（浅白深黑）相反**，不能混用 |
| 设计令牌 `ACCENT` | （焦点框/选中/勾选）**不动**；它是"线"的强调色 |

### 2.7 动效与交互

| 场景 | 规格 |
|---|---|
| 进度条数值 | 200ms / OutCubic（`QVariantAnimation`，判定值看 `_progress_target`） |
| 分段 pill 滑动 | 150ms / OutCubic（`GlassSegGroup` + `_SegPill`，容器持有、真滑） |
| 开关圆钮 | 150ms / OutCubic；首次显示/改尺寸**直接就位**（不要从 0 飞） |
| 水滴 | `DropOverlay` 420ms / OutCubic；全局事件过滤器一处安装；连点 `restart` 复用同一枚 |
| 悬停/按下 | 立即换色（QSS 无过渡），不做伪动画 |

---

## 3. 设计规范（做新 UI 时的选择题）

### 3.1 凹 / 凸 / 悬浮（"谁比谁亮"）

- **输入类 = 凹**：薄纱 64（比卡片透）+ `edge_dark 0.8`（一圈均匀暗边、含蓄）；
- **按钮 = 凸**：薄纱 178（比卡片亮）+ `edge_dark 0` + `specular 1.2`；
- **悬浮面板 = 卡片档** + 唯一投影；
- 立体感靠"亮/暗、凹/凸"的**薄纱差**，不靠加投影、不靠加描边。
- **改动这三处前必须先跑 `probe_contrast`**（正文 ≥7 / 次级 ≥4.5）。

### 3.2 边缘只有一层（§1.5 的规则一句话版）

多层描边的唯一正确归宿 = 一条"白→极淡黑→黑"的共享渐变 + 羽化软层 + 一根屏幕空间棱线。判定标准：**设备像素剖面必须单调**（旧按钮 `112→199 198→112→98 98 98` 有两条线；新按钮 `112→199 179 145 139 118→117` 一条斜坡）。

### 3.3 文字规则

- **任何文字必须坐在玻璃板/卡片上**（窗口底太透，黑壁纸下正文只有 4.5/2.5）；
- **文字色跟底走**：`on_accent_color()`（浅白/深黑）、`on_glass_blue_color()`（浅深字/深白字）、危险红字、`TEXT_SECONDARY_*`；
- **新增文字表面必须进门禁**（实渲笔画量，不是"底色 vs 声明色"）——表头就漏过一次（5.9:1）；
- 禁用态变灰不隐藏；QSS 必须显式写禁用配色。

### 3.4 弹出层（独立顶层窗口）规则

1. 材质降级链：**亮边缘玻璃面**（渐变 + 亮边）模拟 —— 弹窗没有 Acrylic、不合成逐像素 alpha；
2. 整窗铺满（快照 / 环境背景 / 纯色）；QSS 里**不要留"没人画"的像素**——给控件写 `transparent` 前确认**没人继承它**（`QComboBoxPrivateContainer` 继承了 `QComboBox` 的 transparent → 整个下拉列表墨黑；已显式给不透明底）；
3. `apply_popup_chrome()` 抹 DWM 边框（34 = COLOR_NONE）；⚠ 函数里 `QApplication` **必须函数内 import**（模块顶层没有 → NameError 被 except 吞 → "永远返回 False"，白跑好几轮）；
4. 对话框用 `GlassDialog`（自带背景 + 自己开 DWM + 圆角 18 + popup chrome）；**自绘阴影不画**（顶层窗口同样被窗口矩形裁）→ 交给系统窗口阴影。

### 3.5 二级弹窗（对话框 / 消息框）的玻璃底 —— V1.2.1 定稿

用户的判据只有一句：“**弹窗后面是什么，玻璃里就该看到什么**”。所以风景**不能自己造**：

```python
# widgets.py：弹窗（GlassDialog / GlassMessageBox）共用 _GlassPopupBase
showEvent:                       # ⚠ 必须在 super().showEvent() 之前（此时窗口一帧都没画过）
    snapshot_screen(geometry ± SNAPSHOT_MARGIN)   # → 整屏快照(局部) + 覆盖的全局矩形
paintEvent:
    crop_snapshot(shot, region, 窗口矩形)         # ① 整窗铺满（含圆角外；不铺=纯黑）
    paint_liquid_glass(..., backdrop=裁出的块, origin=SNAPSHOT_MARGIN,
                       params=TIER_POPUP)         # ② 玻璃面（风景与身后逐像素对齐）
```

1. **为什么不能自己造风景**：`build_backdrop()` 里没有壁纸、没有身后的卡片 ⇒ 对话框是一块
   **惨白浮板**（用户 2026-10-14 报的"第二级弹窗玻璃出错"有一半是它）。另一半是 `QMessageBox`：
   它**根本不在玻璃体系里**（不透明系统窗口）。
2. **消息框 = `GlassMessageBox(QMessageBox)`**：布局 / 尺寸 / 键盘 / 详细文字折叠全用 Qt 的，
   只换三处：透明窗口 + 自绘玻璃底、按钮换成 `GlassButton`、静态 helper 改回自己。
   ⚠ 主界面里用 `from .widgets import GlassMessageBox as QMessageBox` 改名引入 —— 40 多处调用点
     一行不改（业务逻辑与外观改动分离）。
   ⚠ `setStandardButtons` 被接管后 **`exec()` 的返回值要自己按标准按钮还原**
     （Qt 只认它自己造的按钮 ⇒ 否则 `exec() == int(StandardButton.Yes)` 永远为假）。
   ⚠ Qt 自造的「显示详情…」= 原按钮留在按钮盒里当执行器 + **玻璃代理**盖在上面
     （代理**不能**进按钮盒，否则一点就 `done()` 关窗），见 `UI_DESIGN.md` §7-36。
3. **三个几何硬约束**：① 快照要比窗口**四周各大一圈**（`SNAPSHOT_MARGIN=48`），否则折射带
   只能拉伸边缘像素；② 因此 `backdrop_image()` 的 (0,0) 是"窗口左上角 − margin"，
   取景原点必须走 `backdrop_origin()` / `widget_backdrop_origin()`（写死 0 = 弹窗内所有控件玻璃错位一圈）；
   ③ 整窗铺满按 `(0,0,w+1,h+1)` 画（125% 下差半格 = 一条黑线）。
4. **薄纱 = 基准 + 自适应**（浅 150 / 深 205，摆幅 ±110 夹在 [90,245]）：身后可能是纯黑窗口
   也可能是全白窗口，**没有窗口底垫着** —— 固定值两头堵：190 可读但像**磨砂白板**
   （用户 2026-10-14：“那些二级界面…液态效果没以前强了”）、150 在纯黑窗口上只有 5.2:1。
   ⇒ 往**正文色的反方向**推：浅色主题（深字）身后越暗越厚；深色主题（白字）身后越亮越厚。
   实测：纯黑 205 ⇒ 9.6:1；纯白 245 ⇒ 11.3:1；**亮/中景背景只用 ~95~130 ⇒ 明显更透**。
   ⚠ 实现细节：`paint_liquid_glass` 在深色主题下只认 `veil_dark`，显式给 alpha 必须同时给 `tint_color`。
5. **拿不到快照**（offscreen / 截图失败 / 平台不是 windows）→ 退回 `build_backdrop()` + 原点归零，
   玻璃关闭时整窗铺**不透明**纯色（保证自检可复现、旧系统可用）。
6. **⚠⚠⚠ 三条血泪坑（第二轮：用户报"左上角不明黑影"，全部实测）**：
   · **抓屏范围要把父窗口矩形并进来**：弹窗在 `showEvent` **之后**还会被 Qt 居中再挪一次
     （实测 (600,465)→(390,328)，**差 210px**）⇒ 只按当时几何抓，最终位置就在快照外。
   · **裁剪的四条拉伸带必须跑满整条边**（`_expand_to`）：只盖 `img` 那一段会**留四个透明角**。
     这两条叠在一起的后果完全一样：**透明黑（α=0、RGB=0）经过折射/模糊（只取 RGB）
     变成不透明黑** → 面板左/上边缘一道黑影。单测 `test_crop_snapshot_no_hole`。
   · **模糊量要比卡片重**（`POPUP_BLUR=32`，σ≈9px；56 太糊→看不出结构、16 能看到字的轮廓）：
     身后是主界面的深色文字/彩色块，按卡片那档 16（σ≈4.6）**还认得出形状**，透过来就是"污渍"。
   ☑ 排查手法：把**折射补丁本身**导出来（`build/p131_patch_dump.py`）与最终渲染逐点比 ——
     一刀切开"取景/模糊的问题"与"边缘层的问题"（我就是这么钉住的）。

### 3.6 留白与弹性

- 4px 网格：组间 16 / 卡内组间 12 / 行内 8 / 图标-文字 8；卡片内边距 16/14；
- **弹性留白必须有主**：多出来的高度只能给**指定控件**（输出页=提示词框；训练页=页尾 `addStretch(1)`）。**绝不能让 QLabel 吸收**（默认 Preferred 可长高，文字画在顶部 → 看上去"空出一大块"）。任何"给可伸展控件加上限"的改动先问：**弹性还留给谁？**
- 底栏每多一行要从提示词框里抽 ~40px，能同行就同行；
- **禁止改动**的实测校准值：`action_row=6`、`suffix_box=4`、`edit_suffix min 66`、`runAction padding 6px`、`iconOnly 6px 9px`、全局字号 13px。

### 3.7 胶囊 / 半圆

- 半径 = `min(w, h) / 2`（容器/滑块/条目三者一致）；
- **不要用 QSS `border-radius`**：半径超过半高时 QSS **忽略圆角直接画方框**（"选中哪个模式哪个带框"）。容器与边框**自绘**；
- 选中/基础两态的 `border` 都是 `1px solid transparent`（**宽度两态必须相同**，边框宽度是尺寸的一部分）。

### 3.8 图标与 DPR（`glyphs.py`）

- 图标程序化绘制，**禁止图标字体**（缺字形风险）；
- ⚠ **DPR 双缩放坑**：带 DPR 的 QPixmap 上 Qt 会自动再叠一次缩放 → 规则 = **先按物理像素画完（手动 scale 含 dpr）→ 最后才 `setDevicePixelRatio`**；
- 强调玻璃上的图标用 `on_accent_color()` / `on_glass_blue_color()`，不能用 `theme_text_color()`（亮青底+黑图标 = 2.4:1，用户圈过那个"看不清的播放键"）。

---

## 4. 硬约束（违反必炸；完整 37 条见 `UI_DESIGN.md` §7）

**绘制/进程类**
1. **`paintEvent` 里抛异常 = 进程崩（0xC0000409）**，异常守卫救不了——空判、getattr 兜、别在 paint 里做资源创建；`CombinedTransform`、`QRect(int)`、QPainter 导入，全是这里踩过的；
2. **`paintEvent` 里不建 QPixmap**（offscreen 下 0xC0000005）；缓存全用 QImage，挂控件；
3. **玻璃引擎只收整数 `QRect`**：传 `QRectF` → TypeError → 0xC0000409；
4. **`CompositionMode_Source` 用完必须还原 `SourceOver`**：之后任何 α=0 的绘制变成"擦除"（离屏渲染必中招）；
5. 顶层窗口 `WA_TranslucentBackground` **必须在构造函数里设**（不能等 showEvent；`grab()` 验证不了透明，要看 `GWL_EXSTYLE` / 真屏像素）。

**QSS 类**
6. **不写子控件规则**（`::indicator` / `::down-arrow` / `::up-arrow` / spin 上下按钮）：一写 `QStyleSheetStyle` 就接管绘制 → 底变不透明方块 + 箭头消失（"并发数调整按钮消失"）；自检会扫 QSS 文本，**注释里也不能出现这些规则名**；
7. **QSS 注释必须成对、正文不能有字面量 `/*`**：写坏一处 → **它之后的规则全部静默失效**（害过两次"胶囊两头不圆"）；gui 自检有 `count("/*")==count("*/")` 断言；
8. **`transparent` 要确认没人继承**（下拉容器 → 墨黑）；拿不准给显式底色；
9. **QSS `border-radius` 超半高被忽略**（胶囊必须自绘）；**控件 1px 边框不许去掉**（宽度是尺寸的一部分）；
10. **界面上任何按钮都必须是 `GlassButton` / `GlassSeg`**（普通 QPushButton 只有通用白底；已漏过四次；改按钮跑 gui 自检的「按钮全量」用例）。

**窗口/DWM 类**
11. `set_app_user_model_id()` 必须**早于任何原生窗口创建**；`_enable_glass()` 在 show() 之前；主题切换只重刷颜色；
12. **DWM 与玻璃模式解耦**：`enable_window_backdrop()` 逐候选（38=3→38=2→1029→17）试设 + **读回确认**；失败 ≠ 不能开玻璃（"看不见桌面"往往是我们自己的漆盖死了）；
13. **弹窗要 `apply_popup_chrome()`**（34=COLOR_NONE；别动 33；`QApplication` 函数内 import）；
14. 逐像素透明窗口整窗底图按 `(0,0,w+1,h+1)` 画。

**缓存/退出类**
15. 缓存挂控件、键带 `origin` / 圆角 / dpr；**别名情形（A/B）清全部控件缓存 + 数调用次数**；
16. 装饰（事件过滤器 + QProxyStyle）退出前拆干净：`shutdown_ui(app)`；`QProxyStyle(base)` 接管 base 所有权——只能 wrap `QStyleFactory.create()` 的新实例，**不能 wrap `app.style()`**（双重释放）；实例记在 `app._glass_style` 上（装了 QSS 后 `isinstance(app.style(), GlassStyle)` 恒为假）；
17. **不要用 `QGraphicsDropShadowEffect`**：整窗（含文字）渲进离屏位图 → 逐像素透明窗口里文字混合两次。

**性能/测量类**
18. 模糊：真邻域平均、2 轮、轴 0 cumsum、通道自动判定（§1.3）；
19. **给逻辑分辨率图放大到设备像素的每一笔都要开 `SmoothPixmapTransform`**（默认关！漏了=最近邻=马赛克）；
20. 大图下采样（壁纸）用 **Pillow 全解码 + 逐级 BOX + 末步 LANCZOS**（Qt 缩读是最近邻，16384→8192 直接丢一半像素，锯齿擦不掉）；`QImageReader` 有 256MB 分配上限且按原尺寸算（`setScaledSize` 也救不了）→ 临时 `setAllocationLimit(0)`；
21. **改 Python 源码别用 PowerShell `Set-Content -Encoding utf8`**（PS 5.1 写 BOM → `i18n_scan` 直接 SyntaxError）；
22. 新增带 `T()` 的文案/日志必须进 i18n 词表（否则 i18n 门禁红）。

---

## 5. 事故档案（症状 → 真因 → 解法）

### 5.1 症状速查表

| 症状 | 真因（已定位） | 解法 | 验证 |
|---|---|---|---|
| 全屏后"空出一大块" | QLabel 吸收了弹性（文字画顶部） | 弹性交给指定控件；去掉提示词框的 maximumHeight | `test_prompt_box_absorbs_slack` |
| "马赛克"（整块、含中间） | 背景铺窗口底没开 `SmoothPixmapTransform`（1.25× 最近邻放大） | 开 hint；壁纸降采样走 Pillow | `probe_backdrop_dpr`（重复列 22.7%→3.3%） |
| "条带样错位"（加壁纸明显） | 折射分段重采样 + Qt 对小数的逐段取整 | 逐像素位移 + 双线性（§1.4） | `probe_artifacts` / `cs1_strip.py` |
| "线条"（壁纸下） | 中间区采样错位 band（`patch[y,x]` vs `patch[band+y,band+x]`） | 修正对位 | 边带/中间交界跳变 77→无 |
| 输入框里"马赛克/方块斑" | 单轮盒式模糊（核是矩形） | 2 轮（σ 对齐 0.354×factor） | `probe_artifacts` 尖峰比 |
| 阴影变"硬边方块" | 模糊写死"只模糊 RGB" → alpha 保留硬边 | 按通道自动判定（剪影走 1 通道） | 下缘 alpha 剖面多像素渐变 `50 47 41...` |
| 图标"被遮盖"（125% 屏） | QPainter 对带 DPR 的位图再叠一次缩放 | 先画完再 setDevicePixelRatio | dpr=1.25 三条边探测 |
| "并发数"调整按钮消失 | QSS 写了 spin 子控件规则 | 几何+箭头全部 GlassStyle 自绘；QSS 无规则 | gui 自检扫 QSS 文本 |
| "下拉全黑" | `QComboBoxPrivateContainer` 继承 transparent | 显式不透明底 | `probe_popup_layered` |
| 菜单"黑边/细框" | ① 底图取整差 1 设备像素（撕裂）② 快照对了但留白没铺 | `round(tl×dpr)−round(region×dpr)`；`MENU_BASE_BLUR=0` | `probe_popup_snapshot_check`（差 0/0/4） |
| 弹窗"四边一圈方框" | **DWM 给弹窗画的 1px 边框**（offscreen 量不到！） | `apply_popup_chrome`（34=0xFFFFFFFE；别动 33） | `probe_menu_real` 抓真屏（跳变 53→无） |
| "胶囊两头不够圆" | QSS 注释事故 → 之后规则全被静默丢弃 | 修注释 + gui 断言 `/*` 配对 | 断言 + 截图 |
| "选中哪个模式哪个带框" | QSS `border-radius` 超半高被忽略 | 自绘胶囊；两态同一 `1px transparent` 边框 | 截图 |
| "每次留下阴影残留" | 柔光超出控件矩形被硬裁 | 三条路：留 pad / 容器代画 / 改内部厚度带 | `probe_capsule_leak`（17~105→0） |
| "右侧还有阴影残留"（切页后） | 投影由容器画，几何变化未重绘 | `_ShadowHosted` | gui 用例 |
| "卡片模糊成一整块/没有悬浮感" | 面板自画阴影被裁掉；整卡高的底部内阴影把下缘压暗 | 阴影交父级；下缘只能变亮不能变暗；1px 极细描边 | 像素剖面 / `probe_band2` |
| "中间更黑"（所有液态处） | 软体积层固定 11px 笔盖住小控件 | v2.1：band 收缩 + 羽化同心环 | `probe_edge_band`（22%/12 判据） |
| "开始按钮边缘有问题" | 软层内边界圆角 = radius−band | 着色档 `soft_scale=0.35` | `probe_primary_edge`（1~2→0） |
| "三个蓝色不一致" | 四处各自取色 | 统一 `GLASS_BLUE` + 同 alpha；文字色跟底重算 | `probe_contrast` 玻璃蓝一致性 ≤40 |
| "字看不清"（表头/菜单带） | 探针只量"底色 vs 声明色"，盖不住"文字色选弱了" | 实渲笔画分位量；表头加 `table_fill` | 5.9→7.3:1 |
| 切换后文字/底色异常（试片） | `CompositionMode_Source` 没还原 | save/restore | 离屏渲染 |
| 退出 0xC0000005（随机） | 模块级 QPixmap/缓存活过 QApplication；装饰没拆 | 缓存挂控件；`shutdown_ui` + atexit | `clip_scan_safe`（自动重试×3） |
| "时崩时过"的 0xC0000005 | 位移 > band → 越界读（表面是谜题） | `_refraction_geometry` 夹住 `strength ≤ 0.9×band` | 修复后消失 |
| 大壁纸"读不出来" | QImageReader 256MB 上限（按原尺寸） | `setAllocationLimit(0)` + 缩读 | 1.17s 读出 |
| 壁纸锯齿（只有大图有） | Qt 缩读=最近邻 | Pillow 全解码 + BOX/LANCZOS | `probe_resample_quality`（3.04%→0%） |
| **二级弹窗是一块「惨白浮板」**（与身后环境胫节） | `GlassDialog` 的风景是**自己合成的环境底**（没有壁纸、没有身后的卡片） | 弹出前抓屏当风景（§3.5） | `build/p131_dialogs.py` 真机截图 |
| **弹窗左上角"不明黑影"**（一道灰带/黑边） | ① 弹窗在 `showEvent` 后又被 Qt 居中挪位 ⇒ 最终位置在快照之外；② `_expand_to` 的四个角没填满 ⇒ **透明黑**被折射/模糊变成**不透明黑** | 抓屏范围并入父窗口矩形 + 四条拉伸带跑满整条边 | `test_crop_snapshot_no_hole` + `build/p131_patch_dump.py`（补丁剖面） |
| **弹窗"液态感变弱"**（像磨砂白板） | 为保可读性把薄纱固定顶到 190 ⇒ 亮背景下弹窗几乎不透了 | 薄纱改成**基准 150 + 按身后亮度自适应**（摆幅 110）；模糊 56→32 找回结构 | `build/p131_popup_contrast.py`（六背景全 ≥7）+ `p131_popup_strength_ab.py`（强度 A/B） |
| **消息框根本没有玻璃** | `QMessageBox` 是不透明系统窗口；QSS 的 `QDialog{background}` 给它一块死灰底 | `GlassMessageBox`（继承它，只换绘制与按钮） | `test_glass_message_box` |
| 弹窗里「显示详情…」是一块白胶囊 / **一点就把对话框关了** | ① Qt 自造按钮拿的是 QSS 通用白底；② 把代理按钮用 `addButton` 进了按钮盒 ⇒ 点击走 `QMessageBox::_q_buttonClicked` → `done()` | 原按钮留按钮盒当执行器（抹成透明）+ 玻璃代理盖在上面、几何镜像、转发 click（§7-36） | `test_glass_message_box` 第⑤项 + `build/p131_adopt_probe.py` |
| **主窗口窗口底“停在上一个界面”/一片黑** | 把弹窗那套“抓屏 + 模糊”搬到窗口底，但抓屏只在“窗口不可见”时做 ⇒ 背景是**旧画面**（且 `showEvent` 里抓会抓到**自己**） | 用 `WDA_EXCLUDEFROMCAPTURE` **排除自己** ⇒ 随时可拍干净桌面（`_refresh_behind` 120ms 刷一次） | `build/p135_exclude_capture.py`（排除前 115 / 后 61）+ `build/p135_realtime_final.py`（实时性差异 57.8） |
| **主窗口窗口底“看不到桌面”** | ① 假定了 DWM Acrylic 会模糊身后（实测只做透明、MTF=1.00）；② 更关键：**DWM 根本没合成客户区**（窗口底 α=0 + WS_EX_LAYERED + BlurBehind 后窗内仍 237 白）；③ `_enable_glass()` 没作废 `__init__` 缓存的那张 **α=255 不透明背景** | 自己实时抓屏 + `blur_image`（同弹窗）；`_BASE_TINT` 96→**75**；`_enable_glass()` 里 `self._backdrop = None`；身后有真东西时色斑/光带按 `_AMBIENT_DWM_SCALE` 让位 | `build/p134_alpha_zero.py` + `build/p134_dwm_global.py` + `build/p134_final_judge.py`（窗外 67 / 窗内 239 → 修后窗内 136） |

### 5.2 三个"最贵"案例的完整复盘（怎么找真因，比结论更重要）

**A. "马赛克"追了五轮（误诊 2 次）**
分段折射 → 改细段数（无变化）→"缩太狠"→多级金字塔（还有格子）→ 导出中间产物放大看（8px 格子）→ 重写真邻域平均 → 仍报马赛克 → 终于定位：**背景那一笔没开 `SmoothPixmapTransform`**（`paint_liquid_glass` 一直开着，只有 `paint_window_background` 漏了——**不对称就是线索**）。
教训：① 先把**中间产物导出放大看**再归因；② 三种度量（周期强度/方差/并排截图）结论一致才算定案；③ 用户观察"只有加壁纸才有""只是图片变糊导致马赛克也变糊了"都是**正确线索**，要对上；④ 物理可预测的判据（"1.25× 最近邻 ⇒ 约 1/5 相邻设备列相同"）比看图硬。

**B. "方框"追了三轮（误诊 2 次）**
先怀疑"控件只剩一圈描边" ✗ → "抠图多 1px"（是真伪影但不是那圈框）✗ → **抓真实屏幕**逐像素：四边各 1px 线、正好压在窗口外缘（跳变 53/60/65/40）→ 把 34 设成纯红 → 线变红 → 定案 = **DWM 窗口边框**。
教训：**offscreen 里量不到的系统装饰（DWM）必须抓真实屏幕**；探针的 A/B 要设计干净（别把"已被前一步抹掉的状态"当新证据）。

**C. 退出期 0xC0000005（环境性偶发 vs 真回归，怎么分辨）**
症状：`menu_crash_probe` 约 7/8 次崩、`clip_scan_safe` 时崩时过。分辨方法：**把新实现用环境变量切回旧的，各跑 8 次对照**（实测新 7/8 vs 旧 7/8 = 完全一样 → 与本轮无关，是这台机器/offscreen 的时序问题）。**别为它改业务代码**；先跑对照实验再说。门禁工具自带重试（`clip_scan_safe` ×3）来保持可用。

---

## 6. 自检方法

### 6.1 门禁命令（每次改 UI 至少跑这些）

```powershell
.\.venv\Scripts\python.exe tools\smoke_test.py            # 非 GUI 全链路
.\.venv\Scripts\python.exe tools\gui_smoke_test.py        # GUI 全量（要全绿 + 退出码 0）
.\.venv\Scripts\python.exe tools\i18n_scan.py             # 词表（1049+/0；新增 T() 必须进词表）
.\.venv\Scripts\python.exe tools\clip_scan_safe.py        # zh+en 文字裁切（0 处；崩溃自动重试×3）
.\.venv\Scripts\python.exe tools\copy_style_scan.py       # 文案规范（174 条 0/0/0）
```

`tools\gui_smoke_test.py` 里和玻璃直接相关的用例（改动 UI 后盯这些）：
`test_glass_layers`（30 次重绘 alpha 不变=不重影）、`test_window_surface`（offscreen 不启用逐像素透明、底色一致）、`test_menu_strip`（玻璃=卡片同宽同位）、`test_glass_menu`、`test_water_drop`、`test_inner_action_panel`（**内含 QSS 注释成对断言** `count("/*")==count("*/")` + 自绘不抛异常）、`test_buttons_are_glass`（**按钮全量**：全部顶层窗口按钮必须自绘玻璃）、`test_glass_message_box`（**弹窗玻璃四项契约**：按钮自绘 / 标准按钮中文 / `exec()` 还原标准按钮 / 取景原点 / 详情按钮代理且不会误关窗）、`test_action_icons`（dpr1.25 边框探测）、`test_prompt_box_absorbs_slack`、`test_qt_messages`（新 Qt 警告即失败）。

### 6.2 光学 / 像素探针（改对应参数就跑；都在 `build\`）

| 探针 | 对象 | 门槛 / 看点 |
|---|---|---|
| `probe_contrast.py` | 对比度（6 张极端壁纸合成）| 正文 ≥7 / 次级 ≥4.5 / 控件文字 ≥4.5 / 玻璃蓝差 ≤40；`ACB_CONTRAST_WALL=1` 跑带壁纸轮（只打印不判定） |
| `probe_perf.py` | 性能 | 冷 < 90ms / 热 < 2ms |
| `probe_edge_band.py` | 边缘软层剖面 | 带宽占比 ≤22% 且内缘跳变 ≤12 灰阶；`--legacy` 应失败（证明有牙齿） |
| `probe_capsule_leak.py` | 自绘控件外沿残留 | 形状外 alpha ≤4（新自绘胶囊/透镜必加进去） |
| `probe_primary_edge.py` | 着色按钮边缘 | 内缩 3px 内"明显偏白" = 0 |
| `probe_sdf_verify.py` | 折射位移场（数值反解） | 中间区 0 / 单调 / 四角 P99.9 / 色差范围 |
| `probe_artifacts.py` | 模糊/条纹伪影 | 细网格尖峰比 ≈1.0（单轮盒会到 2.0 = 不合格） |
| `probe_backdrop_dpr.py` | 背景 DPR 放大 | 重复列/行比例（修复后 3.3% / 0.0%） |
| `probe_menu.py` / `probe_menu_real.py` / `probe_menu_align.py` | 菜单材质 / 真屏四边 / 对齐 | 正文 ≥7；四边无 1px 线；玻璃==卡片矩形 |
| `probe_popup_layered.py` / `probe_popup_snapshot_check.py` | 弹窗透明 / 快照 | 整窗已画（4 点 alpha ≥200）；留白=真屏（2~8/255） |
| `p131_popup_contrast.py` | **弹窗**文字对比度（6 张极端屏幕内容 × 浅/深） | 正文 ≥7（最差实测 浅 8.21 @纯黑 / 深 8.14 @全白） |
| `p131_dialogs.py` | **真机**截图所有二级弹窗（含展开详情 / 输出完成） | 出 `build/p131_screen_*.png`；配 `p131_crop.py` 裁放大图 |
| `p131_corner_px.py` | 弹窗四角/四边是否发黑 | 有/无弹窗两张逐点比：Δ 小、且**不是纯黑** |
| `p131_patch_dump.py` | **折射补丁本身**（玻璃真正贴上去的那张图） | 与最终渲染逐点比 —— 切开"取景/模糊"与"边缘层"归属 |
| `p131_topleft.py` | 左上角剖面 + 快照 A/B（清掉快照重画） | 边缘竖剖应当均匀浅色（有黑影时会是 204 这种暗值） |
| `p131_crop_unit.py` | 裁剪/模糊是否留**透明缺口**（不依赖真机） | 四种溢出情形均不得有 α<200 的像素 |
| `p132_glass_backdrop_probe.py` | 窗口底身后那层**到不到位**（棋盘：透过率 + 高频 MTF） | MTF≈1 且透率 100% ⇒ DWM 只做了透明，**必须自己模糊**（V1.2.1 的判据） |
| `p132_ba_left_grid.py` / `p132_base_before_after.py` | 窗口底改造前后真机 8× 放大对照（左/右两侧） | `build/p132_ba_left_grid.png` / `build/p132_ba_strip_light.png` |
| `p132_show_base.py` | 浅/深两主题的窗口底成品图 | `build/p132_final_strip.png`（给用户看的那张） |
| `p132_behind_cost.py` | 抓屏 / 各档分辨率模糊的耗时 | 整屏直接糊 631ms ⇒ 必须降 1/3（~40ms） |
| `probe_refraction.py` | 折射强度 | ⚠ 绝对值已被历史台阶抬高，**改用同一量法下档位间的相对比较** |
| `probe_dwm_order.py` / `tools/dwm_diag.py` | DWM 材质诊断 | 显示/隐藏同区域差 ~48 灰阶 = 材质真的在画 |
| `glass_samples_v2.py` / `glass_variants.py` | 调参试片 | 改薄纱/档位前先出四档试片给用户圈定 |
| `probe_capsule_leak` 同族：`probe_switch*.py` / `probe_slider_lens.py` | 新控件试片 | 出 4× 放大图，重点看边界外残留 |

### 6.3 测量黄金法则（都是白跑好几轮换来的）

1. **真实窗口 / 真实屏幕**：DWM、系统装饰、弹窗路径，offscreen 下量不到（offscreen 还会导致 windows11 样式不存在、回落 fusion——"弹窗相关结论必须在真实平台量"）；
2. **`win.grab()` 返回设备像素**：坐标换算是 `x_dev = round(x_logical × dpr)`；拿逻辑坐标直接索引截图 = 量到别处；
3. **别用"整窗 grab + 肉眼看"当证据**：柔光残留只差十几灰阶，要写数值判据（如"形状外 alpha ≤4"）；
4. **A/B 要清对缓存**（挂控件上，清 `[w]+w.findChildren(QWidget)`）+ **数调用次数**证明实验跑起来；
5. **参考实现要独立**："和自己生成的参考逐位一致"≠正确（参考本身可能同样错）；
6. 动画要用 **`QTest.qWait`** 推进（`processEvents` 不动时间驱动动画）；几何要 **`show()` 之后**再读（未 show 的几何是垃圾）；
7. 探针**不能 show 菜单**（offscreen 警告会被 `test_qt_messages` 判失败）→ 用 `sizeHint()+actionGeometry()+render(QImage)`；
8. 偶发崩溃：**至少 6 次重复**再下结论；对照实验用环境变量切换实现（§5.2 C）；
9. 采样点要选对：量"白边最强处"（左缘中点；顶边中点按设计没白）、别用"首个蓝像素距离"（抗锯齿骗人），量**面积/厚度**；
10. 壁纸相关探针：**先把 `APPDATA` 指到临时目录再 import acb**（否则真写用户数据目录）；
11. 判据要"有牙齿"：改完故意把控件挤窄，看扫描器**报不报**（别只看它绿）；
12. 三种度量结论一致才算定案；先导出中间产物放大看，再谈归因。

---

## 7. 新增 UI 组件的落地流程（checklist）

1. **选层级** → 从 §0.2 表里选：窗口底 / 卡片 / 悬浮栏 / 卡内子面板 / 控件？
2. **选档位与薄纱**：面板用 `TIER_DEFAULT`；控件凹 = `TIER_CONTROL`+64；凸 = `TIER_BUTTON`+178；着色 = `TIER_BUTTON_ACCENT`+`GLASS_BLUE`；弹出 = `TIER_MENU`。
3. **继承正确的基类**：
   - 按钮 → `GlassButton`（自动 `_ShadowHosted`、自绘玻璃、QSS 只管文字）；
   - 输入类 → `GlassInput` / `GlassCombo` / `GlassSpin`；
   - 面板 → `Card` / `GlassBar` / `InnerBar` / `GlassDialog` / `GlassMenu`；
   - 全自绘控件（如开关/滑块）→ 照 `GlassSwitch` 模板：**能复用 QCheckBox/QSlider 就复用**（保住调用方 API 与测试），`paintEvent` 全自绘，覆盖 `sizeHint`/`minimumSizeHint`，提供 `text_hint_width()`（裁切扫描用）。
4. **自绘控件四问**：
   - 我画的东西**超出自己矩形**吗？（柔光 → 留 pad ≥15px / 容器代画 / 改内部厚度带）
   - 我破坏了 QSS 子控件规则吗？（不要写 `::indicator` 等）
   - 我动了尺寸吗？（边框 1px 保留；胶囊 radius=min/2 自绘）
   - 焦点圈有地方画吗？（开关教训：`PAD=3`）
5. **文字色跟底走**（`on_accent` / `on_glass_blue` / `danger` / `TEXT_*`）；禁用态显式配色。
6. **i18n**：新文案/日志进词表；跑 `i18n_scan`。
7. **加自检**：gui 用例（构造 + 关键断言）+ 如涉及光学 → 加进 `probe_capsule_leak` 的自绘清单。
8. **跑门禁**：§6.1 全套 + 相关探针；截图浅/深两主题目检（grab 前记得让窗口 `show()`/`setEnabled` 状态正确）。

---

## 8. 移植到其他项目

### 8.1 最小集（从 `acb/ui/widgets.py` 复制，按依赖顺序）

| # | 内容 | 说明 |
|---|---|---|
| 1 | `blur_image` + `_box_axis0` + `_array_u8_from_image` | 模糊引擎（唯一第三方依赖：numpy；**缺 numpy 时优雅退化为不模糊**） |
| 2 | `draw_refracted`（分发器）+ `_draw_refracted_sdf`（**默认走这条**）/ `_draw_refracted_axis`（保留 A/B，勿接线） | 折射；含两条不变量与双线性采样 |
| 3 | `GlassParams` + `_refraction_geometry` + `_ring_luminance` + `refracted_patch` | 参数模型 + 补丁缓存 |
| 4 | `draw_panel_edge_v2` + `_edge_soft_*`（band/rings/soft_gradient）+ `_EDGE_FLOOR_*` + `edge_overlay` | 边缘模型 v2.1 + 位图缓存 |
| 5 | `paint_liquid_glass` + `paint_control_glass` + `paint_floating_glass` | 单块玻璃入口 |
| 6 | `build_backdrop` + `_window_surface_alpha` + `paint_window_background` + `paint_window_glass_edges` + `window_tint` | 环境背景与窗口底 |
| 7 | `_panel_shadow_pixmap` + `paint_panel_shadow` + `paint_float_shadows` + `_ShadowHosted` | 投影系统 |
| 8 | 控件族：`GlassButton` / `GlassInput` / `GlassCombo` / `GlassSpin` / `GlassSwitch` / `GlassSlider` / `GlassSegGroup`+`_SegPill` / `GlassMenuBar` / `GlassMenu` / `GlassDialog` / `Card` / `GlassBar` / `InnerBar` | 按需取 |
| 9 | `GlassStyle` + `ensure_glass_style` + `ensure_water_drop` + `shutdown_ui` | 自绘指示器/箭头 + 退出清理（**整套一起拿，别只拿一半**） |
| 10 | `enable_window_backdrop` + `apply_window_chrome` + `apply_popup_chrome`（Windows 可选） | 全部"尽力而为、失败静默" |

### 8.2 适配点（新项目必须替换的动力）

- `_current_dark` / `_current_glass` / `_dwm_backdrop` 模块级全局：由你的主题系统在切换时赋值（本项目 = `apply_theme(app, dark, glass)`）；
- `T()` / `TF()` / `caption_sep()`（i18n 包装）：替换为纯字符串或你的翻译器；
- `window_backdrop(widget)` 约定：窗口类提供 `backdrop_image()` 方法（缓存 `build_backdrop(size, dark, glass, wallpaper)`）；
- `SPACE_*`、`LABEL_TEXT_PADDING` 等布局常量：可整体保留（4px 网格）；
- `paint_liquid_glass` 的 `owner` 参数必须传**会长期存在的控件**（缓存挂它身上）；
- 若没有 `shutdown_ui` 的调用点：在 `QApplication.aboutToQuit` / atexit 里调一次。

### 8.3 集成步骤（七步跑通）

1. 复制 §8.1 的 1~7（引擎 + 背景 + 投影），写一个最小窗口：`paintEvent` 里 `paint_window_background` + `super()`；
2. 加 `Card`，放两个 `GlassButton`和一个 `GlassInput`；跑起来应能看到：卡片有模糊折射、按钮凸、输入凹；
3. 接 `enable_window_backdrop`（Windows）或直接走"纯色回退"（非 Windows 完全可用，只是看不见桌面）；
4. 接 `apply_theme`：切深色，确认薄纱/文字色/边缘全变；跑对比度探针（把它的 6 张壁纸逻辑抄过去）；
5. 接 `GlassMenu` / `GlassDialog`：**先把"整窗铺满 + popup chrome + QSS padding=SHADOW_PAD"三件做对**，否则必出黑边/方框；
6. 接 `GlassStyle`（自绘指示器/箭头）：跑一遍"没有 QSS 子控件规则"的检查；
7. 接 `shutdown_ui` + atexit；连开/关 20 次窗口 + 切 20 次主题，退出码必须全 0。

### 8.4 平台/环境降级矩阵

| 环境 | 行为 |
|---|---|
| Windows 11 + DWM 可用 | 全效果：Acrylic 桌面透出 + 自绘玻璃 |
| Windows 10 / DWM 失败 | 自绘玻璃照常；窗口底 255 不透明（`_AMBIENT_SELF_SCALE` 让风景自己撑起来） |
| 非 Windows | 删/绕开 DWM 三个函数即可；其余纯 Qt 绘制，全部可用 |
| offscreen / 无 GUI 测试 | `enable_window_backdrop` 直接返回 False（平台名拦截），全走纯色回退——**自检就是在这条路径上跑** |
| 无 numpy | `blur_image` 返回原图（降级为"高透玻璃"，不崩） |

---

## 9. 代码索引（`acb/ui/widgets.py` 速查）

| 区块 | 关键函数/类 |
|---|---|
| 常量 | `LABEL_TEXT_PADDING` / `SPACE_*`（约 110-130 行）；`_BASE_TINT` / `_WALL_ALPHA` / `_SOLID_TINT` / `_DARK_BASE_TARGET_LUM` / `_AMBIENT*`（约 1680-1800）；薄纱与档位（约 2440-2530 + 4870-4960） |
| 背景 | `build_backdrop` / `window_tint` / `paint_window_glass_edges` / `paint_window_background` |
| 模糊 | `_box_axis0` / `blur_image` |
| 折射 | `draw_refracted` / `_draw_refracted_sdf`（默认）/ `_draw_refracted_axis`（保留 A/B，勿接线）/ `refracted_patch` / `_refraction_geometry` / `_ring_luminance` |
| 边缘 | `draw_panel_edge_v2`（当前）/ `draw_panel_edge`（4 笔旧版）/ `draw_panel_edge_stacked`（8 笔旧版，均勿接线）/ `edge_overlay` / `_edge_soft_*` |
| 主入口 | `paint_liquid_glass` / `paint_control_glass` / `paint_floating_glass` / `clip_to_round_rect` |
| 弹窗取景 | `snapshot_screen` / `crop_snapshot` / `_GlassPopupBase`（`_grab_popup_backdrop` / `backdrop_image` / `backdrop_origin` / `_paint_popup_glass`）/ `widget_backdrop_origin` / `window_backdrop` |
| 投影 | `_panel_shadow_pixmap` / `paint_panel_shadow` / `paint_float_shadows` / `_ShadowHosted` |
| 控件 | `GlassButton` / `GlassInput` / `GlassCombo` / `GlassSpin` / `GlassSlider` / `GlassSwitch` / `GlassSegGroup`+`_SegPill`+`GlassSeg` / `GlassMenuBar`+`paint_menubar_item_pill` / `GlassMenu` / `GlassDialog` / `GlassMessageBox`（继承 `QMessageBox`，主界面里改名成 `QMessageBox` 用）/ `Card` / `GlassBar` / `InnerBar` |
| 装饰 | `GlassStyle`（QProxyStyle）/ `ensure_glass_style` / `DropOverlay`+`WaterDropFilter` / `ensure_water_drop` / `shutdown_ui` |
| Windows | `enable_window_backdrop` / `dwm_backdrop_ok` / `apply_window_chrome` / `apply_popup_chrome` / `apply_mica`（未接线） |
| 主题色 | `is_dark_theme` / `theme_text_color` / `on_accent_color` / `on_glass_blue_color` / `semantic_color` / `stage_state_color` |

---

## 附：一句话原则（背下来）

1. **玻璃 = 身后的内容被"模糊 + 边缘位移 + 薄纱 + 一层边缘"** —— 中间永远不动。
2. **凹比卡片暗、凸比卡片亮、悬浮只有卡片有投影**（投影由父级画）。
3. **柔影需要真实空间，而控件只能在自己的矩形内绘画** —— 没余量就画进形状内部。
4. **一层边缘**：同色同向并成一层，异色异向必分层。
5. **一切"看不见的像素"都会变成纯黑或残留**：弹窗整窗铺满、阴影抠干净、缓存清对地方。
6. **改数字之前先想"文字还能不能读"**：对比度门禁是硬约束，审美优化都得绕着它走。
7. **offscreen 只能测逻辑，屏幕上的真相要用真屏像素量**。
8. **"和自己生成的参考一致"什么也证明不了**——参考要独立，判据要物理可预测。
9. **弹窗的风景只能靠"弹出前拍屏"**：顶层窗口拿不到父窗口的背景图，自己造一张一定与身后胫节。
10. **系统说“已生效”≠ 它真在做事**：DWM 材质读回 3 也不代表它模糊了（实测 MTF=1.00），
    甚至**根本没合成客户区**。但**别急着用“自己拍屏”补** —— 主窗口的背景是**长命**的，
    实时抓屏会带来延迟感 + 全界面缓存重算（V1.2.1 走了一圈又退回来）；
    **短命**的弹窗才能用抓屏。
