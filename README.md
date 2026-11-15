# Huddle — drop a meeting recording in pCloud, get the transcript, summary, and action items.

Huddle watches `~/pCloudDrive/Huddle/Inbox`. A recording that lands there is transcribed locally with Whisper, speakers are labeled, and a local LLM writes the summary, decisions, action items, and open questions. Results are saved in this folder's database and written as markdown back into pCloud. A small web app at http://localhost:8010 shows every meeting and searches across them. Full behavior is in [SPEC.md](SPEC.md).

## Requirements

- Python 3.12 in a venv (setup.sh creates it with uv) plus the libraries in requirements.txt.
- `ffmpeg` and `ffprobe`.
- [Ollama](http://127.0.0.1:11434) with `gemma4:12b`. Summaries run inside Ollama, so they use whatever GPU setup Ollama already has (an AMD GPU configured for Ollama works as-is). Transcription and speaker labeling run on CPU inside Huddle and need no GPU.
- Optional: a free HuggingFace token in `.env` as `HF_TOKEN` to download the pyannote speaker-labeling models.

## Run

```bash
./setup.sh
source .venv/bin/activate
python3 server.py
```

Then open http://localhost:8010 and drop a recording into `~/pCloudDrive/Huddle/Inbox`.
