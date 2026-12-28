"""Tests for Discord alerting helpers."""

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import httpx2 as httpx
import pytest

from agent import api
from agent.alerting.discord import post_report, send_alert


@pytest.fixture(autouse=True)
def _bot_calls_the_api(monkeypatch):
    """The bot reads and marks the outbox through the API, as it has no database of its own."""
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.ASGITransport(app=api.app), **kw))
    monkeypatch.setattr(api.settings, "api_key", "")


SOON = datetime.now(UTC) + timedelta(hours=1)


def _wait_over():
    """As if the wait before a failed post's next try had passed."""
    from agent import outbox

    with outbox._db() as db:
        db.execute("UPDATE outbox SET next_at = NULL")


def test_send_alert_uses_embed():
    channel = AsyncMock()
    bot = MagicMock()
    bot.get_channel.return_value = channel

    assert asyncio.run(send_alert(123, "the message", bot, severity="critical", title="Down"))

    bot.get_channel.assert_called_once_with(123)
    channel.send.assert_awaited_once()
    embed = channel.send.call_args.kwargs["embed"]
    assert embed.title == "Down"
    assert embed.description == "the message"
    assert embed.color.value == 0xE74C3C


def test_send_alert_falls_back_to_fetch_channel():
    """get_channel() returns None before the cache fills; fetch via API instead."""
    channel = AsyncMock()
    bot = MagicMock()
    bot.get_channel.return_value = None
    bot.fetch_channel = AsyncMock(return_value=channel)

    asyncio.run(send_alert(123, "msg", bot))

    bot.fetch_channel.assert_awaited_once_with(123)
    channel.send.assert_awaited_once()


def test_send_alert_never_raises_on_bad_channel():
    """A bad channel id must not raise."""
    import discord

    bot = MagicMock()
    bot.get_channel.return_value = None
    bot.fetch_channel = AsyncMock(
        side_effect=discord.HTTPException(MagicMock(), "unknown channel")
    )

    assert not asyncio.run(send_alert(999, "msg", bot))  # must not raise


def test_send_alert_swallows_send_failure():
    import discord

    channel = AsyncMock()
    channel.send.side_effect = discord.HTTPException(MagicMock(status=500), "a bad gateway")
    bot = MagicMock()
    bot.get_channel.return_value = channel

    assert not asyncio.run(send_alert(123, "msg", bot))  # must not raise


def test_post_report_forum_channel_opens_one_thread_with_all_chunks():
    import discord

    thread = AsyncMock()
    thread.id = 999888777
    opened = MagicMock(thread=thread)
    channel = MagicMock(spec=discord.ForumChannel)
    channel.create_thread = AsyncMock(return_value=opened)
    bot = MagicMock()
    bot.get_channel.return_value = channel

    asyncio.run(post_report(123, "Weekly report", ["chunk one", "chunk two"], bot))

    channel.create_thread.assert_awaited_once()
    kwargs = channel.create_thread.call_args.kwargs
    assert kwargs["name"] == "Weekly report"
    assert kwargs["embed"].description == "chunk one"
    thread.send.assert_awaited_once()
    assert thread.send.call_args.kwargs["embed"].description == "chunk two"


def test_post_report_text_channel_sends_one_embed_per_chunk():
    channel = AsyncMock()
    bot = MagicMock()
    bot.get_channel.return_value = channel

    asyncio.run(post_report(123, "Daily report", ["chunk one", "chunk two"], bot))

    assert channel.send.await_count == 2
    titles = [call.kwargs["embed"].title for call in channel.send.await_args_list]
    assert titles == ["Daily report", "Daily report (cont.)"]


def test_post_report_never_raises_on_send_failure():
    import discord

    channel = AsyncMock()
    channel.send.side_effect = discord.HTTPException(MagicMock(status=500), "a bad gateway")
    bot = MagicMock()
    bot.get_channel.return_value = channel

    asyncio.run(post_report(123, "Daily report", ["chunk"], bot))  # must not raise


def test_the_outbox_is_posted_once_and_a_failed_post_waits_for_the_next_round():
    """The API writes alerts and reports to the outbox; the bot posts them and marks them delivered."""
    import discord

    from agent import outbox
    from agent.alerting.discord import post_outbox

    outbox.put(1, "Container `loki` is now exited", title="Container down", severity="critical")
    outbox.put(2, "x" * 5000, title="Daily report")
    channel = AsyncMock()
    channel.send.side_effect = [discord.HTTPException(MagicMock(status=502), "gateway down"), None, None, None]
    bot = MagicMock()
    bot.get_channel.return_value = channel

    asyncio.run(post_outbox(bot))  # the alert fails, the report (two chunks) goes
    assert outbox.pending() == []  # not at once again
    assert [r["title"] for r in outbox.pending(SOON)] == ["Container down"]
    _wait_over()
    asyncio.run(post_outbox(bot))
    assert outbox.pending(SOON) == []
    assert channel.send.await_count == 4
    assert channel.send.call_args.kwargs["embed"].title == "Container down"


def test_an_outbox_row_for_a_missing_channel_is_dropped_and_an_unreachable_one_kept():
    import discord

    from agent import outbox
    from agent.alerting.discord import post_outbox

    outbox.put(1, "gone", title="Status")
    outbox.put(2, "later", title="Daily report")
    bot = MagicMock()
    bot.get_channel.return_value = None
    bot.fetch_channel = AsyncMock(side_effect=[discord.NotFound(MagicMock(), "unknown channel"),
                                               discord.HTTPException(MagicMock(), "gateway down")])
    asyncio.run(post_outbox(bot))
    assert [r["title"] for r in outbox.pending(SOON)] == ["Daily report"]


def test_an_outbox_row_the_channel_refuses_at_the_send_is_dropped():
    """A DM someone closed, or a channel the bot can see but not post in: a retry every 2 s would only fill the log."""
    import discord

    from agent import outbox
    from agent.alerting.discord import post_outbox

    outbox.put(1, "Loki is back.", title="Scheduled follow-up")
    outbox.put(2, "Container `loki` is now exited", title="Container down", severity="critical")
    channel = AsyncMock()
    channel.send.side_effect = discord.Forbidden(MagicMock(status=403), "Cannot send messages to this user")
    bot = MagicMock()
    bot.get_channel.return_value = channel
    asyncio.run(post_outbox(bot))
    assert outbox.pending() == []


def test_an_answer_without_a_title_is_posted_as_plain_text_in_pieces():
    """A person's question from Discord: the reply reads like a reply, not a report embed."""
    from agent import outbox
    from agent.alerting.discord import post_outbox

    outbox.put(7, "line\n" * 600)
    channel = AsyncMock()
    bot = MagicMock()
    bot.get_channel.return_value = channel
    asyncio.run(post_outbox(bot))
    sent = [c.kwargs["content"] for c in channel.send.await_args_list]
    assert len(sent) == 2 and all(len(m) <= 1900 for m in sent) and "embed" not in channel.send.call_args.kwargs
    assert outbox.pending() == []


def test_a_failed_delivered_mark_does_not_post_the_row_twice(monkeypatch):
    """The post went out but the API went down before it heard so: the next round marks the row, it does not post it again."""
    from agent import outbox
    from agent.alerting import discord as alerting

    monkeypatch.setattr(alerting, "_untold", {})
    outbox.put(1, "Container `loki` is now exited", title="Container down", severity="critical")
    channel = AsyncMock()
    bot = MagicMock()
    bot.get_channel.return_value = channel
    real = alerting.api_request
    down = [True]

    async def api_request(method, path, **kw):
        if method == "POST" and down[0]:
            raise httpx.ConnectError("api restarting")
        return await real(method, path, **kw)

    monkeypatch.setattr(alerting, "api_request", api_request)
    with pytest.raises(httpx.ConnectError):
        asyncio.run(alerting.post_outbox(bot))
    with pytest.raises(httpx.ConnectError):  # still down: the mark fails again, before anything is fetched
        asyncio.run(alerting.post_outbox(bot))
    down[0] = False
    asyncio.run(alerting.post_outbox(bot))
    assert channel.send.await_count == 1 and outbox.pending() == [] and alerting._untold == {}


def test_a_row_posted_late_says_when_it_was_written():
    """Discord shows the post time: an alert from before the bot came back must not read as new."""
    from agent import outbox
    from agent.alerting.discord import post_outbox

    outbox.put(1, "Container `loki` is now exited", title="Container down", severity="critical")
    outbox.put(7, "`loki` is back.")
    with outbox._db() as db:
        db.execute("UPDATE outbox SET at = datetime('now', '-2 hours') WHERE channel_id = 1")
        (at,) = db.execute("SELECT at FROM outbox WHERE channel_id = 1").fetchone()
    written = int(datetime.fromisoformat(at).replace(tzinfo=UTC).timestamp())
    channel = AsyncMock()
    bot = MagicMock()
    bot.get_channel.return_value = channel
    asyncio.run(post_outbox(bot))
    alert, answer = channel.send.await_args_list
    assert alert.kwargs["embed"].description == f"*From <t:{written}:f>, posted late.*\nContainer `loki` is now exited"
    assert answer.kwargs["content"] == "`loki` is back."  # posted at once: no note


def test_a_report_cut_off_in_the_middle_goes_on_from_the_part_it_had_reached():
    """Before: the whole report was posted again every 2 s, its first part too, until all of it went through."""
    import discord

    from agent import outbox
    from agent.alerting.discord import post_outbox

    outbox.put(2, "a" * 3900 + "b" * 3900 + "c" * 10, title="Daily report", thread_id="digest:daily")
    channel = AsyncMock()
    channel.send.side_effect = [MagicMock(id=501), discord.HTTPException(MagicMock(status=503), "down"), MagicMock(id=502), MagicMock(id=503)]
    bot = MagicMock()
    bot.get_channel.return_value = channel
    asyncio.run(post_outbox(bot))
    _wait_over()
    with outbox._db() as db:  # a late post says so on its first part only, which is out already
        db.execute("UPDATE outbox SET at = datetime('now', '-2 hours')")
    asyncio.run(post_outbox(bot))
    assert [c.kwargs["embed"].description[0] for c in channel.send.await_args_list] == ["a", "b", "b", "c"]
    assert outbox.pending(SOON) == []
    # A reply to any of its messages is a reply to this report.
    assert all(outbox.about(i)["thread_id"] == "digest:daily" for i in (501, 502, 503)) and outbox.about(7) is None


def test_a_forum_report_cut_off_in_the_middle_goes_on_in_the_post_it_opened():
    import discord

    from agent import outbox
    from agent.alerting.discord import post_outbox

    outbox.put(2, "a" * 3900 + "b", title="Weekly report")
    thread = AsyncMock()
    thread.id = 999
    thread.send.side_effect = [discord.HTTPException(MagicMock(status=503), "down"), MagicMock(id=1000)]
    forum = MagicMock(spec=discord.ForumChannel)
    forum.create_thread = AsyncMock(return_value=MagicMock(thread=thread))
    bot = MagicMock()
    bot.get_channel.side_effect = {2: forum, 999: thread}.get
    asyncio.run(post_outbox(bot))
    _wait_over()
    asyncio.run(post_outbox(bot))
    assert forum.create_thread.await_count == 1 and thread.send.await_count == 2 and outbox.pending(SOON) == []


def test_a_post_discord_rejects_is_dropped_and_a_rate_limit_is_not():
    import discord

    from agent import outbox
    from agent.alerting.discord import post_outbox

    outbox.put(1, "rejected", title="Status")
    outbox.put(1, "later", title="Daily report")
    channel = AsyncMock()
    channel.send.side_effect = [discord.HTTPException(MagicMock(status=400), "bad embed"),
                                discord.HTTPException(MagicMock(status=429), "slow down")]
    bot = MagicMock()
    bot.get_channel.return_value = channel
    asyncio.run(post_outbox(bot))
    assert [r["body"] for r in outbox.pending(SOON)] == ["later"]


def test_an_alert_nobody_could_post_for_a_day_is_logged_when_it_is_dropped(caplog):
    from agent import outbox

    outbox.put(1, "Container `loki` is now exited", title="Container down", severity="critical")
    with outbox._db() as db:
        db.execute("UPDATE outbox SET at = datetime('now', '-2 days')")
    outbox.put(1, "next", title="Status")
    assert [r["title"] for r in outbox.pending()] == ["Status"]
    assert "(Container down)" in caplog.text and "not posted for a day" in caplog.text
