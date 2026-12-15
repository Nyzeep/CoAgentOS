"""
Schemas = "数据表格模板"。

这个文件只做一件事：定义 8 个智能体之间传数据的统一格式。

为什么需要它？
  AI 模型输出的是**一段文本**。这段文本里可能少了字段、写错了名字、
  该写数字的地方写了文字。如果不管它，错误会一路传到下游，
  最后报一个莫名其妙的问题，很难查。

  所以每次模型输出后，都用这里的模板去"对表格"：
  字段全不全？类型对不对？范围超没超？
  不合格就带着错误信息让模型重写（这一步在 llm.py 里做）。

它还有第二个用处：
  本地部署模型时，可以把模板自动转成"格式说明书"交给模型，
  让模型在生成第一个字之前就被限制成"只能按这个格式写"，
  连出错的机会都没有。

文件顺序 = 数据流动顺序：
  能力标签 → Planner（拆任务）→ Analyst（报发现）→ Diagnoser（下结论）
  → Reviewer（挑毛病）→ Reporter（写报告）

────────────────────────────────────────────────────────────────────
下面开始是代码。
"""

# ══════════════════════════════════════════════════════════════════
# 第一部分：导入需要的工具
# ══════════════════════════════════════════════════════════════════

from typing import Annotated, ClassVar, Literal
# typing 是 Python 自带的类型工具库，不用安装，直接 import。
# Literal 是"把能填的值限死"的意思。
#   写 Literal["a", "b"] 表示：这个位置只允许填 "a" 或 "b"，填 "c" 直接报错。
#   等价于现实中的下拉框，只能从选项里挑，不能自己写字。

from pydantic import BaseModel, ConfigDict, Field, model_validator
# Annotated 是“类型 + 附加规则”的写法：不改变运行时的 str 本质，
# 但能把 pattern 规则写进 JSON Schema，交给 vLLM 在解码阶段硬约束。
#
# pydantic 是一个第三方库，作用是"检查数据格式对不对"，本项目所有格式校验都靠它。
# 它把这个过程变得很简单：写一个类描述"应该长什么样"，它自己负责检查。
#
# BaseModel   ：表格模板的基类。任何类继承它，就变成一张可校验的"表格"。
#               字段写在类里，用法和普通变量一样，但会被 pydantic 接管并检查。
# Field       ：给单个字段加规则。比如"至少 1 个元素""最大 5""范围 0 到 1"。
# ConfigDict  ：给整张表加全局开关（本文件只在 Action 里用到一个开关）。


# ══════════════════════════════════════════════════════════════════
# 第二部分：能力标签（整个项目共用的"工种清单"）
# ══════════════════════════════════════════════════════════════════

Cap = Literal["cpu_mem", "disk", "network", "log"]
# Cap 是 Capability（能力）的缩写。它定义了这个系统里有哪 4 种"工种"：
#   cpu_mem = 查 CPU 和内存     disk    = 查磁盘
#   network = 查网络端口        log     = 查日志
#
# 为什么用 Literal 而不是普通字符串？
#   1. 拼错会立刻报错。写 "diskk" 会当场炸，而不是跑到线上才发现这个任务永远没人接。
#   2. 做本地部署时，它会被自动变成一个"四选一"的下拉框，模型想乱写也写不出来。
#
# 注意：只有这 4 种能做"被派发的子任务"。
# 诊断、审查、写报告这三步由代码固定安排，不给模型选择权
# （小模型不该自己决定"要不要审查我自己"）。

CAPS = frozenset({"cpu_mem", "disk", "network", "log"})

# 上游 finding 的合法引用格式：任务名#序号。
# 小模型最常见的错误是输出 "t_disk#0: /var 很高" 这种“引用 + 内容拼接”，
# 看起来像引用，实际不是合法键。pattern 会进入 strict JSON Schema，直接禁止这种写法。
EvidenceRef = Annotated[str, Field(pattern=r"^t_(resource|disk|network|log)#[0-9]+$")]

# 根因 id 固定为 rc1/rc2/...，Action.for_ 才能稳定回指。
RootCauseId = Annotated[str, Field(pattern=r"^rc[1-9][0-9]*$")]
# CAPS 是同一批能力标签的运行时集合。Literal 负责类型检查，frozenset 负责 DAG 校验；
# 两者一个管"写代码时别拼错"，一个管"运行时别派发未知任务"，职责不同。
# frozenset 是不可变集合：能力清单是全局常量，不应该在某个请求处理到一半时被改掉。


# ══════════════════════════════════════════════════════════════════
# 第二部分补充：模型输出的严格基类
# ══════════════════════════════════════════════════════════════════


class StrictModel(BaseModel):
    """所有模型输出 schema 的共同基类。

    extra="forbid" 表示禁止多写字段。模型输出不是探针输出：
    探针可以向前兼容地加字段，模型多加字段则说明它没有遵守契约。
    在生成 JSON Schema 时，这个限制也会一起传给 vLLM 的约束解码。
    """

    model_config = ConfigDict(extra="forbid")

    # 提示词模板里可以省略的 optional 字段。字段仍在 schema 中合法，
    # 只是不让小模型为了填满模板而输出空字符串/null 浪费 token。
    PROMPT_OMIT: ClassVar[frozenset[str]] = frozenset()


# ══════════════════════════════════════════════════════════════════
# 第三部分：Planner（规划者）的产出 —— 把大问题拆成小任务
# ══════════════════════════════════════════════════════════════════


class Subtask(StrictModel):
    """一个"小任务"。

    Planner 把用户的大问题拆成几个小任务，每个小任务就是一个 Subtask。
    举例：用户说"网站很慢"，Planner 可能拆成：
        t_disk（去查磁盘）、t_log（去查日志）、t_net（去查网络）

    注意这里字段的写法：id: str 看起来像是在类上定义了一个变量，
    其实 pydantic 会在创建实例时把它们变成**实例字段**——
    每个 Subtask(id=...) 都有自己独立的一份，互不干扰。
    这也是为什么不能用 `depends_on: list[str] = []` 直接给可变默认值：
    那个 [] 只在类定义时创建一次，会被所有实例共用（详见字段下方注释）。
    """

    # 任务编号，比如 "t_disk"。同一份计划里不能重名。
    # 后面引用某条任务的结果时会写成 "t_disk#0"，
    # 意思是"t_disk 这个任务交上来的第 0 条发现"（# 后面是序号）。
    id: str

    # 这个任务需要哪种能力。填上面 4 个标签之一。
    # 调度器靠它派活：会查磁盘的活只能派给 StorageAnalyst。
    capability: Cap

    # 一句话说明"重点看什么"，比如"重点看 /var 分区和日志目录"。
    # max_length 既是校验，也会进入 JSON Schema；限制长度可以减少小模型凑字数。
    focus: str = Field(default="", max_length=100)

    # 这个任务要等哪些任务做完才能开始。填任务编号，可以填多个。
    # 空列表 [] 表示"不用等任何人，可以立刻和其他任务一起并行跑"。
    #
    # list[str] 的读法：一个列表（list），里面每一项都是字符串（str）。
    #
    # 为什么写成 Field(default_factory=list) 而不是直接写 = []？
    #   直接写 = [] 会有个坑：所有对象共用同一个列表，改一个会连带改全部。
    #   default_factory=list 的意思是"每次创建对象时，重新生成一个新的空列表"。
    #   详见文件末尾的"新手容易踩的坑"。
    depends_on: list[str] = Field(default_factory=list)


class Plan(StrictModel):
    """Planner 的完整输出：一份任务清单。"""

    # 任务列表，至少 1 个，最多 6 个。
    #
    # 为什么有上下限？
    #   下限 1：一个任务都不拆，等于没干活。
    #   上限 6：赛题要求至少 4 个能并行，但给到 6 以上，小模型会开始
    #           "编造"不存在的能力标签，反而更容易出错。
    #
    # min_length / max_length = 最小长度 / 最大长度，数的是列表里有几个元素。
    subtasks: list[Subtask] = Field(min_length=1, max_length=6)


# ══════════════════════════════════════════════════════════════════
# 第四部分：Analyst（分析者）的产出 —— 报告发现了什么问题
# ══════════════════════════════════════════════════════════════════


class Finding(StrictModel):
    """一条"发现"，也就是一条结论。

    规则：一条结论必须至少有一个证据撑着，不许空口说白话。
    """

    # 结论的标题，一句话，比如"/var 分区几乎写满"。
    # 80 字足够说清一条异常；更长通常意味着模型开始复述无关上下文。
    title: str = Field(max_length=80)

    # 严重程度，只能填三个值之一。
    # 只给三档是故意的：档次越少，小模型越不容易选错。
    severity: Literal["high", "medium", "low"]

    # 支撑这条结论的证据编号，必须至少 1 个。
    # 证据编号是探测程序生成的东西，比如 "disk:/var" 表示"/var 这个挂载点"。
    #
    # min_length=1 的作用：如果模型给了空列表，直接判定不合法，
    # 让它重写。这样保证下游拿到手的每句话都有出处，不会瞎编。
    evidence: list[str] = Field(min_length=1)

    # 补充说明，比如"使用率 99%，只剩 0.2G"。可以不填。
    detail: str = Field(default="", max_length=160)


# Analyst 单次最多交给模型定级的异常数。
# 早期模型要逐条写 title/detail，5 条是为了省 token；现在模型只输出 severity，
# 主要成本已经消失。上限仍存在的原因是防止噪音型探针输出无限撑大下游上下文，
# 但 8 条比 5 条更能覆盖真实机器上混合出现的服务/内核日志噪音。
MAX_ANALYSIS_ITEMS = 8


class SeverityReport(StrictModel):
    """Analyst 对 sysprobe anomalies 的顺序化定级。

    证据选择本身由 Rust 探针的 anomalies 确定，模型只判断严重度；
    这样它既没有机会编造 evidence，也不会把同一证据反复复述。
    """

    severities: list[Literal["high", "medium", "low"]] = Field(default_factory=list, max_length=MAX_ANALYSIS_ITEMS)


class Findings(StrictModel):
    """Analyst 的完整输出（一个 Finding 只是其中一条）。

    除了发现本身，还要带上"我这次干得怎么样"，用 status 表示。
    """

    PROMPT_OMIT: ClassVar[frozenset[str]] = frozenset({"detail", "need"})

    # 这次分析的状态，三选一：
    #   "ok"        = 正常完成了，下面 findings 里的东西可以用
    #   "need_info" = 数据不够，希望 Planner 再派点活给我
    #   "failed"    = 采集失败，比如程序跑不起来、没权限
    status: Literal["ok", "need_info", "failed"]

    # 具体发现了什么，最多 MAX_ANALYSIS_ITEMS 条。
    # 上限不是为了限制模型写作（现在模型只定级），而是防止噪音场景把下游上下文撑爆。
    findings: list[Finding] = Field(default_factory=list, max_length=MAX_ANALYSIS_ITEMS)

    # status 是 "need_info" 时，在这里写"我还缺什么"，
    # 比如"拿不到 /var 下面的子目录列表"。其他状态可以留空。
    need: str = ""


# ══════════════════════════════════════════════════════════════════
# 第五部分：Diagnoser（诊断者）的产出 —— 找根因、给方案
# ══════════════════════════════════════════════════════════════════


class RootCause(StrictModel):
    """一个"根本原因"。

    注意区分：Analyst 报的是"现象"（磁盘满了），
    Diagnoser 说的是"原因"（日志级别被改成 DEBUG，把磁盘写满了）。
    """

    # 根因编号，比如 "rc1"（rc = root cause）。
    # 下面 Action 里的 for_ 字段靠它把"某条命令"和"某个根因"对应起来。
    id: RootCauseId

    # 一句话说清原因，比如"DEBUG 日志写满 /var，服务写不进去就崩了"。
    summary: str = Field(max_length=120)

    # 这个结论是靠哪些发现推出来的，填 "任务编号#序号"，比如 "t_disk#0"。
    # 为什么用这种拼起来的方式？因为单条发现没有全局唯一编号，
    # 用"哪个任务的第几条"来定位最省事，人也好读。
    findings: list[EvidenceRef] = Field(min_length=1)
    # 根因必须至少挂一条上游发现。允许空列表看起来宽容，
    # 实际是在鼓励模型把“猜测”包装成“诊断”；所以这里用硬约束堵住。

    # 置信度：你对这个判断有多大把握，0 到 1 之间（0.8 表示八成把握）。
    # 低于 0.5 时，Reviewer 会要求回去再核实一遍证据。
    #
    # ge = greater or equal（大于等于），le = less or equal（小于等于）。
    # 所以 ge=0, le=1 就是"只能填 0 到 1 之间的数"，填 1.5 会直接报错。
    confidence: float = Field(default=0.5, ge=0, le=1)


class Action(StrictModel):
    """一条"建议执行的命令"。

    重要：这里只是**建议**，不是真的去执行。
    真正执行要经过三道关：Reviewer 审查、安全检查程序分级、人点头确认。
    """

    # 给整张表加设置：允许用两种写法填同一个字段（具体原因见下面 for_ 的注释）。
    # populate_by_name = "按字段本来的名字来填充"，True 表示打开这个开关。
    model_config = ConfigDict(populate_by_name=True)

    # 要执行的完整命令，比如 "journalctl --vacuum-size=500M"。
    # 原样保存，绝不用 shell 拼接字符串（否则等于把"注入漏洞"的机会送给模型）。
    cmd: str = Field(max_length=160)

    # 这条命令是干什么用的，一句人话。答辩时也直接拿这条念。
    purpose: str = Field(default="", max_length=120)

    # 这条命令是为了解决哪个根因，填 RootCause 的 id，比如 "rc1"。
    #
    # 这个字段有点绕，慢慢看：
    #   JSON 里这个字段的名字必须叫 "for"（文档规定的格式）。
    #   但 for 是 Python 的关键字（写循环用的），不能拿来当变量名。
    #   所以内部字段名改成 for_（加下划线是 Python 的惯例：避让关键字）。
    #   alias="for" 的意思是"对外（JSON 里）请叫我 for"。
    #
    # 光有 alias 还不够：那样 Python 代码里就只认 "for"，不认 for_。
    # 所以上面又加了 populate_by_name=True，让两种写法都认：
    #   按 JSON 写：{"cmd": "ls", "for": "rc1"}
    #   按代码写：Action(cmd="ls", for_="rc1")
    #
    # 还有一个后续注意点：想输出成 JSON 且字段名叫 "for"，
    # 必须调 model_dump(by_alias=True)，否则输出的是 for_。
    # action 必须明确服务哪个根因；不给默认值，避免模型用空字符串蒙混。
    for_: RootCauseId = Field(alias="for")


class Ask(StrictModel):
    """一次"追问"。

    诊断到一半发现证据不够，就让某个 Analyst 再采集一次，这就是追问。
    """

    # 要问哪个方向，填 4 个能力标签之一。
    # 允许 None 不是鼓励省略，而是为了容忍小模型漏字段：
    # Diagnoser 会按 target 前缀确定性推断；推断不了再丢弃追问。
    capability: Cap | None = None

    # 针对哪条已有证据继续深挖，比如 "disk:/var"。
    # 填了它，探测程序会进入"细节模式"，专门把这个点挖得更细。
    # 不填就是空字符串，表示泛泛地问一句。
    target: str = ""

    # 具体问什么，比如"/var 下面哪个目录最大？"。
    question: str = Field(max_length=160)


class CompactRootCause(StrictModel):
    """模型专用的短键根因；只用于减少解码 token，内部立即转换回 RootCause。"""

    s: str = Field(max_length=120)  # summary
    f: list[EvidenceRef] = Field(min_length=1)  # findings refs
    c: float = Field(ge=0, le=1)  # confidence


class CompactDiagnosis(StrictModel):
    """Diagnoser 的低 token 输出契约。

    root_causes/findings/confidence 这些长字段名在每个对象里重复出现，
    对下游没有任何语义价值，却会让 T4 多解码几十 token。模型只输出
    r/s/f/c，进入系统后立即展开成完整的 Diagnosis；内部格式保持可读。
    """

    PROMPT_OMIT: ClassVar[frozenset[str]] = frozenset({"a"})

    rc: list[CompactRootCause] = Field(default_factory=list, max_length=3)
    a: Ask | None = None

    @model_validator(mode="before")
    @classmethod
    def _wrap_flat_root_cause(cls, data):
        """兼容小模型把单个根因拍平成 {s,f,c} 的常见偏差。

        这只是结构归一化，不补充任何事实：字段值原样移动进 r[0]。
        8B 模型看到 s/f/c 三个短键后偶尔忘记外层数组；接受这种同构写法
        可以避免一次完全无信息量的 schema 重试。
        """
        if isinstance(data, dict) and {"s", "f", "c"} <= data.keys():
            normalized = {key: value for key, value in data.items() if key not in {"s", "f", "c"}}
            if not normalized.get("rc"):
                normalized["rc"] = [{"s": data["s"], "f": data["f"], "c": data["c"]}]
            return normalized
        return data

    def to_diagnosis(self) -> "Diagnosis":
        """展开成内部完整 Diagnosis；rc 编号按顺序 deterministic 生成。"""
        return Diagnosis(
            root_causes=[
                RootCause(id=f"rc{index}", summary=item.s, findings=item.f, confidence=item.c)
                for index, item in enumerate(self.rc, 1)
            ],
            actions=[],
            ask=self.a,
        )


class EvidenceObservation(StrictModel):
    """只有单域证据支撑的次要观察，不直接升级成根因。

    它解决的是真实环境噪音：模型服务自身高 CPU 这类现象值得看见，
    但没有端口、日志或磁盘证据把它和用户故障连起来时，不能和跨域复合根因并列。
    """

    summary: str = Field(max_length=120)
    findings: list[EvidenceRef] = Field(min_length=1)


class Diagnosis(StrictModel):
    """Diagnoser 的完整输出。

    它有两种状态，靠 ask 字段区分（不需要额外的状态字段）：
      ask 是空（None）→ 诊断完成，交给 Reviewer 审
      ask 有内容      → 还没完，先去追问
    """

    PROMPT_OMIT: ClassVar[frozenset[str]] = frozenset({"actions", "observations"})

    # 根因列表，0 到 3 个。
    # 允许写多个是因为真实故障常常是组合的：磁盘满了 + 服务一直崩，是两件事。
    # 允许为空有两类含义：证据不足时可以先 ask 追问；所有领域都没有异常时，
    # 空列表本身就是正确的“健康”诊断。存在异常时，Diagnoser 仍要求根因有证据引用。
    root_causes: list[RootCause] = Field(default_factory=list, max_length=3)

    # 修复方案列表。追问阶段可以是空的，诊断完成时一般不为空。
    # 必须有上限：真实运行中小模型曾无限续写 actions，直到 max_tokens 截断 JSON。
    actions: list[Action] = Field(default_factory=list, max_length=5)

    # 次要观察只由确定性诊断填充，不要求模型输出。
    # 保留它们是为了透明：降级不等于把异常从报告里抹掉。
    observations: list[EvidenceObservation] = Field(default_factory=list, max_length=3)

    # 追问请求。
    # "Ask | None" 的读法：这里要么是一个 Ask 对象，要么是 None（表示"没有"）。
    # 默认 None，就是"默认没有追问，诊断结束"。
    ask: Ask | None = None


# ══════════════════════════════════════════════════════════════════
# 第六部分：Reviewer（审查者）的产出 —— 挑毛病、判通过还是不通过
# ══════════════════════════════════════════════════════════════════


class ReviewIssue(StrictModel):
    """审查时挑出的一个具体问题。"""

    # 指到哪里有问题，写成字符串，比如 "actions[0]"（第 0 条方案）、
    # "root_causes[1]"（第 1 个根因）。
    # 用字符串不用结构化指针，是为了让模型好写、人也一眼能看懂。
    target: str

    # 问题是什么，比如"删除范围太大，会把系统日志一起删掉"。
    problem: str = Field(max_length=160)

    # 建议怎么改，比如"按大小或按时间清理"。可以留空（只说问题不给方案也允许）。
    suggest: str = Field(default="", max_length=160)


class Review(StrictModel):
    """Reviewer 的最终裁定。"""

    # 结论，二选一：
    #   "approve" = 通过，可以出报告
    #   "revise"  = 打回让 Diagnoser 改（最多来回 2 轮，防止死循环）
    verdict: Literal["approve", "revise"]

    # 具体问题清单。通过的时候一般是空列表。
    # 同 actions：给数组封顶，避免小模型把审查意见无限续写下去。
    issues: list[ReviewIssue] = Field(default_factory=list, max_length=5)


# ══════════════════════════════════════════════════════════════════
# 第七部分：两个小的问答格式
# ══════════════════════════════════════════════════════════════════


class Answer(StrictModel):
    """Analyst 被追问时的回答。"""

    # 对追问的自然语言回答，比如"/var/log/demo 占了 18G"。
    answer: str = Field(max_length=300)

    # 这个回答的依据是哪几条证据，比如 ["dir:/var/log/demo"]。
    # 这里允许为空（没有 min_length=1），因为追问有时只是要一句解释，
    # 不一定会产生新的证据。
    evidence: list[str] = Field(default_factory=list)


class ReportCheck(StrictModel):
    """Planner 的最后一道检查：报告有没有回答用户最开始问的那句话。"""

    # 回答了吗？用 bool 类型（只有 True / False 两个值）。
    # 用 bool 而不用"yes"/"no" 字符串，是因为 pydantic 的宽松模式会自动
    # 把 "true" 这种字符串转成 True，对表达能力弱的模型更友好。
    answered: bool

    # 没回答的话，缺的是什么，比如"没有解释为什么会出现 502"。
    # 回答了的话，留空字符串。
    missing: str = Field(default="", max_length=120)


# ══════════════════════════════════════════════════════════════════
# 新手容易踩的坑（会反复遇到，建议记住）
# ══════════════════════════════════════════════════════════════════
#
# 【坑 1】为什么列表要用 Field(default_factory=list)，不能写 = []？
#
#   Python 在"定义函数/类的那一刻"就把默认值算好了，之后一直复用同一个。
#   class A:
#       dep: list[str] = []
#   这样写，A() 创建出来的所有对象共用同一个列表。
#   一个对象往里加东西，其他所有对象都会跟着变——非常难查的 bug。
#
#   default_factory=list 的意思是：每次创建对象时，现场调用一次 list()，
#   生成一个全新的空列表。字面意思就是"用这个工厂函数来生成默认值"。
#
#
# 【坑 2】两套宽容度不一样，千万别搞混。
#
#   sysprobe（Rust 程序）输出的 JSON：可以多字段，Python 要忽略不认识的字段。
#       原因：那位同学以后可能给程序加新字段，我们不能因为他加了就崩。
#
#   模型输出的 JSON：多出没定义的字段，说明模型跑偏了，应该报错让它重写。
#
#   本文件目前用的是 pydantic 的默认行为（遇到多余字段就悄悄丢掉）。
#   这是个折中。如果以后发现模型经常乱加字段，可以在类里加一行
#       model_config = ConfigDict(extra="forbid")   # forbid = 禁止
#   让它变严格。但严格会导致重试变多，要用实测数据来定，别拍脑袋。
#
#
# 【坑 3】Literal 和普通 str 在"提示词"上的区别。
#
#   用 str，你只能在提示词里写"请只填 cpu_mem/disk/network/log 之一"，
#   模型可能不听。
#   用 Literal，项目后面会把它转成 JSON Schema 交给模型做"格式限制"，
#   模型在生成阶段就被物理性地限制住，想写别的都写不出来。
