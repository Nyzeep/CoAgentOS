"""storage_analyst —— 磁盘分析 agent 包。

目录里必须有：
    entry.py     智能体类（本包只有这一个 .py 文件）
    config.json  AIOS 读取的元数据

这两个文件会被 AIOS 打包进 .agent 文件，再解压到缓存目录加载，
所以 entry.py 不能依赖本目录里的其他 Python 文件（比如再 import 一个 helper.py），
但 .txt / .json 会被一起打包，可以正常读取。
"""
