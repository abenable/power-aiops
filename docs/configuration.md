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
| `DISCORD_REPORTS_CHANNEL_ID` | unset | Where scheduled digests go, and the replies of the agent's own goal checks and schedules on threads that are not a Discord channel. Unset disables the digests. A forum channel works, and each digest opens its own thread. |
| `DISCORD_INCIDENT_CHANNEL_ID` | unset | Where the agent's run on an incident is posted when a container, node or endpoint goes down or a rule starts firing. Unset skips the run entirely; the alert still goes out. |
| `DISCORD_LOG_CHANNEL_ID` | unset | Mirror INFO+ logs into Discord, batched into one message per second. |

Under Compose the bot reads no `.env`. It gets `DISCORD_BOT_TOKEN`,
`DISCORD_GUILD_ID`, `DISCORD_LOG_CHANNEL_ID`, `DISCORD_REPORTS_CHANNEL_ID`,
`API_KEY` (the value of `BOT_API_KEY` when that is set) and `API_PORT` from `docker-compose.yml`, which takes them from
`.env`. The alert, status and incident channels are used by `api`, which puts
each post on the outbox for the bot.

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
| `MAX_CONCURRENT_RUNS` | `2` | Runs of the agent in flight at once, across conversations. Further runs queue; when a slot frees, a person's question starts before scheduled, incident and delegated work. Each conversation has one run at a time whatever this says. Raise it if the model server can take more parallel requests. |
| `MAX_MODEL_CALLS_PER_HOUR` | `120` | Model calls allowed across all runs in the last hour, counted from the `model` rows in `run_steps`. A hook checks the count before each call and ends the run with an explanation once it is reached, logged in the audit as event `ended`, action `spend`. `0` allows none. A call by the summarizer and a retry count once they have happened. |
| `MAX_RUNS_PER_THREAD_PER_HOUR` | `20` | Runs started with a new message on one conversation (a Discord channel or DM, a web chat, an incident thread) in the last hour, counted from the `runs` table. Past it the supervisor refuses the next one with `Busy`, so one busy channel cannot use up `MAX_MODEL_CALLS_PER_HOUR`, which the heartbeat, incidents and digests share. People's messages, scheduled follow-ups and a delegated run's answer all count; a refused follow-up or answer waits in the inbox and is tried again. An approval decision does not, and neither does a run resumed at startup. Read at every submit. `0` refuses every new message. |
| `MAX_FOLLOW_UPS_PER_THREAD` | `5` | Follow-ups one conversation may have waiting at once: the rows `schedule_run` made on its thread, repeating ones included. Past it, `schedule_run` refuses a new one and lists the thread's rows to move or delete. `0` allows none, and no goals (`set_goal`). |
| `APPROVAL_EXPIRES_MINUTES` | `60` | Minutes an action held for a person may still be approved, and that an approval holds if a restart delays the run. After that the request is closed as `expired` and the agent has to ask again. A request on an incident also closes when the incident is over. Undoing a pause (`restore_load`, `unpause_container`) never expires. `0`: no time limit. |
| `MAX_CONTEXT_TOKENS` | `12000` | Threshold at which `SummarizationMiddleware` compresses older turns into a summary. |
| `AGENT_ENV` | `production` | Stored on every run as `agent_env`, so runs from a lab or a test database can be told apart from the real ones. Any string. |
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
| `NODE_SSH_USER` | blank | SSH user for bare-host targets in `NODES`, for the host reads (`node_inspect`, `node_journal`, `read_node_file`) and for the node actions, which run their root commands as `sudo -n <fixed argv>`, so this user needs passwordless sudo (the testbed's `admin` has it). The reads reach a `unix://` node such as `ctl` at `127.0.0.1`, which works because the agent's containers use host networking; no node action runs on `ctl`. |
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
| `MONITOR_INTERVAL_SECONDS` | `60` | Interval of the node, container, endpoint and log-rule polls and of the schedule check. Floored at 10s. The PromQL rules and the outage fallback run every 5s regardless. |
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
| `POWER_URL` | blank | The power service ([power/README.md](../power/README.md)), e.g. `http://127.0.0.1:9300` on `ctl`. Set, it turns on `get_power_state` and `estimate_runtime`, the web's mains and battery panel, the outage alerts and runs, and the outage fallback in `policy.toml`'s `[power]` table. Blank leaves them all off. |

The power service has its own settings (`POWER_HOST`, `POWER_PORT`, `POWER_TOKEN`,
`POWER_DATA_DIR`, `POWER_CONFIG`), listed in its README. Keep `POWER_TOKEN` in `power.env`,
not `.env`: `api` reads `.env`, and the agent must not hold the token that switches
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

With `POWER_URL` set, an outage needs no alert rule. The API reads the power service every 5 seconds
and starts a run on `incident:mains` when mains has been off for longer than `ride_through_sec`, as the
charge falls below each `[[power.fallback]]` step, when mains is back, and 30 minutes before an announced
cut. See [monitoring.md](monitoring.md#power). Leave the `mains_off`, `battery_low` and `cut_soon` rules
above out, or each event alerts twice.

The outage fallback runs the `[[power.fallback]]` steps in `policy.toml` while mains is off and the
agent cannot act: two checks in a row found the model unreachable, refusing the agent's key or failing
its last three calls, the agent halted, or its model calls for the hour used up. The audit row says which.
It does only what the policy lets run without a person: listing a step
doesn't override observe, recommend or a protecting rule, and no step touches `ctl`. It runs in
the API process. Its state (the steps fired and the undos owed) is a checkpoint on the thread
`fallback` in `data/memory.db`. A check that has nothing to do (mains up with nothing owed, or an
outage still inside `ride_through_sec`, or observe mode) runs no graph and writes no checkpoint.
An undo that works is added to the outcome of the recent incident run on each container or node
it put back, if that target is still down and the run started after it went down. A paused container
counts as down; a capped node does not, so a cap's undo is noted on no run.

## Scheduled digests and status

| Variable | Default | Purpose |
|---|---|---|
| `REPORT_HOUR_UTC` | `5` | Hour (UTC) the daily digest posts. `5` is 08:00 in EAT (UTC+3). |
| `WEEKLY_REPORT_WEEKDAY` | `0` (Monday) | Weekday the weekly digest also posts. |
| `DIGEST_LOOKBACK_DAYS` | `7` | Window the weekly digest covers. |
| `STATUS_INTERVAL_HOURS` | `2` | How often the status snapshot posts. Floored at 1h. |

These are rows in the `schedules` table;
see [monitoring.md](monitoring.md#schedules). Each row's next time is worked
out from these settings when it fires, so a change applies from the fire after
the next one.

The digest hour is expressed in UTC, not local time, so a deployment in another
zone has to convert. The weekly digest posts on its weekday in addition to the
daily one, both at the same hour.

## The HTTP API

| Variable | Default | Purpose |
|---|---|---|
| `API_HOST` | `127.0.0.1` | Interface `power-aiops api` binds. Without `API_KEY` it refuses to start on anything but loopback. |
| `API_PORT` | `8000` | Port `power-aiops api` binds, and the port the bot calls on `127.0.0.1`. Compose passes it to the bot. |
| `API_KEY` | unset | When set, every route except `/health` requires a matching `X-API-Key`. Unset leaves the API open. Compose passes it to the bot, which sends it on every call, unless `BOT_API_KEY` is set. |
| `BOT_API_KEY` | unset | A second key for the Discord bot, used only with `API_KEY` set. It opens the routes the bot uses and nothing else, only for people on Discord, and can lower the mode to observe but not raise it. Compose passes it to the bot in place of `API_KEY`. See [api.md](api.md#the-bots-key). |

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
| `DATABASE_URL` | `sqlite:///data/agent.db` | The watch list and event log. Relative paths resolve against the repo root. The checkpoints (`memory.db`) and the memory files (`memory/`) sit in the same folder. |
| `CHECKPOINT_KEEP_DAYS` | `7` | Days every step of a conversation is kept in `memory.db`. Once a day older steps are dropped, except those a transcript needs; no message is lost. `0` keeps every step. |

Conversation checkpoints live in `memory.db` beside it, derived rather than
configured separately, and opened only by `agent/memory.py`.

## Tracing

`LANGSMITH_TRACING=false` by default. Enabling it adds an upload and retry stall
to every LLM call, so only turn it on if you are actively reading the LangSmith
dashboard. The agent keeps its own record of runs, model calls and tool calls
in `agent.db` either way ([architecture.md](architecture.md#traces)).

## A gotcha

`LLM_PROVIDER`, `LLM_API_KEY`, `GEMINI_API_KEY`, and `DISCORD_BOT_TOKEN` are
declared with a `validation_alias`. In code, `Settings(llm_provider="google")`
is silently ignored, and only `Settings(LLM_PROVIDER="google")` populates it.
This bites when constructing `Settings` in tests. From the environment it works
as you would expect.
