"""Tests for the background container monitor."""

import asyncio
from unittest.mock import AsyncMock

from agent import outbox, traces
from agent.bot import monitor
from agent.config.settings import Settings


def _settings(**kw):
    """A Settings isolated from the ambient environment."""
    return Settings(_env_file=None, **kw)


def _use_settings(monkeypatch, **kw):
    monkeypatch.setattr(monitor, "settings", _settings(**kw))


def test_endpoints_parsing(monkeypatch):
    """Pairs are split on '=', blanks and malformed items dropped, empty by default."""
    _use_settings(monkeypatch, monitored_endpoints="api=http://localhost:8000, db=http://localhost:5432")
    assert monitor._endpoints() == {
        "api": "http://localhost:8000",
        "db": "http://localhost:5432",
    }

    _use_settings(monkeypatch, monitored_endpoints="api=http://x,,=bad,no-equals")
    assert monitor._endpoints() == {"api": "http://x"}

    monkeypatch.delenv("MONITORED_ENDPOINTS", raising=False)
    _use_settings(monkeypatch)
    assert monitor._endpoints() == {}


def _posted() -> list[tuple]:
    """What the monitor put on the outbox: (channel, title, severity, body)."""
    return [(r["channel_id"], r["title"], r["severity"], r["body"]) for r in outbox.pending()]


def _stored(kind: str) -> dict:
    with monitor._db() as db:
        return dict(db.execute("SELECT target, state FROM monitor_state WHERE kind = ?", (kind,)).fetchall())


def _containers(monkeypatch, *pairs):
    found = [{"Names": [f"/{name}"], "State": state, "Status": state.capitalize()} for name, state in pairs]
    monkeypatch.setattr(monitor.docker, "list_containers", AsyncMock(return_value=found))


def test_poll_containers_alerts_on_filtered_container_stopping(monkeypatch):
    """A container matching docker_name_filter transitioning running -> stopped queues a critical alert."""
    _use_settings(
        monkeypatch,
        docker_monitor=True,
        docker_name_filter="lab-",
        discord_alert_channel_id=1,
        discord_status_channel_id=2,
    )
    monkeypatch.setattr(monitor, "list_watched_containers", list)

    _containers(monkeypatch, ("lab-agent-prometheus", "running"))
    assert asyncio.run(monitor._poll_containers()) == []
    assert _posted() == []

    _containers(monkeypatch, ("lab-agent-prometheus", "exited"))
    downs = asyncio.run(monitor._poll_containers())
    ((channel, title, severity, body),) = _posted()
    assert (channel, title, severity) == (1, "Container down", "critical")
    assert "lab-agent-prometheus" in body
    assert downs == [("lab-agent-prometheus", body)]  # for the tick to open an incident on


def test_a_restart_remembers_a_container_was_down(monkeypatch):
    """The state is in agent.db: after a restart neither the baseline nor the same down alerts again,
    and a recovery during the restart still posts."""
    _use_settings(monkeypatch, docker_monitor=True, discord_alert_channel_id=1, discord_status_channel_id=2)
    monkeypatch.setattr(monitor, "list_watched_containers", list)

    _containers(monkeypatch, ("lab-agent-prometheus", "exited"))
    asyncio.run(monitor._poll_containers())  # first sight: a baseline, no alert
    asyncio.run(monitor._poll_containers())  # the process restarted: still down, nothing new
    assert _posted() == []

    _containers(monkeypatch, ("lab-agent-prometheus", "running"))
    asyncio.run(monitor._poll_containers())
    assert [(c, t) for c, t, _, _ in _posted()] == [(2, "Container up")]


def test_poll_containers_recovery_alert_to_status_channel(monkeypatch):
    """A not-running -> running transition posts a recovery note to #status-updates."""
    _use_settings(
        monkeypatch, docker_monitor=True, docker_name_filter="lab-",
        discord_alert_channel_id=1, discord_status_channel_id=2,
    )
    monkeypatch.setattr(monitor, "list_watched_containers", list)
    monitor._changed("container", "lab-agent-api", "exited")

    _containers(monkeypatch, ("lab-agent-api", "running"))
    assert asyncio.run(monitor._poll_containers()) == []  # an up opens no incident
    ((channel, title, severity, body),) = _posted()
    assert (channel, severity) == (2, "info")
    assert "lab-agent-api" in body and "was exited" in body


def test_a_recovery_is_the_outcome_of_the_incident_run_its_outage_opened_once(monkeypatch):
    _use_settings(monkeypatch, docker_monitor=True, docker_name_filter="lab-", discord_alert_channel_id=1)
    monkeypatch.setattr(monitor, "list_watched_containers", list)

    def runs(*rows):
        with traces._db() as db:
            db.executemany("INSERT INTO runs (id, at, thread_id, priority, status) "
                           "VALUES (?, datetime('now', ?), ?, 'background', 'done')", rows)

    def poll(state):
        _containers(monkeypatch, ("lab-api", state), ("lab-db", state))
        asyncio.run(monitor._poll_containers())

    # Runs about earlier outages, from before these.
    runs(("older", "-1 hours", "incident:lab-api"), ("earlier", "-1 hours", "incident:lab-db"), ("stale", "-2 days", "incident:lab-db"))
    poll("running")  # a baseline
    poll("exited")
    runs(("opened", "-0 seconds", "incident:lab-api"))  # lab-api's down opened a run; lab-db's none (say, its cooldown)
    for state in ("running", "exited", "running"):  # then it flaps
        poll(state)
    with traces._db() as db:
        outcomes = dict(db.execute("SELECT id, outcome FROM runs"))
    assert outcomes == {"older": None, "opened": "recovered: the container `lab-api` is up again", "earlier": None, "stale": None}


def test_poll_containers_tracks_filtered_and_watched(monkeypatch):
    """Tracked = containers matching docker_name_filter ∪ explicitly watched."""
    _use_settings(
        monkeypatch,
        docker_monitor=True,
        docker_name_filter="lab-",
        discord_alert_channel_id=2,
        discord_status_channel_id=3,
    )
    monkeypatch.setattr(monitor, "list_watched_containers", lambda: ["extra-app"])

    _containers(monkeypatch, ("lab-agent-api", "running"), ("lab-agent-db", "running"), ("extra-app", "running"),
                ("untracked-sidecar", "exited"))
    asyncio.run(monitor._poll_containers())
    assert _stored("container") == {"lab-agent-api": "running", "lab-agent-db": "running", "extra-app": "running"}

    _containers(monkeypatch, ("lab-agent-api", "exited"), ("lab-agent-db", "running"), ("extra-app", "running"))
    asyncio.run(monitor._poll_containers())
    ((_, _, _, body),) = _posted()
    assert "lab-agent-api" in body


def test_poll_containers_empty_filter_tracks_all(monkeypatch):
    """With docker_name_filter empty, every container is in scope."""
    _use_settings(monkeypatch, docker_monitor=True, docker_name_filter="")
    monkeypatch.setattr(monitor, "list_watched_containers", list)
    _containers(monkeypatch, ("vllm", "running"), ("cadvisor", "running"))
    asyncio.run(monitor._poll_containers())
    assert _stored("container") == {"vllm": "running", "cadvisor": "running"}


def test_poll_containers_prunes_out_of_scope_state(monkeypatch):
    _use_settings(
        monkeypatch, docker_monitor=True, docker_name_filter="lab-", discord_alert_channel_id=2
    )
    monkeypatch.setattr(monitor, "list_watched_containers", list)
    monitor._changed("container", "lab-agent-api", "running")
    monitor._changed("container", "old", "running")

    _containers(monkeypatch, ("lab-agent-api", "running"))
    asyncio.run(monitor._poll_containers())
    assert _stored("container") == {"lab-agent-api": "running"}


def test_poll_endpoints_alerts_on_down_then_recovery(monkeypatch):
    """Baseline poll is silent; unreachable -> critical, reachable again -> info."""
    _use_settings(
        monkeypatch,
        monitored_endpoints="loki=http://localhost:3100/ready",
        discord_alert_channel_id=1,
        discord_status_channel_id=2,
    )

    monkeypatch.setattr(monitor, "probe", AsyncMock(return_value=True))
    asyncio.run(monitor._poll_endpoints())
    assert _posted() == []

    monkeypatch.setattr(monitor, "probe", AsyncMock(return_value=False))
    assert [name for name, _ in asyncio.run(monitor._poll_endpoints())] == ["loki"]
    monkeypatch.setattr(monitor, "probe", AsyncMock(return_value=True))
    assert asyncio.run(monitor._poll_endpoints()) == []
    asyncio.run(monitor._poll_endpoints())  # still up: nothing new

    (down, up) = _posted()
    assert down[0] == 1 and down[2] == "critical" and "loki" in down[3]
    assert up[0] == 2 and up[2] == "info"


def test_poll_endpoints_prunes_removed_endpoints(monkeypatch):
    _use_settings(monkeypatch, monitored_endpoints="")
    monitor._changed("endpoint", "gone", "up")
    asyncio.run(monitor._poll_endpoints())
    assert _stored("endpoint") == {}


def test_probe_treats_error_status_and_exceptions_as_down(monkeypatch):
    """A 5xx/4xx or a connection failure both mean 'down', never an exception."""
    class FakeResponse:
        def __init__(self, code):
            self.status_code = code
            self.is_server_error = code >= 500

    class FakeClient:
        def __init__(self, response=None, exc=None):
            self._response, self._exc = response, exc
        async def __aenter__(self):
            return self
        async def __aexit__(self, *a):
            return False
        async def get(self, _url):
            if self._exc:
                raise self._exc
            return self._response

    for code, expected in ((200, True), (301, True), (404, False), (503, False)):
        monkeypatch.setattr(
            monitor.httpx, "AsyncClient", lambda *a, _c=code, **kw: FakeClient(FakeResponse(_c))
        )
        assert asyncio.run(monitor.probe("http://x")) is expected

    monkeypatch.setattr(
        monitor.httpx, "AsyncClient",
        lambda *a, **kw: FakeClient(exc=monitor.httpx.ConnectError("refused")),
    )
    assert asyncio.run(monitor.probe("http://x")) is False


def test_poll_containers_logs_transitions_but_not_the_baseline(monkeypatch):
    """A transition must be recorded even with no alert channel configured; a baseline must not be."""
    from datetime import UTC, datetime, timedelta

    from agent.watchlist.repository import events_since

    _use_settings(
        monkeypatch,
        docker_monitor=True,
        discord_alert_channel_id=None,
        discord_status_channel_id=None,
    )
    monkeypatch.setattr(monitor, "list_watched_containers", list)
    since = datetime.now(UTC) - timedelta(minutes=1)

    _containers(monkeypatch, ("lab-agent-api", "running"))
    asyncio.run(monitor._poll_containers())
    assert events_since(since) == []

    _containers(monkeypatch, ("lab-agent-api", "exited"))
    asyncio.run(monitor._poll_containers())

    logged = events_since(since)
    assert [(e["target"], e["kind"], e["state"]) for e in logged] == [
        ("lab-agent-api", "container", "down")
    ]
    assert _posted() == []
