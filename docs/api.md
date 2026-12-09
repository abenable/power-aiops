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
| `GET` | `/containers` | Every in-scope container with state, status text, and image. |
| `GET` | `/status` | Current health of nodes, containers and endpoints, with `nodes_down` / `containers_down` / `endpoints_down` called out. `nodes` is empty unless `NODES` is set. |
| `GET` | `/nodes` | Every node with its health: `down`, `docker_reachable`, container counts, and the latest CPU, memory, temperature, Pi undervoltage/throttling and Jetson power readings (null where unknown). |
| `GET` | `/events?hours=24` | Recorded up/down transitions. `hours` is 1–2160 (the event log keeps 90 days). |
| `POST` | `/investigate` | `{"question": "...", "thread_id": "..."}` → the agent's answer. |
| `POST` | `/investigate/stream` | Same body, answered as server-sent events: `token`, `tool_call`, `tool_result`, `error`, then `done`. Optional `tools` (names from `/tools`) narrows the agent; `approval: true` pauses before every tool call with an `approval_required` event, and the run resumes when you send `{"thread_id": ..., "decisions": {"<tool call id>": true or false}, "approval": true}`. Send `report` (a service name) instead of `question` to ask the `/report` incident-report question. |
| `GET` | `/tools` | The tools the agent can use here, with a one-line description and backend each. |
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

## What it cannot do

The API is read-only in the same sense the agent is: it calls the same tool
layer, and no tool in that layer mutates anything. The one exception is the
watch list, which is the agent's own configuration rather than infrastructure —
pinning a container changes what gets monitored, never the container.

## Status codes

| Code | When |
|---|---|
| `401` | `API_KEY` is set and the header is missing or wrong. |
| `404` | Unpinning a container that is not on the watch list, or reading a thread that does not exist. |
| `422` | A malformed body, an unknown digest kind, or `hours` out of range. |
| `503` | Docker is unreachable. A dependency being down is not a bug in the API, so it is not a `500`. |

## Running it alongside the bot

Both processes open `memory.db`. SQLite is in WAL mode, so concurrent access
works, but two writers is a different shape from the single-writer design
[architecture.md](architecture.md) describes. Conversations are keyed by
`thread_id`, and the bot uses Discord channel ids — pass API thread ids that
cannot collide with those if you do not want the two surfaces sharing history.

Compose runs both by default. Nothing requires the API: `docker compose up -d
bot` starts the bot alone.
