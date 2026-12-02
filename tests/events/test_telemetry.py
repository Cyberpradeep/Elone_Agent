"""OpenTelemetry spans and per-agent latency, tokens and cost."""

import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from contracts.audit import AuditEvent, AuditEventTypeEnum
from events.telemetry import ModelPrice, PriceTable, TelemetryCollector, agent_span, get_tracer

TENANT, ISSUE = "tenant-01", "INC-2041"
PRICES = PriceTable({"model-a": ModelPrice(input_per_1k_usd=0.5, output_per_1k_usd=1.5)})


@pytest.fixture
def tracing():
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    return get_tracer(provider), exporter


def test_agent_span_exports_otel_span_with_attributes(tracing):
    tracer, exporter = tracing
    collector = TelemetryCollector(PRICES)
    with agent_span(collector, tracer, TENANT, ISSUE, "a1_understanding", "Match SOP") as span:
        span.add_tokens("model-a", 1000, 200)
    (s,) = exporter.get_finished_spans()
    assert s.name == "agent.a1_understanding"
    attrs = dict(s.attributes)
    assert attrs["elone.issue_id"] == ISSUE and attrs["elone.tokens_in"] == 1000 and attrs["elone.tokens_out"] == 200
    assert attrs["elone.cost_usd"] == 0.8  # 1.0 * 0.5 + 0.2 * 1.5
    assert attrs["elone.latency_ms"] >= 0


def test_collector_aggregates_per_agent(tracing):
    tracer, _ = tracing
    collector = TelemetryCollector(PRICES)
    for _ in range(2):
        with agent_span(collector, tracer, TENANT, ISSUE, "a2_planning", "Build plan") as span:
            span.add_tokens("model-a", 500, 100)
    stats = collector.get(TENANT, ISSUE, "a2_planning")
    assert stats.calls == 2 and stats.tokens_in == 1000 and stats.tokens_out == 200
    assert stats.cost_usd == pytest.approx(0.8) and stats.cost_complete
    assert stats.status == "IDLE" and stats.latency_ms_avg is not None


def test_status_is_working_inside_span(tracing):
    tracer, _ = tracing
    collector = TelemetryCollector()
    with agent_span(collector, tracer, TENANT, ISSUE, "a4_policy", "Evaluate risk"):
        assert collector.get(TENANT, ISSUE, "a4_policy").status == "WORKING"
        assert collector.get(TENANT, ISSUE, "a4_policy").current_task == "Evaluate risk"


def test_errors_mark_span_and_agent(tracing):
    tracer, exporter = tracing
    collector = TelemetryCollector()
    with pytest.raises(TimeoutError):
        with agent_span(collector, tracer, TENANT, ISSUE, "a1_understanding", "Match SOP"):
            raise TimeoutError("LLM too slow")
    stats = collector.get(TENANT, ISSUE, "a1_understanding")
    assert stats.status == "ERROR" and stats.last_error == "TimeoutError"
    assert exporter.get_finished_spans()[0].status.status_code == StatusCode.ERROR


def test_unknown_model_cost_is_flagged_not_zeroed(tracing):
    tracer, exporter = tracing
    collector = TelemetryCollector(PRICES)
    with agent_span(collector, tracer, TENANT, ISSUE, "a6_verifier", "Summarise") as span:
        span.add_tokens("model-unpriced", 100, 100)
    stats = collector.get(TENANT, ISSUE, "a6_verifier")
    assert stats.cost_complete is False
    assert "elone.cost_usd" not in exporter.get_finished_spans()[0].attributes


def test_price_table_from_env():
    table = PriceTable.from_env({"ELONE_MODEL_PRICES": '{"m": {"input_per_1k_usd": 1, "output_per_1k_usd": 2}}'})
    assert table.cost("m", 1000, 1000) == 3.0 and table.cost("other", 1, 1) is None
    assert PriceTable.from_env({}).cost("m", 1, 1) is None


def _tool_result_event(seq, attempt, error=None, actor="a5_executor"):
    return AuditEvent.create(
        sequence_number=seq, event_id=f"EVT-{seq:012x}", event_type=AuditEventTypeEnum.TOOL_INVOKED,
        issue_id=ISSUE, tenant_id=TENANT, actor=actor,
        payload={"phase": "result", "invocation": {"attempt": attempt, "error_code": error}},
    )


def test_tool_calls_and_retries_come_from_audit_events():
    collector = TelemetryCollector()
    collector.ingest_audit_event(_tool_result_event(1, 1, "BACKUP_JOB_FAILED"))
    collector.ingest_audit_event(_tool_result_event(2, 2, "BACKUP_JOB_FAILED"))
    collector.ingest_audit_event(_tool_result_event(3, 3))
    intent = AuditEvent.create(sequence_number=4, event_id="EVT-00000000000a", event_type=AuditEventTypeEnum.TOOL_INVOKED,
                               issue_id=ISSUE, tenant_id=TENANT, actor="a5_executor", payload={"phase": "intent"})
    collector.ingest_audit_event(intent)  # Intents are not calls
    stats = collector.get(TENANT, ISSUE, "a5_executor")
    assert (stats.tool_calls, stats.retries, stats.last_error) == (3, 2, "BACKUP_JOB_FAILED")


def test_snapshot_and_run_totals_are_per_run(tracing):
    tracer, _ = tracing
    collector = TelemetryCollector(PRICES)
    with agent_span(collector, tracer, TENANT, ISSUE, "a2_planning", "plan") as s:
        s.add_tokens("model-a", 1000, 0)
    with agent_span(collector, tracer, TENANT, "INC-2042", "a2_planning", "plan"):
        pass
    collector.ingest_audit_event(_tool_result_event(1, 2))
    assert [r.agent for r in collector.snapshot(TENANT, ISSUE)] == ["a2_planning", "a5_executor"]
    totals = collector.run_totals(TENANT, ISSUE)
    assert totals["tokens_in"] == 1000 and totals["tool_calls"] == 1 and totals["retries"] == 1
