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


def test_firing_rule_does_not_block_the_poll_loop(monkeypatch):
    """A slow investigation must not delay the next container/endpoint check."""
    import asyncio

    monkeypatch.setattr(monitor.settings, "prometheus_url", "http://prom")
    monkeypatch.setattr(monitor.settings, "prometheus_alert_rules", "down=up == 0")
    monkeypatch.setattr(monitor.settings, "discord_alert_channel_id", 1)
    monkeypatch.setattr(monitor.settings, "discord_incident_channel_id", 2)
    monkeypatch.setattr(monitor, "_rule_state", {"down": False})

    async def _query(_promql):
        return {"status": "success", "data": {"result": [{"metric": {}}]}}

    sent = []

    async def _send(*args, **kwargs):
        sent.append(kwargs.get("title"))

    started = asyncio.Event()

    async def _slow_incident(*_args):
        started.set()
        await asyncio.sleep(30)

    monkeypatch.setattr(monitor.prometheus, "query", _query)
    monkeypatch.setattr(monitor.discord_alert, "send_alert", _send)
    monkeypatch.setattr(monitor, "_open_incident", _slow_incident)

    async def run():
        await asyncio.wait_for(monitor._poll_alert_rules(None), timeout=2)
        await asyncio.wait_for(started.wait(), timeout=2)
        for task in list(monitor._incident_tasks):
            task.cancel()

    asyncio.run(run())
    assert sent == ["Alert rule firing"]


def test_a_failed_query_never_reads_as_resolved(monkeypatch):
    """Unreachable Prometheus must not turn a firing rule into a recovery notice."""
    import asyncio

    monkeypatch.setattr(monitor.settings, "prometheus_url", "http://prom")
    monkeypatch.setattr(monitor.settings, "prometheus_alert_rules", "down=up == 0")
    monkeypatch.setattr(monitor.settings, "discord_status_channel_id", 1)
    monkeypatch.setattr(monitor, "_rule_state", {"down": True})

    async def _query(_promql):
        raise OSError("connection refused")

    sent = []
    monkeypatch.setattr(monitor.prometheus, "query", _query)
    monkeypatch.setattr(monitor.discord_alert, "send_alert", lambda *a, **k: sent.append(k))

    asyncio.run(monitor._poll_alert_rules(None))

    assert sent == []
    assert monitor._rule_state["down"] is True


def test_a_flapping_rule_opens_one_investigation_in_ten_minutes(monkeypatch):
    """On the 5 s loop a rule can fire, clear and fire again; each flap must not start a new incident."""
    import asyncio

    monkeypatch.setattr(monitor.settings, "prometheus_url", "http://prom")
    monkeypatch.setattr(monitor.settings, "prometheus_alert_rules", "brownout=power_supply_volts_min < 11.5 > 0")
    monkeypatch.setattr(monitor.settings, "discord_alert_channel_id", 1)
    monkeypatch.setattr(monitor.settings, "discord_status_channel_id", 1)
    monkeypatch.setattr(monitor.settings, "discord_incident_channel_id", 2)
    monkeypatch.setattr(monitor, "_rule_state", {"brownout": False})
    monkeypatch.setattr(monitor, "_incident_at", {})
    clock = [1000.0]
    monkeypatch.setattr(monitor.time, "monotonic", lambda: clock[0])
    firing = [True]

    async def _query(_promql):
        return {"status": "success", "data": {"result": [{"metric": {}}] if firing[0] else []}}

    async def _send(*args, **kwargs):
        pass

    opened = []

    async def _incident(_bot, name, _promql):
        opened.append(name)

    monkeypatch.setattr(monitor.prometheus, "query", _query)
    monkeypatch.setattr(monitor.discord_alert, "send_alert", _send)
    monkeypatch.setattr(monitor, "_open_incident", _incident)

    async def run():
        for step in range(130):  # 650 s of 5 s checks, the rule flipping each time
            firing[0] = step % 2 == 0
            clock[0] += 5
            await monitor._poll_alert_rules(None)
            await asyncio.sleep(0)

    asyncio.run(run())
    assert opened == ["brownout", "brownout"]  # at 5 s and again once 600 s had passed


def test_an_incident_continues_the_rules_own_thread(monkeypatch):
    """Each firing of a rule is a run on ``incident:{name}``, not a thread thrown away."""
    import asyncio

    monkeypatch.setattr(monitor.settings, "discord_incident_channel_id", 2)
    asked, posted = [], []

    async def _ask(question, thread_id=None):
        asked.append(thread_id)
        return "the PSU sagged"

    async def _post(_channel, title, chunks, _bot):
        posted.append((title, chunks))

    monkeypatch.setattr(monitor, "ask", _ask)
    monkeypatch.setattr(monitor.discord_alert, "post_report", _post)
    asyncio.run(monitor._open_incident(None, "brownout", "power_supply_volts_min < 11.5"))
    assert asked == ["incident:brownout"]
    assert posted == [("Incident — brownout", ["the PSU sagged"])]
