"""Planning a digest: candidates, order, and cuts that add up to the wanted length.

The model names lines and an order. This module turns them into frame-exact cuts: speech is
never cut in the middle of a line, pauses around it are the elastic part, and the total is
fitted to the target. All numbers are frames of the source clip, whatever its rate.
"""

from __future__ import annotations

from bisect import bisect_left
from dataclasses import asdict, dataclass, field
from functools import lru_cache
from typing import Any

from .prompts import ROLES
from .resolve_api import Clip
from .timecode import Format, length_label, length_to_frames, seconds_to_frames
from .transcript import Line, clock

DEFAULTS: dict[str, Any] = {
    "seconds": 30.0,
    "cuts": 0,  # 0 = derived from the length
    "brief": "",
    "use_transcript": True,
    "use_vision": True,
    "crossfade_seconds": 0.27,
    "fade_out_seconds": 0.67,
    "audio": "auto",  # auto / keep / stereo
}


@dataclass
class Candidate:
    n: int
    kind: str  # speech / picture
    line_from: int
    line_to: int
    start: int  # what must be heard or seen
    end: int
    low: int  # how far the cut may grow without touching the neighbouring speech
    high: int
    role: str
    score: int
    reason: str
    text: str = ""
    picture: int | None = None
    text_strength: int | None = None
    what: str = ""


@dataclass
class Cut:
    id: str
    kind: str
    role: str
    reason: str
    text: str
    line_from: int
    line_to: int
    core_start: int
    core_end: int
    low: int
    high: int
    start: int
    end: int
    score: int = 3
    locked: bool = False
    notes: list[str] = field(default_factory=list)

    @property
    def length(self) -> int:
        return self.end - self.start


def default_cut_count(seconds: float) -> int:
    """About 4 seconds a cut for a short digest, slower for a long one (7 cuts in 30 s)."""
    average = 4.3 if seconds <= 60 else min(9.0, 4.3 + (seconds - 60) / 40)
    return max(2, min(60, round(seconds / average)))


def target_frames(seconds: float, fmt: Format, clip: Clip) -> int:
    """Wanted length in source frames. Exact when timeline and source share the frame rate."""
    in_timeline = length_to_frames(seconds, fmt.rate, fmt.drop)
    if fmt.rate == clip.rate:
        return in_timeline
    return round(in_timeline / fmt.rate.exact * clip.rate.exact)


# -- candidates -----------------------------------------------------------------------------


def limits(lines: list[Line], first: int, last: int, clip: Clip) -> tuple[int, int]:
    """Room around lines first..last up to the neighbouring speech."""
    low, high = 0, clip.frames
    for line in lines:
        if line.kind != "speech":
            continue
        if line.n < first:
            low = max(low, line.end)
        elif line.n > last:
            high = min(high, line.start)
            break
    return low, high


def speech_candidate(n: int, lines: list[Line], first: int, last: int, role: str, score: int, reason: str, clip: Clip) -> Candidate | None:
    """A candidate from a line range. Silence at its ends is not part of what must be heard."""
    picked = [line for line in lines[first - 1 : last] if line.kind == "speech"]
    if not picked:
        return None
    a, b = picked[0], picked[-1]
    low, high = limits(lines, a.n, b.n, clip)
    text = " ".join(line.text for line in picked)
    return Candidate(n, "speech", a.n, b.n, a.start, b.end, min(low, a.start), max(high, b.end), role, score, reason, text)


def picture_candidate(n: int, line: Line, middle: int, clip: Clip, *, score: int, reason: str) -> Candidate:
    """A moment without speech around a chosen frame."""
    half = seconds_to_frames(0.75, clip.rate)
    low, high = line.start, max(line.end, line.start + 1)
    middle = max(low, min(middle, high - 1))
    start = max(low, min(middle - half, high - 2 * half))
    return Candidate(n, "picture", line.n, line.n, start, min(high, max(start + 1, start + 2 * half)), low, high, "画", score, reason)


def read_picks(answer: Any, lines: list[Line], first: int, last: int, clip: Clip, start_number: int) -> list[Candidate]:
    """Validate what the model picked from the lines first..last."""
    out: list[Candidate] = []
    longest = seconds_to_frames(14, clip.rate)
    shortest = seconds_to_frames(0.8, clip.rate)
    for item in (answer.get("picks") if isinstance(answer, dict) else answer) or []:
        try:
            a, b = int(item["from"]), int(item.get("to") or item["from"])
            score = max(1, min(5, int(float(item.get("score") or 3))))
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
        a, b = max(first, min(a, b)), min(last, max(a, b))
        if a > b:
            continue
        role = item.get("role") if item.get("role") in ROLES else "話題"
        # A range that is too long keeps its beginning, line by line.
        while b > a and lines[b - 1].end - lines[a - 1].start > longest:
            b -= 1
        found = speech_candidate(start_number + len(out), lines, a, b, role, score, str(item.get("reason") or "")[:60], clip)
        if not found or found.end - found.start < shortest:
            continue
        if any(lines[n - 1].unreliable for n in range(found.line_from, found.line_to + 1)):
            found.score = max(1, found.score - 1)
            found.reason = f"{found.reason}（聞き取り不確か）"
        out.append(found)
    return out


def without_overlaps(candidates: list[Candidate]) -> list[Candidate]:
    """The better one wins when two candidates share lines."""
    kept: list[Candidate] = []
    for c in sorted(candidates, key=lambda c: (-c.score, c.start)):
        if all(c.end <= k.start or c.start >= k.end for k in kept):
            kept.append(c)
    kept.sort(key=lambda c: c.start)
    for n, c in enumerate(kept, 1):
        c.n = n
    return kept


def candidate_for_model(c: Candidate, clip: Clip, heard: bool = True) -> str:
    """`heard`: somebody listened, so that a picture without words is known to have none."""
    seconds = (c.end - c.start) / float(clip.rate.exact)
    text = (c.text if len(c.text) <= 90 else f"{c.text[:90]}…") if c.kind == "speech" else f"{'（語りなし）' if heard else ''}{c.what or '画'}"
    return f"{c.n}|{c.role}|{clock(c.start, clip)}|{seconds:.1f}秒|{c.score}|{text}"


def read_order(answer: Any, candidates: list[Candidate]) -> list[Candidate]:
    known = {c.n: c for c in candidates}
    out: list[Candidate] = []
    for item in (answer.get("order") if isinstance(answer, dict) else answer) or []:
        try:
            c = known.pop(int(item["c"]))
        except (KeyError, TypeError, ValueError):
            continue
        c.role = item.get("role") if item.get("role") in ROLES else c.role
        c.reason = str(item.get("why") or "")[:60] or c.reason
        out.append(c)
    return out


def simple_order(candidates: list[Candidate], count: int) -> list[Candidate]:
    """A usable order without the model: strongest candidates, in the order of the source."""
    best = sorted(candidates, key=lambda c: -c.score)[:count]
    return sorted(best, key=lambda c: c.start)


def evenly(candidates: list[Candidate], count: int) -> list[Candidate]:
    """A choice from the whole length of the source, when nothing says which ones are better."""
    count = min(count, len(candidates))
    return [candidates[(2 * i + 1) * len(candidates) // (2 * count)] for i in range(count)]


# -- fitting --------------------------------------------------------------------------------


@dataclass
class _Room:
    """How short and how long a cut may be, and its natural length."""

    lead: tuple[int, int, int]  # min, natural, max frames before the core
    tail: tuple[int, int, int]
    core: int

    @property
    def shortest(self) -> int:
        return self.lead[0] + self.core + self.tail[0]

    @property
    def natural(self) -> int:
        return self.lead[1] + self.core + self.tail[1]

    @property
    def longest(self) -> int:
        return self.lead[2] + self.core + self.tail[2]


_frames = lru_cache(maxsize=256)(seconds_to_frames)


def _room(cut: Cut, clip: Clip, low: int | None = None, high: int | None = None) -> _Room:
    if cut.locked:
        return _Room((0, 0, 0), (0, 0, 0), cut.length)
    before = max(0, cut.core_start - (cut.low if low is None else low))
    after = max(0, (cut.high if high is None else high) - cut.core_end)
    f = lambda seconds: _frames(seconds, clip.rate)  # noqa: E731
    if cut.kind == "picture":
        lead = (0, min(before, f(0.75)), min(before, f(2.25)))
        tail = (0, min(after, f(0.75)), min(after, f(2.25)))
    else:
        lead = (min(before, f(0.1)), min(before, f(0.2)), min(before, f(0.6)))
        tail = (min(after, f(0.15)), min(after, f(0.35)), min(after, f(1.5)))
    return _Room(lead, tail, cut.core_end - cut.core_start)


def _rooms(cuts: list[Cut], clip: Clip, fixed: frozenset[str] = frozenset()) -> list[_Room]:
    """The room of every cut among the others: no two of them may grow into the same frames.

    `fixed` names cuts that stay as they are now, in addition to the locked ones.
    """
    still = [cut.locked or cut.id in fixed for cut in cuts]
    spans = [(cut.start, cut.end) if s else (cut.core_start, cut.core_end) for cut, s in zip(cuts, still, strict=True)]
    alone = [_room(cut, clip) for cut in cuts]
    low, high = [cut.low for cut in cuts], [cut.high for cut in cuts]
    starts, ends = sorted((a, i) for i, (a, _) in enumerate(spans)), sorted((b, i) for i, (_, b) in enumerate(spans))
    pairs = set()  # (a cut, its neighbour to the right)
    for i, (start, end) in enumerate(spans):
        right, left = bisect_left(starts, (end, -1)), bisect_left(ends, (start + 1, -1))
        if right < len(cuts):
            pairs.add((i, starts[right][1]))
        if left:
            pairs.add((ends[left - 1][1], i))
    for i, j in pairs:
        end, start = spans[i][1], spans[j][0]
        tail, lead = 0 if still[i] else alone[i].tail[2], 0 if still[j] else alone[j].lead[2]
        if tail + lead > start - end:  # both want the space between them
            border = end + (start - end) * tail // (tail + lead)
            high[i], low[j] = min(high[i], border), max(low[j], border)
    return [_room(cut, clip, a, b) for cut, a, b in zip(cuts, low, high, strict=True)]


def _spread(amount: int, capacity: list[int]) -> list[int]:
    """Share an amount over cuts in proportion to their capacity, exact to the frame."""
    total = sum(capacity)
    amount = min(amount, total)
    if amount <= 0 or total == 0:
        return [0] * len(capacity)
    shares = [amount * c // total for c in capacity]
    order = sorted(range(len(capacity)), key=lambda i: -(amount * capacity[i] % total))
    for i in order * 2:
        if sum(shares) == amount:
            break
        if shares[i] < capacity[i]:
            shares[i] += 1
    return shares


def fit(cuts: list[Cut], target: int, clip: Clip) -> int:
    """Set start/end of every unlocked cut. Returns the frames still missing (+) or over (-)."""
    rooms = _rooms(cuts, clip)
    natural = sum(r.natural for r in rooms)
    if target >= natural:
        change = _spread(target - natural, [r.longest - r.natural for r in rooms])
    else:
        change = [-c for c in _spread(natural - target, [r.natural - r.shortest for r in rooms])]
    for cut, room, delta in zip(cuts, rooms, change, strict=True):
        if cut.locked:
            continue
        wanted = room.natural + delta - room.core
        lead = max(room.lead[0], min(room.lead[2], room.lead[1] + round(delta * 0.3)))
        tail = max(room.tail[0], min(room.tail[2], wanted - lead))
        lead = max(room.lead[0], min(room.lead[2], wanted - tail))
        cut.start, cut.end = cut.core_start - lead, cut.core_end + tail
    return target - sum(cut.length for cut in cuts)


def to_cut(c: Candidate, number: int) -> Cut:
    notes = []
    if (c.text_strength or 0) >= 2:
        notes.append("テロップが目立つ画です。文字を除いても使えるか確かめてください。")
    return Cut(f"c{number}", c.kind, c.role, c.reason, c.text or c.what, c.line_from, c.line_to, c.start, c.end, c.low, c.high, c.start, c.end, c.score, False, notes)


def make_plan(order: list[Candidate], pool: list[Candidate], target: int, clip: Clip, lines: list[Line]) -> tuple[list[Cut], list[str]]:
    """Cuts for the wanted length, from the model's order and the remaining candidates."""
    notes: list[str] = []
    chosen = list(order)
    unused = sorted((c for c in pool if c not in chosen), key=lambda c: -c.score)

    known: dict[int, tuple[Candidate, Cut, _Room]] = {}  # holds the candidate, so that its id stays its own

    def measured(c: Candidate) -> tuple[Candidate, Cut, _Room]:
        if id(c) not in known:
            cut = to_cut(c, 0)
            known[id(c)] = c, cut, _room(cut, clip)
        return known[id(c)]

    def alone(c: Candidate) -> _Room:
        """The room of a candidate without neighbours: never less than it has among others."""
        return measured(c)[2]

    def shortest(items: list[Candidate]) -> int:
        return sum(r.shortest for r in _rooms([measured(c)[1] for c in items], clip))

    def longest_of(items: list[Candidate]) -> int:
        return sum(r.longest for r in _rooms([measured(c)[1] for c in items], clip))

    # Too long: drop whole lines from the longest candidates first, then the weakest candidate.
    while len(chosen) > 1 and shortest(chosen) > target:
        longest = max(chosen, key=lambda c: c.end - c.start)
        shorter = _without_last_line(longest, lines, clip)
        if shorter and longest.end - longest.start > target // max(2, len(chosen)) * 1.4:
            chosen[chosen.index(longest)] = shorter
            continue
        inner = chosen[1:-1] or chosen
        weakest = min(inner, key=lambda c: (c.score, -(c.end - c.start)))
        chosen.remove(weakest)
        notes.append(f"長さに収まらないため、候補「{(weakest.text or weakest.what or weakest.reason)[:18]}」は入れていません。")
    # Too short: add candidates, as long as they fit. The opening and the closing cut stay.
    while unused and (have := longest_of(chosen)) < target:
        room = target - shortest(chosen)
        fitting = [c for c in unused if alone(c).shortest <= room]
        if not fitting:
            break
        close = (c for c in fitting if c.score >= fitting[0].score - 2 and have + alone(c).longest >= target)
        extra = next((c for c in close if longest_of([*chosen, c]) >= target), fitting[0])
        unused.remove(extra)
        earlier = [i for i, c in enumerate(chosen[:-1]) if c.start < extra.start]
        chosen.insert(max(earlier, key=lambda i: chosen[i].start, default=0) + 1, extra)
        notes.append("指定の長さに足りないため、強い候補を加えました。")
    # Still too short, and nothing fits any more: exchange one cut for a longer one.
    if unused and longest_of(chosen) < target:
        most = sum(alone(c).longest for c in chosen)
        swaps = [(new.score - old.score, i, k) for i, old in enumerate(chosen) for k, new in enumerate(unused) if most - alone(old).longest + alone(new).longest >= target]
        for _, i, k in sorted(swaps, key=lambda s: -s[0]):
            others = [*chosen[:i], unused[k], *chosen[i + 1 :]]
            if shortest(others) <= target <= longest_of(others):
                notes.append("指定の長さに合わせるため、候補を1つ入れ替えました。")
                chosen = others
                break
    cuts = [to_cut(c, n) for n, c in enumerate(chosen, 1)]
    missing = fit(cuts, target, clip)
    if missing > 0:
        notes.append(f"候補だけでは {length_label(missing, clip.rate)} 足りません。カットを足すか、長さを変えてください。")
    elif missing < 0:
        notes.append(f"指定より {length_label(-missing, clip.rate)} 長くなっています。カットを減らすか、長さを変えてください。")
    return cuts, list(dict.fromkeys(notes))


def _without_last_line(c: Candidate, lines: list[Line], clip: Clip) -> Candidate | None:
    if c.kind != "speech" or c.line_to <= c.line_from:
        return None
    shorter = speech_candidate(c.n, lines, c.line_from, c.line_to - 1, c.role, c.score, c.reason, clip)
    return shorter if shorter and shorter.line_to < c.line_to else None


# -- editing by the user ----------------------------------------------------------------------


def update_cuts(current: list[Cut], wanted: list[dict[str, Any]], clip: Clip) -> list[Cut]:
    """Apply the order, the trims and the roles set on the screen. Raises ValueError."""
    known = {cut.id: cut for cut in current}
    out: list[Cut] = []
    for row in wanted:
        cut = known.pop(str(row.get("id")), None)
        if cut is None:
            raise ValueError("計画にないカットが指定されました。画面を開き直してください。")
        start, end = int(row.get("start", cut.start)), int(row.get("end", cut.end))
        if not (0 <= start < end <= clip.frames):
            raise ValueError(f"素材の範囲を外れています（{cut.id}）。")
        if bool(row.get("locked", cut.locked)) != cut.locked:
            cut.locked = not cut.locked
        elif (start, end) != (cut.start, cut.end):
            cut.locked = True  # a trim by hand is a decision, "fit" must not undo it
        cut.start, cut.end = start, end
        if row.get("role") in ROLES:
            cut.role = row["role"]
        out.append(cut)
    return out


def new_cut(cuts: list[Cut], candidate: Candidate, clip: Clip) -> Cut:
    number = max((int(c.id[1:]) for c in cuts), default=0) + 1
    cut = to_cut(candidate, number)
    room = _rooms([*cuts, cut], clip, frozenset(c.id for c in cuts))[-1]
    cut.start, cut.end = cut.core_start - room.lead[1], cut.core_end + room.tail[1]
    return cut


def describe(cuts: list[Cut], target: int, clip: Clip, fmt: Format, start_tc: str) -> dict[str, Any]:
    """The plan for the screen, with timecodes and everything that deserves a second look."""
    from .builder import lay_out

    placed = lay_out(cuts, clip, fmt, start_tc)
    rows = []
    for i, (cut, place) in enumerate(zip(cuts, placed, strict=True)):
        warnings = list(cut.notes)
        if cut.start > cut.core_start or cut.end < cut.core_end:
            if cut.kind == "speech":
                warnings.append("発話の途中で切れる位置です。")
        if cut.start < cut.low or cut.end > cut.high:
            warnings.append("前後の別の発話が入る可能性があります。")
        if cut.length < seconds_to_frames(1.0, clip.rate):
            warnings.append("1秒より短いカットです。")
        if any(j != i and cut.start < o.end and o.start < cut.end for j, o in enumerate(cuts)):
            warnings.append("ほかのカットと同じ場所を使っています。")
        rows.append(
            {
                **asdict(cut),
                "notes": warnings,
                "length": length_label(cut.length, clip.rate),
                "source_in": clip.tc(cut.start),
                "source_out": clip.tc(cut.end),
                "record_in": place.tc_in,
                "share": cut.length,
            }
        )
    total = sum(cut.length for cut in cuts)
    return {
        "cuts": rows,
        "total": length_label(total, clip.rate),
        "total_frames": total,
        "target_frames": target,
        "difference": total - target,
        "difference_label": length_label(total - target, clip.rate),
        "end_tc": placed[-1].tc_out if placed else start_tc,
    }


def on_new_lines(cuts: list[Cut], lines: list[Line]) -> list[Cut]:
    """The same places, described by other lines (a transcript was made later)."""
    for cut in cuts:
        inside = [x for x in lines if x.cell_start < cut.core_end and cut.core_start < x.cell_end]
        if inside:
            cut.line_from, cut.line_to = inside[0].n, inside[-1].n
            cut.text = "".join(x.text for x in inside if x.start < cut.end and cut.start < x.end)
            cut.kind = "speech" if cut.text else cut.kind
    return cuts


def cuts_from_dicts(rows: list[dict[str, Any]]) -> list[Cut]:
    names = Cut.__dataclass_fields__
    return [Cut(**{k: v for k, v in row.items() if k in names}) for row in rows]
