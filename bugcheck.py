#!/usr/bin/env python3
"""Twice-daily bug-finding and bug-fixing audit for Huddle.

Runs at 02:00 and 14:00 IST from a systemd timer. It:
  1. makes sure the service is up (restarts it if not),
  2. runs the three test suites (unit, UI, end-to-end),
  3. repairs the failure classes we know how to fix automatically:
       - meetings stuck mid-processing,
       - errored meetings (requeue, max 3/day per file),
       - summaries shorter than the target (rewrite brief, max 2/day),
       - dict-shaped JSON left in text fields,
       - missing nightly database snapshot,
  4. writes a dated report to logs/bugcheck-*.md and keeps the last 30.

It never edits source code; it repairs data and runtime state only.
"""
import datetime
import fcntl
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(ROOT, "data.sqlite")
LOG_DIR = os.path.join(ROOT, "logs")
STATE = os.path.join(LOG_DIR, "bugcheck-state.json")
LOCK = os.path.join(LOG_DIR, "bugcheck.lock")
VENVPY = os.path.join(ROOT, ".venv", "bin", "python3")
sys.path.insert(0, ROOT)
import summarize  # noqa: E402
BASE = "http://127.0.0.1:8010"
INBOX = os.path.expanduser("~/pCloudDrive/Huddle/Inbox")
OUT = os.path.expanduser("~/pCloudDrive/Huddle")
STUCK_MIN = 75
SHORT_SUMMARY = 2400
MAX_RETRIES = 3
MAX_BRIEFS = 2


def now():
    return datetime.datetime.now()


def db():
    c = sqlite3.connect(DB, timeout=30)
    c.row_factory = sqlite3.Row
    return c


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


def load_state():
    try:
        with open(STATE) as f:
            st = json.load(f)
    except Exception:
        st = {}
    if st.get("day") != now().date().isoformat():
        st = {"day": now().date().isoformat(), "retries": {}, "briefs": {}, "runs": 0}
    return st


def save_state(st):
    os.makedirs(LOG_DIR, exist_ok=True)
    with open(STATE, "w") as f:
        json.dump(st, f, indent=1)


_COOKIE = ""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _login():
    global _COOKIE
    data = urllib.parse.urlencode(
        {"email": "dwivedi.prateek@gmail.com", "password": "default"}).encode()
    req = urllib.request.Request(BASE + "/login", data=data,
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.build_opener(_NoRedirect).open(req, timeout=20) as r:
            setc = r.headers.get("Set-Cookie") or ""
    except urllib.error.HTTPError as e:
        setc = e.headers.get("Set-Cookie") or ""
    if "huddle=" not in setc:
        raise RuntimeError("could not sign in to Huddle")
    _COOKIE = setc.split(";", 1)[0]


def http(path, method="GET", timeout=20):
    headers = {}
    if path != "/healthz":
        if not _COOKIE:
            _login()
        headers["Cookie"] = _COOKIE
    req = urllib.request.Request(BASE + path, data=b"" if method == "POST" else None,
                                 method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, r.read().decode("utf-8", "replace")


def health():
    try:
        return http("/healthz", timeout=6)[0] == 200
    except Exception:
        return False


def service_active():
    try:
        out = subprocess.run(["systemctl", "--user", "is-active", "huddle.service"],
                             capture_output=True, text=True, timeout=20)
        return out.stdout.strip() == "active"
    except Exception:
        return False


def restart_service():
    subprocess.run(["systemctl", "--user", "restart", "huddle.service"],
                   capture_output=True, timeout=60)
    for _ in range(20):
        time.sleep(1)
        if health():
            return True
    return False


def section(report, title):
    report.append(f"\n## {title}\n")


def run_suite(script, timeout):
    try:
        p = subprocess.run([VENVPY, script], cwd=ROOT, capture_output=True, text=True, timeout=timeout)
        out = p.stdout + p.stderr
        m = re.search(r"=== (\d+) passed, (\d+) failed", out)
        if m:
            return int(m.group(1)), int(m.group(2)), out
        return 0, 1, out
    except subprocess.TimeoutExpired:
        return 0, 1, f"{script} timed out after {timeout}s"


def main():
    os.makedirs(LOG_DIR, exist_ok=True)
    lockf = open(LOCK, "w")
    try:
        fcntl.flock(lockf, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("another bugcheck is already running")
        return 0

    st = load_state()
    st["runs"] = st.get("runs", 0) + 1
    stamp = now().strftime("%Y-%m-%d %H:%M")
    report = [f"# Huddle bugcheck — {stamp}\n", f"Run #{st['runs']} today.\n"]
    actions = []

    # ---------- 1. runtime ----------
    section(report, "Runtime")
    if not service_active():
        ok = restart_service()
        actions.append(f"service was not active → {'restarted' if ok else 'restart FAILED'}")
    report.append(f"- service: {'active' if service_active() else 'inactive'}")
    report.append(f"- health endpoint: {'ok' if health() else 'failing'}")

    working = rows("select id, source_name from meetings where status='working'")
    stuck = []
    for m in working:
        ev = one("select max(created) c from events where meeting_id=?", (m["id"],))
        ts = (ev or {}).get("c")
        if not ts:
            continue
        age = (now() - datetime.datetime.strptime(ts, "%Y-%m-%d %H:%M:%S")).total_seconds() / 60
        if age > STUCK_MIN:
            stuck.append((m["id"], m["source_name"], round(age)))
    if stuck:
        for mid, name, age in stuck:
            actions.append(f"meeting {mid} ({name}) stuck {age} min → service restart")
        restart_service()
    report.append(f"- processing now: {len(working)} job(s)"
                  + (f", stuck: {len(stuck)}" if stuck else ""))

    # ---------- 2. tests ----------
    section(report, "Tests")
    for script, label, timeout in (("test_unit.py", "unit", 180),
                                   ("test_ui.py", "UI", 600),
                                   ("test_e2e.py", "end-to-end", 900)):
        passed, failed, out = run_suite(script, timeout)
        report.append(f"- {label}: **{passed} passed, {failed} failed**")
        if failed:
            first = [l for l in out.splitlines() if l.startswith("FAIL")][:4]
            report.append("```\n" + "\n".join(first) + "\n```")

    # ---------- 3. data repairs ----------
    section(report, "Repairs")
    if working:
        report.append("- skipped data repairs while a meeting is processing")
    else:
        # errored meetings → requeue
        for m in rows("select id, source_name, error from meetings where status='error'"):
            name = m["source_name"]
            used = st["retries"].get(name, 0)
            if used >= MAX_RETRIES:
                report.append(f"- {name}: still failing after {used} attempts, left for review")
                continue
            try:
                http(f"/meeting/{m['id']}/rerun", method="POST", timeout=30)
                st["retries"][name] = used + 1
                actions.append(f"{name}: requeued (attempt {used + 1})")
            except Exception as exc:
                report.append(f"- {name}: requeue failed ({exc})")

        # thin summaries → rewrite brief (cheap, no re-transcription)
        for m in rows("select id, source_name, summary, transcript_text from meetings"
                      " where status='done' order by id"):
            if not (m["transcript_text"] or "").strip():
                continue
            if len(m["summary"] or "") >= SHORT_SUMMARY:
                continue
            used = st["briefs"].get(str(m["id"]), 0)
            if used >= MAX_BRIEFS:
                continue
            try:
                http(f"/meeting/{m['id']}/rebrief", method="POST", timeout=30)
                st["briefs"][str(m["id"])] = used + 1
                actions.append(f"meeting {m['id']}: short summary → brief rewrite")
                time.sleep(2)
            except Exception as exc:
                report.append(f"- meeting {m['id']}: brief rewrite failed ({exc})")

        # dict-shaped JSON left in text fields
        import ast

        def clean(v):
            text = str(v).strip()
            if text.startswith("{") and '"point"' in text or text.startswith("{") and "'point'" in text:
                try:
                    d = ast.literal_eval(text)
                    if isinstance(d, dict):
                        return str(d.get("point") or d.get("insight") or d.get("text") or "").strip()
                except Exception:
                    pass
            return text

        fixed = 0
        for m in rows("select id, insights, detailed_notes, quotes, decisions, open_questions from meetings"):
            upd = {}
            for f in ("insights", "detailed_notes", "quotes", "decisions", "open_questions"):
                raw = json.loads(m[f]) if m[f] else []
                if isinstance(raw, str):
                    raw = [raw]
                cleaned = [clean(x) for x in raw if str(x).strip()]
                if cleaned != raw:
                    upd[f] = json.dumps(cleaned, ensure_ascii=False)
            if upd:
                run("update meetings set " + ", ".join(f"{k}=?" for k in upd) + " where id=?",
                    (*upd.values(), m["id"]))
                fixed += 1
        if fixed:
            actions.append(f"cleaned malformed list fields in {fixed} meeting(s)")

        # nightly DB snapshot (kept once per day)
        backups = os.path.join(OUT, "Backups")
        os.makedirs(backups, exist_ok=True)
        dest = os.path.join(backups, f"huddle-db-{now().date().isoformat()}.sqlite.gz")
        if not os.path.exists(dest):
            import gzip
            with open(DB, "rb") as fin, gzip.open(dest, "wb") as fout:
                fout.write(fin.read())
            actions.append("database snapshot written to pCloud/Backups")

    # ---------- 4. environment ----------
    section(report, "Environment")
    free_gb = shutil.disk_usage("/").free / (1024 ** 3)
    report.append(f"- disk free: {free_gb:.1f} GB")
    if free_gb < 5:
        actions.append(f"LOW DISK: {free_gb:.1f} GB free")
    if os.path.isdir(INBOX):
        waiting = [n for n in os.listdir(INBOX) if not n.startswith(".")]
        report.append(f"- inbox: {len(waiting)} file(s) waiting")
    if summarize.llm_ready():
        report.append(f"- llm: {summarize.active_model()} ok")
    else:
        report.append("- llm: **OpenCode service not reachable**")
        actions.append("OpenCode is down: summaries and Ask will fail until it is running")

    # ---------- summary ----------
    section(report, "Actions taken")
    report.append("\n".join(f"- {a}" for a in actions) if actions else "- none needed")

    text = "\n".join(report) + "\n"
    out_path = os.path.join(LOG_DIR, f"bugcheck-{now().strftime('%Y%m%d-%H%M')}.md")
    with open(out_path, "w") as f:
        f.write(text)
    with open(os.path.join(LOG_DIR, "bugcheck-latest.md"), "w") as f:
        f.write(text)

    # keep the last 30 reports
    reports = sorted(f for f in os.listdir(LOG_DIR) if f.startswith("bugcheck-2"))
    for old in reports[:-30]:
        try:
            os.remove(os.path.join(LOG_DIR, old))
        except OSError:
            pass

    save_state(st)
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
