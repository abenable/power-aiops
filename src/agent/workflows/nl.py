"""Natural-language questions: DMs and @mentions, put to the agent through the API, like ``/investigate``."""

import logging
import re

import discord

from agent.bot.utils import ask, split_discord_text

logger = logging.getLogger(__name__)

_MENTION_RE = re.compile(r"<@!?\d+>")


async def handle_message(bot: discord.Client, message: discord.Message) -> None:
    """Answer a DM or @mention; no-op for anything else."""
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
    try:
        async with message.channel.typing():
            answer = await ask(question, thread_id=str(message.channel.id))
    except Exception as exc:
        logger.exception("natural-language handling failed")
        await message.reply(f"Something went wrong answering that: {exc}")
        return

    chunks = split_discord_text(answer) or ["(empty answer)"]
    await message.reply(chunks[0])
    for chunk in chunks[1:]:
        await message.channel.send(chunk)
