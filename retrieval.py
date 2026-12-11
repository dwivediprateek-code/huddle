"""Hybrid search for Ask Huddle.

Transcripts are split into overlapping chunks, embedded locally with
bge-small-en-v1.5, and stored beside a per-chunk FTS5 index. A question is
answered from the union of BM25 and cosine matches, fused with reciprocal rank
fusion. Everything stays on this machine.

The module is deliberately dependency-light at import time: fastembed is only
loaded when the model is first needed, so the web server still starts fast.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
import time

import numpy as np

import database as store

log = logging.getLogger("huddle")

MODEL = os.environ.get("HUDDLE_EMBED_MODEL", "BAAI/bge-small-en-v1.5")
DIM = 384
ROOT = os.path.dirname(os.path.abspath(__file__))
CACHE_DIR = os.path.join(ROOT, "models", "fastembed")
TARGET_CHARS = 900
OVERLAP_LINES = 1
MAX_CHUNKS = 6
MAX_PER_MEETING = 4
BUDGET = 9000
RRF_K = 60
CANDIDATES = 120

STOP = {
    "what", "did", "we", "the", "about", "was", "were", "have", "has", "who", "when",
    "where", "why", "how", "and", "for", "with", "that", "this", "from", "our", "you",
    "your", "they", "them", "there", "their", "are", "is", "to", "of", "in", "on", "it",
    "be", "any", "can", "should", "would", "could", "do", "does", "say", "said", "tell",
    "me", "us", "my", "i", "a", "an", "at", "by", "or", "not", "no", "yes", "get", "got",
    "discuss", "discussed", "mention", "mentioned", "please", "give", "show", "find",
    "anything", "something", "meeting", "meetings", "summary", "summarise", "summarize",
}

MONTHS = {m.lower(): i for i, m in enumerate(
    ["January", "February", "March", "April", "May", "June", "July",
     "August", "September", "October", "November", "December"], 1)}

_NOT_A_TEAM = re.compile(
    r"\b(team|crew|group|squad|legal|hr|recruiting|recruitment|finance|vendor|panel|board)\b|/", re.I)

_model_lock = threading.Lock()
_model = None
_cache_lock = threading.Lock()
_cache = {}
_generation = 0
_meeting_locks = {}
_meeting_locks_lock = threading.Lock()


# --------------------------------------------------------------------------
# model + vectors
# --------------------------------------------------------------------------

def model_name():
    return MODEL


def _model_obj():
    global _model
    if _model is not None:
        return _model
    with _model_lock:
        if _model is None:
            os.makedirs(CACHE_DIR, exist_ok=True)
            from fastembed import TextEmbedding
            _model = TextEmbedding(model_name=MODEL, cache_dir=CACHE_DIR)
    return _model


def _normalise(vector):
    v = np.asarray(vector, dtype=np.float32)
    norm = float(np.linalg.norm(v))
    if norm:
        v = v / norm
    return v.astype(np.float32)


def _embed_passages(texts):
    return [_normalise(v) for v in _model_obj().passage_embed(texts)]


def _embed_query(question):
    return _normalise(next(iter(_model_obj().query_embed([question]))))


def _bump():
    global _generation
    with _cache_lock:
        _generation += 1


# --------------------------------------------------------------------------
# chunking
# --------------------------------------------------------------------------

def _ts(seconds):
    seconds = int(max(0, seconds or 0))
    return f"{seconds // 3600:02d}:{(seconds % 3600) // 60:02d}:{seconds % 60:02d}"


def _meeting_date(m):
    return (m.get("held_on") or m.get("created") or "")[:10]


def build_chunks(meeting, lines):
    """Split one transcript into overlapping, line-aligned chunks plus a record doc."""
    chunks = []
    seq = 0
    i, n = 0, len(lines)
    while i < n:
        start, size, j = i, 0, i
        while j < n:
            line = lines[j]
            cost = len(line["text"]) + len(line["speaker"] or "") + 12
            if size and size + cost > TARGET_CHARS:
                break
            size += cost
            j += 1
        block = lines[start:j]
        first, last = block[0], block[-1]
        text = "\n".join(
            f"[{_ts(l['start'])}] {l['speaker']}: {l['text']}" if l["speaker"]
            else f"[{_ts(l['start'])}] {l['text']}" for l in block)
        chunks.append({
            "kind": "transcript", "seq": seq,
            "start_line": first["position"], "end_line": last["position"],
            "start_ts": float(first["start"] or 0), "end_ts": float(last["end"] or 0),
            "text": text,
        })
        seq += 1
        if j >= n:
            break
        i = max(j - OVERLAP_LINES, start + 1)

    doc = build_doc(meeting)
    if doc:
        chunks.append({"kind": "doc", "seq": 0, "start_line": 0, "end_line": 0,
                       "start_ts": 0.0, "end_ts": 0.0, "text": doc})
    return chunks


def _list_text(value, limit=8):
    try:
        items = json.loads(value) if isinstance(value, str) else (value or [])
    except (ValueError, TypeError):
        return []
    return [str(x).strip() for x in items[:limit] if str(x).strip()]


def build_doc(meeting):
    """A compact meeting record: the things people ask about in aggregate."""
    mid = meeting["id"]
    parts = [f"Meeting: {meeting.get('title') or 'Untitled'}",
             f"Date: {_meeting_date(meeting) or 'unknown'}"]
    if meeting.get("headline"):
        parts.append(f"Headline: {meeting['headline']}")
    if meeting.get("summary"):
        parts.append(f"Summary: {meeting['summary']}")
    for label, key in (("Decisions", "decisions"), ("Open questions", "open_questions"),
                       ("Topics", "topics")):
        items = _list_text(meeting.get(key), 10)
        if items:
            parts.append(label + ":\n" + "\n".join(f"- {x}" for x in items))
    actions = store.all_rows(
        "select task, owner, due from action_items where meeting_id=? order by position", (mid,))
    if actions:
        parts.append("Action items:\n" + "\n".join(
            f"- {a['task']}" + (f" ({a['owner']})" if a["owner"] else "")
            + (f" due {a['due']}" if a["due"] else "") for a in actions[:12]))
    text = "\n".join(parts)
    return text[:1800]


def _fingerprint(meeting, lines):
    h = hashlib.sha1()
    h.update(MODEL.encode())
    for key in ("title", "summary", "headline", "decisions", "open_questions",
                "topics", "held_on", "created"):
        h.update(str(meeting.get(key) or "").encode())
    for line in lines:
        h.update(f"{line['position']}|{line['speaker']}|{line['text']}".encode())
    return h.hexdigest()


# --------------------------------------------------------------------------
# indexing
# --------------------------------------------------------------------------

def _meeting_lock(mid):
    with _meeting_locks_lock:
        return _meeting_locks.setdefault(mid, threading.Lock())


def _meta(mid):
    row = store.one("select value from index_meta where key=?", (f"meeting:{mid}",))
    if not row:
        return {}
    try:
        return json.loads(row["value"])
    except ValueError:
        return {}


def _rebuild_chunk_fts(conn):
    try:
        conn.execute("drop table if exists chunks_fts")
    except sqlite3.OperationalError:
        pass
    conn.execute("create virtual table chunks_fts using fts5("
                 "text, content='', contentless_delete=1, tokenize='porter unicode61')")
    for row in conn.execute("select id, text from chunks"):
        conn.execute("insert into chunks_fts (rowid, text) values (?,?)", (row["id"], row["text"]))
    conn.commit()


def index_meeting(mid, force=False):
    """(Re)build the vectors and FTS rows for one meeting. Safe to call twice."""
    with _meeting_lock(mid):
        meeting = store.one("select * from meetings where id=?", (mid,))
        if not meeting or meeting.get("status") != "done":
            _drop_meeting(mid)
            return 0
        lines = store.all_rows(
            "select position, start, end, speaker, text from transcript_lines"
            " where meeting_id=? order by position", (mid,))
        fingerprint = _fingerprint(meeting, lines)
        old = _meta(mid)
        if not force and old.get("hash") == fingerprint and old.get("model") == MODEL:
            return int(old.get("chunks") or 0)

        chunks = build_chunks(meeting, lines)
        if not chunks:
            _drop_meeting(mid)
            return 0

        # Embedding is the slow part; do it before touching the old index.
        embedded = _embed_passages([c["text"] for c in chunks])

        conn = store.db()
        try:
            old_ids = [r["id"] for r in conn.execute(
                "select id from chunks where meeting_id=?", (mid,))]
            for rowid in old_ids:
                try:
                    conn.execute("delete from chunks_fts where rowid=?", (rowid,))
                except sqlite3.OperationalError:
                    _rebuild_chunk_fts(conn)
            conn.execute("delete from chunks where meeting_id=?", (mid,))
            for chunk, vector in zip(chunks, embedded):
                cur = conn.execute(
                    "insert into chunks (meeting_id, kind, seq, start_line, end_line,"
                    " start_ts, end_ts, text, embed_model, dim, embedding, updated)"
                    " values (?,?,?,?,?,?,?,?,?,?,?,datetime('now','localtime'))",
                    (mid, chunk["kind"], chunk["seq"], chunk["start_line"], chunk["end_line"],
                     chunk["start_ts"], chunk["end_ts"], chunk["text"], MODEL, DIM,
                     vector.tobytes()))
                conn.execute("insert into chunks_fts (rowid, text) values (?,?)",
                             (cur.lastrowid, chunk["text"]))
            conn.execute(
                "insert into index_meta (key, value) values (?,?)"
                " on conflict(key) do update set value=excluded.value",
                (f"meeting:{mid}", json.dumps(
                    {"hash": fingerprint, "model": MODEL, "chunks": len(chunks),
                     "at": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")})))
            conn.execute(
                "insert into index_meta (key, value) values ('updated',?)"
                " on conflict(key) do update set value=excluded.value",
                (dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),))
            conn.commit()
        finally:
            pass
        _bump()
        return len(chunks)


def _drop_meeting(mid):
    conn = store.db()
    old_ids = [r["id"] for r in conn.execute(
        "select id from chunks where meeting_id=?", (mid,))]
    for rowid in old_ids:
        try:
            conn.execute("delete from chunks_fts where rowid=?", (rowid,))
        except sqlite3.OperationalError:
            _rebuild_chunk_fts(conn)
    conn.execute("delete from chunks where meeting_id=?", (mid,))
    conn.execute("delete from index_meta where key=?", (f"meeting:{mid}",))
    conn.commit()
    if old_ids:
        _bump()


def reindex_all(force=False, progress=None):
    rows = store.all_rows("select id from meetings where status='done' order by id")
    total = 0
    for row in rows:
        n = index_meeting(row["id"], force=force)
        total += n
        if progress:
            progress(row["id"], n)
    return {"meetings": len(rows), "chunks": total}


def ensure_index(progress=None):
    return reindex_all(force=False, progress=progress)


def _background():
    try:
        started = time.time()
        result = ensure_index()
        log.info("search index ready: %d chunks across %d meetings in %.1fs",
                 result["chunks"], result["meetings"], time.time() - started)
    except Exception as exc:  # noqa: BLE001
        log.warning("search index unavailable, Ask will fall back to keyword search: %s", exc)


def start_background_index():
    threading.Thread(target=_background, name="huddle-index", daemon=True).start()


def _on_meeting_changed(mid):
    def work():
        try:
            n = index_meeting(int(mid))
            log.info("search index refreshed for meeting %s (%d chunks)", mid, n)
        except Exception as exc:  # noqa: BLE001
            log.warning("search index refresh failed for meeting %s: %s", mid, exc)
    threading.Thread(target=work, name=f"huddle-index-{mid}", daemon=True).start()


def drop_meeting(meeting_id):
    """Remove a meeting's passages and FTS rows (also called after a delete)."""
    _drop_meeting(int(meeting_id))


def refresh(meeting_id):
    """Public hook for callers that edit transcript lines directly."""
    _on_meeting_changed(meeting_id)


store.set_index_hook(_on_meeting_changed)


# --------------------------------------------------------------------------
# filters
# --------------------------------------------------------------------------

def _names(user_id):
    names = set(store.known_people(user_id))
    try:
        names.update(r["speaker"] for r in store.all_rows(
            "select distinct l.speaker from transcript_lines l"
            " join meetings m on m.id=l.meeting_id"
            " where m.user_id=? and m.status='done'", (user_id,)) if r["speaker"])
    except sqlite3.Error:
        pass
    return {n for n in names if len(n) >= 3 and store.is_real_person(n)
            and not _NOT_A_TEAM.search(n)}


def _date_window(low):
    today = dt.date.today()
    if "today" in low:
        return today, today
    if "yesterday" in low:
        day = today - dt.timedelta(days=1)
        return day, day
    if "this week" in low:
        return today - dt.timedelta(days=today.weekday()), today
    if "last week" in low:
        end = today - dt.timedelta(days=today.weekday() + 1)
        return end - dt.timedelta(days=6), end
    if "this month" in low:
        return today.replace(day=1), today
    if "last month" in low:
        end = today.replace(day=1) - dt.timedelta(days=1)
        return end.replace(day=1), end
    explicit = re.search(r"\b(\d{4})-(\d{2})-(\d{2})\b", low)
    if explicit:
        try:
            day = dt.date(*map(int, explicit.groups()))
            return day, day
        except ValueError:
            pass
    month = re.search(
        r"\b(january|february|march|april|may|june|july|august|september|october|november|december)\b",
        low)
    if month:
        year = re.search(r"\b(20\d{2})\b", low)
        y = int(year.group(1)) if year else today.year
        m = MONTHS[month.group(1)]
        start = dt.date(y, m, 1)
        end = (dt.date(y + (m == 12), 1 if m == 12 else m + 1, 1) - dt.timedelta(days=1))
        return start, end
    return None


def parse_filters(question, user_id):
    low = " " + question.lower() + " "
    filters = {}
    matches = [name for name in _names(user_id)
               if re.search(r"\b" + re.escape(name.lower()) + r"\b", low)]
    if matches:
        person = store.user_by_id(user_id) or {}
        mine = {((person.get("name") or "").strip().lower())}
        mine.add(next(iter(mine)).split(" ")[0] if next(iter(mine)) else "")
        matches.sort(key=lambda n: (n.lower() in mine, -len(n)))
        filters["person"] = matches[0]
    if re.search(r"\binterview(s)?\b", low):
        filters["style"] = "interview"
    window = _date_window(low)
    if window:
        filters["date"] = window
    if re.search(r"\b(last|latest|most recent)\s+(interview|meeting|call|session|catch-?up|1:1)\b", low) \
            or re.search(r"\b(most recent|latest)\b", low):
        filters["latest"] = True
    return filters


def _allowed(user_id, filters, strict=False):
    """Meeting ids passing the soft filters, plus whether a filter was dropped."""
    rows = store.all_rows(
        "select id, title, summary_style, held_on, created from meetings"
        " where status='done' and user_id=? order by id", (user_id,))
    if not rows:
        return [], False
    ids = {r["id"] for r in rows}
    used = False
    if filters.get("style"):
        picked = {r["id"] for r in rows if r["summary_style"] == filters["style"]}
        if picked:
            ids, used = picked, True
    if filters.get("person"):
        name = filters["person"].lower()
        picked = {r["meeting_id"] for r in store.all_rows(
            "select distinct l.meeting_id from transcript_lines l"
            " join meetings m on m.id=l.meeting_id"
            " where m.user_id=? and m.status='done'"
            " and (lower(l.speaker)=? or lower(l.text) like ?)",
            (user_id, name, f"%{name}%"))}
        if picked:
            ids, used = ids & picked, True
    if filters.get("date"):
        start, end = filters["date"]
        picked = set()
        for r in rows:
            day = (r["held_on"] or r["created"] or "")[:10]
            try:
                if start.isoformat() <= day <= end.isoformat():
                    picked.add(r["id"])
            except TypeError:
                pass
        if picked:
            ids, used = ids & picked, True

    relaxed = False
    if not ids:
        if strict:
            return [], False
        ids = {r["id"] for r in rows}
        relaxed = True

    # "the last interview" means one meeting, not a topic search across all of them.
    if filters.get("latest") and used and not filters.get("date") and len(ids) > 1:
        def when(mid):
            r = next(x for x in rows if x["id"] == mid)
            return (r["held_on"] or r["created"] or "")
        ids = {max(ids, key=when)}
    return sorted(ids), relaxed


def _latest_id(rows):
    if not rows:
        return None
    return max(rows, key=lambda r: (r["held_on"] or r["created"] or ""))["id"]


# --------------------------------------------------------------------------
# search
# --------------------------------------------------------------------------

def _terms(question):
    words = re.findall(r"[A-Za-z0-9]+", question)
    return [w.lower() for w in words if len(w) > 1 and w.lower() not in STOP][:12]


def _fts_query(question):
    terms = _terms(question)
    if not terms:
        return ""
    return " OR ".join(f'"{t}"' for t in terms)


def _chunk_rows(user_id):
    return store.all_rows(
        "select c.id, c.meeting_id, c.kind, c.start_line, c.end_line, c.start_ts,"
        " c.end_ts, c.text, c.embedding from chunks c"
        " join meetings m on m.id=c.meeting_id"
        " where m.user_id=? and m.status='done' order by c.id", (user_id,))


def _matrix(user_id):
    key = (user_id, _generation)
    with _cache_lock:
        cached = _cache.get(user_id)
        if cached and cached[0] == _generation:
            return cached[1], cached[2], cached[3]
    ids, mids, vectors = [], [], []
    for row in _chunk_rows(user_id):
        if not row["embedding"]:
            continue
        vec = np.frombuffer(row["embedding"], dtype=np.float32)
        if vec.shape[0] != DIM:
            continue
        ids.append(row["id"])
        mids.append(row["meeting_id"])
        vectors.append(vec)
    matrix = np.vstack(vectors) if vectors else np.zeros((0, DIM), dtype=np.float32)
    ids_arr = np.asarray(ids, dtype=np.int64)
    mids_arr = np.asarray(mids, dtype=np.int64)
    with _cache_lock:
        _cache[user_id] = (_generation, ids_arr, mids_arr, matrix)
    return ids_arr, mids_arr, matrix


def _bm25(question, allowed):
    fts_q = _fts_query(question)
    if not fts_q:
        return []
    allow = set(allowed)
    try:
        if allow and len(allow) <= 900:
            marks = ",".join("?" for _ in allow)
            rows = store.all_rows(
                "select c.id, c.meeting_id from chunks_fts"
                " join chunks c on c.id=chunks_fts.rowid"
                " where chunks_fts match ? and c.meeting_id in"
                f" ({marks}) order by chunks_fts.rank limit ?",
                (fts_q, *sorted(allow), CANDIDATES))
        else:
            rows = store.all_rows(
                "select c.id, c.meeting_id from chunks_fts"
                " join chunks c on c.id=chunks_fts.rowid"
                " where chunks_fts match ? order by chunks_fts.rank limit ?",
                (fts_q, CANDIDATES * 2))
    except sqlite3.Error as exc:
        log.warning("chunk FTS query failed: %s", exc)
        return []
    return [r["id"] for r in rows if r["meeting_id"] in allow][:CANDIDATES]


def _vector(question, allowed, user_id):
    ids, mids, matrix = _matrix(user_id)
    if not len(ids):
        return []
    try:
        qv = _embed_query(question)
    except Exception as exc:  # noqa: BLE001
        log.warning("query embedding failed: %s", exc)
        return []
    scores = matrix @ qv
    allow = np.isin(mids, np.asarray(allowed, dtype=np.int64))
    scores = np.where(allow, scores, -9.0)
    take = min(CANDIDATES, len(scores))
    order = np.argpartition(-scores, take - 1)[:take]
    order = order[np.argsort(-scores[order])]
    return [int(ids[i]) for i in order if scores[i] > -8]


def _rows_for(ids):
    if not ids:
        return {}
    marks = ",".join("?" for _ in ids)
    rows = store.all_rows(f"select * from chunks where id in ({marks})", tuple(ids))
    return {r["id"]: r for r in rows}


def _overlaps(a, b):
    if a["kind"] != "transcript" or b["kind"] != "transcript":
        return False
    lo = max(a["start_line"], b["start_line"])
    hi = min(a["end_line"], b["end_line"])
    if hi < lo:
        return False
    span = min(a["end_line"] - a["start_line"], b["end_line"] - b["start_line"]) + 1
    return (hi - lo + 1) >= max(1, span * 0.5)


def _expanded(chunk):
    if chunk["kind"] != "transcript":
        return chunk["text"]
    lines = store.all_rows(
        "select position, start, speaker, text from transcript_lines"
        " where meeting_id=? and position between ? and ? order by position",
        (chunk["meeting_id"], max(0, chunk["start_line"] - 1), chunk["end_line"] + 1))
    if not lines:
        return chunk["text"]
    return "\n".join(
        f"[{_ts(l['start'])}] {l['speaker']}: {l['text']}" if l["speaker"]
        else f"[{_ts(l['start'])}] {l['text']}" for l in lines)


def _record(mid, meeting_rows):
    m = meeting_rows.get(mid) or store.one(
        "select * from meetings where id=?", (mid,)) or {}
    parts = [f"Meeting: {m.get('title') or 'Untitled'}",
             f"Date: {_meeting_date(m) or 'unknown'}"]
    if m.get("headline"):
        parts.append(f"Headline: {m['headline']}")
    if m.get("summary"):
        parts.append(f"Summary: {m['summary']}")
    decisions = _list_text(m.get("decisions"), 8)
    if decisions:
        parts.append("Decisions:\n" + "\n".join(f"- {d}" for d in decisions))
    questions = _list_text(m.get("open_questions"), 6)
    if questions:
        parts.append("Open questions:\n" + "\n".join(f"- {q}" for q in questions))
    return "\n".join(parts)


def search(question, user_id=None, limit=MAX_CHUNKS, budget=BUDGET, scope=None):
    """Hybrid retrieval. Returns excerpts ready for the answer prompt."""
    user_id = store.actor(user_id)
    question = (question or "").strip()
    empty = {"excerpts": [], "hits": [], "meeting_ids": [], "meetings": 0,
             "relaxed": False, "candidates": 0, "indexed": 0}
    if not question:
        return empty
    count = store.one("select count(*) n from chunks")
    if not count or not count["n"]:
        return empty

    filters = parse_filters(question, user_id)
    if scope == "interview":
        filters["style"] = "interview"
    elif scope == "30d":
        end = dt.date.today()
        filters["date"] = (end - dt.timedelta(days=30), end)
    elif scope and scope.startswith("person:"):
        filters["person"] = scope.split(":", 1)[1]
    allowed, relaxed = _allowed(user_id, filters, strict=bool(scope))
    if not allowed:
        return {**empty, "indexed": int(count["n"])}

    bm25 = _bm25(question, allowed)
    vec = _vector(question, allowed, user_id)
    fused = {}
    for ranked in (bm25, vec):
        for rank, cid in enumerate(ranked, 1):
            fused[cid] = fused.get(cid, 0.0) + 1.0 / (RRF_K + rank)

    rows = _rows_for(list(fused))
    meeting_rows = {r["id"]: r for r in store.all_rows(
        "select id, title, held_on, created, headline, summary, decisions,"
        " open_questions, summary_style from meetings where user_id=? and status='done'",
        (user_id,))}
    terms = {t.lower() for t in _terms(question)}

    # Small, explainable boosts: title match, transcript evidence over records,
    # and explicit recency.
    latest = _latest_id(list(meeting_rows.values()))
    for cid, score in list(fused.items()):
        row = rows.get(cid)
        if not row:
            continue
        m = meeting_rows.get(row["meeting_id"]) or {}
        title = (m.get("title") or "").lower()
        fused[cid] = score * (0.85 if row["kind"] == "doc" else 1.0)
        if any(len(t) >= 4 and t in title for t in terms):
            fused[cid] += 0.004
        if filters.get("latest") and row["meeting_id"] == latest:
            fused[cid] += 0.02

    ordered = sorted(fused.items(), key=lambda kv: -kv[1])

    # Evidence first: keep transcript chunks, then attach the best meeting
    # records for context. Records alone make a confident-sounding but thin answer.
    selected, chosen = [], set()

    def take(row, per_meeting):
        if row["id"] in chosen:
            return False
        if any(_overlaps(row, other) for other in selected):
            return False
        selected.append(row)
        chosen.add(row["id"])
        per_meeting[row["meeting_id"]] = per_meeting.get(row["meeting_id"], 0) + 1
        return True

    per_meeting = {}
    for cid, _score in ordered:
        row = rows.get(cid)
        if not row or row["kind"] != "transcript":
            continue
        if per_meeting.get(row["meeting_id"], 0) >= MAX_PER_MEETING:
            continue
        take(row, per_meeting)
        if sum(1 for r in selected if r["kind"] == "transcript") >= limit:
            break

    docs = 0
    ranked_docs = [rows[cid] for cid, _ in ordered
                   if cid in rows and rows[cid]["kind"] == "doc"]
    ranked_docs.sort(key=lambda r: -fused.get(r["id"], 0))
    for row in ranked_docs:
        if docs >= 3:
            break
        if row["meeting_id"] in per_meeting and any(
                r["kind"] == "doc" and r["meeting_id"] == row["meeting_id"] for r in selected):
            continue
        selected.append(row)
        chosen.add(row["id"])
        per_meeting[row["meeting_id"]] = per_meeting.get(row["meeting_id"], 0) + 1
        docs += 1

    if not selected:
        return {**empty, "relaxed": relaxed, "indexed": int(count["n"])}

    # Group by meeting: record first, then the transcript evidence.
    by_meeting = {}
    for row in selected:
        by_meeting.setdefault(row["meeting_id"], []).append(row)

    blocks, used = [], 0
    hits = []
    for mid in sorted(by_meeting, key=lambda m: -max(
            fused.get(r["id"], 0) for r in by_meeting[m])):
        m = meeting_rows.get(mid) or {}
        title = m.get("title") or "Meeting"
        record = next((r for r in by_meeting[mid] if r["kind"] == "doc"), None)
        header = f"=== {title} ({_meeting_date(m) or 'date unknown'}) ==="
        body = record["text"] if record else _record(mid, meeting_rows)
        block = header + "\n" + body
        if used + len(block) <= budget:
            blocks.append(block)
            used += len(block)
        for row in by_meeting[mid]:
            if row["kind"] == "doc":
                continue
            text = _expanded(row)
            room = budget - used
            if room < 300:
                break
            if len(text) > room:
                text = text[:room]
            blocks.append(text)
            used += len(text)
            hits.append({"meeting_id": mid, "title": title,
                         "date": _meeting_date(m), "start_ts": row["start_ts"],
                         "end_ts": row["end_ts"], "score": round(fused.get(row["id"], 0), 4)})
        if not any(h["meeting_id"] == mid for h in hits):
            hits.append({"meeting_id": mid, "title": title,
                         "date": _meeting_date(m), "start_ts": 0, "end_ts": 0,
                         "score": round(fused.get(record["id"], 0) if record else 0, 4)})

    return {"excerpts": blocks, "hits": hits,
            "meeting_ids": list(by_meeting), "meetings": len(by_meeting),
            "relaxed": relaxed, "candidates": len(fused),
            "indexed": int(count["n"]),
            "filters": {k: (f"{v[0].isoformat()}..{v[1].isoformat()}"
                            if isinstance(v, tuple) else v)
                        for k, v in filters.items()}}


# --------------------------------------------------------------------------
# status
# --------------------------------------------------------------------------

def status():
    try:
        count = store.one("select count(*) n from chunks") or {"n": 0}
        updated = store.one("select value from index_meta where key='updated'")
        return {"chunks": int(count["n"]), "model": MODEL,
                "updated": updated["value"] if updated else "",
                "ready": bool(count["n"])}
    except sqlite3.Error:
        return {"chunks": 0, "model": MODEL, "updated": "", "ready": False}
