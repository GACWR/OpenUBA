'''
Copyright 2019-Present The OpenUBA Platform Authors
wazuh siem integration

inbound:  read alerts from the wazuh indexer (opensearch) and normalize them into
          openuba behavior events. wazuh 4.x: wazuh-alerts-*; wazuh 5.x: findings in
          wazuh-findings-v5-* (wazuh common schema). the flavor is auto-detected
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


# wazuh 5 rules carry a keyword severity instead of a 0-16 number. the number is
# the middle of the 4.x band for that keyword so min_level / high-level features
# (>= 10) keep their meaning
LEVEL_NUMBERS = {"informational": 2, "low": 5, "medium": 8, "high": 12, "critical": 15}
# lowest 4.x number of each band, used to turn min_level into keywords
LEVEL_FLOORS = {"informational": 1, "low": 4, "medium": 7, "high": 10, "critical": 14}


def levels_at_least(min_level: int) -> List[str]:
    '''
    wazuh 5 severity keywords whose band reaches min_level (a 4.x number)
    '''
    return [name for name, hi in (
        ("informational", 3), ("low", 6), ("medium", 9), ("high", 13), ("critical", 16),
    ) if hi >= min_level]


# ecs fields that name the acting account in a wazuh 5 document, best first
FINDING_USER_FIELDS = [
    "user.name", "user.target.name", "source.user.name", "destination.user.name",
]


def _usable_ip(value: Any) -> bool:
    '''
    false for placeholders such as 0.0.0.0 and :: (unspecified) that DNS and firewall logs carry
    '''
    import ipaddress
    try:
        return not ipaddress.ip_address(str(value).strip()).is_unspecified
    except ValueError:
        return bool(str(value or "").strip())


def _as_list(value: Any) -> List[Any]:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _dns_query(doc: Dict[str, Any]) -> Optional[str]:
    '''
    the name a DNS event asked for (lower case, no trailing dot), None for any other event
    '''
    name = _get(doc, "dns.question.name")
    text = str(name).strip().rstrip(".").lower() if name else ""
    return text or None


def normalize_finding(doc: Dict[str, Any]) -> Dict[str, Any]:
    '''
    convert a wazuh 5 finding (_source of wazuh-findings-v5-*) into an openuba
    event with the same shape normalize_alert produces. the entity is user.name
    when present, else the agent (host).
    '''
    w = doc.get("wazuh") or {}
    agent = w.get("agent") or {}
    rule = w.get("rule") or {}
    event = doc.get("event") or {}

    user = None
    candidates = [_get(doc, f) for f in FINDING_USER_FIELDS]
    candidates += _as_list(_get(doc, "related.user"))
    # events that act on a group (windows 4799 "group membership enumerated") carry the group in
    # user.target.name; it is not an account, so it must never become the entity
    group_names = {
        str(g).strip().lower()
        for g in (_get(doc, "group.name"), _get(doc, "user.target.group.name"), _get(doc, "user.group.name"))
        if g
    }
    for value in candidates:
        text = str(value or "").strip()
        if text and text.lower() not in IGNORED_USERS and not text.endswith("$") \
                and text.lower() not in group_names:
            user = text
            break
    src_ip = _get(doc, "source.ip")
    categories = [str(c).lower() for c in _as_list(event.get("category"))]
    if user:
        entity, entity_type = user, "user"
    elif src_ip and "network" in categories and _usable_ip(src_ip):
        # firewall / network events have no account: the client address tells actors
        # apart, where the agent name would lump the whole network into one entity
        entity, entity_type = str(src_ip), "ip"
    else:
        entity = agent.get("name") or agent.get("id")
        entity_type = "host"

    level_name = str(rule.get("level") or "").lower()
    mitre = rule.get("mitre") or {}
    tags = [str(t) for t in (rule.get("tags") or [])]
    groups = [t for t in tags if t.lower() not in LEVEL_NUMBERS and not t.lower().startswith("attack.")]
    action = str(event.get("action") or "").replace("_", "-").lower()
    failed_login = "authentication-fail" in action or (
        "authentication" in categories and str(event.get("outcome") or "").lower() == "failure"
    )
    if failed_login and "authentication_failed" not in groups:
        groups.append("authentication_failed")
    decoders = (w.get("integration") or {}).get("decoders") or []
    integration = (w.get("integration") or {}).get("name")

    return {
        "alert_id": (w.get("event") or {}).get("id") or event.get("doc_id"),
        "timestamp": doc.get("@timestamp"),
        "source": "wazuh",
        "entity": entity,
        "entity_type": entity_type,
        "user": user,
        "host": agent.get("name"),
        "agent_id": agent.get("id"),
        "src_ip": src_ip,
        "rule_id": rule.get("id"),
        "rule_level": LEVEL_NUMBERS.get(level_name),
        "rule_description": rule.get("title"),
        "rule_groups": groups,
        "mitre_ids": (mitre.get("technique") or {}).get("id") or [],
        "mitre_tactics": (mitre.get("tactic") or {}).get("name") or [],
        "decoder": decoders[0] if decoders else None,
        "integration": integration,
        "location": (w.get("protocol") or {}).get("location"),
        "dns_query": _dns_query(doc),
        "full_log": event.get("original") or doc.get("message"),
    }


def _richness(event: Dict[str, Any]) -> int:
    '''
    how much the decoder extracted: a named user beats a client address beats the bare host
    '''
    return (4 if event.get("user") else 0) + (2 if event.get("src_ip") else 0) + (
        1 if event.get("entity_type") != "host" else 0
    )


def dedupe_events(events: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    '''
    wazuh 5 can decode the same log line in more than one integration (a catch-all decoder plus the
    built-in one), storing one event per integration. keep only the copies from the integration that
    extracted the most; ties go to an integration other than "openuba" (the lab catch-all).

    only events that differ by integration are collapsed: identical lines inside one integration
    are real repeats and all stay, so counts are not lowered. events without a log line or an
    integration name are left alone. the order of the input is kept.
    '''
    groups: Dict[Any, Dict[str, List[Dict[str, Any]]]] = {}
    for e in events:
        if not e.get("full_log") or not e.get("integration"):
            continue
        key = (e.get("agent_id"), e.get("location"), e["full_log"])
        groups.setdefault(key, {}).setdefault(e["integration"], []).append(e)

    drop = set()
    for by_integration in groups.values():
        if len(by_integration) < 2:
            continue
        best = max(
            by_integration,
            key=lambda name: (max(_richness(e) for e in by_integration[name]), name != "openuba", name),
        )
        for name, docs in by_integration.items():
            if name != best:
                drop.update(id(e) for e in docs)
    return [e for e in events if id(e) not in drop]


def build_finding_query(
    since: Optional[str] = None,
    until: Optional[str] = None,
    min_level: int = 0,
    groups: Optional[List[str]] = None,
) -> Dict[str, Any]:
    '''
    build the opensearch bool query for fetching wazuh 5 findings
    '''
    filters: List[Dict[str, Any]] = []
    if since or until:
        rng: Dict[str, str] = {}
        if since:
            rng["gte"] = since
        if until:
            rng["lt"] = until
        filters.append({"range": {"@timestamp": rng}})
    if min_level > 0:
        filters.append({"terms": {"wazuh.rule.level": levels_at_least(min_level)}})
    if groups:
        filters.append({"terms": {"wazuh.rule.tags": groups}})
    # the anomalies OpenUBA emitted come back as events/findings (event.module "openuba"): reading
    # them would feed the detector its own output
    query: Dict[str, Any] = {"bool": {"must_not": [{"term": {"event.module": "openuba"}}]}}
    if filters:
        query["bool"]["filter"] = filters
    return query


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
        index_pattern: Optional[str] = None,
        session: Any = None,
        timeout: int = 60,
        flavor: Optional[str] = None,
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
        # "4x" reads wazuh-alerts-* (the default, so existing setups keep working),
        # "5x" reads wazuh-findings-v5-*, "auto" asks the indexer on first use.
        # unset means WAZUH_FLAVOR
        flavor = (flavor or os.getenv("WAZUH_FLAVOR") or "4x").lower()
        if flavor not in ("4x", "5x", "auto"):
            raise ValueError("flavor must be '4x', '5x' or 'auto'")
        self._flavor = None if flavor == "auto" else flavor
        self._index_pattern = index_pattern
        self.timeout = timeout
        self._session = session

    @property
    def flavor(self) -> str:
        '''
        "4x" or "5x"; in auto mode "5x" when the indexer holds wazuh 5 findings
        '''
        if self._flavor is None:
            if self._index_pattern:
                # findings-v5-* and events-v5-* share the wazuh common schema (ecs fields)
                self._flavor = "5x" if "-v5-" in self._index_pattern else "4x"
            else:
                try:
                    self._request("GET", "/wazuh-findings-v5-*/_count")
                    self._flavor = "5x"
                except Exception:
                    self._flavor = "4x"
        return self._flavor

    @property
    def index_pattern(self) -> str:
        return self._index_pattern or (
            "wazuh-findings-v5-*" if self.flavor == "5x" else "wazuh-alerts-*"
        )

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
        v5 = self.flavor == "5x"
        build = build_finding_query if v5 else build_alert_query
        body: Dict[str, Any] = {
            "size": page_size,
            "query": build(since, until, min_level, groups),
            "sort": [{"@timestamp" if v5 else "timestamp": "asc"}, {"_doc": "asc"}],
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
        if self.flavor == "5x":
            return dedupe_events([normalize_finding(a) for a in self.iter_alerts(**kwargs)])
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
                # bare json on purpose: wazuh's builtin "json" decoder only matches a line that
                # starts with "{". a syslog header (even valid RFC3164) leaves "No decoder matched"
                # and rules 100900/100901 never fire (verified with wazuh-logtest on 4.14).
                msg = line
                sock.sendto(msg.encode(), (self.syslog_host, self.syslog_port))
                ok = True
            finally:
                sock.close()
        if not ok:
            logger.warning("wazuh emitter has no sink configured (WAZUH_EMIT_FILE / WAZUH_SYSLOG_HOST)")
        return ok
