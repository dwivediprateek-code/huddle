#!/usr/bin/env python3
"""Night babysitter for Huddle.

Runs every 30 minutes until 08:00, checks that processing is healthy, and takes
corrective action:
  - server down            -> start it
  - job stuck in 'working' -> restart the server (which requeues the file)
  - interrupted job        -> move its file back to the Inbox, retry (max 3x)
  - done but empty summary -> re-summarize (max 2x)
  - queue accidentally paused while idle -> resume
  - low disk               -> log a warning (never deletes user data)

State and a full log are kept in logs/.
"""
import datetime
import json
import os
import shutil
import sqlite3
import subprocess
import time
import urllib.request

ROOT = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(ROOT, "data.sqlite")
LOG_DIR = os.path.join(ROOT, "logs")
LOG = os.path.join(LOG_DIR, f"routine-{datetime.date.today():%Y%m%d}.log")
STATE_FILE = os.path.join(LOG_DIR, "routine-state.json")
VENVPY = os.path.join(ROOT, ".venv", "bin", "python3")
SERVER = os.path.join(ROOT, "server.py")
BASE = "http://127.0.0.1:8010"
STOP_HOUR = 8
CYCLE_MIN = 30
STUCK_MIN = 45          # no events while 'working' for this long => restart
INBOX_IDLE_MIN = 12     # inbox file waiting with nothing running => poke server
SUMMARY_MIN_CHARS = 300 # elaborate summaries are much longer than this
MAX_FILE_ATTEMPTS = 3
MAX_SUMMARY_ATTEMPTS = 2


def log(msg):
    line = f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S}  {msg}"
    print(line, flush=True)
    os.makedirs(LOG_DIR, exist_ok=True)
    with open(LOG, "a") as f:
        f.write(line + "\n")


def db():
    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def rows(sql, args=()):
    with db() as c:
        return [dict(r) for r in c.execute(sql, args).fetchall()]


def one(sql, args=()):
    r = rows(sql, args)
    return r[0] if r else None


def run(sql, args=()):
    with db() as c:
        c.execute(sql, args)
        c.commit()


def state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except Exception:
        return {"file_attempts": {}, "summary_attempts": {}, "last_restart": ""}


def save_state(s):
    os.makedirs(LOG_DIR, exist_ok=True)
    with open(STATE_FILE, "w") as f:
        json.dump(s, f, indent=1)


def http(path, timeout=10, method="GET"):
    req = urllib.request.Request(BASE + path, data=b"" if method == "POST" else None,
                                 method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, r.read().decode("utf-8", "replace")


def server_up():
    try:
        return http("/healthz", timeout=5)[0] == 200
    except Exception:
        return False


def start_server():
    subprocess.run(["fuser", "-k", "8010/tcp"], capture_output=True)
    time.sleep(2)
    out = open(os.path.join(LOG_DIR, "server.out"), "a")
    subprocess.Popen([VENVPY, SERVER], cwd=ROOT, stdout=out, stderr=out,
                     start_new_session=True)
    for _ in range(20):
        time.sleep(1)
        if server_up():
            return True
    return False


def last_event_age(meeting_id):
    r = one("select max(created) c from events where meeting_id=?", (meeting_id,))
    ts = r["c"] if r else None
    if not ts:
        m = one("select created from meetings where id=?", (meeting_id,))
        ts = m["created"] if m else None
    if not ts:
        return 0
    t = datetime.datetime.strptime(ts, "%Y-%m-%d %H:%M:%S")
    return (datetime.datetime.now() - t).total_seconds() / 60


def find_source(name):
    for d in ("media/work/staging",):
        p = os.path.join(ROOT, d, name)
        if os.path.isfile(p):
            return p
    inbox = os.path.expanduser("~/pCloudDrive/Huddle/Inbox")
    for d in (os.path.expanduser("~/pCloudDrive/Huddle/Errors"),
              os.path.expanduser("~/pCloudDrive/Huddle/Archive")):
        p = os.path.join(d, name)
        if os.path.isfile(p):
            return p
    return None


def requeue(meeting, st, why):
    name = meeting["source_name"]
    attempts = st["file_attempts"].get(name, 0)
    if attempts >= MAX_FILE_ATTEMPTS:
        log(f"GIVE UP  {name}: failed {attempts} times, leaving for morning")
        return False
    src = find_source(name)
    inbox = os.path.expanduser("~/pCloudDrive/Huddle/Inbox")
    if not src:
        log(f"NO FILE  {name}: nothing in staging/Errors/Archive; cannot requeue")
        return False
    if os.path.dirname(src) != inbox:
        shutil.copy(src, os.path.join(inbox, name))
    # Remove only this failed row so the watcher creates a clean one.
    run("delete from meetings where id=?", (meeting["id"],))
    st["file_attempts"][name] = attempts + 1
    log(f"RETRY    {name} (attempt {attempts + 1}) — {why}")
    return True


def ensure_summary(meeting, st):
    sid = meeting["id"]
    attempts = st["summary_attempts"].get(str(sid), 0)
    if attempts >= MAX_SUMMARY_ATTEMPTS:
        return False
    try:
        http(f"/meeting/{sid}/resummarize", method="POST")
        st["summary_attempts"][str(sid)] = attempts + 1
        log(f"RESUMM   meeting {sid} ({meeting['source_name']}): "
            f"{'empty' if not meeting['summary'] else 'short'} summary")
        return True
    except Exception as exc:
        log(f"RESUMM FAILED meeting {sid}: {exc}")
        return False


def server_log_age():
    """Minutes since the server last wrote anything (chunk progress lands here)."""
    best = None
    for p in ("/tmp/opencode/huddle-server.log", os.path.join(LOG_DIR, "server.out")):
        try:
            age = (time.time() - os.path.getmtime(p)) / 60
            best = age if best is None else min(best, age)
        except OSError:
            continue
    return best


def progress_age(meeting_id):
    """The freshest evidence of progress: DB event or server log write."""
    ages = [last_event_age(meeting_id)]
    la = server_log_age()
    if la is not None:
        ages.append(la)
    return min(ages)


def cycle(st):
    inbox = os.path.expanduser("~/pCloudDrive/Huddle/Inbox")
    paused = (one("select value from settings where key='queue_paused'") or {"value": ""})["value"] == "1"

    if not server_up():
        log("SERVER DOWN — starting it")
        if start_server():
            log("server restarted")
        else:
            log("server would not start; will retry next cycle")
        return

    working = rows("select * from meetings where status='working'")
    if working:
        for m in working:
            age = progress_age(m["id"])
            if age > STUCK_MIN:
                log(f"STUCK    meeting {m['id']} ({m['source_name']}) — no progress for {age:.0f} min; restarting")
                if start_server():
                    st["last_restart"] = datetime.datetime.now().isoformat()
                    log("server restarted after stuck job")
                return
        log(f"OK       {len(working)} job(s) running, newest progress "
            f"{max(progress_age(m['id']) for m in working):.0f} min ago")
        return

    # Nothing running: clean up failures and thin summaries.
    changed = False
    for m in rows("select * from meetings where status='error' order by id"):
        changed |= requeue(m, st, m["error"] or "interrupted")

    for m in rows("select * from meetings where status='done' and transcript_text!='' order by id"):
        if len(m["summary"] or "") < SUMMARY_MIN_CHARS or not m["title"]:
            if ensure_summary(m, st):
                changed = True

    if paused:
        # Resummarizes we started hold the queue; if nothing is running now, resume.
        log("QUEUE    paused while idle — resuming")
        run("update settings set value='' where key='queue_paused'")

    if changed:
        return

    inbox_files = [n for n in os.listdir(inbox) if n.lower().endswith(
        (".mp3", ".m4a", ".wav", ".mp4", ".mov", ".mkv", ".webm", ".ogg", ".opus",
         ".aac", ".flac", ".wma", ".amr", ".3gp", ".aiff"))] if os.path.isdir(inbox) else []
    if inbox_files:
        # Files waiting with nothing running: give the watcher a nudge.
        oldest = min(os.path.getmtime(os.path.join(inbox, n)) for n in inbox_files)
        wait_min = (time.time() - oldest) / 60
        if wait_min > INBOX_IDLE_MIN:
            log(f"WATCH    {len(inbox_files)} file(s) waiting {wait_min:.0f} min with nothing running; restarting server")
            start_server()
        else:
            log(f"QUEUE    {len(inbox_files)} file(s) waiting, watcher active")
        return

    log("IDLE     nothing to process, no failures, all summaries complete")

    free_gb = shutil.disk_usage("/").free / (1024 ** 3)
    if free_gb < 2:
        log(f"DISK     warning: only {free_gb:.1f} GB free")


def main():
    os.makedirs(LOG_DIR, exist_ok=True)
    st = state()
    log(f"routine started; will stop at {STOP_HOUR:02d}:00")
    while True:
        now = datetime.datetime.now()
        if now.hour >= STOP_HOUR:
            log("routine finished for the night")
            save_state(st)
            return
        try:
            cycle(st)
        except Exception as exc:  # noqa: BLE001
            log(f"ERROR in routine: {type(exc).__name__}: {exc}")
        save_state(st)
        # Sleep to the next 30-minute boundary, but never past 08:00.
        now = datetime.datetime.now()
        minute = (now.minute // CYCLE_MIN + 1) * CYCLE_MIN
        nxt = now.replace(minute=0, second=0, microsecond=0) + datetime.timedelta(minutes=minute)
        if nxt.hour >= STOP_HOUR and nxt.date() == now.date():
            nxt = now.replace(hour=STOP_HOUR, minute=0, second=0, microsecond=0)
        wait = max(30, (nxt - now).total_seconds())
        log(f"sleeping {wait / 60:.0f} min until {nxt:%H:%M}")
        time.sleep(wait)


if __name__ == "__main__":
    main()
