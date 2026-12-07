"""M1 网关：在 OpenAI 兼容端点前面加一层准入与优先级。

为什么先做网关而不是直接改 AIOS：
    1. 网关只依赖 HTTP，不改 AIOS / Cerebrum，风险最低；
    2. 压测器和 sysdoctor 都只改 `base_url` 就能 A/B“直连 vs 网关”；
    3. 队列、准入、取消这些能力可以先在网关验证，再搬进内核。

当前 MVP 的边界
---------------
    - 做：准入（总/分类在飞、KV、请求/token 桶）、429 + Retry-After、
      优先级头、流式透传、`/metrics` 看板；
    - 不做：网关内部排队（超额直接 429），也不支持多副本路由。
      队列版放在下一步；先把“过载时快速失败且不碰引擎”跑通。

模块划分：
    config.py        网关参数；
    metrics_cache.py 把 vLLM `/metrics` 缓存成 `free_kv_blocks`；
    server.py        HTTP 入口 + 转发 + 统计。
"""
