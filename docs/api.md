# The HTTP API

`power-aiops api` starts a FastAPI service, and the agent runs only here. The
Discord bot, the web app, a script or a CI job are all clients of it, so there
is no second implementation of anything. Its lifespan starts the run supervisor
(`agent/runtime.py`), which resumes any run a restart cut off; see
[architecture.md](architecture.md#the-runtime).

```bash
power-aiops api                # binds API_HOST:API_PORT
power-aiops api --host 127.0.0.1 --port 8080
```

Interactive docs are at `/docs`, the schema at `/openapi.json`.

## Routes

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/health` | Liveness. The only route that never needs a key. `503` when the monitor has stopped or hangs, with the reason in `status`: the API would still answer, but nothing would be watched. |
| `GET` | `/services` | Container names and monitored endpoints — the names the agent resolves against. |
| `GET` | `/containers` | Every in-scope container with state, status text, image, and `criticality` (the Docker label `power-aiops.criticality`: critical, deferrable or sheddable; null when unset). |
| `GET` | `/status` | Current health of nodes, containers and endpoints, with `nodes_down` / `containers_down` / `endpoints_down` called out. `nodes` is empty unless `NODES` is set. |
| `GET` | `/nodes` | Every node with its health: `down`, `docker_reachable`, container counts, and the latest CPU, memory, temperature, Pi undervoltage/throttling and Jetson power readings (null where unknown). |
| `GET` | `/events?hours=24` | Recorded up/down transitions. `hours` is 1–2160 (the event log keeps 90 days). |
| `POST` | `/investigate` | `{"question": "...", "thread_id": "..."}` → the agent's answer, once the run ends. There is no time cap, so set no read timeout on the client. The run waits behind any run already on the thread; `interrupt: true` cancels that run instead and goes next. With `wait: false` (needs `thread_id`) the run is queued and the reply is `{"thread_id", "run_id"}` at once; the answer goes on the outbox to the Discord channel the thread belongs to (the bot's DMs and mentions use this). That form answers `409` while halted and `429` when the thread already has 5 runs waiting or has had `MAX_RUNS_PER_THREAD_PER_HOUR` runs in the last hour. A message sent with `wait: false` while the same person's last one still waits its turn on the thread joins it, and both get one answer. `thread_id` is at most 100 characters. Optional `actor` and `surface` say whom the run is for; see [Who a run is for](#who-a-run-is-for). Optional `reply_to` is up to two Discord message ids; when one is a post of the agent's from the last 30 days, the agent is told what it said. |
| `POST` | `/investigate/stream` | Same body, answered as server-sent events: `token`, `tool_call`, `tool_result`, `error`, then `done` (with the run's `run_id` and `status`). The run pauses where the policy holds an action for confirmation, with an `approval_required` event (each entry also carries `policy`: the policy's `verdict`, `mode` and `reason` for it), and resumes when you send `{"thread_id": ..., "decisions": {"<tool call id>": true or false}}`. The client chooses neither the tools nor what asks first: a body with `tools` or `approval` is a `422`. `actor` and `surface` as for `/investigate`. Send `report` (a service name) instead of `question` to ask the `/report` incident-report question. `interrupt` works as for `/investigate`. Disconnecting ends the response, not the run; follow it again with `GET /threads/{thread_id}/stream`. On a Discord channel's thread the answer also goes to that channel. Decisions work on any thread, not only a web chat's: an incident, a goal check or a Discord DM holds its actions for this call too. A decision resumes the run as the run that paused, with its kind, actor and surface from its row, so the answer goes where that run's would (an incident's to the incident channel); the body's `actor` and `surface` count only on a thread with no run on record. A decision that comes after the request expired gets an `error` that says why. A Discord DM's thread is a `404` unless the query has `include_dm=true`, as for its transcript. |
| `GET` | `/tools` | The tools the agent can use here, with a one-line description and backend each. Acting tools also say whether they are `reversible`. A run on a shared Discord channel gets fewer: no action, no network tool and no `write_memory`. |
| `GET` | `/policy` | The operating policy in force: `mode`, `max_actions_per_incident`, `rules`, and `actions` (each action and whether it can be undone). An invalid or missing `policy.toml` reads as observe. |
| `PUT` | `/policy/mode` | `{"mode": "observe" \| "recommend" \| "confirm" \| "self-heal"}` sets the operator's mode in `policy.toml`. Only the top-level `mode` line changes, written in place (a rename would break a Docker bind mount), and the change goes to the audit log as event `mode`. It applies from the agent's next step without a restart: raising it from observe gives the agent its acting tools, lowering it to observe takes them away. Returns the policy, as `GET /policy` does. |
| `GET` | `/halt` | `{"halted": false}`, or `{"halted": true, "at": ..., "by": ...}` while the agent is halted. |
| `POST` | `/halt` | Halts the agent. The supervisor cancels every run in flight and refuses new ones, and a run that gets past it ends before its next model call with a fixed sentence. The halt is stored in `agent.db`, so a restart stays halted. Alerts still post and the mode does not change. Halting twice changes nothing. Logged to the audit log as event `halt`. Returns what `GET /halt` returns. The web app lets only an admin call it. |
| `DELETE` | `/halt` | Lifts the halt, logged as event `unhalt`. Alerts, due schedules and what the runs it cancelled were for waited in the inbox, and now get their runs. A person's question it cancelled does not; the next message on its thread continues it. |
| `GET` | `/audit?thread_id=&limit=500&include_dm=false` | The audit log of actions, newest first: every request for approval, decision, refusal, start and result, a request nobody can decide on any more (`expired`, or `superseded` by a newer message), the diagnoses before an action (`agreed`, `split`) and the check after it (`verified`, `no_effect`, `undone`, `undo_failed`), each change of mode or halt, each run the halt or the hourly model-call cap ended before its next model call (event `ended`, action `halt` or `spend`, the sentence the run ended with in `detail`), and each change the agent made to a memory file (event `memory`, action `write_memory`, target `memory/<file>`, the new note and the old one in `detail`). Each entry has `agent_id` (`power-aiops`) and `actor`: the person who acted on the rows a person wrote, and on the agent's own rows the run's actor (the person the run is for, `local`, `anonymous` or `service:power-aiops`). `thread_id` narrows it to one conversation; `limit` is 1–1000. The rows of Discord DM runs are left out unless `include_dm` is true, as for `/threads`. |
| `GET` | `/schedules?include_dm=false` | What the agent will do next. `schedules`: its goals, follow-ups and reports, the next first, with `kind`, `thread_id`, `message`, `every_minutes` and `next_at`. `waiting`: the events in its inbox that no run has finished with, with `status` (`waiting` or `running`), `attempts`, `next_at` (when a failed one is tried again) and `detail`. Those of Discord DMs are left out unless `include_dm` is true. |
| `POST` | `/report` | `{"service": "..."}` → a structured incident report, on the thread `report:<service>`. Optional `actor` and `surface` as for `/investigate`. |
| `GET` | `/digest/{daily\|weekly}` | Render a digest's lists without waiting for its scheduled hour, with no model call. The scheduled digest is a run of the agent that adds a summary. |
| `GET` | `/watchlist` | Containers pinned into monitoring scope. |
| `POST` | `/watchlist` | `{"container": "..."}` pins one. A partial or separator-variant name is resolved against the running containers and the exact name is stored: `404` when nothing matches, `409` when several do, `503` when Docker does not answer. |
| `DELETE` | `/watchlist/{name}` | Unpins one. Matching is separator-agnostic; `409` when several pinned names match. |
| `GET` | `/threads?include_dm=false&q=&source=all&actor=&page=1&per_page=25` | Stored conversations, most recent first: opening question, turns, first and last activity, and `actor` (the first non-empty run actor, or empty when unknown). Optional `q` matches title or thread id; `source` is `all`, `web`, `discord` or `other`; `actor` keeps that person's threads and any still unowned. Discord DMs are left out unless `include_dm` is true, which the web server sets only for an admin. Response: `threads`, `total`, `pages`, `page`, `per_page`, and `count` (= `total`). |
| `GET` | `/threads/{thread_id}` | One conversation's full transcript: messages, tool calls with arguments, tool results, token usage, and when each message appeared, plus `awaiting_approval`: tool calls a paused run is holding, `running`: whether a run is in flight on it (one that only waits for a slot does not count: its question is not in the transcript yet), and `actor` as for the list. A Discord DM is a `404` unless `include_dm` is true. An id may contain `/`, as an incident on a node's container does (`incident:pi1/nginx`); send it encoded (`incident:pi1%2Fnginx`) here and on the other `/threads/{thread_id}` routes. |
| `GET` | `/threads/{thread_id}/stream?after=` | The thread's stream events as server-sent events, each frame with its `id`: those after `after`, then new ones as they come, until no run is in flight or waiting on the thread. Without `after` it follows only the run in flight, from its first event to its `done` (`204` when none is in flight), which is how a client that left, or another device, rejoins. Events are kept for a day. A Discord DM is a `404` unless `include_dm` is true. |
| `GET` | `/outbox` | What the API has for Discord that is not posted yet, oldest first: alerts, status posts, digests and replies. A row whose post failed is left out until its next try, and `sent` says how many of its parts are out. `ailing` says why nothing is being watched, as `/health` does, or is null. The bot polls it every 2 s; these polls are left out of the access log. |
| `POST` | `/outbox` | `{"channel_id": ..., "body": "..."}` queues plain text for a channel. The bot uses it when a slash command's answer comes back after Discord's 15-minute follow-up window, so it can no longer reply to the command. |
| `POST` | `/outbox/{id}/failed` | `{"sent": 2, "posted": [...]}`: posting the row failed after that many of its parts. It comes back later, after 5 seconds and then twice as long each time up to 5 minutes, and goes on from there. |
| `POST` | `/outbox/{id}/delivered` | Marks a row posted, or never postable (its channel is gone), so it leaves `GET /outbox`. Optional `{"posted": [...]}` holds the Discord message ids it got, so a reply to one is understood. The bot retries a failed mark before it reads the outbox again, so a row is not posted twice; see [monitoring.md](monitoring.md). |
| `DELETE` | `/threads/{thread_id}/run` | Stops the thread's run in flight and drops the runs waiting on it: `{"thread_id", "stopped": <count>}`. The thread keeps its last checkpoint. The web chat's Stop button calls it. |

```bash
curl -s localhost:8000/status | jq '.containers_down'
curl -s -X POST localhost:8000/investigate \
  -H 'content-type: application/json' \
  -d '{"question": "is loki healthy?"}' | jq -r .answer
```

## Authentication

Set `API_KEY` and every route except `/health` requires a matching `X-API-Key`
header; leave it unset and the API is open.

```bash
curl -s localhost:8000/status -H "X-API-Key: $API_KEY"
```

Without a key the API listens only on loopback (`API_HOST` defaults to
`127.0.0.1`), where its only clients are the web server and the bot on the same
host. Set
`API_HOST` to anything else and leave `API_KEY` unset, and `power-aiops api`
refuses to start.

### The bot's key

With `BOT_API_KEY` also set, the Discord bot has a key of its own, so whoever gets
hold of the bot's container cannot approve an action. It opens `/containers`,
`/status`, `/digest/{kind}`, `/watchlist`, `/outbox`, `GET /policy`, and:

- `POST /investigate` and `POST /report`, only for an `actor` of
  `user:discord:<id>` on a `discord-` surface, and on a Discord channel's thread;
- `PUT /policy/mode`, only to `observe` (`/stop`).

Every other route answers it with `403`. `API_KEY` still opens everything, so the
web app and scripts keep using that. Without `BOT_API_KEY` the bot uses `API_KEY`.

### Who a run is for

`POST /investigate`, `POST /investigate/stream` and `POST /report` take an
optional `actor` and `surface`, stored on the run and in the audit rows of any
action it takes. `actor` is `user:<id>`: the bot sends `user:discord:<id>`, the
web server `user:<email>` from the session. A request without one gets `local`
when it comes from loopback and `API_KEY` is unset (someone at this machine),
and `anonymous` otherwise. `anonymous` is not a person, so its runs have no user
memory. `surface` is `discord-dm`, `discord-channel`, `web` or `api` (the
default). A run on `discord-channel` gets no action, no network tool and no `write_memory`. The
service actor `service:power-aiops`, `local` and the `schedule` surface are the
API's to give, and a request that names them is a `422`. Like `X-Operator`, the
API cannot check these fields and trusts them as far as it trusts the key. See
[architecture.md](architecture.md#who-a-run-is-for).

### Who acted: `X-Operator`

`PUT /policy/mode`, `POST /halt`, `DELETE /halt` and a `POST /investigate/stream`
that sends `decisions` take an optional `X-Operator` header (up to 320
characters) naming the person, and the audit log records it in the row's
`actor`. The `mode`, `halt` and `unhalt` events' detail also ends in
`by <operator>`, and an `approved` or `rejected` event's detail starts with it. The web app sends
the signed-in user as `email (role)`, for example
`able@example.com (admin)`; the bot's `/stop` sends `discord:<name> (<id>)`.
The `actor` column stores the web's `email (role)` as `user:<email>` and the
bot's `discord:<name> (<id>)` as `user:discord:<id>`, the actors that person's
runs carry, so one person has one name there. An older row in either form reads
the same way.

The API cannot check the name. It reads the header only on routes that already
passed the key check, so it is trusted exactly as far as the key is: when
`API_KEY` is set, anyone who holds the key can name anyone; when it is unset,
anyone on the host can, which is why the API then listens only on loopback.

## What it changes

The API itself changes only the agent's own configuration: the watch list
(pinning a container changes what gets monitored, never the container), the
autonomy mode in `policy.toml`, and the halt. Containers change only through the agent's
acting tools, and only as the operating policy allows; at `observe` it has none.

## Status codes

| Code | When |
|---|---|
| `401` | `API_KEY` is set and the header is missing or wrong. |
| `403` | The bot's key on a route, for a person or for a mode it does not open. |
| `404` | Pinning a container that does not exist, unpinning one that is not on the watch list, or reading a thread that does not exist (or a Discord DM without `include_dm`, also when deciding on what it holds). |
| `409` | Changing the mode while `policy.toml` does not parse or cannot be written (the file is left as it was), or queuing a question with `wait: false` while the agent is halted, or a container name on the watch list routes that matches several. |
| `422` | A malformed body (including `tools` or `approval` on `/investigate/stream`, and the service actor or `schedule` surface), an unknown digest kind or mode, or `hours` or `limit` out of range. |
| `429` | Queuing a question with `wait: false` on a thread that already has 5 runs waiting, or that has had `MAX_RUNS_PER_THREAD_PER_HOUR` runs in the last hour. |
| `503` | `/health` while the monitor has stopped or hangs. On the other routes, Docker is unreachable. A dependency being down is not a bug in the API, so it is not a `500`. |

## Running it alongside the bot

Only one API may run on the same `data/`: a second one waits 15 seconds for the first
to stop, then exits with an error. Only the API opens `memory.db`. Conversations are keyed by `thread_id`. The bot
uses Discord channel ids and `report:<service>`, and the runtime uses
`incident:<name>`, `digest:daily`, `digest:weekly`, `dream`, `bg:<thread>:<n>` (delegated runs) and `fallback`,
so pass API thread ids that cannot collide with those if you do not want to
share their history. `GET /threads` leaves out `fallback`, which holds the
outage fallback's state, not a conversation.

Compose runs both by default. The API runs the monitor, the schedules and the
outage fallback, and puts alerts, status posts, digests and incident replies on
the outbox; the bot posts them. Without the bot nothing reaches Discord, and the
outbox keeps a day of it, so a mention's answer waits there too. Without the API
there are no alerts, and mentions and `/investigate` reply with the error.
