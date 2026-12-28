# power-aiops

[![ci](https://github.com/abenable/power-aiops/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/abenable/power-aiops/actions/workflows/ci.yml)

An AI operations agent for a small cluster on unreliable power. Ask it why something broke
and it checks the containers, logs, metrics, machines and battery before it answers. It also
watches the cluster for you, and fixes what you allow it to.

You reach it from a web app, Discord or an HTTP API. It was built for Marconi Lab's testbed
(a controller, three Raspberry Pis and a Jetson), and it also runs on a single Docker host.

An example:

```
You          Why did the api container restart?

power-aiops  list_services()
             docker_status(container="api")
             query_loki_range(logql='{container="api"}', minutes=30)

             Likely Cause: out of memory. The log shows `MemoryError` just before it exited.
             Recommended Action: raise the container's memory limit, or use smaller batches.
```

**Contents:** [What it does](#what-it-does) · [Quick start](#quick-start) ·
[Using it](#using-it) · [What it may change](#what-it-may-change) ·
[Stopping it](#stopping-it) · [Connecting more](#connecting-more) ·
[How it works](#how-it-works) · [Security](#security) · [Updating](#updating) ·
[Development](#development) · [Documentation](#documentation)

## What it does

- **Answers questions** in plain English, from what it finds in the cluster at that moment.
- **Watches the cluster** and posts an alert when something goes down or comes back. Alerts
  don't use the AI model, so they still arrive when the model is unreachable.
- **Investigates problems by itself**, and posts the likely cause after the alert.
- **Takes action within your rules**, such as restarting a container or updating a machine.
  Out of the box, every action waits for a person to approve it.
- **Copes with power cuts**, once it is connected to the [power service](power/README.md). On
  battery it can pause less important work and slow machines down, then put things back when
  mains returns.
- **Keeps track.** It remembers conversations and past incidents, writes daily and weekly
  reports, and picks its work up again after a restart.

## Quick start

You need a Linux machine with Docker and Docker Compose, and an AI model: a Google Gemini API
key, or any OpenAI-compatible endpoint (Ollama, vLLM, LiteLLM, llama.cpp).

**1. Get the code and make a settings file.**

```bash
git clone https://github.com/abenable/power-aiops.git
cd power-aiops
cp .env.example .env
```

**2. Fill in these settings in `.env`.**

| Setting | Value |
|---|---|
| `GEMINI_API_KEY` | Your key, if you use Gemini or Gemma (the default) |
| `LLM_PROVIDER`, `LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL` | `openai` and your endpoint's details, if you use anything else |
| `BETTER_AUTH_SECRET` | The output of `openssl rand -base64 32`. The web app won't start without it |
| `PROMETHEUS_URL`, `LOKI_URL` | Your metrics and log servers. Clear them if you have none |

**3. Start the agent and the web app.**

```bash
docker compose up -d api web
```

**4. Add yourself as the first admin.** It asks you to choose a password: at least 10
characters, with a letter and a number.

```bash
docker compose exec web node .output/users.mjs add you@example.com "Your Name" --role admin
```

**5. Sign in** at <http://127.0.0.1:3000> and ask it "What is running, and is anything wrong?"

If something doesn't start, `docker compose logs api web` says why.

### Add Discord

Alerts, reports and the agent's own investigations are posted to Discord, so set this up if you
want it to work unattended.

1. Create a bot in the [Discord developer portal](https://discord.com/developers/applications).
   Turn on its **Message Content** intent, and invite it with permission to send messages and
   use slash commands.
2. Set these in `.env`:

   | Setting | What it's for |
   |---|---|
   | `DISCORD_BOT_TOKEN`, `DISCORD_GUILD_ID` | The bot, and your server's ID |
   | `DISCORD_ALERT_CHANNEL_ID` | Alerts when something goes down |
   | `DISCORD_STATUS_CHANNEL_ID` | Recoveries, and a status post every 2 hours |
   | `DISCORD_INCIDENT_CHANNEL_ID` | The agent's investigations. Without it, it doesn't start any by itself |
   | `DISCORD_REPORTS_CHANNEL_ID` | Daily and weekly reports |

3. Set `DOCKER_MONITOR=true` to be alerted when a container stops. It is off by default.
4. Run `docker compose up -d`, which also starts the bot.

### Run it without Docker

You need Python 3.13 with [uv](https://docs.astral.sh/uv/), and Node 24. In one terminal:

```bash
uv sync
uv run power-aiops api        # and `uv run power-aiops bot` in another, for Discord
```

In a second one:

```bash
cd web
npm install
node scripts/users.ts add you@example.com "Your Name" --role admin
npm run dev                   # http://localhost:3000
```

## Using it

| Where | How |
|---|---|
| Web app | Chat with it, approve or deny what it wants to do, and see its history, reports, machines and upcoming work |
| Discord | Send it a direct message or `@mention` it. `/status`, `/report <service>` and `/investigate <question>` are the most useful commands, and `/help` lists them all |
| HTTP API | `POST /investigate` with a question. Interactive documentation is at `http://127.0.0.1:8000/docs` |

The web app has two roles. **Operators** can chat, approve or deny actions, and stop all actions.
**Admins** can also change the mode, halt the agent and manage users.

In a shared Discord channel the agent only looks and never acts. Ask for a change in the web app or
in a direct message. Approvals are always given in the web app, and only an admin can approve what
was asked for in a direct message.

## What it may change

The file [`policy.toml`](policy.toml) decides what the agent may do. Every action is checked
against it in code before it runs, so the model can't talk its way past it. The `mode` sets the
overall limit:

| Mode | What happens |
|---|---|
| `observe` | Nothing runs. The agent only reports and recommends |
| `recommend` | Every action waits for a person. **This is the default** |
| `confirm` | Actions that can be undone run by themselves. The rest wait for a person |
| `self-heal` | As `confirm`, and an action that can't be undone also runs if a rule names it |

An admin can change the mode on the web app's Actions page. It takes effect at the agent's next
step, with no restart.

| Group | Actions | Needs |
|---|---|---|
| Containers | Restart, start, stop, pause, resume, limit CPU | |
| Machines | Restart a service, install updates, free disk space, reboot, take a machine out of service and put it back | `NODES` |
| Security | Block an address, remove an SSH key, lock an account, end a session, isolate a machine, and undo these (except ending a session) | `NODES` |
| Power | Pause containers you labelled as less important, cap a machine's power use | Labels; `NODES` for the cap |
| Network | Block an address on the router, remove a device from the tailnet, and undo both | `write` access to each |

Some limits hold on top of the mode:

- **Some actions wait for a person in every mode**, with the rules shipped in `policy.toml`: rebooting
  a machine or taking it out of service, every security action, and every router or tailnet change.
- **It leaves itself alone.** The rules in `policy.toml` protect its own containers, the monitoring
  it relies on, and the operating system of the testbed's controller.
- **It must be sure.** Before an action nobody asked for, it diagnoses the problem three separate
  times. Unless two agree, a person decides.
- **It checks its work.** If a change to a container or to power use didn't help, it raises an alert,
  and undoes the change where it can and the policy allows.
- **It can't run on and on.** An incident gets at most 3 actions, not counting ones that put things
  back. A request for approval expires after 60 minutes.
- **It is all recorded.** Every request, decision and action is in the audit log on the Actions page,
  with who it was for.

More in [the operating policy](docs/architecture.md#actions-and-the-operating-policy).

## Stopping it

| To stop | Do this | What still works |
|---|---|---|
| All actions | **Stop all actions** in the web app's Settings, or `/stop` in Discord | It still answers and sends alerts. Only an admin can raise the mode again |
| The agent | **Halt the agent** in Settings (admins) | Alerts still go out. Stop all actions too, because the halt doesn't stop the [power-cut fallback](docs/configuration.md#power) |
| Everything | `docker compose stop bot api` on the server | Nothing: no answers and no alerts |

## Connecting more

The agent is only given the tools for what you have set up. Add these to `.env` as you need them,
then run `docker compose up -d`.

| Setting | What it adds |
|---|---|
| `DOCKER_MONITOR` | Alerts when a container stops |
| `MONITORED_ENDPOINTS` | Alerts when a web address stops answering |
| `PROMETHEUS_URL`, `PROMETHEUS_ALERT_RULES` | Metrics, and alerts from your own rules |
| `LOKI_URL` | Log search, SSH login checks and security alerts |
| `NODES`, `NODE_SSH_USER`, `NODE_SSH_KEY` | Your other machines, over SSH. The user needs to be in the `docker` group, and needs passwordless `sudo` for the machine and security actions |
| `ROUTER_ACCESS`, `TAILNET_ACCESS` | A MikroTik router and a Tailscale network, read-only or with changes |
| `POWER_URL` | Mains, battery charge and time left, from the [power service](power/README.md). It simulates the battery until the testbed's power board is wired |

If the model can't be reached during a power cut, a fallback pauses less important containers
without it. It only does what the policy allows without a person, so it does nothing in the default
`recommend` mode.

Every setting is in [configuration.md](docs/configuration.md).

## How it works

```mermaid
flowchart LR
    web[Web app] --> api
    bot[Discord bot] <--> api
    http[HTTP clients] --> api

    subgraph api[API process]
        monitor[Monitor and schedules] --> agent[Agent]
        agent --> policy{Policy}
    end

    agent -- looks --> cluster
    policy -- acts --> cluster
    agent <--> model[AI model]
    api <--> data[(data/)]

    subgraph cluster[Your cluster]
        docker[Docker]
        machines[Machines over SSH]
        metrics[Prometheus and Loki]
        other[Router, tailnet, power]
    end
```

There is one agent, and it runs in the API process. That process also holds the monitor, the
schedules and nearly all of the credentials. The web app and the Discord bot are clients of it.

Each conversation runs one question at a time, and people's questions go ahead of background work.
Alerts and unfinished work are stored in SQLite files under `data/`, so a restart delays them and
does not lose them. [architecture.md](docs/architecture.md) has the details.

## Security

- **It listens on the local machine only** until you change that. `WEB_HOST` opens the web app to
  your network. `API_HOST` does the same for the API, which refuses to start that way without an
  `API_KEY`.
- **The web app uses plain HTTP.** Reach it over Tailscale or put HTTPS in front of it, or passwords
  cross your network unencrypted.
- **The `api` container can control the whole host**, because it has the Docker socket. The policy
  limits the agent, not someone who breaks into that container.
- **What the agent reads goes to your AI model**, including log lines. It removes passwords, tokens and
  keys that it recognises first.
- **Give the bot its own key.** With `API_KEY` set, also set `BOT_API_KEY`. The bot can then stop all
  actions, but can't approve one or raise the mode.
- **Protect your own devices.** Set `PROTECTED_ADDRESSES` to the addresses you work from before you
  approve a block or an isolation. The default is the testbed's.

## Updating

```bash
git pull --autostash
docker compose up -d --build
```

`--autostash` keeps the mode you chose. It is saved in `policy.toml`, and a plain `git pull` can refuse
to update a file you have changed.

Back up `data/` first. It holds the conversations, the audit log, the schedules, the agent's notes and
the web app's users. [deployment.md](docs/deployment.md#persistence) shows how.

A server can also update itself: a timer deploys each new commit on `main` once its checks pass, and
goes back to the last good version if the new one doesn't start. See
[automatic deploys](docs/deployment.md#automatic-deploys).

## Development

```bash
uv sync && uv run pytest                              # the agent
cd web && npm install && npm run typecheck && npm test   # the web app
```

GitHub runs both on every pull request and every push to `main`.

| Path | What's in it |
|---|---|
| `src/agent/` | The agent: API, runtime, policy, tools and Discord bot |
| `web/` | The web app |
| `power/` | The power service |
| `policy.toml` | What the agent may do |
| `deploy/` | The automatic deploy |
| `tests/` | The Python tests |
| `eval/` | Questions about injected faults, to grade the agent's answers |
| `benchmark/` | A simulated cluster with faults and power cuts, to score any agent that runs one. 4 of the 16 planned tasks are built |

Both test sets use [Harbor](https://github.com/harbor-framework/harbor). See
[evaluation-plan.md](docs/evaluation-plan.md), and the notes at the top of
[`benchmark/build.py`](benchmark/build.py).

## Documentation

| Guide | Read it to |
|---|---|
| [usage.md](docs/usage.md) | Learn the Discord commands and what to expect back |
| [web.md](docs/web.md) | Find your way around the web app, its roles and sign-in |
| [configuration.md](docs/configuration.md) | Look up a setting |
| [deployment.md](docs/deployment.md) | Run it on a server, back it up and update it |
| [monitoring.md](docs/monitoring.md) | Set up alerts, reports and schedules |
| [api.md](docs/api.md) | Call it from your own code |
| [architecture.md](docs/architecture.md) | Understand how it works inside |
| [development.md](docs/development.md) | Change the code or add a tool |
| [power/README.md](power/README.md) | Run the power service |
| [plans/](docs/plans/) and [tool-plans/](docs/tool-plans/) | See the design decisions behind it |
