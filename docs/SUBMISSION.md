# SysDoctor 系统验证报告

> 目标运行环境（默认配置已切换，待在目标 GPU 复测）：Linux + AIOS + 端侧 Qwen3.5-9B（W4A16/AWQ INT4）；本文归档的验证与性能数据基于已验证的 Qwen3-8B-GPTQ-Int4，可随时回退。  
> 项目：SysDoctor —— Linux 组合故障智能巡检与诊断

## 1. 系统做什么

SysDoctor 接收一句自然语言故障描述，例如“服务从昨晚开始很慢，偶尔 502”，然后完成一次可审计的 Linux 巡检：Planner 把问题拆成资源、磁盘、网络、日志 4 个巡检方向，并按 capability 分给对应 Analyst；Diagnoser 汇总跨域证据形成根因；Reviewer 检查建议命令的风险；Reporter 生成带证据引用的 Markdown 报告。

系统不是把一个长提示词丢给聊天模型。Rust `sysprobe` 负责只读采集、日志模板压缩、异常细节和证据录制/回放；Python 智能体通过 AIOS/Cerebrum 调用本地 Qwen 模型（默认配置 Qwen3.5-9B，历史验证与回退配置为 Qwen3-8B）；DAG/Bus 负责依赖调度、并行执行、双向消息、黑板结果和 trace 审计。

## 2. 系统能力一览

| 能力 | 实现方式 | 可复查证据 |
|---|---|---|
| 多角色协作 | 8 类角色：Planner、Resource/Storage/Network/Log Analyst、Diagnoser、Reviewer、Reporter | `runs/sysdoctor-live-bench/parallel1.jsonl`；`runs/offline-demo/trace.md` |
| 并行巡检 | `t_resource`、`t_disk`、`t_network`、`t_log` 在同一波次执行 | benchmark 中 parallel 峰值并发均为 4 |
| 按能力分派 | Planner 生成 capability，DAG/Bus 记录 assign 事件并路由到对应 Analyst | trace 中 `assign` 事件 |
| 双向消息 | 一次完整运行中出现 8 组请求-响应关系，包括 Planner↔Analyst、Diagnoser↔Reviewer、Planner↔Reporter | `runs/offline-demo/trace.md` |
| 依赖约束 | Analyst 波次结束后才运行 Diagnoser；Reviewer/Reporter 依赖诊断结果 | `sysdoctor/sysdoctor_core/dag.py`；`check_requirements.py` |
| 并发收益 | 实时探针中端到端时间从 2.38s 降到 1.16s；固定回放中从 1.12s 降到 0.53s | `runs/sysdoctor-live-direct/benchmark.md`；`runs/sysdoctor-live-bench/benchmark.md` |
| 结果可审计 | 6/6 轮通过证据审计，关键证据覆盖率 100% | `runs/sysdoctor-live-bench/benchmark.json` 及各轮 board/result |

## 3. 性能与正确性结果

故障不是写在 fixture 里的假文本，而是先在 Linux 用户态真实注入：CPU 忙循环、CLOSE_WAIT 连接积压、loop 挂载写满、持续错误日志。我们保留两组测量：实时探针模式每次都重新采集，最接近现场使用；固定回放模式把同一份证据喂给串行和并行，用来严格控制输入漂移。

每轮必须覆盖 4 类关键证据：

- `proc:29221`（实时归档）/ `proc:9005`（固定回放）：高 CPU 故障进程；
- `disk:/tmp/sysdoctor-composed-fault/mnt`：写满 loop 挂载；
- `port:18080`：故障服务端口 CLOSE_WAIT；
- `log:t1`：包含 pid/port/path/run_id 的错误日志模板。

| 测量口径 | multi-agent 串行 | multi-agent 并行 | 加速比 | 总时间减少 | 正确轮次 |
|---|---:|---:|---:|---:|---:|
| 实时探针，日志窗口 5m | 2.38s | 1.16s | **2.05x** | **51.3%** | 6/6 |
| 固定证据回放 | 1.12s | 0.53s | **2.09x** | **52.2%** | 6/6 |

两种口径的 parallel 峰值并发都是 4。实时模式证明系统不是只对静态 fixture 有效；固定回放则排除了串/并行输入漂移。输出目录中的 `serial*.jsonl` / `parallel*.jsonl` 可复查任务开始结束时间、双向交互和依赖顺序；复现命令见根目录 `README.md`。

## 4. 正确性如何验证

`benchmark_parallel.py` 每轮都会运行 `verify_correctness.py`，不是只看是否生成了报告。检查包括：

1. 端到端 job 状态必须为 ok；这里的 ok 要求 Diagnoser、Reviewer、Reporter 关键链都成功，Reporter 的兜底模板不能把诊断失败伪装成成功；
2. 至少形成一个根因；
3. 根因必须引用真实存在的上游 finding；
4. finding 的证据 id 必须来自 sysprobe `evidence_map`；
5. 指定关键证据必须被根因覆盖；
6. 建议命令必须回指有效根因；
7. 被命令守卫判定为 deny 的命令不得进入最终建议。

这些检查针对两个实际问题：模型编造不存在的检查结果，以及报告“看起来完整”但没有覆盖真正故障证据。

单一组合故障之外，`runs/scenario-matrix/matrix.md` 还保留了 5 场景矩阵：组合故障、CPU+日志、磁盘+日志、网络+日志和健康负对照，当前 5/5 正确。健康负对照的意义是反向验证：四个领域都没有异常时，系统应成功报告“未发现需要处理的异常”，不能为了像一份诊断报告而编造根因或建议命令。

## 5. 关键设计

### 5.1 AIOS 放在智能体和模型服务之间

所有智能体共享同一个本地 Qwen 模型（默认配置 Qwen3.5-9B，历史验证为 Qwen3-8B）。AIOS 内核统一接管请求排队、调度和超时，避免多个智能体像普通脚本一样各自争抢模型。我们进一步引入自适应合批（4ms 安静窗口 / 最大批大小 / 20ms 上限），并把批请求交给线程池异步执行：同波次 Analyst 仍能合批，孤立请求不再白等完整批窗口，被拆开的批也不会退化成串行；同时修复了异常路径不唤醒等待事件与失败后无限重试的问题。

### 5.2 capability 路由与 DAG 依赖调度

Planner 不手写所有执行细节，而是产生带 capability 的子任务；DAG 根据依赖关系拓扑调度，独立任务并行，依赖任务等待。trace 中的 assign/start/end 事件可以直接复查“谁被分配了什么、何时开始、何时结束”。

### 5.3 Rust 只读探针与证据回放

`sysprobe-rs` 采集进程、磁盘、网络、日志，并输出稳定证据 id。日志先按模板压缩，避免把大量重复日志直接塞给 8B 模型。录制/回放机制让 benchmark 输入固定，复查者在没有故障环境的机器上也能看到同一份证据。

### 5.4 证据白名单约束模型输出

模型只能选择输入中存在的证据 id；代码会删除悬空证据、悬空根因引用和悬空 action 引用。`title/detail`、摘要和命令模板尽量由确定性代码根据探针字段生成。这样即使模型输出格式或措辞波动，也不会伪造系统状态。

### 5.5 硬实体证据图诊断

当资源、网络、日志证据共享同一个 pid/unit/port 时，Diagnoser 不再让模型重新猜测“它们是否相关”，而是用 Union-Find 把硬实体相等关系确定性构图分组。日志错误路径落在异常磁盘挂载内时，也会用路径层级关系加入同一张证据图；完全不相关的路径不会合并。没有硬关联的开放语义场景仍回退到模型诊断。真实环境里的单域噪音不会被删除：存在跨域主根因时，它进入“其他观察”；没有跨域解释时，单域故障仍可作为根因。这个混合设计同时降低幻觉和串行尾部，是当前并行收益能够稳定体现出来的关键。

## 6. 和其他做法的差别

| 做法 | 优势 | 局限 | SysDoctor 的差别 |
|---|---|---|---|
| 单智能体直接诊断 | 调用少、实现简单 | 长上下文噪音干扰明显；缺少独立审查；容易漏关键证据 | SysDoctor 用领域隔离、证据白名单和 Reviewer 降低漏诊/误报 |
| 传统监控告警 | 快、稳定 | 只给指标，不做跨域根因归纳和自然语言报告 | SysDoctor 把指标、日志和跨域实体关联组合成可审计诊断 |
| 上游 AIOS 示例 | 提供智能体操作系统和内核调度 | 本身不是完整 Linux 诊断应用 | SysDoctor 在 AIOS 内实现具体多智能体协作任务与量化证据 |
| OWL 类通用协作框架 | 通用任务能力强 | 与 Linux/AIOS/端侧模型结合弱，部署和证据链复杂 | SysDoctor 聚焦 Linux 端侧诊断，任务、证据、评测都可以在仓库中复现 |

`runs/sysdoctor-live-single/single-vs-multi.md` 保留了同一真实故障回放下的两个 single baseline：完整上下文因 8192 token 上限无法进入模型；即使只看异常 items，三轮也都漏掉 `log:t1`。

## 7. 演示与复现材料

- 无 GPU 离线演示：`runs/offline-demo/`；
- 真实故障回放输入：`runs/live-fixture/`；
- 实时探针正式 benchmark：`runs/sysdoctor-live-direct/`；
- 固定回放严格对照：`runs/sysdoctor-live-bench/`；
- single-agent 双基线对照：`runs/sysdoctor-live-single/`；
- 多场景正确性矩阵：`runs/scenario-matrix/`；
- 多场景真实回放输入：`runs/scenario-fixtures/`；
- 当前实现说明：`docs/IMPLEMENTATION.md`；早期方案推演：`docs/SysDoctor.md`；
- AI 工具使用说明：`docs/AI-USAGE.md`；
- 第三方代码说明：`docs/THIRD_PARTY_NOTICES.md`；
- 演示视频脚本：`docs/DEMO_SCRIPT.md`；
- 演示视频（百度网盘）：**待上传后填写分享链接**。

## 8. 开源与第三方合规

仓库包含 AIOS 与 Cerebrum 的上游代码及少量局部修改，详细来源和修改范围见 `docs/THIRD_PARTY_NOTICES.md`。根项目已采用 MIT；两个上游项目的 PyPI 官方包元数据也声明 MIT，相关 notice 已归档到 `docs/licenses/AGI-RESEARCH-MIT.txt`。公开前仍建议人工复核一次上游页面和依赖许可证扫描结果。

## 9. 已知边界

1. 多场景矩阵已覆盖组合/单域/双域/健康负对照，但仍是注入场景；更复杂真实生产故障需要更多数据验证；
2. Diagnoser 的确定性快路径只处理硬实体明确的场景，开放语义场景仍受 8B 模型能力限制；
3. Hive 目录是额外模型网关/调度研究，不是 SysDoctor 当前演示的必要运行路径；
4. 演示视频链接和 AI 生成比例统计仍需人工补充，不能由代码自动生成或编造。
