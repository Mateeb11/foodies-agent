#!/usr/bin/env bash
# Fails if the repository mentions names that must not appear in this project.
# The pattern is assembled from pieces so this script does not match itself.
set -euo pipefail
cd "$(dirname "$0")/.."

pattern="f""oodics|m""obily|\bs""ari"

if grep -rIinE "$pattern" . \
    --exclude-dir=.git --exclude-dir=node_modules --exclude-dir=.venv \
    --exclude-dir=dist --exclude-dir=build --exclude-dir=.temp --exclude-dir=.branches \
    --exclude-dir=__pycache__ --exclude-dir=.pytest_cache --exclude-dir=.ruff_cache; then
  echo "check-names: forbidden name found (see matches above)" >&2
  exit 1
fi
echo "check-names: ok"
