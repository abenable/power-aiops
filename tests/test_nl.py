"""Tests for the natural-language (DM/@mention) workflow."""

import asyncio
import contextlib

import httpx2 as httpx
from langchain_core.messages import AIMessage

from agent import api, outbox, policy
from agent.runtime import supervisor
from agent.workflows import conversations, nl
from tests.conftest import QueueLLM, SlowLLM, use_fake_llm


class _FakeChannel:
    id = 999

    def __init__(self):
        self.sent = []

    @contextlib.asynccontextmanager
    async def typing(self):
        yield

    async def send(self, msg):
        self.sent.append(msg)


class _FakeUser:
    bot = False
    id = 42


class _FakeMessage:
    def __init__(self, content, guild=None, mentions=None):
        self.content = content
        self.guild = guild
        self.author = _FakeUser()
        self.mentions = mentions or []
        self.channel = _FakeChannel()
        self.reference = None  # not a reply
        self.replies = []
        self.reactions = []

    async def reply(self, msg):
        self.replies.append(msg)

    async def add_reaction(self, emoji):
        self.reactions.append(emoji)


class _FakeBot:
    def __init__(self):
        self.user = object()


def _submitted(monkeypatch):
    seen = []

    async def fake_submit(question, thread_id, **who):
        seen.append((question, thread_id, who))

    monkeypatch.setattr(nl, "submit", fake_submit)
    return seen


def test_a_dm_is_queued_through_the_api_and_marked_seen(monkeypatch):
    seen = _submitted(monkeypatch)
    message = _FakeMessage("why is loki down?")

    asyncio.run(nl.handle_message(_FakeBot(), message))

    assert seen == [("why is loki down?", "999", {"reply_to": [999], "actor": "user:discord:42", "surface": "discord-dm"})]
    assert message.replies == [] and message.reactions == ["\N{EYES}"]  # the answer comes on the outbox


def test_mention_strips_the_mention_text(monkeypatch):
    seen = _submitted(monkeypatch)
    bot = _FakeBot()
    message = _FakeMessage("<@123> check prometheus", guild=object(), mentions=[bot.user])

    asyncio.run(nl.handle_message(bot, message))

    # A shared channel: the run gets no action and no network tool.
    assert seen == [("check prometheus", "999", {"reply_to": [999], "actor": "user:discord:42", "surface": "discord-channel"})]


def test_empty_question_prompts_instead_of_calling_investigate(monkeypatch):
    seen = _submitted(monkeypatch)
    bot = _FakeBot()
    message = _FakeMessage("<@123>", guild=object(), mentions=[bot.user])

    asyncio.run(nl.handle_message(bot, message))

    assert "What should I look into" in message.replies[0] and seen == []


def test_guild_message_without_mention_is_ignored(monkeypatch):
    seen = _submitted(monkeypatch)
    message = _FakeMessage("just chatting", guild=object())

    asyncio.run(nl.handle_message(_FakeBot(), message))

    assert message.replies == [] and seen == []


def test_failure_replies_with_an_error_instead_of_going_silent(monkeypatch):
    async def boom(*_a, **_kw):
        raise RuntimeError("api unreachable")

    monkeypatch.setattr(nl, "submit", boom)
    message = _FakeMessage("why is loki down?")

    asyncio.run(nl.handle_message(_FakeBot(), message))

    assert message.replies, "a failure must still produce a reply, not silence"
    assert "api unreachable" in message.replies[0]


def _through_the_api(monkeypatch):
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.ASGITransport(app=api.app), **kw))
    monkeypatch.setattr(api.settings, "api_key", "k")  # the bot must send it


def test_a_dm_is_answered_by_the_agent_in_the_api_on_the_channels_thread(monkeypatch):
    """The bot builds no agent and does not wait: POST /investigate queues the run, and its reply
    goes on the outbox for the channel, as plain text."""
    _through_the_api(monkeypatch)
    use_fake_llm(monkeypatch, QueueLLM([AIMessage(content="`loki` is down.")]))
    message = _FakeMessage("why is loki down?")

    async def scenario():
        await nl.handle_message(_FakeBot(), message)
        await asyncio.gather(*supervisor.runs)

    asyncio.run(scenario())

    assert message.replies == []
    assert [(r["channel_id"], r["title"], r["body"]) for r in outbox.pending()] == [(999, "", "`loki` is down.")]
    assert [t["thread_id"] for t in asyncio.run(conversations.list_threads(include_dm=True))] == ["999"]
    assert asyncio.run(conversations.list_threads()) == []  # a DM is for a web admin only


def test_a_dm_while_halted_is_told_why(monkeypatch):
    _through_the_api(monkeypatch)
    policy.set_halt(True)
    message = _FakeMessage("why is loki down?")

    asyncio.run(nl.handle_message(_FakeBot(), message))

    assert message.replies == [f"Something went wrong answering that: {policy.HALTED}"]


def test_a_halt_that_stops_a_dms_runs_says_so_once_in_the_channel(monkeypatch):
    """The person has only the eyes reaction: without a line from the halt, they would wait for an answer that never comes."""
    _through_the_api(monkeypatch)
    use_fake_llm(monkeypatch, SlowLLM())

    async def scenario():
        await nl.handle_message(_FakeBot(), _FakeMessage("why is loki down?"))
        await nl.handle_message(_FakeBot(), _FakeMessage("and grafana?"))  # waits behind the first
        await asyncio.sleep(0.2)
        await supervisor.halt(by="able@example.com (admin)")

    asyncio.run(scenario())
    assert [(r["channel_id"], r["title"], r["body"]) for r in outbox.pending()] == [(999, "", policy.HALTED)]
