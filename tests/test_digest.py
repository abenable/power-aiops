"""Tests for the daily and weekly digests and the status snapshot, and the schedules that post them."""

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from agent import outbox, policy, runtime
from agent.bot import digest
from agent.tools import schedule
from agent.watchlist.repository import events_since, record_event
from tests.conftest import RecordingLLM, use_fake_llm

_MONDAY = datetime(2026, 8, 17, 5, 0, tzinfo=UTC)


@pytest.fixture
def quiet_infra(monkeypatch):
    """No containers, no endpoints — leaves the event log as the only content."""
    monkeypatch.setattr(digest.docker, "list_containers", AsyncMock(return_value=[]))
    monkeypatch.setattr(digest, "get_monitored_endpoints", dict)
    monkeypatch.setattr(digest, "list_watched_containers", list)


@pytest.fixture
def reports(monkeypatch):
    """A reports and a status channel, and the seeded schedules."""
    monkeypatch.setattr(runtime.settings, "discord_reports_channel_id", 123)
    monkeypatch.setattr(runtime.settings, "discord_status_channel_id", 456)
    monkeypatch.setattr(runtime.settings, "report_hour_utc", 5)
    monkeypatch.setattr(runtime.settings, "weekly_report_weekday", 0)
    before = _MONDAY - timedelta(hours=1)
    for kind, thread in (("digest", runtime.DAILY), ("digest", runtime.WEEKLY), ("status", "status")):
        schedule.seed(kind, thread, runtime._next_digest(thread, before) if kind == "digest" else before)


def _no_run(*_a, **_kw):
    raise AssertionError("no run")


def _fire(now):
    async def run():
        await runtime.fire_due(now)
        await asyncio.gather(*runtime.supervisor.runs)

    asyncio.run(run())


def _posted():
    return [(r["channel_id"], r["title"], r["body"]) for r in outbox.pending()]


def test_daily_reports_no_changes_when_nothing_happened(quiet_infra):
    body = asyncio.run(digest.build_daily(_MONDAY))
    assert "- no changes" in body


def test_daily_lists_transitions_from_the_last_day(quiet_infra):
    record_event("lab-agent-api", "container", "down")
    record_event("lab-agent-api", "container", "up")
    body = asyncio.run(digest.build_daily())
    assert body.count("`lab-agent-api`") == 2
    assert "down" in body and "up" in body


def test_weekly_pairs_events_into_outage_counts_and_downtime():
    events = [
        {"target": "api", "kind": "container", "state": "down", "at": "2026-08-11 10:00:00"},
        {"target": "api", "kind": "container", "state": "up", "at": "2026-08-11 10:30:00"},
        {"target": "api", "kind": "container", "state": "down", "at": "2026-08-12 09:00:00"},
        {"target": "api", "kind": "container", "state": "up", "at": "2026-08-12 11:15:00"},
    ]
    stats = digest._downtime(events)
    assert stats["api"]["outages"] == 2
    assert digest._duration(stats["api"]["downtime"]) == "2h45m"  # 30m + 2h15m
    assert "still_down" not in stats["api"]


def test_weekly_counts_an_unclosed_outage_as_still_down():
    down_at = datetime.now(UTC) - timedelta(hours=2)
    events = [
        {
            "target": "web",
            "kind": "endpoint",
            "state": "down",
            "at": down_at.strftime("%Y-%m-%d %H:%M:%S"),
        }
    ]
    stats = digest._downtime(events)
    assert stats["web"]["still_down"] is True
    assert stats["web"]["downtime"] >= timedelta(hours=2)


def test_the_weekly_run_is_asked_to_investigate_what_flapped(quiet_infra):
    asked = asyncio.run(digest.question("weekly", _MONDAY))
    assert "repeatedly" not in asked and "- no transitions recorded" in asked
    for _ in range(digest._FLAP_THRESHOLD):
        record_event("lab-agent-api", "container", "down")
        record_event("lab-agent-api", "container", "up")
    asked = asyncio.run(digest.question("weekly"))
    first, facts = asked.split("\n\n", 1)
    assert "These went down repeatedly: `lab-agent-api`. Check their logs and metrics" in first
    assert "down 2×" in facts


def test_the_digests_fire_at_the_report_hour_the_weekly_only_on_its_weekday(quiet_infra, reports, monkeypatch):
    seen: list[str] = []
    use_fake_llm(monkeypatch, RecordingLLM(seen, reply="Quiet day.", flat=True))

    def reported():
        return [t.split(" \u2014")[0] for c, t, _ in _posted() if c == 123]

    _fire(_MONDAY - timedelta(minutes=1))
    assert reported() == []
    _fire(_MONDAY)
    assert sorted(reported()) == ["Daily report", "Weekly report"]
    # The agent wrote the summary on each digest's own thread; the lists follow it, model-free.
    body = next(b for _, t, b in _posted() if t.startswith("Daily report"))
    assert body.startswith("Quiet day.\n\n**Containers**") and "- no changes" in body
    assert any(s.startswith("Write the summary of the daily report for 2026-08-17") for s in seen)

    _fire(_MONDAY + timedelta(days=1))
    assert sorted(reported()) == ["Daily report", "Daily report", "Weekly report"]


def test_a_digest_still_posts_its_lists_when_the_run_fails(quiet_infra, reports, monkeypatch):
    from agent.agent import get_agent

    use_fake_llm(monkeypatch, RecordingLLM([]))

    async def run():
        config = runtime._config(runtime.DAILY, "digest")
        config["configurable"]["run_id"] = "r1"
        await runtime._deliver(await get_agent(), runtime.Run(None, config, "background", None), RuntimeError("model down"))

    asyncio.run(run())
    ((channel_id, title, body),) = _posted()
    assert channel_id == 123 and title.startswith("Daily report")
    assert body.startswith("(could not finish this run: model down)\n\n**Containers**") and "- no changes" in body


def test_no_digest_runs_without_a_reports_channel_or_while_halted(quiet_infra, reports, monkeypatch):
    monkeypatch.setattr(runtime.supervisor, "submit", _no_run)
    monkeypatch.setattr(runtime.settings, "discord_reports_channel_id", None)
    _fire(_MONDAY)
    monkeypatch.setattr(runtime.settings, "discord_reports_channel_id", 123)
    policy.set_halt(True)
    _fire(_MONDAY + timedelta(days=1))
    policy.set_halt(False)
    # Each skipped digest moved on to its next time, so a lifted halt does not fire a backlog.
    assert all(row["next_at"] > (_MONDAY + timedelta(days=1)).isoformat() for row in schedule.due(_MONDAY + timedelta(days=9)))


def test_the_next_digest_follows_the_settings(monkeypatch):
    monkeypatch.setattr(runtime.settings, "report_hour_utc", 5)
    monkeypatch.setattr(runtime.settings, "weekly_report_weekday", 2)  # Wednesday
    assert runtime._next_digest(runtime.DAILY, _MONDAY - timedelta(minutes=1)) == _MONDAY
    assert runtime._next_digest(runtime.DAILY, _MONDAY) == _MONDAY + timedelta(days=1)
    assert runtime._next_digest(runtime.WEEKLY, _MONDAY) == _MONDAY + timedelta(days=2)


def test_events_since_ignores_anything_before_the_cutoff():
    record_event("api", "container", "down")
    assert events_since(datetime.now(UTC) - timedelta(minutes=5)) != []
    assert events_since(datetime.now(UTC) + timedelta(minutes=5)) == []


def test_the_status_clock_posts_the_snapshot_with_no_model_even_while_halted(quiet_infra, reports, monkeypatch):
    """The 2-hourly status update is the digest snapshot as it is."""
    monkeypatch.setattr(runtime.supervisor, "submit", _no_run)
    policy.set_halt(True)
    _fire(_MONDAY - timedelta(minutes=1))
    ((channel_id, title, body),) = _posted()
    assert channel_id == 456 and title == "Status \u2014 2026-08-17 04:59 UTC"
    assert "**Containers**" in body and "**Endpoints**" in body
    assert outbox.pending()[0]["severity"] == "info"
    _fire(_MONDAY + timedelta(minutes=30))  # not due again for two hours
    assert len(_posted()) == 1


def test_status_post_skipped_without_a_channel(quiet_infra, reports, monkeypatch):
    monkeypatch.setattr(runtime.settings, "discord_status_channel_id", None)
    _fire(_MONDAY - timedelta(minutes=1))
    assert _posted() == []
