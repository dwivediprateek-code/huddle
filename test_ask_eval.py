#!/usr/bin/env python3
"""Retrieval quality check for Ask Huddle on the real library.

Compares the old keyword scan with the hybrid index on a hand-labelled set of
questions. Read-only: it never writes to the database.

    python test_ask_eval.py
    python test_ask_eval.py --assert
"""
import argparse
import re
import sys

import database as store
import retrieval

# Questions and the meetings that genuinely contain the answer. A question can
# legitimately live in more than one meeting (e.g. SOW decisions).
GOLD = [
    ("What did we decide about the SOW?", {3, 5, 6, 18}),
    ("What is the plan for the AI gateway?", {2, 13}),
    ("What risks did PNC raise about BOT ownership?", {17}),
    ("What did Brian G say about the PFI role?", {15}),
    ("What did Khujpo say about the GenAI roadmap?", {19}),
    ("What is the First Bank 2027 plan?", {12}),
    ("What did we decide about the Indigo replacement?", {6, 13}),
    ("Who is Mahendra Kandukuri?", {16}),
    ("What is the CGI MVP reporting plan?", {16}),
    ("Summarise the last interview", {19}),
    ("What did we decide about Dock AI?", {18}),
    ("What is the observability plan?", {3, 8, 18}),
    ("What did Ned Carrol say about headcount?", {4, 5, 10, 14}),
    ("What was decided about hiring 40 people?", {5}),
    ("What did we discuss about Wells Fargo's AI portfolio?", {15, 19}),
]

STOP = {
    "what", "did", "we", "the", "about", "was", "were", "have", "has", "who", "when",
    "where", "why", "how", "and", "for", "with", "that", "this", "from", "our", "you",
    "your", "they", "them", "there", "their", "are", "is", "to", "of", "in", "on", "it",
    "be", "any", "can", "should", "would", "could", "do", "does", "say", "said", "tell",
    "me", "us", "my", "i", "a", "an", "at", "by", "or", "not", "no", "yes", "get", "got",
}


def baseline(question):
    """The pre-index behaviour: substring hits, newest meetings first, top 3."""
    words = re.findall(r"[a-zA-Z0-9]+", question.lower())
    kws = [w for w in words if len(w) > 2 and w not in STOP][:8]
    if not kws:
        return []
    clauses = " or ".join(["l.text like ?"] * len(kws))
    rows = store.all_rows(
        f"select m.id, l.text from transcript_lines l"
        f" join meetings m on m.id = l.meeting_id"
        f" where ({clauses}) and m.status='done' and m.user_id=?"
        f" order by m.id desc limit 400",
        tuple(f"%{k}%" for k in kws) + (store.owner_id(),))
    scored = []
    for row in rows:
        low = row["text"].lower()
        scored.append((sum(1 for k in kws if k in low), row["id"]))
    scored.sort(key=lambda pair: -pair[0])
    out = []
    for _, mid in scored:
        if mid not in out:
            out.append(mid)
        if len(out) == 3:
            break
    return out


def hybrid(question):
    result = retrieval.search(question)
    out = []
    for hit in result.get("hits") or []:
        if hit["meeting_id"] not in out:
            out.append(hit["meeting_id"])
    return out


def score(ids, expected, k):
    return bool(set(ids[:k]) & expected)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--assert", dest="assert_", action="store_true")
    args = parser.parse_args()

    store.init()
    if not retrieval.status()["ready"]:
        print("index is empty; run: python reindex.py")
        return 1

    rows = []
    for question, expected in GOLD:
        old = baseline(question)
        new = hybrid(question)
        rows.append((question, expected, old, new))
        mark = "ok " if score(new, expected, 3) else "MISS"
        print(f"{mark}  {question}")
        print(f"      old: {old[:3]}  new: {new[:5]}  expected: {sorted(expected)}")

    old1 = sum(score(old, exp, 1) for _, exp, old, _ in rows) / len(rows)
    old3 = sum(score(old, exp, 3) for _, exp, old, _ in rows) / len(rows)
    new1 = sum(score(new, exp, 1) for _, exp, _, new in rows) / len(rows)
    new3 = sum(score(new, exp, 3) for _, exp, _, new in rows) / len(rows)
    print(f"\nmeeting hit@1: keyword {old1:.0%} → hybrid {new1:.0%}")
    print(f"meeting hit@3: keyword {old3:.0%} → hybrid {new3:.0%}")
    if args.assert_ and new3 < 0.80:
        print("below the 80% target")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
