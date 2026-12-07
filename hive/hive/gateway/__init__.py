"""M1 网关：在 OpenAI 兼容端点前面加一层准入与优先级。

为什么先做网关而不是直接改 AIOS：
    1. 网关只依赖 HTTP，不改 AIOS / Cerebrum，风险最低；
    2. 压测器和 sysdoctor 都只改 `base_url` 就能 A/B“直连 vs 网关”；
    3. 队列、准入、取消这些能力可以先在网关验证，再搬进内核。

两种模式
--------
    enable_queue=False（默认）：MVP 语义，准入不过直接 429；
    enable_queue=True         ：先排队，能赶上 deadline 就等，赶不上才拒。

队列版的关键取舍：
    每条请求带一个相对 deadline（`X-Hive-Deadline-Ms`）；
    调度线程按 `estimated_service_s` 判断“再等还来不来得及”，
    宁可早拒，也不要把请求拖到 deadline 之后才失败——后者会浪费 GPU 算力。

模块划分：
    config.py        网关参数；
    metrics_cache.py 把 vLLM `/metrics` 缓存成 `free_kv_blocks`；
    queue.py         `SchedulerService`：出队 → 准入 → 放行/重排；
    server.py        HTTP 入口 + 转发 + 统计。
"""
