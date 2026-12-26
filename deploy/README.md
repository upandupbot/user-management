# Deploying to EC2 behind nginx

The app runs under gunicorn on `127.0.0.1:5010`, and nginx serves it at
`http://13.246.163.179/user-management/`. nginx forwards the full
`/user-management/...` path; the app strips the prefix itself.

## 1. Code and Python environment

```bash
cd /home/ubuntu
git clone https://github.com/upandupbot/user-management.git
cd user-management
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

## 2. Secrets

### The Google service-account key

Keep the key outside the repo folder. Get it from Render (the
`SWAP_AUDIT_SERVICE_ACCOUNT_JSON` value) or download a new JSON key from
Google Cloud (IAM & Admin → Service Accounts → Keys). Paste it into:

```bash
mkdir -p /home/ubuntu/user-management-secrets
nano /home/ubuntu/user-management-secrets/service-account.json
chmod 600 /home/ubuntu/user-management-secrets/service-account.json
python3 -m json.tool /home/ubuntu/user-management-secrets/service-account.json > /dev/null && echo "key OK"
```

### Settings: `config.ini` (what the live server uses)

The app reads `config.ini` from the repo folder. Start from the template:

```bash
cd /home/ubuntu/user-management
cp config.example.ini config.ini
chmod 600 config.ini
nano config.ini
```

It needs at least:

```ini
[Pipefy]
pipefy_api_token = <Pipefy token>

[Audit]
sheet_id = <Google Sheet ID>
service_account_file = /home/ubuntu/user-management-secrets/service-account.json

[Web]
password = <shared team password>

[PaperTrail]
papertrail_log_url = <same as the other integrations' segredo.ini>
papertrail_log_token = <same as the other integrations' segredo.ini>
```

The `[PaperTrail]` values send activity logs (sign-ins, applies with one
line per card, undo, warnings and errors) to Papertrail, under
`user-management` (or `user-management-staging`). Copy them from the
`[PaperTrail]` section of `/home/ubuntu/creative-approval-tasking/segredo.ini`.
Without them, nothing is sent; the app works the same.

- `service_account_file` must be the **full path on the server**. A file
  name copied from a laptop's `config.ini` won't exist there.
- Without `[Web] password`, anyone who can reach the page can use the
  tool. Check after starting (step 3) that the session check shows
  `"password_required":true`.

The systemd unit also loads `.env`, and the file must exist even if it's
empty:

```bash
touch .env && chmod 600 .env
```

### Or: settings in `.env`

Instead of `config.ini`, you can put the same settings in `.env` as
environment variables (`PIPEFY_API_TOKEN`, `SWAP_WEB_PASSWORD`,
`SWAP_AUDIT_SHEET_ID`, `SWAP_AUDIT_SERVICE_ACCOUNT_FILE`); see
`deploy/env.example`. Values in `.env` override `config.ini`.

`.env` must use `NAME=value` lines only. Don't paste `config.ini` content
(`[Pipefy]`, `name = value`) into it: systemd ignores those lines.

`config.ini` and `.env` are both git-ignored; never commit them (this
repo is public).

## 3. Run the app with systemd

```bash
sudo cp deploy/user-management.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now user-management
sudo systemctl status user-management
curl -s http://127.0.0.1:5010/user-management/api/session
```

The last command should print JSON ending in `"password_required":true`.
If it says `false`, the password isn't set: see step 2. If the service
doesn't start, check the log:

```bash
sudo journalctl -u user-management -n 50 --no-pager
```

## 4. nginx

Back up the site config, then paste the two `location` blocks from
`deploy/nginx-user-management.conf` inside the existing
`server { listen 80; ... }` block, next to the other `location` blocks
and before that block's closing `}`:

```bash
ls /etc/nginx/sites-enabled/
sudo cp /etc/nginx/sites-enabled/default /home/ubuntu/nginx-default.backup
sudo nano /etc/nginx/sites-enabled/default
```

Then test and reload:

```bash
sudo nginx -t && sudo systemctl reload nginx
```

Check through nginx, then open `http://13.246.163.179/user-management/`
and sign in. History should say "shared team history"; if it says "this
server only", the Google key or Sheet ID isn't working (see the log).

```bash
curl -s -o /dev/null -w "%{http_code}\n" http://127.0.0.1/user-management/
```

If `nginx -t` fails, nothing changes; restore the backup with
`sudo cp /home/ubuntu/nginx-default.backup /etc/nginx/sites-enabled/default`.

## 5. Health check (restart if it stops responding)

systemd already restarts the app if it crashes (`Restart=always`) and starts
it on boot. The health check covers the other case: the app is running but
frozen. Every minute a timer calls `/api/health` on gunicorn directly; after
3 failed checks in a row it restarts the app. When the app comes back it logs
"Restarted by the health check" to Papertrail as a warning.

```bash
cd /home/ubuntu/user-management
sudo install -m 755 -o root -g root deploy/healthcheck.sh /usr/local/bin/user-management-healthcheck
sudo cp deploy/user-management-healthcheck.service deploy/user-management-healthcheck.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now user-management-healthcheck.timer
systemctl list-timers user-management-healthcheck.timer --no-pager
```

The script is copied to `/usr/local/bin` owned by root because it runs as
root (it has to, to restart the service), so it shouldn't run from a folder
the app user can edit.

Check it's working:

```bash
curl -s http://127.0.0.1:5010/user-management/api/health
sudo journalctl -t user-management-healthcheck -n 20 --no-pager
```

The first prints `{"ok":true,...}`. The journal only has lines when a check
fails or the app recovers. Stopping the app on purpose
(`sudo systemctl stop user-management`) doesn't trigger a restart: the check
skips a service that isn't running.

## 6. Shared database (Aurora) instead of the Google Sheet

History and saved co-assignee additions can live in an AWS Aurora (or RDS)
MySQL database instead of the Google Sheet. The app uses the database when
`[Database]` is set and it can connect; if it can't at start-up, it falls
back to the Sheet and logs a warning to Papertrail.

**a. Create the schema and an app user** (once, as an admin, e.g. in MySQL
Workbench). Use utf8mb4, not "utf8": MySQL's utf8 can't store every
character, so some names and titles would fail to save.

```sql
CREATE DATABASE user_management CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
CREATE USER 'um_app'@'%' IDENTIFIED BY '<a strong password>';
GRANT SELECT, INSERT, UPDATE, CREATE, INDEX ON user_management.* TO 'um_app'@'%';
```

The app creates its three tables (`audit_log`, `cover_batches`,
`cover_cards`) itself. It never deletes rows, so the user doesn't need
DELETE or DROP.

**b. Let the server reach it.** The database's security group must allow
port 3306 from this EC2 instance (or its security group).

**c. Add the settings** to `config.ini` (template in `config.example.ini`):

```ini
[Database]
host = <cluster writer endpoint>
port = 3306
name = user_management
user = um_app
password = <the password from step a>
```

To keep the password out of the file, leave `password` out and add
`SWAP_DB_PASSWORD=...` to `.env` instead. A password containing ` ;` or
` #` (a space then ; or #) must go in `.env`, because config.ini treats
those as the start of a comment.

**d. Copy the Sheet's data across**, before restarting the app:

```bash
cd /home/ubuntu/user-management
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m swap_assignee.migrate_sheet_to_db            # dry run: reads only
.venv/bin/python -m swap_assignee.migrate_sheet_to_db --apply    # copies the rows
```

The dry run shows, per tab, how many rows are in the Sheet and how many
would be copied, and changes nothing. `--apply` copies them and then checks
every Sheet row has a copy (`OK` per tab). The Sheet is only read; it stays
as an archive. Running it again copies only rows added since.

**e. Switch the app over:** `sudo systemctl restart user-management`. The
Papertrail start-up line should say `shared history in the database`, and
History should still show the team's past changes.

**f. Run the migration once more** (`--apply`) to pick up anything written
to the Sheet between steps d and e. It's safe: it never undoes a change the
app has since made in the database.

## 7. Automatic deploys

A timer checks GitHub every 2 minutes. When something new is merged to
`main` and its tests have passed, the server pulls it, installs new
requirements, restarts the app and worker, and checks the new version
answers. If it doesn't, the server goes back to the version before and
doesn't try that one again. Results go to Papertrail as `user-management`,
and the running version is at the bottom of the page.

**Before turning it on:** from then on, merging to `main` changes the live
tool. In GitHub, under Settings > Branches, a repo admin should protect
`main`: require a pull request and the `pytest` check.

The live folder must be on `main`, up to date and have no edited files:

```bash
cd /home/ubuntu/user-management
git status --short --untracked-files=no    # should print nothing
sudo install -m 755 -o root -g root deploy/autodeploy.sh /usr/local/bin/user-management-autodeploy
sudo user-management-autodeploy --check    # changes nothing; should say "Up to date"
sudo cp deploy/user-management-autodeploy.service deploy/user-management-autodeploy.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now user-management-autodeploy.timer
```

**What it leaves for a person.** It says so once in Papertrail and waits:

- The merge changes the live service or timer files, the nginx config, or
  the scripts installed in `/usr/local/bin`. A merge can't change system
  settings by itself. Follow "Updating by hand" below; later merges wait
  until that's done.
- The tests failed, or haven't finished after 20 minutes.
- Someone edited files in the folder, or put it on another branch.

It waits up to 30 minutes for searches in progress, because a restart cuts
them off. An Apply carries on after the restart.

| To | Run |
|---|---|
| See what it did | `sudo journalctl -u user-management-autodeploy -n 50 --no-pager` |
| See what it would do now | `sudo user-management-autodeploy --check` |
| Deploy now, without waiting for the timer | `sudo systemctl start user-management-autodeploy` |
| Try a failed version again | `sudo user-management-autodeploy --retry` |
| Pause | `sudo systemctl disable --now user-management-autodeploy.timer` |
| Turn back on | `sudo systemctl enable --now user-management-autodeploy.timer` |

To undo a deploy that works but isn't wanted, revert its pull request on
GitHub and merge the revert. Going back by hand on the server doesn't last:
the timer would put the newer version back.

Staging isn't deployed automatically, because it can be on any branch.

## Notes

- **Workers:** gunicorn always runs a small manager process plus at least
  one worker. The unit uses one worker with 4 threads, which is the
  lowest-memory setup. Keep it at one: the Developer live log and the
  sign-in limit are held in that process's memory.
- **Background worker:** Apply, undo and Ziflow changes run in
  `user-management-worker`, which reads them from the `jobs` table. A
  restart or a closed page doesn't lose them. If it isn't running, changes
  wait and the page says so. Its log lines are in Papertrail and
  `journalctl -u user-management-worker`, not in the Developer live log.
- **Port 5010** only listens on localhost. Keep it closed in the EC2
  security group; nginx on port 80 is the way in.
- **Long searches:** nginx waits up to an hour for a search to finish
  (`proxy_read_timeout 3600s`). An Apply no longer depends on this.
- **HTTP only:** the shared password and session cookie travel
  unencrypted. The unit sets `SWAP_WEB_ALLOW_INSECURE_COOKIE=1` so sign-in
  works over HTTP. Add HTTPS (a domain plus a Let's Encrypt certificate),
  then remove that line.

## Updating by hand

Needed before automatic deploys are on (step 7), or when one is held back.

```bash
cd /home/ubuntu/user-management
git pull
.venv/bin/pip install -r requirements.txt
sudo systemctl restart user-management user-management-worker
```

**First time with the background worker** (once): after `git pull`, install
the worker, then the updated web service. The app creates its new tables.

```bash
sudo cp deploy/user-management-worker.service deploy/user-management.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now user-management-worker
sudo systemctl restart user-management
systemctl is-active user-management user-management-worker
```

Do this when nobody is mid-search or mid-Apply: the old version holds those
in memory. To go back, remove `Environment=SWAP_JOB_WORKER=external` from
the web service and restart it; the app then runs changes itself.

If service or timer files changed, `sudo cp` them to `/etc/systemd/system/`
and run `sudo systemctl daemon-reload` before the restart. If
`deploy/healthcheck.sh` or `deploy/autodeploy.sh` changed, run its `install`
line from step 5 or 7 again.

Run these from inside `/home/ubuntu/user-management`; `git pull` and the
`deploy/` paths only work there.
