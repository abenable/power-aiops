# Node operations tools: plan

Status (10 Dec 2026): the read tools are built (section 5, phases 1 and 2 on the agent side), and so are the acting tools, phases 3 and 4, tested on the spare node `pi2` (section 5). Able's decisions of 10 Dec, which changed this plan: every act tool below is in scope, `update_packages` included (it reverses "Not proposed: package upgrades"); the agent logs in as `admin` over Tailscale SSH (the tailnet SSH policy is `accept`, so no key) and runs root commands as `sudo -n <fixed argv>`, with no forced-command wrapper, no dedicated user and no sudoers file in this stage (the wrapper is deferred, not dropped, section 3); the shipped policy keeps every node action off `ctl`, pins `reboot_node` at recommend and keeps `update_packages` off the Jetson; `pi2` is the spare node for acting tests. Scope: the host under the containers on `ctl`, `pi1` to `pi3` and `jetson`: systemd units and the journal, disk and memory pressure, processes, the Docker daemon, reboots, time sync, package updates, and drift from what `bootstrap.sh` set up. Power, thermal and CPU frequency belong to the power plan; links, routes, DNS and Tailscale to the network plan (`network.md`); logins, users, keys and firewalls to the security plan.

## 1. What an operator does on a node here

- Tell a dead node from a dead Docker daemon. node-exporter, cAdvisor and Alloy all run as containers (`bootstrap.sh`), so a stopped `docker.service` looks the same in Prometheus and Loki as a node with no power. `list_nodes` shows DOWN in both cases, and only a shell on the host can tell them apart. Proposal Table 3.4 injects node failure in exactly these two ways.
- Keep the clock right. On 21 Nov chrony's NTS rejected every certificate because a Pi with no RTC boots weeks behind, the clock never synced, and Discord TLS on `ctl` failed with "certificate is not yet valid". apt fails the same way ("Not live until"). Section 3.4 needs synchronised clocks so timestamps from different nodes can be compared.
- Catch config drift. cloud-init reset the hostname and `/etc/hosts` on every boot until `bootstrap.sh` wrote `preserve_hostname: true`. A reflashed card loses every fix `bootstrap.sh` made.
- Watch updates. A fresh Ubuntu card runs unattended-upgrades for about 15 minutes, kernel included, and holds the apt lock (`bootstrap.sh` waits up to 900 s for it); someone then has to reboot.
- Watch disk. Loki keeps everything on `ctl`'s SD card (README, "Not included yet"), and each ARM build of the agent on `ctl` leaves images and build cache behind.
- Read why a node rebooted (task 7): the end of the previous boot's journal, the boot time, and the power plan's `rpi_undervoltage_since_boot`.
- Find what is eating memory or CPU outside containers (apt, tegrastats, a stuck unit), and read OOM kills from the kernel log (task 8).
- Restart a failed host service (chrony, `power-metrics`, Docker) and check that it stayed up.

## 2. Proposed tools

| Tool | Read/act | What it gives or does | How it is built here | Rollback | Mode | Serves | Ready |
|---|---|---|---|---|---|---|---|
| `list_nodes` / `node_status`, new columns | read | Root disk used %, read-only root, uptime, clock synced and offset, OOM kills in the last hour, failed units, reboot required | One PromQL line each in `QUERIES` (`tools/nodes.py`): `node_filesystem_avail_bytes`/`size_bytes{mountpoint="/"}`, `node_filesystem_readonly`, `node_boot_time_seconds`, `node_timex_sync_status`, `node_time_seconds - timestamp(node_time_seconds)` (the node clock against the scrape time on `ctl`; `node_timex_offset_seconds` reads about 0 when chrony never synced), `increase(node_vmstat_oom_kill[1h])`, `node_systemd_unit_state{state="failed"}`, `node_reboot_required` | none needed | not gated | Obj 1 (RQ1); tasks 5, 7, 8, 16 | today, except the last two (section 3) |
| `node_inspect(node, "docker")` | read | Daemon version, storage driver, cgroup version, warnings (memory limit off is the Pi cgroup case), space held by images, build cache and volumes | Engine API `/info` and `/system/df` over the existing `docker system dial-stdio` | none needed | not gated | task 5; Obj 2 | today |
| `node_inspect(node, "units")` | read | Failed units; state, restart count and last exit of docker, containerd, chrony, power-metrics, unattended-upgrades | SSH, no sudo: `systemctl list-units --failed --plain --no-legend`, `systemctl show -p ActiveState,SubState,NRestarts,ExecMainStatus` | none needed | not gated | tasks 5, 16 | needs wrapper |
| `node_inspect(node, "processes")` | read | Top 15 host processes by CPU or memory | SSH, no sudo: `ps -eo pid,user,comm,pcpu,pmem,rss --sort=-pcpu` | none needed | not gated | tasks 6, 8 | needs wrapper |
| `node_inspect(node, "disk")` | read | Filesystems and use; journal size | SSH, no sudo: `df -hT -x tmpfs -x overlay`, `journalctl --disk-usage` (Docker's share comes from the `docker` check) | none needed | not gated | Obj 2 | needs wrapper |
| `node_inspect(node, "time")` | read | Sync state, offset, sources | SSH, no sudo: `timedatectl show`, and `chronyc -n tracking` and `chronyc -n sources` where chrony is installed (JetPack 4.6 is Ubuntu 18.04 and may run timesyncd instead). Why NTS failed is in chrony's own journal lines, already in Loki | none needed | not gated | Obj 1; task 16 | needs wrapper |
| `node_inspect(node, "updates")` | read | Pending upgrades, reboot required and which packages asked for it, apt or unattended-upgrades running now, the tail of its log | SSH, no sudo: `apt list --upgradable`, `/var/run/reboot-required.pkgs`, `pgrep -a 'apt\|dpkg\|unattended'`, `tail -20 /var/log/unattended-upgrades/unattended-upgrades.log` | none needed | not gated | Obj 3 | needs wrapper |
| `node_inspect(node, "config")` | read | Whether the node still matches what `bootstrap.sh` set: hostname, `/etc/hosts`, the cloud-init and chrony drop-ins, Alloy config, `power-metrics` unit, persistent journal present | SSH, no sudo: `sha256sum --quiet -c /etc/testbed/manifest` and `hostname` against `/etc/testbed/name`, both written by `bootstrap.sh` | none needed | not gated | task 16; Obj 1 | needs wrapper and a `bootstrap.sh` change |
| `node_journal(node, unit, boot, lines, priority)` | read | Journal lines, including the previous boot (`boot=-1`). For when Loki or the node's Alloy is down, and for the last lines before a crash that Alloy never shipped | SSH, no sudo (the user is in `adm`): `journalctl --no-pager -o short-iso -b 0\|-1 [-u unit] [-p prio] -n <=200` | none needed | not gated | tasks 7, 8 | needs wrapper |
| `read_node_file(node, path)` | read | One file from a fixed list: `/etc/hostname`, `/etc/hosts`, `/etc/os-release`, `/etc/chrony/**`, `/etc/cloud/cloud.cfg.d/*`, `/etc/docker/daemon.json`, `/etc/alloy/config.alloy`, `/etc/systemd/system/power-metrics.service` and, on `ctl`, `power-aiops-deploy.service` and `.timer` (by name: a unit added later may hold secrets in `Environment=` lines), `/boot/firmware/cmdline.txt`, `/etc/testbed/*` | SSH, no sudo: the wrapper resolves `realpath` and matches it against the list; 4000-character cap, like the other tools. No `.env`, keys or `/etc/shadow`. Network and sshd files go on the other plans' lists | none needed | not gated | task 16; Obj 3 | needs wrapper |
| `restart_unit(node, unit)` | act | Restart (or start) one of `docker.service`, `chrony.service`, `power-metrics.service` | SSH plus one sudoers line per unit: `systemctl restart <unit>` | irreversible, like `restart_container`; restarting Docker restarts every container on the node and drops its metrics for a scrape or two | recommend | task 5 (Docker stopped); task 16 | needs wrapper and sudoers |
| `vacuum_journal(node)` | act | Shrink the journal to 200 MB | SSH plus one sudoers line: `journalctl --vacuum-size=200M` (fixed argument) | irreversible; lines older than Alloy's 12 h window are already in Loki | recommend | Obj 3 | needs wrapper and sudoers |
| `prune_images(node)` | act | Remove dangling images and build cache; tagged images stay | Engine API `POST /images/prune` (`dangling=true`) and `POST /build/prune` over dial-stdio | irreversible; a rebuild restores them, and no running container uses them | recommend | Obj 3 | needs only `_target()` |
| `exclude_node(node)` / `include_node(node)` | act | Take a node out of service: pause every container on it except node-exporter, cAdvisor, Alloy and any labelled critical; `include_node` resumes exactly those the result listed | Existing `pause_container`/`unpause_container` calls on each container | reversible, by `include_node` | recommend | task 14; disk gone read-only, clock lost | needs only `_target()` |
| `update_packages(node)` | act | Install pending updates: `apt-get update`, then `apt-get -y upgrade`; the result lists what was upgraded (30 names at most), what is still pending, and whether a reboot is now required (`/var/run/reboot-required.pkgs`). It never reboots | SSH, `sudo -n`, fixed argv: `apt-get -q -y -o DPkg::Lock::Timeout=1200 update` (retried every 20 s while another apt holds `/var/lib/apt/lists/lock`, which that option does not cover), then the upgrade with `DEBIAN_FRONTEND=noninteractive` and `--force-confdef --force-confold` inside `systemd-run --unit=power-aiops-upgrade-<time> --wait --collect`, so a dropped SSH session or the agent's own timeout cannot kill dpkg halfway. What changed comes from `dpkg-query` before and after | irreversible; apt has no downgrade path | recommend; observe on `node:jetson` (JetPack) | Obj 3 | built (Able, 10 Dec) |
| `reboot_node(node)` | act | Reboot the host | SSH plus one sudoers line: `systemd-run --on-active=5 systemctl reboot`, detached so the SSH call returns before the link drops (the pattern AGENTS.md uses for `networkctl reconfigure`) | irreversible; verified by a new `node_boot_time_seconds` and `up` within 5 min, else escalate | recommend, never self-heal | Obj 3 | last, after the others |

Unit logs need no new tool: Alloy already ships the journal with `unit` and `level` labels, so `query_loki('{node="pi1", job="journal", unit="chrony.service"}')` works today. The system prompt should say so, and say that `node_journal` is the fallback, the way `docker_logs` is for container logs. Alerts need no new code either: disk above 90 %, read-only root, clock unsynced and OOM kills are `PROMETHEUS_ALERT_RULES` entries.

Not proposed: `kill_process` (workloads are containers and host daemons are units, so `restart_unit` covers them without signalling arbitrary PIDs); package installs and `dist-upgrade` (`update_packages` installs no new package and removes none, so a kernel that needs a new package can stay held back; the agent recommends the command); config writes or re-running `bootstrap.sh` (the agent recommends `sudo ./bootstrap.sh <name>`); `chronyc makestep` (on 21 Nov chrony had no usable source, so stepping would have done nothing).

Boundaries, named once. The power plan owns CPU governors, the Jetson's power mode, graceful shutdown before the battery runs out, and when to call `exclude_node` for a hot node (task 14). The network plan (`network.md`) gives shifting work to the cloud and excluding a node to this plan. This plan takes `exclude_node`. Shifting to the cloud (tasks 11, 15) needs the cloud VM as a node first; it is container placement built from the stop/start pair being added, and its trigger is a power event, so I suggest the power plan owns it. Settle that between the plans. The security plan owns who the SSH user is, the key, the forced command, and the fact that Docker access is root on the host.

## 3. What must exist first

Built without the first three items (Able, 10 Dec): the agent logs in as `admin` over Tailscale SSH and runs root commands as `sudo -n`, so every limit is in the agent's Python (an exact node from `NODES`, the fixed unit list, fixed argv quoted by `ssh_command`, no shell string) and in the policy. The wrapper, the agent-only key and the sudoers file below are deferred, not dropped; a `ponytail:` note in `tools/actions.py` and in `tools/nodes.py` marks where they will narrow the login.

- An agent-only SSH key whose `authorized_keys` line forces one command: `restrict,command="/usr/local/sbin/power-aiops-node" ssh-ed25519 ... power-aiops`. Never put it on Able's `fyp_testbed` key, or Able loses the shell. The security plan owns the key and the line. This plan supplies its node verbs. One wrapper should hold every plan's SSH verbs, the network plan's `path_check` included.
- The wrapper, installed by `bootstrap.sh`. It passes `docker system dial-stdio` through unchanged, so today's Docker tools keep working, and runs each node verb as a fixed argv:

```sh
set -f; set -- $SSH_ORIGINAL_COMMAND          # split on spaces; no globbing, no eval
log() { logger -t power-aiops -p "auth.$1" -- "$2: $SSH_ORIGINAL_COMMAND"; }
case "$*" in
  "docker system dial-stdio") exec docker system dial-stdio ;;
  units) log info ok; exec systemctl list-units --failed --plain --no-legend ;;
  "restart-unit "*) [ $# = 2 ] && case "$2" in docker.service|chrony.service|power-metrics.service)
      log notice ok; exec sudo -n systemctl restart "$2" ;; esac ;;
esac
log warning refused; exit 2
```
  Every accepted or refused verb goes to the journal and from there to Loki, so the node keeps its own record apart from the agent's `audit` table. Like `power-metrics.sh`, it gets a `test` mode.
- `/etc/sudoers.d/power-aiops` (mode 440, checked with `visudo -cf`) listing only the exact root commands above: three `systemctl restart` lines, the vacuum and the reboot. If the SSH user stays `admin`, cloud-init's `NOPASSWD: ALL` makes this file add nothing, and the wrapper is the only limit. That is one reason to prefer a dedicated user (question 4).
- node-exporter flags in `bootstrap.sh`: `--collector.systemd --collector.systemd.unit-include='(docker|containerd|chrony|power-metrics|unattended-upgrades)\.service'` and the D-Bus socket mounted (`-v /run/dbus/system_bus_socket:/var/run/dbus/system_bus_socket:ro`). Check on `pi1` that it reports the host's units before relying on it.
- `node_reboot_required`: one line in the textfile loop that `power-metrics.sh` already runs (or a script of its own if the power plan rewrites that one).
- `bootstrap.sh` writes `/etc/testbed/name` and `/etc/testbed/manifest` (`sha256sum` of each file it writes, plus `/etc/hosts`). The network plan can add its netplan, sysctl and udev files to the same manifest. Re-running `bootstrap.sh` refreshes it.
- A persistent journal (`/var/log/journal` present, the Ubuntu default). Check the Jetson. Without it `boot=-1` returns nothing, and task 7 loses its best evidence.
- Agent side: `ssh_command()` split so a tool can pass its own remote command (the network plan needs the same split). No new settings: host tools use `NODES`, `NODE_SSH_USER` and `NODE_SSH_KEY`. For `ctl`, listed as `unix://`, they SSH to `127.0.0.1`, which reaches `ctl`'s host because the agent's containers use `network_mode: host`.

## 4. Policy and safety

Targets, matching `network.md`: a whole-node action targets `node:<name>` with the node's name from `NODES` (`node:pi1`), and a unit action targets `node:<name>/<unit>` (`node:pi1/chrony.service`). The `node:` prefix keeps a node from matching a container rule of the same name, and the node tools are off without `NODES`. `_target()` reads `container`, else `node` (plus `/unit`), only from the arguments the tool declares, and `decide()` refuses an empty target so that it can never match a `*` rule. The network and power plans need the same change, so make it once. Each tool also refuses anything but an exact node from `NODES` and a unit from its fixed list, as `_exact()` does for containers, so a near-miss name cannot slip past a rule.

The shipped `policy.toml` adds:

```toml
# ctl's host runs the agent, Prometheus and Loki: no node action on it, from any plan.
[[rule]]
target = "node:ctl"
mode = "observe"

[[rule]]
target = "node:ctl/*"
mode = "observe"

[[rule]]
action = "reboot_node"
mode = "recommend"

# JetPack upgrades can break the Jetson.
[[rule]]
action = "update_packages"
target = "node:jetson"
mode = "observe"
```

Built that way, with each action's reversibility in `ACTIONS`: `exclude_node` and `include_node` can be undone, the other five cannot. So observe refuses every node action; recommend holds each for approval; confirm runs `exclude_node`/`include_node` and asks before the rest; self-heal runs those two and runs an irreversible one only if a rule names it (never `reboot_node`, which the shipped rule keeps at recommend, since the first matching rule wins).

The agent never does these on its own: reboot, restart `docker.service`, act on `ctl`, change packages, write config. No shipped rule names them for self-heal, and reboot is pinned at recommend.

Keeping its own access and Able's:
- The wrapper has no verb that touches sshd, users, keys, netplan or the firewall, so no sequence of node tools can lock out the agent or Able.
- `reboot_node` checks for itself, whatever the policy says: the node is not `ctl` (every node action refuses `ctl` in code too, by name and as the agent's own `unix://` host); no other node in `NODES` is down (Prometheus also lists targets that are offline or not built yet, so those are not counted); the node booted more than 30 minutes ago (no reboot loops); and the `config` check passes, because a reboot with drift brings back the cloud-init hostname reset and the stuck clock. A node with no `/etc/testbed/name` ("not set up by bootstrap.sh yet") passes, and the result says the check was skipped.
- After `restart_unit` or `reboot_node` the tool waits for the node to come back and says so in its result (`restart_unit`: the unit's `ActiveState` 5 s later; `reboot_node`: a new boot id within 5 min, else it fails and says to check power and network). An upgrade or a reboot outlasts the investigation's 60 s limit, so a streamed run's deadline grows by the action's `ACTION_SECONDS` (PR #17 drops that limit; then this goes). The node-down alert the monitor raises meanwhile is part of the same action, not a new incident.
- Every node action counts against `max_actions_per_incident` and is logged like the container actions.
- Journal and file reads can carry secrets into the model's context. The file list leaves out secret files; scanning output is the security plan's job.

## 5. Phases

1. Built (10 Dec): the new `QUERIES` columns, shown in `list_nodes` and in the web's node table (a Disk column, and badges for a read-only disk and an unsynced clock); `node_inspect(node, "docker")`; the alert rules, as examples in `docs/configuration.md`; and the prompt note on journal logs in Loki. `failed_units` and `reboot_required` stay blank until the node-exporter flags and the textfile gauge are in `bootstrap.sh`.
2. Agent side built (10 Dec), ahead of the wrapper: the SSH read checks (`units`, `processes`, `disk`, `time`, `updates`, `config`), `node_journal` and `read_node_file`, as fixed argv over `run_on_node` with every argument checked in Python, and the file path checked again after `realpath` on the node. They run over the agent's SSH login, which has a shell today; a `ponytail:` note in `tools/nodes.py` marks where the wrapper will narrow the key. Still to do on the nodes: the wrapper, the agent key, the node-exporter flags, and `/etc/testbed/name` and `manifest` (until then `config` answers "not set up by bootstrap.sh yet"). These are read-only, so the policy is not touched.
3. Built and tested on `pi2` (10 Dec), without sudoers (Able's decision above): `restart_unit`, `vacuum_journal`, `prune_images`, `exclude_node`/`include_node`, and `update_packages`. Live, from the laptop with `NODES` naming only `pi2` (Ubuntu 26.10, Docker 29.7.2): `update_packages` upgraded 12 packages in 6 min 7 s inside its transient unit (snapd, apt, apparmor, fwupd and others) and reported the 3 that apt deferred by phasing (plymouth), with no reboot required, which the node confirmed; `restart_unit` on `power-metrics.service` and `chrony.service` came back active; `vacuum_journal` ran (the journal was 43 MB, under the cap, so it freed nothing); `prune_images` removed a dangling image and kept the tagged ones; `exclude_node` paused a throwaway `busybox` container and left node-exporter, cAdvisor, Alloy and blackbox running, and `include_node` resumed exactly it. Called outside the gate with no policy file (observe), `exclude_node` paused nothing, since each container is also checked as `pause_container`. Through the agent (a scripted model, the real `PolicyMiddleware` and tools, the shipped policy at confirm): `exclude_node` and `include_node` on `pi2` ran, `reboot_node` on `ctl` and `update_packages` on `jetson` were refused without asking, and `update_packages` on `pi2` was held, then ran once approved; the audit log has each step.
4. Built and tested on `pi2` (10 Dec): `reboot_node`. At 24 min of uptime it refused ("a reboot within 30 min of the last could be a reboot loop"); past 30 min, with the config check passing on the manifest `bootstrap.sh` wrote, it rebooted `pi2` and reported it back 130 s later with a new boot id. Afterwards the hostname was still `pi2`, the clock synced, `docker`, `chrony` and `power-metrics` active and all four containers running.

Later: the cloud VM as a node (same wrapper), ssh ControlMaster if handshakes get slow, Harbor tasks for node tools. The node tools stay behind `settings.nodes`, so the Harbor dataset, which has no `NODES`, is unchanged and v1 can be tagged without them.

## 6. Tests

- Wrapper: `power-aiops-node test` on the laptop, with stub `systemctl`, `journalctl` and `sudo` on `PATH` that print their argv. Each allowed verb must give its exact argv. Each of these must be refused: `units; id`, `journal -u x$(id)`, `read /etc/../etc/shadow`, `read /home/admin/agent/.env`, `restart-unit ssh.service`, `docker system dial-stdio --x`, an embedded newline, an empty command. Run `shellcheck` too.
- Agent tools: the fake-process pattern of `tests/test_nodes.py` (`FAKE_DAEMON`). The ssh argv is swapped for `python -c` printing output captured once from `pi1` into `tests/fixtures/node/`. Include an unsynced chrony sample and a `--failed` list with one failed unit.
- Policy: the every-action, every-mode test in `tests/test_policy.py` picks up new `ACTIONS` entries by itself. Add cases for `_target()` (container, node, unit, none), the shipped `ctl` rules, and a tool refusing an inexact unit name.
- Acting tools, on the spare node only, never `ctl`, at recommend with approval in the web chat. Order: restart `power-metrics.service`, then chrony, then `docker.service` (containers return, the node shows down for a scrape or two), then vacuum, prune, exclude and include, then reboot. The reboot test also checks that the hostname survives and the clock syncs, which retests the cloud-init and NTS fixes. Each time, check that the `audit` rows match the node's `power-aiops` journal lines.
- Task 5 injection: stopping `docker.service` alone can be undone by `docker.socket` on the next API call, so the injection stops both.

## 7. Open questions for Able

1. Is `~/agent/data/ssh/id_ed25519` on `ctl` a key of its own, or a copy of `fyp_testbed`? The forced command must go on an agent-only key.
2. Section 3.6 limits actions to a bounded set (restart a job, requeue, exclude a node, power cap, defer or shift). `restart_unit`, `vacuum_journal`, `prune_images` and `reboot_node` are outside it. Should they be added to the method, or kept out, with the agent only recommending the command?
3. Which node is the spare for acting tests? Answered 10 Dec: `pi2`.
4. SSH user: keep `admin`, or a dedicated `power-aiops` user with the narrow sudoers file? Answered 10 Dec: `admin` over Tailscale SSH for now; the dedicated user and wrapper are deferred.
5. May the agent read `ctl`'s own host over SSH to `127.0.0.1`? The plan assumes reads yes, actions never.
6. Is the Jetson set up yet, and does JetPack 4.6.1 run chrony or timesyncd?
7. Should node-exporter move out of Docker into a systemd service, so that a stopped Docker daemon stops hiding the node's metrics? It changes the "three containers per machine" design in the README.
