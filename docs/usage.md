# Usage

## Just talk to it

DM the bot, or `@mention` it in any channel it can see:

```
@power-aiops why is the api container restarting?
```

The bot reacts with 👀 to show it has the question, then posts what it found
in the same channel when the investigation ends. Follow-ups work, because each
channel and DM is its own conversation thread, so `why?` after an answer refers
to that answer. A different channel starts clean. A message sent while the
agent is still answering the last one waits its turn, and a person's question
goes ahead of the agent's own scheduled and incident work.

An empty mention gets a prompt rather than an investigation. If the question
cannot be queued (the agent is halted, the API is down, five questions are
already waiting in that channel, or the channel has had
`MAX_RUNS_PER_THREAD_PER_HOUR` runs in the last hour, 20 by default), the bot
replies with the reason. If an admin halts the agent while your question is
running or waiting, the bot posts the halt sentence in the channel once, so you
are not left waiting for an answer. Messages you send while your last one still
waits its turn are answered together.

Mention the bot in a reply to one of its alerts or reports, or in a report's forum
post, and the agent knows which one you mean.

A shared channel is not one person, so there the agent only looks: it has no
tool that acts on a container, no network tool, and cannot write its notes, whatever the mode. A
schedule set from that channel and a run it delegates get no action either. In
a DM it has every tool, and the operating policy decides, as on the web, which
actions run, which wait for approval in the web chat and which are refused.
A request for approval names the action and its target, and lapses after 60
minutes (`APPROVAL_EXPIRES_MINUTES`); ask again if it is still needed.
Each question runs as you (`user:discord:<your id>`), and the audit log tags
any action the run takes with that name. Your DMs with the bot show in the web
app's History for admins only.

## Slash commands

| Command | What it does |
|---|---|
| `/investigate <question>` | Free-form investigation, same as mentioning it. Keyed to the channel, so it joins the conversation. Discord takes a command's reply for 15 minutes only; an answer that takes longer is posted in the channel instead, with a mention of you. The same goes for `/report`. |
| `/status` | The in-scope containers and the monitored endpoints, from the API's `GET /status`, with unreachable endpoints marked. No model call. |
| `/report <service>` | Structured incident report for one service: summary, what happened, evidence, likely cause, next steps. It runs on the service's own thread (`report:<service>`), so it does not join the channel conversation, and the next report on that service sees this one. |
| `/digest [daily\|weekly] [post_to_reports]` | Render the scheduled report's lists now, with no model call. Previews in place by default; `post_to_reports:true` sends the lists to the reports channel. The scheduled report adds the agent's summary, and for the weekly, why anything flapped. |
| `/containers` | In-scope containers grouped by status, from `GET /containers`. |
| `/watching` | HTTP endpoints the monitor polls. |
| `/watch <container>` | Add a container to the watch list. |
| `/unwatch <container>` | Remove one. |
| `/watchlist` | What is on the watch list. |
| `/mode` | The autonomy mode now. |
| `/stop` | Kill switch: sets the mode to observe, so from its next step the agent starts no action and refuses held actions even if someone approves them later. It still watches, alerts and answers, and after an outage the power fallback still undoes its own earlier steps. Anyone who can use the bot may run it, and the audit log names them; raising the mode again needs a web admin. It goes through the API (`PUT /policy/mode`), so the API must be up; if the reply says actions were not stopped, `sudo docker compose stop bot api` on ctl stops the agent outright. To stop the agent answering as well, a web admin halts it on the Settings page; while halted, every reply is the halt sentence. |
| `/help` | The list above, in Discord. |

Container and service names are matched loosely, so `node_exporter`, `NODE.EXPORTER`,
and `nodeexporter` all find `node-exporter`. A partial name matching more than
one container comes back as ambiguous, listing the candidates instead of
picking one.

Slash commands appear instantly when `DISCORD_GUILD_ID` is set; globally synced
commands can take up to an hour to show up.

## What an investigation looks like

The agent starts from discovery and works toward evidence:

```
tool call: list_services()
tool call: docker_status(container="loki")
tool call: query_loki_range(logql='{container="loki"}', minutes=30)

**What happened** — `loki` exited 4 minutes ago...
**Evidence** — `level=error msg="failed to flush chunks"` ×17
**Likely cause** — the chunk directory is full.
**Next steps** — free space on the Loki volume, then restart the container.
```

It answers in Discord markdown: bold section headers, bullets, and backticks
around names and values. Headings and tables get normalized on the way out,
because Discord renders neither.

## Limits worth knowing

In a shared channel it only looks and recommends. In a DM it can also act, within
the [operating policy](architecture.md#actions-and-the-operating-policy). By default
every action waits until an admin approves it in the web app.

A run has a tool budget, `MAX_TOOL_STEPS`, which defaults to 20 tool calls.
Hitting it ends the run with an explanation instead of looping. Across all
runs, the agent makes at most `MAX_MODEL_CALLS_PER_HOUR` model calls (120 by
default) in any hour; past that, a run ends with an explanation until the
oldest call is an hour old.

Memory is per channel with no cross-thread recall, so it does not know what you
asked it somewhere else. Long answers get split across messages at Discord's
length limit, preferring line breaks.

Prometheus and Loki are optional. With their URLs unset those tools become
unavailable, and the agent works from Docker alone.

## When it runs on its own

Alerts, recovery notices, two-hourly status snapshots, and daily/weekly digests
are covered in [monitoring.md](monitoring.md).
