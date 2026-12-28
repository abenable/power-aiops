# Development

## Setup

```bash
uv sync                    # includes the dev group (pytest)
cp .env.example .env
uv run pytest              # 107 tests, ~5s
uv run power-aiops bot
```

Python 3.13+. Packaging is setuptools with `package-dir = {"" = "src"}`; the
console script `power-aiops = agent.__main__:main` is what makes `power-aiops bot` work.

## Layout

```
src/agent/
  __main__.py       CLI entry: `power-aiops bot` and `python -m agent bot`
  agent.py          the agent: one create_agent call, cached
  memory.py         SQLite checkpointer, thread_config
  normalize.py      separator-agnostic name matching, AmbiguousName
  config/settings.py  pydantic-settings, DB paths, provider env export
  tools/            read tools (docker, nodes, prometheus, loki) and actions.py
  policy.py         the operating policy: verdicts, PolicyMiddleware, audit log
  traces.py         runs and run_steps: model and tool calls, outcomes, online checks
  workflows/        investigate, report, nl: question in, answer out
  api.py            the HTTP API (optional second entry point)
  runtime.py        the run supervisor and the tick: monitor, schedules, fallback, delivery
  inbox.py          what waits for a run of the agent: alerts, due schedules, answers
  outbox.py         what the API has for Discord; the bot posts it
  bot/              slash commands, mentions, client; the monitor, digest and fallback the tick runs
  alerting/         Discord embeds for alerts and reports
  watchlist/        SQLite repository: watch list + event log
tests/              pytest suite
```

### Boundaries worth keeping

`agent.py` is the only place an agent is constructed. Workflows import
`get_agent()` rather than calling `create_agent` themselves.

Neither `agent.py` nor `memory.py` imports `agent.bot`. The agent knows nothing
about Discord, and the bot layer does the formatting.

`memory.py` is the only opener of `memory.db`. Anything else that wants
conversation state goes through `thread_config` and the agent.

## Tests

```bash
uv run pytest                      # the default suite
uv run pytest -m integration       # live LLM + Discord checks, excluded by default
uv run pytest tests/test_investigate.py -v
```

Integration tests hit real endpoints and are deselected by `addopts` in
`pyproject.toml`. There are two: the LLM endpoint and the Discord token.

### How the agent is faked

`tests/conftest.py` holds the shared seam. `use_fake_llm(monkeypatch, llm)`
patches `init_chat_model` in all three places it is bound: `agent.agent`, where
the client is built, plus `langchain.agents.factory` and
`langchain.agents.middleware.summarization` inside the library. The factory is
the seam rather than a client object, so a fake needs no provider wiring.

The fakes are there too: `QueueLLM` (replays a script), `FlatLLM` (answers at
once), `RecordingLLM` (captures what the model was handed), `DeadLLM` (fails),
`LoopLLM` (never stops calling tools, to drive the budget), `ToolsSeenLLM`
(records the tool names each model call was offered).

Settings load the nearest `.env`, and from a worktree under `agent/` that is
the checkout's own, model key included. So an autouse fixture gives every test
`DeadLLM` unless the test sets its own fake: a test that forgets one gets an
unreachable model, never the real one.

An autouse fixture points both SQLite paths at `tmp_path`, swaps the
checkpointer for an `InMemorySaver`, and resets the cached agent so each test
builds against its own saver and patched tools.

To swap a single tool, use `monkeypatch.setitem(agent_mod._TOOLS_BY_NAME, ...)`.
The dict exists for exactly that.

| File | Covers |
|---|---|
| `test_investigate.py` | Tool call then answer, no-tool answer, a raising tool fed back, the tool-call limit, LLM failure, the report template and its thread, thread isolation |
| `test_runtime.py` | The supervisor: resuming a cut-off run while an approval stays parked, stopping runs in flight, a stream client leaving while the run goes on and another rejoining it, the halt cancelling and refusing runs (queued ones too) and surviving a restart, the API lifespan, `set_goal` and its checks, the old fixed check retired, `stay_quiet` and where it is offered, `schedule_run`, the tick while halted, a due schedule queuing behind its thread's run, a resumed run keeping its kind, the ticker's two beats, that the bot builds no agent and that the API does not import discord.py. Steering: a second message waiting its turn, an interrupt and the cut-off call it answers, a person's question ahead of background work, the per-thread queue limit and hourly run limit (which an approval decision gets past), the retry of a run that raises (and that it asks the new question rather than resume the run it replaced), a caller told that someone else stopped its run, a halt lifted while its runs stop still reported as a halt, a halt landing during the startup resume, a Discord message on a thread paused for approval cutting off the held call, a rejoin following only the run in flight, a queued-only thread not called running, an incident on a long name getting a thread id the API accepts, a queued question and a queued resume surviving a restart, scrubbed stream events, a stream that cannot start saying why, `delegate` and its refusals, a web stream on a Discord thread answering there, and the thread stream and stop routes. Identity: a resumed run, a schedule and a delegated run keeping their actor and surface, a schedule firing as `service:power-aiops`, a channel run's edit narrowing a schedule, and an action a delegated run holds approved on its own thread with the answer reaching the parent. Traces: a resumed run scored over its whole turn, a resume that does not run an action a second time, and the stored question scrubbed |
| `test_always_on.py` | What keeps the agent working unattended: an event surviving a restart, a halt, a busy thread and a model that is down; retries and giving up; many alerts at once as one incident; approvals that expire or are replaced, and what the request names; the fallback standing in for an agent that is halted, out of calls or refused by the model; failed runs recorded as failed; what a shared channel, a report and the bot's key may not do; `/health`, the lock on the data, flapping, thinned checkpoints, `GET /schedules` |
| `test_memory.py` | `thread_config`, a thread surviving a closed connection, the memory files (a note read from another thread, a hand edit kept, the audit row of each write, the read-only org file, one file per person and none on a run without one, none in a shared Discord channel, the agent's notes reached only through `read_memory`), and the weekly dream (its schedule, its message without people's own notes, people's messages told apart from the runtime's, no post) |
| `test_monitor.py` | Baseline vs transition, the state surviving a restart, scope, pruning, endpoint probes, event logging, alerts on the outbox, a recovery noted only on the run its outage opened |
| `test_digest.py` | Daily/weekly bodies, downtime pairing, the weekly run's flap question, the digest schedules and their delivery, status snapshots |
| `test_api.py` | Every HTTP route (the halt's and the outbox's included, with who set it), the API-key gate, the actor and surface a request may claim, `local` only for a loopback call with no API key set, the watch list resolving names, and the 503-not-500 rule when Docker is down |
| `test_policy.py`, `test_conversations.py` | The operating policy and its gate, the audit log (actions tagged with the run's actor, and a run the halt or the cap ended), the web's `email (role)` and the bot's `discord:<name> (<id>)` read as the actor their runs carry, a shared Discord channel offered no action or network tool (and the read-only prompt) and refused one the model calls anyway, held actions in the stream, a client that still sends `tools` or `approval` refused, and Discord DMs, and their runs' audit rows, listed and readable only with `include_dm`; a thread id with a `/` served, followed and stopped, and an action held on an incident or a DM decided over HTTP as the run that paused |
| `test_alert_rules.py` | PromQL rule parsing, firing checks, the alert before the incident run, the stored cooldown |
| `test_docker_tools.py`, `test_services.py`, `test_normalize.py` | Tool behaviour, HTTP clients, name matching |
| `test_summarize.py`, `test_alerting.py`, `test_bot.py`, `test_nl.py`, `test_watchlist.py` | Discord formatting, embeds, posting the outbox through the API (answers as plain text), command wiring and slash commands going through the API, the bot's Compose service holding only the Discord settings and the API key, mentions queued through the API as the Discord user (DM or channel) with the answer on the outbox, the watch list |

## Conventions

- Comments explain why, not what. A comment earns its place by recording a
  constraint that is not visible in the code, such as a Discord limit, a
  provider quirk, or the bug that motivated a line.
- Prefer the framework's mechanism over a hand-rolled one. The middleware stack
  replaced a custom loop, budget, and trimmer.
- Every action goes through the policy. A new acting tool goes in
  `tools/actions.py`, with its reversibility in `ACTIONS`, so that
  `PolicyMiddleware` gates it. Nothing else may give the model a mutating call.

## Adding a tool

1. Write it in `agent/tools/<backend>.py` with `@tool` and a description that
   says when to use it and what to call first.
2. Add it to `ALL_TOOLS` in `agent/tools/__init__.py`.
3. Clamp anything unbounded: window, limit, tail.
4. Test it in `tests/test_docker_tools.py` or a sibling.

It is picked up automatically: `agent.py` builds its tool list from `ALL_TOOLS`.
