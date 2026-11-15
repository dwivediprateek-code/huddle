# Huddle — the plan to make it awesome

Huddle v1 already does the core loop: drop a recording in pCloud, get a labeled transcript, summary, decisions, action items, and markdown copies, all on this computer. This plan takes it to the level of Fireflies.ai and the other top meeting tools — Otter, tl;dv, Fathom — without giving up the local-first, privacy-first posture. Every item keeps the same rule: the audio and transcripts never leave this machine, and the app stays one Python process with SQLite.

## What Fireflies gets right (the benchmark)

| Fireflies feature | What it really is |
| --- | --- |
| Home dashboard | Recent meetings, popular topics, open action items, "needs attention" |
| Meeting page | Two panes: notes on the left, transcript with speaker labels and timestamps on the right; the transcript is a player — click any line and the recording jumps there |
| Action items as tasks | Each task has an owner and due date, lives in a Tasks view across all meetings, and can be pushed to Jira/Asana/Trello |
| Smart Search | Search across every meeting, filter by speaker, date, questions, metrics, and topic trackers (saved keywords that get highlighted in every transcript) |
| AskFred | Chat with your meeting history: "what did we decide about pricing in the last month?" with answers grounded in transcripts |
| Speaker insights | Talk time per speaker, questions asked, sentiment — on the meeting page and across teams |
| Soundbites | Cut a 30-second highlight clip from the recording and share it |
| Templates | Different summary shapes for 1:1s, interviews, sales calls, standups |
| Custom vocabulary | Names and jargon fed to the model so transcription gets them right |

## The roadmap

### Phase 1 — Make the meeting page a product (1–2 days)

**HUD-001 Playback with click-to-transcript.** The archived recording plays in the meeting page. Click a transcript line and playback jumps to that moment. This single feature changes the app from "a text file" to "the meeting again, in minutes". Play, pause, 15-second skip, speed control. Kept local: the recording is served from the Archive folder to localhost only.

**HUD-002 Two-pane meeting page.** Fireflies-style layout: left pane with title, summary, decisions, action items, and what-happened; right pane the transcript with timestamps and speaker chips, sticky while scrolling. On a phone the panes stack.

**HUD-003 Speaker renaming.** "Speaker 1" → "Priya" in one click on the meeting page. The mapping is saved per speaker voice-print id and applied to every transcript line, all markdown files, and future meetings from the same folder.

**HUD-004 In-transcript search.** A search box on the meeting page highlights matches and counts them, with next/previous jump. Enter in the global search box lands on the meeting with the term already highlighted.

### Phase 2 — Action items become a real task list (2–3 days)

**HUD-005 Tasks view.** A dedicated page listing every open action item across all meetings, grouped by owner, with meeting links, due dates, and a done toggle that syncs back to the pCloud markdown. Overdue items float to the top.

**HUD-006 Owners resolved once.** The same "HR" in two meetings becomes one owner everywhere. Owners are picked from a people list built as meetings come in.

**HUD-007 Weekly digest.** Every Monday morning Huddle writes `digest-<date>.md` into the pCloud folder: open action items grouped by owner, decisions from last week, and meetings held. Optional: email it, using the same local mail posture as nothing else on this box — disabled until asked for.

**HUD-008 Better action extraction.** The LLM prompt gains the meeting context (title, meeting type) and returns owners resolved against known people, and Huddle shows a "review actions" strip on new meetings so a wrong owner is a two-second fix, not a fact of the record.

### Phase 3 — Intelligence across meetings (3–5 days)

**HUD-009 Ask Huddle.** A chat box on the home page that answers questions from all transcripts: "What did we decide about the demo deadline?" The answer quotes the meeting, its date, and links to the moment in that transcript. Built with SQLite full-text search plus the Ollama model — no vector store until search proves insufficient.

**HUD-010 Topic trackers.** A settings page list of saved keywords (like Fireflies topic trackers). Every new meeting gets them highlighted in the transcript and counted on the home page as "popular topics this week".

**HUD-011 Smart search filters.** The search page gains filter chips: everything, decisions, questions, action items, by speaker, by date range. The LLM already separates these types; the transcript table gains a `kind` column.

**HUD-012 Speaker analytics.** On the meeting page: talk-time share per speaker as a bar, questions asked, longest monologue. On the home page: trend across the last month. Computed from transcript lines, no new models.

**HUD-013 Custom vocabulary.** A settings page list of names, company words, and acronyms passed to Whisper's `initial_prompt` and the LLM prompt so "Huddle" and "Prateek" stop becoming "hurdle" and "pratic".

### Phase 4 — Capture and outputs (2–3 days)

**HUD-014 Soundbites.** Select any transcript span, click "Make a clip", Huddle cuts it with ffmpeg into `pCloudDrive/Huddle/Clips/<meeting>/<start>-<end>.mp3` — shareable highlights without sharing the whole recording.

**HUD-015 Meeting templates.** A per-folder or per-filename-prefix template choice — interview, 1:1, client call, standup — that shapes the summary prompt and the markdown layout. Default stays the general one.

**HUD-016 Calendar-aware titles.** If the recording filename carries a date and time (`Standard recording 31` becomes "Interview — 15 Nov, 2 pm" once the user confirms a title), meetings sort by real meeting time, not file time.

**HUD-017 Multi-file and big-file hygiene.** Process the inbox queue in filename order with progress on the home page, cap concurrent Whisper memory, and resume cleanly after a restart (the transcript-stage checkpoint already saved makes a restart cheap).

### Under the hood (continuous)

- **HUD-018 Search upgrade.** SQLite FTS5 index over titles, summaries, and transcripts for instant, snippeted search; rebuilt on every meeting save.
- **HUD-019 Health page.** One place that shows the watch folder, disk space for models, Ollama state, HF token state, and the last 20 job events — the "why is nothing happening" page.
- **HUD-020 Backup.** `data.sqlite` snapshot into the pCloud Backups folder nightly, reusing the offsite-backup pattern from Personal Poster.

## What stays out

A notetaker bot that joins calls (Huddle is file-driven by design), cloud anything, team/multi-user support, and meeting video storage beyond the recording itself. These are Fireflies' business, not Huddle's.

## Order of attack

1. HUD-001, 002, 003 — the meeting page becomes the product.
2. HUD-005, 006 — action items become accountable.
3. HUD-009 — Ask Huddle, the wow feature.
4. HUD-004, 013, 019 — quality-of-life.
5. Everything else in phase order.
