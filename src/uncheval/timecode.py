"""Frame-rate, timecode and picture-format arithmetic.

Nothing in here knows about a particular project. Every rate, size and scan type comes
from the clip, the project or the user at the moment it is needed.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from fractions import Fraction
from typing import Any

from .i18n import tr

_NTSC = Fraction(1000, 1001)
_TC = re.compile(r"^\s*(-?)(\d{1,3}):(\d{1,2}):(\d{1,2})([:;.,])(\d{1,3})\s*$")

#: Rates offered for a new timeline.
STANDARD_RATES = ("23.976", "24", "25", "29.97", "30", "47.952", "48", "50", "59.94", "60", "100", "119.88", "120")


@dataclass(frozen=True)
class Rate:
    """A frame rate as the timecode base (24, 25, 30 ...) plus the 1000/1001 flag."""

    nominal: int
    ntsc: bool = False
    #: Only set for clips with an odd rate (variable-frame-rate phone footage and the like).
    odd: Fraction | None = None

    @property
    def exact(self) -> Fraction:
        if self.odd is not None:
            return self.odd
        return Fraction(self.nominal) * (_NTSC if self.ntsc else 1)

    @property
    def is_whole(self) -> bool:
        """Whether a second has a whole number of frames, as at 24 or 25 fps and not at 23.976 or 29.97."""
        return self.exact.denominator == 1

    @property
    def is_standard(self) -> bool:
        return self.odd is None and self.label in STANDARD_RATES

    @property
    def label(self) -> str:
        if self.odd is not None:
            return f"{float(self.odd):.3f}".rstrip("0").rstrip(".")
        if not self.ntsc:
            return str(self.nominal)
        return f"{float(self.exact):.{3 if self.nominal in (24, 48, 96) else 2}f}"

    @property
    def supports_drop(self) -> bool:
        return self.ntsc and self.nominal % 30 == 0

    @property
    def dropped_per_minute(self) -> int:
        return self.nominal // 15 if self.supports_drop else 0

    def __float__(self) -> float:
        return float(self.exact)

    def doubled(self) -> Rate:
        return Rate(self.nominal * 2, self.ntsc, self.odd * 2 if self.odd is not None else None)

    def halved(self) -> Rate:
        return Rate(self.nominal // 2, self.ntsc, self.odd / 2 if self.odd is not None else None)

    @classmethod
    def parse(cls, value: Any) -> Rate:
        """Accept 29.97, "29.97 DF", "23.98", 25, "59.940" ... Raises ValueError otherwise."""
        match = re.search(r"\d+(?:[.,]\d+)?", str(value if value is not None else ""))
        if not match:
            raise ValueError(tr("フレームレートを読み取れません: {0!r}", value))
        number = float(match.group(0).replace(",", "."))
        if not 1 <= number <= 1000:
            raise ValueError(tr("フレームレートが範囲外です: {0!r}", value))
        nearest = round(number)
        if abs(number - nearest) < 0.006:
            return cls(nearest)
        nominal = round(number * 1.001)
        if abs(float(Fraction(nominal) * _NTSC) - number) < 0.012:
            return cls(nominal, True)
        odd = Fraction(number).limit_denominator(1001)
        return cls(-(-odd.numerator // odd.denominator), False, odd)

    def nearest_standard(self) -> Rate:
        if self.is_standard:
            return self
        return min((Rate.parse(r) for r in STANDARD_RATES), key=lambda r: abs(float(r) - float(self)))


def day_frames(rate: Rate, drop: bool = False) -> int:
    """How many frames a timecode counts before it starts again at zero."""
    return 86400 * rate.nominal - (rate.dropped_per_minute * 1296 if drop else 0)


def frames_to_tc(frame: int, rate: Rate, drop: bool = False) -> str:
    """Frame number to timecode. Drop-frame uses ';' before the frames, as Resolve does.

    A timecode is a time of day: after 23:59:59 it starts again at zero.
    """
    sign = "-" if frame < 0 else ""
    drop = drop and rate.supports_drop
    frame = abs(int(frame)) % day_frames(rate, drop)
    if drop:
        d = rate.dropped_per_minute
        per_minute = rate.nominal * 60 - d
        per_ten = per_minute * 10 + d
        tens, rest = divmod(frame, per_ten)
        frame += d * 9 * tens
        if rest >= rate.nominal * 60:
            frame += d * ((rest - rate.nominal * 60) // per_minute + 1)
    seconds, frames = divmod(frame, rate.nominal)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    width = 3 if rate.nominal > 100 else 2
    return f"{sign}{hours:02d}:{minutes:02d}:{seconds:02d}{';' if drop else ':'}{frames:0{width}d}"


def tc_to_frames(tc: str, rate: Rate, drop: bool | None = None) -> int:
    """Timecode to frame number. `drop=None` decides from the separator (';' means drop-frame)."""
    match = _TC.match(str(tc or ""))
    if not match:
        raise ValueError(tr("タイムコードを読み取れません: {0!r}", tc))
    sign, hh, mm, ss, sep, ff = match.groups()
    hours, minutes, seconds, frames = int(hh), int(mm), int(ss), int(ff)
    if minutes > 59 or seconds > 59 or frames >= rate.nominal:
        raise ValueError(tr("このフレームレート（{0}）には無いタイムコードです: {1}", rate.label, tc))
    drop = (sep in ";,") if drop is None else drop
    total = (hours * 3600 + minutes * 60 + seconds) * rate.nominal + frames
    if drop and rate.supports_drop:
        all_minutes = hours * 60 + minutes
        total -= rate.dropped_per_minute * (all_minutes - all_minutes // 10)
    return -total if sign else total


def read_tc(tc: Any, rate: Rate, drop: bool) -> int:
    """A timecode from a model. They mix up ':' and ';', so the material or the timeline decides which one is meant."""
    return tc_to_frames(re.sub(r"[;.,](\d+)\s*$", r":\1", str(tc)), rate, drop)


def seconds_to_frames(seconds: float, rate: Rate) -> int:
    """Real time to the nearest frame."""
    return round(Fraction(seconds).limit_denominator(1_000_000) * rate.exact)


def length_to_frames(seconds: float, rate: Rate, drop: bool = False) -> int:
    """A programme length ("30 秒") to frames, counted in timecode as editors do.

    30 s at 29.97 DF is 900 frames (00:00:30;00), not 899.
    """
    whole = int(seconds)
    part = round((seconds - whole) * rate.nominal)
    if part >= rate.nominal:
        whole, part = whole + 1, 0
    total = whole * rate.nominal + part
    if drop and rate.supports_drop:
        minutes = whole // 60
        total -= rate.dropped_per_minute * (minutes - minutes // 10)
    return total


def frames_to_seconds(frames: float, rate: Rate) -> float:
    return float(Fraction(frames) / rate.exact)


def length_label(frames: int, rate: Rate) -> str:
    """Length as written in scripts: 4"12 is 4 seconds 12 frames, 1'04"12 adds minutes.

    Colons are left to timecodes, so that a length can never be read as a position.
    """
    seconds, rest = divmod(abs(int(frames)), rate.nominal)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    head = f"{hours}:{minutes:02d}'" if hours else f"{minutes}'" if minutes else ""
    return f"{'-' if frames < 0 else ''}{head}{seconds:{'02d' if head else 'd'}}\"{rest:02d}"


def length_words(frames: int, rate: Rate) -> str:
    """Length in words, for a language model."""
    minutes, seconds = divmod(round(frames / float(rate.exact)), 60)
    return tr("{0}分{1}秒", minutes, seconds) if minutes else tr("{0}秒", seconds)


@dataclass(frozen=True)
class Format:
    """Picture and timecode format of a clip or a timeline."""

    rate: Rate
    width: int
    height: int
    interlaced: bool = False
    drop: bool = False
    field_order: str = "upper"

    @property
    def count_rate(self) -> Rate:
        """The unit Resolve counts timeline positions in: fields for interlaced timelines."""
        return self.rate.doubled() if self.interlaced else self.rate

    @property
    def scan_label(self) -> str:
        rate = self.count_rate if self.interlaced else self.rate
        return f"{rate.label}{'i' if self.interlaced else 'p'}"

    @property
    def label(self) -> str:
        drop = (" DF" if self.drop else " NDF") if self.rate.supports_drop else ""
        return f"{self.width}×{self.height} {self.scan_label}{drop}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "fps": self.rate.label,
            "width": self.width,
            "height": self.height,
            "interlaced": self.interlaced,
            "drop": self.drop,
            "field_order": self.field_order,
            "label": self.label,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Format:
        """Validate a format that came from the screen or from a saved job."""
        rate = Rate.parse(data.get("fps"))
        if not rate.is_standard:
            raise ValueError(tr("タイムラインに使えないフレームレートです: {0}", rate.label))
        width, height = int(data.get("width") or 0), int(data.get("height") or 0)
        if not (16 <= width <= 16384 and 16 <= height <= 16384) or width % 2 or height % 2:
            raise ValueError(tr("解像度が正しくありません: {0}×{1}", width, height))
        interlaced = bool(data.get("interlaced"))
        if interlaced and rate.nominal > 30:
            raise ValueError(tr("インターレースは 30fps 以下のフレームレートで指定してください（59.94i は 29.97 を選びます）"))
        return cls(
            rate=rate,
            width=width,
            height=height,
            interlaced=interlaced,
            drop=bool(data.get("drop")) and rate.supports_drop,
            field_order="lower" if data.get("field_order") == "lower" else "upper",
        )


def parse_resolution(value: Any) -> tuple[int, int] | None:
    match = re.match(r"\s*(\d+)\s*[xX×]\s*(\d+)", str(value or ""))
    return (int(match.group(1)), int(match.group(2))) if match else None
