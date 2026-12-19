"""tools —— 智能体可调用的外部能力（目前只有 sysprobe 一个）。

这个 __init__.py 必须存在：加了它才是"常规包"，
`from tools.sysprobe import client` 才在任何目录下都稳定可用。
不加的话 Python 会当成命名空间包，在 editable 安装场景下偶尔找不到。
"""
