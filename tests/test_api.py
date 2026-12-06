"""End-to-end API tests through FastAPI's TestClient (no network needed)."""

from fastapi.testclient import TestClient
import pytest

from app.main import app


@pytest.fixture()
def client():
    c = TestClient(app)
    c.post("/api/demo/reset", json={})
    yield c
    c.post("/api/demo/reset", json={})


def test_docs_and_openapi_are_served(client):
    # TestClient follows the "/" -> "/docs" redirect by default.
    assert client.get("/").status_code == 200
    assert client.get("/docs").status_code == 200
    assert client.get("/healthz").json() == {"status": "ok"}
    paths = client.get("/openapi.json").json()["paths"]
    for path in (
        "/api/state",
        "/api/clock/advance",
        "/api/samples",
        "/api/alarms",
        "/api/alarms/{alarm_id}",
        "/api/demo/reset",
    ):
        assert path in paths


def test_source_loss_alarm_is_marked_unverified_at_the_cap(client):
    r = client.post(
        "/api/alarms", json={"local_ts": "2026-12-06T10:30:00", "alarm_id": "A1"}
    )
    assert r.status_code == 200
    alarm = r.json()["alarm"]
    assert alarm["status"] == "pending"
    assert alarm["status_label"] == "待发布"
    assert alarm["utc_window"] is None

    r = client.post("/api/clock/advance", json={"minutes": 14})
    assert r.json()["released"] == []
    assert client.get("/api/alarms/A1").json()["status"] == "pending"

    r = client.post("/api/clock/advance", json={"minutes": 1})
    assert [a["alarm_id"] for a in r.json()["released"]] == ["A1"]
    alarm = client.get("/api/alarms/A1").json()
    assert alarm["status"] == "unverified"
    assert alarm["status_label"] == "待核"
    assert alarm["utc_window"] is None
    assert alarm["utc_accuracy_seconds"] is None
    # Original local label was preserved verbatim.
    assert alarm["local_ts"].startswith("2026-12-06T10:30:00")
    assert alarm["time_basis"] == "gateway local time only; no usable UTC range"


def test_late_sample_narrows_the_published_window(client):
    client.post(
        "/api/alarms", json={"local_ts": "2026-12-06T10:12:00", "alarm_id": "A1"}
    )
    # The clock sits at 10:00 gateway time.  This sample is stamped 10:00
    # exactly but only reaches the collector now and again at 10:40; both
    # are anchored at their own local readings.
    r = client.post(
        "/api/samples",
        json={
            "local_ts": "2026-12-06T09:50:00",
            "utc_low": "2026-12-06T01:50:09Z",
            "utc_high": "2026-12-06T01:50:11Z",
            "sample_id": "NTP-A",
        },
    )
    assert r.status_code == 200
    assert r.json()["sample"]["late_by_seconds"] == 600.0

    client.post("/api/clock/advance", json={"minutes": 15})
    alarm = client.get("/api/alarms/A1").json()
    assert alarm["status"] == "published"
    window = alarm["utc_window"]
    # 10:09..10:11 UTC plus 75ppm drift across a 22-minute local delta.
    assert window["low"].startswith("2026-12-06T02:12:08")
    assert window["high"].startswith("2026-12-06T02:12:11")
    assert alarm["utc_accuracy_seconds"] == pytest.approx(
        window["width_seconds"] / 2.0
    )


def test_backfilled_sample_after_publication_is_ignored_for_the_label(client):
    client.post(
        "/api/samples",
        json={
            "local_ts": "2026-12-06T09:50:00",
            "utc_low": "2026-12-06T01:50:00Z",
            "utc_high": "2026-12-06T01:50:06Z",
            "sample_id": "NTP-A",
        },
    )
    client.post(
        "/api/alarms", json={"local_ts": "2026-12-06T10:12:00", "alarm_id": "A1"}
    )
    client.post("/api/clock/advance", json={"minutes": 15})
    before = client.get("/api/alarms/A1").json()
    assert before["status"] == "published"

    client.post(
        "/api/samples",
        json={
            "local_ts": "2026-12-06T10:11:00",
            "utc_low": "2026-12-06T02:11:01Z",
            "utc_high": "2026-12-06T02:11:01Z",
            "sample_id": "NTP-BETTER",
        },
    )
    after = client.get("/api/alarms/A1").json()
    assert after["utc_window"] == before["utc_window"]
    assert after["published_at"] == before["published_at"]
    assert after["ignored_after_publish"] == ["NTP-BETTER"]


def test_inconsistent_samples_release_as_unverified(client):
    client.post(
        "/api/samples",
        json={
            "local_ts": "2026-12-06T09:50:00",
            "utc_low": "2026-12-06T01:50:00Z",
            "utc_high": "2026-12-06T01:50:01Z",
            "sample_id": "S1",
        },
    )
    client.post(
        "/api/samples",
        json={
            "local_ts": "2026-12-06T09:50:00",
            "utc_low": "2026-12-06T01:55:00Z",
            "utc_high": "2026-12-06T01:55:01Z",
            "sample_id": "S2",
        },
    )
    client.post(
        "/api/alarms", json={"local_ts": "2026-12-06T10:12:00", "alarm_id": "A1"}
    )
    client.post("/api/clock/advance", json={"minutes": 15})
    alarm = client.get("/api/alarms/A1").json()
    assert alarm["status"] == "unverified"
    assert alarm["inconsistent_samples"] is True
    assert alarm["utc_window"] is None


def test_bad_input_is_rejected_with_clear_codes(client):
    assert client.post("/api/alarms", json={"local_ts": "nope"}).status_code == 422
    assert (
        client.post(
            "/api/samples",
            json={
                "local_ts": "2026-12-06T09:50:00",
                "utc_low": "2026-12-06T01:50:01Z",
                "utc_high": "2026-12-06T01:50:00Z",
            },
        ).status_code
        == 422
    )
    client.post(
        "/api/alarms", json={"local_ts": "2026-12-06T10:12:00", "alarm_id": "A1"}
    )
    assert (
        client.post(
            "/api/alarms", json={"local_ts": "2026-12-06T10:13:00", "alarm_id": "A1"}
        ).status_code
        == 409
    )
    assert client.get("/api/alarms/missing").status_code == 404
    assert client.post("/api/clock/advance", json={"minutes": -1}).status_code == 422


def test_reset_clears_state_and_keeps_new_config(client):
    client.post(
        "/api/alarms", json={"local_ts": "2026-12-06T10:12:00", "alarm_id": "A1"}
    )
    r = client.post("/api/demo/reset", json={"wait_cap_minutes": 5, "drift_ppm": 20})
    assert r.status_code == 200
    body = r.json()
    assert body["alarms"] == []
    assert body["samples"] == []
    assert body["config"]["wait_cap_minutes"] == 5
    assert body["config"]["drift_ppm"] == 20

    client.post(
        "/api/alarms", json={"local_ts": "2026-12-06T10:12:00", "alarm_id": "A2"}
    )
    released = client.post("/api/clock/advance", json={"minutes": 5}).json()["released"]
    assert [a["alarm_id"] for a in released] == ["A2"]
