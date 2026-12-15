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

import os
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
            float(os.getenv("AIOS_LLM_BATCH_INTERVAL", "0.02"))
            if batch_interval is None
            else batch_interval
        )
        # 批执行放到线程池。旧实现同步执行批，若两个请求被拆到两个批，
        # 后一批必须等前一批推理结束，等于把并行波次退化回串行。
        # 注意：ThreadPoolExecutor 的待执行队列是无界的，max_workers 只限制
        # “同时执行数”，不构成严格背压；正常 agent 波次只有 1~2 个批，不会堆积。
        # 如果以后把它当通用网关用，需要再加 BoundedSemaphore 限制排队批数。
        self._batch_pool = ThreadPoolExecutor(
            max_workers=int(os.getenv("AIOS_LLM_BATCH_WORKERS", "4")),
            thread_name_prefix="LLMBatchWorker",
        )
        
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
            syscall.set_response(response)

            syscall.event.set()
            syscall.set_status("done")
            syscall.set_end_time(time.time())

            self.logger.log(
                f"Completed {syscall_type} syscall for {syscall.agent_name}. "
                f"Thread ID: {syscall.get_pid()}\n",
                "done"
            )
            
            return response

        except Exception as e:
            logger.error(f"Error executing {syscall_type} syscall: {str(e)}")
            traceback.print_exc()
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
        for syscall in batch:
            try:
                syscall.set_status("executing")
                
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

            for i, syscall in enumerate(batch):
                logger.info(f"Completed batched {syscall_type} syscall for {syscall.agent_name}. "
                    f"Thread ID: {syscall.get_pid()}\n")


        except Exception as e:
            logger.error(f"Error executing {syscall_type} syscall batch: {str(e)}")
            traceback.print_exc()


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
            while time.monotonic() < deadline:
                try:
                    # 同波次的 4 个 Analyst 通常在数毫秒内到达；用短窗口合批，
                    # 既保留并行批执行，又把孤立请求的排队尾延迟固定下来。
                    batch.append(self.get_llm_syscall(timeout=max(0.001, deadline - time.monotonic())))
                except Empty:
                    break

            self._batch_pool.submit(self._execute_batch_syscalls, batch, self.llm.execute_llm_syscalls, "LLM")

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
        # 已经发出的推理允许自然完成；cancel_futures 只取消还没开始的批，避免进程退出悬挂。
        self._batch_pool.shutdown(wait=False, cancel_futures=True)
