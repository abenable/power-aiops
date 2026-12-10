"""Send alert and report messages to a Discord channel, and post the outbox the API process fills."""

import logging
from datetime import UTC, datetime, timedelta

import discord

from agent.bot.utils import api_request

logger = logging.getLogger(__name__)

_COLORS = {"info": 0x3498DB, "warning": 0xE67E22, "critical": 0xE74C3C}
# The bot polls every 2 s, so a row this old waited for the bot, the API or Discord to come back.
LATE = timedelta(minutes=1)
_posted: set[int] = set()  # rows posted whose delivered mark has not reached the API yet


def _for_good(exc: discord.DiscordException) -> bool:
    """A channel gone or closed to the bot (a DM someone closed, a missing permission): a retry would only fail again."""
    return isinstance(exc, (discord.Forbidden, discord.NotFound))


async def _resolve_channel(channel_id: int, bot: discord.Client) -> discord.abc.Messageable | None:
    """Resolve via the cache first, falling back to an API fetch."""
    channel = bot.get_channel(channel_id)
    if channel is not None:
        return channel
    try:
        return await bot.fetch_channel(channel_id)
    except discord.DiscordException as exc:
        logger.warning("Channel %s unreachable: %s", channel_id, exc)
        return None


async def send_alert(
    channel_id: int,
    message: str,
    bot: discord.Client,
    *,
    severity: str = "info",
    title: str = "Alert",
) -> bool:
    """Post a single rich embed alert to the given Discord channel; True once it is sent, or can never be."""
    channel = await _resolve_channel(channel_id, bot)
    if channel is None:
        return False
    embed = discord.Embed(
        title=title,
        description=message[:4096],
        color=_COLORS.get(severity, _COLORS["info"]),
    )
    try:
        await channel.send(embed=embed)
        logger.info("alert sent to %s [%s] %s", channel_id, severity, title)
    except discord.DiscordException as exc:
        logger.warning("Failed to send alert to channel %s: %s", channel_id, exc)
        return _for_good(exc)
    return True


async def post_report(channel_id: int, title: str, chunks: list[str], bot: discord.Client) -> bool:
    """Post a (possibly multi-chunk) report as one unit; True once all of it is sent, or can never be."""
    channel = await _resolve_channel(channel_id, bot)
    if channel is None:
        return False
    logger.info("posting report to %s: %s (%d chunk(s))", channel_id, title, len(chunks))
    try:
        if isinstance(channel, discord.ForumChannel):
            opened = await channel.create_thread(
                name=title[:100],
                embed=discord.Embed(description=chunks[0][:4096], color=_COLORS["info"]),
            )
            for chunk in chunks[1:]:
                await opened.thread.send(embed=discord.Embed(description=chunk[:4096], color=_COLORS["info"]))
            return True
        for i, chunk in enumerate(chunks):
            embed = discord.Embed(
                title=title if i == 0 else f"{title} (cont.)",
                description=chunk[:4096],
                color=_COLORS["info"],
            )
            await channel.send(embed=embed)
    except discord.DiscordException as exc:
        logger.warning("Failed to post report to channel %s: %s", channel_id, exc)
        return _for_good(exc)
    return True


async def post_text(channel_id: int, body: str, bot: discord.Client) -> bool:
    """Post plain text, in as many messages as it takes: the answer to a person's message."""
    from agent.bot.utils import split_discord_text

    channel = await _resolve_channel(channel_id, bot)
    if channel is None:
        return False
    try:
        for chunk in split_discord_text(body) or ["(empty answer)"]:
            await channel.send(chunk)
    except discord.DiscordException as exc:
        logger.warning("Failed to post to channel %s: %s", channel_id, exc)
        return _for_good(exc)
    return True


def _body(row: dict) -> str:
    """A row's text. Discord shows when a message was posted, so a row posted late first says when it was written."""
    at = datetime.fromisoformat(row["at"]).replace(tzinfo=UTC)  # SQLite's datetime('now'), in UTC
    if discord.utils.utcnow() - at < LATE:
        return row["body"]
    return f"*From <t:{int(at.timestamp())}:f>, posted late.*\n{row['body']}"


async def post_outbox(bot: discord.Client) -> None:
    """Post every row the API put on the outbox (``GET /outbox``). A row whose post fails stays for the next
    round, unless its channel is gone or closed to the bot, at the fetch or at the send: retrying that
    would only fill the log channel.

    Delivery is at least once. A row is marked delivered after its post; when that mark fails (the API is
    restarting), the bot keeps the row's id and marks it again before it fetches the outbox, so a failed
    mark does not post the row twice. Only a bot restart between a post and its mark posts it again."""

    async def delivered(row_id: int) -> None:
        _posted.add(row_id)
        await api_request("POST", f"/outbox/{row_id}/delivered")  # raises: the next round marks it first
        _posted.discard(row_id)

    for row_id in sorted(_posted):
        await delivered(row_id)
    for row in (await api_request("GET", "/outbox")).json()["rows"]:
        if bot.get_channel(row["channel_id"]) is None:
            try:
                await bot.fetch_channel(row["channel_id"])
            except (discord.NotFound, discord.Forbidden) as exc:
                logger.warning("dropped outbox row %s (%s): channel %s: %s", row["id"], row["title"], row["channel_id"], exc)
                await delivered(row["id"])
                continue
            except discord.DiscordException:
                continue
        body = _body(row)
        if row["severity"]:
            sent = await send_alert(row["channel_id"], body, bot, severity=row["severity"], title=row["title"])
        elif not row["title"]:
            sent = await post_text(row["channel_id"], body, bot)
        else:
            chunks = [body[i : i + 3900] for i in range(0, len(body), 3900)] or [body]
            sent = await post_report(row["channel_id"], row["title"], chunks, bot)
        if sent:
            await delivered(row["id"])
