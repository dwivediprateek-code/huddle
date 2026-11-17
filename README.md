# Huddle

Drop a meeting recording into a pCloud folder and get back a labelled transcript, an analyst-grade brief, action items, and voice-aware speaker notes — all on your own computer. Huddle watches pCloud, transcribes with Whisper, finds the speakers with pyannote, and writes the record with a local LLM through Ollama. A small web app on your network shows every meeting and searches across them.

Full behaviour is in [SPEC.md](SPEC.md); the product roadmap is in [PLAN.md](PLAN.md); the UI design system is in [UI-001-DESIGN-SYSTEM.md](UI-001-DESIGN-SYSTEM.md).

## What you get

- **Transcript** with speaker labels, timestamps, click-to-play, and in-page search
- **A brief** of 500–700 words in 4–5 paragraphs, with key phrases bolded
- **Key insights**, an exhaustive **Detailed notes** list (15–30 points), **decisions**, **action items** with owners, **open questions**, notable **quotes**, and **topic tags**
- **Speaker style & tone** per person — tone, demeanour, speaking style, mood, habits — inferred from how they speak
- **Voice recognition**: name a speaker once and Huddle recognises them by voice in later meetings
- **Tasks** view across meetings, weekly **digest**, Markdown copies of everything in pCloud
- **Ask Huddle**: questions answered from your transcripts, with citations
- **Rewrite brief**: rebuild the long summary from saved notes in ~2 minutes (no re-transcription)
- **Waveform player**, soundbite clips, meeting templates, topic trackers, custom vocabulary

Everything runs locally. Only model downloads touch the internet.

## Requirements

- Linux with Python 3.12 (setup uses [uv](https://docs.astral.sh/uv/)); `ffmpeg` and `ffprobe`
- [Ollama](http://127.0.0.1:11434) with a chat model (default `gemma4:12b`)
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

Then open http://localhost:8010. Drop a recording into `~/pCloudDrive/Huddle/Inbox`.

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
| `HUDDLE_LLM` | `gemma4:12b` | Ollama model for summaries |
| `HUDDLE_LLM_PROVIDER` | `ollama` | `ollama` (local) or `opencode` (OpenCode Go subscription) |
| `HUDDLE_OPENCODE_PROVIDER` | `opencode-go` | Provider id inside OpenCode |
| `HUDDLE_OPENCODE_MODEL` | `deepseek-v4.1-flash` | Model id inside that provider |
| `HUDDLE_LLM_FALLBACK` | `1` | Fall back to Ollama when an OpenCode call fails |
| `HF_TOKEN` | — | Enables speaker labels and voice recognition |
| `HUDDLE_DIARIZE_DEVICE` | `cpu` | Leave on cpu; ROCm on integrated GPUs is unsupported and can hang |

## Using OpenCode Go models

Huddle can run its summaries through the models in your OpenCode Go subscription instead of Ollama. It calls the local OpenCode server's one-shot text endpoint (`/api/experimental/generate/text` through `opencode api`), so no API key or extra client is needed.

```bash
# list the models your subscription exposes
opencode api get /api/model | python3 -c "import json,sys; \
  [print(m['modelID']) for m in json.load(sys.stdin)['data'] if m['providerID']=='opencode-go']"
```

Then in `.env`:

```ini
HUDDLE_LLM_PROVIDER=opencode
HUDDLE_OPENCODE_PROVIDER=opencode-go
HUDDLE_OPENCODE_MODEL=deepseek-v4.1-flash
HUDDLE_LLM_FALLBACK=1
```

Restart the service (`systemctl --user restart huddle`). Settings shows the active provider on the System card.

**Privacy changes with this setting.** With `ollama`, transcripts never leave this computer. With `opencode`, the transcript text of each chunk is sent to the model provider. Use it only for meetings you are comfortable sending there; `HUDDLE_LLM_FALLBACK=1` keeps things working if the provider is unavailable.

The text endpoint is marked *experimental* in OpenCode 2.3. If a future OpenCode release changes it, Huddle logs a warning and falls back to Ollama rather than failing the meeting.

## Access from your phone

Huddle listens on `0.0.0.0:8010`. Open `http://<this computer's LAN IP>:8010` from a device on the same network, and allow the port through the firewall once:

```bash
sudo ufw allow 8010/tcp
```

There is no login. Anyone on the same network can read your meetings, so use this only on a network you trust (or bind to `127.0.0.1`).

## How it works

1. A stable new file in the Inbox is claimed and converted to 16 kHz mono WAV with ffmpeg.
2. faster-whisper transcribes it on CPU.
3. pyannote labels the speakers; saved voice fingerprints name anyone already known.
4. Ollama reads the transcript in chunks (analyst notes), then merges them into the structured record and writes the long brief.
5. Results are stored in SQLite (with full-text search), written as Markdown into pCloud, and the recording is archived.

Models download once into `models/` (Whisper) and the HuggingFace cache (pyannote).

## Development

- `python3 test_ui.py` — end-to-end feature test against a running server (55+ checks)
- `python3 routine.py` — overnight babysitter: checks every 30 minutes until 08:00, retries failures, restarts stuck jobs, re-summarises thin records
- `design-preview.html` — the visual reference for the UI

## License

MIT — see [LICENSE](LICENSE).
