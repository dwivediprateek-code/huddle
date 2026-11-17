# Changelog

## 1.1 — testing, repair, redesign

### Fixed

- **Meeting page layout** — the two-pane grid was broken (cards were direct grid children); the transcript is now a proper sticky pane beside the notes.
- **Transcript integrity** — 5,362 lines rebuilt from the saved text after an over-aggressive cleanup; durations restored so talk time works. Unlabelled segments now inherit the nearest speaker instead of showing "Speaker ?".
- **Action checkboxes** — the toggle route mis-parsed the id; toggling works and syncs the Markdown.
- **Voice profiles** — a missing import meant renames never saved profiles. Fixed and backfilled (Prateek now has 7 samples).
- **Owner names** — "Pr.ateek" and other near-misses merge into the right person (punctuation-insensitive + similarity matching).
- **Settings persistence** — topic/vocabulary/style/speaker/queue saves now actually persist; the template dropdown no longer renders blank.
- **Ask** — was taking 6+ minutes and returning empty (reasoning tokens exhausting the cap). Reasoning is now off for Ask only, context is smaller: **~11 seconds** with citations. Summaries keep reasoning.
- **Media** — clip endpoint imported `unquote`; path traversal is rejected; `/meeting/<bad id>` returns 404 instead of 500.
- **Data hygiene** — dict-shaped insights/notes normalised; empty summaries and notes regenerated.

### Fixed (follow-up)

- **Key insights formatting** — the list was showing the browser's default bullets on top of the custom icon, and a model response shaped as a string was rendered one character per line. The list now shares the decisions/questions layout, and string payloads are wrapped into a single item (existing damaged records repaired).

### Redesigned

- New shell: icon rail with counts, page context, Ask shortcut, "local only" footer; pill nav on mobile.
- Home: greeting + one-line digest, stat tiles, **date-grouped** meetings, equal-height cards with status dot, duration, avatar stack and open-task count.
- Meeting: headline callout, summary with colour-coded names, numbered insights, collapsible 30-point detailed notes, speaker legend above the transcript, normalised waveform with working seek/skip/speed.
- Tasks: owner cards, muted source-meeting chips, fuzzy owner merging.
- Ask: suggested questions, sticky composer, citation chips.
- Settings: labelled fields, readable template names, voice profiles, queue switch, collapsible activity.
- Waveform peaks normalised (they were a hairline); mobile shows every fourth bar; header no longer overflows.

### Added

- **Rewrite brief** — regenerates the 500–700 word summary from the stored notes in ~2 minutes, without re-transcribing or re-diarizing.
- `test_unit.py` — 22 fast checks for owner matching, payload normalisation, merge fallbacks, and waveform peaks.

### Model providers

- Summaries can now run on **OpenCode Go** subscription models through the local OpenCode server (`HUDDLE_LLM_PROVIDER=opencode`), with configurable provider/model and automatic Ollama fallback. Local Ollama remains the default because it keeps transcripts on the machine.

### Tested

- `python3 test_ui.py` — 54 checks (pages, player, transcript, clips, renames, settings).
- `python3 test_e2e.py` — 171 checks (pipeline output quality for every meeting, media, mutations, accessibility, security, Ask).
- Visual checks at 1440×900 and 390×844 in light and dark mode.
