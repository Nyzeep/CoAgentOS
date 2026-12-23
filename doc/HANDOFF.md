# 进度交接

> 最后更新：2026-12-19
> 分支：`main`（本地已合并 `origin/feature/kiepei`，并完成全部分支核对与性能优化；详见 `docs/research/OPTIMIZATION-2026-12.md`）。
> 2026-12-17 已将 `origin/feature/baiye-test` 合入 `feature/kiepei`，随后于 2026-12-19 将 `feature/kiepei` 合并进 `main`；
> `feature/baiye`、`feature/baiye-test` 均为 `main` 祖先，`auto/readme-license-a676` 为过期的旧 README/LICENSE 自动分支，不合并。
> 状态：sysdoctor 与 hive 全部离线用例通过（新增性能/正确性回归测试见 `sysdoctor/tests/test_optimizations.py`），
> 离线演示全 PASS；默认模型配置切换为 Qwen3.5-9B（`serve_qwen35_vllm.sh`），已归档 GPU 数据仍为 Qwen3-8B 时期，需在目标 GPU 重跑 benchmark；
> 当前环境无 GPU / Rust 工具链 / 在线内核，未重跑真机 benchmark 与场景矩阵；
> 端到端测试（回放探针 + 假模型）同时断言 `check_requirements` 与 `verify_correctness` 全 PASS。
> 本轮主要优化：默认 Planner 不预取 brief、Reviewer 去重+fail-closed、Diagnoser links 单次计算/追问预算/action 重映射、
> Analyst 探针缓存与输入瘦身、LLM Session/模板缓存、AIOS 自适应合批与异常唤醒/终止态、Hive 排队 FIFO/backlog。

---

## 零、2026-12-08 合并后的增量（新接手先看这里）

### 0.1 新基线包含什么

`origin/feature/baiye-test` 已实现完整的 SysDoctor 主链路，不再需要从零补角色：

| 模块 | 内容 |
|---|---|
| `sysdoctor/agents/` | Planner、4 个 Analyst、Diagnoser、Reviewer、Reporter、总控 SysDoctor |
| `sysdoctor/sysdoctor_core/orchestrator.py` | 创建 8 个 agent、注册能力、跑一次完整诊断、落 trace/report/board |
| `sysdoctor/sysdoctor_core/trace_eval.py` | 赛题 5 项硬性检查 + 串/并行对比 + 依赖违例检测 |
| `sysdoctor/eval/` | 端到端、串并行对比、单智能体基线、正确性审计、并行 benchmark |
| `sysdoctor/sysdoctor_core/schemas.py` | `StrictModel`（`extra="forbid"`）与紧凑诊断契约，压小模型输出 token |
| `AIOS/aios/scheduler/fifo_scheduler.py` | 批窗口 20ms、事件驱动凑批、批执行线程池；属跨层性能优化，答辩时要单独讲 |

### 0.2 本轮在主线上补的四个点

1. **部分失败不再整链 skipped**：`t_diag` / `t_report` 改为软依赖；单个 Analyst 失败时仍用其余领域出报告，`Planner` 返回 `partial=True`（`sysdoctor/agents/planner/entry.py`）。
2. **恢复 P3 双向交互**：Reviewer 审完通过 `approve` 消息把标注交回 Diagnoser，由 Diagnoser 合并进 `t_diag`；Reviewer 不直接定稿（`reviewer/entry.py`、`diagnoser/entry.py`）。
3. **AIOS 本地加载兜底**：`orchestrator.py` 在导入 `tools.*` / `agents.*` 前把 `sysdoctor/` 插入 `sys.path`，避免 run-agent 的 cwd 不在仓库根时 `ModuleNotFoundError`。
4. **端到端测试直接当验收**：`test_orchestrator.py` 现在同时断言 `check_requirements` 5 项全 PASS、`verify_correctness.audit` 全 PASS、P3 的 `(diagnoser, reviewer)` 交互对存在。
5. **模型驱动 Planner 补测**：`test_planner.py` 覆盖 `SD_PLANNER_LLM=1` 的 focus 注入、模型失败回退、硬/软依赖骨架和 `assign` 事件；模型拆任务分支不再是死代码。
6. **离线演示入口**：`python sysdoctor/eval/run_offline_demo.py` 用回放探针 + 假模型生成 `trace.jsonl` / `report.md` / `trace.md`，并直接打印 5 项赛题检查与 9 项正确性审计结果，失败时退出码为 1。
7. **交互对统计口径修正**：`trace_eval.interaction_pairs` 默认排除 `user ↔ planner`，与 `docs/research/SysDoctor.md` 10.4 的示例脚本一致，避免虚增交互对。
8. **模型链路体检工具**：`sysdoctor_core/llm_probe.py` + `eval/check_llm_chain.py`，分端点 / 内核 / 应用层三级判定，
   把"地址不可用"和"我们代码有问题"区分开；同时输出"直连 vs 经内核"耗时，`.cnb.yml` 的 `llm-api-probe` 已改用它。
9. **Reviewer 命令检查并行化**：多条建议命令的 `sysprobe guard` 检查互相独立，改为线程池并行；`pool.map` 保持命令与问题顺序不变，压缩约 20ms 串行尾部（`reviewer/entry.py` + `test_reviewer.py`）。
10. **trace 多轮追加隔离**：`benchmark_parallel` / `run_scenario_matrix` 每轮输出前清理同名旧 trace；`trace2mermaid` / `trace2svg` / `trace_compare_svg` 统一复用 `trace_eval.select_run` 只画最后一轮，避免重复运行的可视化混入历史实验。6 份 `runs/sysdoctor-live-direct/*.trace.md` 已按新口径重生成，原始 `.jsonl` 证据未改动。

### 0.3 hive 的三处“看起来支持、实际没生效”已修

| 缺口 | 修法 | 测试 |
|---|---|---|
| 前缀亲和永远不命中 | 成功转发后 `record_prefix`，有界保留最近 64 个，近似 LRU | `test_successful_forward_records_prefix_for_next_route` |
| `model` 不参与路由 | `ReplicaSpec/Replica/RouteRequest` 增加 `models`，硬过滤，空集合=通配 | `test_model_is_a_hard_filter` 等 3 个 |
| 队列固定 12s 估算 | `QueueConfig.estimate_service_s(max_tokens)`，600 token 估 ~50.8s，缺失时退回兜底 | `test_estimate_service_scales_with_max_tokens` |

### 0.4 验证命令

```bash
cd /workspace
uv run python -m pytest sysdoctor/tests -q   # 118 passed
uv run python -m pytest hive/tests -q        # 141 passed
uv run python -m pytest sysdoctor/tests hive/tests -q  # 259 passed

# 无 GPU 的全链路演示 + 赛题检查（输出到 runs/offline-demo）
uv run python sysdoctor/eval/run_offline_demo.py

# 模型链路体检：端点 → 内核 → 项目 LLM 层，逐项给结论
uv run python sysdoctor/eval/check_llm_chain.py \
  --base-url "$LLM_BASE_URL" --api-key "$LLM_API_KEY" --model "$LLM_MODEL" \
  --kernel-url http://127.0.0.1:8000
```

### 0.5 下一步（按优先级）

1. **真机复跑（需 GPU）**：当前环境无 GPU / 内核，本轮改动只完成离线验收；拿到 T4/vLLM 后按 README 重跑 `benchmark_parallel.py`，确认 4 路并行、P3 交互、正确性审计全 PASS，并用新结果刷新归档耗时证据；
2. **AIOS `/query` 端到端**：链路已用本地 mock 打通（内核 → LLMAdapter → OpenAI 客户端 → 端点，`temperature` / `max_tokens` 均正确透传），并固化成 `eval/check_llm_chain.py`；
   剩下的是拿到真实 GPU 地址后，用它产出“直连 vLLM vs 经 AIOS”的量化对比（脚本已内置该对比行）；
3. **AIOS 批调度改动复核**：确认 `ThreadPoolExecutor` 的批执行在真实并发下不会让 LLM hook 出现线程安全问题；注释已由 `fbacb12` 改为“无界队列、不构成严格背压”，`BoundedSemaphore` 等当网关用时再补；
4. **Planner 模式选择**：默认 `SD_PLANNER_LLM=0` 是确定性 4 领域扫描；答辩若要展示“模型拆任务”，用 `SD_PLANNER_LLM=1` 跑一组对照；
5. 其余按 `docs/research/M0-Baseline.md` 的第二轮诊断清单推进（prefix cache / 长度扫描 / 引擎上限 / burst / cancel）。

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
| `sysdoctor/sysdoctor_core/base.py` | 智能体基类 + Analyst 基类（收信循环、黑板/回信顺序、证据校验） | ✅ 5 个离线用例（含事件顺序断言） |
| `sysdoctor/sysdoctor_core/trace2mermaid.py` | trace → Mermaid 时序图 + 甘特图（含 CLI） | ✅ 7 个离线用例 + 真实 trace 手工复核 |
| `sysdoctor/sysdoctor_core/prompts.py` | 提示词加载器：按 `__file__` 定位 `prompts/*.txt` | ✅ 被 StorageAnalyst 用例间接覆盖 |
| `sysdoctor/agents/storage_analyst/` | 磁盘分析 agent 包（entry.py + config.json） | ✅ 4 个离线用例（回放 + 假模型） |
| `sysdoctor/prompts/storage.txt` | StorageAnalyst 的系统提示词 | ✅ 导入时加载，缺文件即报错 |
| `sysdoctor/tests/fixtures/sysprobe/disk.json` | disk 回放 fixture（1 个真异常 + 2 个正常项） | ✅ 被用例使用 |
| `sysdoctor/pyproject.toml` | 包配置（hatchling，包名 `sysdoctor_core`） | ✅ 已接入 uv workspace |
| `sysdoctor/tests/test_core.py` | 17 个离线用例 | ✅ `pytest -q` 全过（0.54s） |
| `sysdoctor/tests/test_base.py` | 5 个离线用例 | ✅ 随全量 `pytest -q` 一起过 |
| `sysdoctor/tests/test_trace2mermaid.py` | 7 个离线用例 | ✅ 随全量 `pytest -q` 一起过 |
| 根 `pyproject.toml` / `uv.lock` | 把 sysdoctor 接入 workspace | ✅ `uv lock` 通过 |
| `doc/`（本目录） | 交接 / 约束 / AI 助手指令 | — |

### 1.2 未开始

| 文件 | 职责 | 依赖 |
|---|---|---|
| `sysdoctor/agents/*/`（其余 8 个） | Planner / 3 个 Analyst / Diagnoser / Reviewer / Reporter / 总控 | 参照 `storage_analyst` 的写法 |
| `sysdoctor/prompts/*.txt`（其余 7 份） | 其余角色的系统提示词 | 智能体骨架 |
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

### 2.6 `base.py`

```python
BaseAgent(name, bus=None, *, timeout=120)
  .start() -> Thread          # 幂等，daemon 线程
  .serve()                    # 收信循环，收到 "__stop__" 退出
  .handle(msg) -> dict        # 子类实现
  .run(task_input) -> dict    # AIOS run-agent 的单智能体入口
  .stop(wait=2.0)             # 发哨兵消息 + join

注意参数顺序是 `name` 在前：Cerebrum 的 AgentRunner 只传一个名字
（`agent_class(agent_name)`），不传 bus 时基类会用写往 `/dev/null` 的空总线兜底。

AnalystAgent(BaseAgent)
  SUB / CAP / SYSTEM / ARGS   # 子类填（SUB 必须是 client.SUBS 里的一个）
  .collect(msg) -> dict
  .analyze(task, data) -> Findings
  .validate_evidence(found, allowed) -> (Findings, {"findings_dropped": n, "evidence_dropped": m})
  ._collect_ids(node) -> set[str]          # 递归收所有 "id"，兼容 items / top_mounts
  ._render(task, data, max_chars=6000) -> str
```

- 有 `task_id`：结果进黑板，回信只有 `{"task_id", "status"}`；
  没有 `task_id`（`ask` 追问）：结果整个回信；
- `handle()` 的异常统一转成 `{"status": "failed", "need": ...}`，线程不死；
- trace 事件：`agent_start` / `task_start` / `board_put` / `task_end` / `task_error` /
  `evidence_dropped` / `agent_stop`；
- 证据校验后一条不剩时，`status` 仍为 `ok`（健康主机本来就是零发现），不降级成 failed；
- `ask` 分支尚未实现，收到非 `task` 消息直接返回 `status="failed"`。

### 2.7 `trace2mermaid.py`

```python
load(path) -> list[dict]                        # 空行/坏行跳过，不整份作废
sequence(events, *, limit=500) -> str           # Mermaid sequenceDiagram
gantt(events, *, title=...) -> str              # Mermaid gantt，按接收方分泳道
render(events, *, title=..., limit=500) -> str  # 拼成一份 Markdown
render_file(trace_path, out_path=None, *, title=..., limit=500) -> str
```

```bash
uv run python -m sysdoctor_core.trace2mermaid trace.jsonl -o trace.md
```

- 请求实线 `->>`，回复虚线 `-->>`（靠 `kind.endswith("_reply")` 判断）；
- `__stop__` 等内部消息不进图，也不占用 `limit` 名额；
- `evidence_dropped` 画成 `Note`，是"护栏生效"的图面证据；
- 甘特图用**相对首事件的毫秒数**（`dateFormat x` + `axisFormat %s`），跨机器可复现；
- 有 `task_start` 但无 `task_end` 的任务拉到末尾并标"（未结束）"；
- 泳道归属从 `msg` 事件反查 `to`，因为 `task_start` 只记了发起方 `frm`。

### 2.8 `prompts.py` 与 agent 包

```python
prompts.load("storage") -> str        # 读 sysdoctor/prompts/storage.txt，缺文件直接抛错
prompts.names() -> list[str]          # 列出已有提示词
```

`agents/storage_analyst/entry.py`：

```python
class StorageAnalyst(AnalystAgent):
    SUB = "disk"                      # sysprobe 子命令
    CAP = "disk"                      # 能力标签，Dispatcher 按它派活
    SYSTEM = prompts.load("storage")  # 导入时就加载，缺文件立刻失败
```

AIOS 侧约定（已核对 `Cerebrum/cerebrum/manager/agent.py` 源码）：

- `build.entry` 是文件名，`build.class` 是类名，`build.module` 作为模块名兜底；
- 加载方式是 `spec_from_file_location` + `getattr`，文件被单独执行，
  **不能用相对导入**，只能用装在环境里的包；
- 之后 `agent_class(agent_name)` 构造，再调 `run(task_input)`；
- 目录里的 `.py` / `.txt` / `.json` 会被一起打包，其他扩展名不会。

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
| 有 `task_id` 才写黑板，`ask` 直接回信 | 黑板的意义是"正文只写一次"；追问的回答只有一两句，再占一个黑板键反而多一次查表 |
| 证据全被剔时不改 `status` | 健康主机本来就该是"ok + 零发现"；改成 failed 会让 DAG 把正常巡检标红 |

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
| Rust 侧已实现 `brief` / `disk` / `guard` | `resource` / `net` / `log` 仍是 planned | 用 `SYSPROBE_REPLAY` 回放 fixture 先把 Python 侧跑通，契约已冻结 |
| 本机没有 `.venv` | 需自行 `uv sync` | 首次拉代码后必须先 sync |
| `Cerebrum/.../config/config.yaml` 被 gitignore | 新机器上可能不存在 | `llm.py` 已做环境变量 / 配置文件 / 默认值三级兜底 |
| 8B 模型 JSON 一次合格率未知 | 未实测 | 用 `chat_json` 的重试率做指标，第 2 周测 |
| 两端阈值可能不一致 | 阈值只在 Rust 侧 | Python 不重复判断，只读 `anomalies` |

---

## 六、下一步（按顺序）

> 注：`brief` 已由队友实现（2026-11-22 合并自 `main`），Planner 波次 0 的输入可以直接跑真机，
> 不再需要回放；`resource` / `net` / `log` 仍需回放。

1. ~~`base.py`~~ ✅ 已完成（5 个用例覆盖黑板顺序、异常兜底、证据护栏）；
2. ~~`trace2mermaid.py`~~ ✅ 已完成（7 个用例 + CLI 端到端复核）；
3. ~~一个 Analyst：StorageAnalyst~~ ✅ 已完成（回放 fixture + 假模型跑通采集→解读→Findings）；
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

---

## 八、新方向：CoAgentOS-Hive（2026-12-07）

在 sysdoctor 之外新开了一条"多智能体集群 OS"方向。它不是替换 sysdoctor，
而是把 sysdoctor 当作第一个 workload，补上 AIOS 缺失的三块能力：
**调度、模型路由、集群控制**。

### 8.1 已完成

| 交付 | 说明 | 验证 |
|---|---|---|
| `docs/research/Cluster-OS-Research-2026-12.md` | 外部调研 + Hive 三层内核架构 + 改造清单 + 路线图 | 文档评审 |
| `docs/research/M0-Baseline.md` | 压测命令、指标口径、拐点判读、参数映射 | 文档评审 |
| `hive/hive/bench/loadgen.py` | 预热、闭环/泊松、多 SLO、raw JSONL、随机输出、前缀/尾部 | 18 个用例 |
| `hive/hive/bench/metrics.py` | vLLM `/metrics` 解析 + 后台采样 + 命中率/水位汇总 | 6 个用例 |
| `hive/hive/bench/analyze.py` | `c*.json` → Markdown 汇总表 | 3 个用例 |
| `hive/hive/bench/mock_server.py` / `stats.py` | 离线 mock 服务 / 分位数 | 6 个用例（stats） |
| `hive/hive/kernel/scheduler.py` | 三级队列 + 动态批处理 + deadline 过期发车 + 启动一致性检查 | 15 个用例 |
| `hive/hive/kernel/admission.py` | 总/分类在飞、KV 按请求扣减、请求桶 + token 桶、Retry-After | 18 个用例 |
| `runs/m0/` | T4 原始 `c*.json` / `c*.md` + 我们的 `analysis.md`（P50/P99 补全） | 6 个并发点，已入库 |
| `hive/hive/gateway/` | 网关：优先级头、429 + Retry-After、SSE 透传、`/metrics`、可选队列版、断开取消、多上游路由、动态副本注册与持久化 | 29 个用例 |
| `hive/hive/adapters/aios.py` | AIOS `/query` → Hive 网关适配层；非 LLM 查询透传回 AIOS | 8 个用例 |
| `hive/hive/kernel/router.py` | 副本路由：能力/KV/负载/成本/前缀亲和打分 | 11 个用例 |
| `hive/hive/kernel/registry.py` | 副本注册表：静态配置 + `/metrics` 观测 → `Replica` 快照 | 8 个用例 |
| `hive/hive/kernel/collector.py` | 副本指标采集线程：成功更新、连续失败降级、恢复 | 8 个用例 |

> `55b0dbb` 把 `AdmissionConfig.max_inflight` / `min_free_kv_blocks`
> 的默认值校准为 12 / 299；我们保留了这两个值，同时补上了分类配额、
> `total_kv_blocks` 和 token 桶。P50 数据表明 c=16 的稳态 TTFT 只有 374ms，
> 1s 是首波/尾部；详见 `docs/research/M0-Baseline.md` 8.2b。

### 8.2 现状边界（重要）

- 网关默认是**准入模式**（`enable_queue=False`）：超额直接 429；
  队列版已实现（`--queue`），按 deadline 判断“等或拒”，但默认关闭，
  需要 A/B 后再决定是否默认打开；
- 客户端在排队阶段断开会用 `select + MSG_PEEK` 检测并取消；
  转发阶段依赖 BrokenPipe + 关闭上游。仍需真机确认 vLLM 在连接关闭后
  能及时 abort、释放 KV；
- AIOS `/query` 适配层已实现，但**还没在 sysdoctor 端到端验证**；
  LLM 查询会绕过 AIOS 的上下文注入/记忆，A/B 时要单独标出来；
- M2 路由链路已接网关：`--replicas-json` 启用多上游，按能力/负载/成本/前缀选；
  队列模式会把选中副本名带进请求，用该副本的 KV 做准入；
- 多副本的 `Replica` 可来自静态 JSON 或 `/admin/replicas` 动态注册，
  注册/删除会写回 JSON；但**没有心跳/故障转移**，admin 接口只允许 localhost；
- 压测只跑过 mock，**没有真实 8B 数据**；
- 调度器/准入是纯逻辑，网关的 KV 缓存还没在真机 `/metrics` 上校准；
- `sysdoctor` 主线进度不变（只有 1 个 Analyst，其余角色未开始）。

### 8.3 下一步

1. 有 GPU 时按 `docs/research/M0-Baseline.md` 8.6/8.7 跑第二轮诊断
   （prefix cache / 长度扫描 / 引擎上限 / burst / cancel）；
2. 网关队列版已实现（`hive/gateway/queue.py`）；下一步做 A/B：
   同一组过载请求，对比“直接 429” vs“排队 + deadline”，
   并用真实 workload 校准 `queue_estimated_service_s`；
3. 用 `CEREBRUM_KERNEL_URL=http://127.0.0.1:8200` 跑 StorageAnalyst，
   对比“直连 AIOS `/query`” vs“适配层 → 网关 → vLLM”；
4. M2 多上游 + 动态注册 + 持久化已通；下一步做心跳/失联摘除（M4 雏形），
   或者切回 sysdoctor 主线补其余 Analyst；
5. sysdoctor 主线继续补其余 Analyst；交接细节见 `doc/archive/HANDOFF-2026-12-07.md`。

### 8.5 AIOS `/query` 适配层用法

```bash
# 终端 A：网关（队列版可选）
uv run python -m hive.gateway.server --port 8100 \
  --upstream-base-url http://127.0.0.1:8000/v1 \
  --metrics-url http://127.0.0.1:8000/metrics \
  --max-inflight 12 --min-free-kv-blocks 299 --total-kv-blocks 2987 \
  --queue

# 终端 B：适配层
uv run python -m hive.adapters.aios --port 8200 \
  --gateway-base-url http://127.0.0.1:8100/v1 \
  --upstream-aios-url http://127.0.0.1:8000 \
  --model qwen3.5-9b

# 终端 C：sysdoctor 把内核地址指向适配层
CEREBRUM_KERNEL_URL=http://127.0.0.1:8200 \
  uv run python -m sysdoctor.agents.storage_analyst.entry ...
```

- `CEREBRUM_KERNEL_URL` 是**进程启动时**读的（`llm.py` 模块级常量），
  改了要重启进程，不能只改当前 shell 里的变量。
- LLM 查询：`/query` → 适配层 → 网关 `/v1/chat/completions` → vLLM；
- 非 LLM 查询（tool/storage/memory）：适配层原样转发给 `--upstream-aios-url`；
- 快速冒烟：

```bash
curl -s http://127.0.0.1:8200/query -H 'Content-Type: application/json' -d '{
  "agent_name": "storage_analyst",
  "query_type": "llm",
  "query_data": {
    "messages": [{"role": "user", "content": "hello"}],
    "action_type": "chat",
    "message_return_type": "text",
    "temperature": 0.2,
    "max_new_tokens": 8
  }
}'
```

预期：`{"response": {"response_message": "...", "finished": true, "status_code": 200}}`。

### 8.6 M2 副本路由打分

`hive/hive/kernel/router.py` 是纯逻辑：输入 `Replica` 观测值，输出副本名。
硬过滤：健康 + capability + KV 够（先扣掉 `min_free_kv_ratio`）。

```text
score = 0.4 × kv_headroom
      + w_load × 1/(1 + inflight + queue_depth)
      + w_cost × 1/(1 + cost_per_token)
      + 0.3 × prefix_hit
```

| 优先级 | w_load | w_cost | 取向 |
|---|---:|---:|---|
| interactive | 0.6 | 0.05 | 怕排队，优先闲副本 |
| normal | 0.4 | 0.10 | 平衡 |
| batch | 0.2 | 0.15 | 怕贵，优先便宜副本 |

同分按副本名升序，保证同一输入永远得到同一结果。

`hive/hive/kernel/registry.py` 把静态 `ReplicaSpec` + `/metrics` 观测
合成 `Replica` 快照：

- 初始 `healthy=False`：没采到指标前不路由；
- `gpu_cache_usage_perc` 换算 `free_kv_blocks`；总量未知时保留上次值；
- `num_requests_running/waiting` 映射负载；前缀哈希由调用方单独 `update`；
- `update_from_metrics` 只认一帧指标，不做网络请求（采集由下一步的线程负责）。

`hive/hive/kernel/collector.py` 负责轮询：

- 按 `interval_s` 遍历所有副本，成功就 `update_from_metrics`；
- 连续 `failure_threshold` 次失败才 `mark_unhealthy`，成功一次即恢复；
- `metrics_url` 优先用显式配置，否则从 `base_url` 去掉 `/v1` 拼 `/metrics`；
- 单个副本失败只记录，不中断其他副本的采集。

路由链路已接进网关：

- `--replicas-json` 启用多上游；
- handler 先 `choose_replica`，再准入/排队，最后转发到选中副本；
- 队列模式把 `replica_name` 带进请求，用该副本的空闲 KV 做准入；
- `/metrics` 输出 `hive_replica_free_kv_blocks{replica=...}` /
  `hive_replica_healthy{replica=...}` / `hive_routed_total{replica=...}` /
  `hive_route_failed_total{reason=...}`。

### 8.4 网关 MVP 用法

```bash
# 终端 A：网关
uv run python -m hive.gateway.server \
  --port 8100 \
  --upstream-base-url http://127.0.0.1:8000/v1 \
  --metrics-url http://127.0.0.1:8000/metrics \
  --max-inflight 12 \
  --min-free-kv-blocks 299 \
  --total-kv-blocks 2987

# 队列版：额外加 --queue 和三个队列参数
uv run python -m hive.gateway.server \
  --port 8100 \
  --upstream-base-url http://127.0.0.1:8000/v1 \
  --metrics-url http://127.0.0.1:8000/metrics \
  --max-inflight 12 --min-free-kv-blocks 299 --total-kv-blocks 2987 \
  --queue --queue-max-wait-ms 30000 \
  --queue-estimated-service-s 12 --queue-max-depth 256

# 终端 B：压测器打到网关（只改 base-url）
uv run python -m hive.bench.loadgen \
  --base-url http://127.0.0.1:8100/v1 \
  --model qwen3.5-9b --concurrency 16 --requests 200 \
  --warmup 20 --max-tokens 128
```

- 优先级：`X-Hive-Priority: interactive|normal|batch`；
- deadline：`X-Hive-Deadline-Ms: 5000`（队列版用它判断“等或拒”）；
- 拒绝：HTTP 429（取消/超时/停机用 503），body 里带 `reason` /
  `retry_after_ms`，头里带 `Retry-After`；
- 看板：`curl http://127.0.0.1:8100/metrics`，看
  `hive_inflight` / `hive_admitted_total` / `hive_rejected_total{reason=...}`
  / `hive_kv_free_blocks`；队列版还多
  `hive_queue_depth` / `hive_queue_admitted_total` /
  `hive_queue_wait_ms_max` / `hive_queue_wait_ms_avg` /
  `hive_queue_rejected_total{reason=...}`。
- 客户端断开：排队阶段会记
  `hive_rejected_total{reason="client_disconnected"}`；转发阶段按失败计数。
- mock 实测（8 token × 20ms，`max_inflight=1`，4 并发）：
  - MVP：1 个成功、7 个 429，`loadgen` 成功率 12.5%；
  - 队列版：8 个全部成功，队列等待最大 492ms、平均 367ms；
  - 这说明队列版把“快速失败”换成了“可接受的等待”，是否默认开启要看
    workload 的 deadline 分布，不能只看成功率。

### 8.7 多上游网关用法

```json
[
  {"name": "chat", "base_url": "http://127.0.0.1:8001/v1",
   "capabilities": ["chat"], "total_kv_blocks": 2987},
  {"name": "json", "base_url": "http://127.0.0.1:8002/v1",
   "capabilities": ["json"], "total_kv_blocks": 2987,
   "cost_per_token": 0.2}
]
```

```bash
uv run python -m hive.gateway.server --port 8100 \
  --replicas-json replicas.json \
  --max-inflight 12 --min-free-kv-blocks 299 \
  --queue
```

- 能力：请求带 `response_format` → `json`，带 `tools` → `tools`，否则 `chat`；
- 前缀：system 消息的 sha1 作为 `prefix_hash`，命中副本优先；
- 负载/成本/KV：由 `router.py` 打分，交互偏闲、后台偏便宜；
- 副本指标由 `collector.py` 自动抓 `/metrics`，连续失败才降级；
- mock 实测：chat 请求落到 4-token 副本、json 请求落到 8-token 副本，
  `/metrics` 里 `hive_routed_total{replica="chat"} 1`、
  `hive_routed_total{replica="json"} 1`。

### 8.8 副本动态注册

没有 `--replicas-json` 时，加 `--multi-upstream` 启用空注册表，
再通过 admin 接口在运行时加副本（只允许 localhost）：

```bash
# 启动空注册表
uv run python -m hive.gateway.server --port 8100 \
  --multi-upstream --max-inflight 12 --min-free-kv-blocks 299

# 注册
curl -s -X POST http://127.0.0.1:8100/admin/replicas \
  -H 'Content-Type: application/json' -d '{
    "name": "chat",
    "base_url": "http://127.0.0.1:8001/v1",
    "capabilities": ["chat"],
    "total_kv_blocks": 2987,
    "healthy": true
  }'

# 查看
curl -s http://127.0.0.1:8100/admin/replicas

# 删除
curl -s -X DELETE http://127.0.0.1:8100/admin/replicas/chat
```

- `healthy` 默认 true；注册后 collector 会在下一个间隔开始抓该副本的 `/metrics`；
- 删除最后一个有该能力的副本后，相关请求返回 503 `no_capable_replica`；
- 启动时传了 `--replicas-json` 的话，注册/删除会写回该文件（原子替换），
  重启自动加载；没传路径时只在内存，重启丢失；
- 心跳/失联摘除还没做（M4）。
