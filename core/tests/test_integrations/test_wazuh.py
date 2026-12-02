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
    normalize_alert,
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


def test_syslog_message_is_rfc3164(monkeypatch):
    import re
    from unittest.mock import patch
    with patch("core.integrations.wazuh.socket.socket") as sock_cls:
        sock = sock_cls.return_value
        assert WazuhEmitter(syslog_host="wz", syslog_port=514).emit({"entity": "jdoe", "risk_score": 80}) is True
        data, addr = sock.sendto.call_args.args
    msg = data.decode()
    assert addr == ("wz", 514)
    assert re.match(r"^<14>[A-Z][a-z]{2} [ \d]\d \d\d:\d\d:\d\d \S+ openuba: \{\"openuba\":", msg), msg
