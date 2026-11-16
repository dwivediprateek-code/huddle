"""End-to-end feature test for Huddle. Read-only except where it restores state."""
import json
import os
import re
import sqlite3
import sys
import urllib.request
import urllib.parse

BASE = "http://localhost:8010"
ROOT = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data.sqlite")
PASS, FAIL = [], []

db = sqlite3.connect(DB)


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("PASS " if cond else "FAIL ") + name + (f"  [{detail}]" if detail and not cond else ""))


def get(path, timeout=180):
    with urllib.request.urlopen(BASE + path, timeout=timeout) as r:
        return r.status, r.read().decode("utf-8", "replace"), dict(r.headers)


def post(path, form=None, timeout=30):
    data = urllib.parse.urlencode(form or {}).encode()
    req = urllib.request.Request(BASE + path, data=data,
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, ""


# --- 1. Home ---
st, html, hdr = get("/")
check("home 200", st == 200)
check("home cache-control no-store", hdr.get("Cache-Control") == "no-store")
m1 = db.execute("select title from meetings where id=1").fetchone()[0]
check("home shows a real meeting title", m1 in html)
check("home shows several meeting cards", html.count("class='mcard'") >= 2)
check("home has mobile nav", 'class="mobilenav"' in html)
check("palette hidden by default", "#pal[hidden]" in html)
check("home tiles present", "Meetings this week" in html and "Talk time captured" in html)
has_alert = db.execute("select count(*) from action_items a join meetings m on m.id=a.meeting_id where a.done=0 and (a.due!='' and a.due < date('now'))").fetchone()[0] > 0 or db.execute("select count(*) from meetings where status='error'").fetchone()[0] > 0
check("needs-attention appears only when needed", ("Needs attention" in html) == has_alert)
check("no empty summary paragraph", "<p></p>" not in html)
check("home has speaker avatars on card", re.search(r"class='av sp\d", html) is not None)

# --- 2. Meeting page ---
st, meet, _ = get("/meeting/1")
check("meeting 200", st == 200)
check("meeting title", m1 in meet)
check("waveform bars x160", meet.count("<i style='height:") == 160)
check("speaker avatars", len(re.findall(r"class='av sp\d+", meet)) >= 4)
check("talk time panel", "Talk time" in meet)
check("transcript rows", meet.count("class='trow'") > 500)
check("clip tools", "clipbtn" in meet)
check("player element", "id='player'" in meet)
check("title rename button", 'id="titlebtn"' in meet)
check("rewrite brief action present", "Rewrite brief" in meet)

err_ids = [r[0] for r in db.execute("select id from meetings where status='error'").fetchall()]
if err_ids:
    st, err, _ = get(f"/meeting/{err_ids[0]}")
    check("error meeting page 200", st == 200)
    check("error page has retry", f"/meeting/{err_ids[0]}/retry" in err)
else:
    st, err, _ = get("/meeting/2")
    check("done meeting page 200", st == 200 and "Transcript" in err)

# --- 3. Tasks ---
st, tasks, _ = get("/tasks")
check("tasks 200", st == 200)
check("tasks shows owners", "owner-head" in tasks)
check("tasks filter chips", "Overdue" in tasks and "Everything" in tasks)
for f in ("overdue", "all", "done", "open"):
    st, _, _ = get(f"/tasks?f={f}")
    check(f"tasks filter {f} 200", st == 200)

# --- 4. Search ---
st, s1, _ = get("/search?q=Barclays&kind=transcripts")
check("search transcripts 200 + hits", st == 200 and "mcard" in s1 and "Barclays" in s1)
st, s2, _ = get("/search?q=talent&kind=actions")
check("search actions 200", st == 200)
st, s3, _ = get("/search?q=zzzznothing")
check("search empty state", "Nothing found" in s3)

# --- 5. Palette ---
st, pal, hdr = get("/palette?q=Speaker")
data = json.loads(pal)
check("palette json", hdr.get("Content-Type", "").startswith("application/json"))
check("palette finds meeting", len(data["meetings"]) >= 1)

# --- 6. Recording streaming (Range) ---
req = urllib.request.Request(BASE + "/recording/1", headers={"Range": "bytes=0-1023"})
with urllib.request.urlopen(req, timeout=15) as r:
    body = r.read()
    check("recording range 206", r.status == 206 and len(body) == 1024)
    check("content-range header", r.headers.get("Content-Range", "").startswith("bytes 0-1023/"))

# --- 7. app.js ---
st, js, hdr = get("/app.js")
check("app.js 200", st == 200 and "text/javascript" in hdr.get("Content-Type", ""))
check("app.js has player logic", "timeupdate" in js and "clipbtn" in js)

# --- 8. Action toggle round-trip ---
db = sqlite3.connect(DB)
aid, before = db.execute("select id, done from action_items where done=0 limit 1").fetchone()
st, _ = post(f"/action/{aid}/toggle")
after = db.execute("select done from action_items where id=?", (aid,)).fetchone()[0]
check("action toggles", st == 200 and after != before)
post(f"/action/{aid}/toggle")
restored = db.execute("select done from action_items where id=?", (aid,)).fetchone()[0]
check("action toggle restores", restored == before)

# --- 9. Speaker rename round-trip ---
spk = db.execute("select distinct speaker from transcript_lines where meeting_id=1 and speaker!='' and speaker not like 'Speaker ?%' limit 1").fetchone()[0]
st, _ = post("/meeting/1/rename", {"speaker": spk, "name": "TestName"})
has_new = db.execute("select count(*) from transcript_lines where meeting_id=1 and speaker='TestName'").fetchone()[0]
check("speaker rename applied", has_new > 0)
post("/meeting/1/rename", {"speaker": "TestName", "name": spk})
back = db.execute("select count(*) from transcript_lines where meeting_id=1 and speaker=?", (spk,)).fetchone()[0]
check("speaker rename restores", back > 0)

# --- 10. Title rename round-trip ---
st, _ = post("/meeting/1/title", {"title": "Temp Title"})
t = db.execute("select title from meetings where id=1").fetchone()[0]
check("title rename applied", t == "Temp Title")
post("/meeting/1/title", {"title": "Speaker Experience and Strategy"})

# --- 11. Clip creation ---
st, _ = post("/meeting/1/clip", {"start": "10", "end": "15"})
folder = db.execute("select folder from meetings where id=1").fetchone()[0]
clipdir = os.path.expanduser(f"~/pCloudDrive/Huddle/Clips/{folder}")
clips = os.listdir(clipdir) if os.path.isdir(clipdir) else []
check("clip created", any(c.endswith(".mp3") for c in clips))
if clips:
    st, _, hdr = get(f"/clip/{folder}/{clips[-1]}")
    check("clip served", st == 200 and hdr.get("Content-Type") == "audio/mpeg")
    os.remove(os.path.join(clipdir, clips[-1]))

# --- 12. Settings round-trip ---
st, _ = post("/settings/topics", {"topics": "pricing, hiring"})
st2, home2, _ = get("/")
check("topics setting applied", "Topics this week" in home2 and "pricing" in home2)
post("/settings/topics", {"topics": ""})
post("/settings/vocab", {"vocab": "Huddle"})
post("/settings/vocab", {"vocab": ""})

# --- 13. Digest ---
st, _ = post("/digest")
dig = [f for f in os.listdir(os.path.expanduser("~/pCloudDrive/Huddle")) if f.startswith("digest-")]
check("digest written", len(dig) > 0)

# --- 14. Ask (slow, one call) ---
try:
    st, ask, _ = get("/ask?q=What%20did%20we%20discuss%20about%20Barclays", timeout=420)
    answer_txt = re.search(r"bubble a'>(.*?)<div class='cites'>", ask, re.S)
    body = answer_txt.group(1) if answer_txt else ""
    ok = "returned an empty answer" not in body and len(re.sub(r"<[^>]+>", "", body).strip()) > 20
    check("ask produces an answer", ok, body[:120])
except Exception as exc:  # noqa: BLE001
    check("ask produces an answer", False, str(exc)[:120])

# --- 15. healthz ---
st, health, _ = get("/healthz")
check("healthz", st == 200)

# --- 16. HTML well-formedness regression (mixed quotes in attributes) ---
for name, page in (("home", html), ("meeting", meet), ("tasks", tasks),
                   ("search", s1), ("settings", get("/settings")[1])):
    bad = re.search(r"class='[^'<>]*\"", page) or re.search(r'class="[^"<>]*\'', page)
    check(f"no mixed-quote attrs on {name}", bad is None, bad.group(0) if bad else "")

# --- 17. Voices panel ---
st, settings, _ = get("/settings")
check("settings has voices panel", "Voice recognition" in settings)
check("settings lists a voice profile", "sample" in settings)

print(f"\n=== {len(PASS)} passed, {len(FAIL)} failed ===")
if FAIL:
    print("FAILED:", FAIL)
    sys.exit(1)
