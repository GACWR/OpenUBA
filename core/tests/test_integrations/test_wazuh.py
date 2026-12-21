'''
Copyright 2019-Present The OpenUBA Platform Authors
wazuh integration tests (http layer is faked, no wazuh required)
'''

import json
from unittest.mock import MagicMock

from core.integrations.wazuh import (
    WazuhConnector,
    WazuhEmitter,
    anomaly_to_wazuh_event,
    build_alert_query,
    build_finding_query,
    dedupe_events,
    levels_at_least,
    normalize_alert,
    normalize_finding,
)

SSH_ALERT = {
    "id": "1721100000.1234",
    "timestamp": "2026-01-10T10:00:00.000+0000",
    "rule": {
        "id": "5710", "level": 5, "description": "sshd: attempt to login using a non-existent user",
        "groups": ["syslog", "sshd", "authentication_failed"],
        "mitre": {"id": ["T1110"], "tactic": ["Credential Access"]},
    },
    "agent": {"id": "001", "name": "web-01", "ip": "10.0.0.5"},
    "data": {"srcip": "203.0.113.9", "srcuser": "admin"},
    "decoder": {"name": "sshd"},
    "location": "/var/log/auth.log",
    "full_log": "Failed password for invalid user admin",
}


def _resp(payload):
    r = MagicMock()
    r.json.return_value = payload
    r.raise_for_status.return_value = None
    return r


def test_normalize_alert_with_user():
    ev = normalize_alert(SSH_ALERT)
    assert ev["alert_id"] == "1721100000.1234"
    assert ev["entity"] == "admin" and ev["entity_type"] == "user"
    assert ev["src_ip"] == "203.0.113.9"
    assert ev["host"] == "web-01"
    assert ev["rule_id"] == "5710" and ev["rule_level"] == 5
    assert ev["mitre_ids"] == ["T1110"]
    assert ev["source"] == "wazuh"


def test_normalize_alert_falls_back_to_host_for_placeholder_user():
    alert = {**SSH_ALERT, "data": {"srcuser": "-"}}
    ev = normalize_alert(alert)
    assert ev["entity"] == "web-01" and ev["entity_type"] == "host"
    assert ev["user"] is None


def test_normalize_windows_alert():
    alert = {
        "timestamp": "t", "rule": {"id": "60122", "level": 5},
        "agent": {"id": "002", "name": "win-01"},
        "data": {"win": {"eventdata": {"targetUserName": "jdoe", "ipAddress": "10.1.1.1"}}},
    }
    ev = normalize_alert(alert)
    assert ev["entity"] == "jdoe" and ev["src_ip"] == "10.1.1.1"


def test_normalize_empty_alert_does_not_raise():
    ev = normalize_alert({})
    assert ev["entity"] is None and ev["rule_groups"] == []


def test_build_alert_query():
    assert build_alert_query() == {"match_all": {}}
    q = build_alert_query(since="a", until="b", min_level=7, groups=["sshd"])
    filters = q["bool"]["filter"]
    assert {"range": {"timestamp": {"gte": "a", "lt": "b"}}} in filters
    assert {"range": {"rule.level": {"gte": 7}}} in filters
    assert {"terms": {"rule.groups": ["sshd"]}} in filters


def test_iter_alerts_paginates_with_search_after():
    session = MagicMock()
    page1 = {"hits": {"hits": [{"_source": {"n": 1}, "sort": [1, 1]}, {"_source": {"n": 2}, "sort": [2, 2]}]}}
    page2 = {"hits": {"hits": [{"_source": {"n": 3}, "sort": [3, 3]}]}}
    session.request.side_effect = [_resp(page1), _resp(page2)]
    c = WazuhConnector(url="https://wz:9200/", username="u", password="p", session=session)
    got = list(c.iter_alerts(page_size=2))
    assert [a["n"] for a in got] == [1, 2, 3]
    second_body = session.request.call_args_list[1].kwargs["json"]
    assert second_body["search_after"] == [2, 2]
    first = session.request.call_args_list[0]
    assert first.args[1] == "https://wz:9200/wazuh-alerts-*/_search"
    assert first.kwargs["auth"] == ("u", "p")


def test_iter_alerts_respects_max_alerts():
    session = MagicMock()
    hits = [{"_source": {"n": i}, "sort": [i]} for i in range(5)]
    session.request.return_value = _resp({"hits": {"hits": hits}})
    c = WazuhConnector(url="https://wz", session=session)
    assert len(list(c.iter_alerts(page_size=5, max_alerts=3))) == 3


def test_verify_tls_from_env(monkeypatch):
    monkeypatch.setenv("WAZUH_VERIFY_TLS", "false")
    assert WazuhConnector(url="https://wz").verify_tls is False
    monkeypatch.delenv("WAZUH_VERIFY_TLS")
    assert WazuhConnector(url="https://wz").verify_tls is True


def test_sync_to_elasticsearch():
    session = MagicMock()
    session.request.return_value = _resp({"hits": {"hits": [{"_source": SSH_ALERT, "sort": [1]}]}})
    es = MagicMock()
    es.bulk_index.return_value = {"success": 1, "failed": 0, "errors": []}
    c = WazuhConnector(url="https://wz", session=session)
    out = c.sync_to_elasticsearch(es, index="idx")
    assert out == {"fetched": 1, "success": 1, "failed": 0}
    docs, index = es.bulk_index.call_args.args
    assert index == "idx" and docs[0]["entity"] == "admin"
    assert es.bulk_index.call_args.kwargs["id_field"] == "alert_id"


def test_ping():
    session = MagicMock()
    session.request.return_value = _resp({"cluster_name": "wazuh-cluster", "version": {"number": "7.10.2"}})
    assert WazuhConnector(url="https://wz", session=session).ping() == {
        "cluster_name": "wazuh-cluster", "version": "7.10.2"}


def test_anomaly_to_wazuh_event():
    ev = anomaly_to_wazuh_event({"entity": "jdoe", "score": 91.5, "model": "iforest", "id": 7})
    assert ev["openuba"]["entity"] == "jdoe"
    assert ev["openuba"]["risk_score"] == 91.5
    assert ev["openuba"]["anomaly_id"] == "7"


def test_emitter_writes_json_line(tmp_path):
    path = tmp_path / "a.json"
    em = WazuhEmitter(file_path=str(path))
    assert em.emit({"entity": "jdoe", "risk_score": 80}) is True
    em.emit({"entity": "bob", "risk_score": 10})
    lines = path.read_text().splitlines()
    assert len(lines) == 2
    assert json.loads(lines[0])["openuba"]["entity"] == "jdoe"


def test_emitter_without_sink_returns_false(monkeypatch):
    monkeypatch.delenv("WAZUH_EMIT_FILE", raising=False)
    monkeypatch.delenv("WAZUH_SYSLOG_HOST", raising=False)
    assert WazuhEmitter().emit({"entity": "x"}) is False


def test_service_and_machine_accounts_fall_back_to_host():
    for name in ("SISTEMA", "SYSTEM", "Serviço local", "Network Service", "OS-GAMER-PC$"):
        alert = {"timestamp": "t", "rule": {"id": "1", "level": 3}, "agent": {"id": "002", "name": "win-01"},
                 "data": {"win": {"eventdata": {"targetUserName": name}}}}
        ev = normalize_alert(alert)
        assert ev["entity"] == "win-01" and ev["entity_type"] == "host", name


def test_syslog_message_is_bare_json(monkeypatch):
    from unittest.mock import patch
    with patch("core.integrations.wazuh.socket.socket") as sock_cls:
        sock = sock_cls.return_value
        assert WazuhEmitter(syslog_host="wz", syslog_port=514).emit({"entity": "jdoe", "risk_score": 80}) is True
        data, addr = sock.sendto.call_args.args
    assert addr == ("wz", 514)
    # the wazuh json decoder needs the line to start with "{"
    assert json.loads(data.decode())["openuba"]["entity"] == "jdoe"


FINDING = {
    "@timestamp": "2026-12-17T14:50:10.888594659Z",
    "wazuh": {
        "agent": {"id": "002", "name": "wazuh-host"},
        "integration": {"name": "openuba", "decoders": ["decoder/openuba-anomaly/0"]},
        "protocol": {"location": "/var/log/openuba/anomalies.json"},
        "event": {"id": "17e2d097"},
        "rule": {
            "id": "3d161b6c", "level": "high", "title": "OpenUBA high risk behavior",
            "tags": ["high", "openuba", "attack.initial_access", "attack.t1078"],
            "mitre": {"technique": {"id": ["T1078"]}, "tactic": {"name": ["Initial Access"]}},
        },
    },
    "event": {"original": "{\"openuba\":{}}", "risk_score": 91.5},
    "user": {"name": "jdoe"},
    "source": {"ip": "203.0.113.9"},
}


def test_normalize_finding_with_user():
    e = normalize_finding(FINDING)
    assert e["entity"] == "jdoe" and e["entity_type"] == "user"
    assert e["timestamp"] == FINDING["@timestamp"]
    assert e["rule_level"] == 12 and e["rule_description"] == "OpenUBA high risk behavior"
    assert e["rule_groups"] == ["openuba"]
    assert e["mitre_ids"] == ["T1078"] and e["mitre_tactics"] == ["Initial Access"]
    assert e["src_ip"] == "203.0.113.9" and e["host"] == "wazuh-host" and e["agent_id"] == "002"
    assert e["decoder"] == "decoder/openuba-anomaly/0" and e["alert_id"] == "17e2d097"


def test_normalize_finding_falls_back_to_host_and_marks_auth_failures():
    doc = {"@timestamp": "t", "wazuh": {"agent": {"name": "web-01"}, "rule": {"level": "low"}},
           "event": {"action": "authentication-failure"}, "user": {"name": "SYSTEM"}}
    e = normalize_finding(doc)
    assert (e["entity"], e["entity_type"]) == ("web-01", "host")
    assert "authentication_failed" in e["rule_groups"] and e["rule_level"] == 5


def test_normalize_finding_user_from_ecs_related_and_source():
    base = {"wazuh": {"agent": {"name": "gw"}}}
    e = normalize_finding({**base, "source": {"user": {"name": "carol"}}})
    assert (e["entity"], e["entity_type"]) == ("carol", "user")
    e = normalize_finding({**base, "related": {"user": ["-", "dave"]}})
    assert (e["entity"], e["entity_type"]) == ("dave", "user")


def test_normalize_finding_network_event_uses_source_ip():
    doc = {"wazuh": {"agent": {"name": "wazuh-host"}}, "source": {"ip": "192.168.3.50"},
           "event": {"category": ["network"]}}
    e = normalize_finding(doc)
    assert (e["entity"], e["entity_type"]) == ("192.168.3.50", "ip")
    assert e["host"] == "wazuh-host"
    # non-network events keep the host fallback
    doc["event"]["category"] = ["authentication"]
    assert normalize_finding(doc)["entity_type"] == "host"


def test_normalize_finding_ignores_unspecified_source_ip():
    for ip in ("0.0.0.0", "::", "0:0:0:0:0:0:0:0"):
        doc = {"wazuh": {"agent": {"name": "wazuh-host"}}, "source": {"ip": ip}, "event": {"category": ["network"]}}
        e = normalize_finding(doc)
        assert (e["entity"], e["entity_type"]) == ("wazuh-host", "host"), ip


def test_normalize_finding_marks_failed_logins_from_outcome():
    doc = {"wazuh": {"agent": {"name": "gw"}}, "user": {"name": "mallory-ssh"}, "source": {"ip": "203.0.113.24"},
           "event": {"category": ["authentication"], "outcome": "failure", "action": "ssh-authentication-failure"}}
    assert "authentication_failed" in normalize_finding(doc)["rule_groups"]
    doc["event"] = {"category": "authentication", "outcome": "success"}
    assert "authentication_failed" not in normalize_finding(doc)["rule_groups"]


def test_normalize_empty_finding_does_not_raise():
    assert normalize_finding({})["entity"] is None


def test_levels_at_least_and_finding_query():
    assert levels_at_least(0) == ["informational", "low", "medium", "high", "critical"]
    assert levels_at_least(10) == ["high", "critical"]
    q = build_finding_query(since="a", min_level=7, groups=["openuba"])["bool"]["filter"]
    assert {"range": {"@timestamp": {"gte": "a"}}} in q
    assert {"terms": {"wazuh.rule.level": ["medium", "high", "critical"]}} in q
    assert {"terms": {"wazuh.rule.tags": ["openuba"]}} in q


def test_finding_query_never_reads_openuba_own_events():
    for q in (build_finding_query(), build_finding_query(since="a", min_level=7)):
        assert {"term": {"event.module": "openuba"}} in q["bool"]["must_not"]


def test_default_flavor_is_4x_and_does_not_probe():
    session = MagicMock()
    session.request.return_value = _resp({"hits": {"hits": []}})
    c = WazuhConnector(url="https://wz", session=session)
    list(c.iter_alerts())
    assert c.flavor == "4x" and c.index_pattern == "wazuh-alerts-*"
    assert "wazuh-alerts-*" in session.request.call_args.args[1]


def test_5x_fetch_events_queries_findings_and_normalizes():
    session = MagicMock()
    session.request.return_value = _resp({"hits": {"hits": [{"_source": FINDING, "sort": [1]}]}})
    c = WazuhConnector(url="https://wz", session=session, flavor="5x")
    events = c.fetch_events(min_level=10)
    assert events[0]["entity"] == "jdoe"
    call = session.request.call_args
    assert "wazuh-findings-v5-*" in call.args[1]
    assert call.kwargs["json"]["sort"][0] == {"@timestamp": "asc"}
    assert call.kwargs["json"]["query"]["bool"]["filter"][0] == {"terms": {"wazuh.rule.level": ["high", "critical"]}}


def test_auto_flavor_detects_5x_and_falls_back_to_4x():
    ok = MagicMock()
    ok.request.return_value = _resp({"count": 3})
    assert WazuhConnector(url="https://wz", session=ok, flavor="auto").flavor == "5x"
    bad = MagicMock()
    bad.request.side_effect = RuntimeError("no such index")
    assert WazuhConnector(url="https://wz", session=bad, flavor="auto").flavor == "4x"


def test_events_index_pattern_is_treated_as_5x_and_normalizes_plain_events():
    # a decoded event has no rule: the entity still comes from user.name / source.ip
    event = {"@timestamp": "2026-12-21T03:17:25.1Z", "wazuh": {"agent": {"name": "wazuh-host"}, "event": {"id": "e1"}},
             "user": {"name": "mallory-ssh"}, "source": {"ip": "203.0.113.24"},
             "event": {"original": "Failed password for invalid user mallory-ssh"}}
    session = MagicMock()
    session.request.return_value = _resp({"hits": {"hits": [{"_source": event, "sort": [1]}]}})
    c = WazuhConnector(url="https://wz", session=session, flavor="auto", index_pattern="wazuh-events-v5-*")
    ev = c.fetch_events()[0]
    assert c.flavor == "5x" and "wazuh-events-v5-*" in session.request.call_args.args[1]
    assert (ev["entity"], ev["entity_type"], ev["src_ip"], ev["alert_id"]) == ("mallory-ssh", "user", "203.0.113.24", "e1")
    assert ev["rule_level"] is None


def test_flavor_from_env_and_validation(monkeypatch):
    monkeypatch.setenv("WAZUH_FLAVOR", "5x")
    assert WazuhConnector(url="https://wz").flavor == "5x"
    monkeypatch.delenv("WAZUH_FLAVOR")
    try:
        WazuhConnector(url="https://wz", flavor="6x")
        assert False
    except ValueError:
        pass


def _ev(integration, user=None, src_ip=None, etype=None, log="sshd[1]: Failed password for bob from 203.0.113.9 port 22",
        eid=None, agent="002", location="/var/log/remote/x.log"):
    return {"alert_id": eid or f"{integration}-{user}", "integration": integration, "user": user, "src_ip": src_ip,
            "entity_type": etype or ("user" if user else "host"), "full_log": log, "agent_id": agent,
            "location": location}


def test_normalize_finding_exposes_the_integration():
    doc = {"wazuh": {"integration": {"name": "system-auth", "decoders": ["decoder/system-auth/0"]}}}
    assert normalize_finding(doc)["integration"] == "system-auth"


def test_dedupe_keeps_the_copy_that_extracted_the_user():
    poor = _ev("openuba")
    rich = _ev("system-auth", user="bob", src_ip="203.0.113.9")
    assert dedupe_events([poor, rich]) == [rich]
    assert dedupe_events([rich, poor]) == [rich]


def test_dedupe_tie_prefers_the_integration_that_is_not_the_lab_catch_all():
    lab = _ev("openuba", user="bob", src_ip="203.0.113.9")
    builtin = _ev("system-auth", user="bob", src_ip="203.0.113.9")
    assert dedupe_events([lab, builtin]) == [builtin]


def test_dedupe_keeps_repeats_inside_one_integration():
    a = _ev("system-auth", user="bob", eid="1")
    b = _ev("system-auth", user="bob", eid="2")
    out = dedupe_events([a, b])
    assert out == [a, b]


def test_dedupe_repeated_lines_in_two_integrations_keep_every_repeat_of_the_best():
    docs = [_ev("openuba", eid="o1"), _ev("openuba", eid="o2"),
            _ev("system-auth", user="bob", eid="s1"), _ev("system-auth", user="bob", eid="s2")]
    assert [e["alert_id"] for e in dedupe_events(docs)] == ["s1", "s2"]


def test_dedupe_leaves_different_lines_agents_and_files_alone():
    docs = [_ev("openuba", log="line a"), _ev("system-auth", user="bob", log="line b"),
            _ev("openuba", agent="003"), _ev("system-auth", user="bob", location="/other.log")]
    assert dedupe_events(docs) == docs


def test_dedupe_ignores_events_without_a_log_line_or_integration():
    docs = [_ev("openuba", log=None), _ev(None, user="bob"), {"alert_id": "x"}]
    assert dedupe_events(docs) == docs


def test_dedupe_keeps_input_order():
    first = _ev("openuba", log="one", eid="a")
    dup_poor = _ev("openuba", log="two", eid="b")
    dup_rich = _ev("system-auth", user="bob", log="two", eid="c")
    last = _ev("openuba", log="three", eid="d")
    assert [e["alert_id"] for e in dedupe_events([first, dup_poor, dup_rich, last])] == ["a", "c", "d"]


def test_fetch_events_dedupes_on_5x_only():
    docs = [
        {"@timestamp": "2026-12-21T12:00:00Z", "wazuh": {"agent": {"id": "002", "name": "h"},
         "integration": {"name": "openuba"}, "protocol": {"location": "/l"}}, "event": {"original": "x y z"}},
        {"@timestamp": "2026-12-21T12:00:00Z", "wazuh": {"agent": {"id": "002", "name": "h"},
         "integration": {"name": "system-auth"}, "protocol": {"location": "/l"}}, "user": {"name": "bob"},
         "event": {"original": "x y z"}},
    ]
    c5 = WazuhConnector(url="https://w:9200", flavor="5x")
    c5.iter_alerts = lambda **kw: iter(docs)
    out = c5.fetch_events()
    assert [e["integration"] for e in out] == ["system-auth"]


def _load_resync():
    import importlib.util
    import os
    path = os.path.join(os.path.dirname(__file__), "..", "..", "..", "scripts", "resync_wazuh_events.py")
    spec = importlib.util.spec_from_file_location("resync_wazuh_events", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_resync_windows_cover_the_range_without_gaps_or_overlap():
    from datetime import datetime, timedelta, timezone
    mod = _load_resync()
    start = datetime(2026, 12, 20, 1, 0, tzinfo=timezone.utc)
    end = start + timedelta(hours=14)
    spans = list(mod.windows(start, end, 6))
    assert spans[0][0] == start and spans[-1][1] == end
    assert all(a[1] == b[0] for a, b in zip(spans, spans[1:]))
    assert [hi - lo for lo, hi in spans] == [timedelta(hours=6), timedelta(hours=6), timedelta(hours=2)]
    assert list(mod.windows(end, start, 6)) == []


def test_resync_earliest_reads_the_oldest_timestamp():
    mod = _load_resync()

    class FakeConnector:
        def __init__(self, value):
            self.value = value

        def _request(self, method, path, body):
            return {"aggregations": {"first": {"value_as_string": self.value}}}

    assert mod.earliest(FakeConnector("2026-12-17T23:51:00.123456789Z"), "p").day == 17
    assert mod.earliest(FakeConnector(None), "p") is None


def test_resync_backup_refreshes_before_counting_and_reports_the_copy():
    from unittest.mock import MagicMock
    mod = _load_resync()
    es = MagicMock()
    es.client.count.return_value = {"count": 53412}
    order = []
    es.client.reindex.side_effect = lambda **kw: order.append("reindex")
    es.client.indices.refresh.side_effect = lambda **kw: order.append("refresh")
    es.client.count.side_effect = lambda **kw: order.append("count") or {"count": 53412}
    assert mod.backup_index(es, "openuba-events", "bak", 53412) == 53412
    assert order == ["reindex", "refresh", "count"]
    assert es.client.reindex.call_args.kwargs["body"]["dest"] == {"index": "bak"}


def _group_enumeration(subject):
    return {
        "wazuh": {"agent": {"id": "004", "name": "OS-GAMER-PC"}},
        "user": {"name": subject, "target": {"name": "Administradores",
                 "group": {"id": "S-1-5-32-544", "name": "Administradores", "domain": "Builtin"}}},
        "group": {"id": "S-1-5-32-544", "name": "Administradores", "domain": "Builtin"},
        "event": {"code": "4799", "action": "accessed", "category": ["iam"], "outcome": "success"},
    }


def test_normalize_finding_never_uses_the_target_group_as_a_user():
    # SYSTEM is ignored, so the old fallback to user.target.name picked the group as the entity
    e = normalize_finding(_group_enumeration("Sistema"))
    assert (e["entity"], e["entity_type"]) == ("OS-GAMER-PC", "host")
    assert e["user"] is None


def test_normalize_finding_keeps_the_real_actor_of_a_group_event():
    e = normalize_finding(_group_enumeration("joaob"))
    assert (e["entity"], e["entity_type"]) == ("joaob", "user")


def test_normalize_finding_group_filter_is_case_insensitive_and_keeps_other_targets():
    doc = _group_enumeration("Sistema")
    doc["user"]["target"]["name"] = "ADMINISTRADORES"
    assert normalize_finding(doc)["entity_type"] == "host"
    doc["user"]["target"]["name"] = "alice"  # a real target account, not the group
    assert normalize_finding(doc)["entity"] == "alice"


def test_normalize_finding_exposes_the_dns_name_only_for_dns_events():
    from core.integrations.wazuh import normalize_finding
    dns = {"@timestamp": "2026-12-21T12:00:00Z", "source": {"ip": "10.200.200.2"}, "event": {"category": ["network"]},
           "dns": {"question": {"name": "Time.Cloudflare.com."}}, "wazuh": {"agent": {"name": "h"}}}
    other = {"@timestamp": "2026-12-21T12:00:00Z", "source": {"ip": "10.200.200.2"}, "event": {"category": ["network"]},
             "wazuh": {"agent": {"name": "h"}}}
    assert normalize_finding(dns)["dns_query"] == "time.cloudflare.com"
    assert normalize_finding(other)["dns_query"] is None
