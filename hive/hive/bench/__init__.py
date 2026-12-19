"""压测与基线测量工具（M0）。

包含五个模块：

    stats.py        纯函数：分位数、均值、汇总，不碰网络，最容易测；
    loadgen.py      压测器：预热、闭环/泊松、TTFT/TPOT/多 SLO、raw JSONL；
    mock_server.py  离线假服务：复刻 OpenAI 兼容接口的流式返回，用于自测；
    metrics.py      从 vLLM `/metrics` 采样并汇总（前缀命中、排队、KV 水位）；
    analyze.py      把一批 c*.json 压成一张可贴文档的 Markdown 表。

为什么把统计和指标拆出去：
    压测器的网络部分容易受环境影响，而"分位数算得对不对""Prometheus 解析得对不对"
    必须能稳定验证。拆开以后，它们可以用固定输入写单元测试，不依赖任何服务。
"""
