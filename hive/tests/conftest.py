"""pytest 的公共配置。

这个文件存在的唯一原因：保证 `hive` 包能被导入。

pytest 的导入规则是"把 rootdir 放进 sys.path"，而本仓库的 rootdir 是 /workspace，
包实际在 /workspace/hive/hive 下，所以默认导入不到。
两种解决办法：
    1. uv sync 把 hive 作为 workspace 成员 editable 安装（推荐，接近真实使用）；
    2. 在这里手动把 /workspace/hive 插到 sys.path 最前面（兜底）。

这里做第 2 种，是因为 CI 或队友机器上可能还没跑 uv sync，
测试不应该因为"没装包"而失败——那是环境问题，不是代码问题。
"""

import sys
from pathlib import Path

# __file__ 是当前文件路径；parents[1] 是 /workspace/hive。
# 字符串化后插入 sys.path[0]，优先级高于 site-packages。
PACKAGE_ROOT = str(Path(__file__).resolve().parents[1])
if PACKAGE_ROOT not in sys.path:
    sys.path.insert(0, PACKAGE_ROOT)
