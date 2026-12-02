'''
Copyright 2019-Present The OpenUBA Platform Authors
wazuh-behavior-anomaly model tests (synthetic events, no services needed)
'''

import importlib.util
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pandas as pd

MODEL_PATH = Path(__file__).resolve().parents[2] / "model_library" / "wazuh-behavior-anomaly" / "MODEL.py"
spec = importlib.util.spec_from_file_location("wazuh_behavior_model", MODEL_PATH)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

T0 = datetime(2026, 7, 1, 0, 0, tzinfo=timezone.utc)


def _event(entity, ts, rule="5710", level=5, ip="10.0.0.1", groups=None, etype="user"):
    return {
        "entity": entity, "entity_type": etype, "timestamp": ts.isoformat(),
        "rule_id": rule, "rule_level": level, "src_ip": ip,
        "rule_groups": groups or ["syslog"], "mitre_tactics": [],
    }


def _normal_history(entity, hours=24, per_hour=2):
    events = []
    for h in range(hours):
        for i in range(per_hour):
            events.append(_event(entity, T0 + timedelta(hours=h, minutes=i * 10)))
    return events


def _burst(entity, hour, n=60):
    return [
        _event(entity, T0 + timedelta(hours=hour, seconds=i * 20), rule=str(5700 + i % 6), level=10,
               ip=f"203.0.113.{i % 40}", groups=["sshd", "authentication_failed"])
        for i in range(n)
    ]


def _ctx(events, **params):
    return SimpleNamespace(
        df=pd.DataFrame(events), params=params,
        logger=logging.getLogger("test"),
    )


def test_burst_is_flagged_with_explanation():
    events = _normal_history("jdoe") + _burst("jdoe", hour=25)
    res = mod.Model().infer(_ctx(events))
    jdoe = res[res.entity_id == "jdoe"]
    worst = jdoe.sort_values("risk_score").iloc[-1]
    assert worst.anomaly_type == "behavior_deviation"
    assert worst.risk_score >= 70
    assert worst.details["window_start"].startswith("2026-07-02T01")
    assert worst.details["baseline"] == "entity"
    assert worst.details["top_features"]  # explains which features deviated
    # the normal hours stay normal
    assert (jdoe.anomaly_type == "normal").sum() == len(jdoe) - 1


def test_steady_entity_has_no_anomalies():
    res = mod.Model().infer(_ctx(_normal_history("svc-backup", hours=30)))
    assert (res.anomaly_type == "normal").all()
    assert res.risk_score.max() < 30


def test_each_entity_is_judged_by_its_own_baseline():
    # busy host: 40 alerts/hour is normal for it; quiet user bursting to 40 is not
    busy = [_event("db-01", T0 + timedelta(hours=h, seconds=s * 60), etype="host")
            for h in range(24) for s in range(40)]
    quiet = _normal_history("jdoe") + [
        _event("jdoe", T0 + timedelta(hours=25, seconds=s * 30), rule=str(5700 + s % 5), ip=f"198.51.100.{s}",
               level=10, groups=["authentication_failed"]) for s in range(40)
    ]
    res = mod.Model().infer(_ctx(busy + quiet))
    assert (res[res.entity_id == "db-01"].anomaly_type == "normal").all()
    assert (res[res.entity_id == "jdoe"].anomaly_type == "behavior_deviation").any()


def test_new_entity_uses_peer_baseline():
    # one entity with too little history: compared with peers of the same type
    peers = [e for u in ("a", "b", "c") for e in _normal_history(u, hours=24)]
    newbie = _burst("newuser", hour=5, n=60)
    res = mod.Model().infer(_ctx(peers + newbie, min_history=6))
    row = res[res.entity_id == "newuser"].iloc[0]
    assert row.details["baseline"] == "peers"
    assert row.anomaly_type == "behavior_deviation"


def test_threshold_parameter():
    events = _normal_history("jdoe") + _burst("jdoe", hour=25)
    res = mod.Model().infer(_ctx(events, anomaly_threshold=101))
    assert (res.anomaly_type == "normal").all()


def test_handles_missing_optional_columns_and_bad_rows():
    df = pd.DataFrame([
        {"entity": "x", "timestamp": T0.isoformat(), "rule_level": 3},
        {"entity": "x", "timestamp": "not-a-date", "rule_level": 3},
        {"entity": None, "timestamp": T0.isoformat(), "rule_level": 3},
    ])
    res = mod.Model().infer(SimpleNamespace(df=df, params={}, logger=logging.getLogger("t")))
    assert len(res) == 1 and res.iloc[0].entity_id == "x"


def test_empty_input_raises_helpful_error():
    import pytest
    with pytest.raises(ValueError, match="Sync alerts first"):
        mod.Model().infer(SimpleNamespace(df=pd.DataFrame(), params={}, logger=logging.getLogger("t")))


def test_train_reports_profile():
    out = mod.Model().train(_ctx(_normal_history("jdoe")))
    assert out["status"] == "success" and out["n_entities"] == 1 and out["n_windows"] == 24
