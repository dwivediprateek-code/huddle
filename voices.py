"""Voice profiles: recognise a person by their voice across meetings.

Uses the same pyannote embedding model the diarization stack already downloads
(pyannote/wespeaker-voxceleb-resnet34-LM), stored as small vectors per person.
"""
import logging
import math

import database as store

log = logging.getLogger("huddle")

MATCH_THRESHOLD = 0.78   # cosine similarity to auto-name a speaker
MATCH_MARGIN = 0.04      # best profile must beat the runner-up by this much


def cosine(a, b):
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


def match(embedding):
    """Best matching profile: (name, score) or (None, 0)."""
    scored = []
    for p in store.voice_profiles():
        score = cosine(embedding, p["embedding"])
        scored.append((score, p["name"]))
    scored.sort(reverse=True)
    if not scored:
        return None, 0.0
    best_score, best_name = scored[0]
    second = scored[1][0] if len(scored) > 1 else 0.0
    if best_score >= MATCH_THRESHOLD and (best_score - second) >= MATCH_MARGIN:
        return best_name, best_score
    return None, best_score


def save_profile(name, embedding):
    """Add a sample to a person's voice profile (running average)."""
    name = (name or "").strip()
    if not name or not embedding:
        return
    old = store.voice_profile(name)
    if old:
        n = old["samples"]
        merged = [(a * n + b) / (n + 1) for a, b in zip(old["embedding"], embedding)]
        store.upsert_voice_profile(name, merged, n + 1)
    else:
        store.upsert_voice_profile(name, embedding, 1)
    log.info("voice profile updated: %s", name)


def apply_to_segments(segments, embeddings):
    """Rename labelled clusters to known people. Returns (label -> name) map."""
    mapping = {}
    for label, emb in embeddings.items():
        name, score = match(emb)
        if name:
            mapping[label] = name
            log.info("auto-labeled %s -> %s (%.2f)", label, name, score)
    for seg in segments:
        if seg.get("speaker") in mapping:
            seg["speaker"] = mapping[seg["speaker"]]
    return mapping
