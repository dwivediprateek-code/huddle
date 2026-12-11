"""End-to-end feature test for Huddle. Read-only except where it restores state."""
import json
import os
import re
import sqlite3
import struct
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = "http://localhost:8010"
ROOT = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data.sqlite")
PASS, FAIL = [], []
COOKIE = ""

db = sqlite3.connect(DB)


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("PASS " if cond else "FAIL ") + name + (f"  [{detail}]" if detail and not cond else ""))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def request(path, data=None, headers=None, timeout=180, follow=True):
    hdrs = dict(headers or {})
    if COOKIE and "Cookie" not in hdrs:
        hdrs["Cookie"] = COOKIE
    req = urllib.request.Request(BASE + path, data=data, headers=hdrs)
    try:
        if follow:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, r.read(), r.headers
        with urllib.request.build_opener(_NoRedirect).open(req, timeout=timeout) as r:
            return r.status, r.read(), r.headers
    except urllib.error.HTTPError as e:
        return e.code, e.read() if e.fp else b"", e.headers


def get(path, timeout=180):
    status, body, hdr = request(path, timeout=timeout)
    return status, body.decode("utf-8", "replace"), hdr


def post(path, form=None, timeout=30):
    data = urllib.parse.urlencode(form or {}).encode()
    status, body, _hdr = request(
        path, data=data, headers={"Content-Type": "application/x-www-form-urlencoded"}, timeout=timeout)
    return status, body.decode("utf-8", "replace")


def sign_in(email, password):
    """Return the session cookie, or '' when the password is refused."""
    data = urllib.parse.urlencode({"email": email, "password": password}).encode()
    _status, _body, hdr = request(
        "/login", data=data, headers={"Content-Type": "application/x-www-form-urlencoded"},
        follow=False, timeout=30)
    setc = hdr.get("Set-Cookie") or ""
    if "huddle=" not in setc:
        return ""
    return setc.split(";", 1)[0]


def scrub_test_voices():
    time.sleep(2)
    conn = sqlite3.connect(DB)
    conn.execute("delete from voices where lower(name) in ('testname', 'tempname')")
    conn.commit()
    conn.close()


# --- 0. Sign-in gate ---
m1 = db.execute("select title from meetings where id=1").fetchone()[0]
st, signed_out, _ = get("/")
check("signed-out home is the login page", "Sign in" in signed_out and "Create an account" in signed_out)
check("signed-out home does not leak a meeting", m1 not in signed_out)
st, bad, _ = request("/login", data=urllib.parse.urlencode(
    {"email": "dwivedi.prateek@gmail.com", "password": "not-the-password"}).encode(),
    headers={"Content-Type": "application/x-www-form-urlencoded"}, follow=False)
check("wrong password stays on the form", st == 200 and b"wrong" in bad)

COOKIE = sign_in("dwivedi.prateek@gmail.com", "default")
check("owner can sign in", COOKIE.startswith("huddle="))

# --- 1. Home ---
st, html, hdr = get("/")
check("home 200", st == 200)
check("home cache-control no-store", hdr.get("Cache-Control") == "no-store")
check("home shows a real meeting title", m1 in html)
check("home greets the signed-in person", "Prateek" in html)
check("home offers an upload", "Add recording" in html and 'action="/upload"' in html)
check("home shows several meeting cards", html.count('class="li"') >= 2)
check("home has mobile nav", 'class="mobilenav"' in html)
check("palette hidden by default", "#pal[hidden]" in html)
check("home has a one-line digest", "this week." in html and ("waiting for you" in html))
has_alert = db.execute("select count(*) from action_items a join meetings m on m.id=a.meeting_id where a.done=0 and (a.due!='' and a.due < date('now'))").fetchone()[0] > 0 or db.execute("select count(*) from meetings where status='error'").fetchone()[0] > 0
check("needs rows capped at three", html.count('class="todo-row"') <= 3)
check("needs appear when something is overdue or failed", (html.count('class="todo-row"') > 0) or not has_alert)
check("home draws speaker ribbons", "class='ribbon" in html)
check("no empty summary paragraph", "<p></p>" not in html)
check("home has speaker avatars on card", re.search(r"class='av sp\d", html) is not None)

# --- 2. Meeting page ---
st, meet, _ = get("/meeting/1")
check("meeting 200", st == 200)
check("meeting title", m1 in meet)
check("waveform bars x160, coloured by speaker", len(re.findall(r"<i class='(?:sp\d|quiet)' style='height:", meet)) == 160)
check("speaker avatars", len(re.findall(r"class='av sp\d+", meet)) >= 4)
check("talk time panel", "Talk time" in meet)
check("transcript rows", meet.count("class='trow'") > 500)
check("clip tools", "clipbtn" in meet)
check("player element", "id='player'" in meet)
check("title rename button", 'id="titlebtn"' in meet)
check("rewrite brief action present", "Rewrite brief" in meet)
check("meeting has tabbed brief", "data-tab='brief'" in meet and "data-pane='actions'" in meet)
check("meeting has regenerate menu", "Regenerate" in meet and "Transcribe again" in meet)
bid = db.execute("select id from meetings where status='done' and speaker_suggestions!='[]' limit 1").fetchone()
if bid:
    st, bmeet, _ = get(f"/meeting/{bid[0]}")
    check("meeting has voice banner", "Hear them" in bmeet and "namebanner" in bmeet)
else:
    check("meeting has voice banner", True)
check("meeting links follow-up email", "/meeting/1/followup" in meet)
check("meeting has series control", "Add to series" in meet)
check("fonts are served locally", "@font-face" in meet and "/fonts/hanken-grotesk" in meet and "fonts.googleapis" not in meet)
check("no uppercase labels", "text-transform:uppercase" not in meet)
check("meeting tabs are text tabs", "class='texttabs'" in meet)
check("brief leads with a sentence", "<p class='lead'>" in meet or "class='summary'" in meet)
check("sign out lives in settings", "Sign out" not in meet)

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
check("tasks shows owners", "Mine ·" in tasks and "Waiting on others" in tasks)
check("tasks filter chips", "Overdue" in tasks and "Mine ·" in tasks)
check("tasks offer due dates and dismissal", "data-act-due" in tasks and "Not a task" in tasks)
for f in ("overdue", "all", "done", "open", "waiting"):
    st, _, _ = get(f"/tasks?f={f}")
    check(f"tasks filter {f} 200", st == 200)

# --- 3b. People and series ---
st, people, _ = get("/people")
check("people page 200", st == 200 and "People" in people)
st, person, _ = get("/person/Matt%20B")
check("person page 200", st == 200 and "Before you meet" in person and "Copy prep" in person)
st, series, _ = get("/series")
check("series page 200", st == 200 and "Series" in series)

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
req = urllib.request.Request(BASE + "/recording/1", headers={"Range": "bytes=0-1023", "Cookie": COOKIE})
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
db.execute("delete from events where text like '%TestName%' or text like '%TempName%'")
db.commit()

scrub_test_voices()

# --- 10. Title rename round-trip ---
original_title = db.execute("select title from meetings where id=1").fetchone()[0]
st, _ = post("/meeting/1/title", {"title": "Temp Title"})
t = db.execute("select title from meetings where id=1").fetchone()[0]
check("title rename applied", t == "Temp Title")
post("/meeting/1/title", {"title": original_title})
restored_title = db.execute("select title from meetings where id=1").fetchone()[0]
check("title rename restores", restored_title == original_title)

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
def _setting(key):
    row = sqlite3.connect(DB).execute(
        "select value from settings where key=? and user_id=(select id from users where email=?)",
        (key, "dwivedi.prateek@gmail.com")).fetchone()
    return row[0] if row else ""


saved_topics, saved_vocab = _setting("topics"), _setting("vocabulary")
st, _ = post("/settings/topics", {"topics": "pricing, hiring"})
st2, home2, _ = get("/")
check("topics setting applied", "pricing" in get("/settings")[1])
post("/settings/topics", {"topics": saved_topics})
post("/settings/vocab", {"vocab": "Huddle"})
post("/settings/vocab", {"vocab": saved_vocab})

# --- 13. Digest ---
st, _ = post("/digest")
dig = [f for f in os.listdir(os.path.expanduser("~/pCloudDrive/Huddle")) if f.startswith("digest-")]
check("digest written", len(dig) > 0)

# --- 14. Ask (slow, one call) ---
try:
    st, ask, _ = get("/ask?q=What%20did%20we%20discuss%20about%20Barclays", timeout=420)
    answer_txt = re.search(r"<div class='card ans'>(.*?)<div class='srcs'>", ask, re.S)
    body = answer_txt.group(1) if answer_txt else ""
    ok = "returned an empty answer" not in body and len(re.sub(r"<[^>]+>", "", body).strip()) > 20
    check("ask produces an answer", ok, body[:120])
    check("ask cites a meeting", "class='srcs'" in ask or "class='src'" in ask)
    check("ask numbers its citations", "<sup class='c'>" in ask)
    check("ask sources are playable", "data-play-mid=" in ask)
    check("ask keeps recent questions", "Recent questions" in ask and "What did we discuss about Barclays" in ask)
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

# --- 18. A second account cannot see this library, and its upload stays out of pCloud ---
guest_email = "huddle-guest@example.com"
owner_cookie = COOKIE
reg = urllib.parse.urlencode(
    {"name": "Huddle Guest", "email": guest_email, "password": "guest-pass"}).encode()
gst, gbody, ghdr = request("/register", data=reg, headers={"Content-Type": "application/x-www-form-urlencoded"},
                           follow=False)
guest_cookie = (ghdr.get("Set-Cookie") or "").split(";", 1)[0]
if "huddle=" not in guest_cookie:
    guest_cookie = sign_in(guest_email, "guest-pass")
check("second account can sign in", guest_cookie.startswith("huddle="), gbody[:120])
COOKIE = guest_cookie
st, guest_home, _ = get("/")
check("second account home hides the library", st == 200 and m1 not in guest_home)
st, guest_meet, _ = get("/meeting/1")
check("second account cannot open meeting 1", "That meeting is gone" in guest_meet and m1 not in guest_meet)
try:
    _gst, guest_ask, _ = get("/ask?q=What%20did%20we%20decide%20about%20the%20SOW", timeout=420)
    check("second account ask stays empty", "could not find anything" in guest_ask
          and m1 not in guest_ask and "Gurugram" not in guest_ask, guest_ask[:160])
except Exception as exc:  # noqa: BLE001
    check("second account ask stays empty", False, str(exc)[:120])
COOKIE = owner_cookie
post("/settings/queue", {"paused": "1"})
time.sleep(12)
upload_name = "huddle-upload-test.wav"
samples = 1600
wav = struct.pack("<4sI4s4sIHHIIHH4sI", b"RIFF", 36 + samples * 2, b"WAVE", b"fmt ", 16,
                  1, 1, 16000, 32000, 2, 16, b"data", samples * 2) + (b"\x00\x00" * samples)
boundary = "----huddleform"
payload = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{upload_name}\"\r\n"
           f"Content-Type: audio/wav\r\n\r\n").encode() + wav + f"\r\n--{boundary}--\r\n".encode()
COOKIE = guest_cookie
try:
    ust, _ubody, _uhdr = request(
        "/upload", data=payload, headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        follow=False, timeout=60)
    check("upload accepted", ust in (302, 303))
    guest_id = sqlite3.connect(DB).execute(
        "select id from users where email=?", (guest_email,)).fetchone()[0]
    inbox = os.path.join(ROOT, "media", "users", str(guest_id), "Inbox")
    pcloud = os.path.expanduser("~/pCloudDrive/Huddle/Inbox")
    saved = [n for n in os.listdir(inbox)] if os.path.isdir(inbox) else []
    leaked = [n for n in os.listdir(pcloud) if "huddle-upload-test" in n] if os.path.isdir(pcloud) else []
    check("upload landed in the account inbox", any("huddle-upload-test" in n for n in saved), str(saved))
    check("upload did not enter the pCloud inbox", not leaked, str(leaked))
    for name in saved:
        if "huddle-upload-test" in name:
            os.remove(os.path.join(inbox, name))
finally:
    COOKIE = owner_cookie
    post("/settings/queue", {"paused": "0"})
conn = sqlite3.connect(DB)
conn.execute("pragma foreign_keys=on")
conn.execute("delete from voices where lower(name) in ('testname', 'tempname')")
conn.execute("delete from events where text like '%TestName%' or text like '%TempName%'")
guest_row = conn.execute("select id from users where email=?", (guest_email,)).fetchone()
if guest_row:
    gid = guest_row[0]
    conn.execute("delete from meetings where user_id=?", (gid,))
    for table in ("sessions", "settings", "people", "voices"):
        conn.execute(f"delete from {table} where user_id=?", (gid,))
    conn.execute("delete from users where id=?", (gid,))
    guest_media = os.path.join(ROOT, "media", "users", str(gid))
    if os.path.isdir(guest_media):
        import shutil
        shutil.rmtree(guest_media, ignore_errors=True)
conn.commit()
conn.close()

print(f"\n=== {len(PASS)} passed, {len(FAIL)} failed ===")
if FAIL:
    print("FAILED:", FAIL)
    sys.exit(1)
