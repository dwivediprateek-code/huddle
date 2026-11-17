"""SQLite storage for Huddle."""
import json
import os
import re
import sqlite3
import threading
import time

_LOCAL = threading.local()


def db_path():
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "data.sqlite")


def db():
    """One connection per thread; SQLite WAL makes that safe."""
    conn = getattr(_LOCAL, "conn", None)
    if conn is None:
        conn = sqlite3.connect(db_path(), timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("pragma journal_mode=wal")
        conn.execute("pragma foreign_keys=on")
        _LOCAL.conn = conn
    return conn


SCHEMA = """
create table if not exists meetings (
  id integer primary key,
  title text not null default '',
  folder text not null,
  source_name text not null,
  created text not null,
  duration real not null default 0,
  language text not null default '',
  speakers integer not null default 0,
  summary text not null default '',
  headline text not null default '',
  insights json not null default '[]',
  detailed_notes json not null default '[]',
  speaker_profiles json not null default '[]',
  quotes json not null default '[]',
  decisions json not null default '[]',
  open_questions json not null default '[]',
  topics json not null default '[]',
  status text not null default 'queued',
  detail text not null default '',
  error text not null default '',
  transcript_text text not null default '',
  transcript_raw text not null default '',
  polished_at text not null default '',
  speaker_suggestions json not null default '[]',
  raw_llm text not null default '',
  archive text not null default ''
);
create table if not exists action_items (
  id integer primary key,
  meeting_id integer not null references meetings(id) on delete cascade,
  position integer not null default 0,
  task text not null,
  owner text not null default '',
  due text not null default '',
  done integer not null default 0
);
create table if not exists transcript_lines (
  id integer primary key,
  meeting_id integer not null references meetings(id) on delete cascade,
  position integer not null default 0,
  start real not null,
  end real not null,
  speaker text not null default '',
  text text not null
);
create table if not exists events (
  id integer primary key,
  meeting_id integer not null references meetings(id) on delete cascade,
  created text not null,
  text text not null
);
create table if not exists people (
  id integer primary key,
  name text not null unique
);
create table if not exists voices (
  id integer primary key,
  name text not null unique,
  embedding text not null,
  samples integer not null default 1,
  updated text not null default ''
);
create table if not exists meeting_voices (
  meeting_id integer not null references meetings(id) on delete cascade,
  speaker text not null,
  embedding text not null,
  primary key (meeting_id, speaker)
);
create table if not exists settings (
  key text primary key,
  value text not null default ''
);
create virtual table if not exists meetings_fts using fts5(
  title, summary, transcript, content='', contentless_delete=1
);
create index if not exists transcript_meeting on transcript_lines(meeting_id, position);
create index if not exists action_meeting on action_items(meeting_id, position);
create index if not exists events_meeting on events(meeting_id, id);
"""


def init():
    conn = db()
    conn.executescript(SCHEMA)
    # Migrations for databases created before a column existed.
    cols = [r[1] for r in conn.execute("pragma table_info(meetings)")]
    if "archive" not in cols:
        conn.execute("alter table meetings add column archive text not null default ''")
    if "headline" not in cols:
        conn.execute("alter table meetings add column headline text not null default ''")
    if "insights" not in cols:
        conn.execute("alter table meetings add column insights json not null default '[]'")
    if "quotes" not in cols:
        conn.execute("alter table meetings add column quotes json not null default '[]'")
    if "detailed_notes" not in cols:
        conn.execute("alter table meetings add column detailed_notes json not null default '[]'")
    if "speaker_profiles" not in cols:
        conn.execute("alter table meetings add column speaker_profiles json not null default '[]'")
    if "transcript_raw" not in cols:
        conn.execute("alter table meetings add column transcript_raw text not null default ''")
    if "polished_at" not in cols:
        conn.execute("alter table meetings add column polished_at text not null default ''")
    if "speaker_suggestions" not in cols:
        conn.execute("alter table meetings add column speaker_suggestions json not null default '[]'")
    conn.commit()


def one(sql, args=()):
    row = db().execute(sql, args).fetchone()
    return dict(row) if row else None


def all_rows(sql, args=()):
    return [dict(r) for r in db().execute(sql, args).fetchall()]


def run(sql, args=()):
    conn = db()
    cur = conn.execute(sql, args)
    conn.commit()
    return cur.lastrowid


def log_event(meeting_id, text):
    run("insert into events (meeting_id, created, text) values (?, datetime('now', 'localtime'), ?)",
        (meeting_id, text))


def create_meeting(folder, source_name, status="queued", detail=""):
    now_work = "insert into meetings (folder, source_name, created, status, detail) values (?, ?, datetime('now', 'localtime'), ?, ?)"
    return run(now_work, (folder, source_name, status, detail))


def set_status(meeting_id, status, detail="", error=""):
    run("update meetings set status=?, detail=?, error=? where id=?", (status, detail, error, meeting_id))


def save_result(meeting_id, result, lines):
    """Persist the LLM result and transcript; replace previous rows."""
    conn = db()
    conn.execute(
        "update meetings set title=?, summary=?, headline=?, insights=?, detailed_notes=?, speaker_profiles=?, quotes=?, decisions=?, open_questions=?, topics=?,"
        " duration=?, language=?, speakers=?, transcript_text=?, raw_llm=?, status='done', detail='', error=''"
        " where id=?",
        (result.get("title") or "", result.get("summary") or "",
         result.get("headline") or "",
         json.dumps(result.get("insights") or [], ensure_ascii=False),
         json.dumps(result.get("detailed_notes") or [], ensure_ascii=False),
         json.dumps(result.get("speaker_profiles") or [], ensure_ascii=False),
         json.dumps(result.get("quotes") or [], ensure_ascii=False),
         json.dumps(result.get("decisions") or [], ensure_ascii=False),
         json.dumps(result.get("open_questions") or [], ensure_ascii=False),
         json.dumps(result.get("topics") or [], ensure_ascii=False),
         result.get("duration") or 0, result.get("language") or "",
         result.get("speaker_count") or 0,
         result.get("transcript_text") or "", result.get("raw_llm") or "", meeting_id))
    conn.execute("delete from action_items where meeting_id=?", (meeting_id,))
    for i, item in enumerate(result.get("action_items") or []):
        conn.execute(
            "insert into action_items (meeting_id, position, task, owner, due) values (?,?,?,?,?)",
            (meeting_id, i, item.get("task") or "", item.get("owner") or "", item.get("due") or ""))
    conn.execute("delete from transcript_lines where meeting_id=?", (meeting_id,))
    for i, line in enumerate(lines or []):
        conn.execute(
            "insert into transcript_lines (meeting_id, position, start, end, speaker, text) values (?,?,?,?,?,?)",
            (meeting_id, i, line.get("start") or 0, line.get("end") or 0,
             line.get("speaker") or "", line.get("text") or ""))
    conn.commit()
    fts_update(meeting_id, result.get("title") or "", result.get("summary") or "",
               result.get("transcript_text") or "")


def known_people():
    return [r["name"] for r in all_rows("select name from people order by name")]


def canonical_owner(name):
    """Match an owner to a known person case- and punctuation-insensitively."""
    import difflib

    name = (name or "").strip()
    if not name:
        return ""
    norm = re.sub(r"[^a-z0-9]", "", name.lower())
    people = known_people()
    for p in people:
        if p.lower() == name.lower():
            return p
    for p in people:
        if re.sub(r"[^a-z0-9]", "", p.lower()) == norm:
            return p
    best, score = None, 0.0
    for p in people:
        ratio = difflib.SequenceMatcher(None, norm, re.sub(r"[^a-z0-9]", "", p.lower())).ratio()
        if ratio > score:
            best, score = p, ratio
    if best and score >= 0.88:
        return best
    run("insert or ignore into people (name) values (?)", (name,))
    return name


def rename_person(old, new):
    new = (new or "").strip()
    if not old or not new:
        return False
    run("update action_items set owner=? where lower(owner)=lower(?)", (new, old))
    run("delete from people where lower(name)=lower(?)", (new,))
    run("update people set name=? where lower(name)=lower(?)", (new, old))
    try:
        run("update voices set name=? where lower(name)=lower(?)", (new, old))
    except Exception:
        # A voice profile already exists under the new name; keep that one.
        run("delete from voices where lower(name)=lower(?)", (old,))
    return True


def open_actions():
    """Every action item with its meeting, open first, overdue first."""
    rows = all_rows(
        "select a.*, m.title, m.created, m.status mstatus, m.folder"
        " from action_items a join meetings m on m.id=a.meeting_id"
        " where m.status='done' order by a.done asc, a.owner, a.due, m.id desc")
    today = time.strftime("%Y-%m-%d")
    for r in rows:
        r["overdue"] = bool(r["due"] and r["due"] < today and not r["done"])
    return rows


def get_setting(key, default=""):
    r = one("select value from settings where key=?", (key,))
    return r["value"] if r else default


def set_setting(key, value):
    run("insert into settings (key, value) values (?, ?) on conflict(key) do update set value=excluded.value",
        (key, value))


def fts_update(meeting_id, title, summary, transcript):
    conn = db()
    try:
        conn.execute("delete from meetings_fts where rowid=?", (meeting_id,))
    except sqlite3.OperationalError:
        # Older SQLite without contentless_delete: rebuild the index wholesale.
        fts_rebuild()
        return
    conn.execute("insert into meetings_fts (rowid, title, summary, transcript) values (?,?,?,?)",
                 (meeting_id, title or "", summary or "", transcript or ""))
    conn.commit()


def fts_rebuild():
    conn = db()
    try:
        conn.execute("drop table if exists meetings_fts")
    except Exception:
        pass
    try:
        conn.execute("create virtual table meetings_fts using fts5("
                     "title, summary, transcript, content='', contentless_delete=1)")
    except sqlite3.OperationalError:
        conn.execute("create virtual table meetings_fts using fts5("
                     "title, summary, transcript, content='')")
    for m in conn.execute("select id, title, summary, transcript_text from meetings where status='done'"):
        conn.execute("insert into meetings_fts (rowid, title, summary, transcript) values (?,?,?,?)",
                     (m["id"], m["title"] or "", m["summary"] or "", m["transcript_text"] or ""))
    conn.commit()


def voice_profiles():
    rows = all_rows("select name, embedding, samples, updated from voices order by name")
    return [{"name": r["name"], "embedding": json.loads(r["embedding"]),
             "samples": r["samples"], "updated": r["updated"]} for r in rows]


def voice_profile(name):
    r = one("select name, embedding, samples, updated from voices where lower(name)=lower(?)", (name,))
    if not r:
        return None
    return {"name": r["name"], "embedding": json.loads(r["embedding"]),
            "samples": r["samples"], "updated": r["updated"]}


def upsert_voice_profile(name, embedding, samples):
    run("insert into voices (name, embedding, samples, updated) values (?,?,?,datetime('now','localtime'))"
        " on conflict(name) do update set embedding=excluded.embedding,"
        " samples=excluded.samples, updated=excluded.updated",
        (name, json.dumps([round(x, 6) for x in embedding]), samples))


def delete_voice_profile(name):
    run("delete from voices where lower(name)=lower(?)", (name,))


def save_meeting_voices(meeting_id, embeddings):
    db_ = db()
    db_.execute("delete from meeting_voices where meeting_id=?", (meeting_id,))
    for speaker, emb in embeddings.items():
        db_.execute("insert or replace into meeting_voices (meeting_id, speaker, embedding) values (?,?,?)",
                    (meeting_id, speaker, json.dumps([round(x, 6) for x in emb])))
    db_.commit()


def meeting_voice(meeting_id, speaker):
    r = one("select embedding from meeting_voices where meeting_id=? and speaker=?", (meeting_id, speaker))
    return json.loads(r["embedding"]) if r else None


def search(q, kind="all"):
    """Search meetings. kind: all, transcripts, decisions, questions, actions.
    Returns meeting hits with a snippet."""
    q = (q or "").strip()
    if not q:
        return []
    like = f"%{q}%"
    hits = []
    if kind in ("actions", "all"):
        for m in all_rows(
                "select distinct m.id, m.title, m.created, a.task from action_items a"
                " join meetings m on m.id=a.meeting_id where a.task like ? and m.status='done'"
                " order by m.id desc", (like,)):
            hits.append({"id": m["id"], "title": m["title"], "created": m["created"], "snippet": m["task"], "kind": "action"})
    if kind in ("decisions", "all"):
        for m in all_rows(
                "select id, title, created, decisions from meetings"
                " where status='done' and decisions like ? order by id desc", (like,)):
            for d in json.loads(m["decisions"]):
                if q.lower() in d.lower():
                    hits.append({"id": m["id"], "title": m["title"], "created": m["created"],
                                 "snippet": d, "kind": "decision"})
    if kind in ("questions", "all"):
        for m in all_rows(
                "select id, title, created, open_questions from meetings"
                " where status='done' and open_questions like ? order by id desc", (like,)):
            for d in json.loads(m["open_questions"]):
                if q.lower() in d.lower():
                    hits.append({"id": m["id"], "title": m["title"], "created": m["created"],
                                 "snippet": d, "kind": "question"})
    if kind in ("transcripts", "all"):
        rows = []
        try:
            fts_q = " ".join(f'"{w}"' for w in q.replace('"', " ").split())
            rows = [dict(r) for r in db().execute(
                "select rowid from meetings_fts where meetings_fts match ? order by rank limit 50", (fts_q,))]
        except Exception:
            rows = all_rows("select id from meetings where status='done' and transcript_text like ?"
                            " order by id desc", (like,))
        for r in rows:
            m = one("select id, title, created, transcript_text from meetings where id=? and status='done'", (r["rowid"] if "rowid" in r.keys() else r["id"],))
            if not m:
                continue
            text = m["transcript_text"]
            pos = text.lower().find(q.lower())
            if pos >= 0:
                hits.append({"id": m["id"], "title": m["title"], "created": m["created"],
                             "snippet": text[max(0, pos - 80):pos + 120].replace("\n", " "),
                             "kind": "transcript"})
    return hits
