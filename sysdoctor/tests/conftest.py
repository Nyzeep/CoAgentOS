"""pytest 的公共路径设置。

为什么需要这个文件
------------------
测试文件在 `sysdoctor/tests/` 下，而 `sysdoctor_core`、`agents`、`tools`
都在上一级目录。pytest 默认只把 rootdir（/workspace）放进 sys.path，
所以不手工插入路径时，`import sysdoctor_core` 会失败。

以前每个测试文件都写一遍 `sys.path.insert(...)`；新增测试一多，
漏写一次就会得到 "ModuleNotFoundError"，看起来像代码坏了。
放在 conftest.py 里，pytest 会在收集用例前自动执行，所有测试共享。

注意
----
`agents` 不是安装进虚拟环境的包（sysdoctor 的 wheel 只打包
`sysdoctor_core`），所以必须靠这个路径插入才能 import 到
`agents.planner.entry` 这类模块。
"""

import os
import sys

# __file__ = sysdoctor/tests/conftest.py
# 第一次 dirname → sysdoctor/tests；第二次 → sysdoctor/
SYSDOCTOR_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

if SYSDOCTOR_ROOT not in sys.path:
    sys.path.insert(0, SYSDOCTOR_ROOT)
