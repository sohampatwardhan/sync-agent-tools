#!/usr/bin/env bash
# Run the test suite. Uses uv when available so no global pytest install is needed.
# -p no:cacheprovider keeps .pytest_cache out of the repo; PYTHONDONTWRITEBYTECODE
# keeps __pycache__ out of the skill folder (it is copied verbatim on install).
set -euo pipefail
cd "$(dirname "$0")/.."
export PYTHONDONTWRITEBYTECODE=1
if command -v uv >/dev/null 2>&1; then
  exec uv run --no-project --python '>=3.11' --with pytest -- python -m pytest -p no:cacheprovider -q tests "$@"
fi
exec python3 -m pytest -p no:cacheprovider -q tests "$@"
