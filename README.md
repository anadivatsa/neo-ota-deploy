# neo-ota-deploy

Atomic slot-based OTA deploy system for Raspberry Pi services. Fetches a git ref into a staging
slot, performs a 3-gate health check, and automatically rolls back within seconds if anything fails.
Zero manual intervention on bad deploys. Safe to reboot mid-deploy.

Built for a smart home hub running as a systemd service, but the engine is generic — it works with
any service that exposes an HTTP health endpoint.

---

## How It Works

### Slot Architecture

Two git clones of your app repo live in `slots/a` and `slots/b`. A `current` symlink points at
whichever slot is active. The inactive slot is the staging area.

```
neo-ota/
├── ota_deploy.py        deploy engine
├── deploy.sh            CLI trigger: ./deploy.sh <git-ref>
├── install.sh           one-time setup
├── ota.env              config (copy from ota.env.example)
├── state.json           crash-recovery state (written before health check)
├── ota.db               SQLite deploy log (append-only)
├── slots/
│   ├── a/               git clone of your app repo
│   └── b/               git clone of your app repo
└── current -> slots/a   symlink — only ever points at a or b
```

**Why two slots instead of git-in-place?**
Doing `git reset --hard` directly in the live directory creates a window where files are being
overwritten while the service is reading them. The inactive slot is fully prepared before the
running service sees any new code.

**Why a symlink for the atomic swap?**
`os.rename()` on a symlink is a single syscall — atomic at the filesystem level. There is no
window where the pointer is undefined. The service is stopped before the flip; if the Pi loses
power between stop and start, `current` still points at the new slot and `ota-recover.service`
detects the interrupted state on the next boot and rolls back automatically.

`ln -sfn` is deliberately avoided: it does `unlink + symlink` as two separate operations, leaving
a gap where `current` doesn't exist. The deploy engine uses `os.symlink(new, tmp) + os.rename(tmp,
current)` instead.

### Runtime File Linking

Gitignored state files (tokens, tags, config) live in the canonical app directory and must persist
across slot swaps. After every git checkout, `_link_runtime_files()` symlinks them into the new
slot:

```
slots/a/hub.env           -> ~/smarthome/hub.env
slots/a/spotify_tokens.json -> ~/smarthome/spotify_tokens.json
slots/a/data/             -> ~/smarthome/data/
...
```

Because these files match `.gitignore`, `git clean -fd` will not remove the symlinks. State
survives every deploy.

### Health Check — 3 Gates

All three gates must pass within `OTA_HEALTH_TIMEOUT` seconds (default 30s). Any gate failure
triggers immediate rollback.

| Gate | Check | Pass condition |
|------|-------|----------------|
| 1 | `systemctl is-active <SERVICE>` | returns `active` |
| 2 | `GET http://127.0.0.1:<PORT><HEALTH_PATH>` | HTTP 200 |
| 3 | `NRestarts` count stable for `OTA_STABLE_WINDOW`s after Gate 1 | count doesn't increase |

Gate 3 catches crash-loops: a service that starts, crashes, and restarts will pass Gate 1 briefly
but then fail Gate 3 when the restart count increases.

### Rollback

When any gate fails:

1. `systemctl stop <SERVICE>`
2. Atomic symlink flip back to the previous slot
3. `systemctl start <SERVICE>`
4. Wait up to 15s for the old version to come back active
5. Log `outcome=rolled_back` to `ota.db`
6. Send Telegram notification

The old slot is never modified during a deploy — it is always intact and ready to take over.
Rollback is a symlink flip + service restart: completes in 2–4 seconds.

### Crash Safety

`state.json` tracks the deploy phase:

- `idle` — no deploy in progress
- `staging` — git fetch in progress; symlink not yet flipped; old code is safe
- `health_checking` — symlink flipped, health check running

`ota-recover.service` runs as a oneshot `Before=<your-service>` on every boot. If it finds
`phase=health_checking`, it rolls back before the service starts. A reboot during the health
check window is treated as a failed health check — conservative but correct.

---

## Setup

**Prerequisites:** Python 3.10+, git, sudo access for systemctl, a systemd service to manage.

```bash
# 1. Clone this repo
git clone https://github.com/anadivatsa/neo-ota-deploy ~/neo-ota
cd ~/neo-ota

# 2. Edit the service files — update all hardcoded paths to match your user/directories
#    hub-test.service:   WorkingDirectory, ExecStart, EnvironmentFile
#    ota-recover.service: ExecStart path

# 3. Copy and fill in config
cp ota.env.example ota.env
# Edit OTA_SERVICE, OTA_PORT, OTA_HEALTH_PATH, OTA_HEALTH_KEY

# 4. Run the installer (clones your app repo into slots/, installs systemd units)
#    Pass your app repo path as the first argument if it's not at ~/smarthome
bash install.sh

# 5. Verify the test service is up
./deploy.sh --status
```

The installer clones your app repo locally into `slots/a` and `slots/b` using `git clone`, then
adds the GitHub remote so future deploys can `git fetch` new commits.

---

## Usage

```bash
# Deploy a branch, tag, or SHA
./deploy.sh master
./deploy.sh v1.2.3
./deploy.sh abc1234

# Print current slot and commit
./deploy.sh --status

# Print deploy history
./deploy.sh --log

# Boot-time crash recovery (called by ota-recover.service — rarely needed manually)
./deploy.sh --recover
```

Output format:
```
12:01:53 [ota] INFO  === OTA Deploy: master ===
12:01:53 [ota] INFO  Current slot: a (6d892fc448d2)
12:01:53 [ota] INFO  Staging into: b
12:01:55 [ota] INFO  Resolved master → 6d892fc448d2
12:01:55 [ota] INFO  Staged: 6d892fc448d2  "feat: add new scene"
12:01:55 [ota] INFO  Stopping hub ...
12:01:56 [ota] INFO  Symlink swapped: current → slots/b
12:01:56 [ota] INFO  Starting hub from slots/b ...
12:01:56 [ota] INFO  Running health check (timeout=30s) ...
12:01:57 [ota] INFO    [health] Gate 1 PASSED — service is active
12:01:59 [ota] INFO    [health] Gate 2 PASSED — HTTP 200
12:02:09 [ota] INFO    [health] Gate 3 PASSED — NRestarts stable, no crash-loop
12:02:09 [ota] INFO  === Deploy SUCCESS in 15.5s ===
```

---

## Configuration

All config lives in `ota.env` (see `ota.env.example`):

| Variable | Default | Description |
|----------|---------|-------------|
| `OTA_SERVICE` | `hub-test` | systemd service name to manage |
| `OTA_PORT` | `5099` | port the service listens on |
| `OTA_HEALTH_PATH` | `/api/info` | health endpoint path |
| `OTA_HEALTH_TIMEOUT` | `30` | seconds for all gates to pass |
| `OTA_STABLE_WINDOW` | `10` | seconds Gate 3 watches for crash-loops |
| `OTA_GIT_REMOTE` | `origin` | git remote to fetch from |
| `OTA_HEALTH_KEY` | _(empty)_ | API key sent as `X-Neo-Key` header |
| `OTA_SMARTHOME_DIR` | `~/smarthome` | canonical app directory for runtime links |

Telegram notifications require `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` in the environment
(or in `~/smarthome/notifier.env`).

---

## Deploy Log

Every deploy is appended to `ota.db` (SQLite, never truncated):

```
./deploy.sh --log

Timestamp                   Ref                  Commit         Outcome        Gate Failed                    Duration
------------------------------------------------------------------------------------------------------------------------
2026-06-20T12:01:53+00:00   master               6d892fc448d2   success                                       15.5s
2026-06-20T13:23:24+00:00   ota-break-test       5f8ca680b184   rolled_back    gate2_http_not_200             34.6s
```

---

## Demo Results

All numbers below are from actual test runs on a Raspberry Pi 4 (2026-06-20). Nothing is rounded
or estimated.

### Happy-Path Deploy — 15.5s

Deployed `master` (commit `6d892fc`) to the test instance on port 5099.

```
12:01:53 [ota] INFO  === OTA Deploy: master ===
12:01:53 [ota] INFO  Current slot: a (6d892fc448d2)
12:01:53 [ota] INFO  Staging into: b
12:01:55 [ota] INFO  Fetching from origin in slots/b ...
12:01:55 [ota] INFO  Resolved master → 6d892fc448d2
12:01:55 [ota] INFO  Staged: 6d892fc448d2  "feat: Anthropic Audit, neo-labs, Termux serve endpoints, BT presence improvements"
12:01:55 [ota] INFO  Stopping hub-test ...
12:01:56 [ota] INFO  Symlink swapped: current → slots/b
12:01:56 [ota] INFO  Starting hub-test from slots/b ...
12:01:56 [ota] INFO  Running health check (timeout=30s) ...
12:01:56 [ota] INFO    [health] Gate 1: waiting for systemctl is-active ...
12:01:56 [ota] INFO    [health] Gate 1 PASSED — service is active
12:01:56 [ota] INFO    [health] Gate 2: polling http://127.0.0.1:5099/api/info ...
12:01:56 [ota] INFO    [health] Gate 2: connection error (<urlopen error [Errno 111] Connection refused>), retrying
12:01:58 [ota] INFO    [health] Gate 2 PASSED — HTTP 200
12:01:58 [ota] INFO    [health] Gate 3: watching NRestarts for 10s (baseline=0) ...
12:02:08 [ota] INFO    [health] Gate 3 PASSED — NRestarts stable, no crash-loop
12:02:08 [ota] INFO    [health] All gates passed — deploy is HEALTHY
12:02:08 [ota] INFO  === Deploy SUCCESS in 15.5s ===
```

**Gate 2 notes a connection refused on the first poll** — Flask takes ~1s to bind after systemd
reports `active`. The engine retries every 2s until the endpoint responds or the 30s timeout
expires.

---

### Deliberate-Break / Rollback Demo — 34.6s total

Deployed a commit that returns HTTP 500 from the health endpoint. Gate 2 failed after 14 retries
across the 30s window. Rollback was automatic — no manual intervention.

```
18:52:50 [ota] INFO  === OTA Deploy: ota-break-test ===
18:52:50 [ota] INFO  Current slot: b (6d892fc448d2)
18:52:50 [ota] INFO  Staging into: a
18:52:52 [ota] INFO  Resolved ota-break-test → 5f8ca680b184
18:52:52 [ota] INFO  Staged: 5f8ca680b184  "test: deliberate /api/info 500 to trigger OTA Gate 2 rollback demo"
18:52:52 [ota] INFO  Stopping hub-test ...
18:52:53 [ota] INFO  Symlink swapped: current → slots/a
18:52:53 [ota] INFO  Starting hub-test from slots/a ...
18:52:53 [ota] INFO  Running health check (timeout=30s) ...
18:52:53 [ota] INFO    [health] Gate 1: waiting for systemctl is-active ...
18:52:53 [ota] INFO    [health] Gate 1 PASSED — service is active
18:52:53 [ota] INFO    [health] Gate 2: polling http://127.0.0.1:5099/api/info ...
18:52:53 [ota] INFO    [health] Gate 2: connection error (<urlopen error [Errno 111] Connection refused>), retrying
18:52:56 [ota] INFO    [health] Gate 2: HTTP 500 error (retrying)
18:52:58 [ota] INFO    [health] Gate 2: HTTP 500 error (retrying)
18:53:00 [ota] INFO    [health] Gate 2: HTTP 500 error (retrying)
18:53:02 [ota] INFO    [health] Gate 2: HTTP 500 error (retrying)
18:53:04 [ota] INFO    [health] Gate 2: HTTP 500 error (retrying)
18:53:06 [ota] INFO    [health] Gate 2: HTTP 500 error (retrying)
18:53:08 [ota] INFO    [health] Gate 2: HTTP 500 error (retrying)
18:53:10 [ota] INFO    [health] Gate 2: HTTP 500 error (retrying)
18:53:12 [ota] INFO    [health] Gate 2: HTTP 500 error (retrying)
18:53:14 [ota] INFO    [health] Gate 2: HTTP 500 error (retrying)
18:53:16 [ota] INFO    [health] Gate 2: HTTP 500 error (retrying)
18:53:18 [ota] INFO    [health] Gate 2: HTTP 500 error (retrying)
18:53:20 [ota] INFO    [health] Gate 2: HTTP 500 error (retrying)
18:53:22 [ota] INFO    [health] Gate 2: HTTP 500 error (retrying)
18:53:24 [ota] INFO    [health] Gate 2 FAILED — health endpoint did not return 200 within timeout
18:53:24 [ota] WARNING  ROLLBACK triggered: gate2_http_not_200
18:53:24 [ota] INFO  Stopping hub-test ...
18:53:24 [ota] INFO  Symlink swapped: current → slots/b
18:53:24 [ota] INFO  Starting hub-test ...
18:53:24 [ota] WARNING  🔴 OTA Deploy ROLLED BACK
                         Commit: 5f8ca680b184 — test: deliberate /api/info 500 to trigger OTA Gate 2 rollback demo
                         Ref: ota-break-test
                         Reason: gate2_http_not_200
                         Reverted to: 6d892fc448d2
                         Rollback status: ✅ old version is back up
                         Duration: 34.6s
```

- **Gate 1 passed** — Flask started even though the endpoint was broken (process was alive)
- **Gate 2 failed** — 14 retries × 2s each = 28s of polling, plus startup overhead = 30s timeout
- **Rollback** — symlink flipped back to slot B, old service restarted; total time from broken
  deploy start to restored service: **34.6s**

`ota.db` entry written automatically:

```
2026-06-20T13:23:24+00:00 | ota-break-test | 5f8ca680b184 | rolled_back | gate2_http_not_200 | 34.6s
```

---

### Production Verification

After wiring the real service (`hub.service`, port 5001) to run from `current`:

```bash
$ curl -s -H "X-Neo-Key: ..." http://127.0.0.1:5001/api/info | python3 -m json.tool
{
    "hostname": "Neo",
    "version": "6d892fc",
    "services": {
        "hub": "active",
        "tgvoice": "active",
        "wiz_lamp": "running"
    },
    "audio": {
        "jbl_connected": true,
        ...
    },
    ...
}

$ curl -s -H "X-Neo-Key: ..." http://127.0.0.1:5001/scenes | python3 -c \
  "import sys,json; d=json.load(sys.stdin); print(d['count'], 'scenes:', d['scenes'][:5])"
18 scenes: ['movie', 'netflix', 'youtube', 'youtube-music', 'focus']
```

- `version` field matched the deployed commit hash (`6d892fc`)
- 18 scenes loaded correctly from `scenes.json` in the active slot
- JBL Bluetooth speaker connection confirmed healthy
- All dependent services (`tgvoice`, `wiz-lamp`) reported active
