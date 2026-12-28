# Architecture

## The shape of it

```
Discord                                    web app
  │  slash command, DM, or @mention          │  chat
  ▼                                          │
agent/bot/   slash.py · nl.py · client.py    │
  │  HTTP to 127.0.0.1:API_PORT              │  HTTP
  ▼                                          ▼
agent/api.py        POST /investigate · /investigate/stream · /report
  │
  ▼
agent/workflows/    investigate.py · report.py
  │  question + thread_id
  ▼
agent/runtime.py    the supervisor: every run starts here
  │
  ▼
agent/agent.py      ONE create_agent instance ── agent/tools/  (reads; actions gated by agent/policy.py)
  │                                          └── agent/memory.py (SQLite checkpointer)
  ▼
answer, Discord-formatted
```

Running alongside, unprompted, in the same API process:

```
agent/runtime.py  the tick
  │  every 5 s:      PromQL rules and power events (agent/bot/monitor.py), outage fallback (agent/bot/fallback.py)
  │  every 60 s:     nodes, containers, endpoints, log rules, then due schedules
  ├─> outbox ──> the bot posts: alerts, status, digests, incident and follow-up replies
  └─> inbox ──> supervisor.submit: incident:<name>, digest:daily|weekly, dream, agent goals and follow-ups
```

The agent runs in one process, `power-aiops api` ([api.md](api.md)). Compose
runs it alongside the bot, bound to loopback. The bot is a client of the API:
a mention, `/investigate` or `/report` is a request to `POST /investigate` or
`POST /report` with the Discord user as the actor, `/stop` is a
`PUT /policy/mode`, and the other slash commands read or change the watch list,
the status and the digests through their routes. The bot never builds the
agent, opens a database or holds a cluster credential. The monitor, the
schedules and the outage fallback run in the API's tick, which writes what
Discord should see to the `outbox` table. The bot reads it through
`GET /outbox` every 2 seconds and posts it. The API process
never imports discord.py. Alerts reach the outbox with no model call, so an
alert still goes out when the model is down.

## The agent

`src/agent/agent.py` is the whole agent: one `create_agent` call, built once
and cached.

```python
create_agent(
    model=init_chat_model(settings.model_id, timeout=_LLM_TIMEOUT),   # 30s
    tools=[_TOOLS_BY_NAME[t.name] for t in configured_tools()],
    system_prompt=_SYSTEM_PROMPT,            # the power-aiops persona
    middleware=[
        model_down,                          # a model that stays down fails the run
        ModelRetryMiddleware(max_retries=2, on_failure="error"),
        ToolCallLimitMiddleware(run_limit=settings.max_tool_steps, exit_behavior="end"),
        brake,                               # the halt and the hourly model-call cap
        bind_by_run,                         # stay_quiet; nothing that acts in a shared channel or a report
        ToolRetryMiddleware(max_retries=1),
        ToolErrorMiddleware(aon_error=_tool_error),
        Summarizer(model=init_chat_model(...), ...),
    ],
    checkpointer=saver,
)
```

This is the documented LangChain v1 entry point. The tool-calling cycle, the
budget, error recovery, and context compression all come from the framework
rather than from code in this repository.

`get_agent()` caches that instance, keyed on checkpointer identity, and every
workflow shares it. Adding a workflow means writing a new prompt, not building
a second agent. Only the API process calls `get_agent()`.

### The middleware

| Middleware | What it does |
|---|---|
| `ModelRetryMiddleware`, `model_down` | Retries a failed model call up to twice. A run that exhausts the retries fails with `Model call failed after 3 attempts`. That is not an answer: it is not kept as an incident's finding, and what the run was for is tried again later (see [The inbox](#the-inbox)). |
| `ToolCallLimitMiddleware` | Caps a run at `MAX_TOOL_STEPS` **tool calls**. The call that would exceed it is not executed, nor are its siblings on the same message; the run ends with an explanation. |
| `brake` (`agent/policy.py`) | Before each model call, ends the run with a fixed sentence if the agent is halted or has made `MAX_MODEL_CALLS_PER_HOUR` calls in the last hour. Otherwise it logs the call as a `model` row in `run_steps`, which is what the cap counts. A call it stops is logged too, with the rule `halt` or `spend`, and does not count, and the audit gets an `ended` row for the run with that rule as its action. It runs before the summarizer, so a halt stops that call too. The summarizer's calls are logged with the rule `summary`, so the next check counts them. `ModelRetryMiddleware`'s retries skip the check, but `trace` logs them, so they count from the next check on. |
| `bind_by_run` (`agent/agent.py`) | Before each model call, narrows the tool list from the run's config. `stay_quiet` stays only on a goal check or a run of the agent's own schedule (the runtime puts that kind in the config). On the `discord-channel` surface it also takes out every action, every network tool and `write_memory`; on the threads of the digests and the dream, every action and `delegate`. See [Who a run is for](#who-a-run-is-for). |
| `trace` (`agent/traces.py`) | Wraps each model call, inside the retries and inside `bind_by_run`, and fills in the brake's row: the tools the call was offered, the token counts the response reports, the latency, and the error if the call raised. A retry gets a row of its own. See [Traces](#traces). |
| `ToolRetryMiddleware` | Retries a raising tool once before the error is handed on. Covers the transient case — a backend that refuses one connection and answers the next. |
| `ToolErrorMiddleware` | A tool still raising after its retry becomes a `ToolMessage` the model can read and react to, instead of an exception that kills the turn. |
| `Summarizer` (`SummarizationMiddleware`) | When the thread passes `MAX_CONTEXT_TOKENS`, older turns are replaced by a summary. That happens in the checkpoint itself, so stored history stays bounded. Runs on `LLM_SUMMARIZER_MODEL` if set. |

### The model

`settings.model_id` is a `provider:model` string, either `openai:...` or
`google_genai:...`, which `init_chat_model` resolves into a client. Building the
client here rather than passing the string to `create_agent` is what makes a
request `timeout` reachable; it is set to 30s for both the answering model and
the summarizer. `temperature` is left at the provider default.

Credentials and endpoint still travel through the environment rather than
through arguments. `settings._export_provider_env()` publishes
`OPENAI_API_BASE`, `OPENAI_API_KEY`, and `GOOGLE_API_KEY` at import, which is
what points a `provider:model` string at a self-hosted endpoint.

A run has no wall-clock cap. Each model call times out at 30s,
`ModelRetryMiddleware` retries a failed call twice, and `ToolCallLimitMiddleware`
ends the run at `MAX_TOOL_STEPS` tool calls. Work that needs more than one run
continues on the same thread at the next run.

## The runtime

`src/agent/runtime.py` holds the run supervisor, started and stopped by the
API's lifespan. Every run of the agent starts in `supervisor.submit()`:
`investigate()` submits a run and waits for it, `POST /investigate/stream`
submits one and relays its events, a Discord message submits one and returns,
and `drain()` and `delegate` submit background runs.

One process holds the data. `Supervisor.start()` takes a lock on
`data/agent.lock`, and a second API on the same data waits 15 seconds for the
first to finish stopping and then exits with an error. Two would run every
schedule and incident twice. The system frees the lock of a process that died.

### The inbox

`agent/inbox.py` keeps what is waiting for the agent in the `inbox` table in
`agent.db`: alerts, power events, due schedules, actions that did not work, and
the answers of delegated runs. An event is stored before anything runs on it,
in the same transaction as the change it comes from (the monitor's new state, a
schedule moved on, a check settled), and is `done` only once its run has ended.
So a restart, a halt, a busy thread or an unreachable model delays an event and
does not lose it. Each event has a key from its source, so one stored twice is
one row. Events that are over are kept for 30 days.

`drain()` starts the runs: after each tick and poll, and whenever a run ends. A
free thread gets one run with everything that waits for it. An event waits when

- the agent is halted, until the halt is lifted;
- its thread has a run going or waiting;
- its thread holds an action for a person, for up to
  `APPROVAL_EXPIRES_MINUTES`, since a new run there would withdraw the request
  (a power cut does not wait);
- its thread has had `MAX_RUNS_PER_THREAD_PER_HOUR` runs: tried again every 10
  minutes.

A run that fails, or that the hourly model-call cap ends, puts its events back.
They are tried again after 1, 5, 15 and 60 minutes. The first failure is posted
and says it will be tried again, the ones between are only logged, and after the
fifth the post says a person has to look. A digest is not tried again, since its
lists went out without the model. A run that starts on an event more than 5
minutes old is told since when it has waited, so it checks first what still
holds.

A person's question does not go through the inbox. The API answers that caller
at once, and the run's own row keeps the question across a restart.

### The queue

`submit()` queues the run and returns a future that settles when it ends. A
thread has one run at a time: a second message on a busy thread waits until
the first run ends, then runs on its checkpoint. At most `MAX_CONCURRENT_RUNS`
runs (default 2) are in flight across all threads. When a slot frees, the
supervisor starts an `interactive` run first (a Discord message, a slash
command, the web chat, an API call), then a `background` one (digests,
incidents, agent goals and follow-ups, delegated runs and their answers),
oldest first within each. A person's message waits for a free slot but never
behind background work that came earlier. A thread takes at most
`MAX_QUEUED` (5) waiting runs, and at most `MAX_RUNS_PER_THREAD_PER_HOUR`
(default 20) runs started with a new message in the last hour, counted from its
`runs` rows. Past either one `submit()` raises `Busy`, so one channel cannot
fill the queue or use up the hourly model-call cap that
incidents, digests and goal checks share. An approval decision carries on a run that was
already counted, so only the queue limit applies to it, and a startup resume
skips both. An event whose run is refused stays in [the inbox](#the-inbox).

A person who sends several messages on Discord while the first still waits its
turn gets one run on all of them (`Supervisor.join()`), up to 8000 characters.

With `interrupt` the new run goes to the front of its thread's queue and the
run in flight there is cancelled. It keeps its last checkpoint, and the new
message is the next run on it. A tool call that had already run is not undone.
A call the cancel cut off has no result in the checkpoint, so the next run
first gives it one saying it was cut off and may or may not have run; the
model never sees a tool call without a result. The same applies after the web's
Stop and after a halt. A call that was waiting for approval gets one saying it
did not run, and the audit logs it as `superseded`. Cancelling the future (a caller that stops waiting, as
`investigate()` does when its own task is cancelled) cancels the run. When
a halt, the web's Stop or another client's interrupt stops the run,
`investigate()` returns the halt sentence or a line saying the run was stopped.
The supervisor records which one when it cancels the run, and passes it as the
future's cancel message, so a halt lifted before the run has finished stopping
still reads as a halt.

A run that raises is retried once, then marked failed; one whose model stayed
down is marked failed at once. If the first attempt
wrote a checkpoint, the retry goes on from the last one; if not, it sends the
run's message again, so it never resumes a cut-off run that the message
replaced. The middleware has already retried the model call and the read tools
inside the run, so this catches what escapes them, such as a database error.
A retry from a checkpoint can run a read again whose result was never saved,
as a resume after a crash can, but never an action. The audit's `started` row
for an action is written before it runs, so when a resumed or retried run
reaches a call that already has one, `PolicyMiddleware` does not run it again.
The model gets a tool result saying the earlier attempt may or may not have
taken effect and that it should check the state before calling it again.
A cancel logs the action as `failed` when it cuts it off. A hard stop (a power
cut, a killed process) logs nothing, so the skip logs that `failed` row then.

### Runs and their events

Each run has a row in `runs` in `agent.db`: thread, priority, status
(`queued`, `running`, `done`, `failed`, `cancelled`, or `restarted` when a
later start picked it up), actor, surface, `agent_id`, `agent_env`, kind,
parent run, and the question it started with, scrubbed as the audit is (so a
question asked again after a restart is the scrubbed text). The rows stay after
the run ends.

Everything a run streams goes to `run_events`: `token` (answer text, gathered
for a quarter of a second per row rather than a row per token), `tool_call`,
`tool_result`, `approval_required`, `error`, and a last `done` with the run's
status. A cancelled run also gets an `error` saying why (stopped, or halted, as recorded at the cancel).
Event data goes through `scrub()` before it is stored, as the audit and the
transcripts do. Rows older than a day are deleted. The stream belongs to the thread, not to an
HTTP response: a web client that disconnects ends its response and the run goes
on. `GET /threads/{thread_id}/stream` replays a thread's events and follows new
ones, so the same tab after a reload, or another device, sees the run in flight
from its start (`Supervisor.follow()`). That rejoin follows the run in flight
only, until its `done`: a run dropped from the queue meanwhile does not show
up in it as an error. A run that is only queued is not in flight, so
`GET /threads/{thread_id}` does not call the thread `running` and there is
nothing to rejoin yet. `DELETE /threads/{thread_id}/run` (the web's Stop) cancels it.

### Traces

`agent/traces.py` keeps the record of what each run did, in `agent.db`.
`read_thread()` shows one conversation; these tables answer questions across
threads, as SQL. `LANGSMITH_TRACING` stays off.

`run_steps` has a row for every model call and every tool call, with the run
and the thread it belongs to and the time. A model row comes from `brake` and
`trace`: the model id, the tools offered (a JSON list), input and output
tokens, latency in milliseconds, and a status of `done`, `error`,
`cancelled`, or `refused` with the rule `halt` or `spend`. `PolicyMiddleware`
writes a tool row for every call, read or action: the tool, its arguments,
its status (`done`, `error`, `refused`, `cancelled`, or `skipped` for an
action a resumed run did not run a second time), and the first 2000
characters of its result. For an action, `rule` is the reason `decide()`
gave; for a tool the surface leaves out, the surface's reason. Arguments and
results go through `scrub()` first. A call the operator rejected never runs,
so it has no tool row. The rejection is in the audit and on the run.

A run's `outcome` is text added after the fact, each note once:

- When the monitor sees a target come back, `recovered: ...` goes on the
  latest run on `incident:<name>` from the last day that started at or after
  the down transition this up ends. A run about an earlier outage gets nothing.
- When the outage fallback undoes a step, `undone by the outage fallback: ...`
  goes on the same kind of run for each container or node the undo put back,
  as each one comes back (a restore that resumes only some containers notes
  those, and the rest when a retry resumes them). The target must still be
  down, and the run must have started at or after that down. A paused
  container is down to the monitor, so a shed container's run gets the note.
  A capped node is not, so its undo goes on no run.
- When an action is checked, `worked: ...` or `did not work: ...` goes on the run
  that took it. See [Before and after an action](#before-and-after-an-action).
- When a run ends, each rejection the audit logged while it ran is copied
  onto it as `rejected ... by <who>`. That is the run that carried the
  decision, which resumed the one that asked.

When a run ends on its own (`done` or `failed`), the supervisor scores it with
the eval's grader, `eval/grade.py`, and stores the checks that need no lab on
its row: `format`, `errored`, `valid_tools` and `tool_calls`. It scores the
whole turn, as the offline grader does: the calls are the tool calls since the
last person's message in the thread (the grader's own `this_turn_calls`), and
the tools it may call are the ones offered to the model calls of the turn's
runs. The turn is the run and the runs before it on its thread back to the
last one that started with a message, so a run that resumed another (after an
approval or a restart) also counts the reads made before the pause. Only an incident run has to end with **Likely Cause** and **Recommended
Action**. A failed run is `errored`. A run that called `stay_quiet` answered
by posting nothing, so it is scored as answered whatever its last message
says. A run that paused for approval is scored, with its whole turn, when the
run that resumes it ends, and a cancelled run is not scored. The
image copies `eval/grade.py` beside `src/` for this. A scoring error is
logged and leaves the run as it was. So is a trace write that fails: the call
it records has already happened, and raising would make a retry run it again.
The dream reads the outcomes ([monitoring.md](monitoring.md#the-dream)).

The error rate by surface and environment, for example:

```sql
SELECT surface, agent_env, AVG(errored), COUNT(*) FROM runs
WHERE errored IS NOT NULL GROUP BY surface, agent_env;
```

`python eval/build_tasks.py --runs data/agent.db` turns failed runs into
Harbor tasks; see [evaluation-plan.md](evaluation-plan.md#live-failures).

### Restarts

On shutdown the supervisor cancels the runs in flight and leaves their rows
`running`, sets the queued ones aside as `queued`, and closes the checkpointer.
On startup it reads those rows. A thread whose last checkpoint still has work
to do and no interrupt is resumed from that checkpoint, for the same actor on
the same surface. That includes a resume that was still queued when the process
stopped again. A queued question is asked again, after the resumed run on its
thread. A thread paused for the operator's approval stays paused until the web
sends the decision. A run a person stopped is not resumed. If a halt lands
while the supervisor is resuming, it stops there and marks the rows it has not
resumed `cancelled`, like the runs the halt cancelled, so a later start does
not resume them.
A read the shutdown cut off runs again; an action does not (see
[The queue](#the-queue)).

A run whose graph had ended when the process went down is not run again. What it
had not done yet is: its post, its score, and its answer to the run that
delegated it. Its post carries the run's id as a key, so it goes out once. A
question that had only just started, with nothing stored yet, is asked again.
The events of a run that does not come back wait in the inbox for a new one.

### Delivery

A run the tick started carries its kind in the config (`incident`, `digest`,
`goal`, `dream` or `agent`), and its row keeps it, so a resumed run keeps
it too. A Discord message runs as kind `chat`, and so does a web stream on a
Discord channel's thread. When such a run ends, the supervisor puts its reply
on the outbox for the channel its thread belongs to: `incident:` threads to the
incident channel, the digests to the reports channel, a Discord
channel's own thread back to that channel (a `chat` reply as plain text, the
rest as embeds). The dream posts nothing. A goal check or follow-up run that
called `stay_quiet` posts nothing. A run that failed posts the error instead, and
whether it will be tried again. A run that pauses for approval posts what it
holds, on which target, where to approve it and by when. The web's decision
resumes it with the kind on its row, so its answer goes out as the paused run's
would have, and the web shows it too. A halt that stops `chat` runs, in flight or
queued, posts the halt sentence once in each of their channels. Any other run
answers whoever waits on it, or the clients following its thread.

### Delegated runs

`delegate(task)` is a tool on the same agent. It starts a background run on
the thread `bg:<parent>:<n>` (a parent id over 90 characters is cut and given a
hash, so the child's id still fits the 100 the API and the web accept) with
`task` as its question and returns that
thread id at once; the conversation does not wait. When the child ends, the
supervisor puts an event in the inbox for a background run on the parent thread, whose message carries
the child's answer. That run has the parent run's kind, actor and surface, so a
Discord or incident conversation gets the follow-up where it lives. A delegated
run cannot delegate again, and `delegate` refuses while the agent is halted.
The child runs for the parent's actor on the parent's surface, so a shared
channel's child has no action either. It asks only where the policy says. The
web opens a web chat's child (`bg:web-<id>:<n>`) as a chat, so a person
approves or rejects an action it holds there, and the run that decision
resumes still sends its answer back to the parent conversation. Any other
child's held action is decided on its transcript page, with the same result.

### Who a run is for

Every run's config carries `actor`, `surface`, `agent_id` (`power-aiops`) and
`agent_env` (the `AGENT_ENV` setting, `production` by default), from
`thread_config()`, and its row in `runs` keeps them.

| Actor | Who |
|---|---|
| `user:discord:<id>` | The Discord user who sent the message or slash command. |
| `user:<email>` | The person signed in to the web app; the web server sets it from the session. |
| `service:power-aiops` | Nobody: digests, incidents, the dream, every goal and schedule the agent set (even one a person asked for), and the outage fallback's actions. |
| `local` | A loopback caller of the API that named no one while `API_KEY` is unset: someone at this machine, a script, the eval, a `curl`. |
| `anonymous` | Any other caller of the API that named no one. It is not a person, so its runs have no user memory. |

The surface is `discord-dm`, `discord-channel`, `web`, `api` or `schedule`.
The bot sends the actor and the surface it read from the message, and the web
server sends `web`. The API takes them from the request body and trusts them
as far as it trusts the API key, as it trusts `X-Operator`; a client cannot
claim the service actor, `local` or the `schedule` surface. `X-Operator` stays
the audit's "by" on a decision and is not the run's actor. A decision resumes
the paused run as that run, with the actor and surface on its row: approving an
incident's restart does not make the incident run the approver's, and a held
call on a shared channel's thread stays refused. The audit's `actor`
column stores the web's `email (role)` as `user:<email>` and the bot's
`discord:<name> (<id>)` as `user:discord:<id>`, so a person's decisions and
their runs' actions carry the same name.

A shared Discord channel is not one operator, so a run on `discord-channel`
gets no action, no network tool and no `write_memory`: a note written there would
be read later by runs that can act. The digests and the dream read a week of logs
and chat, so no run on their threads gets an action or `delegate`. `bind_by_run` leaves these out of the tool
list, and `PolicyMiddleware` refuses a call to one anyway, since the graph runs
any tool it holds by name. A refused action is logged. The system prompt is
built from the tools the run is offered, so a channel run gets the read-only
prompt. Its user memory is refused too, since a person's notes may come from
their DMs and the reply posts for everyone in the channel. Every other surface
has the same tools, and the policy alone decides what runs, asks or is refused.
A schedule set in a shared channel fires as the service but keeps the
`discord-channel` surface, so it gets no action either. A channel run that edits
a schedule on its thread narrows that row to `discord-channel` as well, so a row
another surface made never fires with more than its last editor had. A delegated
run and the answer it sends back keep the parent run's actor and surface.

The agent's own audit rows (`asked`, `refused`, `started`, `done`, `failed`)
carry the run's actor, so an action shows whom it was for, while the
`approved` and `rejected` rows name who decided. Every action still uses the
agent's Docker socket and SSH key, whoever the actor is.

### The tick

`Supervisor.start()` also seeds the schedules and starts one tick task,
`ticker()`. Every 5 seconds it runs the PromQL rules and the outage fallback,
side by side, so a Prometheus that hangs does not hold up the fallback.
Every `MONITOR_INTERVAL_SECONDS` it starts the slower polls (nodes, containers,
endpoints, log rules) and then the due schedules in the background, at most one
at a time, so a probe that hangs does not hold up the 5-second beat.
The slower beat also checks actions, closes requests for approval whose time is
over, and once a day thins old conversations. An error in one round is logged and
the next goes on. `ailing()` says when the tick has ended, has not come round for
5 minutes, or a poll has not finished in 15 minutes over its interval. `GET /health` then answers `503`, and
the bot, which reads the same from `GET /outbox`, logs an error to the log channel.
`Supervisor.stop()` cancels the tick first. The polls, the schedules table, incidents
and the outbox are described in [monitoring.md](monitoring.md).

### The halt

`POST /halt` stops the agent itself, not only its actions. `Supervisor.halt()`
stores the halt in the `halt` table in `agent.db`, then drops the queued runs
and cancels every run in flight. A run cancelled this way is marked
`cancelled`, so it is not resumed, and its thread keeps its last checkpoint. While halted, `submit()`
refuses every run: `investigate()` and the stream answer with the halt sentence
instead, and an approval waiting in the web chat cannot be sent until the halt
is lifted. The `brake` hook reads the same flag before every model call, so a
run that starts in the gap between the flag and the cancel ends at its next
call. On startup a halted supervisor resumes nothing, though a run that had ended still
gets its post and its record. An action the cancel cut
off is logged as `failed`, since it may already have run.

`policy.halted()` is the one check. `drain()` calls it before it starts any
run, so what comes in while halted waits in the inbox: alerts, due schedules (one
firing each), a delegated run's answer, and what the runs the halt cancelled were
for. They get their runs once the halt is lifted. The monitor
still stores each transition and posts its alert, and the status clock still
posts. `delegate` refuses. The halt also drops every queued run; a person's question it
drops is not asked again. The halt leaves the mode alone,
and observe mode is still the brake on actions: `PUT /policy/mode` to observe
(the web's **Stop all actions**, Discord's `/stop`) stops actions and leaves
the agent answering, while the halt stops it answering and leaves the mode as
it was. The outage fallback also keeps running unless the mode is observe: it
calls no model, and it stands in for the agent the halt stopped. To stop every
action, set observe as well. `DELETE /halt` lifts the halt. Both are in the audit log,
with who did it, and so is each run the `brake` ended (event `ended`, action
`halt` or `spend`, with the run's actor).

### Goals

The agent sets its own goals with `set_goal`, at most one per thread, and is run
again on that thread at the interval it chose until it closes the goal. Nothing
sets one for it. See [monitoring.md](monitoring.md#goals).

## Memory

`src/agent/memory.py` owns an `AsyncSqliteSaver` on `data/memory.db` and
nothing outside that module opens the file. One connection, so a watch-list write can never
hold a lock the agent is waiting on.

There is one thread per Discord channel or DM, keyed by `thread_id`. Ask a
follow-up in the same channel and the earlier turn is there; ask in another
channel and it is not. The checkpoints are conversation state. What the agent
learned and wants on another thread goes in the memory files below.

Threads survive a restart. The saver is opened inside an `AsyncExitStack`
held for the life of the API process, and `close_memory()` has to run before the
loop ends, or aiosqlite's worker thread hangs the process at exit; the
supervisor's `stop()` runs it. Long threads stay bounded because
`SummarizationMiddleware` compresses them in place.

Every step of a run stores the whole conversation again, so the file grows much
faster than what is said in it. Once a day `thin_soon()` drops the steps older than
`CHECKPOINT_KEEP_DAYS` (7) that nothing reads any more. It keeps each
conversation's last step, each run's first and last, and any step that holds a
message a later summary replaced, so a transcript loses no message; a message of
an old run is dated by its run. The freed space is reused, so the file stops
growing but does not shrink. It works on its own connection in short
transactions, one conversation each.

`thread_config(thread_id, actor=..., surface=...)` returns
`{"configurable": {"thread_id", "actor", "surface", "agent_id", "agent_env"}}`;
the thread id is the only handle on a conversation. There is deliberately no external API to
read or delete a stored thread.

### Memory files

Notes that outlast a thread are markdown files under `data/memory/`, one
`## key` section per note, so a person can open and correct them:

| File | Whose | Written by |
|---|---|---|
| `agent.md` | the agent's notes on the lab | `write_memory` (scope `agent`), on any run and in the weekly dream |
| `users/{actor}.md` | the person on the run | `write_memory` (scope `user`) |
| `org.md` | the operator's | a person only; `write_memory` refuses it |

A missing file is created empty on first use. `read_memory` reads a scope's
whole file or one key; `write_memory` replaces one key's note, or removes it
when the text is empty, and leaves the rest of the file as it is, hand edits
included. A note is at most 900 characters, so the new note and the old one both
fit in its audit row, and it may not hold a `## ` line, which would start another
note. The key and the note go through `scrub()` first.
User memory is keyed on the run's `actor` (see
[Who a run is for](#who-a-run-is-for)); the file name is the actor
percent-encoded, so two actors never share a file. On a service run, or one for
`anonymous`, the tool says there is no person on the run. A `local` caller uses
`users/local.md`. On a shared Discord channel the user scope is refused. Each write is an audit row (event
`memory`) with the new note and the old one, written in the same transaction as
the file, so an admin can see what changed. On a shared Discord channel
`write_memory` is not offered.

`org.md` is in the system prompt of every run, from its next model call, up to 4000
characters: only a person can write it. The agent's own notes and the notes on
people are not. The model reads those only by
calling `read_memory`, so a line copied from a log into a note is one tool
result it weighs, not an instruction to every run. The weekly dream compacts the week into `agent.md`
(see [monitoring.md](monitoring.md#the-dream)). Neither tool is an action, so
observe mode keeps them.

### Past incidents

When an incident run ends, `agent/incidents.py` adds it to `incidents`, a
full-text index in `agent.db`: the target, the alert and the agent's answer.
`search_incidents` returns the five most like a query, each with the actions its
turn took and its outcome as they stand now. An incident run is told to call it
first. A run that failed, or that a brake ended, leaves no finding. It ranks by shared words (SQLite's BM25, rare words counting for more),
not by meaning: "OOM" does not find "out of memory". That needs no embedding
model. Incidents from before the index existed are not in it. Results reach the
model as a tool result, like the memory files, and never in the prompt.

## Tools

Thirteen read tools, plus five read-only node tools on a multi-node cluster, grouped by backend, and six actions that run only as the policy allows (below). Each carries a description telling
the model when to reach for it and which discovery call to make first.

| Backend | Tools |
|---|---|
| Docker | `list_services`, `docker_status`, `docker_logs`, `unexpected_containers` |
| Prometheus | `list_metric_names`, `get_label_values`, `query_prometheus`, `query_prometheus_range` |
| Loki | `get_loki_label_values`, `query_loki`, `query_loki_range`, `ssh_logins`, `privilege_events` |
| Nodes (only with `NODES` set) | `list_nodes`, `node_status`, `node_inspect`, `node_journal`, `read_node_file` |
| Agent (always) | `schedule_run`, `set_goal`, `delegate`, `stay_quiet`, `read_memory`, `write_memory`, `search_incidents` |

**Schedule tools** (`agent/tools/schedule.py`). `schedule_run` adds, moves or
deletes a later run of the agent on the calling run's own thread,
`set_goal` keeps that thread's one goal, and `stay_quiet` keeps a goal check or
follow-up run from posting. None is an
action, so observe mode keeps them. See [monitoring.md](monitoring.md#schedules).

**Memory tools** (`agent/tools/memory.py`). `read_memory` and `write_memory`
take a scope (`agent`, `user` or `org`) and a key. See [Memory files](#memory-files).
`search_incidents` finds past incidents like this one. See [Past incidents](#past-incidents).

**Security tools** (`agent/tools/security.py`). `ssh_logins` and
`privilege_events` read sshd, sudo and the user and group tools from the nodes'
journals in Loki and return parsed fields, never raw lines. `unexpected_containers`
compares each node's containers with `EXPECTED_CONTAINERS`. With `NODES` set,
`node_access_inventory` reads one node's accounts, admin groups, authorized keys,
sshd settings, listening sockets and sessions as root, and nine actions respond:
`block_address`, `remove_authorized_key`, `lock_account`, `kill_session` and
`isolate_node`, with the rollbacks `unblock_address`, `restore_authorized_key`,
`unlock_account` and `release_node`. They run over SSH as `admin` with
`sudo -n` and a fixed argv (the inventory and key moves through
`agent/tools/security_node.py`, sent with each call), keep blocks and isolation
in the agent's own nftables table with sets that expire in the kernel, and
refuse anything that could cut off `ctl`, an operator, the tailnet or the
agent's own path. All but `kill_session` can be undone; `remove_authorized_key`,
`lock_account`, `kill_session` and `isolate_node` ask a person at every call. See
[tool-plans/security.md](tool-plans/security.md). A shared Discord channel is
not offered `node_access_inventory`.

**Scrubbing** (`agent/scrub.py`). One function replaces private keys, bearer
tokens, `password=`/`token=`/`secret=` pairs, Discord, OpenAI-style and Google
keys, JWTs, email addresses and the exact values of the agent's own secrets
(every setting whose name ends in `token`, `key`, `password` or `secret`, except
`NODE_SSH_KEY`, which holds a path), and hashes the text an SSH client chooses:
the name in sshd's "invalid user" lines (`unknown#<6 hex>`) and a disconnect
reason. A quoted value is redacted to its closing quote. It runs on
every tool result before the model reads it, on the audit log's `args` and
`detail` (except the detail of `approved`, `rejected` and `mode` events, which a
person wrote), on answers and reports, and on transcripts served by `/threads`.

**Nodes.** With `NODES` set, every machine has its own Docker endpoint and the
Docker tools query all of them. Container names become `node/container`
(`pi1/cadvisor`), so every node's cAdvisor stays distinct. Remote nodes are
reached the way the Docker CLI reaches `ssh://` hosts: ssh runs
`docker system dial-stdio` on the node and the Engine API is spoken over that
pipe (`agent/tools/docker.py`, `command_transport`). The node's name is also
the `node` label on its Prometheus targets and its Loki streams, so one name
joins a node's containers, metrics and logs. `list_nodes` reads both sides: a
node is down when Prometheus can't scrape its node-exporter, or, without
Prometheus, when its Docker can't be reached. The monitor alerts on that
separately from container alerts, since a node that goes down takes its
containers out of the container poll with it.

`list_nodes` also shows each node's root disk use, a read-only root, time since
boot, clock sync, OOM kills in the last hour, failed units and whether a reboot
is required, one PromQL query each (`QUERIES` in `agent/tools/nodes.py`). The
clock offset is the node's `node_time_seconds` against Prometheus's scrape time
on `ctl`, because `node_timex_offset_seconds` reads about 0 when chrony never
synced. Failed units counts only the units node-exporter's systemd collector is
told to watch (docker, containerd, chrony, power-metrics, unattended-upgrades).
It and the reboot flag stay blank until that collector and a
`node_reboot_required` textfile gauge are set up on the nodes.

The other three node tools read the host under the containers.
`node_inspect(node, check)` gives the Docker daemon (`docker`, from the Engine
API `/info` and `/system/df`), systemd units, top processes, disks, clock sync,
pending updates, or drift from what `bootstrap.sh` set up (`config`).
`node_journal` reads the journal, including the previous boot; it is the
fallback for when Loki or the node's Alloy is down, since journal lines are in
Loki as `{node="pi1", job="journal"}`. `read_node_file` reads one file from a
fixed list of config paths (unit files by name, since a unit's `Environment=`
lines may hold secrets), 4000 characters at most. All three run fixed argv over
SSH (`nodes.run_on_node`). A command that hangs past its timeout fails with the
node's name, and in `node_inspect` it loses only its own part of the result.
The tools take only an exact node name from `NODES` and check every argument in
Python first: journal units against a unit-name pattern,
`boot` 0 or -1, at most 200 lines, a syslog priority name, and file paths
against the list both before the call and again after `realpath` on the node.
The SSH login has a shell today, so the argv are the only limit until the
forced-command wrapper in `docs/tool-plans/node.md` is installed.

Discovery tools exist because the model otherwise invents metric and label
names. `list_services` returns real container names; `list_metric_names` and
`get_label_values` return what Prometheus actually holds;
`get_loki_label_values` returns Loki's labels, which are not Prometheus's.

**Name matching is separator-agnostic** (`agent/normalize.py`): `node_exporter`,
`NODE.EXPORTER`, and `nodeexporter` all resolve to `node-exporter`. An exact match
always beats a substring, and an ambiguous partial raises `AmbiguousName` so
the tool reports the candidates rather than guessing.

Range queries and log limits are clamped to `RANGE_MAX_HOURS` and
`LOKI_MAX_LIMIT` so one question cannot pull an unbounded window.

### Actions and the operating policy

The agent has six actions in `tools/actions.py`: `restart_container`,
`stop_container` and `start_container` (it reruns the entrypoint), which cannot be undone,
and `pause_container`, `unpause_container` and `set_cpu_limit`, which can. `ACTIONS` records which is which, and a reversible
action's result says how to undo it. Actions take a container's exact name, as
`list_services` gives it, because the policy matches its rules on that name.

With `NODES` set, seven more act on a node's host (plan and results in
[tool-plans/node.md](tool-plans/node.md)). `restart_unit(node, unit)` restarts
exactly `docker.service`, `chrony.service` or `power-metrics.service` and checks
the unit is still up 5 s later; `vacuum_journal` shrinks the journal to 200 MB;
`prune_images` removes dangling images and unused build cache (Engine API);
`update_packages` runs `apt-get update` and `apt-get -y upgrade`
non-interactively (keeping changed config files; the upgrade runs in a transient
systemd unit so a dropped SSH session cannot kill dpkg halfway) and reports what
changed and whether a reboot is now required; `reboot_node` reboots detached and
waits up to 5 min for a new boot id. These cannot be undone. `exclude_node`
pauses a node's workloads (never its monitoring, anything labelled critical, or
anything the policy protects) and `include_node` resumes exactly those, from
`data/excluded-nodes.json`; both can be undone. Their targets are `node:<name>`
and `node:<name>/<unit>`. Each takes only an exact name from `NODES`, refuses
`ctl` (the agent's own host) in code as well as in the shipped policy, and runs
fixed argv over SSH, root commands as `sudo -n`. `reboot_node` also refuses, whatever
the policy says, while another node in `NODES` is down, within 30 min of the
node's last boot, or when its config check finds drift. `exclude_node`
pauses a container the policy would ask about only when a person approved the call,
and what it paused is checked and undone like any other action. Without acting tools the
system prompt names the reason: the policy is in observe mode, and an admin can
change it on the web app's Actions page; the agent names the action it would take.

`policy.toml` (`POLICY_FILE`) sets the autonomy mode for each action and target.
Observe refuses. Recommend asks the operator every time. Confirm runs reversible
actions and asks before the rest. Self-heal runs them, but an irreversible
action runs unasked only if a rule names it. The file's `mode` caps every rule,
and `max_actions_per_incident` caps the actions started in one incident. A missing
or invalid file means observe.

An incident's thread is kept for good, so the count starts again when its target
goes down after at least 30 minutes up. A target that fails again sooner is the
same incident, so a crash loop earns no new actions. On any thread an action also
stops counting after 6 hours. `restore_load` and `unpause_container` are not
counted, so the limit never leaves something paused.

`PolicyMiddleware` in `agent/policy.py` enforces it. Its `after_model` step
holds the calls the policy sends for confirmation, with approve and reject
decisions. Its tool-call wrapper is the gate: it reads the policy again and runs an action only if the
policy allows it or the operator approved it, so lowering the mode stops even an
approved action. A call that was held stays held when the run resumes, so the
operator's decision is never skipped. Each step goes to the `audit` table in the
agent database as `asked`, `approved`, `rejected`, `refused`, `started`, `done`
or `failed`, or `expired` or `superseded` when nobody can decide on it any more.

A request for approval does not stay open for good (`policy.lapsed`). It is over
`APPROVAL_EXPIRES_MINUTES` (60) after it was asked for, or as soon as every target
of its incident is up again. The slower beat then logs `expired`, says so where
the request was posted, and the web no longer offers it. The gate checks the same
again before an approved action runs, counted from the approval, so a run that a
restart held back does not act on an old yes. `restore_load` and
`unpause_container` never expire, since what they put back is still paused. Every row names the agent (`agent_id`, `power-aiops`) and an
`actor`: the person who acted on a decision, a change of mode or a halt, and
the run's actor on the agent's own rows. The gate also refuses an action or
network tool on a shared Discord channel (see
[Who a run is for](#who-a-run-is-for)). Actions are never retried, because a retry could run one twice.
An action whose run is cancelled while it runs (a halt, a shutdown, a client
leaving) is logged as `failed`, with a note that it may have taken effect.

At observe the acting tools are not offered and the system prompt is the
read-only one. The cached default agent is keyed on its tool set, so a change of
mode reaches the next run without a restart. The web app
and the bot's `/stop` change the mode through `PUT /policy/mode` (`set_mode`), which rewrites only the
`mode` line, in place, and logs a `mode` event. `docker.sock` is mounted `:ro` in Compose, but that only makes
the socket *file* read only. The Engine API behind it is writable and
root-equivalent on the host, so the policy is the only limit on what the agent
can change.

### Before and after an action

**Three diagnoses** (`agent/diagnose.py`). When a run nobody asked for (actor
`service:power-aiops`) calls an action, `PolicyMiddleware.aafter_model` first
makes three separate model calls over the turn's evidence: its question and what
its tools returned, without the agent's own reasoning. Each names one component
and one cause from a fixed list. Two that match are agreement (`agreed` in the
audit), if the action is on what they blame: the component itself, a container on
the node blamed, or, for a cause the node's containers share (memory, CPU, disk,
hardware, power), a neighbour. Otherwise, or when the model does not answer, the row is `split` and an
action the policy would run waits for a person, who is shown what each said. The
calls count toward `MAX_MODEL_CALLS_PER_HOUR`. A person's own request, putting
back what was paused, and the runs of a power cut (`incident:mains`) skip this.
It shows how sure the agent is of the cause and that the action is on it, not
that it is the right action.

**The check** (`agent/verify.py`). An action on a container, a power cap or
`shed_load` is stored in `checks`, and the poll judges it with no model call. It
worked if what it changed still holds and, on an incident's thread, the
incident's target is up again: `verified`, at the earliest after 60 seconds. If
not, after 5 minutes (10 when the action can be undone, since a rule over a
5-minute window clears late) it is `no_effect`:

- an action that can be undone is undone (`undone`, or `undo_failed`) if the
  policy lets the undo run without a person and the agent is not halted. In
  recommend mode it is left in place and the alert says how to undo it. Only
  what is still as the action left it is touched;
- an alert goes to `DISCORD_ALERT_CHANNEL_ID`;
- on an incident's thread a new run diagnoses again.

The result is added to the run's `outcome`. For a power cut the check is only
that what was paused is still paused: it does not measure the draw. A power
cap's level cannot be read without setting it, so it counts as holding. Network
actions and the outage fallback's own steps are not checked.

## Workflows

Thin wrappers that give the shared agent a question and a thread.

| Module | Entry | Notes |
|---|---|---|
| `workflows/investigate.py` | `investigate(question, thread_id=None, *, actor, surface)` | Free-form. A stable `thread_id` gives a conversation; omitting it gives a one-shot thread. |
| `workflows/report.py` | `report(service, *, actor, surface)` | Fills an incident-report template and runs it on the thread `report:{service}`, so the next report on that service sees the last one. |
| `workflows/nl.py` | `handle_message(bot, message)` | DMs and `@mentions`, queued with `POST /investigate` (`wait: false`) on the channel id as the thread, as the Discord user on `discord-dm` or `discord-channel`. The bot marks the message seen and returns; the answer comes on the outbox. A refused submit gets a reply saying why. |

The monitor's incident investigation runs on `incident:{rule}` and the weekly
digest's **Why** on `digest:weekly`, so each continues its own thread. The
weekly dream reads what people wrote on the incident threads.

## Storage

Two SQLite files under `data/`:

| File | Holds | Opened by |
|---|---|---|
| `agent.db` | `inbox`; `outbox`, `posts`; `schedules`; `monitor_state`; `watched_containers`, `events`; `audit`, `halt`; `runs`, `run_steps`, `run_events`; `checks`; `incidents` | `agent/inbox.py`, `agent/outbox.py`, `agent/tools/schedule.py`, `agent/bot/monitor.py`, `agent/watchlist/repository.py`, `agent/policy.py`, `agent/traces.py`, `agent/runtime.py`, `agent/verify.py`, `agent/incidents.py` (sync) |
| `memory.db` | conversation checkpoints | `agent/memory.py` (async; a second, short-lived connection once a day to thin them) |

`DATABASE_URL` points at `agent.db`; `memory.db` is derived to sit beside it,
and so are the memory files in `memory/`.

## Configuration

`agent/config/settings.py` is a pydantic-settings model loaded from the
environment and `.env`. It resolves `DB_PATH`/`MEMORY_DB_PATH` once, relative to
the repo root, so every process agrees on the same files. See
[configuration.md](configuration.md).
