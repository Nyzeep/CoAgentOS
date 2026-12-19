"""agents —— 9 个 AIOS agent 包的容器。

每个子目录都是一个独立的 agent 包，里面固定两个文件：
    entry.py    智能体类，必须能被 import，并且能用"一个名字"构造出来
    config.json 名字、描述、作者、版本、入口文件名、入口类名、能力标签

这个 __init__.py 的作用只有一个：让 `agents` 成为常规包，
测试里才能写 `from agents.storage_analyst.entry import StorageAnalyst`。

注意：AIOS 实际加载 agent 时**不走这个包**。它会把子目录里的文件
复制到缓存目录，再用 importlib 按文件路径单独加载 entry.py
（见 Cerebrum/cerebrum/manager/agent.py 的 load_agent）。
所以 entry.py 内部只能用"装在环境里的包"，不能用 `from ..xxx` 这种相对导入。
"""
