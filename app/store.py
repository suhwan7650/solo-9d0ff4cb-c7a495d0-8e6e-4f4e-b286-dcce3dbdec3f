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
        self._audit(
            "alarm.publish",
            alarm_id=state.record.alarm_id,
            status=status,
            window=_window_view(window),
            reason=reason,
        )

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
