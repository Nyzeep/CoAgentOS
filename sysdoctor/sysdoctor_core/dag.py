"""
DAG（有向无环图）调度 —— 决定"哪些任务可以同时跑、哪些必须等"。

DAG 是什么：把任务画成点，把"B 必须等 A 做完"画成 A→B 的箭头。
    只要图里没有环（没有 A→B→A 这种循环等待），
    就一定能排出一个执行顺序，也就永远不会死锁。

本文件提供两个函数：
    validate(tasks, known_caps)  检查计划合不合法（能力对不对、依赖存不存在、有没有环）
    run_dag(...)                 按依赖关系执行，无依赖的自动并行

为什么用线程而不是 asyncio：
    上游 SDK 用的是同步的 requests，整套调用都是阻塞式的。
    改成异步要重写所有调用链，风险远大于收益；
    而这里真正的瓶颈是模型推理（秒级），线程的调度开销可以忽略。
"""

from collections import deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

# deque：双端队列，从左边弹出的时间复杂度是 O(1)（普通 list 从头部 pop 是 O(n)）。
# ThreadPoolExecutor：线程池，submit 提交任务，用多少线程由构造参数决定。
# wait：等一批 future 里的任意一个完成，配合 FIRST_COMPLETED 用。

# 任务的三种"终态"。进入终态就不会再变化，下游可以据此判断"上游是否结束"。
# frozenset = 不可变集合（首次讲解见 tests/test_core.py 里 CAPS 的注释）：
# 常量放在这里就不该被改，用不可变类型能在手滑修改的那一行直接报错。
TERMINAL = frozenset({"done", "failed", "skipped"})


def validate(tasks: dict, known_caps: frozenset | set) -> list[str]:
    """检查一份计划是否合法，返回错误列表（空列表 = 合法）。

    tasks      : 任务字典，形如 {任务id: {"capability": ..., "depends_on": [...], ...}}
    known_caps : 允许的能力标签集合，本项目就是 {"cpu_mem", "disk", "network", "log"}

    检查三件事，全部是确定性规则，不涉及模型：
        1. 能力标签是不是认识的
        2. 依赖的任务是否存在（防止依赖一个不存在的 id，永远等下去）
        3. 依赖关系有没有环（有环 = 死锁，必须提前拦掉）

    顺便认一下函数签名：冒号后面的是**类型注解**，相当于说明书，
    Python 运行时不会检查（传错类型不会在这行报错，只会到用的时候才炸）。
        tasks: dict            → 期望传一个字典
        frozenset | set        → 两种类型都接受，竖线读作"或"
        -> list[str]           → 返回一个字符串列表
    """
    errors: list[str] = []

    # 第 1 项：能力校验
    for tid, task in tasks.items():
        if task.get("capability") not in known_caps:
            errors.append(f"{tid}: 未知能力 {task.get('capability')}")

    # 第 2 项：依赖存在性校验
    for tid, task in tasks.items():
        for dep in task.get("depends_on", []):
            if dep not in tasks:
                errors.append(f"{tid}: 依赖 {dep} 不存在")
            elif dep == tid:
                errors.append(f"{tid}: 依赖了自己")

    # 有错误就别往下算了，环检测的前提是图本身合法
    if errors:
        return errors

    # 第 3 项：环检测，用 Kahn 算法（拓扑排序）
    #
    # 思路：反复找出"入度为 0"的点（没人挡着它），把它删掉，
    # 同时把它指向的点的入度减 1。删到最后如果还有剩下的点，
    # 说明它们互相挡着，也就是有环。
    indegree = {tid: len(task.get("depends_on", [])) for tid, task in tasks.items()}
    # indegree（入度）= 有多少个任务挡在我前面

    children: dict[str, list[str]] = {tid: [] for tid in tasks}
    for tid, task in tasks.items():
        for dep in task.get("depends_on", []):
            children[dep].append(tid)   # 反向建表：我做完之后，谁能开始

    queue_ready = deque(tid for tid, deg in indegree.items() if deg == 0)
    resolved = 0

    while queue_ready:
        current = queue_ready.popleft()   # 取出一个"可以开始了"的任务
        resolved += 1
        for child in children[current]:
            indegree[child] -= 1          # 我完成了，挡着孩子的少一个
            if indegree[child] == 0:
                queue_ready.append(child)

    if resolved != len(tasks):
        # 无法全部弹出，剩下的必然互相等待
        return ["依赖关系有环，会导致死锁"]

    return []


def run_dag(
    tasks: dict,
    execute,
    bus=None,
    max_parallel: int = 4,
    known_caps: frozenset | set = frozenset(),
) -> dict:
    """按依赖关系执行所有任务，返回每个任务的最终状态。

    tasks        : 任务字典，见 validate 的说明；
                   可选字段 "hard": True 表示"上游失败就别做了"
    execute      : 执行函数，签名 execute(task) -> dict
                   返回 {"status": "ok" | "failed" | "wait",
                         "add_deps": [...]}（"wait" 表示要临时加依赖）
    bus          : 消息总线，只用来写 trace，可以不传
    max_parallel : 同时最多跑几个任务
    known_caps   : 动态加依赖后要重新校验，需要它

    返回 : {任务id: "done" | "failed" | "skipped"}
    """
    problems = validate(tasks, known_caps) if known_caps else []
    if problems:
        raise ValueError(f"计划不合法：{problems}")

    def log(event: str, **kw) -> None:
        """写 trace 的小包装，bus 没传时什么都不做。

        **kw 表示"调用时多写的关键字参数，全部打包成一个字典"。
        所以 log("task_end", task=tid) 进到这里时 kw 就是 {"task": tid}，
        再原样转交给 bus.log。

        这是**闭包**：内部函数直接用了外面的 bus 变量，不用把它当参数传进来。
        Python 允许内层函数读外层变量，所以 bus 虽然没写在参数里，这里也能用。
        """
        if bus is not None:
            bus.log(event, **kw)

    state = {tid: "pending" for tid in tasks}

    def runner(task: dict) -> dict:
        """在线程池里执行单个任务。

        task_start 特意写在**线程内部**而不是提交时：
        线程池有上限，提交后可能要排队。如果在提交时记录开始时间，
        甘特图上会把"排队时间"也算成"执行时间"，
        画出来就不准了（答辩时评委一眼能看出来）。
        """
        log("task_start", task=task["id"], deps=list(task.get("depends_on", [])))
        try:
            result = execute(task)
        except Exception as exc:
            # 单个任务失败不能带崩整个流程，转成失败结果继续跑
            result = {"status": "failed", "error": str(exc)[:200]}

        # task_end 必须在 worker 内、execute 返回后立刻记录。
        # 若等调度线程处理 future 再写，下一个任务可能已经在空出的 worker 上
        # 开始几十微秒，trace 会把串行执行误判成峰值并发 2。
        if result.get("status") != "wait":
            log("task_end", task=task["id"], state="done" if result.get("status") == "ok" else "failed")
        return result

    # with 保证离开这个代码块时线程池一定被关闭（中途抛异常也会关），
    # 否则池里的线程会一直挂着，进程退不干净。
    with ThreadPoolExecutor(max_workers=max_parallel) as pool:
        running: dict = {}   # future -> 任务id

        while True:
            # ── 反复扫描，把能跑的都提交上去 ──
            # 为什么用 while changed 而不是扫一遍：
            # 某个任务变成 skipped 之后，它的下游可能立刻满足条件，
            # 所以每改一次状态就要重新扫一遍，直到没有新的可跑任务。
            changed = True
            while changed:
                changed = False
                for tid, task in tasks.items():
                    if state[tid] != "pending":
                        continue

                    deps = task.get("depends_on", [])

                    # 条件一：所有依赖都进入终态（成功/失败/跳过都算结束）
                    if any(state[d] not in TERMINAL for d in deps):
                        continue

                    # 条件二：硬依赖必须有成功的。失败就跳过本任务。
                    # 软依赖（默认）允许"上游失败但我照跑"，
                    # 例如报告节点即使审查没通过也要出一份带标注的报告。
                    if task.get("hard") and any(state[d] != "done" for d in deps):
                        state[tid] = "skipped"
                        log("task_skip", task=tid)
                        changed = True
                        continue

                    # 条件都满足，提交执行
                    state[tid] = "running"
                    # {**task, "id": tid} 是字典解包：先把 task 里的键值全摊开，
                    # 再用后面的 "id" 覆盖或补上。等于"复制一份再补个字段"，
                    # 但不会改动原来的 task（下面还要按 tid 回头查它）。
                    # 外面用 submit 返回的 future 当键、tid 当值，
                    # 是为了等会儿谁先完成就能反查出是哪个任务。
                    running[pool.submit(runner, {**task, "id": tid})] = tid

            if not running:
                # 没有在跑的，也没有能跑的：要么全结束了，要么剩下的永远等不到
                break

            # ── 等任意一个完成，处理结果 ──
            finished, _ = wait(running.keys(), return_when=FIRST_COMPLETED)
            # FIRST_COMPLETED：谁先完成就先处理谁，不用等整批。
            # 这保证了"依赖 A 的任务"能在 A 完成的瞬间就开始，而不是等所有人。

            for future in finished:
                tid = running.pop(future)
                result = future.result()

                if result.get("status") == "wait":
                    # 动态加依赖：执行过程中发现自己还缺前置条件。
                    # 典型场景：日志分析发现可疑进程，需要先查资源才知道是谁。
                    extra = result.get("add_deps", [])
                    tasks[tid]["depends_on"] = tasks[tid].get("depends_on", []) + extra

                    if known_caps and validate(tasks, known_caps):
                        # 加完发现计划不合法（比如依赖成环），撤销这次追加，
                        # 把任务标为失败，避免整个流程卡死。
                        tasks[tid]["depends_on"] = [
                            d for d in tasks[tid]["depends_on"] if d not in extra
                        ]
                        state[tid] = "failed"
                    else:
                        state[tid] = "pending"   # 退回待执行，等新依赖完成

                else:
                    state[tid] = "done" if result.get("status") == "ok" else "failed"


    return state
