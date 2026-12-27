#!/bin/bash
# Starts UnCheval. Parts that are missing are set up first.
cd "$(dirname "$0")" || exit 1

check='import sys, importlib.util as u; sys.exit(not all(map(u.find_spec, ("uncheval", "webview", "fastapi", "uvicorn", "httpx", "mcp", "jsonschema", "faster_whisper"))))'
if ! .venv/bin/python -c "$check" 2>/dev/null; then
  if ! command -v uv >/dev/null; then
    echo "uv was not found. Install it as described at https://docs.astral.sh/uv/ and run this again."
    exit 1
  fi
  echo "Getting the parts that are needed. This can take some minutes."
  uv sync --python 3.12 || exit 1
fi

exec .venv/bin/python -m uncheval
