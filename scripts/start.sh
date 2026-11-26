#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
if [[ ! -x .venv/bin/python ]]; then
  bash scripts/install.sh
fi
if ! .venv/bin/python -c 'import fastapi, uvicorn, multipart, numpy, yaml' >/dev/null 2>&1; then
  .venv/bin/pip install -e .
fi
exec .venv/bin/python -m dubber
