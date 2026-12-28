# power-aiops: the Power-Aware AIOps Agent

An operations agent for a small hybrid cluster running on unreliable power: Docker on a
controller, a few Raspberry Pis and a Jetson, with a battery behind them. It answers
questions about the cluster by looking at it (container state, logs, metrics, the
nodes, the battery), watches it without being asked, and takes a small set of actions
when the operating policy allows them. Marconi Lab's testbed is its first deployment.

People reach it through a Discord bot, a web app with sign-in, or an HTTP API. All
three talk to the same agent, which runs in one process, the API.

```
you         > @power-aiops why did the api container restart?
power-aiops > tool call: list_services()
              tool call: docker_status(container="api")
              tool call: query_loki_range(logql='{container="api"}', minutes=30)

              **What happened**: `api` restarted 12 minutes ago...
              **Likely cause**: OOM. The log shows `MemoryError` just before exit.
              **Next steps**: raise the container memory limit, or cap the batch size.
```

## Quick start

```bash
cp .env.example .env    # the LLM settings, BETTER_AUTH_SECRET, and DISCORD_BOT_TOKEN for the bot
docker compose up -d    # bot, api and web
docker compose exec web node .output/users.mjs add you@example.com "Your Name" --role admin
```

Then sign in at `http://127.0.0.1:3000`. Make the secret with
`openssl rand -base64 32`; the web app will not start without one. Without Discord,
start only `docker compose up -d api web`.

The API and the web app listen on loopback by default. `WEB_HOST` opens the web app to
the network, and everything there except the login page needs a signed-in user.
`API_HOST` does the same for the API, which refuses any address but loopback while
`API_KEY` is empty.

Without Docker:

```bash
uv sync
uv run power-aiops api    # the agent
uv run power-aiops bot    # optional, in a second shell
cd web && npm install && npm run dev
```

[deployment.md](docs/deployment.md) and [web.md](docs/web.md#running-it) cover the
details.

## How it fits together

```
Discord ──> bot ──┐
web app ──────────┼──> api ──> supervisor ──> one LangChain agent ──> tools
HTTP clients ─────┘     │                                             Docker, nodes over SSH,
                        │                                             Prometheus, Loki, router,
                        │                                             Tailscale, power service
                        └── the tick: monitor and schedules ──> outbox ──> bot posts to Discord
```

The API process holds the agent, its conversation memory (a SQLite checkpointer in
`data/memory.db`), the policy and every credential. The bot holds only the Discord token
and `API_KEY`, and sends everything to the API. The web app keeps its own small database
of the people who can sign in, and nothing else.

Every run goes through one supervisor (`src/agent/runtime.py`). A thread runs one
run at a time, and a second message waits for the first or interrupts it. At most
`MAX_CONCURRENT_RUNS` (2) run at once, and people's messages go before background work.
Each run records who it was for, such as `user:<email>` or `service:power-aiops`, and
which surface it came from. Each model call and tool call is logged in `runs` and
`run_steps`. See [architecture.md](docs/architecture.md).

## Talking to it

### Discord

DM it or `@mention` it in a channel and ask in plain English. It keeps the conversation
per channel, so follow-ups work. The same workflows are slash commands:

| Command | Does |
|---|---|
| `/investigate <question>` | Free-form investigation |
| `/status` | Container state right now, plus the configured endpoints |
| `/report <service>` | A structured incident report for one service |
| `/digest [daily\|weekly]` | The scheduled infrastructure report, on demand |
| `/containers`, `/watching`, `/watchlist` | What exists and what is being watched |
| `/watch`, `/unwatch` | Manage the container watch list |
| `/mode` | The autonomy mode now |
| `/stop` | Kill switch: stop every agent action (sets observe mode) |
| `/help` | The above, in Discord |

### The web app

A TanStack Start app in `web/`, behind a Better Auth sign-in with two roles. Operators
use every page, chat, and approve or deny held actions. Admins can also change the
mode, halt the agent and manage users.

| Page | What's there |
|---|---|
| Overview (`/`) | The mode, actions waiting for approval, recent actions and events |
| Chat (`/chat`, `/c/<thread>`) | Streamed answers with a card per tool call, approval of held actions, and the bot's commands |
| History (`/conversations`) | Every conversation the agent remembers, from the web, Discord or the API |
| Transcripts (`/transcripts/<thread>`) | One conversation laid out for review: tool calls, timings, tokens, raw JSON |
| Upcoming | What the agent will do next: waiting alerts, its goals, follow-ups and reports |
| Reports | The daily or weekly digest, and incident reports per container |
| Actions | The audit log, the mode, the policy's rules and the actions it allows |
| Nodes | Each machine, up or down, its Docker state over SSH and its Prometheus readings |
| Settings | Stop all actions; halt the agent (admins) |
| Users | Admins only: add people, set roles and passwords |

### The HTTP API

`POST /investigate` (and `/investigate/stream`), `/report`, the status, the watch list,
the policy mode, the halt, the audit log and the transcripts. See
[api.md](docs/api.md).

## What it does on its own

The API runs a tick. Every 5 seconds it checks the PromQL alert rules. Every 60 seconds
it checks the nodes, the watched containers, the HTTP endpoints and the log rules. When
something changes state (a container stops, an endpoint stops answering, a rule starts
firing, a node goes down), the alert goes to the `outbox` table without a model call,
and the bot posts it. Alerts still go out while the model is down. The tick then starts
an incident run that looks into the cause. What waits for a run is stored in an inbox, so a
restart, a halt or a model that is down delays it and does not lose it.

Timed work lives in the `schedules` table:

| Schedule | When | What it does |
|---|---|---|
| Daily and weekly digests | `REPORT_HOUR_UTC`, weekly on `WEEKLY_REPORT_WEEKDAY` | Reports the agent writes |
| Status snapshot | every `STATUS_INTERVAL_HOURS` (2) | Container state, no model call |
| Dream | every 7 days | The agent compacts the week into its memory file |
| Goals | as often as the agent chose, until it closes the goal | Checks on an outcome the agent decided to see through (`set_goal`) |
| The agent's own | whenever it asked | Follow-ups it set with `schedule_run` |

The agent keeps notes that outlast a conversation in Markdown files under
`data/memory/`: its own (`agent.md`), one per person, and an operator's file it can read
but not change (`org.md`). Only the operator's file is in the system prompt; it reads the
others through `read_memory`, and every write goes in the audit log. See
[monitoring.md](docs/monitoring.md) for the monitor and schedules, and
[architecture.md](docs/architecture.md#memory-files) for memory.

## Tools

A group is offered only when what it needs is configured, so the model never mistakes
a backend that was never set up for one that is down.

| Group | Tools | Offered when |
|---|---|---|
| Docker | `list_services`, `docker_status`, `docker_logs`, `unexpected_containers` | always |
| Nodes | `list_nodes`, `node_status`, `node_inspect`, `node_journal`, `read_node_file` | `NODES` is set |
| Prometheus | `query_prometheus`, `query_prometheus_range`, `list_metric_names`, `get_label_values` | `PROMETHEUS_URL` is set |
| Loki | `query_loki`, `query_loki_range`, `get_loki_label_values`, `ssh_logins`, `privilege_events` | `LOKI_URL` is set |
| Network | `network_status`, `interface_status`, `path_check`, `tailnet_status`, `tailnet_devices`, `router_view` | each at the level `ROUTER_ACCESS` or `TAILNET_ACCESS` allows |
| Power | `get_power_state`, `estimate_runtime` | `POWER_URL` is set |
| Its own work | `schedule_run`, `set_goal`, `delegate`, `stay_quiet` | always; `stay_quiet` only on goal checks and the agent's own schedules |
| Memory | `read_memory`, `write_memory`, `search_incidents` | always; `write_memory` not in a shared Discord channel |
| Actions | below | the mode is above observe |

With `NODES` set, the agent reaches each node's Docker over SSH and names containers
`node/container`.

## Actions and the operating policy

`policy.toml` sets the mode, and `src/agent/policy.py` checks every action against it
before the action runs, so the model cannot talk its way past it.

| Mode | What happens |
|---|---|
| `observe` | No action runs; the agent reports and recommends |
| `recommend` | Every action waits for an operator's approval. The shipped default |
| `confirm` | Reversible actions run; irreversible ones wait for approval |
| `self-heal` | Actions run; an irreversible one skips approval only if a rule names it |

The actions:

- containers: `restart_container`, `stop_container` and `start_container`
  (irreversible), `pause_container`, `unpause_container` and `set_cpu_limit`
  (reversible);
- power (reversible): `set_node_power_cap` puts a Jetson in its 5 W mode or caps a
  Pi's CPU clock; `shed_load` and `restore_load` pause and resume the containers
  labelled `power-aiops.criticality=sheddable` (or `deferrable`) to cut the draw on
  battery. The power service behind them ([power/README.md](power/README.md)) runs a
  simulated battery until the power board is wired;
- network: `router_block_address`, `router_unblock_address`,
  `tailnet_deauthorize_device` and `tailnet_authorize_device`. These are offered only at
  write access and always wait for a person.

Rules in `policy.toml` match an action and a target by pattern; the first match wins,
and no rule goes above the mode. The shipped rules keep the agent off its own containers
(`bot`, `api`, `web`) and the monitoring it depends on, and an incident may start at
most 3 actions (putting back what was paused is not counted). A held action waits for Approve or Deny in the web chat or the
conversation's transcript. In a shared Discord channel the agent gets no action and no
network tool, since nobody there is one operator. Every request, decision and action
goes in the `audit` table with the person it was for.

Before an action nobody asked for, the agent diagnoses the problem three separate times; unless
two agree, the action waits for a person whatever the mode. A container or power action is
checked after the run. If the incident is not over within 5 minutes (10 for an action that can be
undone), an alert goes out, the action is undone if the policy lets the undo run unasked, and the
agent diagnoses again. See [Before and after an action](docs/architecture.md#before-and-after-an-action).

The mode can be changed on the web's Actions page (admins), with `PUT /policy/mode`, or
by editing the file, and takes effect at the agent's next step. To stop the agent:

- **Stop all actions** in Settings, or `/stop` on Discord, sets observe mode. The agent
  keeps answering but takes no action, and only an admin can raise the mode again.
- **Halt the agent** in Settings (admins, `POST /halt`) cancels every run in flight and
  refuses new ones. It leaves the mode as it was, so stop all actions too if the agent
  should not act once the halt is lifted.
- `MAX_MODEL_CALLS_PER_HOUR` (120) caps the model calls of all runs together.
- If the API is down, `docker compose stop bot api` stops everything.

See [architecture.md](docs/architecture.md#actions-and-the-operating-policy).

## Deploying

The deploy host runs the same Compose stack, plus the `power` profile on the
controller. GitHub Actions tests every pull request and every push to `main`. A systemd
timer on the host (`deploy/`) fast-forwards to each new commit on `main` once its checks
pass, rebuilds, checks `/health`, and rolls back if anything fails. It posts the result
to the Discord alert channel. See
[deployment.md](docs/deployment.md#automatic-deploys).

## Evaluation

`eval/` is a [Harbor](https://github.com/harbor-framework/harbor) dataset, built here
because the public SRE benchmarks target Kubernetes. Scenarios in
`eval/scenarios.toml` become tasks: each starts a small lab in Docker-in-Docker, injects
a fault, runs the agent against it and grades the answer. The mitigation tasks are
graded by the lab's end state and the audit log. See [evaluation-plan.md](docs/evaluation-plan.md).

## Benchmark

`benchmark/` is the project's benchmark for agents that operate a cluster on limited power, also in Harbor's
format. `eval/` asks this agent questions; the benchmark asks nothing. It starts a simulated cluster (three Pis, a
Jetson, a controller and a cloud VM, seen through Docker, Prometheus, Loki and the power service), injects a fault or
power event at a time the agent is not told, and scores what the agent notices, says and does from the cluster's own
record. Any agent Harbor can run can take it.

| Part | What it is |
|---|---|
| `tasks.toml`, `catalogue/`, `cluster.toml` | The tasks, one file per event, and the cluster |
| `build.py` | Builds the Harbor tasks into `benchmark/tasks/`; its docstring has the commands |
| `cluster/` | The simulated cluster |
| `score.py`, `analyze.py` | One run's score, and the table over many |
| `solution/` | The reference solution. It must pass every task, and `NoAgent` must pass none |
| `agents.py`, `run_agent.py` | Running with no agent, and running this repository's agent |

Built so far are tasks 1, 6, 7 (as two) and 10 of the 16 planned. Results from the simulated cluster check the
benchmark and compare agents on it; its watts are estimates until the real nodes are measured. Harbor sends usage
statistics to its makers unless `HARBOR_TELEMETRY=off` is set.

## Repository layout

```
src/agent/     the agent: api.py, runtime.py, agent.py, policy.py, tools/, workflows/, bot/
web/           the web app
power/         the power service: mains, battery and relays
eval/          the Harbor evaluation
benchmark/     the benchmark: power events and faults in a simulated cluster
deploy/        the auto-deploy script and its systemd units
tests/         pytest (uv run pytest)
docs/          the guides below
policy.toml    the operating policy
```

## Documentation

| Guide | What's in it |
|---|---|
| [architecture.md](docs/architecture.md) | The agent, the runtime, who a run is for, memory, the policy, the halt, traces |
| [configuration.md](docs/configuration.md) | Every environment variable |
| [deployment.md](docs/deployment.md) | Docker Compose, other nodes, backups, automatic deploys |
| [usage.md](docs/usage.md) | Commands and how to talk to it |
| [web.md](docs/web.md) | The web app: pages, sign-in and roles, running and deploying it |
| [api.md](docs/api.md) | The HTTP API: routes, authentication, status codes |
| [monitoring.md](docs/monitoring.md) | Alerts, the watch list, schedules, goals, the dream |
| [development.md](docs/development.md) | Layout, tests, conventions, adding a tool |
| [evaluation-plan.md](docs/evaluation-plan.md) | The Harbor evaluation |
| [power/README.md](power/README.md) | The power service |
| [plans/](docs/plans/) and [tool-plans/](docs/tool-plans/) | Design plans: the persistent runtime, and node, power, network and security tools |

## Requirements

Python 3.13+ with [uv](https://docs.astral.sh/uv/), Node 24 for the web app (the image
builds it), Docker, and an LLM: any OpenAI-compatible endpoint (LiteLLM, Ollama, vLLM,
llama.cpp) or a Google Gemini API key. The bot needs a Discord bot token. Prometheus,
Loki, the other nodes, the router, Tailscale and the power service are all optional.
