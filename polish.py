"""Post-processing: transcript polishing and speaker-name suggestions.

Both run through the OpenCode Go model configured in .env and are
strictly additive: the raw transcript is preserved and can be restored.
"""
import json
import logging
import re

import database as store
import summarize
import transcribe

log = logging.getLogger("huddle")

BATCH_LINES = 80
MAX_BATCHES = int(__import__("os").environ.get("HUDDLE_POLISH_BATCHES", "6"))

POLISH_PROMPT = """You fix speech-to-text errors in a meeting transcript. The lines below are numbered.
Return JSON only: {{"corrections": {{"<line number>": "<corrected text>"}}}}
Include ONLY lines that need a fix. Rules:
- Fix misheard names, company/product names, acronyms, numbers and role titles.
- Keep the speaker's wording, tone and meaning; do not summarise, merge or split lines.
- Do not add commentary. If nothing needs fixing, return {{"corrections": {{}}}}.
Known people: {people}
Vocabulary: {vocab}
Lines:
{lines}"""

SUGGEST_PROMPT = """You identify who is speaking in a meeting transcript. Known people (already recognised voices): {people}
Current speaker labels: {labels}
Read the excerpts and infer the most likely real name for each generic label ("Speaker 2", "Speaker ?").
Only propose a name when the transcript shows people addressing that speaker by name.
Return JSON only:
{{"suggestions": [{{"speaker": "Speaker 2", "name": "Matt B", "confidence": "high|medium|low", "reason": "one short sentence"}}]}}
Excerpts:
{body}"""


def _lines(meeting_id):
    return store.all_rows(
        "select id, position, start, end, speaker, text from transcript_lines where meeting_id=? order by position",
        (meeting_id,))


def _rebuild_text(lines):
    return transcribe.transcript_text(
        [{"start": l["start"], "end": l["end"], "speaker": l["speaker"], "text": l["text"]} for l in lines])


def polish(meeting_id):
    """Fix ASR errors in place. Returns (changed_lines, batches, error)."""
    m = store.one("select * from meetings where id=?", (meeting_id,))
    if not m or not m["transcript_text"]:
        return 0, 0, "no transcript"
    lines = _lines(meeting_id)
    if not lines:
        return 0, 0, "no transcript lines"
    if not m["transcript_raw"]:
        store.run("update meetings set transcript_raw=? where id=?", (m["transcript_text"], meeting_id))
    people = ", ".join(store.known_people()) or "none"
    vocab = store.get_setting("vocabulary", "")
    changed, batches = 0, 0
    for start in range(0, min(len(lines), BATCH_LINES * MAX_BATCHES), BATCH_LINES):
        batch = lines[start:start + BATCH_LINES]
        numbered = "\n".join(
            f"{i + 1}. [{transcribe.format_ts(l['start'])}] {l['speaker']}: {l['text']}"
            for i, l in enumerate(batch))
        prompt = POLISH_PROMPT.format(people=people, vocab=vocab or "none", lines=numbered)
        try:
            data = summarize._parse(summarize._chat(prompt))
            corrections = data.get("corrections") or {}
        except Exception as exc:  # noqa: BLE001
            log.warning("polish batch %d failed: %s", batches + 1, exc)
            batches += 1
            continue
        batches += 1
        for key, fixed in corrections.items():
            try:
                idx = int(key) - 1
            except (TypeError, ValueError):
                continue
            if not (0 <= idx < len(batch)):
                continue
            fixed = str(fixed or "").strip()
            if not fixed or fixed == batch[idx]["text"]:
                continue
            store.run("update transcript_lines set text=? where id=?", (fixed, batch[idx]["id"]))
            batch[idx]["text"] = fixed
            changed += 1
    fresh = _lines(meeting_id)
    text = _rebuild_text(fresh)
    store.run("update meetings set transcript_text=?, polished_at=datetime('now','localtime') where id=?",
              (text, meeting_id))
    if changed:
        store.fts_update(meeting_id, m["title"], m["summary"], text)
    return changed, batches, ""


def suggest_speakers(meeting_id):
    """Propose real names for generic speaker labels. Returns the suggestion list."""
    m = store.one("select * from meetings where id=?", (meeting_id,))
    if not m or not m["transcript_text"]:
        return []
    lines = _lines(meeting_id)
    labels = sorted({l["speaker"] for l in lines if l["speaker"] and l["speaker"].startswith("Speaker")})
    if not labels:
        return []
    sample = lines[:: max(1, len(lines) // 120)][:120]
    body = "\n".join(f"[{transcribe.format_ts(l['start'])}] {l['speaker']}: {l['text']}" for l in sample)
    prompt = SUGGEST_PROMPT.format(people=", ".join(store.known_people()) or "none",
                                   labels=", ".join(labels), body=body)
    try:
        data = summarize._parse(summarize._chat(prompt))
    except Exception as exc:  # noqa: BLE001
        log.warning("speaker suggestions failed: %s", exc)
        return []
    out = []
    for s in data.get("suggestions") or []:
        if not isinstance(s, dict):
            continue
        speaker = str(s.get("speaker") or "").strip()
        name = str(s.get("name") or "").strip()
        if speaker in labels and name and not name.startswith("Speaker"):
            out.append({"speaker": speaker, "name": name,
                        "confidence": str(s.get("confidence") or "medium").lower(),
                        "reason": str(s.get("reason") or "")[:200]})
    store.run("update meetings set speaker_suggestions=? where id=?",
              (json.dumps(out, ensure_ascii=False), meeting_id))
    return out


def restore_raw(meeting_id):
    """Put the unpolished transcript back."""
    m = store.one("select transcript_raw from meetings where id=?", (meeting_id,))
    if not m or not m["transcript_raw"]:
        return False
    raw = m["transcript_raw"]
    store.run("update meetings set transcript_text=?, transcript_raw='', polished_at='' where id=?",
              (raw, meeting_id))
    lines = []
    pat = re.compile(r"^\[(\d\d):(\d\d):(\d\d)\](?: ([^:]+))?: (.*)$")
    for i, line in enumerate(raw.splitlines()):
        mo = pat.match(line.strip())
        if not mo:
            continue
        h, mi, s, label, text = mo.groups()
        lines.append({"position": i, "start": int(h) * 3600 + int(mi) * 60 + int(s),
                      "end": int(h) * 3600 + int(mi) * 60 + int(s), "speaker": (label or "").strip(),
                      "text": text.strip()})
    store.run("delete from transcript_lines where meeting_id=?", (meeting_id,))
    for i, l in enumerate(lines):
        store.run("insert into transcript_lines (meeting_id, position, start, end, speaker, text)"
                  " values (?,?,?,?,?,?)",
                  (meeting_id, i, l["start"], l["end"], l["speaker"], l["text"]))
    m = store.one("select title, summary from meetings where id=?", (meeting_id,)) or {}
    store.fts_update(meeting_id, m.get("title") or "", m.get("summary") or "", raw)
    return True
