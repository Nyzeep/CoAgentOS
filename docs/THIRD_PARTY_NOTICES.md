# 第三方代码与开源合规说明

> 目的：满足大赛章程 §7.1 与技术方案 §3.2“使用第三方库、模块、IP 或借鉴源码必须在设计文档与源码文件头同时明确说明”的要求。  
> **许可证**：根项目源代码采用 **MIT**；项目文档（`docs/`、`README.md`）遵循大赛要求采用 **CC-BY-SA 4.0**。

## 1. vendored 上游项目与子模块许可证现状

| 目录 / 文件 | 上游来源 | 用途 | 许可证现状与风险提示 |
|---|---|---|---|
| `AIOS/` | https://github.com/agiresearch/AIOS | 智能体操作系统内核：`/query`、调度器、记忆/存储/工具管理 | **`AIOS/LICENSE` 文件仅 1 字节**（空/占位）；PyPI 官方包 `aios-core` 元数据声明 MIT 并含 MIT classifier |
| `AIOS/aios-rs/Cargo.toml` | https://github.com/agiresearch/AIOS | 实验性 Rust 重写脚手架（本项目运行时未使用） | **`Cargo.toml` 第 6 行显式声明 `Apache-2.0`**（与 Python 包 MIT 声明不同，再分发时须分别保留 Notice） |
| `Cerebrum/` | https://github.com/agiresearch/Cerebrum | AIOS Agent SDK | **`Cerebrum/LICENSE` 文件同样仅 1 字节**（空/占位）；`Cerebrum/pyproject.toml` 与 PyPI 官方包 `aios-agent-sdk` 元数据均声明 MIT |

我们已将 AGI Research 的 MIT 文本归档至 `docs/licenses/AGI-RESEARCH-MIT.txt` 作为 vendored 代码再分发 Notice。但因上游仓库内两份 `LICENSE` 均仅 1 字节且 `AIOS/aios-rs` 声明 `Apache-2.0`，公开提交前参赛队仍需人工复核一次上游仓库主页与包页面。

## 2. 对上游代码的全部局部修改（13 个文件）

以下为仓库内相对上游 `AIOS/`（10 个文件）与 `Cerebrum/`（3 个文件）的全部局部修改。2026-12 本轮修改的 5 个核心文件（`adapter.py`、`fifo_scheduler.py`、`launch.py`、`manager.py`、`apis.py`）已在文件头补充上游 MIT 归属与修改说明注释；其余历史补丁在公开提交前建议一并复核文件头说明：

| 文件 | 修改原因 |
|---|---|
| `AIOS/runtime/launch.py` | `/query` 保留 `temperature`/`max_new_tokens`/`response_format`/`extra_body`/`stop`/`timeout`/`user_id`；修复 `restart_kernel()` 缺失 `global active_components`；修复 `/core/llms/check` 返回 Python `set` 无法 JSON 序列化；修复 `/query` 中 `backend` vs `provider` `KeyError` *(已含文件头声明)* |
| `AIOS/aios/llm_core/adapter.py` | 修复 OpenAI/vLLM 原生 tool calling 返回值导致 `decode_litellm_tool_calls` 报 `AttributeError`；守卫非工具字符串回复；`copy.deepcopy(tools)`；为 `OpenAI(...)` 添加 `timeout`/`max_retries=0`；转发 `extra_body`/`stop`/`timeout`（对 `HfLocalBackend` 剔除）；修复失败组分派解包 bug 与重复写响应；通过线程局部 `_last_usage` 提取并返回标准化 `usage`（含 `cached_tokens`） *(已含文件头声明)* |
| `AIOS/aios/scheduler/fifo_scheduler.py` | 将上游 1.0s 默认批窗口缩短至 `0.02`s（可由 `AIOS_LLM_BATCH_INTERVAL` 配置）并将批执行移入线程池；在 `__init__` 校验环境变量；修复 `pool is None`/submit 异常挂死；添加 `_finalize_lock` 原子终态化；兼容 0 参旧版 `get_llm_syscall`；`stop()` 时安全排空并失败化队列请求 *(已含文件头声明)* |
| `AIOS/aios/scheduler/rr_scheduler.py` | 修正成功/异常路径中 `event.set()` 先于 `status`/`end_time` 置位的竞态 |
| `AIOS/aios/syscall/syscall.py` | 将 `error`/`failed` 视为终态避免失败后无限重入队，同时保留 `suspend` 重入队语义 |
| `AIOS/aios/hooks/modules/llm.py` | 支持 LLM 请求队列可调超时，为批处理窗口服务 |
| `AIOS/aios/hooks/stores/queue.py` | 队列超时接口配套修改 |
| `AIOS/aios/hooks/types/llm.py` | LLM Hook 类型定义配套修改 |
| `AIOS/aios/tool/manager.py` | 将工具执行移出全局锁并用 `finally` 清理冲突表；将未读取的 `mcp_server.py` `stdout`/`stderr` 重定向至 `DEVNULL`（防 64KB 管道死锁）；修复 `for tool_call` 循环提前 `return`；将多工具/非字符串结果序列化为 JSON 字符串以匹配 Pydantic v2 `ToolResponse.response_message` *(已含文件头声明)* |
| `AIOS/aios/utils/calculator.py` | 删除上游遗留重复错位代码块（修复阻塞性 `IndentationError`） |
| `Cerebrum/cerebrum/llm/apis.py` | `list_available_llms()` 适配字典结构、补充超时并添加 `response.raise_for_status()`；在 `LLMQuery` 增加可选 `extra_body`/`stop`/`timeout`，在 `LLMResponse` 增加可选 `usage` *(已含文件头声明)* |
| `Cerebrum/cerebrum/utils/communication.py` | `post` 读取 `kernel.timeout` 并设置 `requests` 超时，避免内核挂死时客户端无限等待 |
| `Cerebrum/cerebrum/tool/core/meteosource_weather/find_place.py` | 修正 f-string 嵌套引号（修复阻塞性语法错误） |

以上均属于“为接入比赛任务与稳定性修复所做的局部补丁”，不是对 AIOS/Cerebrum 的重写。

## 3. 自研部分

| 目录 | 说明 |
|---|---|
| `sysdoctor/` | 多智能体 Linux 巡检诊断应用、Studio v2 工作台（零 Node 依赖）、DAG/Bus/trace、评测与故障注入 |
| `sysprobe-rs/` | Rust 只读探针、日志脱敏与模板压缩、命令风险守卫（含 `--batch`）、原子录制/回放 |
| `scripts/` | 模型目录与合规标签、带 SHA-256 校验的下载器、环境自检、安全 YAML 渲染、打包与同事自检脚本 |
| `hive/` | 额外研究的模型网关、准入控制、调度与压测工具；**不是** SysDoctor 赛题演示的必需运行路径 |

## 4. 生成第三方依赖许可证清单（提交前必做）

- Python 依赖以根 `pyproject.toml`、`sysdoctor/pyproject.toml` 和 `uv.lock` 为准；
- Rust 依赖以 `sysprobe-rs/Cargo.toml` 与 `Cargo.lock` 为准。

当前文档**不替代**自动扫描清单；提交前请在联网/已安装工具链的环境执行以下指令并归档输出：

```bash
# Python 依赖许可证清单（在隔离虚拟环境中执行）
uv run --with pip-licenses pip-licenses --format=markdown \
  --output-file docs/licenses/python-licenses.md
uv run --with pip-licenses pip-licenses --format=json \
  --output-file docs/licenses/python-licenses.json

# Rust 依赖许可证清单与合规检查（在安装了 cargo 的 Linux 主机执行）
cd sysprobe-rs
cargo install --locked cargo-deny   # 若未安装
cargo deny check licenses
cargo deny list --layout crate --format json > ../docs/licenses/rust-licenses.json
cd ..
```

## 5. 提交前仍需人工确认的合规事项

1. 根项目代码采用 MIT（见根目录 `LICENSE`），**文档采用 CC-BY-SA 4.0**；公开前确认无遗漏的许可证头；
2. 人工复核 `AIOS/LICENSE`（1 字节）、`Cerebrum/LICENSE`（1 字节）及 `AIOS/aios-rs/Cargo.toml`（`Apache-2.0`）的上游来源说明；
3. 为表 2 中剩余历史补丁文件核对是否需要补齐文件头修改声明（本轮 5 个文件已完成）；
4. 执行第 4 节 `pip-licenses` 与 `cargo-deny` 生成正式依赖清单；
5. 演示视频、代码、打包产物与文档公开前再次确认不含任何 API key、Token、`.env.local`、`config.yaml` 或个人隐私路径。
