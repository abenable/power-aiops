# Configuration

Everything is environment variables, read by `agent/config/settings.py` from
the process environment and the nearest `.env`. Copy `.env.example` to `.env`
to start.

Blank is treated as unset for string settings, so a placeholder like
`DOCKER_HOST=` in a compose file behaves as if it were absent.

## Discord

| Variable | Default | Purpose |
|---|---|---|
| `DISCORD_BOT_TOKEN` | none | Required. The bot token. |
| `DISCORD_GUILD_ID` | unset | Sync slash commands to one guild (instant) instead of globally (up to an hour). |
| `DISCORD_ALERT_CHANNEL_ID` | unset | Where down-alerts go. Unset disables them. |
| `DISCORD_STATUS_CHANNEL_ID` | unset | Where recovery notices and the periodic status snapshot go. Unset disables the snapshot. |
| `DISCORD_REPORTS_CHANNEL_ID` | unset | Where scheduled digests go. Unset disables them. A forum channel works, and each digest opens its own thread. |
| `DISCORD_INCIDENT_CHANNEL_ID` | unset | Where an agent investigation is posted when a PromQL rule starts firing. Unset skips the investigation entirely. |
| `DISCORD_LOG_CHANNEL_ID` | unset | Mirror INFO+ logs into Discord, batched into one message per second. |

## LLM

| Variable | Default | Purpose |
|---|---|---|
| `LLM_PROVIDER` | `google` | `openai` for any OpenAI-compatible endpoint, `google` for Gemini/Gemma. |
| `LLM_MODEL` | `gemma-4-31b-it` | Model name, without a provider prefix. |
| `LLM_SUMMARIZER_MODEL` | blank | Cheaper model for context summarization. Blank reuses `LLM_MODEL`. |
| `LLM_BASE_URL` | `https://llm.marconilab.org/v1` | `openai` provider only. Exported as `OPENAI_API_BASE`. |
| `LLM_API_KEY` | blank | `openai` provider only. Exported as `OPENAI_API_KEY`. Many self-hosted endpoints accept any value. |
| `GEMINI_API_KEY` | blank | `google` provider only. Exported as `GOOGLE_API_KEY`. |

The provider and model are combined into a `provider:model` identifier
(`settings.model_id`) and handed to `create_agent`. Credentials reach the client
through the environment; see [architecture.md](architecture.md#the-model).

## Agent behaviour

| Variable | Default | Purpose |
|---|---|---|
| `MAX_TOOL_STEPS` | `20` | Tool calls allowed per run. The call that would exceed it is not executed and the run ends. Counts **tool calls**, not model turns. |
| `MAX_CONTEXT_TOKENS` | `12000` | Threshold at which `SummarizationMiddleware` compresses older turns into a summary. |
| `LOKI_MAX_LIMIT` | `500` | Hard cap on log lines any Loki query may return. |
| `RANGE_MAX_HOURS` | `6` | Hard cap on the window of any range query. |
| `POLICY_FILE` | `policy.toml` | The operating policy: which actions may run, on which containers, in which autonomy mode, and the outage fallback (`[power]`). Relative paths resolve against the repo root. Missing or invalid means observe, and no action runs. See [architecture.md](architecture.md#actions-and-the-operating-policy). |

## Data sources

| Variable | Default | Purpose |
|---|---|---|
| `PROMETHEUS_URL` | blank | Blank leaves the four Prometheus tools out of the agent's tool set entirely. |
| `LOKI_URL` | blank | Blank leaves the five Loki tools (`ssh_logins` and `privilege_events` among them) and the security rules out. |
| `PROMETHEUS_TOKEN` | blank | Sent as `Authorization: Bearer` when set. |
| `LOKI_TOKEN` | blank | Same, for Loki. |
| `DOCKER_HOST` | `unix:///var/run/docker.sock` | Set `tcp://host:2375` for a remote daemon. Ignored when `NODES` is set. |
| `NODES` | blank | One `name=target` pair per machine, space- or comma-separated, in the same form as the testbed's `hosts.env`. A target is a Docker URL (`unix://`, `tcp://`, `ssh://user@host`) or a bare host, reached as `ssh://NODE_SSH_USER@host`. Set, it turns on the node tools and node alerts, and container names become `node/container`. Blank: one Docker host, unqualified names. |
| `NODE_SSH_USER` | blank | SSH user for bare-host targets in `NODES`, and for the host reads (`node_inspect`, `node_journal`, `read_node_file`). Those reach a `unix://` node such as `ctl` at `127.0.0.1`, which works because the agent's containers use host networking. |
| `NODE_SSH_KEY` | blank | Private key for those SSH connections. `known_hosts` is kept beside it, and new hosts are accepted on first contact. Blank uses ssh's own defaults (`~/.ssh`). Its fingerprint is read from it (or from the `.pub` beside it) so that `ssh_logins` counts the agent's own logins instead of listing them. |
| `EXPECTED_CONTAINERS` | blank | Containers each node should run, for `unexpected_containers`: `node=name,name` groups separated by `;`, with `*` for every node and shell-style patterns allowed. For the testbed: `*=node-exporter,cadvisor,alloy;ctl=prometheus,loki,grafana,bot,api,web`. Without `NODES`, the local Docker host is checked against the `*` entry. Blank lists every container as not expected. |
| `KNOWN_KEY_FINGERPRINTS` | blank | `SHA256:...` fingerprints of the operators' SSH keys (`ssh-keygen -lf key.pub`), any separator. A login by any other key, except the agent's, is flagged by `ssh_logins` and fires the `ssh_login_unknown_key` rule. |
| `AGENT_SOURCE_ADDRESSES` | `127.0.0.1 192.168.88.10 192.168.88.20 100.69.79.54` | Where the agent's own SSH logins come from: `ctl` over loopback, cable, wifi and the testbed tailnet. A login with the agent's key (`NODE_SSH_KEY`) from these addresses is counted, not listed; from any other address it is listed, flagged, and fires `ssh_login_unknown_key`, since someone else has a copy of the key. The security responses never block these, keep them through isolation, never end a session from them, and refuse to isolate a node reached at one of them. |

## Monitoring

| Variable | Default | Purpose |
|---|---|---|
| `DOCKER_MONITOR` | `false` | Poll containers and alert when one stops. |
| `DOCKER_NAME_FILTER` | blank | Only track containers whose name contains this. Blank tracks every container. The watch list is added on top either way. |
| `MONITORED_ENDPOINTS` | blank | Comma-separated `name=url` pairs polled each cycle. Blank disables endpoint probes. `llm=https://llm.marconilab.org/health/liveliness` checks the model endpoint without a key. |
| `MONITOR_INTERVAL_SECONDS` | `60` | Poll interval. Floored at 10s. |
| `PROMETHEUS_ALERT_RULES` | blank | Comma-separated `name=promql` rules, evaluated every 5 s in their own loop, apart from the poll above. A rule fires when its query returns any series. A rule opens at most one investigation every 10 minutes, however often it flaps. Only the first `=` separates the name, so `up == 0` works. A rule can't contain a comma. Rules for the router and internet paths are in [tool-plans/network.md](tool-plans/network.md#probes-and-alert-rules). |

Rules for the testbed's node health, one per line here but joined with commas in
`.env`. A rule must not contain a comma itself, because the setting is split on
them, so each uses a single label matcher and no `by (a, b)`:

```
node_disk_full=100 * (1 - node_filesystem_avail_bytes{mountpoint="/"} / node_filesystem_size_bytes{mountpoint="/"}) > 90
node_root_readonly=node_filesystem_readonly{mountpoint="/"} == 1
node_clock_unsynced=node_timex_sync_status == 0
node_oom_kill=increase(node_vmstat_oom_kill[1h]) > 0
```

`node_clock_unsynced` also fires for the minute or so after a Pi boots, before
chrony has a source.

## Network tools

The router and tailnet tools are offered only at the access level the agent's credential grants; see [tool-plans/network.md](tool-plans/network.md#5-access-levels-to-the-router-and-the-tailnet) for what each level can do and how to create the credentials. An unknown level counts as `off`. `network_status` and `interface_status` need `PROMETHEUS_URL`; `path_check` needs `NODES`.

| Variable | Default | Purpose |
|---|---|---|
| `ROUTER_ACCESS` | `off` | `read` adds `router_view`; `write` also adds `router_block_address` and `router_unblock_address`. Needs the three settings below. |
| `ROUTER_HOST` | blank | The MikroTik's address (`192.168.88.1`). Also the `router` target of `path_check`. |
| `ROUTER_USER` | blank | The agent's RouterOS user. |
| `ROUTER_PASSWORD` | blank | Its password (ASCII only). Never logged or shown to the model. |
| `PROTECTED_ADDRESSES` | `100.100.162.105` (Able's laptop on the testbed tailnet) | Operators' devices: addresses or networks (`192.168.88.96/28`), separated by commas or spaces, that `router_block_address` and `block_address` never block, besides the router, every node's cable and wifi address and the agent's own. `isolate_node` keeps them, and `kill_session` never ends a session from them. An entry that does not parse turns the router write tools off, refuses every security response that checks addresses, and logs an error. Setting it replaces the default, so list the laptop too. |
| `TAILNET_ACCESS` | `off` | `local` adds `tailnet_status` (needs `NODES`); `read` adds `tailnet_devices`; `write` also adds `tailnet_deauthorize_device` and `tailnet_authorize_device`. `read` and `write` need the OAuth client below. |
| `TAILSCALE_TAILNET` | `-` | The tailnet's ID for the Tailscale API. `-` is the OAuth client's own tailnet. |
| `TAILSCALE_CLIENT_ID` | blank | Tailscale OAuth client ID. |
| `TAILSCALE_CLIENT_SECRET` | blank | Its secret. Never logged or shown to the model. |
| `TAILNET_PROTECTED` | `ctl` | Device names, separated by commas or spaces, that the tailnet actions never touch, besides the host the agent runs on. Compared in lower case on the first label, so an FQDN works too. |

## Power

| Variable | Default | Purpose |
|---|---|---|
| `POWER_URL` | blank | The power service ([power/README.md](../power/README.md)), e.g. `http://127.0.0.1:9300` on `ctl`. Set, it turns on `get_power_state` and `estimate_runtime`, the web's mains and battery panel, and the outage fallback in `policy.toml`'s `[power]` table. Blank leaves all three off. |

The power service has its own settings (`POWER_HOST`, `POWER_PORT`, `POWER_TOKEN`,
`POWER_DATA_DIR`, `POWER_CONFIG`), listed in its README. Keep `POWER_TOKEN` in `power.env`,
not `.env`: `bot` and `api` read `.env`, and the agent must not hold the token that switches
the supply and relays.

Set `COMPOSE_PROFILES=power` in `ctl`'s `.env` so the auto-deploy's
`docker compose up -d --build` also builds and restarts the power service.

The power plan's alert rules, for a Prometheus that scrapes the power service (one line in
`.env`, shown wrapped):

```
PROMETHEUS_ALERT_RULES=mains_off=power_mains_up == 0,
  mains_off_sustained=max_over_time(power_mains_up[30s]) == 0,
  brownout=power_supply_volts_min < 11.5 > 0,
  battery_low=power_battery_soc_ratio < 0.4,
  cut_soon=(power_shedding_next_start_timestamp_seconds - time()) < 1800 > 0,
  case_hot=power_node_temp_celsius > 70
```

`case_hot` stays silent until the power board's DS18B20s are wired.

The outage fallback runs the `[[power.fallback]]` steps in `policy.toml` while mains is off and the
model can't be reached. It does only what the policy lets run without a person: listing a step
doesn't override observe, recommend or a protecting rule, and no step touches `ctl`. Its state is
kept in `data/fallback.json`, beside the database.

## Scheduled digests and status

| Variable | Default | Purpose |
|---|---|---|
| `REPORT_HOUR_UTC` | `5` | Hour (UTC) the daily digest posts. `5` is 08:00 in EAT (UTC+3). |
| `WEEKLY_REPORT_WEEKDAY` | `0` (Monday) | Weekday the weekly digest also posts. |
| `DIGEST_LOOKBACK_DAYS` | `7` | Window the weekly digest summarizes. |
| `STATUS_INTERVAL_HOURS` | `2` | How often the status snapshot posts. Floored at 1h. |

The digest hour is expressed in UTC, not local time, so a deployment in another
zone has to convert. The weekly digest posts on its weekday in addition to the
daily one, both at the same hour.

## The HTTP API

| Variable | Default | Purpose |
|---|---|---|
| `API_HOST` | `127.0.0.1` | Interface `power-aiops api` binds. Without `API_KEY` it refuses to start on anything but loopback. |
| `API_PORT` | `8000` | Port `power-aiops api` binds. |
| `API_KEY` | unset | When set, every route except `/health` requires a matching `X-API-Key`. Unset leaves the API open. |

## The web app

Compose passes these to `web` and nothing else from `.env` except `API_KEY` and
`API_PORT`. See [web.md](web.md) for signing in and the two roles.

| Variable | Default | Purpose |
|---|---|---|
| `WEB_HOST` / `WEB_PORT` | `127.0.0.1` / `3000` | Where the web server listens. |
| `BETTER_AUTH_SECRET` | unset | Signs the session cookies. Required: the production server refuses to start without it, or with one shorter than 32 characters. Make one with `openssl rand -base64 32`. Changing it signs everyone out. |
| `BETTER_AUTH_URL` | unset | The address people usually open, for example `http://192.168.88.10:3000`. With an `http://` address the cookies work without HTTPS. Unset, each request's own address is used and accepted, which suits development. |
| `BETTER_AUTH_TRUSTED_ORIGINS` | unset | Every other address the app is opened at, comma separated, for example `http://ctl:3000,http://100.69.79.54:3000`. With `BETTER_AUTH_URL` set, signing in from an address that is in neither fails with "Invalid origin". |

Users and sessions are kept in `data/web/auth.db` (Compose mounts `./data/web`
into the container as `/app/data`).

## Storage

| Variable | Default | Purpose |
|---|---|---|
| `DATABASE_URL` | `sqlite:///data/agent.db` | The watch list and event log. Relative paths resolve against the repo root. |

Conversation checkpoints live in `memory.db` beside it, derived rather than
configured separately, and opened only by `agent/memory.py`.

## Tracing

`LANGSMITH_TRACING=false` by default. Enabling it adds an upload and retry stall
to every LLM call, so only turn it on if you are actively reading the LangSmith
dashboard.

## A gotcha

`LLM_PROVIDER`, `LLM_API_KEY`, `GEMINI_API_KEY`, and `DISCORD_BOT_TOKEN` are
declared with a `validation_alias`. In code, `Settings(llm_provider="google")`
is silently ignored, and only `Settings(LLM_PROVIDER="google")` populates it.
This bites when constructing `Settings` in tests. From the environment it works
as you would expect.
