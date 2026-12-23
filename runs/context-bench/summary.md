# 上下文工程离线微基准（Round 4）

- 生成时间（UTC）：`2026-12-23T07:36:30.083437+00:00`
- 打包实现：`AnalystAgent.pack_context`
- 合成负载：25 条探针项（异常故意置于末尾 ['proc:9901', 'proc:9902', 'proc:9903']），原始 `5825` chars（约 `1456` est tokens）

## 1. 旧版顺序截断 vs `pack_context`（末尾异常召回率）

| 预算 (chars) | 旧版 chars / 召回率 | 新版 chars / 节省 / 召回率 | 新版 est tokens |
|---:|---|---|---:|
| 1200 | 1341 / **0%** (0/3) | 1272 / 78.2% / **100%** (3/3) | 351 |
| 2000 | 2046 / **0%** (0/3) | 2212 / 62.0% / **100%** (3/3) | 586 |
| 3500 | 3456 / **0%** (0/3) | 3623 / 37.8% / **100%** (3/3) | 938 |
| 6000 | 5930 / **100%** (3/3) | 5930 / -1.8% / **100%** (3/3) | 1506 |

## 2. 真实归档回放（`runs/live-fixture/log.json`）

- 原始 `15928` chars（`3982` est tokens）→ 打包后 `2058` chars（`544` est tokens），节省 **87.1%**
- 异常召回率：**100%**（1/1）

## 3. Wave-1 四路共享 KV 前缀占比

- 字节级最长公共前缀（LCP）：**430 chars / 880 bytes**

| Analyst | 总字符 | 总字节 | 共享前缀字节占比 |
|---|---:|---:|---:|
| `resource` | 601 | 1207 | **72.9%** |
| `storage` | 600 | 1204 | **73.1%** |
| `network` | 617 | 1245 | **70.7%** |
| `log` | 593 | 1261 | **69.8%** |

## 4. 多轮轨迹压缩（ACON / AgentDiet 风格）

- 实现：`sessions.compact_trajectory_with_stats`
- 原始 `4746` chars（`1628` est tokens）→ 压缩后 `719` chars（`324` est tokens），节省 **84.8%**

## 复现命令

```bash
python sysdoctor/eval/bench_context_engineering.py --out-dir runs/context-bench
```
