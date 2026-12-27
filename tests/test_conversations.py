"""Tests for streamed investigations and reading conversations back."""

import asyncio
import json

import pytest
from fastapi.testclient import TestClient
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.tools import tool

from agent import agent as agent_mod
from agent import api, runtime
from agent.workflows import conversations, investigate
from tests.conftest import FlatLLM, QueueLLM, use_fake_llm

CALL = {"name": "docker_status", "args": {"container": "api"}, "id": "call-1", "type": "tool_call"}


@tool
def docker_status(container: str) -> str:
    """Return the state of a Docker container (read-only)."""
    return f"{container}: state=exited"


class StreamingLLM(GenericFakeChatModel):
    def bind_tools(self, tools, **kw):
        return self


def _events(question, thread_id=None, **kw):
    async def collect():
        return [e async for e in investigate.stream_investigation(question, thread_id, **kw)]

    return asyncio.run(collect())


def _tool_then_answer(monkeypatch):
    use_fake_llm(monkeypatch, QueueLLM([
        AIMessage(content="", tool_calls=[CALL]),
        AIMessage(content="`api` **exited**."),
    ]))
    monkeypatch.setitem(agent_mod._TOOLS_BY_NAME, "docker_status", docker_status)


def test_stream_reports_the_tool_call_its_result_and_the_answer(monkeypatch):
    _tool_then_answer(monkeypatch)
    events = _events("is the api up?", "t1")
    assert [name for name, _ in events] == ["tool_call", "tool_result", "token", "done"]
    assert events[0][1] == {"id": "call-1", "name": "docker_status", "args": {"container": "api"}}
    assert events[1][1]["content"] == "api: state=exited"
    assert events[2][1]["text"] == "`api` **exited**."
    assert events[3][1]["thread_id"] == "t1" and events[3][1]["status"] == "done"


def test_streamed_tokens_are_not_repeated_by_the_final_message(monkeypatch):
    monkeypatch.setattr(runtime, "TOKEN_SECONDS", 0)  # a row per token, as streamed
    use_fake_llm(monkeypatch, StreamingLLM(messages=iter([AIMessage(content="all containers running")])))
    events = _events("status?")
    text = "".join(data["text"] for name, data in events if name == "token")
    assert text == "all containers running"
    assert sum(name == "token" for name, _ in events) > 1


def test_streamed_text_is_stored_in_pieces_not_a_row_per_token(monkeypatch):
    use_fake_llm(monkeypatch, StreamingLLM(messages=iter([AIMessage(content="all containers running")])))
    events = _events("status?")
    assert [(name, data["text"]) for name, data in events if name == "token"] == [("token", "all containers running")]


def test_second_turn_does_not_replay_the_first(monkeypatch):
    use_fake_llm(monkeypatch, QueueLLM([AIMessage(content="first"), AIMessage(content="second")]))
    _events("one", "t2")
    events = _events("two", "t2")
    assert [d["text"] for name, d in events if name == "token"] == ["second"]


def test_threads_are_listed_and_replayed(monkeypatch):
    _tool_then_answer(monkeypatch)
    _events("is the api up?", "web-1")

    listed = asyncio.run(conversations.list_threads())
    assert [(t["thread_id"], t["title"], t["turns"]) for t in listed] == [("web-1", "is the api up?", 1)]

    messages = asyncio.run(conversations.read_thread("web-1"))
    assert [m["type"] for m in messages] == ["human", "ai", "tool", "ai"]
    assert messages[1]["tool_calls"][0]["name"] == "docker_status"
    assert messages[2]["tool_call_id"] == "call-1"
    assert all(m["at"] for m in messages)
    assert asyncio.run(conversations.read_thread("missing")) is None


def test_threads_are_filtered_and_paged_with_actor(monkeypatch):
    monkeypatch.setattr(api.settings, "api_key", "")
    use_fake_llm(monkeypatch, FlatLLM("ok"))
    asyncio.run(investigate.investigate("one", "web-a", actor="user:able@example.com", surface="web"))
    asyncio.run(investigate.investigate("two", "web-b", actor="user:peter@example.com", surface="web"))
    asyncio.run(investigate.investigate("three", "harbor", actor="anonymous", surface="api"))
    client = TestClient(api.app)

    page = client.get("/threads", params={"source": "web", "per_page": 1, "page": 1}).json()
    assert page["total"] == 2 and page["pages"] == 2 and len(page["threads"]) == 1
    assert page["threads"][0]["actor"] in {"user:able@example.com", "user:peter@example.com"}
    mine = client.get("/threads", params={"actor": "user:able@example.com", "source": "web"}).json()
    assert [t["thread_id"] for t in mine["threads"]] == ["web-a"]
    assert client.get("/threads/web-a").json()["actor"] == "user:able@example.com"
    assert client.get("/threads", params={"q": "three"}).json()["threads"][0]["thread_id"] == "harbor"


def test_api_streams_server_sent_events_and_serves_transcripts(monkeypatch):
    monkeypatch.setattr(api.settings, "api_key", "")
    _tool_then_answer(monkeypatch)
    client = TestClient(api.app)

    with client.stream("POST", "/investigate/stream", json={"question": "is the api up?", "thread_id": "web-2"}) as r:
        assert r.headers["content-type"].startswith("text/event-stream")
        frames = [f for f in r.read().decode().split("\n\n") if f]
    names = [f.split("\n")[0].removeprefix("event: ") for f in frames]
    assert names == ["tool_call", "tool_result", "token", "done"]
    assert json.loads(frames[-1].split("data: ", 1)[1])["thread_id"] == "web-2"

    assert client.get("/threads").json()["threads"][0]["thread_id"] == "web-2"
    assert len(client.get("/threads/web-2").json()["messages"]) == 4
    assert client.get("/threads/nope").status_code == 404


RESTART = {"name": "restart_container", "args": {"container": "api"}, "id": "call-1", "type": "tool_call"}


def _held_restart(monkeypatch, calls, answer):
    """Recommend mode: the policy holds every action for a person, the web's and Discord's runs alike."""
    from agent import policy

    @tool
    def restart_container(container: str) -> str:
        """Restart a container."""
        calls.append(container)
        return f"Restarted `{container}`."

    policy.POLICY_PATH.write_text('mode = "recommend"\n')
    use_fake_llm(monkeypatch, QueueLLM([AIMessage(content="", tool_calls=[RESTART]), AIMessage(content=answer)]))
    monkeypatch.setitem(agent_mod._TOOLS_BY_NAME, "restart_container", restart_container)


def test_a_held_action_pauses_the_stream_and_runs_once_approved(monkeypatch):
    calls: list[str] = []
    _held_restart(monkeypatch, calls, "Restarted `api`.")

    paused = _events("restart the api", "web-a", actor="user:able@example.com", surface="web")
    assert [name for name, _ in paused] == ["tool_call", "approval_required", "done"]
    assert [c["id"] for c in paused[1][1]["tool_calls"]] == ["call-1"]
    assert paused[1][1]["tool_calls"][0]["policy"]["verdict"] == "ask"
    assert calls == []
    assert asyncio.run(conversations.awaiting_approval("web-a")) == ["call-1"]

    blocked = _events("something else?", "web-a")
    assert blocked[0] == ("error", {"message": "Approve or deny the pending tool calls first."})

    resumed = _events(None, "web-a", decisions={"call-1": True}, by="able@example.com (admin)",
                      actor="user:able@example.com", surface="web")
    assert [name for name, _ in resumed] == ["tool_result", "token", "done"]
    assert calls == ["api"]
    assert asyncio.run(conversations.awaiting_approval("web-a")) == []


def test_a_rejected_action_never_runs_and_the_model_is_told(monkeypatch):
    calls: list[str] = []
    _held_restart(monkeypatch, calls, "I did not restart `api`: the call was denied.")

    _events("restart the api", "web-b")
    resumed = _events(None, "web-b", decisions={"call-1": False})
    result = dict(resumed)["tool_result"]
    assert result["status"] == "error" and result["content"].startswith("User rejected the tool call")
    assert calls == []
    assert "denied" in dict(resumed)["token"]["text"]


def test_resuming_without_a_paused_run_is_refused(monkeypatch):
    use_fake_llm(monkeypatch, QueueLLM([AIMessage(content="ok")]))
    events = _events(None, "web-c", decisions={"x": True})
    assert events[0] == ("error", {"message": "No tool calls are waiting for approval."})


def test_the_client_no_longer_chooses_the_tools_or_asks_before_every_call(monkeypatch):
    """The policy alone decides what waits for a person, and the run's surface decides its tools. An older
    client that still sends `tools` or `approval` is told so, not silently ignored."""
    monkeypatch.setattr(api.settings, "api_key", "")
    client = TestClient(api.app)
    names = {t["name"] for t in client.get("/tools").json()["tools"]}
    assert {"docker_status", "docker_logs", "list_services"} <= names
    for old in ({"tools": ["docker_status"]}, {"approval": True}):
        assert client.post("/investigate/stream", json={"question": "q", **old}).status_code == 422
    assert client.post("/investigate/stream", json={"thread_id": "t"}).status_code == 422


def test_stream_can_ask_the_incident_report_question(monkeypatch):
    monkeypatch.setattr(api.settings, "api_key", "")
    use_fake_llm(monkeypatch, QueueLLM([AIMessage(content="**Summary** healthy.")]))
    client = TestClient(api.app)
    with client.stream("POST", "/investigate/stream", json={"report": "api", "thread_id": "web-r"}) as r:
        r.read()
    question = client.get("/threads/web-r").json()["messages"][0]["content"]
    assert question.startswith("Write a structured incident report for the service `api`.")
    both = client.post("/investigate/stream", json={"report": "api", "question": "q"})
    assert both.status_code == 422


def test_stream_rejects_unknown_fields_rather_than_ignoring_them(monkeypatch):
    monkeypatch.setattr(api.settings, "api_key", "")
    client = TestClient(api.app)
    assert client.post("/investigate/stream", json={"question": "q", "aproval": True}).status_code == 422


def test_discord_dms_are_listed_and_read_only_for_an_admin(monkeypatch):
    """There is no link from a Discord id to a web user, so a DM is for a web admin (the web server sets
    `include_dm` for one). A Discord thread no run has recorded as a shared channel is treated as a DM."""
    monkeypatch.setattr(api.settings, "api_key", "")
    use_fake_llm(monkeypatch, FlatLLM("ok"))
    for thread_id, surface in (("111", "discord-dm"), ("222", "discord-channel"), ("333", "api"), ("web-9", "web")):
        asyncio.run(investigate.investigate("hi", thread_id, actor="user:discord:42", surface=surface))
    client = TestClient(api.app)

    def listed(query=""):
        return sorted(t["thread_id"] for t in client.get(f"/threads{query}").json()["threads"])

    assert listed() == ["222", "web-9"]
    assert listed("?include_dm=true") == ["111", "222", "333", "web-9"]
    for thread_id, status in (("111", 404), ("333", 404), ("222", 200), ("web-9", 200)):
        assert client.get(f"/threads/{thread_id}").status_code == status, thread_id
    assert client.get("/threads/111?include_dm=true").json()["messages"][0]["content"] == "hi"
    # Its stored stream events too, which replay the run's tool calls and tokens.
    assert client.get("/threads/111/stream?after=0").status_code == 404
    assert client.get("/threads/111/stream?after=0&include_dm=true").status_code == 200


def test_the_audit_rows_of_discord_dm_runs_are_for_an_admin_only(monkeypatch):
    """The same rule as the transcripts: a DM run's actions and the notes it wrote to memory hold what was said there."""
    from agent import policy

    monkeypatch.setattr(api.settings, "api_key", "")
    use_fake_llm(monkeypatch, FlatLLM("ok"))
    for thread_id, surface in (("111", "discord-dm"), ("bg:111:1", "discord-dm"), ("222", "discord-channel"), ("web-9", "web")):
        asyncio.run(investigate.investigate("hi", thread_id, actor="user:discord:42", surface=surface))
        policy.record(thread_id, {"id": f"c-{thread_id}", "name": "write_memory", "args": {"scope": "user"}}, "memory",
                      detail="pager: a private number")
    client = TestClient(api.app)

    def threads(query=""):
        return [e["thread_id"] for e in client.get(f"/audit{query}").json()["entries"]]

    assert threads() == ["web-9", "222"]
    assert threads("?include_dm=true") == ["web-9", "222", "bg:111:1", "111"]
    assert threads("?thread_id=111") == []
    assert threads("?thread_id=111&include_dm=true") == ["111"]


def test_a_thread_whose_id_has_a_slash_is_served_followed_and_stopped(monkeypatch):
    """An incident on a node's container is `incident:<node>/<name>`, and the server decodes `%2F` before routing."""
    monkeypatch.setattr(api.settings, "api_key", "")
    use_fake_llm(monkeypatch, FlatLLM("nginx is back."))
    asyncio.run(investigate.investigate("is nginx up?", "incident:pi1/nginx"))
    client = TestClient(api.app)
    path = "/threads/incident:pi1%2Fnginx"

    shown = client.get(path).json()
    assert shown["thread_id"] == "incident:pi1/nginx" and shown["messages"][-1]["content"] == "nginx is back."
    with client.stream("GET", f"{path}/stream?after=0") as r:
        assert r.status_code == 200 and "nginx is back." in r.read().decode()
    assert client.delete(f"{path}/run").json() == {"thread_id": "incident:pi1/nginx", "stopped": 0}

    # A container named `stream`: its id ends like the stream route, and only the encoded slash tells them apart.
    asyncio.run(investigate.investigate("is it up?", "incident:pi1/stream"))
    assert client.get("/threads/incident:pi1%2Fstream").json()["thread_id"] == "incident:pi1/stream"
    with client.stream("GET", "/threads/incident:pi1%2Fstream/stream?after=0") as r:
        assert r.status_code == 200 and "nginx is back." in r.read().decode()


@pytest.mark.parametrize(
    ("thread", "kind", "actor", "surface", "channel"),
    [
        ("incident:loki", "incident", "service:power-aiops", "schedule", 20),
        ("111222333444555666", None, "user:discord:42", "discord-dm", 111222333444555666),
    ],
)
def test_the_web_decides_on_an_action_held_on_a_thread_it_opens_read_only(monkeypatch, thread, kind, actor, surface, channel):
    """An incident or a Discord DM holds its action for the web. The decision resumes the run as the run it
    paused (its kind, actor and surface), so the reply goes where that run's would; the audit names who decided.
    A DM stays for an admin: without `include_dm` it does not exist."""
    from agent import outbox, policy

    monkeypatch.setattr(api.settings, "api_key", "")
    monkeypatch.setattr(runtime.settings, "discord_incident_channel_id", 20)
    calls: list[str] = []
    _held_restart(monkeypatch, calls, "Restarted `api`.")

    async def paused():
        await runtime.supervisor.submit({"messages": [HumanMessage(content="restart the api")]},
                                        runtime._config(thread, kind, actor, surface))

    asyncio.run(paused())
    client = TestClient(api.app, headers={"X-Operator": "op@example.com (operator)"})
    decide = {"thread_id": thread, "decisions": {"call-1": True}, "actor": "user:op@example.com", "surface": "web"}
    query = "?include_dm=true" if surface == "discord-dm" else ""
    if query:
        assert client.post("/investigate/stream", json=decide).status_code == 404
        assert calls == []
    with client.stream("POST", f"/investigate/stream{query}", json=decide) as r:
        names = [f.split("\n")[0].removeprefix("event: ") for f in r.read().decode().split("\n\n") if f]

    assert names == ["tool_result", "token", "done"] and calls == ["api"]
    # The incident's restart was the agent's own idea, so it was diagnosed three times first (no model here: no agreement).
    diagnosed = [("split", actor)] if kind == "incident" else []
    assert [(r["event"], r["actor"]) for r in policy.audit_log(thread)] == [
        *diagnosed, ("asked", actor), ("approved", "user:op@example.com"), ("started", actor), ("done", actor)]
    with runtime._db() as db:
        assert db.execute("SELECT kind, actor, surface FROM runs WHERE thread_id = ? ORDER BY at, rowid",
                          (thread,)).fetchall() == [(kind, actor, surface), (kind or "chat", actor, surface)]
    assert (outbox.pending()[-1]["channel_id"], outbox.pending()[-1]["body"]) == (channel, "Restarted `api`.")
