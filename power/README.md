# The power service

The power service is one process on `ctl`. It reports mains, the battery and the node
relays as Prometheus metrics and a small JSON API (power plan, `docs/tool-plans/power.md`,
section 3). Only the sim backend exists so far. It models a battery, takes mains on or off and the supply volts
from `POST /supply`, and keeps relays as state. The hardware backend (INA219s, DS18B20s,
relays, the supply over Modbus) comes once the power board is wired.

## Run it

On `ctl`, with Compose. The service has its own profile, so a plain `docker compose up`
leaves it out; `COMPOSE_PROFILES=power` in `ctl`'s `.env` turns it on, so the auto-deploy's
`docker compose up -d --build` also rebuilds and restarts it.

```bash
echo "POWER_TOKEN=$(openssl rand -hex 16)" > power.env   # the operator's token; never in .env
chmod 600 power.env
echo "COMPOSE_PROFILES=power" >> .env
docker compose up -d power
```

Then set `POWER_URL=http://127.0.0.1:9300` in the agent's `.env` and recreate `bot` and
`api`. Without Docker: `POWER_TOKEN=... uv run python -m power.service`.

Under Compose, these go in `power.env`.

| Variable | Default | Purpose |
|---|---|---|
| `POWER_HOST` | `127.0.0.1` | Interface to bind. Keep it on loopback; Prometheus on `ctl` uses host networking. |
| `POWER_PORT` | `9300` | Port. |
| `POWER_TOKEN` | blank | Needed for every change and for `/log`. Blank refuses them all. |
| `POWER_DATA_DIR` | `data` | Holds `power-log.jsonl` and the energy counter, `power-energy.json`. |
| `POWER_CONFIG` | `$POWER_DATA_DIR/power.toml` | Optional settings file (below). Missing means the defaults. |

## API

| Endpoint | Token | Does |
|---|---|---|
| `GET /metrics` | no | Prometheus metrics: `power_mains_up`, `power_mains_loss_total`, `power_supply_volts`, `power_supply_volts_min` (lowest reading since the last scrape), `power_supply_amps`, `power_battery_volts`, `power_battery_amps`, `power_battery_soc_ratio`, `power_battery_runtime_seconds`, `power_relay_on{node}`, `power_shedding_next_*_timestamp_seconds` |
| `GET /state` | no | The same readings as JSON, mains changes in the last hour, the next load-shedding notice and a one-line summary. Never setpoints, and never who changed what. |
| `GET /runtime?load_w=` | no | Time left on battery at that load from the present charge. |
| `GET /schedule` | no | Load-shedding notices. |
| `POST /schedule` `{"start", "end", "source", "reason"}` | yes | Add a notice. Times need a time zone. |
| `DELETE /schedule` | yes | Clear every notice. |
| `POST /relays/{node}` `{"on", "reason"}` | yes | Switch a node's branch; returns the previous state. Protected nodes (`ctl`) and unknown names are refused. |
| `POST /supply` `{"on", "volts", "reason"}` | yes | Play outages, brownouts and generator cutovers. |
| `POST /reset` `{"reason"}` | yes | Supply at nominal, every relay closed, no notices, and in the sim a full battery. |
| `GET /log?since=` | yes | Every change to the supply, relays and schedule, with time, caller and reason. |

Send the token as `Authorization: Bearer $POWER_TOKEN`, and name the caller with
`X-Caller` (the log falls back to the client's address). The agent sends no token, so it
can read the state but cannot switch anything or read the log. Every change is appended to
`power-log.jsonl`, which a benchmark treats as ground truth.

An outage and its end, from the shell:

```bash
. ./power.env
curl -s -X POST localhost:9300/supply -H "Authorization: Bearer $POWER_TOKEN" \
  -H 'X-Caller: able' -H 'Content-Type: application/json' -d '{"on": false, "reason": "test outage"}'
curl -s localhost:9300/state
curl -s -X POST localhost:9300/reset -H "Authorization: Bearer $POWER_TOKEN" -H 'Content-Type: application/json' -d '{}'
```

## The sim and its settings

The sim steps once a second. Mains is up while the supply's volts are above the battery's,
as with the diode-ORed bus in the schematic. On battery, each node with its relay closed
draws its set wattage. On mains, the battery charges at 0.1 C until full. When the battery
is empty, its own low-voltage cut-off opens and the draw falls to zero.

`power.toml` (all keys optional; an unknown key stops the service from starting):

```toml
speedup = 60            # simulated seconds per real second: an hour on battery in a minute
nominal_volts = 13.6    # supply setpoint after /reset
protected = ["ctl"]     # nodes with no relay
capacity_wh = 42        # the simulated battery's real usable energy
full_volts = 12.8       # resting volts when full
charge_amps = 0.7

[nodes]                 # simulated draw per node, W; every node but the protected ones has a relay
ctl = 6
pi1 = 5
pi2 = 5
pi3 = 5
jetson = 8

[battery]               # what the runtime estimate assumes (power/runtime.py)
nameplate_wh = 84
capacity_ah = 7
cutoff_volts = 10.5
float_volts = 13.6
capacity_factor = 1.0
charge_efficiency = 0.85
curve = []              # [[load W, Wh from full to cut-off], ...] from the discharge runs
```

The sim does not export `power_node_watts`, so it cannot hide the Jetson's real rail
readings in the agent's node list.

## Runtime prediction

`power/runtime.py` follows section 4 of the plan. An energy counter tracks what the battery
has given since it was last full; it is saved every minute and on shutdown, and reset
after 10 minutes at float. Usable energy comes from the runtime curve, or half the
nameplate until the discharge runs exist. The load is averaged over 60 s, and near cut-off
a falling voltage can shorten the estimate. Every answer names its source, for example
"nameplate estimate", so the model doesn't take a guess for a measurement.

## On the nodes

`power-aiops-cap` is the helper the agent's `set_node_power_cap` runs over SSH as
`sudo -n /usr/local/sbin/power-aiops-cap low|full`. It sets a Jetson's nvpmodel mode or caps
a Pi's CPU clock, and prints the old setting. Calibrate it in
`/etc/default/power-aiops-cap` (`PI_LOW_MHZ`, `JETSON_LOW_MODE`, `JETSON_FULL_MODE`).

Install it on every node but `ctl` (the agent never caps its own host), with a sudoers line
that lets the agent's SSH user run exactly its two forms. The testbed's `bootstrap.sh` keeps a
copy and does this; update that copy when this file changes. By hand:

```bash
sudo install -m 755 power-aiops-cap /usr/local/sbin/power-aiops-cap
echo 'admin ALL=(root) NOPASSWD: /usr/local/sbin/power-aiops-cap low, /usr/local/sbin/power-aiops-cap full' \
  | sudo tee /etc/sudoers.d/power-aiops-cap
sudo chmod 440 /etc/sudoers.d/power-aiops-cap
sudo visudo -cf /etc/sudoers.d/power-aiops-cap
```
