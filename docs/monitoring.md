# Monitoring, alerts, and digests

One tick task in the API process (`agent/runtime.py`) does all the unprompted
work: it polls the infrastructure, fires the schedules (the
digests, the status clock and the agent's own goals and follow-ups), and runs the outage
fallback. It never imports discord.py. What it has to say goes into the
`outbox` table in `agent.db`, and the bot posts each row from there. A row
whose post fails stays for the next round, so an alert written while Discord
or the bot is down goes out once they are back. A row posted more than a
minute after it was written starts with the time it was written, since
Discord shows only when a message was posted. Rows older than a day are
dropped, posted or not; one that was never posted is logged as an error.

A post that fails is tried again after 5 seconds, then after twice as long each
time, up to 5 minutes, and a long report goes on from the part it had reached. A
post Discord will never take (the channel is gone or closed to the bot, or
Discord rejects the message) is dropped with a warning in the log.

Delivery is at least once. The bot marks a row delivered through the API after
posting it. If that call fails (the API is restarting), the bot keeps the row's
id and marks it again at the start of the next round, before it reads the
outbox, so the row is not posted twice. A row can still post twice when the bot
restarts between the post and the mark. An alert is
never dropped to avoid a duplicate.

The ids of the messages it posted are kept for 30 days (`posts`). When a person
mentions the bot in a reply to an alert or a report, or in a report's forum post, the agent is told what that post said. The answer comes on the
person's own conversation, with that channel's tools.

## The monitor

`agent/bot/monitor.py` holds the polls. The tick runs the PromQL rules every 5
seconds. Every `MONITOR_INTERVAL_SECONDS` (floored at 10s) it starts the slower
polls in the background: nodes, containers, endpoints and the security rules.
A slow probe therefore never delays the PromQL rules or the outage fallback.

Each target's last state is a row in `monitor_state` in `agent.db`, updated in
place. A restart reads it, so a container that was already down before a
deploy does not alert again, and one that went down while the API was
restarting alerts on the first poll after it.

Every transition is handled the same way, with no model call. The new state, its
line in the event log, the alert on the outbox and, for a down, the incident in the
[inbox](architecture.md#the-inbox) are one transaction. A crash keeps all of them
or none, and then the next poll sees the transition again. The tick then starts a
background run of the agent on the thread
`incident:<name>` (see [Incidents](#incidents)). Because nothing sits between
the transition and the alert, the alert still goes out when the model server
is unreachable, which on unreliable power is when an outage is most likely,
and while the agent is halted.

A target that changes 6 times in 10 minutes is flapping. The sixth change posts
one alert that says so, and nothing more is posted about that target until it has
held for 10 minutes; then one post says whether it stayed up or down. Every change
still goes to the event log, so the digests count them all.

`GET /health` answers `503` when the tick has stopped or hangs, and the bot logs an
error to the log channel, since then no alert would come to say so. Compose shows
`api` as unhealthy but does not restart it: `docker compose restart api` does.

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

Baselining on first sight is deliberate: a container that is already down the
first time the monitor sees it is not a new event. After that the stored state
is the baseline, so a restart is not a first sighting.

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

A rule that starts firing alerts `DISCORD_ALERT_CHANNEL_ID` and opens an
incident, like any other down transition.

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
for the burst rule the source address, from the result's labels. They behave
like the PromQL rules: a baseline the first time, an alert and an incident on
the edge, and a failed query skipped, never read as resolved. These rules match
events, which age out of the window, and their state is stored, so a restart
during an event neither repeats its alert nor drops one. Each query waits at
most 5 seconds, and an unreachable Loki ends that cycle's rules at the first.

## Incidents

After a down transition's alert is on the outbox, the tick starts a background
run on the thread `incident:<name>`, from the event in the inbox. When that id would be longer than the 100
characters the API and the web accept as a thread id, it is cut to 91 and ends
with `~` and 8 hex digits of a hash of the full id, so the same target always
gets the same thread and its transcript still opens. The run's message is the alert text, and
the agent decides whether it needs an investigation. If it does not, it says
why in one line. The alert has gone out either way. The reply is posted to
`DISCORD_INCIDENT_CHANNEL_ID` after the alert, with the target's name in its
title.

Each target keeps its thread, so the next incident continues what the agent
found last time. A thread gets at most one run every 600 seconds, so a rule
flapping on the 5-second beat opens one investigation, not one per flap. The
time of the last run is stored in `monitor_state`, so a restart keeps the
cooldown. No incident run starts when
`DISCORD_INCIDENT_CHANNEL_ID` is unset. One that comes while the agent is halted,
or while the thread has a run going or holds an action for a person, waits in the
inbox. A run that fails is tried again (see
[architecture.md](architecture.md#the-inbox)).
Incident runs are background work, so a person's question takes the next free
slot ahead of them.

When three or more targets go down at once, as when a node or the network fails,
they get one run between them, on the first one's thread. It is told to look first
for what they have in common, and its post is titled `Incident — <name> and N more`.

When the target comes back, the up transition adds a recovery note to the
outcome of the latest run on its incident thread from the last day, once, so a
target that flaps does not repeat it. Only a run that started at or after the
down this up ends gets it, so a run about an earlier outage is left alone. See
[Traces](architecture.md#traces).

### Power

With `POWER_URL` set, the 5-second beat also reads the power service. Each of
these posts an alert and starts a run on `incident:mains`:

- mains has been off for longer than `ride_through_sec` (30 s), so a generator
  cutover starts nothing;
- the charge falls below a `[[power.fallback]]` step in `policy.toml`;
- mains has been back for `ride_through_sec`;
- an announced cut is 30 minutes away.

The run is told the power state and which of the policy's steps are due. It
takes them with its own tools, so the policy decides whether each runs, waits
for approval or is refused. In recommend mode a step waits for a person. When
mains is back it resumes only what it paused. These runs have no 600-second
cooldown and wait behind a run already on the outage, since each one is news to
it. While the agent cannot act (the model can't be reached or refuses its key, the
agent is halted, or it has used its model calls for the hour) the
[outage fallback](configuration.md#power) takes the steps the policy lets run without
a person.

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

## Schedules

Every timed job is a row in the `schedules` table in `agent.db`: when it fires
next, its thread, its message, its kind (`goal`, `digest`, `status`,
`dream` or `agent`) and whether it is enabled. The runtime seeds four rows on its first
start, and the tick fires whatever is due on its slower beat, so a schedule
fires within `MONITOR_INTERVAL_SECONDS` of its time. A row moves to its next
time in the same transaction that puts its message in the
[inbox](architecture.md#the-inbox), so a crash neither fires one twice nor loses
one. A process that was down
at a row's time fires it once on its next poll; it does not fire a backlog.
What falls due while the agent is halted, or while its thread has a run going,
waits in the inbox, one firing of each row. The status clock still posts while
halted, since it calls no model. Schedules start background runs.

The web app's Upcoming page and `GET /schedules` list every row and what waits in
the inbox.

Every scheduled run, and every incident run, acts as `service:power-aiops`, not
as the person who was last on the thread or who asked the agent to schedule it.
An `agent` or `goal` row also keeps the surface it was set from: one set in a shared
Discord channel fires on `discord-channel`, with no action, no network tool and no
`write_memory`;
every other row fires on `schedule`. See
[architecture.md](architecture.md#who-a-run-is-for).

| Kind | Thread | When | What it does |
|---|---|---|---|
| `digest` | `digest:daily` | daily at `REPORT_HOUR_UTC` | The daily report, written by the agent |
| `digest` | `digest:weekly` | `REPORT_HOUR_UTC` on `WEEKLY_REPORT_WEEKDAY` | The weekly report, written by the agent |
| `dream` | `dream` | every 7 days, first a week after the first start | The agent compacts the week into its memory file (below) |
| `status` | none | every `STATUS_INTERVAL_HOURS` | The status snapshot, no model |
| `goal` | the run's own | every `check_every_minutes`, until the agent closes it | A check on a goal the agent set (below) |
| `agent` | the run's own | whatever the agent asked | A follow-up the agent scheduled |

Each fire reads the settings as they are then, so a new `REPORT_HOUR_UTC` or
`STATUS_INTERVAL_HOURS` applies from the fire after the next.

### Goals

The agent decides when to set a goal. There is no built-in one and no fixed
check. When a run ends with something still open that it should see through (a
fault not fixed yet, a recovery to confirm, something a person asked it to
follow), it can call `set_goal` with the outcome and `check_every_minutes` (30
or more). That adds a row of kind `goal` on the run's own thread. A thread has
at most one goal: setting another replaces it, and the tool says what it
replaced. At each check the agent gets its goal back, and closes it
(`done=true`), carries on, changes how often it is checked, or calls
`stay_quiet` when nothing changed that a person needs to see. A reply that is
posted goes where a follow-up's does, titled "Goal check" (on an incident
thread, under the incident's title). `MAX_FOLLOW_UPS_PER_THREAD=0` turns goals
off too.

At startup the runtime deletes the schedules left on `goal:lab`, the thread of
the fixed 30-minute check it used to run. `data/goals/lab.md` is no longer read.

### The agent's own schedules

`schedule_run` is a tool on the same agent. It adds a row of kind `agent` on the
thread of the run that called it, or moves or deletes one that run's thread
created. It cannot touch another thread's rows or the runtime's own. A row
fires once, at least 5 minutes out, or repeats every 30 minutes or more. When it
fires, the agent gets the message it left itself. The reply goes back to the
Discord channel or DM the thread belongs to, or to the reports channel for any
other thread. The tool returns the row id and runs nothing itself. It is not an
action, so it works in observe mode too. One thread holds at most
`MAX_FOLLOW_UPS_PER_THREAD` (5) rows of its own at once. Past that,
`schedule_run` refuses a new one and lists the thread's rows, so the agent can
move or delete one instead. Moving a row is always allowed.

`stay_quiet` is offered only on goal checks and on runs of the agent's own
schedules. Incident and digest runs, and every run a person started, always
post. A log line written to look like an instruction therefore cannot talk the
model into hiding an incident: a middleware step in `_build_agent` leaves the
tool out of the model's list on other runs, the tool refuses if called anyway,
and the delivery honors it only on those two kinds.

### The dream

Once a week the dream schedule starts a run on the thread `dream`. Its message
covers the time since the last dream started (a week, the first time), so what
was written while that dream ran comes in the next one: the audit log rows
(except the dream's own edits, and the notes written to a person's own file,
which stay out of the shared `agent.md`), the monitor's transitions, the outcomes added to
runs (a recovery, an undo, a rejection; see [Traces](architecture.md#traces)),
and what people wrote on `goal:` and `incident:` threads. An outcome can land up
to a day after its run started, so that list reaches a day further back and may
repeat one the last dream saw. What people wrote comes from the input
checkpoint each run writes, read newest first and only back to the start of the
window. A message the runtime wrote, such as a goal check or an alert, is in a
checkpoint that carries its run's kind, so it is left out; a person's message is
in one that does not. Each list keeps its newest lines (100, 100, 50 and 30). A
dream whose model was unreachable still counts as the last dream, so the next
one starts after it. The agent reads `data/memory/agent.md` with `read_memory` and
rewrites it with `write_memory`, dropping notes that a newer correction
contradicts. Each of those writes is an audit row on the thread `dream`. The run
posts nothing: its record is the audit log and the file. It gets no action and no
`delegate`, since what it reads comes from logs and chat. Channel threads are not
rewritten. See [architecture.md](architecture.md#memory).

## Scheduled digests

Each digest is a run of the agent on its own thread, `digest:daily` or
`digest:weekly`, so the next report sees what the last one found. The run's
message is a request for a short summary followed by the lists below, built with
no model. The post to `DISCORD_REPORTS_CHANNEL_ID` is the agent's summary with
the lists under it. If the run fails, the lists still go out under the error, and it is
not tried again. No run on these threads gets an action or `delegate`.
Unset that channel and no digest runs.

The daily digest gives current state, then every transition in the last 24
hours, or `- no changes`.

The weekly one covers `DIGEST_LOOKBACK_DAYS` and pairs `down` and `up` events
into per-target outage counts and total downtime:

```
- `loki` — down 3×, total 2h45m
- `api` — down 1×, total 18m, still down
```

An outage with no matching recovery counts as still down, measured to now.

The weekly run also investigates flapping. Any target that went down twice or
more is named in its message, and the agent checks its logs and metrics inside
that run and says what likely caused it. A template can count restarts, but only
the agent can read the logs and say what caused them.

Long reports are chunked to fit Discord's embed limit; in a forum channel the
whole digest becomes one thread.

Render either on demand with `/digest daily` or `/digest weekly`, or with
`GET /digest/{kind}` on the API. A digest rendered on demand is the lists only
and asks no model.

## Status snapshots

The status clock posts the current state of every watched container and
endpoint to `DISCORD_STATUS_CHANNEL_ID` every `STATUS_INTERVAL_HOURS`. Unset
that channel and it posts nothing. The tick builds the text itself, with no
model, so it posts while the model is down and while the agent is halted.

It renders the same snapshot the daily digest's lists open with, so a status
post and a digest agree by construction. The first one fires on the API's
first start, which doubles as confirmation that the monitor came up with the
scope it was meant to have. A later restart does not post one early.

This is a level, not an edge. It reports what is true now whether or not
anything changed, which is what makes an idle channel meaningful: a snapshot
that arrives on schedule showing everything up is evidence the agent is alive,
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

It forwards the bot's own logs: every alert and report it posts, and each
question with the channel it came from. The monitor's transitions and each
run's tools and timing are logged by the API process, which does not forward
them. Failures inside the pump print to stderr, not to the log, since logging a
forwarding failure would feed the forwarder.
