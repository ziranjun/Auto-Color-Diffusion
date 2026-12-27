# -*- coding: utf-8 -*-
"""可选的相机观感匹配层：编码 sRGB → 编码 sRGB 的三线性 3D LUT。

它解决什么问题
--------------
现有观感层（``acb/edit/tone.py::estimate_hue_layer``）是「12 个色相扇区 × 3 个
明度带，每格一个饱和度增益 + 每扇区一个色相旋转」。它是**手工参数化**的：
  · 扇区边界处是硬切换（相邻扇区增益差被限制在 0.35 以内，但仍是台阶）；
  · 12×3 的网格无法表达「同一色相在不同饱和度下需要不同增益」；
  · 扇区内部的映射被强制成"绕 L 轴转 + 沿 C 轴缩放"，不能修正 L 方向的耦合。
本模块换成一座 **25³ 三线性 LUT**：输入 = 仅影调曲线之后的编码 sRGB（与现有
观感层的输入完全相同），输出 = 目标编码 sRGB（相机嵌入 JPEG）。它不绑定任何
扇区/明度带假设，能力上限高得多；是否更好由留出集 dE 与低通 dE 决定。

为什么用 CG（共轭梯度）而不是"残差溅射 + 模糊"
-----------------------------------------------
把 LUT 看成线性模型：每个像素的输出只由它所在格子的 8 个角点按三线性权重
加权决定，所以整幅图满足

    y ≈ A x        x 是 size³×3 个节点值（未知），A 每行只有 8 个非零

这是一个标准的**线性最小二乘**问题。显式构造 A 需要 (像素数 × 节点数) 的
矩阵（512 工作分辨率下也有 175000×46875，约 65 GB），完全不可行；但 A 的
结构极稀疏，AᵀA 可以隐式地算：

    (AᵀA v)  =  先对每个像素的 8 个角点按权重求加权和 s，
                再按同一组权重把 s 撒回 8 个角点

"先聚后撒"一趟就能算完，复杂度只与像素数成正比（8 次 gather + 8 次 scatter）。
于是用 **CG 在正规方程上迭代** 解 ``(AᵀA + λSᵀS + μI) x = Aᵀy + μx₀``，内存只要
几个长度 size³ 的向量。实测 size=25 时单次拟合（含预低通与留出评估）在 512
分辨率下约 0.7–1.2 秒、15 次迭代（本机同时有其它进程，耗时见探针）。
（"残差溅射 + 模糊"不是最小二乘：它把每个像素的误差直接摊到邻居，收敛性
和权重都没有定义，网格一密就会振铃。）

拟合前为什么要先低通（FIT_PREBLUR）
-----------------------------------
调用方按约定把两张图缩到 512 长边，但 512 上仍有约 0.5–1 px 的取景/几何错位。
在**逐像素**意义下这是典型的 errors-in-variables：输入的噪声会系统性地把
最小二乘解往"缩小动态范围"拉。实测 IMG_7478（不加预低通）：

    留出 dE：LUT 10.64  vs 恒等映射 10.34   ← 越修越差
    彩色 dC*：-3.63 → -4.87（本来缺饱和，拟合后更淡）

先把两张图各做半径 4 的 box 模糊（512 上 4 px = 2048 上 16 px，正好是验收
指标"低通 1/16"的尺度）再拟合，学到的就是**低频颜色映射**：

    留出 dE：3.07 vs 恒等 7.39；彩色 dC* 从 -3.63 收到 -2.5

中性灰轴：从软正则升级为硬约束
------------------------------
3D LUT 的 r=g=b 对角线同时是许多彩色格子的角点。彩色数据的拉力会让灰轴
**非单调**：早期实测 IMG_7478 在编码 0.62 处凹了 0.10（灰阶上一条可见暗带）。
第一版用软锚定（从近中性像素估一条灰轴曲线，μ=GRAY_ANCHOR 只拉 25 个对角
节点）把回退压到 0.029——但**软约束压不住 CG 解**：当画面里几乎没有中高亮度
中性像素时（天空蓝、墙红），数据项在灰轴上几乎没有拉力，GRAY_ANCHOR=10 相对
512² 个像素的数据项太小。实测把它喂一张 0→255 中性灰阶会得到
a* +5.96 / b* +5.07（(a,b) 距离 7.82）——中性灰被染成暖色，对修图软件是红线。

现在改为**硬约束**：

    LUT[i, i, i] = i / (size - 1)        （i = 0..size-1，三个通道都钉死）

并且**把中性灰轴整条线都做成精确恒等**，而不只是 25 个对角节点。做法是把未知
量换成**偏差** y = 节点值 − 恒等值（恒等映射是坐标的线性函数，三线性插值能精
确复现它，所以 A·ident 就是样本自身的坐标，数据项变成 A y ≈ ref − coord）。

**必须在构建正规方程时就消去这些自由度，不能"迭代完再投影回去"**。约束写成
y 的线性子空间：
  ① 对角节点 y[i,i,i] = 0（硬约束）；
  ② 每个对角格子 [i,i+1]³ 里"一个坐标高"的三个角点，偏差之和 = 0；
  ③ 同格子"两个坐标高"的三个角点，偏差之和 = 0。
②③ 的必要性：格子内中性点 (t,t,t)（f 为小数坐标）的三线性输出偏差是
    D(f) = f(1−f)²·S1 + f²(1−f)·S2      （两个对角角点的偏差已被 ① 置 0）
所以 D(f) ≡ 0 ⇔ S1 = S2 = 0。这两组角点只属于这一个格子（按最小坐标编号），
可以逐格独立地投影到"组内偏差和为零"的子空间（= 最小范数修正，不跨格传误差）。

正规方程因此写成 Q(AᵀWA + λS + μI)Q y = Q[AᵀW(ref−coord) − λS·ident]，其中 Q
是投影到上述子空间的算子。若只在每次 CG 之后把对角节点赋回恒等值：
  · 残差 r = b − A y 是在"投影后的 y"上算的，但 A_D d 这部分预测**没有**进入
    左端的算子（算子只对自由分量作用），于是每次投影都会在邻居节点上留下一
    份"凭空消失"的误差，CG 把它当成还没收敛的梯度继续追；
  · 这个残差序列不再对应任何二次型，PCG 的单调性被破坏：实测迭代数翻倍、
    最后几步 rel_residual 来回抖，网格越密越明显；
  · 投影本身也不是最优解：它满足约束，却**不是**约束下的最小二乘解，误差被
    推到邻居节点（近黑/近白最明显，那里对角节点的三线性权重最大）。
把 Q 放进左端、把约束并进未知量空间，解就是约束子空间上的精确最小二乘解，
CG 仍在对称正定系统上跑（Q M Q 在子空间上 SPD），收敛性与无约束时一致。

盒子约束（[0,1]）与灰轴约束会打架：相机 JPEG 的高光裁切会把近白节点拉过
1.0，直接 np.clip 又会破坏"组内偏差和 = 0"（实测灰阶 0.98 处偏 1.5 L*）。
两处处理：① 拟合时把 ref ≥ 0.995 的**高光裁切像素降权**（它们的目标本来就
不可知）；② 解完后在"盒子"与"灰轴子空间"之间做交替投影，直到同时满足。

低彩度锥体（PIN_CONE / LAB_CONE_CSTAR）
--------------------------------------
仅约束中性线还不够：三线性插值在格子内部混合 8 个角点，靠近灰轴的格子会被
彩色数据拟合成 1.1–1.5 倍的饱和度扩张，低彩度像素被一起放大。实测原 LUT：
ref C*<6 的像素占 32–41%，C* 被从 4.0–4.6 抬到 5.0–5.4（现状 hue 层 4.7）。

保护分两层，都是**硬约束/线性子空间**，不是拟合后的修补：
  ① ``PIN_CONE`` / ``PIN_CONE_FAR``：把灰轴 1 个节点步内的六个角点（每格
     两组、组内坐标差 1 / 2）钉成恒等。这样一阶色度增益恰好 = 1，整个
     对角格子（编码域半径 1 步，中间调约 C*=16）映射就是恒等。
  ② ``LAB_CONE_CSTAR``：按 Lab C* 生成合成样本再转回编码 RGB。编码域的
     1 个节点步盖不住暗部——Lab 在暗部被压缩，同样 C* 的像素离灰轴好几个
     节点步，会落到紧贴对角格子的邻格里（那里没有 ① 的约束）。按 C* 采样
     才能把"低彩度"在 Lab 意义下补齐；目标 = 灰轴投影并保留 (1−CONE_DESAT)
     的色度偏移，总权重 = ``CONE_WEIGHT`` × 真实像素权重（默认 0.25）。

为什么目标不直接设成"拉回中性"：现状 hue 层的低彩度 C* 已经低于相机参考
（IMG_7478 4.69 vs 2.89），问题不是"不够灰"，而是 LUT 把 C* 4 抬成 5。
完全拉回中性会把本来就偏灰的暗部拉得更灰，实测 LP 彩色 dE 反而更差；
半程去饱和（CONE_DESAT=0.5）在 C* 与 dE 之间折中最好。

序列化（集成需要）
------------------
``look_lut_to_bytes`` / ``look_lut_from_bytes``：float16 + zlib。25³×3 的
float32 表是 187.5 KB，float16 后 93.8 KB，zlib 后约 60–75 KB（取决于平滑
程度）。float16 的绝对量化误差最大 1/2048（0.00049，在最亮的 1.0 附近），
远小于要求的 1/512，且往返后仍是 float32 (n,n,n,3)。

正则项与 λ 怎么选
-----------------
``SᵀS`` 用三个轴上的**二阶差分**（离散拉普拉斯）之和。它惩罚节点值的弯曲，
不惩罚整体平移，所以不会把相机与我们的整体亮度/饱和度差当成"该被抹掉的
噪声"。λ 太小 ⇒ 样本稀疏的格子（尤其高饱和暗部）会拟合到几个像素的噪声，
画面上是色斑/色带；λ 太大 ⇒ 色相扇区边界被抹平，饱和度上不去。
λ 的取值**不由人工拍定**：留出一半像素不参与正规方程，用留出集的 dE76 选
（探针里扫 1e-4 / 1e-3 / 1e-2 / 1e-1 四档）。默认值见 ``DEFAULT_LAMBDA``。

留出集怎么用（以及为什么按块而不是按像素）
-------------------------------------------
``holdout=0.5`` 时把像素分成两半：一半进 AᵀA / Aᵀy，另一半只用来**报告** dE。
本模块默认按 **8×8 像素块**整体分到训练或留出（``holdout_mode="block"``）：
相邻像素的颜色几乎相同，按像素随机分会把同一片色块同时放进训练和留出，
留出 dE 会偏乐观、失去"网格是否太密"的诊断力。按块分会稍微严格一些。
需要与旧脚本逐位可比时传 ``holdout_mode="pixel"``（同一随机种子）。
训练与留出差很多 ⇒ 过拟合/网格太密：加大 λ 或降 size，而不是继续加密网格。

LUT 的索引约定
--------------
返回数组形状 ``(size, size, size, 3)``，索引顺序 **``[r, g, b]``**，
即 ``lut[ir, ig, ib]`` 是输入编码坐标 ``(ir, ig, ib) / (size-1)`` 处的
**输出编码值本身**（不是增益、不是偏移）。三线性插值时 8 个角点按下标
``((ir*size)+ig)*size+ib`` 取。输入输出都是**编码域 0..1**（sRGB 的
转移函数之后，与 ``render_preview`` 返回的 QImage 数值同一个域）。

为什么不改管线
--------------
本模块是**新增文件**，不 import 任何会反向依赖它的模块（只有惰性 import
``tone._resize_rgb_float`` 做缩放）。``pipeline.py`` / ``tone.py`` 一行未动：
集成方式由 Lead 决定。推荐用 ``apply_look_lut_preserve_detail``（低频走 LUT、
高频原样加回）：直接 ``apply_look_lut`` 会放大高频色噪，全分辨率 dE 反而
比现状差；保留细节后全分辨率与低通指标同时变好（见该函数的实测数字）。

失败模式（必须返回 None，而不是乱值）
-------------------------------------
  · 形状不一致 / 非有限值比例过高 / 像素太少；
  · 输入颜色覆盖太窄（纯色图、近似纯色图）——此时正规方程在绝大多数节点上
    没有数据，解会退化成"整幅图变成同一个颜色"，比不修更危险；
  · 留出集相对恒等映射没有达到最低改善（随机噪声就是这种情况：输入与参考
    没有共同信息，任何"改善"都只是把画面抹成均值）。
"""
from __future__ import annotations

import time
import zlib

import numpy as np

# ---------------------------------------------------------------- 默认参数
#: 网格边长。25 在"能表达色相扇区边界"与"每格有足够样本"之间折中；
#: 17 更稳、33 更细但拟合更慢且留出收益开始饱和（见探针的 size 扫描）。
LUT_SIZE = 25

#: 拉普拉斯正则强度。由探针的留出集扫描选出：IMG_7478 上 2048 低通彩色
#: dE 在 λ = 1e-4 / 1e-3 / 1e-2 / 1e-1 时是 4.47 / 4.45 / 4.18 / **3.98**，
#: 且 λ=0.1 只需 15 次 CG 迭代（λ 越小迭代越多）。见 build/_lut_probe.py。
DEFAULT_LAMBDA = 1e-1

#: 向恒等 LUT 的岭回归强度（Tikhonov：μ·||x − x_identity||²）。
#: 实测（IMG_7478，μ = 0 / 0.01 / 0.1 / 1）：μ 能略微改善灰轴回退，但**不能**
#: 消掉近黑处的节点跳变（跳变来自黑色裁切边界本身，不是外推），而且 μ 越大
#: 彩色 dE 越差。因此保留为 0；代码保留是为了让 Lead 能一键试更保守的先验。
DEFAULT_RIDGE = 0.0

#: 灰轴软锚定的强度（**仅 ``hard_gray=False`` 时有效**，保留用于复现旧版本）。
#: 旧实现：把 25 个 r=g=b 的对角节点拉向"中性像素的中位映射曲线"。它只能
#: 把灰轴回退压到 0.03，压不住 CG 解（见模块头"中性灰轴"）。默认流程已改用
#: 硬约束，这个常量不再参与拟合，只作为 A/B 对照的开关。
GRAY_ANCHOR = 10.0
GRAY_MAX_SAT = 0.03          # 判"中性像素"的 (max-min) 上限（编码域）
GRAY_MIN_PIXELS = 400
GRAY_MIN_BIN = 24

#: **硬约束开关**（默认开）：LUT[i,i,i] = i/(size-1)，在正规方程里消去对角
#: 节点的自由度。关掉即回到旧的软锚定实现（仅用于 build/_lut_gray.py 的
#: 修复前/后对照，产品路径不要关）。
HARD_GRAY = True

#: **低彩度锥体的硬版本**（默认开）：把每格"一个坐标高"的三个角点也钉成
#: 恒等，于是灰轴处的一阶色度增益恰好 = 1（输入 C* 不被放大）。关掉后退回
#: 纯软约束（只靠 CONE_* 合成样本），低彩度 C* 会明显高于现状。
PIN_CONE = True

#: 连"两个坐标高"的远组也一起钉成恒等（默认**开**）：整条锥体（直到 1 个
#: 节点步、中间调约 C*=16）都是恒等，饱和度提升从 C* ≈ 16 以外才开始。
#: 关掉时低彩度 C* 会多抬 0.2–0.7（实测 _G4A1590 从 2.62 涨到 3.33）。
PIN_CONE_FAR = True

#: 按 Lab C* 钉住节点（实验项，默认 0 关闭）：全部 C* < 此值的节点钉成恒等。
#: 实测代价过大（IMG_7478 dE 10.3、LP 5.6），只保留作对照；真正有效的是
#: LAB_CONE_CSTAR 的软样本。
CONE_CSTAR = 0.0

#: 按 Lab C* 生成的合成样本半径（0 关闭）。编码域的 1 个节点步盖不住暗部：
#: 同样的 C* 在暗部对应更大的编码偏移，会落到紧贴对角格子的邻格里（那里没有
#: 灰轴约束）。按 C* 采样再转回编码 RGB，才能把"低彩度"在 Lab 意义下补齐。
LAB_CONE_CSTAR = 3.5

#: 参考图高光裁切（相机 JPEG 饱和到 1.0）的判定阈值与降权系数。
#: 被裁像素的真实目标未知，不降权会把近白节点拉过 1.0，裁回 [0,1] 后破坏
#: 灰轴约束（实测灰阶 ΔL* 1.5、近白节点塌到 0.5）。0.1 = 保留 10% 权重。
HIGHLIGHT_CLIP_LEVEL = 0.995
HIGHLIGHT_WEIGHT = 0.1

#: 解出后"节点值 ∈ [0,1]"与"灰轴约束"交替投影的最大次数（见拟合末尾）。
#: 只有极少数近白/近黑节点会被裁到边界；裁切会破坏组内偏差和，必须再投影。
REPAIR_ITERS = 200

#: 低彩度锥体样本的总权重（占全部真实训练像素权重之和的比例）。0 = 关闭。
#: 默认 0.25：扫描（4 图）里 0.15 时 _G4A1590 的 C* 还高 0.11；0.22 刚好压线
#: （2.511 vs 2.513，余量 0.002 太薄）；0.25 留出 0.02 的余量，代价是均值
#: LP_dE_col 2.64（判据 2.6 边缘）。
CONE_WEIGHT = 0.25

#: 锥体目标值保留多少色度偏移：0 = 恒等映射，1 = 完全拉回中性。
#: 取 0.5：现状 hue 层的低彩度 C* 已经低于相机参考（IMG_7478 4.69 vs 2.89），
#: 目标是"别把 C* 4 抬成 5"，不需要拉成纯灰；半程去饱和在同等权重下 C* 与
#: dE 的折中最好（1.0 反而把暗部拉灰、LP 彩色 dE 更差）。
CONE_DESAT = 0.5

#: 像素权重模式：``"uniform"`` 或 ``"chroma"``（参考图越彩，权重越高）。
DEFAULT_WEIGHT_MODE = "chroma"

#: 拟合前对两张图做可分离 box 模糊的半径（在 512 工作分辨率上）。
#: 4 对应 2048 全图的 16 px——正好是验收指标的低通尺度（"低通 1/16"）。
#: 为什么必须做：不做时，1–2 px 的几何错位会变成"误差变量"（errors-in-variables）
#: 问题，最小二乘的最优解是**把饱和度整体衰减**；实测 IMG_7478 的 LUT 版本
#: 彩色 dC* 反而从 −3.6 退到 −4.9，留出 dE 比恒等映射还差。先低通再拟合，
#: 学到的就是"低频颜色映射"，正是相机 JPEG 与我们的差异所在。
FIT_PREBLUR = 4

#: 拟合时的工作分辨率（长边）。512 与 ``tone.TONE_ESTIMATE_EDGE`` 一致。
FIT_LONG_EDGE = 512

#: 应用的按行分块大小。不是越大越好：8 个角点的一次性 gather 需要
#: (rows×宽×8×3) 的临时数组，4 行时整块落在 L2 内，实测 2048×1367 约 240 ms
#: （不分块约 940 ms，32 行约 410 ms）。正确性不受分块影响（逐位相同）。
APPLY_ROW_CHUNK = 4

#: CG 最多迭代次数与相对残差目标。
MAX_CG_ITER = 120
CG_TOL = 1e-4

#: 留出集最低相对改善；达不到就判定"这次拟合并不可信"，返回 None。
MIN_HOLDOUT_IMPROVEMENT = 0.03

#: 留出集最低 R²（相对训练集均值预测）。dE 会被"回归到均值"骗过：
#: 纯随机噪声输入/参考时，把输出压成接近常数反而让 dE 降低 ~20%，
#: 但 R² 仍为 0。要求 R² 至少解释 10% 的参考方差，随机噪声就会被拒绝。
MIN_HOLDOUT_R2 = 0.10

#: 颜色覆盖闸门：16³ 粗网格里至少要有这么多个格子有足够像素。
#: 每格最少像素取 8（不是 32）：512 工作分辨率的随机噪声也只有平均 ~12 个/格，
#: 门槛设高了会把"颜色分布很散但确实有数据"的图误杀。纯色图只有 1 格，照样拒绝。
MIN_OCCUPIED_CELLS = 16
OCCUPANCY_BINS = 16
OCCUPANCY_MIN_COUNT = 8

#: 留出集分块边长（像素）。见模块头"留出集怎么用"。
HOLDOUT_BLOCK = 8

#: 参考图的色度权重：C* 从 CHROMA_W_LO 到 CHROMA_W_HI 线性升到最大权重。
CHROMA_W_LO = 5.0
CHROMA_W_HI = 40.0
CHROMA_W_MIN = 0.25
CHROMA_W_MAX = 3.0

_SRGB_TO_XYZ = np.array(
    [
        [0.4124564, 0.3575761, 0.1804375],
        [0.2126729, 0.7151522, 0.0721750],
        [0.0193339, 0.1191920, 0.9503041],
    ],
    dtype=np.float64,
)
_XYZ_WHITE = np.array([0.95047, 1.0, 1.08883], dtype=np.float64)
_SRGB_TO_XYZ_F32 = _SRGB_TO_XYZ.astype(np.float32)
_XYZ_WHITE_F32 = _XYZ_WHITE.astype(np.float32)


# ================================================================ 小工具
def _srgb_to_lab(rgb01: np.ndarray) -> np.ndarray:
    """编码 sRGB 0..1 → Lab(D65)。与 ``tools/eval_tone.py`` 的公式逐项一致。

    只用 float32：拟合/选参只需要相对大小，Lab 的 1e-7 差异没有意义；
    2048 全图用 float64 算 Lab 会多占一倍内存（探针里对全图仍用 float64，
    这里只服务 512 工作分辨率与权重）。
    """
    v = np.clip(np.asarray(rgb01, dtype=np.float32), 0.0, 1.0)
    lin = np.where(v <= 0.04045, v / 12.92, ((v + 0.055) / 1.055) ** 2.4)
    xyz = lin @ _SRGB_TO_XYZ_F32.T
    t = xyz / _XYZ_WHITE_F32
    d = np.float32(6.0 / 29.0)
    f = np.where(t > d ** 3, np.cbrt(t), t / (3 * d * d) + np.float32(4.0 / 29.0))
    return np.stack(
        [116.0 * f[..., 1] - 16.0,
         500.0 * (f[..., 0] - f[..., 1]),
         200.0 * (f[..., 1] - f[..., 2])],
        axis=-1,
    ).astype(np.float32, copy=False)


def _lab_de(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    """逐像素 dE76（输入已是 Lab）。"""
    return np.sqrt(((a - b) ** 2).sum(axis=-1))


def _resize_long_edge(rgb: np.ndarray, long_edge: int) -> np.ndarray:
    """长边缩到 ``long_edge``（面积平均）。已足够小就原样返回。

    复用 ``tone._resize_rgb_float``：它逐通道走 PIL 的 ``mode="F"``，
    不会像 ``mode="RGB"`` 那样静默降到 8 bit（本项目踩过）。
    """
    h, w = rgb.shape[:2]
    longest = max(h, w)
    if longest <= long_edge:
        return np.ascontiguousarray(rgb, dtype=np.float64)
    scale = long_edge / float(longest)
    size = (max(1, round(w * scale)), max(1, round(h * scale)))
    from .tone import _resize_rgb_float

    return _resize_rgb_float(rgb, size)


def _box_blur_rgb(rgb: np.ndarray, radius: int) -> np.ndarray:
    """可分离 box 模糊（窗口 2*radius+1，边缘复制），返回 float64。

    用**移位累加**（cumsum 差分）实现，避免 O(r) 的逐像素循环；r=4 在 512
    分辨率上约 5 ms。只用于拟合预处理与"保留细节"的应用路径。
    """
    if radius <= 0:
        return np.asarray(rgb, dtype=np.float64)
    x = np.asarray(rgb, dtype=np.float32)
    for axis in (0, 1):
        n = x.shape[axis]
        pad = [(0, 0)] * x.ndim
        pad[axis] = (radius + 1, radius)
        padded = np.pad(x, pad, mode="edge")
        cum = np.cumsum(padded, axis=axis, dtype=np.float32)
        hi = np.take(cum, np.arange(2 * radius + 1, 2 * radius + 1 + n), axis=axis)
        lo = np.take(cum, np.arange(0, n), axis=axis)
        x = (hi - lo) / np.float32(2 * radius + 1)
    return x.astype(np.float64)


def _pixel_weights(ref: np.ndarray, mode: str) -> np.ndarray:
    """每个像素的拟合权重（未归一化）。

    ``uniform``：全 1。基线；几何错位与细节差异都按同样力度进入最小二乘。
    ``chroma`` ：参考图 C* 越大权重越高（0.25 倍 → 3 倍平滑过渡）。
                 理由：用户看到的"颜色发灰"是彩色区域的 C* 缺口，灰阶像素
                 对色相/饱和度映射几乎没有约束，却占了画面大部分面积。
    """
    if mode == "uniform":
        return np.ones(ref.shape[:2], dtype=np.float64)
    if mode != "chroma":
        raise ValueError("unknown weight_mode: %r" % (mode,))
    lab = _srgb_to_lab(ref)
    chroma = np.hypot(lab[..., 1], lab[..., 2])
    t = np.clip((chroma - CHROMA_W_LO) / (CHROMA_W_HI - CHROMA_W_LO), 0.0, 1.0)
    # smoothstep：避免在 C*=5/40 处出现权重折线（折线会被 LUT 学成台阶）。
    t = t * t * (3.0 - 2.0 * t)
    return (CHROMA_W_MIN + (CHROMA_W_MAX - CHROMA_W_MIN) * t).astype(np.float64)


def _weights_and_indices(
    rgb: np.ndarray, size: int
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """预计算三线性插值的角点下标与权重（拟合热路径）。

    返回 ``(corner_index, wj, base_index, frac)``：
      · ``corner_index`` 形状 ``(8*M,)``、int32，是 8 个角点展平后的节点下标；
      · ``wj`` 形状 ``(8, M)``、float64，是每个角点的三线性权重（每列和 = 1）；
      · ``base_index`` 形状 ``(M,)``、int32，是"低角点"的展平下标（留档）；
      · ``frac`` 形状 ``(M, 3)``，三个通道的小数部分。

    展平顺序固定为 ``((ir*size)+ig)*size+ib``，与 ``apply_look_lut`` 一致。
    """
    h, w = rgb.shape[:2]
    n1 = size - 1
    coord = np.clip(np.asarray(rgb, dtype=np.float64), 0.0, 1.0) * n1
    lo = np.floor(coord).astype(np.int32)
    # 输入恰为 1.0 时 lo = size-1：夹到 size-2，让 frac 取 1.0（落在上边界角点）。
    lo = np.minimum(lo, size - 2)
    frac = (coord - lo).astype(np.float64)
    base = (lo[..., 0] * size + lo[..., 1]) * size + lo[..., 2]
    base = base.reshape(-1)

    f0 = frac.reshape(-1, 3)
    idx_parts = []
    w_parts = []
    for dr in (0, 1):
        wr = f0[:, 0] if dr else (1.0 - f0[:, 0])
        for dg in (0, 1):
            wg = f0[:, 1] if dg else (1.0 - f0[:, 1])
            for db in (0, 1):
                wb = f0[:, 2] if db else (1.0 - f0[:, 2])
                idx_parts.append(base + (dr * size + dg) * size + db)
                w_parts.append(wr * wg * wb)
    corner_index = np.ascontiguousarray(np.concatenate(idx_parts), dtype=np.int32)
    wj = np.stack(w_parts, axis=0)
    return corner_index, wj, base, f0


def _laplacian(v: np.ndarray) -> np.ndarray:
    """三个轴上的二阶差分之和（离散拉普拉斯），作用于 (n,n,n,3)。

    对每个轴：``DᵀD``。边界只做一阶差分（Neumann），不把节点值往 0 拉，
    否则 LUT 在 0/1 边界会被压暗/压亮（这是"色带在暗部与高光最常见"的来源）。
    """
    out = np.zeros_like(v)
    n = v.shape[0]
    for axis in range(3):
        d = np.diff(v, axis=axis)          # 长度 n-1
        sl_front = [slice(None)] * 4
        sl_front[axis] = slice(0, n - 1)
        sl_back = [slice(None)] * 4
        sl_back[axis] = slice(1, n)
        # DᵀD：节点 0 得 -d0；中间节点 i 得 d(i-1)-d(i)；节点 n-1 得 d(n-2)。
        out[tuple(sl_front)] -= d
        out[tuple(sl_back)] += d
    return out


def _laplacian_diag(size: int) -> np.ndarray:
    """``diag(SᵀS)``，即每个节点参与的轴邻居数（角 3 / 棱 4 / 面 5 / 内 6）。

    用于 Jacobi 预条件。CG 在正规方程上条件数会平方，没有预条件时
    120 次迭代经常不够；对角预条件几乎不增加成本。
    """
    one_axis = np.ones(size, dtype=np.float64)
    one_axis[0] = one_axis[-1] = 1.0
    one_axis[1:-1] = 2.0
    return (
        one_axis[:, None, None] + one_axis[None, :, None] + one_axis[None, None, :]
    ).astype(np.float64)


def _holdout_mask(shape: tuple[int, int], holdout: float, mode: str) -> np.ndarray:
    """返回"留出"布尔掩膜（True = 不参与拟合）。

    ``block``：按 ``HOLDOUT_BLOCK×HOLDOUT_BLOCK`` 块整体抽取（默认，见模块头）。
    ``pixel``：逐像素随机抽取一半（与旧脚本口径一致，偏乐观）。
    """
    h, w = shape
    rng = np.random.default_rng(20261018)
    if mode == "pixel":
        return rng.random((h, w)) < holdout
    if mode != "block":
        raise ValueError("unknown holdout_mode: %r" % (mode,))
    bh = (h + HOLDOUT_BLOCK - 1) // HOLDOUT_BLOCK
    bw = (w + HOLDOUT_BLOCK - 1) // HOLDOUT_BLOCK
    pick = rng.random((bh, bw)) < holdout
    by = np.minimum(np.arange(h) // HOLDOUT_BLOCK, bh - 1)
    bx = np.minimum(np.arange(w) // HOLDOUT_BLOCK, bw - 1)
    return pick[by[:, None], bx[None, :]]


def _identity_nodes(size: int) -> np.ndarray:
    """恒等 LUT 的节点值：(n,n,n,3)，节点 (i,j,k) → (i,j,k)/(n-1)。"""
    axis = np.linspace(0.0, 1.0, size, dtype=np.float64)
    r, g, b = np.meshgrid(axis, axis, axis, indexing="ij")
    return np.stack([r, g, b], axis=-1).reshape(-1, 3)


def _lab_to_srgb(lab: np.ndarray) -> np.ndarray:
    """Lab(D65) → 编码 sRGB（``_srgb_to_lab`` 的逆，float32）。"""
    lab = np.asarray(lab, dtype=np.float32)
    fy = (lab[..., 0] + 16.0) / 116.0
    fx = fy + lab[..., 1] / 500.0
    fz = fy - lab[..., 2] / 200.0
    d = np.float32(6.0 / 29.0)

    def finv(t):
        return np.where(t > d, t ** 3, 3.0 * d * d * (t - np.float32(4.0 / 29.0)))

    xyz = np.stack([finv(fx), finv(fy), finv(fz)], axis=-1) * _XYZ_WHITE_F32
    lin = xyz @ np.linalg.inv(_SRGB_TO_XYZ_F32).T
    lin = np.clip(lin, 0.0, 1.0)
    rgb = np.where(lin <= 0.0031308, 12.92 * lin,
                   1.055 * np.power(lin, 1.0 / 2.4) - 0.055)
    return np.clip(rgb, 0.0, 1.0).astype(np.float32)


def _lab_cone_samples(size: int, c_star: float, desat: float,
                      hues: int = 12) -> tuple[np.ndarray, np.ndarray]:
    """按 **Lab C* 值**生成的近中性样本：覆盖"编码域偏移 > 1 个节点步"的暗部。

    编码域锥体（1 个节点步）盖不住暗部：Lab 在暗部被压缩，同样 C*=4 的像素
    可能离灰轴好几个节点步，落在紧贴对角格子的邻格里（那里没有灰轴约束）。
    这里在 Lab 里取等 C* 的点再转回编码 RGB，样本天然按 C* 均匀分布。

    返回 ``(coords, targets)``：``coords`` 是编码 RGB，``targets`` = 中性
    （该样本灰度的均值）——即"C* 小的输入不应被放大色度"。
    """
    axis = np.linspace(0.0, 1.0, size)
    out_xy: list[tuple[float, float, float]] = []
    out_t: list[tuple[float, float, float]] = []
    angles = np.linspace(0.0, 2.0 * np.pi, hues, endpoint=False)
    for t in axis:
        lab0 = _srgb_to_lab(np.array([[[t, t, t]]], dtype=np.float32))[0, 0]
        for ang in angles:
            lab = np.array([[[lab0[0], c_star * np.cos(ang),
                              c_star * np.sin(ang)]]], dtype=np.float32)
            rgb = _lab_to_srgb(lab)[0, 0]
            # 落在色域外（有任何通道被裁）的样本没有意义，跳过。
            if float(rgb.min()) < 1e-3 or float(rgb.max()) > 0.999:
                continue
            m = float(rgb.mean())
            if desat >= 1.0:
                target = (m, m, m)
            else:
                target = tuple(m + (1.0 - desat) * (float(c) - m) for c in rgb)
            out_xy.append((float(rgb[0]), float(rgb[1]), float(rgb[2])))
            out_t.append(target)
    return (np.asarray(out_xy, dtype=np.float64),
            np.asarray(out_t, dtype=np.float64))


def _cone_samples(size: int, desat: float,
                  desat_far: float | None = None) -> tuple[np.ndarray, np.ndarray]:
    """低彩度锥体的合成样本：返回 ``(coords, targets)``，各 ``(S,3)``。

    在灰轴上取 size 个节点，每个节点沿 **26 个邻接方向**各取一个样本，样本
    正好落在相邻节点上（三线性权重为 1），所以约束直接作用在节点值上，不经过
    插值滤波——这正是"格子内部混合 8 个角点"的可控版本。重复的邻接节点去重
    （同一个节点被多个对角节点共享时只约束一次），对角节点本身已钉死、跳过。

    目标值 = **该样本自身灰度（三通道均值 m）**沿灰轴投影，再保留
    ``1-desat`` 的色度偏移：

        target = m + (1 - desat) * (coord - m)

    ``desat=0`` → 目标就是输入本身（恒等：只防染色，不降饱和）；
    ``desat=1`` → 目标完全落在中性轴上（"该灰度的恒等值"）。
    用样本自身的均值而不是中心节点的灰度，是因为这样目标只取决于样本坐标：
    共享节点不会收到互相矛盾的目标；而且纯色度缩放不移动亮度，灰阶的 |ΔL*|
    更小。

    ``desat_far`` 单独控制"两个坐标高"的那组角点（离灰轴 2 个节点步）：
    近轴增益由"一个坐标高"的角点主导，远角点更多决定 C* 12–16 的行为。
    默认 None = 与 ``desat`` 相同（对称锥体）。
    """
    step = 1.0 / (size - 1)
    if desat_far is None:
        desat_far = desat
    coords: list[tuple[float, float, float]] = []
    targets: list[tuple[float, float, float]] = []
    seen: set[tuple[int, int, int]] = set()
    for i in range(size):
        for dr in (-1, 0, 1):
            for dg in (-1, 0, 1):
                for db in (-1, 0, 1):
                    if dr == dg == db == 0:
                        continue
                    jr, jg, jb = i + dr, i + dg, i + db
                    if not (0 <= jr < size and 0 <= jg < size and 0 <= jb < size):
                        continue
                    if jr == jg == jb:
                        continue                     # 对角节点：已由硬约束钉住
                    key = (jr, jg, jb)
                    if key in seen:
                        continue
                    seen.add(key)
                    # 组别：与对角节点差 1 个坐标 = 近组（控制近轴增益），
                    # 差 2 个坐标 = 远组（更多影响 C* 12–16）。
                    level = abs(dr) + abs(dg) + abs(db)
                    d_here = desat if level == 1 else desat_far
                    p = (jr * step, jg * step, jb * step)
                    m = (p[0] + p[1] + p[2]) / 3.0
                    coords.append(p)
                    targets.append((m + (1.0 - d_here) * (p[0] - m),
                                    m + (1.0 - d_here) * (p[1] - m),
                                    m + (1.0 - d_here) * (p[2] - m)))
    return (np.asarray(coords, dtype=np.float64),
            np.asarray(targets, dtype=np.float64))


def _occupancy_gate(rgb: np.ndarray) -> tuple[bool, int]:
    """颜色覆盖闸门：返回 ``(是否通过, 有效格子数)``。

    纯色图 / 近似纯色图在 16³ 粗网格里只落进 1–2 个格子；此时绝大多数节点
    没有数据，解会被拉普拉斯平滑成"整幅一个颜色"——必须拒绝。
    动态范围另设一条下限：全黑/全白图即使覆盖了几个格子也不该拟合。
    """
    q = np.clip(np.asarray(rgb, dtype=np.float64), 0.0, 1.0)
    bins = np.minimum((q * OCCUPANCY_BINS).astype(np.int32), OCCUPANCY_BINS - 1)
    code = (bins[..., 0] * OCCUPANCY_BINS + bins[..., 1]) * OCCUPANCY_BINS + bins[..., 2]
    counts = np.bincount(code.reshape(-1), minlength=OCCUPANCY_BINS ** 3)
    occupied = int(np.count_nonzero(counts >= OCCUPANCY_MIN_COUNT))
    spans = np.percentile(q.reshape(-1, 3), 99.0, axis=0) - np.percentile(
        q.reshape(-1, 3), 1.0, axis=0
    )
    return bool(occupied >= MIN_OCCUPIED_CELLS and float(np.max(spans)) > 0.10), occupied


# ================================================================ 拟合
def _gray_curve(ours: np.ndarray, ref: np.ndarray, size: int) -> np.ndarray | None:
    """从**中性像素**估 25 级灰轴映射曲线（供对角节点锚定用）。

    做法：取 ``max(rgb)-min(rgb) < GRAY_MAX_SAT`` 的像素（近中性），按输入
    平均编码值分到 size 个 bin，每 bin 取参考图的逐通道均值；空 bin 线性插值，
    最后沿亮度做**单调累积**（相机 JPEG 的灰阶本身是单调的，观测噪声不该
    被学成回退）。返回 ``(size,3)``，样本不足返回 None。
    """
    sat = np.max(ours, axis=-1) - np.min(ours, axis=-1)
    gray = sat < GRAY_MAX_SAT
    if int(np.count_nonzero(gray)) < GRAY_MIN_PIXELS:
        return None
    level = np.clip(ours.mean(axis=-1), 0.0, 1.0)[gray] * (size - 1)
    index = np.rint(level).astype(np.int32)
    counts = np.bincount(index, minlength=size)
    good = counts >= GRAY_MIN_BIN
    if int(np.count_nonzero(good)) < 2:
        return None
    curve = np.empty((size, 3), dtype=np.float64)
    xs = np.flatnonzero(good)
    for c in range(3):
        sums = np.bincount(index, weights=ref[..., c][gray], minlength=size)
        vals = sums[xs] / counts[xs]
        curve[:, c] = np.interp(np.arange(size), xs, vals)
    return np.maximum.accumulate(curve, axis=0)


def fit_look_lut_ex(
    ours_rgb01: np.ndarray,
    ref_rgb01: np.ndarray,
    size: int = LUT_SIZE,
    *,
    holdout: float = 0.5,
    lam: float = DEFAULT_LAMBDA,
    weight_mode: str = DEFAULT_WEIGHT_MODE,
    holdout_mode: str = "block",
    max_iter: int = MAX_CG_ITER,
    ridge: float = DEFAULT_RIDGE,
    hard_gray: bool = HARD_GRAY,
    pin_cone: bool = PIN_CONE,
    pin_cone_far: bool = PIN_CONE_FAR,
    cone_cstar: float = CONE_CSTAR,
    lab_cone_cstar: float = LAB_CONE_CSTAR,
    cone_weight: float = CONE_WEIGHT,
    cone_desat: float = CONE_DESAT,
    cone_desat_far: float | None = None,
    highlight_weight: float = HIGHLIGHT_WEIGHT,
) -> tuple[np.ndarray | None, dict]:
    """``fit_look_lut`` 的扩展版：额外返回诊断信息（探针/调参用）。

    与 ``fit_look_lut`` 的区别是可调 ``lam``、``weight_mode``、``holdout_mode``、
    ``ridge``（向恒等 LUT 的岭回归，默认 0）、``max_iter``，以及灰轴策略：
    ``hard_gray``（默认 True，硬约束 LUT[i,i,i] = i/(n-1)，并把整条中性轴做成
    精确恒等）、``pin_cone`` / ``pin_cone_far``（把灰轴 1 个节点步内的角点钉成
    恒等，低彩度色度不被放大）、``cone_weight`` / ``cone_desat`` /
    ``lab_cone_cstar``（按 Lab C* 的合成锥体样本，补编码域盖不到的暗部）。
    ``hard_gray=False`` 时退回旧的软锚定 ``GRAY_ANCHOR``，仅用于
    build/_lut_gray.py 的修复前/后对照。

    返回 ``(lut 或 None, info)``；``info`` 里至少有 ``reason``、``iterations``、
    ``fit_ms``、``train_de``、``holdout_de``、``holdout_de_color``、
    ``identity_holdout_de``、``improvement``、``holdout_r2``、``gray_anchor``、
    ``hard_gray``、``cone_samples``、``preblur``。
    """
    info: dict = {
        "size": int(size),
        "lam": float(lam),
        "ridge": float(ridge),
        "weight_mode": weight_mode,
        "holdout_mode": holdout_mode,
        "holdout": float(holdout),
        "reason": "",
        "iterations": 0,
        "fit_ms": 0.0,
        "train_de": float("nan"),
        "holdout_de": float("nan"),
        "holdout_de_color": float("nan"),
        "identity_holdout_de": float("nan"),
        "identity_holdout_de_color": float("nan"),
        "improvement": float("nan"),
        "improvement_color": float("nan"),
        "holdout_r2": float("nan"),
        "train_r2": float("nan"),
        "identity_holdout_r2": float("nan"),
        "preblur": int(FIT_PREBLUR),
        "gray_anchor": False,
        "hard_gray": bool(hard_gray),
        "pin_cone": bool(pin_cone),
        "pin_cone_far": bool(pin_cone_far),
        "lab_cone_cstar": float(lab_cone_cstar),
        "cone_samples": 0,
        "cone_weight": float(cone_weight),
        "cone_desat": float(cone_desat),
        "occupied_cells": 0,
        "node_min": float("nan"),
        "node_max": float("nan"),
        "generalization_ratio": float("nan"),
    }
    t_start = time.perf_counter()

    # ---- 0. 入参检查（任何一项失败都返回 None，绝不抛到 UI 线程）----
    if size < 4:
        info["reason"] = "size too small"
        return None, info
    if not 0.0 <= float(holdout) < 1.0:
        info["reason"] = "holdout out of range"
        return None, info
    if ours_rgb01 is None or ref_rgb01 is None:
        info["reason"] = "empty input"
        return None, info
    ours = np.asarray(ours_rgb01, dtype=np.float64)
    ref = np.asarray(ref_rgb01, dtype=np.float64)
    if ours.ndim != 3 or ref.ndim != 3 or ours.shape != ref.shape or ours.shape[2] < 3:
        info["reason"] = "shape mismatch"
        return None, info
    if ours.shape[0] < 8 or ours.shape[1] < 8:
        info["reason"] = "image too small"
        return None, info
    ours = np.ascontiguousarray(ours[..., :3])
    ref = np.ascontiguousarray(ref[..., :3])
    finite = np.isfinite(ours).all(axis=-1) & np.isfinite(ref).all(axis=-1)
    if finite.mean() < 0.99:
        info["reason"] = "too many non-finite pixels"
        return None, info
    ours = np.clip(ours, 0.0, 1.0)
    ref = np.clip(ref, 0.0, 1.0)

    # ---- 1. 工作分辨率（拟合不需要 2048；512 已远多于节点数）----
    if max(ours.shape[:2]) > FIT_LONG_EDGE:
        ours = _resize_long_edge(ours, FIT_LONG_EDGE)
        ref = _resize_long_edge(ref, FIT_LONG_EDGE)
    elif not ours.flags["C_CONTIGUOUS"]:
        ours = np.ascontiguousarray(ours)
    if not ref.flags["C_CONTIGUOUS"]:
        ref = np.ascontiguousarray(ref)

    ok, occupied = _occupancy_gate(ours)
    info["occupied_cells"] = occupied
    if not ok:
        info["reason"] = "colour coverage too narrow (%d cells)" % occupied
        return None, info

    # ---- 1b. 预低通（见 FIT_PREBLUR 的注释）----
    # 先低通再拟合：把 1–2 px 几何错位从"误差变量"降成可忽略的高频噪声。
    # 注意是在**覆盖率闸门之后**做，纯色图仍然按原图判定。
    info["preblur"] = int(FIT_PREBLUR)
    if FIT_PREBLUR > 0:
        ours = _box_blur_rgb(ours, FIT_PREBLUR)
        ref = _box_blur_rgb(ref, FIT_PREBLUR)
    gray_curve = _gray_curve(ours, ref, size) if GRAY_ANCHOR > 0 else None
    info["gray_anchor"] = gray_curve is not None

    # ---- 2. 预计算三线性下标 / 权重（热路径，只做一次）----
    corner_index, wj, _, _ = _weights_and_indices(ours, size)
    n_nodes = size ** 3
    m_pixels = wj.shape[1]

    # 留出掩膜：True 的像素**不**参与正规方程。
    held = _holdout_mask(ours.shape[:2], float(holdout), holdout_mode).reshape(-1)
    if holdout == 0.0:
        held[:] = False
    train_sel = ~held
    if int(train_sel.sum()) < n_nodes * 2:
        info["reason"] = "not enough training pixels"
        return None, info

    # 像素权重（只用于加权，不归一化：λ 的量级是按“未归一化的正规方程”定的，
    # 见下方 data_op 的注释）。
    pw = _pixel_weights(ref, weight_mode).reshape(-1)
    if hard_gray and highlight_weight < 1.0:
        # **高光裁切样本降权**：相机 JPEG 在 1.0 处饱和，被裁到 1.0 的像素
        # 真实目标不可知（可能是 1.2）。不降权时这些像素会把近白节点拉向
        # >1，裁到 [0,1] 后破坏灰轴约束（实测灰阶 ΔL* 1.5、近白节点跳到 0.5）。
        # 这是数据可信度权重，不是对彩色数据的偏好：被裁像素本来就没有信息。
        ref_max = ref.max(axis=-1).reshape(-1)
        pw = pw * np.where(ref_max >= HIGHLIGHT_CLIP_LEVEL,
                           float(highlight_weight), 1.0)
    train_w = pw[train_sel]
    w_sum = float(train_w.sum())
    if not np.isfinite(w_sum) or w_sum <= 0.0:
        info["reason"] = "degenerate weights"
        return None, info

    # 只保留训练像素的角点表（列切片；仍保持 (8, M_train) 布局）。
    # wj 的行顺序与 corner_index 的 8 段完全一致：都是 dr=0/1、dg=0/1、db=0/1。
    wj_tr = np.ascontiguousarray(wj[:, train_sel])
    base_all = corner_index.reshape(8, m_pixels)[0]   # (dr,dg,db)=(0,0,0) 的段 = base
    offs = np.array(
        [(dr * size + dg) * size + db for dr in (0, 1) for dg in (0, 1) for db in (0, 1)],
        dtype=np.int32,
    )
    base_tr = np.ascontiguousarray(base_all[train_sel])
    # **偏差空间**：未知量取 y = 节点值 − 恒等值。恒等映射是坐标的线性函数，
    # 三线性插值能精确复现它，所以 A·ident 就是样本自身的坐标；数据项于是变成
    #     A y ≈ (ref − coord)，coord 是样本的输入坐标（= 已是预低通的 ours）。
    # 这样"钉住对角节点"就等于"把 y 的对角分量直接置 0"，不必在左端搬运
    # A_D d；灰轴的精确恒等约束（下文的 project）也变成 y 的线性子空间。
    # 这是"在构建正规方程时消去自由度"的最终形态：约束 = 未知量的子空间。
    coord_all = ours.reshape(-1, 3)
    resid_all = ref.reshape(-1, 3) - coord_all
    res_tr_c = [np.ascontiguousarray(resid_all[train_sel, c]) for c in range(3)]
    pw_tr = train_w

    # ---- 2b. 低彩度锥体：合成样本并入同一组正规方程 ----
    # 为什么放进正规方程而不是"拟合完再改 LUT"：锥体约束与真实像素争的是同一
    # 批节点值，只有放进同一个最小二乘问题才能按权重折中；后处理单独改某些
    # 节点会破坏相邻格子的连续性（= 色带）。
    if hard_gray and cone_weight > 0.0:
        blocks = []
        if cone_desat >= 0.0:
            blocks.append(_cone_samples(size, float(cone_desat), cone_desat_far))
        if lab_cone_cstar > 0.0:
            blocks.append(_lab_cone_samples(size, float(lab_cone_cstar),
                                            float(cone_desat)))
        blocks = [b for b in blocks if len(b[0])]
        if blocks:
            cone_xy = np.concatenate([b[0] for b in blocks], axis=0)
            cone_y = np.concatenate([b[1] for b in blocks], axis=0)
            c_idx, c_wj, _, _ = _weights_and_indices(cone_xy.reshape(1, -1, 3), size)
            n_cone = c_wj.shape[1]
            # 每个合成样本等权，总权重 = cone_weight × 真实训练像素权重之和。
            # 不能按"一样本算一个像素"给权：合成样本只有约 400 个，而真实训练
            # 像素有 ~13 万个，等量权重下几乎不起作用（实测灰阶仍被染色）。
            c_pw = np.full(n_cone, float(cone_weight) * w_sum / n_cone,
                           dtype=np.float64)
            wj_tr = np.ascontiguousarray(np.concatenate([wj_tr, c_wj], axis=1))
            # ⚠ 角点下标必须与 wj 的 8 行**同布局**：wj 是 (8, M) 按行存 8 个
            #   (dr,dg,db) 段，idx 也必须按"段优先"排（k0 的所有列、k1 的所有
            #   列…）。早期版本把两个扁平数组直接 concatenate，得到
            #   [k0 real, k1 real…, k0 cone, k1 cone…]，与 wj 的列顺序错位，
            #   结果每个锥体样本都被乘上了别的角点的权重（dE 从 1.9 爆到 34）。
            base_tr = np.concatenate([base_tr, c_idx.reshape(8, n_cone)[0]])
            pw_tr = np.concatenate([pw_tr, c_pw])
            res_tr_c = [np.concatenate([res_tr_c[c], cone_y[:, c] - cone_xy[:, c]])
                        for c in range(3)]
            info["cone_samples"] = int(n_cone)
    idx_tr = np.ascontiguousarray((base_tr[None, :] + offs[:, None]).reshape(-1))
    wj_tr_flat = np.concatenate([wj_tr[k] for k in range(wj_tr.shape[0])])

    # ---- 2c. 约束子空间：钉住对角节点 + 灰轴精确恒等 ----
    # 未知量 y（偏差）上施加三组**线性**约束，全部由一个投影算子 Q 实现：
    #   ① 对角节点 y[i,i,i] = 0                （硬约束 LUT[i,i,i]=i/(n-1)）
    #   ② 每个对角格子 [i,i+1]³ 里"一个坐标高"的三个角点，偏差之和 = 0
    #   ③ 同格子"两个坐标高"的三个角点，偏差之和 = 0
    # ②③ 为什么等价于"灰轴精确恒等"：格子内中性点 (t,t,t)（f 为小数坐标）的
    # 三线性输出偏差是
    #     D(f) = f(1−f)²·S1 + f²(1−f)·S2      （两个对角角点的偏差已被 ① 置 0）
    # 所以 D(f) ≡ 0 ⇔ S1 = 0 且 S2 = 0。这两组角点（共 6 个）只属于这一个格子
    # （以最小坐标编号），因此可以逐格独立地把偏差投影到"组内均值为零"的子空间
    # —— 这就是最小范数修正：不改对角节点、也不跨格传递误差。
    # 把 Q 放进 CG 的左端（Q AᵀWA Q + λ Q S Q）就等于"在正规方程里消去这些
    # 自由度"：解是约束子空间上的精确最小二乘解，迭代全程满足约束；不存在
    # "迭代完再投影"那种把误差推给邻居、破坏 PCG 单调性的问题（那条路会把
    # 残差算在一个不属于任何二次型的点上，实测迭代数翻倍且 rel_residual 抖）。
    ident = _identity_nodes(size)                 # (n³,3) 恒等 LUT 展平
    diag_idx = np.arange(size, dtype=np.int64) * (size * size + size + 1)
    cell = np.arange(size - 1, dtype=np.int64)
    grp_a = np.stack([((cell + 1) * size + cell) * size + cell,
                      (cell * size + cell + 1) * size + cell,
                      (cell * size + cell) * size + cell + 1], axis=1)
    grp_b = np.stack([((cell + 1) * size + cell + 1) * size + cell,
                      ((cell + 1) * size + cell) * size + cell + 1,
                      (cell * size + cell + 1) * size + cell + 1], axis=1)
    pinned = np.zeros(n_nodes, dtype=bool)
    if hard_gray:
        pinned[diag_idx] = True
        if pin_cone:
            # **近轴增益硬钉成 1**（低彩度锥体的硬版本）：把每格"一个坐标高"
            # 的三个角点也钉成恒等。这一组角点主导中性轴处的一阶导数，钉住
            # 它们 ⇔ 输入 C* → 0 时映射的一阶项就是恒等，LUT 不再把低彩度
            # 像素的色度一起放大（实测原 LUT 把 4.0 的 C* 抬到 5.1）。
            pinned[grp_a.reshape(-1)] = True
        if pin_cone_far:
            # 连同远组一起钉死：整条锥体（直到 1 个节点步、约 C*=16）都是恒等，
            # 饱和度提升从 C* ≈ 16 以外才开始。C* 更贴合现状 hue 层，但
            # C* 12–16 的彩色像素拿不到增益，LP 彩色 dE 会略差（扫描见脚本）。
            pinned[grp_b.reshape(-1)] = True
        if cone_cstar > 0.0:
            # **按 Lab C* 钉住低彩度节点**：编码域的"1 个节点步"并不等于
            # "C* 小"——同样的 C* 在暗部对应更大的编码偏移（Lab 在暗部被压缩），
            # 所以暗部 C*=5 的像素可能落在好几个节点步之外，只钉 1 步盖不住。
            # 这里直接把 Lab C* < cone_cstar 的所有节点钉成恒等，锥体在 Lab
            # 意义下是等C* 的（暗部更宽），这正是"输入 C*<4/6 的像素色度不被
            # 放大"需要的那层保护。
            lab_nodes = _srgb_to_lab(ident.reshape(size, size, size, 3))
            c_nodes = np.hypot(lab_nodes[..., 1], lab_nodes[..., 2])
            pinned |= (c_nodes < float(cone_cstar)).reshape(-1)

    def project(v: np.ndarray) -> np.ndarray:
        """把偏差向量投影回约束子空间（``hard_gray=False`` 时是恒等算子）。"""
        if not hard_gray:
            return v
        v[pinned] = 0.0
        # 钉住组（对角节点、以及 pin_cone 时的近轴组）偏差恒 0；剩余组只要求
        # 组内偏差和为零（= 灰轴三线性输出偏差 D(f) ≡ 0 的充要条件）。
        for idx in (grp_a, grp_b):
            g = v[idx]                              # (格数, 3 角点, 3 通道)
            v[idx] = g - g.mean(axis=1, keepdims=True)
        return v

    # (Aᵀ W A) 的对角线（用于 Jacobi 预条件）。
    # ⚠ 拼接后的顺序是"行优先：k*M_train+m"，所以像素权重必须用 tile 而不是 repeat。
    diag_data = np.bincount(
        idx_tr, weights=(wj_tr_flat ** 2) * np.tile(pw_tr, 8), minlength=n_nodes
    )
    lap_diag = _laplacian_diag(size).reshape(-1)
    diag = diag_data + lam * lap_diag + float(ridge)
    if gray_curve is not None:
        diag[diag_idx] += GRAY_ANCHOR
    diag[pinned] = 1.0            # 钉住分量恒为 0，预条件只要非零
    diag = np.maximum(diag, 1e-9)
    # 正则项是 λ||S(ident+y)||²（与旧版 λ||S x||² 完全等价）；常数项 −λS·ident
    # 只落在 0/1 边界节点上（identity 在内部是线性的，二阶差分为 0）。
    s_ident = _laplacian(ident.reshape(size, size, size, 3)).reshape(-1, 3)

    def data_op(y_flat: np.ndarray) -> np.ndarray:
        """Q(AᵀWA + λS + μI)Q 作用于偏差 y（(n³,3)）。

        先聚：每个样本的 8 个角点按三线性权重求加权和（都是偏差，对角节点
        的偏差恒 0）；后撒：按同一组权重（再乘样本权重）把和撒回去；最后用
        Q 投影回约束子空间。岭项 μI 见 ``DEFAULT_RIDGE``：偏差被锚回 0（= 恒等）。

        ⚠ **不要**在这里除以像素权重之和。λ 的 1e-4…1e-1 是按"数据项是
          逐像素求和（未归一化）"标定的：512 分辨率、size=25 时每个节点约
          有 45 个角点命中、对角约 4，λ=1e-2 相当于 1.5% 的弯曲惩罚——
          正好是"稀疏格子被邻居拉平、稠密格子几乎不受影响"的量级。
          早期版本除以了 Σw，λ 的相对强度被放大 10⁴ 倍，整座 LUT 被抹成
          灰度（实测合成图 dE 10.6 → 40）。
        """
        vals = y_flat[idx_tr].reshape(8, -1, 3)          # (8, M, 3)
        s = np.einsum("km,kmc->mc", wj_tr, vals, optimize=True)   # (M, 3)
        prod = (wj_tr * pw_tr[None, :])[..., None] * s[None, :, :]  # (8, M, 3)
        out = np.empty((n_nodes, 3), dtype=np.float64)
        for c in range(3):
            out[:, c] = np.bincount(
                idx_tr, weights=prod[..., c].reshape(-1), minlength=n_nodes
            )
        out += lam * _laplacian(y_flat.reshape(size, size, size, 3)).reshape(-1, 3)
        if ridge:
            # 偏差空间的岭项：目标是 x0 = ident，即偏差 0，所以 rhs 里没有项。
            out += float(ridge) * y_flat
        if gray_curve is not None:
            # 旧软锚定（仅 hard_gray=False 的 A/B 路径）：只作用于对角节点。
            out[diag_idx] += GRAY_ANCHOR * y_flat[diag_idx]
        return project(out)

    def rhs() -> np.ndarray:
        """Q[AᵀW(ref−coord) − λS·ident + μ(curve−ident)]（(n³,3)，未归一化）。"""
        b = np.empty((n_nodes, 3), dtype=np.float64)
        for c in range(3):
            wgt = (wj_tr * pw_tr[None, :]) * res_tr_c[c][None, :]   # (8, M)
            b[:, c] = np.bincount(idx_tr, weights=wgt.reshape(-1), minlength=n_nodes)
        b -= lam * s_ident
        if gray_curve is not None:
            b[diag_idx] += GRAY_ANCHOR * (gray_curve - ident[diag_idx])
        return project(b)

    b = rhs()
    # 从**零偏差**（= 恒等 LUT）出发：CG 被提前截断时结果仍接近恒等，
    # 不会有"半成品乱值"。
    y = np.zeros((n_nodes, 3), dtype=np.float64)

    # ---- 3. 预处理 CG（Jacobi）----
    r = b - data_op(y)
    diag_col = diag[:, None]
    # 预条件后的方向必须再投影回约束子空间：Q 是约束的一部分，残差本身已在
    # 子空间里，但除以对角预条件会把它带出子空间（不投影的话解会违反约束）。
    z = project(r / diag_col)
    p = z.copy()
    rz = float(np.sum(r * z))
    b_norm = float(np.sqrt(np.sum(b * b)))
    if b_norm <= 0.0:
        info["reason"] = "zero right-hand side (identity reference)"
        return None, info
    # PCG 保证**预处理残差** sqrt(r·M⁻¹r) 单调下降；未预处理的 ||r|| 会抖。
    # 早期版本用 ||r||/||b|| 判收敛，第一次迭代只要抖一下就会被误判成"收敛"，
    # 结果 LUT 只走了 2 步（实测合成图 dE 反而变差）。
    b_pre = float(np.sqrt(max(np.sum(b * (b / diag_col)), 0.0)))
    if b_pre <= 0.0:
        info["reason"] = "zero preconditioned residual"
        return None, info
    rel_pre = float(np.sqrt(max(rz, 0.0))) / b_pre
    prev_pre = rel_pre
    stall = 0
    rel = float(np.sqrt(np.sum(r * r))) / b_norm
    iterations = 0
    for it in range(1, int(max_iter) + 1):
        ap = data_op(p)
        pap = float(np.sum(p * ap))
        if not np.isfinite(pap) or pap <= 0.0:
            info["reason"] = "CG breakdown (non-positive curvature)"
            return None, info
        alpha = rz / pap
        y += alpha * p
        r -= alpha * ap
        iterations = it
        rel = float(np.sqrt(np.sum(r * r))) / b_norm
        z = project(r / diag_col)
        rz_new = float(np.sum(r * z))
        if not np.isfinite(rz_new) or rz_new <= 0.0:
            break
        rel_pre = float(np.sqrt(max(rz_new, 0.0))) / b_pre
        if rel_pre < CG_TOL:
            break
        # "相对残差下降 < 1e-4" 连续出现 3 次才判定收敛：PCG 的中段偶尔会
        # 出现一步小下降，单次判定会让 LUT 停在半成品上。
        if prev_pre - rel_pre < 1e-4 * max(prev_pre, 1e-12):
            stall += 1
            if stall >= 3:
                break
        else:
            stall = 0
        prev_pre = rel_pre
        p = project(z + (rz_new / rz) * p)
        rz = rz_new

    info["iterations"] = iterations
    info["rel_residual"] = rel
    info["rel_residual_pre"] = rel_pre
    # 偏差 + 恒等 = 完整节点值。最后要处理**盒子约束**：节点值必须落在 [0,1]，
    # 但直接 np.clip 会把近白/近黑处的"组内偏差和 = 0"破坏掉（实测灰阶在
    # 0.98 处偏 1.5 L*、近白节点塌到 0.5）。这里用交替投影：先把越界值裁回
    # [0,1]，再投影回灰轴约束子空间，反复直到同时满足两者（两个集合都是凸的，
    # 交非空时必收敛）。只动被裁的少数节点，实测对 dE 的影响 < 0.15。
    y = project(y)
    for _ in range(int(REPAIR_ITERS)):
        x = ident + y
        if float(x.min()) >= 0.0 and float(x.max()) <= 1.0:
            break
        y = project(np.clip(x, 0.0, 1.0) - ident)
    y = project(y)
    lut = np.clip((ident + y).reshape(size, size, size, 3), 0.0, 1.0).astype(np.float32)
    info["node_min"] = float(lut.min())
    info["node_max"] = float(lut.max())

    # ---- 4. 训练/留出 dE（在 512 工作分辨率上报告，Lab 与主表同口径）----
    def eval_de(mask: np.ndarray) -> tuple[float, float, float, float]:
        """返回 (dE 全部, dE 彩色, 恒等 dE 全部, 恒等 dE 彩色)。"""
        out = apply_look_lut(ours[mask], lut) if mask.any() else None
        if out is None:
            return (float("nan"),) * 4
        lab_o = _srgb_to_lab(out)
        lab_r = _srgb_to_lab(ref[mask])
        de = _lab_de(lab_o, lab_r)
        c_r = np.hypot(lab_r[..., 1], lab_r[..., 2])
        cm = (c_r > 12.0) & (lab_r[..., 0] > 15.0) & (lab_r[..., 0] < 95.0)
        lab_id = _srgb_to_lab(ours[mask])
        de_id = _lab_de(lab_id, lab_r)
        return (
            float(de.mean()),
            float(de[cm].mean()) if int(cm.sum()) else float("nan"),
            float(de_id.mean()),
            float(de_id[cm].mean()) if int(cm.sum()) else float("nan"),
        )

    train_de, train_de_c, id_train, id_train_c = eval_de(train_sel.reshape(ours.shape[:2]))
    if held.any():
        hold_de, hold_de_c, id_hold, id_hold_c = eval_de(held.reshape(ours.shape[:2]))
    else:
        hold_de, hold_de_c, id_hold, id_hold_c = (
            float("nan"),) * 4
    info["train_de"] = train_de
    info["train_de_color"] = train_de_c
    info["holdout_de"] = hold_de
    info["holdout_de_color"] = hold_de_c
    info["identity_train_de"] = id_train
    info["identity_holdout_de"] = id_hold
    info["identity_holdout_de_color"] = id_hold_c
    if np.isfinite(hold_de) and id_hold > 0.0:
        info["improvement"] = (id_hold - hold_de) / id_hold
        info["improvement_color"] = (
            (id_hold_c - hold_de_c) / id_hold_c if id_hold_c > 0.0 else float("nan")
        )
    if (np.isfinite(train_de) and np.isfinite(hold_de) and train_de > 1e-6):
        info["generalization_ratio"] = hold_de / train_de
    # ---- 4b. 留出集 R²（相对训练集均值）：识别"回归到均值"的伪改善 ----
    # 纯随机噪声时 dE 会因为输出被压平而"变好"，但输出对参考没有解释力。
    mean_ref = ref[train_sel.reshape(ref.shape[:2])].reshape(-1, 3).mean(axis=0)
    if held.any():
        hout = apply_look_lut(ours[held.reshape(ours.shape[:2])], lut)
        href = ref[held.reshape(ours.shape[:2])]
        hiden = ours[held.reshape(ours.shape[:2])]
        sst = float(np.sum((href - mean_ref) ** 2))
        if sst > 1e-12:
            info["holdout_r2"] = 1.0 - float(np.sum((hout - href) ** 2)) / sst
            info["identity_holdout_r2"] = 1.0 - float(np.sum((hiden - href) ** 2)) / sst
    else:
        # holdout=0：没有留出集，R² 在训练集上算（只作"不是回归到均值"的保险）。
        tout = apply_look_lut(ours[train_sel.reshape(ours.shape[:2])], lut)
        tref = ref[train_sel.reshape(ours.shape[:2])]
        sst = float(np.sum((tref - mean_ref) ** 2))
        if sst > 1e-12:
            info["train_r2"] = 1.0 - float(np.sum((tout - tref) ** 2)) / sst
    info["fit_ms"] = (time.perf_counter() - t_start) * 1000.0
    # ---- 5. 闸门 ----
    # ① 随机噪声：输入与参考没有共同信息 ⇒ 留出 R² 接近 0（dE 可能因
    #    "回归均值"而假性变好，所以 R² 是主判据，不能只靠 dE）。
    r2 = info["holdout_r2"]
    if not np.isfinite(r2):
        r2 = info["train_r2"]
    if not np.isfinite(r2) or r2 < MIN_HOLDOUT_R2:
        info["reason"] = "validation R2 too low (%s)" % (
            "nan" if not np.isfinite(r2) else "%.3f" % r2)
        return None, info
    # ② 改善幅度：留出 dE 必须比恒等映射低至少 MIN_HOLDOUT_IMPROVEMENT。
    improvement = info["improvement"]
    if np.isfinite(improvement) and improvement < MIN_HOLDOUT_IMPROVEMENT:
        info["reason"] = "holdout improvement too small (%.3f)" % improvement
        return None, info
    if not np.isfinite(improvement):
        # 没有留出集（holdout=0）：没有过拟合判据，只能退回"训练集改善"。
        if np.isfinite(id_train) and id_train > 0.0:
            train_improvement = (id_train - train_de) / id_train
            info["improvement"] = train_improvement
            if train_improvement < MIN_HOLDOUT_IMPROVEMENT:
                info["reason"] = "train improvement too small (%.3f)" % train_improvement
                return None, info
        else:
            info["reason"] = "no validation available"
            return None, info
    return lut, info


def fit_look_lut(
    ours_rgb01: np.ndarray,
    ref_rgb01: np.ndarray,
    size: int = LUT_SIZE,
    *,
    holdout: float = 0.5,
) -> np.ndarray | None:
    """拟合 编码sRGB(我们的渲染) → 编码sRGB(相机 JPEG) 的三线性 LUT。

    参数
    ----
    ours_rgb01 : H×W×3，0..1，**已经做过影调曲线**的编码 sRGB（与现有观感层
                 的输入相同；不要传带观感层的结果）。传 512 长边即可；传 2048
                 也能用（内部会先按面积平均缩到 512）。
    ref_rgb01  : H×W×3，0..1，相机嵌入 JPEG 的编码 sRGB（Adobe RGB 的参考图
                 必须先转成 sRGB）。必须与 ours 同尺寸、同方向。
    size       : 网格边长（17 / 25 / 33 都试过，见探针）。
    holdout    : 留出比例。0.5 = 一半像素不参与拟合（默认，也是闸门的前提）；
                 0.0 = 全部像素参与（部署时可用，但此时只剩颜色覆盖闸门，
                 没有过拟合/R² 判据，遇到纯噪声输入会缺少一道保险）。

    拟合内部会做两件调用方**不需要**重复做的事：
      · 两图各做半径 ``FIT_PREBLUR``（默认 4）的 box 低通再进正规方程，
        对应 2048 的 16 px（验收指标的低通尺度），避免几何错位把饱和度拉低；
      · **把中性灰轴钉成硬约束** ``LUT[i,i,i] = i/(size-1)``，并在灰轴邻域
        加入低彩度锥体样本（见模块头"中性灰轴"与"低彩度锥体"）。旧版的软锚定
        ``GRAY_ANCHOR`` 只在 ``fit_look_lut_ex(hard_gray=False)`` 里保留。

    返回
    ----
    ``(size, size, size, 3)`` float32，索引 ``[r, g, b]``，节点值 = 输出编码值；
    对角节点严格满足 ``i/(size-1)``（灰阶/白平衡的红线）。不满足闸门（纯色图/
    随机噪声/形状不符/留出集无改善）返回 ``None``。序列化用
    ``look_lut_to_bytes`` / ``look_lut_from_bytes``。
    """
    lut, _ = fit_look_lut_ex(
        ours_rgb01, ref_rgb01, size=size, holdout=holdout
    )
    return lut


# ================================================================ 应用
def apply_look_lut(rgb01: np.ndarray, lut: np.ndarray) -> np.ndarray:
    """三线性 LUT 应用：编码 sRGB 0..1 → 编码 sRGB 0..1，返回 float32。

    形状不限（典型 H×W×3）；输入非有限值会先夹掉（NaN→0，inf→1）。
    输出与输入同形状，超出 [0,1] 的部分在末端裁剪。

    性能
    ----
    2048×1367×3 实测约 **240 ms**（`APPLY_ROW_CHUNK = 4`）。三个关键点：
      ① **一次 gather 取完 8 个角点**：把 8 个偏移拼成一个 (8M,) 下标数组，
         `flat.take` 一次完成；逐角点 gather 8 次会慢一倍。
      ② **按 4 行分块**：临时数组 (4×宽×8×3) 落在 L2 内；不分块约 940 ms
         （每块的临时数组 33 MB，全部走主存）。
      ③ 表只有约 190 KB（25³），随机访问基本命中 L2/L3。
    正确性与分块无关：实测各块大小输出逐位相同。
    """
    if lut is None:
        raise ValueError("lut is None")
    lut = np.asarray(lut)
    if lut.ndim != 4 or lut.shape[0] != lut.shape[1] or lut.shape[0] != lut.shape[2]:
        raise ValueError("lut must be (n,n,n,3), got %r" % (lut.shape,))
    size = int(lut.shape[0])
    if size < 2 or lut.shape[3] != 3:
        raise ValueError("lut must be (n,n,n,3) with n>=2, got %r" % (lut.shape,))

    arr = np.asarray(rgb01, dtype=np.float32)
    if arr.ndim < 2 or arr.shape[-1] != 3:
        raise ValueError("rgb01 must be (...,3), got %r" % (arr.shape,))
    if not np.isfinite(arr).all():
        arr = np.nan_to_num(arr, nan=0.0, posinf=1.0, neginf=0.0)
    arr = np.clip(arr, 0.0, 1.0)
    out_shape = arr.shape
    if arr.size == 0:
        return arr.astype(np.float32, copy=True)

    # 通用形状 → (h, w, 3)。保留 H×W 的快路径；其余形状摊平成**一行 M 个像素**
    # （不能摊成 M×1：按行分块会把每个像素单独切成一块，einsum 调用次数爆炸）。
    if arr.ndim == 3:
        work = arr
    else:
        work = arr.reshape(1, -1, 3)

    flat = np.ascontiguousarray(lut.reshape(-1, 3), dtype=np.float32)
    n1 = np.float32(size - 1)
    offs = np.array(
        [(dr * size + dg) * size + db
         for dr in (0, 1) for dg in (0, 1) for db in (0, 1)],
        dtype=np.int32,
    )
    h = work.shape[0]
    w = work.shape[1]
    out = np.empty((h, w, 3), dtype=np.float32)
    for y0 in range(0, h, APPLY_ROW_CHUNK):
        chunk = work[y0:y0 + APPLY_ROW_CHUNK]
        coord = chunk * n1
        lo = np.floor(coord)
        lo = np.minimum(lo, np.float32(size - 2))
        frac = (coord - lo).astype(np.float32)
        lo = lo.astype(np.int32)
        base = ((lo[..., 0] * size + lo[..., 1]) * size + lo[..., 2]).reshape(-1)
        w0 = np.float32(1.0) - frac
        m = w0.shape[0] * w0.shape[1]
        w8 = np.empty((m, 8), dtype=np.float32)
        k = 0
        for dr in (0, 1):
            wr = frac[..., 0] if dr else w0[..., 0]
            for dg in (0, 1):
                wg = frac[..., 1] if dg else w0[..., 1]
                for db in (0, 1):
                    wb = frac[..., 2] if db else w0[..., 2]
                    w8[:, k] = (wr * wg * wb).reshape(-1)
                    k += 1
        idx8 = (base[:, None] + offs[None, :]).reshape(-1)
        vals = flat.take(idx8, axis=0).reshape(m, 8, 3)
        o = np.einsum("mk,mkc->mc", w8, vals, optimize=True)
        out[y0:y0 + APPLY_ROW_CHUNK] = np.clip(o, 0.0, 1.0).reshape(chunk.shape)
    return out.reshape(out_shape)


def apply_look_lut_preserve_detail(
    rgb01: np.ndarray, lut: np.ndarray, *, radius: int | None = None
) -> np.ndarray:
    """**推荐的集成方式**：低频走 LUT，高频细节原样加回。

        out = LUT(box_blur(rgb, radius)) + (rgb - box_blur(rgb, radius))

    为什么需要它（2026-10-18 实测，IMG_7478）
    -----------------------------------------
    直接 `apply_look_lut(rgb, lut)` 会作用到每一个像素：LUT 的饱和度抬升
    同时放大高频色噪和边缘色差，**全分辨率 dE 反而变差**（9.90 → 10.37），
    只有低通 dE 变好。这与现有观感层的 LP/HP 设计（只改低频色度）违背——
    用户此前明确报过"加了观感层之后彩噪更明显"。
    把 LUT 只作用在低频、高频原样保留后（r=4，2048）：
        全分辨率 dE 9.90 → **9.21**，彩色 dE 10.61 → **9.45**，
        低通彩色 dE 5.15 → **3.42**（直接应用是 3.97）。
    三个指标同时变好，没有"用细节换颜色"的取舍。

    `radius=None` 时按长边 / 512 取（2048 → 4 px，8192 → 16 px），
    与拟合预低通的尺度一致。返回 float32，已裁到 [0,1]。
    """
    arr = np.asarray(rgb01, dtype=np.float32)
    if arr.ndim < 3 or arr.shape[-1] != 3:
        raise ValueError("rgb01 must be (H,W,3), got %r" % (arr.shape,))
    if radius is None:
        radius = max(1, int(round(max(arr.shape[0], arr.shape[1]) / 512.0)))
    low = _box_blur_rgb(arr, int(radius)).astype(np.float32)
    out = apply_look_lut(low, lut)
    out += arr - low
    return np.clip(out, 0.0, 1.0, out=out)


# ================================================================ 诊断
def lut_node_banding(lut: np.ndarray, threshold: float = 0.02) -> dict:
    """节点级色带检查：统计三个轴上相邻节点差 > ``threshold`` 的位置。

    三线性插值在节点之间是线性的，所以**相邻节点差过大 = 画面上一道硬边**
    （尤其暗部：编码 0.02 在暗部相当于好几级亮度）。返回计数、最大值和
    前若干个位置（便于探针打印，不影响产品逻辑）。
    """
    lut = np.asarray(lut, dtype=np.float64)
    size = lut.shape[0]
    out: dict = {"size": size, "threshold": threshold, "axes": {}}
    for axis, name in enumerate(("r", "g", "b")):
        d = np.abs(np.diff(lut, axis=axis)).max(axis=-1)
        count = int(np.count_nonzero(d > threshold))
        if count:
            pos = np.argwhere(d > threshold)[:5]
            locs = [tuple(int(v) for v in p) for p in pos]
        else:
            locs = []
        out["axes"][name] = {
            "count": count,
            "count_strong": int(np.count_nonzero(d > 4.0 * threshold)),
            "max_step": float(d.max()) if d.size else 0.0,
            "first_positions": locs,
        }
    return out


def lut_gray_and_hue_steps(rgb01: np.ndarray, lut: np.ndarray) -> dict:
    """沿灰轴与色相环采样 LUT，报告最大相邻步长与色相倒退（防色带/反相）。

    · 灰轴：r=g=b 从 0 到 1 取 256 级。输出应为单调不减（相机 JPEG 的灰阶
      也是单调的）；出现回退就是反相，步长 > 0.02 就是可见色带。
    · 色相环：固定 HSV 的 S=0.6、V=0.6，色相 0..359 度。输出 Lab 的色相应
      大致单调前进；倒退角 > 5 度或相邻 dE > 2 视为风险。
    """
    import colorsys

    gray = np.linspace(0.0, 1.0, 256, dtype=np.float32)
    gray_rgb = np.stack([gray, gray, gray], axis=-1)[None, :, :]
    gray_out = apply_look_lut(gray_rgb, lut)[0]
    g = gray_out.mean(axis=-1)
    g_regress = float(np.max(np.maximum.accumulate(g) - g)) if g.size else 0.0
    g_step = float(np.max(np.abs(np.diff(g)))) if g.size > 1 else 0.0

    hues = np.arange(360, dtype=np.float64)
    palette = np.array(
        [colorsys.hsv_to_rgb(h / 360.0, 0.6, 0.6) for h in hues], dtype=np.float64
    )
    out = apply_look_lut(palette[None, :, :], lut)[0]
    lab = _srgb_to_lab(out)
    hue_out = (np.degrees(np.arctan2(lab[..., 2], lab[..., 1])) + 360.0) % 360.0
    dh = ((np.diff(hue_out) + 180.0) % 360.0) - 180.0
    de = _lab_de(lab[1:], lab[:-1])
    return {
        "gray_max_step": g_step,
        "gray_regression": g_regress,
        "hue_max_de_step": float(de.max()) if de.size else 0.0,
        "hue_max_negative_dh": float(max(0.0, -dh.min())) if dh.size else 0.0,
        "hue_reversals_gt5": int(np.count_nonzero(dh < -5.0)),
        "hue_steps_gt2de": int(np.count_nonzero(de > 2.0)),
    }


# ================================================================ 序列化
#: 序列化头部魔数 / 版本。头部只有 9 字节，但能自描述尺寸——集成方不必事先
#: 知道 size（缓存文件、侧车、跨进程传递都靠它）。
_LUT_MAGIC = b"LLUT"
_LUT_VERSION = 1


def look_lut_to_bytes(lut: np.ndarray) -> bytes:
    """把 LUT 打包成 ``float16 + zlib`` 的字节流（集成/缓存用）。

    格式：``b"LLUT" + 1 字节版本 + uint32 小端 n + zlib(float16 C 序数据)``。
    float16 的绝对量化误差最大 1/2048（0.00049，发生在 1.0 附近），小于验收
    要求的 1/512；25³×3 约 60–75 KB（比 float32 的 187.5 KB 小一半以上）。
    """
    arr = np.asarray(lut, dtype=np.float32)
    if (arr.ndim != 4 or arr.shape[0] != arr.shape[1] or arr.shape[0] != arr.shape[2]
            or arr.shape[3] != 3):
        raise ValueError("lut must be (n,n,n,3), got %r" % (arr.shape,))
    n = int(arr.shape[0])
    if n < 2:
        raise ValueError("lut must have n>=2, got %d" % n)
    raw = np.ascontiguousarray(arr, dtype=np.float16).tobytes(order="C")
    return (_LUT_MAGIC + bytes([_LUT_VERSION]) + n.to_bytes(4, "little")
            + zlib.compress(raw, 9))


def look_lut_from_bytes(data: bytes) -> np.ndarray:
    """``look_lut_to_bytes`` 的逆：还原成 float32 ``(n,n,n,3)``。

    损坏/非本格式的数据抛 ``ValueError``（集成侧应捕获并当作"没有缓存"）。
    """
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise TypeError("data must be bytes-like, got %r" % type(data).__name__)
    buf = bytes(data)
    if len(buf) < 9 or buf[:4] != _LUT_MAGIC:
        raise ValueError("not a look LUT blob")
    if buf[4] != _LUT_VERSION:
        raise ValueError("unsupported look LUT version: %d" % buf[4])
    n = int.from_bytes(buf[5:9], "little")
    if n < 2 or n > 129:
        raise ValueError("implausible LUT size: %d" % n)
    raw = zlib.decompress(buf[9:])
    expect = n * n * n * 3 * 2
    if len(raw) != expect:
        raise ValueError("corrupt LUT blob: %d bytes, expected %d"
                         % (len(raw), expect))
    arr = np.frombuffer(raw, dtype=np.float16).astype(np.float32)
    return arr.reshape(n, n, n, 3)


__all__ = [
    "LUT_SIZE",
    "DEFAULT_LAMBDA",
    "DEFAULT_RIDGE",
    "FIT_PREBLUR",
    "GRAY_ANCHOR",
    "HARD_GRAY",
    "PIN_CONE",
    "PIN_CONE_FAR",
    "CONE_CSTAR",
    "LAB_CONE_CSTAR",
    "CONE_WEIGHT",
    "CONE_DESAT",
    "HIGHLIGHT_WEIGHT",
    "fit_look_lut",
    "apply_look_lut",
    "apply_look_lut_preserve_detail",
    "fit_look_lut_ex",
    "look_lut_to_bytes",
    "look_lut_from_bytes",
    "lut_node_banding",
    "lut_gray_and_hue_steps",
]
