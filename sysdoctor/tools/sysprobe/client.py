"""
sysprobe 的 Python 封装 —— 智能体调用 Rust 探针的唯一入口。

分工：
    Rust 的 sysprobe 负责"采集 + 按阈值判异常"，输出一段 JSON；
    这个文件负责"把 JSON 拿回来"，不做任何业务判断。

为什么要包一层：
    1. 安全。绝不用 shell=True、绝不拼字符串，参数一律走列表传给内核。
    2. 兜底。二进制不存在、超时、崩溃、输出不是 JSON，都在这里变成
       一个 {"error": ...} 的字典返回，绝不让异常往上抛（原因见下方"为什么不抛异常"）。
    3. 可回放。设了 SYSPROBE_REPLAY 就改读本地文件，不执行二进制，
       没有 Linux 环境、没有故障机器也能开发智能体。

接口契约见 docs/INTERFACE.md，字段和阈值一律以那份文档为准。
"""

import json
import os
import re
import subprocess

# subprocess：启动子进程执行 Rust 二进制。用列表传参，不经过 shell。

# ── 路径与配置 ────────────────────────────────────────────────────
#
# 定位仓库根目录。__file__ 是当前文件路径，
# 依次往上退 3 层：tools/sysprobe/ → tools/ → sysdoctor/ → 仓库根。
_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.abspath(os.path.join(_HERE, "..", "..", ".."))

# 二进制路径，允许用环境变量覆盖。
# cargo build --release 的产物默认在 sysprobe-rs/target/release/ 下。
BIN = os.environ.get(
    "SYSPROBE_BIN",
    os.path.join(_REPO_ROOT, "sysprobe-rs", "target", "release", "sysprobe"),
)

# 回放目录。设了它就不再执行二进制，改读这个目录下的 <子命令>.json。
# 用途：注入一次故障、录好数据，之后反复调提示词不用重跑。
REPLAY = os.environ.get("SYSPROBE_REPLAY")

# 单次采集的超时秒数。探针是只读的、很快，15 秒还没回来基本是卡死了。
TIMEOUT = float(os.environ.get("SYSPROBE_TIMEOUT", "15"))

# 支持的 6 个子命令。必须和 INTERFACE.md 第 0 节的状态表一致，
# 加子命令要两边一起改。
SUBS = frozenset({"brief", "resource", "disk", "net", "log", "guard"})

# 每个子命令允许携带哪些参数。
# 白名单而不是黑名单：没列出来的参数一律拒收，防止上层手滑传进奇怪的东西。
KEYS = frozenset({"target", "since", "cmd"})

# 参数值的格式校验（cmd 除外，因为命令本身就是任意文本）。
# 只允许字母数字、下划线、点、斜杠、冒号、@、短横线，长度 1~128。
# 这样即使有人想塞 --help 或者换行注入，也在第一步就被挡住。
#
# 字符串前面那个 r 是 raw string：表示"反斜杠就是反斜杠，不要转义"。
# 正则里大量用到 \w \d 这种写法，不写 r 的话 Python 会先按转义字符处理一遍，
# 最后交给 re 的可能和你想的不是同一个东西。
SAFE_ARG = re.compile(r"^[\w./:@-]{1,128}$")


def _replay_file(sub: str, target: str | None) -> str:
    """算出回放文件路径。

    sub    : 子命令名，如 disk
    target : 细节模式的目标，如 disk:/var
    返回    : <REPLAY>/disk.json 或 <REPLAY>/disk@disk__var.json

    细节模式的文件名要把 target 里的特殊字符替换掉（Windows 上
    冒号斜杠都不能出现在文件名里），所以用 \\W（非字母数字下划线）统一换下划线。
    """
    if not target:
        return os.path.join(REPLAY or "", f"{sub}.json")
    safe_name = re.sub(r"\W", "_", target)
    return os.path.join(REPLAY or "", f"{sub}@{safe_name}.json")


def probe(sub: str, /, **args) -> dict:
    """执行一次采集，返回解析好的字典。

    sub  : 子命令名，必须是 SUBS 里的一个
    args : 传给子命令的参数，只能是 KEYS 里的 key
           例如 probe("disk", target="disk:/var")

    返回 : 成功时是探针输出的 JSON（含 items / anomalies），
           失败时是 {"error": "原因"}，调用方检查有没有 error 字段即可。

    注意 "/" 这个符号：它是"位置参数到此为止"的分隔符（Python 3.8+），
    表示 sub 只能用位置方式传（probe("disk", ...)），不能用 probe(sub="disk", ...)。
    这样能避免有人把 sub 和 **args 里的同名键搞混。

    再认一下 **args：调用时多写的关键字参数会被打包成一个字典，
    所以 probe("disk", target="disk:/var") 进函数时 args == {"target": "disk:/var"}。
    和它成对的是 *args（把多余的位置参数打包成元组），本项目用不到。
    """
    try:
        # ── 第 1 步：校验，宁可在本地报错，也不要把脏参数交给二进制 ──
        if sub not in SUBS:
            return {"error": f"未知子命令 {sub}"}

        unknown = set(args) - KEYS
        if unknown:
            return {"error": f"不支持的参数 {sorted(unknown)}"}

        argv = [BIN, sub]
        # 参数拼成 --key=value 的形式，而不是 ["--key", value]。
        # 好处：值以短横线开头（比如负数、--help）也不会被当成选项吞掉。
        for key, value in args.items():
            text = str(value)
            # cmd 是任意命令文本，不能套格式白名单；其余参数都必须是"干净"的值
            if key != "cmd" and not SAFE_ARG.match(text):
                return {"error": f"参数 {key} 格式不合法"}
            argv.append(f"--{key}={text}")

        # ── 第 2 步：回放模式，直接读文件，不执行二进制 ──
        # guard 例外：它是纯函数（只分析文本，不碰系统），
        # 回放时照常执行，这样守卫的单元测试在回放模式下照样能跑。
        if REPLAY and sub != "guard":
            path = _replay_file(sub, args.get("target"))
            with open(path, encoding="utf-8") as f:
                return json.load(f)

        # ── 第 3 步：真正执行 ──
        proc = subprocess.run(
            argv,
            capture_output=True,   # 捕获 stdout/stderr，不要直接打到屏幕上（会污染 JSON）
            text=True,             # 以文本而不是字节返回
            timeout=TIMEOUT,       # 超时就抛 TimeoutExpired，由下面的 except 接住
            check=False,           # 不自动抛异常，退出码我们自己判断（要读 stderr）
        )

        if proc.returncode != 0:
            # 契约规定：失败时 stdout 不输出半成品 JSON，原因写 stderr。
            # 所以这里读 stderr，截到 300 字防止把整段日志塞进提示词。
            return {"error": (proc.stderr or "sysprobe 执行失败").strip()[:300]}

        return json.loads(proc.stdout)
        # 契约保证 stdout 只有一个 JSON 对象，所以可以直接 loads，不需要剥包裹。

    except FileNotFoundError:
        # 二进制没编译或路径不对。这是开发期最常见的错，单独给一句提示。
        return {"error": f"找不到 sysprobe 二进制：{BIN}（先执行 cargo build --release）"}
    except json.JSONDecodeError as exc:
        # 二进制输出了非 JSON 内容，通常意味着它 panic 了或者版本不匹配。
        return {"error": f"sysprobe 输出不是合法 JSON：{exc}"}
    except Exception as exc:
        # 兜住剩下所有异常（超时、权限、编码错误……）。
        # 为什么不抛异常出去：AIOS 的工具管理器有个特性——
        # 工具 run() 抛一次异常后，这个工具名会被留在"冲突表"里，
        # 之后对它的调用全部被跳过并返回 None。一次异常 = 工具永久失效。
        # 所以这里必须自己吃掉所有异常，改成返回错误字典。
        return {"error": str(exc)[:300]}


# ── 6 个子命令的便捷包装 ──────────────────────────────────────────
#
# 直接调 probe("disk", target=...) 也能用，但这样写：
#   1. 参数名有 IDE 补全，不会拼错；
#   2. 每个函数能写清"这个子命令现在能不能用"。
# 没实现的子命令仍然可以调用——契约的格式已经冻结，
# 在 Rust 补齐之前，用 SYSPROBE_REPLAY 指向录好的 fixture 就能先跑通智能体。


def brief() -> dict:
    """主机概况（约 200 token），作为 Planner 的输入。[已实现]

    返回的是**平铺** JSON，没有 items / anomalies：
        host / kernel / uptime_s / load1 / cpu_count /
        mem_total_gb / mem_avail_gb / top_mounts
    它不产生证据，只做 Planner 波次 0 的输入，所以不要拿它去填 Finding.evidence；
    top_mounts 里的 id（如 "disk:/"）与 disk 子命令同源，可以直接引用。
    """
    return probe("brief")


def resource(target: str | None = None) -> dict:
    """CPU、内存、进程、服务重启。[Rust 侧仍为 planned]"""
    return probe("resource") if target is None else probe("resource", target=target)


def disk(target: str | None = None) -> dict:
    """各挂载点的空间与 inode 使用率。[已实现]

    target 形如 "disk:/var"，用于细节模式（列出该挂载点下最大的目录），
    目前 Rust 侧是占位实现，会返回带 note 的空结果。
    """
    return probe("disk") if target is None else probe("disk", target=target)


def net(target: str | None = None) -> dict:
    """端口监听状态与 TCP 连接状态统计。[Rust 侧仍为 planned]"""
    return probe("net") if target is None else probe("net", target=target)


def log(since: str = "2h", target: str | None = None) -> dict:
    """日志模板压缩：把几十万行压成十来条模板。[Rust 侧仍为 planned]

    since 支持 2h / 30m / 90s，也接受 RFC3339 时间点。
    """
    args: dict = {"since": since}
    if target:
        args["target"] = target
    return probe("log", **args)


def guard(cmd: str) -> dict:
    """给一条 shell 命令做风险分级。[已实现]

    返回 {"cmd": 原命令, "level": "safe|confirm|deny", "reason": 理由}。
    注意它只做文本分析，**不会执行**这条命令。
    """
    return probe("guard", cmd=cmd)


def check(result: dict) -> bool:
    """判断一次采集是否成功。

    用法：if not check(r): return {"status": "failed", "need": r["error"]}
    单独提供这个函数，是为了避免业务代码到处写 `"error" not in r`。
    """
    return isinstance(result, dict) and "error" not in result
