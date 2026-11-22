"""
提示词加载器 —— 把 sysdoctor/prompts/<名字>.txt 读成字符串。

为什么要单独一个文件：
    8 个角色各有一份提示词。如果智能体里写相对路径 "prompts/storage.txt"，
    只有在仓库根目录启动才读得到；而 AIOS 的 run-agent 是从任意目录启动的
    （Cerebrum 会把 agent 包解压到缓存目录再加载），路径一定会变。

    所以这里和 client.py 找二进制用的是同一招：用 __file__ 反推仓库位置，
    不依赖"当前工作目录"。当前目录是外部环境，不该被代码假设。

为什么提示词不写在 Python 字符串里：
    1. 提示词常常要改，改 .txt 不用碰代码，也不会误伤缩进；
    2. 反过来，AIOS 打包 agent 时会收集 .txt 和 .json，不会漏掉。
"""

import os

# os：标准库，只用来拼路径。这里不读环境变量，所以不用别的库。

# __file__ 是"当前这个文件的路径"。abspath 转绝对路径，
# dirname 取所在目录 → 得到 sysdoctor/sysdoctor_core/。
_HERE = os.path.dirname(os.path.abspath(__file__))

# 再往上一级就是 sysdoctor/，提示词目录在它下面。
_SYSDOCTOR = os.path.abspath(os.path.join(_HERE, ".."))

# 对外暴露这个常量，测试里要用它确认"提示词确实在这个目录"。
PROMPT_DIR = os.path.join(_SYSDOCTOR, "prompts")


def load(name: str) -> str:
    """读一个提示词文件。

    name : 文件名（不含 .txt），例如 "storage"
    返回 : 文件内容，已去掉首尾空白
    失败 : 文件不存在时抛 FileNotFoundError，并在报错里给出期望路径

    为什么失败要抛异常而不是返回空串：
        空提示词不会让程序崩，但会让模型"没有角色设定"，
        输出变得随机且难以追查。这种"静默降级"比直接报错更难查，
        所以在启动阶段就炸掉，让人一眼看到是文件名写错了。
    """
    path = os.path.join(PROMPT_DIR, f"{name}.txt")

    # encoding="utf-8" 必须写：提示词是中文，
    # 不写的话 Python 在部分系统上会用 GBK 之类的默认编码，直接读成乱码。
    with open(path, encoding="utf-8") as f:
        return f.read().strip()


def names() -> list[str]:
    """列出当前有哪些提示词（不含扩展名）。

    返回 : 排好序的名字列表，例如 ["log", "network", "storage"]

    用途：测试里检查"每个 Analyst 子类都能找到自己的提示词"，
    以及排查时一眼看出有哪些角色还没写提示词。
    """
    if not os.path.isdir(PROMPT_DIR):
        return []

    # 列表推导式：[对每个元素做处理 for 元素 in 列表 if 条件]。
    # 这里把文件名结尾的 ".txt" 切掉，只留名字。
    return sorted(
        filename[:-4]
        for filename in os.listdir(PROMPT_DIR)
        if filename.endswith(".txt")
    )
