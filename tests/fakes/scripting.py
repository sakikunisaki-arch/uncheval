"""Runs scripts the way the bundled ResolveMCP server does (answers copied from the real one)."""

from __future__ import annotations

import contextlib
import io
import json
import traceback
from typing import Any
from unittest import mock

from .fake_resolve import Resolve


def run_script(resolve: Resolve, script: str) -> dict[str, Any]:
    if not script.isascii():
        return {"error": "UnicodeEncodeError: 'utf-8' codec can't encode character: surrogates not allowed"}
    names: dict[str, Any] = {"resolve": resolve, "project": resolve.open}
    output = io.StringIO()
    try:
        with contextlib.redirect_stdout(output), mock.patch("time.sleep"):  # nothing has to settle here
            exec(compile(script, "<script>", "exec"), names)  # noqa: S102 - our own test scripts
    except Exception:
        return {"error": traceback.format_exc()}
    answer: dict[str, Any] = {}
    if output.getvalue():
        answer["output"] = output.getvalue()
    if "result" in names:
        answer["result"] = json.loads(json.dumps(names["result"]))
    return answer or {"output": "(script completed with no output or result)"}
