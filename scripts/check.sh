#!/usr/bin/env bash
# Gate: the full suite must pass. Mutation results live in TESTING.md and are re-run by hand
# (a saboteur injects one bug at a time into a copy; every survivor needs a new test).
set -euo pipefail
cd "$(dirname "$0")/.."
uv run pytest -q "$@"
