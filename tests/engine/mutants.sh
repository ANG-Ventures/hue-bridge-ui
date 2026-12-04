#!/usr/bin/env bash
# Engine mutation canaries: seven mutants, each RED on its named test; gate `7/7 mutants killed`.
#   bash tests/engine/mutants.sh [python]   (default: the repo venv, else python3)
set -u
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
PY=${1:-}
if [ -z "$PY" ]; then
  if [ -x "$ROOT/.venv/bin/python" ]; then PY="$ROOT/.venv/bin/python"; else PY=$(command -v python3); fi
fi
exec "$PY" "$ROOT/tests/engine/mutants.py" "$PY"
