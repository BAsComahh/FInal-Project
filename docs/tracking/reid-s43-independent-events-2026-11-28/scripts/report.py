from discover import *
import csv,itertools,statistics,sys
from zipfile import ZipFile
stage=W/'bundle'
for name in ['scores.json','timings.json','rows.json','rows.csv','latency.json','model.json']:
 shutil.copy2(W/name,stage/name)
for p in W.glob('*.py'):shutil.copy2(p,stage/'scripts'/p.name)
shutil.copytree(W/'audits',stage/'audits',dirs_exist_ok=True)
r=read(W/'rows.json');g=read(W/'gt_locked.json');events=read(W/'events_final.json');table=[];decisions=[]
for tag,mode in dict.fromkeys((x['sample'],x['mode']) for x in r):
 a,b=[next(x for x in r if (x['sample'],x['mode'],x['arm'])==(tag,mode,arm)) for arm in ['CLS','CLS-axis']]
 both=a['decision'] if a['decision']==b['decision'] and a['top']==b['top'] else 'review'
 decisions.append(dict(sample=tag,time=a['time'],unit=a['unit'],mode=mode,CLS=a['decision'],axis=b['decision'],agreement=both))
 def fmt(x):
  return f"#{x['top']} / {x['rank'] or '—'} / {x['score']:.3f} / {x['gap']:.3f}"
 name=a['sample'];t=f"{a['time']:.3f}".rstrip('0').rstrip('.');acc='正确接受' if both=='correct' else '转人工'
 table.append((name,mode,f"| {name} · {t} | {a['unit']} | {a['n']} | {fmt(a)} | {fmt(b)} | {acc} |"))
with (stage/'decisions.csv').open('w',newline='',encoding='utf-8-sig') as f:
 wr=csv.DictWriter(f,fieldnames=decisions[0]);wr.writeheader();wr.writerows(decisions)
def tbl(fn):
 return '\n'.join(['| 事件 · 视频秒 | 登记 ID | 候选数 | CLS | 主轴 CLS | 两臂及一致门 |','|---|---|---:|---|---|---|']+[s for name,m,s in table if fn(name,m)])
report="""# §4.3 独立事件验证：主轴对齐能否多找回一个正确 ID？

**建议保留原始 CLS。** 五次真实动作的清晰帧中，固定门槛下两种方法都正确自动接受 1 次、误接受 0 次、转人工 4 次。让两臂都过门且同意才接受，结果也一样。另有一次托盘出画，两法都转人工。在这段视频上，对齐没有增加正确自动找回，却把每次检索的候选重排中位时间从 314 ms 提到 748 ms。

## 事件与真值

素材是同一盘比赛的[全长原视频](https://www.youtube.com/watch?v=Ja5-2RIOBXU)，校正画布来自项目里 2700、3000、3600 秒的三份完成注册档。开发数据来自[原 §4.3 档案](../reid-s43-2026-11-28/REPORT.md)。按动作分开开发与验证，但比赛、场景和部分物理棋模重合。3000 秒注册档也曾用于旧 A8 静态控制。本轮没有这个时间点或开发动作的重复查询。登记 ID 只在对应注册档内有效。

- **E1，A10.1。** 从注册位被拿起，2709.667–2710.000 秒连续越过检索画面下沿。2712 秒全画面仍无此托盘，计一次自然出画。稍后从下沿进入的相似托盘身份未独立确认，放弃返场正例。[逐帧出画](scan/E1fine.jpg) · [全画面连续图](scan/E1trace.jpg)
- **E2，B6.1。** 长窄托盘由右上移到右侧 B9.1 下方，分数揭示前用六分之一秒间隔核对搬运轨迹。左上 B7.1 外形相似，登记类型不同。右侧登记时已有手和量尺。[搬运轨迹](scan/E2detail_sequence.jpg) · [注册 ID](scan/3000_ref.jpg)
- **E3，A8.4。** 从下排移至中间长托盘右边，3618 秒首次松手。3628 秒再调角度属于同一段操作，只作附加观察。右侧 A8.5 是已核对的同登记类型干扰。[连续图](scan/E3_sequence.jpg)
- **E4，A8.5。** 稍后操作者在右侧拿起另一块托盘、转动并重新放下。中间的 A8.4 仍在 E3 终点。两次动作、两个物理 ID，来自同一盘棋。[连续图](scan/E4_sequence.jpg) · [注册 ID](scan/3600_ref.jpg)
- **E5，A10.2。** 左下带尾部的绿色长托盘被量尺和手部分遮挡，3666 秒量尺离开本体。右侧的 A10.1 也是登记为 A10 的候选，外观有差异。[连续图](scan/E5_sequence.jpg)
- **E7，B9.1。** 手臂挡住右侧托盘的大部分，3033 秒恢复可见。另一块外观相近的 B9.2 一直在左上。3029 秒的两块近重复候选只截到边缘，分别记录“有可归属碎片”和“无可用主体”。[连续图](scan/E7_sequence.jpg) · [候选轮廓](blind/E7_during.jpg)
- 检查了 E6。出现的托盘无法从注册位连续对应到唯一 ID，排除。没有选分、查看排名后更换查询或补调门槛。人工真值来自单人视频核对，没有独立第二标注者。这里的“同款”以登记类别结合画面说明；不能由示例目录标签推断正式游戏兵种。

为五个可回看的动作，各固定一个主要决策时点（所选动作松手或遮挡消退），另设一个操作中的观察。E1 在查看任何验证排名前作为自然缺席负例追加。先看注册标签、原视频与连续位置，再用未展示分数的候选轮廓定真值；碎片和相邻托盘合并掩膜另记。完整候选池仍保留所有非空掩膜。相关时点不能累加为独立事件。[事件定义](events_final.json) · [候选真值](gt_locked.json) · [未排序的局部证据](blind/geometry.json)

## 方法和预先冻结的决策

真实离线操作入口为 `python -m tools.evaluate_recovery`。对冻结源码运行此模块三次，每个注册档一次，显式绑定并核对 **AMD Radeon RX 7900 XT**，PyTorch 2.13.0+rocm10.0.0、Transformers 5.18.0、FP32。SAM3 图像文本提示 miniature，检测阈值 0.30、掩膜阈值 0.50。12 帧共 746 张非空候选，用同一份原始 RGBA 裁图、同一注册参考和同一 GT 比较。原始 CLS 的完整排序逐候选与 CLI 一致，分数差在 0.000002 内。三次 CLI 都确认原注册档文件指纹保持一致。[Meta SAM3](https://github.com/facebookresearch/sam3) · [实际后端 HF SAM3](https://huggingface.co/docs/transformers/model_doc/sam3)

两种方法均用项目已有的 facebook/dinov2-small，末层 384 维 CLS、L2 归一化、余弦排序。透明底合成到处理器均值色，方形补边后送官方预处理器。对齐方法采用旧档相同代码，将 alpha ≥ 128 的前景坐标经 PCA 求长轴，参考和候选分别转平，裁去透明边，再比较候选 0°／180°。两方任一的特征值比低于 1.25 时加入 90°／270°，取最大相似度。这是本项目的二维图像处理选择。局部 patch 只在旧档借鉴 FoundPose 的局部描述子；本轮没有训练或验证融合。本轮未使用尺寸、运动或位置打分、已占用候选屏蔽、NMS、帧间投票或 Live 写回。[DINOv2 官方实现](https://github.com/facebookresearch/dinov2) · [FoundPose 原文](https://www.ecva.net/papers/eccv_2024/papers_ECCV/html/3742_ECCV_2024_paper.php) · [模型和预处理](model.json)

开发集将旧 A1 四个转身后时点合计权重设为 1，旧 A8 在 3001 秒的五个静态实例合计权重也为 1，另含两次删掉正确候选的负例。每臂搜索 8×10 个最低分与分差组合，先要求开发集零误接受，再最大化加权正确接受数，并依次以较高最低分、较高分差打破平局。两臂均选出 **最高分 ≥ 0.900 且前二差 ≥ 0.075**，开发加权正确数仅 1.0，来自静态 A8；A1 转身均转人工。双臂一致门要求两臂都过门且首选相同。三个规则均在查看验证分数前冻结。这里的“自动接受”是离线规则对单个 Missing ID 的判定，未测试多 ID 写回冲突、Live 的原门槛或误追踪频率。[开发明细和门槛](policy_locked.json)

## 每个事件的身份和覆盖

下表每格依次为“首选候选 / 正确候选名次 / 最高余弦 / 前二分差”。同一帧的编号只对该帧有效。末栏为三个判决，因本轮每行恰好一致而合并。

"""+tbl(lambda n,m:n.endswith('_primary') and m=='natural')+"""

原始与对齐 CLS 的首选都对了 3/5；若强行取第一，会错收 B6.1 和 A8.5。B6.1 两臂首选都是左上两块相邻棋模的合并掩膜 #10，正确的右侧裁图 #7 只排第四／第六。A8.5 两臂都把远处另一块小托盘 #20 排在正确的 #19 前。身份门挡住了这两次误接，也把排对第一的 A8.4、B9.1 交给人工。[B6.1 候选](audits/E2_primary.jpg) · [A8.5 候选](audits/E4_primary.jpg)

### 操作中、自然缺席与碎片

"""+tbl(lambda n,m:(n.endswith('_during') or n.endswith('_offboard') or n.endswith('_later')) and m=='natural')+"""

五次操作中的预定时点，三个规则都是正确接受 0、误接受 0、转人工 5。其中四次有可归属的主体候选，一次 B9.1 仅有碎片。即使把 #10／#33 算作可见目标，首选仍是另一块同款 B9.2，实际决策仍转人工。出画 E1 是另一个独立事件，三个规则均转人工，一次真实完整缺席上观察到零误接。E3 的附加时点 3628 秒，对齐将 A8.4 的第五名提到第一；最高分仍未过冻结门。这次改善没有增加事件级自动找回。[碎片与误排](audits/E7_during.jpg) · [出画后首选](audits/E1_offboard.jpg)

### 人工删除正确候选

在五个主要时点，分别删去已核对的正确主体候选，再用原始分数重排剩余池。此干预每事件一次，未增加新的自然缺席事件。

"""+tbl(lambda n,m:m=='removed')+"""

三条规则在五次删除中均为正确接受 0、误接受 0、转人工 5。E7 删除后两臂首选都落到真正的同登记类型干扰 B9.2。少数负例全被拒绝，不能据此估算无人值守误接风险。[每一判决](decisions.csv) · [名次、同款干扰、最高分和分差](rows.csv) · [全部原始分数](scores.json)

## 成本、复现与适用范围

对每帧的完整候选池，在模型已热、单参考已编码后，由输入裁图到得到全部分数作 GPU 同步计时。两臂交替先后顺序，各重复三次，每帧取中位，再跨 12 帧取中位。真实 SAM3 搜索只做一次，两个排序臂共享其结果。下表最后一列按帧加总解码／透视校正、实测 SAM3、热重排后再取中位，是分段估算。它排除了候选裁切、模型冷启动、参考编码、磁盘导出和交互队列，不能当作 Live 墙钟时延。两臂一致成本为串行求和估算。

| 方法 | 候选重排中位 | 解码／校正、SAM3 与重排合计中位 |
|---|---:|---:|
| 原始 CLS | 314 ms | 2.469 s |
| 主轴对齐 CLS | 748 ms | 2.899 s |
| 双臂一致 | 1067 ms | 3.224 s |

SAM3 搜索单项中位 2.106 秒。对齐重排约为原始的 2.39 倍，独立事件上没有增加正确接受。也没有跨比赛验证集支持继续选择融合权重或放松门槛。建议本次只归档，保留现有业务策略。对齐值得在新的转角事件上继续按独立动作验证，本轮不足以标定阈值或主张普遍准确率。[原始计时](timings.json) · [按帧汇总](latency.json)

源码快照 HEAD 055d1ec86aadd2dc4aa0e821deff110086096aec，对当时工作树使用的 97 个 Python 文件单独记 SHA-256。视频 Ja5-2RIOBXU_full.mp4 SHA-256 为 96729a55fd84aea359d9c45e0c5ea4c87bb6b196794b5491789b196329471dd0。原视频保存在项目 inputs，归档包括 12 张源帧与校正帧、746 张完整掩膜与 RGBA、三份原始 CLI 输出和参考输入、全部方法分数、开发门、标注和源码。[原始数据压缩包](inputs.zip) · [冻结源码](source_snapshot.zip) · [代码指纹](snapshot.json)

无需 GPU 即可核验归档完整性、原始打分与 34 条单臂判决。在本目录运行 `python scripts/verify.py`。重新跑模型需现有 sam3-demo 环境和缓存：将 BENCH_REPO 指向项目根，BENCH_TMP 指向全新的临时目录。复制 scripts 中的 Python 到临时目录；从 source_snapshot.zip 解出 components 与 tools 到临时目录的 snapshot 子目录，复制 snapshot.json。不用重新生成冻结快照。运行 calibrate.py、collect.py、negative.py，按本档的 gt_locked.json 复制真值到临时目录，再运行 evaluate.py。查看核对图可用 blind.py、sequence.py 和 extra.py。取证先后、派生结果与主要决策均可逐项复核。整场自然跟丢、实际 EdgeTAM 状态、原生桌面、跨比赛泛化和自然找回率均未验证。
"""
(stage/'REPORT.md').write_text(report,encoding='utf-8')
print('report',len(report),'decisions',len(decisions))
