#!/usr/bin/env bash
# First-time setup for Huddle: a Python 3.12 venv with CPU-only transcription libraries.
set -euo pipefail
cd "$(dirname "$0")"

if [ ! -d .venv ]; then
  uv venv --python 3.12 .venv
fi

# CPU-only torch: the default wheel pulls several GB of NVIDIA libraries that
# this machine does not need. pyannote.audio 3.x also requires torch < 2.9-era
# checkpoint loading, which the app already handles with a local shim.
uv pip install --python .venv/bin/python --index-strategy unsafe-best-match \
  --index-url https://download.pytorch.org/whl/cpu \
  --extra-index-url https://pypi.org/simple \
  "torch==2.8.0+cpu" "torchaudio==2.8.0+cpu"

uv pip install --python .venv/bin/python -r requirements.txt

echo
echo "Done. Next steps:"
echo "  1. cp .env.example .env  and set HF_TOKEN (free) for speaker labels"
echo "  2. Accept the model agreements on HuggingFace:"
echo "     https://huggingface.co/pyannote/speaker-diarization-3.1"
echo "     https://huggingface.co/pyannote/segmentation-3.0"
echo "  3. source .venv/bin/activate && python3 server.py"
