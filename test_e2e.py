"""End-to-end functional audit for Huddle: expected vs built vs working."""
import json
import os
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = "http://localhost:8010"
ROOT = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(ROOT, "data.sqlite")
INBOX = os.path.expanduser("~/pCloudDrive/Huddle/Inbox")
MEETINGS = os.path.expanduser("~/pCloudDrive/Huddle/Meetings")
ARCHIVE = os.path.expanduser("~/pCloudDrive/Huddle/Archive")
PASS, FAIL, WARN = [], [], []
COOKIE = ""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("PASS  " if cond else "FAIL  ") + name + (f"   [{detail}]" if detail and not cond else ""))


def warn(name, detail=""):
    WARN.append(name)
    print("WARN  " + name + (f"   [{detail}]" if detail else ""))


def get(path, timeout=180, headers=None):
    hdrs = dict(headers or {})
    if COOKIE and "Cookie" not in hdrs:
        hdrs["Cookie"] = COOKIE
    req = urllib.request.Request(BASE + path, headers=hdrs)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, r.read().decode("utf-8", "replace"), r.headers


def post(path, form=None, timeout=60):
    data = urllib.parse.urlencode(form or {}).encode()
    hdrs = {"Content-Type": "application/x-www-form-urlencoded"}
    if COOKIE:
        hdrs["Cookie"] = COOKIE
    req = urllib.request.Request(BASE + path, data=data, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, ""


def sign_in(email, password):
    data = urllib.parse.urlencode({"email": email, "password": password}).encode()
    req = urllib.request.Request(BASE + "/login", data=data,
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.build_opener(_NoRedirect).open(req, timeout=30) as r:
            setc = r.headers.get("Set-Cookie") or ""
    except urllib.error.HTTPError as e:
        setc = e.headers.get("Set-Cookie") or ""
    return setc.split(";", 1)[0] if "huddle=" in setc else ""


db = sqlite3.connect(DB)
db.row_factory = sqlite3.Row
rows = lambda q, a=(): [dict(r) for r in db.execute(q, a).fetchall()]
one = lambda q, a=(): (rows(q, a) or [None])[0]

# ---------- A. Pipeline data quality ----------
meetings = rows("select * from meetings order by id")
if meetings and "user_id" in meetings[0]:
    owner = one("select id from users where lower(email)=lower(?)", ("dwivedi.prateek@gmail.com",))
    if owner:
        meetings = [m for m in meetings if m["user_id"] == owner["id"]]
check("all meetings processed", len(meetings) >= 8, f"{len(meetings)} rows")
check("no meeting left working/queued", not [m for m in meetings if m["status"] in ("working", "queued")])

for m in meetings:
    tag = f"meeting {m['id']}"
    check(f"{tag}: done", m["status"] == "done", m["status"])
    check(f"{tag}: has title", bool(m["title"].strip()))
    check(f"{tag}: transcript text", len(m["transcript_text"]) > 500, len(m["transcript_text"]))
    check(f"{tag}: transcript lines", one("select count(*) c from transcript_lines where meeting_id=?", (m["id"],))["c"] > 50)
    check(f"{tag}: summary present", len(m["summary"]) > 400, len(m["summary"]))
    if m["id"] >= 3:
        check(f"{tag}: headline present", bool(m["headline"].strip()))
        notes = json.loads(m["detailed_notes"])
        if notes:
            check(f"{tag}: detailed notes", len(notes) >= 3, len(notes))
        else:
            warn(f"{tag}: detailed notes empty")
        check(f"{tag}: insights are strings", all(isinstance(i, str) and not i.startswith("{")
                                                  for i in json.loads(m["insights"])))
    if m["speakers"] == 0:
        warn(f"{tag}: no speakers labelled", "diarization produced no clusters")
    check(f"{tag}: markdown folder", os.path.isdir(os.path.join(MEETINGS, m["folder"])))
    files = sorted(os.listdir(os.path.join(MEETINGS, m["folder"])))
    for fn in ("summary.md", "actions.md"):
        p = os.path.join(MEETINGS, m["folder"], fn)
        check(f"{tag}: {fn}", os.path.isfile(p) and os.path.getsize(p) > 20)
    # transcript.md is the canonical name; a hand-renamed "*transcript*.md" is fine
    trans = [f for f in files if f == "transcript.md" or "transcript" in f.lower()]
    check(f"{tag}: transcript markdown",
          bool(trans) and any(os.path.getsize(os.path.join(MEETINGS, m["folder"], f)) > 20 for f in trans),
          str(files))

# orphan "Speaker ?" labels are a quality bug
orphans = one("select count(*) c from transcript_lines where speaker='Speaker ?'")["c"]
check("no orphan 'Speaker ?' lines", orphans == 0, f"{orphans} lines")

# archive + clips
check("originals archived", len(os.listdir(ARCHIVE)) >= 5, len(os.listdir(ARCHIVE)))
check("inbox empty", not [f for f in os.listdir(INBOX) if f.lower().endswith((".mp3", ".wav", ".m4a"))])

# voice profiles
profiles = rows("select name, samples from voices")
check("voice profiles exist", len(profiles) >= 4, [p["name"] for p in profiles])
check("profile for Prateek", any(p["name"] == "Prateek" and p["samples"] >= 2 for p in profiles))
check("every profile has embedding data", all(
    len(json.loads(one("select embedding from voices where name=?", (p["name"],))["embedding"])) > 100
    for p in profiles))

# ---------- B. Pages ----------
st, signed_out, _ = get("/")
library_title = one("select title from meetings where id=1")["title"]
check("signed-out home asks for a login", "Sign in" in signed_out)
check("signed-out home hides the library", library_title not in signed_out)
COOKIE = sign_in("dwivedi.prateek@gmail.com", "default")
check("owner signs in", COOKIE.startswith("huddle="))
st, home, _ = get("/")
check("home 200", st == 200)
check("home lists latest meeting", "meeting with matt" in home or "Matt" in home)
check("home shows meeting cards", home.count('class="li"') >= 2)
check("home has a one-line digest", "this week." in home and ("waiting for you" in home))

st, tasks, _ = get("/tasks")
check("tasks 200", st == 200)

for mid in [m["id"] for m in meetings]:
    st, page, _ = get(f"/meeting/{mid}")
    check(f"meeting {mid} page 200", st == 200)
    check(f"meeting {mid}: player", "id='player'" in page)
    check(f"meeting {mid}: waveform", len(re.findall(r"<i class='(?:sp\d|quiet)' style='height:", page)) >= 100)
    check(f"meeting {mid}: transcript rows", page.count("class='trow'") > 50)
    check(f"meeting {mid}: no raw JSON in insights",
          "&#x27;point&#x27;" not in page and "{'point'" not in page)

st, settings, _ = get("/settings")
check("settings 200", st == 200)
check("settings shows voice profiles", settings.count("Forget") >= 4)
check("settings shows diarization device", "Running on" in settings)

st, search, _ = get("/search?q=management&kind=transcripts")
check("search 200 with hits", st == 200 and "mcard" in search)

st, pal, hdr = get("/palette?q=a")
check("palette json", hdr.get("Content-Type", "").startswith("application/json"))
check("palette returns meetings", len(json.loads(pal)["meetings"]) > 0)

# ---------- C. Media & clips ----------
req = urllib.request.Request(BASE + "/recording/1", headers={"Range": "bytes=100-199", "Cookie": COOKIE})
with urllib.request.urlopen(req, timeout=20) as r:
    check("recording range", r.status == 206 and len(r.read()) == 100)

st, _ = post("/meeting/1/clip", {"start": "30", "end": "36"})
folder = one("select folder from meetings where id=1")["folder"]
clipdir = os.path.expanduser(f"~/pCloudDrive/Huddle/Clips/{folder}")
clips = sorted(os.listdir(clipdir)) if os.path.isdir(clipdir) else []
check("clip created", len(clips) > 0)
if clips:
    st, _, hdr = get(f"/clip/{folder}/{clips[-1]}")
    check("clip served as audio", st == 200 and hdr.get("Content-Type") == "audio/mpeg")
    for f in clips:
        os.remove(os.path.join(clipdir, f))

try:
    st, _, _ = get("/clip/../../etc/passwd")
except urllib.error.HTTPError as e:
    st = e.code
check("clip traversal blocked", st in (403, 404))

# ---------- D. Mutations round-trip ----------
row = one("select id, done from action_items where done=0 limit 1")
aid, before = (row["id"], row["done"]) if row else (None, None)
if aid:
    post(f"/action/{aid}/toggle")
    after = one("select done from action_items where id=?", (aid,))["done"]
    check("action toggle works", after != before)
    post(f"/action/{aid}/toggle")

spk = one("select distinct speaker from transcript_lines where meeting_id=1 and speaker!='' limit 1")["speaker"]
post("/meeting/1/rename", {"speaker": spk, "name": "TempName"})
check("speaker rename works", one("select count(*) c from transcript_lines where speaker='TempName'")["c"] > 0)
post("/meeting/1/rename", {"speaker": "TempName", "name": spk})
time.sleep(2)
db.execute("delete from voices where lower(name) in ('testname', 'tempname')")
db.execute("delete from events where text like '%TestName%' or text like '%TempName%'")
db.commit()

original_title = one("select title from meetings where id=1")["title"]
post("/meeting/1/title", {"title": "Temp Title"})
check("title rename works", one("select title from meetings where id=1")["title"] == "Temp Title")
post("/meeting/1/title", {"title": original_title})
check("title rename restores", one("select title from meetings where id=1")["title"] == original_title)

saved = {}
for key in ("topics", "vocabulary", "style"):
    row = one("select value from settings where key=? and user_id=(select id from users where email=?)",
              (key, "dwivedi.prateek@gmail.com"))
    saved[key] = row["value"] if row else ""
for key, form, dbkey in (("topics", {"topics": "alpha, beta"}, "topics"),
                         ("vocab", {"vocab": "Huddle"}, "vocabulary"),
                         ("style", {"style": "interview"}, "style"),
                         ("speakers", {"min": "2", "max": "6"}, "speaker_max"),
                         ("queue", {"paused": "0"}, "queue_paused")):
    post(f"/settings/{key}", form)
    got = one("select value from settings where key=?", (dbkey,))
    check(f"setting '{key}' persists", got is not None, dbkey)
post("/settings/topics", {"topics": saved["topics"]})
post("/settings/vocab", {"vocab": saved["vocabulary"]})
post("/settings/style", {"style": saved["style"] or "general"})

st, _ = post("/digest")
digests = [f for f in os.listdir(os.path.expanduser("~/pCloudDrive/Huddle")) if f.startswith("digest-")]
check("digest written", len(digests) > 0)

# ---------- E. Accessibility & mobile ----------
check("home has lang attribute", 'lang="en"' in home)
check("home has viewport meta", 'name="viewport"' in home)
check("mobile nav present", 'class="mobilenav"' in home)
check("media query present", "@media(max-width:960px)" in home)
check("palette hidden by default", "#pal[hidden]" in home)
imgs = re.findall(r"<img[^>]*>", home)
check("images have alt (none used)", all("alt=" in i for i in imgs))
check("no mixed-quote attributes", not re.search(r"class='[^'<>]*\"", home))

# ---------- F. Ask (slow) ----------
try:
    st, ask, _ = get("/ask?q=What%20was%20discussed%20about%20the%20SOW", timeout=300)
    m = re.search(r"<div class='card ans'>(.*?)<div class='srcs'>", ask, re.S)
    body = re.sub(r"<[^>]+>", "", m.group(1)).strip() if m else ""
    check("ask returns an answer", len(body) > 30 and "empty answer" not in body, body[:80])
except Exception as exc:
    check("ask returns an answer", False, str(exc)[:100])

# ---------- G. Server hygiene ----------
for bad in ("/meeting/99999", "/recording/99999", "/meeting/abc"):
    try:
        st, _, _ = get(bad)
        check(f"{bad} handled gracefully", st in (200, 404))
    except urllib.error.HTTPError as e:
        check(f"{bad} handled gracefully", e.code in (400, 404))
    except Exception:
        check(f"{bad} handled gracefully", False, "connection error")

time.sleep(2)
db.execute("delete from voices where lower(name) in ('testname', 'tempname')")
db.commit()

print(f"\n=== {len(PASS)} passed, {len(FAIL)} failed, {len(WARN)} warnings ===")
if FAIL:
    print("FAILED:", FAIL)
if WARN:
    print("WARNINGS:", WARN)
sys.exit(1 if FAIL else 0)
