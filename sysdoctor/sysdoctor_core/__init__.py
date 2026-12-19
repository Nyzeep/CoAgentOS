"""sysdoctor_core —— SysDoctor 的公共库。

放"被多个智能体共用、且和具体角色无关"的东西：
    schemas.py       数据结构定义（契约层）
    llm.py           LLM 包装层（温度、超时、JSON 校验重试）
    bus.py           消息总线 + 黑板 + trace
    dag.py           计划校验 + 依赖调度
    base.py          智能体基类、Analyst 基类
    trace2mermaid.py 把 trace 画成时序图和甘特图

这个文件之所以必须存在：有 __init__.py 的目录才是"常规包"（regular package），
没有的话 Python 3 会当成"命名空间包"（namespace package）——本地能 import，
但 uv/pip 用 editable 方式安装时容易找不到，出问题很难查。

约定：这里不做任何 re-export（不写 from .schemas import *）。
调用方一律写全路径 `from sysdoctor_core.schemas import Plan`，
这样看代码时一眼知道每个类来自哪个文件。
"""
