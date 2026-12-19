# 第三方代码与开源合规说明

> 目的：满足比赛“使用第三方库、模块、IP 或借鉴源码必须明确说明”的要求。
> 本文区分上游项目、 vendored 代码、修改点和待确认的许可证风险。

## 1. vendored 上游项目

| 目录 | 上游来源 | 用途 | 许可证现状 |
|---|---|---|---|
| `AIOS/` | https://github.com/agiresearch/AIOS | 智能体操作系统内核：`/query`、调度器、记忆/存储/工具管理 | 上游 GitHub 的 `LICENSE` 文件接近空文件，但 PyPI 官方包 `aios-core` 的元数据声明 MIT，并带有 MIT classifier |
| `Cerebrum/` | https://github.com/agiresearch/Cerebrum | AIOS Agent SDK | `Cerebrum/pyproject.toml` 声明 MIT；PyPI 官方包 `aios-agent-sdk` 的元数据也声明 MIT，并带有 MIT classifier |

我们已经核对过 PyPI 元数据，并把 AGI Research 的 MIT 文本归档到 `docs/licenses/AGI-RESEARCH-MIT.txt`，作为 vendored 代码再分发时的许可证 notice。需要保留的谨慎点是：上游 GitHub 仓库内的 LICENSE 文件本身仍接近空文件，公开提交前参赛队最好再复核一次上游页面；但目前不再是“完全不知道上游许可证”的状态。

## 2. 对上游代码的局部修改

以下修改保留在原目录中，便于审查 diff：

| 文件 | 修改原因 |
|---|---|
| `AIOS/runtime/launch.py` | `/query` 重建 `LLMQuery` 时保留 `temperature`、`max_new_tokens`、`response_format`，避免智能体参数被内核静默丢弃 |
| `AIOS/aios/hooks/modules/llm.py`、`AIOS/aios/hooks/stores/queue.py`、`AIOS/aios/hooks/types/llm.py` | 让 LLM 请求队列支持可调超时，为事件驱动凑批服务 |
| `AIOS/aios/scheduler/fifo_scheduler.py` | 缩短 LLM 批窗口、异步执行批请求、修正批窗口配置读取时机 |
| `Cerebrum/cerebrum/llm/apis.py` | `list_available_llms()` 适配内核返回的字典结构并补超时 |
| `AIOS/aios/utils/calculator.py` | 删除上游遗留的重复错位代码块；该块导致整个文件 `IndentationError`，属于阻塞性语法修复 |
| `Cerebrum/cerebrum/tool/core/meteosource_weather/find_place.py` | 修正 f-string 嵌套引号；原文件不能被 Python 解析，属于阻塞性语法修复 |

这些修改属于“为接入比赛任务所做的局部补丁”，不是对 AIOS/Cerebrum 的重写。

## 3. 自研部分

| 目录 | 说明 |
|---|---|
| `sysdoctor/` | 多智能体 Linux 巡检诊断应用：Planner、领域 Analyst、Diagnoser、Reviewer、Reporter、DAG/Bus/trace、评测与故障注入 |
| `sysprobe-rs/` | 只读 Linux 探针、日志模板压缩、命令风险守卫、证据录制 |
| `hive/` | 额外研究的模型网关、准入控制、调度与压测工具；不是 SysDoctor 赛题 MVP 的必要运行路径 |

## 4. Python/Rust 第三方依赖

- Python 依赖以根 `pyproject.toml` 和 `uv.lock` 为准；其中包括 AIOS 上游依赖（FastAPI、uvicorn、pydantic、transformers 等）以及测试依赖 pytest。
- Rust 依赖以 `sysprobe-rs/Cargo.toml` 与 `Cargo.lock` 为准。
- 提交前应使用许可证扫描工具（例如 `cargo-deny`、`pip-licenses` 或托管平台扫描）生成最终依赖许可证清单；当前文档不替代该清单。

## 5. 提交前仍需人工确认的合规事项

1. 根项目当前采用 MIT，正式 `LICENSE` 已添加；如果参赛队最终决定改用其他许可证，需要同步替换根 `LICENSE`、README 和本文；
2. 已按 PyPI 元数据归档 AIOS/Cerebrum 的 MIT notice；公开前建议再人工复核一次上游仓库和包页面；
3. 在最终设计文档中保留本说明链接；
4. 演示视频、代码、文档公开前再次检查没有 API key、Token、内网地址或个人隐私。
