"""The language of the app: every text is written in Japanese in the code, and english.py has the English for it.

The Japanese text is the key. A missing English text would show as Japanese, so a test looks at all of them.
"##" and what follows is never shown. It tells apart what is one word in Japanese and several in English.

Words that a job stores or that decide something (roles, reasons) stay as they are in the code, whatever the
language. They are only translated where they are shown.
"""

from __future__ import annotations

import string
from collections.abc import Iterable
from contextvars import ContextVar
from typing import Any

from .english import ENGLISH

LANGUAGES = {"en": "English", "ja": "日本語"}

_chosen = "ja"
#: Work that has begun ends in the language it began in.
_begun: ContextVar[str] = ContextVar("language", default="")


class _Words(string.Formatter):
    """`{0:cut|cuts}` is one word for 1 and another one for the rest."""

    def format_field(self, value: Any, format_spec: str) -> str:
        if "|" in format_spec:
            one, many = format_spec.split("|")
            return one if str(value) == "1" else many
        return super().format_field(value, format_spec)


_WORDS = _Words()


def set_language(language: str) -> None:
    global _chosen
    _chosen = language


def language() -> str:
    return _begun.get() or _chosen


def keep_language(of: str = "") -> None:
    """What the current task says from here on stays in one language."""
    _begun.set(of or language())


def tr(text: str, *values: Any) -> str:
    """The text in the language of the app, with the values filled in."""
    text = (ENGLISH.get(text, text) if language() == "en" else text).split("##")[0]
    return _WORDS.vformat(text, values, {}) if values else text


def meant(said: Any, words: Iterable[str]) -> str:
    """Which of these words of the code the model wrote, in either language. Empty: none of them."""
    said = str(said or "").strip()
    return next((w for w in words if said == w or said.casefold() == ENGLISH[w].casefold()), "")


def tr_all(value: Any) -> Any:
    """The same for the texts inside of lists and dictionaries, such as the description of a tool."""
    if isinstance(value, str):
        return tr(value)
    if isinstance(value, dict):
        return {k: tr_all(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return type(value)(tr_all(v) for v in value)
    return value
