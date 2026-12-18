# Huddle — Spec

Huddle is a self-hosted meeting transcriber and knowledge workspace. Drop a meeting recording into the Huddle folder in pCloud (or upload it from any page), and Huddle transcribes it, labels speakers with local voice recognition, writes an analyst-grade brief, extracts decisions and action items, and indexes it for semantic Q&A. Audio, transcription, speaker diarization, voice fingerprints, storage, and search embeddings stay on this computer; transcript text and retrieved excerpts are sent to the configured OpenCode Go model for summarization, polish, follow-up drafts, and Ask Huddle. Times are India time (`Asia/Kolkata`).

The app watches `~/pCloudDrive/Huddle/Inbox`. When a new audio or video file lands there and has finished syncing, Huddle processes it and writes results back into `~/pCloudDrive/Huddle/Meetings/<meeting name>/`. A browser app at `http://localhost:8010` shows every meeting, the transcript with speaker labels, the summary, the action items, and a search across all meetings.

## The pCloud folders

pCloud syncs files into `~/pCloudDrive`. Huddle keeps everything for itself under one folder named after the app.

| Folder | What happens there |
| --- | --- |
| `~/pCloudDrive/Huddle/Inbox` | The only folder to watch. Drop recordings here. |
| `~/pCloudDrive/Huddle/Meetings/<name>/` | Huddle writes `summary.md`, `actions.md`, and `transcript.md` here. |
| `~/pCloudDrive/Huddle/Errors/` | A file whose processing failed is moved here with a `<name>.error.txt` beside it. |
| `~/pCloudDrive/Huddle/Archive/` | The original recording after a successful run. |

Huddle creates these folders at startup when missing. Files still being written by the pCloud sync are never picked up: a file is only processed once its size has been unchanged for two checks five seconds apart, and files ending in `.part`, `.partial`, `.tmp`, `~`, or starting with `.` are ignored until renamed by sync.

## Pipeline

Every meeting goes through the same five steps. Each step writes its progress into the job row so the web page can show where a file is.

1. **Ingest.** New file in Inbox, size stable. `ffmpeg` converts it to 16 kHz mono WAV in a work folder under `media/work/`. ffprobe reports duration.
2. **Transcribe.** faster-whisper (model configurable, default `small`, language auto-detected) produces segments with start and end times.
3. **Label speakers.** When `HF_TOKEN` is set, WhisperX/pyannote attaches a speaker label to each segment and turns "Speaker 0" into "Speaker 1", "Speaker 2". Without the token the transcript is one flowing voice with timestamps. A settings page control re-runs labeling on an old meeting once a token is added.
4. **Summarize.** The transcript is split into chunks that fit the model context. Each chunk is read by the configured OpenCode model (`deepseek-v4.1-flash` by default) as an analyst would: headline, summary, observations that add interpretation, specific factual notes (names, numbers, dates, outcomes), decisions, action items, per-speaker tone/demeanour notes, open questions, and short verbatim quotes. A second call merges those notes into a compact structured record (deliberately *without* the long narrative, so the model cannot truncate its own JSON). A third, plain-text call then writes the **500–700 word brief in 4–5 paragraphs** (context; the discussion in detail; decisions and their reasoning; implications and next steps) plus 4–6 **key insights**, 15–30 **detailed notes**, speaker **style & tone**, decisions, action items with owners and due dates, open questions, notable quotes, and topic tags. The merge validates its answer, retries with a smaller payload, and composes from the chunk notes as a last resort. Ask Huddle answers from hybrid-retrieved excerpts on the fast variant (typically ~5 s with citations); summaries run on the model's default variant.
5. **Deliver.** The meeting, its action items, and the transcript are saved in SQLite (with an FTS5 index for search). The three markdown files are written into the pCloud meeting folder. The original recording moves to Archive.

## Voice recognition

When you name a speaker ("Speaker 3" → "Shubhani"), Huddle saves that speaker's **voice fingerprint** (an embedding vector from the same pyannote model the diarizer already uses). In every later meeting, each diarized cluster's fingerprint is compared against the saved voices. A confident match (cosine ≥ 0.78 and clearly ahead of the runner-up) is labeled automatically, and the meeting's "What happened" panel says which speakers were recognised. Uncertain matches stay as "Speaker N" so you can name them — and naming adds another sample to that person's profile, making future matches better. Settings shows every profile with its sample count and a Forget button.

Voice profiles live in the local database only. Nothing is sent anywhere.

Owners on action items are matched against a people list, so "hr" and "HR" are one person everywhere. Topic trackers and custom vocabulary are set on the Settings page. A meeting template (general, interview, 1:1, client call, standup) shapes the summary prompt. A nightly job snapshots the database into `Huddle/Backups`, and a Monday-morning job writes the weekly digest.

## What a meeting page shows

| Part | What it is |
| --- | --- |
| Header & actions | Editable title, date, duration, template, Copy brief, Regenerate menu (Rewrite brief, Regenerate summary, Transcribe again), and `⋯` menu (Draft follow-up email, Delete) |
| Brief tab | Headline callout, 4–6 key insights, decisions, and collapsible 500–700 word narrative brief |
| Actions tab | Interactive checkbox list (task, owner, due date, dismiss) plus open questions and follow-up draft link |
| Details tab | 15–30 detailed notes, speaker style & tone profiles, notable quotes, topic tags, series links, soundbite clips, date/template controls, and processing history ("What happened") |
| Audio & Transcript pane | Speaker-colored waveform player with seek/skip/speed, "Who is Speaker N?" voice-naming banner with evidence quote, in-page search, reversible AI Polish toggle, click-to-jump timestamped lines, and `✂` soundbite clipping |

## Screens

| Page | Address | What it is for |
| --- | --- | --- |
| Today | `/` | Up to three prioritized attention items (overdue task, unnamed voice, someone who owes you), the latest meeting featured with its speaker ribbon and decisions, and older meetings grouped by week. |
| Meeting | `/meeting/<id>` | Two panes: Brief / Actions / Details tabs on the left; speaker-colored waveform player, voice-naming banner, and clickable transcript on the right. |
| Tasks | `/tasks` | Open action items across all meetings split into **Mine / Waiting on others / Done / Overdue**, grouped by due date and meeting, with inline due dates, dismissal, and weekly digest trigger. |
| People & Series | `/people`, `/person/<name>`, `/series`, `/series/<id>` | Per-person commitments (what they owe you / what you owe them), recent meetings, prep view, and linked meeting series with combined decisions. |
| Ask | `/ask` | Hybrid semantic + BM25 Q&A across all meetings with scopes (All, Interviews, Last 30 days, With person), inline numbered citations, and playable source moments. |
| Search | `/search?q=&kind=` | Full-text search across everything, transcripts, decisions, questions, or action items. |
| Settings | `/settings` | Account & password management, watch folder paths, active model & index health, voice profiles, meeting templates, topic trackers, custom vocabulary, polish & queue toggles, recent activity, and failed-job retries. |

## Storage

SQLite at `data.sqlite`, mode 600, WAL. One database, one process.

- `meetings` — id, title, created, source filename, folder name, duration seconds, language, speaker count, summary, decisions, open questions, topics, status (`queued`, `working`, `done`, `error`), status detail, error text, transcript text.
- `action_items` — id, meeting id, task, owner, due date, done flag, order.
- `transcript_lines` — id, meeting id, start seconds, end seconds, speaker, text. Powers the transcript page and search.
- `events` — processing log lines per meeting, shown on the meeting page as "what happened".

Action item checkbox state and title edits live here too; pCloud markdown files are rewritten on those edits so both copies agree.

## Configuration

A `.env` file in this folder. Optional keys with defaults:

- `HUDDLE_WATCH_DIR` — default `~/pCloudDrive/Huddle/Inbox`.
- `HUDDLE_OUT_DIR` — default `~/pCloudDrive/Huddle`.
- `HUDDLE_BIND` / `HUDDLE_PORT` — defaults `127.0.0.1` / `8010`. Set `HUDDLE_BIND=0.0.0.0` for LAN/phone access.
- `HUDDLE_OWNER_EMAIL`, `HUDDLE_OWNER_NAME`, `HUDDLE_OWNER_PASSWORD` — owner account bootstrapped on first run; empty password writes a random starter password to `owner-password.txt` (`0600`). Session authentication is always enabled; starter passwords are refused from non-local IPs, and sign-up is local-only unless `HUDDLE_OPEN_SIGNUP=1`.
- `HUDDLE_WHISPER_MODEL` — default `small`. `base` for speed, `large-v3` for accuracy.
- `HUDDLE_OPENCODE_PROVIDER` / `HUDDLE_OPENCODE_MODEL` — the OpenCode Go subscription model that does all summarizing, polish, follow-ups, and Ask (`opencode-go` / `deepseek-v4.1-flash` by default). Transcript chunks leave the machine for those steps; there is no offline fallback, and the home page warns when the service is unreachable.
- `HF_TOKEN` — free HuggingFace token; enables speaker labels and local voice recognition. Missing token means plain transcript, not an error.

## Run

From this folder:

```bash
./setup.sh        # first time: creates the uv venv with Python 3.12 and installs models' libraries
source .venv/bin/activate
python3 server.py
```

`systemd --user` unit `huddle.service` can run it with `Restart=on-failure`.

The server works without the ML libraries installed: pages render, the watcher finds files, and each job fails with a clear message naming the missing library, so setup problems are visible, not silent.

## Not yet built (later work)

- Push tasks to Jira/Asana/Trello.
- Live recording from the browser microphone.
- Multi-workspace support.
- Voice profiles across a shared family/team install (profiles are per person on this machine today).
