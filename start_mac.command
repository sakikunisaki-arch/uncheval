#!/bin/bash
# Resolve AI Studio を起動します。必要な部品がなければ、先に用意します。
cd "$(dirname "$0")" || exit 1

check='import sys, importlib.util as u; sys.exit(not all(map(u.find_spec, ("resolve_ai_studio", "webview", "fastapi", "uvicorn", "httpx", "mcp", "jsonschema"))))'
if ! .venv/bin/python -c "$check" 2>/dev/null; then
  if ! command -v uv >/dev/null; then
    echo "uv が見つかりません。https://docs.astral.sh/uv/ の手順で入れてから、もう一度実行してください。"
    exit 1
  fi
  echo "必要な部品を用意しています。数分かかることがあります。"
  uv sync --python 3.12 || exit 1
fi

exec .venv/bin/python -m resolve_ai_studio
