"""Tests for the HTTP API."""

from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from agent import api, policy
from agent.tools import network
from agent.tools.actions import NODE_ACTIONS
from agent.watchlist.repository import add_watched_container, record_event

CONTAINERS = [
    {"Names": ["/lab-agent-bot"], "State": "running", "Status": "Up 2 hours", "Image": "agent-bot",
     "Labels": {"power-aiops.criticality": "critical"}},
    {"Names": ["/loki"], "State": "exited", "Status": "Exited (1) 5m ago", "Image": "loki"},
]


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(api.docker, "list_containers", AsyncMock(return_value=CONTAINERS))
    monkeypatch.setattr(api, "get_monitored_endpoints", lambda: {"prom": "http://p/-/healthy"})
    monkeypatch.setattr(api, "probe", AsyncMock(return_value=True))
    monkeypatch.setattr(api.settings, "api_key", "")
    monkeypatch.setattr(api.settings, "docker_name_filter", "")
    return TestClient(api.app)


def test_the_api_refuses_a_non_loopback_address_without_a_key(monkeypatch):
    import uvicorn

    from agent.__main__ import main

    started = []
    monkeypatch.setattr(uvicorn, "run", lambda app, host, port: started.append(host))
    monkeypatch.setattr(api.settings, "api_key", "")
    for host in ("0.0.0.0", "::", "192.168.88.10", "ctl"):
        with pytest.raises(SystemExit) as refused:
            main(["api", "--host", host])
        assert "API_KEY" in str(refused.value.code)
    for host in ("127.0.0.1", "::1", "localhost"):
        main(["api", "--host", host])
    monkeypatch.setattr(api.settings, "api_key", "k")
    main(["api", "--host", "0.0.0.0"])
    assert started == ["127.0.0.1", "::1", "localhost", "0.0.0.0"]


def test_health_needs_no_key_and_states_read_only(client):
    body = client.get("/health").json()
    assert body["status"] == "ok"
    assert body["read_only"] is True


def test_status_separates_up_from_down(client):
    body = client.get("/status").json()
    assert body["containers_down"] == ["loki"]
    assert body["endpoints_down"] == []
    assert {c["name"] for c in body["containers"]} == {"lab-agent-bot", "loki"}


def test_services_lists_names_and_endpoints(client):
    body = client.get("/services").json()
    assert set(body["containers"]) == {"lab-agent-bot", "loki"}
    assert body["endpoints"] == {"prom": "http://p/-/healthy"}


def test_investigate_passes_the_question_and_who_asked_through(client, monkeypatch):
    seen = []

    async def _fake(question, thread_id=None, interrupt=False, **who):
        seen.append((question, thread_id, who))
        return "loki is down"

    monkeypatch.setattr(api, "investigate", _fake)
    body = client.post("/investigate", json={"question": "what is down?", "thread_id": "t1"}).json()
    assert body["answer"] == "loki is down"
    discord = {"actor": "user:discord:42", "surface": "discord-channel"}
    assert client.post("/investigate", json={"question": "and now?", "thread_id": "t1", **discord}).status_code == 200
    assert seen == [
        ("what is down?", "t1", {"actor": "anonymous", "surface": "api"}),  # a caller that named no one
        ("and now?", "t1", discord),
    ]
    # The service identity, `local` and the schedule surface are the server's to give; a client cannot claim them.
    for claim in ({"actor": "service:power-aiops"}, {"actor": "able"}, {"actor": "local"}, {"surface": "schedule"}):
        assert client.post("/investigate", json={"question": "q", **claim}).status_code == 422


def test_only_a_loopback_call_with_no_api_key_set_is_local(client, monkeypatch):
    seen = []

    async def _fake(question, thread_id=None, interrupt=False, **who):
        seen.append(who["actor"])
        return "ok"

    monkeypatch.setattr(api, "investigate", _fake)
    monkeypatch.setattr(api, "report", AsyncMock(return_value="ok"))
    for host in ("127.0.0.1", "::1"):
        TestClient(api.app, client=(host, 5000)).post("/investigate", json={"question": "q"})
    TestClient(api.app, client=("192.168.88.10", 5000)).post("/investigate", json={"question": "q"})
    monkeypatch.setattr(api.settings, "api_key", "k")
    TestClient(api.app, client=("127.0.0.1", 5000)).post("/investigate", json={"question": "q"}, headers={"X-API-Key": "k"})
    assert seen == ["local", "local", "anonymous", "anonymous"]
    TestClient(api.app, client=("127.0.0.1", 5000)).post("/report", json={"service": "loki"}, headers={"X-API-Key": "k"})
    assert api.report.await_args.kwargs["actor"] == "anonymous"


def test_report_passes_the_service_through(client, monkeypatch):
    monkeypatch.setattr(api, "report", AsyncMock(return_value="**Summary** fine"))
    assert client.post("/report", json={"service": "loki"}).json()["answer"] == "**Summary** fine"


def test_digest_rejects_an_unknown_kind(client, monkeypatch):
    monkeypatch.setattr(api.digest, "build_daily", AsyncMock(return_value="body"))
    assert client.get("/digest/daily").json()["body"] == "body"
    assert client.get("/digest/hourly").status_code == 422


def test_events_window_is_bounded(client):
    record_event("loki", "container", "down")
    assert client.get("/events?hours=24").json()["count"] >= 1
    assert client.get("/events?hours=0").status_code == 422
    assert client.get(f"/events?hours={api.MAX_EVENT_HOURS + 1}").status_code == 422


def test_watchlist_add_then_remove(client):
    # A partial name is resolved against every container, as the bot's /watch did before it lost the socket.
    added = client.post("/watchlist", json={"container": "agent_bot"})
    assert added.status_code == 201 and added.json() == {"container": "lab-agent-bot", "added": True}
    assert client.post("/watchlist", json={"container": "nope"}).status_code == 404
    assert "lab-agent-bot" in client.get("/watchlist").json()["containers"]
    # separator-agnostic, the same rule the slash command uses
    assert client.delete("/watchlist/lab_agent_bot").json()["removed"] is True
    assert client.get("/watchlist").json()["containers"] == []


def test_removing_an_unwatched_container_is_404(client):
    assert client.delete("/watchlist/nope").status_code == 404


def test_docker_failure_is_503_not_500(client, monkeypatch):
    monkeypatch.setattr(api.docker, "list_containers", AsyncMock(side_effect=OSError("no socket")))
    response = client.get("/containers")
    assert response.status_code == 503
    assert "docker unavailable" in response.json()["detail"]


def test_api_key_gates_every_route_except_health(monkeypatch, client):
    monkeypatch.setattr(api.settings, "api_key", "secret")
    add_watched_container("loki")

    assert client.get("/health").status_code == 200

    guarded = [
        ("get", "/services"), ("get", "/containers"), ("get", "/status"),
        ("get", "/events"), ("get", "/digest/daily"), ("get", "/watchlist"),
        ("post", "/investigate"), ("post", "/investigate/stream"), ("post", "/report"),
        ("post", "/watchlist"), ("delete", "/watchlist/loki"),
        ("get", "/threads"), ("get", "/threads/any"), ("get", "/tools"),
        ("get", "/policy"), ("put", "/policy/mode"), ("get", "/audit"),
        ("get", "/outbox"), ("post", "/outbox"), ("post", "/outbox/1/delivered"),
    ]
    for method, path in guarded:
        kwargs = {"json": {}} if method in ("post", "put") else {}
        assert getattr(client, method)(path, **kwargs).status_code == 401, path
        wrong = getattr(client, method)(path, headers={"X-API-Key": "nope"}, **kwargs)
        assert wrong.status_code == 401, path


def test_investigate_rejects_an_empty_question(client):
    assert client.post("/investigate", json={"question": ""}).status_code == 422
    assert client.post("/investigate", json={}).status_code == 422


def test_containers_carry_their_criticality_label(client):
    found = {c["name"]: c["criticality"] for c in client.get("/containers").json()["containers"]}
    assert found == {"lab-agent-bot": "critical", "loki": None}
    assert {c["name"]: c["criticality"] for c in client.get("/status").json()["containers"]} == found


def test_policy_shows_the_rules_in_force_and_which_actions_can_be_undone(client):
    policy.POLICY_PATH.write_text('mode = "confirm"\n[[rule]]\ntarget = "bot"\nmode = "observe"\n')
    assert client.get("/policy").json() == {
        "mode": "confirm",
        "max_actions_per_incident": 3,
        "rules": [{"action": "*", "target": "bot", "mode": "observe"}],
        "ride_through_sec": 30,
        "fallback": [],
        "actions": policy.ACTIONS,
    }


def test_audit_is_newest_first_with_parsed_args_and_a_bounded_limit(client):
    for i, event in enumerate(["asked", "approved", "started"]):
        call = {"id": "c1", "name": "pause_container", "args": {"container": f"pi1/x{i}"}}
        policy.record("t1", call, event, "recommend")
    policy.record("t2", {"id": "c2", "name": "pause_container", "args": {"container": "y"}}, "refused")
    entries = client.get("/audit?thread_id=t1").json()["entries"]
    assert [e["event"] for e in entries] == ["started", "approved", "asked"]
    assert entries[0]["args"] == {"container": "pi1/x2"} and entries[0]["thread_id"] == "t1"
    assert [e["event"] for e in client.get("/audit?limit=2").json()["entries"]] == ["refused", "started"]
    assert client.get("/audit?limit=0").status_code == 422
    assert client.get("/audit?limit=1001").status_code == 422


def test_tools_mark_whether_each_action_can_be_undone(client):
    policy.POLICY_PATH.write_text('mode = "recommend"')
    found = {t["name"]: t for t in client.get("/tools").json()["tools"]}
    # Every action whose access level is configured (tools/network.py), with its flag; node actions need NODES.
    offered = {n: t["reversible"] for n, t in found.items() if "reversible" in t}
    assert offered == {n: r for n, r in policy.ACTIONS.items() if network.bound(n) and n not in NODE_ACTIONS}
    assert "reversible" not in found["docker_status"]


def test_the_mode_can_be_changed_at_once_and_the_change_is_logged(client):
    policy.POLICY_PATH.write_text('mode = "observe"\n[[rule]]\ntarget = "bot"\nmode = "observe"\n')
    tools = lambda: {t["name"] for t in client.get("/tools").json()["tools"]}
    assert not tools() & set(policy.ACTIONS)

    raised = client.put("/policy/mode", json={"mode": "recommend"})
    assert raised.status_code == 200 and raised.json() == client.get("/policy").json()
    assert raised.json()["mode"] == "recommend" and raised.json()["rules"][0]["mode"] == "observe"
    assert {a for a in policy.ACTIONS if network.bound(a) and a not in NODE_ACTIONS} <= tools()
    entry = client.get("/audit").json()["entries"][0]
    assert (entry["event"], entry["detail"], entry["thread_id"]) == ("mode", "observe → recommend", "web")

    assert client.put("/policy/mode", json={"mode": "observe"}).json()["mode"] == "observe"
    assert not tools() & set(policy.ACTIONS)
    assert client.put("/policy/mode", json={"mode": "yolo"}).status_code == 422


def test_a_policy_file_that_does_not_parse_is_left_alone(client):
    policy.POLICY_PATH.write_text('mode = "self-heal"\nmod = "x"')
    refused = client.put("/policy/mode", json={"mode": "recommend"})
    assert refused.status_code == 409 and "not changed" in refused.json()["detail"]
    assert policy.POLICY_PATH.read_text() == 'mode = "self-heal"\nmod = "x"'


def test_the_halt_is_persisted_and_logged_with_who_set_it(client):
    who = {"X-Operator": "able@example.com (admin)"}
    assert client.get("/halt").json() == {"halted": False}
    on = client.post("/halt", headers=who).json()
    assert on["halted"] and on["by"] == "able@example.com (admin)" and on["at"]
    assert client.post("/halt").json() == on == client.get("/halt").json()  # halting twice changes nothing
    assert client.delete("/halt", headers=who).json() == {"halted": False}
    entries = client.get("/audit").json()["entries"][::-1]
    assert [(e["event"], e["actor"], e["agent_id"], e["target"]) for e in entries] == [
        ("halt", "user:able@example.com", "power-aiops", "agent"),
        ("unhalt", "user:able@example.com", "power-aiops", "agent"),
    ]


def test_the_bots_outbox_polls_stay_out_of_the_access_log():
    """Every 2 s they would bury the API's own lines in `docker logs api`, which the agent reads."""
    import logging

    def line(path):
        args = ("127.0.0.1:5", "GET", path, "1.1", 200)
        return logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d', args, None)

    access = logging.getLogger("uvicorn.access")
    assert not access.filter(line("/outbox")) and not access.filter(line("/outbox/7/delivered"))
    assert access.filter(line("/status"))
