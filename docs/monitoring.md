# Monitoring, alerts, and digests

Three background jobs start with the bot: a poller that watches infrastructure,
a scheduler that posts digests, and a loop that posts a periodic status
snapshot.

## The monitor

`agent/bot/monitor.py` runs every `MONITOR_INTERVAL_SECONDS` (floored at 10s)
and does three independent passes.

### Containers

Enabled by `DOCKER_MONITOR=true`. Each cycle it lists containers and compares
each one's state to what it saw last time.

Scope is containers whose name contains `DOCKER_NAME_FILTER`, plus anything
explicitly on the watch list. An empty filter means every container. State for
anything that falls out of scope gets pruned.

What fires an alert is a transition, not a state. The first time a container is
seen, its state is recorded and nothing is sent. Only a change fires:

| Transition | Result |
|---|---|
| `running` → anything else | Critical alert to `DISCORD_ALERT_CHANNEL_ID`, `down` recorded in the event log |
| not running → `running` | Recovery notice to `DISCORD_STATUS_CHANNEL_ID`, `up` recorded |

Baselining on first sight is deliberate: a container that is already down when
the bot starts is not a new event, and alerting on it would mean a false alarm
on every restart.

### Endpoints

`MONITORED_ENDPOINTS` is a comma-separated list of `name=url` pairs:

```
MONITORED_ENDPOINTS=prometheus=http://localhost:9090/-/healthy,loki=http://localhost:3100/ready
```

Each is probed every cycle. Anything below a 4xx counts as up; a 4xx, 5xx, or a
connection failure counts as down. The same baseline-then-edge rule applies, to
the same two channels. Malformed entries are skipped.

### PromQL alert rules

`PROMETHEUS_ALERT_RULES` is a comma-separated list of `name=promql`:

```
PROMETHEUS_ALERT_RULES=target_down=up == 0,saturated=rate(cpu[5m]) > 0.9
```

Only the first `=` separates the name from the expression, because a PromQL
expression usually contains one. A rule fires when its query returns any series
at all, so the expression should be a condition (`up == 0`), not a value
(`up`), or it fires forever.

The same baseline-then-edge rule applies: a rule already firing at startup is
recorded, not alerted. A query Prometheus rejects, or that cannot be run because
the backend is unreachable, is logged and skipped — it never counts as resolved,
since "we could not check" and "it is fine" are different facts.

A rule that starts firing alerts `DISCORD_ALERT_CHANNEL_ID` and, when
`DISCORD_INCIDENT_CHANNEL_ID` is set, hands the rule to the agent through the
API and posts the resulting investigation there. That costs one agent run per
firing edge, not per cycle. Each rule has its own thread, `incident:<rule>`, so
the next firing continues what the agent found last time. Unset the incident
channel and no investigation runs.

### Security rules (LogQL)

With `LOKI_URL` set, three LogQL rules run each cycle over the last 5 minutes of
the nodes' journals (`log_rules` in `agent/tools/security.py`). They live in code,
not in an env var, because LogQL selectors contain commas.

| Rule | Fires when |
|---|---|
| `ssh_failed_logins_burst` | One source address makes more than 20 failed SSH connections to a node (connections, not lines: each attempt logs two or three) |
| `ssh_login_unknown_key` | sshd accepts a login whose key is neither the agent's (`NODE_SSH_KEY`) nor in `KNOWN_KEY_FINGERPRINTS`, or a login without a key |
| `user_or_admin_group_change` | A user is created, or someone is added to or removed from the `sudo` or `docker` group |

A rule fires when its query returns anything. The alert names the nodes, and
for the burst rule the source address, from the result's labels. Unlike the
PromQL rules there is no silent baseline: these rules match events, which age
out of the window, so a rule already firing at startup alerts (a bot restart
during an event may repeat an alert, but never drops one). Otherwise they
behave the same: an alert on the edge, an incident when the incident channel is
set, and a failed query is skipped, never read as resolved. Each query waits at
most 5 seconds, and an unreachable Loki ends that cycle's rules at the first.

## The watch list

`/watch <container>` adds a container to `watched_containers` in `data/agent.db`.
Watched containers are always in monitoring scope whatever `DOCKER_NAME_FILTER`
says, which is the point of the list. `/unwatch` removes, `/watchlist` shows.

Names are stored as their real Docker names; lookups are separator-agnostic, so
`/unwatch node_exporter` removes `node-exporter`.

## The event log

Every transition is written to the `events` table whether or not an alert
channel is configured. The digests read it, so the log has to exist even when
nobody is being paged. It gets trimmed on write to 90 days, so a crash-looping
container cannot grow it without bound.

## Scheduled digests

`agent/bot/digest.py` fires once a day at `REPORT_HOUR_UTC` and posts to
`DISCORD_REPORTS_CHANNEL_ID`. Unset that channel and both digests are disabled.

The daily digest gives current state, then every transition in the last 24
hours, or `- no changes`.

The weekly one also posts on `WEEKLY_REPORT_WEEKDAY`. It covers
`DIGEST_LOOKBACK_DAYS` and pairs `down` and `up` events into per-target outage
counts and total downtime:

```
- `loki` — down 3×, total 2h45m
- `api` — down 1×, total 18m, still down
```

An outage with no matching recovery counts as still down, measured to now.

The posted weekly digest also explains flapping. Any target that went down
twice or more gets handed to the agent through the API, on the thread
`digest:weekly`, which investigates it with the same tools it uses for
`/investigate` and adds a **Why** section. A template can count restarts, but
only the agent can read the logs and say what caused them.

Apart from that section the digests are the raw lists, with no model call. Long
reports are chunked to fit Discord's embed limit; in a forum channel the whole
digest becomes one thread.

Render either on demand with `/digest daily` or `/digest weekly`, or with
`GET /digest/{kind}` on the API. A digest rendered on demand has no **Why**
section and asks no model.

## Status snapshots

`agent/bot/digest.py` also runs a loop on `STATUS_INTERVAL_HOURS` that posts the
current state of every watched container and endpoint to
`DISCORD_STATUS_CHANNEL_ID`. Unset that channel and the loop posts nothing.

It renders the same snapshot the daily digest opens with, so a status post and
the top of a digest agree by construction. The first one fires when the bot
starts, which doubles as confirmation that the monitor came up with the scope
it was meant to have.

This is a level, not an edge. It reports what is true now whether or not
anything changed, which is what makes an idle channel meaningful: a snapshot
that arrives on schedule showing everything up is evidence the bot is alive,
where silence is not. Transitions remain the monitor's job, and recovery
notices land in the same channel.

## Log forwarding

Setting `DISCORD_LOG_CHANNEL_ID` mirrors INFO-and-above logs into a channel,
which makes tool calls visible live during a demo. `discord.*` loggers are
excluded and `httpx`/`httpx2` are quieted to WARNING, since one INFO line per
HTTP request would flood the channel.

Records are queued rather than sent from `emit()`, so logging never blocks on
Discord. A pump drains the queue on a one-second window and packs what it finds
into as few 1900-character code blocks as fit, which keeps a burst to one or two
messages instead of one per line. The queue holds 1000 records; past that,
records are dropped rather than allowed to grow without bound.

What lands there is the operational trail: every monitor transition, every alert
and report posted, and for each question the channel it came from, the tools the
run called, and how long it took. Failures inside the pump print to stderr, not
to the log, since logging a forwarding failure would feed the forwarder.
