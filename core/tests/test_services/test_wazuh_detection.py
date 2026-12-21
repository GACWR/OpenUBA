'''
Copyright 2019-Present The OpenUBA Platform Authors
wazuh detection service tests (events, db and elasticsearch are stubbed)
'''

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pandas as pd

from core.services import wazuh_detection as wd

T0 = datetime(2026, 7, 1, 0, 0, tzinfo=timezone.utc)


def _event(entity, ts, rule="5710", level=5, ip="10.0.0.1", groups=None):
    return {
        "source": "wazuh", "entity": entity, "entity_type": "user", "timestamp": ts.isoformat(),
        "rule_id": rule, "rule_level": level, "src_ip": ip,
        "rule_groups": groups or ["syslog"], "mitre_tactics": [],
    }


def _events_with_burst():
    ev = [_event("jdoe", T0 + timedelta(hours=h, minutes=i * 10)) for h in range(24) for i in range(2)]
    ev += [_event("jdoe", T0 + timedelta(hours=25, seconds=i * 20), rule=str(5700 + i % 6), level=10,
                  ip=f"203.0.113.{i % 40}", groups=["authentication_failed"]) for i in range(60)]
    return pd.DataFrame(ev)


def _service(monkeypatch, events, already=None, emitter=None, report_hours=24):
    monkeypatch.setattr(wd, "load_events", lambda es, index, n: events)
    now = T0 + timedelta(hours=26)  # shortly after the burst window
    svc = wd.WazuhDetectionService(MagicMock(), emitter=emitter, report_last_hours=report_hours, now=now)
    svc._ensure_model = lambda: "model-1"
    svc._already_reported = lambda model_id: already or set()
    svc.stored = []
    svc._store = lambda model_id, row: (svc.stored.append(row), f"anomaly-{len(svc.stored)}")[1]
    return svc


def test_detects_and_stores_burst(monkeypatch):
    svc = _service(monkeypatch, _events_with_burst())
    out = svc.run_once()
    assert out["anomalies_new"] == 1
    assert out["anomalies"][0]["entity"] == "jdoe"
    assert out["anomalies"][0]["window_start"].startswith("2026-07-02T01")
    assert "n_auth_fail" in out["anomalies"][0]["reason"]
    assert len(svc.stored) == 1


def test_already_reported_window_is_not_duplicated(monkeypatch):
    svc = _service(monkeypatch, _events_with_burst(), already={("jdoe", "2026-07-02T01:00:00+00:00")})
    assert svc.run_once()["anomalies_new"] == 0
    assert svc.stored == []


def test_old_windows_are_not_reported(monkeypatch):
    # report window of 1 hour: the burst (at 01:00 on day 2, now = 02:00) is still recent, but with 0h it is not
    svc = _service(monkeypatch, _events_with_burst(), report_hours=0)
    assert svc.run_once()["anomalies_new"] == 0


def test_emits_to_wazuh_when_configured(monkeypatch):
    emitter = MagicMock()
    emitter.emit.return_value = True
    svc = _service(monkeypatch, _events_with_burst(), emitter=emitter)
    out = svc.run_once()
    assert out["emitted"] == 1
    sent = emitter.emit.call_args.args[0]
    assert sent["entity"] == "jdoe" and sent["risk_score"] >= 70 and sent["model"] == "wazuh-behavior-anomaly"
    assert sent["id"] == "anomaly-1"


def test_no_events_is_a_noop(monkeypatch):
    svc = _service(monkeypatch, pd.DataFrame())
    out = svc.run_once()
    assert out["events"] == 0 and out["anomalies_new"] == 0


def test_steady_entity_produces_no_anomalies(monkeypatch):
    ev = pd.DataFrame([_event("svc", T0 + timedelta(hours=h, minutes=i * 10)) for h in range(30) for i in range(2)])
    svc = _service(monkeypatch, ev)
    assert svc.run_once()["anomalies_new"] == 0


def test_select_new_anomalies_filters(monkeypatch):
    scored = pd.DataFrame([
        {"entity_id": "a", "risk_score": 90, "anomaly_type": "behavior_deviation",
         "details": {"window_start": "2026-07-02T01:00:00+00:00"}},
        {"entity_id": "b", "risk_score": 5, "anomaly_type": "normal",
         "details": {"window_start": "2026-07-02T01:00:00+00:00"}},
    ])
    out = wd.select_new_anomalies(scored, pd.Timestamp("2026-07-02T00:00:00+00:00"), set())
    assert list(out.entity_id) == ["a"]


def test_dry_run_explains_without_storing(monkeypatch):
    emitter = MagicMock()
    svc = _service(monkeypatch, _events_with_burst(), emitter=emitter)
    out = svc.run_once(dry_run=True)
    assert out["dry_run"] is True and out["anomalies_new"] == 0
    assert svc.stored == [] and not emitter.emit.called
    top = out["top_windows"][0]
    assert top["entity"] == "jdoe" and top["risk_score"] >= 70
    assert out["max_risk"] == top["risk_score"] and out["threshold"] == 70.0


def _fake_scan(count):
    def fake(client, index=None, query=None, **kw):
        for i in range(count):
            yield {"_source": {"source": "wazuh", "n": i}}
    return fake


def test_load_events_warns_when_it_cuts_at_the_limit(monkeypatch, caplog):
    import elasticsearch.helpers as helpers
    monkeypatch.setattr(helpers, "scan", _fake_scan(10))
    es = MagicMock()
    with caplog.at_level("WARNING"):
        df = wd.load_events(es, "openuba-events", 4)
    assert len(df) == 4
    assert "WAZUH_DETECT_MAX_EVENTS" in caplog.text


def test_load_events_reads_everything_under_the_limit(monkeypatch, caplog):
    import elasticsearch.helpers as helpers
    monkeypatch.setattr(helpers, "scan", _fake_scan(3))
    with caplog.at_level("WARNING"):
        assert len(wd.load_events(MagicMock(), "openuba-events", 4)) == 3
    assert "WAZUH_DETECT_MAX_EVENTS" not in caplog.text


def test_default_detector_reads_the_event_limit_from_the_environment(monkeypatch):
    import core.integrations.elasticsearch as es_mod
    monkeypatch.setattr(es_mod, "ElasticsearchConnector", lambda: MagicMock())
    monkeypatch.delenv("WAZUH_DETECT_MAX_EVENTS", raising=False)
    assert wd.build_default_detector().max_events == 500000
    monkeypatch.setenv("WAZUH_DETECT_MAX_EVENTS", "1234")
    assert wd.build_default_detector().max_events == 1234
