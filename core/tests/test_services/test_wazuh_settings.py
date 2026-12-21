'''
Copyright 2019-Present The OpenUBA Platform Authors
wazuh settings (UI-saved connection) tests; no database or wazuh needed
'''

import asyncio
from unittest.mock import MagicMock, patch

from core.api_routers import settings as st
from core.services import wazuh_settings as ws


def test_kwargs_empty_without_saved_settings(monkeypatch):
    monkeypatch.setattr(ws, "load_db_config", lambda: None)
    assert ws.connector_kwargs() == {}


def test_kwargs_from_saved_settings():
    cfg = {"url": "https://wz:9200", "username": "u", "password": "p", "verify_tls": False}
    assert ws.connector_kwargs(cfg) == {"url": "https://wz:9200", "username": "u", "password": "p",
                                        "verify_tls": False, "flavor": "auto"}


def test_kwargs_ignores_config_without_url():
    assert ws.connector_kwargs({"username": "u"}) == {}


def test_build_connector_prefers_saved_settings(monkeypatch):
    monkeypatch.setenv("WAZUH_INDEXER_URL", "https://from-env:9200")
    monkeypatch.setattr(ws, "load_db_config", lambda: {"url": "https://from-ui:9200", "username": "ui", "password": "x"})
    c = ws.build_connector()
    assert c.url == "https://from-ui:9200" and c.username == "ui"


def test_build_connector_falls_back_to_env(monkeypatch):
    monkeypatch.setenv("WAZUH_INDEXER_URL", "https://from-env:9200")
    monkeypatch.setattr(ws, "load_db_config", lambda: None)
    assert ws.build_connector().url == "https://from-env:9200"


def test_load_db_config_requires_enabled_and_url():
    def fake(row):
        ctx = MagicMock()
        ctx.__enter__.return_value.execute.return_value.fetchone.return_value = row
        return ctx
    with patch("core.db.get_db_context", return_value=fake((False, {"url": "https://wz"}))):
        assert ws.load_db_config() is None
    with patch("core.db.get_db_context", return_value=fake((True, {"url": "https://wz"}))):
        assert ws.load_db_config() == {"url": "https://wz"}
    with patch("core.db.get_db_context", return_value=fake((True, {}))):
        assert ws.load_db_config() is None


def test_merge_keeps_cursor_and_password_the_form_did_not_change():
    existing = {"url": "https://wz", "password": "SuperSecret123", "sync_cursor": {"last_timestamp": "T2"}}
    masked = st._mask_sensitive_fields(existing)["password"]
    # the form echoes the masked password and a stale cursor
    merged = st._merge_config(existing, {"url": "https://new", "password": masked, "sync_cursor": {"last_timestamp": "T1"}})
    assert merged["password"] == "SuperSecret123"
    assert merged["sync_cursor"] == {"last_timestamp": "T2"}
    assert merged["url"] == "https://new"


def test_merge_takes_a_new_password():
    assert st._merge_config({"password": "old-old-old-old"}, {"password": "brand-new"})["password"] == "brand-new"


def test_merge_empty_password_keeps_existing():
    assert st._merge_config({"password": "abc"}, {"password": ""})["password"] == "abc"


def test_wazuh_is_a_valid_type_and_password_is_masked():
    assert "wazuh" in st.VALID_INTEGRATION_TYPES
    assert st._mask_sensitive_fields({"password": "SuperSecret123"})["password"] == "Supe...t123"


def test_wazuh_connection_test_reports_cluster_and_bad_password():
    ok = MagicMock(status_code=200)
    ok.json.return_value = {"cluster_name": "wazuh-cluster", "version": {"number": "7.10.2"}}
    bad = MagicMock(status_code=401)

    def run(resp):
        client = MagicMock()
        async def get(*a, **k):
            return resp
        client.get = get
        ctx = MagicMock()
        async def aenter(self=None):
            return client
        async def aexit(*a):
            return False
        ctx.__aenter__ = aenter
        ctx.__aexit__ = aexit
        with patch("core.api_routers.settings.httpx.AsyncClient", return_value=ctx):
            return asyncio.run(st._test_wazuh({"url": "https://wz:9200", "username": "u", "password": "p"}))

    assert run(ok) == {"status": "connected", "cluster_name": "wazuh-cluster", "version": "7.10.2"}
    assert run(bad)["status"] == "error" and "401" in run(bad)["message"]
    assert asyncio.run(st._test_wazuh({}))["status"] == "error"


def test_index_pattern_and_auto_flavor_from_settings():
    cfg = {"url": "https://wz:9200", "index_pattern": "restored-wazuh-alerts-4.x-*"}
    kw = ws.connector_kwargs(cfg)
    assert kw["index_pattern"] == "restored-wazuh-alerts-4.x-*" and kw["flavor"] == "auto"
    from core.integrations.wazuh import WazuhConnector
    # a legacy pattern is read with the 4.x layout, a findings pattern with the 5.x one
    assert WazuhConnector(**kw).flavor == "4x"
    kw5 = ws.connector_kwargs({"url": "https://wz:9200", "index_pattern": "wazuh-findings-v5-*"})
    assert WazuhConnector(**kw5).flavor == "5x"
    assert ws.connector_kwargs({"url": "https://wz", "flavor": "5x"})["flavor"] == "5x"
