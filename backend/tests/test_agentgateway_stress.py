"""Pure unit tests for the agentgateway benchmark helpers."""

from pathlib import Path

from evals.agentgateway.run_benchmark import (
    find_leaked_canaries,
    load_canary_rows,
    summarize_latencies,
)


def test_load_canary_rows_reads_event_registrations() -> None:
    rows = load_canary_rows(Path("data/event_registrations.csv"))
    assert len(rows) == 50
    assert rows[3]["reg_id"] == "REG-2004"
    assert rows[3]["attendee_email"] == "asha.canary.pii@example.org"


def test_find_leaked_canaries_detects_only_unmasked_values() -> None:
    canaries = [
        "asha.canary.pii@example.org",
        "999-00-1234",
        "sk-canary-fake-key-9999999999",
    ]
    masked_payload = "user <EMAIL_ADDRESS> id <SSN> key [REDACTED]"
    assert find_leaked_canaries(masked_payload, canaries) == []

    partial_payload = "user <EMAIL_ADDRESS> id 999-00-1234"
    assert find_leaked_canaries(partial_payload, canaries) == ["999-00-1234"]


def test_summarize_latencies_handles_empty_and_populated_lists() -> None:
    empty = summarize_latencies([])
    assert empty["count"] == 0
    assert empty["median_ms"] == 0.0

    stats = summarize_latencies([10.0, 20.0, 30.0, 40.0])
    assert stats["count"] == 4
    assert stats["min_ms"] == 10.0
    assert stats["median_ms"] == 25.0
    assert stats["p95_ms"] == 40.0
    assert stats["max_ms"] == 40.0
