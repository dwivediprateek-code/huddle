"""SQLite storage for Huddle."""
import base64
import contextvars
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import threading
import time

_LOCAL = threading.local()
CURRENT_USER = contextvars.ContextVar("huddle_uid", default=None)

# Starter passwords that must never work from another machine.
WEAK_PASSWORDS = ("default",)
_PBKDF2_ROUNDS = 200_000
GLOBAL_SETTINGS = {"queue_paused"}
_OWNER_ID = None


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
  archive text not null default '',
  summary_style text not null default '',
  held_on text not null default ''
);
create table if not exists action_items (
  id integer primary key,
  meeting_id integer not null references meetings(id) on delete cascade,
  position integer not null default 0,
  task text not null,
  owner text not null default '',
  due text not null default '',
  done integer not null default 0,
  dismissed integer not null default 0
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
create table if not exists series (
  id integer primary key,
  user_id integer not null default 0,
  name text not null,
  created text not null,
  unique(user_id, name)
);
create table if not exists meeting_series (
  meeting_id integer not null references meetings(id) on delete cascade,
  series_id integer not null references series(id) on delete cascade,
  primary key (meeting_id, series_id)
);
create table if not exists followups (
  meeting_id integer primary key references meetings(id) on delete cascade,
  source_key text not null default '',
  text text not null default '',
  created text not null default ''
);
create table if not exists ask_history (
  id integer primary key,
  user_id integer not null references users(id) on delete cascade,
  question text not null,
  created text not null
);
create index if not exists ask_history_user on ask_history(user_id, id desc);
create table if not exists settings (
  user_id integer not null default 0,
  key text not null,
  value text not null default '',
  primary key (user_id, key)
);
create table if not exists users (
  id integer primary key,
  name text not null,
  email text not null unique,
  password_hash text not null,
  created text not null
);
create table if not exists sessions (
  token_hash text primary key,
  user_id integer not null references users(id) on delete cascade,
  created text not null,
  expires text not null
);
create virtual table if not exists meetings_fts using fts5(
  title, summary, transcript, content='', contentless_delete=1
);
create table if not exists chunks (
  id integer primary key,
  meeting_id integer not null references meetings(id) on delete cascade,
  kind text not null default 'transcript',
  seq integer not null default 0,
  start_line integer not null default 0,
  end_line integer not null default 0,
  start_ts real not null default 0,
  end_ts real not null default 0,
  text text not null,
  embed_model text not null default '',
  dim integer not null default 0,
  embedding blob,
  updated text not null default ''
);
create index if not exists chunks_meeting on chunks(meeting_id);
create virtual table if not exists chunks_fts using fts5(
  text, content='', contentless_delete=1, tokenize='porter unicode61'
);
create table if not exists index_meta (
  key text primary key,
  value text not null default ''
);
create index if not exists transcript_meeting on transcript_lines(meeting_id, position);
create index if not exists action_meeting on action_items(meeting_id, position);
create index if not exists events_meeting on events(meeting_id, id);
"""


def uid():
    return CURRENT_USER.get()


def _cols(conn, table):
    return [r[1] for r in conn.execute(f"pragma table_info({table})")]


def hash_password(password):
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, _PBKDF2_ROUNDS)
    return "pbkdf2_sha256$%d$%s$%s" % (
        _PBKDF2_ROUNDS, base64.b64encode(salt).decode(), base64.b64encode(digest).decode())


def verify_password(password, stored):
    try:
        algo, rounds, salt_b64, digest_b64 = stored.split("$", 3)
        if algo != "pbkdf2_sha256":
            return False
        salt = base64.b64decode(salt_b64)
        expect = base64.b64decode(digest_b64)
        got = hashlib.pbkdf2_hmac("sha256", (password or "").encode("utf-8"), salt, int(rounds))
        return hmac.compare_digest(got, expect)
    except (ValueError, TypeError):
        return False


def _token_hash(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def init():
    global _OWNER_ID
    conn = db()
    conn.executescript(SCHEMA)
    # Migrations for databases created before a column existed.
    cols = _cols(conn, "meetings")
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
    if "user_id" not in _cols(conn, "meetings"):
        conn.execute("alter table meetings add column user_id integer not null default 0")
    if "summary_style" not in _cols(conn, "meetings"):
        conn.execute("alter table meetings add column summary_style text not null default ''")
    if "held_on" not in _cols(conn, "meetings"):
        conn.execute("alter table meetings add column held_on text not null default ''")
    if "dismissed" not in _cols(conn, "action_items"):
        conn.execute("alter table action_items add column dismissed integer not null default 0")
    _migrate_people(conn)
    _migrate_voices(conn)
    _migrate_settings(conn)
    conn.commit()
    _OWNER_ID = None
    owner = ensure_owner()
    conn.execute("update meetings set user_id=? where user_id=0 or user_id is null", (owner,))
    conn.execute("update people set user_id=? where user_id=0 or user_id is null", (owner,))
    conn.execute("update voices set user_id=? where user_id=0 or user_id is null", (owner,))
    conn.commit()
    seed_defaults()
    repair_library()


def _migrate_people(conn):
    if "user_id" in _cols(conn, "people"):
        return
    conn.execute("alter table people rename to people_old")
    conn.execute(
        "create table people (id integer primary key, user_id integer not null default 0,"
        " name text not null, unique(user_id, name))")
    conn.execute("insert into people (id, user_id, name) select id, 0, name from people_old")
    conn.execute("drop table people_old")


def _migrate_voices(conn):
    if "user_id" in _cols(conn, "voices"):
        return
    conn.execute("alter table voices rename to voices_old")
    conn.execute(
        "create table voices (id integer primary key, user_id integer not null default 0,"
        " name text not null, embedding text not null, samples integer not null default 1,"
        " updated text not null default '', unique(user_id, name))")
    conn.execute(
        "insert into voices (id, user_id, name, embedding, samples, updated)"
        " select id, 0, name, embedding, samples, updated from voices_old")
    conn.execute("drop table voices_old")


def _migrate_settings(conn):
    if "user_id" in _cols(conn, "settings"):
        return
    rows = list(conn.execute("select key, value from settings"))
    conn.execute("alter table settings rename to settings_old")
    conn.execute(
        "create table settings (user_id integer not null default 0, key text not null,"
        " value text not null default '', primary key (user_id, key))")
    for key, value in rows:
        uid = 0 if key in GLOBAL_SETTINGS else 0
        # user-specific keys are copied onto the owner after ensure_owner.
        conn.execute("insert into settings (user_id, key, value) values (?,?,?)", (uid, key, value))
    conn.execute("drop table settings_old")


def owner_email():
    return os.environ.get("HUDDLE_OWNER_EMAIL", "").strip().lower()


def _find_owner():
    """The configured owner email, else the first account ever made."""
    row = one("select id from users where lower(email)=lower(?)", (owner_email(),)) if owner_email() else None
    return row or one("select id from users order by id limit 1")


def ensure_owner():
    """Create the owner account once, from HUDDLE_OWNER_* in .env.

    With no HUDDLE_OWNER_PASSWORD a random one is generated and written to
    owner-password.txt (readable by this user only). Existing passwords are
    left alone."""
    global _OWNER_ID
    row = _find_owner()
    if row:
        _OWNER_ID = row["id"]
        _claim_legacy_settings(_OWNER_ID)
        return _OWNER_ID
    email = owner_email() or "owner@localhost"
    name = os.environ.get("HUDDLE_OWNER_NAME", "").strip() or "Owner"
    password = os.environ.get("HUDDLE_OWNER_PASSWORD", "")
    if not password or password in WEAK_PASSWORDS:
        password = secrets.token_urlsafe(12)
        path = os.path.join(os.path.dirname(db_path()), "owner-password.txt")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(f"{email}\n{password}\n")
    _OWNER_ID = run(
        "insert into users (name, email, password_hash, created) values (?,?,?,datetime('now','localtime'))",
        (name, email, hash_password(password)))
    _claim_legacy_settings(_OWNER_ID)
    return _OWNER_ID


def _claim_legacy_settings(owner):
    """Settings saved before accounts existed were stored under user 0."""
    conn = db()
    rows = list(conn.execute(
        "select key, value from settings where user_id=0 and key not in (%s)"
        % ",".join("?" * len(GLOBAL_SETTINGS)), tuple(GLOBAL_SETTINGS)))
    for key, value in rows:
        conn.execute(
            "insert into settings (user_id, key, value) values (?,?,?)"
            " on conflict(user_id, key) do nothing", (owner, key, value))
        conn.execute("delete from settings where user_id=0 and key=?", (key,))
    conn.commit()


def owner_id():
    global _OWNER_ID
    if _OWNER_ID:
        return _OWNER_ID
    row = _find_owner()
    if not row:
        return ensure_owner()
    _OWNER_ID = row["id"]
    return _OWNER_ID


def user_by_id(user_id):
    return one("select id, name, email, created from users where id=?", (user_id,))


def user_by_email(email):
    return one("select * from users where lower(email)=lower(?)", ((email or "").strip(),))


def create_user(name, email, password):
    name = (name or "").strip()
    email = (email or "").strip().lower()
    if len(name) < 2:
        raise ValueError("enter your name")
    if "@" not in email or "." not in email.split("@")[-1]:
        raise ValueError("enter a valid email")
    if len(password or "") < 6:
        raise ValueError("password must be at least 6 characters")
    if user_by_email(email):
        raise ValueError("an account with that email already exists")
    return run(
        "insert into users (name, email, password_hash, created) values (?,?,?,datetime('now','localtime'))",
        (name, email, hash_password(password)))


def uses_weak_password(user_id):
    row = one("select password_hash from users where id=?", (user_id,))
    return bool(row) and any(verify_password(p, row["password_hash"]) for p in WEAK_PASSWORDS)


def set_password(user_id, password):
    if len(password or "") < 8:
        raise ValueError("use at least 8 characters")
    if password in WEAK_PASSWORDS:
        raise ValueError("pick a password nobody could guess")
    run("update users set password_hash=? where id=?", (hash_password(password), user_id))
    # The starter-password file has served its purpose; do not leave it behind.
    path = os.path.join(os.path.dirname(db_path()), "owner-password.txt")
    try:
        email = (user_by_id(user_id) or {}).get("email") or ""
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        if email and email.lower() in text.lower():
            os.remove(path)
    except OSError:
        pass


def authenticate(email, password):
    user = user_by_email(email)
    if not user or not verify_password(password or "", user["password_hash"]):
        return None
    return user


def create_session(user_id):
    token = secrets.token_urlsafe(32)
    run("insert into sessions (token_hash, user_id, created, expires) values (?,?,datetime('now'),datetime('now','+30 days'))",
        (_token_hash(token), user_id))
    run("delete from sessions where expires < datetime('now')")
    return token


def user_by_session(token):
    if not token:
        return None
    return one(
        "select u.id, u.name, u.email from sessions s join users u on u.id=s.user_id"
        " where s.token_hash=? and s.expires >= datetime('now')", (_token_hash(token),))


def delete_session(token):
    if token:
        run("delete from sessions where token_hash=?", (_token_hash(token),))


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


def actor(user_id=None):
    """The account a query should use. An explicit id wins, then the request, then the owner."""
    if user_id is not None:
        return int(user_id)
    current = uid()
    return int(current) if current else owner_id()


def create_meeting(folder, source_name, status="queued", detail="", user_id=None):
    user_id = actor(user_id)
    return run(
        "insert into meetings (folder, source_name, created, status, detail, user_id)"
        " values (?, ?, datetime('now', 'localtime'), ?, ?, ?)",
        (folder, source_name, status, detail, user_id))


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


_NOT_A_PERSON = re.compile(
    r"^(speaker\s*\d+|unassigned|unknown|n/?a|none|tbd|someone)$", re.I)
_JOINT_OWNER = re.compile(r"\b(and|&)\b", re.I)

DEFAULT_VOCAB = (
    "Prateek Dwivedi, Ned Carrol, Rakesh, Matt B, Joe B, Brian G, Gaurav, George, "
    "Praveen, Shubhani, Sujit, Sujit G, CGI, Wells Fargo, PNC, GCC, SOW")
DEFAULT_TOPICS = "SOW, GCC, CGI, hiring, PNC, Wells Fargo"
_REPAIR = "20261129"


def is_real_person(name):
    """True for a single person's name. Labels and joint owners are not people."""
    name = (name or "").strip()
    if len(name) < 2:
        return False
    if _NOT_A_PERSON.match(name):
        return False
    if _JOINT_OWNER.search(name):
        return False
    return True


def known_people(user_id=None):
    user_id = actor(user_id)
    return [r["name"] for r in all_rows(
        "select name from people where user_id=? order by name", (user_id,))
        if is_real_person(r["name"])]


def canonical_owner(name, user_id=None):
    """Match an owner to a known person case- and punctuation-insensitively.

    Placeholder labels and joint owners are returned unchanged and not learned,
    so the next summary is not taught that "Speaker 1" is a person.
    """
    import difflib

    name = (name or "").strip()
    if not name:
        return ""
    if not is_real_person(name):
        return name
    user_id = actor(user_id)
    norm = re.sub(r"[^a-z0-9]", "", name.lower())
    people = known_people(user_id)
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
    run("insert or ignore into people (user_id, name) values (?, ?)", (user_id, name))
    return name


def seed_defaults():
    """Fill vocabulary and topic trackers once, when the owner has left them blank."""
    uid = owner_id()
    if not (get_setting("vocabulary", "", uid) or "").strip():
        set_setting("vocabulary", DEFAULT_VOCAB, uid)
    if not (get_setting("topics", "", uid) or "").strip():
        set_setting("topics", DEFAULT_TOPICS, uid)


def _spell(text):
    """Correct the spellings this library already got wrong."""
    if not text or "evedi" not in text.lower():
        return text
    return re.sub(r"\b[Dd]evedi\b", "Dwivedi", text)


def _using_real_library():
    here = os.path.dirname(os.path.abspath(__file__))
    return os.path.abspath(db_path()) == os.path.join(here, "data.sqlite")


def repair_library():
    """One pass over this machine's library: names, title, test debris."""
    if not _using_real_library():
        return
    uid = owner_id()
    done = get_setting("repairs", "", uid) or ""
    if _REPAIR in done.split():
        return
    for row in all_rows("select id, name from people where user_id=?", (uid,)):
        if not is_real_person(row["name"]):
            run("delete from people where id=?", (row["id"],))
    text_cols = ("title", "summary", "headline", "insights", "detailed_notes",
                 "speaker_profiles", "quotes", "decisions", "open_questions",
                 "topics", "transcript_text", "transcript_raw", "raw_llm")
    for row in all_rows("select * from meetings"):
        updates = {}
        for col in text_cols:
            fixed = _spell(row.get(col) or "")
            if fixed != (row.get(col) or ""):
                updates[col] = fixed
        if row["id"] == 1 and (row.get("title") or "").startswith("Prateek reported 20 of 23"):
            updates["title"] = "Gurugram Data and AI Interview"
        if row["id"] in (1, 15, 19) and not (row.get("summary_style") or "").strip():
            updates["summary_style"] = "interview"
        if updates:
            sets = ", ".join(f"{k}=?" for k in updates)
            run(f"update meetings set {sets} where id=?", (*updates.values(), row["id"]))
    for table, cols in (("transcript_lines", ("text", "speaker")),
                        ("action_items", ("task", "owner")),
                        ("events", ("text",))):
        for col in cols:
            for row in all_rows(f"select id, {col} as v from {table} where {col} like '%evedi%'"):
                fixed = _spell(row["v"] or "")
                if fixed != (row["v"] or ""):
                    run(f"update {table} set {col}=? where id=?", (fixed, row["id"]))
    run("delete from events where text like '%TestName%' or text like '%TempName%'")
    guest = one("select id from users where lower(email)=lower(?)", ("huddle-guest@example.com",))
    if guest and not one("select id from meetings where user_id=?", (guest["id"],)):
        gid = guest["id"]
        for table in ("sessions", "settings", "people", "voices"):
            run(f"delete from {table} where user_id=?", (gid,))
        run("delete from users where id=?", (gid,))
        guest_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                 "media", "users", str(gid))
        if os.path.isdir(guest_dir):
            import shutil
            shutil.rmtree(guest_dir, ignore_errors=True)
    work = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "media", "work", "2-standard-recording-30_1")
    if os.path.isdir(work) and not one("select id from meetings where status in ('working','queued')"):
        import shutil
        shutil.rmtree(work, ignore_errors=True)
    _spell_markdown()
    _retitle_markdown(1, "Prateek reported 20 of 23 SOW hires expe",
                      "Gurugram Data and AI Interview")
    fts_rebuild()
    set_setting("repairs", (done + " " + _REPAIR).strip(), uid)


def _library_root():
    return os.path.expanduser(os.environ.get("HUDDLE_OUT_DIR", "~/pCloudDrive/Huddle"))


def _spell_markdown():
    root = _library_root()
    if not os.path.isdir(root):
        return
    for dirpath, dirnames, files in os.walk(root):
        dirnames[:] = [d for d in dirnames if d != "Backups"]
        for name in files:
            if not name.endswith(".md"):
                continue
            path = os.path.join(dirpath, name)
            try:
                with open(path, encoding="utf-8") as fh:
                    text = fh.read()
            except OSError:
                continue
            fixed = _spell(text)
            if fixed != text:
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write(fixed)


def _retitle_markdown(meeting_id, old, new):
    row = one("select folder from meetings where id=?", (meeting_id,))
    if not row or not row.get("folder"):
        return
    folder = os.path.join(_library_root(), "Meetings", row["folder"])
    if not os.path.isdir(folder):
        return
    for name in os.listdir(folder):
        if not name.endswith(".md"):
            continue
        path = os.path.join(folder, name)
        try:
            with open(path, encoding="utf-8") as fh:
                text = fh.read()
        except OSError:
            continue
        if old not in text:
            continue
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text.replace(old, new))


def rename_person(old, new, user_id=None):
    new = (new or "").strip()
    if not old or not new:
        return False
    user_id = actor(user_id)
    run("update action_items set owner=? where lower(owner)=lower(?)"
        " and meeting_id in (select id from meetings where user_id=?)", (new, old, user_id))
    run("delete from people where user_id=? and lower(name)=lower(?)", (user_id, new))
    run("update people set name=? where user_id=? and lower(name)=lower(?)", (new, user_id, old))
    try:
        run("update voices set name=? where user_id=? and lower(name)=lower(?)", (new, user_id, old))
    except Exception:
        # A voice profile already exists under the new name; keep that one.
        run("delete from voices where user_id=? and lower(name)=lower(?)", (user_id, old))
    return True


def open_actions(user_id=None):
    """Every action item with its meeting, open first, overdue first."""
    user_id = actor(user_id)
    rows = all_rows(
        "select a.*, m.title, m.created, m.held_on, m.status mstatus, m.folder, m.source_name"
        " from action_items a join meetings m on m.id=a.meeting_id"
        " where m.status='done' and m.user_id=? and a.dismissed=0"
        " order by a.done asc, a.owner, a.due, m.id desc", (user_id,))
    today = time.strftime("%Y-%m-%d")
    for r in rows:
        r["overdue"] = bool(r["due"] and r["due"] < today and not r["done"])
    return rows


def set_action_due(action_id, due, user_id=None):
    user_id = actor(user_id)
    run("update action_items set due=? where id=? and meeting_id in"
        " (select id from meetings where user_id=?)", (due, action_id, user_id))


def dismiss_action(action_id, user_id=None):
    user_id = actor(user_id)
    run("update action_items set dismissed=1 where id=? and meeting_id in"
        " (select id from meetings where user_id=?)", (action_id, user_id))


def all_series(user_id=None):
    user_id = actor(user_id)
    return all_rows(
        "select s.*, (select count(*) from meeting_series ms where ms.series_id=s.id) n,"
        " (select max(coalesce(m.held_on, m.created)) from meeting_series ms"
        "  join meetings m on m.id=ms.meeting_id where ms.series_id=s.id) last_at"
        " from series s where s.user_id=? order by last_at desc, s.name", (user_id,))


def series_for_meeting(meeting_id, user_id=None):
    user_id = actor(user_id)
    return all_rows(
        "select s.* from series s join meeting_series ms on ms.series_id=s.id"
        " where ms.meeting_id=? and s.user_id=? order by s.name", (meeting_id, user_id))


def add_meeting_to_series(meeting_id, name, user_id=None):
    name = (name or "").strip()[:80]
    if not name:
        return None
    user_id = actor(user_id)
    owned = one("select id from meetings where id=? and user_id=?", (meeting_id, user_id))
    if not owned:
        return None
    run("insert into series (user_id, name, created) values (?,?,datetime('now','localtime'))"
        " on conflict(user_id, name) do nothing", (user_id, name))
    row = one("select id from series where user_id=? and name=?", (user_id, name))
    if row:
        run("insert or ignore into meeting_series (meeting_id, series_id) values (?,?)",
            (meeting_id, row["id"]))
    return row["id"] if row else None


def remove_meeting_from_series(meeting_id, series_id, user_id=None):
    user_id = actor(user_id)
    run("delete from meeting_series where meeting_id=? and series_id=?"
        " and exists (select 1 from series s where s.id=? and s.user_id=?)",
        (meeting_id, series_id, series_id, user_id))
    run("delete from series where id=? and user_id=? and not exists"
        " (select 1 from meeting_series where series_id=?)",
        (series_id, user_id, series_id))


def series_meetings(series_id, user_id=None):
    user_id = actor(user_id)
    return all_rows(
        "select m.* from meetings m join meeting_series ms on ms.meeting_id=m.id"
        " join series s on s.id=ms.series_id"
        " where ms.series_id=? and s.user_id=? and m.user_id=?"
        " order by coalesce(nullif(m.held_on,''), m.created) desc", (series_id, user_id, user_id))


def get_followup(meeting_id):
    return one("select * from followups where meeting_id=?", (meeting_id,))


def save_followup(meeting_id, text, source_key):
    run("insert into followups (meeting_id, source_key, text, created)"
        " values (?,?,?,datetime('now','localtime'))"
        " on conflict(meeting_id) do update set source_key=excluded.source_key,"
        " text=excluded.text, created=excluded.created", (meeting_id, source_key, text))


def recent_questions(user_id=None, limit=6):
    user_id = actor(user_id)
    return [r["question"] for r in all_rows(
        "select question from ask_history where user_id=? order by id desc limit ?",
        (user_id, limit))]


def add_question(question, user_id=None):
    question = (question or "").strip()
    if not question:
        return
    user_id = actor(user_id)
    run("delete from ask_history where user_id=? and lower(question)=lower(?)",
        (user_id, question))
    run("insert into ask_history (user_id, question, created)"
        " values (?,?,datetime('now','localtime'))", (user_id, question))
    run("delete from ask_history where user_id=? and id not in"
        " (select id from ask_history where user_id=? order by id desc limit 30)",
        (user_id, user_id))


def _settings_user(key, user_id=None):
    if key in GLOBAL_SETTINGS:
        return 0
    return actor(user_id)


def get_setting(key, default="", user_id=None):
    r = one("select value from settings where user_id=? and key=?", (_settings_user(key, user_id), key))
    return r["value"] if r else default


def set_setting(key, value, user_id=None):
    su = _settings_user(key, user_id)
    run("insert into settings (user_id, key, value) values (?, ?, ?)"
        " on conflict(user_id, key) do update set value=excluded.value",
        (su, key, value))


_INDEX_HOOK = None


def set_index_hook(fn):
    """The retrieval module registers itself here so a re-summary re-indexes."""
    global _INDEX_HOOK
    _INDEX_HOOK = fn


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
    if _INDEX_HOOK:
        try:
            _INDEX_HOOK(meeting_id)
        except Exception:  # noqa: BLE001 - search index must never break ingestion
            pass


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


def voice_profiles(user_id=None):
    user_id = actor(user_id)
    rows = all_rows(
        "select name, embedding, samples, updated from voices where user_id=? order by name", (user_id,))
    return [{"name": r["name"], "embedding": json.loads(r["embedding"]),
             "samples": r["samples"], "updated": r["updated"]} for r in rows]


def voice_profile(name, user_id=None):
    user_id = actor(user_id)
    r = one("select name, embedding, samples, updated from voices"
            " where user_id=? and lower(name)=lower(?)", (user_id, name))
    if not r:
        return None
    return {"name": r["name"], "embedding": json.loads(r["embedding"]),
            "samples": r["samples"], "updated": r["updated"]}


def upsert_voice_profile(name, embedding, samples, user_id=None):
    user_id = actor(user_id)
    run("insert into voices (user_id, name, embedding, samples, updated)"
        " values (?,?,?,?,datetime('now','localtime'))"
        " on conflict(user_id, name) do update set embedding=excluded.embedding,"
        " samples=excluded.samples, updated=excluded.updated",
        (user_id, name, json.dumps([round(x, 6) for x in embedding]), samples))


def delete_voice_profile(name, user_id=None):
    user_id = actor(user_id)
    run("delete from voices where user_id=? and lower(name)=lower(?)", (user_id, name))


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


def search(q, kind="all", user_id=None):
    """Search one account's meetings. kind: all, transcripts, decisions, questions, actions.
    Returns meeting hits with a snippet. The full-text index is shared, so hits are
    dropped when the meeting belongs to someone else."""
    q = (q or "").strip()
    if not q:
        return []
    user_id = actor(user_id)
    like = f"%{q}%"
    hits = []
    if kind in ("actions", "all"):
        for m in all_rows(
                "select distinct m.id, m.title, m.created, a.task from action_items a"
                " join meetings m on m.id=a.meeting_id"
                " where a.task like ? and m.status='done' and m.user_id=?"
                " order by m.id desc", (like, user_id)):
            hits.append({"id": m["id"], "title": m["title"], "created": m["created"], "snippet": m["task"], "kind": "action"})
    if kind in ("decisions", "all"):
        for m in all_rows(
                "select id, title, created, decisions from meetings"
                " where status='done' and user_id=? and decisions like ? order by id desc", (user_id, like)):
            for d in json.loads(m["decisions"]):
                if q.lower() in d.lower():
                    hits.append({"id": m["id"], "title": m["title"], "created": m["created"],
                                 "snippet": d, "kind": "decision"})
    if kind in ("questions", "all"):
        for m in all_rows(
                "select id, title, created, open_questions from meetings"
                " where status='done' and user_id=? and open_questions like ? order by id desc",
                (user_id, like)):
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
            rows = all_rows(
                "select id from meetings where status='done' and user_id=? and transcript_text like ?"
                " order by id desc", (user_id, like))
        for r in rows:
            mid = r["rowid"] if "rowid" in r.keys() else r["id"]
            m = one("select id, title, created, transcript_text from meetings"
                    " where id=? and status='done' and user_id=?", (mid, user_id))
            if not m:
                continue
            text = m["transcript_text"]
            pos = text.lower().find(q.lower())
            if pos >= 0:
                hits.append({"id": m["id"], "title": m["title"], "created": m["created"],
                             "snippet": text[max(0, pos - 80):pos + 120].replace("\n", " "),
                             "kind": "transcript"})
    return hits
