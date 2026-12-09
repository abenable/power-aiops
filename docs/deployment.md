# Deployment

## Docker Compose

```bash
cp .env.example .env      # set DISCORD_BOT_TOKEN and your LLM settings
docker compose up -d
docker compose logs -f bot
```

Three containers come up. `bot` and `api` share one image, `power-aiops:latest`,
built from the local `Dockerfile`; `web` is built from `web/`:

| Service | Container | Runs |
|---|---|---|
| `bot` | `power-aiops-bot` | The Discord bot: `python -m agent bot` |
| `api` | `power-aiops-api` | The HTTP API: `python -m agent api`, see [api.md](api.md) |
| `web` | `power-aiops` | The web chat, on `WEB_HOST:WEB_PORT` (default `127.0.0.1:3000`) |

The API binds `127.0.0.1` unless `API_HOST` is set, because host networking
would otherwise expose it on every interface. It has a Compose healthcheck
against `/health`. To run the bot alone, `docker compose up -d bot`.

Prometheus and Loki are not part of this stack. The agent queries whatever
metrics and log servers already exist in your environment, addressed by
`PROMETHEUS_URL` and `LOKI_URL`. With either unset, the corresponding tools are
unavailable and the agent works from the remaining backends.

### Networking

Both services run `network_mode: host`, so they reach Prometheus, Loki, the Docker
daemon and the LLM endpoint wherever they run, with no ports to publish and no
service names to resolve. Addresses that work from a shell on the host work
unchanged from inside the containers.

`MONITORED_ENDPOINTS` comes from `.env` along with everything else. Its values
are whatever the host can reach:

```
MONITORED_ENDPOINTS=prometheus=http://localhost:9090/-/healthy,loki=http://localhost:3100/ready
```

### The Docker socket

`/var/run/docker.sock` is mounted into both containers so the Docker tools see
host containers.

`:ro` on that mount makes the socket *file* read only. It does not restrict the
Engine API behind it, and socket access is root-equivalent on the host. What
the agent may change is set by `policy.toml`, which Compose mounts read only
into both containers, and enforced by `agent/policy.py`. It does not come from
the flag. Lowering the mode in `policy.toml` takes effect at the next action.
Raising it from `observe` needs `docker compose restart bot api`, because the
acting tools are given to the agent when it starts.

### Other nodes

With `NODES` set, the agent reaches every other machine's Docker over SSH, so the
image ships an ssh client. Put a key the nodes accept in `data/ssh/` (mode 600)
and set `NODE_SSH_KEY=/app/data/ssh/id_ed25519` and `NODE_SSH_USER=admin`; the
node's user must be in its `docker` group (the testbed's `bootstrap.sh` does
this). The machine the agent runs on keeps the mounted socket:

```
NODES="ctl=unix:///var/run/docker.sock pi1=192.168.88.11 pi2=192.168.88.12 pi3=192.168.88.13 jetson=192.168.88.14"
```

## The image

`Dockerfile` is a single stage on `python:3.13-slim-bookworm` using `uv`.
Dependencies install from `pyproject.toml` + `uv.lock` before the source is
copied, so a code change does not re-resolve the dependency tree.

```
ENTRYPOINT ["uv", "run"]
CMD ["python", "-m", "agent", "bot"]
```

## Without Compose

To run outside a container at all:

```bash
uv sync
uv run agent bot          # or: uv run python -m agent bot
```

The same environment variables apply, so `PROMETHEUS_URL`, `LOKI_URL`, and
`DOCKER_HOST` point at the same places either way.

## Persistence

**Persist `./data`.** It holds two SQLite files:

| File | Losing it means |
|---|---|
| `agent.db` | The watch list and the transition history behind the digests are gone. |
| `memory.db` | Every channel's conversation context is gone; the bot answers fresh. |

Compose mounts `./data:/app/data`. Nothing else in this stack is stateful.

Back up with both services stopped, since both open the files:

```bash
docker compose stop
cp -r data data.bak
docker compose start
```

Or live, with SQLite's own backup:

```bash
sqlite3 data/agent.db  ".backup 'backup/agent.db'"
sqlite3 data/memory.db ".backup 'backup/memory.db'"
```

## Discord setup

The bot needs the **Message Content** privileged intent to read mentions and
DMs, plus permission to send messages and use slash commands in the channels it
serves. Set `DISCORD_GUILD_ID` so commands sync to your guild immediately;
without it, global sync can take up to an hour.

## Health checks

```bash
docker compose ps                        # bot and api up? api shows (healthy)
docker compose logs -f bot               # bot logs
curl -s "$PROMETHEUS_URL/-/healthy"      # metrics server, wherever it runs
curl -s "$LOKI_URL/ready"                # log server
```

In Discord, `/status` is the end-to-end check. It lists containers over the
Docker socket, shows the configured endpoints, and summarizes both through the
LLM, so one command exercises Docker access and the model together. Note that
it reports the endpoints the monitor polls without probing them itself.

## Upgrading

```bash
git pull
docker compose build
docker compose up -d
```

`data/` is untouched, so the watch list and conversation history carry over.
