# CoAgentOS / SysDoctor

基于 **Linux + AIOS + 端侧 Qwen3-8B** 的多智能体协作诊断系统。SysDoctor 把一次 Linux 组合故障巡检拆成资源、磁盘、网络、日志 4 个可并行子任务，由 Planner 自动分派给领域 Analyst，再由 Diagnoser、Reviewer、Reporter 完成跨域根因诊断、命令安全审查和可追溯报告。

> 演示视频（百度网盘）：**待上传后填写分享链接**

## 快速验收（无 GPU）

```bash
uv sync
uv run python -m pytest sysdoctor/tests hive/tests -q
uv run python sysdoctor/eval/run_offline_demo.py --out runs/offline-demo
```

离线演示使用回放探针和固定假模型，只证明协作链路、依赖调度、双向交互和检查脚本正确；**不能作为真实模型性能数据**。

## 真实故障注入与录制（Linux）

```bash
cd sysprobe-rs && cargo build --release --locked && cd ..

# 启动组合故障：CPU 忙循环 + CLOSE_WAIT + 满盘 loop 挂载 + 高频错误日志
python3 sysdoctor/scenarios/composed_fault.py start
python3 sysdoctor/scenarios/composed_fault.py status

# 复用 sysprobe record 录制真实证据；之后可重复回放
python3 sysdoctor/scenarios/composed_fault.py record \
  --out runs/live-fixture --since 5m

# 演示结束后必须清理
python3 sysdoctor/scenarios/composed_fault.py stop
```

`start` 需要无交互 sudo（只用于 loop mount/umount）。故障注入不写系统盘、不杀系统进程，所有资源都在 `/tmp/sysdoctor-composed-fault` 下。

## 真实模型串/并行测量

1. 启动统一模型服务（Tesla T4 已验证参数见脚本）：

```bash
QWEN3_MODEL_PATH=/path/to/Qwen3-8B-GPTQ-Int4 \
VLLM_BIN=/path/to/vllm \
bash sysdoctor/profiles/serve_qwen3_vllm.sh
```

2. 启动 AIOS 内核：

```bash
cd AIOS
uv run python runtime/launch.py
```

3. 在另一个终端运行正式测量。实时探针模式最能代表现场使用情况；`--log-since` 把日志窗口写进证据口径，故障进程号从注入元数据里读取：

```bash
PID=$(python3 -c 'import json; print(json.load(open("/tmp/sysdoctor-composed-fault/meta.json"))["pid"])')
uv run python sysdoctor/eval/benchmark_parallel.py \
  '服务从昨晚开始很慢，偶尔 502，帮我查一下' \
  --repeat 3 \
  --out-dir runs/sysdoctor-live-direct \
  --log-since 5m \
  --expect proc:$PID \
  --expect disk:/tmp/sysdoctor-composed-fault/mnt \
  --expect port:18080 \
  --expect log:t1
```

固定回放模式则保证串行和并行看到完全相同输入，适合作为严格控制变量对照：

```bash
uv run python sysdoctor/eval/benchmark_parallel.py \
  '服务从昨晚开始很慢，偶尔 502，帮我查一下' \
  --repeat 3 \
  --out-dir runs/sysdoctor-live-bench \
  --replay runs/live-fixture \
  --expect proc:9005 \
  --expect disk:/tmp/sysdoctor-composed-fault/mnt \
  --expect port:18080 \
  --expect log:t1
```

## 多场景正确性矩阵

已有回放时直接运行：

```bash
uv run python sysdoctor/eval/run_scenario_matrix.py --out-dir runs/scenario-matrix
```

需要重新录制四类隔离场景时运行（需要无交互 sudo，约 2 分钟）：

```bash
uv run python sysdoctor/scenarios/record_fault_matrix.py --out runs/scenario-fixtures
```

矩阵覆盖组合故障、CPU+日志、磁盘+日志、网络+日志和健康负对照；每个场景都会保存报告、黑板、trace、Mermaid 时间线和离线 SVG。

已归档测量与性能分析见：

- `runs/sysdoctor-live-direct/benchmark.md`：**实时探针正式证据**，串行平均 2.38s、并行平均 1.16s，加速比 2.05x、总时间减少 51.3%，正确率 6/6；
- `runs/sysdoctor-live-direct/serial-vs-parallel.svg`：实时 trace 生成的串/并行时间线对比图；
- `runs/sysdoctor-live-bench/benchmark.md`：固定回放严格对照，串行平均 1.12s、并行平均 0.53s，加速比 2.09x、总时间减少 52.2%，正确率 6/6；
- `runs/live-fixture/`：上述 benchmark 使用的真实故障回放输入；
- `runs/offline-demo/`：无 GPU 离线协作链路演示归档；
- `runs/scenario-matrix/matrix.md`：多场景正确性矩阵，5/5 场景正确，包含健康负对照；
- `runs/scenario-fixtures/`：矩阵使用的真实注入回放输入；
- `runs/sysdoctor-live-single/single-vs-multi.md`：同一真实故障回放下的 single-agent 双基线对照；
- `runs/sysdoctor-final/performance.md`：分阶段性能拆解与优化依据（历史优化记录）。

## 仓库结构

| 目录 | 作用 |
|---|---|
| `sysdoctor/` | 8 类协作智能体、DAG/Bus、评测、故障注入、证据 |
| `sysprobe-rs/` | Rust 只读探针、日志压缩、命令守卫、证据录制 |
| `AIOS/` | 上游 AIOS 内核及少量阻塞修复/调度优化 |
| `Cerebrum/` | 上游 AIOS Agent SDK 及少量阻塞修复 |
| `hive/` | 额外的模型网关/调度/压测研究，不是 SysDoctor MVP 必需路径 |
| `docs/` | 设计文档、接口契约、提交材料 |
| `doc/` | 开发过程交接与协作约定 |
| `runs/` | 已归档测试证据与 benchmark 输出 |

## 提交材料导航

- 当前实现说明：`docs/IMPLEMENTATION.md`
- 早期方案推演与扩展设想：`docs/SysDoctor.md`
- 系统验证报告：`docs/SUBMISSION.md`
- 演示视频脚本：`docs/DEMO_SCRIPT.md`
- AI 工具使用说明：`docs/AI-USAGE.md`
- 第三方代码与开源合规说明：`docs/THIRD_PARTY_NOTICES.md`
- Rust/Python 接口契约：`docs/INTERFACE.md`

## 许可证与第三方说明

本项目包含 AIOS 与 Cerebrum 的上游代码及局部修改；详细来源、修改范围和许可证风险见 `docs/THIRD_PARTY_NOTICES.md`。根目录最终开源许可证仍需参赛队确认后添加 `LICENSE` 文件，不能把上游许可证状态误认为本项目许可证。
