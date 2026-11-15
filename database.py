"""SQLite storage for Huddle."""
import json
import os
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
  decisions json not null default '[]',
  open_questions json not null default '[]',
  topics json not null default '[]',
  status text not null default 'queued',
  detail text not null default '',
  error text not null default '',
  transcript_text text not null default '',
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
        "update meetings set title=?, summary=?, decisions=?, open_questions=?, topics=?,"
        " duration=?, language=?, speakers=?, transcript_text=?, raw_llm=?, status='done', detail='', error=''"
        " where id=?",
        (result.get("title") or "", result.get("summary") or "",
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


def known_people():
    return [r["name"] for r in all_rows("select name from people order by name")]


def canonical_owner(name):
    """Match an owner to a known person case-insensitively; register new people."""
    name = (name or "").strip()
    if not name:
        return ""
    for p in known_people():
        if p.lower() == name.lower():
            return p
    run("insert or ignore into people (name) values (?)", (name,))
    return name


def rename_person(old, new):
    new = (new or "").strip()
    if not old or not new:
        return False
    run("update action_items set owner=? where lower(owner)=lower(?)", (new, old))
    run("delete from people where lower(name)=lower(?)", (new,))
    run("update people set name=? where lower(name)=lower(?)", (new, old))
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


def search(q):
    """Search titles, summaries, and transcripts. Returns meeting hits with a snippet."""
    like = f"%{q}%"
    hits = []
    for m in all_rows(
            "select id, title, created, summary, transcript_text from meetings"
            " where status='done' and (title like ? or summary like ? or transcript_text like ?)"
            " order by id desc", (like, like, like)):
        snippet = ""
        text = m["transcript_text"]
        pos = text.lower().find(q.lower())
        if pos >= 0:
            snippet = text[max(0, pos - 80):pos + 120].replace("\n", " ")
        hits.append({"id": m["id"], "title": m["title"], "created": m["created"], "snippet": snippet})
    return hits
