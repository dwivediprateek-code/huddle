"""Summary stage: OpenCode Go turns a transcript into title, summary, decisions, actions."""
import json
import logging
import os
import re
import shutil
import subprocess

log = logging.getLogger("huddle")

CHUNK_CHARS = int(os.environ.get("HUDDLE_CHUNK_CHARS", "9000"))  # fewer, larger calls


def opencode_provider():
    return os.environ.get("HUDDLE_OPENCODE_PROVIDER", "opencode-go")


def opencode_model():
    return os.environ.get("HUDDLE_OPENCODE_MODEL", "deepseek-v4.1-flash")


def active_model():
    """Human-readable label for logs and the UI."""
    return f"{opencode_model()} via {opencode_provider()}"

PROMPT = """You are an expert meeting analyst building a permanent record for someone who was not there. Read this part of a transcript and answer in JSON only, no markdown fences, with these keys:
title: a specific working title for the meeting (6 words or fewer), or null for a fragment
headline: one sentence capturing the most important outcome or statement in this part, or null
summary: 4-6 sentences of substance: what was said, what was concluded, why it matters, with specifics (names, numbers, dates)
insights: up to 3 observations that add interpretation beyond the facts — patterns, risks, implications, strengths or concerns — each grounded in the text
speaker_notes: for each person who speaks in this part, an object with keys "speaker" (their label), "tone" (emotional colour: warm, tense, neutral, enthusiastic…), "demeanour" (confident, hesitant, defensive, collaborative…), "style" (sentence length, jargon, questions vs statements, hedging, fillers), "mood" (energised, tired, frustrated, curious…), "evidence" (one short verbatim phrase that supports these readings)
notes: up to 15 short factual notes; include EVERY substantive point, with exact names, numbers, dates, roles, technologies and outcomes. Prefer conclusions over mentions. Do not omit anything material.
decisions: list of strings, decisions that were made
action_items: list of objects with keys "task" (concrete and verb-first, never "someone should…"), "owner" (a person's name or role; use the exact spellings from known people), "due" (YYYY-MM-DD or empty)
open_questions: list of strings, questions left unanswered or follow-ups raised
quotes: up to 2 short verbatim quotes that capture something important, each with its timestamp if one appears in the text
topics: up to 6 short topic tags
Known people (use these exact spellings): {people}
Transcript part:
{body}"""



PROMPT_LITE = """You are an expert meeting analyst. Read this part of a transcript and answer in JSON only, no markdown fences, with these keys:
title: a specific working title (6 words or fewer), or null
headline: one sentence with the most important point, or null
summary: 2-3 sentences
notes: up to 10 short factual notes with names, numbers and outcomes
decisions: list of strings
action_items: list of objects with keys "task", "owner", "due"
open_questions: list of strings
topics: up to 6 short tags
Known people (use these exact spellings): {people}
Transcript part:
{body}"""


def _opencode_auth():
    """The local OpenCode service exposes an HTTP API; its bearer lives in state."""
    path = os.path.expanduser("~/.local/state/opencode/service.json")
    with open(path, encoding="utf-8") as fh:
        info = json.load(fh)
    return (os.environ.get("HUDDLE_OPENCODE_URL") or info.get("url") or
            "http://127.0.0.1:49374", info.get("password") or "")


def _opencode_http(prompt, variant=None):
    """Direct HTTP call. The `opencode api` CLI adds ~40s of agent overhead."""
    import base64
    import urllib.request

    url, password = _opencode_auth()
    model = {"providerID": opencode_provider(), "id": opencode_model()}
    if variant:
        model["variant"] = variant
    payload = json.dumps({"prompt": prompt, "model": model}).encode()
    auth = base64.b64encode(f"opencode:{password}".encode()).decode()
    req = urllib.request.Request(
        url.rstrip("/") + "/api/experimental/generate/text", data=payload,
        headers={"Content-Type": "application/json",
                 "Authorization": "Basic " + auth})
    with urllib.request.urlopen(req, timeout=900) as resp:
        data = json.loads(resp.read())
    return ((data.get("data") or {}).get("text") or "").strip()


def _opencode_chat(prompt, variant=None):
    """One-shot generation through the local OpenCode server (subscription models)."""
    try:
        text = _opencode_http(prompt, variant)
        if text:
            return text
        log.warning("direct OpenCode call returned no text; trying the CLI")
    except Exception as exc:  # noqa: BLE001
        log.warning("direct OpenCode call failed, trying the CLI: %s", exc)

    model = {"providerID": opencode_provider(), "id": opencode_model()}
    if variant:
        model["variant"] = variant
    payload = json.dumps({"prompt": prompt, "model": model})
    proc = subprocess.run(
        ["opencode", "api", "post", "/api/experimental/generate/text", "--data", payload],
        capture_output=True, text=True, timeout=900)
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout or "opencode api failed")[:300])
    data = json.loads(proc.stdout)
    return (data.get("data") or {}).get("text") or ""


def _chat(prompt, think=None):
    """One generation call through the local OpenCode server.

    `think` maps to a reasoning variant: True = deep reasoning (summaries),
    False = fast (briefs, Ask), None = the model's default.
    """
    if think is True:
        variant = os.environ.get("HUDDLE_OPENCODE_REASONING_VARIANT", "high")
    elif think is False:
        variant = os.environ.get("HUDDLE_OPENCODE_FAST_VARIANT", "") or None
    else:
        variant = os.environ.get("HUDDLE_OPENCODE_VARIANT", "") or None
    return _opencode_chat(prompt, variant).strip()


def _parse(text):
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        # Tolerate the model appending prose after the JSON object.
        obj, _ = json.JSONDecoder().raw_decode(text)
        data = obj
    if not isinstance(data, dict):
        raise ValueError("not a JSON object")
    return data


def _merge(partials, style="", reader=""):
    style_line = (STYLES.get(style) or style or "").strip()
    prompt_tpl = """You are writing the permanent record of a meeting for someone who was not there. Below are detailed notes extracted from consecutive parts of one transcript. Merge them into one final JSON object with these keys:
title: specific and descriptive, at most 6 words, never generic like "discussion" or "meeting"
headline: one sentence that captures the single most important outcome
summary: two sentences of orientation for the brief writer (not the final summary)
speaker_profiles: for each distinct speaker, one object with keys "speaker", "tone", "demeanour", "style", "mood", "patterns" (2-4 short repeated habits observed across the meeting, e.g. "answers with a counter-question before committing"), "evidence" (one short verbatim quote). Base these strictly on how they speak in the transcript — word choice, rhythm, hedging, question patterns, mood cues — and merge the per-chunk speaker notes; note where a reading changes during the meeting.
detailed_notes: a complete, ordered record of everything substantive discussed — one entry per point, 15-30 entries. Prefix each with its topic, like "Pricing — the team agreed X because Y". Cover every topic and argument in the notes above; do not summarise away detail, do not repeat the same point twice.
insights: 4-6 bullets of genuine synthesis — patterns, risks, implications, strengths or concerns, and what they mean next. Each must add interpretation beyond the summary; never restate it.
decisions: list of strings, decisions that were made
action_items: list of objects with keys "task", "owner", "due" (YYYY-MM-DD or empty). Merge duplicates, keep owners exact.
open_questions: list of strings
quotes: up to 3 notable verbatim quotes
topics: up to 6 short tags
Rules: be specific — keep names, numbers, dates, technologies. Never write "discussed X" without its conclusion. No filler, no hedging, no invented facts. JSON only, no markdown fences.
Notes:
{body}"""
    payload = json.dumps(partials, ensure_ascii=False)
    # Long payloads can make the model return an empty object or time out: shrink.
    for cap in (12000, 6000):
        prompt = prompt_tpl.format(body=payload[:cap])
        if style_line:
            prompt += "\nContext: " + style_line
        prompt += reader_rule(reader)
        try:
            data = _parse(_chat(prompt))
            if data.get("headline") or data.get("detailed_notes") or data.get("summary"):
                return normalize(data)
            log.warning("merge returned no structure at %d chars; retrying smaller", cap)
        except Exception as exc:  # noqa: BLE001
            log.warning("merge failed at %d chars: %s", cap, exc)
    log.warning("merge exhausted; composing from chunk notes")
    return _merge_naive(partials)


def reader_rule(reader):
    """Briefs are written to the account owner, in the second person."""
    reader = (reader or "").strip()
    if not reader:
        return ""
    first = reader.split()[0]
    return (f"\nThe reader of this record is {reader}. Whenever {first} ({reader}) appears, refer to them as \"you\" "
            f"(\"you argued\", \"your team\"), never by name. Exception: an action item's \"owner\" field keeps their exact name. Everyone else keeps their name.")


def write_brief(data, style="", reader=""):
    """Second pass: write the long narrative summary from the structured record.
    Plain text mode writes far longer, more natural prose than JSON mode."""
    notes = data.get("detailed_notes") or data.get("notes") or []
    decisions = data.get("decisions") or []
    insights = data.get("insights") or []
    if style == "interview":
        shape = """write a 500-700 word interview brief in 4 paragraphs separated by blank lines:
1. The role and the room — who interviewed whom, for what job, and how the conversation was framed.
2. Evidence of fit — strengths, with the names, numbers, and examples from the notes.
3. Concerns and gaps — what was weak, missing, contradicted, or left untested.
4. Recommendation — hire, pass, or a further conversation, and the specific thing still to probe. If the notes do not support a recommendation, say what is missing."""
    else:
        shape = """write a 500-700 word brief in 4-5 paragraphs separated by blank lines:
1. Context — who was involved, the purpose, the setting.
2. The discussion in detail — the substance, arguments, trade-offs, numbers and examples actually mentioned.
3. Decisions and their reasoning — what was agreed and why, including dissenting views.
4. Implications, risks and open issues.
5. Next steps and what to watch."""
    prompt = f"""You are writing the briefing section of a meeting record for a busy executive who was not there. Using the notes below, {shape}
Rules: flowing prose, no bullet points, no headings. Bold the single most important phrase in each paragraph with **double asterisks**. Be specific: keep names, numbers, dates, technologies. Never invent facts not in the notes. Do not mention that you are summarising.
Meeting: {data.get('title') or ''} — {data.get('headline') or ''}
Notes:
{chr(10).join('- ' + str(n) for n in notes[:40])}
Decisions: {'; '.join(str(d) for d in decisions[:12])}
Observations: {'; '.join(str(i) for i in insights[:10])}
""" + reader_rule(reader)
    if style != "interview":
        style_line = (STYLES.get(style) or style or "").strip()
        if style_line:
            prompt += "\nContext for tone: " + style_line
    try:
        # The writer does not need hidden reasoning; leaving it on eats the
        # token budget and truncates the brief.
        text = _chat(prompt, think=False)
        text = (text or "").strip()
        if len(text) < 2500:  # ask once more for the full length
            text2 = _chat(
                prompt + "\nExpand this draft to the full 500-700 words, keeping the same facts:\n" + text,
                think=False).strip()
            if len(text2) > len(text):
                text = text2
        return text
    except Exception as exc:  # noqa: BLE001
        log.warning("brief writer failed: %s", exc)
        return ""


def _merge_naive(partials):
    merged = {"title": "", "headline": "", "summary": "", "insights": [], "detailed_notes": [],
              "speaker_profiles": [], "decisions": [], "action_items": [],
              "open_questions": [], "topics": [], "quotes": [], "notes": []}
    profiles = {}
    seen_tasks = set()
    for p in partials:
        for note in p.get("speaker_notes") or []:
            if not isinstance(note, dict):
                continue
            who = str(note.get("speaker") or "").strip()
            if not who:
                continue
            cur = profiles.setdefault(who, {"speaker": who, "tone": "", "demeanour": "",
                                            "style": "", "mood": "", "patterns": [], "evidence": ""})
            for key in ("tone", "demeanour", "style", "mood"):
                val = str(note.get(key) or "").strip()
                if val and not cur[key]:
                    cur[key] = val
            if note.get("evidence") and not cur["evidence"]:
                cur["evidence"] = str(note["evidence"]).strip()
    merged["speaker_profiles"] = list(profiles.values())
    for p in partials:
        if not merged["title"]:
            merged["title"] = p.get("title") or ""
        if not merged["headline"]:
            merged["headline"] = p.get("headline") or ""
        if p.get("summary"):
            merged["summary"] = (merged["summary"] + " " + p["summary"]).strip()
        for k in ("decisions", "open_questions", "topics", "insights", "quotes", "notes"):
            for v in p.get(k) or []:
                if v and v not in merged[k]:
                    merged[k].append(v)
        for item in p.get("action_items") or []:
            if isinstance(item, str):
                item = {"task": item}
            if not isinstance(item, dict):
                continue
            key = str(item.get("task") or "").lower()
            if key and key not in seen_tasks:
                seen_tasks.add(key)
                merged["action_items"].append(item)
    merged["topics"] = merged["topics"][:6]
    merged["insights"] = merged["insights"][:5]
    merged["quotes"] = merged["quotes"][:3]
    merged["detailed_notes"] = merged["detailed_notes"] or merged["notes"][:30]
    if not merged["summary"]:
        merged["summary"] = " ".join(merged["notes"][:8])
    if not merged["title"]:
        merged["title"] = (merged["headline"] or (merged["topics"][0] if merged["topics"] else ""))[:60]
    return normalize(merged)


def _clean_item(value):
    """Flatten occasional dict-shaped strings like "{'point': '...'}"."""
    import ast
    text = str(value).strip()
    if text.startswith("{") and ("'point'" in text or "'insight'" in text or '"point"' in text):
        try:
            d = ast.literal_eval(text)
            if isinstance(d, dict):
                main = d.get("point") or d.get("insight") or d.get("text") or d.get("note") or ""
                grounded = d.get("grounded_in_text") or d.get("evidence") or ""
                text = str(main).strip() + (f" — {str(grounded).strip()[:120]}" if grounded else "")
        except Exception:
            pass
    return text.strip()


def _as_list(value):
    """Models sometimes return a string where a list was requested."""
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple)):
        return list(value)
    return [value]


def clip_words(text, limit):
    """Shorten text on a word boundary. Never end in the middle of a word."""
    text = " ".join(str(text or "").split())
    if not text or len(text) <= limit:
        return text
    cut = text[:limit]
    space = cut.rfind(" ")
    if space > 0:
        cut = cut[:space]
    return cut.rstrip(" \t,;:") or text[:limit].rstrip()


def normalize(data):
    """Coerce whatever the model returned into safe shapes."""
    out = {}
    out["title"] = clip_words(data.get("title") or "", 80)
    out["headline"] = clip_words(data.get("headline") or "", 300)
    out["summary"] = str(data.get("summary") or "").strip()
    out["notes"] = [_clean_item(d) for d in _as_list(data.get("notes")) if str(d).strip()][:12]
    if not out["summary"] and out["notes"]:
        out["summary"] = " ".join(out["notes"][:8])
    if not out["title"]:
        out["title"] = clip_words(out["headline"] or out["summary"], 60)
    out["insights"] = []
    for raw in _as_list(data.get("insights")):
        if isinstance(raw, dict):
            text = raw.get("point") or raw.get("insight") or raw.get("text") or raw.get("observation") or ""
            grounded = raw.get("grounded_in_text") or raw.get("evidence") or ""
            if text:
                out["insights"].append(_clean_item(text) +
                                       (f" — {str(grounded).strip()[:120]}" if grounded else ""))
        elif str(raw).strip():
            out["insights"].append(_clean_item(raw))
    out["insights"] = out["insights"][:6]
    out["detailed_notes"] = [str(d).strip() for d in _as_list(data.get("detailed_notes"))
                             if str(d).strip()][:40]
    profiles = []
    for raw in data.get("speaker_profiles") or []:
        if not isinstance(raw, dict):
            continue
        who = str(raw.get("speaker") or "").strip()
        if not who:
            continue
        patterns = raw.get("patterns") or []
        if isinstance(patterns, str):
            patterns = [patterns]
        profiles.append({
            "speaker": who,
            "tone": str(raw.get("tone") or "").strip()[:160],
            "demeanour": str(raw.get("demeanour") or "").strip()[:200],
            "style": str(raw.get("style") or "").strip()[:300],
            "mood": str(raw.get("mood") or "").strip()[:160],
            "patterns": [str(p).strip() for p in patterns if str(p).strip()][:4],
            "evidence": str(raw.get("evidence") or "").strip()[:300],
        })
    out["speaker_profiles"] = profiles[:12]
    out["quotes"] = [_clean_item(d) for d in _as_list(data.get("quotes")) if str(d).strip()][:3]
    out["decisions"] = [_clean_item(d) for d in _as_list(data.get("decisions")) if str(d).strip()]
    out["open_questions"] = [_clean_item(d) for d in _as_list(data.get("open_questions")) if str(d).strip()]
    topics = []
    for t in _as_list(data.get("topics")):
        t = str(t).strip()
        if t and t.lower() not in [x.lower() for x in topics]:
            topics.append(t)
    out["topics"] = topics[:6]
    items = []
    for raw in data.get("action_items") or []:
        if isinstance(raw, str):
            raw = {"task": raw}
        if not isinstance(raw, dict):
            continue
        task = str(raw.get("task") or "").strip()
        if task:
            items.append({"task": task, "owner": str(raw.get("owner") or "").strip(),
                          "due": str(raw.get("due") or "").strip()})
    out["action_items"] = items
    return out


STYLE_LABELS = {
    "general": "General meeting",
    "interview": "Interview",
    "one-on-one": "1:1",
    "client-call": "Client call",
    "standup": "Standup",
}

STYLES = {
    "general": "",
    "interview": "This is a job interview recording. Summarize the candidate's fit, strengths, concerns, and recommendation.",
    "one-on-one": "This is a 1:1 between a manager and a report. Summarize how the person is doing, blockers, feedback given, and agreed next steps.",
    "client-call": "This is a call with a client or vendor. Summarize requirements discussed, commitments made, commercial points, and risks.",
    "standup": "This is a team standup. Summarize progress, blockers, and the plan for today.",
}


def summarize(transcript, known_people=None, style="", reader=""):
    """Map-reduce over transcript chunks. Raises when the model is unreachable."""
    text = transcript.strip()
    if not text:
        raise RuntimeError("transcript is empty; nothing to summarize")
    people_line = ", ".join(known_people or []) or "(none yet)"
    style_line = (STYLES.get(style) or style or "").strip()
    chunks = [text[i:i + CHUNK_CHARS] for i in range(0, len(text), CHUNK_CHARS)] or [text]
    partials = []
    for i, chunk in enumerate(chunks):
        prompt = PROMPT.format(body=chunk, people=people_line)
        if style_line:
            prompt += "\nContext: " + style_line
        prompt += reader_rule(reader)
        data = None
        for attempt in (1, 2, 3):
            try:
                if attempt < 3:
                    data = _parse(_chat(prompt))
                else:
                    # Leaner schema: fewer fields means far less chance of the
                    # model truncating its own JSON.
                    data = _parse(_chat(PROMPT_LITE.format(body=chunk, people=people_line)))
                break
            except Exception as exc:
                log.warning("chunk %d/%d attempt %d failed: %s", i + 1, len(chunks), attempt, exc)
        if data is None:
            log.error("skipping chunk %d/%d after two bad answers", i + 1, len(chunks))
            continue
        partials.append(data)
        log.info("summarized chunk %d/%d", i + 1, len(chunks))
    if not partials:
        raise RuntimeError("the model could not produce a usable summary")
    result = _merge(partials, style, reader)
    if len(result.get("summary") or "") < 1200:  # not the elaborate brief we asked for
        brief = write_brief(result, style, reader)
        if len(brief) > len(result.get("summary") or ""):
            result["summary"] = brief
    return result


ASK_PROMPT = """You answer questions about meetings using ONLY the context below. The context has meeting records (title, summary, decisions, action items) followed by transcript excerpts. Every claim must come from the context. Cite transcript evidence inline as [Meeting title, HH:MM:SS]. When a fact comes from the meeting record rather than a timestamped line, cite it as [Meeting title]. If the context does not contain the answer, say what is missing instead of guessing. Be specific: names, numbers, dates, owners. Answer in at most six sentences, plain text.
Question: {question}
Context:
{body}"""


def answer(question, excerpts, reader=""):
    """Ask Huddle: one call over hybrid-retrieved excerpts, retry on empty."""
    body = "\n\n".join(excerpts)[:9500]
    prompt = ASK_PROMPT.format(question=question, body=body) + reader_rule(reader)
    # Deep reasoning before a short answer wastes the token budget; Ask runs
    # on the fast variant by default (HUDDLE_ASK_THINK).
    think = os.environ.get("HUDDLE_ASK_THINK", "0") == "1"
    text = _chat(prompt, think=think)
    if not (text or "").strip():
        text = _chat(ASK_PROMPT.format(question=question, body=body[:6500]) + reader_rule(reader), think=think)
    return (text or "").strip()


def llm_ready():
    """Is the OpenCode service reachable enough to answer?"""
    return bool(shutil.which("opencode")) or os.path.exists(
        os.path.expanduser("~/.local/state/opencode/service.json"))
