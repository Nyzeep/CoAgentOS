# 第三方代码与开源合规说明

> 目的：满足比赛“使用第三方库、模块、IP 或借鉴源码必须明确说明”的要求。
> 本文区分上游项目、 vendored 代码、修改点和待确认的许可证风险。

## 1. vendored 上游项目

| 目录 | 上游来源 | 用途 | 许可证现状 |
|---|---|---|---|
| `AIOS/` | https://github.com/agiresearch/AIOS | 智能体操作系统内核：`/query`、调度器、记忆/存储/工具管理 | 上游仓库中的 `LICENSE` 文件当前接近空文件；PyPI `aios-core` 页面声明 MIT。**提交/公开前必须人工确认并补齐许可证文本或上游授权说明** |
| `Cerebrum/` | https://github.com/agiresearch/Cerebrum | AIOS Agent SDK | `Cerebrum/pyproject.toml` 声明 MIT，但 `LICENSE` 文件当前接近空文件。**提交/公开前必须人工确认并补齐许可证文本** |

注意：不能因为上游 LICENSE 文件为空，就默认其代码可任意使用；反过来也不能凭空替上游选择许可证。参赛队应核对上游仓库、论文/文档或作者说明后再公开提交。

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

## 5. 待参赛队确认的合规事项

1. 选择本项目自己的开源许可证（如 MIT/Apache-2.0/BSD/木兰），并在根目录添加正式 `LICENSE`；
2. 核对 AIOS/Cerebrum 上游许可证并补齐 license notice；
3. 在最终设计文档中保留本说明链接；
4. 演示视频、代码、文档公开前再次检查没有 API key、Token、内网地址或个人隐私。
