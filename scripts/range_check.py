#!/usr/bin/env python3
"""HTTP verification for the ``GET /api/state`` UTC range mode.

Drives a running drill (start it with
``PYTHONPATH=... python -m uvicorn app.main:app --port 8000`` or
``docker compose up --build``) and checks, over real HTTP:

1. Cross-boundary overlap rules for non-zero-width and zero-width windows.
2. Backfill after publication never moves the window the range query returns.
3. Reset isolates the new round in range mode.
4. A narrow query over a large batch of historical alarms skips the batch
   via the frozen-window index; the actual number of inspected alarms is
   printed as ``RECORDED inspected_alarms=...`` and asserted to stay within
   one index block.

Standard library only.  Usage:

    python scripts/range_check.py [base_url] [history_count]

Exit code is non-zero if any promise fails.
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

BASE = sys.argv[1].rstrip("/") if len(sys.argv) > 1 else "http://127.0.0.1:8000"
HISTORY = int(sys.argv[2]) if len(sys.argv) > 2 else 120
UTC = timezone.utc


def call(method: str, path: str, body: dict | None = None, params: dict | None = None):
    url = BASE + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            raw = resp.read()
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode()
        raise SystemExit(f"{method} {path} -> {exc.code}: {detail}") from exc


def get_text(path: str) -> tuple[int, str]:
    req = urllib.request.Request(BASE + path)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode()


def get_range(start: str, end: str, **aliases) -> dict:
    params = {"start": start, "end": end, **aliases}
    status, body = call("GET", "/api/state", params=params)
    assert status == 200, status
    return body


def ids(body: dict) -> list[str]:
    return [m["alarm_id"] for m in body["matches"]]


def check(label: str, ok: bool, extra: str = "") -> None:
    print(("PASS " if ok else "FAIL ") + label + (f"  [{extra}]" if extra else ""))
    if not ok:
        raise SystemExit(1)


def z(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def main() -> None:
    print(f"range-mode verification against {BASE} (history={HISTORY})\n")

    status, docs_html = get_text("/docs")
    check("/docs served", status == 200 and "swagger" in docs_html.lower(),
          f"status={status}")
    status, schema = call("GET", "/openapi.json")
    param_names = {
        p["name"] for p in schema["paths"]["/api/state"]["get"].get("parameters", [])
    }
    check("/docs/OpenAPI documents start/end", {"start", "end"} <= param_names,
          f"params={sorted(param_names)}")
    call("POST", "/api/demo/reset", {"drift_ppm": 0, "wait_cap_minutes": 15})

    # ------------------------------------------------------------------
    # 1. Non-zero-width window: real overlap + half-open boundaries.
    # ------------------------------------------------------------------
    call("POST", "/api/alarms",
         {"local_ts": "2026-12-06T10:12:00", "alarm_id": "RANGE-A"})
    call("POST", "/api/samples", {
        "local_ts": "2026-12-06T10:12:00",
        "utc_low": "2026-12-06T02:12:00Z",
        "utc_high": "2026-12-06T02:12:10Z",
        "sample_id": "NTP-RANGE-A",
    })
    advanced = call("POST", "/api/clock/advance", {"minutes": 15})[1]
    check("RANGE-A released at cap",
          [a["alarm_id"] for a in advanced["released"]] == ["RANGE-A"])

    hit = get_range("2026-12-06T02:11:30Z", "2026-12-06T02:12:30Z")
    check("narrow segment hits RANGE-A", ids(hit) == ["RANGE-A"],
          f"inspected={hit['inspected_alarms']}")
    window = hit["matches"][0]["utc_window"]
    check("returned publication window exact",
          window["low"] == "2026-12-06T02:12:00.000Z"
          and window["high"] == "2026-12-06T02:12:10.000Z",
          f"{window['low']} ~ {window['high']}")

    check("touch at query start (window high == start) excluded",
          ids(get_range("2026-12-06T02:12:10Z", "2026-12-06T02:12:20Z")) == [])
    check("touch at query end (window low == end) excluded",
          ids(get_range("2026-12-06T01:59:50Z", "2026-12-06T02:12:00Z")) == [])
    check("segment ending exactly at window high still overlaps",
          ids(get_range("2026-12-06T02:12:05Z", "2026-12-06T02:12:10Z")) == ["RANGE-A"])

    # The 422 checks need the error path; the JSON helper turns HTTPError into
    # SystemExit, so use a direct urlopen helper here.
    def expect_422(params: dict, label: str) -> None:
        url = BASE + "/api/state?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url)
        try:
            urllib.request.urlopen(req, timeout=10)
        except urllib.error.HTTPError as exc:
            check(label, exc.code == 422, f"status={exc.code}")
            return
        check(label, False, "no error response")

    expect_422({"start": "2026-12-06T02:12:00Z", "end": "2026-12-06T02:12:00Z"},
               "start == end -> 422 (zero-width segment not allowed)")
    expect_422({"start": "2026-12-06T02:13:00Z", "end": "2026-12-06T02:10:00Z"},
               "start later than end -> 422")
    expect_422({"start": "not-a-time", "end": "2026-12-06T02:10:00Z"},
               "unparseable start -> 422")
    expect_422({"start": "2026-12-06T02:10:00Z"}, "one-sided range -> 422")

    # Alias families.
    for alias_params, label in (
        ({"utc_start": "2026-12-06T02:11:30Z", "utc_end": "2026-12-06T02:12:30Z"},
         "utc_start/utc_end aliases"),
        ({"from": "2026-12-06T02:11:30Z", "to": "2026-12-06T02:12:30Z"},
         "from/to aliases"),
    ):
        _, body = call("GET", "/api/state", params=alias_params)
        check(label, ids(body) == ["RANGE-A"])

    # ------------------------------------------------------------------
    # 2. Zero-width window: point membership in [start, end).
    # ------------------------------------------------------------------
    call("POST", "/api/demo/reset", {"drift_ppm": 0})
    call("POST", "/api/alarms",
         {"local_ts": "2026-12-06T10:05:00", "alarm_id": "POINT-A"})
    call("POST", "/api/samples", {
        "local_ts": "2026-12-06T10:05:00",
        "utc_low": "2026-12-06T02:05:00Z",
        "utc_high": "2026-12-06T02:05:00Z",
        "sample_id": "NTP-POINT",
    })
    call("POST", "/api/clock/advance", {"minutes": 15})
    check("point at exclusive end excluded",
          ids(get_range("2026-12-06T02:04:00Z", "2026-12-06T02:05:00Z")) == [])
    point_hit = get_range("2026-12-06T02:05:00Z", "2026-12-06T02:06:00Z")
    check("point at inclusive start included", ids(point_hit) == ["POINT-A"])
    check("point flagged zero_width_window",
          point_hit["matches"][0]["zero_width_window"] is True)
    check("point strictly inside included",
          ids(get_range("2026-12-06T02:04:59Z", "2026-12-06T02:05:01Z")) == ["POINT-A"])

    # ------------------------------------------------------------------
    # 3. Backfill after publication: re-query still uses the frozen window.
    # ------------------------------------------------------------------
    call("POST", "/api/demo/reset", {"drift_ppm": 0})
    call("POST", "/api/alarms",
         {"local_ts": "2026-12-06T10:12:00", "alarm_id": "BF-A"})
    call("POST", "/api/samples", {
        "local_ts": "2026-12-06T10:12:00",
        "utc_low": "2026-12-06T02:12:00Z",
        "utc_high": "2026-12-06T02:12:10Z",
        "sample_id": "NTP-BF-1",
    })
    call("POST", "/api/clock/advance", {"minutes": 15})
    seg = ("2026-12-06T02:11:00Z", "2026-12-06T02:13:00Z")
    frozen = get_range(*seg)["matches"][0]["utc_window"]

    call("POST", "/api/samples", {
        "local_ts": "2026-12-06T10:11:00",
        "utc_low": "2026-12-06T02:11:01Z",
        "utc_high": "2026-12-06T02:11:01Z",
        "sample_id": "NTP-BACKFILL",
    })
    requery = get_range(*seg)
    check("backfill re-query keeps one hit", ids(requery) == ["BF-A"])
    check("backfill does not move the published window",
          requery["matches"][0]["utc_window"] == frozen)
    check("backfill location is not queryable as a window",
          ids(get_range("2026-12-06T02:11:00Z", "2026-12-06T02:11:02Z")) == [])
    alarm_view = call("GET", "/api/alarms/BF-A")[1]
    check("backfill recorded as ignored after publish",
          alarm_view["ignored_after_publish"] == ["NTP-BACKFILL"])

    # ------------------------------------------------------------------
    # 4. Large historical batch + one narrow fault segment: index skip and
    #    the actual inspected-alarm count.
    # ------------------------------------------------------------------
    call("POST", "/api/demo/reset", {"drift_ppm": 0})
    epoch = datetime(2026, 12, 6, 0, 0, tzinfo=UTC)
    slots = [epoch + timedelta(seconds=50 * i) for i in range(HISTORY)]
    # Samples first (no alarms yet -> ingestion stays cheap).
    for i, t in enumerate(slots):
        call("POST", "/api/samples", {
            "local_ts": z(t),
            "utc_low": z(t),
            "utc_high": z(t + timedelta(seconds=5)),
            "sample_id": f"H-S{i:03d}",
        })
    fault_t = datetime(2026, 12, 6, 2, 12, 0, tzinfo=UTC)
    call("POST", "/api/samples", {
        "local_ts": z(fault_t),
        "utc_low": z(fault_t),
        "utc_high": z(fault_t + timedelta(seconds=10)),
        "sample_id": "F-S",
    })
    for i, t in enumerate(slots):
        call("POST", "/api/alarms", {"local_ts": z(t), "alarm_id": f"H{i:03d}"})
    call("POST", "/api/alarms", {"local_ts": z(fault_t), "alarm_id": "FAULT-R"})
    released = call("POST", "/api/clock/advance", {"minutes": 15})[1]["released"]
    check("all batch alarms released this round", len(released) == HISTORY + 1,
          f"released={len(released)}")

    narrow = get_range("2026-12-06T02:11:50Z", "2026-12-06T02:12:20Z")
    inspected = narrow["inspected_alarms"]
    skipped = narrow["skipped_alarms"]
    indexed = narrow["indexed_windows"]
    print(f"\nRECORDED narrow query (30s segment, {indexed} indexed windows): "
          f"count={narrow['count']} inspected_alarms={inspected} "
          f"skipped_alarms={skipped}\n")
    check("narrow query returns only the fault alarm",
          ids(narrow) == ["FAULT-R"], f"hits={ids(narrow)}")
    check("narrow query inspected at most one index block (16)",
          1 <= inspected <= 16, f"inspected={inspected}")
    check("most historical alarms were block-skipped",
          skipped >= HISTORY - 16, f"skipped={skipped}")
    check("inspected + skipped == indexed",
          inspected + skipped == indexed,
          f"{inspected}+{skipped} != {indexed}")

    wide = get_range("2026-12-06T00:00:00Z", "2026-12-06T03:00:00Z")
    check("wide query returns the whole round", wide["count"] == HISTORY + 1,
          f"count={wide['count']}")

    call("POST", "/api/demo/reset", {})
    after_reset = get_range("2026-12-06T02:11:50Z", "2026-12-06T02:12:20Z")
    check("after reset the range index is empty (new round only)",
          after_reset["count"] == 0 and after_reset["indexed_windows"] == 0
          and after_reset["inspected_alarms"] == 0)

    # Parameter-less full query still works.
    _, full = call("GET", "/api/state")
    check("parameter-less /api/state still returns full state",
          "alarms" in full and "samples" in full and "audit" in full
          and full["alarms"] == [])

    print("\nall range-mode promises held")


if __name__ == "__main__":
    main()
