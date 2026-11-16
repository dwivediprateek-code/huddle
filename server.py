"""Huddle server: the web app on 127.0.0.1 and the process entry point.

Design system: see UI-001-DESIGN-SYSTEM.md and design-preview.html.
"""
import html
import json
import logging
import os
import re
import shutil
import sys
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote

import database as store
import summarize
import transcribe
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
                  env("HUDDLE_WHISPER_MODEL", "small"),
                  env("HUDDLE_LLM", "gemma4:12b"))


def esc(t):
    return html.escape(str(t or ""))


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
    return (f"<div class='empty'><div class='eg'>{glyph}</div><b>{title}</b>"
            f"<p class='muted'>{text}</p>{a}</div>")


def speakers_of(meeting_id, limit=3):
    rows = store.all_rows(
        "select speaker, sum(end-start) sec from transcript_lines where meeting_id=? and speaker!=''"
        " group by speaker order by sec desc limit ?", (meeting_id, limit))
    return [r["speaker"] for r in rows]


def nav_counts():
    meetings = store.one("select count(*) c from meetings")["c"]
    tasks = store.one("select count(*) c from action_items where done=0")["c"]
    return meetings, tasks


def page_shell(body, nav="home"):
    _, tasks = nav_counts()
    return PAGE.format(body=body,
                       on_home=("on" if nav == "home" else ""),
                       on_tasks=("on" if nav == "tasks" else ""),
                       on_ask=("on" if nav == "ask" else ""),
                       on_search=("on" if nav == "search" else ""),
                       on_settings=("on" if nav == "settings" else ""),
                       cnt_tasks=f"<span class='cnt'>{tasks}</span>")


def layout(body, nav="home"):
    return page_shell(body, nav)


# ---- pages ------------------------------------------------------------------

def page_home():
    meetings = store.all_rows("select * from meetings order by id desc limit 12")
    pending = [m for m in meetings if m["status"] in ("queued", "working")]
    inbox_files = 0
    inbox_names = []
    try:
        inbox_names = sorted(n for n in os.listdir(WATCHER.watch_dir)
                             if not n.startswith(".") and transcribe.is_audio(n))
        inbox_files = len([n for n in os.listdir(WATCHER.watch_dir) if not n.startswith(".")])
    except OSError:
        pass
    notice = ""
    if not summarize.ollama_ok(WATCHER.llm_model):
        notice += f'<div class="notice">Ollama is not answering at 127.0.0.1:11434, or {esc(WATCHER.llm_model)} is not pulled. Summaries will fail until it is running.</div>'
    if not os.path.isdir(WATCHER.watch_dir):
        notice += f'<div class="notice">The watch folder does not exist yet: <b>{esc(WATCHER.watch_dir)}</b>. Create it (or let pCloud sync) and drop recordings there.</div>'

    if not meetings:
        return page_shell(notice + empty_state(
            "◷", "No meetings yet",
            f"Drop a recording into <b>{esc(WATCHER.watch_dir)}</b> in pCloud. Huddle transcribes it, "
            "labels the speakers, and writes the summary here and into your pCloud folder.",
            ("/settings", "Check the setup")), nav="home")

    # tiles
    import datetime
    week_ago = (datetime.date.today() - datetime.timedelta(days=7)).strftime("%Y-%m-%d %H:%M")
    n_week = store.one("select count(*) c from meetings where status='done' and created >= ?",
                       (week_ago,))["c"]
    acts = store.open_actions()
    open_n = len([a for a in acts if not a["done"]])
    overdue_n = len([a for a in acts if a["overdue"]])
    talk_total = store.one(
        "select cast(coalesce(sum(l.end-l.start),0) as int) s from transcript_lines l"
        " join meetings m on m.id=l.meeting_id where m.status='done'")["s"]

    # needs attention
    attn = []
    for a in acts:
        if a["overdue"]:
            attn.append(f"<div class='act'><span class='cbx' data-act='{a['id']}'></span>"
                        f"<span>{esc(a['task'])} <span class='chip bad'>overdue · {esc(a['owner'] or 'no owner')}</span>"
                        f" — <a href=\"/meeting/{a['meeting_id']}\">{esc(a['title']) or esc(a['source_name'])}</a></span></div>")
    for m in meetings:
        if m["status"] == "error":
            attn.append(f"<div class='act'><span class='chip bad'>error</span><span>"
                        f"<a href=\"/meeting/{m['id']}\">{esc(m['title']) or esc(m['source_name'])}</a> — "
                        f"{esc((m['error'] or '')[:90])} "
                        f"<form style='display:inline' method='post' action='/meeting/{m['id']}/retry'>"
                        f"<button class='mini'>Retry</button></form></span></div>")
    attn_html = (f"<div class='card'><h3>Needs attention</h3>{''.join(attn)}</div>" if attn else "")

    cards = []
    for m in meetings:
        acts_open = store.db().execute(
            "select count(*) c from action_items where meeting_id=? and done=0", (m["id"],)).fetchone()["c"]
        avs = "".join(avatar(s, "sm") for s in speakers_of(m["id"]))
        title = esc(m["title"]) or esc(m["source_name"])
        if m["status"] == "working":
            inner = (f"<div class='sk' style='width:85%'></div><div class='sk' style='width:65%'></div>"
                     f"<div class='sk' style='width:75%'></div>")
            meta = f"<span class='meta'><span class='chip work'><span class='spin'>◌</span> {esc(m['detail'] or 'working')}</span></span>"
        else:
            if m["status"] == "error":
                inner = f"<p class='errline'>Processing failed — {esc((m['error'] or 'no details')[:140])}</p>"
            else:
                inner = f"<p>{esc(plain(m['summary'])[:220])}</p>"
            meta = (f"<span class='meta'><span class='chip {'ok' if m['status']=='done' else 'bad'}'>"
                    f"{m['status']}</span>"
                    + (f" · {int(m['duration']//60)} min" if m["duration"] else "")
                    + (f" · <span class='avatars'>{avs}</span>" if avs else "")
                    + (f" · ⚠ {acts_open} open" if acts_open else "")
                    + f" · {esc(m['created'][:10])}</span>")
        cards.append(f"<div class='mcard' onclick=\"location.href='/meeting/{m['id']}'\">"
                     f"<b>{title}</b>{inner}{meta}</div>")

    topic_list = [t.strip() for t in store.get_setting("topics", "").split(",") if t.strip()]
    topics_html = ""
    if topic_list:
        week = store.all_rows(
            "select transcript_text from meetings where status='done' and created >= ?", (week_ago,))
        corpus = " ".join(r["transcript_text"].lower() for r in week)
        chips = "".join(
            f"<a class='chip' href=\"/search?q={esc(t)}&kind=transcripts\">{esc(t)} × {corpus.count(t.lower())}</a> "
            for t in topic_list)
        topics_html = f"<div class='card'><h3>Topics this week</h3>{chips}</div>"

    queue_html = ""
    if inbox_names:
        current = store.one("select title, source_name from meetings where status='working' order by id desc limit 1")
        waiters = "".join(f"<div class='act'><span class='chip'>queued</span><span>{esc(n)}</span></div>"
                           for n in inbox_names[:6])
        note = (f"Waiting for <b>{esc(current['title'] or current['source_name'])}</b> to finish"
                if current else "The next one starts shortly")
        queue_html = (f"<div class='card'><h3>Queue</h3><p class='sub' style='margin:0 0 8px'>"
                      f"Recordings process one at a time — {note}.</p>{waiters}</div>")

    body = notice + queue_html + f"""
<h1>Good day</h1><div class="sub">{esc(datetime.date.today().strftime('%A, %d %b'))} · {inbox_files} file(s) waiting in the Inbox · {len(pending)} processing</div>
<div class="tiles">
  <div class="tile" onclick="location.href='/'"><div class="n">{n_week}</div><div class="l">Meetings this week</div></div>
  <div class="tile" onclick="location.href='/tasks'"><div class="n">{open_n}{' <em>' + str(overdue_n) + ' overdue</em>' if overdue_n else ''}</div><div class="l">Open action items</div></div>
  <div class="tile"><div class="n">{talk_total // 3600}h {talk_total % 3600 // 60}m</div><div class="l">Talk time captured</div></div>
</div>
{attn_html}
<div class="card"><h3>Recent meetings</h3><div class="mcards">{'' .join(cards)}</div></div>
{topics_html}"""
    return page_shell(body, nav="home")


def page_tasks(f="open"):
    people = store.known_people()
    actions = store.open_actions()
    owners, done_rows = {}, []
    for a in actions:
        (done_rows if a["done"] else owners.setdefault(a["owner"] or "(no owner)", [])).append(a)
    kinds = [("open", "Open"), ("overdue", "Overdue"), ("all", "Everything"), ("done", "Done")]
    chips = " ".join(f"<a class='chip {'on' if k == f else ''}' href='/tasks?f={k}'>{label}</a>"
                     for k, label in kinds)
    secs = []
    shown = 0
    for owner in sorted(owners, key=lambda o: (o == "(no owner)", o.lower())):
        items = sorted(owners[owner], key=lambda a: (not a["overdue"], a["due"] or "9999-99-99"))
        if f == "overdue":
            items = [a for a in items if a["overdue"]]
        if not items:
            continue
        shown += len(items)
        lis = "".join(
            f"<div class=\"act{' overdue' if a['overdue'] else ''}\">"
            f"<span class='cbx' data-act='{a['id']}'></span><span>{decorate(a['task'], people)}"
            + (f" <span class='chip bad'>due {esc(a['due'])}</span>" if a["overdue"] else
               f" <span class='chip'>due {esc(a['due'])}</span>" if a["due"] else "")
            + f" — <a href=\"/meeting/{a['meeting_id']}\">{esc(a['title']) or esc(a['source_name'])}</a></span></div>"
            for a in items)
        secs.append(f"<div class='card'><div class='owner-head'>"
                    f"<span class='owner' data-owner=\"{esc(owner)}\" title='Click to rename'>"
                    f"{avatar(owner, 'sm')} <b>{esc(owner)}</b></span>"
                    f"<span class='chip'>{len(items)} open</span></div>{lis}</div>")
    if f != "done" and not secs:
        secs.append(empty_state("✓", "Nothing open",
                                "Drop a recording in the Inbox and Huddle will find the actions."))
    done_html = ""
    if f in ("done", "all") and done_rows:
        lis = "".join(
            f"<div class='act'><span class='cbx on' data-act='{a['id']}'>✓</span>"
            f"<span class='strike'>{esc(a['task'])}</span>"
            f"<a href='/meeting/{a['meeting_id']}'>{esc(a['title']) or esc(a['source_name'])}</a></div>"
            for a in done_rows[-50:])
        done_html = f"<div class='card'><h3>Done</h3>{lis}</div>"
    body = (f"<div class='row' style='justify-content:space-between'><h1>Tasks</h1>"
            f"<form method='post' action='/digest'><button class='go'>Write this week's digest</button></form></div>"
            f"<div class='row' style='margin:10px 0'>{chips}</div>"
            + "".join(secs) + done_html)
    return page_shell(body, nav="tasks")


STOP = {"what", "did", "we", "the", "about", "was", "were", "have", "has", "who", "when",
        "where", "why", "how", "and", "for", "with", "that", "this", "from", "our", "you",
        "your", "they", "them", "there", "their", "are", "is", "to", "of", "in", "on", "it",
        "be", "any", "can", "should", "would", "could", "do", "does", "say", "said", "tell",
        "me", "us", "my", "i", "a", "an", "at", "by", "or", "not", "no", "yes", "get", "got"}


def question_keywords(q):
    words = re.findall(r"[a-zA-Z0-9]+", q.lower())
    return [w for w in words if len(w) > 2 and w not in STOP][:8]


def ask_search(q, limit=60):
    """Find transcript lines matching any keyword, ranked by how many keywords hit."""
    kws = question_keywords(q)
    if not kws:
        return []
    clauses = " or ".join(["l.text like ?"] * len(kws))
    rows = store.all_rows(
        f"select m.id, m.title, l.start, l.text from transcript_lines l"
        f" join meetings m on m.id = l.meeting_id"
        f" where ({clauses}) and m.status='done' order by m.id desc limit 400",
        tuple(f"%{k}%" for k in kws))
    scored = []
    for r in rows:
        low = r["text"].lower()
        score = sum(1 for k in kws if k in low)
        scored.append((score, r))
    scored.sort(key=lambda x: -x[0])
    return [r for _, r in scored[:limit]]


def page_ask(qs):
    q = (qs.get("q", [""])[0] or "").strip()
    form = ("<form action='/ask' method='get' class='askbar'><input type='search' name='q' "
            f"placeholder='Ask about any meeting…' value=\"{esc(q)}\">"
            "<button class='pbtn' type='submit'>↑</button></form>")
    head = "<h1>Ask Huddle</h1><div class='sub'>Answers come only from your transcripts, with citations. Nothing leaves this computer.</div>"
    if not q:
        return page_shell(head + form, nav="ask")
    chat = [f"<div class='bubble q'>{esc(q)}</div>"]
    if not summarize.ollama_ok(WATCHER.llm_model):
        chat.append("<div class='bubble a'>Ollama is not answering right now, so Huddle cannot answer. Start Ollama and ask again.</div>")
    else:
        rows = ask_search(q)
        excerpts, seen_mids = [], set()
        for r in rows:
            title = r["title"] or "Meeting"
            if r["id"] in seen_mids:
                group = next((e for e in excerpts if e["mid"] == r["id"]), None)
                if group and len(group["lines"]) < 10:
                    group["lines"].append(f"[{transcribe.format_ts(r['start'])}] {r['text']}")
                continue
            seen_mids.add(r["id"])
            excerpts.append({"mid": r["id"], "title": title,
                             "lines": [f"[{transcribe.format_ts(r['start'])}] {r['text']}"]})
        if not excerpts:
            chat.append("<div class='bubble a'>No transcript mentions that. Try another wording, or check the Search page.</div>")
        else:
            blocks = [f"=== {e['title']} ===\n" + "\n".join(e["lines"]) for e in excerpts]
            try:
                ans = summarize.answer(q, blocks, WATCHER.llm_model)
            except Exception as exc:  # noqa: BLE001
                ans = f"The model call failed: {exc}"
            if not (ans or "").strip():
                ans = "The model returned an empty answer. Try rephrasing the question."
            text = decorate(ans)
            title_to_mid = {e["title"]: e["mid"] for e in excerpts}

            def cite(mo):
                title, ts = mo.group(1), mo.group(2)
                mid = title_to_mid.get(html.unescape(title))
                if not mid:
                    return mo.group(0)
                return (f"<a class='cite' href='/meeting/{mid}'>▦ {title}, {ts}</a>")
            text = re.sub(r"\[([^,\]]+), (\d{2}:\d{2}:\d{2})\]", cite, text)
            cites = " ".join(f"<a class='cite' href='/meeting/{e['mid']}'>▦ {esc(e['title'])}</a>"
                             for e in excerpts)
            chat.append(f"<div class='bubble a'>{text}<div class='cites'>{cites}</div></div>")
    body = head + f"<div class='chat'>{''.join(chat)}</div>" + form
    return page_shell(body, nav="ask")


def page_search(qs):
    q = (qs.get("q", [""])[0] or "").strip()
    kind = (qs.get("kind", ["all"])[0] or "all")
    kinds = [("all", "Everything"), ("transcripts", "Transcripts"), ("decisions", "Decisions"),
             ("questions", "Questions"), ("actions", "Action items")]
    chips = " ".join(f"<a class='chip {'on' if k == kind else ''}' href=\"/search?q={esc(q)}&kind={k}\">{label}</a>"
                     for k, label in kinds)
    head = (f"<h1>Search</h1><form action='/search' method='get' class='askbar'>"
            f"<input type='search' name='q' placeholder='Search everything…' value=\"{esc(q)}\">"
            f"<input type='hidden' name='kind' value=\"{esc(kind)}\">"
            f"<button class='pbtn' type='submit'>⌕</button></form>"
            f"<div class='row' style='margin:12px 0'>{chips}</div>")
    if q:
        hits = store.search(q, kind)
        if hits:
            body = head + "".join(
                f"<div class='mcard' onclick=\"location.href='/meeting/{h['id']}'\"><b>{esc(h['title']) or 'Meeting'}</b> "
                f"<span class='chip'>{h['kind']}</span> <small class='muted'>{esc(h['created'][:16])}</small>"
                f"<p>…{esc(plain(h['snippet']))}…</p></div>" for h in hits)
        else:
            body = head + empty_state("⌕", "Nothing found",
                                      "Try another wording — search looks inside transcripts, decisions, questions, and action items.")
        return page_shell(body, nav="search")
    return page_shell(head, nav="search")


def page_meeting(mid):
    m = store.one("select * from meetings where id=?", (mid,))
    if not m:
        return page_shell("<div class='empty'><b>That meeting is gone.</b></div>", nav="home")
    acts = store.all_rows("select * from action_items where meeting_id=? order by position", (mid,))
    lines = store.all_rows("select * from transcript_lines where meeting_id=? order by position", (mid,))
    events = store.all_rows("select * from events where meeting_id=? order by id", (mid,))
    decisions = json.loads(m["decisions"])
    questions = json.loads(m["open_questions"])
    topics = json.loads(m["topics"])
    insights = json.loads(m["insights"]) if m["insights"] else []
    detailed_notes = json.loads(m["detailed_notes"]) if m["detailed_notes"] else []
    speaker_profiles = json.loads(m["speaker_profiles"]) if m["speaker_profiles"] else []
    quotes = json.loads(m["quotes"]) if m["quotes"] else []
    headline = m["headline"] or ""
    topic_list = [t for t in store.get_setting("topics", "").split(",") if t.strip()]
    can_play = WATCHER.recording_path(mid) is not None

    # talk-time share per speaker
    talk = {}
    for l in lines:
        if l["speaker"]:
            talk[l["speaker"]] = talk.get(l["speaker"], 0.0) + max(0.0, (l["end"] or 0) - (l["start"] or 0))
    total_talk = sum(talk.values())
    talk_html = ""
    if total_talk > 10:
        bars = "".join(
            f"<div class='talk'>{avatar(spk)}<span style='min-width:100px'>{esc(spk)}</span>"
            f"<div class='bar'><i style='width:{int(100 * secs / total_talk)}%'></i></div>"
            f"<span class='muted'>{int(100 * secs / total_talk)}%</span></div>"
            for spk, secs in sorted(talk.items(), key=lambda kv: -kv[1]))
        talk_html = f"<div class='pane'><h3>Talk time</h3>{bars}</div>"

    profiles_html = ""
    if speaker_profiles:
        cards = []
        for p in speaker_profiles:
            pats = "".join(f"<li>{esc(x)}</li>" for x in p.get("patterns") or [])
            cards.append(
                f"<div class='spcard'><div class='row'>{avatar(p.get('speaker'))}"
                f"<b>{esc(p.get('speaker'))}</b>"
                + (f" <span class='chip'>{esc(p.get('mood'))}</span>" if p.get("mood") else "")
                + "</div>"
                + (f"<div class='def'><span>Tone</span><span>{esc(p.get('tone'))}</span></div>" if p.get("tone") else "")
                + (f"<div class='def'><span>Demeanour</span><span>{esc(p.get('demeanour'))}</span></div>" if p.get("demeanour") else "")
                + (f"<div class='def'><span>Style</span><span>{esc(p.get('style'))}</span></div>" if p.get("style") else "")
                + (f"<ul class='notes' style='margin-top:8px'>{pats}</ul>" if pats else "")
                + (f"<blockquote class='quote'>{esc(p.get('evidence'))}</blockquote>" if p.get("evidence") else "")
                + "</div>")
        profiles_html = ("<div class='pane'><h3>Speaker style &amp; tone</h3>"
                         "<p class='sub' style='margin:0 0 6px'>Inferred from how each person speaks — "
                         "word choice, rhythm, question patterns, mood cues.</p>"
                         + "".join(cards) + "</div>")

    def tline_html(l):
        spk = esc(l["speaker"])
        chip = (f"<button class='spk' data-speaker=\"{spk}\" title='Click to rename'>{avatar(l['speaker'])}</button>"
                if spk else "")
        text = esc(l["text"])
        for topic in topic_list:
            text = re.sub(rf"\b({re.escape(topic.strip())})\b", r"<mark>\1</mark>", text, flags=re.I)
        tools = ("<span class='tools'><button class='clipbtn' title='Clip from here'>✂</button>"
                 "<button class='copybtn' title='Copy line'>¶</button></span>") if can_play else ""
        return (f"<div class='trow' data-start='{l['start']:.2f}'>"
                f"<span class='ts'>{esc(transcribe.format_ts(l['start']))}</span> {chip}"
                f"<span class='txt' data-raw=\"{esc(l['text'])}\">{text}</span>{tools}</div>")
    transcript_html = "".join(tline_html(l) for l in lines)
    if not transcript_html and m["transcript_text"]:
        transcript_html = f"<pre class='transcript'>{esc(m['transcript_text'])}</pre>"

    facts = [esc(m["created"][:16])]
    if m["duration"]:
        facts.append(f"{int(m['duration']//60)} min")
    if m["language"]:
        facts.append(esc(m["language"]))
    if m["speakers"]:
        facts.append(f"{m['speakers']} speakers")
    topics_html = " ".join(f"<span class='chip'>{esc(t)}</span>" for t in topics)
    clips = WATCHER.clips_for(mid)
    clips_html = ""
    if clips:
        clips_html = ("<div class='pane'><h3>Clips</h3>" + "".join(
            f"<audio controls preload='none' src='/clip/{esc(m['folder'])}/{esc(c)}' style='width:100%;margin:4px 0'></audio> "
            f"<small class='muted'>{esc(c)}</small><br>" for c in clips) + "</div>")

    if m["status"] in ("working", "queued", "error"):
        timeline = "".join(
            f"<div class='evline'><span class='dot { 'ok' if m['status']=='done' else ''}'></span>"
            f"<span>{esc(e['created'][11:16])}</span><span>{esc(e['text'])}</span></div>" for e in events)
        left = (f"<div class='pane'><h3>Processing — {esc(m['detail'] or m['status'])}</h3>"
                + ("<div class='sk' style='width:90%'></div><div class='sk' style='width:70%'></div>"
                   "<div class='sk' style='width:80%'></div>" if m["status"] == "working" else "")
                + (f"<div class='notice'>{esc(m['error'])}</div>" if m["error"] else "")
                + (f"<form method='post' action='/meeting/{mid}/retry' style='margin:10px 0'>"
                   f"<button class='go'>Retry this recording</button></form>" if m["status"] == "error" else "")
                + f"<div class='evs'>{timeline}</div></div>")
    else:
        people = people_for(mid)
        act_html = "<div class='acts'>" + "".join(
            f"<div class='act'><span class='cbx {'on' if a['done'] else ''}' data-act='{a['id']}'>{'✓' if a['done'] else ''}</span>"
            f"<span class='atask'><span class=\"{'strike' if a['done'] else ''}\">{decorate(a['task'], people)}</span>"
            + (f"<span class='ameta'>{avatar(a['owner'])} {esc(a['owner'])}</span>" if a["owner"] else "")
            + (f"<span class='chip'>due {esc(a['due'])}</span>" if a["due"] else "")
            + "</span></div>" for a in acts) + "</div>"
        if not acts:
            act_html = "<p class='muted'>No action items were found.</p>"
        left = f"""
<div class="pane summary-pane"><h3>Summary</h3>{f'<p class="headline">{decorate(headline, people)}</p>' if headline else ''}<div class="summary">{summary_html(m['summary'], people)}</div></div>
{('<div class="pane"><h3>Key insights</h3>' + icon_list(insights, '◈', 'insights', people) + '</div>') if insights else ''}
{('<div class="pane"><h3>Detailed notes</h3><ul class="notes">' + ''.join(f'<li>{decorate(n, people)}</li>' for n in detailed_notes) + '</ul></div>') if detailed_notes else ''}
{('<div class="pane"><h3>Decisions</h3>' + icon_list(decisions, '✓', 'decisions', people) + '</div>') if decisions else ''}
{('<div class="pane"><h3>Open questions</h3>' + icon_list(questions, '?', 'questions', people) + '</div>') if questions else ''}
{('<div class="pane"><h3>In their words</h3>' + ''.join(f'<blockquote class="quote">{decorate(q, people)}</blockquote>' for q in quotes) + '</div>') if quotes else ''}
<div class="pane"><h3>Action items</h3>{act_html}</div>
{profiles_html}
{talk_html}
{clips_html}"""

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
            except Exception as exc:  # noqa: BLE001
                log.warning("peaks (lazy) failed: %s", exc)
                peaks = [0.5] * 160
        wave = "".join(f"<i style='height:{max(8, int(p * 100))}%'></i>" for p in peaks)
        player = (f"<div class='player' data-mid='{mid}'>"
                  f"<button class='pbtn' id='pp'>▶</button>"
                  f"<button class='pbtn sec' data-skip='-15'>↺</button>"
                  f"<span class='tl' id='cur'>0:00</span>"
                  f"<div class='wave' id='wave'>{wave}</div>"
                  f"<span class='tl' id='dur'>—</span>"
                  f"<button class='pbtn sec' data-skip='15'>↗</button>"
                  f"<button class='speed' id='spd'>1×</button></div>"
                  f"<audio id='player' src='/recording/{mid}' preload='metadata'></audio>")
    hint = ("<span class='chip'>Click ✂ on two lines to cut a clip</span>"
            if can_play and lines and m["status"] == "done" else "")
    right = (f"<div class='tr' data-meeting='{mid}'>{transcript_html or '<p class=muted>Transcript not ready yet.</p>'}</div>")

    body = f"""
<div class="row" style="justify-content:space-between">
<h1>{esc(m["title"]) or esc(m["source_name"])} <button class="ghost" id="titlebtn" title="Rename this meeting">✎</button></h1>
<div class="row">
<form method="post" action="/meeting/{mid}/resummarize"><button title="Re-run only the summary, from the saved transcript">Re-summarize</button></form>
<form method="post" action="/meeting/{mid}/rerun"><button>Rerun</button></form>
<form method="post" action="/meeting/{mid}/delete" onsubmit="return confirm('Delete this meeting?')"><button class="danger">Delete</button></form>
</div></div>
<p class="sub"><span>{' · '.join(facts)}</span> {status_chip(m)} {topics_html} {hint}</p>
{player}
<div class="mgrid">{left}{right}</div>"""
    return page_shell(body, nav="home")


def page_settings():
    watch_ok = os.path.isdir(WATCHER.watch_dir)
    disk = shutil.disk_usage(os.path.expanduser("~"))
    models_mb = 0
    for d in ("models", "media"):
        p = os.path.join(ROOT, d)
        if os.path.isdir(p):
            models_mb = sum(os.path.getsize(os.path.join(r, f)) for r, _, fs in os.walk(p) for f in fs) // (1024 * 1024)
    health = [
        ("Watch folder", f"{esc(WATCHER.watch_dir)} — {'exists' if watch_ok else '<b>missing</b>'}"),
        ("Output folder", esc(WATCHER.out_dir)),
        ("Whisper model", f"{esc(WATCHER.whisper_model)} (faster-whisper)"),
        ("Summary model", f"{esc(WATCHER.llm_model)} via Ollama — "
         f"{'reachable' if summarize.ollama_ok(WATCHER.llm_model) else '<b>not reachable</b>'}"),
        ("Speaker labels", "on — HF_TOKEN is set" if os.environ.get("HF_TOKEN")
         else "off — set HF_TOKEN in .env"),
        ("Disk", f"{disk.free // (1024 ** 3)} GB free · models and media: {models_mb} MB"),
    ]
    health_html = "".join(f"<div class='def'><span>{k}</span><span>{v}</span></div>" for k, v in health)
    errs = store.all_rows("select * from meetings where status='error' order by id desc")
    err_html = "".join(
        f"<div class='act'><span class='chip bad'>error</span><span>"
        f"<a href='/meeting/{e['id']}'>{esc(e['title']) or esc(e['source_name'])}</a> — "
        f"<small class='muted'>{esc(e['error'])}</small> "
        f"<form style='display:inline' method='post' action='/meeting/{e['id']}/retry'><button class='mini'>Retry</button></form></span></div>"
        for e in errs) or "<p class='muted'>None.</p>"
    events = store.all_rows(
        "select e.created, e.text, m.source_name from events e join meetings m on m.id=e.meeting_id"
        " order by e.id desc limit 20")
    ev_html = "".join(f"<div class='evline'><span>{esc(e['created'][:16])}</span>"
                      f"<span class='muted'>{esc(e['source_name'])}</span><span>{esc(e['text'])}</span></div>"
                      for e in events) or "<p class='muted'>—</p>"
    style = store.get_setting("style", "general")
    style_opts = "".join(f"<option value='{k}' {'selected' if k == style else ''}>{v}</option>"
                         for k, v in summarize.STYLES.items())
    profiles = store.voice_profiles()
    paused = store.get_setting("queue_paused") == "1"
    voices_html = "".join(
        f"<div class='act'><span class='chip ok'>voice</span><span>{avatar(p['name'])} "
        f"<b>{esc(p['name'])}</b> <small class='muted'>{p['samples']} sample(s) · updated {esc(p['updated'][:10])}</small></span>"
        f"<form method='post' action='/settings/voices/delete' style='margin-left:auto'>"
        f"<input type='hidden' name='name' value=\"{esc(p['name'])}\">"
        f"<button class='mini'>Forget</button></form></div>" for p in profiles) or \
        "<p class='muted'>No voices yet. Name a speaker on any meeting and Huddle will remember their voice for the next one.</p>"
    body = f"""
<h1>Settings</h1>
<div class="card"><h3>Meeting template</h3>
<form method="post" action="/settings/style"><div class="row">
<select name="style">{style_opts}</select><button class="go">Save</button></div></form>
<p class="sub" style="margin:8px 0 0">Shapes the summary for new meetings. Rerun a meeting to re-summarize it.</p></div>

<div class="card"><h3>Topic trackers</h3>
<form method="post" action="/settings/topics"><div class="row"><input type="text" name="topics" class="wide"
 value="{esc(store.get_setting('topics', ''))}" placeholder="pricing, hiring, demo"><button class="go">Save</button></div></form>
<p class="sub" style="margin:8px 0 0">Comma-separated. Transcripts highlight these words; the home page counts them weekly.</p></div>

<div class="card"><h3>Custom vocabulary</h3>
<form method="post" action="/settings/vocab"><div class="row"><input type="text" name="vocab" class="wide"
 value="{esc(store.get_setting('vocabulary', ''))}" placeholder="Huddle, Prateek, pCloud"><button class="go">Save</button></div></form>
<p class="sub" style="margin:8px 0 0">Names and jargon whispered to the model so it spells them right. Applies to new transcriptions.</p></div>

<div class="card"><h3>Diarization</h3>
<form method="post" action="/settings/speakers"><div class="row">
<span class="sub">Speakers per meeting:</span>
<input type="text" name="min" value="{store.get_setting('speaker_min', '2')}" style="width:70px" aria-label="minimum speakers">
<span class="sub">to</span>
<input type="text" name="max" value="{store.get_setting('speaker_max', '8')}" style="width:70px" aria-label="maximum speakers">
<button class="go">Save</button></div></form>
<p class="sub" style="margin:8px 0 0">A tight range is faster and more accurate. Device: <b>{esc(__import__('transcribe').diarize_device())}</b> · threads {esc(os.environ.get('HUDDLE_TORCH_THREADS', '8'))}.</p></div>

<div class="card"><h3>Voice recognition and queue</h3>{voices_html}
<p class="sub" style="margin:8px 0 0">When you name a speaker, Huddle stores their voice fingerprint and recognises them automatically in later meetings (needs a confident match, otherwise the speaker stays unnamed until you label them).</p>
<form method="post" action="/settings/queue" style="margin-top:12px"><div class="row">
<input type="hidden" name="paused" value="{0 if paused else 1}">
<span class="chip {'bad' if paused else ''}">{'Queue paused' if paused else 'Queue running'}</span>
<button class="mini">{'Resume the queue' if paused else 'Pause the queue'}</button>
</div></form>
<p class="sub" style="margin:8px 0 0">Recordings process one at a time. Pause the queue to run re-summaries first; nothing is lost either way.</p></div>

<div class="card"><h3>System</h3>{health_html}</div>
<div class="card"><h3>Recent activity</h3>{ev_html}</div>
<div class="card"><h3>Failed meetings</h3>{err_html}</div>"""
    return page_shell(body, nav="settings")


# ---- client JS --------------------------------------------------------------

JS_APP = r"""
(function () {
  function host(attr) { return document.querySelector('[' + attr + ']'); }
  var mid = null, mh = host('data-meeting');
  if (mh) mid = mh.getAttribute('data-meeting');

  // ---- theme ----
  var tbtn = document.getElementById('themebtn');
  var saved = localStorage.getItem('huddle-theme');
  if (saved === 'dark' || (!saved && matchMedia('(prefers-color-scheme: dark)').matches))
    document.documentElement.classList.add('dark');
  if (tbtn) tbtn.addEventListener('click', function () {
    var dark = document.documentElement.classList.toggle('dark');
    localStorage.setItem('huddle-theme', dark ? 'dark' : 'light');
  });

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

  // ---- command palette ----
  var pal = document.getElementById('pal'), palq = document.getElementById('palq'),
      palr = document.getElementById('palr');
  function openPal() { pal.hidden = false; palq.value = ''; renderPal(''); palq.focus(); }
  function closePal() { pal.hidden = true; }
  function renderPal(q) {
    fetch('/palette?q=' + encodeURIComponent(q)).then(function (r) { return r.json(); })
      .then(function (d) {
        var html = '';
        html += '<div class="palgroup">Jump to</div>' +
          [['/', '◷ Home'], ['/tasks', '✓ Tasks'], ['/ask', '✦ Ask Huddle'],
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

PAGE = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Huddle</title><style>
:root{{--bg:#f6f5f1;--surface:#fff;--surface2:#fbfaf7;--ink:#161d1a;--muted:#5d6a63;--line:#e7e4da;
--accent:#1e7a58;--accent-soft:#e3f1ea;--ok:#1a7f3c;--warn:#b45309;--bad:#b3261e;--mark:#ffe9a8;
--sp0:#0e7c86;--sp1:#b06d1c;--sp2:#7c5cbf;--sp3:#c24d7c;--sp4:#2a7fbf;--sp5:#5c8f1f;--sp6:#bf5c2a;--sp7:#1f8f8f}}
html.dark{{--bg:#0e1310;--surface:#161d19;--surface2:#1c2420;--ink:#e9ece9;--muted:#96a29b;--line:#262f2a;
--accent:#3fbf8a;--accent-soft:rgba(63,191,138,.14);--ok:#4ade80;--warn:#fbbf24;--bad:#f87171;--mark:rgba(255,233,168,.25)}}
*{{box-sizing:border-box}} body{{margin:0;background:var(--bg);color:var(--ink);font:15px/1.6 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;transition:background .18s,color .18s;overflow-wrap:break-word}}
.shell{{display:grid;grid-template-columns:232px 1fr;min-height:100vh}}
.rail{{background:var(--surface);border-right:1px solid var(--line);padding:18px 12px;display:flex;flex-direction:column;gap:4px;position:sticky;top:0;height:100vh}}
.logo{{display:flex;align-items:center;gap:9px;font-weight:750;font-size:17px;padding:4px 10px 18px}}
.logo .dot{{width:26px;height:26px;border-radius:9px;background:linear-gradient(135deg,var(--accent),#5fc99d);display:grid;place-items:center;color:#fff;font-size:13px;font-weight:800}}
.rail nav a{{display:flex;align-items:center;gap:10px;padding:8px 10px;border-radius:10px;color:var(--muted);text-decoration:none;font-weight:550;font-size:14px}}
.rail nav a:hover{{background:var(--surface2);color:var(--ink)}}
.rail nav a.on{{background:var(--accent-soft);color:var(--accent)}}
.cnt{{margin-left:auto;background:var(--line);border-radius:99px;font-size:11px;padding:1px 7px;color:var(--ink)}}
.rail nav a.on .cnt{{background:var(--accent);color:#fff}}
.drop{{margin-top:auto;border:1.5px dashed var(--line);border-radius:14px;padding:14px;font-size:13px;color:var(--muted);text-align:center}}
.top{{display:flex;gap:12px;align-items:center;padding:12px 26px;border-bottom:1px solid var(--line);position:sticky;top:0;background:color-mix(in srgb,var(--bg) 85%,transparent);backdrop-filter:blur(8px);z-index:5}}
.pill{{background:var(--surface);border:1px solid var(--line);border-radius:10px;padding:7px 12px;color:var(--muted);font-size:13.5px;flex:1;max-width:420px;cursor:pointer}}
.kbd{{border:1px solid var(--line);border-radius:5px;padding:0 5px;font-size:11px;background:var(--surface2)}}
#themebtn{{margin-left:auto;border:1px solid var(--line);background:var(--surface);border-radius:9px;padding:6px 11px;cursor:pointer;color:var(--ink)}}
.brand{{display:none;font-weight:750}}
main{{padding:22px 26px 80px;max-width:1080px;margin:0 auto;width:100%}}
h1{{font-size:22px;margin:2px 0;letter-spacing:-.01em}}
.sub{{color:var(--muted);font-size:13.5px}}
.muted{{color:var(--muted)}} .strike{{text-decoration:line-through;opacity:.55}}
.tiles{{display:grid;grid-template-columns:repeat(3,1fr);gap:12px;margin:18px 0}}
.tile{{background:var(--surface);border:1px solid var(--line);border-radius:16px;padding:16px 18px;cursor:pointer;transition:transform .12s}}
.tile:hover{{transform:translateY(-1px)}}
.tile .n{{font-size:26px;font-weight:750;letter-spacing:-.02em}}
.tile .n em{{font-style:normal;color:var(--bad);font-size:14px;font-weight:650}}
.tile .l{{color:var(--muted);font-size:13px;font-weight:550}}
.card,.pane{{background:var(--surface);border:1px solid var(--line);border-radius:16px;padding:16px 18px;margin:14px 0}}
h3{{margin:0 0 10px;font-size:15px}}
.chip{{display:inline-flex;align-items:center;gap:5px;font-size:12px;font-weight:600;padding:2px 10px;border-radius:99px;background:var(--surface2);border:1px solid var(--line);color:var(--muted);text-decoration:none}}
.chip.on{{background:var(--accent-soft);color:var(--accent);border-color:var(--accent-soft)}}
.chip.ok{{color:var(--ok);border-color:color-mix(in srgb,var(--ok) 30%,transparent);background:color-mix(in srgb,var(--ok) 9%,transparent)}}
.chip.bad{{color:var(--bad)}}
.spin{{display:inline-block;animation:sp 1s linear infinite}}
@keyframes sp{{to{{transform:rotate(360deg)}}}}
.mcards{{display:grid;grid-template-columns:1fr 1fr;gap:12px}}
.mcard{{background:var(--surface);border:1px solid var(--line);border-left:3px solid transparent;border-radius:14px;padding:14px 16px;cursor:pointer;transition:all .12s}}
.mcard:hover{{border-left-color:var(--accent);transform:translateY(-1px)}}
.mcard p{{margin:6px 0 10px;color:var(--muted);font-size:13.5px;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}}
.meta{{display:flex;gap:8px;align-items:center;color:var(--muted);font-size:12.5px;flex-wrap:wrap}}
.av{{width:22px;height:22px;border-radius:50%;display:inline-grid;place-items:center;font-size:9.5px;font-weight:750;color:#fff;border:2px solid var(--surface);margin-left:-6px;vertical-align:middle}}
.av:first-child{{margin-left:0}}
.av.sm{{width:18px;height:18px;font-size:8px}}
.av.lg{{width:26px;height:26px;font-size:11px}}
.sp0{{background:var(--sp0)}}.sp1{{background:var(--sp1)}}.sp2{{background:var(--sp2)}}.sp3{{background:var(--sp3)}}
.sp4{{background:var(--sp4)}}.sp5{{background:var(--sp5)}}.sp6{{background:var(--sp6)}}.sp7{{background:var(--sp7)}}
.player{{position:sticky;top:58px;z-index:4;background:var(--surface);border:1px solid var(--line);border-radius:18px;padding:12px 16px;margin:14px 0;box-shadow:0 10px 30px rgba(16,24,20,.08);display:flex;gap:12px;align-items:center}}
.pbtn{{width:34px;height:34px;border-radius:50%;background:var(--accent);color:#fff;border:none;cursor:pointer;font-size:12px;display:grid;place-items:center;flex:none}}
.pbtn.sec{{background:var(--surface2);color:var(--ink);border:1px solid var(--line);width:28px;height:28px;font-size:11px}}
.wave{{flex:1;display:flex;align-items:center;gap:2px;height:30px;cursor:pointer}}
.wave i{{flex:1;background:var(--line);border-radius:2px;min-height:2px;transition:background .1s}}
.wave i.on{{background:var(--accent)}}
.tl{{font-variant-numeric:tabular-nums;font-size:12px;color:var(--muted);white-space:nowrap}}
.speed{{border:1px solid var(--line);background:var(--surface2);border-radius:99px;padding:3px 10px;font-size:12px;font-weight:650;cursor:pointer;color:var(--ink)}}
.mgrid{{display:grid;grid-template-columns:42% 1fr;gap:14px;align-items:start}}
.mobilenav{{display:none;gap:6px;overflow-x:auto;padding:8px 12px;border-bottom:1px solid var(--line);background:var(--bg);-webkit-overflow-scrolling:touch}}
.mobilenav a{{white-space:nowrap;padding:6px 14px;border-radius:99px;border:1px solid var(--line);color:var(--muted);text-decoration:none;font-size:13.5px;font-weight:600;background:var(--surface)}}
.mobilenav a.on{{background:var(--accent-soft);color:var(--accent);border-color:var(--accent-soft)}}
@media(max-width:960px){{
.shell{{display:block}}
.rail{{display:none}}
.brand{{display:block;font-weight:750;font-size:17px}}
.mobilenav{{display:flex}}
main{{padding:14px 12px 70px}}
h1{{font-size:19px}}
.tiles{{grid-template-columns:1fr 1fr}}
.tile:last-child{{grid-column:span 2}}
.mcards{{grid-template-columns:1fr}}
.mgrid{{grid-template-columns:1fr}}
.player{{top:50px;padding:10px;gap:8px;flex-wrap:nowrap}}
.pbtn.sec{{display:none}}
.wave{{min-width:100px}}
.tr{{position:static;max-height:none;max-height:65vh}}
.top{{padding:9px 12px}}
.pill{{max-width:none;min-width:0}}
.owner-head{{top:50px}}
.trow{{grid-template-columns:44px 26px 1fr;gap:7px;padding:6px 6px}}
.trow .txt{{font-size:14.5px}}
.bubble{{max-width:92%}}
.chat .bubble.q{{max-width:92%}}
}}
.tr{{background:var(--surface);border:1px solid var(--line);border-radius:16px;padding:8px;max-height:calc(100vh - 210px);overflow:auto;position:sticky;top:132px}}
.trow{{display:grid;grid-template-columns:56px 30px 1fr;gap:10px;padding:7px 10px;border-radius:10px;align-items:baseline;position:relative}}
.trow:hover{{background:var(--surface2)}}
.trow.now{{background:var(--accent-soft);box-shadow:inset 3px 0 0 var(--accent)}}
.trow.hidden{{display:none}}
.trow .ts{{font:12px ui-monospace,monospace;color:var(--muted);font-variant-numeric:tabular-nums;padding-top:3px}}
.spk{{border:none;background:none;cursor:pointer;padding:0}}
.trow .txt{{font-size:15.5px}}
.tools{{position:absolute;right:8px;top:3px;display:none;gap:3px}}
.trow:hover .tools{{display:flex}}
.tools button{{border:1px solid var(--line);background:var(--surface);border-radius:7px;font-size:11px;padding:2px 7px;cursor:pointer;color:var(--muted)}}
.trow.pickstart .ts{{color:var(--accent);font-weight:700}}
mark{{background:var(--mark);border-radius:3px;padding:0 2px}}
.act{{display:flex;gap:10px;align-items:flex-start;padding:8px 0;border-bottom:1px dashed var(--line)}}
.act:last-child{{border:none}} .act.overdue{{color:var(--bad)}}
.cbx{{width:18px;height:18px;border-radius:6px;border:1.5px solid var(--line);flex:none;margin-top:2px;display:grid;place-items:center;color:#fff;font-size:11px;cursor:pointer;background:var(--surface)}}
.cbx.on{{background:var(--accent);border-color:var(--accent)}}
.bar{{height:8px;background:var(--surface2);border-radius:99px;flex:1;overflow:hidden}}
.bar i{{display:block;height:100%;background:var(--accent);border-radius:99px}}
.talk{{display:flex;gap:10px;align-items:center;margin:7px 0;font-size:13.5px}}
ul.plain{{margin:6px 0;padding-left:20px}}
.summary p{{margin:0 0 12px;font-size:15px;line-height:1.75;max-width:70ch}}
.summary p.lede{{font-size:15.5px}}
.summary p:last-child{{margin-bottom:0}}
.decisions,.questions{{list-style:none;padding:0;margin:0}}
.decisions li,.questions li{{display:flex;gap:10px;padding:9px 0;border-bottom:1px dashed var(--line);font-size:14.5px;line-height:1.6}}
.decisions li:last-child,.questions li:last-child{{border-bottom:none;padding-bottom:0}}
.ico{{flex:none;width:20px;height:20px;border-radius:50%;display:grid;place-items:center;font-size:11px;font-weight:700;background:var(--accent-soft);color:var(--accent);margin-top:2px}}
.questions .ico{{background:var(--surface2);color:var(--muted);border:1px solid var(--line);font-weight:600}}
.atask{{display:flex;flex-wrap:wrap;gap:8px;align-items:center;font-size:14.5px}}
.ameta{{display:inline-flex;gap:6px;align-items:center;font-size:13px;color:var(--muted)}}
.errline{{color:var(--bad);font-size:14px;margin:6px 0}}
strong{{font-weight:700}}
.ptag{{border-radius:5px;padding:0 4px;font-weight:650;background:color-mix(in srgb,currentColor 10%,transparent);white-space:nowrap}}
.ptag.sp0{{color:var(--sp0)}}.ptag.sp1{{color:var(--sp1)}}.ptag.sp2{{color:var(--sp2)}}.ptag.sp3{{color:var(--sp3)}}
.ptag.sp4{{color:var(--sp4)}}.ptag.sp5{{color:var(--sp5)}}.ptag.sp6{{color:var(--sp6)}}.ptag.sp7{{color:var(--sp7)}}
.headline{{font-size:16px;font-weight:600;line-height:1.55;color:var(--ink);margin:0 0 14px;padding:10px 14px;background:var(--accent-soft);border-radius:10px}}
.insights .ico{{background:var(--surface2);color:var(--accent);border:1px solid var(--line);font-size:10px}}
blockquote.quote{{margin:10px 0;padding:8px 14px;border-left:3px solid var(--accent);background:var(--surface2);border-radius:0 10px 10px 0;font-size:14.5px;color:var(--ink)}}
blockquote.quote:last-child{{margin-bottom:0}}
ul.notes{{margin:0;padding-left:18px}}
ul.notes li{{margin:0 0 8px;font-size:14px;line-height:1.6}}
ul.notes li::marker{{color:var(--accent)}}
.spcard{{border:1px solid var(--line);border-radius:12px;padding:12px 14px;margin:10px 0;background:var(--surface2)}}
.owner-head{{display:flex;gap:10px;align-items:center;justify-content:space-between;position:sticky;top:58px;background:var(--surface);z-index:2;padding-bottom:6px;border-bottom:1px solid var(--line);margin-bottom:4px}}
.owner{{cursor:pointer;display:inline-flex;gap:8px;align-items:center;border-radius:8px;padding:2px 6px}}
.owner:hover{{background:var(--accent-soft)}}
button{{padding:8px 14px;border:1px solid var(--line);border-radius:10px;background:var(--surface);cursor:pointer;font-size:14px;color:var(--ink)}}
button.go{{background:var(--accent);color:#fff;border-color:var(--accent)}}
button.danger:hover{{border-color:var(--bad);color:var(--bad)}}
button.mini{{padding:2px 9px;font-size:12px;border-radius:8px}}
.ghost{{border:none;background:none;font-size:15px;color:var(--muted);cursor:pointer}}
input[type=search],input[type=text],select{{padding:8px 12px;border:1px solid var(--line);border-radius:10px;font-size:14.5px;background:var(--surface);color:var(--ink)}}
input.wide{{flex:1;min-width:220px}}
.row{{display:flex;gap:10px;flex-wrap:wrap;align-items:center}}
.notice{{border-left:4px solid var(--warn);background:color-mix(in srgb,var(--warn) 8%,transparent);padding:10px 14px;border-radius:10px;margin:12px 0;font-size:14px}}
.empty{{text-align:center;padding:60px 20px;background:var(--surface);border:1px solid var(--line);border-radius:20px;margin:20px 0}}
.eg{{font-size:44px;margin-bottom:8px}}
.toast{{position:fixed;bottom:20px;right:20px;background:var(--ink);color:var(--bg);padding:10px 16px;border-radius:12px;font-size:14px;opacity:0;transform:translateY(8px);transition:all .18s;z-index:50;pointer-events:none}}
.toast.on{{opacity:1;transform:none}}
.sk{{background:var(--surface2);border-radius:8px;height:12px;position:relative;overflow:hidden;margin:8px 0}}
.sk::after{{content:"";position:absolute;inset:0;background:linear-gradient(90deg,transparent,rgba(128,128,128,.12),transparent);animation:sh 1.2s infinite}}
@keyframes sh{{from{{transform:translateX(-100%)}}to{{transform:translateX(100%)}}}}
.evs .evline,.evline{{display:grid;grid-template-columns:56px auto 1fr;gap:10px;font-size:13px;padding:4px 0}}
.evs .dot{{width:8px;height:8px;border-radius:50%;background:var(--line);margin-top:6px}}
.evs .dot.ok{{background:var(--accent)}}
.chat{{display:flex;flex-direction:column;gap:10px;margin:16px 0;max-width:760px}}
.bubble{{max-width:75%;border-radius:16px;padding:10px 14px;font-size:14.5px}}
.bubble.q{{margin-left:auto;background:var(--accent);color:#fff;border-bottom-right-radius:5px}}
.bubble.a{{background:var(--surface);border:1px solid var(--line);border-bottom-left-radius:5px;white-space:pre-wrap}}
.cites{{margin-top:8px}} .cite{{display:inline-flex;margin:2px 6px 2px 0;font-size:12px;color:var(--accent);background:var(--accent-soft);border-radius:99px;padding:2px 10px;text-decoration:none}}
.askbar{{position:sticky;bottom:14px;background:var(--surface);border:1px solid var(--line);border-radius:99px;padding:7px 14px;display:flex;gap:10px;box-shadow:0 10px 30px rgba(16,24,20,.10);max-width:760px;align-items:center}}
.askbar input{{border:none;outline:none;flex:1;font:inherit;background:none;color:var(--ink)}}
.def{{display:grid;grid-template-columns:150px 1fr;gap:10px;padding:6px 0;border-bottom:1px dashed var(--line);font-size:14px}}
audio{{width:100%;margin:4px 0}}
pre.transcript{{white-space:pre-wrap;font:13.5px/1.6 ui-monospace,monospace;background:var(--surface2);padding:14px;border-radius:10px;overflow-x:auto}}
#pal{{position:fixed;inset:0;background:rgba(10,14,12,.45);z-index:40;display:grid;place-items:start center;padding-top:12vh}}
#pal[hidden]{{display:none}}
.pal{{width:min(560px,92vw);background:var(--surface);border:1px solid var(--line);border-radius:16px;box-shadow:0 20px 60px rgba(0,0,0,.25);overflow:hidden}}
.pal input{{width:100%;border:none;outline:none;padding:14px 18px;font:15px system-ui;background:var(--surface);color:var(--ink);border-bottom:1px solid var(--line)}}
#palr{{max-height:50vh;overflow:auto;padding:6px}}
.palgroup{{font-size:11px;font-weight:700;color:var(--muted);text-transform:uppercase;letter-spacing:.06em;padding:8px 10px 2px}}
.palrow{{padding:8px 12px;border-radius:9px;cursor:pointer;font-size:14px}}
.palrow:hover,.palrow.sel{{background:var(--accent-soft)}}
</style></head><body>
<div class="shell">
<aside class="rail">
<div class="logo"><span class="dot">H</span> Huddle</div>
<nav>
<a href="/" class="{on_home}">◷ Home</a>
<a href="/tasks" class="{on_tasks}">✓ Tasks {cnt_tasks}</a>
<a href="/ask" class="{on_ask}">✦ Ask Huddle</a>
<a href="/search" class="{on_search}">⌕ Search</a>
<a href="/settings" class="{on_settings}">⚙ Settings</a>
</nav>
<div class="drop">⬇ <b>Drop a recording</b><br>into <b>Huddle/Inbox</b> in pCloud</div>
</aside>
<div style="min-width:0">
<div class="top"><span class="brand">Huddle</span>
<div class="pill" onclick="document.getElementById('pal').hidden=false">⌕ Search or jump… <span class="kbd" style="margin-left:auto">⌘K</span></div>
<button id="themebtn" title="Light/dark">◐</button></div>
<nav class="mobilenav">
<a href="/" class="{on_home}">◷ Home</a>
<a href="/tasks" class="{on_tasks}">✓ Tasks</a>
<a href="/ask" class="{on_ask}">✦ Ask</a>
<a href="/search" class="{on_search}">⌕ Search</a>
<a href="/settings" class="{on_settings}">⚙ Settings</a>
</nav>
<main>{body}</main>
</div></div>
<div id="pal" hidden><div class="pal"><input id="palq" placeholder="Search or jump…"><div id="palr"></div></div></div>
<script src="/app.js"></script>
</body></html>"""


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
        try:
            if path in ("/", ""):
                return self._send(page_home())
            if path == "/tasks":
                return self._send(page_tasks((qs.get("f", ["open"])[0] or "open")))
            if path == "/ask":
                return self._send(page_ask(qs))
            if path == "/search":
                return self._send(page_search(qs))
            if path == "/settings":
                return self._send(page_settings())
            if path == "/app.js":
                js, ctype = page_appjs()
                return self._send(js, ctype=ctype)
            if path == "/palette":
                return self._send(json.dumps(self.palette(qs.get("q", [""])[0])), ctype="application/json")
            if path.startswith("/recording/"):
                return self._serve_recording(int(path.split("/")[2]))
            if path.startswith("/clip/"):
                return self._serve_clip(path)
            if path.startswith("/meeting/"):
                mid = int(path.split("/")[2])
                return self._send(page_meeting(mid))
            if path == "/healthz":
                return self._send("ok", ctype="text/plain")
            return self._send(page_shell("<div class='empty'><b>Not found.</b></div>"), code=404)
        except Exception as exc:  # noqa: BLE001
            log.exception("request failed: %s", path)
            return self._send(page_shell(f"<div class='notice'>Something broke: {esc(exc)}</div>"), code=500)

    def palette(self, q):
        like = f"%{q}%"
        meetings = store.all_rows(
            "select id, title, source_name from meetings where title like ? or source_name like ?"
            " or summary like ? order by id desc limit 5", (like, like, like)) if q else \
            store.all_rows("select id, title, source_name from meetings order by id desc limit 5")
        tasks = store.all_rows(
            "select meeting_id, task from action_items where done=0 and task like ? limit 5", (like,)) if q else []
        return {"meetings": meetings, "tasks": tasks}

    def _serve_recording(self, mid):
        """Stream the archived recording with HTTP Range so seeking works."""
        path = WATCHER.recording_path(mid)
        if not path:
            return self._send(page_shell("<div class='empty'><b>No recording is archived for this meeting yet.</b></div>"), code=404)
        size = os.path.getsize(path)
        ctype = "audio/mpeg" if path.endswith((".mp3", ".m4a", ".aac", ".opus")) else "audio/wav" if path.endswith(".wav") else "video/mp4"
        start, end, code = 0, size - 1, 200
        rng = self.headers.get("Range")
        if rng and rng.startswith("bytes="):
            try:
                a, b = rng[6:].split("-")
                start = int(a) if a else 0
                end = int(b) if b else size - 1
                code = 206
            except ValueError:
                start, end, code = 0, size - 1, 200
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

    def _serve_clip(self, path):
        try:
            _, _, folder, name = path.split("/", 3)
        except ValueError:
            return self._send(page_shell("<div class='empty'><b>No such clip.</b></div>"), code=404)
        dest = os.path.realpath(os.path.join(WATCHER.clips_dir, unquote(folder), unquote(name)))
        if not dest.startswith(os.path.realpath(WATCHER.clips_dir) + os.sep) or not os.path.isfile(dest):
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

    def _read_post(self):
        length = int(self.headers.get("Content-Length") or 0)
        return parse_qs(self.rfile.read(length).decode())

    def _redirect(self, where):
        self.send_response(303)
        self.send_header("Location", where)
        self.end_headers()

    def do_POST(self):
        path = urlparse(self.path).path
        parts = path.strip("/").split("/")
        try:
            if path == "/digest":
                written = WATCHER.write_digest(force=True)
                log.info("digest written: %s", written)
                return self._redirect("/tasks")
            if path == "/person" and len(parts) >= 2 and parts[1] == "rename":
                form = self._read_post()
                store.rename_person((form.get("old") or [""])[0], (form.get("new") or [""])[0])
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
                elif parts[1] == "queue":
                    paused = "1" if (form.get("paused") or [""])[0] == "1" else ""
                    store.set_setting("queue_paused", paused)
                elif parts[1] == "voices" and len(parts) >= 3 and parts[2] == "delete":
                    store.delete_voice_profile((form.get("name") or [""])[0])
                return self._redirect("/settings")
            if len(parts) == 3 and parts[0] == "action" and parts[2] == "toggle" and parts[1].isdigit():
                store.run("update action_items set done = 1 - done where id=?", (int(parts[1]),))
                row = store.one("select meeting_id from action_items where id=?", (int(parts[1]),))
                if row:
                    WATCHER.rewrite_markdown(row["meeting_id"])
                return self._send("ok", ctype="text/plain")
            if len(parts) == 3 and parts[0] == "meeting":
                mid = int(parts[1])
                if parts[2] == "rerun":
                    threading.Thread(target=WATCHER.reprocess, args=(mid,),
                                     name="huddle-rerun", daemon=True).start()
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
                        threading.Thread(target=_enroll, name="huddle-voice", daemon=True).start()
                        WATCHER.rewrite_markdown(mid)
                    return self._redirect(f"/meeting/{mid}")
                if parts[2] == "title":
                    form = self._read_post()
                    title = (form.get("title") or [""])[0].strip()
                    if title:
                        store.run("update meetings set title=? where id=?", (title, mid))
                        m = store.one("select * from meetings where id=?", (mid,))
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
                if parts[2] == "delete":
                    store.run("delete from meetings where id=?", (mid,))
                    return self._redirect("/")
                if parts[2] == "retry":
                    WATCHER.retry(mid)
                    return self._redirect(f"/meeting/{mid}")
            return self._redirect("/")
        except Exception as exc:  # noqa: BLE001
            log.exception("post failed: %s", path)
            return self._send(page_shell(f"<div class='notice'>Something broke: {esc(exc)}</div>"), code=500)


def main():
    port = int(env("HUDDLE_PORT", "8010"))
    store.init()
    store.fts_rebuild()
    WATCHER.ensure_folders()
    WATCHER.start()
    # Any meetings stuck "working" from a previous run are marked so the UI is honest.
    store.run("update meetings set status='error', error='Interrupted by a restart' where status in ('queued','working')")
    server = ThreadingHTTPServer((env("HUDDLE_BIND", "0.0.0.0"), port), Handler)
    log.info("Huddle listening on http://%s:%d — watching %s",
             env("HUDDLE_BIND", "0.0.0.0"), port, WATCHER.watch_dir)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        sys.exit(0)


if __name__ == "__main__":
    main()
