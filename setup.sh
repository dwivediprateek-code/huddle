#!/usr/bin/env bash
# First-time setup for Huddle: a Python 3.12 venv with the transcription libraries.
set -euo pipefail
cd "$(dirname "$0")"

if [ ! -d .venv ]; then
  uv venv --python 3.12 .venv
fi
uv pip install --python .venv/bin/python -r requirements.txt
echo "Done. Next: source .venv/bin/activate && python3 server.py"
