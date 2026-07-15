from __future__ import annotations

from pathlib import Path

import pytest

from backend.bililens import providers as provider_module
from backend.bililens.db import Database
from backend.bililens.providers import CircuitBreaker, CircuitOpenError


@pytest.fixture
def breaker(tmp_path: Path) -> CircuitBreaker:
    database = Database(tmp_path / "provider.db")
    database.initialize()
    circuit = CircuitBreaker(database)
    try:
        yield circuit
    finally:
        database.close()


@pytest.mark.parametrize("risk_code", [-352, -412])
def test_risk_code_pauses_for_24_hours_and_allows_one_manual_probe(
    breaker: CircuitBreaker, monkeypatch: pytest.MonkeyPatch, risk_code: int
) -> None:
    clock = 1_700_000_000_000
    monkeypatch.setattr(provider_module, "now_ms", lambda: clock)

    state = breaker.record_failure(code=risk_code, kind="risk", message="risk control")

    assert state["state"] == "paused"
    assert state["paused_until"] == clock + 24 * 60 * 60 * 1000
    assert state["last_code"] == risk_code
    with pytest.raises(CircuitOpenError) as blocked:
        breaker.before_request()
    assert blocked.value.kind == "paused"

    breaker.before_request(manual_probe=True)
    assert breaker.state()["manual_probe_used"] is True
    with pytest.raises(CircuitOpenError):
        breaker.before_request(manual_probe=True)


def test_three_recent_risk_failures_disable_adapter(
    breaker: CircuitBreaker, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = [1_700_000_000_000]
    monkeypatch.setattr(provider_module, "now_ms", lambda: clock[0])

    assert breaker.record_failure(code=-352, kind="risk", message="first")["state"] == "paused"
    clock[0] += 1_000
    assert breaker.record_failure(code=-412, kind="risk", message="second")["state"] == "paused"
    clock[0] += 1_000
    state = breaker.record_failure(code=-352, kind="risk", message="third")

    assert state["state"] == "disabled"
    assert state["paused_until"] is None
    with pytest.raises(CircuitOpenError) as blocked:
        breaker.before_request(manual_probe=True)
    assert blocked.value.kind == "disabled"


def test_pause_expires_after_24_hours(breaker: CircuitBreaker, monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [1_700_000_000_000]
    monkeypatch.setattr(provider_module, "now_ms", lambda: clock[0])
    breaker.record_failure(code=-352, kind="risk", message="temporary")

    clock[0] += 24 * 60 * 60 * 1000 + 1

    assert breaker.state()["state"] == "closed"
    breaker.before_request()
