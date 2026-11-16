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

# ---- ask retrieval keywords ----
check("stopwords removed", summarize.question_keywords) if False else None
import server  # noqa: E402
check("question keywords", server.question_keywords("What did we decide about the SOW?") == ["decide", "sow"])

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

print(f"\n=== {len(PASS)} passed, {len(FAIL)} failed ===")
sys.exit(1 if FAIL else 0)
