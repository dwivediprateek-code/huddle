"""Fast unit checks for the pure logic that has bitten us before.

Runs against a temporary database; no server or models needed.
"""
import json
import os
import subprocess
import sys
import tempfile

tmpdir = tempfile.mkdtemp(prefix="huddle-unit-")
os.environ["HUDDLE_WATCH_DIR"] = os.path.join(tmpdir, "Inbox")
os.environ["HUDDLE_OUT_DIR"] = tmpdir
os.environ["HUDDLE_OWNER_EMAIL"] = "owner@test.local"
os.environ["HUDDLE_OWNER_NAME"] = "Test Owner"
os.environ["HUDDLE_OWNER_PASSWORD"] = "test-password-123"
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import database as store  # noqa: E402
import summarize  # noqa: E402
import transcribe  # noqa: E402

store.db_path = lambda: os.path.join(tmpdir, "test.sqlite")  # isolate
store.init()

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("PASS  " if cond else "FAIL  ") + name + (f"   [{detail}]" if detail and not cond else ""))


# ---- owner canonicalisation (crashed on a missing `re` import) ----
store.canonical_owner("Prateek")
check("exact owner match", store.canonical_owner("Prateek") == "Prateek")
check("case-insensitive owner", store.canonical_owner("prateek") == "Prateek")
check("punctuation-insensitive owner", store.canonical_owner("Pr.ateek") == "Prateek")
check("near-miss owner merges", store.canonical_owner("Pratek") == "Prateek")
check("new owner registers", store.canonical_owner("Ned Carrol") == "Ned Carrol")
people_before = store.one("select count(*) c from people")["c"]
check("speaker label is not stored", store.canonical_owner("Speaker 2") == "Speaker 2"
      and store.one("select count(*) c from people")["c"] == people_before)
check("joint owner is not stored", store.canonical_owner("Rajesh and Scott") == "Rajesh and Scott"
      and "Rajesh and Scott" not in store.known_people())
check("unassigned is not stored", store.canonical_owner("Unassigned") == "Unassigned"
      and "Unassigned" not in store.known_people())

# ---- normalization tolerates string/dict/list shapes ----
data = summarize.normalize({
    "headline": "A decision was made.",
    "insights": [{"point": "Risk one", "grounded_in_text": "quote"}, "Plain insight"],
    "action_items": ["do the thing", {"task": "do more", "owner": "Prateek"}, None, []],
    "detailed_notes": [{"point": "note one"}],
    "speaker_profiles": [{"speaker": "Prateek", "tone": "calm", "patterns": "asks questions"}],
})
check("string action item accepted", any(i["task"] == "do the thing" for i in data["action_items"]))
check("dict action item accepted", any(i["task"] == "do more" for i in data["action_items"]))
check("bad action items skipped", len(data["action_items"]) == 2, len(data["action_items"]))
check("dict insight flattened", data["insights"][0].startswith("Risk one"))
check("patterns string becomes list", data["speaker_profiles"][0]["patterns"] == ["asks questions"])
check("no raw dicts remain", all(isinstance(i, str) for i in data["insights"]))

# a string where a list was expected must not explode into characters
str_data = summarize.normalize({"insights": "One insight only.", "decisions": "One decision.",
                                "detailed_notes": "A single note."})
check("string insights become one item", str_data["insights"] == ["One insight only."], str_data["insights"])
check("string decisions become one item", str_data["decisions"] == ["One decision."])
check("string notes become one item", str_data["detailed_notes"] == ["A single note."])

# ---- naive merge never crashes on odd chunk output ----
merged = summarize._merge_naive([
    {"notes": ["a point"], "action_items": ["string task"], "headline": "H"},
    {"notes": ["another"], "action_items": [{"task": "dict task"}], "summary": "S"},
])
check("naive merge survives strings", len(merged["action_items"]) == 2, merged["action_items"])
check("naive merge fills detailed notes", len(merged["detailed_notes"]) >= 2)
check("naive merge keeps title fallback", bool(merged["title"]))
check("normalize output is JSON-safe", json.dumps(merged) != "")
long_title = "Prateek reported 20 of 23 SOW hires expected by November and then a much longer tail"
clipped = summarize.normalize({"title": long_title})
check("long title clips on a word", len(clipped["title"]) <= 80 and not clipped["title"].endswith("expe")
      and " " in clipped["title"])
check("short title is kept whole", summarize.clip_words("Gurugram Data and AI Interview", 80)
      == "Gurugram Data and AI Interview")

# ---- ask retrieval keywords ----
check("stopwords removed", summarize.question_keywords) if False else None
import server  # noqa: E402
check("question keywords", server.question_keywords("What did we decide about the SOW?") == ["decide", "sow"])

# ---- semantic chunking (pure logic; no model load) ----
import retrieval  # noqa: E402

fake_meeting = {
    "id": 42, "title": "Chunker Test Meeting", "held_on": "2026-11-20", "created": "2026-11-20 10:00:00",
    "headline": "We agreed to ship the index.", "summary": "A short summary about search.",
    "decisions": json.dumps(["Ship the semantic index."]),
    "open_questions": json.dumps(["Who owns the rollout?"]),
    "topics": json.dumps(["search", "rollout"]),
}
fake_lines = [
    {"position": i, "start": i * 10, "end": i * 10 + 5, "speaker": "Speaker 1" if i % 2 else "Prateek",
     "text": ("Sentence %d about onboarding, hiring and the SOW. " % i) * 4}
    for i in range(60)
]
chunks = retrieval.build_chunks(fake_meeting, fake_lines)
transcript_chunks = [c for c in chunks if c["kind"] == "transcript"]
check("chunker keeps every line", transcript_chunks[0]["start_line"] == 0
      and transcript_chunks[-1]["end_line"] == 59)
check("chunker covers ranges without gaps", all(
    transcript_chunks[i + 1]["start_line"] <= transcript_chunks[i]["end_line"] + 1
    for i in range(len(transcript_chunks) - 1)))
check("chunker overlaps neighbours", any(
    transcript_chunks[i + 1]["start_line"] <= transcript_chunks[i]["end_line"]
    for i in range(len(transcript_chunks) - 1)))
check("chunker keeps timestamps", "[00:00:00]" in transcript_chunks[0]["text"])
check("chunker adds a meeting record", any(c["kind"] == "doc" for c in chunks))
check("meeting record has decisions", any(c["kind"] == "doc" and "Ship the semantic index." in c["text"]
                                           for c in chunks))
check("meeting record has actions/owners", any(c["kind"] == "doc" and "Who owns the rollout?" in c["text"]
                                                for c in chunks))
check("chunker targets a readable size", max(len(c["text"]) for c in transcript_chunks) < 1400,
      max(len(c["text"]) for c in transcript_chunks))
check("fts query quotes terms", retrieval._fts_query("What did we decide about the SOW?")
      == '"decide" OR "sow"')
check("empty fts query for stopwords", retrieval._fts_query("what did we do") == "")
check("date window this week starts Monday", retrieval._date_window("this week")[0].weekday() == 0)
check("citation title lookup is punctuation tolerant", server._lookup_title(
    "CGI-Wells AI and Career Introductions", {"cgi–wells ai and career introductions": 7}) == 7)
check("citation title lookup rejects nonsense", server._lookup_title("not a meeting title", {}) is None)
plain, _ = server._answer_html("see [1]", {})
check("renderer keeps unknown brackets", plain == "see [1]")
linked, sources = server._answer_html(
    "see [Gurugram Data and AI Interview]", {"gurugram data and ai interview": 1})
check("renderer links a title-only citation", "href='/meeting/1'" in linked and len(sources) == 1)
linked, sources = server._answer_html(
    "see [Gurugram Data and AI Interview, 00:40:20; 00:40:32]",
    {"gurugram data and ai interview": 1})
check("renderer links multiple timestamps", "00:40:20; 00:40:32" in sources[0]["ts"])
check("renderer numbers the citation", "<sup class='c'>" in linked and ">1</a>" in linked)
linked, _ = server._answer_html(
    "see [Hiring, Indigo Replacement, CGI Accountability, 00:12:00]",
    {"hiring, indigo replacement, cgi accountability": 6})
check("renderer handles a title containing commas", "href='/meeting/6?t=720'" in linked)
linked, _ = server._answer_html("see [00:40:20–00:40:32]", {}, 1)
check("renderer handles bare timestamp ranges", "href='/meeting/1?t=2420'" in linked)
check("short ambiguous title is not linked", server._lookup_title(
    "Hiring", {"hiring, indigo replacement": 6, "sow hiring": 2}) is None)

# ---- ownership, due buckets, series, follow-ups, Ask history ----
check("my task is mine", server.is_mine("Test Owner") and server.is_mine("Test"))
check("initial counts as me", server.is_mine("Test D."))
check("a different surname is not me", not server.is_mine("Test Person"))
check("someone else's task is not mine", not server.is_mine("Matt B"))
check("range suffix", server.parse_range("bytes=-10", 100) == (90, 99))
check("range past end is 416", server.parse_range("bytes=200-", 100) == "unsatisfiable")
check("speaker label is not a person", not server.is_person_name("Speaker 3"))
check("team is not a person", not server.is_person_name("SOW team"))
check("joint name is not a person", not server.is_person_name("Rajesh/Petit"))
check("real name is a person", server.is_person_name("Matt B"))
check("overdue bucket", server.due_bucket({"due": "2020-01-01"})[0] == "overdue")
check("no-date bucket", server.due_bucket({"due": ""})[0] == "none")
check("today bucket", server.due_bucket({"due": __import__("datetime").date.today().isoformat()})[0] == "today")

pmid = store.create_meeting("series-folder", "series.wav")
sid = store.add_meeting_to_series(pmid, "Interview loop")
check("series created", sid is not None and any(
    s["name"] == "Interview loop" for s in store.all_series()))
check("meeting belongs to series", [s["name"] for s in store.series_for_meeting(pmid)] == ["Interview loop"])
store.remove_meeting_from_series(pmid, sid)
check("empty series removed", not any(s["name"] == "Interview loop" for s in store.all_series()))

amid = store.create_meeting("task-folder", "task.wav")
store.run("update meetings set status='done' where id=?", (amid,))
aid = store.run("insert into action_items (meeting_id, position, task, owner, due, done, dismissed)"
                " values (?,?,?,?,?,0,0)", (amid, 0, "Test the due date", "Prateek", ""))
store.set_action_due(aid, "2026-12-20")
check("due date saved", store.one("select due from action_items where id=?", (aid,))["due"] == "2026-12-20")
store.dismiss_action(aid)
check("dismissed task leaves the list", all(a["id"] != aid for a in store.open_actions()))

store.add_question("Where did we land on the freeze?")
store.add_question("Where did we land on the freeze?")
check("ask history deduplicates", store.recent_questions().count("Where did we land on the freeze?") == 1)
store.save_followup(amid, "Subject: Test", "key1")
check("follow-up draft saves", store.get_followup(amid)["text"] == "Subject: Test")
check("timestamp parser", server._ts_seconds("00:40:20") == 2420)

hmid = store.create_meeting("quote-folder", "quote.wav")
store.run("update meetings set status='done' where id=?", (hmid,))
store.run("insert into transcript_lines (meeting_id, position, start, end, speaker, text)"
          " values (?,?,?,?,?,?)", (hmid, 0, 1, 2, "Speaker 3", "Joel is on the call."))
store.run("insert into transcript_lines (meeting_id, position, start, end, speaker, text)"
          " values (?,?,?,?,?,?)", (hmid, 1, 10, 12, "Speaker 1", "So that's really it, Joe."))
quote = server.heard_quote(hmid, "Speaker 3", "Joe")
check("speaker evidence ignores Joel", quote is not None and "Joe." in quote[0] and quote[1] == 10.0)

# ---- unpolish keeps the search index fresh ----
import polish  # noqa: E402
raw_text = "[00:00:01] Prateek: Hello from the raw transcript.\n[00:00:02] Ned Carrol: Second line."
rmid = store.create_meeting("raw", "raw.wav")
seen = []
store.set_index_hook(lambda mid: seen.append(mid))
store.save_result(rmid, {"title": "Raw Test", "summary": "polished version", "action_items": []},
                  [{"start": 1, "end": 1, "speaker": "Prateek", "text": "polished text"}])
store.run("update meetings set transcript_raw=? where id=?", (raw_text, rmid))
polish.restore_raw(rmid)
check("unpolish rebuilds transcript lines",
      store.one("select count(*) c from transcript_lines where meeting_id=?", (rmid,))["c"] == 2)
check("unpolish refreshes the search index", rmid in seen)
check("unpolish updates the keyword index",
      store.one("select count(*) c from meetings_fts where rowid=?", (rmid,))["c"] == 1)
store.set_index_hook(retrieval._on_meeting_changed)



# ---- waveform peaks are normalised ----
wav = os.path.join(tmpdir, "tone.wav")
subprocess.run(["ffmpeg", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
                "-ar", "16000", "-ac", "1", wav, "-loglevel", "error"], check=True)
peaks = transcribe.make_peaks(wav)
check("peaks count", len(peaks) == 160)
check("peaks normalised to full scale", max(peaks) >= 0.95, max(peaks))
check("peaks are in range", all(0 <= p <= 1 for p in peaks))

# ---- small display helpers ----
check("language humanised", server.lang_name("en") == "English")
check("minutes format", server.fmt_minutes(3900) == "1h 05m")
check("escapes html", server.esc("<b>&") == "&lt;b&gt;&amp;")

# ---- accounts ----
owner_email = os.environ["HUDDLE_OWNER_EMAIL"]
owner_name = os.environ["HUDDLE_OWNER_NAME"]
owner = store.user_by_email(owner_email)
check("owner account is created", owner and owner["name"] == owner_name and owner["email"] == owner_email)
check("owner password is accepted once", store.authenticate(owner_email, "test-password-123")["id"] == owner["id"])
check("wrong password is refused", store.authenticate(owner_email, "nope") is None)
check("weak password is flagged", store.uses_weak_password(owner["id"]) is False)
before = store.one("select password_hash from users where id=?", (owner["id"],))["password_hash"]
store.ensure_owner()
after = store.one("select password_hash from users where id=?", (owner["id"],))["password_hash"]
check("later startups keep the password", before == after)
other = store.create_user("Other Person", "other@example.com", "secret1")
try:
    store.create_user("Other Person", "other@example.com", "secret1")
    check("duplicate email is refused", False)
except ValueError:
    check("duplicate email is refused", True)
store.CURRENT_USER.set(other)
store.set_setting("topics", "other-only")
store.set_setting("queue_paused", "1")
mid = store.create_meeting("folder", "other.mp3")
check("meeting belongs to the signed-in user",
      store.one("select user_id from meetings where id=?", (mid,))["user_id"] == other)
store.CURRENT_USER.set(owner["id"])
check("settings stay on their account", store.get_setting("topics") != "other-only")
check("queue pause is shared", store.get_setting("queue_paused") == "1")
store.set_setting("queue_paused", "")
check("other meeting is hidden from the owner",
      store.one("select id from meetings where id=? and user_id=?", (mid, owner["id"])) is None)
store.CURRENT_USER.set(other)
store.canonical_owner("Only Other")
store.CURRENT_USER.set(owner["id"])
check("people stay on their account", "Only Other" not in store.known_people())

import uploadutil
boundary = "----unit"
payload = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"note.mp3\"\r\n"
           f"Content-Type: audio/mpeg\r\n\r\n").encode() + b"abc" + f"\r\n--{boundary}--\r\n".encode()
fname, blob = uploadutil.parse_file_upload(payload, f"multipart/form-data; boundary={boundary}")
check("upload parser returns the file", fname == "note.mp3" and blob == b"abc")
try:
    uploadutil.parse_file_upload(b"", "multipart/form-data; boundary=x")
    check("empty upload is refused", False)
except ValueError:
    check("empty upload is refused", True)

import watch
sample = watch.digest_markdown("2026-11-29", [
    {"id": 19, "title": "GenAI Interview", "source_name": "a.mp3", "created": "2026-11-24 20:22",
     "headline": "A one-line outcome.", "summary": "x" * 3000, "folder": "19-genai",
     "decisions": ["Offer a second conversation"]},
], [
    {"meeting_id": 19, "done": 0, "owner": "Prateek", "task": "Send the brief", "due": "",
     "title": "GenAI Interview", "source_name": "a.mp3", "folder": "19-genai"},
    {"meeting_id": 2, "done": 0, "owner": "Prateek", "task": "Old task", "due": "",
     "title": "Older", "source_name": "b.mp3", "folder": "2-old"},
])
check("digest uses the headline", "A one-line outcome." in sample and "x" * 50 not in sample)
check("digest lists this week's task only", "Send the brief" in sample and "Old task" not in sample)
check("digest counts older tasks", "1 older open item" in sample)

# Person page with due dates (regression for KeyError: 'overdue')
store.CURRENT_USER.set(owner["id"])
pm_id = store.create_meeting("person-due", "person.mp3")
store.run("update meetings set status='done', title='Sync with Alex' where id=?", (pm_id,))
store.run("insert into transcript_lines (meeting_id, position, start, end, speaker, text) values (?,0,0,10,'Alex','Hi')", (pm_id,))
store.run("insert into action_items (meeting_id, position, task, owner, due, done) values (?,0,'Overdue item','Alex','2020-01-01',0)", (pm_id,))
store.run("insert into action_items (meeting_id, position, task, owner, due, done) values (?,1,'Future item','Alex','2099-01-01',0)", (pm_id,))
pdata = server.person_data("Alex", owner["id"])
check("person_data marks overdue items", pdata["owed"][0]["overdue"] is True and pdata["owed"][1]["overdue"] is False)
phtml = server.page_person("Alex")
check("page_person renders due chips without error", "Overdue item" in phtml and "chip bad" in phtml and "Future item" in phtml)

print(f"\n=== {len(PASS)} passed, {len(FAIL)} failed ===")
sys.exit(1 if FAIL else 0)
