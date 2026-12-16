# CoAgentOS

基于 [AIOS](https://github.com/agiresearch/AIOS) 的**端侧多智能体协作系统**：AIOS 内核统一调度 LLM / 记忆 / 存储 / 工具，Cerebrum SDK 负责编写智能体，Rust 探针 `sysprobe` 负责采集主机证据，协作层把一次运维诊断拆成 DAG 并行执行。

当前主线任务是 **SysDoctor**：Linux 主机智能巡检与故障诊断。用户一句话描述症状（如"网站从昨晚开始很慢，偶尔 502"），系统自动拆解为资源 / 存储 / 网络 / 日志四个并行子任务，采集证据、跨领域定位根因、审查修复命令的风险等级，最后产出 `report.md` + 可回放的 `trace.jsonl`。设计方案见 [docs/SysDoctor.md](docs/SysDoctor.md)。

## 仓库结构

```
AIOS/                         AIOS 内核（Python，FastAPI 服务，默认 :8000）
  aios/                        内核模块：syscall / scheduler / memory / storage / tool / hooks
  runtime/launch.py            内核 HTTP 入口；runtime/launch_kernel.sh 为启动脚本
  aios-rs/                     AIOS 官方 Rust 重写骨架（Apache-2.0，实验性质）
  tests/                       内核模块测试
Cerebrum/                     AIOS SDK（Python，workspace 成员 aios-agent-sdk）
  cerebrum/                    智能体开发接口：llm / memory / storage / tool / manager
  aios/                        SDK 侧配置加载
  benchmarks/                  GAIA / HumanEval / OSWorld 评测脚本
  tests/                       SDK 测试
sysprobe-rs/                  Rust 只读系统探针（本仓库主线产出，7 个子命令）
config/aios.config.yaml       内核配置模板，占位符由环境变量渲染
docs/                         设计文档：SysDoctor 方案、sysprobe 接口契约、技术方案讨论纪要
.ide/Dockerfile               开发环境镜像（Python 3.11 + Rust 工具链 + 依赖约束）
.ide/constraints.txt          依赖版本约束（压住 numpy 1.24 / pyarrow 16 这条链）
.cnb.yml                      CNB 云原生开发环境与阶段脚本
pyproject.toml / uv.lock      uv workspace，锁定全部 Python 依赖
DEV_NOTES.md / notes.md       环境踩坑记录与 AIOS 部署模式笔记
```

## 环境要求

- Python 3.10 或 3.11（内核与 SDK 都限制 `<3.12`）
- [uv](https://github.com/astral-sh/uv)（依赖用 uv sync 还原，原版 `requirements.txt` 有版本冲突）
- Rust ≥ 1.85（`sysprobe-rs` 使用 edition 2024），需要 `rustfmt` / `clippy`
- 一个 OpenAI 兼容的模型端点（云端 API 或本地 vLLM / Ollama）

## 安装

```bash
git clone https://cnb.cool/baiye-2941/CoAgentOS.git
cd CoAgentOS

# 依赖：AIOS 内核 + Cerebrum SDK（本地 editable），版本由 uv.lock 锁定
uv sync

# Cerebrum 加载 agent 时会硬编码调用 `python -m pip`，uv 虚拟环境默认没有 pip
uv pip install pip

# Rust 探针
cd sysprobe-rs && cargo build --release --locked
```

说明：`AIOS/` 不是 uv workspace 成员，靠 `PYTHONPATH` 导入（上游无 `setup.py`）；`Cerebrum/` 通过 `aios-agent-sdk = { workspace = true }` 以 editable 方式安装，改代码即时生效。

## 配置

内核不读环境变量里的密钥，统一从 `aios/config/config.yaml` 读取，仓库只提供模板 [config/aios.config.yaml](config/aios.config.yaml)：

```bash
export LLM_MODEL=Qwen/Qwen3-8B
export LLM_BASE_URL=https://api.siliconflow.cn/v1
export LLM_API_KEY=sk-...

envsubst '${LLM_MODEL} ${LLM_BASE_URL} ${LLM_API_KEY}' \
  < config/aios.config.yaml > AIOS/aios/config/config.yaml
```

模板里已经带好的默认值：调度器 `sequential` 路由、内置记忆后端 `in-house`（`auto_extract` / `auto_inject` 默认关闭，开了会让每轮对话多一次模型调用）、存储 `use_vector_db: true`、`server` 监听 `localhost:8000`。

本地密钥放 `.env.local`（已 gitignore），CNB 容器里由 `.cnb.yml` 的 bootstrap 阶段负责渲染到镜像内路径。

## 使用

### 1. 启动 AIOS 内核

```bash
cd AIOS && PYTHONPATH=. python -m runtime.launch
# 等价于 ./runtime/launch_kernel.sh；默认 http://localhost:8000
```

主要端点：`/query`（llm / tool / storage / memory 四类 syscall）、`/agents/submit`、`/agents/{execution_id}/status`、`/agents/ps`、`/core/llms/list`、`/core/refresh`、`/status`。

在 CNB 开发容器里，内核源码放在 `/opt/AIOS`（镜像已设 `PYTHONPATH=/opt/AIOS`），配置由 `.cnb.yml` 渲染到 `/opt/AIOS/aios/config/config.yaml`，直接 `python -m runtime.launch` 即可。

### 2. 运行智能体

智能体包结构：`<author>/<agent>/` 下放 `entry.py`（类需实现 `run(self, task_input)`）、`config.json`、`meta_requirements.txt`。

```bash
# 本地目录
run-agent --mode local \
  --agent_path Cerebrum/cerebrum/example/agents/test_agent \
  --task "What is the capital of United States?"

# AgentHub 上的智能体
run-agent --mode remote --agent_author example --agent_name test_agent \
  --agent_version 0.0.4 --task "..." --agenthub_url https://app.aios.foundation
```

SDK 侧用 `CEREBRUM_KERNEL_URL` 指向内核（默认 `http://localhost:8000`），其余命令：`list-available-llms`、`list-local-agents`、`download-agent`、`upload-agent`、`list-toolhub-tools`、`run-computer-use-agent`。

### 3. 采集主机证据（sysprobe）

```bash
cd sysprobe-rs
cargo build --release --locked
./target/release/sysprobe brief                      # 主机概况，约 200 token
./target/release/sysprobe resource --target=proc:4242
./target/release/sysprobe disk --target=dir:/var
./target/release/sysprobe net --target=port:8080
./target/release/sysprobe log --since=2h
./target/release/sysprobe guard --cmd "rm -rf /"      # 命令风险分级
./target/release/sysprobe record --dir fixtures/scenario-s8
```

约定：stdout 只输出一个 JSON 对象（成功退出码 0），失败原因写 stderr 且 stdout 为空；参数一律 `--key=value`，Python 侧按参数列表调用、不经 shell。阈值全部写在 Rust 里，模型不参与判断。字段与阈值定义见 [docs/INTERFACE.md](docs/INTERFACE.md)（接口契约 v0，字段已冻结）。

### 4. 测试

```bash
pytest Cerebrum/tests -q          # SDK 测试
pytest AIOS/tests -q              # 内核测试（部分需要真实模型端点）
cd sysprobe-rs && cargo test      # 探针单测
cd sysprobe-rs && cargo clippy --all-targets
```

## 核心能力

**内核（AIOS）**：把 LLM 当作稀缺资源统一调度。LLM / 工具 / 存储 / 记忆四类 syscall 分别入队，FIFO 与 RR 两种调度器（RR 带上下文管理与批量 syscall），LLM 适配器用线程池并发打到后端；记忆支持 `in-house` / `mem0` / `zep` 三种后端与跨智能体共享（`sharing_policy: shared|private` + write barrier）；存储带向量库；工具层接入 MCP。多智能体并发提交由 `ThreadPoolExecutor` 承担。

**SDK（Cerebrum）**：智能体的开发、调试、分发接口。只通过 HTTP + JSON 访问内核，所以任何实现了这些端点的服务都能充当内核。内置 `react` 等示例智能体与本地工具注册表，带 AgentHub / ToolHub 的下载与上传命令，benchmarks 覆盖 GAIA、HumanEval、OSWorld。

**探针（sysprobe）**：纯 Rust、只读、失败不 panic。7 个子命令：`brief`（概况）、`resource`（CPU / 内存 / 进程 / 服务重启）、`disk`（空间与 inode）、`net`（监听端口与连接状态）、`log`（日志模板压缩）、`guard`（命令风险分级）、`record`（录制回放 fixture）、以及四个探针的 `--target` 细节模式。每条证据带 `id`（如 `disk:/var`、`proc:4242`）和 `entities`，供跨领域关联；`anomalies` 由固定阈值判出，模型只做解释。

**协作方案（SysDoctor）**：8 个角色分 5 类——Planner、4 个领域 Analyst（资源 / 存储 / 网络 / 日志）、Diagnoser、Reviewer、Reporter。子任务组成 DAG，同层并行；子任务带能力标签，按智能体声明的能力自动分配；Planner⇄Analyst、Reviewer⇄Diagnoser、Planner⇄Reporter 三组双向交互；Diagnoser 可用 `--target` 追问细节。7B/8B 小模型的短板上用工程手段兜住：Rust 先压缩数据、提示词控制在 400 字内、JSON 模式 + pydantic 校验重试、证据 ID 必须存在于本次采集结果。**默认只读**，修复命令只出建议不执行。

## 文档

- [docs/SysDoctor.md](docs/SysDoctor.md)：SysDoctor 完整设计方案（架构、智能体设计、DAG 调度、评测、已知坑）
- [docs/INTERFACE.md](docs/INTERFACE.md)：sysprobe 与 Python 智能体之间的接口契约 v0
- [docs/技术方案讨论纪要-2026-10-27.md](docs/技术方案讨论纪要-2026-10-27.md)：方案选型过程与结论（架构、语言组合、内核可替代性）
- [AIOS/README.md](AIOS/README.md)、[Cerebrum/README.md](Cerebrum/README.md)：上游内核与 SDK 文档
- [DEV_NOTES.md](DEV_NOTES.md)、[notes.md](notes.md)：环境记录与 AIOS 部署模式

## 许可证

本仓库采用 [MIT License](LICENSE)。子目录中的上游项目保留各自许可：`AIOS/` 与 `Cerebrum/` 来自 agiresearch（SDK 在 PyPI 上以 MIT 发布），`AIOS/aios-rs` 为 Apache-2.0。
