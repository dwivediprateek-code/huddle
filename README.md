# Huddle

Drop a meeting recording into a pCloud folder and get back a labelled transcript, an analyst-grade brief, action items, and voice-aware speaker notes — all on your own computer. Huddle watches pCloud, transcribes with Whisper, finds the speakers with pyannote, and writes the record with your OpenCode Go models. A small web app on your network shows every meeting and searches across them.

Full behaviour is in [SPEC.md](SPEC.md); the product roadmap is in [PLAN.md](PLAN.md); the UI design system is in [UI-001-DESIGN-SYSTEM.md](UI-001-DESIGN-SYSTEM.md).

## What you get

- **Today** — up to three things that need you (overdue, a voice to name, someone to nudge), the latest meeting featured with its decisions, then a compact list grouped by week
- **Transcript** with speaker labels, timestamps, click-to-play, and in-page search
- **A brief** of 500–700 words in 4–5 paragraphs, with key phrases bolded
- **Key insights**, an exhaustive **Detailed notes** list (15–30 points), **decisions**, **action items** with owners, **open questions**, notable **quotes**, and **topic tags**
- **Meeting tabs** — Brief, Actions and Details keep the admin out of the way; one Regenerate menu and a ⋯ menu replace the four equal buttons
- **Name a voice** — a banner in the transcript asks “Who is Speaker 3?” with Hear 5s, Yes and Someone else
- **Tasks** split into **Mine / Waiting on others / Done**, grouped by due date, with inline due dates and “Not a task” to hide noise
- **Ask Huddle** — hybrid semantic + keyword search, numbered citations, a sources list with playable moments, recent questions and scopes
- **People** — what each person owes you, what you owe them, last conversation, open questions, and a one-screen prep card you can copy
- **Series** — link an interview loop, recurring 1:1 or project and see its decisions and meetings together
- **Follow-up email** — a short recap with decisions and owners, ready to copy; nothing is sent
- **Speaker style & tone** per person — tone, demeanour, speaking style, mood, habits — inferred from how they speak
- **Voice recognition**: name a speaker once and Huddle recognises them by voice in later meetings
- **Tasks** view across meetings, weekly **digest**, Markdown copies of everything in pCloud
- **Rewrite brief**: rebuild the long summary from saved notes in ~2 minutes (no re-transcription)
- **Waveform player**, soundbite clips, meeting templates, topic trackers, custom vocabulary

Everything runs locally. Only model downloads touch the internet.

## Requirements

- Linux with Python 3.12 (setup uses [uv](https://docs.astral.sh/uv/)); `ffmpeg` and `ffprobe`
- An [OpenCode](https://opencode.ai) install signed in to an OpenCode Go subscription (the model does all summarizing and answering)
- ~140 MB for the local search model, downloaded once on first use
- Optional: a free HuggingFace token for speaker labels and voice recognition
- Optional: pCloud desktop sync, which provides the watch folder

## Setup

```bash
./setup.sh
cp .env.example .env      # add HF_TOKEN if you have one
source .venv/bin/activate
python3 server.py
```

For speaker labels, accept these model agreements once (free) with the same HuggingFace account as the token:

- https://huggingface.co/pyannote/speaker-diarization-3.1
- https://huggingface.co/pyannote/segmentation-3.0

Then open http://localhost:8010 and sign in. The meetings already on this machine belong to Prateek Dwivedi (`dwivedi.prateek@gmail.com`, password `default`). That password is set only when the account is first created. Anyone else can register from the sign-in page and upload a recording in the app. Those files stay on this machine under `media/users/<id>/` and are not dropped into the pCloud Inbox. The Inbox remains the way to send a recording into the first account.

## pCloud layout

| Folder | Contents |
| --- | --- |
| `Huddle/Inbox` | Drop recordings here (mp3, m4a, wav, mp4, mov, mkv, webm, ogg, opus, flac) |
| `Huddle/Meetings/<meeting>/` | `summary.md`, `actions.md`, `transcript.md` |
| `Huddle/Clips/` | Soundbites you cut from a transcript |
| `Huddle/Archive/` | The original recordings after processing |
| `Huddle/Errors/` | Failed files with a `.error.txt` beside them |
| `Huddle/Backups/` | Nightly database snapshots |
| `Huddle/digest-<date>.md` | Weekly action-item digest |

Recordings process **one at a time**, in filename order; a file waits until the previous one is fully finished. The queue can be paused in Settings.

## Configuration

`.env` in this folder (see `.env.example`):

| Key | Default | Meaning |
| --- | --- | --- |
| `HUDDLE_WATCH_DIR` | `~/pCloudDrive/Huddle/Inbox` | Folder to watch |
| `HUDDLE_OUT_DIR` | `~/pCloudDrive/Huddle` | Where meetings, clips, archive live |
| `HUDDLE_BIND` / `HUDDLE_PORT` | `0.0.0.0` / `8010` | Web app address. Use `127.0.0.1` for this computer only |
| `HUDDLE_WHISPER_MODEL` | `small` | `base` for speed, `large-v3` for accuracy |
| `HUDDLE_OPENCODE_PROVIDER` | `opencode-go` | Provider id inside OpenCode |
| `HUDDLE_OPENCODE_MODEL` | `deepseek-v4.1-flash` | Model used for summaries and Ask |
| `HUDDLE_ASK_THINK` | `0` | Let the answer model reason first; `1` is slower |
| `HUDDLE_OPENCODE_FAST_VARIANT` | — | OpenCode variant when thinking is off (`low` in `.env.example`) |
| `HUDDLE_EMBED_MODEL` | `BAAI/bge-small-en-v1.5` | Local embedding model for Ask |
| `HF_TOKEN` | — | Enables speaker labels and voice recognition |
| `HUDDLE_DIARIZE_DEVICE` | `cpu` | Leave on cpu; ROCm on integrated GPUs is unsupported and can hang |

## The model

Huddle runs everything through the OpenCode Go subscription: the local OpenCode server's one-shot text endpoint (`/api/experimental/generate/text`), called over HTTP with the service password from `~/.local/state/opencode/service.json`. If that fails it falls back to `opencode api`, so no API key or extra client is needed.

```bash
# list the models your subscription exposes
opencode api get /api/model | python3 -c "import json,sys; \
  [print(m['modelID']) for m in json.load(sys.stdin)['data'] if m['providerID']=='opencode-go']"
```

Change the model in `.env` (`HUDDLE_OPENCODE_PROVIDER` / `HUDDLE_OPENCODE_MODEL`), then restart: `systemctl --user restart huddle`. Settings → System shows the active model.

**Privacy.** Transcript text is sent to the model provider for summarizing, polish and Ask. Use Huddle only for meetings you are comfortable sending there. Retrieval and embeddings stay local.

**No offline fallback.** If OpenCode is unreachable, summaries and Ask fail until it is back; the home page shows a banner and the Settings card marks the model not reachable. The text endpoint is marked *experimental* in OpenCode 2.3 — if a future release changes it, Huddle logs a warning rather than failing silently.

## Ask and the search index

Ask uses **hybrid retrieval**, not a keyword scan:

1. Transcripts are split into overlapping ~900-character chunks on line boundaries, keeping speaker and timestamp.
2. Each chunk and a per-meeting record (title, headline, summary, decisions, open questions, tasks) is embedded locally with `BAAI/bge-small-en-v1.5` (384 dimensions, ~133 MB ONNX, CPU).
3. A question is matched by BM25 (SQLite FTS5) **and** cosine similarity, fused with reciprocal rank fusion. Soft filters understand “last interview”, “this week”, and people’s names.
4. Six transcript chunks plus up to three meeting records go to the answer model, which cites `[Meeting, HH:MM:SS]`; source links are rendered even when the model forgets a citation.

Vectors live in `data.sqlite` (table `chunks`); the model is cached in `models/fastembed/`. Nothing is sent anywhere for retrieval — only the selected excerpts go to the answer provider.

```bash
python3 reindex.py            # index new or changed meetings
python3 reindex.py --force    # re-embed everything after a model change
python3 reindex.py --status   # chunks, model, last update
python3 test_ask_eval.py      # hit@1 / hit@3 against a labelled question set
```

The first run downloads the embedding model. A new meeting is indexed in the background when its summary is saved; renaming a speaker or editing a transcript re-indexes that meeting. Settings → System shows the chunk count and model.

## Access from your phone

Huddle listens on `0.0.0.0:8010`. Open `http://<this computer's LAN IP>:8010` from a device on the same network and sign in. Allow the port through the firewall once if the phone cannot connect:

```bash
sudo ufw allow 8010/tcp
```

Sign-in is required. The account password is the one set when that account was created, and it is not reset on later restarts. Opening the port exposes the sign-in page to the local network. Bind to `127.0.0.1` when this computer should be the only client.

## How it works

1. A stable new file in the Inbox is claimed and converted to 16 kHz mono WAV with ffmpeg.
2. faster-whisper transcribes it on CPU.
3. pyannote labels the speakers; saved voice fingerprints name anyone already known.
4. The OpenCode model reads the transcript in chunks (analyst notes), then merges them into the structured record and writes the long brief.
5. Results are stored in SQLite (with full-text + semantic search), written as Markdown into pCloud, and the recording is archived.

Models download once into `models/` (Whisper and the embedding model) and the HuggingFace cache (pyannote).

## Development

- `python3 test_ui.py` — end-to-end feature test against a running server (55+ checks)
- `python3 test_unit.py` — fast unit checks for storage, summaries, chunking and citations
- `python3 test_ask_eval.py` — retrieval quality on a labelled question set
- `python3 reindex.py` — build or refresh the semantic index
- `python3 routine.py` — overnight babysitter: checks every 30 minutes until 08:00, retries failures, restarts stuck jobs, re-summarises thin records
- `design-preview.html` — the visual reference for the UI

## License

MIT — see [LICENSE](LICENSE).
