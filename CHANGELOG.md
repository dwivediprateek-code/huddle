# Changelog

## 2026-12-12 — Security and reliability pass

- **Owner account no longer uses a hard-coded password.** A fresh install takes `HUDDLE_OWNER_PASSWORD` or writes a random one to `owner-password.txt`. The starter password is refused from other machines; local sign-in sends you to Settings to change it. Sign-up is local-only unless `HUDDLE_OPEN_SIGNUP=1`, and repeated wrong passwords are throttled.
- **The app binds to `127.0.0.1` by default.** This install sets `HUDDLE_BIND=0.0.0.0` explicitly so the phone can still reach it; a new password is required before network sign-in.
- **XSS fixed:** `/person/<img onerror=…>` and the shared empty-state titles are escaped; bad names return 404.
- **Recording seeking:** proper 416 for unsatisfiable ranges, suffix ranges, and correct MIME types.
- **Restarts recover meetings** instead of failing them permanently, and a retry reuses its queued row instead of creating a duplicate.
- **Bad URLs return 404**, form bodies are capped at 1 MB, POSTs are same-origin checked, and GET no longer signs anyone out.
- **Speaker evidence** uses a word boundary ("Joel" is not evidence for "Joe"), and only an exact name or a single initial counts as "you" (not "Prateek Rao").
- **Today's Mark done is idempotent** (double-click cannot undo it) and Snooze keeps its confirmation visible.
- Ask learns a name when a speaker suggestion is applied; topic copy in Settings no longer refers to the old home widget.

## 2026-12-11 — Identity pass: speaker ribbon, highlighter, reading type

- **Fixes:** meeting tabs are styled text tabs; Today's broken waveform is replaced; the top bar is gone (search and theme live in the rail, sign out in Settings); no uppercase labels anywhere; empty panels are hidden.
- **Speaker ribbon:** who spoke when, coloured per person. It appears on Today (latest meeting and every row), on person pages, and in the meeting player, whose bars are now coloured by speaker.
- **Look:** cool sage background, a yellow highlighter for things that need you (red only for errors), new speaker colours. Hanken Grotesk for the interface and Source Serif 4 for briefs, served from `static/fonts` so nothing loads from the internet.
- **Today:** one attention list instead of three bordered cards. The name-a-voice prompt quotes the line where someone says the name, instead of showing the model's reasoning.
- **Meeting:** the Brief tab is the headline, key points and decisions, with the full brief one click away. Detailed notes moved to Details. The date reads as a date.
- **Tasks:** grouped by meeting inside each due bucket; no repeated meeting link on every row.
- **People:** a list sorted by last met; "voice known" chips removed.
- **Ask:** near-duplicate recent questions are merged; the source line says how many meetings and moments the answer used.
- **Second person:** new summaries, rewritten briefs and Ask answers address the account owner as "you". Action-item owners keep exact names, so "Mine" still works.

## 1.2 — Today, tabs and people

### Added

- **Today** replaces the Home dashboard: up to three “needs you” cards (overdue, name a voice, waiting on someone), the latest meeting featured with its decisions, and a compact list grouped by week. Stat tiles and the big upload card are gone.
- **Meeting tabs** — Brief, Actions and Details. The header has Copy brief, one Regenerate menu and a ⋯ menu; admin (date, template, series, speaker profiles, processing history) lives in Details.
- **Voice banner** in the transcript: “Who is Speaker 3?” with Hear 5s, Yes and Someone else. Naming a voice now clears its stale suggestion.
- **Tasks** split into Mine / Waiting on others / Done / Overdue, grouped by due date, with inline due-date editing and “Not a task” to dismiss noise.
- **Ask** now numbers citations inline and lists sources with playable moments. Recent questions and scopes (all, interviews, last 30 days, with a person) sit alongside the answer.
- **People** pages: what each person owes you, what you owe them, their last conversation, open questions, topics and a copyable prep card.
- **Series**: link related meetings from Details and see a series page with its decisions and open questions.
- **Follow-up email**: a cached, copy-only draft generated from the meeting’s decisions and action items.
- **Upload** moved to “+ Add recording” in the dark rail, with drop-a-file-anywhere on every page.
- Coral accent for items that need attention; the rail is now deep green and the mobile nav is a bottom tab bar.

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

### Added — semantic Ask

- **Ask searches meaning, not just words.** Transcripts are split into overlapping chunks and embedded locally with `bge-small-en-v1.5`; retrieval fuses SQLite BM25 with cosine similarity, adds soft filters for people, dates and “the last interview”, and sends meeting records plus transcript evidence to the answer model. On the 15-question evaluation, meeting hit@3 went from 87% to 100% and hit@1 from 40% to 87%.
- **Answers in seconds.** OpenCode requests now go directly to the local server's HTTP endpoint instead of spawning `opencode api` for every answer, which removed ~40 seconds of overhead. A typical cited answer takes 4–6 seconds.
- **Citations** understand multiple timestamps, timestamp ranges and titles containing commas; source chips show only the meetings the answer actually cites.
- Run `python3 reindex.py` to build or refresh the index, `--status` to inspect it. New and edited meetings re-index automatically; `python3 test_ask_eval.py` checks retrieval quality.

### Added — single model provider

- **Ollama and `gemma4:12b` are gone.** Every LLM call — summaries, merges, briefs, polish, speaker suggestions, Ask — goes to `opencode-go/deepseek-v4.1-flash` through the local OpenCode server's HTTP endpoint. The unused `model` plumbing, the Ollama fallback path, `HUDDLE_LLM`, `HUDDLE_LLM_PROVIDER` and `HUDDLE_LLM_FALLBACK` are removed. The home banner, Settings card, event log and `bugcheck` now name the real model and warn when the OpenCode service is unreachable.
- Huddle now hard-depends on the OpenCode service being up; there is no local fallback.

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
