"""State-machine tests: waiting cap, late samples, freezing, 待核."""

from datetime import datetime, timezone

import pytest

from app.store import DrillStore

UTC = timezone.utc


def dt(hh: int, mm: int, ss: int = 0) -> datetime:
    return datetime(2026, 12, 6, hh, mm, ss, tzinfo=UTC)


def make_store(**kwargs) -> DrillStore:
    base = dict(
        initial_clock=dt(2, 0),
        drift_ppm=75,
        wait_cap_minutes=15,
    )
    base.update(kwargs)
    return DrillStore(**base)


def test_alarm_without_samples_is_pending_then_unverified_at_cap():
    store = make_store()
    store.add_alarm(local_ts=dt(2, 12), alarm_id="A1")
    view = store.alarm_view("A1")
    assert view["status"] == "pending"
    assert view["status_label"] == "待发布"
    assert view["utc_window"] is None
    assert view["local_ts"].startswith("2026-12-06T02:12:00")

    assert store.advance(14.9) == []
    assert store.alarm_view("A1")["status"] == "pending"

    released = store.advance(0.2)
    assert [r["alarm_id"] for r in released] == ["A1"]
    view = store.alarm_view("A1")
    assert view["status"] == "unverified"
    assert view["status_label"] == "待核"
    assert view["utc_window"] is None
    assert view["utc_accuracy_seconds"] is None
    assert view["needs_manual_verification"] is True
    assert view["local_ts"] == "2026-12-06T02:12:00.000+00:00"
    assert "manual verification" in view["reason"]


def test_publish_at_cap_with_narrowed_window():
    store = make_store(drift_ppm=0)
    store.add_sample(local_ts=dt(2, 10), utc_low=dt(2, 10, 0), utc_high=dt(2, 10, 6))
    store.add_alarm(local_ts=dt(2, 12), alarm_id="A1")
    # Still pending before the cap: early publication is not allowed.
    assert store.alarm_view("A1")["status"] == "pending"
    # A backfilled sample with an older local reading arrives during the wait.
    store.add_sample(local_ts=dt(2, 5), utc_low=dt(2, 5, 3), utc_high=dt(2, 5, 5))
    released = store.advance(15)
    assert [r["status"] for r in released] == ["published"]
    view = store.alarm_view("A1")
    assert view["status"] == "published"
    assert view["utc_window"]["width_seconds"] == 2.0
    assert view["utc_accuracy_seconds"] == 1.0
    assert view["usable_sample_ids"] == ["sam-old", "sam-new"] or len(
        view["usable_sample_ids"]
    ) == 2


def test_published_label_is_frozen_against_later_samples():
    store = make_store()
    store.add_sample(local_ts=dt(2, 10), utc_low=dt(2, 10, 2), utc_high=dt(2, 10, 4))
    store.add_alarm(local_ts=dt(2, 12), alarm_id="A1")
    store.advance(16)
    before = store.alarm_view("A1")
    assert before["status"] == "published"
    # 120s baseline + 75ppm drift slack over the 120s local delta.
    assert before["utc_window"]["width_seconds"] == pytest.approx(2.018, abs=1e-6)

    # A sharper sample arrives after publication.  It must not rewrite the
    # label, but it must be visible in the audit trail.
    store.add_sample(local_ts=dt(2, 11), utc_low=dt(2, 11, 2), utc_high=dt(2, 11, 2))
    after = store.alarm_view("A1")
    assert after["status"] == "published"
    assert after["utc_window"] == before["utc_window"]
    assert after["published_at"] == before["published_at"]
    assert len(after["ignored_after_publish"]) == 1

    publish_events = [e for e in store.audit if e["event"] == "alarm.publish"]
    assert len(publish_events) == 1


def test_late_sample_arriving_inside_the_wait_still_counts():
    store = make_store(drift_ppm=0)
    store.add_alarm(local_ts=dt(2, 12), alarm_id="A1")
    # Clock is 02:00; sample is stamped 01:50 -> it is 10 minutes late.
    sample = store.add_sample(
        local_ts=dt(1, 50), utc_low=dt(1, 50, 9), utc_high=dt(1, 50, 11)
    )
    assert sample.late_by_seconds == 600.0
    store.advance(15)
    view = store.alarm_view("A1")
    assert view["status"] == "published"
    assert view["utc_window"]["width_seconds"] == 2.0


def test_inconsistent_samples_release_as_unverified_at_cap():
    store = make_store(drift_ppm=0)
    store.add_sample(local_ts=dt(2, 10), utc_low=dt(2, 10, 0), utc_high=dt(2, 10, 1))
    store.add_sample(local_ts=dt(2, 10), utc_low=dt(2, 10, 50), utc_high=dt(2, 10, 51))
    store.add_alarm(local_ts=dt(2, 12), alarm_id="A1")
    store.advance(16)
    view = store.alarm_view("A1")
    assert view["status"] == "unverified"
    assert view["inconsistent_samples"] is True

    publish = next(e for e in store.audit if e["event"] == "alarm.publish")
    assert publish["status"] == "unverified"
    assert publish["window"] is None


def test_report_lag_does_not_postpone_the_waiting_cap():
    store = make_store()
    store.add_alarm(local_ts=dt(2, 5), alarm_id="A1", report_lag_minutes=8)
    released = store.advance(15.1)
    assert [r["alarm_id"] for r in released] == ["A1"]
    view = store.alarm_view("A1")
    # Event reading still points at 02:05, not at the receipt time.
    assert view["local_ts"].startswith("2026-12-06T02:05:00")


def test_each_alarm_is_released_independently():
    store = make_store()
    store.add_alarm(local_ts=dt(2, 10), alarm_id="A1")
    store.advance(5)
    store.add_alarm(local_ts=dt(2, 15), alarm_id="A2")
    assert [r["alarm_id"] for r in store.advance(10)] == ["A1"]
    assert store.alarm_view("A1")["status"] == "unverified"
    assert store.alarm_view("A2")["status"] == "pending"
    assert [r["alarm_id"] for r in store.advance(5.5)] == ["A2"]


def test_duplicate_ids_are_rejected():
    store = make_store()
    store.add_alarm(local_ts=dt(2, 12), alarm_id="A1")
    with pytest.raises(ValueError, match="duplicate"):
        store.add_alarm(local_ts=dt(2, 13), alarm_id="A1")
    store.add_sample(
        local_ts=dt(2, 10), utc_low=dt(2, 10), utc_high=dt(2, 10, 1), sample_id="S1"
    )
    with pytest.raises(ValueError, match="duplicate"):
        store.add_sample(
            local_ts=dt(2, 10), utc_low=dt(2, 10), utc_high=dt(2, 10, 1),
            sample_id="S1",
        )


def test_invalid_sample_is_rejected_at_ingestion():
    store = make_store()
    with pytest.raises(ValueError, match="wider than"):
        store.add_sample(
            local_ts=dt(2, 10), utc_low=dt(2, 0), utc_high=dt(3, 30),
            sample_id="BAD",
        )
