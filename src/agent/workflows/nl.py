"""Natural-language questions: DMs and @mentions, queued on the agent through the API.

The bot does not wait for the run: the reply arrives on the outbox, in the same channel, so the
gateway is never held for the length of an investigation.
"""

import logging
import re
from contextlib import suppress

import discord

from agent.bot.utils import refusal, submit, who

logger = logging.getLogger(__name__)

_MENTION_RE = re.compile(r"<@!?\d+>")


async def handle_message(bot: discord.Client, message: discord.Message) -> None:
    """Queue a DM or @mention for the agent and mark it seen; no-op for anything else."""
    if message.author == bot.user or message.author.bot:
        return

    is_dm = message.guild is None
    if not (is_dm or bot.user in message.mentions):
        return

    question = _MENTION_RE.sub("", message.content).strip()
    if not question:
        await message.reply("What should I look into? Try `/status` or `/investigate`.")
        return

    logger.info(
        "question from %s in %s: %s",
        message.author,
        "DM" if is_dm else f"#{getattr(message.channel, 'name', message.channel.id)}",
        question[:200],
    )
    # What it replies to, and the forum post it is in (whose id is its first message's).
    answers = [i for i in (getattr(message.reference, "message_id", None), message.channel.id) if i]
    try:
        await submit(question, thread_id=str(message.channel.id), reply_to=answers, **who(message.author, message.guild))
    except Exception as exc:
        logger.exception("natural-language handling failed")
        await message.reply(f"Something went wrong answering that: {refusal(exc)}")
        return
    with suppress(discord.DiscordException):  # seen; the answer follows in this channel
        await message.add_reaction("\N{EYES}")
