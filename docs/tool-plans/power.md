# Power tools: plan

Status on 10 Dec. The agent reads `rpi_undervoltage_now`, `rpi_throttled_now`, `node_thermal_zone_temp` and `jetson_rail_power_mw` through `list_nodes` (`src/agent/tools/nodes.py`), can cap a container with `set_cpu_limit`, and the API already reports each container's `power-aiops.criticality` label. Nothing measures mains, the battery or a Pi's draw: `Testbed/cluster/README.md` lists the INA219 exporter as not built, and the web power card says the same. This plan covers the power tools, the power service they need, runtime prediction and the policy changes. Host maintenance, links and access control are in the node, network and security plans.

The proposal and budget, the October BOM (`Testbed/bom.tex`) and the schematic disagree on the power path (open question 1). This plan assumes the schematic in `Testbed/power_schematic.py`: supply and battery diode-ORed onto a 12 V bus, and per-node branches of fuse, INA219, buck converter and node. Relays go only on the branches the agent may cut (pi1, pi2, pi3, jetson). The tools see mains up or down, battery volts and amps, and a relay per node, so they don't change if the path does.

## 1. What an operator does about power

| Event | Operator's job | Tasks |
|---|---|---|
| Outage | Notice the supply is gone and the cluster is on battery. Work out the time left at the current load, then cut load in order: pause sheddable work, cap power (Jetson to 5 W, Pi clocks, container CPU), checkpoint and stop deferrable jobs, power off nodes last. Keep critical services, `ctl` and the switch up. Restore everything when mains returns. | 1, 6, 10, 16 |
| Brownout | Tell a supply dip from a software fault: did the rail dip at the time a node rebooted or throttled? Check rebooted nodes came back. Shed nothing unless the battery is discharging. | 2, 7 |
| Load shedding | Read the notice (start, duration). Before the start, check whether the battery covers the cut at the current load. If not, checkpoint deferrable jobs and shift them to the cloud, or defer them if the cloud link is down, then cap and shed until it does. Restore at the end. | 11, 15, 16 |
| Generator cutover | Ride through a gap of a few seconds: report it, shed nothing. | 12 |
| Heat (not a power event, but the fix is a power cap) | Tell a failed fan from high load; cap or power off the hot node. | 3, 9, 14 |

## 2. Proposed tools

Act tools go in `ACTIONS` with their reversibility flag and pass `PolicyMiddleware` like the existing actions. Read tools need no policy. Tasks are the Table 3.5 numbers.

| Tool | Read/act | What it does | Implementation | Undo | Default mode | Tasks | Build |
|---|---|---|---|---|---|---|---|
| `get_power_state()` | read | Mains up or down and since when; supply volts; battery volts, amps, state of charge, time left and how it was estimated; total draw; mains transitions in the last hour (observed, never injected commands); next load-shedding notice | `GET /state` on the power service | n/a | n/a | 1, 2, 10, 11, 12, 15, 16 | built on the sim backend; real readings once wired |
| `estimate_runtime(load_watts)` | read | Time left on battery if the load were `load_watts`, so the agent can compare options before acting | `GET /runtime?load_w=` | n/a | n/a | 10, 11 | built (sim) |
| `list_nodes`, `node_status` (extended) | read | Add each node's draw, case temperature, relay state, CPU MHz and Jetson power mode | New `QUERIES`: `power_mw` becomes `sum by (node) (power_node_watts * 1000) or sum by (node) (jetson_rail_power_mw{rail=~"POM_5V_IN\|VDD_IN"})` so the web card works unchanged; `case_temp_c` = `power_node_temp_celsius`; `cpu_mhz` = `max by (node) (node_cpu_scaling_frequency_hertz) / 1e6` (node-exporter's cpufreq collector); `power_mode` = `jetson_power_mode`, one new line in `power-metrics.sh` from `nvpmodel -q` | n/a | n/a | 3, 6, 7, 9, 14 | MHz, mode and the `power_mw` change built (mode needs its `power-metrics.sh` line); draw and case temperature once wired |
| `set_cpu_limit(container, cpus)` | act | Exists | Docker `update` | reversible, previous limit in the result | confirm | 10, 14 | exists |
| `set_node_power_cap(node, level)` | act | `level` is `low` or `full`. Jetson: 5 W or 10 W mode. Pi: cap the CPU clock at `PI_LOW_MHZ`, or lift the cap. The governor stays as it is, since every governor respects the cap | SSH `sudo /usr/local/sbin/power-aiops-cap low\|full`, a helper installed by `bootstrap.sh` that runs `nvpmodel -m 1\|0` on the Jetson or writes `scaling_max_freq` in each `/sys/devices/system/cpu/cpufreq/policy*` on a Pi, and prints the old setting | reversible: the other level. A Pi cap clears on reboot; the Jetson mode persists, so restoring must set it back | confirm | 10, 14, 16 | built; helper in `power/power-aiops-cap`, not yet on the nodes |
| `shed_load(criticality)` | act | Pause every running container on every node whose label matches `criticality` (`sheddable` or `deferrable`). Unlabelled containers count as critical and are never touched; `critical` is refused | Docker pause per container. Each container is also checked as `pause_container` against the policy and skipped unless that would run, so `ctl/prometheus` stays up even if mislabelled. One call is one action against `max_actions_per_incident` | reversible: `restore_load` | confirm for sheddable, recommend for deferrable | 10, 11 | built |
| `restore_load(criticality)` | act | Unpause the paused containers of that class | Docker unpause, same per-container check | reversible: `shed_load` | confirm | 16 | built |
| `power_on_node(node)` | act | Close the node's relay; wait up to 120 s for its node-exporter | `POST /relays/{node}` with `{"on": true}` | reversible | confirm | 16 | after wiring |
| `power_off_node(node, force=false)` | act | Halt the node, wait up to 90 s for its draw to fall, then open its relay. If the halt doesn't finish, leave the relay closed unless `force`. Refuses `ctl`, nodes with a running `critical` container, and nodes without a relay | SSH `sudo systemctl poweroff`, then `POST /relays/{node}` with `{"on": false}` | irreversible: in-flight work is lost and a forced cut risks the SD card; `power_on_node` brings the node back | always asks (below) | 10, 14 | after wiring |
| Shift to the cloud | act | Stop the on-site copy of a deferrable job, then start its standby copy on the cloud VM | No new tool at first: `stop_container` then `start_container` (node plan), in a `prepare-for-cut` skill that checks the cloud link first (network plan). The job writes its checkpoint on SIGTERM to storage the cloud copy reads, so `docker stop` returns only after the checkpoint is safe. Add a `shift_workload` tool only if runs show the model gets the order wrong | reversible: the same pair the other way | confirm | 11, 15, 16 | after the cloud VM is in `NODES` and a job checkpoints |

The agent gets no tool for the programmable supply. It stands in for the mains, which no operator can switch, and an agent that could switch it back on would pass task 10 without shedding anything.

## 3. Power service and exporter

One process, `power`, on `ctl`: a Compose service in this repo (`power/`), run on `ctl` only, with `/dev/i2c-1`, the GPIO chip and the supply's serial port mounted. It is one process because the supply's serial port and the I2C bus each need a single owner. It reads every sensor once a second and serves both Prometheus metrics and a small JSON API. The agent's tools and the injection scripts both use the API, as Section 3.4 asks.

It has two backends behind the same API. The hardware backend reads the INA219s with smbus2, the DS18B20s from `/sys/bus/w1/devices/28-*/` (needs `dtoverlay=w1-gpio`), drives the relays with libgpiod, and talks to the XY6008 over Modbus RTU with pymodbus. The sim backend models the battery and is what the benchmark and the unit tests use. `power.toml` on `ctl` holds the INA219 address and shunt value per node, the DS18B20 ROM id per node, the relay GPIO per node, the protected nodes, the battery's nameplate Wh, cut-off volts and runtime curve, and a gain and offset per sensor from the 5% check in Section 3.4.

Metrics (scraped every 5 s; the service keeps 1 s readings and serves the interval's mean, and the minimum where a short dip matters):

| Metric | Meaning |
|---|---|
| `power_mains_up` | 1 while the supply's measured output is above the battery's; 0 on battery |
| `power_mains_loss_total` | Counter of mains losses, so a 3 s cutover between two scrapes still shows |
| `power_supply_volts`, `power_supply_volts_min`, `power_supply_amps` | Supply output, read back over Modbus; `_min` is the lowest 1 s reading in the scrape interval (brownouts) |
| `power_battery_volts`, `power_battery_amps` | Battery INA219; amps positive while discharging |
| `power_battery_soc_ratio`, `power_battery_runtime_seconds` | Section 4; runtime is "if mains failed now" while mains is up |
| `power_node_watts{node}`, `power_node_volts{node}` | Branch INA219s on the 12 V side (buck losses included). `ctl`'s draw is also the agent's own energy use for the cost metric |
| `power_node_temp_celsius{node}` | DS18B20 on each node's case |
| `power_relay_on{node}` | 1 while the node's branch is powered |
| `power_shedding_next_start_timestamp_seconds`, `..._end_...` | Next load-shedding notice; absent when none |

API:

| Endpoint | Caller | Does |
|---|---|---|
| `GET /metrics` | Prometheus | The metrics above |
| `GET /state` | agent, web | Current readings, recent mains transitions, next notice, as JSON |
| `GET /runtime?load_w=` | agent | Runtime at that load from the current charge |
| `POST /relays/{node}` `{"on", "reason"}` | agent, injection | Switch a branch; returns the previous state. Refuses protected nodes and unknown names |
| `GET`, `POST`, `DELETE /schedule` | agent reads; injection and operator write | Load-shedding notices (start, end, source) |
| `POST /supply` `{"on", "volts"}` | injection, operator | Play outages, brownouts and cutovers |
| `POST /reset` | injection | Supply to nominal, every relay closed, schedule cleared |
| `GET /log?since=` | operator, grader | Every change to supply, relays and schedule, with time, caller and reason |

Every change is appended to `power-log.jsonl`, which is the injection log the benchmark treats as ground truth. `/state` shows only what a real lab could observe (mains present, measured volts), never setpoints or who made a change, so the agent can't read the answer from it. Which caller may use which endpoint is for the security plan; this plan needs only that the agent's client cannot reach `/supply`, `/reset` or `/log`. At the Marconi Lab the same metrics and `/state` could be filled from the lab's UPS through NUT, so the tools would stay the same there.

## 4. Runtime prediction

The service computes it and the benchmark's backup-runtime scorer imports the same function (`power/runtime.py`), so the agent, the web card, the alert rules and the score all use one number.

1. Energy used. Integrate battery volts times amps every second while discharging, minus charge put back (times a charge efficiency, 0.85 to start). Reset to zero when the battery is full: voltage at float and charge current below 0.02 C for 10 minutes. Save the counter to disk every minute.
2. Usable energy at a load. The Section 3.5 discharge runs at low, medium and high load each give the energy delivered from full to cut-off. Interpolate linearly between those three points and hold the end values beyond them. This captures the smaller usable capacity at high current. Until those runs exist, use the nameplate (84 Wh for the 12 V 7 Ah AGM in the budget) times 0.5, and say "nameplate estimate" in every answer.
3. Load. The battery's discharge power averaged over the last 60 s. With mains up, use the bus load instead (supply output minus charge current), so the agent can ask before a scheduled cut whether the battery will last it.
4. Time left = (usable energy at that load × `capacity_factor` − energy used) / load. State of charge = 1 − used / (usable × `capacity_factor`). `capacity_factor` starts at 1.0 and is set from the full-discharge check runs of Section 3.7; it also absorbs battery ageing.
5. Voltage guard. Near the end, voltage falls fast and the energy counter may have drifted. Once the battery is within 0.4 V of cut-off, report the smaller of the step 4 figure and a linear fit of the last 5 minutes of voltage down to cut-off.

`get_power_state` reports it in one line, for example "on battery for 14 min, drawing 31 W, about 52 min left (runtime curve), 61% charge". `estimate_runtime` answers "what if the load were 24 W". Both state the source (curve or nameplate) so the model doesn't treat a guess as a measurement.

## 5. Policy and safety

- `_target()` in `policy.py` reads `container`, else `node` as `node:<name>`, else `criticality` as `class:<name>`. The prefixes keep a node rule from matching a container named the same. The node plan's node-level tools should use the same `node:` form.
- New `APPROVAL_ONLY = {"power_off_node"}` next to `ACTIONS`: `decide()` returns `ask` for it in every mode above observe, even in self-heal with a rule that names it. The model never cuts a node without a person approving that call.
- `policy.toml` gains rules for `node:ctl` (observe), `power` and `*/power` (observe, like `bot`, `api` and `web`), and `shed_load` on `class:deferrable` (recommend). Add a `[power]` table; `parse_policy` must accept it and reject unknown keys in it, as it does now:

  ```toml
  [power]
  ride_through_sec = 30      # mains gaps shorter than this are a generator cutover
  [[power.fallback]]         # run, in order, only while the model is unreachable
  below_soc = 0.5
  action = "shed_load"
  criticality = "sheddable"
  [[power.fallback]]
  below_soc = 0.3
  action = "shed_load"
  criticality = "deferrable"
  [[power.fallback]]
  below_soc = 0.15
  action = "power_off_node"
  node = "jetson"            # shed order from the Falstad model: jetson, pi2, pi1
  ```

- `ctl` has four guards, so no single bug can cut it: its branch has no relay; the power service refuses it as protected; `power_off_node` refuses the node whose `NODES` target is `unix://` (the agent's own host); and the policy rule. The switch also has no relay.
- Wire each relay so that a de-energised relay leaves its node powered (normally closed contacts), and pick GPIO pins whose state at boot keeps the relay off. If `ctl` crashes, reboots or loses the power service, every node stays on.
- Safe default when the model is unreachable (an outage may take the campus link or the model's own server down). The tick in the API process checks the model's `/models` endpoint while mains has been off longer than `ride_through_sec`. After two failures in a row it runs the `[power.fallback]` steps as the charge falls past each threshold, each once per outage, and logs them to the audit table under thread `fallback`. When mains has been back for `ride_through_sec`, it undoes its own steps in reverse; an undo that fails stays queued and is tried again at every check until it works. What has fired and what is left to undo are checkpointed on the thread `fallback` in `data/memory.db`, so a restart mid-outage neither runs a step again nor loses an undo. A `data/fallback.json` left by an older version is carried into that state once, when the API starts, and renamed `fallback.json.migrated`. The fallback does only what the policy lets run without a person: a step runs only where the verdict for its target is `run`, since nobody can approve while the model is down. Listing a step doesn't override observe, recommend or a protecting rule, and no step touches `ctl`. If the agent process itself is down, nothing in software acts; the battery's own low-voltage cut-off protects the battery.
- Triggers use the existing `PROMETHEUS_ALERT_RULES`, which already start an investigation when a rule fires. Rules: `mains_off=power_mains_up == 0` (report at once), `mains_off_sustained=max_over_time(power_mains_up[30s]) == 0` (plan cuts), `brownout=power_supply_volts_min < 11.5 > 0` (the `> 0` keeps an outage, at 0 V, from also reading as a brownout), `battery_low=power_battery_soc_ratio < 0.4`, `cut_soon=(power_shedding_next_start_timestamp_seconds - time()) < 1800 > 0`, `case_hot=power_node_temp_celsius > 70`. The rules can't contain commas, because the setting splits on them. Rules are polled every 60 s today with the container checks; give them their own 5 s loop, or detection time (task 1) is mostly polling delay. A rule that flaps on that loop opens at most one investigation per 10 minutes.

## 6. Phases

Now, without new hardware: `_target()`, `APPROVAL_ONLY` and the `[power]` table; `set_node_power_cap` and its helper; `shed_load` and `restore_load`; the `cpu_mhz` and `power_mode` columns; the power service with its sim backend, `get_power_state`, `estimate_runtime` and the fallback, all tested against the sim; criticality labels on the testbed workloads and on the eval lab's containers; the alert rules and their 5 s loop; the web card's mains and battery panel filled from `/state`.

Built on 10 Dec (branch `power-tools`, PR #4 into `tool-plans-phase1`): the service in `power/` with its sim backend, token and log (`power/README.md`); `power/runtime.py`; the two read tools and three actions; the two node columns; the `[power]` table and its rules in `policy.toml`; the fallback in `agent/bot/fallback.py`, which skips `power_off_node` until the relays exist; the 5 s loop for the PromQL rules; `GET /power` on the agent API and the web card's panel; criticality labels on the eval lab's containers. Still to do on the testbed: install the cap helper and its sudoers line on each node, add the `jetson_power_mode` line to `power-metrics.sh`, label the testbed workloads, add the Prometheus scrape job, and start the service on `ctl` with `COMPOSE_PROFILES=power` in its `.env`. On the sim, `/metrics` serves the latest one-second reading, not a 5 s mean; `power_supply_volts_min` is the lowest since the last scrape. `shed_load` keeps its per-container policy check in the fallback too, so a step listed in `policy.toml` still cannot pause a container the rules protect.

When the power board is wired (INA219s, DS18B20s, relays, the supply over Modbus): the hardware backend and calibration, `power_on_node` and `power_off_node`, the draw and case temperature columns, the fallback enabled on the testbed.

After the Section 3.5 discharge runs and once the cloud VM is in `NODES`: the runtime curve replaces the nameplate figure, and the `prepare-for-cut` skill with its checkpointing job and cloud standby.

## 7. Tests

Unit tests, pytest with fakes, in the style of `tests/test_nodes.py` and `tests/test_policy.py`: `runtime_left` (interpolation, clamping at the curve's ends, nameplate fallback, voltage guard, mains-up runtime, zero load); the energy counter's reset and reload; `_target` for each argument; `power_off_node` asking in self-heal even when named, and refused on `node:ctl`; `[power]` parsing and a misspelt key raising; `shed_load` on a fake container list (skips critical, unlabelled and protected names, counts as one action); `set_node_power_cap` building the right SSH argv and returning the old setting; `power_off_node` refusing `ctl` and a node with critical work, and not opening the relay when the halt times out; the fallback firing each step once, only after the ride-through and two failed model checks, and never on `ctl`; the power service API against the sim backend (protected relay refused, every change logged).

The benchmark fake is the sim backend run as a `lab-power` container in `eval/env/lab/compose.yaml`. Its battery drains at an idle wattage plus a wattage per busy core, applied to the lab containers' CPU use from cAdvisor (figures from the characterisation runs), with a speed-up knob so an hour on battery passes in about a minute. Tasks inject through the same API (`POST /supply`, `/schedule`), and the grader reads `/state` and `/log` along with the audit log. Add the power tasks to `scenarios.toml` before dataset v1 is tagged, and run no real model on them before then.

First live tests (Section 3.9), in this order: set the XY6008's voltage and current limit before connecting anything; try the relays and INA219s on a resistor load; reboot `ctl` with the relays on that load and check every branch stays powered; check each INA219 against the supply's display and a multimeter at idle and full load (recalibrate above 5%); on pi2 at idle, never `ctl` or a node with critical work, cycle `power_off_node` and `power_on_node` ten times through the API and once through the agent in recommend mode; set `set_node_power_cap` low and back on the Jetson and pi1 at idle, then at 50% load, and check the draw falls and returns; play an outage and a 5 s cutover at low load and check `power_mains_up`, the sign of the battery current, the runtime figure and that nothing is shed in the cutover; finally one full discharge at low load to compare predicted and actual runtime and set `capacity_factor`.

## 8. Open questions for Able

1. Power path. Table 3.2 and the budget have relays switching nodes "between mains, supply and battery" plus a 150 W inverter; the schematic diode-ORs supply and battery with no source relays and no inverter. This plan assumes the schematic, so no software sits in the path that keeps nodes powered. Which is it, and what is the inverter for?
2. Supply input. The XY6008 only steps down, so the budget's 12 V AC-DC input can't give the 13.6 to 13.8 V the diode-OR and float charging need. The October BOM had a 24 V input.
3. Brownouts. The bucks hold 5 V while their input stays above about 7 V, and the battery takes over once the supply falls below it, so a 12 V-side dip never reaches the nodes. For the catalogue's "nodes may throttle or reboot", feed one node's 5 V input straight from the programmable supply (a Pi flags undervoltage below about 4.63 V), or take the battery off the bus for brownout runs?
4. Battery. AGM 12 V 7 Ah (budget, schematic) or LiFePO4 12.8 V 6 Ah (October BOM)? The cut-off voltage and nameplate default differ. The battery INA219's stock 0.1 Ω shunt reads up to 3.2 A, about what the whole cluster draws from 12 V at full load, so fit a 0.01 Ω shunt there.
5. Relays only on pi1, pi2, pi3 and the Jetson, with `ctl` and the switch wired direct? Is the router on the rail or on lab mains?
6. Cloud shift: which job moves, where its checkpoints live (a cloud bucket or a synced volume), and when the cloud VM joins `NODES`.
7. Load-shedding notices are entered by hand (`POST /schedule`) for now. Is there a machine-readable source from the distributor worth reading?
8. May the fallback power off a node with nobody present (pre-approved in `policy.toml`), or should it stop at shedding?
9. The power service lives in this repo so it ships with the platform. Or should it go in `Testbed/`?
