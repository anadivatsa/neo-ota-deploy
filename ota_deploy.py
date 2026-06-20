#!/usr/bin/env python3
"""
neo-ota-deploy: ota_deploy.py
Atomic slot-based OTA deploy engine with health-check-gated automatic rollback.

Health check contract — all three gates must pass within HEALTH_TIMEOUT seconds:
  Gate 1: systemctl is-active <SERVICE> == "active"
  Gate 2: GET http://127.0.0.1:<PORT><HEALTH_PATH> returns HTTP 200
  Gate 3: service NRestarts count is stable for STABLE_WINDOW seconds after Gate 1 passes

If any gate fails or times out, rollback is triggered automatically:
  - symlink flipped back to previous slot
  - service restarted from previous slot
  - Telegram notification sent
  - outcome logged to ota.db

Usage:
  python3 ota_deploy.py <git-ref>    Deploy a specific commit/branch/tag
  python3 ota_deploy.py --recover    Boot-time crash recovery (run by ota-recover.service)
"""

import argparse
import json
import logging
import os
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [ota] %(levelname)s  %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("ota")

# ---------------------------------------------------------------------------
# Config — loaded from ota.env adjacent to this script
# ---------------------------------------------------------------------------
_HERE = Path(__file__).parent


def _load_env(path: Path) -> None:
    if not path.exists():
        return
    with open(path) as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, _, v = line.partition("=")
                os.environ.setdefault(k.strip(), v.strip())


_load_env(_HERE / "ota.env")
# Also load notifier.env for Telegram creds (same pattern as audit.py)
_load_env(Path.home() / "smarthome" / "notifier.env")

SLOTS_DIR      = Path(os.getenv("OTA_SLOTS_DIR",      str(_HERE / "slots")))
CURRENT_LINK   = Path(os.getenv("OTA_CURRENT_LINK",   str(_HERE / "current")))
STATE_FILE     = _HERE / "state.json"
DB_PATH        = _HERE / "ota.db"

SERVICE        = os.getenv("OTA_SERVICE",      "hub-test")
PORT           = int(os.getenv("OTA_PORT",     "5099"))
HEALTH_PATH    = os.getenv("OTA_HEALTH_PATH",  "/api/info")
HEALTH_TIMEOUT = int(os.getenv("OTA_HEALTH_TIMEOUT", "30"))
STABLE_WINDOW  = int(os.getenv("OTA_STABLE_WINDOW",  "10"))
GIT_REMOTE     = os.getenv("OTA_GIT_REMOTE",   "origin")
HEALTH_KEY     = os.getenv("OTA_HEALTH_KEY",   "")

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID   = os.getenv("TELEGRAM_CHAT_ID",   "")

SLOT_NAMES    = ["a", "b"]
SMARTHOME_DIR = Path(os.getenv("OTA_SMARTHOME_DIR", str(Path.home() / "smarthome")))

# Files that must persist across slot swaps — symlinked into each slot after checkout.
# All are gitignored in smarthome, so git clean -fd will not remove the symlinks.
RUNTIME_LINKS = [
    "hub.env",
    "voice.env",
    "spotify.env",
    "notifier.env",
    "spotify_tokens.json",
    "tags.json",
    "presence.json",
    "data",
]


# ---------------------------------------------------------------------------
# Telegram
# ---------------------------------------------------------------------------

def send_telegram(text: str) -> bool:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        log.warning("Telegram not configured — skipping notification")
        return False
    try:
        data = json.dumps({
            "chat_id": TELEGRAM_CHAT_ID,
            "text": text,
            "parse_mode": "HTML",
        }).encode()
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
            data=data,
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status == 200
    except Exception as exc:
        log.warning("Telegram send failed: %s", exc)
        return False


# ---------------------------------------------------------------------------
# SQLite deploy log
# ---------------------------------------------------------------------------

def _db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS deploys (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            ts           TEXT    NOT NULL,
            git_ref      TEXT    NOT NULL,
            commit_hash  TEXT    NOT NULL,
            commit_msg   TEXT,
            slot         TEXT    NOT NULL,
            gate_failed  TEXT,
            health_log   TEXT,
            outcome      TEXT    NOT NULL,
            duration_s   REAL
        )
    """)
    conn.commit()
    return conn


def log_deploy(
    git_ref: str,
    commit_hash: str,
    commit_msg: str,
    slot: str,
    gate_failed: str | None,
    health_log: str,
    outcome: str,
    duration_s: float,
) -> None:
    conn = _db()
    conn.execute(
        """INSERT INTO deploys
           (ts, git_ref, commit_hash, commit_msg, slot, gate_failed, health_log, outcome, duration_s)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            datetime.now(timezone.utc).isoformat(),
            git_ref, commit_hash, commit_msg, slot,
            gate_failed, health_log, outcome, duration_s,
        ),
    )
    conn.commit()
    conn.close()


def last_deploy() -> dict | None:
    try:
        conn = _db()
        row = conn.execute(
            "SELECT * FROM deploys ORDER BY id DESC LIMIT 1"
        ).fetchone()
        conn.close()
        if not row:
            return None
        cols = ["id","ts","git_ref","commit_hash","commit_msg","slot",
                "gate_failed","health_log","outcome","duration_s"]
        return dict(zip(cols, row))
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Crash-recovery state
# ---------------------------------------------------------------------------

def write_state(phase: str, new_slot: str, prev_slot: str,
                new_hash: str, prev_hash: str, git_ref: str) -> None:
    STATE_FILE.write_text(json.dumps({
        "phase":     phase,
        "new_slot":  new_slot,
        "prev_slot": prev_slot,
        "new_hash":  new_hash,
        "prev_hash": prev_hash,
        "git_ref":   git_ref,
        "ts":        datetime.now(timezone.utc).isoformat(),
    }, indent=2))


def clear_state() -> None:
    STATE_FILE.write_text(json.dumps({"phase": "idle"}))


def read_state() -> dict:
    if not STATE_FILE.exists():
        return {"phase": "idle"}
    try:
        return json.loads(STATE_FILE.read_text())
    except Exception:
        return {"phase": "idle"}


# ---------------------------------------------------------------------------
# Runtime file linking
# ---------------------------------------------------------------------------

def _link_runtime_files(slot: Path) -> None:
    """
    Symlink runtime-mutable and secret files from the canonical smarthome dir into the slot.
    Called after every git checkout so state survives slot swaps.
    Safe to call repeatedly — skips links that are already correct.
    """
    for name in RUNTIME_LINKS:
        src = SMARTHOME_DIR / name
        dst = slot / name
        if not src.exists():
            log.warning("Runtime link: source missing, skipping: %s", src)
            continue
        if dst.is_symlink():
            if Path(os.readlink(dst)).resolve() == src.resolve():
                continue  # already correct
            dst.unlink()
        elif dst.exists():
            log.warning("Runtime link: %s/%s is a real file — not replacing; remove manually if needed", slot.name, name)
            continue
        os.symlink(src, dst)
        log.info("Linked: slots/%s/%s → %s", slot.name, name, src)


# ---------------------------------------------------------------------------
# Slot management
# ---------------------------------------------------------------------------

def current_slot() -> str:
    """Return 'a' or 'b' — whichever current symlink points at."""
    target = os.readlink(CURRENT_LINK)
    name = Path(target).name
    if name not in SLOT_NAMES:
        raise RuntimeError(f"current symlink points at unexpected target: {target}")
    return name


def inactive_slot() -> str:
    active = current_slot()
    return "b" if active == "a" else "a"


def slot_dir(name: str) -> Path:
    return SLOTS_DIR / name


def atomic_swap(new_slot: str) -> None:
    """
    Replace the current symlink atomically via rename(2).
    Never uses ln -sfn (unlink + symlink = two operations, not atomic).
    """
    target = slot_dir(new_slot)
    tmp    = Path(str(CURRENT_LINK) + ".tmp")
    tmp.unlink(missing_ok=True)
    os.symlink(target, tmp)
    os.rename(tmp, CURRENT_LINK)
    log.info("Symlink swapped: current → slots/%s", new_slot)


# ---------------------------------------------------------------------------
# Git operations
# ---------------------------------------------------------------------------

def _git(args: list[str], cwd: Path) -> subprocess.CompletedProcess:
    result = subprocess.run(
        ["git"] + args,
        cwd=cwd,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed:\n{result.stderr.strip()}")
    return result


def git_deploy(slot: str, git_ref: str) -> tuple[str, str]:
    """
    Fetch latest from remote, hard-reset the slot to git_ref.
    Returns (full_commit_hash, first_line_of_commit_message).
    """
    d = slot_dir(slot)
    log.info("Fetching from %s in slots/%s ...", GIT_REMOTE, slot)
    _git(["fetch", GIT_REMOTE, "--prune"], cwd=d)

    # Resolve ref to a full hash (works for branch names, tags, and SHAs)
    resolved = _git(["rev-parse", f"{GIT_REMOTE}/{git_ref}"], cwd=d)
    full_hash = resolved.stdout.strip()
    log.info("Resolved %s → %s", git_ref, full_hash[:12])

    # Hard reset to the resolved commit
    _git(["reset", "--hard", full_hash], cwd=d)
    _git(["clean", "-fd"], cwd=d)

    msg_result = _git(["log", "-1", "--format=%s", full_hash], cwd=d)
    commit_msg = msg_result.stdout.strip()
    log.info("Staged: %s  \"%s\"", full_hash[:12], commit_msg)
    return full_hash, commit_msg


def current_hash(slot: str) -> str:
    try:
        r = _git(["rev-parse", "HEAD"], cwd=slot_dir(slot))
        return r.stdout.strip()
    except Exception:
        return "unknown"


# ---------------------------------------------------------------------------
# systemd service management
# ---------------------------------------------------------------------------

def _systemctl(args: list[str], check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["sudo", "systemctl"] + args,
        capture_output=True, text=True,
        check=check,
    )


def service_active() -> bool:
    r = _systemctl(["is-active", SERVICE], check=False)
    return r.stdout.strip() == "active"


def service_restart_count() -> int:
    r = _systemctl(["show", SERVICE, "--property=NRestarts"], check=False)
    try:
        return int(r.stdout.strip().split("=")[1])
    except Exception:
        return 0


def start_service() -> None:
    log.info("Starting %s ...", SERVICE)
    _systemctl(["start", SERVICE])


def stop_service() -> None:
    log.info("Stopping %s ...", SERVICE)
    _systemctl(["stop", SERVICE], check=False)


def restart_service() -> None:
    log.info("Restarting %s ...", SERVICE)
    _systemctl(["restart", SERVICE], check=False)


# ---------------------------------------------------------------------------
# Health check (3-gate contract)
# ---------------------------------------------------------------------------

def health_check() -> tuple[bool, str, list[str]]:
    """
    Run the three-gate health check contract.

    Gate 1: systemctl is-active SERVICE == "active"  (within HEALTH_TIMEOUT)
    Gate 2: GET http://127.0.0.1:PORT/HEALTH_PATH    returns HTTP 200
    Gate 3: NRestarts stable for STABLE_WINDOW seconds after Gate 1 passes

    Returns: (passed: bool, gate_failed: str|"", health_log: list[str])
    """
    deadline = time.monotonic() + HEALTH_TIMEOUT
    notes: list[str] = []

    def note(msg: str) -> None:
        log.info("  [health] %s", msg)
        notes.append(msg)

    # Gate 1 — service active
    note("Gate 1: waiting for systemctl is-active ...")
    while time.monotonic() < deadline:
        if service_active():
            note("Gate 1 PASSED — service is active")
            break
        time.sleep(1)
    else:
        note("Gate 1 FAILED — service never reached active state")
        return False, "gate1_not_active", notes

    restarts_at_gate1 = service_restart_count()

    # Gate 2 — HTTP 200 from health endpoint
    note(f"Gate 2: polling http://127.0.0.1:{PORT}{HEALTH_PATH} ...")
    qs  = f"?key={HEALTH_KEY}" if HEALTH_KEY else ""
    url = f"http://127.0.0.1:{PORT}{HEALTH_PATH}{qs}"
    gate2_passed = False
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=3) as r:
                if r.status == 200:
                    note(f"Gate 2 PASSED — HTTP {r.status}")
                    gate2_passed = True
                    break
                else:
                    note(f"Gate 2: HTTP {r.status} (not 200, retrying)")
        except urllib.error.HTTPError as e:
            note(f"Gate 2: HTTP {e.code} error (retrying)")
        except Exception as e:
            note(f"Gate 2: connection error ({e}), retrying")
        time.sleep(2)

    if not gate2_passed:
        note("Gate 2 FAILED — health endpoint did not return 200 within timeout")
        return False, "gate2_http_not_200", notes

    # Gate 3 — no crash-loop (restart count stable for STABLE_WINDOW seconds)
    note(f"Gate 3: watching NRestarts for {STABLE_WINDOW}s (baseline={restarts_at_gate1}) ...")
    stable_deadline = time.monotonic() + STABLE_WINDOW
    while time.monotonic() < stable_deadline:
        current_restarts = service_restart_count()
        if current_restarts > restarts_at_gate1:
            note(f"Gate 3 FAILED — NRestarts increased from {restarts_at_gate1} to {current_restarts} (crash-loop detected)")
            return False, f"gate3_crash_loop(restarts:{restarts_at_gate1}→{current_restarts})", notes
        time.sleep(2)

    note("Gate 3 PASSED — NRestarts stable, no crash-loop")
    note("All gates passed — deploy is HEALTHY")
    return True, "", notes


# ---------------------------------------------------------------------------
# Rollback
# ---------------------------------------------------------------------------

def do_rollback(
    prev_slot:   str,
    reason:      str,
    new_hash:    str,
    prev_hash:   str,
    git_ref:     str,
    commit_msg:  str,
    health_log:  list[str],
    start_time:  float,
) -> None:
    log.warning("ROLLBACK triggered: %s", reason)
    stop_service()
    atomic_swap(prev_slot)
    start_service()

    # Wait briefly for rollback service to come up
    rb_deadline = time.monotonic() + 15
    while time.monotonic() < rb_deadline:
        if service_active():
            break
        time.sleep(1)
    rb_ok = service_active()

    duration = time.monotonic() - start_time
    log_deploy(
        git_ref      = git_ref,
        commit_hash  = new_hash,
        commit_msg   = commit_msg,
        slot         = inactive_slot(),
        gate_failed  = reason,
        health_log   = "\n".join(health_log),
        outcome      = "rolled_back",
        duration_s   = duration,
    )
    clear_state()

    rb_status = "✅ old version is back up" if rb_ok else "⚠️ WARNING: rollback service may not be up — check manually"
    msg = (
        f"🔴 <b>OTA Deploy ROLLED BACK</b>\n"
        f"Commit: <code>{new_hash[:12]}</code> — {commit_msg}\n"
        f"Ref: {git_ref}\n"
        f"Reason: {reason}\n"
        f"Reverted to: <code>{prev_hash[:12]}</code>\n"
        f"Rollback status: {rb_status}\n"
        f"Duration: {duration:.1f}s"
    )
    log.warning(msg.replace("<b>","").replace("</b>","").replace("<code>","").replace("</code>",""))
    send_telegram(msg)


# ---------------------------------------------------------------------------
# Main deploy orchestrator
# ---------------------------------------------------------------------------

def deploy(git_ref: str) -> bool:
    """
    Full deploy sequence. Returns True on success, False on rollback.
    """
    start_time = time.monotonic()

    # Crash-recovery guard: if a previous deploy was interrupted at health_checking, rollback first
    state = read_state()
    if state.get("phase") == "health_checking":
        log.warning("Detected interrupted deploy (phase=health_checking). Rolling back before new deploy.")
        atomic_swap(state["prev_slot"])
        start_service()
        clear_state()
        log.info("Recovery rollback complete. Proceeding with new deploy.")

    prev_slot = current_slot()
    new_slot  = inactive_slot()
    prev_hash = current_hash(prev_slot)

    log.info("=== OTA Deploy: %s ===", git_ref)
    log.info("Current slot: %s (%s)", prev_slot, prev_hash[:12])
    log.info("Staging into: %s", new_slot)

    # Phase 1: stage new code in inactive slot
    write_state("staging", new_slot, prev_slot, "", prev_hash, git_ref)
    try:
        new_hash, commit_msg = git_deploy(new_slot, git_ref)
        _link_runtime_files(slot_dir(new_slot))
    except Exception as exc:
        log.error("Git deploy failed: %s", exc)
        clear_state()
        log_deploy(git_ref, "unknown", str(exc), new_slot, "git_error", str(exc), "error", time.monotonic() - start_time)
        return False

    # Phase 2: stop → atomic swap → start
    log.info("Stopping %s ...", SERVICE)
    stop_service()

    write_state("health_checking", new_slot, prev_slot, new_hash, prev_hash, git_ref)
    atomic_swap(new_slot)

    log.info("Starting %s from slots/%s ...", SERVICE, new_slot)
    start_service()

    # Phase 3: health check
    log.info("Running health check (timeout=%ds) ...", HEALTH_TIMEOUT)
    passed, gate_failed, health_log = health_check()

    if passed:
        duration = time.monotonic() - start_time
        log_deploy(git_ref, new_hash, commit_msg, new_slot, None, "\n".join(health_log), "success", duration)
        clear_state()
        log.info("=== Deploy SUCCESS in %.1fs ===", duration)
        log.info("Running: slot %s  commit %s  \"%s\"", new_slot, new_hash[:12], commit_msg)
        send_telegram(
            f"✅ <b>OTA Deploy SUCCESS</b>\n"
            f"Commit: <code>{new_hash[:12]}</code> — {commit_msg}\n"
            f"Slot: {new_slot}  |  {duration:.1f}s"
        )
        return True
    else:
        do_rollback(prev_slot, gate_failed, new_hash, prev_hash, git_ref, commit_msg, health_log, start_time)
        return False


# ---------------------------------------------------------------------------
# Boot-time recovery
# ---------------------------------------------------------------------------

def recover() -> None:
    """
    Called by ota-recover.service on boot (Before=hub-test.service).
    If state.json shows phase=health_checking, we crashed/rebooted during
    a health check window — roll back to the previous slot before starting the service.
    """
    state = read_state()
    phase = state.get("phase", "idle")

    if phase == "idle":
        log.info("Recovery check: state=idle, nothing to do.")
        return

    if phase == "health_checking":
        prev_slot = state.get("prev_slot")
        new_hash  = state.get("new_hash", "unknown")
        prev_hash = state.get("prev_hash", "unknown")
        git_ref   = state.get("git_ref", "unknown")
        log.warning(
            "Recovery: rebooted during health check (new_slot=%s). Rolling back to %s.",
            state.get("new_slot"), prev_slot,
        )
        atomic_swap(prev_slot)
        clear_state()
        log_deploy(
            git_ref     = git_ref,
            commit_hash = new_hash,
            commit_msg  = "(reboot during health check)",
            slot        = state.get("new_slot", "?"),
            gate_failed = "reboot_during_health_check",
            health_log  = "Pi rebooted during health check window",
            outcome     = "rolled_back",
            duration_s  = 0.0,
        )
        send_telegram(
            f"⚠️ <b>OTA Recovery Rollback</b>\n"
            f"Pi rebooted during health check for <code>{new_hash[:12]}</code>\n"
            f"Reverted to: <code>{prev_hash[:12]}</code>"
        )
        return

    if phase == "staging":
        # Reboot during git fetch — symlink was never flipped, old code is fine
        log.info("Recovery: rebooted during staging phase — symlink untouched, old code intact.")
        clear_state()
        return

    log.warning("Recovery: unknown phase=%s — clearing state and leaving current slot.", phase)
    clear_state()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _print_log() -> None:
    conn = _db()
    rows = conn.execute("SELECT ts, git_ref, commit_hash, outcome, gate_failed, duration_s FROM deploys ORDER BY id DESC LIMIT 20").fetchall()
    conn.close()
    if not rows:
        print("No deploys recorded yet.")
        return
    print(f"{'Timestamp':<27} {'Ref':<20} {'Commit':<14} {'Outcome':<14} {'Gate Failed':<30} {'Duration'}")
    print("-" * 120)
    for ts, ref, h, outcome, gate, dur in rows:
        print(f"{ts:<27} {ref:<20} {h[:12]:<14} {outcome:<14} {(gate or ''):<30} {dur:.1f}s" if dur else f"{ts:<27} {ref:<20} {h[:12]:<14} {outcome:<14} {(gate or ''):<30} -")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Neo OTA deploy engine")
    grp = parser.add_mutually_exclusive_group(required=True)
    grp.add_argument("git_ref", nargs="?", help="git ref to deploy (branch, tag, or SHA)")
    grp.add_argument("--recover", action="store_true", help="boot-time crash recovery check")
    grp.add_argument("--log",     action="store_true", help="print deploy history")
    grp.add_argument("--status",  action="store_true", help="print current slot and commit")

    args = parser.parse_args()

    if args.recover:
        recover()
        sys.exit(0)

    if args.log:
        _print_log()
        sys.exit(0)

    if args.status:
        slot = current_slot()
        h    = current_hash(slot)
        svc  = "active" if service_active() else "inactive"
        print(f"Current slot : {slot}")
        print(f"Commit       : {h}")
        print(f"Service      : {svc}")
        last = last_deploy()
        if last:
            print(f"Last deploy  : {last['ts']}  {last['outcome']}")
        sys.exit(0)

    if args.git_ref:
        ok = deploy(args.git_ref)
        sys.exit(0 if ok else 1)
