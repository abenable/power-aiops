"""Discord slash (application) commands for the agent.

The bot holds no cluster credential and no database (no Docker socket, no node key, no Prometheus or Loki
token, no ``data/``): it asks the API, and a run it submits carries the invoker and the surface (``who``).
"""

import logging
from datetime import timedelta
from urllib.parse import quote

import discord
import httpx2 as httpx
from discord import app_commands
from discord.ext import commands

from agent.alerting.discord import post_report
from agent.bot.utils import api_request, ask, format_container_list, refusal, split_discord_text, who
from agent.config.settings import settings

logger = logging.getLogger(__name__)

# The API probes every endpoint and node for these; give it longer than a plain call.
_SLOW = httpx.Timeout(10, read=60)
# Discord takes follow-ups for 15 minutes after the command; this leaves time for the last pieces to go.
_WINDOW_LEFT = timedelta(minutes=1)


async def _send_chunks(interaction: discord.Interaction, text: str) -> None:
    """Send a possibly-long result as one or more followup messages. An answer that comes back after
    Discord's 15-minute follow-up window (a long investigation) goes to the channel through the outbox."""
    chunks = split_discord_text(text) or ["(empty result)"]
    for i, chunk in enumerate(chunks):
        if discord.utils.utcnow() < interaction.expires_at - _WINDOW_LEFT:
            try:
                await interaction.followup.send(chunk)
                continue
            except discord.HTTPException as exc:  # the window closed anyway (a clock off, a slow send)
                logger.warning("follow-up refused (%s); posting the rest through the outbox", exc)
        rest = "\n".join(chunks[i:])
        await api_request("POST", "/outbox", json={"channel_id": interaction.channel_id, "body": f"{interaction.user.mention} {rest}"})
        return


# The web app's words for each mode (web/src/lib/policy.ts).
MODE_INFO = {
    "observe": "Observe only: it reports and recommends, and takes no action.",
    "recommend": "Recommend: it proposes each action and waits for your approval.",
    "confirm": "Act with confirmation: it runs reversible actions on its own and asks before anything that cannot be undone.",
    "self-heal": "Self-heal: it acts within the limits the policy sets, then reports what it did and why.",
}


async def _set_mode(mode: str, by: str) -> None:
    """Set the mode through the API, the one writer of policy.toml (the bot's copy is read-only)."""
    await api_request("PUT", "/policy/mode", json={"mode": mode}, by=by)


def setup_slash_commands(bot: commands.Bot) -> None:
    """Register slash commands on the bot's application-command tree."""

    @bot.tree.command(name="status", description="Summarize current infrastructure health")
    async def slash_status(interaction: discord.Interaction):
        await interaction.response.defer()
        status = (await api_request("GET", "/status", timeout=_SLOW)).json()
        sections = [format_container_list(status["containers"]) if status["containers"] else "Containers: none found."]
        if status["endpoints"]:
            lines = [f"- {e['name']}: <{e['url']}>" + ("" if e["reachable"] else " (unreachable)") for e in status["endpoints"]]
            sections.append("**Monitored endpoints**\n" + "\n".join(lines))
        await _send_chunks(interaction, "\n\n".join(sections))

    @bot.tree.command(name="investigate", description="Ask the agent to investigate an ops question")
    @app_commands.describe(question="What to look into, e.g. 'why is the api container restarting?'")
    async def slash_investigate(interaction: discord.Interaction, question: str):
        await interaction.response.defer()
        answer = await ask(question, thread_id=str(interaction.channel_id), **who(interaction.user, interaction.guild))
        await _send_chunks(interaction, f"**Question:** {question}\n\n{answer}")

    @bot.tree.command(name="report", description="Generate a structured incident report for a service")
    @app_commands.describe(service="Service or container name (partial or separator-variant ok)")
    async def slash_report(interaction: discord.Interaction, service: str):
        await interaction.response.defer()
        text = (await api_request(
            "POST", "/report", json={"service": service, **who(interaction.user, interaction.guild)},
            timeout=httpx.Timeout(10, read=None),
        )).json()["answer"]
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
        body = (await api_request("GET", f"/digest/{period}", timeout=_SLOW)).json()["body"]
        if post_to_reports:
            # The lists only, like the preview; the scheduled run adds the agent's summary.
            if not settings.discord_reports_channel_id:
                await interaction.followup.send("No reports channel is set (DISCORD_REPORTS_CHANNEL_ID).")
                return
            chunks = [body[i : i + 3900] for i in range(0, len(body), 3900)] or [body]
            if not await post_report(settings.discord_reports_channel_id, f"{period.capitalize()} report", chunks, interaction.client):
                await interaction.followup.send("Could not post to the reports channel; try again.")
                return
            await interaction.followup.send(f"Posted the {period} report to the reports channel.")
            return
        await _send_chunks(interaction, f"**{period.capitalize()} report**\n\n{body}")

    @bot.tree.command(name="containers", description="List Docker containers grouped by status")
    async def slash_containers(interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        items = (await api_request("GET", "/containers", timeout=_SLOW)).json()["containers"]
        if not items:
            await interaction.followup.send("No containers found.", ephemeral=True)
            return
        await _send_chunks(interaction, format_container_list(items))

    @bot.tree.command(name="watching", description="List the HTTP endpoints polled by the monitor")
    async def slash_watching(interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        endpoints = (await api_request("GET", "/status", timeout=_SLOW)).json()["endpoints"]
        if not endpoints:
            await interaction.followup.send("No endpoints are configured for monitoring.", ephemeral=True)
            return
        lines = ["**Monitored endpoints** (polled every cycle)"] + [f"- {e['name']}: <{e['url']}>" for e in endpoints]
        await interaction.followup.send("\n".join(lines), ephemeral=True)

    @bot.tree.command(name="watch", description="Add a container to the watch list")
    @app_commands.describe(container="Container name (partial or separator-variant ok)")
    async def slash_watch(interaction: discord.Interaction, container: str):
        await interaction.response.defer(ephemeral=True)
        try:  # the API resolves the name against every container, as the agent does
            watched = (await api_request("POST", "/watchlist", json={"container": container}, timeout=_SLOW)).json()
        except httpx.HTTPError as exc:  # no such container, several, or Docker down: the API says which
            await interaction.followup.send(refusal(exc), ephemeral=True)
            return
        exact, added = watched["container"], watched["added"]
        if added:
            await interaction.followup.send(
                f"👁 Now watching `{exact}` — status updates will include it.", ephemeral=True
            )
        else:
            await interaction.followup.send(f"`{exact}` is already being watched.", ephemeral=True)

    @bot.tree.command(name="unwatch", description="Remove a container from the watch list")
    @app_commands.describe(container="Container name to stop watching")
    async def slash_unwatch(interaction: discord.Interaction, container: str):
        try:  # the API matches separator-agnostically and says which name it removed
            removed = (await api_request("DELETE", f"/watchlist/{quote(container, safe='')}")).json()["container"]
        except httpx.HTTPError as exc:  # not on the list (404), or several match (409)
            await interaction.response.send_message(refusal(exc), ephemeral=True)
            return
        await interaction.response.send_message(f"Stopped watching `{removed}`.", ephemeral=True)

    @bot.tree.command(name="watchlist", description="List the containers currently being watched")
    async def slash_watchlist(interaction: discord.Interaction):
        names = (await api_request("GET", "/watchlist")).json()["containers"]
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
        mode = (await api_request("GET", "/policy")).json()["mode"]
        await interaction.response.send_message(
            f"**Mode:** {MODE_INFO[mode]}\n`/stop` stops every action; an admin raises the mode "
            "again on the web app's Actions page.",
            ephemeral=True,
        )

    # The kill switch. Anyone who can use the bot may press it: it only lowers the mode, and
    # the audit log names who did. Raising it again needs a web admin. Always sent to the API,
    # which writes the file the agent reads, even if the mode looks stopped already.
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
            "- `/status` — container state and the monitored endpoints",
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
