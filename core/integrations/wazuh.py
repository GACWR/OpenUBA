'''
Copyright 2019-Present The OpenUBA Platform Authors
wazuh siem integration

inbound:  read alerts from the wazuh indexer (opensearch, wazuh-alerts-*) and
          normalize them into openuba behavior events
outbound: emit openuba anomalies as json lines / syslog so wazuh can decode,
          correlate and alert on them (see integrations/wazuh/)
'''

import os
import json
import socket
import logging
from datetime import datetime, timezone
from typing import Any, Dict, Iterator, List, Optional

logger = logging.getLogger(__name__)

# ordered list of alert fields that identify the acting user
USER_FIELDS = [
    "data.dstuser",
    "data.srcuser",
    "data.win.eventdata.targetUserName",
    "data.win.eventdata.subjectUserName",
    "data.aws.userIdentity.userName",
    "data.office365.UserId",
    "data.gcp.protoPayload.authenticationInfo.principalEmail",
    "data.audit.auid",
]
# placeholder accounts that are not useful as behavior entities
IGNORED_USERS = {
    "", "-", "n/a", "unknown", "$",
    # windows service / built-in accounts, english and portuguese locales
    "system", "sistema", "local service", "serviço local", "servico local",
    "network service", "serviço de rede", "servico de rede",
    "anonymous logon", "logon anônimo", "logon anonimo",
}
# a trailing "$" marks a machine account (HOST$); those are hosts, not people



def _get(obj: Dict[str, Any], dotted: str) -> Any:
    '''
    read a dotted path out of a nested dict, None when absent
    '''
    cur: Any = obj
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def normalize_alert(alert: Dict[str, Any]) -> Dict[str, Any]:
    '''
    convert a raw wazuh alert (_source) into an openuba event.
    the entity is the user when one can be found, else the agent (host).
    '''
    user = None
    for field in USER_FIELDS:
        value = _get(alert, field)
        text = str(value).strip() if value is not None else ""
        if text and text.lower() not in IGNORED_USERS and not text.endswith("$"):
            user = text
            break

    agent = alert.get("agent") or {}
    rule = alert.get("rule") or {}
    if user:
        entity, entity_type = user, "user"
    else:
        entity = agent.get("name") or agent.get("id")
        entity_type = "host"

    src_ip = (
        _get(alert, "data.srcip")
        or _get(alert, "data.win.eventdata.ipAddress")
        or _get(alert, "data.aws.sourceIPAddress")
    )
    mitre = rule.get("mitre") or {}

    return {
        "alert_id": alert.get("id"),
        "timestamp": alert.get("timestamp"),
        "source": "wazuh",
        "entity": entity,
        "entity_type": entity_type,
        "user": user,
        "host": agent.get("name"),
        "agent_id": agent.get("id"),
        "src_ip": src_ip,
        "rule_id": rule.get("id"),
        "rule_level": rule.get("level"),
        "rule_description": rule.get("description"),
        "rule_groups": rule.get("groups") or [],
        "mitre_ids": mitre.get("id") or [],
        "mitre_tactics": mitre.get("tactic") or [],
        "decoder": _get(alert, "decoder.name"),
        "location": alert.get("location"),
        "full_log": alert.get("full_log"),
    }


def build_alert_query(
    since: Optional[str] = None,
    until: Optional[str] = None,
    min_level: int = 0,
    groups: Optional[List[str]] = None,
) -> Dict[str, Any]:
    '''
    build the opensearch bool query for fetching alerts
    '''
    filters: List[Dict[str, Any]] = []
    if since or until:
        rng: Dict[str, str] = {}
        if since:
            rng["gte"] = since
        if until:
            rng["lt"] = until
        filters.append({"range": {"timestamp": rng}})
    if min_level > 0:
        filters.append({"range": {"rule.level": {"gte": min_level}}})
    if groups:
        filters.append({"terms": {"rule.groups": groups}})
    return {"bool": {"filter": filters}} if filters else {"match_all": {}}


class WazuhConnector:
    '''
    reads alerts from the wazuh indexer over its rest api.
    credentials come from the constructor or WAZUH_INDEXER_* env vars.
    '''

    def __init__(
        self,
        url: Optional[str] = None,
        username: Optional[str] = None,
        password: Optional[str] = None,
        verify_tls: Optional[bool] = None,
        index_pattern: str = "wazuh-alerts-*",
        session: Any = None,
        timeout: int = 60,
    ):
        self.url = (url or os.getenv("WAZUH_INDEXER_URL", "https://localhost:9200")).rstrip("/")
        self.username = username or os.getenv("WAZUH_INDEXER_USER", "admin")
        self.password = password if password is not None else os.getenv("WAZUH_INDEXER_PASSWORD", "")
        if verify_tls is None:
            verify_tls = os.getenv("WAZUH_VERIFY_TLS", "true").lower() not in ("0", "false", "no")
        self.verify_tls = verify_tls
        if not self.verify_tls:
            # one clear warning instead of an InsecureRequestWarning per request
            logger.warning("wazuh tls verification is disabled; use only for lab setups")
            try:
                import urllib3
                urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
            except ImportError:
                pass
        self.index_pattern = index_pattern
        self.timeout = timeout
        self._session = session

    @property
    def session(self):
        if self._session is None:
            import requests
            self._session = requests.Session()
        return self._session

    def _request(self, method: str, path: str, body: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        resp = self.session.request(
            method,
            f"{self.url}{path}",
            json=body,
            auth=(self.username, self.password),
            verify=self.verify_tls,
            timeout=self.timeout,
        )
        resp.raise_for_status()
        return resp.json()

    def ping(self) -> Dict[str, Any]:
        '''
        check connectivity; returns cluster name and version
        '''
        info = self._request("GET", "/")
        return {
            "cluster_name": info.get("cluster_name"),
            "version": (info.get("version") or {}).get("number"),
        }

    def iter_alerts(
        self,
        since: Optional[str] = None,
        until: Optional[str] = None,
        min_level: int = 0,
        groups: Optional[List[str]] = None,
        page_size: int = 1000,
        max_alerts: Optional[int] = None,
    ) -> Iterator[Dict[str, Any]]:
        '''
        stream raw alerts oldest-first using search_after pagination
        '''
        body: Dict[str, Any] = {
            "size": page_size,
            "query": build_alert_query(since, until, min_level, groups),
            "sort": [{"timestamp": "asc"}, {"_doc": "asc"}],
        }
        fetched = 0
        while True:
            hits = self._request("POST", f"/{self.index_pattern}/_search", body)["hits"]["hits"]
            if not hits:
                return
            for hit in hits:
                yield hit["_source"]
                fetched += 1
                if max_alerts is not None and fetched >= max_alerts:
                    return
            if len(hits) < page_size:
                return
            body["search_after"] = hits[-1]["sort"]

    def fetch_events(self, **kwargs) -> List[Dict[str, Any]]:
        '''
        fetch alerts and return them normalized as openuba events
        '''
        return [normalize_alert(a) for a in self.iter_alerts(**kwargs)]

    def sync_to_elasticsearch(
        self,
        es_connector: Any,
        index: str = "openuba-events",
        **kwargs,
    ) -> Dict[str, Any]:
        '''
        pull alerts from wazuh and bulk index them as openuba events
        '''
        events = self.fetch_events(**kwargs)
        if not events:
            return {"fetched": 0, "success": 0, "failed": 0}
        result = es_connector.bulk_index(events, index, id_field="alert_id")
        return {"fetched": len(events), "success": result["success"], "failed": result["failed"]}


def anomaly_to_wazuh_event(anomaly: Dict[str, Any]) -> Dict[str, Any]:
    '''
    shape an openuba anomaly for wazuh. the top-level "openuba" key is what
    the shipped rules key on.
    '''
    return {
        "openuba": {
            "timestamp": anomaly.get("timestamp") or datetime.now(timezone.utc).isoformat(),
            "entity": anomaly.get("entity") or anomaly.get("entity_id"),
            "entity_type": anomaly.get("entity_type", "user"),
            "model": anomaly.get("model") or anomaly.get("model_name"),
            "risk_score": float(anomaly.get("risk_score", anomaly.get("score", 0)) or 0),
            "description": anomaly.get("description", ""),
            "anomaly_id": str(anomaly.get("id", "")),
        }
    }


class WazuhEmitter:
    '''
    sends openuba anomalies to wazuh as json: appended to a file that a wazuh
    agent monitors (localfile, log_format json) and/or sent over syslog udp to
    a wazuh manager remote syslog listener.
    '''

    def __init__(
        self,
        file_path: Optional[str] = None,
        syslog_host: Optional[str] = None,
        syslog_port: int = 514,
    ):
        self.file_path = file_path or os.getenv("WAZUH_EMIT_FILE")
        self.syslog_host = syslog_host or os.getenv("WAZUH_SYSLOG_HOST")
        self.syslog_port = int(os.getenv("WAZUH_SYSLOG_PORT", syslog_port))

    def emit(self, anomaly: Dict[str, Any]) -> bool:
        '''
        emit one anomaly; returns True if at least one sink accepted it
        '''
        line = json.dumps(anomaly_to_wazuh_event(anomaly), default=str, separators=(",", ":"))
        ok = False
        if self.file_path:
            with open(self.file_path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
            ok = True
        if self.syslog_host:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                # RFC3164 (PRI, "Mmm dd hh:mm:ss", host, tag) so the wazuh syslog predecoder
                # extracts program_name=openuba and hands the bare json to the json decoder
                stamp = datetime.now().strftime("%b %e %H:%M:%S")
                msg = f"<14>{stamp} {socket.gethostname()} openuba: {line}"
                sock.sendto(msg.encode(), (self.syslog_host, self.syslog_port))
                ok = True
            finally:
                sock.close()
        if not ok:
            logger.warning("wazuh emitter has no sink configured (WAZUH_EMIT_FILE / WAZUH_SYSLOG_HOST)")
        return ok
