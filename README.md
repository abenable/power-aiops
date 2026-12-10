# power-aiops: the Power-Aware AIOps Agent

A Discord bot that answers questions about the Marconi lab's Docker services by
actually looking. It reads container state, logs, and metrics, then says what
it found.

Ask it `why is loki down?` in a channel and it will check the container, read
the logs, query Prometheus, and answer with evidence. It also watches the
services on its own and posts an alert when one stops.

```
you         > @power-aiops why did the api container restart?
power-aiops > tool call: list_services()
              tool call: docker_status(container="api")
              tool call: query_loki_range(logql='{container="api"}', minutes=30)

              **What happened** — `api` restarted 12 minutes ago...
              **Likely cause** — OOM: the log shows `MemoryError` immediately before exit.
              **Next steps** — raise the container memory limit, or cap the batch size.
```

## Quick start

```bash
cp .env.example .env      # set DISCORD_BOT_TOKEN and your LLM provider
docker compose up -d      # the bot
```

Or without Docker:

```bash
uv sync
uv run power-aiops api     # the agent runs here
uv run power-aiops bot     # in a second shell; it sends every question to the API
```

Compose builds one image and runs two services from it: the bot, and the HTTP
API bound to loopback (see [docs/api.md](docs/api.md)). The agent runs only in
the API; the bot is its client, with only the Discord settings and the API key. Point `PROMETHEUS_URL` and `LOKI_URL` at
your existing metrics and log servers; with either unset, those tools are simply
unavailable.

## What it can do

DM it or `@mention` it in a channel and ask in plain English. It remembers the
conversation per channel, so follow-ups work.

The same thing is available as slash commands:

| Command | Does |
|---|---|
| `/investigate <question>` | Free-form investigation |
| `/status` | Container state right now, plus the configured endpoints |
| `/report <service>` | A structured incident report for one service |
| `/digest [daily\|weekly]` | Render the scheduled infrastructure report on demand |
| `/containers`, `/watching`, `/watchlist` | List what exists and what is being watched |
| `/watch`, `/unwatch` | Manage the container watch list |
| `/mode` | The autonomy mode now |
| `/stop` | Kill switch: stop every agent action (sets observe mode) |
| `/help` | The above, in Discord |

It also runs unprompted: a monitor alerts when a watched container stops, an
endpoint stops answering, or a configured PromQL rule starts firing, and the
agent looks into each one; a status snapshot posts every two hours; the agent
writes daily and weekly reports; and every 30 minutes it checks watched-service
downtime against the lab's goal.

`power-aiops api` serves the same workflows over HTTP for anything that is not Discord
(see [docs/api.md](docs/api.md)).

## Read-only unless the policy says otherwise

The agent has nine actions: restart, stop or start, pause or resume a container,
cap its CPU, cap a node's power, and shed or restore a class of workloads on battery
(power service: [power/README.md](power/README.md)). `policy.toml` decides, for each action and container, whether it runs,
waits for an operator's approval in the web chat, or is refused, and
`agent/policy.py` enforces that in code before any action runs. The shipped
policy is `observe`, so out of the box every tool is a read and the agent only
recommends. In a shared Discord channel the agent has no action at all, since
nobody there is one operator; a DM, the web chat and its own schedules follow the
policy. Every request, decision and action is written to an audit log, tagged
with the person the run was for. See
[docs/architecture.md](docs/architecture.md#actions-and-the-operating-policy).

## Documentation

| Guide | What's in it |
|---|---|
| [architecture.md](docs/architecture.md) | How the pieces fit: the agent, its memory, its tools |
| [configuration.md](docs/configuration.md) | Every environment variable |
| [deployment.md](docs/deployment.md) | Docker Compose, the image, backups |
| [usage.md](docs/usage.md) | Commands and how to talk to it |
| [api.md](docs/api.md) | The HTTP API: routes, authentication, status codes |
| [monitoring.md](docs/monitoring.md) | Alerts, the watch list, scheduled digests |
| [development.md](docs/development.md) | Layout, tests, conventions |

## Requirements

Python 3.13+, a Discord bot token, and an LLM. The LLM can be a self-hosted
OpenAI-compatible endpoint (Ollama, vLLM, llama.cpp) or a Google Gemini API
key. The container tools need Docker access. Prometheus and Loki are optional;
with their URLs unset, those tools simply become unavailable.
