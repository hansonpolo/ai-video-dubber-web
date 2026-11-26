#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
PYTHON="${PYTHON:-python3}"
if [[ ! -x .venv/bin/python ]]; then
  "$PYTHON" -m venv .venv
fi
.venv/bin/python -m pip install --upgrade pip
.venv/bin/pip install -e .
printf '\nBase installation complete. Optional local AI extras:\n'
printf '  .venv/bin/pip install -e ".[asr]"\n'
printf '  .venv/bin/pip install -e ".[separation]"\n'
printf '  .venv/bin/pip install -e ".[diarization]"\n'
printf '  .venv/bin/pip install -e ".[cloning]"\n'
printf '  .venv/bin/pip install -e ".[edge]"        # online Edge neural TTS\n'
printf '\nCommon full setup (local ASR + separation + Edge TTS):\n'
printf '  .venv/bin/pip install -e ".[asr,separation,edge]"\n'
