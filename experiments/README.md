# 实验档案

每项实验使用 `YYYY-MM-DD_<topic>/REPORT.md`，由 Git 跟踪并记录方法、结果与限制。
本地原始数据、图表、脚本及复现包放在对应的 `data/`，由 Git 忽略。

[直接打开离线回放](#offline-replay) · [短样本对照](#short-replay) · [图表与数据](#still-evidence)

| 日期 | 报告 | 主题 | 采纳状态或主要发现 | 本地数据 |
| --- | --- | --- | --- | --- |
| 2026-11-18 | [EdgeTAM 推理速度](2026-11-18_edgetam-speed/REPORT.md) | 传播耗时、会话内存和几何交付 | 局部 FP16、同帧注意力复用、有界 GPU 状态及托盘直出已接入。台架单帧 1152.5 → 372.8 ms。 | 原录播诊断在 `outputs/sam3_registration/` |
| 2026-11-18 | [托盘拟合](2026-11-18_tray-fitting/REPORT.md) | 局部和完整搜索共用方向 Chamfer Beam | 已接入。直接完整搜索的单单位中位耗时 85.6 → 38.6 ms。 | `data/` 含工作簿、原报告及复现包 |
| 2026-11-28 | [§4.1 线段检测对照](2026-11-28_s41-line-comparison/REPORT.md) | LSD、ELSED、DeepLSD 与桌边挑法 | 保留现有 LSD 和挑法。替代检测器未提高通过数，联合挑法新增一例错边。 | `data/` 含逐项结果、对照 PDF 及复现包 |
| 2026-11-28 | [§4.2 近期记忆面积门控](2026-11-28_s42-edgetam-memory-gate/REPORT.md) | EdgeTAM 传播记忆的面积验收 | 首版以 0.85–1.35 接入常规 Live。实拍短对照当时尚未验证串号改善。 | `data/` 含标注、配对结果和脚本 |
| 2026-11-28 | [§4.3 局部特征](2026-11-28_reid-s43-local-features/REPORT.md) | DINOv2 CLS、局部 patch 与主轴对齐 | 局部 patch 留在离线对照。主轴对齐改善了一个真实转身样本的排名。 | `data/` 含裁图、排名、脚本和计时 |
| 2026-11-28 | [§4.3 独立事件](2026-11-28_reid-s43-independent-events/REPORT.md) | 五个真实动作上的身份接受验证 | 冻结门槛下，主轴对齐未增加正确接受，重排更慢。 | `data/` 含真值、候选输入包、判决和冻结源码 |
| 2026-11-28 | [§4.3 复判 0.70 门槛](2026-11-28_reid-s43-threshold-070/REPORT.md) | 原始 CLS 的固定候选池阈值对照 | 探索性复判。保留 0.10 分差时，多接对两个主要时点，删真候选的同款负例仍出现误接。 | `data/` 含判决表和复判脚本 |
| 2026-11-28 | [§4.3 自然丢追扩样](2026-11-28_reid-s43-natural-expansion/REPORT.md) | 历史请求的 0.85 与 0.70 对照 | 同场 20 次历史请求多接对五个 ID，未观察到新增误接。当前 EdgeTAM 同帧复现的三次均转人工。 | `data/` 含候选池、核对图、判决和复现脚本 |
| 2026-11-28 | [§4.3 Live 转正补查](2026-11-28_reid-s43-live-alignment/REPORT.md) | 原图优先、原图证据不足时转正补查 | 已接入。20 次冻结请求的正确判决由 5 增至 8，误绑均为 0。 | 冻结输入见独立事件和自然扩样档案 |
| 2026-11-30 | [1,000 秒 History 稳态重构与 IoU 门槛对照](2026-11-30_icf-1000s-history-settled/REPORT.md) | 稳态对稳态动作分段、选项 A 合并机动与 `mask_iou ≥ 0.50` | 已接入。同一 1,000 秒离线归档上，15 次核实大移动命中由 2／15 升至 15／15，假移动由 25（10 档）／1（30 档）降至 0，留 1 例 A3.1 边界旋转误判。 | 原始与派生归档在 `outputs/icf-offline-1000s-3760132*` |
| 2026-12-01 | [1,000 秒三臂记忆门控消融](2026-12-01_edgetam-memory-gate-3arm-1000s/REPORT.md) | 动态分母（`seed`）失败案例、`nominal`/`off` 对照与路线转向 | 负结果／论文可采纳点。保留 `nominal` 默认、放弃全局置信度门控：先查明原底座分母让高瘦单位几乎只留初始帧记忆，再反证放行近期记忆反因 B3.1 16 帧低分指针自毒、B7.2 260 s 灰尘假存活与 A3.1 膨胀伪旋转退化，引出自动恢复＋条件帧主线。 | 1,000 s 三臂包在 `outputs/icf-3arm-1000s/`，150 s 本机对照在 `outputs/exp_memory_gate_150s_rx7900xt/` |
| 2026-12-02 | [1,000 秒自动恢复边缘重叠容忍对照](2026-12-02_step2-auto-recovery-overlap-1000s/REPORT.md) | 自动恢复 `< 0.20` 邻体／并集重叠容忍＋裁剪提示（单变量配对） | 已升格为 Live 默认（`0.20`）｜论文可采纳点。同款 `saxa` H200 切片配对下，全片空帧 `337 → 161`（`-52.2%`）、失追帧 `85 → 7`（`-91.8%`）、托盘 `+206`、保留 `15/15` Move 与 `0` Rotate；`B3.1` 于 `t=737` 首次即救回且后 264 s 仅 1 空帧、0 失追，其余 27 单位零退化。 | `outputs/icf-step2-overlap020-1000s/` |
| 2026-12-03 | [Step 3 全场三臂对照](2026-12-03_step3-fullmatch-3arm-6537s/REPORT.md) | 托盘剪枝、恢复门控、延迟补搜与休眠 | 3a＋3b 保留为 Live 默认。3c 的 7 次延迟接回均接对，21 次休眠中有 10 次棋子仍在场，继续显式启用。 | `outputs/icf-step3{ab,abc}-fullmatch-6537s/` |
| 2026-12-03 | [优化失败，未解决 mask 蚕食](2026-12-03_condonly-dormantstop-ab-6537s/REPORT.md) | 只保留条件记忆时，休眠棋子是否退出主传播 | 本场墙钟缩短 11.7%，有三处局部轮廓改善；未确认停传播救回邻居，晚段两例正确身份跟踪变差。 | 两份 `outputs/icf-step3abc-condonly*-6537s/` 结果包 |
| 2026-12-04 | [A8.1 失追取证与续跑核验](2026-12-04_arm-c-checkpoint-reproduction/REPORT.md) | 验证续跑忠实度，定位 A8.1 的分数与像素归属变化 | 技术记录。八段共 602 个观测与连续输出一致。+2332，A8.1 托盘内有 5,336 个正分像素输给 B9.1，随后 CL06 清零。 | 原录像看 Arm C，取证包在 `data/icf-evidence.tar.gz` |
| 2026-12-05～06 | [固定底座防串占](2026-12-05_arm-c-guard-issue-matrix/REPORT.md) | 默认 Live 门卫的本机整场验收、[同检查点配对](#live-vs-fixed-windows)和[历史 ICF 对照](2026-12-05_arm-c-tray-core-guard/REPORT.md) | 用户目视确认本场蚕食基本消失，曾作 `7ec12e8` 阶段基线（2026-12-09 起由 T16 Round 3 `r3-h0-noff` 取代，保留作无静态门控对照）。 | [全场回放 +0～6537](#live-guard-fullmatch-windows) · [本机逐秒配对](2026-12-05_arm-c-guard-issue-matrix/data/live-vs-fixed-windows/published-seed-core.csv) |
| 2026-12-05 | [恢复掩膜写入裁剪](2026-12-05_a5-recovery-anchor/REPORT.md) | A5.1 → B3.1，本机只裁剪一次恢复掩膜的短样本 | 侵入观测 86 → 2，B3.1 位置校验通过的托盘 0 → 49。[A5.1 首次失追取证](2026-12-05_a5-recovery-anchor/REPORT.md#loss-onset) | `data/` 含开关回放、恢复写入与失追证据 |
| 2026-12-05 | [近期记忆面积上限对照](2026-12-05_nominal-memory-ceiling/REPORT.md) | 固定底座防串占基线下 1.35 与 1.40 | 1.40 已采用为名义门控默认上限。本机 +724 A5.1 主传播 0 → 3,587 像素，+791 侵入 B3.1 底座 430 → 0。贴邻和真实让位通过，B3.1 仍会失追。 | [配对回放与量化证据](2026-12-05_nominal-memory-ceiling/data/RUN_RECORD.md) |
| 2026-12-08 | [静态单位原位门控、按需传播与时序记忆冻结（T16）](2026-12-08_t16-static-unit-gating/REPORT.md) | Round 1–3 本机 RX 7900 XT 6,537 s 全场对照与硬件拆解 | **当前基线（2026-12-09 确认）＋Live EdgeTAM 默认**（`H=0`, `neighbor=off`＋时序记忆冻结）｜论文可采纳点。全场跳过率 81.9%（接战窗 81.1%，整帧跳过 990 帧），主传播 2.76×（中位 290.9→103.0 ms）、总耗时 70.7→46.4 min（1.52×），全 28 单位不可用秒数净减 6,043 s、休眠 18→17，Mage 假跳清零，A8.1／B5.2／A3.1 全面优于无门控对照，0 px 重叠。 | [全场回放 +0～6537](#t16-r3-fullmatch-windows) · `data/` 含三轮汇总 JSON/MD |

<a id="offline-replay"></a>

## 整场与长段 Offline 回放

先在 PowerShell 粘贴这一段，再选下方任一行运行。每行打开一个只读回放。用两个 PowerShell 窗口可以并排比较。命令使用本机已回收并解包的结果，回放直接读原片和存档。

```powershell
Set-Location -LiteralPath 'C:\Users\vasco\Desktop\FInal Project'
$python = 'C:\Users\vasco\miniconda3\envs\sam3-demo\python.exe'
$video = 'inputs/Ja5-2RIOBXU_full.mp4'
```

<a id="t16-r3-fullmatch-windows"></a>

### 2026-12-08 · T16 Round 3 静态原位门控＋时序记忆冻结（当前基线，Live 默认）

本机 RX 7900 XT 完整全场 **+6537 秒**。第一行为 Round 3 默认配置（`H=0`, `neighbor=off`＋时序记忆冻结，46.4 min，81.9% 跳过），第二行为同代码关闭组对照（70.7 min）。[完整三轮实验报告](2026-12-08_t16-static-unit-gating/REPORT.md)

```powershell
& $python -m frontend.qt $video --offline 'outputs/t16_fullmatch_r3/r3-h0-noff/output/offline.json'
& $python -m frontend.qt $video --offline 'outputs/t16_fullmatch_overnight/off/output/offline.json'
```

<a id="live-guard-fullmatch-windows"></a>

### 2026-12-06 · 新版固定底座防串占（旧基线对照）

本机全场可看至 **+6537 秒**，从原始登记算起。启用 Live 自动取锚门卫，近期记忆面积上限 1.40，并显式开启休眠停追。[本机验收与人工复查](2026-12-05_arm-c-guard-issue-matrix/REPORT.md#live-fullmatch-windows)

```powershell
& $python -m frontend.qt $video --offline 'experiments/2026-12-05_arm-c-guard-issue-matrix/data/live-fullmatch-windows/output'
```

### 2026-12-05 · 旧版固定底座防串占（本机对照）

本机长测可看至 **+6177 秒**，按原登记后的秒数跳到 +717、+724、+734、+791、+2332、+3342 或 +4059。ICF 的两批短窗用于局部开关验证，依据在[首轮 A8.1 对照](2026-12-05_arm-c-tray-core-guard/REPORT.md)和[多场景复验](2026-12-05_arm-c-guard-issue-matrix/REPORT.md#icf-开关复验)。

```powershell
& $python -m frontend.qt $video --offline 'experiments/2026-12-05_arm-c-guard-issue-matrix/data/windows-run-20261205/output/offline-through-6177.json'
```

### 2026-12-03 · 旧 Arm A、旧 Arm B 与 Arm C

时间轴从原始注册起算。三条依次是旧 Arm A（只保留条件记忆）、旧 Arm B（只保留条件记忆并休眠停追）、Arm C（nominal 并休眠停追）。

```powershell
& $python -m frontend.qt $video --offline 'outputs/icf-step3abc-condonly-6537s/arm_step3abc_condonly'
& $python -m frontend.qt $video --offline 'outputs/icf-step3abc-condonly-dormantstop-6537s/arm_step3abc_condonly_dormantstop'
& $python -m frontend.qt $video --offline 'outputs/icf-step3abc-nominal-dormantstop-6537s/arm_step3abc_nominal_dormantstop'
```

### 2026-12-03 · Step 3 全场三臂与 Arm 2

依次是旧基线 Arm 0（`3765248`，有效结果到 **+5875 秒**）、Arm 1（`3768035`）和 **Arm 2（`3768217`）**。Arm 2 可和上面的 Arm C 按同一时间轴秒数比较。

```powershell
& $python -m frontend.qt $video --offline 'outputs/icf-fullmatch-6537s/arm_fullmatch'
& $python -m frontend.qt $video --offline 'outputs/icf-step3ab-fullmatch-6537s/arm_step3ab_fullmatch'
& $python -m frontend.qt $video --offline 'outputs/icf-step3abc-fullmatch-6537s/arm_step3abc_fullmatch'
```

### 2026-12-02 · 自动恢复边缘重叠容忍

先看 ICF 同硬件基线（`3764682`），再看重叠阈值 0.20（`3765224`）。B3.1 的接回时点是 **+737 秒**。

```powershell
& $python -m frontend.qt $video --offline 'outputs/icf-3arm-1000s/arm_nominal'
& $python -m frontend.qt $video --offline 'outputs/icf-step2-overlap020-1000s/arm_overlap020'
```

### 2026-12-01 · 三臂记忆门控消融

依次是 ICF 1,000 秒的 nominal、seed、off。

```powershell
& $python -m frontend.qt $video --offline 'outputs/icf-3arm-1000s/arm_nominal'
& $python -m frontend.qt $video --offline 'outputs/icf-3arm-1000s/arm_seed'
& $python -m frontend.qt $video --offline 'outputs/icf-3arm-1000s/arm_off'
```

### 2026-11-30 · History 稳态重构与 IoU 门槛

依次是原始历史、仅改 30 mm／30° 阈值的对照、稳态与 IoU 门槛重构结果。可以在同一时点切到 History 比较。

```powershell
& $python -m frontend.qt $video --offline 'outputs/icf-offline-1000s-3760132/offline-1000s-3760132'
& $python -m frontend.qt $video --offline 'outputs/icf-offline-1000s-3760132-30mm30deg'
& $python -m frontend.qt $video --offline 'outputs/icf-offline-1000s-3760132-settled'
```

<a id="short-replay"></a>

## 短样本对照

<a id="live-vs-fixed-windows"></a>

### 2026-12-05 · 指定底座门卫与 Live 自动取锚

两组本机回放都从 +2300 秒开始，轴上的 **32～33 秒**和 **68～69 秒**分别对应历史 ICF 的蚕食和短暂接回。本机两组在这段录像中都一直跟住 A8.1。第一行是旧门卫，第二行是 Live 门卫。 [配对结果](2026-12-05_arm-c-guard-issue-matrix/REPORT.md#live-vs-fixed-windows)

```powershell
& $python -m frontend.qt $video --offline 'experiments/2026-12-05_nominal-memory-ceiling/data/a8-135/output'
& $python -m frontend.qt $video --offline 'experiments/2026-12-05_arm-c-guard-issue-matrix/data/live-vs-fixed-windows/live-auto/output'
```

### 2026-12-05 · 近期记忆面积上限对照

两组 A5.1／B3.1 回放都从 +380 秒起算，轴上 **344 秒**是对照丢失 A5.1，**354 秒**是自动恢复，**411 秒**是 +791 秒的问题截图。 [关键帧叠图](2026-12-05_nominal-memory-ceiling/data/a5-keyframes.png) · [回放定位与运行记录](2026-12-05_nominal-memory-ceiling/data/RUN_RECORD.md)

```powershell
& $python -m frontend.qt $video --offline 'experiments/2026-12-05_nominal-memory-ceiling/data/a5-135/output'
& $python -m frontend.qt $video --offline 'experiments/2026-12-05_nominal-memory-ceiling/data/a5-140/output'
```

### 2026-12-05 · 恢复掩膜写入裁剪

这项改动只在 +720～820 跑过。两条回放都从 +720 起算，**14 秒**是恢复写入，**71 秒**是新版 issue 的 +791 秒。先看原生对照，再看裁剪组。A5 首次丢掩膜的 +724 秒可直接在上面的本机长测和历史 Arm C 并排看。 [失追同帧对照](2026-12-05_a5-recovery-anchor/data/a5-loss-onset.jpg)

```powershell
& $python -m frontend.qt $video --offline 'experiments/2026-12-05_a5-recovery-anchor/data/native-off/output'
& $python -m frontend.qt $video --offline 'experiments/2026-12-05_a5-recovery-anchor/data/on-crop/output'
```

## 技术取证

[A8.1 失追取证与续跑核验](2026-12-04_arm-c-checkpoint-reproduction/REPORT.md)留给检查点复现和分数诊断。原问题的观感以整场 Arm C 回放为准，可直接跳到 +2332 秒。

<a id="still-evidence"></a>

## 图表与数据入口

以下实验保存的是计时、逐帧图或候选复判表，可从对应证据直接查看。

| 实验 | 查看入口 |
| --- | --- |
| EdgeTAM 推理速度 | [台架与真实录播计时](2026-11-18_edgetam-speed/REPORT.md) |
| 托盘拟合 | [工作簿](2026-11-18_tray-fitting/data/tray-fitting-data.xlsx) |
| §4.1 线段检测 | [方法与叠图对照 PDF](2026-11-28_s41-line-comparison/data/Final-Project-S41-Line-Detection.pdf) |
| §4.2 近期记忆面积门控 | [开发片段配对图](2026-11-28_s42-edgetam-memory-gate/data/dev_paired.jpg) · [遮挡验证配对图](2026-11-28_s42-edgetam-memory-gate/data/occlusion_paired.jpg) |
| §4.3 局部特征 | [A1 轮廓](2026-11-28_reid-s43-local-features/data/A1_evidence.jpg) · [A8 轮廓](2026-11-28_reid-s43-local-features/data/A8_evidence.jpg) · [逐例排名](2026-11-28_reid-s43-local-features/data/paired.csv) |
| §4.3 独立事件 | [冻结时点](2026-11-28_reid-s43-independent-events/data/events_locked.json) · [逐例判决](2026-11-28_reid-s43-independent-events/data/decisions.csv) |
| §4.3 复判 0.70 门槛 | [全部判决](2026-11-28_reid-s43-threshold-070/data/decisions.csv) · [新增接受](2026-11-28_reid-s43-threshold-070/data/new_accepts.csv) |
| §4.3 自然丢追扩样 | [事件表](2026-11-28_reid-s43-natural-expansion/data/events.csv) · [候选池归档](2026-11-28_reid-s43-natural-expansion/data/pools.zip) |
| §4.3 Live 转正补查 | [20 个冻结请求的配对判决](2026-11-28_reid-s43-live-alignment/REPORT.md) |

部分本地清单含迁移前的报告哈希。核对原始数据时，可在临时副本中只排除清单的 `REPORT.md` 条目。
