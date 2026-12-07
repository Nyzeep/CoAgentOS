"""副本注册表：把静态配置 + 运行期指标变成路由器能消费的 `Replica`。

为什么需要它
------------
`router.py` 只负责“给一组 Replica 打分”，但 Replica 从哪来？
    - 静态部分：名字、上游地址、能力、单价、KV 总量来自部署配置；
    - 动态部分：空闲 KV、在飞数、排队数、前缀缓存来自 vLLM `/metrics`；
    - 健康状态：来自健康检查/最近一次指标是否成功。

本模块把两者合起来，并记住“最近一次观测时间”。路由器拿到的是快照，
不会被后台线程边写边读。

设计取舍
--------
    - 注册表本身不加锁：它设计成由**一个采集线程**更新、多个读线程取快照；
      如果要多线程写，调用方自己加锁（或在网关里用一把锁包住 update）。
    - 初始 healthy=False：还没采到指标前，不要把请求路由到“看起来空闲”
      但实际没启动的副本。
"""

from __future__ import annotations

# dataclass：配置/状态/快照都用它。
from dataclasses import dataclass
# time.perf_counter：记录最近一次观测时间。
import time

from hive.kernel.router import Replica


@dataclass(frozen=True)
class ReplicaSpec:
    """一个副本的静态配置。

    字段说明
    --------
    name : str
        唯一名字；重复会在注册表构造时报错。
    base_url : str
        OpenAI 兼容根地址（含 `/v1`），网关以后按它选上游。
    metrics_url : str
        该副本的 `/metrics` 地址；空串时由 `base_url` 推导
        （去掉 `/v1` 后拼 `/metrics`），推导逻辑在 collector.py。
    capabilities : frozenset[str]
        支持的能力标签，例如 {"chat", "json"}。
    cost_per_token : float
        相对单价，越小越便宜；本地免费副本填 0.0。
    total_kv_blocks : int
        引擎 KV 总块数（M0 实测 2987）；0 表示未知，此时无法从
        `gpu_cache_usage_perc` 换算空闲块，注册表保留上一次的值。
    """

    name: str
    base_url: str
    metrics_url: str = ""
    capabilities: frozenset[str] = frozenset()
    cost_per_token: float = 0.0
    total_kv_blocks: int = 0

    def validate(self) -> None:
        """检查静态配置；不合法抛 ValueError。"""
        if not self.name.strip():
            raise ValueError("ReplicaSpec.name 不能为空")
        if not self.base_url.strip():
            raise ValueError(f"{self.name}: base_url 不能为空")
        if self.metrics_url and not self.metrics_url.startswith(("http://", "https://")):
            raise ValueError(f"{self.name}: metrics_url 必须是 http(s) 地址")
        if self.cost_per_token < 0:
            raise ValueError(f"{self.name}: cost_per_token 不能为负")
        if self.total_kv_blocks < 0:
            raise ValueError(f"{self.name}: total_kv_blocks 不能为负")


@dataclass
class ReplicaState:
    """一个副本的最新观测值（可变，由采集线程更新）。"""

    spec: ReplicaSpec
    free_kv_blocks: int
    inflight: int = 0
    queue_depth: int = 0
    prefix_hashes: frozenset[str] = frozenset()
    healthy: bool = False
    last_update: float = 0.0


class ReplicaRegistry:
    """保存所有副本的静态配置与最新状态。

    用法：
        registry = ReplicaRegistry([spec_a, spec_b])
        registry.update_from_metrics("a", metrics)
        replicas = registry.snapshot()
        decision = choose_replica(request, replicas)
    """

    def __init__(self, specs: list[ReplicaSpec]) -> None:
        """按配置创建注册表；初始状态为"未观测、不健康"。

        参数
        ----
        specs : list[ReplicaSpec]
            副本静态配置；名字重复会抛 ValueError。
        """
        self._states: dict[str, ReplicaState] = {}

        for spec in specs:
            spec.validate()
            if spec.name in self._states:
                raise ValueError(f"副本名重复：{spec.name}")
            self._states[spec.name] = ReplicaState(
                spec=spec,
                free_kv_blocks=spec.total_kv_blocks,
                healthy=False,
            )

    def names(self) -> list[str]:
        """返回所有副本名（升序，便于日志/测试）。"""
        return sorted(self._states)

    def get(self, name: str) -> ReplicaSpec:
        """按名字取静态配置；不存在时抛 KeyError。"""
        return self._states[name].spec

    def register(self, spec: ReplicaSpec, *, healthy: bool = False) -> None:
        """运行时注册一个新副本。

        参数
        ----
        spec : ReplicaSpec
            静态配置；必须通过 `spec.validate()`。
        healthy : bool
            初始健康状态。默认 False：刚注册的副本还没采到指标，
            不应该立刻接流量；管理员明确知道它已启动时可以传 True。

        失败行为
        --------
        名字已存在时抛 ValueError（不静默覆盖，避免把旧状态丢掉）。
        """
        spec.validate()
        if spec.name in self._states:
            raise ValueError(f"副本已存在：{spec.name}")

        self._states[spec.name] = ReplicaState(
            spec=spec,
            free_kv_blocks=spec.total_kv_blocks,
            healthy=healthy,
        )

    def unregister(self, name: str) -> None:
        """移除一个副本；不存在时抛 KeyError。"""
        if name not in self._states:
            raise KeyError(name)
        del self._states[name]

    def update(
        self,
        name: str,
        *,
        free_kv_blocks: int | None = None,
        inflight: int | None = None,
        queue_depth: int | None = None,
        prefix_hashes: frozenset[str] | None = None,
        healthy: bool | None = None,
        now: float | None = None,
    ) -> None:
        """手动更新一个副本的观测值。

        参数
        ----
        name : str
            副本名；不存在时抛 KeyError（拼错名字必须立刻暴露）。
        free_kv_blocks : int | None
            空闲 KV 块数；None 表示不改。
        inflight : int | None
            在飞请求数；None 表示不改。
        queue_depth : int | None
            排队请求数；None 表示不改。
        prefix_hashes : frozenset[str] | None
            已缓存前缀哈希；None 表示不改。
        healthy : bool | None
            健康状态；None 表示不改。
        now : float | None
            观测时间（perf_counter 秒）；None 用当前时间。测试可注入。

        失败行为
        --------
        负的 free/inflight/queue 抛 ValueError；未知名字抛 KeyError。
        """
        state = self._states[name]

        if free_kv_blocks is not None:
            if free_kv_blocks < 0:
                raise ValueError(f"{name}: free_kv_blocks 不能为负")
            state.free_kv_blocks = free_kv_blocks
        if inflight is not None:
            if inflight < 0:
                raise ValueError(f"{name}: inflight 不能为负")
            state.inflight = inflight
        if queue_depth is not None:
            if queue_depth < 0:
                raise ValueError(f"{name}: queue_depth 不能为负")
            state.queue_depth = queue_depth
        if prefix_hashes is not None:
            state.prefix_hashes = frozenset(prefix_hashes)
        if healthy is not None:
            state.healthy = healthy

        state.last_update = time.perf_counter() if now is None else now

    def update_from_metrics(
        self,
        name: str,
        metrics: dict[str, float],
        now: float | None = None,
    ) -> None:
        """从 vLLM `/metrics` 的一帧更新副本状态。

        参数
        ----
        name : str
            副本名。
        metrics : dict[str, float]
            `parse_prometheus` 的结果。
        now : float | None
            观测时间；None 用当前时间。

        换算
        ----
            free_kv_blocks = total_kv_blocks × (1 - gpu_cache_usage_perc)
            inflight      = vllm:num_requests_running
            queue_depth   = vllm:num_requests_waiting

        失败行为
        --------
        未知名字抛 KeyError；指标缺失的字段保持原值；
        只要这一帧非空，就把 healthy 置 True。
        """
        state = self._states[name]
        usage = metrics.get("vllm:gpu_cache_usage_perc")

        if usage is not None and state.spec.total_kv_blocks > 0:
            # 使用率可能因统计口径略超 1；钳到 [0, 1] 避免负数块数。
            usage = min(1.0, max(0.0, float(usage)))
            state.free_kv_blocks = max(
                0, round(state.spec.total_kv_blocks * (1.0 - usage))
            )

        running = metrics.get("vllm:num_requests_running")
        if running is not None:
            state.inflight = max(0, int(running))

        waiting = metrics.get("vllm:num_requests_waiting")
        if waiting is not None:
            state.queue_depth = max(0, int(waiting))

        if metrics:
            state.healthy = True

        state.last_update = time.perf_counter() if now is None else now

    def mark_unhealthy(self, name: str) -> None:
        """把一个副本标记为不健康；未知名字抛 KeyError。"""
        self._states[name].healthy = False

    def snapshot(self) -> list[Replica]:
        """返回路由用的不可变快照，按名字升序。"""
        return [
            Replica(
                name=state.spec.name,
                capabilities=state.spec.capabilities,
                free_kv_blocks=state.free_kv_blocks,
                inflight=state.inflight,
                queue_depth=state.queue_depth,
                cost_per_token=state.spec.cost_per_token,
                prefix_hashes=state.prefix_hashes,
                healthy=state.healthy,
            )
            for state in (self._states[name] for name in sorted(self._states))
        ]
