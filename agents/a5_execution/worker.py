"""Executor Worker (A5).

The executor runs on its own worker thread, separate from the orchestrator
and from any LLM-backed agent. State-changing steps run one at a time on this
worker; read-only steps can be submitted as a batch that runs in parallel.

In v1 the worker lives in the engine process. Moving it to its own process
only needs a queue in front of submit(); StepContext and StepExecutionResult
are already plain data.
"""

from concurrent.futures import Future, ThreadPoolExecutor
from typing import List

from contracts.execution import StepExecutionResult
from agents.a5_execution.executor import StepContext, StepExecutor


class ExecutorWorker:
    def __init__(self, executor: StepExecutor):
        self.executor = executor
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="a5-executor-worker")
        self._closed = False

    def submit(self, ctx: StepContext) -> "Future[StepExecutionResult]":
        if self._closed:
            raise RuntimeError("Executor worker is shut down")
        return self._pool.submit(self.executor.execute_step, ctx)

    def submit_reads(self, contexts: List[StepContext]) -> "Future[List[StepExecutionResult]]":
        if self._closed:
            raise RuntimeError("Executor worker is shut down")
        return self._pool.submit(self.executor.execute_parallel_reads, contexts)

    def shutdown(self, wait: bool = True) -> None:
        self._closed = True
        self._pool.shutdown(wait=wait)

    def __enter__(self) -> "ExecutorWorker":
        return self

    def __exit__(self, *exc) -> None:
        self.shutdown()
