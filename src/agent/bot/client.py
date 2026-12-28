"""Discord bot client setup."""

import asyncio
import logging
import sys

import discord
from discord.ext import commands

from agent.alerting.discord import post_outbox
from agent.bot.slash import setup_slash_commands
from agent.config.settings import settings

logger = logging.getLogger(__name__)

_setup_done = False
_pump_task: asyncio.Task | None = None
_outbox_task: asyncio.Task | None = None
OUTBOX_SECONDS = 2

_BLOCK_LIMIT = 1900
_BATCH_WINDOW = 1.0


def pack(lines: list[str], limit: int = _BLOCK_LIMIT) -> list[str]:
    """Join log lines into as few code blocks as the message limit allows."""
    blocks: list[str] = []
    current = ""
    for line in lines:
        line = line[:limit]
        if current and len(current) + len(line) + 1 > limit:
            blocks.append(current)
            current = line
        else:
            current = f"{current}\n{line}" if current else line
    if current:
        blocks.append(current)
    return blocks


class DiscordLogHandler(logging.Handler):
    """Forward INFO+ logs to a Discord channel without blocking emit()."""

    def __init__(self, bot: discord.Client, channel_id: int):
        super().__init__(level=logging.INFO)
        self.bot = bot
        self.channel_id = channel_id
        # ponytail: bounded so a log storm drops lines instead of eating memory
        self.queue: asyncio.Queue[str] = asyncio.Queue(maxsize=1000)

    def emit(self, record: logging.LogRecord) -> None:
        if record.name.startswith("discord"):
            return
        try:
            self.queue.put_nowait(self.format(record))
        except Exception:  # noqa: BLE001, S110
            pass  # pragma: no cover

    async def pump(self) -> None:
        channel = self.bot.get_channel(self.channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(self.channel_id)
            except Exception as exc:  # noqa: BLE001
                print(
                    f"Discord log channel {self.channel_id} unreachable: {exc}",
                    file=sys.stderr,
                )
                return

        try:
            await channel.send("Log forwarding active (INFO and above).")
        except Exception as exc:  # noqa: BLE001
            print(f"Cannot send to Discord log channel: {exc}", file=sys.stderr)
            return

        while True:
            batch = [await self.queue.get()]
            await asyncio.sleep(_BATCH_WINDOW)  # let a burst gather into one message
            while not self.queue.empty():
                batch.append(self.queue.get_nowait())
            for block in pack(batch):
                try:
                    await channel.send(f"```{block}```")
                except Exception as exc:  # noqa: BLE001
                    # print, not log: logging here would feed itself
                    print(f"Failed to send log to Discord: {exc}", file=sys.stderr)


def _setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    for noisy in ("httpx", "httpx2"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def _attach_discord_log_handler(bot: discord.Client) -> None:
    if not settings.discord_log_channel_id:
        return
    handler = DiscordLogHandler(bot, settings.discord_log_channel_id)
    handler.setFormatter(logging.Formatter("%(levelname)s %(name)s\n%(message)s"))
    root = logging.getLogger()
    root.addHandler(handler)
    global _pump_task
    _pump_task = asyncio.create_task(handler.pump())


async def _post_outbox(bot: discord.Client) -> None:
    """Post what the API process put on the outbox: alerts, status, digests, incidents and follow-ups.

    The outbox is behind the API, which a deploy or a crash takes down for a while: an outage is logged
    once, and again when it ends, not every round (the log goes to a Discord channel). So is an API that answers but
    whose monitor has stopped, since then no alert would come to say so."""
    failing = ailed = False
    while True:
        try:
            ailing = await post_outbox(bot)
            if failing:
                logger.info("the outbox is reachable again")
            failing = False
            if bool(ailing) != ailed:
                ailed = bool(ailing)
                if ailing:
                    logger.error("nothing is being watched: %s. Restart the api container.", ailing)
                else:
                    logger.info("the monitor is running again")
        except Exception:  # noqa: BLE001 - the next round tries again
            if not failing:
                logger.exception("could not post the outbox; retrying every %d s", OUTBOX_SECONDS)
            failing = True
        await asyncio.sleep(OUTBOX_SECONDS)


def run_bot():
    intents = discord.Intents.default()
    intents.message_content = True

    # No agent here: questions go to the API, which runs the agent and holds its memory.
    bot = commands.Bot(command_prefix=commands.when_mentioned, intents=intents)

    @bot.event
    async def on_ready():
        global _setup_done, _outbox_task
        logger.info("Bot logged in as %s", bot.user)

        if _setup_done:
            logger.info("Skipping duplicate setup after reconnect")
            return
        _setup_done = True

        _attach_discord_log_handler(bot)

        # The monitor, the schedules and the fallback run in the API's tick; this posts what they say.
        _outbox_task = asyncio.create_task(_post_outbox(bot))
        try:
            if settings.discord_guild_id:
                guild = discord.Object(id=settings.discord_guild_id)
                bot.tree.copy_global_to(guild=guild)
                synced = await bot.tree.sync(guild=guild)
            else:
                synced = await bot.tree.sync()
            logger.info("Synced %d slash command(s)", len(synced))
        except Exception as exc:  # noqa: BLE001
            logger.warning("Slash-command sync failed: %s", exc)

    @bot.event
    async def on_message(message: discord.Message):
        from agent.workflows.nl import handle_message

        await handle_message(bot, message)

    setup_slash_commands(bot)
    _setup_logging()

    if not settings.discord_bot_token:
        raise RuntimeError("DISCORD_BOT_TOKEN is not set")

    try:
        bot.run(settings.discord_bot_token)
    except discord.errors.PrivilegedIntentsRequired:
        logger.critical(
            "Privileged 'Message Content Intent' is not enabled for this bot. "
            "Enable it at https://discord.com/developers/applications"
        )
        raise SystemExit(1) from None
    except discord.errors.LoginFailure:
        logger.critical("Invalid DISCORD_BOT_TOKEN")
        raise SystemExit(1) from None
