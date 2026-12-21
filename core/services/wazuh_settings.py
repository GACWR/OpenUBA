'''
Copyright 2019-Present The OpenUBA Platform Authors
wazuh connection settings

the connection can be set in the UI (Settings > Integrations > Wazuh, stored in
integration_settings) or with WAZUH_INDEXER_* environment variables. the UI wins when the
integration is enabled and has a url; otherwise the environment is used, so existing
deployments keep working unchanged.
'''

import logging
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

INTEGRATION_TYPE = "wazuh"


def load_db_config() -> Optional[Dict[str, Any]]:
    '''
    the saved wazuh settings when the integration is enabled and has a url, else None
    '''
    try:
        from sqlalchemy import text
        from core.db import get_db_context
        with get_db_context() as db:
            row = db.execute(
                text("SELECT enabled, config FROM integration_settings WHERE integration_type = :t"),
                {"t": INTEGRATION_TYPE},
            ).fetchone()
    except Exception as e:  # no database (scripts, unit tests): fall back to the environment
        logger.debug(f"wazuh settings not read from db: {e}")
        return None
    if not row or not row[0]:
        return None
    config = dict(row[1] or {})
    return config if config.get("url") else None


def connector_kwargs(config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    '''
    WazuhConnector keyword arguments from the saved settings; empty (= use env) when not set
    '''
    config = load_db_config() if config is None else config
    if not config or not config.get("url"):
        return {}
    kwargs: Dict[str, Any] = {"url": config["url"]}
    if config.get("username"):
        kwargs["username"] = config["username"]
    if config.get("password"):
        kwargs["password"] = config["password"]
    if config.get("index_pattern"):
        kwargs["index_pattern"] = config["index_pattern"]
    if "verify_tls" in config:
        kwargs["verify_tls"] = bool(config["verify_tls"])
    # saved from the UI: let the connector detect wazuh 4.x vs 5.x on the indexer (WAZUH_FLAVOR
    # still wins when the saved settings say so explicitly)
    kwargs["flavor"] = config.get("flavor") or "auto"
    return kwargs


def build_connector():
    '''
    a WazuhConnector from the saved settings, else from the environment
    '''
    from core.integrations.wazuh import WazuhConnector
    return WazuhConnector(**connector_kwargs())
