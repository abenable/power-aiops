# The HTTP API

`power-aiops api` starts a FastAPI service over the same workflows the Discord bot
runs. It exists so the agent is reachable from something that is not Discord —
a script, a dashboard, a CI job — without a second implementation of anything.

```bash
power-aiops api                # binds API_HOST:API_PORT
power-aiops api --host 127.0.0.1 --port 8080
```

Interactive docs are at `/docs`, the schema at `/openapi.json`.

## Routes

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/health` | Liveness. The only route that never needs a key. |
| `GET` | `/services` | Container names and monitored endpoints — the names the agent resolves against. |
| `GET` | `/containers` | Every in-scope container with state, status text, image, and `criticality` (the Docker label `power-aiops.criticality`: critical, deferrable or sheddable; null when unset). |
| `GET` | `/status` | Current health of nodes, containers and endpoints, with `nodes_down` / `containers_down` / `endpoints_down` called out. `nodes` is empty unless `NODES` is set. |
| `GET` | `/nodes` | Every node with its health: `down`, `docker_reachable`, container counts, and the latest CPU, memory, temperature, Pi undervoltage/throttling and Jetson power readings (null where unknown). |
| `GET` | `/events?hours=24` | Recorded up/down transitions. `hours` is 1–2160 (the event log keeps 90 days). |
| `POST` | `/investigate` | `{"question": "...", "thread_id": "..."}` → the agent's answer. |
| `POST` | `/investigate/stream` | Same body, answered as server-sent events: `token`, `tool_call`, `tool_result`, `error`, then `done`. Optional `tools` (names from `/tools`) narrows the agent; `approval: true` pauses before every tool call with an `approval_required` event (an acting tool's entry also carries `policy`: the policy's `verdict`, `mode` and `reason` for it), and the run resumes when you send `{"thread_id": ..., "decisions": {"<tool call id>": true or false}, "approval": true}`. Send `report` (a service name) instead of `question` to ask the `/report` incident-report question. |
| `GET` | `/tools` | The tools the agent can use here, with a one-line description and backend each. Acting tools also say whether they are `reversible`. |
| `GET` | `/policy` | The operating policy in force: `mode`, `max_actions_per_incident`, `rules`, and `actions` (each action and whether it can be undone). An invalid or missing `policy.toml` reads as observe. |
| `PUT` | `/policy/mode` | `{"mode": "observe" \| "recommend" \| "confirm" \| "self-heal"}` sets the operator's mode in `policy.toml`. Only the top-level `mode` line changes, written in place (a rename would break a Docker bind mount), and the change goes to the audit log as event `mode`. It applies from the agent's next step without a restart: raising it from observe gives the agent its acting tools, lowering it to observe takes them away. Returns the policy, as `GET /policy` does. |
| `GET` | `/audit?thread_id=&limit=500` | The audit log of actions, newest first: every request for approval, decision, refusal, start and result. `thread_id` narrows it to one conversation; `limit` is 1–1000. |
| `POST` | `/report` | `{"service": "..."}` → a structured incident report. |
| `GET` | `/digest/{daily\|weekly}` | Render a digest without waiting for its scheduled hour. |
| `GET` | `/watchlist` | Containers pinned into monitoring scope. |
| `POST` | `/watchlist` | `{"container": "..."}` pins one. |
| `DELETE` | `/watchlist/{name}` | Unpins one. Matching is separator-agnostic. |
| `GET` | `/threads` | Every stored conversation, most recent first: opening question, turns, first and last activity. |
| `GET` | `/threads/{thread_id}` | One conversation's full transcript: messages, tool calls with arguments, tool results, token usage, and when each message appeared, plus `awaiting_approval`: tool calls a paused run is holding. |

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

Unset is the default because Compose binds the API to loopback, and the host is
only reachable over the lab's mesh network. That assumption is the whole
security model, so it stops holding the moment the port is exposed more widely —
set a key before that happens, not after.

### Who acted: `X-Operator`

`PUT /policy/mode` and a `POST /investigate/stream` that sends `decisions` take
an optional `X-Operator` header (up to 200 characters) naming the person, and
the audit log records it: the `mode` event's detail ends in `by <operator>`, and
an `approved` or `rejected` event's detail starts with it. The web app sends
the signed-in user as `email (role)`, for example
`able@example.com (admin)`.

The API cannot check the name. It reads the header only on routes that already
passed the key check, so it is trusted exactly as far as the key is: when
`API_KEY` is set, anyone who holds the key can name anyone; when it is unset,
anyone who can reach the API can. Leave `API_KEY` unset only while the API
listens on loopback, where the web server is the only client.

## What it changes

The API itself changes only the agent's own configuration: the watch list
(pinning a container changes what gets monitored, never the container) and the
autonomy mode in `policy.toml`. Containers change only through the agent's
acting tools, and only as the operating policy allows; at `observe` it has none.

## Status codes

| Code | When |
|---|---|
| `401` | `API_KEY` is set and the header is missing or wrong. |
| `404` | Unpinning a container that is not on the watch list, or reading a thread that does not exist. |
| `409` | Changing the mode while `policy.toml` does not parse or cannot be written. The file is left as it was. |
| `422` | A malformed body, an unknown digest kind or mode, or `hours` or `limit` out of range. |
| `503` | Docker is unreachable. A dependency being down is not a bug in the API, so it is not a `500`. |

## Running it alongside the bot

Both processes open `memory.db`. SQLite is in WAL mode, so concurrent access
works, but two writers is a different shape from the single-writer design
[architecture.md](architecture.md) describes. Conversations are keyed by
`thread_id`, and the bot uses Discord channel ids — pass API thread ids that
cannot collide with those if you do not want the two surfaces sharing history.

Compose runs both by default. Nothing requires the API: `docker compose up -d
bot` starts the bot alone.
