"""deploy/autodeploy.sh against real git repos, with stand-ins for systemd,
GitHub and the app: what it deploys, what it holds back, and going back to
the old version when the new one doesn't start."""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from swap_assignee import deploy_note, web

SCRIPT = Path(__file__).resolve().parent.parent / "deploy" / "autodeploy.sh"


BASH = shutil.which("bash")
# The script only runs on the Linux server. On Windows each step is slow
# enough to add minutes, so these run in CI (or WSL) instead.
needs_bash = pytest.mark.skipif(os.name == "nt" or not BASH, reason="Linux only; runs in CI")

STUBS = {
    # A restart "runs" whatever commit is checked out, unless it's in bad/.
    "systemctl": r'''
unit=""; for a in "$@"; do case "$a" in user-management*) unit="$a" ;; esac; done
case "$1" in
  is-active) s=$(cat "$SIM/active-$unit" 2>/dev/null || echo inactive); [ "$2" = --quiet ] || echo "$s"; [ "$s" = active ] ;;
  show) cat "$SIM/worker-restarts" 2>/dev/null || echo 0 ;;
  restart) shift; echo "restart $*" >> "$SIM/log"
    head=$(git -C "$WORKDIR" rev-parse HEAD)
    if [ -f "$SIM/bad/$head" ]; then echo down > "$SIM/version"; else git -C "$WORKDIR" rev-parse --short=7 HEAD > "$SIM/version"; fi
    if [ -f "$SIM/bad-worker/$head" ]; then echo 3 > "$SIM/worker-restarts"; else echo 0 > "$SIM/worker-restarts"; fi ;;
esac''',
    "curl": r'''
url=""; for a in "$@"; do case "$a" in http*) url="$a" ;; esac; done
case "$url" in
  *api/health) v=$(cat "$SIM/version"); [ "$v" = down ] && exit 7
    echo "{\"ok\": true, \"version\": \"$v\", \"searches\": $(cat "$SIM/searches")}" ;;
  *actions*) echo "$url" >> "$SIM/github"; cat "$SIM/runs.json" ;;
esac''',
    "runuser": 'shift 3; exec "$@"',
    "getent": 'echo "app:x:1:1::$HOME:/bin/bash"',
    "flock": "exit 0",
    "sleep": "exit 0",
    "python3": 'exec "$PYTHON" "$@"',
}
VENV = {"python": 'shift 2; echo "note $*" >> "$SIM/log"',
        "pip": 'echo "pip $(cat requirements.txt)" >> "$SIM/log"; [ ! -f "$SIM/bad-pip" ] || ! grep -q "$(cat "$SIM/bad-pip")" requirements.txt'}


def _script(path, body):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/usr/bin/env bash\n" + body.strip() + "\n", encoding="utf-8", newline="\n")
    path.chmod(0o755)


class Server:
    def __init__(self, tmp):
        self.sim, self.dev, self.live, self.state = tmp / "sim", tmp / "dev", tmp / "live", tmp / "state"
        for d in (self.sim / "bad", self.sim / "bad-worker", self.dev):
            d.mkdir(parents=True)
        for name, body in STUBS.items():
            _script(tmp / "bin" / name, body)
        self.bin = tmp / "bin"
        self.git(self.dev, "init", "-q", "-b", "main")
        self.first = self.merge({"app.py": "1", "requirements.txt": "flask", "deploy/README.md": "x"})
        subprocess.run(["git", "clone", "-q", str(self.dev), str(self.live)], check=True)
        for name, body in VENV.items():
            _script(self.live / ".venv" / "bin" / name, body)
        (self.live / "config.ini").write_text("untracked settings")
        self.put("version", self.first[:7])
        self.put("searches", "0")
        self.put("active-user-management", "active")
        self.put("active-user-management-worker", "active")

    def git(self, repo, *args):
        ident = ["-c", "user.name=t", "-c", "user.email=t@example.test", "-c", "core.autocrlf=false"]
        return subprocess.run(["git", "-C", str(repo), *ident, *args], check=True, capture_output=True, text=True).stdout.strip()

    def put(self, name, text):
        (self.sim / name).write_text(text)

    def merge(self, files, title="Change", tests="success"):
        """Something lands on main, with this test result."""
        for name, text in files.items():
            (self.dev / name).parent.mkdir(parents=True, exist_ok=True)
            (self.dev / name).write_text(text)
        self.git(self.dev, "add", "-A")
        self.git(self.dev, "commit", "-q", "-m", f"Merge pull request #7 from x/y\n\n{title}")
        sha = self.git(self.dev, "rev-parse", "HEAD")
        self.tests(sha, tests)
        return sha

    def tests(self, sha, result):
        runs = [] if result is None else [{
            "head_sha": sha, "status": "in_progress" if result == "pending" else "completed",
            "conclusion": None if result == "pending" else result}]
        self.put("runs.json", json.dumps({"workflow_runs": runs}))

    def run(self, *args, **env):
        out = subprocess.run(
            [BASH, "-c", 'cd "$BIN" && PATH="$PWD:$PATH" && exec bash "$SCRIPT" "$@"', "autodeploy", *args],
            capture_output=True, text=True, timeout=60, env={
                **os.environ, "BIN": self.bin.as_posix(), "SCRIPT": SCRIPT.as_posix(), "SIM": self.sim.as_posix(),
                "WORKDIR": self.live.as_posix(), "STATE_DIR": self.state.as_posix(), "PYTHON": Path(sys.executable).as_posix(),
                "HEALTH_WAIT": "1", **env})
        self.out = out.stdout + out.stderr
        return out.returncode

    @property
    def head(self):
        return self.git(self.live, "rev-parse", "HEAD")

    @property
    def log(self):
        f = self.sim / "log"
        return f.read_text().splitlines() if f.exists() else []

    @property
    def notes(self):
        return [line for line in self.log if line.startswith("note")]


@pytest.fixture
def server(tmp_path):
    return Server(tmp_path)


@needs_bash
def test_a_merge_with_passing_tests_goes_live_once(server):
    new = server.merge({"app.py": "2"}, title="Better search")
    assert server.run() == 0, server.out
    assert server.head == new
    assert server.log == [
        "restart user-management user-management-worker",
        f"note --name user-management --level info Deployed {new[:7]} (was {server.first[:7]}): #7 Better search"]
    assert f"head_sha={new}" in (server.sim / "github").read_text()
    assert server.run() == 0 and len(server.log) == 2      # nothing new: nothing done
    assert (server.live / "config.ini").read_text() == "untracked settings"


@needs_bash
def test_new_requirements_are_installed_before_the_restart(server):
    server.merge({"requirements.txt": "flask sqlalchemy"})
    server.run()
    assert [line.split()[0] for line in server.log] == ["pip", "restart", "note"]


@needs_bash
def test_a_version_that_does_not_start_is_undone_and_not_retried(server):
    new = server.merge({"app.py": "broken", "requirements.txt": "flask other"})
    (server.sim / "bad" / new).touch()
    assert server.run() == 1
    assert server.head == server.first and (server.sim / "version").read_text().strip() == server.first[:7]
    assert [line for line in server.log if line.startswith("pip")] == ["pip flask other", "pip flask"]
    assert "--level error" in server.notes[-1] and f"The previous version ({server.first[:7]}) is running." in server.notes[-1]
    n = len(server.log)
    assert server.run() == 0 and len(server.log) == n
    # The next merge goes out as usual; --retry gives the same one another go.
    (server.sim / "bad" / new).unlink()
    assert server.run("--retry") == 0 and server.head == new


@needs_bash
def test_a_worker_that_keeps_crashing_undoes_the_deploy(server):
    new = server.merge({"app.py": "2"})
    (server.sim / "bad-worker" / new).touch()
    assert server.run() == 1 and server.head == server.first
    assert "background worker didn't stay running" in server.notes[-1]


@needs_bash
def test_failed_requirements_never_restart_the_app(server):
    server.merge({"requirements.txt": "nonsense"})
    server.put("bad-pip", "nonsense")
    assert server.run() == 1 and server.head == server.first
    assert not [line for line in server.log if line.startswith("restart")]


@needs_bash
def test_waits_for_tests_and_holds_failed_ones(server):
    new = server.merge({"app.py": "2"}, tests="pending")
    assert server.run() == 0 and server.head == server.first and server.log == []
    server.tests(new, None)
    server.run()
    server.run(TESTS_WAIT="0")
    assert len(server.notes) == 1 and "no finished test run" in server.notes[0]
    server.tests(new, "failure")
    server.run()
    server.run()
    assert server.head == server.first and len(server.notes) == 2 and "tests failed" in server.notes[1]
    server.tests(new, "success")   # re-run on GitHub passed
    server.run()
    assert server.head == new


@needs_bash
def test_waits_for_searches_but_not_forever(server):
    new = server.merge({"app.py": "2"})
    server.put("searches", "2")
    server.run()
    assert server.head == server.first and "Waiting for 2 search(es)" in server.out
    server.run(SEARCH_WAIT="0")
    assert server.head == new


@needs_bash
def test_server_setup_changes_are_left_for_a_person(server):
    server.merge({"app.py": "2", "deploy/user-management.service": "x"})
    server.run()
    server.run()
    assert server.head == server.first and len(server.notes) == 1
    assert "changes server setup (deploy/user-management.service)" in server.notes[0]
    server.git(server.live, "pull", "-q")   # updated by hand
    new = server.merge({"app.py": "3", "deploy/README.md": "docs are fine"})
    server.run()
    assert server.head == new


@needs_bash
def test_edited_files_and_other_branches_are_left_alone(server):
    server.merge({"app.py": "2"})
    (server.live / "app.py").write_text("fixed on the server")
    server.run()
    assert "have been edited" in server.notes[-1] and (server.live / "app.py").read_text() == "fixed on the server"
    server.git(server.live, "checkout", "-q", "-f", "-b", "test-branch")
    server.run()
    assert "isn't on the main branch" in server.notes[-1] and server.head == server.first


@needs_bash
def test_a_stopped_app_stays_stopped_but_a_crashing_one_gets_its_fix(server):
    new = server.merge({"app.py": "2"})
    server.put("active-user-management", "inactive")
    server.run()
    assert server.log == [] and server.head == server.first
    server.put("active-user-management", "activating")
    server.put("active-user-management-worker", "inactive")   # a stopped worker isn't started
    server.put("version", "down")
    server.run()
    assert server.head == new and server.log[0] == "restart user-management"


@needs_bash
def test_a_deploy_cut_off_part_way_is_finished_next_time(server):
    new = server.merge({"app.py": "2", "requirements.txt": "flask x"})
    server.git(server.live, "pull", "-q")
    server.state.mkdir()
    (server.state / "deploying").write_text(f"{server.first} {new}\n", newline="\n")
    server.run()
    assert [line.split()[0] for line in server.log] == ["pip", "restart", "note"]
    assert not (server.state / "deploying").exists()


@needs_bash
def test_check_changes_nothing(server):
    new = server.merge({"app.py": "2"})
    assert server.run("--check") == 0
    assert f"Would deploy {server.first[:7]} -> {new[:7]}" in server.out
    assert server.head == server.first and server.log == [] and not server.state.exists()


# ---------- the app's side ----------

def test_health_gives_the_version_and_counts_open_searches(monkeypatch):
    from tests.test_web_operations import _client

    monkeypatch.setattr(web, "running_version", lambda: "abc1234")
    client = _client(monkeypatch)
    health = lambda: client.get("/api/health").get_json()
    assert (health()["version"], health()["searches"]) == ("abc1234", 0)
    assert "Version abc1234" in client.get("/").get_data(as_text=True)
    resp = client.post("/api/wizard/scan/stream", json={
        "operation": "add", "old_user": "kate@dydx.digital", "new_user": "robyn@dydx.digital",
        "pipe_ids": ["1"], "exclude_phases_by_pipe": {"1": []}}, buffered=False)
    assert resp.status_code == 200 and health()["searches"] == 1
    resp.get_data()
    resp.close()
    assert health()["searches"] == 0


def test_no_version_line_outside_a_git_checkout():
    page = web.render_index_html("/user-management", "")
    assert "__VERSION__" not in page and "Version" not in page.split("<footer>")[1].split("</footer>")[0]


def test_deploy_notes_use_the_apps_papertrail_settings(monkeypatch, capsys):
    sent = []
    monkeypatch.setattr(deploy_note.PapertrailHTTPHandler, "_post", staticmethod(lambda *a: sent.append(a)))
    monkeypatch.setenv("PAPERTRAIL_LOG_URL", "")   # restored after the test
    monkeypatch.setenv("PAPERTRAIL_LOG_TOKEN", "")
    monkeypatch.delenv("PAPERTRAIL_LOG_URL")
    monkeypatch.delenv("PAPERTRAIL_LOG_TOKEN")
    assert deploy_note.main(["--name", "user-management", "hello"]) == 0 and sent == []
    Path(".env").write_text('OTHER=1\nPAPERTRAIL_LOG_URL="https://logs.example.test"\nPAPERTRAIL_LOG_TOKEN=tok\n')
    assert deploy_note.main(["--name", "user-management", "--level", "error", "50% done: failed"]) == 0
    url, token, line = sent[0]
    assert (url, token) == ("https://logs.example.test", "tok")
    assert line.startswith("user-management: ") and line.endswith("ERROR: 50% done: failed")
