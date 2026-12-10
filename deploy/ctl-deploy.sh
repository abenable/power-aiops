#!/usr/bin/env bash
# Deploys the newest commit on origin/main once GitHub CI has passed on it: fast-forward,
# rebuild, check health, and roll back to the last good commit if the new one does not come up.
# Run every 2 minutes by power-aiops-deploy.timer; see docs/deployment.md (Automatic deploys).
set -euo pipefail

cd "$(dirname "$(readlink -f "$0")")/.."
BRANCH=${BRANCH:-main}
GH_REPO=${GH_REPO:-abenable/power-aiops}
STATE=${STATE_DIRECTORY:-.git/deploy}  # the last deployed and the last failed commit
mkdir -p "$STATE"

env_value() { grep -m1 "^$1=" .env 2>/dev/null | cut -d= -f2- | tr -d "\"'" || true; }

notify() {  # to the journal, and to the bot's alert channel when .env names one
  echo "$1"
  local token channel
  token=$(env_value DISCORD_BOT_TOKEN) channel=$(env_value DISCORD_ALERT_CHANNEL_ID)
  [ -n "$token" ] && [ -n "$channel" ] || return 0
  curl -fsS -m 10 -o /dev/null -H "Authorization: Bot $token" -H "Content-Type: application/json" \
    -d "$(python3 -c 'import json, sys; print(json.dumps({"content": sys.argv[1]}))' "$1")" \
    "https://discord.com/api/v10/channels/$channel/messages" || true
}

ci_state() {  # success, pending or failure, from the commit's GitHub check runs
  local auth=()
  [ -n "${GITHUB_TOKEN:-}" ] && auth=(-H "Authorization: Bearer $GITHUB_TOKEN")
  curl -fsS -m 15 "${auth[@]}" -H "Accept: application/vnd.github+json" \
    "https://api.github.com/repos/$GH_REPO/commits/$1/check-runs" | python3 -c '
import json, sys
runs = json.load(sys.stdin)["check_runs"]
if not runs or any(r["status"] != "completed" for r in runs):
    print("pending")
elif all(r["conclusion"] in ("success", "skipped", "neutral") for r in runs):
    print("success")
else:
    print("failure")'
}

healthy() {  # the API answers within 2 minutes and no service has exited or is restarting
  local port
  port=$(env_value API_PORT)
  for _ in $(seq 24); do
    if curl -fsS -m 5 "http://127.0.0.1:${port:-8000}/health" >/dev/null 2>&1; then
      sleep 10
      [ -z "$(docker compose ps -a -q --status exited --status restarting)" ]
      return
    fi
    sleep 5
  done
  return 1
}

# Compose bind-mounts policy.toml into bot and api, which keep the file they started with
# when git replaces it. So git's result is copied back into that same file, and the
# containers see the new rules, and any mode set from the web stays in it, even mid-deploy.
# The mode is the one local change carried over: put the shipped file back (in place), run
# git, then set the mode again. Any other local change is left, so git refuses and the
# deploy reports it.
mode_of() { sed -n '0,/^\[/{s/^mode *= *"\([a-z-]*\)".*/\1/p}'; }  # the top-level mode: before any table
with_mode() { sed '0,/^\[/{s/^mode *= *"[a-z-]*"/mode = "'"$1"'"/}'; }
on_policy() {  # on_policy <commit git moves to> <git command...>
  local to=$1 mode="" status=0 live=.git/policy.toml.live text; shift
  ln -f policy.toml "$live"  # a second name for the file the containers have
  if ! git diff --quiet HEAD "$to" -- policy.toml; then
    mode=$(mode_of <policy.toml)
    if [ -n "$mode" ] && [ "$(git show HEAD:policy.toml | with_mode "$mode")" = "$(cat policy.toml)" ]; then
      git show HEAD:policy.toml >policy.toml
    else
      mode=""
    fi
  fi
  git update-index -q --refresh >/dev/null || true  # same content, other inode: not a local change
  "$@" || status=$?
  [ policy.toml -ef "$live" ] || { cat policy.toml >"$live" && ln -f "$live" policy.toml; }
  if [ -n "$mode" ]; then text=$(with_mode "$mode" <policy.toml) && printf '%s\n' "$text" >policy.toml; fi
  rm -f "$live"
  return $status
}

git fetch -q origin "$BRANCH"
target=$(git rev-parse FETCH_HEAD)
deployed=$(cat "$STATE/deployed" 2>/dev/null || git rev-parse HEAD)
[ "$target" = "$deployed" ] && exit 0
[ "$target" = "$(cat "$STATE/failed" 2>/dev/null)" ] && exit 0  # wait for the next push
short=${target:0:7}

ci=$(ci_state "$target") || ci=unknown
case $ci in
  success) ;;
  failure)
    echo "$target" >"$STATE/failed"
    notify "Deploy: CI failed on \`$short\`, so $(hostname) stays on \`${deployed:0:7}\`."
    exit 0 ;;
  *) echo "CI on $short is $ci; checking again on the next run."; exit 0 ;;
esac

if ! on_policy "$target" git merge --ff-only -q "$target"; then
  echo "$target" >"$STATE/failed"
  notify "Deploy: $(hostname) cannot fast-forward to \`$short\`. Local changes in $PWD? See \`git status\` there."
  exit 1
fi

if docker compose up -d --build && healthy; then
  echo "$target" >"$STATE/deployed"
  rm -f "$STATE/failed"
  docker image prune -f --filter "label=com.docker.compose.project=$(basename "$PWD")" >/dev/null
  notify "Deploy: \`$short\` is live on $(hostname): $(git log -1 --format=%s "$target")"
else
  echo "$target" >"$STATE/failed"
  on_policy "$deployed" git reset -q --keep "$deployed" && docker compose up -d --build || true
  notify "Deploy: \`$short\` did not come up on $(hostname), rolled back to \`${deployed:0:7}\`. Log: \`journalctl -u power-aiops-deploy\`."
  exit 1
fi
