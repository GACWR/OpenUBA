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


def _old_risk(z):
    import math
    return 100.0 * (1.0 - math.exp(-z / 4.0))


def test_risk_curve_matches_the_old_one_up_to_the_threshold():
    from core.detection.wazuh_behavior import Z_KNEE, risk_from_z
    for z in (0.0, 0.5, 1.0, 2.0, 3.5, Z_KNEE):
        assert abs(risk_from_z(z) - _old_risk(z)) < 1e-9
    assert abs(risk_from_z(Z_KNEE) - 70.0) < 1e-9


def test_risk_curve_keeps_the_same_anomalous_windows():
    # the threshold is 70: a window is anomalous under the new curve exactly when it was under the old one
    from core.detection.wazuh_behavior import risk_from_z
    for z in [i / 10 for i in range(0, 400)] + [50, 100, 400, 1000, 1e5]:
        assert (risk_from_z(z) >= 70.0) == (_old_risk(z) >= 70.0 - 1e-9), z


def test_risk_curve_grows_past_the_threshold_without_reaching_100():
    from core.detection.wazuh_behavior import risk_from_z
    zs = [5, 10, 20, 40, 100, 400, 1000, 10000]
    scores = [round(risk_from_z(z), 2) for z in zs]
    assert scores == sorted(scores) and len(set(scores)) == len(scores)  # strictly increasing, no ties
    assert max(scores) < 100.0
    # the old curve tied everything above z ~ 20 at (almost) 100
    assert round(_old_risk(400), 2) == 100.0 and risk_from_z(400) < 95.0
    assert risk_from_z(0) == 0.0 and risk_from_z(-3) == 0.0


def test_a_bigger_burst_ranks_above_a_smaller_one():
    from core.detection.wazuh_behavior import score_events
    ev = []
    for name, burst in (("small", 60), ("big", 600)):
        ev += [_event(name, T0 + timedelta(hours=h, minutes=i * 10)) for h in range(24) for i in range(2)]
        ev += [_event(name, T0 + timedelta(hours=25, seconds=i)) for i in range(burst)]
    res = score_events(pd.DataFrame(ev))
    top = res.sort_values("risk_score").groupby("entity_id").tail(1).set_index("entity_id")["risk_score"]
    assert top["big"] > top["small"] >= 70.0
    assert top["big"] < 100.0


def _dns(entity, ts, name, level=None):
    e = _event(entity, ts, rule=None, level=level or 0, etype="ip")
    e["dns_query"] = name
    return e


def test_repeated_dns_lookups_of_one_name_count_once_per_window():
    from core.detection.wazuh_behavior import build_windows
    ev = [_dns("10.0.0.9", T0 + timedelta(seconds=i), "time.example.com") for i in range(400)]
    ev += [_dns("10.0.0.9", T0 + timedelta(seconds=500 + i), "other.example.com") for i in range(3)]
    win = build_windows(pd.DataFrame(ev))
    assert len(win) == 1 and win.iloc[0]["n_alerts"] == 2  # two distinct names, not 403


def test_distinct_dns_names_still_add_up_and_a_new_window_counts_again():
    from core.detection.wazuh_behavior import build_windows
    spray = [_dns("10.0.0.9", T0 + timedelta(seconds=i), f"x{i}.bad.example") for i in range(300)]
    later = [_dns("10.0.0.9", T0 + timedelta(hours=1, seconds=i), "x1.bad.example") for i in range(5)]
    win = build_windows(pd.DataFrame(spray + later)).sort_values("window_start")
    assert list(win["n_alerts"]) == [300.0, 1.0]


def test_dns_names_are_compared_case_insensitively_and_other_entities_are_kept_apart():
    from core.detection.wazuh_behavior import build_windows
    ev = [_dns("a", T0, "Host.Example.com"), _dns("a", T0 + timedelta(seconds=1), "host.example.com"),
          _dns("b", T0, "host.example.com")]
    win = build_windows(pd.DataFrame(ev)).set_index("entity")
    assert win.loc["a", "n_alerts"] == 1 and win.loc["b", "n_alerts"] == 1


def test_events_without_dns_or_with_a_rule_level_are_never_collapsed():
    from core.detection.wazuh_behavior import build_windows
    plain = [_event("c", T0 + timedelta(seconds=i)) for i in range(10)]  # no dns_query column values
    leveled = [_dns("d", T0 + timedelta(seconds=i), "same.example.com", level=10) for i in range(10)]
    win = build_windows(pd.DataFrame(plain + leveled)).set_index("entity")
    assert win.loc["c", "n_alerts"] == 10 and win.loc["d", "n_alerts"] == 10


def test_a_blocked_dns_retry_loop_no_longer_scores_as_an_anomaly():
    from core.detection.wazuh_behavior import score_events
    ev = []
    for h in range(24):  # normal day: a few different lookups an hour
        ev += [_dns("10.0.0.9", T0 + timedelta(hours=h, minutes=i), f"site{i}.example.com") for i in range(3)]
    ev += [_dns("10.0.0.9", T0 + timedelta(hours=25, seconds=i), "time.example.com") for i in range(600)]
    res = score_events(pd.DataFrame(ev))
    assert res.risk_score.max() < 70.0
