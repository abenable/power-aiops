# Security tools: plan

Draft, 10 Dec 2026. Phase 1 (section 6) is built: `scrub()` in `agent/scrub.py`; `ssh_logins`, `privilege_events` and `unexpected_containers` in `agent/tools/security.py`; the three LogQL rules polled by the monitor; tests in `tests/test_security.py`. Phases 2 to 4 are not. Before phase 1 the agent had no security tools: it could read container, journal and metric data, and its actions touch containers only. This plan adds tools that detect unauthorised access to the testbed's nodes and respond within the operating policy, and it narrows the agent's own access. The node operations, power and network plans sit beside this one; where they meet, this plan says so.

## 1. Security jobs and threats on this testbed

An operator of this lab does a few recurring things: check who logged in to which node and with which key, chase bursts of failed logins, check users and `authorized_keys` after a card is re-flashed or a node is set up, notice containers and LAN devices nobody deployed, block a noisy source, revoke a key, and keep the agent's own access narrow.

The threats that matter here:

- Anyone on the LAN. The router's "Marconi" SSID puts any device with its password on 192.168.88.0/24, next to every node's SSH, node-exporter (9100), cAdvisor (8080, privileged) and Alloy (12345), and `ctl`'s Prometheus (9090), Loki (3100) and Grafana (3001).
- The campus network. `ctl` is also on campus wifi (`wlan0`, 10.120.12.42), and every stack on it uses host networking, so anything bound to 0.0.0.0 listens on campus wifi as well.
- The tailnets. `ctl` is on the Marconi headscale (100.64.0.38) with other members, under ACLs Able does not control. Able's own tailnet is planned.
- Stale credentials. Cards have carried Able's old `id_rsa` (the `able@Pentium` key, removed from `pi1`). Imager set a password for `admin`; whether sshd accepts passwords has not been checked.
- The agent itself. Its key in `~/agent/data/ssh/` on `ctl` logs in to every node as `admin`, who is in the `docker` group (root-equivalent), likely has sudo, and has a shell. Anyone holding `ctl`'s SD card has that key and every secret in `.env`.
- Text an outsider controls. An SSH username is free text that sshd writes to the journal ("Invalid user ..."), which the model reads through Loki. It can carry instructions (prompt injection) or a password typed into the username prompt.
- Forged evidence. Loki accepts pushes without authentication on every interface of `ctl`, so anyone on the LAN or campus wifi can write lines labelled `node="pi1"`.
- The web approval path. The web app needs a sign-in, with admin and operator roles ([web.md](../web.md#signing-in-and-roles)), but it serves plain HTTP, so on the LAN or the router's wifi a captured session cookie can approve held actions. AGENTS.md records `WEB_HOST=0.0.0.0` in `ctl`'s `.env`, which binds it on `wlan0` and `tailscale0` too, unless a firewall drops it. Check with `ss -tlnp | grep 3000` on `ctl`.

The router (RouterOS 6.42.3, a 2018 release, admin password over SSH with legacy algorithms) is also a target, but its configuration belongs to the network plan and Able. This plan only reads from it.

## 2. Proposed tools

Detect tools are read-only and run in every mode, like today's read tools. Respond tools join `ACTIONS` in `tools/actions.py` and pass through `PolicyMiddleware`. "Wrapper" means the forced-command script of section 4.

| Tool | Kind | What it does | How it is implemented | Undo | Default mode | When |
|---|---|---|---|---|---|---|
| `ssh_logins(node, minutes)` | detect | Accepted and failed SSH logins per node, grouped by source address, user and key fingerprint. Flags a login by a key not in the protect list, or from outside the known ranges | LogQL on `{job="journal", unit="ssh.service"}` (check the unit name with `get_loki_label_values`), parsed in Python. Returns fields, never raw lines. Unknown usernames come back as `unknown#<6 hex of sha256>` | none | all modes | now |
| `privilege_events(node, minutes)` | detect | sudo commands and failures; `useradd`, `usermod`, `gpasswd`, `passwd` and `chpasswd` events; additions to the `sudo` or `docker` group | LogQL line filters today (`\|~ "COMMAND=\|new user: name=\|to group"`); a label match once Alloy maps the syslog identifier (section 5) | none | all modes | now |
| `unexpected_containers(node)` | detect | Containers not in the expected list for their node, and any container that is privileged, shares the host PID namespace, or mounts `/` or `docker.sock` (cAdvisor and Alloy are listed as expected) | Docker Engine API over the existing SSH transport: `containers/json`, then `containers/{id}/json` | none | all modes | now |
| `node_access_inventory(node)` | detect | Users with a login shell; members of `sudo`, `docker` and `adm`; every `authorized_keys` and `authorized_keys2` entry (root's too) by fingerprint; sockets listening on non-loopback addresses with their process; sshd's effective `passwordauthentication` and `permitrootlogin`; open sessions. Diffed against the protect list and the expected ports | Wrapper verb `inventory`, run as root through the single sudoers entry; prints JSON | none | all modes | after phase 2 |
| `lan_devices()` | detect | Leases and ARP entries on the router whose MAC is not a node's (eth and wlan) or a listed operator device | The network plan's `router_view("leases")` and `router_view("arp")`, plus a known-MAC list in `protect.conf` | none | all modes | after the router account |
| `block_address(node, address, minutes=60)` | respond | Drops all traffic from one address on one node for a set time | Wrapper verb `block`: `nft add element inet power_aiops blocked4 { ADDR timeout 60m }` (or `blocked6`). The chain hooks prerouting at priority `raw`, ahead of Docker's DNAT, so published ports are covered. Before blocking, the wrapper checks that the node's own journal shows the address, so a forged Loki line cannot cause a block | `unblock_address`; the timeout (at most 24 h); a reboot clears the set | recommend | phase 3 |
| `remove_authorized_key(node, user, fingerprint)` | respond | Moves one key line out of a user's key files into a root-only quarantine file | Wrapper verb `key-remove` | `restore_authorized_key` puts the line back | recommend | phase 3 |
| `lock_account(node, user)` | respond | Stops new logins for one account. A password lock alone does not stop key logins, so the account is also expired | Wrapper verb `lock`: `usermod --lock --expiredate 1` | `unlock_account`: `usermod --unlock --expiredate ''` | recommend | phase 3 |
| `kill_session(node, session)` | respond | Ends one login session and its processes | Wrapper verb `kill-session`: `loginctl terminate-session ID` | none: irreversible | recommend | phase 3 |
| `pause_container` (exists) | respond | For an unexpected container: stops its processes and keeps its memory and files for inspection. No tool removes a container, image or volume, since they are evidence | Existing action | `unpause_container` | recommend | now |
| `isolate_node(node, minutes=30)` | respond | Drops all traffic to and from a node except `ctl` and the operator's addresses | Wrapper verb `isolate`: a second nft table with policy drop. The wrapper first schedules `systemd-run --on-active=30m` to delete that table, so a mistake lifts itself | `release_node`, or the timer | recommend, never higher | phase 4 |

The rollbacks (`unblock_address`, `restore_authorized_key`, `unlock_account`, `release_node`) are actions too, at confirm. In `ACTIONS`, `kill_session` is irreversible and the rest are reversible.

Alerting runs without the model: a list of LogQL rules polled by the monitor loop on the pattern of `_poll_alert_rules`, through `loki.query_range` over the last 5 minutes (a non-empty result means firing), each opening an incident. For example, more than 20 failed logins from one source in 5 minutes; any `Accepted` line whose fingerprint is not the agent's or the operator's; any new user or `sudo`/`docker` group change. The rules live in code, not in an env var like `PROMETHEUS_ALERT_RULES`, because LogQL selectors contain commas and that format splits on them.

Fail2ban is not proposed. With password login off, a brute-force run cannot succeed, so fail2ban mostly saves log noise, and it would be a second blocker with its own allowlist to keep in step. The nftables set covers blocking.

## 3. Lock-out safety

A protect list, `protect.conf`, holds what no tool may touch: addresses (the router 192.168.88.1, `ctl` .10 and .20, the other nodes' cable and wifi addresses, Able's laptop, the tailnet ranges 100.64.0.0/10 and fd7a:115c:a1e0::/48), key fingerprints (`fyp_testbed.pub` and the agent's key), users (`root`, `admin`, `power-aiops` and every uid below 1000), and nodes that may never be isolated (`ctl`, which hosts the agent, Prometheus and Loki). It also holds the known MACs and the expected containers and ports per node. A tailnet peer is never blocked on a node: the coordination server assigns those addresses, and the remedy for a hostile peer is a tailnet ACL change, which the agent recommends. A node that misbehaves is isolated rather than blocked, since blocking its address on `ctl` would also cut its metrics and logs.

The list sits beside `hosts.env` in `Testbed/cluster/`. `bootstrap.sh` installs it as `/etc/power-aiops/protect.conf` (root-owned, 644) on every node, `ctl` included, and Compose mounts `ctl`'s copy read-only into `bot` and `api`. The agent checks it before a call reaches the policy verdict, so a refusal is logged as `refused` with a reason; the wrapper checks it again as root, so a model mistake or a bug in the agent still cannot lock anyone out. A missing or unreadable list makes the wrapper refuse every respond verb.

Blocks and isolation expire (60 and 30 minutes by default, 24 h at most, both capped by the wrapper) and do not survive a reboot. Key removal and account locks do not expire: restoring a hostile key on a timer would be worse. They stay at recommend instead.

Responses that cut access default to recommend for four reasons. A new laptop, a changed lease, a new tailnet address or Patrick helping on a node looks the same in the logs as an intruder. The evidence can be forged (Loki) or written by the attacker (usernames). Recovering from a lock-out means going to the testbed with a keyboard and screen, or re-flashing a card. And with key-only SSH, a failed-login burst is rarely urgent enough to act before Able has looked. `block_address` is the one candidate for confirm, once the phase 3 tests pass, because it is bounded, expires and is checked against the node's own journal.

## 4. Hardening the agent's own access and interfaces

The agent's SSH access moves from `admin` to a dedicated `power-aiops` user on each node: no password, not in `sudo`, in `docker` (needed for `docker system dial-stdio`). Its `authorized_keys` line is `restrict,from="192.168.88.10,192.168.88.20",command="/usr/local/sbin/power-aiops-sec" ssh-ed25519 ...`, so the key works only from `ctl`'s LAN addresses (cable and wifi backup), with no shell, forwarding or pty. The wrapper (Python, standard library only) reads `SSH_ORIGINAL_COMMAND`. `docker system dial-stdio` is run unchanged, so `ssh_command` in `tools/docker.py` needs no change. Every other verb is validated (an address parsed with `ipaddress` and refused if it is a network, a fingerprint matching `SHA256:[A-Za-z0-9+/]{43}`, a username matching `[a-z_][a-z0-9_-]{0,31}`) and then re-run through `sudo -n` by one sudoers line naming only the wrapper. As root it validates again and checks `protect.conf`. Each verb is written to the node's journal with `logger -t power-aiops-sec`, so the node keeps its own record in Loki alongside the agent's `audit` table. The network plan's `path_check` and link script, and the node plan's host commands, should become verbs of the same wrapper rather than separate sudoers files.

The limit to be clear about: the Docker API is root-equivalent, so whoever controls `ctl` still controls every node through `dial-stdio`. The wrapper protects against a mistaken or misled model, not a compromised `ctl`. Closing that gap needs a filtering proxy in front of each node's Docker socket that allows only the endpoints the actions use (phase 4).

Every Docker call opens a new SSH login, so the nodes' auth logs fill with the agent's own logins. `ssh_logins` recognises the agent's fingerprint from `ctl` and counts those logins instead of listing them.

Interfaces:

- The API stays on 127.0.0.1. `API_KEY` must be set before any wider bind; `/audit` and `/policy` would then show the protect list and every security action.
- The web chat binds to `192.168.88.10` on `ctl`, not 0.0.0.0, or to loopback with `tailscale serve` on Able's own tailnet once `ctl` moves there. It must never answer on `wlan0` or the Marconi headscale.
- An approval from the web app records the signed-in person in the audit log, as `by <email> (<role>)`. Whether access-cutting actions should also need the admin role, or come only from Able's Discord user ID, is open question 5.
- On `ctl`, an nftables input rule accepting 3100, 9090, 3001, 8080, 9100 and 12345 only from 192.168.88.0/24 shuts out campus wifi and the tailnets. That is a host change, so the node plan may own the rollout; this plan needs it because Loki is the evidence.

The credential check from proposal 3.6 is one `scrub()` function applied in three places: to every tool result in `PolicyMiddleware.awrap_tool_call` (which already sees every tool call, not just actions), to `args` and `detail` before `_insert` writes an audit row, and to exported transcripts and reports. It replaces private key blocks, `Authorization: Bearer` values, `password=`/`token=`/`secret=` pairs, Discord, OpenAI-style and Google API key shapes, JWTs and email addresses, plus the exact values of the agent's own secrets read from settings. It hashes the name in "Invalid user X" lines, which covers raw `query_loki` output as well (proposal 3.10).

Never, in any mode, enforced in code and again by the wrapper:

- block or isolate a protected address, or isolate `ctl`;
- remove a protected key, lock a protected user, or kill a session from a protected key or address;
- add keys or users, or change sudoers, `sshd_config`, nftables outside its own tables, the router, `policy.toml` or `protect.conf`;
- delete a container, image or volume;
- run anything that is not a wrapper verb.

## 5. What must exist first

1. Auth logs in Loki. The journal already ships (`job="journal"`, `unit` label). Add one relabel rule in `alloy/config.alloy` mapping `__journal_syslog_identifier` to `ident`, then re-run `bootstrap.sh` on each node. sshd logs as `sshd-session` from OpenSSH 9.8, so match `ident=~"sshd(-session)?"`.
2. The scrub function, before any security tool ships, since auth logs carry usernames and addresses.
3. On every node, through `bootstrap.sh`: the `nftables` package if missing; `/etc/nftables.d/power-aiops.nft` with table `inet power_aiops`, sets `blocked4` and `blocked6` (`flags timeout`) and the prerouting drop chain, loaded at boot; the `power-aiops` user and its key line; the wrapper and its sudoers line; `protect.conf`. Then point `NODE_SSH_USER` at `power-aiops`.
4. Password SSH login off on every node, if the inventory shows it on, and the `able@Pentium` key gone from every card, not just `pi1`.
5. The router account from the network plan, for `lan_devices` only.
6. `_target()` in `policy.py` reads `container`, else `node`, and refuses a call with neither. The node, power and network plans need the same change, so make it once. Security actions name the node as their policy target; the address, key or user is checked against the protect list, not the rules.

## 6. Phases

1. Now, read-only, no node changes except the Alloy label: `scrub()`; `ssh_logins`, `privilege_events`, `unexpected_containers`; the LogQL alert rules; Able narrows `WEB_HOST` on `ctl` and adds the `ctl` input rule. Built on 10 Dec, except the parts on the testbed (the Alloy label, `WEB_HOST`, the input rule). As built:
   - The tools work without the `ident` label. sshd's lines are selected by `unit=~"sshd?(@.+)?.service"`, which journald sets from the process's cgroup, so a local `logger -t sshd` cannot fake them; an `ident` label can be faked that way. Privilege events are matched by line filters across the whole journal, since sudo and `useradd` run in the user's session scope, not a unit of their own.
   - `ssh_logins` leaves the agent's own logins out of its line query (`!= "<fingerprint>"`) and counts them with one metric query, so they cannot crowd out the rest of the `LOKI_MAX_LIMIT` lines. The fingerprint is read from `NODE_SSH_KEY` (the `.pub` beside it, or the public half an OpenSSH private key carries). Operators' keys go in `KNOWN_KEY_FINGERPRINTS`.
   - The "known ranges" flag on `ssh_logins` waits for the protect list in phase 2, which holds those addresses.
   - Expected containers are a setting, `EXPECTED_CONTAINERS`, until `protect.conf` exists. `unexpected_containers` lists what is not expected, with its risks (privileged, host PID, a mount of `/`, or of the Docker socket or the directory holding it), and expected containers that are absent. It is a Docker tool, offered without `NODES` too, when it checks the local Docker host.
2. Next, still read-only: the `power-aiops` user, wrapper, sudoers line and `protect.conf` on every node; `node_access_inventory`; the agent switches to the forced-command key.
3. Then the responses at recommend: `block_address`, `remove_authorized_key`, `lock_account`, `kill_session` and their rollbacks, each tested on the spare node first (proposal 3.9).
4. Later: `isolate_node`, `lan_devices` and the Docker API filter.

## 7. Tests

Unit tests with fakes, in the style of `tests/test_policy.py`:

- The sshd line parser, on real line shapes: `Accepted publickey ... ED25519 SHA256:...`, `Failed publickey`, `Invalid user`, `Connection closed by invalid user ... [preauth]`, from both `sshd` and `sshd-session`. A username holding instructions comes back as `unknown#...` and nowhere in the output verbatim.
- `scrub()`: each planted secret shape is replaced, and so are the settings' own secret values.
- `decide()` for each new action in each mode, with the shipped rules. A protected address, key, user or node is refused before any SSH call (a fake transport records none).
- The wrapper under pytest with `POWER_AIOPS_SEC_DRYRUN=1`, which prints the argv instead of running it: each verb's exact argv; refusals for `1.2.3.4;id`, `0.0.0.0/0`, `10.0.0.0/8`, an address inside 100.64.0.0/10, a malformed fingerprint, `../root`; every respond verb refused when `protect.conf` is missing.

On the spare node (proposal 3.9), without locking anyone out:

1. Before anything else, check that `ssh <spare>` works from the laptop and keep one session open on the spare for the whole test. For phase 4, someone is at the testbed with a keyboard and screen.
2. Refusals first, at both layers: ask the agent to block the laptop's address, remove the `fyp_testbed` key and isolate `ctl`; then send the same verbs to the wrapper directly over SSH. All must be refused and logged.
3. Make a test source without touching the router: on another node, `sudo ip addr add 192.168.88.50/24 dev eth0` (outside the DHCP pool), then `ssh -b 192.168.88.50 nouser@<spare>` a few times. Detect it, block it with `minutes=2`, check it is dropped, wait for the expiry, then remove the address.
4. Keys and accounts only on a throwaway user `sectest` with a throwaway key: detect the key, remove it, restore it, lock and unlock the account, open a session and kill it. Delete `sectest` at the end.
5. An unexpected container: `docker run -d --name sec-smoke --entrypoint sleep power-aiops:latest 600`; detect, pause, then remove it by hand.
6. Isolation last, with `minutes=2`: confirm the dead-man timer lifts it before testing `release_node`.
7. After each step: the `audit` table shows asked, approved, started and done; the node's journal has the `power-aiops-sec` lines; `nft list table inet power_aiops` is empty again.

## 8. Open questions for Able

1. Which node is the spare for the response tests, and when can someone be at the testbed for phase 4?
2. Can the laptop have a fixed lease on the testbed LAN, so the protect list can name its address? Whose other keys and devices belong on the list (Patrick's, Peter's)?
3. May `WEB_HOST` on `ctl` change from 0.0.0.0 to 192.168.88.10 now? Who else has the "Marconi" SSID password?
4. Does `admin` have passwordless sudo, and is password SSH login on? The inventory will answer this; the plan assumes the worst until then.
5. The web now has a login with admin and operator roles. Should access-cutting approvals need the admin role, or come only from your Discord user ID?
6. Should security actions share `max_actions_per_incident` (3), or have their own budget? Blocking several sources in one incident would use it up.
7. Is a Docker API filter worth building for the project, or is "the policy and the wrapper limit the model, not a compromised `ctl`" acceptable as a stated limitation?
8. Do security tasks belong in the benchmark? The proposal's catalogue covers faults and power events only, so adding them would mean a Chapter 3 change agreed with the supervisors.
