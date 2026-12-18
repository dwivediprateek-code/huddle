<div align="center">

# Huddle

**Self-hosted meeting transcription, speaker intelligence, and semantic Q&A — built for your own machine.**

Drop a recording into pCloud (or drag it onto any page) and get a speaker-labeled transcript, analyst-grade brief, decisions, action items, voice recognition, and cited cross-meeting search.

[![Python 3.12](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![SQLite FTS5](https://img.shields.io/badge/Storage-SQLite%20%2B%20FTS5-003B57?logo=sqlite&logoColor=white)](https://www.sqlite.org/)
[![Whisper](https://img.shields.io/badge/ASR-faster--whisper-1B4332)](https://github.com/SYSTRAN/faster-whisper)
[![pyannote](https://img.shields.io/badge/Diarization-pyannote%203.1-2D6A4F)](https://huggingface.co/pyannote/speaker-diarization-3.1)
[![License: MIT](https://img.shields.io/badge/License-MIT-40916C.svg)](LICENSE)

[Features](#features) · [Product Tour](#product-tour) · [Architecture](#architecture--pipeline) · [Quick Start](#quick-start) · [Configuration](#configuration) · [Security](#network-access--security)

<br />

<img src="docs/screenshots/today.png" alt="Huddle Today dashboard showing prioritized attention items, featured meeting with speaker ribbon and decisions, and weekly meeting list" width="100%" />

</div>

---

## Features

- **Today dashboard** — surfaces up to three high-priority items that need you (overdue tasks, an unnamed voice with an evidence quote, or someone who owes you follow-up), highlights the latest meeting with its **speaker ribbon** and decisions, and groups older meetings by week.
- **Analyst-grade meeting briefs** — every meeting produces a headline, 4–6 key insights, a 500–700 word narrative brief, 15–30 detailed factual notes, decisions, action items with owners and due dates, open questions, notable quotes, topic tags, and per-speaker style & tone notes.
- **Speaker-colored waveform & clickable transcript** — two-pane meeting workspace with **Brief / Actions / Details** tabs beside a sticky transcript pane, speaker-colored audio waveform, click-to-jump timestamps, in-page search, soundbite clip cutting (`✂`), and reversible AI transcript polish.
- **Voice recognition & "Name a voice"** — name a speaker once and Huddle stores a local pyannote voice fingerprint to label them automatically in future meetings. When a new speaker is addressed by name in the transcript, a yellow banner asks *"Who is Speaker 3?"* with **Hear them**, **Confirm**, and **Someone else** controls.
- **Ask Huddle (hybrid semantic search)** — combines local vector embeddings (`BAAI/bge-small-en-v1.5`) with SQLite FTS5 BM25 via reciprocal rank fusion, soft date/person/type filters, inline numbered citations, and playable source moments.
- **Cross-meeting Tasks & weekly digest** — split into **Mine / Waiting on others / Done / Overdue**, grouped by due date and meeting, with inline due-date editing, one-click dismissal (*"Not a task"*), and automated Markdown weekly digests.
- **People, Series & follow-up drafts** — dedicated person pages showing what each colleague owes you and what you owe them, meeting **Series** for recurring 1:1s or interview loops, and one-click copyable follow-up email drafts.
- **Upload anywhere & pCloud sync** — drop files into `Huddle/Inbox` via pCloud or drag-and-drop onto any page (`+ Add recording`). Every meeting also exports clean `summary.md`, `actions.md`, and `transcript.md` files to pCloud.
- **Fast, zero-bloat web UI** — self-hosted fonts (`Hanken Grotesk` + `Source Serif 4`), light/dark mode, command palette (`⌘K` / `Ctrl+K`), responsive mobile navigation, and zero external CDN requests.

---

## Product Tour

### Meeting Workspace — Brief, Speaker-Colored Waveform & Voice Naming
Two-pane layout pairing structured decisions and collapsible full briefs with a synchronized, speaker-colored audio player and evidence-backed speaker suggestions.

<img src="docs/screenshots/meeting.png" alt="Huddle Meeting page with Brief tab, speaker-colored waveform player, Who is Speaker 3 banner, and timestamped transcript" width="100%" />

### Ask Huddle — Hybrid Semantic Search with Playable Citations
Ask questions across your entire meeting library. Answers cite exact timestamps inline and link directly to playable audio moments.

<img src="docs/screenshots/ask.png" alt="Ask Huddle showing a cited answer with inline numbered citations and playable transcript moments" width="100%" />

### Tasks & People
Track commitments across every meeting and prepare for 1:1s with a live view of open items per person.

<table>
  <tr>
    <td width="50%">
      <img src="docs/screenshots/tasks.png" alt="Huddle Tasks view grouped by Overdue and This week" width="100%" />
      <p align="center"><sub><b>Tasks</b> — Mine, Waiting on others, Done, and Overdue grouped by meeting</sub></p>
    </td>
    <td width="50%">
      <img src="docs/screenshots/people.png" alt="Huddle People directory showing open commitments per colleague" width="100%" />
      <p align="center"><sub><b>People</b> — Recent collaborators, open commitments, and Series links</sub></p>
    </td>
  </tr>
</table>

---

## Architecture & Pipeline

Recordings are processed **one at a time** in filename order (with a pause switch in Settings). A file is only claimed after its size stabilizes across two checks so partially synced pCloud uploads are never read early.

```mermaid
flowchart LR
    A["Recording<br/>(pCloud Inbox / Web Upload)"] --> B["1. Ingest<br/>ffmpeg 16 kHz mono WAV"]
    B --> C["2. Transcribe<br/>faster-whisper (CPU)"]
    C --> D["3. Diarize & Voices<br/>pyannote 3.1 + local fingerprints"]
    D --> E["4. Summarize & Polish<br/>OpenCode Go LLM"]
    E --> F["5. Store & Deliver<br/>SQLite FTS5 + bge-small vectors<br/>+ pCloud Markdown"]
```

### Privacy & Data Flow

| Stage | Where it runs | Details |
| :--- | :--- | :--- |
| **Audio ingestion & WAV conversion** | Local CPU | `ffmpeg` / `ffprobe`; raw audio never leaves your machine |
| **Speech-to-text transcription** | Local CPU | `faster-whisper` (`models/whisper/`) |
| **Speaker diarization & voice fingerprints** | Local CPU | `pyannote.audio` (`models/` & HuggingFace cache); voice embeddings stay in `data.sqlite` |
| **Search indexing & semantic retrieval** | Local CPU | `BAAI/bge-small-en-v1.5` ONNX (`models/fastembed/`) + SQLite FTS5 |
| **Summarization, polish, follow-ups & Ask** | OpenCode Go | Transcript chunks and retrieved excerpts are sent to your configured OpenCode Go model |

> [!NOTE]
> **No offline LLM fallback.** Summarization, transcript polish, speaker suggestions, follow-up drafts, and Ask require the local OpenCode service to be reachable. If OpenCode is down, the Today page displays a warning banner and Settings marks the model unreachable rather than failing silently.

---

## Quick Start

### Requirements

- **Linux** with **Python 3.12**, [`uv`](https://docs.astral.sh/uv/), `ffmpeg`, and `ffprobe`
- **[OpenCode](https://opencode.ai)** signed in to an OpenCode Go subscription
- **~140 MB** disk space for the local `bge-small-en-v1.5` embedding model (downloaded once on first use)
- **Optional:** a free [HuggingFace](https://huggingface.co) token (`HF_TOKEN`) for speaker labels and voice recognition
- **Optional:** pCloud desktop sync for automatic folder watching

### 1. Install dependencies

```bash
git clone <your-repo-url> huddle
cd huddle
./setup.sh
```

`setup.sh` creates a Python 3.12 virtual environment with CPU-only PyTorch (`torch==2.8.0+cpu`, avoiding multi-GB CUDA downloads), `faster-whisper`, `pyannote.audio`, and `fastembed`.

### 2. Configure `.env`

```bash
cp .env.example .env
```

Set at minimum your owner account details (or leave `HUDDLE_OWNER_PASSWORD` blank to auto-generate a random password written to `owner-password.txt` with mode `0600`):

```dotenv
HUDDLE_OWNER_EMAIL=you@example.com
HUDDLE_OWNER_NAME=Your Name
HUDDLE_OWNER_PASSWORD=
HF_TOKEN=hf_...   # optional, enables speaker labels & voice recognition
```

If using `HF_TOKEN`, accept these two free model agreements once on HuggingFace with the same account:
- https://huggingface.co/pyannote/speaker-diarization-3.1
- https://huggingface.co/pyannote/segmentation-3.0

### 3. Run Huddle

```bash
source .venv/bin/activate
python3 server.py
```

Open **http://localhost:8010** and sign in. If you used the generated starter password, Huddle guides you to **Settings → Your account** to set a permanent password.

### 4. Run as a background service (systemd)

Huddle includes user-level `systemd` units for always-on operation and twice-daily self-healing checks:

```bash
mkdir -p ~/.config/systemd/user
cp huddle.service huddle-bugcheck.service huddle-bugcheck.timer ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now huddle.service huddle-bugcheck.timer
```

Check status and logs anytime:

```bash
systemctl --user status huddle
journalctl --user -u huddle -f
```

> [!TIP]
> If your watch directory lives on pCloud Drive, `wait-for-pcloud.sh` can be used as an `ExecStartPre` drop-in so Huddle waits for the pCloud mount after reboot.

---

## pCloud Folder Layout

Huddle automatically creates these folders under `HUDDLE_OUT_DIR` (default `~/pCloudDrive/Huddle`):

| Folder / File | Purpose |
| :--- | :--- |
| `Inbox/` | Drop recordings here (`mp3`, `m4a`, `wav`, `mp4`, `mov`, `mkv`, `webm`, `ogg`, `opus`, `flac`) |
| `Meetings/<id>-<slug>/` | Synced `summary.md`, `actions.md`, and `transcript.md` (updated when you edit titles, tasks, or speakers) |
| `Clips/` | Audio soundbites cut from transcripts |
| `Archive/` | Original recordings moved here after successful processing |
| `Errors/` | Failed files moved here alongside a `<filename>.error.txt` log |
| `Backups/` | Nightly SQLite database snapshots |
| `digest-<YYYY-MM-DD>.md` | Weekly action-item digest |

> Uploads from non-owner accounts stay isolated under `media/users/<id>/` and never enter the owner's pCloud folder.

---

## Ask Huddle & Hybrid Retrieval

Ask uses a **two-stage hybrid retrieval pipeline** rather than plain keyword matching:

1. **Chunking:** Transcripts are split into overlapping ~900-character chunks on line boundaries, preserving speaker names and timestamps.
2. **Local embeddings:** Each chunk and a per-meeting summary card (title, headline, brief, decisions, open questions, tasks) are embedded locally with `BAAI/bge-small-en-v1.5` (384-dim ONNX on CPU) and stored in `data.sqlite`.
3. **Reciprocal rank fusion:** Queries match against both SQLite FTS5 BM25 and cosine similarity, with soft filters for natural phrases like *"last interview"*, *"this week"*, or a person's name.
4. **Cited synthesis:** The top transcript chunks and meeting records go to OpenCode Go's local HTTP endpoint (`/api/experimental/generate/text`) on the fast variant (typically 4–6 seconds), returning inline citations and clickable audio timestamps.

```bash
python3 reindex.py            # index new or updated meetings
python3 reindex.py --force    # re-embed everything after changing HUDDLE_EMBED_MODEL
python3 reindex.py --status   # inspect chunk count, model, and last update
python3 test_ask_eval.py      # evaluate hit@1 / hit@3 retrieval quality
```

New meetings index automatically when saved; renaming a speaker or editing a transcript re-indexes that meeting in the background.

---

## Configuration

All settings live in `.env` (see [`.env.example`](.env.example)). Every key is optional:

| Variable | Default | Description |
| :--- | :--- | :--- |
| `HUDDLE_WATCH_DIR` | `~/pCloudDrive/Huddle/Inbox` | Folder watched for incoming recordings |
| `HUDDLE_OUT_DIR` | `~/pCloudDrive/Huddle` | Root folder for `Meetings/`, `Clips/`, `Archive/`, `Errors/`, `Backups/` |
| `HUDDLE_BIND` | `127.0.0.1` | Bind address (`0.0.0.0` to allow LAN / phone access) |
| `HUDDLE_PORT` | `8010` | HTTP server port |
| `HUDDLE_OWNER_EMAIL` | — | Owner account email created on first run |
| `HUDDLE_OWNER_NAME` | `Owner` | Owner display name (used for "you" perspective and "Mine" tasks) |
| `HUDDLE_OWNER_PASSWORD` | *random* | Initial password; if empty, written to `owner-password.txt` (mode `0600`) |
| `HUDDLE_OPEN_SIGNUP` | `0` | Set `1` to allow account registration from non-local machines |
| `HUDDLE_WHISPER_MODEL` | `small` | `faster-whisper` model (`base`, `small`, `medium`, `large-v3`) |
| `HUDDLE_WHISPER_THREADS` | `8` | CPU threads for Whisper transcription |
| `HF_TOKEN` | — | HuggingFace token enabling pyannote speaker labels & voice recognition |
| `HUDDLE_DIARIZE_DEVICE` | `cpu` | Keep `cpu` (ROCm on integrated GPUs is unsupported and can hang) |
| `HUDDLE_TORCH_THREADS` | `8` | CPU threads for PyTorch / pyannote diarization |
| `HUDDLE_OPENCODE_PROVIDER` | `opencode-go` | Provider ID in OpenCode |
| `HUDDLE_OPENCODE_MODEL` | `deepseek-v4.1-flash` | Model for summaries, polish, follow-ups, and Ask |
| `HUDDLE_ASK_THINK` | `0` | Set `1` to enable reasoning variant for Ask (slower) |
| `HUDDLE_OPENCODE_FAST_VARIANT` | `low` | Model variant when reasoning is off |
| `HUDDLE_OPENCODE_REASONING_VARIANT` | `high` | Model variant when reasoning is enabled |
| `HUDDLE_CHUNK_CHARS` | `9000` | Character budget per transcript chunk sent to the summarizer |
| `HUDDLE_POLISH_BATCHES` | `6` | Maximum transcript polish batches per meeting |
| `HUDDLE_EMBED_MODEL` | `BAAI/bge-small-en-v1.5` | Local FastEmbed model for semantic search |

To inspect available OpenCode Go models on your subscription:

```bash
opencode api get /api/model | python3 -c "import json,sys; \
  [print(m['modelID']) for m in json.load(sys.stdin)['data'] if m['providerID']=='opencode-go']"
```

---

## Network Access & Security

Huddle binds to `127.0.0.1` by default. To access it from your phone or another device on your LAN / Tailscale network:

1. Sign in locally first and set a strong password in **Settings → Your account**.
2. Set `HUDDLE_BIND=0.0.0.0` in `.env` and restart Huddle.
3. Allow the port through your firewall if needed:
   ```bash
   sudo ufw allow 8010/tcp
   ```
4. Open `http://<your-computer-ip>:8010` from your phone.

**Built-in security controls:**
- **Session authentication** required for all app routes and media endpoints; HTTP-only `SameSite=Lax` cookies.
- **Starter password protection:** weak/starter passwords are refused from non-local IPs.
- **Local-only registration** by default (`HUDDLE_OPEN_SIGNUP=0`).
- **Brute-force throttling** on repeated failed logins.
- **Same-origin POST verification**, 1 MB form body cap, strict path-traversal checks on clips/media, and per-user data isolation.

---

## Development & Operations

| Command | Purpose |
| :--- | :--- |
| `python3 test_unit.py` | Fast unit suite (93 checks: storage, auth, summaries, chunking, citations, digest) |
| `python3 test_ui.py` | End-to-end HTTP & UI checks against a running server (55+ checks) |
| `python3 test_e2e.py` | Full pipeline quality, media, accessibility, security, and Ask verification (171 checks) |
| `python3 test_ask_eval.py` | Retrieval accuracy benchmark (`hit@1` / `hit@3`) |
| `python3 reindex.py` | Build or refresh the semantic vector index |
| `python3 bugcheck.py` | Automated health checks and self-healing repairs (run twice daily by `huddle-bugcheck.timer`) |
| `python3 routine.py` | Overnight babysitter: retries failures, recovers stuck jobs, refreshes thin summaries |
| `python3 rebuild_all.py` | Batch driver to polish and re-summarize all meetings with the queue paused |

### Project Documentation

- [SPEC.md](SPEC.md) — Functional specification, pipeline behavior, and database schema
- [CHANGELOG.md](CHANGELOG.md) — Release history and architectural changes
- [UI-001-DESIGN-SYSTEM.md](UI-001-DESIGN-SYSTEM.md) — Visual design system, palette, and typography tokens
- [PLAN.md](PLAN.md) — Product roadmap and design notes

---

## License

MIT — see [LICENSE](LICENSE).
