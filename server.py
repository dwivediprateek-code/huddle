"""Huddle server: the web app on 127.0.0.1 and the process entry point.

Design system: see UI-001-DESIGN-SYSTEM.md and design-preview.html.
"""
import html
import hashlib
import json
import logging
import os
import re
import shutil
import string
import sys
import threading
import time
import urllib.parse
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote

import database as store
import polish
import retrieval
import summarize
import transcribe
import uploadutil
import voices
from watch import Watcher

ROOT = os.path.dirname(os.path.abspath(__file__))


def load_env():
    """Read .env from this folder; real environment wins."""
    try:
        with open(os.path.join(ROOT, ".env")) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    key, _, value = line.partition("=")
                    os.environ.setdefault(key.strip(), value.strip().strip('"'))
    except FileNotFoundError:
        pass


load_env()

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
log = logging.getLogger("huddle")


def env(key, default):
    return os.environ.get(key, default)


WATCHER = Watcher(env("HUDDLE_WATCH_DIR", "~/pCloudDrive/Huddle/Inbox"),
                  env("HUDDLE_OUT_DIR", "~/pCloudDrive/Huddle"),
                  env("HUDDLE_WHISPER_MODEL", "small"))


def esc(t):
    return html.escape(str(t or ""))


SERVER_ERROR = ("<div class='notice'>Something went wrong on the server. The details are in the "
                "service log (journalctl --user -u huddle).</div>")


MAX_FORM_BYTES = 1024 * 1024


class BodyTooLarge(Exception):
    pass


AUDIO_TYPES = {".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".aac": "audio/aac", ".opus": "audio/ogg",
               ".ogg": "audio/ogg", ".wav": "audio/wav", ".webm": "audio/webm", ".flac": "audio/flac"}


def parse_range(header, size):
    """One HTTP byte range: (start, end) inclusive, None for the whole file
    (no header or one we do not understand), or "unsatisfiable" (416)."""
    m = re.fullmatch(r"\s*bytes=(\d*)-(\d*)\s*", header or "")
    if not m or not (m.group(1) or m.group(2)):
        return None
    if not m.group(1):  # suffix range: the last N bytes
        n = int(m.group(2))
        if n == 0 or size == 0:
            return "unsatisfiable"
        return max(0, size - n), size - 1
    start = int(m.group(1))
    end = int(m.group(2)) if m.group(2) else size - 1
    if start >= size or start > end:
        return "unsatisfiable"
    return start, min(end, size - 1)


class NotFound(Exception):
    """Raised by a page that has nothing to show; the handler answers 404."""
    def __init__(self, page):
        super().__init__("not found")
        self.page = page


def parse_id(text):
    """A positive row id from a URL segment, or None."""
    text = str(text or "")
    return int(text) if re.fullmatch(r"[1-9]\d{0,17}", text) else None


# ---- shared fragments -------------------------------------------------------

SP_COLORS = 8


def avatar(name, size=""):
    name = (name or "").strip()
    if not name:
        return ""
    words = [w for w in re.split(r"[\s\-_]+", name) if w]
    initials = (words[0][0] + (words[1][0] if len(words) > 1 else words[0][1:2])).upper()
    cls = f"sp{sum(ord(c) for c in name.lower()) % SP_COLORS}"
    return f"<span class='av {cls} {size}' title=\"{esc(name)}\">{esc(initials)}</span>"


def person_tag(name):
    cls = f"sp{sum(ord(c) for c in name.lower()) % SP_COLORS}"
    return f"<span class='ptag {cls}'>{esc(name)}</span>"


def plain(text):
    """Prose for previews: no bold markers, no markup."""
    return re.sub(r"\*\*", "", text or "")


def decorate(text, people=None):
    """Escape, then render **bold** and colour known people's names."""
    s = esc(text or "")
    s = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", s)
    names = sorted({p for p in (people or []) if p and len(p) >= 3}, key=len, reverse=True)
    for name in names:
        en = re.escape(esc(name))
        s = re.sub(rf"(?<![\w>])({en})(?![\w<])", person_tag(name), s, flags=re.I)
    return s


def people_for(meeting_id):
    names = set(store.known_people())
    for r in store.all_rows("select distinct speaker from transcript_lines where meeting_id=?", (meeting_id,)):
        if r["speaker"] and not r["speaker"].startswith("Speaker"):
            names.add(r["speaker"])
    return sorted(names)


def paragraphs(text, per=4):
    """Split prose into readable paragraphs, honouring explicit blank-line breaks."""
    text = (text or "").strip()
    if not text:
        return []
    blocks = re.split(r"\n\s*\n", text) if "\n\n" in text else [text]
    out = []
    for block in blocks:
        block = " ".join(block.split())
        sentences = re.split(r"(?<=[.!?])\s+", block)
        out.extend(" ".join(sentences[i:i + per]) for i in range(0, len(sentences), per))
    return out


def summary_html(text, people=None):
    ps = paragraphs(text)
    if not ps:
        return "<p class='muted'>Not ready yet.</p>"
    out = []
    for i, p in enumerate(ps):
        cls = " class='lede'" if i == 0 else ""
        out.append(f"<p{cls}>{decorate(p, people)}</p>")
    return "".join(out)


def icon_list(items, icon, cls, people=None):
    if not items:
        return ""
    lis = "".join(f"<li><span class='ico'>{icon}</span><span>{decorate(i, people)}</span></li>" for i in items)
    return f"<ul class='{cls}'>{lis}</ul>"


def status_chip(m):
    if m["status"] == "done":
        return '<span class="chip ok">done</span>'
    if m["status"] == "error":
        return '<span class="chip bad" title="' + esc(m["error"]) + '">error</span>'
    return '<span class="chip work"><span class="spin">◌</span> ' + esc(m["detail"] or m["status"]) + '</span>'


def empty_state(glyph, title, text, action=""):
    a = f"<a class='btn go' href='{action[0]}'>{action[1]}</a>" if action else ""
    return (f"<div class='empty'><div class='eg'>{glyph}</div><b>{esc(title)}</b>"
            f"<p class='muted'>{esc(text)}</p>{a}</div>")


def speakers_of(meeting_id, limit=3):
    rows = store.all_rows(
        "select speaker, sum(end-start) sec from transcript_lines where meeting_id=? and speaker!=''"
        " group by speaker order by sec desc limit ?", (meeting_id, limit))
    return [r["speaker"] for r in rows]


def named_speakers(meeting_id, limit=4):
    rows = store.all_rows(
        "select speaker, sum(end-start) sec from transcript_lines where meeting_id=? and speaker!=''"
        " group by speaker order by sec desc", (meeting_id,))
    return [r["speaker"] for r in rows
            if r["speaker"] and not r["speaker"].lower().startswith("speaker")][:limit]


_NOT_A_TEAM = re.compile(
    r"\b(team|crew|group|squad|legal|hr|recruiting|recruitment|finance|vendor|panel|board)\b|/", re.I)


def is_person_name(name):
    return store.is_real_person(name) and not _NOT_A_TEAM.search(name)


def _uid():
    return store.uid() or store.owner_id()


def nav_counts():
    user_id = _uid()
    meetings = store.one("select count(*) c from meetings where user_id=?", (user_id,))["c"]
    tasks = len([a for a in store.open_actions()
                 if not a["done"] and is_mine(a["owner"])])
    return meetings, tasks


def page_shell(body, nav="home", title=""):
    _, tasks = nav_counts()
    person = store.user_by_id(store.uid()) if store.uid() else None
    return string.Template(PAGE).substitute(
        body=body, page_title=esc(title or "Meetings"),
        on_home=("on" if nav == "home" else ""),
        on_tasks=("on" if nav == "tasks" else ""),
        on_people=("on" if nav == "people" else ""),
        on_ask=("on" if nav == "ask" else ""),
        on_search=("on" if nav == "search" else ""),
        on_settings=("on" if nav == "settings" else ""),
        cnt_tasks=f"<span class='cnt'>{tasks}</span>" if tasks else "",
        user_name=esc((person or {}).get("name") or "").replace("$", "&#36;"),
        user_email=esc((person or {}).get("email") or "").replace("$", "&#36;"))


def layout(body, nav="home", title=""):
    return page_shell(body, nav, title)


# ---- pages ------------------------------------------------------------------

LANGUAGES = {"en": "English", "hi": "Hindi", "mr": "Marathi", "ta": "Tamil",
             "te": "Telugu", "kn": "Kannada", "bn": "Bengali", "gu": "Gujarati",
             "es": "Spanish", "fr": "French", "de": "German"}


def lang_name(code):
    return LANGUAGES.get((code or "").lower(), (code or "").upper())


def greeting():
    h = __import__("datetime").datetime.now().hour
    return "Good morning" if h < 12 else "Good afternoon" if h < 17 else "Good evening"


def fmt_minutes(seconds):
    seconds = int(seconds or 0)
    h, m = seconds // 3600, seconds % 3600 // 60
    return f"{h}h {m:02d}m" if h else f"{m}m"


def my_names(user_id=None):
    person = store.user_by_id(user_id or _uid()) or {}
    full = (person.get("name") or "").strip().lower()
    names = {full} if full else set()
    if full:
        names.add(full.split()[0])
    return names


def is_mine(owner, user_id=None):
    owner = re.sub(r"\s+", " ", (owner or "").strip().lower())
    if not owner:
        return False
    names = my_names(user_id)
    if owner in names:
        return True
    for name in names:
        if name and owner.startswith(name + " "):
            rest = owner[len(name) + 1:].strip(" .")
            # "Prateek D." is you; "Prateek Rao" is a different person.
            if len(rest) <= 1:
                return True
    return False


def person_url(name):
    return "/person/" + urllib.parse.quote((name or "").strip(), safe="")


def day_label(value):
    try:
        d = date.fromisoformat((value or "")[:10])
    except ValueError:
        return value or ""
    today = date.today()
    if d == today:
        return "Today"
    if d == today - timedelta(days=1):
        return "Yesterday"
    return d.strftime("%a %d %b")


def week_start(value):
    try:
        d = date.fromisoformat((value or "")[:10])
    except ValueError:
        return None
    return d - timedelta(days=d.weekday())


def week_label(value):
    ws = week_start(value)
    if not ws:
        return "Earlier"
    this_ws = date.today() - timedelta(days=date.today().weekday())
    if ws == this_ws:
        return "This week"
    if ws == this_ws - timedelta(days=7):
        return "Last week"
    return f"Week of {ws.strftime('%d %b')}"


def due_bucket(action):
    if action.get("done"):
        return ("done", "Done")
    due = (action.get("due") or "")[:10]
    if not due:
        return ("none", "No date")
    try:
        d = date.fromisoformat(due)
    except ValueError:
        return ("later", "Later")
    today = date.today()
    if d < today:
        return ("overdue", "Overdue")
    if d == today:
        return ("today", "Today")
    if d <= today + timedelta(days=7):
        return ("week", "This week")
    return ("later", "Later")


def open_count(mid):
    return store.one("select count(*) c from action_items where meeting_id=? and done=0"
                     " and dismissed=0", (mid,))["c"]


def summary_snippet(m, n=120):
    text = plain(m.get("headline") or m.get("summary") or "")
    return text[:n]


def mini_wave(mid, bars=72):
    peaks = []
    path = os.path.join(ROOT, "media", "peaks", f"{mid}.json")
    if os.path.isfile(path):
        try:
            peaks = json.load(open(path))
        except Exception:  # noqa: BLE001
            peaks = []
    if peaks:
        live = [i for i, p in enumerate(peaks) if p > 0.04]
        if live:
            peaks = peaks[live[0]:live[-1] + 1]
        step = max(1, len(peaks) // bars)
        vals = [max(0.18, min(1.0, peaks[i] * 1.15)) for i in range(0, len(peaks), step)][:bars]
    else:
        vals = [0.35] * bars
    return ("<div class='wave mini'>" + "".join(
        f"<i style='height:{max(12, int(v * 100))}%'></i>" for v in vals) + "</div>")


def sp_class(name):
    return f"sp{sum(ord(c) for c in (name or '').strip().lower()) % SP_COLORS}"


def speaker_segments(mid):
    """Who spoke when, as (speaker, start, end) runs with silences folded in."""
    lines = store.all_rows(
        "select speaker, start, end from transcript_lines where meeting_id=? order by position", (mid,))
    runs = []
    for l in lines:
        spk = (l["speaker"] or "").strip()
        if not spk:
            continue
        start, end = float(l["start"] or 0), float(l["end"] or 0)
        if runs and runs[-1][0] == spk:
            runs[-1][2] = max(runs[-1][2], end)
        else:
            runs.append([spk, start, max(start, end)])
    for i in range(len(runs) - 1):  # each run lasts until the next voice starts
        runs[i][2] = max(runs[i][2], runs[i + 1][1])
    return runs


def talk_shares(mid):
    totals = {}
    for spk, a, b in speaker_segments(mid):
        totals[spk] = totals.get(spk, 0.0) + max(0.0, b - a)
    whole = sum(totals.values()) or 1.0
    shares = sorted(((k, round(100 * v / whole)) for k, v in totals.items()),
                    key=lambda kv: -kv[1])
    if shares:
        # Rounding each share independently can add up to 99 or 101.
        diff = 100 - sum(v for _, v in shares)
        if diff:
            key, value = shares[0]
            shares[0] = (key, max(0, value + diff))
    return shares


def speaker_label(name):
    if is_mine(name):
        return "You"
    if re.match(r"^speaker\s*\d+$", name or "", re.I):
        return "Unnamed"
    return name


def speaker_ribbon(mid, cls=""):
    """The meeting drawn as who spoke when: one coloured run per turn."""
    runs = speaker_segments(mid)
    if not runs:
        return ""
    t0, t1 = runs[0][1], runs[-1][2]
    span = max(1.0, t1 - t0)
    parts, carry = [], 0.0
    for spk, a, b in runs:
        w = 100 * (b - a) / span + carry
        if w < (0.35 if "big" in cls else 0.9):  # too thin to see; give its width to the next turn
            carry = w
            continue
        carry = 0.0
        parts.append(f"<i class='{sp_class(spk)}' style='width:{w:.2f}%' title=\"{esc(speaker_label(spk))}\"></i>")
    return f"<div class='ribbon {cls}' role='img' aria-label='Who spoke when'>{''.join(parts)}</div>"


def ribbon_legend(mid, limit=4):
    named, unnamed, unnamed_n = [], 0, 0
    for spk, share in talk_shares(mid):
        if share <= 0:
            continue
        if re.match(r"^speaker\s*\d+$", spk or "", re.I):
            unnamed += share
            unnamed_n += 1
        else:
            named.append((spk, share))
    parts = [f"<span class='rl'><i class='{sp_class(k)}'></i>{esc(speaker_label(k))} {v}%</span>"
             for k, v in named[:limit]]
    if unnamed:
        if named:
            parts.append(f"<span class='rl'><i class='quiet'></i>Unnamed {unnamed}%</span>")
        else:
            parts.append(f"<span class='rl'><i class='quiet'></i>{unnamed_n} unnamed voice"
                         f"{'s' if unnamed_n != 1 else ''}</span>")
    return "".join(parts)


def long_date(value):
    try:
        d = date.fromisoformat((value or "")[:10])
    except ValueError:
        return value or ""
    today = date.today()
    if d == today:
        return "Today"
    if d == today - timedelta(days=1):
        return "Yesterday"
    return f"{d.strftime('%A')} {d.day} {d.strftime('%B')}" + ("" if d.year == today.year else f" {d.year}")


def short_date(value):
    try:
        d = date.fromisoformat((value or "")[:10])
    except ValueError:
        return value or ""
    return f"{d.day} {d.strftime('%b')}"


def heard_quote(mid, speaker, name):
    """A line where someone else says the suggested name: evidence you can check."""
    first = (name or "").split()[0] if name else ""
    if not first:
        return None
    pattern = re.compile(r"\b" + re.escape(first) + r"\b", re.I)
    for row in store.all_rows(
            "select text, start from transcript_lines where meeting_id=? and speaker!=?"
            " and lower(text) like ? order by position limit 40",
            (mid, speaker, f"%{first.lower()}%")):
        text = row["text"].strip()
        mo = pattern.search(text)
        if not mo:
            continue
        i = mo.start()
        if len(text) > 90:
            lo = max(0, i - 40)
            text = ("…" if lo else "") + text[lo:lo + 90].strip() + "…"
        return text, float(row["start"] or 0)
    return None


def people_list(user_id=None):
    user_id = user_id or _uid()
    names = set(store.known_people(user_id))
    for r in store.all_rows(
            "select distinct l.speaker from transcript_lines l join meetings m on m.id=l.meeting_id"
            " where m.user_id=? and m.status='done'", (user_id,)):
        if r["speaker"]:
            names.add(r["speaker"])
    for r in store.all_rows(
            "select distinct a.owner from action_items a join meetings m on m.id=a.meeting_id"
            " where m.user_id=? and a.owner!=''", (user_id,)):
        if r["owner"]:
            names.add(r["owner"])
    out = []
    for name in names:
        if not is_person_name(name) or name.lower() in my_names(user_id):
            continue
        meetings = store.all_rows(
            "select distinct m.id, m.title, m.created, m.held_on from meetings m"
            " join transcript_lines l on l.meeting_id=m.id"
            " where m.user_id=? and m.status='done' and lower(l.speaker)=lower(?)"
            " order by coalesce(nullif(m.held_on,''), m.created) desc", (user_id, name))
        owed = store.one(
            "select count(*) c from action_items a join meetings m on m.id=a.meeting_id"
            " where m.user_id=? and a.done=0 and a.dismissed=0 and lower(a.owner)=lower(?)",
            (user_id, name))["c"]
        if not meetings and not owed:
            continue
        out.append({"name": name, "meetings": len(meetings), "open": owed,
                    "last": (meetings[0]["held_on"] or meetings[0]["created"])[:10] if meetings else "",
                    "voice": store.voice_profile(name, user_id) is not None})
    out.sort(key=lambda p: (p["last"] or "", p["name"]), reverse=True)
    return out


def person_data(name, user_id=None):
    user_id = user_id or _uid()
    meetings = store.all_rows(
        "select distinct m.* from meetings m join transcript_lines l on l.meeting_id=m.id"
        " where m.user_id=? and m.status='done' and lower(l.speaker)=lower(?)"
        " order by coalesce(nullif(m.held_on,''), m.created) desc", (user_id, name))
    ids = [m["id"] for m in meetings]
    marks = ",".join("?" for _ in ids) or "null"
    owed = store.all_rows(
        "select a.*, m.title, m.created, m.source_name from action_items a"
        " join meetings m on m.id=a.meeting_id"
        " where m.user_id=? and a.done=0 and a.dismissed=0 and lower(a.owner)=lower(?)"
        " order by a.due='', a.due, a.id", (user_id, name))
    mine = store.all_rows(
        f"select a.*, m.title, m.created, m.source_name from action_items a"
        f" join meetings m on m.id=a.meeting_id"
        f" where a.meeting_id in ({marks}) and a.done=0 and a.dismissed=0"
        f" and a.owner!='' order by a.due='', a.due, a.id", tuple(ids)) if ids else []
    mine = [a for a in mine if is_mine(a["owner"], user_id)]
    today = time.strftime("%Y-%m-%d")
    for a in owed:
        a["overdue"] = bool(a["due"] and a["due"] < today and not a["done"])
    for a in mine:
        a["overdue"] = bool(a["due"] and a["due"] < today and not a["done"])
    questions = []
    insights = []
    if meetings:
        for m in meetings[:3]:
            try:
                questions.extend(json.loads(m["open_questions"] or "[]"))
            except ValueError:
                pass
            try:
                insights.extend(json.loads(m["insights"] or "[]"))
            except ValueError:
                pass
    topics = []
    for m in meetings[:3]:
        try:
            for t in json.loads(m["topics"] or "[]"):
                if t not in topics:
                    topics.append(t)
        except ValueError:
            pass
    talk = 0.0
    total = 0.0
    if ids:
        rows = store.all_rows(
            f"select start, end, speaker from transcript_lines where meeting_id in ({marks})",
            tuple(ids))
        for l in rows:
            secs = max(0.0, (l["end"] or 0) - (l["start"] or 0))
            total += secs
            if (l["speaker"] or "").lower() == name.lower():
                talk += secs
    return {"name": name, "meetings": meetings, "owed": owed, "mine": mine,
            "questions": questions, "insights": insights, "topics": topics[:8],
            "last": meetings[0] if meetings else None,
            "talk_pct": int(round(100 * talk / total)) if total else 0,
            "voice": store.voice_profile(name, user_id) is not None}


def prep_text(data):
    m = data.get("last") or {}
    lines = [f"Prep: {data['name']}"]
    if m:
        lines.append(f"Last met: {(m.get('held_on') or m.get('created'))[:10]} — {m.get('title') or ''}")
        if m.get("headline"):
            lines.append(m["headline"])
        if m.get("summary"):
            lines.append(plain(m["summary"])[:700])
        try:
            decisions = json.loads(m.get("decisions") or "[]")
        except ValueError:
            decisions = []
        if decisions:
            lines.append("Decisions: " + "; ".join(decisions[:4]))
    if data["owed"]:
        lines.append("They owe you: " + "; ".join(a["task"] for a in data["owed"][:6]))
    if data["mine"]:
        lines.append("You owe them: " + "; ".join(a["task"] for a in data["mine"][:6]))
    if data["questions"]:
        lines.append("Open questions: " + "; ".join(data["questions"][:5]))
    return "\n".join(lines)


def upload_card():
    return """
<form class="card uploadcard" method="post" action="/upload" enctype="multipart/form-data">
<h3>Upload a recording</h3>
<div class="row">
<input type="file" name="file" accept="audio/*,video/*,.mp3,.m4a,.wav,.mp4,.mov,.mkv,.webm,.ogg,.opus,.aac,.flac,.wma,.amr,.3gp,.aiff" required>
<button class="btn primary" type="submit">Upload</button>
</div>
<p class="sub" style="margin:10px 0 0">Wav, mp3, m4a, mp4, and the other formats Huddle already transcribes. The file stays on this machine and is not placed in the pCloud Inbox.</p>
</form>"""


def page_home(uploaded=False):
    import datetime
    user_id = _uid()
    owner = user_id == store.owner_id()
    meetings = store.all_rows(
        "select * from meetings where user_id=? order by id desc limit 60", (user_id,))
    done = [m for m in meetings if m["status"] == "done"]
    acts = store.open_actions()
    mine = [a for a in acts if not a["done"] and is_mine(a["owner"])]
    waiting = [a for a in acts if not a["done"] and not is_mine(a["owner"])]
    inbox_names = []
    scan = [WATCHER.user_inbox(user_id)]
    if owner:
        scan.insert(0, WATCHER.watch_dir)
    for folder in scan:
        try:
            inbox_names.extend(n for n in os.listdir(folder)
                               if not n.startswith(".") and transcribe.is_audio(n))
        except OSError:
            pass
    inbox_names = sorted(set(inbox_names))
    notice = ""
    if uploaded:
        notice += '<div class="notice">Upload received. It will show up here when processing starts.</div>'
    if not summarize.llm_ready():
        notice += ('<div class="notice">The OpenCode service is not reachable, so summaries '
                   'and Ask Huddle will fail until it is running. Start OpenCode or check '
                   '<a href="/settings">Settings</a>.</div>')
    if owner and not os.path.isdir(WATCHER.watch_dir):
        notice += f'<div class="notice">The watch folder does not exist yet: <b>{esc(WATCHER.watch_dir)}</b>. Create it (or let pCloud sync) and drop recordings there.</div>'

    if not meetings:
        hint = (f"Drop a recording into <b>{esc(WATCHER.watch_dir)}</b> in pCloud, or add one "
                f"with the button in the sidebar. " if owner else "Add a recording with the sidebar button. ")
        empty = f"""<div class="empty"><div class="eg">◷</div><b>No meetings yet</b>
<p>{hint}Huddle transcribes it, labels the speakers, and writes the summary here.</p>
<form method="post" action="/upload" enctype="multipart/form-data" class="row" style="justify-content:center">
<input type="file" name="file" accept="audio/*,video/*,.mp3,.m4a,.wav,.mp4,.mov,.mkv,.webm,.ogg,.opus" required>
<button class="btn primary">Add recording</button></form></div>"""
        return page_shell(notice + empty, nav="home", title="Today")

    today = datetime.date.today()
    this_ws = today - datetime.timedelta(days=today.weekday())
    n_week = store.one(
        "select count(*) c from meetings where status='done' and user_id=?"
        " and coalesce(nullif(held_on,''), created) >= ?",
        (user_id, this_ws.isoformat()))["c"]

    # ---- needs you: one attention list, at most three rows ----
    needs = []
    overdue = next((a for a in mine if a["overdue"]), None) or next(
        (a for a in acts if a["overdue"]), None)
    if overdue:
        owner_name = (overdue["owner"] or "").strip()
        if is_mine(owner_name):
            whose = ""
        elif store.is_real_person(owner_name):
            whose = f", owned by {esc(owner_name)}"
        else:
            whose = ", no owner yet"
        needs.append(f"""<div class="todo-row"><div class="todo-text"><mark>Overdue since {short_date(overdue['due'])}</mark> {esc(overdue['task'])}
<small>From {esc(overdue['title'] or overdue['source_name'])}{whose}</small></div>
<div class="todo-acts"><button class="btn mini" data-snooze="{overdue['id']}">Snooze</button>
<a class="btn mini" href="/meeting/{overdue['meeting_id']}">Open meeting</a>
<button class="btn mini primary" data-act-done="{overdue['id']}">Mark done</button></div></div>""")

    for m in done:
        try:
            suggestions = json.loads(m["speaker_suggestions"] or "[]")
        except ValueError:
            suggestions = []
        labels = {r["speaker"] for r in store.all_rows(
            "select distinct speaker from transcript_lines where meeting_id=?", (m["id"],))}
        suggestions = [s for s in suggestions if s.get("speaker") in labels]
        if not suggestions or len(needs) >= 3:
            continue
        sug = suggestions[0]
        start = store.one(
            "select start from transcript_lines where meeting_id=? and speaker=?"
            " order by position limit 1", (m["id"], sug.get("speaker"))) or {"start": 0}
        quote = heard_quote(m["id"], sug.get("speaker"), sug.get("name"))
        hear_at = quote[1] if quote else float(start["start"] or 0)
        hear = (f'<button class="btn mini" data-hear-mid="{m["id"]}" data-hear-t="{hear_at:.2f}">▶ Hear them</button>'
                if WATCHER.recording_path(m["id"]) else "")
        evidence = (f"Someone says “{esc(quote[0])}”" if quote
                    else "Matched from how people address each other")
        needs.append(f"""<div class="todo-row"><div class="todo-text"><mark>Who is {esc(sug.get('speaker'))}?</mark> Probably {esc(sug.get('name'))}, in “{esc(m['title'] or m['source_name'])}”
<small>{evidence}</small></div>
<div class="todo-acts">{hear}<a class="btn mini" href="/meeting/{m['id']}">Someone else</a>
<form method="post" action="/meeting/{m['id']}/apply-suggestion" style="margin:0">
<input type="hidden" name="speaker" value="{esc(sug.get('speaker'))}">
<input type="hidden" name="name" value="{esc(sug.get('name'))}">
<button class="btn mini primary">It's {esc(sug.get('name'))}</button></form></div></div>""")
        break

    failed = next((m for m in meetings if m["status"] == "error"), None)
    if failed and len(needs) < 3:
        needs.append(f"""<div class="todo-row"><div class="todo-text"><mark class="bad">Couldn't finish</mark> “{esc(failed['title'] or failed['source_name'])}”
<small>{esc((failed['error'] or 'No details were recorded')[:110])}</small></div>
<div class="todo-acts"><a class="btn mini" href="/meeting/{failed['id']}">Open</a>
<form method="post" action="/meeting/{failed['id']}/retry" style="margin:0">
<button class="btn mini primary">Try again</button></form></div></div>""")

    if waiting and len(needs) < 3:
        by_owner = {}
        for a in waiting:
            owner_name = (a["owner"] or "").strip()
            if is_person_name(owner_name):
                by_owner.setdefault(owner_name, []).append(a)
        if by_owner:
            owner_name = max(by_owner, key=lambda k: (len(by_owner[k]), k))
            items = sorted(by_owner[owner_name], key=lambda a: (a["created"] or "", a["id"]))
            oldest = items[0]
            age = ""
            try:
                days = (today - datetime.date.fromisoformat((oldest["created"] or "")[:10])).days
                age = f"The oldest, from {days} days ago: " if days > 1 else "The oldest: "
            except ValueError:
                age = "The oldest: "
            nudge = (f"Hi {owner_name.split()[0]}, a quick reminder on: "
                     + "; ".join(a["task"] for a in items[:4]))
            nudge_attr = esc(nudge).replace("\n", " ")
            n = len(items)
            needs.append(f"""<div class="todo-row"><div class="todo-text">{avatar(owner_name, 'sm')} {esc(owner_name)} owes you {n} thing{'s' if n != 1 else ''}. {age}{esc(oldest['task'])}
<small>From {esc(oldest['title'] or oldest['source_name'])}</small></div>
<div class="todo-acts"><button class="btn mini" data-copy="{nudge_attr}">Copy a reminder</button>
<a class="btn mini" href="{person_url(owner_name)}">Open {esc(owner_name.split()[0])}</a></div></div>""")

    needs_html = f'<div class="card todo">{"".join(needs)}</div>' if needs else ""

    # ---- latest meeting, drawn as its ribbon ----
    latest = done[0] if done else None
    feature = ""
    if latest:
        try:
            decisions = json.loads(latest["decisions"] or "[]")
        except ValueError:
            decisions = []
        n_open = open_count(latest["id"])
        n_mine = len([a for a in acts if a["meeting_id"] == latest["id"] and is_mine(a["owner"])])
        fresh = (latest["created"] or "")[:10] >= (today - datetime.timedelta(days=1)).isoformat()
        right = ""
        if decisions:
            right = ('<div class="dl"><b>Decided</b>'
                     + "".join(f"<div>{decorate(d, [])}</div>" for d in decisions[:2]) + "</div>")
        if n_open:
            right += (f'<div class="dl"><b>Open</b>{n_open} action item{"s" if n_open != 1 else ""}, '
                      f'{"none" if not n_mine else n_mine} of them yours.</div>')
        feature = f"""<div class="card feat{'' if right else ' solo'}">
<div class="l"><div class="when">Latest, {long_date(latest['held_on'] or latest['created'])}, {fmt_minutes(latest['duration'])}</div>
<h3><a href="/meeting/{latest['id']}">{esc(latest['title'] or latest['source_name'])}</a></h3>
{speaker_ribbon(latest['id'], 'big' + (' draw' if fresh else ''))}
<div class="rlegend">{ribbon_legend(latest['id'])}</div>
<p class="lede">{esc(latest['headline'] or summary_snippet(latest, 200))}</p>
<div><a class="btn primary" href="/meeting/{latest['id']}">Read the brief</a></div></div>
{f'<div class="r">{right}</div>' if right else ''}
</div>"""

    # ---- older meetings: rows whose ribbons show their shape ----
    groups = {}
    for m in done[1:]:
        ws = week_start(m["held_on"] or m["created"])
        groups.setdefault(ws, []).append(m)
    rows = []
    for ws in sorted([g for g in groups if g], reverse=True):
        rows.append(f'<div class="wk">{week_label(ws.isoformat())}</div>')
        for m in groups[ws]:
            n = open_count(m["id"])
            rows.append(
                f'<a class="li" href="/meeting/{m["id"]}"><div class="t">{esc(m["title"] or m["source_name"])}'
                f'<small>{esc(summary_snippet(m, 110))}</small></div>'
                f'<span class="hide">{speaker_ribbon(m["id"])}</span>'
                f'<span class="meta">{f"<span class=\'chip\'>{n} open</span> " if n else ""}'
                f'{day_label(m["held_on"] or m["created"])}</span></a>')
    list_html = f'<div class="card mlist">{"".join(rows)}</div>' if rows else ""

    queue_html = ""
    working = next((m for m in meetings if m["status"] == "working"), None)
    if inbox_names or working:
        current = (f"Processing <b>{esc(working['title'] or working['source_name'])}</b>"
                   if working else "The next recording starts shortly")
        more = f", {len(inbox_names)} more waiting" if inbox_names else ""
        queue_html = f'<div class="queuebar"><span class="dot"></span>{current}{more}</div>'

    person = store.user_by_id(user_id)
    first = ((person or {}).get("name") or "").split(" ")[0]
    hello = f"{greeting()}, {esc(first)}" if first else greeting()
    words = ["No", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine"]
    n_word = words[n_week] if n_week < len(words) else str(n_week)
    lead = f"{n_word} meeting{'s' if n_week != 1 else ''} this week."
    if needs:
        lead += f" {words[len(needs)]} thing{'s are' if len(needs) != 1 else ' is'} waiting for you."
    else:
        lead += " Nothing is waiting for you."
    body = f"""{notice}
<div class="hero"><div><h1>{hello}</h1><div class="lead">{lead}</div></div></div>
{queue_html}{needs_html}{feature}{list_html}"""
    return page_shell(body, nav="home", title="Today")


def page_tasks(f="mine"):
    actions = store.open_actions()
    open_all = [a for a in actions if not a["done"]]
    done_all = [a for a in actions if a["done"]]
    mine = [a for a in open_all if is_mine(a["owner"])]
    waiting = [a for a in open_all if not is_mine(a["owner"])]
    overdue = [a for a in open_all if a["overdue"]]
    dismissed = store.one(
        "select count(*) c from action_items a join meetings m on m.id=a.meeting_id"
        " where m.user_id=? and a.dismissed=1", (_uid(),))["c"]

    if f == "open":
        f = "mine"
    if f == "waiting":
        items, empty_title = waiting, "Nothing waiting on anyone"
    elif f == "done":
        items, empty_title = done_all, "Nothing done yet"
    elif f == "all":
        items, empty_title = open_all, "Nothing open"
    elif f == "overdue":
        items, empty_title = overdue, "Nothing overdue"
    else:
        f = "mine"
        items, empty_title = mine, "You are clear"

    def task_row(a):
        owner_name = (a["owner"] or "").strip()
        mine_task = is_mine(owner_name)
        due = ""
        if a["due"]:
            due = f"<span class='chip {'bad' if a['overdue'] else ''}'>due {short_date(a['due'])}</span>"
        owner = ""
        if owner_name and not mine_task:
            owner = (f"<button class='ownerchip' data-owner=\"{esc(owner_name)}\" title='Click to rename'>"
                     f"{avatar(owner_name, 'sm')} {esc(owner_name)}</button>")
        due_input = dismiss_btn = ""
        if not a["done"]:
            due_input = (f"<input class='dueinput' type='date' value='{esc(a['due'])}'"
                         f" data-act-due='{a['id']}' title='Set a due date' aria-label='Due date'>")
            dismiss_btn = (f"<button class='notask' data-dismiss='{a['id']}'"
                           f" title='Remove this from tasks for good'>Not a task</button>")
        strike = " strike" if a["done"] else ""
        meta = f"<span class='taskmeta'>{owner}</span>" if owner else ""
        return (f"<div class='task{' done' if a['done'] else ''}'>"
                f"<button class='cbx {'on' if a['done'] else ''}' data-act='{a['id']}'"
                f" aria-label='{'Reopen' if a['done'] else 'Mark done'}'>{'✓' if a['done'] else ''}</button>"
                f"<div class='tt'><span class='tasktext{strike}'>{decorate(a['task'], [owner_name] if owner_name else [])}</span>"
                f"{meta}</div>"
                f"<div class='taskright'>{due}{due_input}{dismiss_btn}</div></div>")

    buckets = {}
    for a in items:
        key, label = due_bucket(a)
        buckets.setdefault((key, label), []).append(a)
    order = ["overdue", "today", "week", "later", "none", "done"]
    sections = []
    for key in order:
        match = next((k for k in buckets if k[0] == key), None)
        if not match:
            continue
        group = sorted(buckets[match], key=lambda a: (a["due"] or "9999-99-99", a["id"]))
        label = match[1]
        # Within a bucket, gather tasks under the meeting they came from, newest meeting first.
        by_meeting = {}
        for a in group:
            by_meeting.setdefault(a["meeting_id"], []).append(a)
        def meeting_when(mid_):
            first_ = by_meeting[mid_][0]
            return (first_.get("held_on") or first_.get("created") or "")
        rows = []
        for mid_ in sorted(by_meeting, key=lambda k: (meeting_when(k), k), reverse=True):
            head = by_meeting[mid_][0]
            rows.append(f"<a class='mgroup' href='/meeting/{mid_}'>{esc(head['title'] or head['source_name'])}"
                        f"<span>{short_date(meeting_when(mid_))}</span></a>")
            rows.extend(task_row(a) for a in by_meeting[mid_])
        sections.append(f"<div class='wk{" hot" if key == "overdue" else ""}'>{esc(label)}</div>{''.join(rows)}")

    tabs = [("mine", f"Mine · {len(mine)}"), ("waiting", f"Waiting on others · {len(waiting)}"),
            ("done", f"Done · {len(done_all)}"), ("overdue", f"Overdue · {len(overdue)}")]
    chips = "".join(
        f"<a class='segbtn {'on' if k == f else ''}' href='/tasks?f={k}'>{esc(label)}</a>"
        for k, label in tabs)
    if not sections:
        sections.append(empty_state("✓", empty_title,
                                    "Drop a recording in the Inbox and Huddle will find the actions."))

    digest = ""
    if _uid() == store.owner_id():
        digest = ("<form method='post' action='/digest' style='margin:0'>"
                  "<button class='btn'>Write this week's digest</button></form>")
    body = (f"<div class='mhead'><div><h1>Tasks</h1>"
            f"<div class='sub'>{len(mine)} yours, {len(waiting)} waiting on others"
            f"{f', {dismissed} dismissed' if dismissed else ''}.</div></div>{digest}</div>"
            f"<div class='seg tabs' style='margin:14px 0'>{chips}</div>"
            f"<div class='card mlist'>{''.join(sections)}</div>")
    return page_shell(body, nav="tasks", title="Tasks")



STOP = {"what", "did", "we", "the", "about", "was", "were", "have", "has", "who", "when",
        "where", "why", "how", "and", "for", "with", "that", "this", "from", "our", "you",
        "your", "they", "them", "there", "their", "are", "is", "to", "of", "in", "on", "it",
        "be", "any", "can", "should", "would", "could", "do", "does", "say", "said", "tell",
        "me", "us", "my", "i", "a", "an", "at", "by", "or", "not", "no", "yes", "get", "got"}


def question_keywords(q):
    words = re.findall(r"[a-zA-Z0-9]+", q.lower())
    return [w for w in words if len(w) > 2 and w not in STOP][:8]


def ask_search(q, limit=30):
    """Find transcript lines matching any keyword, ranked by how many keywords hit."""
    kws = question_keywords(q)
    if not kws:
        return []
    clauses = " or ".join(["l.text like ?"] * len(kws))
    user_id = _uid()
    rows = store.all_rows(
        f"select m.id, m.title, l.start, l.text from transcript_lines l"
        f" join meetings m on m.id = l.meeting_id"
        f" where ({clauses}) and m.status='done' and m.user_id=? order by m.id desc limit 400",
        tuple(f"%{k}%" for k in kws) + (user_id,))
    scored = []
    for r in rows:
        low = r["text"].lower()
        score = sum(1 for k in kws if k in low)
        scored.append((score, r))
    scored.sort(key=lambda x: -x[0])
    return [r for _, r in scored[:limit]]


def _keyword_excerpts(q):
    """Last-resort retrieval when the semantic index is not available."""
    rows = ask_search(q)
    excerpts, seen_mids = [], set()
    for r in rows:
        title = r["title"] or "Meeting"
        if r["id"] in seen_mids:
            group = next((e for e in excerpts if e["mid"] == r["id"]), None)
            if group and len(group["lines"]) < 4:
                group["lines"].append(f"[{transcribe.format_ts(r['start'])}] {r['text']}")
            continue
        seen_mids.add(r["id"])
        if len(excerpts) >= 3:
            break
        excerpts.append({"mid": r["id"], "title": title,
                         "lines": [f"[{transcribe.format_ts(r['start'])}] {r['text']}"]})
    blocks = [f"=== {e['title']} ===\n" + "\n".join(e["lines"]) for e in excerpts]
    return blocks, excerpts


def _title_index(user_id):
    out = {}
    for r in store.all_rows(
            "select id, title from meetings where user_id=? and status='done'", (user_id,)):
        title = re.sub(r"\s+", " ", (r["title"] or "").strip()).lower()
        if title:
            out[title] = r["id"]
    return out


def _lookup_title(raw, index):
    title = re.sub(r"\s+", " ", html.unescape(raw or "").strip()).lower()
    title = title.replace("–", "-").replace("—", "-")
    if not title:
        return None
    if title in index:
        return index[title]
    if len(title) < 8:
        return None
    matches = []
    for known, mid in index.items():
        known = known.replace("–", "-").replace("—", "-")
        if title in known or known in title:
            matches.append(mid)
    return matches[0] if len(matches) == 1 else None


def _ts_seconds(text):
    mo = re.search(r"(\d{1,2}):(\d{2}):(\d{2})", text or "")
    if not mo:
        return None
    return int(mo.group(1)) * 3600 + int(mo.group(2)) * 60 + int(mo.group(3))


def _answer_html(text, index, default_mid=None):
    """Render prose with numbered citations. Returns (html, sources)."""
    stamp = r"\d{1,2}:\d{2}:\d{2}(?:\s*[;–—-]\s*\d{1,2}:\d{2}:\d{2})*"
    sources = []
    seen = {}

    def add_source(mid, title, tail):
        key = (mid, (tail or "").strip())
        if key in seen:
            return seen[key]
        n = len(sources) + 1
        sources.append({"n": n, "meeting_id": mid, "title": title,
                        "ts": (tail or "").strip(), "sec": _ts_seconds(tail)})
        seen[key] = n
        return n

    out = []
    for part in re.split(r"(\[[^\[\]]{2,160}\])", text or ""):
        if len(part) > 2 and part.startswith("[") and part.endswith("]"):
            inner = html.unescape(part[1:-1]).strip()
            mo = re.match(rf"^(.*?)(?:,\s*({stamp}))?$", inner, re.S)
            title = (mo.group(1) if mo else inner).strip()
            tail = ((mo.group(2) or "") if mo else "").strip()
            mid = _lookup_title(title, index)
            if not mid and re.fullmatch(rf"[\d:;,\s–—-]+", inner) and default_mid:
                mid, title, tail = default_mid, "", inner
            if mid:
                n = add_source(mid, title, tail)
                sec = _ts_seconds(tail)
                href = f"/meeting/{mid}" + (f"?t={sec}" if sec is not None else "")
                out.append(f"<sup class='c'><a href='{href}' title='Open source'>{n}</a></sup>")
                continue
        out.append(decorate(part))
    return "".join(out), sources


def sources_html(sources):
    if not sources:
        return ""
    rows = []
    for s in sources:
        mid = s["meeting_id"]
        title = s.get("title") or ""
        if not title:
            row = store.one("select title from meetings where id=?", (mid,))
            title = (row or {}).get("title") or "Meeting"
        quote = ""
        if s.get("sec") is not None:
            line = store.one(
                "select text from transcript_lines where meeting_id=? and start<=?"
                " order by start desc limit 1", (mid, s["sec"]))
            quote = (line or {}).get("text") or ""
        if not quote:
            row = store.one("select headline, summary from meetings where id=?", (mid,))
            quote = plain((row or {}).get("headline") or (row or {}).get("summary") or "")[:110]
        play = ""
        if s.get("sec") is not None and WATCHER.recording_path(mid):
            play = (f"<button class='mini' data-play-mid='{mid}' data-play-t='{s['sec']}'"
                    f" title='Play this moment'>▶</button>")
        ts = f" · <span class='mono'>{esc(s['ts'])}</span>" if s.get("ts") else ""
        rows.append(f"<div class='src'><span class='n'>{s['n']}</span>"
                    f"<div><b>{esc(title)}{ts}</b><q>{esc(quote[:120])}</q></div>{play}</div>")
    return f"<div class='srcs'>{''.join(rows)}</div>"


def _sources_note(sources):
    meetings = {x.get("meeting_id") for x in sources if x.get("meeting_id")}
    moments = len([x for x in sources if x.get("sec") is not None])
    if not meetings:
        return ""
    text = f"From {len(meetings)} meeting{'s' if len(meetings) != 1 else ''}"
    if moments:
        text += f", {moments} moment{'s' if moments != 1 else ''} you can play"
    return text + "."


def page_ask(qs):
    q = (qs.get("q", [""])[0] or "").strip()
    scope = (qs.get("scope", ["all"])[0] or "all").strip()
    history = []
    for h in store.recent_questions(_uid(), 20):  # near-duplicates read as clutter
        key = re.sub(r"[^a-z0-9 ]", "", h.lower()).strip()
        key = re.sub(r"\bprovided?\b", "give", key)
        for n in my_names():
            key = re.sub(rf"\bto {re.escape(n)}\b", "", key)
        key = re.sub(r"\b(during the interview|me)\b", "", key)
        key = " ".join(key.split())
        if key and all(k != key for k, _ in history):
            history.append((key, h))
    history = [h for _, h in history][:6]
    suggestions = [
        "What did we decide about the SOW?",
        "Who owns the onboarding work?",
        "What risks were raised this week?",
        "Summarise the last interview",
    ]

    if not q:
        sug = "".join(f"<a href='/ask?q={urllib.parse.quote(s)}'>{esc(s)}</a>" for s in suggestions)
        recent = ""
        if history:
            recent = ("<div class='recent'><b>Recent</b>" + "".join(
                f"<a class='chip' href='/ask?q={urllib.parse.quote(h)}'>{esc(h)}</a>"
                for h in history) + "</div>")
        body = (f"<div class='askhero'><h1>Ask Huddle</h1>"
                f"<p class='sub'>Answers come only from your meetings, with numbered sources. "
                f"Search understands meaning, not just exact words.</p>"
                f"<form action='/ask' method='get' class='qbox card'>"
                f"<input type='search' name='q' placeholder='Ask about any meeting…' autofocus>"
                f"<button class='pbtn' type='submit' title='Ask'>↑</button></form>"
                f"<div class='sugg'>{sug}</div>{recent}</div>")
        return page_shell(body, nav="ask", title="Ask Huddle")

    store.add_question(q, _uid())
    filters = retrieval.parse_filters(q, _uid())
    person = filters.get("person")
    scopes = [("all", "All meetings"), ("interview", "Interviews"), ("30d", "Last 30 days")]
    if person:
        scopes.append((f"person:{person}", f"With {person}"))

    def scope_href(key):
        params = {"q": q}
        if key != "all":
            params["scope"] = key
        return "/ask?" + urllib.parse.urlencode(params)
    scope_html = "".join(
        f"<a class='scope{' on' if key == scope else ''}' href='{esc(scope_href(key))}'>{esc(label)}</a>"
        for key, label in scopes)

    def hist_href(text):
        return "/ask?" + urllib.parse.urlencode({"q": text})
    hist_html = "".join(
        f"<a href='{esc(hist_href(h))}' class='{'on' if h == q else ''}'>{esc(h)}</a>"
        for h in history)

    chat = []
    result, excerpts, source_hits, note = None, [], [], ""
    try:
        result = retrieval.search(q, _uid(), scope=scope)
        excerpts = result.get("excerpts") or []
    except Exception as exc:  # noqa: BLE001
        log.warning("semantic search failed, using keyword fallback: %s", exc)
    if not excerpts and not summarize.llm_ready():
        chat.append("<div class='bubble a'>The OpenCode service is not reachable right now, "
                    "so Huddle cannot write an answer. Start OpenCode and ask again.</div>")
    else:
        if not excerpts:
            blocks, fallback = _keyword_excerpts(q)
            excerpts = blocks
            source_hits = [{"meeting_id": e["mid"], "title": e["title"]} for e in fallback]
            if blocks:
                note = "The semantic index was not ready, so this answer used keyword search."
        else:
            seen = set()
            for hit in result.get("hits") or []:
                if hit["meeting_id"] not in seen:
                    seen.add(hit["meeting_id"])
                    source_hits.append(hit)
            if result.get("scope") == "strict":
                note = "No meeting matched that scope."
            elif result.get("relaxed"):
                note = "No meeting matched that date or person filter, so I searched the whole library."

        if not excerpts:
            extra = " within that scope" if scope != "all" else ""
            chat.append(f"<div class='bubble a'>I could not find anything about that in your meetings{extra}. "
                        "Try different wording, remove the scope, or use Search.</div>")
        else:
            try:
                ans = summarize.answer(q, excerpts, ((store.user_by_id(_uid()) or {}).get("name") or ""))
            except Exception as exc:  # noqa: BLE001
                ans = f"The model call failed: {exc}"
            if not (ans or "").strip():
                ans = "The model returned an empty answer. Try rephrasing the question."
            index = _title_index(_uid())
            source_ids = {h["meeting_id"] for h in source_hits}
            default_mid = next(iter(source_ids)) if len(source_ids) == 1 else None
            text, sources = _answer_html(ans, index, default_mid)
            if not sources:
                srcs = []
                for i, h in enumerate({h["meeting_id"]: h for h in source_hits}.values()):
                    sec = int(h["start_ts"]) if h.get("start_ts") else None
                    srcs.append({"n": i + 1, "meeting_id": h["meeting_id"], "title": h["title"],
                                 "ts": transcribe.format_ts(sec) if sec is not None else "",
                                 "sec": sec})
                sources = srcs[:3]
            meta = ""
            if result and result.get("indexed"):
                meta = (f"<div class='sub' style='margin-top:10px'>"
                        f"{esc(note) + ' ' if note else ''}"
                        f"{_sources_note(sources)}</div>")
            elif note:
                meta = f"<div class='sub' style='margin-top:10px'>{esc(note)}</div>"
            chat.append(f"<div class='card ans'>{text}{sources_html(sources)}{meta}</div>")

    follow = [
        f"<a class='chip' href='{esc(hist_href('What questions were asked?'))}'>What did they ask about?</a>",
        f"<a class='chip' href='{esc(hist_href('What did I commit to?'))}'>What did I commit to?</a>",
    ]
    if person:
        follow.append(f"<a class='chip' href='{person_url(person)}'>Prep for {esc(person)}</a>")
    body = f"""
<div class="askg">
 <aside class="hist"><b>Recent questions</b>{hist_html}</aside>
 <div class="askmain">
  <form action="/ask" method="get" class="card qbox">
   <input type="search" name="q" value="{esc(q)}" aria-label="Question">
   <button class="pbtn" type="submit" title="Ask">↑</button></form>
  <div class="scope">{scope_html}</div>
  {''.join(chat)}
  <div class="follow">{''.join(follow)}</div>
 </div>
</div>"""
    return page_shell(body, nav="ask", title="Ask Huddle")


def page_search(qs):
    q = (qs.get("q", [""])[0] or "").strip()
    kind = (qs.get("kind", ["all"])[0] or "all")
    kinds = [("all", "Everything"), ("transcripts", "Transcripts"), ("decisions", "Decisions"),
             ("questions", "Questions"), ("actions", "Action items")]
    chips = "".join(f"<a class='chip {'on' if k == kind else ''}' href=\"/search?q={esc(q)}&kind={k}\">{label}</a> "
                    for k, label in kinds)
    body = (f"<div class='pagehead'><h1>Search</h1></div>"
            f"<form action='/search' method='get' class='askbar' style='position:static;max-width:none;margin:0 0 12px'>"
            f"<input type='search' name='q' placeholder='Search everything…' value=\"{esc(q)}\">"
            f"<input type='hidden' name='kind' value=\"{esc(kind)}\">"
            f"<button class='pbtn' type='submit'>⌕</button></form>"
            f"<div class='row' style='margin:0 0 6px'>{chips}</div>")
    if q:
        hits = store.search(q, kind)
        if hits:
            body += "".join(
                f"<div class='mcard' style='min-height:0;margin:10px 0' onclick=\"location.href='/meeting/{h['id']}'\">"
                f"<div class='t'>{esc(h['title']) or 'Meeting'} <span class='chip'>{h['kind']}</span></div>"
                f"<p>…{esc(plain(h['snippet']))}…</p>"
                f"<div class='foot'><span>{esc(h['created'][:16])}</span></div></div>" for h in hits)
        else:
            body += empty_state("⌕", "Nothing found",
                                "Search looks inside transcripts, decisions, questions, and action items.")
    else:
        body += empty_state("⌕", "Search your meetings",
                            "Type a name, a topic, or a decision. Results show the matching line and link to its moment.")
    return page_shell(body, nav="search", title="Search")


def page_meeting(mid):
    m = store.one("select * from meetings where id=? and user_id=?", (mid, _uid()))
    if not m:
        raise NotFound(page_shell("<div class='empty'><b>That meeting is gone.</b></div>", nav="home", title="Meeting"))
    acts = store.all_rows("select * from action_items where meeting_id=? and dismissed=0 order by position", (mid,))
    lines = store.all_rows("select * from transcript_lines where meeting_id=? order by position", (mid,))
    events = store.all_rows("select * from events where meeting_id=? order by id", (mid,))
    decisions = json.loads(m["decisions"] or "[]")
    questions = json.loads(m["open_questions"] or "[]")
    topics = json.loads(m["topics"] or "[]")
    insights = json.loads(m["insights"]) if m["insights"] else []
    notes = json.loads(m["detailed_notes"]) if m["detailed_notes"] else []
    profiles = json.loads(m["speaker_profiles"]) if m["speaker_profiles"] else []
    quotes = json.loads(m["quotes"]) if m["quotes"] else []
    headline = m["headline"] or ""
    topic_list = [t for t in store.get_setting("topics", "").split(",") if t.strip()]
    people = people_for(mid)
    can_play = WATCHER.recording_path(mid) is not None
    open_acts = [a for a in acts if not a["done"]]

    talk = {}
    for l in lines:
        if l["speaker"]:
            talk[l["speaker"]] = talk.get(l["speaker"], 0.0) + max(0.0, (l["end"] or 0) - (l["start"] or 0))
    total_talk = sum(talk.values())
    talk_html = ""
    if total_talk > 10:
        bars = "".join(
            f"<div class='talk'>{avatar(spk)}<span style='min-width:104px'>{esc(spk)}</span>"
            f"<div class='bar'><i style='width:{int(100 * secs / total_talk)}%'></i></div>"
            f"<span class='muted' style='font-variant-numeric:tabular-nums'>{int(100 * secs / total_talk)}%</span></div>"
            for spk, secs in sorted(talk.items(), key=lambda kv: -kv[1]))
        talk_html = f"<div class='pane'><h3>Talk time</h3>{bars}</div>"

    profiles_html = ""
    if profiles:
        cards = []
        for p in profiles:
            pats = "".join(f"<li>{esc(x)}</li>" for x in p.get("patterns") or [])
            cards.append(
                f"<div class='spcard'><div class='row' style='gap:8px'>{avatar(p.get('speaker'), 'lg')}"
                f"<span class='name'>{esc(p.get('speaker'))}</span>"
                + (f"<span class='chip'>{esc(p.get('mood'))}</span>" if p.get("mood") else "")
                + "</div>"
                + (f"<div class='def'><span>Tone</span><span>{esc(p.get('tone'))}</span></div>" if p.get("tone") else "")
                + (f"<div class='def'><span>Demeanour</span><span>{esc(p.get('demeanour'))}</span></div>" if p.get("demeanour") else "")
                + (f"<div class='def'><span>Style</span><span>{esc(p.get('style'))}</span></div>" if p.get("style") else "")
                + (f"<ul class='notes' style='margin:8px 0 0'>{pats}</ul>" if pats else "")
                + (f"<blockquote class='quote'>{esc(p.get('evidence'))}</blockquote>" if p.get("evidence") else "")
                + "</div>")
        profiles_html = ("<div class='pane'><h3>Speaker style &amp; tone</h3>"
                         "<p class='sub' style='margin:-4px 0 10px'>Inferred from how each person speaks — "
                         "word choice, rhythm, question patterns, mood cues.</p>"
                         + "".join(cards) + "</div>")

    def tline_html(l):
        spk = esc(l["speaker"])
        chip = (f"<button class='spk' data-speaker=\"{spk}\" title='Click to rename'>{avatar(l['speaker'])}</button> "
                if spk else "")
        text = esc(l["text"])
        for topic in topic_list:
            text = re.sub(rf"\b({re.escape(topic.strip())})\b", r"<mark>\1</mark>", text, flags=re.I)
        tools = ("<span class='tools'><button class='clipbtn' title='Cut a clip: click ✂ on the first line, then on the last'>✂</button>"
                 "<button class='copybtn' title='Copy line'>¶</button></span>") if can_play else ""
        return (f"<div class='trow' data-start='{l['start']:.2f}'>"
                f"<span class='ts'>{esc(transcribe.format_ts(l['start']))}</span>{chip}"
                f"<span class='txt' data-raw=\"{esc(l['text'])}\">{text}</span>{tools}</div>")
    transcript_html = "".join(tline_html(l) for l in lines)
    if not transcript_html and m["transcript_text"]:
        transcript_html = f"<pre class='transcript'>{esc(m['transcript_text'])}</pre>"

    when = long_date(m.get("held_on") or m["created"])
    meta_bits = [esc(when) if (m.get("held_on") or "").strip()
                 else f"<span title='Processed {esc(m['created'][:16])}. Set the real date under Details.'>{esc(when)}</span>"]
    if m["duration"]:
        meta_bits.append(f"{int(m['duration']//60)} minutes")
    if m["language"] and (m["language"] or "").lower() != "en":
        meta_bits.append(esc(lang_name(m["language"])))
    style_now = (m.get("summary_style") or "").strip()
    if style_now:
        meta_bits.append(esc(summarize.STYLE_LABELS.get(style_now, style_now).lower()))
    meta_html = ", ".join(meta_bits)
    topics_html = "".join(f"<span class='chip'>{esc(t)}</span>" for t in topics)

    clips = WATCHER.clips_for(mid)
    clips_html = ""
    if clips:
        clips_html = ("<div class='pane'><h3>Clips</h3>" + "".join(
            f"<audio controls preload='none' src='/clip/{esc(m['folder'])}/{esc(c)}'></audio> "
            f"<small class='muted'>{esc(c)}</small>" for c in clips) + "</div>")

    if (m.get("held_on") or "").strip():
        held_val = esc(m["held_on"][:10])
    else:
        held_val = ""
    style_opts = "<option value=''>Same as Settings</option>" + "".join(
        f"<option value='{k}'{' selected' if k == style_now else ''}>{esc(label)}</option>"
        for k, label in summarize.STYLE_LABELS.items())
    record_html = (
        f"<div class='pane'><h3>Record</h3>"
        f"<form method='post' action='/meeting/{mid}/held' class='row'>"
        f"<label class='field' for='held_on'>Date it was held</label>"
        f"<input id='held_on' type='date' name='held_on' value='{held_val}'>"
        f"<button class='btn mini'>Save date</button></form>"
        f"<form method='post' action='/meeting/{mid}/style' class='row' style='margin-top:10px'>"
        f"<label class='field' for='mstyle'>Summary template</label>"
        f"<select id='mstyle' name='style' class='wide'>{style_opts}</select>"
        f"<button class='btn mini' name='run' value=''>Save</button>"
        f"<button class='btn mini' name='run' value='1'>Save and re-summarize</button></form></div>")

    series = store.series_for_meeting(mid)
    all_series = store.all_series()
    series_chips = "".join(
        f"<span class='chip series'>{esc(s['name'])}"
        f"<form method='post' action='/meeting/{mid}/series/{s['id']}/remove' style='display:inline;margin:0'>"
        f"<button class='chipx' title='Remove from series'>×</button></form></span>" for s in series)
    series_opts = "".join(f"<option value='{esc(s['name'])}'>" for s in all_series)
    series_html = (f"<div class='pane'><h3>Series</h3>"
                   f"<div class='row'>{series_chips or '<span class=sub>Not linked to a series.</span>'}</div>"
                   f"<form method='post' action='/meeting/{mid}/series' class='row' style='margin-top:10px'>"
                   f"<input name='name' list='seriesopts' class='wide' placeholder='Interview loop, weekly 1:1…'>"
                   f"<datalist id='seriesopts'>{series_opts}</datalist>"
                   f"<button class='btn mini'>Add to series</button></form>"
                   f"<p class='sub' style='margin:8px 0 0'>Link related conversations — an interview loop, a recurring 1:1, a project.</p></div>")

    suggestions = json.loads(m["speaker_suggestions"] or "[]") if m["speaker_suggestions"] else []
    labels = {l["speaker"] for l in lines}
    suggestions = [s for s in suggestions if s.get("speaker") in labels]
    banner = ""
    first_sug = None
    if m["status"] == "done" and suggestions:
        first_sug = suggestions[0]
        start = store.one("select start from transcript_lines where meeting_id=? and speaker=?"
                          " order by position limit 1", (mid, first_sug.get("speaker"))) or {"start": 0}
        q = heard_quote(mid, first_sug.get("speaker"), first_sug.get("name"))
        hear_at = q[1] if q else float(start["start"] or 0)
        hear = (f"<button class='btn mini' data-hear-mid='{mid}' data-hear-t='{hear_at:.2f}'>▶ Hear them</button>"
                if can_play else "")
        evidence = (f"Probably {esc(first_sug.get('name'))}. Someone says “{esc(q[0])}”." if q
                    else f"Probably {esc(first_sug.get('name'))}.")
        banner = (f"<div class='namebanner'>{avatar(first_sug.get('speaker'), 'lg')}"
                  f"<span class='nbtext'><b>Who is {esc(first_sug.get('speaker'))}?</b> {evidence}</span>"
                  f"<span class='nbact'>{hear}"
                  f"<form method='post' action='/meeting/{mid}/apply-suggestion' style='margin:0'>"
                  f"<input type='hidden' name='speaker' value='{esc(first_sug.get('speaker'))}'>"
                  f"<input type='hidden' name='name' value='{esc(first_sug.get('name'))}'>"
                  f"<button class='btn mini primary'>It's {esc(first_sug.get('name'))}</button></form>"
                  f"<button class='btn mini' data-rename-speaker=\"{esc(first_sug.get('speaker'))}\">Someone else</button></span></div>")
    elif m["status"] == "done" and can_play:
        unnamed = next((l["speaker"] for l in lines
                        if (l["speaker"] or "").startswith("Speaker")), None)
        if unnamed:
            start = store.one("select start from transcript_lines where meeting_id=? and speaker=?"
                              " order by position limit 1", (mid, unnamed)) or {"start": 0}
            banner = (f"<div class='namebanner'><span class='av lg'>?</span>"
                      f"<span class='nbtext'><b>Who is {esc(unnamed)}?</b> Name them once and it applies everywhere.</span>"
                      f"<span class='nbact'><button class='btn mini' data-hear-mid='{mid}' data-hear-t='{float(start['start'] or 0):.2f}'>▶ Hear 5s</button>"
                      f"<button class='btn mini primary' data-rename-speaker=\"{esc(unnamed)}\">Name them</button></span></div>")

    suggest_html = ""
    remaining = [s for s in suggestions if not first_sug or s is not first_sug]
    if remaining:
        chips = []
        for sug in remaining:
            chips.append(
                f"<div class='act'><span class='chip'>{esc(sug.get('confidence', 'medium'))}</span>"
                f"<span>{avatar(sug.get('name'))} <b>{esc(sug.get('name'))}</b> — heard as "
                f"<span class='muted'>{esc(sug.get('speaker'))}</span>"
                + (f" <span class='sub'>· {esc(sug.get('reason'))}</span>" if sug.get("reason") else "")
                + f"</span><form method='post' action='/meeting/{mid}/apply-suggestion' style='margin-left:auto'>"
                f"<input type='hidden' name='speaker' value='{esc(sug.get('speaker'))}'>"
                f"<input type='hidden' name='name' value='{esc(sug.get('name'))}'>"
                f"<button class='btn mini primary'>Apply</button></form></div>")
        suggest_html = ("<div class='pane'><h3>Other likely speakers</h3>"
                        "<p class='sub' style='margin:-4px 0 8px'>Inferred from how people address each other.</p>"
                        + "".join(chips) + "</div>")

    legend = ""
    if lines:
        seen = []
        for l in lines:
            if l["speaker"] and l["speaker"] not in seen:
                seen.append(l["speaker"])
        legend_html = "".join(
            f"<button class='spk legend' data-speaker=\"{esc(sp)}\">{avatar(sp, 'sm')} {esc(sp)}</button>"
            for sp in seen[:6])
        legend = f"<div class='tr-legend'>{legend_html}</div>"

    polish_btn = ""
    if m["status"] == "done" and lines:
        if m["transcript_raw"]:
            polish_btn = (f"<form method='post' action='/meeting/{mid}/unpolish' style='margin:0'>"
                          f"<button class='btn mini' title='Restore the unpolished transcript'>Restore raw</button></form>")
        else:
            polish_btn = (f"<form method='post' action='/meeting/{mid}/polish' style='margin:0'>"
                          f"<button class='btn mini' title='Fix ASR errors with the language model'>Polish</button></form>")

    player = ""
    if can_play:
        peaks_file = os.path.join(ROOT, "media", "peaks", f"{mid}.json")
        peaks = []
        if os.path.isfile(peaks_file):
            try:
                peaks = json.load(open(peaks_file))
            except Exception:
                peaks = []
        if not peaks:
            try:
                peaks = transcribe.make_peaks(WATCHER.recording_path(mid))
                os.makedirs(os.path.dirname(peaks_file), exist_ok=True)
                with open(peaks_file, "w") as f:
                    json.dump(peaks, f)
            except Exception as exc:
                log.warning("peaks (lazy) failed: %s", exc)
                peaks = [0.5] * 160
        runs = speaker_segments(mid)
        total = float(m["duration"] or (runs[-1][2] if runs else 0) or 0)
        def spk_at(t, _i=[0]):
            while _i[0] < len(runs) - 1 and t >= runs[_i[0]][2]:
                _i[0] += 1
            if runs and runs[_i[0]][1] - 2 <= t <= runs[_i[0]][2] + 2:
                return sp_class(runs[_i[0]][0])
            return "quiet"
        n_peaks = max(1, len(peaks))
        wave = "".join(
            f"<i class='{spk_at(total * i / n_peaks) if total else 'quiet'}' style='height:{max(12, int(p * 100))}%'></i>"
            for i, p in enumerate(peaks))
        player = (f"<div class='player' data-mid='{mid}'>"
                  f"<button class='pbtn' id='pp' title='Play/pause'>▶</button>"
                  f"<button class='pbtn sec' data-skip='-15' title='Back 15s'>↺</button>"
                  f"<span class='tl' id='cur'>0:00</span>"
                  f"<div class='wave spk' id='wave'>{wave}</div>"
                  f"<span class='tl' id='dur'>—</span>"
                  f"<button class='pbtn sec' data-skip='15' title='Forward 15s'>↗</button>"
                  f"<button class='speed' id='spd'>1×</button></div>"
                  f"<audio id='player' src='/recording/{mid}' preload='metadata'></audio>")

    events_html = ""
    if events:
        ev = "".join(f"<div class='evline'><span>{esc(e['created'][11:16])}</span>"
                     f"<span>{esc(e['text'])}</span></div>" for e in events)
        events_html = (f"<div class='pane'><details class='more'><summary>Processing history</summary>"
                       f"<div class='evs' style='margin-top:10px'>{ev}</div></details></div>")

    if m["status"] in ("working", "queued", "error"):
        timeline = "".join(
            f"<div class='evline'><span>{esc(e['created'][11:16])}</span><span>{esc(e['text'])}</span></div>"
            for e in events[-6:])
        left = (f"<div class='card mpane'><div class='pane'><h3>Processing — {esc(m['detail'] or m['status'])}</h3>"
                + ("<div class='sk' style='width:90%'></div><div class='sk' style='width:70%'></div>"
                   "<div class='sk' style='width:80%'></div><div class='sk' style='width:55%'></div>"
                   if m["status"] == "working" else "")
                + (f"<div class='notice'>{esc(m['error'])}</div>" if m["error"] else "")
                + (f"<form method='post' action='/meeting/{mid}/retry' style='margin:10px 0'>"
                   f"<button class='btn primary'>Retry this recording</button></form>" if m["status"] == "error" else "")
                + f"<div class='evs'>{timeline}</div></div></div>")
        right_head = "<h3>Transcript</h3>"
        tr_class = "tr"
    else:
        act_html = "".join(
            f"<div class='act'><span class='cbx {'on' if a['done'] else ''}' data-act='{a['id']}'>{'✓' if a['done'] else ''}</span>"
            f"<span class='atask'><span class=\"{'strike' if a['done'] else ''}\">{decorate(a['task'], people)}</span>"
            + (f"<span class='ameta'>{avatar(a['owner'])} {esc(a['owner'])}</span>" if a["owner"] else "")
            + (f"<span class='chip'>due {esc(a['due'])}</span>" if a["due"] else "")
            + "</span></div>" for a in acts) or "<p class='sub'>No action items were found.</p>"

        notes_html = ""
        if notes:
            items = "".join(f"<li>{decorate(n, people)}</li>" for n in notes)
            if len(notes) > 8:
                notes_html = (f"<div class='sec'>Detailed notes</div><details class='more'>"
                              f"<summary>Show all {len(notes)} points discussed</summary>"
                              f"<ul class='notes' style='margin-top:10px'>{items}</ul></details>")
            else:
                notes_html = f"<div class='sec'>Detailed notes</div><ul class='notes'>{items}</ul>"

        points = insights[:5]
        full = f"<div class='summary' id='brieftext'>{summary_html(m['summary'], people)}</div>"
        brief = (f"<div class='tabpane on' data-pane='brief'>"
                 + (f"<p class='lead'>{decorate(headline, people)}</p>" if headline else "")
                 + (f"<ul class='points'>{''.join(f'<li>{decorate(x, people)}</li>' for x in points)}</ul>" if points else full)
                 + (f"<div class='sec'>Decided</div>{icon_list(decisions[:4], '✓', 'decisions', people)}" if decisions else "")
                 + (f"<details class='more fullbrief'><summary>Read the full brief</summary>{full}</details>" if points else "")
                 + "</div>")
        details_notes = notes_html
        actions = (f"<div class='tabpane' data-pane='actions'>"
                   f"<div class='sec'>Action items <span>{len(open_acts)} open</span></div>{act_html}"
                   + (f"<div class='sec' style='margin-top:14px'>Decisions</div>{icon_list(decisions, '✓', 'decisions', people)}" if decisions else "")
                   + (f"<div class='sec' style='margin-top:14px'>Open questions</div>{icon_list(questions, '?', 'questions', people)}" if questions else "")
                   + f"<div class='row' style='margin-top:16px'><a class='btn primary' href='/meeting/{mid}/followup'>✉ Draft follow-up email</a></div></div>")
        details = (f"<div class='tabpane' data-pane='details'>"
                   + (f"<div class='pane'>{details_notes}</div>" if details_notes else "")
                   + record_html + profiles_html
                   + (f"<div class='pane'><h3>In their words</h3>" + "".join(
                       f"<blockquote class='quote'>{decorate(q, people)}</blockquote>" for q in quotes) + "</div>" if quotes else "")
                   + talk_html + clips_html
                   + (f"<div class='pane'><h3>Topics</h3><div class='row'>{topics_html}</div></div>" if topics else "")
                   + series_html + suggest_html + events_html + "</div>")
        left = (f"<div class='card mpane'><div class='texttabs' id='mtabs' role='tablist'>"
                f"<button class='on' data-tab='brief' role='tab'>Brief</button>"
                f"<button data-tab='actions' role='tab'>Actions{f' <span>{len(open_acts)}</span>' if open_acts else ''}</button>"
                f"<button data-tab='details' role='tab'>Details</button></div>{brief}{actions}{details}</div>")
        right_head = ("<h3>Transcript</h3>"
                      "<input id='tq' type='search' placeholder='Search this transcript'>"
                      "<span id='tcount' class='muted' style='font-size:12px;white-space:nowrap'></span>")
        tr_class = "tr"

    status = "" if m["status"] == "done" else status_chip(m)
    right = (f"<div class='{tr_class}' data-meeting='{mid}'>"
             f"{player}{banner}"
             f"<div class='tr-head'>{right_head}{polish_btn}</div>{legend}"
             f"<div class='tr-body' id='tlines'>{transcript_html or '<p class=sub style=\"padding:12px\">Transcript not ready yet.</p>'}</div></div>")

    menu = (f"<details class='menu'><summary class='btn'>Regenerate ▾</summary><div class='menubody'>"
            f"<form method='post' action='/meeting/{mid}/rebrief'><button class='menuitem'>Rewrite brief</button></form>"
            f"<form method='post' action='/meeting/{mid}/resummarize'><button class='menuitem'>Regenerate summary</button></form>"
            f"<form method='post' action='/meeting/{mid}/rerun'><button class='menuitem'>Transcribe again</button></form>"
            f"</div></details>"
            f"<details class='menu'><summary class='btn iconmenu' title='More actions'>⋯</summary><div class='menubody'>"
            f"<a class='menuitem' href='/meeting/{mid}/followup'>Draft follow-up email</a>"
            f"<form method='post' action='/meeting/{mid}/delete' onsubmit=\"return confirm('Delete this meeting?')\">"
            f"<button class='menuitem danger'>Delete meeting</button></form></div></details>")
    body = f"""
<div class="pagehead mhead">
<div><h1>{esc(m["title"]) or esc(m["source_name"])} <button class="iconbtn" id="titlebtn" title="Rename this meeting">✎</button></h1>
<div class="metabar">{meta_html} {status}</div></div>
<div class="actions"><button class="btn" id="briefcopy" data-copy-target="#brieftext">Copy brief</button>{menu}</div>
</div>
<div class="mgrid"><div class="col">{left}</div>{right}</div>"""
    return page_shell(body, nav="home", title=m["title"] or m["source_name"])


def page_people():
    people = people_list(_uid())
    if not people:
        return page_shell(empty_state("☺", "No people yet",
                                      "People appear here once a transcript has named speakers or tasks."),
                          nav="people", title="People")
    rows = []
    for p in people:
        if p["meetings"]:
            line = (f"{p['meetings']} meeting{'s' if p['meetings'] != 1 else ''}"
                    + (f", last met {long_date(p['last'])}" if p["last"] else ""))
        else:
            line = "Named in tasks, not heard speaking yet"
        owes = (f"<span class='owes'><mark>Owes you {p['open']}</mark></span>" if p["open"]
                else "<span class='owes'></span>")
        rows.append(
            f"<a class='prow' href='{person_url(p['name'])}'>{avatar(p['name'], 'lg')}"
            f"<span class='pn'><b>{esc(p['name'])}</b><small>{esc(line)}</small></span>{owes}</a>")
    body = (f"<div class='mhead'><div><h1>People</h1>"
            f"<div class='sub'>Everyone from your meetings, most recent first.</div></div>"
            f"<div class='actions'><a class='btn' href='/series'>Series</a></div></div>"
            f"<div class='card plist'>{''.join(rows)}</div>")
    return page_shell(body, nav="people", title="People")


def page_person(name):
    name = urllib.parse.unquote(name or "").strip()
    if not name:
        raise NotFound(page_shell("<div class='empty'><b>No person named.</b></div>", nav="people", title="Person"))
    data = person_data(name, _uid())
    if not data["meetings"] and not data["owed"] and not data["mine"]:
        raise NotFound(page_shell(empty_state("☺", f"No record for {name}",
                                              "Once a transcript names them, their meetings and open loops appear here."),
                                  nav="people", title=name))
    last = data["last"] or {}
    prep = prep_text(data)
    stats = (f"<div class='cols3'>"
             f"<div class='card stat'><b>{len(data['owed'])}</b><span>things {esc(name)} owes you</span></div>"
             f"<div class='card stat'><b>{len(data['mine'])}</b><span>things you owe {esc(name)}</span></div>"
             f"<div class='card stat'><b>{data['talk_pct']}%</b><span>of talk time when you meet</span></div></div>")

    def task_rows(items, empty):
        if not items:
            return f"<p class='sub'>{empty}</p>"
        rows = []
        for a in items[:12]:
            due = f"<span class='chip {'bad' if a.get('overdue') else ''}'>due {short_date(a['due'])}</span>" if a["due"] else ""
            rows.append(f"<div class='personrow'><span class='dotline'></span><div><b>{esc(a['task'])}</b>"
                        f"<div class='sub'>{esc(a['title'] or a['source_name'])}</div></div>{due}</div>")
        return "".join(rows)

    questions = "".join(f"<li>{esc(q)}</li>" for q in data["questions"][:6])
    topics = "".join(f"<span class='chip'>{esc(t)}</span>" for t in data["topics"])
    meetings = []
    for m in data["meetings"][:12]:
        meetings.append(
            f"<a class='li' href='/meeting/{m['id']}'><div class='t'>{esc(m['title'] or m['source_name'])}"
            f"<small>{esc(summary_snippet(m, 100))}</small></div>"
            f"<span class='meta'>{day_label(m['held_on'] or m['created'])}</span></a>")
    body = f"""
<div class="mhead"><div class="ph">{avatar(name, 'lg')}<div><h1>{esc(name)}</h1>
<div class="sub">{len(data['meetings'])} meeting{'s' if len(data['meetings']) != 1 else ''}{', last met ' + long_date(last.get('held_on') or last.get('created')) if last else ''}{'' if data['voice'] or not data['meetings'] else ', voice not learned yet'}</div></div></div>
<div class="actions"><a class="btn" href="/ask?q={urllib.parse.quote('What did ' + name + ' say?')}&scope={urllib.parse.quote('person:' + name)}">Ask about {esc(name)}</a>
<button class="btn primary" data-copy="{esc(prep)}">Copy prep</button></div></div>
{stats}
<div class="card pane" id="prep"><div class="sec">Before you meet {esc(name)} <span>{day_label(last.get('held_on') or last.get('created')) if last else ''}</span></div>
{speaker_ribbon(last['id']) if last else ""}
{f"<div class='rlegend'>{ribbon_legend(last['id'])}</div>" if last else ""}
{f"<p class='lead'>{decorate(last.get('headline') or summary_snippet(last, 220), [name])}</p>" if last else ""}
{f"<div class='summary'><p>{esc(plain(last.get('summary'))[:700])}</p></div>" if last and last.get('summary') else ""}
{f"<div class='row topics' style='margin:10px 0'>{topics}</div>" if topics else ""}
{f"<div class='sec'>Open questions</div><ul class='notes'>{questions}</ul>" if questions else ""}</div>
<div class="two">
<div class="card pane"><div class="sec">They owe you <span>{len(data['owed'])}</span></div>{task_rows(data['owed'], 'Nothing open.')}</div>
<div class="card pane"><div class="sec">You owe them <span>{len(data['mine'])}</span></div>{task_rows(data['mine'], 'Nothing open.')}</div>
</div>
<div class="card mlist"><div class="wk" style="border-top:0">Meetings together</div>{''.join(meetings)}</div>"""
    return page_shell(body, nav="people", title=name)


def page_series_list():
    rows = store.all_series(_uid())
    if not rows:
        return page_shell(empty_state("≋", "No series yet",
                                      "Open a meeting → Details → Series to link an interview loop, a recurring 1:1, or a project."),
                          nav="home", title="Series")
    cards = "".join(
        f"<a class='personcard' href='/series/{s['id']}'><span class='av lg sp{sum(ord(c) for c in s['name'].lower()) % 8}'>≋</span>"
        f"<div><div class='pname'>{esc(s['name'])}</div>"
        f"<div class='sub'>{s['n']} meeting{'s' if s['n'] != 1 else ''}"
        + (f" · last {day_label(s['last_at'])}" if s["last_at"] else "") + "</div></div></a>"
        for s in rows)
    return page_shell(
        f"<div class='mhead'><div><h1>Series</h1><div class='sub'>Related meetings, linked together</div></div></div>"
        f"<div class='peoplegrid'>{cards}</div>", nav="home", title="Series")


def page_series(sid):
    row = store.one("select * from series where id=? and user_id=?", (sid, _uid()))
    if not row:
        raise NotFound(page_shell("<div class='empty'><b>That series is gone.</b></div>", nav="home", title="Series"))
    meetings = store.series_meetings(sid, _uid())
    if not meetings:
        return page_shell(empty_state("≋", row["name"], "No meetings in this series yet."),
                          nav="home", title=row["name"])
    decisions, questions = [], []
    for m in meetings[:3]:
        try:
            decisions.extend(json.loads(m["decisions"] or "[]"))
        except ValueError:
            pass
        try:
            questions.extend(json.loads(m["open_questions"] or "[]"))
        except ValueError:
            pass
    def series_row(m):
        n = open_count(m["id"])
        chip = f"<span class='chip'>{n} open</span> " if n else ""
        return (f"<a class='li' href='/meeting/{m['id']}'><div class='t'>"
                f"{esc(m['title'] or m['source_name'])}"
                f"<small>{esc(summary_snippet(m, 100))}</small></div>"
                f"<span class='meta'>{chip}{day_label(m['held_on'] or m['created'])}</span></a>")
    rows = "".join(series_row(m) for m in meetings)
    body = (f"<div class='mhead'><div><h1>{esc(row['name'])}</h1>"
            f"<div class='sub'>{len(meetings)} meeting{'s' if len(meetings) != 1 else ''} in this series · "
            f"<a href='/series'>All series</a></div></div>"
            f"<a class='btn' href='/ask?q={urllib.parse.quote('Summarise the ' + row['name'] + ' series')}'>✦ Ask about this series</a></div>"
            + (f"<div class='card pane'><div class='sec'>Decisions</div>{icon_list(decisions[:8], '✓', 'decisions')}</div>" if decisions else "")
            + (f"<div class='card pane'><div class='sec'>Open questions</div>{icon_list(questions[:6], '?', 'questions')}</div>" if questions else "")
            + f"<div class='card mlist'>{rows}</div>")
    return page_shell(body, nav="home", title=row["name"])


def page_followup(mid, fresh=False):
    m = store.one("select * from meetings where id=? and user_id=?", (mid, _uid()))
    if not m:
        raise NotFound(page_shell("<div class='empty'><b>That meeting is gone.</b></div>", nav="home", title="Follow-up"))
    acts = store.all_rows("select task, owner, due from action_items where meeting_id=?"
                          " and dismissed=0 order by position", (mid,))
    try:
        decisions = json.loads(m["decisions"] or "[]")
    except ValueError:
        decisions = []
    key = hashlib.sha1(("|".join([
        m["title"] or "", m["summary"] or "", json.dumps(decisions, sort_keys=True),
        json.dumps(acts, sort_keys=True)])).encode()).hexdigest()
    cached = store.get_followup(mid)
    text = ""
    error = ""
    if cached and cached["source_key"] == key and not fresh:
        text = cached["text"]
    else:
        prompt = f"""Write the follow-up email after this meeting. Plain text only, no markdown.
Start with "Subject: " and a specific subject line. Then a blank line, then the body.
The body should be 3 short paragraphs, warm and direct: thank people briefly, recap the
decisions in one or two sentences, then list each person's action items with due dates.
Do not invent anything. Sign off as {(store.user_by_id(_uid()) or {}).get('name', '')}.
Meeting: {m['title']}
Summary: {plain(m['summary'])[:4500]}
Decisions: {'; '.join(str(d) for d in decisions[:10])}
Action items: {'; '.join((a['task'] + (f" ({a['owner']})" if a['owner'] else '') + (f" due {a['due']}" if a['due'] else '')) for a in acts[:12])}"""
        try:
            text = summarize._chat(prompt, think=False).strip()
            if text:
                store.save_followup(mid, text, key)
        except Exception as exc:  # noqa: BLE001
            error = str(exc)
    content = (f"<pre class='email' id='emailbox'>{esc(text)}</pre>" if text
               else f"<div class='notice'>Could not draft the email: {esc(error or 'empty response')}</div>")
    body = (f"<div class='mhead'><div><h1>Follow-up email</h1>"
            f"<div class='sub'><a href='/meeting/{mid}'>{esc(m['title'] or m['source_name'])}</a> · "
            f"copy and paste this into your mail app; nothing is sent.</div></div>"
            f"<div class='actions'><button class='btn primary' data-copy-target='#emailbox'>Copy email</button>"
            f"<a class='btn' href='/meeting/{mid}/followup?fresh=1'>Regenerate</a></div></div>"
            f"<div class='card pane'>{content}</div>")
    return page_shell(body, nav="home", title="Follow-up email")


def page_settings(pw_state=""):
    user_id = _uid()
    owner = user_id == store.owner_id()
    paths = WATCHER.dirs_for(user_id)
    watch_ok = os.path.isdir(WATCHER.watch_dir)
    disk = shutil.disk_usage(os.path.expanduser("~"))
    models_mb = 0
    for d in ("models", "media"):
        p = os.path.join(ROOT, d)
        if os.path.isdir(p):
            models_mb = sum(os.path.getsize(os.path.join(r, f)) for r, _, fs in os.walk(p) for f in fs) // (1024 * 1024)
    health = []
    idx = retrieval.status()
    if owner:
        health.append(("Watch folder", f"{esc(WATCHER.watch_dir)} — {'exists' if watch_ok else '<b>missing</b>'}"))
    health.append(("Your files", esc(paths["out"]) + (" — pCloud" if owner else " — private to this account")))
    health.extend([
        ("Whisper model", f"{esc(WATCHER.whisper_model)} (faster-whisper, CPU)"),
        ("Answer model", f"{esc(summarize.opencode_model())} via {esc(summarize.opencode_provider())} — "
         f"{'reachable' if summarize.llm_ready() else '<b>not reachable</b>'}"),
        ("Search index", f"{idx['chunks']} passages · {esc(idx['model'])}"
         + (f" · updated {esc(idx['updated'])}" if idx["updated"] else " · building")
         if idx["ready"] else "not built yet — keyword fallback is active"),
        ("Speaker labels", "on — HF_TOKEN is set" if os.environ.get("HF_TOKEN")
         else "off — set HF_TOKEN in .env"),
        ("Diarization", f"{esc(transcribe.diarize_device())} · {esc(os.environ.get('HUDDLE_TORCH_THREADS', '8'))} threads"),
        ("Disk", f"{disk.free // (1024 ** 3)} GB free · models and media {models_mb} MB"),
    ])
    health_html = "".join(f"<div class='def'><span>{k}</span><span>{v}</span></div>" for k, v in health)

    profiles = store.voice_profiles()
    voices_html = "".join(
        f"<div class='act'>"
        f"<span style='display:flex;align-items:center;gap:8px'>{avatar(p['name'], 'lg')}"
        f"<b>{esc(p['name'])}</b><span class='sub'>{p['samples']} sample{'s' if p['samples'] != 1 else ''}"
        f" · updated {esc(p['updated'][:10])}</span></span>"
        f"<form method='post' action='/settings/voices/delete' style='margin-left:auto'>"
        f"<input type='hidden' name='name' value=\"{esc(p['name'])}\">"
        f"<button class='btn mini'>Forget</button></form></div>" for p in profiles) or \
        "<p class='sub'>No voices yet. Name a speaker on any meeting and Huddle remembers their voice.</p>"

    errs = store.all_rows(
        "select * from meetings where status='error' and user_id=? order by id desc", (user_id,))
    err_html = "".join(
        f"<div class='act'><span class='chip bad'>error</span><span>"
        f"<a href='/meeting/{e['id']}'>{esc(e['title']) or esc(e['source_name'])}</a> — "
        f"<span class='sub'>{esc((e['error'] or '')[:120])}</span> "
        f"<form style='display:inline' method='post' action='/meeting/{e['id']}/retry'>"
        f"<button class='btn mini'>Retry</button></form></span></div>" for e in errs) or \
        "<p class='sub'>None.</p>"

    events = store.all_rows(
        "select e.created, e.text, m.source_name from events e join meetings m on m.id=e.meeting_id"
        " where m.user_id=? order by e.id desc limit 20", (user_id,))
    ev_html = "".join(f"<div class='evline'><span>{esc(e['created'][:16])}</span>"
                      f"<span>{esc(e['source_name'])} — {esc(e['text'])}</span></div>"
                      for e in events) or "<p class='sub'>—</p>"

    style = store.get_setting("style", "general")
    style_opts = "".join(f"<option value='{k}' {'selected' if k == style else ''}>{esc(summarize.STYLE_LABELS.get(k, k))}</option>"
                         for k in summarize.STYLES)
    paused = store.get_setting("queue_paused") == "1"
    weak = store.uses_weak_password(user_id)
    pw_msg = {"saved": "Password changed.", "wrong": "That current password is wrong.",
              "short": "Use at least 8 characters, and not the starter password."}.get(pw_state, "")
    weak_note = (f"<div class='notice'>{esc(pw_msg)}</div>" if pw_msg else "") + (
        "<div class='notice'>This account still uses the starter password. Set a new one below.</div>"
        if weak else "")

    body = f"""
<div class="pagehead"><h1>Settings</h1></div>

<div class="card" id="account"><h3>Your account</h3>
<div class="row"><span>Signed in as <b>{esc((store.user_by_id(user_id) or {}).get('name') or '')}</b>
<span class="muted">{esc((store.user_by_id(user_id) or {}).get('email') or '')}</span></span>
<form method="post" action="/logout" style="margin:0 0 0 auto"><button class="btn">Sign out</button></form></div>
{weak_note}<details class="more"{' open' if weak else ''}><summary>Change password</summary>
<form method="post" action="/account/password" class="pwform">
<input type="password" name="current" placeholder="Current password" autocomplete="current-password" required>
<input type="password" name="new" placeholder="New password, 8 or more characters" autocomplete="new-password" minlength="8" required>
<button class="btn primary">Save password</button></form></details></div>

<div class="card"><h3>Meeting template</h3>
<form method="post" action="/settings/style">
<label class="field" for="style">Summary style for new meetings</label>
<div class="row"><select id="style" name="style" class="wide">{style_opts}</select>
<button class="btn primary">Save</button></div></form>
<p class="sub" style="margin:10px 0 0">Shapes new meetings. A meeting page can use a different template, including Interview.</p></div>

<div class="card"><h3>Topic trackers</h3>
<form method="post" action="/settings/topics">
<label class="field" for="topics">Keywords to highlight and count</label>
<div class="row"><input id="topics" type="text" name="topics" class="wide"
 value="{esc(store.get_setting('topics', ''))}" placeholder="pricing, hiring, demo">
<button class="btn primary">Save</button></div></form>
<p class="sub" style="margin:10px 0 0">Comma-separated. Transcripts highlight them and search can match them.</p></div>

<div class="card"><h3>Custom vocabulary</h3>
<form method="post" action="/settings/vocab">
<label class="field" for="vocab">Names and jargon the transcriber should know</label>
<div class="row"><input id="vocab" type="text" name="vocab" class="wide"
 value="{esc(store.get_setting('vocabulary', ''))}" placeholder="Huddle, Prateek, pCloud">
<button class="btn primary">Save</button></div></form>
<p class="sub" style="margin:10px 0 0">Improves spelling for new transcriptions.</p></div>

<div class="card"><h3>Diarization</h3>
<form method="post" action="/settings/speakers">
<label class="field">Speakers per meeting</label>
<div class="row"><input type="text" name="min" value="{store.get_setting('speaker_min', '2')}" style="width:76px" aria-label="minimum speakers">
<span class="sub">to</span>
<input type="text" name="max" value="{store.get_setting('speaker_max', '8')}" style="width:76px" aria-label="maximum speakers">
<button class="btn primary">Save</button></div></form>
<p class="sub" style="margin:10px 0 0">A tight range is faster and more accurate. Running on <b>{esc(transcribe.diarize_device())}</b>.</p></div>

<div class="card"><h3>Voice recognition</h3>{voices_html}
<p class="sub" style="margin:10px 0 0">Naming a speaker stores their voice fingerprint. Later meetings label them automatically when the match is confident.</p></div>

<div class="card"><h3>Transcript polish</h3>
<form method="post" action="/settings/polish"><div class="row">
<input type="hidden" name="on" value="{0 if store.get_setting('auto_polish', '1') == '1' else 1}">
<span class="chip {'ok' if store.get_setting('auto_polish', '1') == '1' else ''}">
{'On' if store.get_setting('auto_polish', '1') == '1' else 'Off'}</span>
<button class="btn">{'Turn off' if store.get_setting('auto_polish', '1') == '1' else 'Turn on'}</button>
<span class="sub">After each meeting: fix ASR errors, then suggest names for unnamed speakers.</span>
</div></form></div>

{'''<div class="card"><h3>Queue</h3>
<form method="post" action="/settings/queue"><div class="row">
<input type="hidden" name="paused" value="%s">
<span class="chip %s">%s</span>
<button class="btn">%s</button>
<span class="sub">Recordings process one at a time; a new file waits for the previous one. This pauses the pCloud Inbox and every account's uploads.</span>
</div></form></div>''' % ("0" if paused else "1", "bad" if paused else "ok",
                         "Paused" if paused else "Running",
                         "Resume the queue" if paused else "Pause the queue") if owner else ""}

<div class="card"><h3>System</h3>{health_html}</div>

<div class="card"><h3>Recent activity</h3>
<details class="more"><summary>Show the last 20 events</summary>
<div class="evs" style="margin-top:10px">{ev_html}</div></details></div>

<div class="card"><h3>Failed meetings</h3>{err_html}</div>"""
    return page_shell(body, nav="settings", title="Settings")


# ---- client JS --------------------------------------------------------------

JS_APP = r"""
(function () {
  function host(attr) { return document.querySelector('[' + attr + ']'); }
  var mid = null, mh = host('data-meeting');
  if (mh) mid = mh.getAttribute('data-meeting');

  // ---- theme ----
  var tbtns = document.querySelectorAll('.themebtn');
  var saved = localStorage.getItem('huddle-theme');
  if (saved === 'dark' || (!saved && matchMedia('(prefers-color-scheme: dark)').matches))
    document.documentElement.classList.add('dark');
  tbtns.forEach(function (tbtn) { tbtn.addEventListener('click', function () {
    var dark = document.documentElement.classList.toggle('dark');
    localStorage.setItem('huddle-theme', dark ? 'dark' : 'light');
  }); });

  // ---- toasts ----
  var toastEl = null;
  function toast(msg) {
    if (!toastEl) {
      toastEl = document.createElement('div');
      toastEl.className = 'toast';
      document.body.appendChild(toastEl);
    }
    toastEl.textContent = msg;
    toastEl.classList.add('on');
    clearTimeout(toastEl._t);
    toastEl._t = setTimeout(function () { toastEl.classList.remove('on'); }, 4000);
  }

  // ---- tabs, menus, copy, small audio ----
  function copyText(text) {
    if (!text) return;
    navigator.clipboard.writeText(text).then(function () { toast('Copied'); });
  }
  document.querySelectorAll('[data-tab]').forEach(function (btn) {
    btn.addEventListener('click', function () {
      var key = btn.getAttribute('data-tab');
      document.querySelectorAll('[data-tab]').forEach(function (b) {
        b.classList.toggle('on', b === btn);
      });
      document.querySelectorAll('[data-pane]').forEach(function (pane) {
        pane.classList.toggle('on', pane.getAttribute('data-pane') === key);
      });
      var grid = document.querySelector('.mgrid');
      if (grid) grid.classList.toggle('show-right', key !== 'details');
    });
  });
  document.addEventListener('click', function (e) {
    if (!e.target.closest('.menu')) {
      document.querySelectorAll('.menu[open]').forEach(function (d) { d.open = false; });
    }
  });
  document.querySelectorAll('[data-copy]').forEach(function (btn) {
    btn.addEventListener('click', function () { copyText(btn.getAttribute('data-copy')); });
  });
  document.querySelectorAll('[data-copy-target]').forEach(function (btn) {
    btn.addEventListener('click', function () {
      var el = document.querySelector(btn.getAttribute('data-copy-target'));
      copyText(el ? (el.innerText || el.textContent) : '');
    });
  });
  var hears = {};
  function playMoment(mid, t, secs) {
    if (!mid || !isFinite(t)) return;
    var key = mid + ':' + t;
    var audio = hears[key];
    if (!audio) { audio = new Audio('/recording/' + mid); hears[key] = audio; }
    audio.currentTime = t;
    audio.play().catch(function () {});
    clearTimeout(audio._stop);
    if (secs) audio._stop = setTimeout(function () { audio.pause(); }, secs * 1000);
  }
  document.querySelectorAll('[data-hear-mid]').forEach(function (btn) {
    btn.addEventListener('click', function (e) {
      e.preventDefault();
      playMoment(btn.getAttribute('data-hear-mid'), parseFloat(btn.getAttribute('data-hear-t')), 6);
    });
  });
  document.querySelectorAll('[data-play-mid]').forEach(function (btn) {
    btn.addEventListener('click', function (e) {
      e.preventDefault();
      playMoment(btn.getAttribute('data-play-mid'), parseFloat(btn.getAttribute('data-play-t')), 8);
    });
  });
  document.querySelectorAll('[data-act-done]').forEach(function (btn) {
    btn.addEventListener('click', function () {
      if (btn.disabled) return;
      btn.disabled = true;
      fetch('/action/' + btn.getAttribute('data-act-done') + '/done', { method: 'POST' })
        .then(function () { toast('Marked done'); setTimeout(function () { location.reload(); }, 800); })
        .catch(function () { btn.disabled = false; });
    });
  });
  document.querySelectorAll('[data-snooze]').forEach(function (btn) {
    btn.addEventListener('click', function () {
      if (btn.disabled) return;
      btn.disabled = true;
      var d = new Date(); d.setDate(d.getDate() + 1);
      var iso = d.getFullYear() + '-' + String(d.getMonth() + 1).padStart(2, '0') + '-' +
                String(d.getDate()).padStart(2, '0');
      fetch('/action/' + btn.getAttribute('data-snooze') + '/due', {
        method: 'POST', headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
        body: 'due=' + encodeURIComponent(iso)
      }).then(function () {
        toast('Snoozed to tomorrow');
        setTimeout(function () { location.reload(); }, 900);
      }).catch(function () { btn.disabled = false; });
    });
  });
  document.querySelectorAll('[data-act-due]').forEach(function (inp) {
    inp.addEventListener('change', function () {
      fetch('/action/' + inp.getAttribute('data-act-due') + '/due', {
        method: 'POST', headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
        body: 'due=' + encodeURIComponent(inp.value)
      }).then(function () { location.reload(); });
    });
  });
  document.querySelectorAll('[data-dismiss]').forEach(function (btn) {
    btn.addEventListener('click', function () {
      fetch('/action/' + btn.getAttribute('data-dismiss') + '/dismiss', { method: 'POST' })
        .then(function () { toast('Removed from tasks'); location.reload(); });
    });
  });
  document.querySelectorAll('[data-rename-speaker]').forEach(function (btn) {
    btn.addEventListener('click', function () {
      var speaker = btn.getAttribute('data-rename-speaker');
      var name = prompt('Who is ' + speaker + '?', '');
      if (!name) return;
      fetch('/meeting/' + mid + '/rename', {
        method: 'POST', headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
        body: 'speaker=' + encodeURIComponent(speaker) + '&name=' + encodeURIComponent(name)
      }).then(function () { location.reload(); });
    });
  });

  // ---- drop a recording anywhere ----
  var dropzone = document.createElement('div');
  dropzone.className = 'dropzone';
  dropzone.innerHTML = '<div><b>Drop a recording</b><span>it starts processing on this machine</span></div>';
  document.body.appendChild(dropzone);
  function hasFiles(e) {
    return e.dataTransfer && Array.prototype.indexOf.call(e.dataTransfer.types || [], 'Files') >= 0;
  }
  var dragDepth = 0;
  window.addEventListener('dragenter', function (e) {
    if (!hasFiles(e)) return;
    e.preventDefault(); dragDepth++; dropzone.classList.add('on');
  });
  window.addEventListener('dragover', function (e) {
    if (!hasFiles(e)) return;
    e.preventDefault();
  });
  window.addEventListener('dragleave', function (e) {
    if (!hasFiles(e)) return;
    dragDepth--; if (dragDepth <= 0) { dragDepth = 0; dropzone.classList.remove('on'); }
  });
  window.addEventListener('drop', function (e) {
    if (!hasFiles(e)) return;
    e.preventDefault(); dragDepth = 0; dropzone.classList.remove('on');
    var file = e.dataTransfer.files && e.dataTransfer.files[0];
    if (!file) return;
    var fd = new FormData(); fd.append('file', file);
    toast('Uploading ' + file.name + '…');
    fetch('/upload', { method: 'POST', body: fd }).then(function () {
      location.href = '/?uploaded=1';
    }).catch(function () { toast('Upload failed'); });
  });

  var pal = document.getElementById('pal'), palq = document.getElementById('palq'),
      palr = document.getElementById('palr');
  function openPal() { pal.hidden = false; palq.value = ''; renderPal(''); palq.focus(); }
  function closePal() { pal.hidden = true; }
  function renderPal(q) {
    fetch('/palette?q=' + encodeURIComponent(q)).then(function (r) { return r.json(); })
      .then(function (d) {
        var html = '';
        html += '<div class="palgroup">Jump to</div>' +
          [['/', '◷ Today'], ['/tasks', '✓ Tasks'], ['/people', '☺ People'], ['/ask', '✦ Ask Huddle'],
           ['/search', '⌕ Search'], ['/settings', '⚙ Settings']]
            .map(function (p) { return '<div class="palrow" data-href="' + p[0] + '">' + p[1] + '</div>'; }).join('');
        if (d.meetings.length)
          html += '<div class="palgroup">Meetings</div>' + d.meetings.map(function (m) {
            return '<div class="palrow" data-href="/meeting/' + m.id + '">▦ ' + esc(m.title || m.source_name) + '</div>';
          }).join('');
        if (d.tasks.length)
          html += '<div class="palgroup">Action items</div>' + d.tasks.map(function (t) {
            return '<div class="palrow" data-href="/meeting/' + t.meeting_id + '">✓ ' + esc(t.task) + '</div>';
          }).join('');
        palr.innerHTML = html;
        var first = palr.querySelector('.palrow');
        if (first) first.classList.add('sel');
      });
  }
  document.addEventListener('keydown', function (e) {
    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') { e.preventDefault(); openPal(); }
    if (e.key === 'Escape') closePal();
  });
  if (pal) {
    pal.addEventListener('click', function (e) { if (e.target === pal) closePal(); });
    palq.addEventListener('input', function () { renderPal(palq.value); });
    palq.addEventListener('keydown', function (e) {
      var rows = Array.prototype.slice.call(palr.querySelectorAll('.palrow'));
      var i = rows.findIndex(function (r) { return r.classList.contains('sel'); });
      if (e.key === 'ArrowDown' && rows.length) { e.preventDefault(); if (i >= 0) rows[i].classList.remove('sel'); rows[(i + 1) % rows.length].classList.add('sel'); }
      if (e.key === 'ArrowUp' && rows.length) { e.preventDefault(); if (i >= 0) rows[i].classList.remove('sel'); rows[(i - 1 + rows.length) % rows.length].classList.add('sel'); }
      if (e.key === 'Enter') {
        var sel = palr.querySelector('.palrow.sel');
        if (sel) location.href = sel.getAttribute('data-href');
      }
    });
    palr.addEventListener('click', function (e) {
      var row = e.target.closest('.palrow');
      if (row) location.href = row.getAttribute('data-href');
    });
  }

  // ---- waveform player ----
  var player = document.getElementById('player');
  var wave = document.getElementById('wave');
  var bars = wave ? Array.prototype.slice.call(wave.children) : [];
  function fmt(s) {
    s = Math.max(0, Math.floor(s || 0));
    return (s >= 3600 ? Math.floor(s / 3600) + ':' : '') +
      String(Math.floor(s / 60) % 60).padStart(2, '0') + ':' + String(s % 60).padStart(2, '0');
  }
  if (player && wave) {
    var pp = document.getElementById('pp'), cur = document.getElementById('cur'),
        dur = document.getElementById('dur'), spd = document.getElementById('spd');
    player.addEventListener('loadedmetadata', function () { dur.textContent = fmt(player.duration); });
    function paint() {
      var f = player.duration ? player.currentTime / player.duration : 0;
      bars.forEach(function (b, i) { b.classList.toggle('on', i / bars.length <= f); });
      cur.textContent = fmt(player.currentTime);
      if (follow && karaoke(f * (player.duration || 0))) { /* current line highlight */ }
    }
    player.addEventListener('timeupdate', paint);
    player.addEventListener('play', function () { pp.textContent = '❚❚'; });
    player.addEventListener('pause', function () { pp.textContent = '▶'; });
    pp.addEventListener('click', function () { player.paused ? player.play() : player.pause(); });
    document.querySelectorAll('[data-skip]').forEach(function (b) {
      b.addEventListener('click', function () {
        player.currentTime = Math.max(0, Math.min(player.duration || 0, player.currentTime + parseFloat(b.getAttribute('data-skip'))));
      });
    });
    spd.addEventListener('click', function () {
      var rates = [1, 1.25, 1.5, 2];
      var next = rates[(rates.indexOf(player.playbackRate) + 1) % rates.length];
      player.playbackRate = next; spd.textContent = next + '×';
    });
    var seeking = false;
    function seekAt(ev) {
      var r = wave.getBoundingClientRect();
      player.currentTime = Math.max(0, Math.min(1, (ev.clientX - r.left) / r.width)) * (player.duration || 0);
      paint();
    }
    wave.addEventListener('mousedown', function (e) { seeking = true; seekAt(e); });
    document.addEventListener('mousemove', function (e) { if (seeking) seekAt(e); });
    document.addEventListener('mouseup', function () { seeking = false; });
    var ppSpace = document.addEventListener('keydown', function (e) {
      if (e.key === ' ' && !/INPUT|TEXTAREA|SELECT/.test(document.activeElement.tagName)) {
        e.preventDefault(); player.paused ? player.play() : player.pause();
      }
    });
  }

  // ---- transcript: karaoke follow, seek, copy, clip, rename ----
  var startAt = null;
  try { startAt = parseFloat(new URLSearchParams(location.search).get('t')); } catch (e) {}
  if (player && isFinite(startAt)) {
    player.addEventListener('loadedmetadata', function () {
      player.currentTime = Math.max(0, Math.min(startAt, player.duration || startAt));
      player.play().catch(function () {});
    });
  }
  var lines = Array.prototype.slice.call(document.querySelectorAll('.trow'));
  var follow = true;
  function karaoke(t) {
    var best = null;
    for (var i = 0; i < lines.length; i++) {
      if (parseFloat(lines[i].getAttribute('data-start')) <= t + 0.35) best = lines[i]; else break;
    }
    if (best && !best.classList.contains('now')) {
      lines.forEach(function (l) { l.classList.remove('now'); });
      best.classList.add('now');
      best.scrollIntoView({ block: 'nearest' });
    }
    return !!best;
  }
  lines.forEach(function (line) {
    line.addEventListener('click', function (e) {
      if (e.target.closest('.spk') || e.target.closest('.tools')) return;
      var t = parseFloat(line.getAttribute('data-start'));
      if (player && isFinite(t)) { player.currentTime = t; player.play(); follow = true; }
      lines.forEach(function (l) { l.classList.remove('now'); });
      line.classList.add('now');
    });
  });
  document.querySelectorAll('.copybtn').forEach(function (b) {
    b.addEventListener('click', function (e) {
      e.stopPropagation();
      var row = b.closest('.trow');
      var text = row.querySelector('.txt').getAttribute('data-raw');
      navigator.clipboard.writeText('[' + row.querySelector('.ts').textContent + '] ' + text)
        .then(function () { toast('Line copied'); });
    });
  });
  var pickStart = null;
  document.querySelectorAll('.clipbtn').forEach(function (btn) {
    btn.addEventListener('click', function (e) {
      e.stopPropagation();
      var line = btn.closest('.trow');
      var t = parseFloat(line.getAttribute('data-start'));
      if (pickStart === null) {
        pickStart = t; line.classList.add('pickstart');
        toast('Clip start set — pick the end line');
        return;
      }
      var s = Math.min(pickStart, t), en = Math.max(pickStart, t);
      document.querySelectorAll('.trow.pickstart').forEach(function (x) { x.classList.remove('pickstart'); });
      pickStart = null;
      fetch('/meeting/' + mid + '/clip', {
        method: 'POST',
        headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
        body: 'start=' + s + '&end=' + en
      }).then(function () { toast('Clip created'); setTimeout(function () { location.reload(); }, 600); });
    });
  });
  document.querySelectorAll('.spk[data-speaker]').forEach(function (chip) {
    chip.addEventListener('click', function () {
      var name = prompt('Name this speaker:', chip.getAttribute('data-speaker'));
      if (!name) return;
      fetch('/meeting/' + mid + '/rename', {
        method: 'POST',
        headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
        body: 'speaker=' + encodeURIComponent(chip.getAttribute('data-speaker')) +
              '&name=' + encodeURIComponent(name)
      }).then(function () { location.reload(); });
    });
  });
  var tb = document.getElementById('titlebtn');
  if (tb) tb.addEventListener('click', function () {
    var h1 = document.querySelector('h1');
    var name = prompt('Meeting title:', h1.textContent.replace('✎', '').trim());
    if (!name) return;
    fetch('/meeting/' + mid + '/title', {
      method: 'POST',
      headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
      body: 'title=' + encodeURIComponent(name)
    }).then(function () { location.reload(); });
  });

  // ---- action checkboxes (optimistic) ----
  document.querySelectorAll('.cbx[data-act]').forEach(function (box) {
    box.addEventListener('click', function () {
      var on = box.classList.toggle('on');
      box.textContent = on ? '✓' : '';
      var text = box.nextElementSibling;
      if (text) text.classList.toggle('strike', on);
      fetch('/action/' + box.getAttribute('data-act') + '/toggle', { method: 'POST' })
        .then(function () { toast(on ? 'Marked done' : 'Reopened'); })
        .catch(function () { location.reload(); });
    });
  });

  // ---- rename owners (tasks page) ----
  document.querySelectorAll('.owner[data-owner]').forEach(function (chip) {
    chip.addEventListener('click', function () {
      var name = prompt('Rename this person everywhere:', chip.getAttribute('data-owner'));
      if (!name) return;
      fetch('/person/rename', {
        method: 'POST',
        headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
        body: 'old=' + encodeURIComponent(chip.getAttribute('data-owner')) +
              '&new=' + encodeURIComponent(name)
      }).then(function () { location.reload(); });
    });
  });

  // ---- search inside the transcript ----
  var box = document.getElementById('tq');
  var out = document.getElementById('tcount');
  if (box) {
    function esc(s) {
      return s.replace(/[&<>"]/g, function (c) {
        return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c];
      });
    }
    box.addEventListener('input', function () {
      var q = box.value.trim().toLowerCase();
      var n = 0;
      lines.forEach(function (line) {
        var txt = line.querySelector('.txt');
        if (!txt) return;
        var raw = txt.getAttribute('data-raw');
        var hit = q && raw.toLowerCase().indexOf(q) >= 0;
        line.classList.toggle('hidden', !!q && !hit);
        if (hit) {
          n++;
          var re = new RegExp(q.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'), 'gi');
          txt.innerHTML = esc(raw).replace(re, function (mm) { return '<mark>' + mm + '</mark>'; });
        } else {
          txt.textContent = raw;
        }
      });
      out.textContent = q ? (n + ' line' + (n === 1 ? '' : 's')) : '';
    });
  }
})();
"""


def page_appjs():
    return JS_APP, "text/javascript; charset=utf-8"


# ---- template ---------------------------------------------------------------

PAGE = r"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>$page_title · Huddle</title>
<link rel="preload" href="/fonts/hanken-grotesk-latin-wght-normal.woff2" as="font" type="font/woff2" crossorigin>
<style>
@font-face{font-family:"Hanken Grotesk";src:url(/fonts/hanken-grotesk-latin-wght-normal.woff2) format("woff2");font-weight:100 900;font-display:swap}
@font-face{font-family:"Source Serif 4";src:url(/fonts/source-serif-4-latin-wght-normal.woff2) format("woff2");font-weight:200 900;font-display:swap}
@font-face{font-family:"Source Serif 4";src:url(/fonts/source-serif-4-latin-wght-italic.woff2) format("woff2");font-weight:200 900;font-style:italic;font-display:swap}
:root{
--bg:#eef1ee; --surface:#ffffff; --surface-2:#f5f7f4; --ink:#14201a; --muted:#59665f;
--line:#dfe4df; --line-strong:#c9d1ca; --accent:#1f7a55; --accent-soft:#e3f0e9;
--hl:#f6d34a; --hl-soft:#fbeeb0; --hot:#7a5200; --hot-soft:#fbeeb0;
--rail:#0f2b21; --rail2:#183d2f; --railink:#d3e6dc; --railmute:#86a698;
--ok:#17763b; --warn:#a15c07; --bad:#b3261e; --mark:#fbeeb0;
--sp0:#3b6fd8; --sp1:#d2553a; --sp2:#8a5cd6; --sp3:#1e9a78; --sp4:#c2457e; --sp5:#b88a12; --sp6:#2b8fb0; --sp7:#6b8f1f;
--sans:"Hanken Grotesk",system-ui,-apple-system,"Segoe UI",sans-serif; --serif:"Source Serif 4",Georgia,serif;
--shadow:0 1px 2px rgba(18,26,22,.05), 0 8px 24px rgba(18,26,22,.04);
--r-sm:9px; --r-md:14px; --r-lg:18px;
}
html.dark{
--bg:#0b1310; --surface:#141d19; --surface-2:#1a2520; --ink:#e6ece8; --muted:#93a29a;
--line:#24302a; --line-strong:#33413a; --accent:#52c99a; --accent-soft:rgba(82,201,154,.14);
--hl:#e9c53c; --hl-soft:rgba(233,197,60,.24); --hot:#f0cf5a; --hot-soft:rgba(233,197,60,.24);
--rail:#08140f; --rail2:#11271d; --railink:#d3e6dc; --railmute:#7f9b8c;
--ok:#4ade80; --warn:#fbbf24; --bad:#f87171; --mark:rgba(233,197,60,.24);
--sp0:#7aa2f0; --sp1:#ee8467; --sp2:#b08ef0; --sp3:#4fc9a1; --sp4:#ea7fb0; --sp5:#dcb446; --sp6:#5fbad8; --sp7:#9cc152;
--shadow:0 1px 2px rgba(0,0,0,.25), 0 10px 30px rgba(0,0,0,.20);
}
*{box-sizing:border-box}
body{margin:0;overflow-x:hidden;background:var(--bg);color:var(--ink);font:15.5px/1.6 var(--sans);font-variant-numeric:tabular-nums;overflow-wrap:break-word;transition:background .18s,color .18s}
a{color:var(--accent)}
:focus-visible{outline:2px solid var(--accent);outline-offset:2px;border-radius:6px}
h1{font-size:24px;line-height:1.25;letter-spacing:-.015em;margin:0;font-weight:720}
h2{font-size:18px;margin:0;font-weight:700;letter-spacing:-.01em}
.sub{color:var(--muted);font-size:13.5px}
.muted{color:var(--muted)}
.strike{text-decoration:line-through;opacity:.55}

/* ---------- shell ---------- */
.shell{display:grid;grid-template-columns:224px minmax(0,1fr);min-height:100vh}
.rail{background:var(--rail);color:var(--railink);padding:16px 12px;display:flex;flex-direction:column;position:sticky;top:0;height:100vh}
.logo{display:flex;align-items:center;gap:10px;font-weight:750;font-size:17px;padding:4px 8px 18px;letter-spacing:-.01em;color:#fff}
.logo .dot{width:28px;height:28px;border-radius:9px;background:linear-gradient(135deg,#3fbf8a,#1c7a57);display:grid;place-items:center;color:#fff;font-size:13px;font-weight:800}
.rail nav{display:flex;flex-direction:column;gap:2px}
.rail nav a{display:flex;align-items:center;gap:10px;padding:9px 11px;border-radius:9px;color:var(--railink);text-decoration:none;font-weight:500;font-size:14px}
.rail nav a svg{opacity:.8}
.rail nav a:hover{background:var(--rail2);color:#fff}
.rail nav a.on{background:#1f4a39;color:#fff}
.rail nav a.on svg{opacity:1}
.cnt{margin-left:auto;background:var(--rail2);border-radius:99px;font-size:11px;font-weight:650;padding:1px 7px;color:var(--railink)}
.rail nav a.on .cnt{background:var(--hot);color:#fff}
.rail-foot{margin-top:auto;display:flex;flex-direction:column;gap:10px}
.addform{margin:0}
.addbtn{display:block;border:1px dashed #2f5546;border-radius:12px;padding:12px;font-size:12.5px;color:var(--railmute);text-align:center;line-height:1.45;cursor:pointer}
.addbtn b{display:block;color:#fff;font-weight:600;font-size:14px;margin-bottom:2px}
.addbtn:hover{border-color:#3fbf8a;color:var(--railink)}
.addbtn input[type=file]{display:none}
.who{font-size:13px;font-weight:650;max-width:160px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.logout{margin:0}
.signout{border:0;background:transparent;color:var(--muted);font:650 13px/1 var(--sans);cursor:pointer;padding:4px 2px}
.signout:hover{color:var(--ink)}
.uploadcard input[type=file]{max-width:100%;font-size:13.5px}
.locality{font-size:11.5px;color:var(--railmute);text-align:center;letter-spacing:.02em}
.top{display:flex;gap:12px;align-items:center;padding:12px 28px;border-bottom:1px solid var(--line);background:color-mix(in srgb,var(--bg) 86%,transparent);backdrop-filter:blur(10px);position:sticky;top:0;z-index:6}
.top .ctx{font-weight:650;font-size:14px;color:var(--muted);min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.pill{background:var(--surface);border:1px solid var(--line);border-radius:10px;padding:8px 12px;color:var(--muted);font-size:13.5px;flex:1;max-width:420px;cursor:pointer;display:flex;align-items:center;gap:8px;margin-left:auto}
.pill:hover{border-color:var(--line-strong)}
.kbd{border:1px solid var(--line);border-radius:5px;padding:0 5px;font-size:11px;background:var(--surface-2);margin-left:auto}
.brand{display:none;font-weight:750;font-size:16px}
.mobile-only{display:none}
.top .btn{margin-left:6px}
main{padding:24px 28px 90px;max-width:1120px;margin:0 auto;width:100%}
.mobilenav{display:none;position:fixed;left:0;right:0;bottom:0;z-index:30;gap:0;padding:6px 6px 8px;border-top:1px solid var(--line);background:var(--surface);box-shadow:0 -6px 24px rgba(18,26,22,.06)}
.mobilenav a{flex:1;display:flex;flex-direction:column;align-items:center;gap:2px;padding:5px 2px;border-radius:8px;color:var(--muted);text-decoration:none;font-size:10.5px;font-weight:600;background:none;white-space:nowrap}
.mobilenav a span{font-size:16px;line-height:1.2}
.mobilenav a.on{color:var(--accent);background:var(--accent-soft)}

/* ---------- primitives ---------- */
.btn{display:inline-flex;align-items:center;gap:7px;padding:8px 13px;border:1px solid var(--line);border-radius:10px;background:var(--surface);cursor:pointer;font-size:13.5px;font-weight:600;color:var(--ink);text-decoration:none;white-space:nowrap;transition:border-color .12s,background .12s,transform .06s}
.btn:hover{border-color:var(--line-strong);background:var(--surface-2)}
.btn:active{transform:translateY(1px)}
.btn.primary{background:var(--accent);color:#fff;border-color:var(--accent)}
.btn.primary:hover{filter:brightness(1.05)}
.btn.ghost{border-color:transparent;background:transparent;color:var(--muted)}
.btn.ghost:hover{background:var(--surface-2);color:var(--ink)}
.btn.danger:hover{border-color:var(--bad);color:var(--bad)}
.btn.mini{padding:4px 9px;font-size:12px;border-radius:8px}
.iconbtn{border:none;background:transparent;color:var(--muted);cursor:pointer;border-radius:8px;padding:4px 6px;line-height:1}
.iconbtn:hover{background:var(--surface-2);color:var(--ink)}
input[type=search],input[type=text],select{padding:9px 12px;border:1px solid var(--line);border-radius:10px;font-size:14px;background:var(--surface);color:var(--ink);transition:border-color .12s}
input:focus,select:focus{border-color:var(--accent);outline:none;box-shadow:0 0 0 3px var(--accent-soft)}
input.wide{flex:1;min-width:220px}
label.field{display:block;font-size:12.5px;font-weight:650;color:var(--muted);margin:0 0 6px;letter-spacing:.02em}
.row{display:flex;gap:10px;flex-wrap:wrap;align-items:center}
.card,.pane{background:var(--surface);border:1px solid var(--line);border-radius:var(--r-md);padding:18px 20px;margin:14px 0;box-shadow:var(--shadow)}
.pane h3,.card h3{font-size:12.5px;font-weight:700;letter-spacing:.06em;color:var(--muted);margin:0 0 12px}
.sect{display:flex;align-items:center;gap:10px;margin:26px 0 10px}
.sect h2{font-size:16px;font-weight:700}
.sect .sub{margin-left:auto}
.chip{display:inline-flex;align-items:center;gap:5px;font-size:11.5px;font-weight:600;padding:2.5px 9px;border-radius:99px;background:var(--surface-2);border:1px solid var(--line);color:var(--muted);text-decoration:none;white-space:nowrap}
.chip.on{background:var(--accent-soft);color:var(--accent);border-color:transparent}
.chip.ok{color:var(--ok);border-color:color-mix(in srgb,var(--ok) 28%,transparent);background:color-mix(in srgb,var(--ok) 8%,transparent)}
.chip.bad{color:var(--bad);border-color:color-mix(in srgb,var(--bad) 30%,transparent);background:color-mix(in srgb,var(--bad) 7%,transparent)}
.chip.work{color:var(--accent);border-color:transparent;background:var(--accent-soft)}
.spin{display:inline-block;animation:sp 1s linear infinite}
@keyframes sp{to{transform:rotate(360deg)}}

/* ---------- avatars ---------- */
.av{width:22px;height:22px;border-radius:50%;display:inline-grid;place-items:center;font-size:9.5px;font-weight:750;color:#fff;border:2px solid var(--surface);margin-left:-6px;vertical-align:middle;flex:none}
.av:first-child{margin-left:0}
.av.sm{width:18px;height:18px;font-size:8px}
.av.lg{width:26px;height:26px;font-size:10px}
.avatars{display:inline-flex;align-items:center}
.sp0{background:var(--sp0)}.sp1{background:var(--sp1)}.sp2{background:var(--sp2)}.sp3{background:var(--sp3)}
.sp4{background:var(--sp4)}.sp5{background:var(--sp5)}.sp6{background:var(--sp6)}.sp7{background:var(--sp7)}
.ptag{border-radius:5px;padding:0 4px;font-weight:650;background:color-mix(in srgb,currentColor 10%,transparent);white-space:nowrap}
.ptag.sp0{color:var(--sp0)}.ptag.sp1{color:var(--sp1)}.ptag.sp2{color:var(--sp2)}.ptag.sp3{color:var(--sp3)}
.ptag.sp4{color:var(--sp4)}.ptag.sp5{color:var(--sp5)}.ptag.sp6{color:var(--sp6)}.ptag.sp7{color:var(--sp7)}

/* ---------- home ---------- */
.hero{display:flex;justify-content:space-between;align-items:flex-end;gap:16px;margin:4px 0 20px}
.hero .lead{color:var(--muted);font-size:14px;margin-top:6px;max-width:64ch}
.tiles{display:grid;grid-template-columns:repeat(3,1fr);gap:12px;margin:18px 0}
.tile{background:var(--surface);border:1px solid var(--line);border-radius:var(--r-md);padding:16px 18px;box-shadow:var(--shadow)}
.tile .l{color:var(--muted);font-size:12px;font-weight:650;letter-spacing:.05em}
.tile .n{font-size:28px;font-weight:750;letter-spacing:-.02em;margin-top:4px;line-height:1.1}
.tile .n em{font-style:normal;color:var(--bad);font-size:13px;font-weight:650;letter-spacing:0}
.tile .hint{font-size:12.5px;color:var(--muted);margin-top:2px}
.mcards{display:grid;grid-template-columns:1fr 1fr;gap:12px}
.mcard{display:flex;flex-direction:column;background:var(--surface);border:1px solid var(--line);border-radius:var(--r-md);padding:16px 18px;cursor:pointer;transition:transform .1s,border-color .12s,box-shadow .12s;box-shadow:var(--shadow);min-height:172px}
.mcard:hover{transform:translateY(-1px);border-color:var(--line-strong);box-shadow:0 2px 4px rgba(18,26,22,.05),0 14px 34px rgba(18,26,22,.08)}
.mcard .t{font-weight:680;font-size:15px;line-height:1.35;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;margin-bottom:6px}
.mcard p{margin:0;color:var(--muted);font-size:13.5px;line-height:1.55;display:-webkit-box;-webkit-line-clamp:3;-webkit-box-orient:vertical;overflow:hidden}
.mcard .foot{margin-top:auto;padding-top:12px;display:flex;align-items:center;gap:8px;color:var(--muted);font-size:12.5px;flex-wrap:wrap}
.mcard .foot .sp{width:1px;height:12px;background:var(--line)}
.statusdot{width:7px;height:7px;border-radius:50%;background:var(--line-strong);display:inline-block}
.statusdot.ok{background:var(--ok)}.statusdot.bad{background:var(--bad)}.statusdot.work{background:var(--accent)}

/* ---------- meeting ---------- */
.pagehead{display:flex;align-items:flex-start;justify-content:space-between;gap:16px;margin:2px 0 8px}
.pagehead .actions{display:flex;gap:8px;flex-shrink:0}
.metabar{display:flex;align-items:center;gap:8px;flex-wrap:wrap;color:var(--muted);font-size:12.5px;margin:6px 0 14px}
.metabar .sep{width:3px;height:3px;border-radius:50%;background:var(--line-strong)}
.player{display:flex;align-items:center;gap:12px;background:var(--surface);border:1px solid var(--line);border-radius:var(--r-lg);padding:14px 18px;margin:0 0 16px;box-shadow:var(--shadow)}
.pbtn{width:38px;height:38px;border-radius:50%;background:var(--accent);color:#fff;border:none;cursor:pointer;font-size:13px;display:grid;place-items:center;flex:none;transition:filter .12s}
.pbtn:hover{filter:brightness(1.08)}
.pbtn.sec{background:var(--surface-2);color:var(--ink);border:1px solid var(--line);width:30px;height:30px;font-size:11px}
.wave{flex:1;display:flex;align-items:center;gap:1px;height:38px;cursor:pointer;min-width:120px}
.wave i{flex:1;background:var(--line);border-radius:2px;min-height:3px;min-width:1px;transition:background .1s}
.player .wave{gap:0}
.wave i.on{background:var(--accent)}
.tl{font-variant-numeric:tabular-nums;font-size:12px;color:var(--muted);white-space:nowrap}
.speed{border:1px solid var(--line);background:var(--surface-2);border-radius:99px;padding:4px 10px;font-size:12px;font-weight:650;cursor:pointer;color:var(--ink)}
.mgrid{display:grid;grid-template-columns:minmax(0,44%) minmax(0,1fr);gap:16px;align-items:start}
.col{min-width:0;display:flex;flex-direction:column}
.col .pane:first-child{margin-top:0}
.tr{background:var(--surface);border:1px solid var(--line);border-radius:var(--r-md);box-shadow:var(--shadow);position:sticky;top:76px;max-height:calc(100vh - 100px);display:flex;flex-direction:column;overflow:hidden}
.tr-head{display:flex;align-items:center;gap:8px;padding:10px 12px;border-bottom:1px solid var(--line);background:var(--surface);flex-wrap:wrap;row-gap:6px}
.tr-head h3{margin:0;font-size:12.5px;letter-spacing:.06em;color:var(--muted)}
.tr-head input{margin-left:auto;max-width:none;flex:1;min-width:110px;padding:6px 10px;font-size:13px}
.tr-head{flex-wrap:wrap}
.tr-legend{display:flex;gap:6px;padding:8px 12px;border-bottom:1px solid var(--line);background:var(--surface-2)}
.legend{border:1px solid var(--line);background:var(--surface);border-radius:99px;padding:2px 10px 2px 4px;font-size:12px;font-weight:600;color:var(--muted);display:inline-flex;align-items:center;gap:4px;cursor:pointer;white-space:nowrap}
.legend:hover{color:var(--ink);border-color:var(--line-strong)}
.tr-body{overflow:auto;padding:6px}
.trow{display:grid;grid-template-columns:58px 26px 1fr;gap:9px;padding:7px 8px;border-radius:9px;align-items:baseline;position:relative;cursor:pointer}
.trow:hover{background:var(--surface-2)}
.trow.now{background:var(--accent-soft);box-shadow:inset 3px 0 0 var(--accent)}
.trow.hidden{display:none}
.trow .ts{font:12.5px var(--sans);color:var(--muted);font-variant-numeric:tabular-nums;padding-top:3px}
.trow .txt{font-size:15px;line-height:1.6}
.spk{border:none;background:none;cursor:pointer;padding:0}
.tools{position:absolute;right:6px;top:2px;display:none;gap:3px}
.trow:hover .tools{display:flex}
.tools button{border:1px solid var(--line);background:var(--surface);border-radius:7px;font-size:11px;padding:2px 7px;cursor:pointer;color:var(--muted)}
.tools button:hover{color:var(--ink);border-color:var(--line-strong)}
.trow.pickstart .ts{color:var(--accent);font-weight:700}
mark{background:var(--mark);border-radius:3px;padding:0 2px}
.headline{font-size:15.5px;font-weight:620;line-height:1.55;margin:0 0 14px;padding:12px 15px;background:var(--accent-soft);border-radius:10px}
.summary p{margin:0 0 12px;font-size:15px;line-height:1.75;max-width:72ch}
.summary p:last-child{margin-bottom:0}
.notes{margin:0;padding-left:18px}
.notes li{margin:0 0 7px;font-size:14px;line-height:1.6}
.notes li::marker{color:var(--accent)}
details.more{margin-top:4px}
details.more summary{cursor:pointer;color:var(--accent);font-size:13.5px;font-weight:600;list-style:none}
details.more summary::-webkit-details-marker{display:none}
details.more summary::before{content:"▸ ";color:var(--muted)}
details.more[open] summary::before{content:"▾ "}
.decisions,.questions,.insights{list-style:none;padding:0;margin:0}
.insights li{display:flex;gap:10px;padding:9px 0;border-bottom:1px dashed var(--line);font-size:14px;line-height:1.65}
.insights li:last-child{border-bottom:none;padding-bottom:0}
.decisions li,.questions li{display:flex;gap:10px;padding:9px 0;border-bottom:1px dashed var(--line);font-size:14px;line-height:1.6}
.decisions li:last-child,.questions li:last-child{border-bottom:none;padding-bottom:0}
.ico{flex:none;width:19px;height:19px;border-radius:50%;display:grid;place-items:center;font-size:10px;font-weight:700;background:var(--accent-soft);color:var(--accent);margin-top:2px}
.questions .ico{background:var(--surface-2);color:var(--muted);border:1px solid var(--line)}
.insights .ico{background:var(--surface-2);color:var(--accent);border:1px solid var(--line);font-size:9px}
.act{display:flex;gap:10px;align-items:flex-start;padding:9px 0;border-bottom:1px dashed var(--line);font-size:14px}
.act:last-child{border-bottom:none}
.act.overdue{color:var(--bad)}
.cbx{width:18px;height:18px;border-radius:6px;border:1.5px solid var(--line-strong);flex:none;margin-top:2px;display:grid;place-items:center;color:#fff;font-size:11px;cursor:pointer;background:var(--surface);transition:background .12s,border-color .12s}
.cbx:hover{border-color:var(--accent)}
.cbx.on{background:var(--accent);border-color:var(--accent)}
.atask{display:flex;flex-wrap:wrap;gap:7px;align-items:center}
.ameta{display:inline-flex;gap:5px;align-items:center;font-size:12.5px;color:var(--muted)}
.bar{height:8px;background:var(--surface-2);border-radius:99px;flex:1;overflow:hidden;border:1px solid var(--line)}
.bar i{display:block;height:100%;background:var(--accent);border-radius:99px}
.talk{display:flex;gap:10px;align-items:center;margin:8px 0;font-size:13.5px}
.spcard{border:1px solid var(--line);border-radius:12px;padding:12px 14px;margin:10px 0;background:var(--surface-2)}
.spcard .name{font-weight:680;font-size:14px}
.def{display:grid;grid-template-columns:118px 1fr;gap:8px;padding:5px 0;font-size:13.5px;line-height:1.55}
.def>span:first-child{color:var(--muted);font-weight:600;font-size:12.5px}
blockquote.quote{margin:8px 0;padding:8px 13px;border-left:3px solid var(--accent);background:var(--surface-2);border-radius:0 9px 9px 0;font-size:14px}
blockquote.quote:last-child{margin-bottom:0}
.evs{display:flex;flex-direction:column;gap:5px}
.evline{display:grid;grid-template-columns:50px 1fr;gap:9px;font-size:12.5px;color:var(--muted)}
audio{width:100%;margin:5px 0}
pre.transcript{white-space:pre-wrap;font:13px/1.6 ui-monospace,monospace;background:var(--surface-2);padding:14px;border-radius:10px}
.errline{color:var(--bad);font-size:13.5px;margin:6px 0}

/* ---------- tasks ---------- */
.owner-head{display:flex;gap:10px;align-items:center;justify-content:space-between;padding-bottom:10px;border-bottom:1px solid var(--line);margin-bottom:4px}
.owner{display:inline-flex;gap:9px;align-items:center;border-radius:9px;padding:3px 7px;cursor:pointer;font-weight:680}
.owner:hover{background:var(--accent-soft)}
.owner .meta{font-weight:500;color:var(--muted);font-size:12.5px}
.trow-task{display:flex;gap:11px;align-items:flex-start;padding:11px 0;border-bottom:1px dashed var(--line);font-size:14px}
.trow-task:last-child{border-bottom:none}
.trow-task .body{flex:1;min-width:0}
.trow-task .src{display:inline-flex;align-items:center;gap:5px;font-size:12px;color:var(--muted);text-decoration:none;margin-left:auto;white-space:nowrap;max-width:46%;overflow:hidden;text-overflow:ellipsis}
.trow-task .src:hover{color:var(--accent)}

/* ---------- ask ---------- */
.askhero{max-width:760px;margin:24px auto 0;text-align:center}
.askhero h1{font-size:26px}
.askhero .sub{max-width:56ch;margin:8px auto 0}
.sugg{display:flex;gap:8px;flex-wrap:wrap;justify-content:center;margin:18px 0}
.sugg a{background:var(--surface);border:1px solid var(--line);border-radius:99px;padding:7px 14px;font-size:13px;color:var(--muted);text-decoration:none;box-shadow:var(--shadow)}
.sugg a:hover{color:var(--ink);border-color:var(--line-strong)}
.chat{display:flex;flex-direction:column;gap:12px;max-width:760px;margin:8px auto 90px}
.bubble{max-width:82%;border-radius:16px;padding:12px 15px;font-size:14.5px;line-height:1.65}
.bubble.q{margin-left:auto;background:var(--accent);color:#fff;border-bottom-right-radius:6px}
.bubble.a{background:var(--surface);border:1px solid var(--line);border-bottom-left-radius:6px;box-shadow:var(--shadow);white-space:pre-wrap}
.cites{margin-top:10px;display:flex;flex-wrap:wrap;gap:6px}
.cite{display:inline-flex;align-items:center;gap:4px;font-size:11.5px;color:var(--accent);background:var(--accent-soft);border-radius:99px;padding:3px 10px;text-decoration:none;font-weight:600}
.cite:hover{filter:brightness(.97)}
.askbar{position:sticky;bottom:16px;background:var(--surface);border:1px solid var(--line);border-radius:99px;padding:8px 10px 8px 16px;display:flex;gap:10px;box-shadow:0 12px 36px rgba(18,26,22,.12);max-width:760px;margin:0 auto;align-items:center}
.askbar input{border:none;outline:none;flex:1;font:inherit;background:none;color:var(--ink);box-shadow:none}
.askbar .pbtn{width:32px;height:32px;font-size:12px}

/* ---------- search / settings ---------- */
.empty{text-align:center;padding:56px 20px;background:var(--surface);border:1px solid var(--line);border-radius:var(--r-lg);margin:20px 0;box-shadow:var(--shadow)}
.eg{font-size:40px;margin-bottom:10px;opacity:.9}
.empty p{max-width:46ch;margin:8px auto 14px}
.switch{display:inline-flex;border:1px solid var(--line);border-radius:99px;background:var(--surface-2);padding:2px}
.switch a{padding:4px 12px;border-radius:99px;font-size:12.5px;font-weight:650;color:var(--muted);text-decoration:none}
.switch a.on{background:var(--surface);color:var(--ink);box-shadow:var(--shadow)}

/* ---------- palette / toast / misc ---------- */
#pal{position:fixed;inset:0;background:rgba(10,14,12,.45);z-index:40;display:grid;place-items:start center;padding-top:12vh;backdrop-filter:blur(2px)}
#pal[hidden]{display:none}
.pal{width:min(560px,92vw);background:var(--surface);border:1px solid var(--line);border-radius:var(--r-md);box-shadow:0 24px 70px rgba(0,0,0,.28);overflow:hidden}
.pal input{width:100%;border:none;outline:none;padding:15px 18px;font:15.5px var(--sans);background:var(--surface);color:var(--ink);border-bottom:1px solid var(--line);box-shadow:none}
#palr{max-height:52vh;overflow:auto;padding:6px}
.palgroup{font-size:10.5px;font-weight:700;color:var(--muted);letter-spacing:.07em;padding:9px 11px 3px}
.palrow{padding:8px 12px;border-radius:9px;cursor:pointer;font-size:14px}
.palrow:hover,.palrow.sel{background:var(--accent-soft)}
.toast{position:fixed;bottom:20px;right:20px;background:var(--ink);color:var(--bg);padding:10px 16px;border-radius:11px;font-size:13.5px;opacity:0;transform:translateY(8px);transition:all .18s;z-index:50;pointer-events:none;box-shadow:0 10px 30px rgba(0,0,0,.2)}
.toast.on{opacity:1;transform:none}
.dropzone{position:fixed;inset:0;z-index:80;display:none;place-items:center;background:rgba(14,40,30,.52);backdrop-filter:blur(4px)}
.dropzone.on{display:grid}
.dropzone div{background:var(--surface);border:2px dashed var(--accent);border-radius:18px;padding:34px 48px;text-align:center;box-shadow:0 24px 70px rgba(0,0,0,.25)}
.dropzone b{display:block;font-size:20px;margin-bottom:4px}
.dropzone span{color:var(--muted);font-size:13.5px}
.notice{border-left:3px solid var(--warn);background:color-mix(in srgb,var(--warn) 8%,transparent);padding:11px 14px;border-radius:9px;margin:12px 0;font-size:13.5px}
.sk{background:var(--surface-2);border-radius:7px;height:11px;position:relative;overflow:hidden;margin:7px 0}
.sk::after{content:"";position:absolute;inset:0;background:linear-gradient(90deg,transparent,rgba(128,128,128,.13),transparent);animation:sh 1.2s infinite}
@keyframes sh{from{transform:translateX(-100%)}to{transform:translateX(100%)}}

/* ---------- today ---------- */
.mhead{display:flex;justify-content:space-between;gap:16px;align-items:flex-start;flex-wrap:wrap}
.mhead .actions{display:flex;gap:8px;flex-shrink:0;flex-wrap:wrap}
.needs{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:12px;margin:18px 0}
.need{padding:14px 16px;display:flex;flex-direction:column;gap:7px;margin:0;border-left:3px solid var(--hot)}
.need .k{font-size:12px;font-weight:700;color:var(--hot);letter-spacing:.02em}
.need .k.g{color:var(--accent)}
.need p{margin:0;font-size:14.5px;font-weight:600;line-height:1.4}
.need .meta{font-size:12.5px;color:var(--muted);display:flex;align-items:center;gap:6px}
.need .row{margin-top:auto;gap:6px;flex-wrap:wrap;display:flex}
.need .row>.btn{flex:0 0 auto}
.feat{display:grid;grid-template-columns:minmax(0,1.3fr) minmax(0,1fr);overflow:hidden;padding:0;margin:18px 0}
.feat .l{padding:20px;display:flex;flex-direction:column;gap:10px}
.feat .r{background:var(--surface-2);padding:20px;display:flex;flex-direction:column;gap:8px;border-left:1px solid var(--line)}
.feat h3{font-size:21px;letter-spacing:-.02em;line-height:1.2}
.feat h3 a{color:var(--ink);text-decoration:none}
.feat h3 a:hover{color:var(--accent)}
.feat blockquote{margin:0;font-size:15.5px;line-height:1.5;font-weight:500}
.feat .meta{display:flex;gap:8px;align-items:center;flex-wrap:wrap;font-size:13px;color:var(--muted)}
.dec{display:flex;gap:9px;align-items:flex-start;font-size:14px;padding:8px 10px;border:1px solid var(--line);border-radius:9px;background:var(--surface)}
.dec .tick{color:var(--accent);font-weight:800;line-height:1.4}
.yoursline{font-size:14px;padding:4px 0;color:var(--ink)}
.sec{font-size:13px;font-weight:700;display:flex;justify-content:space-between;align-items:baseline;gap:10px;letter-spacing:.01em;color:var(--ink);margin-bottom:4px}
.sec span{font-weight:500;color:var(--muted);font-size:12.5px}
.queuebar{display:flex;align-items:center;gap:8px;font-size:13px;color:var(--muted);padding:2px 2px 0}
.dot{width:8px;height:8px;border-radius:50%;background:var(--accent);flex:none;box-shadow:0 0 0 3px var(--accent-soft)}
.chip.hot{background:var(--hot-soft);color:var(--hot);border-color:transparent}
.chip.g{background:var(--accent-soft);color:var(--accent);border-color:transparent}
.mlist{padding:0;overflow:hidden}
.wk{font-size:12px;font-weight:700;color:var(--muted);padding:12px 16px 5px;border-top:1px solid var(--line);background:var(--surface-2);letter-spacing:.02em}
.wk:first-child{border-top:0}
.wk.hot{color:var(--hot)}
.li{display:grid;grid-template-columns:minmax(0,1fr) auto auto auto;gap:14px;align-items:center;padding:12px 16px;border-top:1px solid var(--line);font-size:14.5px;text-decoration:none;color:var(--ink)}
.li:first-child{border-top:0}
.li:hover{background:var(--surface-2)}
.li .t{font-weight:600;min-width:0}
.li .t small{display:block;font-weight:400;color:var(--muted);font-size:13px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;margin-top:1px}
.li .meta{color:var(--muted);font-size:12.5px;white-space:nowrap}
.wave.mini{height:30px;gap:1px;min-width:0;width:100%;cursor:default;flex:none}
.wave.mini i{min-height:2px}

/* ---------- menus ---------- */
.menu{position:relative;display:inline-block}
.menu summary{list-style:none}
.menu summary::-webkit-details-marker{display:none}
.menubody{position:absolute;right:0;top:calc(100% + 6px);z-index:20;min-width:190px;background:var(--surface);border:1px solid var(--line);border-radius:11px;box-shadow:0 14px 40px rgba(18,26,22,.16);padding:5px;display:flex;flex-direction:column;gap:1px}
.menuitem{border:0;background:none;text-align:left;padding:8px 10px;border-radius:7px;font:600 13.5px/1.3 var(--sans);color:var(--ink);cursor:pointer;text-decoration:none;display:block;width:100%}
.menuitem:hover{background:var(--surface-2)}
.menuitem.danger{color:var(--bad)}
.iconmenu{font-size:18px;line-height:1}

/* ---------- meeting tabs ---------- */
.mgrid{grid-template-columns:minmax(0,1fr) minmax(0,1.1fr)}
.mpane{padding:0;overflow:hidden}
.mpane .pane{border:0;box-shadow:none;margin:0;padding:16px 18px}
.tabseg{margin:12px 14px 0;width:max-content;max-width:calc(100% - 28px)}
.seg{display:flex;gap:4px;background:var(--surface-2);padding:4px;border-radius:10px;flex-wrap:wrap}
.segbtn{border:0;background:none;padding:6px 12px;border-radius:7px;font:600 13.5px var(--sans);color:var(--muted);cursor:pointer;text-decoration:none;white-space:nowrap}
.segbtn.on{background:var(--surface);color:var(--ink);box-shadow:0 1px 2px rgba(0,0,0,.08)}
.tabpane{display:none;padding:14px 18px 18px;flex-direction:column;gap:10px}
.tabpane.on{display:flex}
.tabpane .pane{padding:10px 0}
.namebanner{display:flex;gap:10px;align-items:center;flex-wrap:wrap;background:var(--hot-soft);padding:10px 12px;font-size:13.5px;border-bottom:1px solid var(--line)}
.namebanner .nbtext{flex:1;min-width:140px}
.namebanner .nbact{display:flex;gap:6px;align-items:center;flex-wrap:wrap;flex-basis:100%;justify-content:flex-end}
.namebanner .btn{min-height:30px;padding:4px 9px;font-size:12px}
.tr .player{border:0;border-radius:0;box-shadow:none;margin:0;padding:11px 12px;border-bottom:1px solid var(--line)}
.chip.series{background:var(--accent-soft);color:var(--accent);border-color:transparent}
.chipx{border:0;background:none;color:inherit;cursor:pointer;font-size:13px;padding:0 0 0 4px;line-height:1}
.chipx:hover{color:var(--bad)}
.ownerchip{border:0;background:none;color:var(--muted);font:600 12px var(--sans);display:inline-flex;align-items:center;gap:5px;cursor:pointer;padding:0}
.ownerchip:hover{color:var(--accent)}

/* ---------- tasks ---------- */
.task{display:grid;grid-template-columns:24px minmax(0,1fr) auto;gap:11px;align-items:start;padding:11px 16px;border-top:1px solid var(--line);font-size:14.5px}
.task:first-child{border-top:0}
.task:hover{background:var(--surface-2)}
.task .cbx{border-radius:50%;width:19px;height:19px}
.task .tt{min-width:0}
.task .tasktext{font-weight:500;line-height:1.45}
.task .taskmeta{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-top:3px;font-size:12.5px;color:var(--muted)}
.task .taskmeta .src{max-width:100%}
.task .taskright{display:flex;gap:7px;align-items:center;flex-wrap:wrap;justify-content:flex-end}
.dueinput{border:1px solid transparent;background:transparent;padding:3px 4px;font-size:12px;border-radius:6px;color:var(--muted);max-width:118px;opacity:0;width:0;min-width:0}
.task:hover .dueinput,.dueinput:focus{opacity:1;width:auto;min-width:112px;border-color:var(--line);background:var(--surface)}
.notask{border:0;background:none;color:var(--muted);font-size:12px;cursor:pointer;opacity:0;transition:opacity .12s;padding:2px 4px}
.task:hover .notask,.notask:focus-visible{opacity:1}
.notask:hover{color:var(--bad)}
.task.done .tasktext{text-decoration:line-through;opacity:.55}

/* ---------- ask ---------- */
.askg{display:grid;grid-template-columns:200px minmax(0,1fr);gap:20px;align-items:start}
.hist{display:flex;flex-direction:column;gap:2px;font-size:13.5px;position:sticky;top:76px}
.hist b{font-size:11px;color:var(--muted);font-weight:700;padding:0 8px 6px;letter-spacing:.07em}
.hist a{border-radius:8px;padding:8px;color:var(--muted);text-decoration:none;line-height:1.4}
.hist a:hover,.hist a.on{background:var(--surface);color:var(--ink);box-shadow:var(--shadow)}
.askmain{display:flex;flex-direction:column;gap:10px;min-width:0}
.qbox{display:flex;align-items:center;gap:10px;padding:7px 8px 7px 15px;margin:0;border-radius:14px}
.qbox input{flex:1;border:0;background:none;font:inherit;font-size:15.5px;color:var(--ink);outline:0;min-height:34px;box-shadow:none}
.qbox .pbtn{width:36px;height:36px;font-size:13px}
.scope{display:flex;gap:6px;flex-wrap:wrap}
.scope .scope{border:1px solid var(--line);background:var(--surface);border-radius:99px;padding:4px 12px;font-size:13px;font-weight:600;min-height:30px;color:var(--muted);text-decoration:none}
.scope .scope.on{border-color:var(--accent);color:var(--accent);background:var(--accent-soft)}
.asked{font-size:12.5px;color:var(--muted);margin:2px 2px 0}
.ans{padding:18px 20px;font-size:15.5px;line-height:1.7;white-space:normal}
.ans p{margin:0 0 12px}
.ans p:last-child{margin-bottom:0}
sup.c{display:inline-grid;place-items:center;min-width:18px;height:18px;border-radius:5px;background:var(--accent-soft);color:var(--accent);font-size:10.5px;font-weight:700;margin-left:2px;vertical-align:3px;padding:0 4px;line-height:1}
sup.c a{color:inherit;text-decoration:none}
.srcs{display:flex;flex-direction:column;gap:7px;border-top:1px solid var(--line);padding-top:12px;margin-top:14px}
.srcs .src{display:grid;grid-template-columns:22px minmax(0,1fr) auto;gap:10px;align-items:center;font-size:13.5px}
.srcs .src .n{font-size:12px;font-weight:700;color:var(--accent)}
.srcs .src b{font-weight:600}
.srcs .src q{color:var(--muted);font-style:normal;display:block;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;font-size:12.5px}
.srcs .mini{width:30px;height:30px;border-radius:50%;border:1px solid var(--line);background:var(--surface);display:grid;place-items:center;color:var(--accent);cursor:pointer;font-size:11px}
.srcs .mini:hover{border-color:var(--accent)}
.follow{display:flex;gap:7px;flex-wrap:wrap}
.follow .chip{border-style:dashed;background:none}
.recent{display:flex;gap:6px;flex-wrap:wrap;justify-content:center;margin-top:14px}
.recent b{width:100%;font-size:11px;letter-spacing:.07em;color:var(--muted)}
.recent .chip{border-style:solid}

/* ---------- people / series ---------- */
.peoplegrid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:12px;margin:16px 0}
.personcard{display:flex;gap:12px;align-items:flex-start;background:var(--surface);border:1px solid var(--line);border-radius:var(--r-md);padding:15px;box-shadow:var(--shadow);text-decoration:none;color:var(--ink);transition:border-color .12s,transform .1s}
.personcard:hover{border-color:var(--line-strong);transform:translateY(-1px)}
.personcard .pname{font-weight:700;font-size:15px;line-height:1.3}
.ph{display:flex;gap:14px;align-items:center;flex-wrap:wrap}
.ph .av{width:56px;height:56px;font-size:18px}
.cols3{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:12px;margin:16px 0}
.stat{padding:14px 16px;margin:0}
.stat b{font-size:25px;font-weight:750;display:block;letter-spacing:-.02em;line-height:1.1}
.stat b.hot{color:var(--hot)}
.stat span{font-size:12.5px;color:var(--muted)}
.two{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:16px;align-items:start}
.personrow{display:grid;grid-template-columns:8px minmax(0,1fr) auto;gap:9px;align-items:start;padding:9px 0;border-bottom:1px dashed var(--line);font-size:13.5px}
.personrow:last-child{border-bottom:0}
.personrow b{font-weight:600;line-height:1.4}
.dotline{width:7px;height:7px;border-radius:50%;background:var(--accent);margin-top:7px}
.email{white-space:pre-wrap;font:14px/1.65 ui-monospace,SFMono-Regular,Menlo,monospace;background:var(--surface-2);border:1px solid var(--line);border-radius:11px;padding:16px;margin:0}


/* ---------- identity: ribbon, highlighter, reading type ---------- */
button,input,select,textarea{font-family:inherit}
html.dark .btn.primary,html.dark .pbtn{color:#06231a}
.mobilenav a svg{width:19px;height:19px}
h1{font-size:28px;font-weight:780;letter-spacing:-.025em;line-height:1.12}
.pane h3,.card h3,.tr-head h3{text-transform:none;letter-spacing:-.005em;font-size:15px;color:var(--ink);font-weight:720}
label.field{text-transform:none;letter-spacing:0;font-size:13.5px;color:var(--ink)}
.palgroup,.hist b,.recent b,.tile .l{text-transform:none;letter-spacing:0;font-size:13px}
.sec{font-size:14px}
.top{display:none}
.mark{display:inline-flex;gap:2px;height:16px;align-items:stretch}
.mark i{width:6px;border-radius:2px}
.mark i:nth-child(1){height:60%;align-self:flex-end}.mark i:nth-child(3){height:80%;align-self:center}
.logo .dot{display:none}
.railsearch{display:flex;align-items:center;gap:8px;width:100%;background:var(--rail2);border:0;border-radius:9px;padding:9px 10px;color:var(--railmute);font:500 14px var(--sans);cursor:pointer;margin:0 0 12px;text-align:left}
.railsearch:hover{color:#fff}
.railsearch .kbd{margin-left:auto;background:none;border-color:#2b4b3e;color:var(--railmute)}
.rail nav a.on .cnt{background:var(--hl);color:#1c1600}
.acct{display:flex;align-items:center;gap:6px;padding:4px 4px 0}
.acct a{color:var(--railink);text-decoration:none;font-size:13.5px;font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;flex:1}
.acct a:hover{color:#fff}
.acct .iconbtn{color:var(--railmute)}
.acct .iconbtn:hover{background:var(--rail2);color:#fff}
.locality{letter-spacing:0;font-size:12px}
mark{background:var(--hl-soft);color:inherit;border-radius:3px;padding:0 .2em;box-decoration-break:clone;-webkit-box-decoration-break:clone}
mark.bad{background:color-mix(in srgb,var(--bad) 16%,transparent)}
.chip.hot{background:var(--hl-soft);color:var(--ink);border-color:transparent}
.hero{margin:6px 0 18px}
.hero .lead{font-size:16px;margin-top:6px}
.todo{padding:0;overflow:hidden}
.todo-row{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:16px;align-items:center;padding:14px 18px;border-top:1px solid var(--line)}
.todo-row:first-child{border-top:0}
.todo-text{font-size:15.5px;line-height:1.5;font-weight:500}
.todo-text .av{margin-right:2px}
.todo-text small{display:block;color:var(--muted);font-size:13.5px;font-weight:400;margin-top:2px}
.todo-acts{display:flex;gap:6px;align-items:center;flex-wrap:wrap;justify-content:flex-end}
.btn.mini{padding:6px 11px;font-size:13px}
.ribbon{display:flex;gap:0;height:8px;border-radius:4px;overflow:hidden;width:100%;background:var(--surface-2)}
.ribbon i{display:block;height:100%;flex:none}
.ribbon.big{height:24px;border-radius:7px;margin:14px 0 6px;gap:1px}
@media(prefers-reduced-motion:no-preference){
.ribbon.draw{clip-path:inset(0 100% 0 0);animation:draw 1.1s cubic-bezier(.2,.7,.2,1) .15s forwards}
@keyframes draw{to{clip-path:inset(0 0 0 0)}}
}
.rlegend{display:flex;gap:14px;flex-wrap:wrap;font-size:13px;color:var(--muted)}
.rl{display:inline-flex;align-items:center;gap:6px}
.rl i{width:9px;height:9px;border-radius:3px}
.rl i.quiet{background:var(--line-strong)}
.feat{grid-template-columns:minmax(0,1.5fr) minmax(0,1fr);border-radius:var(--r-lg)}
.feat.solo{grid-template-columns:minmax(0,1fr)}
.feat .l{padding:24px 26px;gap:4px}
.feat .r{padding:24px 22px;gap:14px;background:var(--surface-2)}
.feat .when{font-size:13.5px;color:var(--muted)}
.feat h3{font-size:27px;font-weight:780;letter-spacing:-.025em;line-height:1.15;margin-top:4px}
.feat .lede{font-size:16.5px;line-height:1.55;margin:12px 0 16px;max-width:64ch}
.dl{font-size:14.5px;line-height:1.5}
.dl b{display:block;font-size:13px;color:var(--muted);font-weight:650;margin-bottom:2px}
.li{grid-template-columns:minmax(0,1fr) 150px auto}
.li .hide{display:block}
.li .meta{justify-self:end}
.wk{background:none;font-size:13px;letter-spacing:0}
.mlist .wk{background:var(--surface-2)}
.texttabs{display:flex;gap:22px;padding:14px 20px 0;border-bottom:1px solid var(--line)}
.texttabs button{border:0;background:none;padding:0 0 11px;font:650 15px var(--sans);color:var(--muted);cursor:pointer;display:inline-flex;gap:6px;align-items:center}
.texttabs button span{font-size:12px;background:var(--surface-2);border-radius:99px;padding:0 7px;color:var(--muted)}
.texttabs button:hover{color:var(--ink)}
.texttabs button.on{color:var(--ink);box-shadow:inset 0 -2px var(--ink)}
.tabpane{padding:18px 22px 22px}
.tabpane .lead{font-size:19px;font-weight:720;line-height:1.4;letter-spacing:-.012em;margin:0 0 14px}
.points{margin:0 0 16px;padding:0;list-style:none;display:flex;flex-direction:column;gap:10px}
.points li{position:relative;padding-left:18px;font-family:var(--serif);font-size:16.5px;line-height:1.6}
.points li::before{content:"";position:absolute;left:2px;top:.72em;width:6px;height:6px;border-radius:50%;background:var(--accent)}
.summary p{font-family:var(--serif);font-size:17px;line-height:1.66;max-width:64ch}
.fullbrief{margin-top:14px;border-top:1px solid var(--line);padding-top:12px}
.fullbrief .summary{margin-top:12px}
.headline{font-weight:650}
.metabar{font-size:14px;display:block}
.wave.spk i{opacity:.38}
.wave.spk i.on{opacity:1}
.wave.spk i.quiet,.wave.spk i.on.quiet{background:var(--line-strong)}
.wave.spk i.sp0,.wave.spk i.on.sp0{background:var(--sp0)}.wave.spk i.sp1,.wave.spk i.on.sp1{background:var(--sp1)}
.wave.spk i.sp2,.wave.spk i.on.sp2{background:var(--sp2)}.wave.spk i.sp3,.wave.spk i.on.sp3{background:var(--sp3)}
.wave.spk i.sp4,.wave.spk i.on.sp4{background:var(--sp4)}.wave.spk i.sp5,.wave.spk i.on.sp5{background:var(--sp5)}
.wave.spk i.sp6,.wave.spk i.on.sp6{background:var(--sp6)}.wave.spk i.sp7,.wave.spk i.on.sp7{background:var(--sp7)}
.wave.spk i{border-radius:1px}
.pbtn{background:var(--ink);color:var(--surface)}
.namebanner{background:var(--hl-soft)}
.mgroup{display:flex;justify-content:space-between;gap:12px;padding:12px 16px 4px;font-size:13.5px;font-weight:650;color:var(--muted);text-decoration:none;border-top:1px solid var(--line)}
.mgroup span{font-weight:500}
.mgroup:hover{color:var(--accent)}
.mgroup + .task{border-top:0}
.plist{padding:0;overflow:hidden}
.prow{display:grid;grid-template-columns:auto minmax(0,1fr) auto;gap:14px;align-items:center;padding:12px 18px;border-top:1px solid var(--line);color:var(--ink);text-decoration:none}
.prow:first-child{border-top:0}
.prow:hover{background:var(--surface-2)}
.prow .av.lg{width:34px;height:34px;font-size:12px;border:0}
.pn b{display:block;font-size:15.5px;font-weight:700}
.pn small{color:var(--muted);font-size:13.5px}
.owes{font-size:14px;font-weight:600}
.need{border-left:0}
.stat b.hot{color:var(--ink)}

/* ---------- responsive ---------- */
@media(max-width:1080px){
.mgrid{grid-template-columns:1fr}
.tr{position:static;max-height:70vh}
.col{display:block}
.needs{grid-template-columns:repeat(2,minmax(0,1fr))}
.feat{grid-template-columns:1fr}
.feat .r{border-left:0;border-top:1px solid var(--line)}
.peoplegrid{grid-template-columns:repeat(2,minmax(0,1fr))}
.askg{grid-template-columns:1fr}
.hist{display:none}
}
@media(max-width:960px){
.top .btn{display:none}
.mobile-only{display:inline-flex}
.pill{display:none}
.brand{font-size:17px}
.pill{font-size:12.5px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;min-width:0;flex:1 1 auto}
.pill .kbd{display:none}
.top{flex-wrap:nowrap}
#themebtn{flex:none}
.shell{display:block}
.rail{display:none}
.brand{display:block}
.mobilenav{display:flex}
main{padding:16px 14px 92px}
h1{font-size:20px}
.top{padding:9px 12px}
.top .ctx{display:none}
.pill{max-width:none;margin-left:auto}
.hero{flex-direction:column;align-items:flex-start;gap:6px}
.needs{grid-template-columns:1fr}
.mcards{grid-template-columns:1fr}
.mcard{min-height:0}
.pagehead{flex-direction:column;gap:12px}
.pagehead .actions{flex-wrap:wrap}
.player{padding:11px 12px;gap:9px}
.pbtn.sec{display:none}
.wave{min-width:90px;height:34px}
.tr{max-height:65vh}
.trow{grid-template-columns:46px 24px 1fr;gap:7px;padding:6px}
.trow .txt{font-size:14.5px}
.bubble,.chat .bubble.q{max-width:94%}
.def{grid-template-columns:96px 1fr}
.metabar .sep{display:none}
.row.topics{flex-wrap:nowrap;overflow-x:auto;scrollbar-width:none;padding-bottom:2px}
.row.topics::-webkit-scrollbar{display:none}
.wave{gap:1px}
.wave i{min-width:2px}
.wave i:nth-child(4n+2),.wave i:nth-child(4n+3),.wave i:nth-child(4n+4){display:none}
.player .tl{padding:0 1px}
.tr-legend{overflow-x:auto;scrollbar-width:none;flex-wrap:nowrap}
.li{grid-template-columns:minmax(0,1fr) auto;gap:8px}
.li .hide{display:none}
.task{grid-template-columns:22px minmax(0,1fr);gap:9px}
.task .taskright{grid-column:2;justify-content:flex-start}
.dueinput{opacity:1;width:auto;min-width:112px;border-color:var(--line);background:var(--surface)}
.notask{opacity:1}
.cols3{grid-template-columns:1fr}
.two{grid-template-columns:1fr}
.peoplegrid{grid-template-columns:1fr}
.mhead .actions{width:100%}
.askbar{max-width:none}
}
@media(max-width:640px){
.feat .l,.feat .r{padding:15px}
.mlist .li{padding:11px 12px}
.wk{padding-left:12px;padding-right:12px}
.mpane .pane{padding:14px}
.tabpane{padding:12px 14px 16px}
.namebanner{padding:9px 10px}
.namebanner .nbact{width:100%}
.peoplegrid{grid-template-columns:1fr}
}
@media(max-width:960px){
.top{display:flex;align-items:center;gap:6px}
.top .brand{display:flex;align-items:center;gap:8px;margin-right:auto}
.li{grid-template-columns:minmax(0,1fr) auto}
.li .hide{display:none}
.todo-row{grid-template-columns:minmax(0,1fr)}
.todo-acts{justify-content:flex-start}
.feat .l,.feat .r{padding:18px}
.feat h3{font-size:22px}
.texttabs{padding:12px 14px 0}
.tabpane{padding:14px}
h1{font-size:23px}
}
</style></head><body>
<div class="shell">
<aside class="rail">
<div class="logo"><span class="mark" aria-hidden="true"><i class="sp4"></i><i class="sp0"></i><i class="sp3"></i></span> Huddle</div>
<button class="railsearch" type="button" onclick="document.getElementById('pal').hidden=false;document.getElementById('palq').focus()"><svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><circle cx="11" cy="11" r="7"/><path d="M20 20l-4-4"/></svg>Search or ask<span class="kbd">⌘K</span></button>
<nav>
<a href="/" class="$on_home"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M3 11l9-8 9 8"/><path d="M5 10v10h14V10"/></svg> Today</a>
<a href="/tasks" class="$on_tasks"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M4 12l5 5L20 6"/></svg> Tasks $cnt_tasks</a>
<a href="/people" class="$on_people"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><circle cx="9" cy="8" r="3"/><path d="M3 20c0-3.3 2.7-6 6-6s6 2.7 6 6"/><path d="M16 4a3 3 0 010 6M18 14c2 .8 3 2.8 3 5"/></svg> People</a>
<a href="/ask" class="$on_ask"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M12 3l1.8 5.2L19 10l-5.2 1.8L12 17l-1.8-5.2L5 10l5.2-1.8z"/></svg> Ask</a>
<a href="/settings" class="$on_settings"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><circle cx="12" cy="12" r="3"/><path d="M19 12a7 7 0 00-.1-1l2-1.5-2-3.4-2.3 1a7 7 0 00-1.7-1L14.5 3h-4l-.4 2.5a7 7 0 00-1.7 1l-2.3-1-2 3.4L6 10.5a7 7 0 000 2L4 14l2 3.4 2.3-1a7 7 0 001.7 1l.4 2.5h4l.4-2.5a7 7 0 001.7-1l2.3 1 2-3.4-2-1.5a7 7 0 00.1-1z"/></svg> Settings</a>
</nav>
<div class="rail-foot">
<form class="addform" method="post" action="/upload" enctype="multipart/form-data">
<label class="addbtn"><b>+ Add recording</b><span>or drop a file anywhere</span>
<input type="file" name="file" accept="audio/*,video/*,.mp3,.m4a,.wav,.mp4,.mov,.mkv,.webm,.ogg,.opus,.aac,.flac,.wma,.amr,.3gp,.aiff" onchange="if(this.files.length)this.form.submit()"></label>
</form>
<div class="acct"><a href="/settings#account" title="$user_email">$user_name</a><button class="iconbtn themebtn" title="Switch light or dark" aria-label="Switch light or dark"><svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><circle cx="12" cy="12" r="8"/><path d="M12 4a8 8 0 0 1 0 16z" fill="currentColor"/></svg></button></div>
<div class="locality">Everything stays on this machine</div>
</div>
</aside>
<div style="min-width:0">
<div class="top">
<span class="brand"><span class="mark" aria-hidden="true"><i class="sp4"></i><i class="sp0"></i><i class="sp3"></i></span> Huddle</span>
<a class="iconbtn" href="/search" title="Search" aria-label="Search"><svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><circle cx="11" cy="11" r="7"/><path d="M20 20l-4-4"/></svg></a>
<form method="post" action="/upload" enctype="multipart/form-data" style="margin:0">
<label class="iconbtn" title="Add recording" aria-label="Add recording">＋<input type="file" name="file" accept="audio/*,video/*,.mp3,.m4a,.wav,.mp4,.mov,.mkv,.webm,.ogg,.opus" style="display:none" onchange="if(this.files.length)this.form.submit()"></label>
</form>
<button class="iconbtn themebtn" title="Switch light or dark" aria-label="Switch light or dark"><svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><circle cx="12" cy="12" r="8"/><path d="M12 4a8 8 0 0 1 0 16z" fill="currentColor"/></svg></button>
</div>
<nav class="mobilenav">
<a href="/" class="$on_home"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true"><path d="M3 11l9-8 9 8"/><path d="M5 10v10h14V10"/></svg> Today</a>
<a href="/tasks" class="$on_tasks"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true"><path d="M4 12l5 5L20 6"/></svg> Tasks</a>
<a href="/people" class="$on_people"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true"><circle cx="9" cy="8" r="3"/><path d="M3 20c0-3.3 2.7-6 6-6s6 2.7 6 6"/><path d="M16 4a3 3 0 010 6M18 14c2 .8 3 2.8 3 5"/></svg> People</a>
<a href="/ask" class="$on_ask"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true"><path d="M12 3l1.8 5.2L19 10l-5.2 1.8L12 17l-1.8-5.2L5 10l5.2-1.8z"/></svg> Ask</a>
<a href="/settings" class="$on_settings"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true"><circle cx="12" cy="12" r="3"/><path d="M19 12a7 7 0 00-.1-1l2-1.5-2-3.4-2.3 1a7 7 0 00-1.7-1L14.5 3h-4l-.4 2.5a7 7 0 00-1.7 1l-2.3-1-2 3.4L6 10.5a7 7 0 000 2L4 14l2 3.4 2.3-1a7 7 0 001.7 1l.4 2.5h4l.4-2.5a7 7 0 001.7-1l2.3 1 2-3.4-2-1.5a7 7 0 00.1-1z"/></svg> Settings</a>
</nav>
<main>$body</main>
</div></div>
<div id="pal" hidden><div class="pal"><input id="palq" placeholder="Search or jump…"><div id="palr"></div></div></div>
<script src="/app.js"></script>
</body></html>
"""


# ---- accounts ---------------------------------------------------------------

SESSION_COOKIE = "huddle"


def safe_next(raw):
    raw = unquote((raw or "").strip())
    if not raw.startswith("/") or raw.startswith("//") or "\\" in raw or "\n" in raw or "\r" in raw:
        return "/"
    return raw


def _safe_filename(name):
    name = os.path.basename(name or "").replace("\x00", "").strip()
    name = re.sub(r"[^A-Za-z0-9._ -]", "-", name).strip(" .-")
    return name or "recording.bin"


_LOGIN_FAILS = {}
_LOGIN_LOCK = threading.Lock()
LOGIN_MAX_FAILS, LOGIN_WINDOW = 8, 600


def login_wait(ip):
    """Minutes until this address may try again, or 0."""
    now = time.time()
    with _LOGIN_LOCK:
        fails = [t for t in _LOGIN_FAILS.get(ip, []) if now - t < LOGIN_WINDOW]
        _LOGIN_FAILS[ip] = fails
        if len(fails) < LOGIN_MAX_FAILS:
            return 0
        return max(1, int((LOGIN_WINDOW - (now - fails[0])) // 60) + 1)


def login_failed(ip):
    with _LOGIN_LOCK:
        _LOGIN_FAILS.setdefault(ip, []).append(time.time())


def login_ok(ip):
    with _LOGIN_LOCK:
        _LOGIN_FAILS.pop(ip, None)


def page_auth(mode, error="", nxt="/", signup=True):
    err = f"<div class='notice'>{esc(error)}</div>" if error else ""
    if mode == "register":
        heading, lead = "Create an account", "Your meetings stay on this machine, separate from everyone else's."
        form = """
<form method="post" action="/register">
<label class="field" for="name">Name</label>
<input id="name" name="name" type="text" autocomplete="name" required>
<label class="field" for="email">Email</label>
<input id="email" name="email" type="email" autocomplete="username" required>
<label class="field" for="password">Password</label>
<input id="password" name="password" type="password" autocomplete="new-password" minlength="6" required>
<button class="btn primary" type="submit">Create account</button>
</form>
<p class="sub">Already have an account? <a href="/login">Sign in</a></p>"""
    else:
        heading, lead = "Sign in", "Each person's meetings, tasks, and voice profiles stay private."
        form = f"""
<form method="post" action="/login">
<input type="hidden" name="next" value="{esc(nxt)}">
<label class="field" for="email">Email</label>
<input id="email" name="email" type="email" autocomplete="username" required>
<label class="field" for="password">Password</label>
<input id="password" name="password" type="password" autocomplete="current-password" required>
<button class="btn primary" type="submit">Sign in</button>
</form>
{'<p class="sub">New here? <a href="/register">Create an account</a></p>' if signup else ''}"""
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{heading} · Huddle</title><style>
:root{{--bg:#f7f6f2;--surface:#fff;--ink:#141a17;--muted:#5d6a63;--line:#e7e4da;--accent:#177a55;--accent-soft:#e5f1ea;--bad:#b3261e;--r-md:14px}}
html.dark{{--bg:#0d1210;--surface:#151b18;--ink:#e9ece9;--muted:#94a29a;--line:#252e29;--accent:#43c08c;--accent-soft:rgba(67,192,140,.14)}}
*{{box-sizing:border-box}}
body{{margin:0;min-height:100vh;display:grid;place-items:center;background:var(--bg);color:var(--ink);font:15px/1.6 system-ui,sans-serif;padding:24px}}
.card{{width:min(420px,100%);background:var(--surface);border:1px solid var(--line);border-radius:var(--r-md);padding:28px 24px;box-shadow:0 8px 24px rgba(18,26,22,.05)}}
.logo{{display:flex;align-items:center;gap:10px;font-weight:750;margin-bottom:18px}}
.dot{{width:28px;height:28px;border-radius:10px;background:linear-gradient(140deg,var(--accent),#63cfa1);display:grid;place-items:center;color:#fff;font-size:13px;font-weight:800}}
h1{{font-size:24px;margin:0 0 6px}}
.sub{{color:var(--muted);font-size:13.5px}}
.field{{display:block;font-size:12px;font-weight:700;letter-spacing:.04em;color:var(--muted);margin:14px 0 6px}}
input{{width:100%;padding:10px 12px;border:1px solid var(--line);border-radius:10px;font-size:15px;background:var(--surface);color:var(--ink)}}
input:focus{{border-color:var(--accent);outline:none;box-shadow:0 0 0 3px var(--accent-soft)}}
.btn{{margin-top:16px;width:100%;padding:10px 14px;border:0;border-radius:10px;background:var(--accent);color:#fff;font-weight:700;font-size:15px;cursor:pointer}}
.notice{{background:#fde8e6;color:var(--bad);border-radius:10px;padding:10px 12px;margin:0 0 12px;font-size:14px}}
a{{color:var(--accent)}}
</style></head><body>
<div class="card"><div class="logo"><span class="dot">H</span> Huddle</div>
{err}<h1>{heading}</h1><p class="sub">{lead}</p>{form}
</div><script>try{{if(localStorage.getItem('huddle-theme')==='dark')document.documentElement.classList.add('dark')}}catch(e){{}}</script>
</body></html>"""


def _spawn(name, fn):
    """Run fn on a thread that still knows who is signed in."""
    user_id = store.uid()

    def run():
        token = store.CURRENT_USER.set(user_id)
        try:
            fn()
        finally:
            store.CURRENT_USER.reset(token)

    threading.Thread(target=run, name=name, daemon=True).start()


# ---- http handler -----------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):  # keep the console quiet
        pass

    def _send(self, text, code=200, ctype="text/html; charset=utf-8"):
        data = text.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        parsed = urlparse(self.path)
        path, qs = parsed.path, parse_qs(parsed.query)
        user = self._attach_user()
        try:
            if path == "/healthz":
                return self._send("ok", ctype="text/plain")
            if path.startswith("/fonts/"):
                return self._serve_font(path[len("/fonts/"):])
            if path == "/app.js":
                js, ctype = page_appjs()
                return self._send(js, ctype=ctype)
            if path == "/logout":
                # Signing out changes state, so it is POST only; a stray link just lands on the button.
                return self._redirect("/settings#account" if user else "/login")
            if path in ("/login", "/register"):
                if user:
                    return self._redirect("/")
                mode = "register" if path == "/register" else "login"
                if mode == "register" and not self._signup_open():
                    return self._send(page_auth(
                        "login", "New accounts can only be created on the Huddle computer.",
                        signup=False), code=403)
                nxt = safe_next((qs.get("next") or ["/"])[0]) if mode == "login" else "/"
                return self._send(page_auth(mode, "", nxt, signup=self._signup_open()))
            if not user:
                return self._redirect("/login?next=" + urllib.parse.quote(safe_next(self.path)))
            if path in ("/", ""):
                return self._send(page_home(uploaded=(qs.get("uploaded") or [""])[0] == "1"))
            if path == "/tasks":
                return self._send(page_tasks((qs.get("f", ["mine"])[0] or "mine")))
            if path == "/people":
                return self._send(page_people())
            if path.startswith("/person/"):
                return self._send(page_person(path.split("/", 2)[2]))
            if path == "/series":
                return self._send(page_series_list())
            if path.startswith("/series/"):
                sid = parse_id(path.split("/")[2])
                if sid is None:
                    return self._not_found()
                return self._send(page_series(sid))
            if path == "/ask":
                return self._send(page_ask(qs))
            if path == "/search":
                return self._send(page_search(qs))
            if path == "/settings":
                return self._send(page_settings((qs.get("pw") or [""])[0]))
            if path == "/palette":
                return self._send(json.dumps(self.palette(qs.get("q", [""])[0])), ctype="application/json")
            if path.startswith("/recording/"):
                rid = parse_id(path.split("/")[2])
                if rid is None:
                    return self._not_found()
                return self._serve_recording(rid)
            if path.startswith("/clip/"):
                return self._serve_clip(path)
            if path.startswith("/meeting/") and path.endswith("/followup"):
                mid = parse_id(path.split("/")[2])
                if mid is None:
                    return self._not_found()
                return self._send(page_followup(mid, fresh=(qs.get("fresh") or [""])[0] == "1"))
            if path.startswith("/meeting/"):
                mid = parse_id(path.split("/")[2])
                if mid is None or path.count("/") > 2:
                    return self._not_found()
                return self._send(page_meeting(mid))
            return self._not_found()
        except NotFound as nf:
            return self._send(nf.page, code=404)
        except Exception:  # noqa: BLE001
            log.exception("request failed: %s", path)
            return self._send(page_shell(SERVER_ERROR), code=500)

    def _not_found(self):
        return self._send(page_shell("<div class='empty'><b>Not found.</b></div>"), code=404)

    def palette(self, q):
        user_id = _uid()
        like = f"%{q}%"
        if q:
            meetings = store.all_rows(
                "select id, title, source_name from meetings where user_id=? and (title like ? or source_name like ?"
                " or summary like ?) order by id desc limit 5", (user_id, like, like, like))
        else:
            meetings = store.all_rows(
                "select id, title, source_name from meetings where user_id=? order by id desc limit 5", (user_id,))
        tasks = store.all_rows(
            "select a.meeting_id, a.task from action_items a join meetings m on m.id=a.meeting_id"
            " where a.done=0 and m.user_id=? and a.task like ? limit 5", (user_id, like)) if q else []
        return {"meetings": meetings, "tasks": tasks}

    def _serve_recording(self, mid):
        """Stream the archived recording with HTTP Range so seeking works."""
        if not store.one("select id from meetings where id=? and user_id=?", (mid, store.uid())):
            return self._send(page_shell("<div class='empty'><b>No recording is archived for this meeting yet.</b></div>"), code=404)
        path = WATCHER.recording_path(mid)
        if not path:
            return self._send(page_shell("<div class='empty'><b>No recording is archived for this meeting yet.</b></div>"), code=404)
        size = os.path.getsize(path)
        ctype = AUDIO_TYPES.get(os.path.splitext(path)[1].lower(), "video/mp4")
        span = parse_range(self.headers.get("Range"), size)
        if span == "unsatisfiable":
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{size}")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        start, end, code = (0, size - 1, 200) if span is None else (span[0], span[1], 206)
        length = end - start + 1
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        try:
            with open(path, "rb") as f:
                f.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = f.read(min(262144, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (ConnectionResetError, BrokenPipeError):
            pass

    def _serve_font(self, name):
        if not re.fullmatch(r"[a-z0-9-]+\.woff2", name or ""):
            return self._send("not found", 404, "text/plain")
        fpath = os.path.join(ROOT, "static", "fonts", name)
        if not os.path.isfile(fpath):
            return self._send("not found", 404, "text/plain")
        with open(fpath, "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", "font/woff2")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "public, max-age=31536000, immutable")
        self.end_headers()
        self.wfile.write(data)

    def _serve_clip(self, path):
        try:
            _, _, folder, name = path.split("/", 3)
        except ValueError:
            return self._send(page_shell("<div class='empty'><b>No such clip.</b></div>"), code=404)
        base = os.path.realpath(WATCHER.dirs_for(store.uid())["clips"])
        dest = os.path.realpath(os.path.join(base, unquote(folder), unquote(name)))
        if not dest.startswith(base + os.sep) or not os.path.isfile(dest):
            return self._send(page_shell("<div class='empty'><b>No such clip.</b></div>"), code=404)
        with open(dest, "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", "audio/mpeg")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        try:
            self.wfile.write(data)
        except (ConnectionResetError, BrokenPipeError):
            pass

    def _same_origin(self):
        """Refuse a POST that a browser sent from another site. Browsers send
        Origin (or at least Referer) on a POST; clients that send neither,
        like curl and the test suites, are allowed."""
        host = (self.headers.get("Host") or "").lower()
        origin = self.headers.get("Origin")
        if origin:
            return origin != "null" and urlparse(origin).netloc.lower() == host
        referer = self.headers.get("Referer")
        if referer:
            return urlparse(referer).netloc.lower() == host
        return True

    def _content_length(self, limit):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length < 0 or length > limit:
            raise BodyTooLarge()
        return length

    def _read_post(self):
        length = self._content_length(MAX_FORM_BYTES)
        return parse_qs(self.rfile.read(length).decode("utf-8", "replace"))

    def _cookie_token(self):
        for part in (self.headers.get("Cookie") or "").split(";"):
            name, _, value = part.strip().partition("=")
            if name == SESSION_COOKIE and value:
                return value
        return ""

    def _attach_user(self):
        user = store.user_by_session(self._cookie_token())
        store.CURRENT_USER.set(user["id"] if user else None)
        return user

    def _redirect(self, where, cookie=None, clear=False):
        self.send_response(303)
        self.send_header("Location", where)
        if cookie:
            self.send_header("Set-Cookie",
                             f"{SESSION_COOKIE}={cookie}; HttpOnly; SameSite=Lax; Path=/; Max-Age=2592000")
        if clear:
            self.send_header("Set-Cookie",
                             f"{SESSION_COOKIE}=; HttpOnly; SameSite=Lax; Path=/; Max-Age=0")
        self.end_headers()

    def _logout(self):
        store.delete_session(self._cookie_token())
        store.CURRENT_USER.set(None)
        self._redirect("/login", clear=True)

    def _is_local(self):
        return self.client_address[0] in ("127.0.0.1", "::1", "::ffff:127.0.0.1")

    def _post_login(self):
        form = self._read_post()
        email = (form.get("email") or [""])[0]
        password = (form.get("password") or [""])[0]
        nxt = safe_next((form.get("next") or ["/"])[0])
        ip = self.client_address[0]
        wait = login_wait(ip)
        if wait:
            return self._send(page_auth(
                "login", f"Too many wrong passwords. Try again in {wait} minute{'s' if wait != 1 else ''}.", nxt),
                code=429)
        user = store.authenticate(email, password)
        if not user:
            login_failed(ip)
            return self._send(page_auth("login", "That email or password is wrong.", nxt))
        if password in store.WEAK_PASSWORDS:
            if not self._is_local():
                login_failed(ip)
                return self._send(page_auth(
                    "login", "This account still has its starter password. Sign in on the Huddle "
                    "computer and set a new one in Settings.", nxt), code=403)
            nxt = "/settings?weak=1#account"
        login_ok(ip)
        self._redirect(nxt, cookie=store.create_session(user["id"]))

    def _signup_open(self):
        return self._is_local() or env("HUDDLE_OPEN_SIGNUP", "0") == "1"

    def _post_register(self):
        if not self._signup_open():
            return self._send(page_auth("login", "New accounts can only be created on the Huddle computer.",
                                    signup=False), code=403)
        form = self._read_post()
        try:
            user_id = store.create_user((form.get("name") or [""])[0],
                                        (form.get("email") or [""])[0],
                                        (form.get("password") or [""])[0])
        except ValueError as exc:
            return self._send(page_auth("register", str(exc)))
        self._redirect("/", cookie=store.create_session(user_id))

    def _post_upload(self):
        inbox = WATCHER.user_inbox(store.uid())
        tmp = None
        try:
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = 0
            if length > uploadutil.MAX_UPLOAD_BYTES + 256 * 1024:
                self.close_connection = True
            # Spooled beside the Inbox, not in it, so the watcher never sees a half-written file.
            filename, tmp = uploadutil.save_file_upload(
                self.rfile, length, self.headers.get("Content-Type"),
                os.path.join(os.path.dirname(inbox), "incoming"))
            safe = _safe_filename(filename)
            if not transcribe.is_audio(safe):
                raise ValueError("that file type is not a recording Huddle can transcribe")
            dest = Watcher.unique(inbox, safe)
            size = os.path.getsize(tmp)
            shutil.move(tmp, dest)
            tmp = None
        except ValueError as exc:
            self.close_connection = True
            return self._send(page_shell(f"<div class='notice'>{esc(exc)}</div>"), code=400)
        finally:
            if tmp and os.path.exists(tmp):
                os.remove(tmp)
        log.info("upload stored for user %s (%s bytes)", store.uid(), size)
        return self._redirect("/?uploaded=1")

    def do_POST(self):
        path = urlparse(self.path).path
        parts = path.strip("/").split("/")
        user = self._attach_user()
        try:
            if not self._same_origin():
                return self._send("cross-site request refused", code=403, ctype="text/plain")
            if len(parts) >= 2 and parts[0] in ("action", "meeting", "series") and parse_id(parts[1]) is None:
                return self._not_found()
            if len(parts) >= 4 and parts[0] == "meeting" and parts[2] == "series" and parse_id(parts[3]) is None:
                return self._not_found()
            if path == "/login":
                return self._post_login()
            if path == "/register":
                return self._post_register()
            if path == "/logout":
                return self._logout()
            if not user:
                return self._redirect("/login")
            if path == "/upload":
                return self._post_upload()
            if path == "/account/password":
                form = self._read_post()
                current = (form.get("current") or [""])[0]
                if not store.authenticate((store.user_by_id(store.uid()) or {}).get("email"), current):
                    return self._redirect("/settings?pw=wrong#account")
                try:
                    store.set_password(store.uid(), (form.get("new") or [""])[0])
                except ValueError:
                    return self._redirect("/settings?pw=short#account")
                return self._redirect("/settings?pw=saved#account")
            if path == "/digest":
                if store.uid() != store.owner_id():
                    return self._redirect("/tasks")
                written = WATCHER.write_digest(force=True)
                log.info("digest written: %s", written)
                return self._redirect("/tasks")
            if path == "/person" and len(parts) >= 2 and parts[1] == "rename":
                form = self._read_post()
                old = (form.get("old") or [""])[0]
                new = (form.get("new") or [""])[0]
                if store.rename_person(old, new):
                    for row in store.all_rows(
                            "select distinct meeting_id from action_items"
                            " where lower(owner)=lower(?) and meeting_id in"
                            " (select id from meetings where user_id=?)", (new, store.uid())):
                        retrieval.refresh(row["meeting_id"])
                return self._redirect("/tasks")
            if path.startswith("/settings/") and len(parts) >= 2:
                form = self._read_post()
                if parts[1] == "topics":
                    store.set_setting("topics", (form.get("topics") or [""])[0].strip())
                elif parts[1] == "vocab":
                    store.set_setting("vocabulary", (form.get("vocab") or [""])[0].strip())
                elif parts[1] == "style":
                    store.set_setting("style", (form.get("style") or ["general"])[0].strip())
                elif parts[1] == "speakers":
                    try:
                        lo = max(1, int((form.get("min") or ["2"])[0]))
                        hi = max(lo, int((form.get("max") or ["8"])[0]))
                        store.set_setting("speaker_min", str(lo))
                        store.set_setting("speaker_max", str(hi))
                    except ValueError:
                        pass
                elif parts[1] == "polish":
                    store.set_setting("auto_polish", "1" if (form.get("on") or [""])[0] == "1" else "")
                elif parts[1] == "queue":
                    if store.uid() == store.owner_id():
                        paused = "1" if (form.get("paused") or [""])[0] == "1" else ""
                        store.set_setting("queue_paused", paused)
                elif parts[1] == "voices" and len(parts) >= 3 and parts[2] == "delete":
                    store.delete_voice_profile((form.get("name") or [""])[0])
                return self._redirect("/settings")
            if len(parts) == 3 and parts[0] == "action" and parts[2] == "toggle" and parts[1].isdigit():
                row = store.one(
                    "select a.meeting_id from action_items a join meetings m on m.id=a.meeting_id"
                    " where a.id=? and m.user_id=?", (int(parts[1]), store.uid()))
                if not row:
                    return self._send("no", code=404, ctype="text/plain")
                store.run("update action_items set done = 1 - done where id=?", (int(parts[1]),))
                WATCHER.rewrite_markdown(row["meeting_id"])
                return self._send("ok", ctype="text/plain")
            if len(parts) == 3 and parts[0] == "action" and parts[2] == "done":
                row = store.one(
                    "select a.meeting_id from action_items a join meetings m on m.id=a.meeting_id"
                    " where a.id=? and m.user_id=?", (int(parts[1]), store.uid()))
                if not row:
                    return self._send("no", code=404, ctype="text/plain")
                store.run("update action_items set done=1 where id=?", (int(parts[1]),))
                WATCHER.rewrite_markdown(row["meeting_id"])
                return self._send("ok", ctype="text/plain")
            if len(parts) == 3 and parts[0] == "action" and parts[2] == "due" and parts[1].isdigit():
                form = self._read_post()
                due = (form.get("due") or [""])[0].strip()
                if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", due):
                    due = ""
                store.set_action_due(int(parts[1]), due, store.uid())
                row = store.one(
                    "select a.meeting_id from action_items a join meetings m on m.id=a.meeting_id"
                    " where a.id=? and m.user_id=?", (int(parts[1]), store.uid()))
                if row:
                    WATCHER.rewrite_markdown(row["meeting_id"])
                return self._send("ok", ctype="text/plain")
            if len(parts) == 3 and parts[0] == "action" and parts[2] == "dismiss" and parts[1].isdigit():
                store.dismiss_action(int(parts[1]), store.uid())
                return self._send("ok", ctype="text/plain")
            if len(parts) == 5 and parts[0] == "meeting" and parts[2] == "series" \
                    and parts[4] == "remove" and parts[1].isdigit():
                mid = int(parts[1])
                if store.one("select id from meetings where id=? and user_id=?", (mid, store.uid())):
                    try:
                        store.remove_meeting_from_series(mid, int(parts[3]), store.uid())
                    except ValueError:
                        pass
                return self._redirect(f"/meeting/{mid}")
            if len(parts) == 3 and parts[0] == "meeting":
                mid = int(parts[1])
                if not store.one("select id from meetings where id=? and user_id=?", (mid, store.uid())):
                    return self._redirect("/")
                if parts[2] == "rerun":
                    threading.Thread(target=WATCHER.reprocess, args=(mid,),
                                     name="huddle-rerun", daemon=True).start()
                    return self._redirect(f"/meeting/{mid}")
                if parts[2] == "polish":
                    def _polish(mid=mid):
                        try:
                            polish.polish(mid)
                            polish.suggest_speakers(mid)
                            WATCHER.rewrite_markdown(mid)
                            store.log_event(mid, "Manual polish finished")
                        except Exception as exc:  # noqa: BLE001
                            store.log_event(mid, f"Manual polish failed: {exc}")
                    _spawn("huddle-polish", _polish)
                    return self._redirect(f"/meeting/{mid}")
                if parts[2] == "unpolish":
                    polish.restore_raw(mid)
                    WATCHER.rewrite_markdown(mid)
                    store.log_event(mid, "Raw transcript restored")
                    return self._redirect(f"/meeting/{mid}")
                if parts[2] == "apply-suggestion":
                    form = self._read_post()
                    speaker = (form.get("speaker") or [""])[0]
                    name = (form.get("name") or [""])[0].strip()
                    if speaker and name:
                        store.run("update transcript_lines set speaker=? where meeting_id=? and speaker=?",
                                  (name, mid, speaker))
                        store.run("update action_items set owner=? where meeting_id=? and lower(owner)=lower(?)",
                                  (name, mid, speaker))
                        emb = store.meeting_voice(mid, speaker)
                        if emb:
                            import voices as _voices
                            _voices.save_profile(name, emb)
                        sugs = json.loads(store.one("select speaker_suggestions from meetings where id=?", (mid,))["speaker_suggestions"] or "[]")
                        sugs = [x for x in sugs if x.get("speaker") != speaker]
                        store.run("update meetings set speaker_suggestions=? where id=?",
                                  (json.dumps(sugs, ensure_ascii=False), mid))
                        store.log_event(mid, f"Applied suggestion: {speaker} is {name}")
                        WATCHER.rewrite_markdown(mid)
                        retrieval.refresh(mid)
                    return self._redirect(f"/meeting/{mid}")
                if parts[2] == "rebrief":
                    form = self._read_post()
                    replace = (form.get("replace") or [""])[0] == "1"
                    threading.Thread(target=WATCHER.rewrite_brief, args=(mid,),
                                     kwargs={"replace": replace},
                                     name="huddle-rebrief", daemon=True).start()
                    return self._redirect(f"/meeting/{mid}")
                if parts[2] == "style":
                    form = self._read_post()
                    style = (form.get("style") or [""])[0].strip()
                    if style not in summarize.STYLES:
                        style = ""
                    store.run("update meetings set summary_style=? where id=? and user_id=?",
                              (style, mid, store.uid()))
                    if (form.get("run") or [""])[0] == "1":
                        threading.Thread(target=WATCHER.resummarize, args=(mid,),
                                         name="huddle-resummarize", daemon=True).start()
                    return self._redirect(f"/meeting/{mid}")
                if parts[2] == "held":
                    form = self._read_post()
                    held = (form.get("held_on") or [""])[0].strip()
                    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", held):
                        held = ""
                    store.run("update meetings set held_on=? where id=? and user_id=?",
                              (held, mid, store.uid()))
                    retrieval.refresh(mid)
                    return self._redirect(f"/meeting/{mid}")
                if parts[2] == "resummarize":
                    threading.Thread(target=WATCHER.resummarize, args=(mid,),
                                     name="huddle-resummarize", daemon=True).start()
                    return self._redirect(f"/meeting/{mid}")
                if parts[2] == "rename":
                    form = self._read_post()
                    speaker = (form.get("speaker") or [""])[0]
                    name = (form.get("name") or [""])[0].strip()
                    if speaker and name:
                        store.run("update transcript_lines set speaker=? where meeting_id=? and speaker=?",
                                  (name, mid, speaker))
                        # Owners extracted before the rename keep the old label.
                        store.run("update action_items set owner=? where meeting_id=? and lower(owner)=lower(?)",
                                  (name, mid, speaker))
                        row = store.one("select speaker_suggestions from meetings where id=?", (mid,))
                        sugs = json.loads((row or {}).get("speaker_suggestions") or "[]")
                        sugs = [s for s in sugs if s.get("speaker") != speaker]
                        store.run("update meetings set speaker_suggestions=? where id=?",
                                  (json.dumps(sugs, ensure_ascii=False), mid))
                        store.log_event(mid, f"Named {speaker} as {name}")

                        def _enroll(mid=mid, speaker=speaker, name=name):
                            try:
                                WATCHER.ensure_meeting_voices(mid)
                                emb = store.meeting_voice(mid, speaker)
                                if emb:
                                    voices.save_profile(name, emb)
                                    store.log_event(mid, f"Voice profile saved for {name}")
                            except Exception as exc:  # noqa: BLE001
                                log.warning("voice enrollment failed: %s", exc)
                        _spawn("huddle-voice", _enroll)
                        WATCHER.rewrite_markdown(mid)
                        retrieval.refresh(mid)
                    return self._redirect(f"/meeting/{mid}")
                if parts[2] == "title":
                    form = self._read_post()
                    title = (form.get("title") or [""])[0].strip()
                    if title:
                        store.run("update meetings set title=? where id=? and user_id=?", (title, mid, store.uid()))
                        m = store.one("select * from meetings where id=? and user_id=?", (mid, store.uid()))
                        if m:
                            store.fts_update(mid, m["title"], m["summary"], m["transcript_text"])
                            WATCHER.rewrite_markdown(mid)
                    return self._redirect(f"/meeting/{mid}")
                if parts[2] == "clip":
                    form = self._read_post()
                    start = float((form.get("start") or ["0"])[0])
                    end = float((form.get("end") or ["0"])[0])
                    if end > start:
                        try:
                            WATCHER.make_clip(mid, start, end)
                        except Exception as exc:  # noqa: BLE001
                            log.exception("clip failed: %s", exc)
                    return self._redirect(f"/meeting/{mid}")
                if len(parts) == 3 and parts[2] == "series":
                    form = self._read_post()
                    store.add_meeting_to_series(mid, (form.get("name") or [""])[0], store.uid())
                    return self._redirect(f"/meeting/{mid}")
                if parts[2] == "delete":
                    store.run("delete from meetings where id=? and user_id=?", (mid, store.uid()))
                    retrieval.drop_meeting(mid)
                    return self._redirect("/")
                if parts[2] == "retry":
                    WATCHER.retry(mid)
                    return self._redirect(f"/meeting/{mid}")
            return self._redirect("/")
        except NotFound as nf:
            return self._send(nf.page, code=404)
        except BodyTooLarge:
            self.close_connection = True
            return self._send("request body is too large", code=413, ctype="text/plain")
        except Exception:  # noqa: BLE001
            log.exception("post failed: %s", path)
            return self._send(page_shell(SERVER_ERROR), code=500)


def main():
    port = int(env("HUDDLE_PORT", "8010"))
    store.init()
    store.fts_rebuild()
    retrieval.start_background_index()
    WATCHER.ensure_folders()
    # A restart interrupts a meeting mid-pipeline. Mark it honestly, then try
    # to put its original back in the Inbox so it resumes without a click.
    # Queued rows are left alone: their file is still waiting in the Inbox.
    stuck = store.all_rows("select id from meetings where status='working'")
    if stuck:
        store.run("update meetings set status='error', error='Interrupted by a restart'"
                  " where status='working'")
        for row in stuck:
            try:
                WATCHER.retry(row["id"])
            except Exception:  # noqa: BLE001
                log.exception("could not re-queue meeting %s after restart", row["id"])
    WATCHER.start()
    digest_path = os.path.join(WATCHER.out_dir, f"digest-{time.strftime('%Y-%m-%d')}.md")
    try:
        if os.path.isfile(digest_path) and os.path.getsize(digest_path) > 8000:
            WATCHER.write_digest(force=True)
    except OSError:
        pass
    bind = env("HUDDLE_BIND", "127.0.0.1")
    server = ThreadingHTTPServer((bind, port), Handler)
    log.info("Huddle listening on http://%s:%d — watching %s", bind, port, WATCHER.watch_dir)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        sys.exit(0)


if __name__ == "__main__":
    main()
