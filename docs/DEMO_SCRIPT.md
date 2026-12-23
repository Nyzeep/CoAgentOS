# SysDoctor 演示脚本

目标时长约 4 分钟。演示重点是让观众看到：真实故障不是文本编造、四个巡检方向确实并行、报告里的每个结论都有证据、健康主机不会被硬编出故障。

## 0. 录制前准备

```bash
uv sync
cd sysprobe-rs && cargo build --release --locked && cd ..
python3 sysdoctor/scenarios/composed_fault.py stop 2>/dev/null || true
```

确认模型服务和 AIOS 已启动。镜头可以先扫过两个终端：一个是 vLLM，一个是 AIOS runtime。

## 1. 开场，20 秒

画面停在仓库根目录 README。

建议口述：

> 这是一个运行在 Linux 和 AIOS 上的多智能体巡检系统。用户只输入一句“服务很慢、偶尔 502”，系统会把问题拆成资源、磁盘、网络、日志四个方向并行检查，再把跨域证据合并成一份可追溯报告。接下来先用真实用户态故障注入演示。

同时翻到 `docs/SUBMISSION.md` 的架构能力表，不要逐字读。

## 2. 注入真实故障，40 秒

终端执行：

```bash
python3 sysdoctor/scenarios/composed_fault.py start
python3 sysdoctor/scenarios/composed_fault.py status
```

建议口述：

> 注入的不是静态文本，而是一个真实运行的 demo-svc。它持续占用 CPU，监听端口并保留断开的连接形成 CLOSE_WAIT；数据目录在小型 ext4 loop 挂载里，挂载被写满；服务还会持续写错误日志。status 里能看到进程、CLOSE_WAIT 和磁盘占用。

如果现场时间充裕，可以补一句：仓库里还保留了固定回放输入。回放不是为了“造假”，而是为了让串行和并行看到完全相同输入；实时模式则会每次重新采集。

## 3. 正式串/并行测量，70 秒

终端执行：

```bash
PID=$(python3 -c 'import json; print(json.load(open("/tmp/sysdoctor-composed-fault/scenario.json"))["pid"])')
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

等待时口述：

> 串行和并行交替执行，避免缓存变热只偏向其中一组。每轮除了计时，还会检查根因引用、证据白名单、关键证据覆盖和命令风险。

结束后打开 `runs/sysdoctor-live-direct/benchmark.md`，重点指三行：serial 平均、parallel 平均、正确轮次。

## 4. 看见并行波次，40 秒

打开：

```text
runs/sysdoctor-live-direct/serial-vs-parallel.svg
```

建议口述：

> 这张图把串行和并行放在同一条时间轴上，数据直接来自 trace.jsonl，不是事后手绘。上面是四个 Analyst 依次执行，下面是它们在同一波次重叠执行；虚线是并行完成时刻。可以看到节省时间主要来自分析波次，后面的诊断、审查、报告仍然按依赖顺序收尾。

如果需要单轮或消息级细节，再打开同目录的 parallel1.trace.svg 和 parallel1.trace.md。

## 5. 打开最终报告，45 秒

打开：

```text
runs/sysdoctor-live-direct/report.md
```

建议口述：

> 报告把同一个 demo-svc 的资源耗尽、连接积压、磁盘压力和错误爆发合并成一个复合根因。模型服务自身的高 CPU 没有跨域证据支撑，只放在“其他观察”，不会和主根因并列。每条根因都引用上游 finding，每个 finding 又能回到 sysprobe 证据 id。建议命令只来自证据模板，并经过 Reviewer 的风险标注；这些命令只是建议，没有在流程中执行。

重点停在“根因与证据”和“建议操作”两节。

## 6. 多场景与健康负对照，45 秒

终端执行或直接打开已有结果：

```bash
uv run python sysdoctor/eval/run_scenario_matrix.py --out-dir runs/scenario-matrix
cat runs/scenario-matrix/matrix.md
```

建议口述：

> 除了组合故障，还验证了 CPU+日志、磁盘+日志、网络+日志三个隔离场景。最重要的是 normal 负对照：没有异常时，系统应该明确报告没有发现异常，而不是为了像一份诊断报告而编造根因。

打开 `runs/scenario-matrix/normal/report.md`，停在“未发现需要处理的异常”。

## 7. 收尾，20 秒

清理故障现场：

```bash
python3 sysdoctor/scenarios/composed_fault.py stop
```

建议口述：

> 这个系统的关键不是让模型自由写运维结论，而是把采集、证据校验、并行调度和报告渲染拆开。模型只做适合它的语义判断，事实和命令由可复查的确定性代码约束。仓库里保留了实时证据、固定回放输入、trace、报告、single-agent 对照和多场景矩阵，可以逐层复查。

## 录制注意

如需更新固定回放对照，演示结束后可执行 `python3 sysdoctor/scenarios/composed_fault.py record --out runs/live-fixture --since 5m`，再按 README 的回放命令重新测量；不要因为回放更方便就把它说成正发生着的实时采集。

- 不要展示任何 Token、私钥或本机不想公开的路径。
- 如果正式测量现场波动，不要剪掉失败轮次后假装没有发生；应说明原因并重新跑完整命令。
- 视频里不需要读完报告，重点让观众记住“并行时间线”和“证据可追溯”两个画面。
