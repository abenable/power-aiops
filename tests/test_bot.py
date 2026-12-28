"""Smoke tests for Discord command wiring."""

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx2 as httpx
import yaml

from agent.bot.utils import split_discord_text


def test_split_discord_text_chunks_at_limit_and_prefers_newlines():
    short = "hello"
    assert split_discord_text(short) == ["hello"]

    long = "a" * 2000
    chunks = split_discord_text(long, max_len=10)
    assert all(len(c) <= 10 for c in chunks)
    assert "".join(chunks) == long

    with_newlines = "\n".join(["line"] * 500)
    chunks = split_discord_text(with_newlines, max_len=20)
    assert all(len(c) <= 20 for c in chunks)
    assert "\n".join(chunks) == with_newlines


def _slash_commands() -> dict:
    """The slash commands setup_slash_commands registers, by name."""
    from agent.bot.slash import setup_slash_commands

    class FakeTree:
        def __init__(self):
            self.commands = {}

        def command(self, *, name: str, description: str):
            def decorator(func):
                self.commands[name] = func
                return func

            return decorator

    class FakeBot:
        def __init__(self):
            self.tree = FakeTree()

    bot = FakeBot()
    setup_slash_commands(bot)
    return bot.tree.commands


def test_slash_commands_registered():
    commands = _slash_commands()
    for name in (
        "status", "investigate", "report", "containers",
        "watching", "watch", "unwatch", "watchlist", "help", "mode", "stop",
    ):
        assert name in commands


def test_stop_sets_observe_through_the_api_and_names_who(monkeypatch):
    import httpx2 as httpx

    from agent import api, policy

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.ASGITransport(app=api.app), **kw))
    monkeypatch.setattr(api.settings, "api_key", "k")  # the bot must send it
    policy.POLICY_PATH.write_text('mode = "self-heal"\n[[rule]]\ntarget = "bot"\nmode = "observe"\n')
    user = SimpleNamespace(name="able", id=42, mention="<@42>")
    sent = AsyncMock()
    interaction = SimpleNamespace(user=user, response=SimpleNamespace(defer=AsyncMock()), followup=SimpleNamespace(send=sent))
    stop = _slash_commands()["stop"]

    # The API refuses it (here the bot sends a wrong key): the reply says so, and nothing changes.
    with monkeypatch.context() as m:
        m.setattr("agent.bot.utils.settings", SimpleNamespace(api_key="wrong", api_port=8000))
        asyncio.run(stop(interaction))
    assert "NOT stopped" in sent.call_args.args[0] and "stop bot api" in sent.call_args.args[0]
    assert policy.load_policy().mode == "self-heal"

    asyncio.run(stop(interaction))
    assert sent.call_args.args[0].startswith("🛑 <@42> stopped")
    assert policy.load_policy().mode == "observe" and 'target = "bot"' in policy.POLICY_PATH.read_text()
    entry = policy.audit_log()[0]
    assert (entry["event"], entry["detail"]) == ("mode", "self-heal → observe by discord:able (42)")


def test_discord_log_handler_forwards_info_and_quiets_httpx(monkeypatch):
    import asyncio
    import logging

    from agent.bot import client
    from agent.bot.client import DiscordLogHandler, _setup_logging

    _setup_logging()
    assert logging.getLogger("httpx").level == logging.WARNING
    assert logging.getLogger("httpx2").level == logging.WARNING

    class FakeChannel:
        def __init__(self):
            self.sent = []

        async def send(self, msg):
            self.sent.append(msg)

    class FakeBot:
        def __init__(self, ch):
            self._ch = ch

        def get_channel(self, _id):
            return self._ch

        async def fetch_channel(self, _id):
            return self._ch

    ch = FakeChannel()
    bot = FakeBot(ch)
    monkeypatch.setattr(client, "_BATCH_WINDOW", 0.01)
    handler = DiscordLogHandler(bot, 123)
    handler.setFormatter(logging.Formatter("%(levelname)s %(name)s\n%(message)s"))
    test_logger = logging.getLogger("agent.test")
    test_logger.addHandler(handler)
    test_logger.setLevel(logging.INFO)

    async def run():
        import asyncio as _aio
        task = _aio.create_task(handler.pump())
        test_logger.info("tool call happened")
        await _aio.sleep(0.2)
        task.cancel()
        try:
            await task
        except _aio.CancelledError:
            pass

    asyncio.run(run())
    assert any("Log forwarding active (INFO and above)." in m for m in ch.sent)
    assert any("tool call happened" in m for m in ch.sent)


def test_pack_joins_lines_and_respects_the_limit():
    """Log lines batch into as few blocks as fit, and never exceed the limit."""
    from agent.bot.client import pack

    assert pack([]) == []
    assert pack(["a", "b", "c"], limit=20) == ["a\nb\nc"]

    lines = ["x" * 40 for _ in range(5)]
    blocks = pack(lines, limit=100)
    assert all(len(b) <= 100 for b in blocks)
    assert "\n".join(blocks).replace("\n", "") == "".join(lines)

    # a single over-long line is truncated, not dropped
    assert pack(["y" * 500], limit=100) == ["y" * 100]


def test_the_bot_container_holds_only_the_discord_token_and_the_api_key():
    """No .env, no data/, no Docker socket: the node key, the router, Tailscale, Prometheus, Loki and LLM
    secrets, the memory and the audit log stay with the API."""
    bot = yaml.safe_load((Path(__file__).parents[1] / "docker-compose.yml").read_text())["services"]["bot"]
    assert "env_file" not in bot and "volumes" not in bot
    secrets = {k for k in bot["environment"] if not k.startswith("DISCORD_") or k == "DISCORD_BOT_TOKEN"}
    assert secrets == {"DISCORD_BOT_TOKEN", "API_KEY", "API_PORT"}
    assert bot["environment"]["API_KEY"] == "${BOT_API_KEY:-${API_KEY:-}}"  # its own, limited key when there is one


def test_the_api_container_does_not_hold_the_other_services_secrets():
    """It reads .env, which has them for the bot and the web; the model's tools run in it."""
    api = yaml.safe_load((Path(__file__).parents[1] / "docker-compose.yml").read_text())["services"]["api"]
    assert api["env_file"] == ".env"
    assert api["environment"]["DISCORD_BOT_TOKEN"] == api["environment"]["BETTER_AUTH_SECRET"] == ""


def test_the_bot_asks_the_api_for_what_needs_docker_or_the_database(monkeypatch):
    from agent import api

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.ASGITransport(app=api.app), **kw))
    for name, value in (("api_key", ""), ("docker_name_filter", ""), ("nodes", "")):
        monkeypatch.setattr(api.settings, name, value)
    loki = {"Names": ["/lab-loki"], "State": "exited", "Status": "Exited (1) 5m ago", "Image": "loki"}
    monkeypatch.setattr(api.docker, "list_containers", AsyncMock(return_value=[loki]))
    monkeypatch.setattr(api, "get_monitored_endpoints", lambda: {"prom": "http://p/-/healthy"})
    monkeypatch.setattr(api, "probe", AsyncMock(return_value=False))
    asked = []

    async def investigate(question, thread_id=None, interrupt=False, **who):
        asked.append(who)
        return "loki ran out of disk."

    monkeypatch.setattr(api, "investigate", investigate)
    sent = AsyncMock()
    interaction = SimpleNamespace(
        user=SimpleNamespace(id=42), guild=object(), channel_id=7, expires_at=datetime.now(UTC) + timedelta(minutes=15),
        response=SimpleNamespace(defer=AsyncMock(), send_message=sent), followup=SimpleNamespace(send=sent),
    )
    commands = _slash_commands()

    def said(name, *args) -> str:
        asyncio.run(commands[name](interaction, *args))
        return sent.call_args.args[0]

    assert "`lab-loki` — Exited (1) 5m ago" in said("status") and "(unreachable)" in said("status")
    assert "`lab-loki`" in said("containers")
    assert "Now watching `lab-loki`" in said("watch", "loki")  # resolved by the API
    assert "`lab-loki`" in said("watchlist")
    assert said("unwatch", "lab_loki") == "Stopped watching `lab-loki`."  # the stored name, not the typed one
    assert "not on the watch list" in said("unwatch", "lab-loki")
    assert said("mode").startswith("**Mode:** Observe only")
    assert "loki ran out of disk." in said("investigate", "why is loki down?")
    assert asked == [{"actor": "user:discord:42", "surface": "discord-channel"}]


def test_an_api_outage_is_logged_once_not_every_outbox_round(monkeypatch, caplog):
    """The bot's log goes to a Discord channel, so a deploy's restart must not post a traceback every 2 s."""
    from agent.bot import client

    rounds = iter([httpx.ConnectError("api down")] * 3 + [None, asyncio.CancelledError()])

    async def post_outbox(bot):
        if exc := next(rounds):
            raise exc

    monkeypatch.setattr(client, "post_outbox", post_outbox)
    monkeypatch.setattr(client, "OUTBOX_SECONDS", 0)
    caplog.set_level("INFO", logger=client.logger.name)
    try:
        asyncio.run(client._post_outbox(None))
    except asyncio.CancelledError:
        pass
    assert [r.getMessage() for r in caplog.records] == [
        "could not post the outbox; retrying every 0 s", "the outbox is reachable again"]


def test_an_answer_after_discords_follow_up_window_goes_to_the_channel_through_the_outbox(monkeypatch):
    """Discord refuses a follow-up 15 minutes after the command; a long investigation still gets its answer posted."""
    import discord

    from agent import api, outbox

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.ASGITransport(app=api.app), **kw))
    monkeypatch.setattr(api.settings, "api_key", "")
    monkeypatch.setattr(api, "investigate", AsyncMock(return_value="loki ran out of disk."))
    monkeypatch.setattr(api, "report", AsyncMock(return_value="**Summary** loki ran out of disk."))
    sent = AsyncMock()
    user = SimpleNamespace(id=42, mention="<@42>")
    created = datetime.now(UTC) - timedelta(minutes=16)  # the run took 16 minutes
    interaction = SimpleNamespace(user=user, guild=object(), channel_id=7, expires_at=created + timedelta(minutes=15),
                                  response=SimpleNamespace(defer=AsyncMock()), followup=SimpleNamespace(send=sent))
    commands = _slash_commands()

    asyncio.run(commands["investigate"](interaction, "why is loki down?"))
    assert sent.await_count == 0
    assert [(r["channel_id"], r["title"], r["body"]) for r in outbox.pending()] == [
        (7, "", "<@42> **Question:** why is loki down?\n\nloki ran out of disk.")]

    # Inside the window by the bot's clock, but Discord refuses it: the same, from the piece it refused.
    interaction.expires_at = datetime.now(UTC) + timedelta(minutes=5)
    sent.side_effect = discord.HTTPException(SimpleNamespace(status=401, reason="Unauthorized"), "Invalid Webhook Token")
    asyncio.run(commands["report"](interaction, "loki"))
    assert outbox.pending()[-1]["body"].startswith("<@42> **Incident report")
