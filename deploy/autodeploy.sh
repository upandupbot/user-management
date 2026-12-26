#!/usr/bin/env bash
# Update the live app when something new is merged to main.
#
# A timer runs this every 2 minutes (user-management-autodeploy.timer). When
# main has a new commit whose tests passed on GitHub, it pulls it, installs
# new requirements, restarts the app and its worker, and checks the new
# version answers. If it doesn't, it goes back to the version before and
# doesn't try that commit again.
#
# It holds back, and says why in Papertrail, when:
#   - the tests failed or haven't run
#   - the merge changes service files, nginx or these scripts: they are
#     installed by hand, so a merge can't change system settings
#   - the folder isn't on main, or has edited files
# It waits (up to 30 min) for searches in progress, which a restart would
# cut off. Applies carry on after a restart by themselves.
#
#   user-management-autodeploy            deploy if there's something new
#   user-management-autodeploy --check    say what it would do, change nothing
#   user-management-autodeploy --retry    try again a version that failed
#
# Installed root-owned in /usr/local/bin, see deploy/README.md. It runs as
# root to restart services; everything that touches the repo (git, pip,
# python) runs as the app's user.
set -u

UNIT="${UNIT:-user-management}"
WORKDIR="${WORKDIR:-/home/ubuntu/user-management}"
APP_USER="${APP_USER:-ubuntu}"
HEALTH_URL="${HEALTH_URL:-http://127.0.0.1:5010/user-management/api/health}"
STATE="${STATE_DIR:-/var/lib/user-management-autodeploy}"
GITHUB_API="${GITHUB_API:-https://api.github.com}"
SEARCH_WAIT="${SEARCH_WAIT:-1800}"    # longest wait for searches, seconds
TESTS_WAIT="${TESTS_WAIT:-1200}"      # say so when tests take longer than this
HEALTH_WAIT="${HEALTH_WAIT:-90}"      # how long the new version has to answer
WORKER_SETTLE="${WORKER_SETTLE:-20}"  # how long the worker must stay up
WORKER="${UNIT}-worker"

# Installed by hand, never by this script.
BY_HAND=(
    deploy/autodeploy.sh deploy/healthcheck.sh deploy/nginx-user-management.conf
    deploy/user-management.service deploy/user-management-worker.service
    deploy/user-management-healthcheck.service deploy/user-management-healthcheck.timer
    deploy/user-management-autodeploy.service deploy/user-management-autodeploy.timer
)

CHECK=0
RETRY=0
case "${1:-}" in
    "") ;;
    --check) CHECK=1 ;;
    --retry) RETRY=1 ;;
    *) echo "Usage: $(basename "$0") [--check|--retry]" >&2; exit 2 ;;
esac

APP_HOME="$(getent passwd "$APP_USER" | cut -d: -f6)"
as_user() { runuser -u "$APP_USER" -- env HOME="$APP_HOME" GIT_TERMINAL_PROMPT=0 "$@"; }
repo() { as_user git -C "$WORKDIR" "$@"; }

# note LEVEL MESSAGE: to the journal and Papertrail.
note() {
    echo "$2"
    [ "$CHECK" = 1 ] && return 0
    as_user .venv/bin/python -m swap_assignee.deploy_note --name "$UNIT" --level "$1" "$2" || true
}

# note_once KEY LEVEL MESSAGE: once per version and reason, not every 2 minutes.
note_once() {
    if [ "$CHECK" = 0 ] && [ "$(cat "$STATE/last-note" 2>/dev/null)" = "$1" ]; then return 0; fi
    note "$2" "$3"
    [ "$CHECK" = 1 ] || echo "$1" > "$STATE/last-note"
}

# waited KEY: seconds since this was first asked about this key.
waited() {
    local key since now
    now=$(date +%s)
    read -r key since 2>/dev/null < "$STATE/waiting"
    if [ "${key:-}" != "$1" ]; then
        since=$now
        [ "$CHECK" = 1 ] || echo "$1 $now" > "$STATE/waiting"
    fi
    echo $((now - since))
}

# health FIELD: one value from the health reply; fails when the app doesn't answer.
health() {
    curl --fail --silent --max-time 10 "$HEALTH_URL" 2>/dev/null | python3 -I -c '
import json, sys
d = json.load(sys.stdin)
if d.get("ok") is not True: sys.exit(1)
print(d.get(sys.argv[1], ""))' "$1" 2>/dev/null
}

# success, failure, pending, or unknown (no run yet, or GitHub didn't answer).
tests_for() {
    curl --fail --silent --max-time 20 -H "Accept: application/vnd.github+json" \
        "$GITHUB_API/repos/$REPO/actions/workflows/tests.yml/runs?head_sha=$1&branch=main&event=push&per_page=1" \
        2>/dev/null | python3 -I -c '
import json, sys
try:
    run = json.load(sys.stdin)["workflow_runs"][0]
    if run["head_sha"] != sys.argv[1]: print("unknown")
    elif run["status"] != "completed": print("pending")
    else: print("success" if run["conclusion"] == "success" else "failure")
except Exception: print("unknown")' "$1"
}

install_requirements() {
    if repo diff --quiet "$OLD" "$NEW" -- requirements.txt; then return 0; fi
    echo "Installing requirements"
    as_user .venv/bin/pip install --quiet --disable-pip-version-check -r requirements.txt
}

# in_use UNIT: running, or crashing. Not one that's stopped on purpose or not
# installed. A crashing app counts, so a merge that fixes it still goes out.
in_use() {
    case "$(systemctl is-active "$1" 2>/dev/null)" in active|activating|reloading|failed) return 0 ;; esac
    return 1
}

restart() {
    if [ "$HAS_WORKER" = 1 ]; then systemctl restart "$UNIT" "$WORKER"; else systemctl restart "$UNIT"; fi
}

# healthy [COMMIT]: the app answers (as that commit) and the worker stays up.
healthy() {
    local end version
    end=$(($(date +%s) + HEALTH_WAIT))
    while :; do
        if version=$(health version); then
            if [ -z "${1:-}" ] || [ -z "$version" ] || [ "${1#"$version"}" != "$1" ]; then break; fi
        fi
        if [ "$(date +%s)" -ge "$end" ]; then WHY="the app didn't answer within ${HEALTH_WAIT}s"; return 1; fi
        sleep 2
    done
    if [ "$HAS_WORKER" = 1 ]; then
        sleep "$WORKER_SETTLE"
        if ! systemctl is-active --quiet "$WORKER" || [ "$(systemctl show -p NRestarts --value "$WORKER")" != 0 ]; then
            WHY="the background worker didn't stay running"
            return 1
        fi
    fi
}

# go_back REASON: put the old version back. Restarts only if RESTARTED=1.
go_back() {
    local after="The previous version (${OLD:0:7}) is running."
    if ! repo reset --quiet --hard "$OLD" || ! install_requirements; then
        after="Putting back ${OLD:0:7} also failed: this needs someone on the server."
    elif [ "$RESTARTED" = 1 ]; then
        restart
        healthy || after="Went back to ${OLD:0:7}, but $WHY: this needs someone on the server."
    fi
    echo "$NEW" > "$STATE/failed"
    rm -f "$STATE/deploying"
    note error "Deploy of ${NEW:0:7} failed: $1. $after"
    exit 1
}

cd "$WORKDIR" || exit 1
if [ "$CHECK" = 0 ]; then
    mkdir -p "$STATE"
    exec 9> "$STATE/lock"
    flock -n 9 || { echo "Another deploy is running."; exit 0; }
    [ "$RETRY" = 1 ] && rm -f "$STATE/failed" "$STATE/last-note"
fi

if ! in_use "$UNIT"; then
    [ "$CHECK" = 1 ] && echo "$UNIT isn't running; nothing would be deployed."
    exit 0
fi

HAS_WORKER=0
in_use "$WORKER" && HAS_WORKER=1
RESTARTED=0
WHY=""

# A deploy cut off part-way (e.g. the server rebooted) is picked up here.
RESUME=0
if [ "$CHECK" = 0 ] && read -r OLD NEW 2>/dev/null < "$STATE/deploying"; then
    if [ "$(repo rev-parse HEAD)" = "$NEW" ]; then RESUME=1; else rm -f "$STATE/deploying"; fi
fi

if [ "$RESUME" = 0 ]; then
    if [ "$(repo rev-parse --abbrev-ref HEAD)" != main ]; then
        note_once "not-main" warning "Automatic deploys are paused: $WORKDIR isn't on the main branch."
        exit 0
    fi
    if ! repo fetch --quiet origin +refs/heads/main:refs/remotes/origin/main; then
        echo "Couldn't reach GitHub; trying again next time."
        exit 0
    fi
    OLD=$(repo rev-parse HEAD) || exit 1
    NEW=$(repo rev-parse refs/remotes/origin/main) || exit 1
    if [ "$OLD" = "$NEW" ]; then
        if [ "$CHECK" = 1 ]; then echo "Up to date (${OLD:0:7})."; else rm -f "$STATE/last-note" "$STATE/waiting"; fi
        exit 0
    fi
    if [ "$(cat "$STATE/failed" 2>/dev/null)" = "$NEW" ]; then
        [ "$CHECK" = 1 ] && echo "${NEW:0:7} failed before; fix it with a new merge, or use --retry."
        exit 0
    fi
    if [ -n "$(repo status --porcelain --untracked-files=no)" ]; then
        note_once "$NEW:edited" warning "Not deploying ${NEW:0:7}: files in $WORKDIR have been edited on the server."
        exit 0
    fi
    if ! repo merge-base --is-ancestor "$OLD" "$NEW"; then
        note_once "$NEW:diverged" warning "Not deploying ${NEW:0:7}: the server has commits that aren't on main."
        exit 0
    fi
    held=$(repo diff --name-only "$OLD" "$NEW" -- "${BY_HAND[@]}" | tr '\n' ' ')
    if [ -n "$held" ]; then
        note_once "$NEW:by-hand" warning "Not deploying ${NEW:0:7}: it changes server setup (${held% }). Update by hand, see deploy/README.md."
        exit 0
    fi

    REPO=$(repo remote get-url origin | sed -E 's#^(https://github\.com/|git@github\.com:)##; s#\.git$##')
    tests=$(tests_for "$NEW")
    case "$tests" in
        success) ;;
        failure)
            note_once "$NEW:tests" warning "Not deploying ${NEW:0:7}: its tests failed on GitHub."
            exit 0 ;;
        *)
            [ "$CHECK" = 1 ] && echo "Waiting for the tests of ${NEW:0:7} ($tests)."
            if [ "$(waited "$NEW:tests")" -ge "$TESTS_WAIT" ]; then
                note_once "$NEW:no-tests" warning "Still not deploying ${NEW:0:7}: no finished test run on GitHub for it yet."
            fi
            exit 0 ;;
    esac

    searches=$(health searches)
    if [ "${searches:-0}" != 0 ] && [ "$(waited "$NEW:searches")" -lt "$SEARCH_WAIT" ]; then
        echo "Waiting for $searches search(es) to finish before deploying ${NEW:0:7}."
        exit 0
    fi
    if [ "$CHECK" = 1 ]; then
        echo "Would deploy ${OLD:0:7} -> ${NEW:0:7}:"
        repo log --first-parent --format='  %h %s' "$OLD..$NEW"
        exit 0
    fi

    echo "Deploying ${OLD:0:7} -> ${NEW:0:7}"
    echo "$OLD $NEW" > "$STATE/deploying"
    repo merge --quiet --ff-only "$NEW" || go_back "git couldn't update the folder"
fi

install_requirements || go_back "installing the requirements failed"
RESTARTED=1
restart
healthy "$NEW" || go_back "$WHY"

rm -f "$STATE/deploying" "$STATE/failed" "$STATE/last-note" "$STATE/waiting"
# A merge commit's title is "Merge pull request #19 from ..."; its body
# starts with the pull request's own title.
title=$(repo log -1 --format='%s' "$NEW")
body=$(repo log -1 --format='%b' "$NEW" | sed -n '/./{p;q}')
case "$title" in "Merge pull request "*) [ -n "$body" ] && title="$(echo "$title" | cut -d' ' -f4) $body" ;; esac
note info "Deployed ${NEW:0:7} (was ${OLD:0:7}): $title"
