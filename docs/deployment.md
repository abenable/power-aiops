# Deployment

## Docker Compose

```bash
cp .env.example .env      # set DISCORD_BOT_TOKEN and your LLM settings
docker compose up -d
docker compose logs -f bot
```

Three containers come up, each named after its service. `bot` and `api` share one
image, `power-aiops:latest`, built from the local `Dockerfile`; `web` is built
from `web/`:

| Container | Runs |
|---|---|
| `bot` | The Discord bot: `python -m agent bot` |
| `api` | The HTTP API: `python -m agent api`, see [api.md](api.md) |
| `web` | The web chat, on `WEB_HOST:WEB_PORT` (default `127.0.0.1:3000`) |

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

## Automatic deploys

GitHub Actions runs the Python tests and the web app's type check and tests on
every push to `main` and on every pull request (`.github/workflows/ci.yml`).
The deploy host polls GitHub and deploys a new commit on `main` once all of its
checks have passed. The host never needs to be reachable from the internet.

`deploy/ctl-deploy.sh` runs from a systemd timer, 2 minutes after the previous
check finished. When `origin/main` has moved, it:

1. waits for the commit's GitHub checks, and gives up on the commit if any failed;
2. fast-forwards the checkout and runs `docker compose up -d --build`;
3. waits for `/health`, then checks that no service has exited or is restarting;
4. prunes this project's dangling images if all is well, or resets to the last
   good commit and rebuilds that if not.

A commit that failed is not retried; the next push is. With `DISCORD_BOT_TOKEN`
and `DISCORD_ALERT_CHANNEL_ID` in `.env`, the script posts each outcome to the
alert channel; it always logs to the journal.

Changes made by hand on the host, such as lowering `mode` in `policy.toml`,
survive a deploy unless the incoming commit changes the same file. Then the
fast-forward fails and the script reports it instead of overwriting them.

GitHub allows 60 unauthenticated API calls an hour per address. The script
calls the API only while a new commit waits for CI, but if the host shares an
address with heavy GitHub users, add `Environment=GITHUB_TOKEN=...` to the
service.

To set it up on a host whose checkout is a clone of the repo with `.env` in
place:

```bash
sudo cp deploy/power-aiops-deploy.service deploy/power-aiops-deploy.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now power-aiops-deploy.timer
```

The service runs as `admin` from `/home/admin/agent` (ctl's layout); edit
`User=`, `WorkingDirectory=` and `ExecStart=` for another host. That user must
be in the `docker` group.

| Task | Command |
|---|---|
| See the next check | `systemctl list-timers power-aiops-deploy.timer` |
| Read the log | `journalctl -u power-aiops-deploy` |
| Deploy now | `sudo systemctl start power-aiops-deploy` |
| Pause deploys | `sudo systemctl stop power-aiops-deploy.timer` |
