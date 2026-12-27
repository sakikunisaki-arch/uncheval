"""Turns what was heard into numbered lines that a small model can judge.

The model only ever sees and returns line numbers. Every time value stays on this side,
so a wrong answer can pick a wrong line but can never invent a wrong timecode.
"""

from __future__ import annotations

import math
import re
import unicodedata
from collections import Counter
from dataclasses import asdict, dataclass, field
from typing import Any

from .i18n import tr
from .resolve_api import Clip
from .timecode import seconds_to_frames

MAX_LINE_SECONDS = 7.0
MIN_LINE_SECONDS = 1.0
BREAK_GAP_SECONDS = 0.6
SILENCE_SECONDS = 1.5
#: Longer silences become several lines: minutes of pictures are not one thing.
MAX_SILENCE_SECONDS = 10.0
#: Whisper ends its words too early. Measured on 168 passages of a programme: with this, the ends within 0.1 seconds
#: rose from 20 to 68 percent. Beginnings come early as well, but moving them would cut into more voices than it helps.
LATE_END_SECONDS = 0.15

_SENTENCE_END = re.compile(r"[。！？!?.।؟۔][\"'”’»)]*$")
#: The point of "Mr." or "J." ends no sentence.
_ABBREVIATION = re.compile(r"\b(?:Mr|Mrs|Ms|Dr|Prof|St|Jr|Sr|vs|[A-HJ-Z])\.$")
_SOFT_END = re.compile(r"[、,，]$|(?:です|ます|した|ません|ですね|ますね|けど|から|ので)$")
#: A long passage without a comma is best cut before one of these.
_JOINTS = frozenset("and but so because which that when while if or where who then".split())


def _ends_sentence(word: str) -> bool:
    return bool(_SENTENCE_END.search(word)) and not _ABBREVIATION.search(word)


def is_wide(text: str) -> bool:
    """Written mostly in characters that say as much as a syllable or a word each (Japanese, Chinese, Korean)."""
    return sum(1 for c in text if ord(c) > 0x2E7F) > len(text) * 0.3


def short(text: str, letters: int) -> str:
    """The beginning of a text: so many letters of Japanese, or as much in a language with an alphabet, in whole words."""
    if is_wide(text):
        return text[:letters]
    most = letters * 5 // 2
    if len(text) <= most:
        return text
    space = text.rfind(" ", most * 2 // 3, most + 1)
    return text[: space if space > 0 else most]


@dataclass
class Line:
    """One stretch of the source. start/end are what is heard, from/to cover the gaps too."""

    n: int
    start: int
    end: int
    text: str = ""
    speaker: str = ""
    kind: str = "speech"  # speech / silence
    cell_start: int = 0
    cell_end: int = 0
    unreliable: str = ""
    similar_to: int = 0
    similarity: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class _Word:
    start: int
    end: int
    text: str
    segment: int


@dataclass
class _Draft:
    words: list[_Word] = field(default_factory=list)

    @property
    def start(self) -> int:
        return self.words[0].start

    @property
    def end(self) -> int:
        return max(w.end for w in self.words)

    @property
    def text(self) -> str:
        return "".join(w.text for w in self.words).strip()


def build_lines(clip: Clip, segments: list[Any]) -> list[Line]:
    """Speech lines of a few seconds each, plus silence lines, covering the whole clip. The segments are those of hearing.Heard."""
    seconds = lambda s: max(1, seconds_to_frames(s, clip.rate))  # noqa: E731
    drafts: list[_Draft] = []
    current = _Draft()
    last_segment = -1
    for word in _words(clip, segments):
        if current.words:
            previous = current.words[-1]
            length = previous.end - current.start
            if (
                word.start - previous.end >= seconds(BREAK_GAP_SECONDS)
                or (word.segment != last_segment and length >= seconds(MIN_LINE_SECONDS))
                or (_ends_sentence(previous.text.strip()) and length >= seconds(MIN_LINE_SECONDS))
            ):
                drafts.append(current)
                current = _Draft()
        current.words.append(word)
        last_segment = word.segment
    if current.words:
        drafts.append(current)

    pieces = [piece for draft in drafts for piece in _split_long(draft, seconds(MAX_LINE_SECONDS), clip)]
    lines = [
        Line(0, max(0, p.start), min(clip.frames, max(p.end, p.start + 1)), p.text)
        for p in pieces
        if p.text and p.start < clip.frames
    ]
    lines = _without_overlap(lines)
    for line, following in zip(lines, [x.start for x in lines[1:]] + [clip.frames], strict=True):
        line.end = max(line.end, min(line.end + seconds(LATE_END_SECONDS), following))
    return _finish(_with_silence(lines, clip.frames, seconds(SILENCE_SECONDS), seconds(MAX_SILENCE_SECONDS)), clip)


def lines_without_transcript(clip: Clip) -> list[Line]:
    """Even steps for clips without speech, so that pictures can still be judged."""
    step = MAX_SILENCE_SECONDS / 2 if clip.frames <= 720 * clip.rate.exact else MAX_SILENCE_SECONDS
    return _finish(_silence(0, clip.frames, seconds_to_frames(step, clip.rate)), clip)


def words_around(lines: list[Line], frame: int) -> str:
    """What is said at a frame, or before and after it, as a hint to what its picture shows."""
    spoken = [line for line in lines if line.kind == "speech"]
    now = next((line for line in spoken if line.start <= frame < line.end), None)
    if now:
        return tr("（この時の語り: {0}）", short(now.text, 60))
    before = next((line for line in reversed(spoken) if line.end <= frame), None)
    after = next((line for line in spoken if line.start > frame), None)
    hints = [tr("{0}の語り: {1}", when, short(line.text, 60)) for when, line in ((tr("直前"), before), (tr("直後"), after)) if line]
    return tr("（{0}）", '　'.join(hints)) if hints else ""


def longest_silences(lines: list[Line], limit: int, clip: Clip) -> list[Line]:
    """Up to `limit` silences: the longest, and an even choice among those of about the same length."""

    def size(line: Line) -> int:
        return round((line.end - line.start) / float(clip.rate.exact))

    rows = sorted(lines, key=lambda line: (-size(line), line.start))
    if len(rows) > limit:
        edge = size(rows[limit - 1])
        longer = [line for line in rows if size(line) > edge]
        equal, room = [line for line in rows if size(line) == edge], limit - len(longer)
        rows = longer + [equal[(2 * i + 1) * len(equal) // (2 * room)] for i in range(room)]
    return sorted(rows, key=lambda line: line.start)


def _words(clip: Clip, segments: list[Any]) -> list[_Word]:
    out: list[_Word] = []
    rate = float(clip.rate.exact)
    for number, (start, end, text, words) in enumerate(segments):
        for a, b, piece in words or [[start, end, text]]:
            if not piece.strip():
                continue
            begin = math.floor(a * rate + 1e-6)
            finish = max(begin + 1, math.ceil(b * rate - 1e-6))
            # Alignment sometimes stretches one word over the music or silence that follows it.
            longest = seconds_to_frames(0.8 + 0.4 * len(piece.strip()), clip.rate)
            out.append(_Word(begin, min(finish, begin + longest), piece, number))
    return out


def _split_long(draft: _Draft, limit: int, clip: Clip) -> list[_Draft]:
    """Cut a long passage at the most natural place near its middle."""
    if draft.end - draft.start <= limit or len(draft.words) < 2:
        return [draft]
    middle = (draft.start + draft.end) / 2
    span = max(1, draft.end - draft.start)
    second = float(clip.rate.exact)

    def quality(i: int) -> float:
        left, right = draft.words[i - 1], draft.words[i]
        pause = max(0, right.start - left.end) / second
        ending = left.text.strip()
        bonus = 1.2 if _ends_sentence(ending) else 0.6 if _SOFT_END.search(ending) else 0.4 if right.text.strip().lower() in _JOINTS else 0.0
        return min(pause, 1.0) * 2 + bonus - abs(right.start - middle) / span * 1.5

    at = max(range(1, len(draft.words)), key=quality)
    halves = (_Draft(draft.words[:at]), _Draft(draft.words[at:]))
    return [piece for half in halves for piece in _split_long(half, limit, clip)]


def _without_overlap(lines: list[Line]) -> list[Line]:
    """People talk over each other; lines must not, or a frame would belong to two of them."""
    out: list[Line] = []
    for line in sorted(lines, key=lambda x: (x.start, x.end)):
        if out and line.start < out[-1].end:
            if line.start <= out[-1].start or line.end <= out[-1].end:
                out[-1].text += line.text if is_wide(line.text) else f" {line.text}"
                out[-1].end = max(out[-1].end, line.end)
                continue
            out[-1].end = line.start
        out.append(line)
    return out


def _silence(start: int, end: int, longest: int) -> list[Line]:
    count = max(1, math.ceil((end - start) / max(1, longest)))
    edges = [start + (end - start) * i // count for i in range(count + 1)]
    return [Line(0, a, b, kind="silence") for a, b in zip(edges, edges[1:], strict=False)]


def _with_silence(speech: list[Line], total: int, minimum: int, longest: int) -> list[Line]:
    out: list[Line] = []
    at = 0
    for line in speech:
        if line.start - at >= minimum:
            out += _silence(at, line.start, longest)
        out.append(line)
        at = max(at, line.end)
    if total - at >= minimum or not out:
        out += _silence(at, total, longest)
    return out


def _finish(lines: list[Line], clip: Clip) -> list[Line]:
    for n, line in enumerate(lines, 1):
        line.n = n
    # Neighbours meet in the middle of the short pause between them: no frame is left over.
    for earlier, later in zip(lines, lines[1:], strict=False):
        if later.kind == "silence":
            border = later.start
        elif earlier.kind == "silence":
            border = earlier.end
        else:
            border = (earlier.end + later.start) // 2
        earlier.cell_end = later.cell_start = max(earlier.cell_start, border)
    if lines:
        lines[0].cell_start, lines[-1].cell_end = 0, clip.frames
    _mark_unreliable(lines, clip)
    _mark_similar(lines)
    return lines


def normalized(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).lower()
    return "".join(c for c in text if c.isalnum())


def _goes_in_circles(text: str, plain: str, wide: bool) -> bool:
    """An alphabet has few letters, so a long sentence always repeats them: there the words are counted."""
    if wide:
        return len(plain) >= 8 and len(set(plain)) / len(plain) < 0.3
    words = [w for w in map(normalized, text.split()) if w]
    return (len(words) >= 5 and len(set(words)) / len(words) < 0.35) or any(len(w) >= 12 and len(set(w)) / len(w) < 0.25 for w in words)


def _mark_unreliable(lines: list[Line], clip: Clip) -> None:
    """Speech recognition errors have a recognisable shape. They must not steer decisions."""
    speech = [line for line in lines if line.kind == "speech"]
    counts = Counter(normalized(line.text) for line in speech)
    for i, line in enumerate(speech):
        text = line.text.strip()
        plain = normalized(text)
        seconds = max((line.end - line.start) / float(clip.rate.exact), 0.04)
        wide = is_wide(plain)
        neighbours = [normalized(s.text) for s in speech[max(0, i - 3) : i + 4]]
        if not plain:
            line.unreliable = "記号だけ"
        elif _goes_in_circles(text, plain, wide):
            line.unreliable = "同じ文字の連続"
        elif len(plain) >= 4 and counts[plain] >= 3 and neighbours.count(plain) >= 3:
            line.unreliable = "同じ文の繰り返し"
        elif len(plain) >= 8 and len(plain) / seconds > (15 if wide else 32):
            line.unreliable = "速すぎる発話"


def _mark_similar(lines: list[Line]) -> None:
    """Link a line to a later one that says the same (retakes, repeated statements)."""

    def pairs(text: str) -> set[str]:
        return {text[i : i + 2] for i in range(len(text) - 1)}

    pool = [(line, pairs(normalized(line.text))) for line in lines if line.kind == "speech" and not line.unreliable]
    pool = [(line, grams) for line, grams in pool if len(grams) >= 5]
    index: dict[str, list[int]] = {}
    for i, (_, grams) in enumerate(pool):
        for gram in grams:
            index.setdefault(gram, []).append(i)
    for i, (line, grams) in enumerate(pool):
        shared: Counter[int] = Counter()
        for gram in grams:
            if len(index[gram]) <= 60:  # skip very common pairs
                shared.update(j for j in index[gram] if j > i)
        for j, common in shared.most_common(5):
            other, other_grams = pool[j]
            score = common / min(len(grams), len(other_grams))
            balance = min(len(grams), len(other_grams)) / max(len(grams), len(other_grams))
            if score >= 0.7 and balance >= 0.4 and score > line.similarity:
                line.similar_to, line.similarity = other.n, round(score, 2)


# -- text for the model ---------------------------------------------------------------------


def clock(frames: int, clip: Clip) -> str:
    seconds = int(frames / float(clip.rate.exact))
    return f"{seconds // 60}:{seconds % 60:02d}"


def line_for_model(line: Line, clip: Clip) -> str:
    """`12|3:05|2.4秒|text` with short notes, about 30 tokens. For answers in line numbers: the time is cut to seconds."""
    return _row(line, clip, clock(line.start, clip))


def line_for_chat(line: Line, clip: Clip) -> str:
    """`12|01:03:05:21|01:03:08:07|2.4秒|text`. The chat can cut by timecode, so it gets those of the source, to the frame.

    The end is the frame behind the last one, as in every tool that takes a range. Times that are
    not known are called so: rounded or made-up ones would be used for cuts.
    """
    start, end = (clip.tc(line.start), clip.tc(line.end)) if clip.tc_known else (tr("不明"), tr("不明"))
    return _row(line, clip, f"{start}|{end}")


def _row(line: Line, clip: Clip, when: str) -> str:
    seconds = (line.end - line.start) / float(clip.rate.exact)
    notes = []
    if line.unreliable:
        notes.append(tr("聞き取り不確か"))
    if line.similar_to:
        notes.append(tr("{0}と似る", line.similar_to))
    note = tr("［{0}］", tr("・").join(notes)) if notes else ""
    text = tr("（発話なし）") if line.kind == "silence" else short(line.text, 160)
    return tr("{0}|{1}|{2:.1f}秒|{3}{4}", line.n, when, seconds, text, note)
