"""Tests for the PromQL alert rules."""

import pytest

from agent.bot import monitor


def test_alert_rules_split_on_the_first_equals_only(monkeypatch):
    """PromQL contains '=', so only the first one separates name from expression."""
    monkeypatch.setattr(
        monitor.settings, "prometheus_alert_rules",
        "target_down=up == 0,saturated=rate(cpu[5m]) > 0.9,bad,=noname,noexpr=",
    )
    assert monitor._alert_rules() == {
        "target_down": "up == 0",
        "saturated": "rate(cpu[5m]) > 0.9",
    }


def test_no_rules_configured_is_empty(monkeypatch):
    monkeypatch.setattr(monitor.settings, "prometheus_alert_rules", "")
    assert monitor._alert_rules() == {}


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"status": "success", "data": {"result": [{"metric": {}}]}}, True),
        ({"status": "success", "data": {"result": []}}, False),
        ({"status": "error", "error": "bad query"}, None),
        ({"status": "success"}, False),
    ],
)
def test_rule_firing_reads_the_prometheus_envelope(monkeypatch, payload, expected):
    async def _query(_promql):
        return payload

    monkeypatch.setattr(monitor.prometheus, "query", _query)
    import asyncio

    assert asyncio.run(monitor._rule_firing("up == 0")) is expected


def test_rule_firing_is_none_when_prometheus_is_unreachable(monkeypatch):
    async def _query(_promql):
        raise OSError("connection refused")

    monkeypatch.setattr(monitor.prometheus, "query", _query)
    import asyncio

    assert asyncio.run(monitor._rule_firing("up == 0")) is None


def _rules(monkeypatch, rules, incident_channel=2):
    for name, value in (("prometheus_url", "http://prom"), ("prometheus_alert_rules", rules),
                        ("discord_alert_channel_id", 1), ("discord_status_channel_id", 3),
                        ("discord_incident_channel_id", incident_channel)):
        monkeypatch.setattr(monitor.settings, name, value)


def _firing(monkeypatch, firing):
    async def _query(_promql):
        if firing is None:
            raise OSError("connection refused")
        return {"status": "success", "data": {"result": [{"metric": {}}] if firing[0] else []}}

    monkeypatch.setattr(monitor.prometheus, "query", _query)


def test_a_firing_rule_posts_its_alert_then_opens_an_incident_the_tick_does_not_wait_for(monkeypatch):
    """The alert is on the outbox before any model call; the investigation runs in the background."""
    import asyncio

    from agent import outbox, runtime
    from agent.runtime import supervisor
    from tests.conftest import SlowLLM, use_fake_llm

    _rules(monkeypatch, "down=up == 0")
    firing = [False]
    _firing(monkeypatch, firing)
    use_fake_llm(monkeypatch, SlowLLM())

    async def run():
        await runtime.tick()  # the baseline
        firing[0] = True
        await asyncio.wait_for(runtime.tick(), timeout=2)
        (run,) = supervisor.runs
        assert [(r["channel_id"], r["title"], r["severity"]) for r in outbox.pending()] == [(1, "Alert rule firing", "critical")]
        run.cancel()
        await asyncio.wait({run})

    asyncio.run(run())


def test_a_failed_query_never_reads_as_resolved(monkeypatch):
    """Unreachable Prometheus must not turn a firing rule into a recovery notice."""
    import asyncio

    from agent import outbox

    _rules(monkeypatch, "down=up == 0")
    monitor._changed("rule", "down", "down")
    _firing(monkeypatch, None)

    assert asyncio.run(monitor._poll_alert_rules()) == []
    assert outbox.pending() == []
    assert monitor._changed("rule", "down", "down") is None  # still stored as firing


def test_a_flapping_rule_opens_one_investigation_in_ten_minutes(monkeypatch):
    """On the 5 s loop a rule can fire, clear and fire again; each flap must not start a new incident."""
    import asyncio
    from datetime import UTC, datetime, timedelta

    from agent import runtime

    _rules(monkeypatch, "brownout=power_supply_volts_min < 11.5 > 0")
    monitor._changed("rule", "brownout", "up")
    firing = [True]
    _firing(monkeypatch, firing)
    opened = []
    monkeypatch.setattr(runtime.supervisor, "submit", lambda _payload, config, **_: opened.append(config["configurable"]["thread_id"]))
    now = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)

    async def run():
        for step in range(130):  # 650 s of 5 s checks, the rule flipping each time
            firing[0] = step % 2 == 0
            await monitor._poll_alert_rules()
            runtime.drain(now + timedelta(seconds=5 * step))

    asyncio.run(run())
    assert opened == ["incident:brownout", "incident:brownout"]  # at once, and again once 600 s had passed


def test_the_cooldown_is_stored_so_a_restart_keeps_it_and_a_clock_step_back_does_not_hold_it():
    from datetime import UTC, datetime, timedelta

    now = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)
    assert monitor.incident_due("brownout", now)
    assert not monitor.incident_due("brownout", now + timedelta(seconds=599))  # nothing in memory: it is in agent.db
    assert monitor.incident_due("brownout", now + timedelta(seconds=600))
    assert monitor.incident_due("brownout", now - timedelta(days=30))  # the clock stepped back


def test_an_incident_continues_the_rules_own_thread_and_posts_after_the_alert(monkeypatch):
    """Each firing of a rule is a run on ``incident:{name}``; its reply goes to the incident channel."""
    import asyncio

    from langchain_core.messages import AIMessage

    from agent import outbox, runtime
    from agent.workflows import conversations
    from tests.conftest import QueueLLM, use_fake_llm

    _rules(monkeypatch, "brownout=power_supply_volts_min < 11.5 > 0")
    monitor._changed("rule", "brownout", "up")
    _firing(monkeypatch, [True])
    use_fake_llm(monkeypatch, QueueLLM([AIMessage(content="the PSU sagged")]))

    async def run():
        await runtime.tick()
        await asyncio.gather(*runtime.supervisor.runs)

    asyncio.run(run())
    assert [(r["channel_id"], r["title"]) for r in outbox.pending()] == [(1, "Alert rule firing"), (2, "Incident \u2014 brownout")]
    assert outbox.pending()[1]["body"] == "the PSU sagged"
    assert [t["thread_id"] for t in asyncio.run(conversations.list_threads())] == ["incident:brownout"]


def test_no_incident_without_an_incident_channel(monkeypatch):
    import asyncio

    from agent import runtime

    _rules(monkeypatch, "down=up == 0", incident_channel=None)
    monitor._changed("rule", "down", "up")
    _firing(monkeypatch, [True])
    monkeypatch.setattr(runtime.supervisor, "submit", lambda *a, **_: (_ for _ in ()).throw(AssertionError("no run")))
    asyncio.run(runtime.tick())
