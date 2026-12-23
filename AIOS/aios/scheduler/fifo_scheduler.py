# Upstream source: agiresearch/AIOS (MIT License).
# Local CoAgentOS modifications: validate batch env vars once at init, fail
# batches on missing pool or submit error, guard atomic terminalization, support
# 0-arg legacy get_llm_syscall, drain queued syscalls cleanly on stop(), and add
# opt-in AIOS_SCHEDULER_POLICY=hrrn_prefix (HRRN + bounded prefix-affinity TTL
# + scheduler_stats()) while keeping default fifo behavior unchanged.
# This implements a (mostly) FIFO task queue using threads and queue, in a
# similar fashion to the round robin scheduler. However, the timeout is 1 second
# instead of 0.05 seconds.

from aios.hooks.types.llm import LLMRequestQueueGetMessage
from aios.hooks.types.memory import MemoryRequestQueueGetMessage
from aios.hooks.types.tool import ToolRequestQueueGetMessage
from aios.hooks.types.storage import StorageRequestQueueGetMessage
# from aios.hooks.types.llm import LLMRequestQueue
# from aios.hooks.types.memory import MemoryRequestQueue
# from aios.hooks.types.tool import ToolRequestQueue
# from aios.hooks.types.storage import StorageRequestQueue


from aios.memory.manager import MemoryManager
from aios.storage.storage import StorageManager
from aios.llm_core.adapter import LLMAdapter
from aios.tool.manager import ToolManager

from .base import BaseScheduler

from queue import Empty

import hashlib
import os
import threading
import traceback
import time
from concurrent.futures import ThreadPoolExecutor
import logging
from typing import Optional, Any, Dict, List

# Configure logging
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(name)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

class FIFOScheduler(BaseScheduler):
    """
    A FIFO (First-In-First-Out) task scheduler implementation.
    
    This scheduler processes tasks in the order they arrive.
    LLM tasks are batched based on a time interval. Other tasks (Memory, Storage, Tool)
    are processed individually as they arrive.
    
    Example:
        ```python
        scheduler = FIFOScheduler(
            llm=llm_adapter,
            memory_manager=memory_mgr,
            storage_manager=storage_mgr,
            tool_manager=tool_mgr,
            log_mode="console",
            get_llm_syscall=llm_queue.get,
            get_memory_syscall=memory_queue.get,
            get_storage_syscall=storage_queue.get,
            get_tool_syscall=tool_queue.get,
            batch_interval=0.1  # Process LLM requests every 100ms
        )
        scheduler.start()
        ```
    """

    def __init__(
        self,
        llm: LLMAdapter,
        memory_manager: MemoryManager,
        storage_manager: StorageManager,
        tool_manager: ToolManager,
        log_mode: str,
        get_llm_syscall: LLMRequestQueueGetMessage,
        get_memory_syscall: MemoryRequestQueueGetMessage,
        get_storage_syscall: StorageRequestQueueGetMessage,
        get_tool_syscall: ToolRequestQueueGetMessage,
        batch_interval: Optional[float] = None,
        policy: Optional[str] = None,
        prefix_ttl_s: Optional[float] = None,
    ):
        """
        Initialize the FIFO Scheduler.

        Args:
            llm: LLM adapter instance
            memory_manager: Memory management instance
            storage_manager: Storage management instance
            tool_manager: Tool management instance
            log_mode: Logging mode configuration
            get_llm_syscall: Function to get LLM syscalls
            get_memory_syscall: Function to get Memory syscalls
            get_storage_syscall: Function to get Storage syscalls
            get_tool_syscall: Function to get Tool syscalls
            batch_interval: Time interval in seconds to batch LLM requests. Defaults to 0.02;
            can be overridden with AIOS_LLM_BATCH_INTERVAL.
            policy: Scheduling policy ('fifo' or 'hrrn_prefix'); defaults to
            AIOS_SCHEDULER_POLICY env var or 'fifo'.
            prefix_ttl_s: Bounded TTL (seconds) for KV prefix-affinity bonus in
            'hrrn_prefix' mode; defaults to AIOS_PREFIX_TTL_S or 30.0.
        """
        super().__init__(
            llm,
            memory_manager,
            storage_manager,
            tool_manager,
            log_mode,
            get_llm_syscall,
            get_memory_syscall,
            get_storage_syscall,
            get_tool_syscall,
        )
        # 1s 的默认批窗口在多智能体串行链路里会被反复放大。这里用 20ms：
        # 同波次 Analyst 通常数毫秒内到达，仍能合批；Diagnoser 孤立请求只付 20ms。
        # 环境变量必须在构造实例时读取，不能写在函数默认值里：
        # 默认值在 import 模块时只求值一次，测试或启动脚本之后再改 env 不会生效。
        self.batch_interval = (
            self._read_env_float("AIOS_LLM_BATCH_INTERVAL", 0.02, min_value=0.0)
            if batch_interval is None
            else batch_interval
        )
        raw_policy = (policy if policy is not None else os.getenv("AIOS_SCHEDULER_POLICY", "fifo"))
        norm_policy = str(raw_policy or "fifo").strip().lower()
        if norm_policy not in ("fifo", "hrrn_prefix"):
            logger.warning("Unknown AIOS_SCHEDULER_POLICY=%r, falling back to 'fifo'", raw_policy)
            norm_policy = "fifo"
        self.policy = norm_policy
        self.prefix_ttl_s = (
            self._read_env_float("AIOS_PREFIX_TTL_S", 30.0, min_value=0.0)
            if prefix_ttl_s is None
            else max(0.0, float(prefix_ttl_s))
        )
        self._batch_workers = self._read_env_int("AIOS_LLM_BATCH_WORKERS", 4, min_value=1)
        self._coalesce_idle = self._read_env_float("AIOS_LLM_COALESCE_IDLE", 0.004, min_value=0.0)
        self._max_batch = self._read_env_int("AIOS_LLM_BATCH_MAX", 16, min_value=1)
        # 批执行放到线程池。旧实现同步执行批，若两个请求被拆到两个批，
        # 后一批必须等前一批推理结束，等于把并行波次退化回串行。
        self._batch_lock = threading.Lock()
        self._finalize_lock = threading.Lock()
        self._stats_lock = threading.Lock()
        self._pending_batches: Dict[Any, List[Any]] = {}
        self._batch_pool = self._new_batch_pool()
        # 有界前缀亲和记录：key -> 最近派发 monotonic 时间戳（仅 hrrn_prefix 策略使用）
        self._recent_prefixes: Dict[str, float] = {}
        self._prefix_bonus = 0.75
        self._max_recent_prefixes = 128
        self._starvation_age_s = 5.0
        self._batches_dispatched = 0
        self._requests_completed = 0
        self._total_queue_wait_ms = 0.0
        self._prefix_affinity_hits = 0

    @staticmethod
    def _read_env_float(name: str, default: float, *, min_value: float = 0.0) -> float:
        raw = os.getenv(name)
        if raw is None or not raw.strip():
            return default
        try:
            value = float(raw)
        except ValueError:
            logger.warning("Invalid float env %s=%r, falling back to %s", name, raw, default)
            return default
        if value < min_value:
            logger.warning("Env %s=%s < %s, clamping", name, value, min_value)
            return min_value
        return value

    @staticmethod
    def _read_env_int(name: str, default: int, *, min_value: int = 1) -> int:
        raw = os.getenv(name)
        if raw is None or not raw.strip():
            return default
        try:
            value = int(raw)
        except ValueError:
            logger.warning("Invalid int env %s=%r, falling back to %s", name, raw, default)
            return default
        if value < min_value:
            logger.warning("Env %s=%s < %s, clamping", name, value, min_value)
            return min_value
        return value

    def _new_batch_pool(self) -> ThreadPoolExecutor:
        return ThreadPoolExecutor(
            max_workers=self._batch_workers,
            thread_name_prefix="LLMBatchWorker",
        )

    def _get_next_llm_syscall(self, timeout: Optional[float] = None) -> Any:
        """Fetch next LLM syscall, falling back to 0-arg legacy queue getters."""
        if timeout is None:
            return self.get_llm_syscall()
        try:
            return self.get_llm_syscall(timeout=timeout)
        except TypeError:
            return self.get_llm_syscall()

    @staticmethod
    def _prefix_key(syscall: Any) -> str:
        """Extract a stable short prefix affinity key from syscall metadata/system message."""
        explicit = getattr(syscall, "prefix_key", None)
        if explicit:
            return str(explicit)[:48]
        query = getattr(syscall, "query", None)
        messages = getattr(query, "messages", None)
        if isinstance(messages, list):
            for msg in messages:
                if isinstance(msg, dict) and msg.get("role") == "system":
                    content = str(msg.get("content") or "")
                    if content:
                        # 前 512 字符足以区分共享 Analyst 前缀与不同角色模板
                        digest = hashlib.sha1(content[:512].encode("utf-8", errors="ignore")).hexdigest()[:12]
                        return f"sys:{digest}"
        return f"agent:{getattr(syscall, 'agent_name', 'unknown')}"

    @staticmethod
    def _estimate_service_s(syscall: Any) -> float:
        """Estimate relative service time (seconds) from max_new_tokens for HRRN scoring."""
        query = getattr(syscall, "query", None)
        raw_max = getattr(query, "max_new_tokens", None)
        if isinstance(raw_max, (int, float)) and not isinstance(raw_max, bool) and raw_max > 0:
            # 粗略按 ~200 tok/s 折算相对服务时长（仅用于批内排序，不影响超时）
            return max(0.05, float(raw_max) / 200.0)
        return 1.0

    def _order_batch(self, batch: List[Any], *, now_mono: Optional[float] = None, now_wall: Optional[float] = None) -> List[Any]:
        """Reorder a collected LLM batch according to self.policy.

        - ``fifo``: strictly returns the original arrival order untouched.
        - ``hrrn_prefix``: combines HRRN ``(wait_s + est_s) / est_s`` with a bounded
          KV prefix-affinity bonus (inspired by KVFlow/Continuum) for keys dispatched
          within ``prefix_ttl_s``, while aging long-waiting requests to prevent starvation.
        """
        if self.policy != "hrrn_prefix" or len(batch) <= 1:
            return batch

        mono = time.monotonic() if now_mono is None else now_mono
        wall = time.time() if now_wall is None else now_wall

        with self._stats_lock:
            # 清理过期前缀记录，避免长期运行内存增长
            if self.prefix_ttl_s > 0:
                expired = [k for k, ts in self._recent_prefixes.items() if mono - ts > self.prefix_ttl_s]
                for k in expired:
                    self._recent_prefixes.pop(k, None)
            else:
                self._recent_prefixes.clear()

            scored = []
            hits = 0
            for idx, syscall in enumerate(batch):
                created = syscall.get_created_time() if hasattr(syscall, "get_created_time") else None
                wait_s = max(0.0, wall - float(created)) if isinstance(created, (int, float)) else 0.0
                est_s = self._estimate_service_s(syscall)
                hrrn = (wait_s + est_s) / est_s
                pkey = self._prefix_key(syscall)
                last_seen = self._recent_prefixes.get(pkey)
                is_hit = (
                    self.prefix_ttl_s > 0
                    and last_seen is not None
                    and (mono - last_seen) <= self.prefix_ttl_s
                )
                if is_hit:
                    hits += 1
                # 防饿死老化项：等待超过 _starvation_age_s 时获得显著加分，压过前缀亲和加分
                aging_boost = (wait_s / self._starvation_age_s) if wait_s >= self._starvation_age_s else 0.0
                score = hrrn + (self._prefix_bonus if is_hit else 0.0) + aging_boost
                scored.append((score, -idx, syscall, pkey))

            scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
            ordered = [item[2] for item in scored]
            for _, _, _, pkey in scored:
                self._recent_prefixes[pkey] = mono
            # 超过容量上限时淘汰最旧前缀键
            while len(self._recent_prefixes) > self._max_recent_prefixes:
                oldest = min(self._recent_prefixes, key=self._recent_prefixes.get)  # type: ignore[arg-type]
                self._recent_prefixes.pop(oldest, None)
            self._prefix_affinity_hits += hits
            return ordered

    def scheduler_stats(self) -> Dict[str, Any]:
        """Return a thread-safe snapshot of scheduler dispatch and queue-wait metrics."""
        with self._stats_lock:
            avg_wait = (
                round(self._total_queue_wait_ms / self._requests_completed, 3)
                if self._requests_completed > 0
                else 0.0
            )
            return {
                "policy": self.policy,
                "batches_dispatched": self._batches_dispatched,
                "requests_completed": self._requests_completed,
                "avg_queue_wait_ms": avg_wait,
                "prefix_affinity_hits": self._prefix_affinity_hits,
            }
        
    def _execute_syscall(
        self, 
        syscall: Any,
        executor: Any,
        syscall_type: str
    ) -> Optional[Dict[str, Any]]:
        """
        Execute a system call with proper status tracking and error handling.
        
        Args:
            syscall: The system call to execute
            executor: Function to execute the syscall
            syscall_type: Type of the syscall for logging
            
        Returns:
            Optional[Dict[str, Any]]: Response from the syscall execution
            
        Example:
            ```python
            response = scheduler._execute_syscall(
                llm_syscall,
                self.llm.execute_llm_syscall,
                "LLM"
            )
            ```
        """
        try:
            syscall.set_status("executing")
            self.logger.log(
                f"{syscall.agent_name} is executing {syscall_type} syscall.\n",
                "executing"
            )
            syscall.set_start_time(time.time())

            response = executor(syscall)
            with self._finalize_lock:
                if not syscall.event.is_set():
                    syscall.set_response(response)
                    syscall.set_status("done")
                    syscall.set_end_time(time.time())
                    # 事件必须最后置位：等待线程被唤醒后会立刻读取 status/end_time；
                    # 先 set event 会让上层看到 still executing 而重复入队或算出 None 差值。
                    syscall.event.set()

            self.logger.log(
                f"Completed {syscall_type} syscall for {syscall.agent_name}. "
                f"Thread ID: {syscall.get_pid()}\n",
                "done"
            )
            
            return response

        except Exception as e:
            logger.error(f"Error executing {syscall_type} syscall: {str(e)}")
            traceback.print_exc()
            # 必须唤醒等待中的调用线程并写入终态，否则 syscall.join() 永久阻塞。
            try:
                with self._finalize_lock:
                    if not syscall.event.is_set():
                        syscall.set_response(None)
                        syscall.set_status("error")
                        syscall.set_end_time(time.time())
                        syscall.event.set()
            except Exception:
                logger.exception("Failed to finalize failed syscall")
            return None


    def _execute_batch_syscalls(
        self,
        batch: List[Any],
        executor: Any,
        syscall_type: str
    ) -> None:
        """
        Execute a batch of system calls with proper status tracking and error handling.

        Args:
            batch: The list of system calls to execute
            executor: Function to execute the batch of syscalls
            syscall_type: Type of the syscalls for logging
        """
        if not batch:
            return

        start_time = time.time()
        wait_ms_sum = 0.0
        for syscall in batch:
            try:
                syscall.set_status("executing")
                created = syscall.get_created_time() if hasattr(syscall, "get_created_time") else None
                if isinstance(created, (int, float)):
                    wait_ms_sum += max(0.0, (start_time - float(created)) * 1000.0)
                logger.info(f"{syscall.agent_name} preparing batched {syscall_type} syscall.")
                syscall.set_start_time(start_time)
            except Exception as e:
                logger.error(f"Error preparing syscall {getattr(syscall, 'agent_name', 'unknown')} for batch execution: {str(e)}")
                continue

        if not batch:
            logger.warning(f"Empty batch after preparation for {syscall_type}, skipping execution.")
            return

        # self.logger.log(
        #     f"Executing batch of {len(batch)} {syscall_type} syscalls.\n",
        #     "executing_batch"
        # )
        logger.info(f"Executing batch of {len(batch)} {syscall_type} syscalls.")

        try:
            responses = executor(batch)

            with self._stats_lock:
                self._requests_completed += len(batch)
                self._total_queue_wait_ms += wait_ms_sum

            for i, syscall in enumerate(batch):
                logger.info(f"Completed batched {syscall_type} syscall for {syscall.agent_name}. "
                    f"Thread ID: {syscall.get_pid()}\n")


        except Exception as e:
            logger.error(f"Error executing {syscall_type} syscall batch: {str(e)}")
            traceback.print_exc()
            self._fail_syscalls(batch, f"Batch execution failed: {e}")

    def _fail_syscalls(self, batch: List[Any], message: str) -> None:
        """把一批尚未完成的 syscall 写成 error 终态并唤醒等待线程。"""
        try:
            from cerebrum.llm.apis import LLMResponse
            error_response = LLMResponse(
                response_message=None,
                error=message,
                finished=True,
                status_code=500,
            )
        except Exception:
            error_response = None
        for syscall in batch:
            try:
                with self._finalize_lock:
                    if not syscall.event.is_set():
                        syscall.set_response(error_response)
                        syscall.set_status("error")
                        syscall.set_end_time(time.time())
                        syscall.event.set()
            except Exception:
                logger.exception("Failed to finalize failed batch syscall")

    def _forget_batch(self, future: Any) -> None:
        with self._batch_lock:
            self._pending_batches.pop(future, None)


    def process_llm_requests(self) -> None:
        """
        Process LLM requests from the queue in batches based on batch_interval.
        
        Example:
            ```python
            # Collects LLM requests for 0.1 seconds (default) then processes them:
            # Batch = [
            #   {"messages": [{"role": "user", "content": "Hello"}]},
            #   {"messages": [{"role": "user", "content": "World"}]}
            # ]
            # Calls self.llm.execute_batch_llm_syscall(Batch)
            ```
        """
        while self.active:
            try:
                # get 本身最多阻塞 0.1s；先等第一批请求，而不是无条件下载一个
                # batch_interval。旧写法是 sleep(0.1) + queue.get(timeout=0.1)，
                # 单个 Diagnoser 请求最差会白等约 0.2s。
                first = self.get_llm_syscall()
            except Empty:
                continue

            batch = [first]
            deadline = time.monotonic() + self.batch_interval
            # 自适应合批：同波次请求通常相隔几毫秒到达，但孤立请求不应把整个
            # batch_interval 白等完。每收到一条后再等 coalesce_idle；队列安静就
            # 立即发车；批满 max_batch 也立即发车。
            while len(batch) < self._max_batch:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    batch.append(
                        self._get_next_llm_syscall(timeout=max(0.001, min(self._coalesce_idle, remaining)))
                    )
                except Empty:
                    break

            batch = self._order_batch(batch)
            if self.policy == "hrrn_prefix" and len(batch) == 1:
                mono = time.monotonic()
                pkey = self._prefix_key(batch[0])
                with self._stats_lock:
                    prev = self._recent_prefixes.get(pkey)
                    if self.prefix_ttl_s > 0 and prev is not None and (mono - prev) <= self.prefix_ttl_s:
                        self._prefix_affinity_hits += 1
                    self._recent_prefixes[pkey] = mono

            pool = self._batch_pool
            if pool is None:
                self._fail_syscalls(batch, "scheduler batch pool unavailable")
                break
            try:
                future = pool.submit(
                    self._execute_batch_syscalls, batch, self.llm.execute_llm_syscalls, "LLM"
                )
            except Exception as exc:
                logger.error("Failed to submit LLM batch: %s", exc)
                self._fail_syscalls(batch, f"Failed to submit batch: {exc}")
                if not self.active:
                    break
                continue
            with self._stats_lock:
                self._batches_dispatched += 1
            with self._batch_lock:
                self._pending_batches[future] = batch
            future.add_done_callback(self._forget_batch)

    def process_memory_requests(self) -> None:
        """
        Process Memory requests from the queue.
        
        Example:
            ```python
            scheduler.process_memory_requests()
            # Processes Memory requests like:
            # {
            #     "operation": "store",
            #     "data": {"key": "value"}
            # }
            ```
        """
        while self.active:
            try:
                memory_syscall = self.get_memory_syscall()
                self._execute_syscall(
                    memory_syscall,
                    self.memory_manager.address_request,
                    "Memory"
                )
            except Empty:
                pass

    def process_storage_requests(self) -> None:
        """
        Process Storage requests from the queue.
        
        Example:
            ```python
            scheduler.process_storage_requests()
            # Processes Storage requests like:
            # {
            #     "operation": "write",
            #     "path": "/tmp/file.txt",
            #     "content": "Hello, World!"
            # }
            ```
        """
        while self.active:
            try:
                storage_syscall = self.get_storage_syscall()
                self._execute_syscall(
                    storage_syscall,
                    self.storage_manager.address_request,
                    "Storage"
                )
            except Empty:
                pass

    def process_tool_requests(self) -> None:
        """
        Process Tool requests from the queue.
        
        Example:
            ```python
            scheduler.process_tool_requests()
            # Processes Tool requests like:
            # {
            #     "name": "calculator",
            #     "arguments": {
            #         "operation": "add",
            #         "numbers": [1, 2]
            #     }
            # }
            ```
        """
        while self.active:
            try:
                tool_syscall = self.get_tool_syscall()
                self._execute_syscall(
                    tool_syscall,
                    self.tool_manager.address_request,
                    "Tool"
                )
            except Empty:
                pass

    def start(self) -> None:
        """
        Start all request processing threads.
        
        Example:
            ```python
            scheduler = FIFOScheduler(...)
            scheduler.start()
            # Starts processing all types of requests
            ```
        """
        self.active = True
        if self._batch_pool is None:
            self._batch_pool = self._new_batch_pool()
        self.start_processing_threads([
            self.process_llm_requests,
            self.process_memory_requests,
            self.process_storage_requests,
            self.process_tool_requests
        ])

    def stop(self) -> None:
        """
        Stop all request processing threads.
        
        Example:
            ```python
            scheduler.stop()
            # Stops all processing threads gracefully
            ```
        """
        self.active = False
        self.stop_processing_threads()
        pool = self._batch_pool
        self._batch_pool = None
        # 必须在 shutdown 前取快照：cancel_futures 会立刻触发 done callback，
        # 把被取消的 future 从 _pending_batches 里移除，之后再查就漏掉了。
        with self._batch_lock:
            pending = list(self._pending_batches.items())
            self._pending_batches.clear()
        if pool is not None:
            # 已经发出的推理允许自然完成；cancel_futures 只取消还没开始的批。
            pool.shutdown(wait=False, cancel_futures=True)
        for future, batch in pending:
            if future.cancelled():
                # 被取消批里的 syscall 仍有人等在 join() 上，必须写错误终态并唤醒。
                self._fail_syscalls(batch, "scheduler stopped before batch started")

        # 排空队列中尚未取出的 LLM syscall，防止停机时调用方永久阻塞在 join()。
        # 仅在 get_llm_syscall 支持 timeout 参数时非阻塞排空，避免 0 参旧队列阻塞。
        drained: List[Any] = []
        if self.get_llm_syscall is not None:
            while True:
                try:
                    drained.append(self.get_llm_syscall(timeout=0.0))
                except (Empty, TypeError):
                    break
        if drained:
            self._fail_syscalls(drained, "scheduler stopped before dispatch")
