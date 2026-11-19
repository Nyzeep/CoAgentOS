# 进度交接

> 最后更新：2026-11-19
> 分支：`Kiepei`（**后续开发基线**；已含队友 `feature/baiye` 上被其回退的两个提交）
> 状态：公共库 5 个基础模块完成并通过实测（17 个用例），尚未接入真实内核联调

---

## 一、当前进度

### 1.1 已完成

| 文件 | 职责 | 验证状态 |
|---|---|---|
| `sysdoctor/sysdoctor_core/schemas.py` | 8 个角色间传递的 pydantic 模型 | ✅ 正常/异常用例全部通过 |
| `sysdoctor/sysdoctor_core/llm.py` | LLM 包装层：温度、超时、JSON 校验重试 | ✅ 用假 `_post` 验证重试循环 |
| `sysdoctor/sysdoctor_core/bus.py` | 消息总线 + 黑板 + trace | ✅ 多线程 ask/reply、超时、trace 落盘 |
| `sysdoctor/sysdoctor_core/dag.py` | 计划校验 + 依赖调度 | ✅ 环检测、并行、硬依赖跳过、动态加依赖 |
| `sysdoctor/tools/sysprobe/client.py` | 探针封装：子进程 + 回放 + 参数白名单 | ✅ 正常/报错/回放/缺二进制全部覆盖 |
| `sysdoctor/pyproject.toml` | 包配置（hatchling，包名 `sysdoctor_core`） | ✅ 已接入 uv workspace |
| `sysdoctor/tests/test_core.py` | 17 个离线用例 | ✅ `pytest -q` 全过（0.54s） |
| 根 `pyproject.toml` / `uv.lock` | 把 sysdoctor 接入 workspace | ✅ `uv lock` 通过 |
| `doc/`（本目录） | 交接 / 约束 / AI 助手指令 | — |

### 1.2 未开始

| 文件 | 职责 | 依赖 |
|---|---|---|
| `sysdoctor_core/base.py` | 智能体基类、Analyst 基类 | bus / llm 已就绪 |
| `sysdoctor_core/trace2mermaid.py` | trace → 时序图 / 甘特图 | bus 的 trace 格式已定 |
| `sysdoctor/agents/*/` | 9 个 AIOS agent 包（entry.py + config.json） | base.py |
| `sysdoctor/prompts/*.txt` | 每个角色的系统提示词 | 智能体骨架 |
| `sysdoctor/scenarios/` | 故障注入脚本（S1–S8） | 需要真实 Linux 环境 |
| `sysdoctor/eval/` | 评测、赛题自动检查、单智能体基线 | 端到端跑通之后 |

---

## 二、已完成模块的 API（接手时先看这一节）

### 2.1 `schemas.py`

| 类 | 产出方 | 关键约束 |
|---|---|---|
| `Plan` / `Subtask` | Planner | 子任务 1~6 个；`capability` 只能是 4 种 |
| `Finding` / `Findings` | Analyst | `evidence` 非空；发现最多 5 条 |
| `RootCause` / `Action` / `Ask` / `Diagnosis` | Diagnoser | 根因 1~3 个；`confidence` 0~1；`ask` 非空表示还要追问 |
| `ReviewIssue` / `Review` | Reviewer | `verdict` 只有 approve / revise |
| `Answer` | Analyst（被追问时） | — |
| `ReportCheck` | Planner（检查报告） | — |

注意：`Action.for_` 对应 JSON 里的 `for`，序列化要 `model_dump(by_alias=True)`。

### 2.2 `llm.py`

```python
chat_json(agent, system, user, model_cls, *,
          temperature=0.2, max_tokens=600, retries=2,
          strict=False, timeout=120) -> BaseModel
chat_text(agent, system, user, *,
          temperature=0.3, max_tokens=400, timeout=120) -> str
```

- 输出不合法时会把错误信息回喂模型重写，次数由 `retries` 控制，用尽抛 `ValueError`；
- `strict=True` 时把模型类转成 JSON Schema 做约束解码，**只在本地 vLLM 有效**；
- 环境变量：`SD_MAX_PARALLEL`（并发上限，默认 4）、`SD_NO_THINK`（1 = 关闭 Qwen3 思考）、
  `CEREBRUM_KERNEL_URL`（内核地址）。

### 2.3 `bus.py`

```python
bus = Bus(trace_path)
bus.register(name)
bus.send(Msg(sender, receiver, kind, body)) -> msg_id
bus.ask(sender, receiver, kind, body, timeout=120) -> Msg      # 阻塞等回复
bus.reply(req_msg, body) -> msg_id
bus.recv(name, timeout=None) -> Msg
bus.put_result(task_id, result) / bus.get_result(task_id)
bus.log(ev, **kw) / bus.close() / bus.stats()
```

固定顺序：**先 `put_result` 写黑板，再 `send`/`reply` 发消息**，否则对方可能读到空。

### 2.4 `dag.py`

```python
validate(tasks: dict, known_caps: set) -> list[str]     # 空列表 = 合法
run_dag(tasks, execute, bus=None, max_parallel=4, known_caps=frozenset()) -> dict
```

- `tasks` 形如 `{id: {"capability":..., "depends_on": [...], "hard": True/False}}`；
- `execute(task)` 返回 `{"status": "ok"|"failed"|"wait", "add_deps": [...]}`；
- `hard=True`：上游失败则本任务标记 `skipped`；
- 返回终态字典：`{id: "done"|"failed"|"skipped"}`。

### 2.5 `tools/sysprobe/client.py`

```python
probe(sub, /, **args) -> dict      # 失败返回 {"error": ...}，绝不抛异常
brief() / resource(target) / disk(target) / net(target) / log(since, target) / guard(cmd)
check(result) -> bool              # 判断是否成功
```

- 环境变量：`SYSPROBE_BIN`（二进制路径，默认 `sysprobe-rs/target/release/sysprobe`）、
  `SYSPROBE_REPLAY`（回放目录）、`SYSPROBE_TIMEOUT`（默认 15 秒）；
- 回放模式下列 `guard` 仍真实执行（它是纯函数，且需要在回放环境跑单测）；
- 回放文件名规则：`<sub>.json`、`<sub>@<target 里的非字母数字换成 _>.json`。

---

## 三、关键决策与理由（避免重复讨论）

| 决策 | 理由 |
|---|---|
| 不重写 AIOS 内核 | 赛题要求"基于 AIOS"；重写不加分，还要处理跨语言调试 |
| 自建消息总线 | AIOS 的 Post API 文档标注"开发中"，无可用实现 |
| 子进程 + JSON 集成 Rust（不用 PyO3） | 两语言完全解耦，Rust 崩溃不带崩 Python，可单独测试；毫秒级启动开销相对模型秒级延迟可忽略 |
| 用线程不用 asyncio | 上游 SDK 是同步 `requests`，改异步要重写整条调用链 |
| 阈值只写在 Rust 里 | 避免两边阈值不一致；模型只解释，不判断"算不算异常" |
| 自己发 HTTP 不用 SDK 的 `llm_chat` | SDK 传不了温度、没超时、不解析 JSON |

---

## 四、AIOS / Cerebrum 已做的改动（务必保留）

| 文件 | 改动 | 原因 |
|---|---|---|
| `AIOS/runtime/launch.py` | `/query` 重建 `LLMQuery` 时补 `temperature` / `max_new_tokens` / `response_format` | 原实现只复制 messages/tools/action_type，温度和长度全部使用默认值（1.0 / 1000），智能体设了也没用 |
| `Cerebrum/cerebrum/llm/apis.py` | `list_available_llms()` 改读 `data["llms"]`，并加 `timeout=10` | 内核返回 `{"status":..., "llms":[...]}`，原实现直接遍历字典会拿到键名 |

**尚未修复**：`Cerebrum/cerebrum/utils/communication.py:54` 的 `post()` 没有 timeout、没有重试。
目前绕开它的方式是所有模型调用都走 `sysdoctor_core.llm`。
如果以后有别的模块要用 SDK 的原始接口，需要先补这个。

---

## 五、已知风险

| 风险 | 现状 | 应对 |
|---|---|---|
| Rust 侧只实现了 `disk` / `guard` | `brief` / `resource` / `net` / `log` 是 planned | 用 `SYSPROBE_REPLAY` 回放 fixture 先把 Python 侧跑通，契约已冻结 |
| 本机没有 `.venv` | 需自行 `uv sync` | 首次拉代码后必须先 sync |
| `Cerebrum/.../config/config.yaml` 被 gitignore | 新机器上可能不存在 | `llm.py` 已做环境变量 / 配置文件 / 默认值三级兜底 |
| 8B 模型 JSON 一次合格率未知 | 未实测 | 用 `chat_json` 的重试率做指标，第 2 周测 |
| 两端阈值可能不一致 | 阈值只在 Rust 侧 | Python 不重复判断，只读 `anomalies` |

---

## 六、下一步（按顺序）

1. **`base.py`**：智能体基类（收消息循环、调用 `llm.chat_json`、写黑板、发回复）、
   Analyst 基类（固定调自己的 sysprobe 子命令 + 校验证据 ID 是否真实存在）；
2. **`trace2mermaid.py`**：读 `trace.jsonl` 出时序图与甘特图（答辩材料，也是自检工具）；
3. **一个 Analyst**：先只做 StorageAnalyst，用回放数据跑通"采集 → 模型解读 → 产出 Findings"；
4. 复制成 4 个 Analyst，再做 Planner / Diagnoser / Reviewer / Reporter；
5. 总控入口 + DAG 串起来，跑 S8 场景；
6. 故障注入脚本、评测脚本、基线对比。

---

## 七、自检命令

```bash
# 语法
python3 -m py_compile sysdoctor/sysdoctor_core/*.py sysdoctor/tools/sysprobe/*.py

# 导入 + 行为
uv run python -c "
from sysdoctor_core.schemas import Plan
from sysdoctor_core.dag import validate
print(validate({'a': {'capability': 'disk', 'depends_on': []}}, {'disk'}))
"
```

期望输出：`[]`
