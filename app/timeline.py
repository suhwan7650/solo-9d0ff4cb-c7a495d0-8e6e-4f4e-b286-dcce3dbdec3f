"""Core time-uncertainty model for the gateway time-sync alarm drill.

Only the standard library is used here.  FastAPI/pydantic live on top, so the
decision "what UTC instant did this alarm really happen at, and how sure are
we?" can be unit-tested without a web server.

Drill model
------------
* The gateway clock has lost time sync and keeps running on its own crystal.
* Every delivered alarm carries the *local* clock reading at which it fired.
* Sync samples ("对时样本") also carry a local reading, plus the UTC interval
  the true instant of that reading is believed to lie in.  A sample may be
  delivered late; its local reading is still the anchor -- lateness only
  affects when we can use it.
* The local clock is assumed monotone, with a bounded rate error of
  ``drift_ppm`` parts per million relative to true UTC.
* A sample taken at local L_s with true-UTC window [U_lo, U_hi] is projected to
  the alarm's local L_a: shift by the local delta D, widened on each end by
  |D| * r / (1 - r) seconds, where r = drift_ppm * 1e-6 (see
  :func:`project_sample_to_alarm` for the derivation).
* The alarm's UTC window is the intersection of all projected sample windows.
* With no non-empty intersection the alarm carries no time claim.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Iterable, Optional

UTC = timezone.utc


# ---------------------------------------------------------------------------
# Timestamp helpers
# ---------------------------------------------------------------------------


def parse_instant(value: str, *, offset_minutes: int | None = None) -> datetime:
    """Parse an ISO-8601 instant.

    An explicit UTC offset (``Z`` / ``+08:00``) wins.  A naive timestamp needs
    ``offset_minutes`` (fixed gateway-local offset) -- we never silently guess
    a timezone in this drill.
    """
    raw = value.strip()
    if raw.endswith(("Z", "z")):
        raw = raw[:-1] + "+00:00"
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        if offset_minutes is None:
            raise ValueError(
                f"timestamp {value!r} has no UTC offset and offset_minutes "
                "was not supplied"
            )
        dt = dt.replace(tzinfo=offset_minutes_to_tz(offset_minutes))
    return dt


def parse_utc(value: str) -> datetime:
    """Parse a UTC range endpoint; naive input is read as UTC."""
    dt = parse_instant(value, offset_minutes=0) if _is_naive(value) else parse_instant(value)
    return dt.astimezone(UTC)


def _is_naive(value: str) -> bool:
    raw = value.strip().rstrip("Zz")
    try:
        return datetime.fromisoformat(raw).tzinfo is None
    except ValueError:
        return False


def offset_minutes_to_tz(offset: float | int) -> timezone:
    if offset != int(offset):
        raise ValueError("local_offset_minutes must be a whole number")
    return timezone(timedelta(minutes=int(offset)))


def format_instant(dt: datetime) -> str:
    return dt.isoformat(timespec="milliseconds")


def format_utc(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="milliseconds").replace(
        "+00:00", "Z"
    )


def project_utc_window(
    low: datetime, high: datetime, delta: "timedelta", drift_ppm: float
) -> tuple[datetime, datetime]:
    """Shift a UTC window by ``delta`` and widen it for bounded clock drift.

    Derivation: let θ be the gateway clock offset with rate bound
    ``r = drift_ppm * 1e-6``.  The error in shifting a sample's true instant by
    the *local* delta D is ``E = -(θ(T_a) - θ(T_s))`` with
    ``|E| <= r|T_a - T_s| = r|D + E| <= r|D| + r|E|``, hence
    ``|E| <= r|D| / (1 - r)``.  This is the slack added to both ends.  ``r|D|``
    alone would understate it slightly; the factor keeps the bound honest.
    """
    if not 0 <= drift_ppm:
        raise ValueError("drift_ppm must be non-negative")
    rate = drift_ppm * 1e-6
    if rate >= 1:
        raise ValueError("drift_ppm must be below 1,000,000")
    slack = timedelta(seconds=abs(delta.total_seconds()) * rate / (1 - rate))
    return low + delta - slack, high + delta + slack


def stable_id(prefix: str, *parts: object) -> str:
    payload = json.dumps(parts, sort_keys=True, default=str).encode()
    return f"{prefix}-{hashlib.sha256(payload).hexdigest()[:10]}"


# ---------------------------------------------------------------------------
# Data records
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TimeSample:
    """One NTP/PTP sample that reached the gateway recorder.

    ``local_ts`` -- local clock reading at which the reply was stamped.

    ``utc_low``/``utc_high`` -- the true-UTC interval for that reading.  It can
    be a hard bound (e.g. "the upstream source says +/-2s") or a soft accuracy
    claim; the drill treats it as a hard bound.

    Lateness is not stored here: a sample submitted at virtual clock ``now``
    with a local reading in the past *is* a late sample.  Its anchor never
    moves; that is the drill's central point.
    """

    sample_id: str
    local_ts: datetime
    utc_low: datetime
    utc_high: datetime

    def validate(self) -> None:
        if self.utc_low > self.utc_high:
            raise ValueError(f"{self.sample_id}: utc_low is after utc_high")
        if self.utc_high - self.utc_low > timedelta(minutes=60):
            raise ValueError(
                f"{self.sample_id}: UTC window wider than 60 minutes is not a "
                "sync sample"
            )

    @property
    def width_seconds(self) -> float:
        return (self.utc_high - self.utc_low).total_seconds()


@dataclass(frozen=True)
class AlarmRecord:
    """An alarm as written into the gateway log.

    ``report_lag_minutes`` is informational: how stale the collector's poll
    made the record by the time we saw it.  The post-receipt waiting cap starts
    when the record reaches the drill, not at the event.
    """

    alarm_id: str
    local_ts: datetime
    report_lag_minutes: float = 0.0


@dataclass(frozen=True)
class TimeRange:
    """UTC half-open interval [low, high)."""

    low: datetime
    high: datetime

    def __post_init__(self) -> None:
        if self.low.tzinfo is None or self.high.tzinfo is None:
            raise ValueError("TimeRange endpoints must be timezone-aware")
        if self.low > self.high:
            raise ValueError("TimeRange low is after high")

    @property
    def width_seconds(self) -> float:
        return (self.high - self.low).total_seconds()

    @property
    def empty(self) -> bool:
        return self.low == self.high

    def intersect(self, other: "TimeRange") -> Optional["TimeRange"]:
        low = max(self.low, other.low)
        high = min(self.high, other.high)
        if low >= high:
            return None
        return TimeRange(low, high)


# ---------------------------------------------------------------------------
# Projection and intersection
# ---------------------------------------------------------------------------


def project_sample_to_alarm(
    sample: TimeSample, alarm: AlarmRecord, drift_ppm: float
) -> tuple[TimeRange, dict]:
    """Shift a sample's UTC window to the alarm's local reading and widen it.

    Both readings are on the same monotone gateway clock.  Moving from local
    L_s to local L_a shifts the true instant by D = L_a - L_s; the bounded
    clock rate error adds the widening computed by
    :func:`project_utc_window` to both ends, unconditionally (conservative for
    either sign of D).
    """
    delta = alarm.local_ts - sample.local_ts
    delta_s = delta.total_seconds()
    rate = drift_ppm * 1e-6
    lo, hi = project_utc_window(
        sample.utc_low, sample.utc_high, delta, drift_ppm
    )
    if rate >= 1:
        raise ValueError("drift_ppm must be below 1,000,000")
    slack = timedelta(seconds=abs(delta_s) * rate / (1 - rate))
    return TimeRange(lo, hi), {
        "sample_id": sample.sample_id,
        "local_delta_seconds": round(delta_s, 3),
        "drift_slack_seconds": round(slack.total_seconds(), 6),
        "projected_low_utc": format_utc(lo),
        "projected_high_utc": format_utc(hi),
    }


def intersect_ranges(ranges: Iterable[TimeRange]) -> Optional[TimeRange]:
    result: Optional[TimeRange] = None
    for rng in ranges:
        result = rng if result is None else result.intersect(rng)
        if result is None:
            return None
    return result


@dataclass
class Estimate:
    """What we can say about one alarm right now."""

    alarm_id: str
    alarm_local_ts: datetime
    window: Optional[TimeRange]  # UTC intersection, None => no claim
    usable_samples: list[str] = field(default_factory=list)
    rejected_samples: list[str] = field(default_factory=list)
    inconsistent: bool = False
    projections: list[dict] = field(default_factory=list)

    @property
    def accuracy_seconds(self) -> Optional[float]:
        """Half-width: the +/- claim a dispatcher can quote."""
        if self.window is None:
            return None
        return self.window.width_seconds / 2.0


def estimate_alarm(
    alarm: AlarmRecord, samples: Iterable[TimeSample], drift_ppm: float
) -> Estimate:
    """Project every sample to the alarm's local reading and intersect."""
    projected: list[TimeRange] = []
    usable: list[str] = []
    rejected: list[str] = []
    details: list[dict] = []

    for sample in samples:
        try:
            sample.validate()
        except ValueError:
            rejected.append(sample.sample_id)
            continue
        rng, dbg = project_sample_to_alarm(sample, alarm, drift_ppm)
        projected.append(rng)
        usable.append(sample.sample_id)
        details.append(dbg)

    window = intersect_ranges(projected)
    return Estimate(
        alarm_id=alarm.alarm_id,
        alarm_local_ts=alarm.local_ts,
        window=window,
        usable_samples=usable,
        rejected_samples=rejected,
        inconsistent=bool(projected) and window is None,
        projections=details,
    )
