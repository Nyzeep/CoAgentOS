# SysDoctor 比赛提交说明

> 赛题：智能体操作系统中的多智能体协作技术  
> 环境：Linux + AIOS + 端侧 Qwen3-8B-GPTQ-Int4  
> 项目：SysDoctor —— Linux 组合故障智能巡检与诊断

## 1. 项目概述

SysDoctor 把“服务从昨晚开始很慢，偶尔 502”这类开放式 Linux 故障问题拆成资源、磁盘、网络、日志 4 个可并行巡检子任务。Planner 按 capability 自动分派给 4 个领域 Analyst；Diagnoser 汇总跨域证据并形成根因；Reviewer 审查建议命令风险；Reporter 生成带证据引用的报告。

系统不是只调用一个聊天模型：Rust `sysprobe` 负责只读采集、日志模板压缩、异常细节和证据录制/回放；Python 智能体通过 AIOS/Cerebrum 统一调用本地 Qwen3-8B；DAG/Bus 负责依赖调度、并行执行、双向消息、黑板结果和 trace 审计。

## 2. 赛题要求对照

| 赛题要求 | 实现 | 可复查证据 |
|---|---|---|
| 不少于 4 种可协作智能体 | 8 类：Planner、Resource/Storage/Network/Log Analyst、Diagnoser、Reviewer、Reporter | `runs/sysdoctor-live-bench/parallel1.jsonl`；`runs/offline-demo/trace.md` |
| 不少于 4 个可并行子任务 | `t_resource`、`t_disk`、`t_network`、`t_log` 同一波次执行 | benchmark 中 parallel 峰值并发均为 4 |
| 根据子任务特性自动分配 | Planner 生成 capability，DAG/Bus 记录 assign 事件并路由到对应 Analyst | trace 中 `assign` 事件 |
| 不少于 3 对不同类型智能体双向交互 | 离线检查显示 8 对：Planner↔4 类 Analyst、Diagnoser↔Planner、Diagnoser↔Reviewer、Planner↔Reviewer、Planner↔Reporter | `runs/offline-demo/trace.md` |
| 满足先后顺序和依赖约束 | Analyst 并行波次结束后才运行 Diagnoser；Reviewer/Reporter 依赖诊断结果 | `sysdoctor/sysdoctor_core/dag.py`；`check_requirements.py` |
| 并发总时间减少不少于 20% | 正式真实故障回放：1.14s → 0.54s，减少 52.5% | `runs/sysdoctor-live-bench/benchmark.md` |
| 多智能体协作正确完成任务 | 6/6 轮正确；关键证据覆盖率 100% | `runs/sysdoctor-live-bench/benchmark.json` 及各轮 board/result |

## 3. 正式性能与正确性结果

测试输入固定为 `runs/live-fixture/`，避免串行和并行采到不同系统状态。故障来自真实注入：CPU 忙循环、CLOSE_WAIT 连接积压、loop 挂载写满、持续错误日志。每轮要求覆盖：

- `proc:9005`：高 CPU 故障进程；
- `disk:/tmp/sysdoctor-composed-fault/mnt`：写满 loop 挂载；
- `port:18080`：故障服务端口 CLOSE_WAIT；
- `log:t1`：包含 pid/port/path/run_id 的错误日志模板。

| 指标 | multi-agent 串行 | multi-agent 并行 |
|---|---:|---:|
| 平均总时间 | 1.14s | 0.54s |
| 峰值并发 | 1 | 4 |
| 正确轮次 | 3/3 | 3/3 |

- 加速比：**2.11x**；
- 总时间减少：**52.5%**；
- 赛题门槛：不少于 20%；
- 正确率：**6/6 = 100%**。

复现命令见根目录 `README.md`。输出目录中的 `serial*.jsonl` / `parallel*.jsonl` 可用于复查任务开始结束时间、双向交互和依赖顺序。

## 4. 正确性验证方法

`benchmark_parallel.py` 每轮都会运行 `verify_correctness.py`，不是只看是否生成了报告。检查包括：

1. 端到端 job 状态必须为 ok；这里的 ok 要求 Diagnoser、Reviewer、Reporter 关键链都成功，Reporter 的兜底模板不能把诊断失败伪装成成功；
2. 至少形成一个根因；
3. 根因必须引用真实存在的上游 finding；
4. finding 的证据 id 必须来自 sysprobe `evidence_map`；
5. 指定关键证据必须被根因覆盖；
6. 建议命令必须回指有效根因；
7. 被命令守卫判定为 deny 的命令不得进入最终建议。

这能防止两类常见造假/幻觉：模型编造不存在的检查结果，以及报告“看起来完整”但没有覆盖真正故障证据。

## 5. 关键技术点

### 5.1 AIOS 作为共享 LLM 资源调度器

所有智能体都通过 AIOS/Cerebrum 调用同一个本地 Qwen3-8B。AIOS 内核统一排队和调度模型请求，符合赛题“智能体操作系统管理大模型资源”的目标。本项目还对 FIFO 调度做了批窗口和异步批执行优化，避免孤立请求空等以及批内请求被串行放大。

### 5.2 capability 路由与 DAG 依赖调度

Planner 不负责手写所有执行细节，而是产生带 capability 的子任务；DAG 根据依赖关系拓扑调度，独立任务并行，依赖任务等待。trace 中的 assign/start/end 事件让“自动分配”和“并行执行”可以被检查脚本验证，而不是只在文档中声明。

### 5.3 Rust 只读探针与证据回放

`sysprobe-rs` 采集进程、磁盘、网络、日志，并输出稳定证据 id。日志先按模板压缩，避免把大量重复日志直接塞给 8B 模型。录制/回放机制保证 benchmark 输入固定，也使评委可以在无故障环境的机器上复查同一份证据。

### 5.4 防幻觉证据白名单

模型只能选择输入中存在的证据 id；代码会删除悬空证据、悬空根因引用和悬空 action 引用。`title/detail`、摘要和命令模板尽量由确定性代码根据探针字段生成。这样即使模型输出格式或措辞波动，也不会伪造系统状态。

### 5.5 硬实体证据图诊断

当资源、网络、日志证据共享同一个 pid/unit/port 时，Diagnoser 不再让模型重新猜测“它们是否相关”，而是用 Union-Find 把硬实体相等关系确定性构图分组。没有硬关联的开放语义场景仍回退到模型诊断。这个混合设计同时降低幻觉和串行尾部，是本轮性能达到 2.11x 的关键。

## 6. 与相近方案对比

| 方案 | 优势 | 局限 | SysDoctor 的差异 |
|---|---|---|---|
| 单智能体直接诊断 | 调用少、实现简单 | 长上下文噪音干扰明显；缺少独立审查；容易漏关键证据 | SysDoctor 用领域隔离、证据白名单和 Reviewer 降低漏诊/误报 |
| 传统监控告警 | 快、稳定 | 只给指标，不做跨域根因归纳和自然语言报告 | SysDoctor 把指标、日志和跨域实体关联组合成可审计诊断 |
| 上游 AIOS 示例 | 提供智能体操作系统和内核调度 | 本身不是完整 Linux 诊断应用 | SysDoctor 在 AIOS 内实现具体多智能体协作任务与量化证据 |
| OWL 类通用协作框架 | 通用任务能力强 | 与 Linux/AIOS/端侧模型结合弱，部署和证据链复杂 | SysDoctor 聚焦赛题环境，任务、证据、评测都可复现 |

`runs/sysdoctor-final/single-vs-multi.md` 保留了 single-agent 对照。它不是极端优化后的 single-agent 上限，但显示单上下文方案容易被聚合 TCP 噪音吸引并漏掉日志关键证据。

## 7. 演示与复现材料

- 无 GPU 离线演示：`runs/offline-demo/`；
- 真实故障回放输入：`runs/live-fixture/`；
- 真实模型正式 benchmark：`runs/sysdoctor-live-bench/`；
- 设计总文档：`docs/SysDoctor.md`；
- AI 工具使用说明：`docs/AI-USAGE.md`；
- 第三方代码说明：`docs/THIRD_PARTY_NOTICES.md`；
- 演示视频（百度网盘）：**待上传后填写分享链接**。

## 8. 开源与第三方合规

仓库包含 AIOS 与 Cerebrum 的上游代码及少量局部修改，详细来源和修改范围见 `docs/THIRD_PARTY_NOTICES.md`。当前上游许可证信息仍需参赛队人工确认；根项目 `LICENSE` 也尚未最终选择。提交/公开前必须完成这两项，不能静默略过。

## 9. 已知边界

1. 当前正式 benchmark 覆盖一个真实组合故障场景；更多故障类型可继续扩展；
2. Diagnoser 的确定性快路径只处理硬实体明确的场景，开放语义场景仍受 8B 模型能力限制；
3. Hive 目录是额外模型网关/调度研究，不是 SysDoctor 赛题 MVP 的必要运行路径；
4. 演示视频链接和 AI 生成比例统计仍需人工补充，不能由代码自动生成或编造。
