"""Runs on a node, not in the agent: the security tools send this file's source over SSH as
``[sudo -n] python3 -I -c <source> <verb> [args]`` and read the one JSON object it prints.

Standard library only, Python 3.8 or later (a Jetson's Ubuntu). The agent checks every argument
and the protect rules before it calls a verb; the verbs check the arguments' shapes again, since
this is the part that runs as root. Nothing here takes a shell string.

  facts                    the node's default gateways, its own addresses, and the address the
                           agent's SSH connection comes from (run without sudo: sudo drops SSH_CONNECTION)
  inventory                login users, admin groups, authorized keys by fingerprint, quarantined
                           keys, sshd's settings, listening sockets and login sessions
  remove USER FP MIN_LEFT  move USER's key lines with fingerprint FP into the quarantine, unless
                           fewer than MIN_LEFT of USER's keys would be left
  restore USER FP          put the quarantined lines with fingerprint FP back where they were

ponytail: sent with every call, not installed. It is the forced-command wrapper of the security
plan (section 4) in all but name; install it as /usr/local/sbin/power-aiops-sec when that comes.
"""

import base64
import grp
import hashlib
import json
import os
import pwd
import re
import stat
import subprocess
import sys
import time

QUARANTINE = "/var/lib/power-aiops/quarantine"
KEY_FILES = ("authorized_keys", "authorized_keys2")  # sshd's AuthorizedKeysFile on Debian and Ubuntu
USER = re.compile(r"[a-z_][a-z0-9_-]{0,31}\Z")
FP = re.compile(r"SHA256:[A-Za-z0-9+/]{43}\Z")
ADMIN_GROUPS = ("sudo", "docker", "adm", "wheel")
SSHD_KEYS = ("passwordauthentication", "permitrootlogin", "kbdinteractiveauthentication", "pubkeyauthentication")


def run(argv):
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=20, check=False).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def key_of(line):
    """``(type, fingerprint, comment, has_options)`` of one authorized_keys line; None if it holds no key."""
    line = line.strip()
    if not line or line.startswith("#"):
        return None
    options = False
    if not re.match(r"(ssh-|ecdsa-|sk-)", line):
        # Options come first, up to the first blank outside double quotes (sshd's own rule).
        quoted = escaped = False
        for i, ch in enumerate(line):
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                quoted = not quoted
            elif ch in " \t" and not quoted:
                break
        else:
            return None
        line, options = line[i:].lstrip(), True
    parts = line.split(None, 2)
    if len(parts) < 2:
        return None
    try:
        blob = base64.b64decode(parts[1], validate=True)
    except ValueError:
        return None
    fp = "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")
    return parts[0], fp, parts[2].strip() if len(parts) > 2 else "", options


def _read(path):
    """The file's lines; None if it does not exist. A link is refused: root must not follow a user's link."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    with os.fdopen(fd) as f:
        return f.read().splitlines(keepends=True)


def _write(path, lines, owner, mode):
    """Replace ``path`` with ``lines`` in one rename, owned by ``owner`` (uid, gid) with ``mode``."""
    tmp = path + ".power-aiops"
    try:
        os.unlink(tmp)  # a stale one from a run that died
    except FileNotFoundError:
        pass
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as f:
        f.writelines(line if line.endswith("\n") else line + "\n" for line in lines)
        f.flush()
        os.fsync(f.fileno())
    os.chown(tmp, *owner)
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def _ssh_dir(user, create=False):
    p = pwd.getpwnam(user)
    path = os.path.join(p.pw_dir, ".ssh")
    if os.path.islink(path):
        raise ValueError(f"{path} is a link; edit it by hand")
    if create and not os.path.isdir(path):
        os.mkdir(path, 0o700)
        os.chown(path, p.pw_uid, p.pw_gid)
    return path, (p.pw_uid, p.pw_gid)


def _keys(user):
    """``[(file name, line, key)]`` for every line of the user's key files."""
    path, _ = _ssh_dir(user)
    out = []
    for name in KEY_FILES:
        for line in _read(os.path.join(path, name)) or []:
            out.append((name, line, key_of(line)))
    return out


def _quarantine(user):
    return os.path.join(QUARANTINE, user + ".jsonl")


def _quarantined(user):
    lines = _read(_quarantine(user)) or []
    return [json.loads(line) for line in lines if line.strip()]


def facts():
    gateways, addresses = [], []
    for family in ("-4", "-6"):
        for route in json.loads(run(["ip", "-j", family, "route", "show", "default"]) or "[]"):
            hops = [route] + route.get("nexthops", [])
            gateways += [h["gateway"] for h in hops if h.get("gateway")]
    for link in json.loads(run(["ip", "-j", "addr", "show"]) or "[]"):
        addresses += [a["local"] for a in link.get("addr_info", []) if a.get("local")]
    client = (os.environ.get("SSH_CONNECTION") or "").split()
    return {"gateways": gateways, "addresses": addresses, "client": client[0] if client else ""}


def _shadow():
    """``name -> (password state, expired)``; the hashes themselves never leave this function."""
    out, today = {}, int(time.time() // 86400)
    for line in _read("/etc/shadow") or []:
        f = line.rstrip("\n").split(":")
        if len(f) < 8:
            continue
        h = f[1]
        state = "EMPTY" if h == "" else "locked" if h.startswith("!") else "none" if h.startswith("*") else "set"
        out[f[0]] = (state, f[7].isdigit() and int(f[7]) <= today)
    return out


def _sessions():
    out = []
    for row in run(["loginctl", "list-sessions", "--no-legend"]).splitlines():
        sid = row.split()[0] if row.split() else ""
        if not re.fullmatch(r"c?[0-9]+", sid):
            continue
        props = ["Id", "Name", "Remote", "RemoteHost", "Service", "Class", "State", "TTY"]
        shown = run(["loginctl", "show-session", sid, *[f"-p{p}" for p in props]])
        out.append(dict(line.split("=", 1) for line in shown.splitlines() if "=" in line))
    return out


def _sshd():
    out = {}
    for line in run(["sshd", "-T"]).splitlines():
        key, _, value = line.partition(" ")
        if key.lower() in SSHD_KEYS:  # OpenSSH 10 (Ubuntu 26.10) prints them in camel case
            out[key.lower()] = value
    return out


def _listening():
    out = []
    for row in run(["ss", "-Htlnup"]).splitlines():
        f = row.split()
        if len(f) < 5:
            continue
        local = f[4]
        if local.startswith(("127.", "[::1]", "[::ffff:127.")) or "%lo:" in local:
            continue
        names = sorted(set(re.findall(r'\("([^"]+)"', row)))
        entry = {"proto": f[0], "local": local, "process": ",".join(names)}
        if entry not in out:  # tailscaled opens one socket per CPU on the same port
            out.append(entry)
    return out


def inventory():
    shadow = _shadow()
    users, keys = [], []
    for p in pwd.getpwall():
        if p.pw_uid != 0 and (not p.pw_shell or p.pw_shell.endswith(("nologin", "false", "sync", "halt", "shutdown"))):
            continue
        state, expired = shadow.get(p.pw_name, ("?", False))
        users.append({"name": p.pw_name, "uid": p.pw_uid, "shell": p.pw_shell, "password": state, "expired": expired})
        try:
            found = _keys(p.pw_name)
        except (OSError, ValueError) as exc:
            keys.append({"user": p.pw_name, "error": str(exc)})
            continue
        for name, _, k in found:
            if k:
                keys.append({"user": p.pw_name, "file": name, "type": k[0], "fp": k[1], "comment": k[2], "options": k[3]})
    groups = {}
    for g in ADMIN_GROUPS:
        try:
            entry = grp.getgrnam(g)
        except KeyError:
            continue
        groups[g] = sorted(set(entry.gr_mem) | {p.pw_name for p in pwd.getpwall() if p.pw_gid == entry.gr_gid})
    quarantined = []
    if os.path.isdir(QUARANTINE):
        for name in sorted(os.listdir(QUARANTINE)):
            if name.endswith(".jsonl") and USER.match(name[:-6]):
                quarantined += [{"user": name[:-6], "fp": e["fp"], "file": e["file"]} for e in _quarantined(name[:-6])]
    return {
        "users": users,
        "groups": groups,
        "keys": keys,
        "quarantined": quarantined,
        "sshd": _sshd(),
        "listening": _listening(),
        "sessions": _sessions(),
    }


def remove(user, fp, min_left):
    path, _ = _ssh_dir(user)
    moved, left, rewrites = [], set(), []
    for name in KEY_FILES:
        lines = _read(os.path.join(path, name))
        if lines is None:
            continue
        keep = []
        for line in lines:
            k = key_of(line)
            if k and k[1] == fp:
                moved.append({"file": name, "line": line.rstrip("\n"), "fp": fp, "at": int(time.time())})
            else:
                keep.append(line)
                if k:
                    left.add(k[1])
        if len(keep) != len(lines):
            rewrites.append((os.path.join(path, name), keep))
    if not moved:
        return {"removed": 0}
    if len(left) < min_left:
        return {"error": f"refused: that would leave {user} with {len(left)} key(s), and {min_left} must stay"}
    # Quarantine first: if this dies half way, the key is in both places, never in neither.
    os.makedirs(QUARANTINE, mode=0o700, exist_ok=True)
    fd = os.open(_quarantine(user), os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "a") as f:
        f.writelines(json.dumps(e) + "\n" for e in moved)
        f.flush()
        os.fsync(f.fileno())
    for file, keep in rewrites:
        st = os.lstat(file)
        _write(file, keep, (st.st_uid, st.st_gid), stat.S_IMODE(st.st_mode))
    return {"removed": len(moved), "left": len(left)}


def restore(user, fp):
    entries = _quarantined(user)
    back = [e for e in entries if e.get("fp") == fp and e.get("file") in KEY_FILES]
    if not back:
        return {"restored": 0}
    path, owner = _ssh_dir(user, create=True)
    for name in KEY_FILES:
        lines = [e["line"] for e in back if e["file"] == name]
        if not lines:
            continue
        file = os.path.join(path, name)
        current = _read(file)
        if current is None:
            _write(file, lines, owner, 0o600)
            continue
        have = {line.rstrip("\n") for line in current}
        st = os.lstat(file)
        _write(file, current + [line for line in lines if line not in have], (st.st_uid, st.st_gid), stat.S_IMODE(st.st_mode))
    rest = [json.dumps(e) + "\n" for e in entries if e not in back]
    st = os.lstat(_quarantine(user))
    _write(_quarantine(user), rest, (st.st_uid, st.st_gid), 0o600)
    return {"restored": len(back)}


def main(argv):
    verb, args = (argv[0] if argv else ""), argv[1:]
    try:
        if verb == "facts" and not args:
            out = facts()
        elif verb == "inventory" and not args:
            out = inventory()
        elif verb == "remove" and len(args) == 3 and USER.match(args[0]) and FP.match(args[1]) and args[2].isdigit():
            out = remove(args[0], args[1], int(args[2]))
        elif verb == "restore" and len(args) == 2 and USER.match(args[0]) and FP.match(args[1]):
            out = restore(args[0], args[1])
        else:
            out = {"error": "unknown verb or malformed arguments"}
    except (OSError, ValueError, KeyError) as exc:
        out = {"error": f"{type(exc).__name__}: {exc}"}
    print(json.dumps(out))


if __name__ == "__main__":
    main(sys.argv[1:])
