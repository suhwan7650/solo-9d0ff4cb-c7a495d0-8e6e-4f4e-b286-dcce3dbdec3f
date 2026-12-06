"""Virtual-clock drill state machine built on :mod:`app.timeline`.

Rules implemented here
----------------------
* A record enters the drill at the current virtual clock.  From that instant
  the collector has ``wait_cap_minutes`` to publish.
* Until the cap, sync samples -- including samples stamped *before* the alarm
  and delivered late -- may keep narrowing (or invalidating) the UTC window.
* When the cap is reached the alarm must go out:
    - non-empty intersection  -> ``published`` with that UTC window
    - empty / no intersection -> ``unverified`` (待核), no numeric UTC claim
* Optionally (``target_accuracy_seconds``), the collector publishes *before*
  the cap once the window half-width is already within that target.  By
  default the target is unset, so every alarm waits out the cap.
* A published alarm's time label is frozen: its local reading is always kept,
  and its UTC window is never rewritten by later samples.  Later samples are
  recorded but flagged as ignored for that alarm.
"""

from __future__ import annotations

from bisect import bisect_left
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from threading import RLock
from typing import Optional

from .timeline import (
    AlarmRecord,
    Estimate,
    TimeRange,
    TimeSample,
    estimate_alarm,
    format_instant,
    format_utc,
    offset_minutes_to_tz,
    project_sample_to_alarm,
    stable_id,
)

UTC = timezone.utc

STATUS_LABEL = {
    "pending": "待发布",
    "published": "已发布",
    "unverified": "待核",
}


@dataclass
class AlarmState:
    record: AlarmRecord
    received_at: datetime
    estimate: Optional[Estimate] = None
    published_at: Optional[datetime] = None
    published_window: Optional[TimeRange] = None
    published_status: str = "pending"
    published_reason: str = ""
    ignored_after_publish: list[str] = field(default_factory=list)

    @property
    def published(self) -> bool:
        return self.published_at is not None


@dataclass
class SampleState:
    sample: TimeSample
    submitted_at: datetime

    @property
    def late_by_seconds(self) -> float:
        return max(0.0, (self.submitted_at - self.sample.local_ts).total_seconds())


class DrillStore:
    # Block size for the frozen-window interval index.  Blocks whose largest
    # window end is at/before the query start are skipped wholesale, so a
    # narrow query never has to touch the batch of unrelated historical
    # alarms that sit far before the fault segment.
    RANGE_INDEX_BLOCK = 16

    def __init__(
        self,
        *,
        initial_clock: datetime,
        drift_ppm: float = 75.0,
        wait_cap_minutes: float = 15.0,
        target_accuracy_seconds: Optional[float] = None,
        gateway_offset_minutes: int = 480,
    ) -> None:
        self.lock = RLock()
        self.drift_ppm = drift_ppm
        self.wait_cap_minutes = wait_cap_minutes
        self.target_accuracy_seconds = target_accuracy_seconds
        self.gateway_offset_minutes = gateway_offset_minutes
        self.reset(initial_clock=initial_clock)

    # -- lifecycle --------------------------------------------------------
    def reset(self, *, initial_clock: datetime) -> None:
        with self.lock:
            self.initial_clock = initial_clock
            self.clock = initial_clock
            self.alarms: dict[str, AlarmState] = {}
            self.samples: dict[str, SampleState] = {}
            self.audit: list[dict] = []
            self.tick = 0
            # Frozen publication-window index for GET /api/state range mode.
            # Positive-width rows are kept in non-decreasing ``low`` order with
            # a parallel ``_window_lows`` array (same indices) and one
            # max-``high`` entry per block; zero-width (point) windows live in
            # their own sorted parallel arrays because their match rule is
            # point-in-[start, end), not positive overlap.  Everything here is
            # derived solely from ``published_window`` -- range queries never
            # project samples.
            self._window_rows: list[tuple[datetime, datetime, str]] = []
            self._window_lows: list[datetime] = []
            self._window_block_max_high: list[datetime] = []
            self._point_rows: list[tuple[datetime, str]] = []
            self._point_times: list[datetime] = []
            self._audit("drill.reset", clock_utc=format_utc(self.clock))

    # -- clock ------------------------------------------------------------
    def advance(self, minutes: float) -> list[dict]:
        with self.lock:
            self.clock = self.clock + timedelta(minutes=minutes)
            self.tick += 1
            released = self._release_due()
            self._audit(
                "clock.advance",
                minutes=minutes,
                clock_utc=format_utc(self.clock),
                released=[r["alarm_id"] for r in released],
            )
            return released

    # -- ingestion --------------------------------------------------------
    def add_sample(
        self,
        *,
        local_ts: datetime,
        utc_low: datetime,
        utc_high: datetime,
        sample_id: Optional[str] = None,
    ) -> SampleState:
        with self.lock:
            sid = sample_id or stable_id(
                "sam",
                format_instant(local_ts),
                format_utc(utc_low),
                format_utc(utc_high),
            )
            if sid in self.samples:
                raise ValueError(f"duplicate sample_id {sid!r}")
            sample = TimeSample(
                sid,
                local_ts,
                utc_low.astimezone(UTC),
                utc_high.astimezone(UTC),
            )
            sample.validate()
            state = SampleState(sample=sample, submitted_at=self.clock)
            self.samples[sid] = state
            # Published labels are frozen; remember the arrival for the audit.
            for alarm in self.alarms.values():
                if alarm.published:
                    alarm.ignored_after_publish.append(sid)
            self._refresh_pending()
            self._audit(
                "sample.add",
                sample_id=sid,
                local=format_instant(local_ts),
                late_by_seconds=round(state.late_by_seconds, 3),
            )
            return state

    def add_alarm(
        self,
        *,
        local_ts: datetime,
        alarm_id: Optional[str] = None,
        report_lag_minutes: float = 0.0,
    ) -> AlarmState:
        with self.lock:
            aid = alarm_id or stable_id("alm", format_instant(local_ts))
            if aid in self.alarms:
                raise ValueError(f"duplicate alarm_id {aid!r}")
            state = AlarmState(
                record=AlarmRecord(aid, local_ts, report_lag_minutes),
                received_at=self.clock,
            )
            self.alarms[aid] = state
            self._refresh_one(state)
            self._audit(
                "alarm.add",
                alarm_id=aid,
                local=format_instant(local_ts),
                status=state.published_status,
            )
            return state

    # -- decision ---------------------------------------------------------
    def _current_estimate(self, state: AlarmState):
        return estimate_alarm(
            state.record, [s.sample for s in self.samples.values()], self.drift_ppm
        )

    def _refresh_one(self, state: AlarmState) -> None:
        if state.published:
            return
        est = self._current_estimate(state)
        state.estimate = est
        if (
            self.target_accuracy_seconds is not None
            and est.window is not None
            and est.accuracy_seconds is not None
            and est.accuracy_seconds <= self.target_accuracy_seconds
        ):
            self._publish(
                state,
                "published",
                est.window,
                "UTC window reached the configured accuracy target before the cap",
            )

    def _refresh_pending(self) -> None:
        for state in self.alarms.values():
            self._refresh_one(state)

    def _publish(
        self, state: AlarmState, status: str, window: Optional[TimeRange], reason: str
    ) -> None:
        state.published_at = self.clock
        state.published_status = status
        state.published_window = window
        state.published_reason = reason
        # The publication-time window is frozen and immediately queryable in
        # range mode -- whether publication happened at the cap or early via
        # the accuracy target.  待核 alarms carry no window and are not indexed.
        self._index_published_window(state)
        self._audit(
            "alarm.publish",
            alarm_id=state.record.alarm_id,
            status=status,
            window=_window_view(window),
            reason=reason,
        )

    # -- frozen-window index (UTC range queries) --------------------------
    def _index_published_window(self, state: AlarmState) -> None:
        window = state.published_window
        if state.published_status != "published" or window is None:
            return
        aid = state.record.alarm_id
        if window.low == window.high:
            pos = bisect_left(self._point_times, window.low)
            self._point_times.insert(pos, window.low)
            self._point_rows.insert(pos, (window.low, aid))
            return
        pos = bisect_left(self._window_lows, window.low)
        self._window_lows.insert(pos, window.low)
        self._window_rows.insert(pos, (window.low, window.high, aid))
        self._rebuild_window_block_max()

    def _rebuild_window_block_max(self) -> None:
        block = self.RANGE_INDEX_BLOCK
        self._window_block_max_high = [
            max(high for _, high, _ in self._window_rows[i : i + block])
            for i in range(0, len(self._window_rows), block)
        ]

    def query_state_range(self, start: datetime, end: datetime) -> dict:
        """Hit list for ``GET /api/state?start=...&end=...``.

        The query segment is the half-open UTC interval ``[start, end)``.
        A non-zero-width published window matches only when it has *actual*
        positive-length overlap with the segment (``w.low < end`` and
        ``w.high > start``); a zero-width window (a single UTC point) matches
        when the point itself falls in ``[start, end)``.

        The scan is driven by the frozen publication-window index: a bisect
        bounds the right side and block maxima let whole batches of windows
        that ended before ``start`` be skipped.  No sample is projected here --
        the returned windows are exactly the ones frozen at publication.
        """
        with self.lock:
            start = start.astimezone(UTC)
            end = end.astimezone(UTC)
            hits: list[AlarmState] = []
            inspected = 0
            skipped = 0

            # Non-zero-width windows: only rows with low < end can overlap.
            right = bisect_left(self._window_lows, end)
            block = self.RANGE_INDEX_BLOCK
            last_block = (right - 1) // block if right > 0 else -1
            for bi in range(0, last_block + 1):
                bstart = bi * block
                bend = min(bstart + block, len(self._window_rows), right)
                block_full_and_inside = (
                    bstart + block <= len(self._window_rows)
                    and bstart + block <= right
                )
                # Every window in this block ends at/before start -> no
                # positive overlap is possible (point windows are indexed
                # separately, so the start-inclusive boundary does not apply
                # here).
                if (
                    block_full_and_inside
                    and self._window_block_max_high[bi] <= start
                ):
                    skipped += bend - bstart
                    continue
                for i in range(bstart, bend):
                    low, high, aid = self._window_rows[i]
                    inspected += 1
                    if low < end and high > start:
                        state = self.alarms.get(aid)
                        if state is not None and state.published_window is not None:
                            hits.append(state)

            # Zero-width windows: direct bisect into [start, end).
            p_left = bisect_left(self._point_times, start)
            p_right = bisect_left(self._point_times, end)
            for i in range(p_left, p_right):
                _, aid = self._point_rows[i]
                inspected += 1
                state = self.alarms.get(aid)
                if state is not None and state.published_window is not None:
                    hits.append(state)

            hits.sort(
                key=lambda s: (s.published_window.low, s.record.alarm_id)
            )
            match_views = [self._range_match_view(state) for state in hits]
            indexed = len(self._window_rows) + len(self._point_rows)
            self._audit(
                "state.range_query",
                start_utc=format_utc(start),
                end_utc=format_utc(end),
                matches=[v["alarm_id"] for v in match_views],
                inspected_alarms=inspected,
                skipped_alarms=skipped,
                indexed_windows=indexed,
            )
            return {
                "mode": "utc_range",
                "query": {
                    "start": format_utc(start),
                    "end": format_utc(end),
                    "segment": "[start, end)",
                    "start_inclusive": True,
                    "end_inclusive": False,
                },
                "count": len(match_views),
                # The hit list under three natural keys; all reference the
                # same lightweight views built from frozen windows only.
                "matches": match_views,
                "hits": match_views,
                # State-style alias so callers can read the hit list the same
                # way they read the full /api/state payload.
                "alarms": match_views,
                # How many indexed alarm records had their match predicate
                # evaluated at leaf level; block-pruned batches are counted in
                # skipped_alarms instead.  The short keys are aliases for the
                # same instrumentation counter.
                "inspected_alarms": inspected,
                "inspected": inspected,
                "scanned_alarms": inspected,
                "checked_alarms": inspected,
                "skipped_alarms": skipped,
                "indexed_windows": indexed,
            }

    def _range_match_view(self, state: AlarmState) -> dict:
        window = state.published_window
        assert window is not None
        is_point = window.low == window.high
        return {
            "alarm_id": state.record.alarm_id,
            "status": state.published_status,
            "status_label": STATUS_LABEL[state.published_status],
            "local_ts": format_instant(state.record.local_ts),
            "local_ts_precision": "original gateway clock reading, unadjusted",
            "received_at": format_instant(state.received_at),
            "published_at": (
                format_instant(state.published_at) if state.published_at else None
            ),
            # The window frozen when the alarm was published -- backfills can
            # never move it.
            "utc_window": _window_view(window),
            "window_final": True,
            "zero_width_window": is_point,
            "match_rule": (
                "zero-width point tested with start <= point < end"
                if is_point
                else "positive-length overlap with [start, end)"
            ),
        }

    def _release_due(self) -> list[dict]:
        """Publish every alarm whose post-receipt waiting cap has elapsed."""
        released = []
        cap = timedelta(minutes=self.wait_cap_minutes)
        for state in self.alarms.values():
            if state.published:
                continue
            if self.clock < state.received_at + cap:
                continue
            est = self._current_estimate(state)
            state.estimate = est
            if est.window is None:
                reason = (
                    "waiting cap reached; sync samples are inconsistent, "
                    "kept original local time and flagged for manual verification"
                    if est.inconsistent
                    else "waiting cap reached without a usable sync sample, "
                    "kept original local time and flagged for manual verification"
                )
                self._publish(state, "unverified", None, reason)
            else:
                self._publish(
                    state,
                    "published",
                    est.window,
                    "waiting cap reached; published at the achievable accuracy",
                )
            released.append(self._publish_view(state))
        return released

    def _publish_view(self, state: AlarmState) -> dict:
        return {
            "alarm_id": state.record.alarm_id,
            "status": state.published_status,
            "status_label": STATUS_LABEL[state.published_status],
            "local_ts": format_instant(state.record.local_ts),
            "utc_window": _window_view(state.published_window),
            "reason": state.published_reason,
        }

    # -- views ------------------------------------------------------------
    def gateway_clock(self) -> datetime:
        return self.clock.astimezone(offset_minutes_to_tz(self.gateway_offset_minutes))

    def state_view(self) -> dict:
        with self.lock:
            return {
                "tick": self.tick,
                "clock": {
                    "utc": format_utc(self.clock),
                    "gateway": format_instant(self.gateway_clock()),
                },
                "config": {
                    "drift_ppm": self.drift_ppm,
                    "wait_cap_minutes": self.wait_cap_minutes,
                    "target_accuracy_seconds": self.target_accuracy_seconds,
                    "gateway_offset_minutes": self.gateway_offset_minutes,
                },
                "alarms": [self._alarm_view(a) for a in self._sorted_alarms()],
                "samples": [
                    self._sample_view(s)
                    for s in sorted(
                        self.samples.values(), key=lambda x: x.sample.local_ts
                    )
                ],
                "audit": self.audit[-25:],
            }

    def alarm_view(self, alarm_id: str) -> Optional[dict]:
        with self.lock:
            state = self.alarms.get(alarm_id)
            return self._alarm_view(state) if state else None

    def sample_view(self, sample: TimeSample) -> dict:
        with self.lock:
            state = self.samples[sample.sample_id]
            return self._sample_view(state)

    def _sorted_alarms(self) -> list[AlarmState]:
        return sorted(
            self.alarms.values(),
            key=lambda s: (s.record.local_ts, s.record.alarm_id),
        )

    def _alarm_view(self, state: AlarmState) -> dict:
        est = state.estimate
        review = None
        if state.published:
            window = state.published_window
            status = state.published_status
            reason = state.published_reason
            accuracy = (window.width_seconds / 2.0) if window else None
            # What the samples available *now* would say.  Reported for review
            # only: it must never be mistaken for the published label.
            review = self._current_estimate(state).window
        else:
            window = est.window if est else None
            status = "pending"
            reason = "waiting for backfill sync samples until the waiting cap"
            accuracy = est.accuracy_seconds if est else None
        return {
            "alarm_id": state.record.alarm_id,
            "status": status,
            "status_label": STATUS_LABEL[status],
            # The original gateway-local reading always survives -- including
            # for 待核 alarms and alarms published with a coarse window.
            "local_ts": format_instant(state.record.local_ts),
            "local_ts_precision": "original gateway clock reading, unadjusted",
            "utc_window": _window_view(window),
            "window_final": state.published,
            "review_utc_window": _window_view(review),
            "utc_accuracy_seconds": (
                round(accuracy, 3) if accuracy is not None else None
            ),
            "time_basis": (
                "gateway local time + UTC window derived from sync samples"
                if window
                else "gateway local time only; no usable UTC range"
            ),
            "received_at": format_instant(state.received_at),
            "deadline": format_instant(
                state.received_at + timedelta(minutes=self.wait_cap_minutes)
            ),
            "published_at": (
                format_instant(state.published_at) if state.published_at else None
            ),
            "report_lag_minutes": state.record.report_lag_minutes,
            "wait_cap_minutes": self.wait_cap_minutes,
            "needs_manual_verification": state.published and window is None,
            "reason": reason,
            "usable_sample_ids": est.usable_samples if est else [],
            "rejected_sample_ids": est.rejected_samples if est else [],
            "inconsistent_samples": est.inconsistent if est else False,
            "ignored_after_publish": list(state.ignored_after_publish),
        }

    def _sample_view(self, state: SampleState) -> dict:
        s = state.sample
        projections = []
        for alarm in self._sorted_alarms():
            _, dbg = project_sample_to_alarm(s, alarm.record, self.drift_ppm)
            projections.append({"alarm_id": alarm.record.alarm_id, **dbg})
        return {
            "sample_id": s.sample_id,
            "local_ts": format_instant(s.local_ts),
            "utc_range": _window_view(TimeRange(s.utc_low, s.utc_high)),
            "submitted_at": format_instant(state.submitted_at),
            "late_by_seconds": round(state.late_by_seconds, 3),
            "projections": projections,
        }

    def _audit(self, event: str, **details: object) -> None:
        self.audit.append({"event": event, "tick": self.tick, **details})


def _window_view(window: Optional[TimeRange]) -> Optional[dict]:
    if window is None:
        return None
    return {
        "low": format_utc(window.low),
        "high": format_utc(window.high),
        "width_seconds": round(window.width_seconds, 3),
        "half_width_seconds": round(window.width_seconds / 2.0, 3),
    }
