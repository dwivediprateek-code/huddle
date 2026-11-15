"""Summary stage: Ollama turns a transcript into title, summary, decisions, actions."""
import json
import logging
import os
import re
import urllib.request

log = logging.getLogger("huddle")

OLLAMA_URL = os.environ.get("HUDDLE_OLLAMA_URL", "http://127.0.0.1:11434")
CHUNK_CHARS = 6000  # ~1.5k tokens per chunk, well inside a 12b model's context

PROMPT = """You are a meticulous meeting note taker. Read this part of a meeting transcript and answer in JSON only, no markdown fences, with these keys:
title: a short meeting title (5 words or fewer), or null if this is only a fragment
summary: 2-4 sentences on what was discussed and decided. Wrap the single most important phrase in each sentence in **double asterisks** (names, numbers, dates, decisions).
decisions: list of strings, decisions that were made
action_items: list of objects with keys "task" (a concrete verb-first task, not "someone should…"), "owner" (a person's name or role; use the exact names from the known-people list when the speaker matches), "due" (a date as YYYY-MM-DD, or empty)
open_questions: list of strings, questions left unanswered or follow-ups raised
topics: up to 6 short topic tags
Known people (use these exact spellings for owners): {people}
Transcript part:
{body}"""


def _chat(model, prompt, json_mode=True, num_predict=None):
    body = {
        "model": model, "prompt": prompt, "stream": False,
        "think": False,  # skip private reasoning: much faster, same structured output
        "options": {"temperature": 0.2},
    }
    if json_mode:
        body["format"] = "json"
    if num_predict:
        body["options"]["num_predict"] = num_predict
    req = urllib.request.Request(
        OLLAMA_URL + "/api/generate", data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=300) as resp:
            out = json.loads(resp.read())
    except urllib.error.HTTPError:
        # Older Ollama builds reject the "think" field.
        body.pop("think", None)
        req = urllib.request.Request(
            OLLAMA_URL + "/api/generate", data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=300) as resp:
            out = json.loads(resp.read())
    return out.get("response") or ""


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


def _merge(partials, model):
    prompt = """You are a meeting note taker. Below are notes extracted from consecutive parts of one meeting transcript. Merge them into one final JSON object with these keys:
title (5 words or fewer), summary (one paragraph, with the key phrase in each sentence wrapped in **double asterisks**), decisions (list of strings),
action_items (list of objects with keys "task", "owner", "due" — merge duplicates),
open_questions (list of strings), topics (up to 6 short tags).
Answer in JSON only, no markdown fences.
Notes:
{body}""".format(body=json.dumps(partials, ensure_ascii=False)[:40000])
    try:
        data = _parse(_chat(model, prompt))
    except Exception:
        return _merge_naive(partials)
    return normalize(data)


def _merge_naive(partials):
    merged = {"title": "", "summary": "", "decisions": [], "action_items": [],
              "open_questions": [], "topics": []}
    seen_tasks = set()
    for p in partials:
        if not merged["title"]:
            merged["title"] = p.get("title") or ""
        merged["summary"] = (merged["summary"] + " " + (p.get("summary") or "")).strip()
        for k in ("decisions", "open_questions", "topics"):
            for v in p.get(k) or []:
                if v and v not in merged[k]:
                    merged[k].append(v)
        for item in p.get("action_items") or []:
            key = (item.get("task") or "").lower()
            if item.get("task") and key not in seen_tasks:
                seen_tasks.add(key)
                merged["action_items"].append(item)
    merged["topics"] = merged["topics"][:6]
    return normalize(merged)


def normalize(data):
    """Coerce whatever the model returned into safe shapes."""
    out = {}
    out["title"] = str(data.get("title") or "").strip()[:120]
    out["summary"] = str(data.get("summary") or "").strip()
    out["decisions"] = [str(d).strip() for d in (data.get("decisions") or []) if str(d).strip()]
    out["open_questions"] = [str(d).strip() for d in (data.get("open_questions") or []) if str(d).strip()]
    topics = []
    for t in data.get("topics") or []:
        t = str(t).strip()
        if t and t.lower() not in [x.lower() for x in topics]:
            topics.append(t)
    out["topics"] = topics[:6]
    items = []
    for raw in data.get("action_items") or []:
        if isinstance(raw, str):
            raw = {"task": raw}
        task = str(raw.get("task") or "").strip()
        if task:
            items.append({"task": task, "owner": str(raw.get("owner") or "").strip(),
                          "due": str(raw.get("due") or "").strip()})
    out["action_items"] = items
    return out


STYLES = {
    "general": "",
    "interview": "This is a job interview recording. Summarize the candidate's fit, strengths, concerns, and recommendation.",
    "one-on-one": "This is a 1:1 between a manager and a report. Summarize how the person is doing, blockers, feedback given, and agreed next steps.",
    "client-call": "This is a call with a client or vendor. Summarize requirements discussed, commitments made, commercial points, and risks.",
    "standup": "This is a team standup. Summarize progress, blockers, and the plan for today.",
}


def summarize(transcript, model, known_people=None, style=""):
    """Map-reduce over transcript chunks. Raises on Ollama being unreachable."""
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
        data = None
        for attempt in (1, 2):  # one retry, then skip this chunk and keep going
            try:
                data = _parse(_chat(model, prompt))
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
    if len(chunks) == 1:
        return normalize(partials[0])
    return _merge(partials, model)


ASK_PROMPT = """You answer questions about meetings using ONLY the transcript excerpts below. Every claim must come from the excerpts. When an excerpt supports your answer, cite it inline as [Meeting title, HH:MM:SS]. If the excerpts do not contain the answer, say what is missing. Answer in at most four sentences, plain text.
Question: {question}
Transcript excerpts:
{body}"""


def answer(question, excerpts, model):
    """Ask Huddle: one Ollama call over search-found excerpts, retry on empty."""
    body = "\n\n".join(excerpts)[:12000]
    prompt = ASK_PROMPT.format(question=question, body=body)
    # gemma4 spends tokens on hidden reasoning before answering; a tight cap
    # leaves the visible response empty (done_reason=length).
    text = _chat(model, prompt, json_mode=False, num_predict=700)
    if not (text or "").strip():
        text = _chat(model, ASK_PROMPT.format(question=question, body=body[:6000]),
                     json_mode=False, num_predict=None)
    return (text or "").strip()


def ollama_ok(model):
    try:
        with urllib.request.urlopen(OLLAMA_URL + "/api/tags", timeout=5) as resp:
            names = [m.get("name", "") for m in json.loads(resp.read()).get("models", [])]
        return any(n == model or n.startswith(model.split(":")[0] + ":") for n in names)
    except Exception:
        return False
