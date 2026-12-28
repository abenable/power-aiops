# Deployment

## Docker Compose

```bash
cp .env.example .env      # set DISCORD_BOT_TOKEN, your LLM settings and BETTER_AUTH_SECRET
docker compose up -d
docker compose logs -f bot
```

Three containers come up, each named after its service. `bot` and `api` share one
image, `power-aiops:latest`, built from the local `Dockerfile`; `web` is built
from `web/`:

| Container | Runs |
|---|---|
| `bot` | The Discord bot: `python -m agent bot`. A client of the API with only the Discord settings and its API key (below) |
| `api` | The HTTP API: `python -m agent api`, see [api.md](api.md) |
| `web` | The web app, on `WEB_HOST:WEB_PORT` (default `127.0.0.1:3000`), behind a sign-in |

The API binds `127.0.0.1` unless `API_HOST` is set, because host networking
would otherwise expose it on every interface. It refuses any other address
while `API_KEY` is empty. It has a Compose healthcheck
against `/health`, which also fails when the monitor has stopped or hangs. Compose
marks the container unhealthy but does not restart it; the bot logs an error to the log
channel, and `docker compose restart api` starts it again. Only one API can run on the same
`data/`: a second one exits with an error. To run the bot alone, `docker compose up -d bot`.

The bot gets no `.env`, no `data/`, no `policy.toml` and no Docker socket. Its
`environment:` passes it `DISCORD_BOT_TOKEN`, `DISCORD_GUILD_ID`, the log and
reports channel ids, `API_KEY` and `API_PORT` from `.env`, and nothing else, so
the node SSH key, the router and Tailscale secrets, the Prometheus and Loki
credentials and the LLM key stay in `api`. Everything the bot shows or changes
(questions, status, the watch list, the outbox, the mode) goes through the API,
so a bot without the API answers every command with the error. `api` reads `.env`, but
Compose blanks `DISCORD_BOT_TOKEN` and `BETTER_AUTH_SECRET` in it.

To give the bot a key that cannot approve actions or raise the mode, set `BOT_API_KEY`
in `.env` beside `API_KEY` (`openssl rand -hex 32`) and run `docker compose up -d`; see
[api.md](api.md#the-bots-key).

`web` needs `BETTER_AUTH_SECRET` in `.env` (make one with
`openssl rand -base64 32`, at least 32 characters) and exits at start without it. After the first
start, create an admin with
`docker compose exec web node .output/users.mjs add <email> "<name>" --role admin`;
[web.md](web.md#signing-in-and-roles) covers roles, addresses and the rest.

Prometheus and Loki are not part of this stack. The agent queries whatever
metrics and log servers already exist in your environment, addressed by
`PROMETHEUS_URL` and `LOKI_URL`. With either unset, the corresponding tools are
unavailable and the agent works from the remaining backends.

### Networking

All three services run `network_mode: host`, so they reach Prometheus, Loki, the Docker
daemon and the LLM endpoint wherever they run, with no ports to publish and no
service names to resolve. Addresses that work from a shell on the host work
unchanged from inside the containers.

`MONITORED_ENDPOINTS` comes from `.env` along with everything else. Its values
are whatever the host can reach:

```
MONITORED_ENDPOINTS=prometheus=http://localhost:9090/-/healthy,loki=http://localhost:3100/ready
```

### The Docker socket

`/var/run/docker.sock` is mounted into `api`, where the Docker tools run, so
they see the host's containers. The bot has no socket.

`:ro` on that mount makes the socket *file* read only. It does not restrict the
Engine API behind it, and socket access is root-equivalent on the host. What
the agent may change is set by `policy.toml` and enforced by `agent/policy.py`.
It does not come from the flag. Compose mounts `policy.toml` writable into
`api` only, so the web app and the bot's `/stop` can change the mode through
`PUT /policy/mode`. A change of mode, from the web, from `/stop` or in the file,
takes effect at the agent's next step, with no restart.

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

**Persist `./data`.** It holds three SQLite files:

| File | Losing it means |
|---|---|
| `agent.db` | The watch list, the transition history behind the digests, the audit log, the schedules and goals, and the alerts still waiting for a run or a post are gone. |
| `memory.db` | Every channel's conversation context is gone; the bot answers fresh. |
| `web/auth.db` | Everyone who can sign in to the web app is gone; create the first admin again. |
| `memory/` | The agent's notes (`agent.md`, `users/`) and the operator's `org.md` are gone; the agent starts with empty files. |

Compose mounts `./data:/app/data` into `api` only, and `./data/web:/app/data`
into `web`. Nothing else in this stack is stateful.

Back up with the services stopped, since they hold the files open:

```bash
docker compose stop
cp -r data data.bak
docker compose start
```

Or live, with SQLite's own backup:

```bash
sqlite3 data/agent.db  ".backup 'backup/agent.db'"
sqlite3 data/memory.db ".backup 'backup/memory.db'"
sqlite3 data/web/auth.db ".backup 'backup/auth.db'"
cp -r data/memory backup/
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

In Discord, `/status` checks Docker access: it lists containers over the Docker
socket and shows the configured endpoints, with no model call. It reports the
endpoints the monitor polls without probing them itself. A mention or
`/investigate` is the end-to-end check, since it goes from the bot through the
API to the model.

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

A new variable the web app needs, such as `BETTER_AUTH_SECRET`, has to be in
the host's `.env` before the commit that needs it reaches `main`: without it
`web` exits, the health check fails, and the deploy rolls back.

The mode in `policy.toml`, whether set from the web or by hand, survives every
deploy: the script puts the shipped file back, fast-forwards, and sets the mode
again, so a new shipped mode does not reach a host that is already running. Git writes a new `policy.toml`, but a bind mount keeps showing the old
file, so the script copies the result back into the file the containers have. Any other change made by hand on the
host survives a deploy unless the incoming commit changes the same file. Then
the fast-forward fails and the script reports it instead of overwriting it.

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
