'''
Copyright 2019-Present The OpenUBA Platform Authors
incremental wazuh sync tests (no wazuh / elasticsearch / database required)
'''

from datetime import datetime, timezone
from unittest.mock import MagicMock

from core.services.wazuh_sync import (
    FileCursorStore,
    WazuhSyncService,
    format_query_timestamp,
    parse_wazuh_timestamp,
)

NOW = datetime(2026, 7, 16, 12, 0, 0, tzinfo=timezone.utc)


def _event(ts, alert_id="a1"):
    return {"alert_id": alert_id, "timestamp": ts, "entity": "h", "entity_type": "host"}


def _service(tmp_path, events, bulk=None, **kw):
    connector = MagicMock()
    connector.fetch_events.return_value = events
    es = MagicMock()
    es.bulk_index.return_value = bulk or {"success": len(events), "failed": 0, "errors": []}
    store = FileCursorStore(str(tmp_path / "cursor.json"))
    return WazuhSyncService(connector, es, store, now=NOW, **kw), connector, es, store


def test_parse_wazuh_timestamp_formats():
    expected = datetime(2026, 7, 16, 3, 44, 1, 875000, tzinfo=timezone.utc)
    assert parse_wazuh_timestamp("2026-07-16T03:44:01.875+0000") == expected
    assert parse_wazuh_timestamp("2026-07-16T03:44:01.875Z") == expected
    assert parse_wazuh_timestamp("2026-07-16T00:44:01.875-03:00") == expected
    # wazuh 5 nanosecond precision, with Z and with an offset
    ns = datetime(2026, 12, 17, 14, 50, 10, 888564, tzinfo=timezone.utc)
    assert parse_wazuh_timestamp("2026-12-17T14:50:10.888564949+00:00") == ns
    assert parse_wazuh_timestamp("2026-12-17T14:50:10.888594659Z").microsecond == 888594


def test_format_query_timestamp():
    dt = datetime(2026, 7, 16, 3, 44, 1, 875000, tzinfo=timezone.utc)
    assert format_query_timestamp(dt) == "2026-07-16T03:44:01.875Z"


def test_first_run_uses_lookback_and_saves_cursor(tmp_path):
    svc, connector, es, store = _service(
        tmp_path, [_event("2026-07-16T10:00:00.000+0000"), _event("2026-07-16T11:30:00.500+0000", "a2")])
    out = svc.run_once()
    assert connector.fetch_events.call_args.kwargs["since"] == "2026-07-15T12:00:00.000Z"
    assert out["fetched"] == 2 and out["failed"] == 0
    assert store.get() == "2026-07-16T11:30:00.500Z"
    assert es.bulk_index.call_args.kwargs["id_field"] == "alert_id"


def test_next_run_resumes_from_cursor_minus_overlap(tmp_path):
    svc, connector, _, store = _service(tmp_path, [_event("2026-07-16T11:59:00.000+0000")], overlap_seconds=60)
    store.set("2026-07-16T11:30:00.500Z")
    svc.run_once()
    assert connector.fetch_events.call_args.kwargs["since"] == "2026-07-16T11:29:00.500Z"
    assert store.get() == "2026-07-16T11:59:00.000Z"


def test_cursor_not_advanced_when_indexing_fails(tmp_path):
    svc, _, _, store = _service(
        tmp_path, [_event("2026-07-16T11:59:00.000+0000")],
        bulk={"success": 0, "failed": 1, "errors": ["boom"]})
    store.set("2026-07-16T11:00:00.000Z")
    out = svc.run_once()
    assert out["failed"] == 1
    assert store.get() == "2026-07-16T11:00:00.000Z"


def test_cursor_never_moves_backwards(tmp_path):
    # only overlap-window (older) alerts came back
    svc, _, _, store = _service(tmp_path, [_event("2026-07-16T11:29:30.000+0000")])
    store.set("2026-07-16T11:30:00.000Z")
    svc.run_once()
    assert store.get() == "2026-07-16T11:30:00.000Z"


def test_no_events_leaves_cursor_and_skips_bulk(tmp_path):
    svc, _, es, store = _service(tmp_path, [])
    store.set("2026-07-16T11:00:00.000Z")
    out = svc.run_once()
    assert out["fetched"] == 0
    es.bulk_index.assert_not_called()
    assert store.get() == "2026-07-16T11:00:00.000Z"


def test_filters_are_forwarded(tmp_path):
    svc, connector, _, _ = _service(tmp_path, [], min_level=7, groups=["sshd"], max_alerts=10)
    svc.run_once()
    kw = connector.fetch_events.call_args.kwargs
    assert kw["min_level"] == 7 and kw["groups"] == ["sshd"] and kw["max_alerts"] == 10


def test_file_cursor_store_missing_and_corrupt(tmp_path):
    store = FileCursorStore(str(tmp_path / "c.json"))
    assert store.get() is None
    (tmp_path / "c.json").write_text("{not json")
    assert store.get() is None
    store.set("2026-01-01T00:00:00.000Z")
    assert store.get() == "2026-01-01T00:00:00.000Z"
