#!/usr/bin/env python3
"""Rebuild every meeting: polish the transcript, then regenerate the summary.

Runs sequentially (one meeting at a time), pauses the Inbox queue while it works,
and writes progress to logs/rebuild-all.log. Safe to stop and rerun: it skips
steps that are already done.
"""
import datetime
import json
import os
import sqlite3
import sys
import time
import urllib.request

ROOT = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(ROOT, "data.sqlite")
LOG = os.path.join(ROOT, "logs", "rebuild-all.log")
BASE = "http://127.0.0.1:8010"
POLISH_TIMEOUT = 30 * 60
SUMMARY_TIMEOUT = 30 * 60


def log(msg):
    line = f"{datetime.datetime.now():%H:%M:%S}  {msg}"
    print(line, flush=True)
    with open(LOG, "a") as f:
        f.write(line + "\n")


def db():
    c = sqlite3.connect(DB, timeout=30)
    c.row_factory = sqlite3.Row
    return c


def row(sql, args=()):
    with db() as c:
        r = c.execute(sql, args).fetchone()
        return dict(r) if r else None


def set_setting(key, value):
    with db() as c:
        c.execute("insert into settings (key, value) values (?, ?)"
                  " on conflict(key) do update set value=excluded.value", (key, value))
        c.commit()


def post(path, timeout=60):
    req = urllib.request.Request(BASE + path, data=b"", method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status


def wait_for(meeting_id, predicate, timeout, what):
    start = time.time()
    while time.time() - start < timeout:
        m = row("select * from meetings where id=?", (meeting_id,))
        if predicate(m):
            return True
        time.sleep(15)
    log(f"  timeout waiting for {what} on meeting {meeting_id}")
    return False


def any_working():
    return row("select count(*) c from meetings where status='working'")["c"]


STATE = os.path.join(ROOT, "logs", "rebuild-state.json")


def main():
    os.makedirs(os.path.join(ROOT, "logs"), exist_ok=True)
    start_id = int(sys.argv[1]) if len(sys.argv) > 1 else 0
    log(f"=== rebuild-all started (start id {start_id}) ===")
    set_setting("queue_paused", "1")
    log("inbox queue paused")

    meetings = [row("select id from meetings where id=?", (r["id"],))
                for r in (db().execute("select id from meetings order by id").fetchall())
                if r["id"] >= start_id]
    total = len(meetings)
    log(f"{total} meetings to rebuild")

    for n, m in enumerate(meetings, 1):
        mid = m["id"]
        # wait for anything else to finish
        waited = 0
        while any_working() and waited < 40 * 60:
            time.sleep(15)
            waited += 15
        info = row("select id, source_name, status, polished_at, length(transcript_raw) raw,"
                   " length(summary) sl from meetings where id=?", (mid,))
        log(f"[{n}/{total}] meeting {mid} — {info['source_name']}")

        # 1) polish (skip if already polished)
        if not info["polished_at"]:
            try:
                post(f"/meeting/{mid}/polish")
                wait_for(mid, lambda x: bool(x["polished_at"]), POLISH_TIMEOUT, "polish")
                after = row("select polished_at from meetings where id=?", (mid,))
                log(f"  polish: {'done' if after['polished_at'] else 'no changes / failed'}")
            except Exception as exc:  # noqa: BLE001
                log(f"  polish request failed: {exc}")
        else:
            log("  polish: already done, skipping")

        # 2) summary
        before = row("select summary from meetings where id=?", (mid,))["summary"]
        try:
            post(f"/meeting/{mid}/resummarize")
            time.sleep(3)
            wait_for(mid, lambda x: x["status"] == "done" and x["summary"] != before,
                     SUMMARY_TIMEOUT, "resummarize")
            after = row("select status, length(summary) sl, length(detailed_notes) dn,"
                        " insights from meetings where id=?", (mid,))
            log(f"  summary: {after['sl']} chars, notes {after['dn']}, "
                f"insights {len(json.loads(after['insights']))}")
        except Exception as exc:  # noqa: BLE001
            log(f"  resummarize failed: {exc}")
        time.sleep(2)

        with open(STATE, "w") as f:
            json.dump({"last_done": mid}, f)

    set_setting("queue_paused", "")
    log("inbox queue resumed")
    log("=== rebuild-all finished ===")


if __name__ == "__main__":
    sys.exit(main())
