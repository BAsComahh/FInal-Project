# 托盘拟合速度对照实验

在相同的 70% mask 覆盖率门槛下，共享方向 Chamfer Beam 将直接完整搜索的单单位中位耗时从 85.6 ms 降至 38.6 ms，下降 54.9%。小位移组中，两版均接纳局部拟合的 12 个单位在新版上的中位耗时增加 3.1 ms。新版减少了完整回退，全组的中位耗时降至 25.0 ms。

## 实验方法

- **输入与初值。** 固定归档 `frame_5b58dfca4481` 源视频第 162000 帧的原图、mask、标定和托盘尺寸。使用 23 个有效单位，按已确认的存档尺寸问题排除 B2.1。直接完整搜索不传旧框。重拟合组以原流程完整拟合接纳的框为参考，在标定桌面平面按托盘短边比例平移，并在指定组绕中心旋转。
- **版本与路由。** 原流程使用引入 Beam 前的冻结快照，新流程使用共享方向 Chamfer Beam 和 27 点精调。两版使用同一 70% 覆盖率门槛，分母为 mask 面积。65% 平移组模拟质心偏移超过短边 50% 的路由，按各版本规则决定是否传旧框，新版直接调用完整搜索。
- **环境与计时。** AMD Ryzen 7 9850X3D，Python 3.13.16，OpenCV 5.0.0，NumPy 2.5.2。OpenCV、OpenBLAS 和 OMP 各限制为单线程。各单位、场景和版本预热一次，计时五次，以固定随机种子打散版本顺序。计时覆盖 CPU `fit_tray`（包括 ROI、LSD、搜索、精调和完整回退）。视频解码、模型推理、稳定复用和质心路由在计时范围外。
- **统计。** 先取每个单位五次计时的中位数，再跨单位计算中位数和 P90。配对比较使用同一帧上的同一单位。四角差异以旧版完整拟合框为参照。

## 同一门槛下的耗时和接纳结果

| 输入场景 | 原流程中位数 / P90（ms） | 共享 Beam 中位数 / P90（ms） | 局部接纳数（原 → 新） | 通过总数（原 → 新） |
| --- | ---: | ---: | ---: | ---: |
| 直接完整搜索 | 85.6 / 113.6 | 38.6 / 60.1 | 0 → 0 | 23 → 23 |
| 旧框平移短边 6% | 32.8 / 117.0 | 25.0 / 42.1 | 12 → 20 | 23 → 23 |
| 旧框平移短边 18% 并旋转 8° | 104.1 / 148.0 | 28.7 / 41.2 | 0 → 22 | 23 → 23 |
| 旧框平移短边 65% | 100.8 / 128.1 | 37.6 / 60.4 | 0 → 0 | 23 → 23 |

小位移组的完整回退从 11 次降至 3 次，平移加旋转组从 23 次降至 1 次。两版在四个场景均通过 23/23。

| 局部拟合配对场景 | 两版均接纳的单位数 | 原流程中位数 / P90（ms） | 共享 Beam 中位数 / P90（ms） |
| --- | ---: | ---: | ---: |
| 旧框平移短边 6% | 12 | 17.3 / 22.1 | 20.4 / 32.0 |

65% 平移组若让新版始终先试局部，中位耗时为 32.7 ms，P90 为 80.7 ms，11 个单位进入完整回退。该组直接完整搜索的中位耗时为 37.6 ms，P90 为 60.4 ms。结论限于固定分割结果和受控旧框扰动下的拟合耗时。整场端到端延迟和实体托盘定位误差需要另行测量。

## 英文论文段落

We compared the original tray fitter with shared directional Chamfer beam search on 23 trays from a single archived video frame. Both implementations used the same 70% mask coverage threshold. We measured five runs per tray and condition and computed each tray’s median CPU time before aggregating across trays.

For full search from scratch, the median CPU time per tray fell from 85.6 to 38.6 ms, a 54.9% reduction. With a translation of 6% of the tray’s short side, median time including fallback decreased from 32.8 to 25.0 ms as full-search fallbacks fell from 11 to 3. Among the 12 trays accepted by both fitters during local search, median time increased from 17.3 to 20.4 ms. With an 18% translation and an 8° rotation, median time decreased from 104.1 to 28.7 ms, and the number of trays accepted by local search increased from 0 to 22.

All 23 trays passed fitting in each condition for both implementations. The measurements use fixed segmentation masks and controlled perturbations of the previous pose. They quantify fitter latency for the archived workload. End-to-end latency and physical localization error require separate measurements.

## 原始材料与工作簿定位

本地 `data/` 包含[原 Word 报告](data/tray-fitting-report.docx)、[工作簿](data/tray-fitting-data.xlsx)和[复现归档](data/tray-fitting-experiments.zip)。归档保留原始实验记录、代码快照及图表。工作簿保存 1,495 条逐次计时和 299 条逐单位汇总，并保留原流程的 55% 配置对照。历史试验沿用各自的输入筛选和验收门槛。

- **图 1（`tray-local-vs-full.pdf`）** 比较直接完整搜索和短边 6% 平移组的局部成功配对。条形为中位数，末端标记为 P90。
- **图 2（`tray-fitting-speed.pdf`）** 展示四种场景的逐单位配对。圆点为单位内中位数，连线连接同一单位，菱形为跨单位中位数。横轴采用对数刻度。

| 工作表 | 历史实验内容 |
| --- | --- |
| Chamfer 排序 | 候选排名、拟合框和人工标记可见边 |
| Chamfer 耗时 | 候选排序与单次完整拟合的配对计时 |
| 平移 Beam | 沿不同方向的局部平移搜索 |
| 旋转和贪心 | 含旋转的贪心与 Beam 搜索 |
| 首次局部 Beam | 原局部拟合与首版方向 Chamfer Beam |
| 首版完整搜索 | 局部 Beam 与后来完整搜索改动的对照 |
| 80% 距离扫描 | 80% 覆盖率下的质心距离阈值扫描 |
| 80% 顺序回放 | 8 个单位的顺序回放与路由耗时 |
