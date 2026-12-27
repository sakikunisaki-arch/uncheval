"""Sorting material into keep / check / drop candidates ("subtractive" editing help).

The model suggests, the rules in this file decide what a suggestion may do, and people have
the last word. The costly mistake is losing a usable shot, so every doubt goes to "check":
lines the model forgot, weak confidence, unreliable transcript, a retake whose better take
is not kept, silence that nobody has looked at, and gaps that are too short to be worth a
cut. Words are judged by words and pictures by pictures. Nothing is ever deleted.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from itertools import groupby
from typing import Any

from .i18n import meant, tr
from .prompts import NO_PICTURE, SPOKEN_REASONS, STAGES
from .resolve_api import Clip
from .timecode import length_label, seconds_to_frames
from .transcript import Line, longest_silences, short

STAGE_LABELS = {"keep": "残す", "check": "要確認", "drop": "外す候補"}

#: How sure a judgement by stills alone counts, on the scale of the model's own answers.
PICTURE_CONFIDENCE = 75
UNJUDGED = "モデルの判定なし"
UNSEEN = "画を確認していない"
NO_OTHER_TAKE = "残る方のテイクが不明"
BOTH_TAKES_GO = "もう一方のテイクも外す候補"
TOO_SHORT = "短いので外さない"
_TAKES = ("重複", "言い直し")  # judged by the other take, which has the same picture

DEFAULTS: dict[str, Any] = {
    "min_confidence": 70,  # a drop suggestion below this goes to "check"
    "handle_seconds": 1.0,  # kept on both sides of everything that is dropped
    "min_drop_seconds": 2.0,  # shorter gaps (after handles) are not worth a cut
    "speech": "ja",  # the language that is spoken, see hearing.py. This one for jobs from before there was a choice
    "use_transcript": True,
    "use_vision": True,
    "brief": "",
}


@dataclass
class Verdict:
    """The model's opinion about one line, after the safety rules."""

    stage: str = "check"
    reason: str = "なし"
    confidence: int = 0
    why: str = ""
    same_as: int = 0
    asked: str = ""  # what the model had said, when a rule or a person changed it
    note: str = ""  # which rule changed it
    human: bool = False
    picture: int | None = None
    text_strength: int | None = None
    what: str = ""


@dataclass
class Block:
    """Neighbouring lines with the same verdict: one row to look at."""

    id: str
    line_from: int
    line_to: int
    start: int
    end: int
    stage: str
    suggested: str
    reason: str
    confidence: int
    why: str
    note: str
    same_as: int
    human: bool = False
    picture: int | None = None
    text_strength: int | None = None
    what: str = ""

    @property
    def judged(self) -> bool:
        """Whether the model had an opinion at all. `suggested` says "check" when it had none."""
        return bool(self.confidence or self.why) and self.note != UNJUDGED

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "note": tr(self.note), "judged": self.judged}

    def label(self) -> tuple[str, list[str]]:
        """Why this piece is where it is and who said so: a title and more lines, for a marker."""
        stage = tr(STAGE_LABELS[self.stage])
        if self.human and self.suggested != self.stage:
            asked = tr("モデルの判定は「{0}」{1}", tr(STAGE_LABELS[self.suggested]), tr("（{0}）", self.why) if self.why else '')
            return tr("{0}: 人が判定", stage), [asked] if self.judged else []
        reason = tr(self.reason) if self.reason != "なし" else tr(self.note) or self.why or tr("理由なし")
        sure = tr("・人が確認") if self.human else tr("・確信度 {0}%", self.confidence) if self.confidence else ""
        return f"{stage}: {reason}{sure}", [x for x in (self.why, "" if self.human else tr(self.note)) if x and x != reason]


def read_verdicts(answer: Any, first: int, last: int) -> dict[int, Verdict]:
    """Verdicts by line number. Anything outside the lines that were asked about is ignored."""
    out: dict[int, Verdict] = {}
    items = answer.get("items") if isinstance(answer, dict) else answer
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        try:
            a = int(item["from"])
            b = int(item.get("to") or a)
            confidence = max(0, min(100, int(float(item.get("confidence") or 0))))
        except (KeyError, TypeError, ValueError):
            continue
        stage = STAGES.get(meant(item.get("stage"), STAGES), str(item.get("stage")))
        if stage not in STAGE_LABELS or a > b:
            continue
        reason = meant(item.get("reason"), SPOKEN_REASONS) or "なし"
        same = item.get("same_as")
        for n in range(max(a, first), min(b, last) + 1):
            new = Verdict(stage, reason, confidence, short(str(item.get("why") or ""), 80), int(same) if isinstance(same, int) else 0)
            old = out.get(n)
            # Two answers for one line: the more careful one counts.
            if old is None or ("drop", "keep", "check").index(new.stage) > ("drop", "keep", "check").index(old.stage):
                out[n] = new
    return out


def apply_rules(lines: list[Line], verdicts: dict[int, Verdict], params: dict[str, Any], clip: Clip) -> dict[int, Verdict]:
    """Safety rules that hold whatever the model says."""
    result: dict[int, Verdict] = {}
    for line in lines:
        verdict = verdicts.get(line.n)
        if verdict is None:
            result[line.n] = Verdict(note=UNJUDGED)
            continue
        verdict = Verdict(**asdict(verdict))
        if verdict.stage == "drop":
            problem = ""
            if verdict.confidence < params["min_confidence"]:
                problem = tr("確信度が {0}% 未満", params['min_confidence'])
            elif line.unreliable:
                problem = tr("文字起こしが不確か（{0}）", tr(line.unreliable))
            elif verdict.reason == "なし":
                problem = tr("理由がない")
            if problem:
                verdict = Verdict("check", verdict.reason, verdict.confidence, verdict.why, verdict.same_as, "drop", problem)
        result[line.n] = verdict

    keep_one_take(lines, result)
    return result


def keep_one_take(lines: list[Line], verdicts: dict[int, Verdict]) -> None:
    """A duplicate or a failed take may only go while the other one stays.

    To be called after every change, because people may drop the take that was to stay. When it
    comes back, so does the suggestion.
    """
    for line in lines:
        v = verdicts.get(line.n)
        if v is None or v.human or v.reason not in _TAKES or not (v.stage == "drop" or v.note in (NO_OTHER_TAKE, BOTH_TAKES_GO)):
            continue
        twin = v.same_as or line.similar_to
        known = bool(twin) and twin != line.n and twin in verdicts
        if known and verdicts[twin].stage != "drop":
            v.stage, v.asked, v.note, v.same_as = "drop", "", "", twin
        else:
            v.stage, v.asked, v.note = "check", "drop", BOTH_TAKES_GO if known else NO_OTHER_TAKE


def make_blocks(lines: list[Line], verdicts: dict[int, Verdict], params: dict[str, Any], clip: Clip) -> list[Block]:
    """Merge lines into rows, then drop the cuts that would be too short to be useful."""
    blocks: list[Block] = []
    for line in lines:
        v = verdicts[line.n]
        last = blocks[-1] if blocks else None
        same = last and last.stage == v.stage and last.human == v.human and (last.text_strength or 0) // 2 == (v.text_strength or 0) // 2
        same = same and (v.stage == "keep" or (last.reason == v.reason and last.note == v.note and last.suggested == (v.asked or v.stage)))
        if last and same:
            last.line_to, last.end = line.n, line.cell_end
            last.confidence = min(last.confidence, v.confidence)
            last.why = last.why or v.why
            last.same_as = last.same_as or v.same_as
            last.picture = max((p for p in (last.picture, v.picture) if p is not None), default=None)
            last.text_strength = max((p for p in (last.text_strength, v.text_strength) if p is not None), default=None)
            last.what = last.what or v.what
        else:
            blocks.append(
                Block(
                    f"b{line.n}", line.n, line.n, line.cell_start, line.cell_end, v.stage, v.asked or v.stage, v.reason, v.confidence,
                    v.why, v.note, v.same_as, v.human, v.picture, v.text_strength, v.what,
                )
            )  # fmt: skip
    if not blocks:
        return blocks
    minimum = seconds_to_frames(params["min_drop_seconds"], clip.rate)
    for block, (a, b) in zip(blocks, effective_ranges(blocks, params, clip), strict=True):
        if block.stage == "drop" and not block.human and b - a < minimum:
            block.stage, block.suggested, block.note = "check", "drop", TOO_SHORT
    return blocks


def decide(verdicts: dict[int, Verdict], first: int, last: int, stage: str) -> None:
    """A person's decision about lines first..last. The model's opinion stays on record."""
    if stage not in STAGE_LABELS:
        raise ValueError(tr("段階は「残す」「要確認」「外す候補」のどれかです。"))
    for n in range(first, last + 1):
        v = verdicts.get(n)
        if v is not None:
            v.asked = v.asked or v.stage
            v.stage, v.human = stage, True


def undecide(verdicts: dict[int, Verdict], first: int, last: int) -> None:
    """Back to the state before the person's decision."""
    for n in range(first, last + 1):
        v = verdicts.get(n)
        if v is not None and v.human:
            v.stage = "check" if v.note else (v.asked or v.stage)
            v.human = False


def carry_over(old: list[Line], verdicts: dict[int, Verdict], new: list[Line]) -> dict[int, Verdict]:
    """Decisions made by a person, on other lines of the same material (a transcript was made later)."""
    if not verdicts:
        return {}
    out = {}
    for line in new:
        parts = [verdicts[x.n] for x in old if x.n in verdicts and x.cell_start < line.cell_end and line.cell_start < x.cell_end]
        same = bool(parts) and all(v.human and v.stage == parts[0].stage for v in parts)
        out[line.n] = Verdict(parts[0].stage, human=True, asked="check") if same else Verdict()
    return out


@dataclass
class Look:
    """Stills that speak for some lines."""

    lines: list[int]
    frames: list[int]


def _middles(start: int, end: int, count: int) -> list[int]:
    return [start + (end - start) * (2 * i + 1) // (2 * count) for i in range(count)]


def places_to_look(lines: list[Line], blocks: list[Block], params: dict[str, Any], clip: Clip, most: int) -> list[Look]:
    """What has to be seen before anything may be dropped, in up to `most` stills.

    Silence comes first, line by line, because only its pictures can tell what it is worth.
    Then the speech that would go, then the speech that is still open.
    """
    f = lambda seconds: seconds_to_frames(seconds, clip.rate)  # noqa: E731
    worth = f(params["min_drop_seconds"]) + f(params["handle_seconds"])
    silent: list[Line] = []
    speech: list[tuple[int, Look]] = []
    stretch: list[Block] = []
    for block in [*blocks, None]:
        if block is not None and block.stage != "keep":
            stretch.append(block)
            continue
        # Too short to be cut even as a whole: no picture could change that.
        if stretch and stretch[-1].end - stretch[0].start >= worth:
            for b in stretch:
                rows = lines[b.line_from - 1 : b.line_to]
                silent += [line for line in rows if line.kind == "silence"]
                said = [line for line in rows if line.kind == "speech"]
                if said and b.reason not in _TAKES:
                    start, end = said[0].start, said[-1].end
                    speech.append((b.stage != "drop", Look([line.n for line in said], _middles(start, end, 1 if end - start <= f(2) else 2))))
        stretch = []

    numbers = {line.n for line in silent}
    looks: list[Look] = []
    for line in longest_silences(silent, most, clip):
        alone = line.n - 1 not in numbers and line.n + 1 not in numbers
        looks.append(Look([line.n], _middles(line.start, line.end, 2 if alone and line.end - line.start > f(2) else 1)))
    while sum(len(look.frames) for look in looks) > most:
        next(look for look in looks if len(look.frames) > 1).frames.pop()
    for _, look in sorted(speech, key=lambda s: s[0]):
        if sum(len(x.frames) for x in looks) + len(look.frames) <= most:
            looks.append(look)
    return sorted(looks, key=lambda look: look.frames[0])


def apply_pictures(lines: list[Line], verdicts: dict[int, Verdict], looks: list[Look], seen: dict[int, list[dict[str, Any]]], params: dict[str, Any]) -> None:
    """Take the pictures into account, without letting on-screen text decide.

    `seen` holds what the model saw, by the position in `looks`. Good pictures save a line.
    Bad ones only speak against silence: words may be worth keeping whatever the camera shows.
    """
    silent = {line.n for line in lines if line.kind == "silence"}
    views = {n: seen[i] for i, look in enumerate(looks) if seen.get(i) for n in look.lines}
    # A silent line between two that were seen is judged by both of them.
    views |= {n: views[n - 1] + views[n + 1] for n in silent - views.keys() if {n - 1, n + 1} <= silent & views.keys()}
    best = {n: max(int(view["picture"]) for view in rows) for n, rows in views.items()}
    for n, rows in views.items():
        v = verdicts[n]
        v.picture, v.text_strength, v.what = best[n], max(int(view["text"]) for view in rows), short(str(rows[0].get("what") or ""), 40)
        if v.human:
            continue
        if v.stage == "drop":
            if best[n] >= (2 if n in silent or v.reason == "無音・待機" else 3) and (n in silent or v.reason not in _TAKES):
                v.stage, v.asked, v.note = "check", "drop", tr("画に価値がありそう")
        elif v.stage == "check" and not v.asked and n in silent:
            _judge_silence(v, len(rows) > 1 or any(m in silent and best.get(m) == 0 for m in (n - 1, n + 1)), params)


def _judge_silence(v: Verdict, confirmed: bool, params: dict[str, Any]) -> None:
    """Silence that the words left open. `confirmed`: more than one still says the same."""
    what = tr("（{0}）", v.what) if v.what else ""
    if (v.picture or 0) >= 2 and (v.text_strength or 0) >= 2:
        v.note = tr("テロップが強い画")
    elif (v.picture or 0) >= 2:
        v.stage, v.confidence, v.why, v.note = "keep", PICTURE_CONFIDENCE, tr("画が良い{0}", what), ""
    elif v.picture == 1:
        v.note = tr("地味だが使えそうな画") if v.note in ("", UNJUDGED) else v.note
    elif not confirmed:
        v.note = tr("画が使えない可能性")
    elif PICTURE_CONFIDENCE < params["min_confidence"]:
        v.note = tr("画だけの判断は確信度 {0}%", PICTURE_CONFIDENCE)
    else:
        v.stage, v.reason, v.confidence, v.why, v.note = "drop", NO_PICTURE, PICTURE_CONFIDENCE, tr("見た画が成立していない{0}", what), ""


def spare_unseen(lines: list[Line], verdicts: dict[int, Verdict]) -> dict[int, Verdict]:
    """Silence may be the most valuable shot. It only becomes a drop candidate once it was looked at."""
    out = {n: Verdict(**asdict(v)) for n, v in verdicts.items()}
    for line in lines:
        v = out[line.n]
        if v.stage == "drop" and line.kind == "silence" and v.picture is None and not v.human:
            v.stage, v.asked, v.note = "check", "drop", UNSEEN
    return out


def effective_ranges(blocks: list[Block], params: dict[str, Any], clip: Clip) -> list[tuple[int, int]]:
    """Real cut points. Handles are taken from the dropped side, so kept material gets margin.

    Neighbouring drop candidates are one stretch: the handles count from its two ends, however
    it is divided inside. A stretch that is all handle stays, one half with each neighbour.
    """
    handle = seconds_to_frames(params["handle_seconds"], clip.rate)
    out = [(block.start, block.end) for block in blocks]
    first = 0
    for stage, group in groupby(block.stage for block in blocks):
        after = first + sum(1 for _ in group)
        if stage == "drop":
            start, end = blocks[first].start, blocks[after - 1].end
            low = start + handle if first else start
            high = end - handle if after < len(blocks) else end
            if low > high:
                low = high = start if not first else end if after == len(blocks) else (start + end) // 2
            for i in range(first, after):
                out[i] = (min(max(out[i][0], low), high), min(max(out[i][1], low), high))
            if first:
                out[first - 1] = (out[first - 1][0], low)
            if after < len(blocks):
                out[after] = (high, out[after][1])
        first = after
    return out


def summary(blocks: list[Block], params: dict[str, Any], clip: Clip) -> dict[str, Any]:
    """Counts and lengths for the header, including the measures from the memo."""
    ranges = effective_ranges(blocks, params, clip)
    lengths = {stage: 0 for stage in STAGE_LABELS}
    for block, (a, b) in zip(blocks, ranges, strict=True):
        lengths[block.stage] += b - a
    total = max(1, clip.frames)
    return {
        "counts": {s: sum(1 for b in blocks if b.stage == s) for s in STAGE_LABELS},
        "lengths": {s: length_label(v, clip.rate) for s, v in lengths.items()},
        "shares": {s: round(v / total * 100, 1) for s, v in lengths.items()},
        "remaining": length_label(total - lengths["drop"], clip.rate),
        "remaining_frames": total - lengths["drop"],
        "shortened": round(lengths["drop"] / total * 100, 1),
        "restored": sum(1 for b in blocks if b.suggested == "drop" and b.human and b.stage != "drop"),
        "suggested_drops": sum(1 for b in blocks if b.suggested == "drop" and not b.note),
        "downgraded": sum(1 for b in blocks if b.suggested == "drop" and b.note),
        "confirmed": sum(1 for b in blocks if b.stage == "drop" and b.human),
        "too_much": lengths["drop"] / total > 0.6,
    }


def compare_with_edit(blocks: list[Block], params: dict[str, Any], clip: Clip, used: list[tuple[int, int]]) -> dict[str, Any]:
    """Check the sorting against an edit made by a person: did we drop anything they used?

    `used` are the source ranges of this clip in that timeline (frame offsets).
    """
    merged: list[list[int]] = []
    for a, b in sorted((max(0, a), min(b, clip.frames)) for a, b in used):
        if a >= b:
            continue
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    total = sum(b - a for a, b in merged)
    tolerance = seconds_to_frames(0.25, clip.rate)
    lost: list[dict[str, Any]] = []
    lost_frames = checked = 0
    for block, (a, b) in zip(blocks, effective_ranges(blocks, params, clip), strict=True):
        overlap = sum(max(0, min(b, d) - max(a, c)) for c, d in merged)
        if block.stage == "drop" and overlap > tolerance:
            lost.append({"id": block.id, "frames": overlap, "length": length_label(overlap, clip.rate)})
            lost_frames += overlap
        elif block.stage == "check" and overlap > tolerance:
            checked += overlap
    return {
        "used_ranges": len(merged),
        "used_length": length_label(total, clip.rate),
        "lost": lost,
        "lost_rate": round(lost_frames / total * 100, 1) if total else None,
        "in_check_rate": round(checked / total * 100, 1) if total else None,
    }
