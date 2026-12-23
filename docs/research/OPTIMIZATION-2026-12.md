# 分支合并、模型选型与性能优化记录（2026-12-19）

本文记录一次完整的仓库整合：分析全部远程分支、调研阿里小模型与多智能体优化文献、
合并所有有效分支修改、针对端到端链路做瓶颈优化，并给出可复现的离线验证结果。
文中明确区分“本地离线已验证”与“依赖 GPU/真机未验证”的内容。

## 1. 分支分析结论

| 分支 | 顶端提交 | 与 main 的关系 | 处理 |
|---|---|---|---|
| `main` | `48f927a`（合并前） | 基线 | 本地合并 `feature/kiepei` 得到 `7270eeb` |
| `feature/baiye` | `f929a38` | 是 `main` 的祖先（`main..baiye` 为空） | 修改已全部包含，无需重复合并 |
| `feature/baiye-test` | `9051ce2` | 是 `main` 的祖先（经 PR #5 合并） | 修改已全部包含 |
| `feature/kiepei` | `4157ff7` | 领先 `main` 4 个提交 | **已无冲突合并**：LLM 链路体检、Reviewer guard 并行、trace 多轮隔离、文档更新 |
| `auto/readme-license-a676` | `1d10538` | 基于旧提交（`4683bf6`）的自动分支，落后于 `main`；`git diff main origin/auto/readme-license-a676` 显示仅新增 README/LICENSE、但会删除 main 上后续的 docs 更新 | 其内容已被 main 现有 README/LICENSE/合规文档覆盖，合并会回退文档，判定过期，不合并 |

`feature/kiepei` 本次合并带来的有效能力：

- `sysdoctor/sysdoctor_core/llm_probe.py` 与 `eval/check_llm_chain.py`：端点/内核/应用三层 LLM 链路体检；
- Reviewer 命令 guard 并行化（线程池 `pool.map` 保序）；
- `benchmark_parallel.py` 每轮清理旧 trace、trace 渲染只取最后一轮；
- 对应回归测试与交接文档。

## 2. 阿里小模型与多家族 7B/8B 选型调研（含 Round 3 更新）

> [!NOTE]
> 下方 2.1–2.2 节保留了 **2026-12-19 阶段的历史调研快照**。经赛题原文与仓库合规复核后，**当前仓库安全默认已调整为 `≤8B` 的 `qwen3-8b-awq`**（`Qwen3.5-9B` 仅作为非默认可选升级项，须先确认赛题原文）。2.3 节补充了 2026-12-23 实测 API 核验的多家族 7B/8B 备选与本地/云端双模式策略。

### 2.1 候选与结论（2026-12-19 历史快照）

**结论：默认选择 Qwen3.5-9B**（Qwen3.5 小模型系列 0.8B / 2B / 4B / 9B 中的旗舰，2026-03 发布）。

| 候选 | 参数 | 定位/依据 | 取舍 |
|---|---|---|---|
| **Qwen3.5-9B** | 9B dense（混合 GDN + 注意力，原生多模态） | 官方小模型系列旗舰；Apache-2.0；262K 上下文；MMLU-Pro 82.5、GPQA Diamond 81.7、IFEval 91.5、BFCL-V4 66.1、C-Eval 88.2、TAU2-Bench 79.1 | 质量最高；T4 16GB 需 W4A16/AWQ INT4（语言模型权重约 9.35 GiB） |
| Qwen3.5-4B | 4B dense | 官方称 5B 以下最智能（Artificial Analysis 智能指数 27），非思考模式吞吐更高 | 显存/延迟更宽松，作为显存或严格 ≤8B 限制时的回退 |
| Qwen3-8B（旧） | 8B dense | 仓库历史模型，T4 + GPTQ-Int4 已验证；MMLU-Pro 等明显弱于 Qwen3.5-9B | 保留 `serve_qwen3_vllm.sh` 作为 T4 GDN 内核不兼容时的已验证回退 |

证据来源：

- Qwen 官方模型卡：<https://huggingface.co/Qwen/Qwen3.5-9B>（参数结构、Apache-2.0、基准成绩、思考模式开关 `chat_template_kwargs.enable_thinking=false`、vLLM 需 ≥0.17/nightly）
- Artificial Analysis Qwen3.5 小模型分析：<https://artificialanalysis.ai/articles/qwen3-5-small-models>（9B 为 10B 以下最强、4B 为 5B 以下最强）
- Qwen3.5 小模型发布报道：<https://www.kocpc.com.tw/archives/633000>（四款尺寸 0.8B/2B/4B/9B，Apache-2.0，262K）
- T4 + Qwen3.5-9B W4A16 部署实证手册：<https://github.com/evenchen6/vllm-sglang-handbook/blob/main/docs/t4-qwen35-lab.md>（vLLM 0.35.0、`--dtype half`、`--language-model-only`、`TRITON_ATTN`、R535 驱动需 `CUDA_COMPAT=1`、T4 上 GDN 的 Triton/FLA 内核需实卡验证）

### 2.2 部署策略

新增 `sysdoctor/profiles/serve_qwen35_vllm.sh`：

- 默认 `QWEN35_MODEL_PATH=RedHatAI/Qwen3.5-9B-quantized.w4a16`，服务名 `qwen3.5-9b`；
- T4 参数：`--dtype half`、`--language-model-only`、`VLLM_ATTENTION_BACKEND=TRITON_ATTN`、`--gpu-memory-utilization 0.85`、`--max-model-len 8192`、`--max-num-seqs 8`、`--max-num-batched-tokens 4096`、`--enable-prefix-caching`；
- 思考模式：Qwen3.5 官方已移除 `/no_think`，统一使用 `--default-chat-template-kwargs '{"enable_thinking": false}'`；`llm.py` 对 Qwen3.5 不再追加软开关；
- 回退：`QWEN35_MODEL_PATH=...4B...` 或 `serve_qwen3_vllm.sh`（已归档验证过的 GPTQ-Int4 路径；旧脚本支持 `VLLM_SERVED_MODEL_NAME`，对应旧版 vLLM 的 `TRITON_ATTN_VLLM_V1` 与自定义模板，回退时需同步设置 `LLM_MODEL=qwen3-8b` 并重渲染配置）；
- `CUDA_COMPAT=1` 同时设置 `VLLM_ENABLE_CUDA_COMPATIBILITY=1` 并把 CUDA compat 目录（默认 `/usr/local/cuda/compat`，可用 `CUDA_COMPAT_DIR` 覆盖）放到 `LD_LIBRARY_PATH` 最前；
- **尚未在真实 T4 上启动验证**：SM75 上 GDN fused decode 内核要求 SM80，需实卡确认 vLLM 0.35 + W4A16 组合可用性；这是升级模型后的首要 GPU 验证项。归档 benchmark 数据均为 Qwen3-8B 时期结果，README 已注明需重跑。云端端点若未提供 `enable_thinking` 控制，`llm.py` 会剥离 `<think>` 块但思考 token 仍消耗延迟。

### 2.3 多家族 7B/8B 核实清单与双模式部署（2026-12-23 Round 3 更新）

以下仓库均通过 HF / ModelScope API 实测可公开访问（`gated=False`，仅做可行性与参数核实，**不将任何第三方公开榜单成绩冒充为本项目实测**）：

| 模型 ID | 角色标签 | HF / MS 仓库（核实状态） | 权重大小 | 最低显存 | 关键说明与常见误区纠正 |
|---|---|---|---:|---:|---|
| `qwen3-8b-awq` *(默认)* | 中文与多语言首选 | `Qwen/Qwen3-8B-AWQ`（HF+MS） | ~5.7 GiB | 10 GB | **≤8B 赛题合规安全默认**（`served_name: qwen3-8b`） |
| `deepseek-r1-distill-qwen-7b-w4a16` | 推理特化 | `RedHatAI/DeepSeek-R1-Distill-Qwen-7B-quantized.w4a16`（HF）/ `neuralmagic/...`（MS） | 5.17 GiB | 9 GB | `thinking_mode: always_think`；显式 `<think>` CoT 增加端到端延迟，适合复杂根因回退分析 |
| `llama-3.1-8b-instruct-awq` | 综合均衡 | `hugging-quants/Meta-Llama-3.1-8B-Instruct-AWQ-INT4`（HF）/ `LLM-Research/...`（MS） | 5.34 GiB | 10 GB | **纠正：Meta 官方 Llama 3.3 仅发布 70B，并无官方 Llama 3.3 8B**；中文弱于 Qwen3 |
| `ministral-3-8b-instruct-awq` | 速度与指令 | `cyankiwi/Ministral-3-8B-Instruct-2512-AWQ-4bit`（HF+MS） | 13.4 GiB | 14 GB | **纠正：Mistral Small 3 为 24B，8B 端侧档位为 Ministral 3**（含视觉/BF16 层导致体积偏大，需 `vllm >= 0.12.0`，偏英文/欧洲语言，参数待目标 vLLM 实卡确认） |
| `baichuan2-7b-chat` | 国产备选 | `baichuan-inc/Baichuan2-7B-Chat`（HF+MS） | 13.98 GiB | 18 GB | 2023 老架构 BF16，需 `--trust-remote-code`；无大显存环境推荐直接用百川云 API（跳过非标准 `bitsandbytes` 4bits 版） |

**本地 vs 云端双模式策略（`scripts/check_env.py` + `scripts/model_catalog.json`）**：

- **7 档 GPU 预设**：`rtx4060`（8GB）、`rtx3060`（12GB）、`t4`（16GB，`TRITON_ATTN`）、`rtx4060ti`（16GB）、`l4`（24GB）、`rtx4090`（24GB）、`a100`（40/80GB）；当 GPU 显存 `< model.min_vram_gb` 时自动显示 `vram_warning` 并产出 `deploy_recommendation.recommended_mode = "local_light_or_cloud"`。
- **6 档云端预设**：自建云 GPU vLLM、百川 Baichuan（`https://api.baichuan-ai.com/v1`）、阿里百炼 DashScope、SiliconFlow 硅基流动、火山方舟 Ark、自定义 OpenAI 兼容端点。商业 API 仅用于开发联调与低配电脑体验，正式比赛评测请核对赛题本地 7B/8B 要求。

## 3. 文献调研与系统映射

| 文献/来源 | 关键结论 | 在本项目的落地 |
|---|---|---|
| *An LLM Compiler for Parallel Function Calling*（Kim et al., ICML 2024, arXiv:2312.04511） | 将任务编译为依赖 DAG，独立节点并行执行，相对 ReAct 显著降延迟/成本并提升准确率 | 已有 Planner DAG（4 Analyst 并行、Diagnoser/Reviewer/Reporter 串行汇合）与 Amdahl 瓶颈分析；本轮继续压缩串行尾部 |
| *Why Do Multi-Agent LLM Systems Fail?*（Cemri et al., arXiv:2503.13657, MAST） | 14 种失败模式分三类：系统设计、智能体间错位、任务验证；验证缺位是主因之一 | 坚持确定性证据护栏、trace/正确性审计、Reviewer fail-closed、独立审计脚本；本轮补齐 `task_skip` 依赖统计与未知 guard 等级处理 |
| *Efficiency in LLM Multi-Agent Systems: A Survey*（Li et al., 2026, Preprints 202609.1639） | 工作图/依赖调度、token 预算、上下文压缩、路由与并发控制是 MAS 效率主抓手 | 减少无用上下文（剔除 `entities`、懒加载 brief）、缓存 links/探针、自适应合批与线程池并发 |
| *A Systematic Survey of Automatic Multi-Agent System Optimization*（OpenReview, 2025） | 结构剪枝与 prompt token 累计是优化目标；复合奖励过滤无关历史 | Diagnoser 紧凑表格上下文、单轮模板缓存、限制追问轮次避免空转调用 |
| *Token Optimization and Context Window Management in Multi-Agent AI Workflows*（Shamay, arXiv:2608.17188, 2026） | 多智能体受 token 成本、延迟和上下文质量共同约束 | 小模型只做定级/分组，摘要与命令模板确定性生成；Retry/追问预算收紧 |
| vLLM PagedAttention（Kwon et al., SOSP 2023）与 SGLang RadixAttention | 分页 KV 管理 + 自动前缀缓存可复用公共前缀；连续批处理提升吞吐 | 服务端开启 `--enable-prefix-caching`；请求层系统提示词/模板保持稳定、线程局部 HTTP Session 保活 |
| *AI Infrastructure Optimizations for Agentic LLM Workflows*（Lin, 2026 survey） | Agentic workload 与常规服务差异大，调度/队列/KV 需面向 agent 优化 | AIOS FIFO 自适应合批（4ms 安静窗口、16 批上限、20ms 截止）+ 异常快速失败唤醒；Hive 网关队列 FIFO/backlog 修复 |
| vLLM 结构化输出/Guided decoding 实测资料（<https://docs.vllm.com.cn/> 等） | Schema 约束可消灭非法 JSON，但复杂 schema/guided decoding 可能显著变慢 | 保持“紧凑模板 + pydantic 校验重试”默认路径，`SD_STRICT_JSON=1` 仅作 A/B；模板字符串按模型缓存 |

说明：文献给出方向性依据；本项目未在真实 GPU 上对上述改动做模型级 A/B，性能数字应以目标硬件重跑为准。

## 4. 性能瓶颈剖析

基于归档 trace（Qwen3-8B 时期）与本地离线实测：

- 真实模型链路：4 路 Analyst 模型调用占端到端约 95%–98%；Deterministic Diagnoser 已可跳过模型（约 1ms），退回模型时 Diagnoser 约 0.95s；Reviewer guard 约 20ms；Reporter 接近 0ms。
- 无 GPU/离线链路：主要固定开销在 Reviewer 每条命令启动一次 `sysprobe guard` 子进程与 trace flush；编排层 Python 耗时仅毫秒级。
- 结论：模型推理是主瓶颈，但串行尾部（guard、Diagnoser 重试/追问、brief 预取、AIOS 批窗口）与 token 输入是当前代码可控的主要空间；不为 Python 层做高风险重写。

## 5. 本轮优化清单

### SysDoctor

| 改动 | 位置 | 收益/说明 |
|---|---|---|
| 默认确定性 Planner 不再高频调用 `client.brief()`，模型规划模式按需懒加载；错误字典按失败处理并记 `plan_brief_failed` | `sysdoctor_core/orchestrator.py`、`agents/planner/entry.py` | 去掉关键路径上一次无用探针子进程；LLM 模式行为不变 |
| Reviewer guard 命令去重 + 线程池 4→8；空/畸形命令丢弃；未知等级 fail-closed；单条异常隔离 | `agents/reviewer/entry.py` | 5 条命令由 4+1 两波变一波（测试用 Barrier 强制 5 并发）；重复命令只起一次子进程；安全语义更严格 |
| Diagnoser 的 `_entity_links` 每次诊断只算一次并复用；最后一轮不再发起无用追问；追问预算 2；忽略 `devin-remote/sudo` 通用 unit 并让 `_suggest_actions` 优先用 `comm`；根因合并后重映射/过滤 action | `agents/diagnoser/entry.py` | 去掉重复计算与最后一轮空转追问；减少噪音误合并；建议命令不再指向 `devin-remote`；防止悬空 action |
| Analyst 同参数追问复用探针缓存（每个 task 开始时清空，失败结果不缓存不命中旧值，上限 8）；模型输入视图剔除 `entities` | `sysdoctor_core/base.py` | 追问避免重复采集（resource 可省 ~500ms），同时避免跨任务脏数据；减少 prefill token |
| Reporter summary 单次计算 | `agents/reporter/entry.py` | 去掉重复渲染 |
| LLM 线程局部 Session 保活 + JSON 模板 `lru_cache` + Qwen3.5 不追加 `/no_think` | `sysdoctor_core/llm.py` | 减少连接建立与模板序列化开销；适配新模型 |
| `task_skip` 视为依赖与区间终态；`analyze_trace` 纯函数去重 | `sysdoctor_core/trace_eval.py` | 修复软依赖链路误报依赖违例与 skipped 区间显示 |

### AIOS / Cerebrum

| 改动 | 位置 | 收益/说明 |
|---|---|---|
| FIFO 调度自适应合批：先等首条，之后最多等 4ms 安静窗口 / 满 16 条 / 到 20ms 截止即发车 | `AIOS/aios/scheduler/fifo_scheduler.py` | 本地微基准确认孤立请求由约 20ms 降至 4.5ms；4 路突发仍一次成批 |
| 单一/批量执行异常时写入错误终态并最后 `event.set()`；修正成功路径事件先于 status/end_time 置位的竞态（FIFO 与 RR） | `fifo_scheduler.py`、`rr_scheduler.py` | 修复调用线程永久阻塞与成功路径被上层误判未完成而重复执行 |
| `stop()` 先快照 pending 批次再 `shutdown(cancel_futures=True)`，对取消批写 error 并唤醒；`start()` 可重建线程池 | `fifo_scheduler.py` | 修复 stop 导致 `/query` 线程永久挂起与 stop 后不可重启 |
| `error/failed` 作为 syscall 终态；`suspend` 保留重入队语义 | `AIOS/aios/syscall/syscall.py` | 修复失败后无限重新入队，同时不破坏 RR + context manager 的时间片续传 |
| 修复失败组分派误把 syscall 对象当 `(idx, syscall)` 解包；已设置 event 的 syscall 不覆盖 | `AIOS/aios/llm_core/adapter.py` | 消除二次异常与重复写响应 |
| ToolManager 执行移出全局锁 + `finally` 清理冲突表 | `AIOS/aios/tool/manager.py` | 不同工具并发执行；异常不再永久禁用工具 |
| `communication.post` 读取 `kernel.timeout` 并设置 requests 超时 | `Cerebrum/cerebrum/utils/communication.py` | 内核挂死时客户端不再无限等待 |
| 首轮合并的 LLM 链路体检入口（feature/kiepei） | `sysdoctor_core/llm_probe.py` 等 | 三层 PASS/FAIL/SKIP 诊断与 CI 入口 |

### Hive

| 改动 | 位置 | 收益/说明 |
|---|---|---|
| 被在飞上限挡住的批按 `reversed` 顺序放回队首 | `hive/hive/gateway/queue.py` | 修复 `[A,B,C]` 重排成 `[C,B,A]` 的 FIFO 破坏 |
| GatewayServer / MockServer `request_queue_size=128` | `hive/hive/gateway/server.py`、`bench/mock_server.py` | 避免默认 backlog=5 在并发建连时造成重传 |

### 模型与配置

- 新增 `sysdoctor/profiles/serve_qwen35_vllm.sh`；`serve_qwen3_vllm.sh` 标注为历史回退；
- `.cnb.yml`、`hive/hive/adapters/aios.py` 默认模型更新为 Qwen3.5-9B 对应名称；
- README、IMPLEMENTATION、SUBMISSION、AI-USAGE 更新模型与回退说明，并标注归档性能数据为 Qwen3-8B 时期。

## 6. 验证结果（本地实际执行）

| 检查 | 结果 |
|---|---|
| `.venv/bin/python -m pytest sysdoctor/tests -q` | **133 passed**（含新增 `test_optimizations.py` 等回归测试） |
| `.venv/bin/python -m pytest hive/tests -q` | **142 passed** |
| AIOS 调度器微基准（临时渲染配置、纯内存 fake） | 孤立请求合批延迟 4.5ms < 12ms；4 突发一次合批；成功路径 `event.set()` 时 status 已为 done 且 end_time 已写；单/批异常与 `stop()` 取消排队批均唤醒 `event` 且状态为 `error`；stop→start 可重建线程池 |
| `sysdoctor/eval/run_offline_demo.py` | 状态 ok，全部赛题检查与正确性审计 PASS，端到端约 5ms |
| Rust 探针 / 真实 GPU benchmark | **未执行**：本机无 cargo/nvidia-smi，无在线 AIOS/vLLM；`run_scenario_matrix.py` 在无模型环境下所有 Analyst 失败属预期，不代表代码回归 |

### 6.1 独立审查复核

完成后由 4 个独立审查子智能体分别复核 SysDoctor、AIOS/Hive、模型/文档与测试质量，已采纳并修复：

- Analyst 探针缓存跨 task 残留 / 失败后命中旧值 → 每 task 清空、失败 `pop`；
- `_suggest_actions` 之前优先 `unit` 导致生成 `systemctl status devin-remote` → 改为优先 `comm` 并过滤通用 unit；
- Planner 懒加载 brief 时 `{"error": ...}` 会被当概况送入模型 → 显式判错并记录 `plan_brief_failed`；
- AIOS 成功路径事件先于状态写入的竞态、`stop()` 取消批不唤醒、stop 后不可重启、RR 同类顺序问题、`suspend` 语义误伤 → 全部修复；
- 测试稳定性：Reviewer 并发改用 Barrier 强制 5 路并发、去重测试改用集合断言、补充探针缓存负例、brief 显式/错误分支、links 只算一次、contract cache omit、Qwen3.5 `/no_think` 边界；
- 文档：明确标注 Qwen3.5 默认配置尚未 GPU 复测、归档数据基于 Qwen3-8B；补充回退脚本版本/模型名注意事项、云端思考模式限制与 CUDA compat 路径处理。

## 7. 后续 GPU 验证清单

1. 在 T4 上用 vLLM 0.35.0 启动 `serve_qwen35_vllm.sh`，确认 SM75 上 GDN Triton 内核与 W4A16 可正常生成（若失败回退 Qwen3.5-4B 或 `serve_qwen3_vllm.sh`）；
2. 重跑 `sysdoctor/eval/benchmark_parallel.py`（实时/固定回放本场景各 3 轮）并更新 `runs/` 归档与 README 数字；
3. 重跑 `run_scenario_matrix.py`（需要在线模型）验证 5/5；
4. 运行 `eval/check_llm_chain.py --kernel-url ...` 核对三层链路与耗时对比；
5. 若继续优化 GPU 阶段：评估前缀缓存命中率（`vllm:prefix_cache_hits_total`）、Analyst 并发批调度与 Qwen3.5 非思考模板输出 token 分布；
6. Hive 准入默认阈值（`max_inflight=12` / `min_free_kv_blocks=299` / `total_kv_blocks=2987`）来自 Qwen3-8B GPTQ-Int4 的 T4 扫描，切换 Qwen3.5-9B 后应重新扫描并更新。
