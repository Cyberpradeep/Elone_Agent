"""Parallel read-only steps, the separate executor worker, and the no-LLM rule."""

import pathlib
import re
import threading
import time

import pytest

from agents.a5_execution import ExecutorWorker
from contracts.execution import StepStatusEnum
from tools.adapters.mock import MockMonitoring

from tests.execution.conftest import L1, L3, SPOOLER, make_plan

PARALLEL_PLAN = make_plan(
    "INC-2041",
    ("winrm_jea", "get_service", SPOOLER, L1),
    ("monitoring", "check_sql", {"instance": "PROD-SQL-01"}, L1),
    ("winrm_jea", "nslookup", {"target_host": "WKS-0142", "target": "gateway.local"}, L1),
    ("winrm_jea", "restart_service", SPOOLER, L3),
)


class _SlowMonitoring(MockMonitoring):
    """Sleeps outside the mock's lock so concurrent calls really overlap."""

    def __init__(self, delay):
        super().__init__()
        self.delay = delay
        self.active = 0
        self.peak = 0
        self._count_lock = threading.Lock()

    def call(self, operation, request, credential=None):
        with self._count_lock:
            self.active += 1
            self.peak = max(self.peak, self.active)
        time.sleep(self.delay)
        with self._count_lock:
            self.active -= 1
        return super().call(operation, request, credential)


def test_read_only_steps_run_in_parallel(env):
    e = env(call_timeout_seconds=5)
    slow = _SlowMonitoring(delay=0.2)
    e.registry.register_adapter(slow, granted_scopes=["monitoring.read"])
    plan = make_plan("INC-2043", *[("monitoring", "check_sql", {"instance": "PROD-SQL-01"}, L1)] * 4,
                     sop_id="SOP-DB-021")
    contexts = [e.ctx(plan, n) for n in (1, 2, 3, 4)]
    started = time.monotonic()
    results = e.executor.execute_parallel_reads(contexts)
    elapsed = time.monotonic() - started
    assert all(r.status == StepStatusEnum.SUCCEEDED for r in results)
    assert [r.step_number for r in results] == [1, 2, 3, 4]
    assert slow.peak > 1
    assert elapsed < 0.6  # Serial would take at least 0.8s


def test_mixed_read_tools_in_parallel_keep_order(env):
    e = env()
    results = e.executor.execute_parallel_reads([e.ctx(PARALLEL_PLAN, n) for n in (1, 2, 3)])
    assert [r.step_number for r in results] == [1, 2, 3]
    assert all(r.succeeded for r in results)


def test_state_changing_steps_cannot_run_in_parallel(env):
    e = env()
    with pytest.raises(ValueError, match="read-only"):
        e.executor.execute_parallel_reads([e.ctx(PARALLEL_PLAN, 1), e.ctx(PARALLEL_PLAN, 4)])
    assert e.adapters["winrm_jea"].calls == []


def test_empty_parallel_batch(env):
    assert env().executor.execute_parallel_reads([]) == []


def test_worker_runs_steps_on_its_own_thread(env):
    e = env()
    seen = []
    original = e.executor.execute_step

    def spy(ctx):
        seen.append(threading.current_thread().name)
        return original(ctx)

    e.executor.execute_step = spy
    with ExecutorWorker(e.executor) as worker:
        result = worker.submit(e.ctx(PARALLEL_PLAN, 4)).result(timeout=5)
        reads = worker.submit_reads([e.ctx(PARALLEL_PLAN, 1)]).result(timeout=5)
    assert result.status == StepStatusEnum.SUCCEEDED
    assert reads[0].succeeded
    assert seen[0].startswith("a5-executor-worker")


def test_worker_refuses_work_after_shutdown(env):
    worker = ExecutorWorker(env().executor)
    worker.shutdown()
    with pytest.raises(RuntimeError):
        worker.submit(None)
    with pytest.raises(RuntimeError):
        worker.submit_reads([])


def test_executor_contains_no_llm():
    """The plan requires the executor worker to have no LLM inside it."""
    source = "\n".join(p.read_text(encoding="utf-8") for p in pathlib.Path("agents/a5_execution").glob("*.py"))
    for forbidden in ("langchain", "openai", "anthropic", "ollama", "mistral", "genai", "llm"):
        assert not re.search(rf"\bimport\s+[\w.]*{forbidden}|from\s+[\w.]*{forbidden}", source, re.IGNORECASE), forbidden
