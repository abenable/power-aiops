"""Send alert and report messages to a Discord channel, and post the outbox the API process fills."""

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import discord

from agent.bot.utils import api_request, split_discord_text

logger = logging.getLogger(__name__)

_COLORS = {"info": 0x3498DB, "warning": 0xE67E22, "critical": 0xE74C3C}
# The bot polls every 2 s, so a row this old waited for the bot, the API or Discord to come back.
LATE = timedelta(minutes=1)
_untold: dict[int, "Posted"] = {}  # by outbox row: what became of its post, until the API has heard


def _for_good(exc: discord.DiscordException) -> bool:
    """A post Discord will never take: a channel gone or closed to the bot (a DM someone closed, a missing permission),
    or one it rejects as it is. A retry would only fail again. Not a rate limit, a timeout, a refused token or an error
    of Discord's own."""
    return isinstance(exc, discord.HTTPException) and 400 <= exc.status < 500 and exc.status not in (401, 408, 429)


@dataclass
class Posted:
    """How far one post got: all of it is ``done`` (or can never be), ``sent`` parts are out, under these Discord ids."""

    done: bool = False
    sent: int = 0
    ids: list[int] = field(default_factory=list)

    def __bool__(self) -> bool:
        return self.done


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


async def _post(channel_id: int, parts: list[dict], bot: discord.Client, title: str, so_far: Posted | None) -> Posted:
    """Send ``parts`` (each the arguments of one ``send``) in order, from where ``so_far`` had come."""
    so_far = Posted() if so_far is None else so_far
    channel = await _resolve_channel(channel_id, bot)
    if channel is None:
        return so_far
    try:
        if isinstance(channel, discord.ForumChannel):  # the first part opens the post, the others go in it
            if so_far.sent and so_far.ids:
                channel = await _resolve_channel(so_far.ids[0], bot)
                if channel is None:
                    return so_far
            else:
                opened = await channel.create_thread(name=(title or "Post")[:100], **parts[0])
                channel, so_far.sent = opened.thread, 1
                so_far.ids.append(opened.thread.id)
        for part in parts[so_far.sent:]:
            message = await channel.send(**part)
            so_far.sent += 1
            if isinstance(message_id := getattr(message, "id", None), int):
                so_far.ids.append(message_id)
    except discord.DiscordException as exc:
        logger.warning("Failed to post to channel %s (part %d of %d): %s", channel_id, so_far.sent + 1, len(parts), exc)
        so_far.done = _for_good(exc)
        return so_far
    so_far.done = True
    logger.info("posted to %s: %s (%d part(s))", channel_id, title or "a reply", len(parts))
    return so_far


async def send_alert(
    channel_id: int,
    message: str,
    bot: discord.Client,
    *,
    severity: str = "info",
    title: str = "Alert",
    so_far: Posted | None = None,
) -> Posted:
    """Post a single rich embed alert to the given Discord channel; true once it is sent, or can never be."""
    embed = discord.Embed(title=title, description=message[:4096], color=_COLORS.get(severity, _COLORS["info"]))
    return await _post(channel_id, [{"embed": embed}], bot, title, so_far)


async def post_report(channel_id: int, title: str, chunks: list[str], bot: discord.Client, so_far: Posted | None = None) -> Posted:
    """Post a (possibly multi-chunk) report as one unit; true once all of it is sent, or can never be."""
    forum = isinstance(bot.get_channel(channel_id), discord.ForumChannel)  # the post there has the title as its name
    embeds = [discord.Embed(title=None if forum else title if i == 0 else f"{title} (cont.)", description=chunk[:4096],
                            color=_COLORS["info"]) for i, chunk in enumerate(chunks)]
    return await _post(channel_id, [{"embed": e} for e in embeds], bot, title, so_far)


async def post_text(channel_id: int, chunks: list[str], bot: discord.Client, so_far: Posted | None = None) -> Posted:
    """Post plain text, a message for each chunk: the answer to a person's message."""
    return await _post(channel_id, [{"content": c} for c in chunks], bot, "", so_far)


def _late(row: dict) -> str:
    """Discord shows when a message was posted, so a row posted late first says when it was written."""
    at = datetime.fromisoformat(row["at"]).replace(tzinfo=UTC)  # SQLite's datetime('now'), in UTC
    return "" if discord.utils.utcnow() - at < LATE else f"*From <t:{int(at.timestamp())}:f>, posted late.*\n"


async def _tell(row_id: int, posted: Posted) -> None:
    """Tell the API what became of a row's post. Kept until it has heard: this raises while it is down, and the next
    round tells it first."""
    _untold[row_id] = posted
    if posted:
        await api_request("POST", f"/outbox/{row_id}/delivered", json={"posted": posted.ids})
    else:
        await api_request("POST", f"/outbox/{row_id}/failed", json={"sent": posted.sent, "posted": posted.ids})
    del _untold[row_id]


async def post_outbox(bot: discord.Client) -> str | None:
    """Post every row the API put on the outbox (``GET /outbox``). A row whose post fails comes back a little later
    and goes on from the part it had reached, unless its channel is gone or closed to the bot, at the fetch or at the
    send, or Discord rejects it: retrying that would only fill the log channel.

    Delivery is at least once. What became of a post is told to the API after it; when that fails (the API is
    restarting), the bot keeps it and tells it again before it fetches the outbox, so a row is not posted twice.
    Only a bot restart between a post and its mark posts it again.

    Returns why the API watches nothing at the moment, if that is so.
    """
    for row_id, posted in sorted(_untold.items()):
        await _tell(row_id, posted)
    outbox = (await api_request("GET", "/outbox")).json()
    for row in outbox["rows"]:
        channel_id, title, so_far = row["channel_id"], row["title"], Posted(sent=row["sent"], ids=row["posted"])
        if bot.get_channel(channel_id) is None:
            try:
                await bot.fetch_channel(channel_id)
            except (discord.NotFound, discord.Forbidden) as exc:
                logger.warning("dropped outbox row %s (%s): channel %s: %s", row["id"], title, channel_id, exc)
                await _tell(row["id"], Posted(done=True))
                continue
            except discord.DiscordException:
                await _tell(row["id"], so_far)
                continue
        body, late = row["body"], _late(row)
        if row["severity"]:
            posted = await send_alert(channel_id, late + body, bot, severity=row["severity"], title=title, so_far=so_far)
        else:  # cut before the note is added: the parts must be the same ones when a post goes on from its second
            chunks = ([body[i : i + 3900] for i in range(0, len(body), 3900)] if title else split_discord_text(body)) or [
                body or "(empty answer)"]
            chunks[0] = late + chunks[0]
            posted = await (post_report(channel_id, title, chunks, bot, so_far) if title else post_text(channel_id, chunks, bot, so_far))
        await _tell(row["id"], posted)
    return outbox.get("ailing")
