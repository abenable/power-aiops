"""Discord slash (application) commands for the agent."""

import discord
import httpx2 as httpx
from discord import app_commands
from discord.ext import commands

from agent.bot.digest import build_daily, build_weekly
from agent.bot.digest import post as post_digest
from agent.bot.monitor import get_monitored_endpoints
from agent.bot.summarize import clean
from agent.bot.utils import format_container_list, split_discord_text
from agent.config.settings import settings
from agent.normalize import AmbiguousName
from agent.policy import load_policy
from agent.tools import docker
from agent.watchlist.repository import (
    add_watched_container,
    list_watched_containers,
    remove_watched_container,
)
from agent.workflows import investigate as investigator
from agent.workflows.report import report as generate_report


async def _send_chunks(interaction: discord.Interaction, text: str) -> None:
    """Send a possibly-long result as one or more followup messages."""
    for chunk in split_discord_text(text) or ["(empty result)"]:
        await interaction.followup.send(chunk)


# The web app's words for each mode (web/src/lib/policy.ts).
MODE_INFO = {
    "observe": "Observe only: it reports and recommends, and takes no action.",
    "recommend": "Recommend: it proposes each action and waits for your approval.",
    "confirm": "Act with confirmation: it runs reversible actions on its own and asks before anything that cannot be undone.",
    "self-heal": "Self-heal: it acts within the limits the policy sets, then reports what it did and why.",
}


async def _set_mode(mode: str, by: str) -> None:
    """Set the mode through the API, the one writer of policy.toml (the bot's copy is read-only)."""
    headers = {"X-Operator": by}
    if settings.api_key:
        headers["X-API-Key"] = settings.api_key
    async with httpx.AsyncClient(timeout=10) as client:
        r = await client.put(
            f"http://127.0.0.1:{settings.api_port}/policy/mode", json={"mode": mode}, headers=headers
        )
        r.raise_for_status()


def setup_slash_commands(bot: commands.Bot) -> None:
    """Register slash commands on the bot's application-command tree."""

    @bot.tree.command(name="status", description="Summarize current infrastructure health")
    async def slash_status(interaction: discord.Interaction):
        await interaction.response.defer()
        items = await docker.list_containers(all_containers=True)
        sections: list[str] = []
        if items:
            sections.append(format_container_list(items))
        else:
            sections.append("Containers: none found (is the Docker socket mounted?)")
        endpoints = get_monitored_endpoints()
        if endpoints:
            lines = [f"- {name}: {url}" for name, url in endpoints.items()]
            sections.append("Monitored endpoints:\n" + "\n".join(lines))
        summary = await clean(
            "\n\n".join(sections),
            service="the infrastructure",
            action="summarize current infrastructure health (containers and monitored endpoints)",
        )
        await _send_chunks(interaction, summary)

    @bot.tree.command(name="investigate", description="Ask the agent to investigate an ops question")
    @app_commands.describe(question="What to look into, e.g. 'why is the api container restarting?'")
    async def slash_investigate(interaction: discord.Interaction, question: str):
        await interaction.response.defer()
        answer = await investigator.investigate(question, thread_id=str(interaction.channel_id))
        await _send_chunks(interaction, f"**Question:** {question}\n\n{answer}")

    @bot.tree.command(name="report", description="Generate a structured incident report for a service")
    @app_commands.describe(service="Service or container name (partial or separator-variant ok)")
    async def slash_report(interaction: discord.Interaction, service: str):
        await interaction.response.defer()
        text = await generate_report(service)
        await _send_chunks(interaction, f"**Incident report — `{service}`**\n\n{text}")

    @bot.tree.command(name="digest", description="Render the daily or weekly infra report now")
    @app_commands.describe(
        period="Which report to render (default: daily)",
        post_to_reports="Post it to the reports channel instead of just previewing it here",
    )
    @app_commands.choices(
        period=[
            app_commands.Choice(name="daily", value="daily"),
            app_commands.Choice(name="weekly", value="weekly"),
        ]
    )
    async def slash_digest(
        interaction: discord.Interaction, period: str = "daily", post_to_reports: bool = False
    ):
        await interaction.response.defer()
        if post_to_reports:
            await post_digest(interaction.client, period)
            await interaction.followup.send(f"Posted the {period} report to the reports channel.")
            return
        body = await (build_weekly() if period == "weekly" else build_daily())
        await _send_chunks(interaction, f"**{period.capitalize()} report**\n\n{body}")

    @bot.tree.command(name="containers", description="List Docker containers grouped by status")
    async def slash_containers(interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        items = await docker.list_containers(all_containers=True)
        if not items:
            await interaction.followup.send(
                "No containers found (is the Docker socket mounted?).", ephemeral=True
            )
            return
        summary = await clean(
            format_container_list(items),
            service="all containers",
            action="list Docker containers grouped by status",
        )
        await interaction.followup.send(summary)

    @bot.tree.command(name="watching", description="List the HTTP endpoints polled by the monitor")
    async def slash_watching(interaction: discord.Interaction):
        endpoints = get_monitored_endpoints()
        if not endpoints:
            await interaction.response.send_message(
                "No endpoints are configured for monitoring.", ephemeral=True
            )
            return
        lines = ["**Monitored endpoints** (polled every cycle)"] + [
            f"- {name}: <{url}>" for name, url in endpoints.items()
        ]
        await interaction.response.send_message("\n".join(lines), ephemeral=True)

    @bot.tree.command(name="watch", description="Add a container to the watch list")
    @app_commands.describe(container="Container name (partial or separator-variant ok)")
    async def slash_watch(interaction: discord.Interaction, container: str):
        await interaction.response.defer(ephemeral=True)
        try:
            exact = await docker.resolve_container_name(container)
        except AmbiguousName as exc:
            await interaction.followup.send(str(exc), ephemeral=True)
            return
        if exact is None:
            await interaction.followup.send(f"No container matching '{container}'.", ephemeral=True)
            return
        added = add_watched_container(exact)
        if added:
            await interaction.followup.send(
                f"👁 Now watching `{exact}` — status updates will include it.", ephemeral=True
            )
        else:
            await interaction.followup.send(f"`{exact}` is already being watched.", ephemeral=True)

    @bot.tree.command(name="unwatch", description="Remove a container from the watch list")
    @app_commands.describe(container="Container name to stop watching")
    async def slash_unwatch(interaction: discord.Interaction, container: str):
        try:
            removed = remove_watched_container(container)
        except AmbiguousName as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return
        if removed:
            await interaction.response.send_message(
                f"Stopped watching `{container}`.", ephemeral=True
            )
        else:
            await interaction.response.send_message(
                f"`{container}` is not in the watch list.", ephemeral=True
            )

    @bot.tree.command(name="watchlist", description="List the containers currently being watched")
    async def slash_watchlist(interaction: discord.Interaction):
        names = list_watched_containers()
        if not names:
            await interaction.response.send_message(
                "No containers are being watched. Use `/watch <container>` to add one.",
                ephemeral=True,
            )
            return
        lines = ["**Watched containers**"] + [f"- `{name}`" for name in names]
        await interaction.response.send_message("\n".join(lines), ephemeral=True)

    @bot.tree.command(name="mode", description="Show the agent's autonomy mode")
    async def slash_mode(interaction: discord.Interaction):
        mode = load_policy().mode
        await interaction.response.send_message(
            f"**Mode:** {MODE_INFO[mode]}\n`/stop` stops every action; an admin raises the mode "
            "again on the web app's Actions page.",
            ephemeral=True,
        )

    # The kill switch. Anyone who can use the bot may press it: it only lowers the mode, and
    # the audit log names who did. Raising it again needs a web admin. Always sent to the API,
    # which writes the file both containers read, even if this one looks stopped already.
    @bot.tree.command(name="stop", description="Kill switch: stop every agent action (observe mode)")
    async def slash_stop(interaction: discord.Interaction):
        await interaction.response.defer()
        user = interaction.user
        name = user.name.encode("ascii", "replace").decode()  # a header value must be ASCII
        try:
            await _set_mode("observe", by=f"discord:{name} ({user.id})")
        except Exception as exc:  # noqa: BLE001 - any failure must say so, not leave "thinking..."
            why = exc.response.text[:300] if isinstance(exc, httpx.HTTPStatusError) else str(exc)
            await interaction.followup.send(
                f"⚠️ Actions were NOT stopped: {why}\nTo stop the agent outright, run "
                "`sudo docker compose stop bot api` in `~/agent` on ctl."
            )
            return
        await interaction.followup.send(
            f"🛑 {user.mention} stopped every agent action: the mode is now observe. It still "
            "watches, alerts and answers. An admin can raise the mode again on the web app's "
            "Actions page."
        )

    @bot.tree.command(name="help", description="List what the agent can do")
    async def slash_help(interaction: discord.Interaction):
        lines = [
            "**Commands**",
            "- `/status` — summarize container + endpoint health",
            "- `/investigate <question>` — free-form agentic investigation",
            "- `/report <service>` — structured incident report for one service",
            "- `/digest [daily|weekly]` — render a scheduled report now",
            "- `/containers` — list Docker containers grouped by status",
            "- `/watching` — list endpoints the monitor polls",
            "- `/watch <container>` / `/unwatch <container>` — manage the watch list",
            "- `/watchlist` — list watched containers",
            "- `/mode` — show the autonomy mode",
            "- `/stop` — kill switch: stop every agent action (sets observe mode)",
            "",
            (
                "**Or just talk to me:** DM me, or `@mention` me in a channel, with a "
                "question — it goes through the same investigation loop as `/investigate` "
                "and remembers context per channel/DM."
            ),
        ]
        await interaction.response.send_message("\n".join(lines), ephemeral=True)

    async def on_app_command_error(
        interaction: discord.Interaction, error: app_commands.AppCommandError
    ):
        if isinstance(error, app_commands.CommandOnCooldown):
            msg = f"Cooldown: try again in {error.retry_after:.1f}s."
        elif isinstance(error, app_commands.MissingPermissions):
            msg = f"You need permission: `{', '.join(error.missing_permissions)}`"
        elif isinstance(error, app_commands.BotMissingPermissions):
            msg = f"I need permission: `{', '.join(error.missing_permissions)}`"
        elif isinstance(error, app_commands.CheckFailure):
            msg = "You can't use this command here."
        else:
            msg = f"Slash command failed: {error}"

        if interaction.response.is_done():
            await interaction.followup.send(msg, ephemeral=True)
        else:
            await interaction.response.send_message(msg, ephemeral=True)

    bot.tree.on_error = on_app_command_error
