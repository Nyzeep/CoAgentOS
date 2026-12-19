"""
智能体基类 —— 把"收到一封信之后要做的事"固定成一条流水线。

为什么需要这个文件：
    9 个智能体的业务各不相同，但"收信 → 干活 → 写黑板 → 回信"这套动作完全一样。
    如果每个 agent 各写一遍，最先出错的永远是**顺序**：
    有人先回信再写黑板，对方收到消息去查结果，读到 None，
    报一个和真实原因毫无关系的错，而且要复现几十次才碰上一次。

这个文件**只决定顺序，不决定业务**：
    BaseAgent    收信循环 + 异常兜底 + 黑板/回信顺序
    AnalystAgent 在流水线上加三步：调探针、调模型、校验证据

依赖方向（全是"唯一入口"，base 只做编排，不重复实现任何一层的能力）：
    base.py → bus.py                   通信
            → llm.py                   调模型
            → schemas.py               数据格式
            → tools/sysprobe/client.py 调探针

两条必须记住的约定：
    1. 有 task_id 的结果进黑板，回信只带状态；没有 task_id 的（ask 追问）直接回信。
       理由：黑板存在的意义是"正文只写一次"，回信里再抄一遍等于白烧上下文。
    2. handle() 里抛出的异常必须在这里吃掉，转成 status="failed" 照常回信。
       理由：serve() 是死循环，一次未捕获异常会让这个 agent 永远不再收信；
       上游的 ask() 全部等到超时，日志里只剩 TimeoutError，看不到真正的原因。
"""

import json
import os
import threading
from typing import Any, ClassVar

# json：标准库，把探针输出的字典转成文本塞进提示词。
# 这里不用 pydantic 的 model_dump_json，因为探针输出本来就是普通 dict，没有模型类。
#
# os：标准库，这里只用到一个常量 os.devnull。
# 它的值是 "/dev/null"（Windows 上是 "nul"），写进去的东西直接丢弃。
#
# threading：标准库，把 serve() 放进独立线程。
# 为什么必须开线程：serve() 里的 recv() 是阻塞调用，
# 主线程一旦进去就再也做不了别的事，而总控还要同时拉起 9 个 agent。

from sysdoctor_core.bus import Bus, Msg
# Bus：消息总线 + 黑板 + trace；Msg：一封信。
# base 只用 bus 的 6 个方法：register / recv / put_result / reply / send / log。

from sysdoctor_core.llm import chat_json
# chat_json：调模型并把输出校验成 pydantic 对象。
# base 绝不自己发 HTTP，这样将来换模型、换部署方式，这个文件一行都不用改。

from sysdoctor_core.schemas import MAX_ANALYSIS_ITEMS, Answer, Cap, Finding, Findings, SeverityReport
# Cap：4 种能力标签的 Literal 类型，Analyst 子类用它声明自己是哪个工种。
# Finding / Findings：Analyst 的产出格式，证据校验要改的正是它的字段。
# Answer：追问时的短回答格式；追问也必须走同一个证据白名单。

from tools.sysprobe import client
# client：Rust 探针的唯一入口。
# base 绝不自己 subprocess：二进制不存在、超时、输出不是 JSON 这三种失败，
# 在 client 里已经统一变成 {"error": ...} 了，这里只需要判断有没有 error。

# ── 内部哨兵消息 ──────────────────────────────────────────────────
#
# 用来叫停 serve() 的死循环。为什么不直接用一个 threading.Event？
# 因为线程可能正卡在 recv() 上，Event.set() 叫不醒一个阻塞中的队列 get()，
# 只有往收件箱里塞一条消息，recv() 才会返回。
#
# 两个下划线是约定：其他模块不该构造它，只通过 agent.stop() 触发。
_STOP_KIND = "__stop__"

# ── Analyst 允许从消息正文里透传给探针的参数 ─────────────────────
#
# 为什么要有白名单：client.probe() 会拒收不认识的参数（返回 {"error": ...}）。
# 如果写 **msg.body 全量透传，上游多塞一个 "task_id" 就会让整次采集失败，
# 而错误信息是"不支持的参数 ['task_id']"，非常容易误判成探针坏了。
_ANALYST_ARGS = ("target", "since")


# ── 顺便认一下类（第一次读面向对象代码的话先看这段） ──
#
# class 只是"图纸"，不会真的产生一个智能体；
# 写了 BaseAgent(bus, "x") 才按这张图纸造出一个**实例**，图纸可以造很多份。
#
# 类里每个方法的第一个参数都叫 self，它指的是"由这张图纸造出来的那个实例自己"。
# 你写 agent.start() 时，Python 会自动把 agent 塞给 self，
# 所以定义时要写出来，调用时不用传。
#
# self.xxx = yyy 的意思是"把 yyy 存到这个实例身上"。
# 只有存到 self 上，同一个对象的其他方法（比如 serve 里）才能用 self.bus 取到它；
# 如果只写 bus = bus，函数一返回这个变量就没了，别的函数根本看不见。
class BaseAgent:
    """智能体基类。子类只需要实现 handle()。

    它代表系统里"一个能收信的线程"，由总控入口创建并 start()，不自己决定生死。
    产出：往黑板写结果、往对方收件箱回信、往 trace 写事件。
    消费：Planner 派的 task、Diagnoser 发的 ask（后续阶段）。
    """

    def __init__(self, name: str, bus: Bus | None = None, *, timeout: float = 120.0) -> None:
        """
        name    : 智能体名字，必须唯一。它同时是收件箱的键，
                  也是 trace 里的 frm/to、内核记账用的 agent_name
        bus     : 整个进程共用的那一个总线实例，由总控创建。
                  可以不传——AIOS 的 run-agent 加载智能体时只会传一个名字
                  （见 Cerebrum 的 AgentRunner：agent_class(agent_name)），
                  单独跑一个智能体时没有总线，就用一个写往 /dev/null 的空总线顶替
        timeout : 等回复的上限秒数（本类里只用于给子类参考，
                  实际阻塞等待发生在 ask() 的调用方）。
                  默认 120 与 llm.chat_json 的默认超时对齐，
                  避免"模型还没答完，消息已经超时"这种必然发生的错配

        参数顺序是 name 在前、bus 在后，就是为了迁就 AIOS 的调用方式；
        我们自己创建时写 BaseAgent("storage_analyst", bus) 即可。

        签名里的那个 * 是个分隔符：它**后面的**参数（这里只有 timeout）
        只能写成 timeout=60 传，不能按位置传。
        好处是以后加参数时，不会有人把第三个位置参数错当成别的东西，
        也让调用处一眼能看出"这几个参数是选项，不是必填数据"。

        类型注解 Bus | None 读作"Bus 或者 None"，None 就是"没有"。
        Python 3.10 之前要写 Optional[Bus]，现在竖线更直观。
        """
        self.name = name

        # bus 为空时建一个"黑洞总线"：消息发进去就没了，也不会写 trace 文件。
        # 为什么用 os.devnull 而不是 None：
        # 后面的 register()/send()/log() 都假设 self.bus 一定能用，
        # 如果允许 None，每个调用点都要先判空，代码会被 if 撑满。
        self.bus = bus if bus is not None else Bus(os.devnull)

        # 把超时也存到实例上，子类需要时直接 self.timeout。
        self.timeout = timeout

        # 必须在这里注册，不能等到 start()：
        # register 负责建收件箱队列。晚注册的话，早到的消息会先被
        # send() 里的 setdefault 塞进一个临时队列，agent 真正开始跑时
        # recv() 拿的是另一个队列，那条消息就永远读不到了。
        self.bus.register(name)

        # 记住线程对象，为了让 start() 幂等、让 stop() 能 join。
        # 初值 None 表示"还没启动过"。
        self._thread: threading.Thread | None = None

    # ── 生命周期 ──────────────────────────────────────────────────

    def start(self) -> threading.Thread:
        """启动收信线程并立即返回。

        返回 : 线程对象（已在运行），方便测试里 join
        失败 : 只有一种情况会重复，就是同一实例重复 start()，
               此时直接返回已有线程，不会再起第二个
        """
        if self._thread is not None and self._thread.is_alive():
            # 幂等：两个线程抢同一个收件箱会让消息乱序，而且 trace 里会出现
            # 两条 agent_start，排查时非常迷惑。
            return self._thread

        thread = threading.Thread(target=self.serve, name=self.name, daemon=True)
        # daemon=True：总控结束时不必逐个 join，主进程能正常退出。
        # 代价是进程退出时线程可能被硬切断，所以正常流程必须显式 stop()。
        self._thread = thread
        thread.start()

        self.bus.log("agent_start", name=self.name)
        return thread

    def stop(self, wait: float = 2.0) -> None:
        """请求本 agent 退出，并最多等 wait 秒。

        wait : 等线程退出的秒数。用有限等待而不是无限 join，
               是为了避免在 handle() 内部调用 stop() 时把自己锁死
        """
        # 给自己发一条哨兵消息。它排在已有任务之后，
        # 所以是"把手上的活干完再退出"，不会丢掉已经派下来的任务。
        self.bus.send(Msg(self.name, self.name, _STOP_KIND, {}))

        if self._thread is not None:
            self._thread.join(timeout=wait)
            # join 有超时：线程若正卡在一次模型调用里，最多等 wait 秒就放手。

    def serve(self) -> None:
        """收信主循环。跑在独立线程里，直到收到哨兵消息才返回。

        返回 : 无
        失败 : 不向外抛异常。单条消息处理失败由 _run_task 兜住，
               循环本身只可能因为哨兵消息结束
        """
        while True:
            # 不传 timeout = 永久阻塞。空闲的 agent 不占 CPU，
            # 也不会因为"等了很久没消息"就自己退出。
            msg = self.bus.recv(self.name)

            if msg.kind == _STOP_KIND:
                break

            self._run_task(msg)

        self.bus.log("agent_stop", name=self.name)

    # ── 一条消息的流水线 ──────────────────────────────────────────

    def _run_task(self, msg: Msg) -> None:
        """处理一条消息：干活 → 写黑板 → 回信 → 记 trace。

        msg : 从收件箱取出的原始消息

        顺序是这个方法存在的全部理由，改动前先想清楚谁会读到空结果。
        """
        self.bus.log("task_start", id=msg.id, frm=msg.sender, kind=msg.kind)

        # body 理论上是 dict，但外部调用方可能传错。取 task_id 用 .get，
        # 拿不到就当"不是任务消息"，走"直接回信"的分支。
        task_id = msg.body.get("task_id") if isinstance(msg.body, dict) else None

        try:
            result = self.handle(msg)
        except Exception as exc:
            # 这里是全系统唯一兜底的地方。子类内部不再各自 try，
            # 否则同一段错误会被包三层，trace 里看不出真实原因。
            result = {"status": "failed", "need": f"处理失败：{exc}"[:300]}
            self.bus.log("task_error", id=msg.id, kind=msg.kind, err=str(exc)[:300])

        if not isinstance(result, dict):
            # 子类返回了模型对象或 None 之类。宁可报一个明确的错，
            # 也不要让 put_result 存进去一个下游解析不了的东西。
            result = {
                "status": "failed",
                "need": f"handle() 必须返回 dict，实际是 {type(result).__name__}",
            }

        if task_id:
            # 固定顺序：先进黑板，再回信。
            # 反过来时，对方的 ask() 一返回就去 get_result，
            # 拿到 None，报"结果丢失"，而且只在并发恰好错开时才复现。
            self.bus.put_result(task_id, result)
            self.bus.log("board_put", task_id=task_id)

            # 回信只带"去哪取"，不带正文：正文已经在黑板上了。
            reply_body = {"task_id": task_id, "status": result.get("status", "ok")}
        else:
            # 没有 task_id 说明是追问（ask），答案本身很短，直接放在信里，
            # 不值得再占一个黑板键，也不值得让提问方多查一次表。
            reply_body = result

        self.bus.reply(msg, reply_body)
        self.bus.log("task_end", id=msg.id, status=reply_body.get("status", "ok"))

    def handle(self, msg: Msg) -> dict:
        """业务逻辑钩子。子类必须覆盖。

        msg    : 收到的消息，正文在 msg.body
        返回   : 字典。有 task_id 时它会被写进黑板，
                 其中的 "status" 决定回信里报什么状态
        失败   : 可以直接抛异常，_run_task 会转成 status="failed"
        """
        raise NotImplementedError(f"{type(self).__name__} 必须实现 handle()")

    def run(self, task_input: str) -> dict:
        """AIOS 的 run-agent 调用的入口，用来单独跑一个智能体。

        task_input : 命令行传进来的任务描述，例如 "看看磁盘"
        返回       : handle() 返回的字典
        失败       : 同 handle()，这里不额外吞异常——
                     run-agent 是人工调试用，让它看到完整报错更有价值

        为什么需要这个方法：Cerebrum 的 AgentRunner 拿到类之后只做两件事，
        先 agent_class(agent_name) 造对象，再 agent.run(task_input)。
        所以每个 agent 包都必须有 run()，而它可以完全复用 handle()：
        自己给自己造一条 task 消息，走完全相同的业务逻辑。
        """
        return self.handle(Msg("user", self.name, "task", {"task_input": task_input}))


class AnalystAgent(BaseAgent):
    """分析者基类。4 个 Analyst 子类只需要填 4 个类属性和一段提示词。

    它代表"负责某一个领域的采集与解读"的角色，由 Planner 派活。
    产出：Findings（进黑板），供 Diagnoser 引用。
    消费：Planner 的 task 消息。
    """

    # 子命令名，必须是 client.SUBS 里的一个，如 "disk"。
    #
    # ClassVar 表示"这是类属性，不属于某个实例"。
    # 类属性写在类里、所有实例共用一份，适合放这种固定配置，
    # 子类只要写一行 SUB = "disk" 就配置好了，不用改构造函数。
    # 对比实例属性（如 self.name）：每个对象各自一份，在 __init__ 里赋值。
    # 注意这里只写了类型没写值：子类忘记填的话，一访问就会报 AttributeError，
    # 比悄悄用上一个默认值更容易发现问题。
    SUB: ClassVar[str]

    # 能力标签，必须是 schemas.Cap 里的一个，如 "disk"。
    # DAG 调度靠它把任务派给对应的 Analyst，写错会导致任务永远没人接。
    CAP: ClassVar[Cap]

    # 该角色的系统提示词。v1 先放字符串常量，
    # 等提示词稳定了再考虑外置到 sysdoctor/prompts/*.txt。
    SYSTEM: ClassVar[str]

    # 允许从消息正文透传给探针的参数名，见模块顶部 _ANALYST_ARGS 的说明。
    ARGS: ClassVar[tuple[str, ...]] = _ANALYST_ARGS

    def __init__(self, name: str, bus=None, **kwargs) -> None:
        super().__init__(name, bus, **kwargs)
        # 单次运行内的探针缓存：追问常用与首轮相同的参数，复用它可省掉一次
        # 重新采集（resource 一次采样本身就要等 500ms）。只缓存成功结果。
        self._probe_cache: dict[tuple, dict] = {}

    # ── 主流程 ────────────────────────────────────────────────────

    def handle(self, msg: Msg) -> dict:
        """一次完整的领域分析：采集 → 解读 → 校验证据。

        msg    : 必须是 kind="task"，body 里带 task_id
        返回   : Findings 的字典形式（status / findings / need）
        失败   : 探针或模型失败时返回 status="failed"，不抛异常
        """
        if msg.kind not in {"task", "ask"}:
            return {
                "status": "failed",
                "findings": [],
                "need": f"不支持的消息类型：{msg.kind}（当前只处理 task/ask）",
            }

        data = self.collect(msg)

        if not client.check(data):
            # 探针失败时不调模型：花一次模型调用去解读"没有数据"，
            # 只会得到一段编出来的分析。直接报错更快也更诚实。
            return {
                "status": "failed",
                "findings": [],
                "need": data.get("error", "探针采集失败"),
            }

        allowed = self._collect_ids(data)

        if msg.kind == "ask":
            answer, dropped = self.answer(msg.body, data, allowed)
            if dropped:
                self.bus.log("evidence_dropped", name=self.name, evidence_dropped=dropped)
            return answer.model_dump()

        _, omitted_ids = self._bounded_anomaly_ids(data)
        found = self.analyze(msg.body, data)
        analysis_allowed = self._analysis_ids(data, allowed)
        clean, stats = self.validate_evidence(found, analysis_allowed, data)

        if stats["findings_dropped"] or stats["evidence_dropped"]:
            # 记进 trace 不只是为了调试：答辩时这条记录就是
            # "证据护栏真的拦住了模型编造"的直接证据。
            self.bus.log("evidence_dropped", name=self.name, **stats)

        out = clean.model_dump()
        if omitted_ids:
            # 这不是模型输出，而是采集侧元数据：下游答辩/调试时能看到确实发生了截断，
            # 不会把“未分析”误认为“不存在”。
            out["omitted_anomalies"] = omitted_ids
        # 实体关联不交给模型自由填写，而是从探针原始 items 里确定性抽取。
        # Diagnoser 靠它识别“同一个 demo-svc 同时出现在进程、端口和日志里”，
        # 这比让 8B 模型从自然语言 detail 中猜跨域关系更稳定。
        out["evidence_map"] = self._entity_map(data)
        return out

    # ── 三步的具体实现 ────────────────────────────────────────────

    def collect(self, msg: Msg) -> dict:
        """调本领域的探针。

        msg    : 原始消息，只从 body 里挑 ARGS 白名单里的参数
        返回   : 探针输出的字典；失败时是 {"error": ...}
        """
        # 空字符串等价于“没填”。target="" 不能原样传给 client：
        # 它会先被 SAFE_ARG 的最小长度拦住，导致追问还没开始就被误判成探针失败。
        kwargs = {key: msg.body[key] for key in self.ARGS if msg.body.get(key)}
        key = (self.SUB, tuple(sorted(kwargs.items())))
        if msg.kind == "task":
            # 每个新任务是一次新的诊断会话：先清空旧缓存，避免长期存活的 agent
            # 把上一轮/上一场景的成功结果复用到新任务。
            self._probe_cache.clear()
        if msg.kind == "ask" and key in self._probe_cache:
            self.bus.log("probe_cache_hit", name=self.name, sub=self.SUB)
            return self._probe_cache[key]
        data = client.probe(self.SUB, **kwargs)
        if client.check(data):
            if len(self._probe_cache) >= 8:
                self._probe_cache.clear()
            self._probe_cache[key] = data
        else:
            # 失败结果不能命中旧成功值；删掉同 key 旧项，让后续追问重新采集。
            self._probe_cache.pop(key, None)
        return data

    def analyze(self, task: dict, data: dict) -> Findings:
        """让模型只做 severity 定级，再由代码组装结构化 findings。

        这是有意收窄模型职责： anomalies 的证据 id 由 Rust 探针确定，
        title/detail 由代码回查探针字段重写；小模型唯一需要判断的是 high/medium/low。
        职责越窄，指令遵循率越高，输出 token 也越少。
        """
        anomaly_ids, omitted_ids = self._bounded_anomaly_ids(data)
        if not anomaly_ids:
            # 健康或无可解释异常时不调用模型：空调用既慢，又会诱导模型凑结论。
            return Findings(status="ok", findings=[])

        expected = len(anomaly_ids)
        # 模型只做 severity 定级，所以只给它 anomaly 对应的 items。
        # 真实 journal/net 输出可能有几十条正常背景项；全部塞进去既贵又让 8B 模型分心。
        # evidence_map/validate 仍使用完整 data，过滤只发生在模型输入视图上。
        focused = dict(data)
        focused["anomalies"] = anomaly_ids
        anomaly_set = set(anomaly_ids)
        # entities 只服务于 Diagnoser 的 evidence_map（由完整 data 另行抽取），
        # 模型做 severity 定级不需要它；从输入视图剔除可稳定减少 prefill token。
        focused_items: list = []
        for item in data.get("items") or []:
            if not isinstance(item, dict) or item.get("id") not in anomaly_set:
                continue
            focused_items.append({k: v for k, v in item.items() if k != "entities"})
        focused["items"] = focused_items
        hidden = len(data.get("items") or []) - len(focused["items"])

        # 把动态数量直接写进 user：固定 prompt 无法知道本次有 1 个还是 2 个 anomaly，
        # 而小模型很容易照抄示例里的数组长度。显式数字比“请保持一致”更容易遵循。
        user = self._render(task, focused) + (
            f"\n【输入视图】已省略 {hidden} 条非异常 items；你只需给列出的 anomalies 定级。"
            f"\n【输出数量】anomalies 共 {expected} 条，severities 必须恰好 {expected} 项，顺序一一对应。"
        )
        if omitted_ids:
            user += f"\n【截断说明】另有 {len(omitted_ids)} 条 anomalies 未送入本次定级；不要为它们输出 severity。"

        def check_count(report: SeverityReport) -> str | None:
            """把等长约束并入 chat_json 的重试循环，避免外层再嵌套一轮调用。"""
            return (
                None
                if len(report.severities) == expected
                else f"severities 长度 {len(report.severities)} 必须等于 anomalies 数量 {expected}"
            )

        report = chat_json(
            self.name,
            self.SYSTEM,
            user,
            SeverityReport,
            temperature=0.0,
            max_tokens=80,
            retries=1,
            check=check_count,
        )

        findings = [
            Finding(title="", severity=severity, evidence=[eid], detail="")
            for eid, severity in zip(anomaly_ids, report.severities)
        ]
        return Findings(status="ok", findings=findings)

    def answer(self, body: dict, data: dict, allowed: set[str]) -> tuple[Answer, int]:
        """回答一次追问，并剔除编造证据。

        body    : ask 消息正文，至少含 question，可含 target/since
        data    : 按追问参数重新采集到的探针输出
        allowed : 本次探针真实出现的证据 id
        返回    : (Answer, 被剔除的证据数)

        追问不改写 Findings：它只是补充解释，正文短小，直接放在回信里。
        但证据规则不放宽——只要引用了 id，就必须来自这次重新采集。
        """
        user = self._render(body, data)
        found = chat_json(
            self.name,
            self.SYSTEM,
            user + "\n\n这是一次追问。请输出 Answer JSON：answer 用一两句话回答 question；evidence 只列本次探针输出中真实出现的 id，没有就留空。",
            Answer,
            temperature=0.0,
            max_tokens=300,
        )
        good = [eid for eid in found.evidence if eid in allowed]
        return found.model_copy(update={"evidence": good}), len(found.evidence) - len(good)

    def validate_evidence(self, found: Findings, allowed: set[str], data: dict | None = None) -> tuple[Findings, dict]:
        """把模型编造的证据 id 剔掉。这是防幻觉的最后一道闸。

        found   : 模型产出的 Findings
        allowed : 本次探针真实产出的所有证据 id
        返回    : (清洗后的 Findings, 统计字典)
                  统计字典含 findings_dropped / evidence_dropped 两个计数

        规则：
            1. allowed 里没有的 id 从 evidence 中剔除；
            2. 剔除后 evidence 为空 → 整条 Finding 丢弃
               （schemas 要求至少 1 条证据，留着也会校验失败）；
            3. 全部被丢时 status 仍为 "ok"、findings 为空。
               健康主机本来就该返回"零发现"，如果改成 failed，
               正常巡检会被 DAG 判成链路失败。
        """
        kept: list[Finding] = []
        stats = {"findings_dropped": 0, "evidence_dropped": 0, "duplicates_dropped": 0}
        used_evidence: set[str] = set()

        for item in found.findings:
            good = [eid for eid in item.evidence if eid in allowed]
            stats["evidence_dropped"] += len(item.evidence) - len(good)

            if not good:
                stats["findings_dropped"] += 1
                continue
            if used_evidence & set(good):
                # 小模型在极简输出模式下容易把同一证据复制成多条 finding。
                # Analyst 的职责是“每个异常选一次严重度”，重复项只会放大下游上下文，
                # 所以同一证据 id 在整个领域结果里只允许出现一次。
                stats["duplicates_dropped"] += 1
                continue
            used_evidence.update(good)

            # detail 不让模型自由发挥：所有数字都按证据 id 回查探针 items 后重写。
            # 这样即使模型把 use_pct 和 inode_pct 张冠李戴，下游看到的仍是原始事实。
            detail = self._detail_for(good, data or {})
            # title 也不让模型自由命名。标题只负责“这是什么异常”，因果解释交给 Diagnoser；
            # 否则 /var 空间不足会被小模型误写成 inode 耗尽，进而诱导它引用错对象。
            title = self._title_for(good, data or {}) or item.title
            kept.append(item.model_copy(update={"evidence": good, "detail": detail, "title": title}))

        clean = found.model_copy(update={"findings": kept})

        # status 是“这次分析链路是否成功”，不是“主机是否健康”。
        # 小模型看到 high severity 后常把 status 错写成 failed；这里已经确认
        # 探针成功、JSON 合法、证据可校验，所以必须确定性归一成 ok。
        # 否则 DAG 会把“成功发现了故障”误判成“分析任务失败”。
        # need 只保留模型明确表示 need_info 时的补充说明，其余自由文本一律清空。
        normalized_need = clean.need if clean.status == "need_info" else ""
        clean = clean.model_copy(update={"status": "ok", "need": normalized_need})
        return clean, stats

    # ── 工具函数 ──────────────────────────────────────────────────

    # @staticmethod 表示这个方法**不需要 self**：它只用传进来的参数，
    # 不读也不改实例上的任何东西。所以调用时可以直接
    # AnalystAgent._collect_ids(data)，不用先造一个对象。
    # 对比普通方法：那个第一个参数必须是 self，因为要用到实例自己的数据。
    @staticmethod
    def _title_for(evidence: list[str], data: dict) -> str:
        """按探针字段生成低幻觉标题；未知类型返回空串并保留模型标题。"""
        items = {
            item.get("id"): item
            for item in data.get("items") or []
            if isinstance(item, dict) and item.get("id")
        }
        first = items.get(evidence[0], {}) if evidence else {}
        if "mount" in first:
            metric = "inode" if float(first.get("inode_pct") or 0) > float(first.get("use_pct") or 0) else "空间"
            return f"{first['mount']} {metric}使用率异常"
        if "pid" in first:
            return f"{first.get('comm', '未知进程')} 进程资源异常"
        if "load1" in first:
            return "系统负载异常"
        if "use_pct" in first and "total_gb" in first:
            return "内存使用率异常"
        if "close_wait" in first or "time_wait" in first:
            return "TCP 连接状态异常"
        if "listening" in first:
            return f"{first.get('comm', '未知进程')} 端口连接异常"
        if "count" in first and "unit" in first:
            return f"{first['unit']} 错误日志高频"
        return ""

    @staticmethod
    def _detail_for(evidence: list[str], data: dict) -> str:
        """按证据 id 生成确定性事实摘要，禁止模型改写探针数字。"""
        items = {
            item.get("id"): item
            for item in data.get("items") or []
            if isinstance(item, dict) and item.get("id")
        }
        chunks = []
        for eid in evidence:
            item = items.get(eid) or {}
            facts = [
                f"{key}={value}"
                for key, value in item.items()
                if key not in {"id", "entities", "sample", "template"}
                and isinstance(value, (str, int, float, bool))
            ][:8]
            if facts:
                chunks.append(f"{eid}: " + "; ".join(facts))
        return "；".join(chunks)

    @staticmethod
    def _entity_map(data: dict) -> dict[str, list[str]]:
        """抽取证据 id -> 实体标签列表；只使用探针输出，不信任模型。"""
        return {
            item["id"]: list(item.get("entities") or [])
            for item in data.get("items") or []
            if isinstance(item, dict) and item.get("id")
        }

    @staticmethod
    def _bounded_anomaly_ids(data: dict) -> tuple[list[str], list[str]]:
        """把 sysprobe anomalies 分成“送模型定级”和“因上限省略”的两部分。"""
        all_ids = list(data.get("anomalies") or [])
        return all_ids[:MAX_ANALYSIS_ITEMS], all_ids[MAX_ANALYSIS_ITEMS:]

    @staticmethod
    def _analysis_ids(data: dict, allowed: set[str]) -> set[str]:
        """首轮分析只信任 sysprobe 已判出的 anomalies。

        anomalies 是 Rust 探针用确定规则筛出的候选；模型负责解释和定级，
        不允许从另一个正常 item 里“补找”异常。没有这个限制时，小模型会把
        load、监听端口等背景噪声塞进 findings，既浪费 token 又干扰 Diagnoser。
        """
        if "anomalies" not in data:
            return allowed
        return allowed & set(data.get("anomalies") or [])

    @staticmethod
    def _collect_ids(node: Any) -> set[str]:
        """递归收集一段探针输出里出现的所有证据 id。

        node   : 探针输出的任意片段（dict / list / 标量）
        返回   : 所有 key 为 "id" 的字符串值组成的集合

        为什么用递归而不是写死 data["items"]：
            brief 用 top_mounts，其他探针用 items，结构并不统一；
            递归一份实现能同时覆盖，以后 Rust 加新字段也不用改 Python。
        """
        found: set[str] = set()

        if isinstance(node, dict):
            for key, value in node.items():
                if key == "id" and isinstance(value, str):
                    found.add(value)
                else:
                    found |= AnalystAgent._collect_ids(value)
        elif isinstance(node, list):
            for item in node:
                found |= AnalystAgent._collect_ids(item)

        return found

    @staticmethod
    def _render(task: dict, data: dict, max_chars: int = 6000) -> str:
        """拼出发给模型的 user 消息。

        task      : 消息正文，原样附在开头，让模型知道这次重点看什么
        data      : 探针输出
        max_chars : items 部分最多占多少字符，默认 6000

        返回 : 一段文本
        失败 : 不抛异常。探针输出一定能 json.dumps（它本来就是从 JSON 解析来的）

        为什么要截断：8B 模型的上下文有限，disk 在挂载点多的机器上
        能输出几十条，塞满之后模型会开始"跳着读"甚至忽略 anomalies。
        截断时保留结构（只缩短 items 列表），并明确告诉模型被截了。
        """
        items = data.get("items")
        note = ""
        trimmed = data

        if isinstance(items, list):
            kept: list[dict] = []
            used = 0
            for item in items:
                size = len(json.dumps(item, ensure_ascii=False))
                if used + size > max_chars:
                    break
                kept.append(item)
                used += size

            if len(kept) < len(items):
                trimmed = dict(data)
                trimmed["items"] = kept
                # 明确告知截断，否则模型会以为"就这么几条"，然后对缺失的证据下结论。
                note = f"\n（证据共 {len(items)} 条，为节省上下文只列出前 {len(kept)} 条）"

        evidence_text = json.dumps(trimmed, ensure_ascii=False)
        task_text = json.dumps(task, ensure_ascii=False)

        return (
            f"任务：{task_text}\n\n"
            f"探针输出：\n{evidence_text}{note}\n\n"
            "请只输出 JSON，不要解释；只能使用输入中的事实，不得编造。"
        )
