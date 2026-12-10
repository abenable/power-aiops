"""Tests for the shared agent memory module."""

import asyncio
from datetime import UTC, datetime, timedelta

from langchain_core.messages import AIMessage, HumanMessage

import agent.watchlist.repository as repo
from agent import agent as agent_mod
from agent import memory, outbox, policy, runtime, traces
from agent.runtime import supervisor
from agent.tools import memory as memory_files
from agent.tools import schedule
from agent.workflows import investigate
from tests.conftest import FlatLLM, QueueLLM, RecordingLLM, use_fake_llm


def test_thread_config_defaults_to_a_fresh_thread():
    a = memory.thread_config()["configurable"]["thread_id"]
    b = memory.thread_config()["configurable"]["thread_id"]
    assert a != b
    assert memory.thread_config("chan-9") == {"configurable": {
        "thread_id": "chan-9", "actor": "local", "surface": "api", "agent_id": "power-aiops",
        "agent_env": memory.settings.agent_env,  # AGENT_ENV, `production` unless set
    }}
    dm = memory.thread_config("9", actor="user:discord:42", surface="discord-dm")["configurable"]
    assert (dm["actor"], dm["surface"]) == ("user:discord:42", "discord-dm")


def test_memory_persists_across_connections(monkeypatch, tmp_database):
    """A thread must outlive the checkpointer connection that wrote it."""
    monkeypatch.setattr(memory, "_CHECKPOINTER", None)
    seen: list[str] = []

    async def scenario():
        try:
            use_fake_llm(monkeypatch, FlatLLM())
            await investigate.investigate("first question", thread_id="durable-thread")
            await memory.close_memory()

            use_fake_llm(monkeypatch, RecordingLLM(seen, flat=True))
            await investigate.investigate("second question", thread_id="durable-thread")
        finally:
            await memory.close_memory()

    asyncio.run(scenario())

    assert "first question" in seen
    assert "second question" in seen


def test_concurrent_first_use_opens_one_connection(monkeypatch, tmp_path):
    """Regression: two requests on a cold API each opened a saver; the loser's got closed mid-use."""
    monkeypatch.setattr(memory, "MEMORY_DB_PATH", tmp_path / "memory.db")
    monkeypatch.setattr(memory, "_CHECKPOINTER", None)

    async def scenario():
        try:
            a, b = await asyncio.gather(memory.checkpointer(), memory.checkpointer())
            assert a is b
            assert [item async for item in a.alist(None)] == []
        finally:
            await memory.close_memory()

    asyncio.run(scenario())


# --- The memory files: read_memory and write_memory, and the weekly dream. ---


def _model(monkeypatch, llm):
    monkeypatch.setattr(agent_mod, "_AGENT", None)  # the cached graph holds the previous model
    use_fake_llm(monkeypatch, llm)


def _tool(name, config=None, call_id="m-1", **args):
    """One call of a memory tool, as the agent makes it; returns the tool's text."""
    tool = {"read_memory": memory_files.read_memory, "write_memory": memory_files.write_memory}[name]
    call = {"name": name, "args": args, "id": call_id, "type": "tool_call"}
    return asyncio.run(tool.ainvoke(call, config=config or {"configurable": {"thread_id": "t-1"}})).content


def test_agent_notes_outlast_the_thread_and_every_write_is_audited():
    agent_md = memory_files.MEMORY_DIR / "agent.md"
    assert _tool("read_memory") == "The agent memory is empty." and agent_md.read_text() == ""  # created on first use
    _tool("write_memory", key="loki disk", text="Loki fills /var on pi1 weekly.")
    agent_md.write_text(agent_md.read_text() + "\n## by hand\nA person's correction.\n")  # a person edits the file
    _tool("write_memory", call_id="m-2", key="loki disk", text="Loki's retention is 7 days now.")
    other = {"configurable": {"thread_id": "incident:loki"}}
    assert _tool("read_memory", other, key="loki disk") == "Loki's retention is 7 days now."
    assert "## by hand\nA person's correction." in _tool("read_memory", other)
    assert _tool("write_memory", call_id="m-3", key="loki disk") == "Removed `loki disk` from agent memory."
    assert agent_md.read_text() == "## by hand\nA person's correction.\n"
    assert _tool("write_memory", key="never written") == "There is no note `never written` to remove."
    assert _tool("write_memory", key="a", text="x\n## b\ny").startswith("`text` must not have a `## ` heading")

    rows = [(r["thread_id"], r["event"], r["action"], r["target"], r["detail"]) for r in policy.audit_log()]
    assert rows == [
        ("t-1", "memory", "write_memory", "memory/agent.md", "loki disk: Loki fills /var on pi1 weekly."),
        ("t-1", "memory", "write_memory", "memory/agent.md",
         "loki disk: Loki's retention is 7 days now.\nwas: Loki fills /var on pi1 weekly."),
        ("t-1", "memory", "write_memory", "memory/agent.md", "removed loki disk\nwas: Loki's retention is 7 days now."),
    ]
    # The longest note and the one it replaces both fit in the audit row, so an admin can put the old one back.
    long = memory_files.MAX_NOTE * "o"
    _tool("write_memory", call_id="m-4", key="k" * 80, text=long)
    _tool("write_memory", call_id="m-5", key="k" * 80, text=long.upper())
    assert policy.audit_log()[-1]["detail"].endswith(f"was: {long}")


def test_org_memory_is_read_only_and_user_memory_is_the_run_actors_own():
    org = memory_files.MEMORY_DIR / "org.md"
    org.parent.mkdir(parents=True)
    org.write_text("## change window\nNo restarts during exams.\n")
    assert _tool("write_memory", scope="org", key="change window", text="Any time.").startswith("Refused: the org memory")
    assert org.read_text() == "## change window\nNo restarts during exams.\n" and policy.audit_log() == []
    assert _tool("read_memory", scope="org", key="change window") == "No restarts during exams."

    assert _tool("read_memory", scope="team").startswith("`scope` must be one of")
    nobody = "This run has no person on it, so there is no user memory to use."
    assert _tool("write_memory", scope="user", key="k", text="x") == nobody
    service = {"configurable": {"thread_id": "goal:lab", "actor": "service:power-aiops"}}
    assert _tool("read_memory", service, scope="user") == nobody
    # A caller that named no one is not a person either.
    unnamed = {"configurable": {"thread_id": "api-1", "actor": "anonymous"}}
    assert _tool("write_memory", unnamed, scope="user", key="k", text="x") == nobody

    alice = {"configurable": {"thread_id": "web-1", "actor": "user:alice@lab"}}
    bob = {"configurable": {"thread_id": "web-1", "actor": "user:bob/../agent"}}
    bob_ = {"configurable": {"thread_id": "web-1", "actor": "user:bob_.._agent"}}
    _tool("write_memory", alice, scope="user", key="style", text="Wants short answers.")
    assert _tool("read_memory", alice, scope="user", key="style") == "Wants short answers."
    assert _tool("read_memory", bob, scope="user") == "The user memory is empty."
    assert _tool("read_memory", bob_, scope="user") == "The user memory is empty."
    # Two actors never share a file, even when they differ only in characters a file name cannot hold.
    assert sorted(p.name for p in (memory_files.MEMORY_DIR / "users").iterdir()) == [
        "user:alice@lab.md", "user:bob%2F..%2Fagent.md", "user:bob_.._agent.md"]
    (row,) = policy.audit_log()
    assert (row["actor"], row["target"]) == ("user:alice@lab", "memory/users/user:alice@lab.md")


def test_a_shared_discord_channel_has_no_user_memory():
    """A person's notes may come from their DMs, and a channel's reply is posted for everyone in it."""
    dm = {"configurable": {"thread_id": "9", "actor": "user:discord:42", "surface": "discord-dm"}}
    _tool("write_memory", dm, scope="user", key="pager", text="Number is private.")
    channel = {"configurable": {"thread_id": "7", "actor": "user:discord:42", "surface": "discord-channel"}}
    refused = "User memory is not used in a shared Discord channel; ask in a DM or the web chat."
    assert _tool("read_memory", channel, scope="user") == refused
    assert _tool("write_memory", channel, call_id="m-2", scope="user", key="k", text="x") == refused
    assert _tool("read_memory", channel, key="pager") == "No note `pager` in agent memory."  # the agent's own file still works
    assert _tool("read_memory", dm, scope="user", key="pager") == "Number is private."


def test_a_note_is_read_by_a_later_run_through_the_tool_not_the_prompt(monkeypatch):
    """Nothing from memory is put in the system prompt: a later run on another thread reads it only by calling read_memory."""
    write = {"name": "write_memory", "args": {"scope": "agent", "key": "pi2", "text": "pi2 reboots after a power cut."},
             "id": "w-1", "type": "tool_call"}
    _model(monkeypatch, QueueLLM([AIMessage(content="", tool_calls=[write]), AIMessage(content="Noted.")]))
    assert asyncio.run(investigate.investigate("remember that pi2 reboots after a cut", "4242")) == "Noted."
    (row,) = policy.audit_log()
    assert (row["thread_id"], row["call_id"]) == ("4242", "w-1")

    seen: list[str] = []
    read = {"name": "read_memory", "args": {"key": "pi2"}, "id": "r-1", "type": "tool_call"}

    class Reader(QueueLLM):
        async def ainvoke(self, messages, **kw):
            seen.append("\n".join(str(m.content) for m in messages))
            return await super().ainvoke(messages, **kw)

    _model(monkeypatch, Reader([AIMessage(content="", tool_calls=[read]), AIMessage(content="It reboots.")]))
    asyncio.run(investigate.investigate("why did pi2 go down?", "web-7"))
    assert "pi2 reboots after a power cut." not in seen[0]
    assert "pi2 reboots after a power cut." in seen[1]


def test_the_weekly_dream_gets_the_audit_the_transitions_and_what_people_wrote(monkeypatch):
    for name, value in (("discord_reports_channel_id", 10), ("discord_incident_channel_id", 20),
                        ("discord_status_channel_id", None)):
        monkeypatch.setattr(runtime.settings, name, value)
    now = datetime.now(UTC)
    runtime.seed(now)
    (row,) = [r for r in schedule.due(now + timedelta(days=8)) if r["kind"] == "dream"]
    assert row["thread_id"] == "dream" and row["next_at"] == schedule._at(now + timedelta(days=7))
    schedule.set_next(row["id"], now)  # a week on
    # A person's own note, here from a DM: the dream would copy it into agent.md, which a shared channel reads.
    dm = {"configurable": {"thread_id": "9", "actor": "user:discord:42", "surface": "discord-dm"}}
    _tool("write_memory", dm, scope="user", key="pager", text="My pager is private.")

    async def scenario():
        _model(monkeypatch, FlatLLM("Loki ran out of disk."))
        repo.record_event("loki", "container", "down")  # the transition that opens the incident run
        await supervisor.submit({"messages": [HumanMessage(content="This alert was just posted: loki down")]},
                                runtime._config("incident:loki", "incident"))
        await investigate.investigate("No: someone stopped loki by hand.", "incident:loki")  # a person's correction
        await investigate.investigate("Unrelated chat in a channel.", "4242")
        repo.record_event("loki", "container", "up")
        traces.incident_outcome("loki", "recovered: the container `loki` is up again", recovered=True)
        policy.record("incident:loki", {"id": "c-1", "name": "restart_container", "args": {"container": "loki"}},
                      "refused", "observe", "observe mode")
        outbox_before = outbox.pending()

        seen: list[str] = []

        class Dreamer(RecordingLLM):  # a transition lands while the dream runs, which takes over a second
            async def ainvoke(self, messages, **kw):
                repo.record_event("grafana", "container", "down")
                await asyncio.sleep(1.1)
                return await super().ainvoke(messages, **kw)

        _model(monkeypatch, Dreamer(seen, reply="Added `loki stops`.", flat=True))
        await runtime.fire_due(now + timedelta(minutes=1))
        await asyncio.gather(*supervisor.runs)
        message = next(s for s in seen if s.startswith("Dream:"))
        assert "refused `restart_container` loki on incident:loki: observe mode" in message
        assert "`loki` (container) down" in message and "grafana" not in message
        assert "on incident:loki: No: someone stopped loki by hand." in message
        assert "on incident:loki: recovered: the container `loki` is up again" in message
        assert "This alert was just posted" not in message and "Unrelated chat" not in message
        assert "pager" not in message
        assert outbox.pending() == outbox_before  # the dream posts nothing
        assert [r["next_at"] for r in schedule.due(now + timedelta(days=8)) if r["kind"] == "dream"] == [
            schedule._at(now + timedelta(days=7, minutes=1))]

        # The next dream starts where this one started, so it has what was written while this one ran.
        again = await runtime.dream_question(now + timedelta(days=7))
        assert "on incident:loki: No: someone stopped loki by hand." not in again
        assert "`grafana` (container) down" in again

    asyncio.run(scenario())
