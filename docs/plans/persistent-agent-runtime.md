---
name: Persistent agent runtime
overview: The API process becomes the only place the agent runs. Discord and the web submit runs to one create_agent graph with the existing checkpointer and PolicyMiddleware. A supervisor in that process queues runs, fires one schedule loop, resumes after a crash, and halts on one switch. Digests, incidents, and the goal loop are runs on that graph, so the bare model call in clean() goes away.
todos:
  - id: runtime
    content: Make the API process the only caller of get_agent(). Add a run supervisor that accepts thread and run submits, resumes a crashed checkpoint, and leaves an approval interrupt parked. Drop the 60-second cap in investigate(). Remove clean() so every model call goes through that graph. Store the lab goal and attach watched-service downtime from the events table to the goal thread.
    status: completed
  - id: kill-switch
    content: Add a persisted halt that cancels in-flight runs and refuses queued runs, checked again before each model call. Cap model calls per hour in the same middleware stack, counted from a model_calls table the hook writes. Schedules and delegate check the same flag when they land. Transition alerts still post while halted. Leave observe mode as the brake on actions.
    status: completed
  - id: schedules
    content: Add one schedule table and one tick loop in the runtime. Seed the heartbeat, the daily and weekly digests, and the status clock. Add schedule_run and stay_quiet on the same agent, with stay_quiet bound only on heartbeat and agent-created runs. Move container, node, endpoint, and rule polls into the tick so they write durable monitor state, post the transition alert to the outbox with no model call, and then enqueue a run on a stable incident thread. Replace fallback.json with a checkpointed StateGraph that calls no model. The heartbeat compares downtime with the goal and either stays quiet or submits the next investigation.
    status: completed
  - id: memory
    content: Add markdown memory files for the agent, for each user, and a read-only org file, with read_memory and write_memory on the same agent. Seed a weekly dream run that compacts the event log, the audit, and thread corrections into the agent file. Every memory file is read through read_memory; none is prepended to the system prompt. Pass a stable thread id from incident, report, and weekly runs.
    status: completed
  - id: steering
    content: Queue one run per thread, with interactive runs ahead of background runs. A second message waits; an interrupt cancels at the last checkpoint and the new message is the next run. Add a delegate tool that starts a child run and returns. Store stream events so a client can disconnect and another client can rejoin.
    status: completed
  - id: identity
    content: Put actor, surface, and agent id on every run. Bind tools to the overlap of that actor and the agent. Omit acting and network tools in a shared Discord channel. Schedules use the service identity. Hide Discord DM transcripts from non-admin web users. Stop the web from forcing approval on every tool and from choosing the tool list.
    status: completed
  - id: traces
    content: Record model and tool calls on run rows with actor, surface, and agent id. When a watched target recovers, or a fallback step is undone, write that outcome onto the incident run. Export failed runs into the existing Harbor grader, and score finished runs with that grader's deterministic checks.
    status: completed
---

# Persistent agent runtime

This plan adapts LangChain's blog post [Building persistent agents](https://www.langchain.com/blog/building-persistent-agents) (8 December 2026) to this codebase, without LangSmith. The post is vendor writing, not a peer-reviewed paper, so cite it as grey literature.

One process runs the model. `power-aiops api` owns the graph built in `_build_agent()` (`src/agent/agent.py`): `create_agent`, `AsyncSqliteSaver` (`src/agent/memory.py`), and the middleware already there (`PolicyMiddleware`, `ModelRetryMiddleware`, `ToolCallLimitMiddleware`, `ToolRetryMiddleware`, `ToolErrorMiddleware`, `SummarizationMiddleware`). Discord and the web are clients of that process. They do not construct an agent.

The supervisor lives in a new `src/agent/runtime.py`, started from the API lifespan. It is the only queue, the only schedule loop, and the only resume path. New tools (`schedule_run`, `stay_quiet`, `read_memory`, `write_memory`, `delegate`) are ordinary tools on that same agent. They are not in `ACTIONS`, so observe mode can still look, remember, and schedule. `PolicyMiddleware` still gates every acting tool.

No second model entrypoint. `clean()` in `src/agent/bot/summarize.py` is deleted. `SummarizationMiddleware` stays inside the one graph; `summarizer_model_id` already falls back to `settings.model_id`. Status text that is only a formatting of probe results stays a pure function and is not sent to a model.

`python -m power.service` stays a separate process. The agent still has no `POWER_TOKEN`. The systemd deploy timer stays outside the agent.

## 1. Outcome and self-correction

**Target.** The agent works toward an outcome that outlasts a question. It chooses the next task, reads a metric, and changes what it does when the metric stalls. A single answer may still end with **Likely Cause** and **Recommended Action**. That ending is the shape of a turn, not the end of the job.

The standing role (the system prompt, the watch list, and the monitor) becomes that outcome. The closed tool list and `PolicyMiddleware` stay the governance side of alignment: a refused action is final, and the model is told not to route around it. Watching for a cheat that still fits the allowed tools (a restart loop that counts as a fix, shedding the wrong class of work) is a query over the run log in the traces work, not a second scorer.

**Mechanism.** A goal file `data/goals/lab.md`, which an operator can edit, holds the outcome sentence and a target. The metric is watched-service downtime, computed by `_downtime()` in `src/agent/bot/digest.py` over `digest_lookback_days` from the `events` table in `src/agent/watchlist/repository.py`. The runtime writes the latest figure onto the file after each reading so the next wakeup can see whether it moved.

The pursuit is the thread `goal:lab`. Each wakeup is a normal run on that thread, so `SummarizationMiddleware` and the checkpointer apply. `investigate()` drops `asyncio.wait_for(..., 60)`. The 30-second timeout on `init_chat_model` stays per model call. `ToolCallLimitMiddleware` stays at `max_tool_steps` per run. The next wakeup continues the same thread, which is how a pursuit spans the tool cap.

The wakeup itself is the heartbeat in the schedules section. Its human message contains the fresh downtime figure, the previous figure, and the target. The model calls `stay_quiet`, or it calls `delegate` / `schedule_run` for a different investigation than the one that just failed to move the metric.

**Replaces.** The 60-second return in `src/agent/workflows/investigate.py`. One-shot investigations that throw the thread away: `_open_incident()` in `src/agent/bot/monitor.py`, `report()` in `src/agent/workflows/report.py` (it always omits `thread_id`), and `_explain()` in `src/agent/bot/digest.py`. The report question drops the sentence that says the agent is read-only. `system_prompt()` remains the only place that paragraph is chosen.

**Drift that remains.** The metric is lab downtime, not an economic KPI. There is no model that scores reward-hacking. A restart loop is visible once traces exist, and it is still a query a person runs. Large tool results stay truncated in the tool (`_cap` in `src/agent/tools/network.py`, the 4000-character budget in `src/agent/tools/nodes.py`, `LOKI_MAX_LIMIT` and `RANGE_MAX_HOURS`). They are not offloaded to files.

## 2. Always-on

**Target.** Work starts from a real transition, from a schedule a developer seeded, from a schedule the agent created, or from a person. The agent decides whether the event is worth a run. A scheduled run resumes the thread it used last time. A heartbeat reads a checklist and stays quiet when nothing is needed. The checklist is the operator's goal file; the agent keeps its own notes in memory, not in the checklist. Self-scheduling is a tool on the same agent.

A transition still posts its alert with no model involved, as `monitor.py` does today, and then wakes the model with no person waiting. The run resumes `incident:{name}` instead of a fresh id, and the model may decide the event is not worth an investigation. That decision skips only the investigation; the alert has already gone out. The daily digest, the weekly digest, and the status clock still exist. Each digest is a harness run on `digest:daily` or `digest:weekly`. The status clock stays a pure function with no model, which is what `post_status()` already is. The outage fallback still runs when the model is unreachable. Its steps and undos are a checkpointed workflow, so a restart does not repeat a step or lose an undo.

Being reachable while a long job runs is the steering section. This section is how a run gets started when nobody typed.

**Mechanism.** One table `schedules` in `agent.db` (the database `policy.py` and the watch list already use). Columns: id, cron or next-fire time, thread id, message, kind (`heartbeat`, `digest`, `status`, `agent`), enabled. One tick task in `runtime.py`, started with the API, replaces every `discord.ext.tasks` loop.

Seeded rows:

- Heartbeat, every 30 minutes, thread `goal:lab`. The checklist is the goal file `data/goals/lab.md`, which an operator edits and the agent does not. `stay_quiet` sets a flag the outbox honors, so Discord receives nothing from that run.
- Daily digest at `report_hour_utc`, thread `digest:daily`. The human message is the text `build_daily()` already builds, without `_with_summary()`. The agent writes the prose on that thread, with tools and `PolicyMiddleware`.
- Weekly digest on `weekly_report_weekday`, thread `digest:weekly`. Flapping targets are investigated inside that run. `_explain()` does not call `investigate()` with no thread id.
- Status every `status_interval_hours`. The tick calls `post_status()`'s pure snapshot and puts the text on the outbox. No model call.

`schedule_run` inserts, moves, or deletes a row. A row created from a Discord thread stores that thread id and that actor, so the follow-up posts back into the same conversation. The tool returns the row id. It does not run the graph itself.

`stay_quiet` is bound only on heartbeat runs and on runs from schedules the agent created. Incident and digest runs always post, so a log line written to look like an instruction cannot talk the model into hiding one. The runtime passes the schedule kind in the run config, and a middleware step in `_build_agent` leaves `stay_quiet` out of the tool list for other kinds. The identity work later extends that same step to surfaces.

The sensor is the same tick, on the existing intervals (`monitor_interval_seconds`, minimum 10; PromQL and power at 5 seconds). The poll functions in `monitor.py` stay. The in-memory dicts (`_container_state`, `_endpoint_state`, `_node_state`, `_rule_state`, `_log_rule_state`, `_incident_at`) move to a `monitor_state` table, one row per target, updated in place. A restart sees that a container was already down and does not alert again until the next transition. The first-poll special case for log rules goes away with that table. On a new transition the tick first writes the alert to the outbox, with the text `send_alert` posts today. No model call sits between the transition and the alert, so the alert still goes out when the model server is unreachable. On unreliable power that is when an outage is most likely. On a down transition the tick then enqueues a background run on `incident:{name}` and records the time. The 600-second cooldown is the last run time on that thread, so a restart keeps it. The run's reply follows the alert as its investigation.

`src/agent/bot/fallback.py` becomes a `StateGraph` with no LLM, checkpointed by the same `AsyncSqliteSaver` on thread `fallback`. State is the steps already fired and the undos still owed, which is what `fallback.json` stores today. The tick invokes it with the power reading. A step still runs only where `decide()` would run it with no person. Undo still runs in any mode and only puts back what this graph changed. Halt does not stop this graph. Observe mode still skips it, as `tick()` already does.

Delivery is an `outbox` table: channel id, body, delivered. The Discord process polls it and posts. The runtime does not import `discord.py`.

**Replaces.** `tasks.loop` in `src/agent/bot/monitor.py` and `src/agent/bot/digest.py`, and the startup of those loops from `src/agent/bot/client.py`. `_open_incident()`'s direct `investigate()` with a fixed sentence and no thread id. `_with_summary()` and the `clean()` calls in `src/agent/bot/slash.py`. `fallback.json`. `GET /digest/{kind}` keeps returning the pure snapshot for a person who asks now; the model prose is the scheduled run.

**Drift that remains.** Docker, Prometheus, and Loki do not push webhooks. The tick still polls. The agent chooses whether a transition becomes an investigation; it does not choose the 5-second PromQL cadence. The power service stays its own process, and `POST /schedule` there remains a load-shedding notice the agent cannot write. The deploy timer (`deploy/power-aiops-deploy.timer`) stays the host's deploy system.

## 3. Memory across runs

**Target.** The agent saves what it learned and reads it on the next run, including a run on a different thread. Scopes are the user, the agent, and the organization. Sources are the seed (the system prompt and `policy.toml`), a correction in a thread, an outcome that comes back later, and a fact found while investigating. Dreaming is a scheduled run that compacts those into the agent memory, so a later run can read the file instead of starting from a discarded incident.

Same-channel follow-ups keep surviving a restart. That is the checkpointer, and it stays conversation state. It is not the lesson store.

**Mechanism.** Markdown files, which a person can open and correct:

- `data/memory/agent.md`, shared, written by the agent and by the dream run.
- `data/memory/users/{actor}.md`, one person.
- `data/memory/org.md`, read-only to the tool. Missing files are created empty on first use. The system prompt and `policy.toml` stay the seed; they are not copied into a second prompt.

`read_memory` and `write_memory` take a scope and a key. `write_memory` on `org` returns a refusal tool message. All three scopes are read with `read_memory`, and none is prepended to the system prompt. The dream reads threads that carry Loki lines and container output, and any of those can be written to look like an instruction. In the system prompt such a line would steer every run until someone removed it; as a tool result it is one input the model weighs. Each `write_memory` call and each dream edit writes an audit row, so an admin can see what changed and correct the file by hand.

The dream is a seeded weekly schedule, thread `dream`, same graph. Its message lists recent audit rows, recent `events` rows, outcomes attached to runs, and corrections from goal and incident threads since the last dream. The model edits `agent.md` and drops lines that contradict a newer correction. Channel checkpoints are not rewritten by dreaming.

Incident, report, and weekly runs pass the thread ids from the schedules section, so those transcripts exist for the dream to read. `close_memory()` still runs on shutdown.

**Replaces.** The practice of calling `investigate()` with no thread id from the monitor, the report workflow, and the weekly digest. Nothing in `memory.py`'s checkpointer API is removed. `data/agent.db`'s watch list and `events` table stay the operator's list and the metric source; the agent does not treat those rows as notes.

**Drift that remains.** There is no separate contradiction algorithm beyond what the dream run writes. Organization memory is one read-only file, not a store shared by several agents. A correction is a later message in the thread, or an edit to the markdown. The agent still does not emit a draft document and diff it. An outcome reaches memory only after the traces section has attached it to a run and a dream has run. A misleading note can still sway a run that reads it. `PolicyMiddleware` still decides every action, so the cost is a wrong diagnosis, not an unapproved action.

## 4. Steering and background work

**Target.** A person can send a second message while a run is in progress. By default it waits until the current run reaches a checkpoint. The client may instead interrupt. Interactive chat is taken ahead of scheduled and incident work. A long investigation is a child run the conversation does not block on. The stream belongs to the thread. Closing a laptop stops the HTTP response and leaves the run going. A phone, or the web, rejoins the same thread and sees the events it missed.

The poll loop staying responsive while an incident is investigated is replaced by this queue. `asyncio.create_task` of `investigate()` inside the bot is not the worker.

**Mechanism.** The supervisor holds the runs. A run row has id, thread id, priority (`interactive` or `background`), status, and owner actor. Discord mentions, slash investigations, and web chat are interactive. Heartbeat, digest, incident, dream, and `delegate` are background. The dequeue takes interactive first.

One active run per thread. A second submit on that thread is stored and starts when the active run finishes (enqueue). `interrupt: true` cancels the asyncio task. The saver already has the last superstep. The new human message is the next run on that checkpoint. A tool that already executed is not rolled back.

`delegate` creates thread `bg:{parent}:{n}`, submits a background run, and returns that thread id in the tool message before the child finishes. When the child ends, the supervisor enqueues a background run on the parent with the child's answer, which waits its turn if the person is mid-conversation. Same graph, same middleware, same model.

Stream events (tokens, tool calls, interrupts, the child's completion) append to a `run_events` table. `GET /threads/{thread_id}/stream?after=` replays then tails. `POST /investigate/stream` keeps its URL and writes through the supervisor; the abort signal on the web request ends the response only. `POST /investigate` with `wait=true` remains for tests and for a slash command that needs the text before it replies. Both wrappers call the supervisor. They do not build a graph.

On startup the supervisor lists checkpoints. A thread with `next` set and no interrupt is resumed. A thread with `state.interrupts` stays parked until `Command(resume=...)`, which `stream_investigation` already sends. A run that raises is retried once by the supervisor, then marked failed. Middleware retries stay inside the run.

Discord `handle_message` submits and returns. The reply arrives on the outbox. The person is not held inside the gateway for the length of the investigation.

**Replaces.** The uncoordinated second `investigate()` on the same channel in `src/agent/workflows/nl.py`. The HTTP response as the lifetime of the stream in `stream_investigation()` and in `web/src/server/chat.server.ts`. `_spawn_incident()`'s fire-and-forget task. The web's treatment of a Discord thread as a read-only transcript: a submit on that thread id continues it, and the reply is delivered to the Discord channel that owns it.

**Drift that remains.** One machine, one process. Child runs are threads on this graph, not a separate worker fleet or a second harness. Interrupt does not undo a tool call that already committed. Rollback to an earlier `checkpoint_id` is not part of this work. The double-texting options in the LangChain post (reject, enqueue, interrupt, rollback, steer) reduce here to enqueue (the default) and interrupt.

## 5. Identity and surfaces

**Target.** Each run carries the person who sent it, or the service identity when nobody sent it. The tools on that run are the overlap of what that actor may do and what the agent may do. Tools that act as one operator are absent in a shared Discord channel. An overnight schedule acts as `service:power-aiops`, not as the last person who typed. A Discord DM transcript is not readable by every signed-in web user. Web and Discord follow the same approval rule, the policy, unless the surface itself removed a tool.

The two web roles and the audit line that records who approved stay. They apply to the run, not only to who may edit `policy.toml`.

**Mechanism.** `thread_config()` gains `actor`, `surface`, and `agent_id`. `agent_id` is `power-aiops`. A setting `agent_env` (default `production`) is stored on the run so a lab and a production database are distinguishable in the log. Surfaces: `discord-dm`, `discord-channel`, `web`, `schedule`, `api`.

Actors: `user:discord:{id}` from the bot, `user:{email}` from the web session (the web server sets it from the signed-in user), `service:power-aiops` for schedules and sensor runs, `local` for a loopback call with no API key. The bot learns DM versus channel from the message and sends that surface. A client-supplied `X-Operator` is not the actor. The header remains the audit `by` string only when the web server wrote it from the session.

A middleware step in `_build_agent`, using `get_config()` the way `PolicyMiddleware` already does, filters the tool list before the model call. `discord-channel` drops every name in `ACTIONS` and every network tool. DM, web, and service runs keep the tools `configured_tools()` would bind, and `PolicyMiddleware` still returns run, ask, or refuse. One cached graph. `get_agent(approval=True)` and a per-request tool list stop building a second agent.

`chat.server.ts` stops sending `approval: true`. The browser's `power-aiops.tools-off` set in `web/src/components/chat.tsx` is ignored by the server. An admin is still the only role that may call `PUT /policy/mode`. An operator may still approve an interrupt. Those checks stay in the web server.

`list_threads` and `GET /threads/{id}` omit `discord-dm` threads unless the caller is an admin. Shared-channel and web threads stay visible to a signed-in user. `docs/web.md` is updated with that rule when the filter lands. There is no Discord-id-to-email link, so the rule is admin-only rather than "the same person."

The bot container stops mounting the Docker socket and stops receiving `NODE_SSH_KEY`, the router password, the Tailscale secret, and the Prometheus and Loki tokens. It keeps the Discord token and `API_KEY`, and it calls the API. The API process keeps the cluster credentials, because that is where the tools run.

**Replaces.** The ignored Discord author in `src/agent/workflows/nl.py`. Slash commands that do not look at a role, for model work: they submit a run with the invoker's actor, and the middleware applies. The web-only `approval: true` path. The tool subset remembered in the browser. Process-wide credentials on the bot service in `docker-compose.yml`.

**Drift that remains.** The lab has one Docker socket and one SSH key. A user-triggered action uses the agent's key, tagged with the user's actor. It does not use that user's own cluster credential. Router and Tailscale secrets stay on `Settings` inside the API process. `scrub.py` still rewrites tool results after the tool has run. There is no tool gateway and no sandbox proxy. An empty `API_KEY` on loopback remains the local-dev hole; non-loopback without a key already refuses to start.

## 6. Traces

**Target.** Every model call, tool call, and child run is a row a person can query after the fact. A later outcome (the container came back, the operator rejected the action, the fallback undid a step) can be attached to that run. Failed live runs become cases the existing grader can re-run. Finished runs are scored with those same deterministic checks, and the score is stored with the actor, the surface, and `agent_env`.

The Harbor suite stays the grader. It starts reading production failures instead of only the frozen catalogue in `eval/scenarios.toml`. Nothing in this plan groups traces into issues or opens a change to the prompt.

**Mechanism.** Tables `runs` and `run_steps` in `agent.db`. A run row holds run id, thread id, parent run id, actor, surface, `agent_id`, `agent_env`, status, and the outcome column. A callback on the single chat model inside `_build_agent` writes each model call (model id, token counts from the response, latency, error). `PolicyMiddleware.awrap_tool_call` already sees every tool result; it writes read-tool calls as well as the action events it writes today. The step row stores the tool name, scrubbed arguments, the rule from `decide()` when the tool is an action, and the status. Arguments and results go through `scrub()` before insert.

When `record_event()` writes an `up` for a target that has an open or recent run on `incident:{target}`, the tick sets that run's outcome. A fallback undo does the same for the action it reversed. A rejection already in the audit is copied onto the run at the end of the turn.

Offline: a function under `eval/` reads runs marked failed, or runs whose outcome contradicts the answer, and writes a Harbor task directory. `eval/harbor/run_agent.py` submits to the runtime (in-process `investigate()` is acceptable inside the eval harness, since that is the same graph). The task's tool list is the set the run actually bound, so `valid_tools` can see node, network, security, and power tools. `eval/grade.py` stays the scorer. `KNOWN_TOOLS` grows to that bound set at export time rather than a second grader.

Online: when a run reaches a terminal status, the supervisor runs the checks that need no lab (`format`, `errored`, `valid_tools`, `tool_calls`) and stores the flags on the run row. Slicing by actor, surface, and `agent_env` is a query on those columns.

`LANGSMITH_TRACING` stays off. This log is the record the process actually writes.

**Replaces.** Nothing of the checkpoint transcript. `read_thread()` in `src/agent/workflows/conversations.py` remains the per-thread view. The new tables are the cross-thread record that view does not provide. `eval/analyze.py` can point at an exported job directory; it does not gain a new job of its own.

**Drift that remains.** There is no flattened trajectory browser, no plain-language search over runs, and no loop that edits the harness from recurring failures. Cross-thread lookup is SQL on `runs`. The unit tests under `tests/` stay ordinary pytest. Harbor still grades a lab for the cases that need Docker state; only the deterministic answer checks run on the live row.

## 7. Kill switch

**Target.** One control stops every in-flight agent run and every queued agent run, and it keeps the next schedule from starting a model call. An hourly cap on model calls stops a retry loop while nobody is watching. Observe mode remains the brake on later actions: acting tools come off `configured_tools()`, and `decide()` refuses. The audit names the agent, the actor, and the rule.

The power write token stays out of the agent. That withholding stays as it is.

**Order.** This work lands second, right after the runtime. Schedules, memory, steering, and `delegate` each give the agent a way to start work by itself, so the halt has to exist before any of them. Each adds its own check against the flag when it lands: the tick skips schedule submits, and `delegate` refuses.

**Mechanism.** `POST /halt` and `DELETE /halt`, admin only, persisted in `agent.db` so a restart stays halted. The supervisor cancels active tasks, marks queued runs cancelled, and skips schedule submits. The sensor half of the tick still updates `monitor_state` and still posts transition alerts, but it does not enqueue a run while halted. The fallback `StateGraph` still runs unless the mode is observe. A middleware hook in `_build_agent`, beside `ToolCallLimitMiddleware`, checks the flag before each model call and ends the run with a fixed sentence if it is set.

`max_model_calls_per_hour` on `Settings` (default 120) counts rows from the last hour in a `model_calls` table (time, thread id) that the same hook writes before each call. The traces work later folds that table into `run_steps`. The same hook ends the run when the count is reached. A per-thread submit rate uses the same counter shape so a channel cannot fill the queue. Both limits are settings, read on each call, so a change does not need a new deploy of tool code.

Audit rows gain `agent_id` and `actor`. Read-tool and model-call rows from the traces section carry the rule column when a rule ran (`decide()`'s reason, or `halt`, or `spend`). `GET /audit` remains the export. Operator-written detail stays.

**Replaces.** The situation in which observe mode and `max_actions_per_incident` are the only brakes, and a run already inside `ainvoke` runs to the 60-second cap or the tool cap. Stopping the containers remains how an operator stops the machine. The halt is how they stop the agent without that.

**Drift that remains.** Credentials for Docker, SSH, the router, and Tailscale still sit in the API process. `scrub.py` still runs after the tool body. There is no egress allowlist and no export to Splunk. `set_mode()` remains a rewrite of the top-level `mode` line in `policy.toml`, because the file is bind-mounted. The halt does not revoke those credentials on the next socket call. Revocation is still "stop the process" plus observe mode for actions.

## Scope for the project

The goal loop, the heartbeat, and self-scheduling let the agent start work nobody asked for. The autonomy modes in `policy.toml` (the proposal's Chapter 3) decide what a run may do, not whether the agent may start one. The runtime and the kill switch fit the current design. Before building past those two, decide whether the rest belongs to the final-year project or to future work.

## What this does not add

Filesystem offload of tool results, a skills directory, tool search, a per-thread sandbox, an LLM gateway, and a product that opens pull requests from traces. Those are outside the seven gaps. The middleware already in `_build_agent` stays. The power service and the deploy timer stay.

## Tests that move with the behavior

`tests/test_investigate.py`, `tests/test_memory.py`, and `tests/test_api.py` call `investigate()` in-process. That function stays the supervisor's in-process entry, without the 60-second cap, so those tests keep calling it. `tests/test_summarize.py` covers `clean()` and goes away with that function; `discordify` tests stay. `tests/test_monitor.py`, `tests/test_digest.py`, `tests/test_nl.py`, and `tests/test_bot.py` follow the tick, the outbox, and the run submit. `tests/test_policy.py` stays on `PolicyMiddleware`, with new cases for the channel tool filter, the halt hook, and the hourly cap. `tests/test_grade.py` stays on the existing grader.
