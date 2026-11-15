"""Huddle server: the web app on 127.0.0.1 and the process entry point."""
import html
import json
import logging
import os
import re
import shutil
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote

import database as store
import summarize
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


def status_chip(m):
    if m["status"] == "done":
        return '<span class="chip ok">done</span>'
    if m["status"] == "error":
        return '<span class="chip bad" title="' + esc(m["error"]) + '">error</span>'
    return '<span class="chip work">' + esc(m["detail"] or m["status"]) + '</span>'


PAGE = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Huddle</title><style>
:root{{--ink:#1a1c1e;--mut:#6b7075;--line:#e4e6e9;--bg:#fafafa;--card:#fff;--acc:#2f6f4f}}
*{{box-sizing:border-box}} body{{margin:0;font:16px/1.55 system-ui,sans-serif;color:var(--ink);background:var(--bg)}}
header{{background:var(--card);border-bottom:1px solid var(--line);padding:14px 22px;display:flex;gap:18px;align-items:center}}
header h1{{font-size:18px;margin:0}} header h1 span{{color:var(--acc)}}
header nav a{{color:var(--mut);text-decoration:none;margin-right:14px}}
header nav a.on{{color:var(--ink);font-weight:600}}
main{{max-width:900px;margin:0 auto;padding:22px 16px 60px}}
a{{color:var(--acc)}}
.chip{{font-size:12px;padding:2px 9px;border-radius:99px;background:#eee;color:var(--mut);white-space:nowrap}}
.chip.ok{{background:#e3f2e9;color:#20623f}} .chip.bad{{background:#fbe4e4;color:#8f2020}} .chip.work{{background:#eef;}}
.card{{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:18px 20px;margin:14px 0}}
.muted{{color:var(--mut)}} small{{color:var(--mut)}}
.mgrid{{display:grid;grid-template-columns:minmax(320px,1fr) minmax(340px,1.15fr);gap:16px;align-items:start}}
@media(max-width:940px){{.mgrid{{display:block}} .mright{{max-height:none}}}}
.mright{{position:sticky;top:12px;max-height:calc(100vh - 88px);overflow:auto;background:var(--card);border:1px solid var(--line);border-radius:12px;padding:12px 14px}}
audio{{width:100%;margin:0 0 10px}}
.tline{{padding:6px 8px;border-radius:8px;cursor:pointer}}
.tline:hover{{background:#f0f2f1}}
.tline.now{{background:#e8f1ec}}
.tline.hidden{{display:none}}
.spk{{cursor:pointer;border-radius:6px;padding:0 4px}}
.spk:hover{{background:#e3f2e9}}
mark{{background:#ffe9a8;padding:0 2px;border-radius:3px}}
.bar{{flex:1;height:10px;background:#eef0ef;border-radius:99px;overflow:hidden;max-width:320px}}
.bar div{{height:100%;background:var(--acc)}}
.clipbtn{{border:none;background:none;cursor:pointer;font-size:14px;padding:2px 5px;color:var(--mut)}}
.clipbtn:hover{{color:var(--acc)}}
.tline.pickstart .ts{{color:var(--acc);font-weight:700}}
.owner{{cursor:pointer;border-radius:6px;padding:0 4px}}
.owner:hover{{background:#e3f2e9}}
li.overdue{{color:#8f2020;font-weight:600}}
li.overdue .badge{{font-weight:400}}
table{{width:100%;border-collapse:collapse}} td,th{{text-align:left;padding:9px 8px;border-bottom:1px solid var(--line);vertical-align:top}}
tr.meet td{{cursor:pointer}} tr.meet:hover{{background:#f4f6f5}}
input[type=search],input[type=text]{{padding:9px 12px;border:1px solid var(--line);border-radius:9px;font-size:15px;width:100%}}
button{{padding:8px 14px;border:1px solid var(--line);border-radius:9px;background:var(--card);cursor:pointer;font-size:14px}}
button.go{{background:var(--acc);color:#fff;border-color:var(--acc)}}
.done{{opacity:.55;text-decoration:line-through}}
.acts li{{margin:7px 0;list-style:none}}
.acts{{padding:0}}
.ts{{color:var(--mut);font-variant-numeric:tabular-nums;font-size:13px}}
.spk{{font-weight:600;color:var(--acc)}}
pre.transcript{{white-space:pre-wrap;font:14px/1.6 ui-monospace,monospace;background:#f4f5f4;padding:14px;border-radius:10px;overflow-x:auto}}
.notice{{border-left:4px solid #d9a13c;background:#fdf6e7;padding:10px 14px;border-radius:8px;margin:12px 0}}
h2{{font-size:16px;margin:22px 0 8px}} h3{{margin:16px 0 4px;font-size:15px}}
.row{{display:flex;gap:10px;flex-wrap:wrap;align-items:center}}
.badge{{background:#f1f2f2;border-radius:8px;padding:2px 9px;font-size:13px;color:var(--mut)}}
@media(max-width:600px){{main{{padding:14px 10px 50px}}}}
</style></head><body>
<header><h1>Huddle<span>.</span></h1>
<nav><a href="/" class="{nav_home}">Meetings</a><a href="/tasks" class="{nav_tasks}">Tasks</a><a href="/ask" class="{nav_ask}">Ask</a><a href="/search" class="{nav_search}">Search</a><a href="/settings" class="{nav_settings}">Settings</a></nav></header>
<main>{body}</main></body></html>"""


def layout(body, nav="home"):
    return PAGE.format(body=body, **{f"nav_{k}": ("on" if k == nav else "") for k in ("home", "tasks", "ask", "search", "settings")})


def page_home(qs):
    meetings = store.all_rows("select * from meetings order by id desc limit 200")
    pending = [m for m in meetings if m["status"] in ("queued", "working")]
    inbox_files = 0
    try:
        inbox_files = len([n for n in os.listdir(WATCHER.watch_dir) if not n.startswith(".")])
    except OSError:
        pass
    rows = []
    for m in meetings:
        acts = store.db().execute("select count(*) c from action_items where meeting_id=? and done=0",
                                  (m["id"],)).fetchone()["c"]
        when = m["created"][:16]
        rows.append(
            f'<tr class="meet" onclick="location.href=\'/meeting/{m["id"]}\'">'
            f'<td><b>{esc(m["title"]) or esc(m["source_name"])}</b><br><small class="muted">{esc(when)} · {esc(m["source_name"])}</small></td>'
            f'<td class="muted">{esc(m["duration"] and f"{int(m["duration"]//60)} min")}</td>'
            f'<td>{"⚠️ " + str(acts) + " open" if acts and m["status"]=="done" else ""}</td>'
            f'<td>{status_chip(m)}</td></tr>')
    notice = ""
    if not summarize.ollama_ok(WATCHER.llm_model):
        notice = f'<div class="notice">Ollama is not answering at 127.0.0.1:11434, or {esc(WATCHER.llm_model)} is not pulled. Summaries will fail until it is running.</div>'
    if not os.path.isdir(WATCHER.watch_dir):
        notice += f'<div class="notice">The watch folder does not exist yet: <b>{esc(WATCHER.watch_dir)}</b>. Create it (or let pCloud sync) and drop recordings there.</div>'
    topic_list = [t.strip() for t in store.get_setting("topics", "").split(",") if t.strip()]
    topics_html = ""
    if topic_list and meetings:
        week = store.all_rows(
            "select transcript_text from meetings where status='done' and created >="
            " datetime('now', 'localtime', '-7 days')")
        corpus = " ".join(r["transcript_text"].lower() for r in week)
        chips = "".join(
            f"<a class='badge' href=\"/search?q={esc(t)}&kind=transcripts\">{esc(t)} × {corpus.count(t.lower())}</a>"
            for t in topic_list)
        topics_html = f"<div class='card'><b>Topics this week</b><br>{chips}</div>"
    body = notice + topics_html + f"""
<div class="card"><div class="row">
<form action="/search" method="get" style="flex:1"><input type="search" name="q" placeholder="Search meetings…"></form>
<a href="/ask" class="badge">Ask Huddle →</a>
</div>
<p class="muted" style="margin:10px 0 0">Watching <b>{esc(WATCHER.watch_dir)}</b> · {inbox_files} file(s) in the inbox · {len(pending)} processing now</p></div>
<table><tr><th>Meeting</th><th>Length</th><th>Actions</th><th>Status</th></tr>
{''.join(rows) if rows else '<tr><td colspan="4" class="muted">No meetings yet. Drop a recording into the Inbox folder in pCloud.</td></tr>'}</table>"""
    return layout(body)


def page_meeting(mid):
    m = store.one("select * from meetings where id=?", (mid,))
    if not m:
        return layout("<div class='card'>That meeting is gone.</div>")
    acts = store.all_rows("select * from action_items where meeting_id=? order by position", (mid,))
    lines = store.all_rows("select * from transcript_lines where meeting_id=? order by position", (mid,))
    events = store.all_rows("select * from events where meeting_id=? order by id", (mid,))
    import transcribe as tr
    decisions = json.loads(m["decisions"])
    questions = json.loads(m["open_questions"])
    topics = json.loads(m["topics"])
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
            f"<div class='row' style='margin:4px 0'><span class='spk' style='min-width:110px'>{esc(spk)}</span>"
            f"<div class='bar'><div style='width:{int(100 * secs / total_talk)}%'></div></div>"
            f"<span class='muted' style='font-size:13px'>{int(100 * secs / total_talk)}%</span></div>"
            for spk, secs in sorted(talk.items(), key=lambda kv: -kv[1]))
        talk_html = f"<div class='card'><h3 style='margin-top:0'>Talk time</h3>{bars}</div>"

    act_html = "<ul class='acts'>" + "".join(
        f"<li><input type='checkbox' data-act='{a['id']}' {'checked' if a['done'] else ''}> "
        f"<span class=\"{'done' if a['done'] else ''}\">{esc(a['task'])}"
        + (f" — <b>{esc(a['owner'])}</b>" if a["owner"] else "")
        + (f" <span class='badge'>due {esc(a['due'])}</span>" if a["due"] else "")
        + "</span></li>" for a in acts) + "</ul>"
    if not acts:
        act_html = "<p class='muted'>No action items were found.</p>"

    def tline_html(l):
        spk = esc(l["speaker"])
        chip = f"<span class='spk' data-speaker=\"{spk}\" title='Click to rename'>{spk}</span> " if spk else ""
        text = esc(l["text"])
        for topic in topic_list:
            text = re.sub(rf"\b({re.escape(topic.strip())})\b", r"<mark>\1</mark>", text, flags=re.I)
        clip_btn = "<button class='clipbtn' title='Clip from here'>&#9986;</button> " if can_play else ""
        return (f"<div class='tline' data-start='{l['start']:.2f}'>"
                f"<span class='ts'>{esc(tr.format_ts(l['start']))}</span> {chip}{clip_btn}"
                f"<span class='txt' data-raw=\"{esc(l['text'])}\">{text}</span></div>")
    transcript_html = "".join(tline_html(l) for l in lines)
    if not transcript_html and m["transcript_text"]:
        transcript_html = f"<pre class='transcript'>{esc(m['transcript_text'])}</pre>"

    facts = f"{esc(m['created'][:16])}"
    if m["duration"]:
        facts += f" · {int(m['duration']//60)} min {int(m['duration']%60)} s"
    if m["language"]:
        facts += f" · {esc(m['language'])}"
    if m["speakers"]:
        facts += f" · {m['speakers']} speakers"
    topics_html = " ".join(f"<span class='badge'>{esc(t)}</span>" for t in topics)

    clips = WATCHER.clips_for(mid)
    clips_html = ""
    if clips:
        clips_html = ("<div class='card'><h3 style='margin-top:0'>Clips</h3>" + "".join(
            f"<audio controls preload='none' src='/clip/{esc(m['folder'])}/{esc(c)}' style='width:100%;margin:4px 0'></audio> "
            f"<small class='muted'>{esc(c)}</small><br>" for c in clips) + "</div>")

    left = f"""
<div class="card"><h3 style="margin-top:0">Summary</h3><p>{esc(m['summary']) or '<span class=muted>Not ready yet.</span>'}</p>
{('<h3>Decisions</h3><ul>' + ''.join(f'<li>{esc(d)}</li>' for d in decisions) + '</ul>') if decisions else ''}
{('<h3>Open questions</h3><ul>' + ''.join(f'<li>{esc(d)}</li>' for d in questions) + '</ul>') if questions else ''}</div>
<div class="card"><h3 style="margin-top:0">Action items</h3>{act_html}</div>
{talk_html}
{clips_html}
<div class="card"><h3 style="margin-top:0">What happened</h3><small>{'<br>'.join(esc(e['created'][11:16]) + ' ' + esc(e['text']) for e in events) or '—'}</small></div>"""

    player = (f"<audio id='player' controls preload='metadata' src='/recording/{mid}'></audio>"
              if can_play else
              "<p class='muted'>The recording is not archived yet, so playback is off.</p>")
    search_html = (f"<div class='row'><input id='tq' type='search' placeholder='Search this transcript…'>"
                   f"<span id='tcount' class='muted' style='white-space:nowrap'></span></div>"
                   if lines else "")
    right = f"""
<div class="mright" data-meeting="{mid}">
{player}
{search_html}
<div id="tlines">{transcript_html or "<p class='muted'>Transcript not ready yet.</p>"}</div>
</div>"""

    body = f"""
<div class="row" style="justify-content:space-between">
<h2 style="margin:4px 0">{esc(m["title"]) or esc(m["source_name"])}
<button class="clipbtn" id="titlebtn" title="Rename this meeting">&#9998;</button></h2>
<div class="row">
<form method="post" action="/meeting/{mid}/rerun"><button>Rerun</button></form>
<form method="post" action="/meeting/{mid}/delete" onsubmit="return confirm('Delete this meeting?')"><button>Delete</button></form>
</div></div>
<p class="muted">{facts} · {status_chip(m)} {topics_html}
{('<span class="badge" style="color:#8f2020">' + esc(m['error']) + '</span>') if m['error'] else ''}
{('<span class="badge">Click &#9986; on two lines to cut a clip</span>') if can_play and lines else ''}</p>
<div class="mgrid">{left}{right}</div>"""
    return layout(body, nav="home")


def page_tasks():
    actions = store.open_actions()
    owners, done_rows = {}, []
    for a in actions:
        (done_rows if a["done"] else owners.setdefault(a["owner"] or "(no owner)", [])).append(a)
    secs = []
    for owner in sorted(owners, key=lambda o: (o == "(no owner)", o.lower())):
        items = sorted(owners[owner], key=lambda a: (not a["overdue"], a["due"] or "9999-99-99"))
        lis = "".join(
            f"<li class=\"{'overdue' if a['overdue'] else ''}\">"
            f"<input type='checkbox' data-act='{a['id']}'> <span>{esc(a['task'])}"
            + (f" <span class='badge'>due {esc(a['due'])}</span>" if a["due"] else "")
            + f" — <a href=\"/meeting/{a['meeting_id']}\">{esc(a['title']) or esc(a['source_name'])}</a></span></li>"
            for a in items)
        secs.append(f"<div class='card'><h3 style='margin-top:0'>"
                    f"<span class='owner' data-owner=\"{esc(owner)}\" title='Click to rename'>{esc(owner)}</span> "
                    f"<span class='badge'>{len(items)} open</span></h3><ul class='acts'>{lis}</ul></div>")
    if not secs:
        secs.append("<div class='card'><span class='muted'>Nothing open. Drop a recording in the Inbox to find some.</span></div>")
    done_html = ("<div class='card'><h3 style='margin-top:0'>Done recently</h3><ul class='acts'>"
                 + "".join(
                     f"<li><input type='checkbox' data-act='{a['id']}' checked> <span class='done'>{esc(a['task'])}</span>"
                     f" — <a href=\"/meeting/{a['meeting_id']}\">{esc(a['title']) or esc(a['source_name'])}</a></li>"
                     for a in done_rows[-50:]) + "</ul></div>" if done_rows else "")
    body = (f"<div class='row' style='justify-content:space-between'><h2 style='margin:4px 0'>Tasks</h2>"
            f"<form method='post' action='/digest'><button>Write this week's digest</button></form></div>"
            f"<p class='muted'>Every open action item across all meetings, grouped by owner. "
            f"Click a name to rename the person everywhere.</p>"
            + "".join(secs) + done_html)
    return layout(body, nav="tasks")


def page_ask(qs):
    q = (qs.get("q", [""])[0] or "").strip()
    body = f"""
<div class="card"><h3 style="margin-top:0">Ask Huddle</h3>
<form action="/ask" method="get"><input type="search" name="q" placeholder="What did we decide about the demo deadline?" value="{esc(q)}"></form>
<p class="muted" style="margin:8px 0 0">Answers come only from your transcripts, with citations. Everything stays on this computer.</p></div>"""
    if q:
        if not summarize.ollama_ok(WATCHER.llm_model):
            body += f"<div class='notice'>Ollama is not answering, so Huddle cannot answer right now.</div>"
            return layout(body, nav="ask")
        like = f"%{q}%"
        rows = store.all_rows(
            "select m.id, m.title, l.start, l.text from transcript_lines l"
            " join meetings m on m.id = l.meeting_id"
            " where l.text like ? and m.status='done' order by m.id desc limit 60", (like,))
        excerpts, seen = [], set()
        import transcribe as tr
        for r in rows:
            title = r["title"] or "Meeting"
            if r["id"] not in seen:
                seen.add(r["id"])
                excerpts.append({"mid": r["id"], "title": title, "lines": []})
            if len(excerpts[-1]["lines"]) < 12:
                excerpts[-1]["lines"].append(f"[{tr.format_ts(r['start'])}] {r['text']}")
        if not excerpts:
            body += "<div class='card'><span class='muted'>No transcript mentions that. Try another wording, or check the Search page.</span></div>"
        else:
            blocks = [f"=== {e['title']} ===\n" + "\n".join(e["lines"]) for e in excerpts]
            try:
                ans = summarize.answer(q, blocks, WATCHER.llm_model)
            except Exception as exc:  # noqa: BLE001
                ans = f"The model call failed: {esc(exc)}"
            sources = " · ".join(
                f"<a href='/meeting/{e['mid']}'>{esc(e['title'])}</a>" for e in excerpts)
            body += (f"<div class='card'><h3 style='margin-top:0'>Answer</h3><p style='white-space:pre-wrap'>{esc(ans)}</p>"
                     f"<p class='muted'>Sources: {sources}</p></div>")
    return layout(body, nav="ask")


def page_search(qs):
    q = (qs.get("q", [""])[0] or "").strip()
    kind = (qs.get("kind", ["all"])[0] or "all")
    kinds = [("all", "Everything"), ("transcripts", "Transcripts"), ("decisions", "Decisions"),
             ("questions", "Questions"), ("actions", "Action items")]
    chips = " ".join(
        f"<a class='badge' style=\"{'font-weight:700' if k == kind else ''}\" href=\"/search?q={esc(q)}&kind={k}\">{label}</a>"
        for k, label in kinds)
    body = f"""
<div class="card"><div class="row"><form action="/search" method="get" style="flex:1">
<input type="search" name="q" placeholder="Search everything — transcripts, decisions, questions, action items…" value="{esc(q)}">
<input type="hidden" name="kind" value="{esc(kind)}"></form></div>
<p class="muted" style="margin:10px 0 0">{chips}</p></div>"""
    if q:
        hits = store.search(q, kind)
        if hits:
            body += "".join(
                f"<div class='card'><a href='/meeting/{h['id']}'><b>{esc(h['title']) or 'Meeting'}</b></a> "
                f"<span class='badge'>{h['kind']}</span> <small class='muted'>{esc(h['created'][:16])}</small>"
                f"<p style='margin:6px 0 0'>…{esc(h['snippet'])}…</p></div>" for h in hits)
        else:
            body += "<div class='card'><span class='muted'>Nothing found.</span></div>"
    return layout(body, nav="search")


def page_settings():
    watch_ok = os.path.isdir(WATCHER.watch_dir)
    out_ok = os.path.isdir(os.path.join(WATCHER.out_dir, "Meetings"))
    disk = shutil.disk_usage(os.path.expanduser("~"))
    models_mb = 0
    for d in ("models", "media"):
        p = os.path.join(ROOT, d)
        if os.path.isdir(p):
            models_mb = sum(os.path.getsize(os.path.join(r, f)) for r, _, fs in os.walk(p) for f in fs) // (1024 * 1024)
    lines = [
        f"Watch folder: <b>{esc(WATCHER.watch_dir)}</b> — {'exists' if watch_ok else '<b>missing</b>'}",
        f"Output folder: <b>{esc(WATCHER.out_dir)}</b> — {'Meetings folder exists' if out_ok else 'not created yet'}",
        f"Whisper model: <b>{esc(WATCHER.whisper_model)}</b> (faster-whisper, downloads on first use)",
        f"Summary model: <b>{esc(WATCHER.llm_model)}</b> via Ollama — {'reachable' if summarize.ollama_ok(WATCHER.llm_model) else '<b>not reachable</b>'}",
        f"Speaker labels: <b>{'on — HF_TOKEN is set' if os.environ.get('HF_TOKEN') else 'off — set HF_TOKEN in .env to enable pyannote'}</b>",
        f"Disk: <b>{disk.free // (1024 ** 3)} GB free</b> · models and media: {models_mb} MB",
    ]
    errs = store.all_rows("select * from meetings where status='error' order by id desc")
    err_html = "".join(
        f"<tr><td><a href='/meeting/{e['id']}'>{esc(e['title']) or esc(e['source_name'])}</a><br><small class='muted'>{esc(e['error'])}</small></td>"
        f"<td><form method='post' action='/meeting/{e['id']}/retry'><button>Retry</button></form></td></tr>" for e in errs)
    events = store.all_rows(
        "select e.created, e.text, m.source_name from events e join meetings m on m.id=e.meeting_id"
        " order by e.id desc limit 20")
    style = store.get_setting("style", "general")
    style_opts = "".join(
        f"<option value='{k}' {'selected' if k == style else ''}>{v}</option>"
        for k, v in summarize.STYLES.items())
    body = f"""
<div class="card"><h3 style="margin-top:0">Meeting templates</h3>
<form method="post" action="/settings/style"><div class="row">
<select name="style" style="padding:8px;border:1px solid var(--line);border-radius:9px">{style_opts}</select>
<button class="go">Save</button></div></form>
<p class="muted" style="margin:8px 0 0">Shapes the summary and the markdown layout for new meetings. Rerun a meeting to re-summarize it with the new style.</p></div>

<div class="card"><h3 style="margin-top:0">Topic trackers</h3>
<form method="post" action="/settings/topics"><input type="text" name="topics" value="{esc(store.get_setting('topics', ''))}" placeholder="pricing, hiring, demo, Visa">
<button class="go">Save</button></form>
<p class="muted" style="margin:8px 0 0">Comma-separated. Every transcript highlights these words, the home page counts them across the week.</p></div>

<div class="card"><h3 style="margin-top:0">Custom vocabulary</h3>
<form method="post" action="/settings/vocab"><input type="text" name="vocab" value="{esc(store.get_setting('vocabulary', ''))}" placeholder="Huddle, Prateek, SocReel, pCloud">
<button class="go">Save</button></form>
<p class="muted" style="margin:8px 0 0">Names and jargon whispered to the model so it spells them right. Applies to new transcriptions.</p></div>

<div class="card">{ '<br>'.join(lines) }</div>
<h2>Recent activity</h2><div class="card"><small>{'<br>'.join(esc(e['created'][:16]) + ' — ' + esc(e['source_name']) + ' — ' + esc(e['text']) for e in events) or '—'}</small></div>
<h2>Failed meetings</h2><table>{err_html if errs else '<tr><td class=muted>None.</td></tr>'}</table>"""
    return layout(body, nav="settings")


JS_APP = r"""
(function () {
  var mid = null;
  var host = document.querySelector('[data-meeting]');
  if (host) mid = host.getAttribute('data-meeting');

  // ---- action item checkboxes ----
  document.querySelectorAll('input[data-act]').forEach(function (box) {
    box.addEventListener('change', function () {
      fetch('/action/' + box.getAttribute('data-act') + '/toggle', { method: 'POST' })
        .then(function () { location.reload(); });
    });
  });

  // ---- transcript player ----
  var player = document.getElementById('player');
  var lines = Array.prototype.slice.call(document.querySelectorAll('.tline'));

  function setCurrent(line) {
    lines.forEach(function (l) { l.classList.remove('now'); });
    if (line) {
      line.classList.add('now');
      line.scrollIntoView({ block: 'nearest' });
    }
  }

  lines.forEach(function (line) {
    line.addEventListener('click', function (e) {
      if (e.target.classList.contains('spk')) return;
      var t = parseFloat(line.getAttribute('data-start'));
      if (player && isFinite(t)) { player.currentTime = t; player.play(); }
      setCurrent(line);
    });
  });

  if (player && lines.length) {
    var cur = null;
    player.addEventListener('timeupdate', function () {
      var t = player.currentTime, best = null;
      for (var i = 0; i < lines.length; i++) {
        if (parseFloat(lines[i].getAttribute('data-start')) <= t + 0.35) best = lines[i];
        else break;
      }
      if (best !== cur) { cur = best; setCurrent(best); }
    });
  }

  // ---- rename speakers ----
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

  // ---- rename the meeting ----
  var tb = document.getElementById('titlebtn');
  if (tb) tb.addEventListener('click', function () {
    var h2 = document.querySelector('h2');
    var name = prompt('Meeting title:', h2.textContent.replace('✎', '').trim());
    if (!name) return;
    fetch('/meeting/' + mid + '/title', {
      method: 'POST',
      headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
      body: 'title=' + encodeURIComponent(name)
    }).then(function () { location.reload(); });
  });

  // ---- cut a clip: scissors on one line sets the start, on a second line sets the end ----
  var pickStart = null;
  document.querySelectorAll('.clipbtn').forEach(function (btn) {
    btn.addEventListener('click', function (e) {
      e.stopPropagation();
      var line = btn.closest('.tline');
      if (!line) return; // the title's pencil button
      var t = parseFloat(line.getAttribute('data-start'));
      if (pickStart === null) {
        pickStart = t;
        line.classList.add('pickstart');
        return;
      }
      var s = Math.min(pickStart, t), en = Math.max(pickStart, t);
      document.querySelectorAll('.tline.pickstart').forEach(function (x) { x.classList.remove('pickstart'); });
      pickStart = null;
      fetch('/meeting/' + mid + '/clip', {
        method: 'POST',
        headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
        body: 'start=' + s + '&end=' + en
      }).then(function () { location.reload(); });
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
                return self._send(page_home(qs))
            if path == "/search":
                return self._send(page_home(qs))
            if path == "/tasks":
                return self._send(page_tasks())
            if path == "/ask":
                return self._send(page_ask(qs))
            if path == "/search":
                return self._send(page_search(qs))
            if path == "/settings":
                return self._send(page_settings())
            if path == "/app.js":
                js, ctype = page_appjs()
                return self._send(js, ctype=ctype)
            if path.startswith("/recording/"):
                return self._serve_recording(int(path.split("/")[2]))
            if path.startswith("/clip/"):
                _, _, folder, name = path.split("/", 3)
                base = os.path.realpath(os.path.join(WATCHER.clips_dir, unquote(folder)))
                dest = os.path.realpath(os.path.join(base, unquote(name)))
                if not dest.startswith(os.path.realpath(WATCHER.clips_dir) + os.sep) or not os.path.isfile(dest):
                    return self._send(layout("<div class='card'>No such clip.</div>"), code=404)
                with open(dest, "rb") as f:
                    data = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "audio/mpeg")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            if path.startswith("/meeting/"):
                mid = int(path.split("/")[2])
                return self._send(page_meeting(mid))
            if path == "/healthz":
                return self._send("ok", ctype="text/plain")
            return self._send(layout("<div class='card'>Not found.</div>"), code=404)
        except Exception as exc:  # noqa: BLE001
            log.exception("request failed: %s", path)
            return self._send(layout(f"<div class='card'>Something broke: {esc(exc)}</div>"), code=500)

    def _serve_recording(self, mid):
        """Stream the archived recording with HTTP Range so seeking works."""
        path = WATCHER.recording_path(mid)
        if not path:
            return self._send(layout("<div class='card'>No recording is archived for this meeting yet.</div>"), code=404)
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
        with open(path, "rb") as f:
            f.seek(start)
            remaining = length
            while remaining > 0:
                chunk = f.read(min(262144, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)

    def _read_post(self):
        length = int(self.headers.get("Content-Length") or 0)
        return parse_qs(self.rfile.read(length).decode())

    def do_POST(self):
        path = urlparse(self.path).path
        parts = path.strip("/").split("/")
        try:
            if path == "/digest":
                written = WATCHER.write_digest(force=True)
                log.info("digest written: %s", written)
                self.send_response(303)
                self.send_header("Location", "/tasks")
                self.end_headers()
                return
            if path == "/settings" and len(parts) >= 2:
                form = self._read_post()
                if parts[1] == "topics":
                    store.set_setting("topics", (form.get("topics") or [""])[0].strip())
                elif parts[1] == "vocab":
                    store.set_setting("vocabulary", (form.get("vocab") or [""])[0].strip())
                elif parts[1] == "style":
                    store.set_setting("style", (form.get("style") or ["general"])[0].strip())
                self.send_response(303)
                self.send_header("Location", "/settings")
                self.end_headers()
                return
            if path == "/person" and len(parts) >= 2 and parts[1] == "rename":
                form = self._read_post()
                store.rename_person((form.get("old") or [""])[0], (form.get("new") or [""])[0])
                self.send_response(303)
                self.send_header("Location", "/tasks")
                self.end_headers()
                return
            if len(parts) == 3 and parts[1] == "action" and parts[2] == "toggle" and parts[0].isdigit():
                store.run("update action_items set done = 1 - done where id=?", (int(parts[0]),))
                meeting_id = store.one("select meeting_id from action_items where id=?", (int(parts[0]),))
                if meeting_id:
                    WATCHER.rewrite_markdown(meeting_id["meeting_id"])
                return self._send("ok", ctype="text/plain")
            if len(parts) == 3 and parts[0] == "meeting":
                mid = int(parts[1])
                if parts[2] == "rename":
                    form = self._read_post()
                    speaker = (form.get("speaker") or [""])[0]
                    name = (form.get("name") or [""])[0].strip()
                    if speaker and name:
                        store.run("update transcript_lines set speaker=? where meeting_id=? and speaker=?",
                                  (name, mid, speaker))
                        WATCHER.rewrite_markdown(mid)
                    self.send_response(303)
                    self.send_header("Location", f"/meeting/{mid}")
                    self.end_headers()
                    return
                if parts[2] == "rerun":
                    threading.Thread(target=WATCHER.reprocess, args=(mid,),
                                     name="huddle-rerun", daemon=True).start()
                elif parts[2] == "title":
                    form = self._read_post()
                    title = (form.get("title") or [""])[0].strip()
                    if title:
                        store.run("update meetings set title=? where id=?", (title, mid))
                        m = store.one("select * from meetings where id=?", (mid,))
                        if m:
                            store.fts_update(mid, m["title"], m["summary"], m["transcript_text"])
                            WATCHER.rewrite_markdown(mid)
                elif parts[2] == "clip":
                    form = self._read_post()
                    start = float((form.get("start") or ["0"])[0])
                    end = float((form.get("end") or ["0"])[0])
                    if end > start:
                        try:
                            WATCHER.make_clip(mid, start, end)
                        except Exception as exc:  # noqa: BLE001
                            log.exception("clip failed: %s", exc)
                elif parts[2] == "delete":
                    store.run("delete from meetings where id=?", (mid,))
                    self.send_response(303)
                    self.send_header("Location", "/")
                    self.end_headers()
                    return
                elif parts[2] == "retry":
                    WATCHER.retry(mid)
                self.send_response(303)
                self.send_header("Location", f"/meeting/{mid}")
                self.end_headers()
                return
            self.send_response(303)
            self.send_header("Location", "/")
            self.end_headers()
        except Exception as exc:  # noqa: BLE001
            log.exception("post failed: %s", path)
            return self._send(layout(f"<div class='card'>Something broke: {esc(exc)}</div>"), code=500)


def main():
    port = int(env("HUDDLE_PORT", "8010"))
    store.init()
    store.fts_rebuild()
    WATCHER.ensure_folders()
    WATCHER.start()
    # Any meetings stuck "working" from a previous run are marked so the UI is honest.
    store.run("update meetings set status='error', error='Interrupted by a restart' where status in ('queued','working')")
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    log.info("Huddle listening on http://localhost:%d — watching %s", port, WATCHER.watch_dir)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        sys.exit(0)


if __name__ == "__main__":
    main()
