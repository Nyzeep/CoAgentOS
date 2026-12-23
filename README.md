# CoAgentOS / SysDoctor

基于 **Linux + AIOS + 端侧 Qwen3.5-9B（INT4）** 的多智能体协作诊断系统。SysDoctor 把一次 Linux 组合故障巡检拆成资源、磁盘、网络、日志 4 个可并行子任务，由 Planner 自动分派给领域 Analyst，再由 Diagnoser、Reviewer、Reporter 完成跨域根因诊断、命令安全审查和可追溯报告。

> 演示视频（百度网盘）：**待上传后填写分享链接**

## CoAgentOS Studio（极简三栏多智能体对话与 Diff 工作台）

项目提供零 Node.js 依赖的图形化工作台 **CoAgentOS Studio**（FastAPI + SSE 实时事件流，Codex Cloud 三栏布局）：

- **左栏（任务与会话）**：多轮诊断会话持久化（`.coagent/sessions/`）、一键新建任务、`模型与设置`弹窗入口与明暗主题切换；
- **中栏（多轮协作对话画布）**：浮动输入器、可折叠「思考与执行」时间线（`<think>` 推理链、探针调用、安全守卫风险标签与 JSON 契约）、可点击证据芯片、内联 A/B 性能对比胶囊与建议补丁卡片；
- **右栏（上下文抽屉）**：
  - `变更 Diff`：统一 Diff 行号视图与只读仓库文件预览，所有补丁显式标注为建议补丁，仅允许安全写入 `.coagent/sandbox/` 沙盒目录，不修改宿主机系统配置；
  - `轨迹与性能`：8 角色 DAG 协作拓扑、同轴串/并行甘特时间线、20% 提速红线进度条、Amdahl 4× 上限与 Single-Agent 对照表；
  - `报告与审计`：Markdown 诊断报告、赛题审计与黑板 JSON；
- **模型与设置弹窗**：预置 `Qwen3.5-9B W4A16`（推荐）、`Qwen3.5-9B AWQ`、`Qwen3.5-9B BF16`、`Qwen3.5-4B` 与 `Qwen3-8B GPTQ-Int4` 回退方案，支持 **ModelScope 魔搭 / HF-Mirror / Hugging Face** 一键断点续传下载、vLLM 启动命令生成、AIOS `config.yaml` 一键渲染与环境诊断。

所有虚拟环境、缓存与模型权重默认收敛在工作区 `.coagent/` 目录，避免污染系统盘（C 盘）。

```bash
# Windows（无 GPU 调试 / 离线演示）
powershell -ExecutionPolicy Bypass -File scripts/launch_studio.ps1

# Linux（轻量控制台）
bash scripts/launch_studio.sh

# Linux GPU 服务器一键全栈（依赖 → 模型下载 → AIOS 配置 → vLLM → AIOS 内核 → Studio）
MODEL_ID=qwen3.5-9b-w4a16 MODEL_SOURCE=modelscope bash scripts/launch_gpu_stack.sh

# 单独执行一键环境检查 / 模型下载（支持 --dry-run 预检）
python scripts/check_env.py
python scripts/download_model.py qwen3.5-9b-w4a16 --source modelscope
```

启动后访问 `http://127.0.0.1:7860`。回放演示模式会在界面显式标注「模拟推理 · 非真实 GPU 性能」，不会与真机基准混淆。

## 环境要求

- Python 3.10 或 3.11；AIOS/Cerebrum 目前都不支持 3.12；
- [uv](https://github.com/astral-sh/uv)，依赖版本由 `uv.lock` 固定；
- Rust ≥ 1.85（`sysprobe-rs` 使用 edition 2024），需要 `rustfmt`/`clippy`；
- Linux 主机环境；故障注入和 loop 挂载演示还需要无交互 sudo；
- GPU、CUDA 和 vLLM 只在跑真实模型 benchmark 时需要，离线回放和单元测试不需要。

## 安装

```bash
git clone https://cnb.cool/baiye-2941/CoAgentOS.git
cd CoAgentOS

# Python 依赖：Cerebrum/sysdoctor/hive 以 workspace 方式 editable 安装
uv sync

# Cerebrum 加载 agent 时会调用 python -m pip；uv venv 默认没有 pip
uv pip install pip

# Rust 探针
cd sysprobe-rs && cargo build --release --locked && cd ..
```

`AIOS/` 不是 uv workspace 成员，运行时靠 `PYTHONPATH`/`cd AIOS` 导入；`Cerebrum/`、`sysdoctor/`、`hive/` 是 workspace 成员，本地修改会即时生效。

## 模型与内核配置

当前默认选用阿里 **Qwen3.5-9B**（Qwen3.5 小模型系列旗舰，9B dense，Apache-2.0），选型依据与实测/文献调研见 `docs/OPTIMIZATION-2026-12.md`。T4 16GB 使用 W4A16/AWQ INT4 量化部署（`sysdoctor/profiles/serve_qwen35_vllm.sh`，vLLM ≥ 0.17，建议 0.35.0）；若显存/内核受限，可切 Qwen3.5-4B，或回退到已验证的 Qwen3-8B 脚本 `sysdoctor/profiles/serve_qwen3_vllm.sh`。

仓库提供模板 `config/aios.config.yaml`，密钥不入库。可以这样渲染到 AIOS 实际配置：

```bash
export LLM_MODEL=qwen3.5-9b
export LLM_BASE_URL=http://127.0.0.1:8091/v1
export LLM_API_KEY=sk-placeholder

envsubst '${LLM_MODEL} ${LLM_BASE_URL} ${LLM_API_KEY}' \
  < config/aios.config.yaml > AIOS/aios/config/config.yaml
```

比赛演示使用本地 OpenAI-compatible vLLM 端点；换成云端兼容端点时只需要改 `LLM_BASE_URL` 和 `LLM_API_KEY`。本地密钥建议放在 `.env.local`（已在 `.gitignore` 中），不要写进 `AIOS/aios/config/config.yaml` 后提交。

常用探针命令：

```bash
sysprobe-rs/target/release/sysprobe brief
sysprobe-rs/target/release/sysprobe resource
sysprobe-rs/target/release/sysprobe disk
sysprobe-rs/target/release/sysprobe net
sysprobe-rs/target/release/sysprobe log --since=10m
sysprobe-rs/target/release/sysprobe guard --cmd 'rm -rf /'
sysprobe-rs/target/release/sysprobe record --dir runs/live-fixture
```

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

1. 启动统一模型服务（Qwen3.5-9B W4A16/AWQ INT4；Tesla T4 参数与回退说明见脚本注释）：

```bash
QWEN35_MODEL_PATH=/path/to/Qwen3.5-9B-W4A16 \
VLLM_BIN=/path/to/vllm \
bash sysdoctor/profiles/serve_qwen35_vllm.sh

# 若 T4(SM75) 上 GDN 内核不可用，可回退已验证的 Qwen3-8B：
# QWEN3_MODEL_PATH=/path/to/Qwen3-8B-GPTQ-Int4 bash sysdoctor/profiles/serve_qwen3_vllm.sh
# 回退时请把 LLM_MODEL 同步改回 qwen3-8b 并重渲染 AIOS 配置，且注意旧脚本
# 的 TRITON_ATTN_VLLM_V1 / 自定义模板对应旧版 vLLM（归档为 v0.10.x）。
```

> 云端兼容端点（如 `.cnb.yml` 默认的 SiliconFlow）如果尚未提供 Qwen3.5 的
> 关闭思考参数，需在提供方侧选择非思考模式；`llm.py` 会剥离 `<think>` 块，
> 但思考 token 仍会消耗延迟。本地部署通过 `serve_qwen35_vllm.sh` 的
> `--default-chat-template-kwargs '{"enable_thinking": false}'` 关闭。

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

已归档测量与性能分析见（以下归档结果在模型切换前使用 Qwen3-8B-GPTQ-Int4 测得；切换 Qwen3.5-9B 后应在目标 GPU 上重跑 benchmark 更新数据）：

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
| `config/` | AIOS 配置模板，模型地址和密钥由环境变量渲染 |
| `docs/` | 设计文档、接口契约、提交材料 |
| `doc/` | 开发过程交接与协作约定 |
| `runs/` | 已归档测试证据与 benchmark 输出 |
| `DEV_NOTES.md`、`notes.md` | 环境踩坑和 AIOS 部署模式记录 |

## 提交材料导航

- 当前实现说明：`docs/IMPLEMENTATION.md`
- 早期方案推演与扩展设想：`docs/SysDoctor.md`
- 系统验证报告：`docs/SUBMISSION.md`
- 演示视频脚本：`docs/DEMO_SCRIPT.md`
- AI 工具使用说明：`docs/AI-USAGE.md`
- 第三方代码与开源合规说明：`docs/THIRD_PARTY_NOTICES.md`
- Rust/Python 接口契约：`docs/INTERFACE.md`

## 许可证与第三方说明

根项目采用 [MIT License](LICENSE)。本项目包含 AIOS 与 Cerebrum 的上游代码及局部修改；两者在 PyPI 官方包元数据中均声明 MIT，许可证文本归档在 `docs/licenses/AGI-RESEARCH-MIT.txt`。详细来源、修改范围和仍需注意的合规事项见 `docs/THIRD_PARTY_NOTICES.md`。
