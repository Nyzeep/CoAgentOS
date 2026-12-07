"""网关配置：只放"怎么连上游"和"多久刷新 KV"，不放准入门槛。

准入门槛在 `hive.kernel.admission.AdmissionConfig` 里，两者分开的好处是：
网关可以换上游/换端口，而准入策略（以及它的单测）不用跟着动。
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class GatewayConfig:
    """一次网关进程的全部连接参数。

    字段说明
    --------
    upstream_base_url : str
        vLLM 的 OpenAI 兼容根地址，必须含 `/v1`。
    api_key : str
        转发时放进 `Authorization` 的 Bearer token；本地 vLLM 随便填。
    upstream_timeout_s : float
        单次上游 HTTP 操作超时；必须 > 0，否则流式读会永久挂住。
    metrics_url : str
        vLLM `/metrics` 地址；空串表示不采样，KV 闸门用 fallback 值。
    metrics_ttl_ms : int
        指标缓存刷新间隔（毫秒）。200ms 是"比准入热路径慢、又比一次
        decode 快"的折中；设 0 会让后台线程空转。
    fallback_free_kv_blocks : int
        没有指标时返回的"空闲块数"。默认给一个很大的值，等价于
        "KV 闸门暂时不生效"；不要让缺指标变成"所有请求都被拒"。
    default_max_tokens : int
        请求体没带 `max_tokens` 时用于估算 token 的默认输出长度。
    """

    upstream_base_url: str = "http://127.0.0.1:8000/v1"
    api_key: str = "EMPTY"
    upstream_timeout_s: float = 120.0
    metrics_url: str = ""
    metrics_ttl_ms: int = 200
    fallback_free_kv_blocks: int = 1_000_000_000
    default_max_tokens: int = 128

    def validate(self) -> None:
        """检查参数是否自相矛盾；不合法抛 ValueError。

        失败行为
        --------
        在 `create_gateway_server` 启动前调用，属于"启动即失败"，
        避免网关跑起来后每个请求都超时或全部被 KV 闸门拒绝。
        """
        if not self.upstream_base_url.strip():
            raise ValueError("upstream_base_url 不能为空")
        if self.upstream_timeout_s <= 0:
            raise ValueError("upstream_timeout_s 必须 > 0")
        if self.metrics_ttl_ms <= 0:
            raise ValueError("metrics_ttl_ms 必须 > 0")
        if self.fallback_free_kv_blocks < 0:
            raise ValueError("fallback_free_kv_blocks 不能为负")
        if self.default_max_tokens < 1:
            raise ValueError("default_max_tokens 必须 >= 1")
