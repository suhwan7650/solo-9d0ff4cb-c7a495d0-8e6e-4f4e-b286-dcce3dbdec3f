"""Tests for the UTC range mode of ``GET /api/state``.

Contract under test (the duty officer's short-fault review):

* ``GET /api/state?start=<utc>&end=<utc>`` switches to a narrow query over the
  half-open segment ``[start, end)`` (start included, end excluded); the
  plain parameter-less call keeps returning the original full state.
* ``start`` must be strictly before ``end``; bad timestamps / one-sided
  ranges are 422.
* A non-zero-width published window matches only on real positive overlap;
  a zero-width (point) window matches by ``start <= point < end``.
* Only alarms that *published with a frozen UTC window* are indexed -- early
  (accuracy-target) releases count immediately, 待核/pending do not.
* The returned window is the publication-time one: later backfills never move
  it; reset empties the index for the new round.
* The query uses the frozen-window index and never re-runs sample projection;
  the response reports how many alarms were actually inspected.
"""

from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app import store as store_module
from app.main import app
from app.store import DrillStore

UTC = timezone.utc


def dt(hh: int, mm: int, ss: int = 0) -> datetime:
    return datetime(2026, 12, 6, hh, mm, ss, tzinfo=UTC)


# ---------------------------------------------------------------------------
# Store-level helpers
# ---------------------------------------------------------------------------


def fresh_store(**kwargs) -> DrillStore:
    base = dict(initial_clock=dt(2, 0), drift_ppm=0.0, wait_cap_minutes=15.0)
    base.update(kwargs)
    return DrillStore(**base)


def publish_window(
    store: DrillStore,
    alarm_id: str,
    anchor: datetime,
    low: datetime,
    high: datetime,
    *,
    sample_id: str | None = None,
    advance_minutes: float = 15.0,
) -> DrillStore:
    """Add one aligned sample + alarm (same local anchor => zero projection
    shift with drift 0) and release at the cap.  The published window is then
    exactly ``[low, high]``."""
    store.add_sample(
        local_ts=anchor,
        utc_low=low,
        utc_high=high,
        sample_id=sample_id or f"S-{alarm_id}",
    )
    store.add_alarm(local_ts=anchor, alarm_id=alarm_id)
    store.advance(advance_minutes)
    return store


# ---------------------------------------------------------------------------
# Boundary semantics at the store level
# ---------------------------------------------------------------------------


def test_nonzero_window_requires_real_overlap_and_respects_half_open_ends():
    store = publish_window(
        fresh_store(), "W", dt(2, 0, 0), dt(2, 0, 0), dt(2, 0, 10)
    )

    def ids(qs: datetime, qe: datetime) -> list[str]:
        return [m["alarm_id"] for m in store.query_state_range(qs, qe)["matches"]]

    # Window [02:00:00, 02:00:10): touching the query start with its high
    # is not a real overlap.
    assert ids(dt(2, 0, 10), dt(2, 0, 20)) == []
    # Window low == query end -> excluded (end is exclusive).
    assert ids(dt(1, 59, 50), dt(2, 0, 0)) == []
    # Identical segment -> full overlap.
    assert ids(dt(2, 0, 0), dt(2, 0, 10)) == ["W"]
    # Interior overlap on both sides.
    assert ids(dt(2, 0, 5), dt(2, 0, 15)) == ["W"]
    # Overlap only near the window's low end.
    assert ids(dt(1, 59, 0), dt(2, 0, 5)) == ["W"]
    # Overlap only near the window's high end (window high == query end is
    # fine: the shared segment has positive length).
    assert ids(dt(2, 0, 5), dt(2, 0, 10)) == ["W"]


def test_zero_width_window_uses_point_membership_in_half_open_segment():
    store = publish_window(
        fresh_store(), "P", dt(2, 5, 0), dt(2, 5, 0), dt(2, 5, 0)
    )
    view = store.query_state_range(dt(2, 4), dt(2, 6))
    assert view["count"] == 1
    match = view["matches"][0]
    assert match["zero_width_window"] is True
    assert match["utc_window"]["width_seconds"] == 0.0

    def ids(qs: datetime, qe: datetime) -> list[str]:
        return [m["alarm_id"] for m in store.query_state_range(qs, qe)["matches"]]

    # Point exactly at the exclusive end -> out.
    assert ids(dt(2, 4, 0), dt(2, 5, 0)) == []
    # Point exactly at the inclusive start -> in.
    assert ids(dt(2, 5, 0), dt(2, 6, 0)) == ["P"]
    # Point strictly inside -> in.
    assert ids(dt(2, 4, 59), dt(2, 5, 1)) == ["P"]
    # Point just after the segment -> out.
    assert ids(dt(2, 5, 1), dt(2, 6, 0)) == []


def test_range_result_carries_frozen_publication_window():
    store = publish_window(
        fresh_store(), "W", dt(2, 12, 0), dt(2, 12, 0), dt(2, 12, 10)
    )
    result = store.query_state_range(dt(2, 11, 30), dt(2, 12, 30))
    match = result["matches"][0]
    assert match["alarm_id"] == "W"
    assert match["window_final"] is True
    assert match["status"] == "published"
    assert match["utc_window"]["low"] == "2026-12-06T02:12:00.000Z"
    assert match["utc_window"]["high"] == "2026-12-06T02:12:10.000Z"
    assert result["query"] == {
        "start": "2026-12-06T02:11:30.000Z",
        "end": "2026-12-06T02:12:30.000Z",
        "segment": "[start, end)",
        "start_inclusive": True,
        "end_inclusive": False,
    }


def test_backfill_after_publish_does_not_change_range_window():
    store = publish_window(
        fresh_store(), "W", dt(2, 12, 0), dt(2, 12, 0), dt(2, 12, 10)
    )
    before = store.query_state_range(dt(2, 11), dt(2, 13))["matches"][0]["utc_window"]
    # A much sharper / far-away backfill arrives after publication.
    store.add_sample(
        local_ts=dt(2, 11, 0),
        utc_low=dt(2, 11, 1),
        utc_high=dt(2, 11, 1),
        sample_id="BACKFILL",
    )
    after = store.query_state_range(dt(2, 11), dt(2, 13))["matches"][0]["utc_window"]
    assert after == before
    # The backfill's projected location is never an indexed window.
    far = store.query_state_range(dt(2, 11, 0), dt(2, 11, 2))
    assert far["matches"] == []
    # The alarm is recorded as ignoring the late sample.
    assert store.alarm_view("W")["ignored_after_publish"] == ["BACKFILL"]


def test_reset_clears_the_range_index_for_the_new_round():
    store = publish_window(
        fresh_store(), "W", dt(2, 12, 0), dt(2, 12, 0), dt(2, 12, 10)
    )
    assert store.query_state_range(dt(2, 11), dt(2, 13))["count"] == 1
    store.reset(initial_clock=dt(2, 0))
    result = store.query_state_range(dt(2, 11), dt(2, 13))
    assert result["count"] == 0
    assert result["indexed_windows"] == 0
    assert result["inspected_alarms"] == 0


def test_pending_alarm_is_not_queryable_until_it_publishes():
    store = fresh_store()
    # Pending with a live estimate window but no publication yet.
    store.add_sample(
        local_ts=dt(2, 12), utc_low=dt(2, 12), utc_high=dt(2, 12, 4),
        sample_id="S1",
    )
    store.add_alarm(local_ts=dt(2, 12), alarm_id="PENDING")
    assert store.query_state_range(dt(2, 11), dt(2, 13))["matches"] == []

    store.advance(15)
    assert store.alarm_view("PENDING")["status"] == "published"
    result = store.query_state_range(dt(2, 11), dt(2, 13))
    assert [m["alarm_id"] for m in result["matches"]] == ["PENDING"]


def test_unverified_alarm_without_window_is_never_indexed():
    store = fresh_store()
    store.add_alarm(local_ts=dt(2, 30), alarm_id="NO-SYNC")
    store.advance(20)
    view = store.alarm_view("NO-SYNC")
    assert view["status"] == "unverified"
    assert view["utc_window"] is None
    result = store.query_state_range(dt(0, 0), dt(3, 0))
    assert result["matches"] == []
    assert result["indexed_windows"] == 0


def test_early_target_publication_is_indexed_immediately():
    store = fresh_store(target_accuracy_seconds=1.0)
    store.add_alarm(local_ts=dt(2, 5), alarm_id="EARLY")
    store.add_sample(
        local_ts=dt(2, 5), utc_low=dt(2, 5), utc_high=dt(2, 5, 2),
        sample_id="S1",
    )
    view = store.alarm_view("EARLY")
    assert view["status"] == "published"
    assert view["published_at"] == "2026-12-06T02:00:00.000+00:00"
    result = store.query_state_range(dt(2, 4), dt(2, 6))
    assert [m["alarm_id"] for m in result["matches"]] == ["EARLY"]


def test_narrow_query_skips_historical_batches_and_reports_inspected_count():
    n_history = 200
    store = fresh_store()
    # One short window every 30s from 00:00 to ~01:39:30 -- a large batch
    # of unrelated historical alarms.  With drift 0 and aligned anchors each
    # alarm's frozen window stays exactly on its own slot.  Insert all
    # samples first so ingestion does not re-project the growing sample set
    # for every alarm.
    slots = [
        datetime(2026, 12, 6, 0, 0, tzinfo=UTC) + timedelta(seconds=30 * i)
        for i in range(n_history)
    ]
    for i, t in enumerate(slots):
        store.add_sample(
            local_ts=t, utc_low=t, utc_high=t + timedelta(seconds=5),
            sample_id=f"H-S{i:03d}",
        )
    fault = dt(2, 12)
    store.add_sample(
        local_ts=fault, utc_low=fault, utc_high=fault.replace(second=10),
        sample_id="F-S",
    )
    for i, t in enumerate(slots):
        store.add_alarm(local_ts=t, alarm_id=f"H{i:03d}")
    store.add_alarm(local_ts=fault, alarm_id="FAULT")
    store.advance(15)

    result = store.query_state_range(dt(2, 11, 30), dt(2, 12, 30))
    assert [m["alarm_id"] for m in result["matches"]] == ["FAULT"]
    assert result["indexed_windows"] == n_history + 1
    # Every indexed row is either leaf-checked or block-pruned.
    assert (
        result["inspected_alarms"] + result["skipped_alarms"]
        == result["indexed_windows"]
    )
    # The narrow segment only touches the boundary block (at most one block
    # of 16 records) instead of all 201 alarms.
    assert 1 <= result["inspected_alarms"] <= DrillStore.RANGE_INDEX_BLOCK
    assert result["skipped_alarms"] >= n_history - DrillStore.RANGE_INDEX_BLOCK
    # Sanity: a wide query over the whole day returns every window.
    wide = store.query_state_range(dt(0, 0), dt(3, 0))
    assert wide["count"] == n_history + 1


def test_range_query_never_reprojects_samples(monkeypatch):
    store = publish_window(
        fresh_store(), "W", dt(2, 12, 0), dt(2, 12, 0), dt(2, 12, 10)
    )

    def boom(*args, **kwargs):
        raise AssertionError("range query must not project samples")

    monkeypatch.setattr(store_module, "estimate_alarm", boom)
    result = store.query_state_range(dt(2, 11), dt(2, 13))
    assert result["count"] == 1


# ---------------------------------------------------------------------------
# HTTP API tests
# ---------------------------------------------------------------------------


@pytest.fixture()
def client():
    c = TestClient(app)
    c.post("/api/demo/reset", json={"drift_ppm": 0, "wait_cap_minutes": 15})
    yield c
    # Restore the application defaults on the shared singleton so other
    # modules (e.g. tests/test_api.py's drift-slack assertions) are not
    # affected by collection order in a single pytest session.
    c.post(
        "/api/demo/reset",
        json={"drift_ppm": 75, "wait_cap_minutes": 15},
    )


def _seed_fault_round(client: TestClient) -> None:
    client.post(
        "/api/alarms",
        json={"local_ts": "2026-12-06T10:12:00", "alarm_id": "FAULT-1"},
    )
    client.post(
        "/api/samples",
        json={
            "local_ts": "2026-12-06T10:12:00",
            "utc_low": "2026-12-06T02:12:00Z",
            "utc_high": "2026-12-06T02:12:10Z",
            "sample_id": "NTP-FAULT",
        },
    )
    r = client.post("/api/clock/advance", json={"minutes": 15})
    assert [a["alarm_id"] for a in r.json()["released"]] == ["FAULT-1"]


def test_plain_state_remains_the_full_payload(client):
    _seed_fault_round(client)
    r = client.get("/api/state")
    assert r.status_code == 200
    body = r.json()
    assert "mode" not in body
    assert set(["tick", "clock", "config", "alarms", "samples", "audit"]) <= set(body)
    assert [a["alarm_id"] for a in body["alarms"]] == ["FAULT-1"]
    # Full view still carries projections as before.
    assert body["samples"][0]["projections"][0]["alarm_id"] == "FAULT-1"


def test_api_range_query_returns_ids_and_frozen_windows(client):
    _seed_fault_round(client)
    r = client.get(
        "/api/state",
        params={"start": "2026-12-06T02:11:30Z", "end": "2026-12-06T02:12:30Z"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["mode"] == "utc_range"
    assert body["count"] == 1
    assert body["inspected_alarms"] >= 1
    hit = body["matches"][0]
    assert hit["alarm_id"] == "FAULT-1"
    assert hit["utc_window"]["low"] == "2026-12-06T02:12:00.000Z"
    assert hit["utc_window"]["high"] == "2026-12-06T02:12:10.000Z"
    # State-style alias carries the same hit list.
    assert body["alarms"] == body["matches"]
    assert body["alarms"][0]["alarm_id"] == "FAULT-1"
    # Additional natural-key aliases point at the same payload/counter.
    assert body["hits"] == body["matches"]
    assert body["inspected"] == body["inspected_alarms"]
    assert body["scanned_alarms"] == body["inspected_alarms"]
    assert body["checked_alarms"] == body["inspected_alarms"]


@pytest.mark.parametrize(
    "params",
    [
        {"start": "2026-12-06T02:12:10Z", "end": "2026-12-06T02:12:20Z"},
        {"start": "2026-12-06T01:59:50Z", "end": "2026-12-06T02:12:00Z"},
    ],
)
def test_api_range_boundary_exclusions(client, params):
    _seed_fault_round(client)
    r = client.get("/api/state", params=params)
    assert r.status_code == 200
    assert r.json()["matches"] == []


def test_api_range_accepts_utc_alias_names(client):
    _seed_fault_round(client)
    for params in (
        {"utc_start": "2026-12-06T02:11:30Z", "utc_end": "2026-12-06T02:12:30Z"},
        {"start_utc": "2026-12-06T02:11:30Z", "end_utc": "2026-12-06T02:12:30Z"},
        {"start_time": "2026-12-06T02:11:30Z", "end_time": "2026-12-06T02:12:30Z"},
        {"from": "2026-12-06T02:11:30Z", "to": "2026-12-06T02:12:30Z"},
        {"start": "2026-12-06T02:11:30", "end": "2026-12-06T02:12:30"},
    ):
        r = client.get("/api/state", params=params)
        assert r.status_code == 200, (params, r.text)
        assert [m["alarm_id"] for m in r.json()["matches"]] == ["FAULT-1"]


@pytest.mark.parametrize(
    "params,code",
    [
        ({"start": "not-a-time", "end": "2026-12-06T02:13:00Z"}, 422),
        ({"start": "2026-12-06T02:13:00Z", "end": "2026-12-06T02:10:00Z"}, 422),
        ({"start": "2026-12-06T02:12:00Z", "end": "2026-12-06T02:12:00Z"}, 422),
        ({"start": "2026-12-06T02:10:00Z"}, 422),
        ({"end": "2026-12-06T02:13:00Z"}, 422),
    ],
)
def test_api_range_rejects_bad_segments(client, params, code):
    r = client.get("/api/state", params=params)
    assert r.status_code == code


def test_api_backfill_then_requery_keeps_publication_window(client):
    _seed_fault_round(client)
    seg = {"start": "2026-12-06T02:11:00Z", "end": "2026-12-06T02:13:00Z"}
    first = client.get("/api/state", params=seg).json()["matches"][0]["utc_window"]

    # A sharper sample lands after publication.
    client.post(
        "/api/samples",
        json={
            "local_ts": "2026-12-06T10:11:00",
            "utc_low": "2026-12-06T02:11:01Z",
            "utc_high": "2026-12-06T02:11:01Z",
            "sample_id": "NTP-BACKFILL",
        },
    )
    again = client.get("/api/state", params=seg).json()
    assert again["count"] == 1
    assert again["matches"][0]["utc_window"] == first

    # The backfill's own location is not a queryable window.
    miss = client.get(
        "/api/state",
        params={"start": "2026-12-06T02:11:00Z", "end": "2026-12-06T02:11:02Z"},
    ).json()
    assert miss["matches"] == []


def test_api_reset_isolates_new_round_in_range_mode(client):
    _seed_fault_round(client)
    seg = {"start": "2026-12-06T02:11:30Z", "end": "2026-12-06T02:12:30Z"}
    assert client.get("/api/state", params=seg).json()["count"] == 1
    r = client.post("/api/demo/reset", json={})
    assert r.status_code == 200
    body = client.get("/api/state", params=seg).json()
    assert body["count"] == 0
    assert body["indexed_windows"] == 0
    assert body["inspected_alarms"] == 0


def test_openapi_documents_range_parameters(client):
    schema = client.get("/openapi.json").json()
    params = {
        p["name"]
        for p in schema["paths"]["/api/state"]["get"].get("parameters", [])
    }
    assert {"start", "end"} <= params
    docs = client.get("/docs")
    assert docs.status_code == 200
