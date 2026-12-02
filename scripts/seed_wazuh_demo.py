'''
Copyright 2019-Present The OpenUBA Platform Authors
inject SYNTHETIC Wazuh-shaped events into the openuba-events index so the
behavior detector can be demonstrated without real attacks.

  python scripts/seed_wazuh_demo.py            # add demo events
  python scripts/seed_wazuh_demo.py --remove   # delete them again (events and the anomalies stored from them)

environment: ELASTICSEARCH_HOST (default http://localhost:9200)
Every document carries demo=true; nothing else in the index is touched.
Entities: "demo-alice" (steady), "demo-bob" (steady, then an SSH brute-force burst
in the most recent hour), "demo-carol" (steady).
'''

import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.integrations.elasticsearch import ElasticsearchConnector

INDEX = "openuba-events"


def event(entity, ts, rule="5710", level=5, ip="10.0.0.5", groups=None, tactics=None):
    return {
        "alert_id": f"demo-{uuid.uuid4()}",
        "demo": True,
        "source": "wazuh",
        "timestamp": ts.strftime("%Y-%m-%dT%H:%M:%S.") + f"{ts.microsecond // 1000:03d}+0000",
        "entity": entity,
        "entity_type": "user",
        "user": entity,
        "host": "demo-host",
        "src_ip": ip,
        "rule_id": rule,
        "rule_level": level,
        "rule_description": "demo event",
        "rule_groups": groups or ["syslog", "sshd"],
        "mitre_ids": [],
        "mitre_tactics": tactics or [],
    }


def build_events(now: datetime):
    start = now.replace(minute=0, second=0, microsecond=0) - timedelta(hours=24)
    docs = []
    for user in ("demo-alice", "demo-bob", "demo-carol"):
        for h in range(24):  # a normal day: ~2-3 low-severity alerts per hour
            for i in range(2 + (h % 2)):
                docs.append(event(user, start + timedelta(hours=h, minutes=7 + i * 17)))
    burst_hour = start + timedelta(hours=24)  # the current hour
    for i in range(60):  # demo-bob: failed logins from many IPs, escalating rules
        docs.append(event(
            "demo-bob", burst_hour + timedelta(seconds=i * 20), rule=str(5710 + i % 6), level=10,
            ip=f"203.0.113.{i % 40}", groups=["sshd", "authentication_failed"], tactics=["Credential Access"],
        ))
    return docs


def main() -> int:
    es = ElasticsearchConnector()
    es.connect()
    if "--remove" in sys.argv:
        es.client.indices.refresh(index=INDEX)
        r = es.client.delete_by_query(index=INDEX, query={"term": {"demo": True}}, refresh=True)
        print("removed demo documents:", r["deleted"])
        # anomalies already stored in postgres from the demo entities (their events are gone now)
        try:
            from sqlalchemy import text
            from core.db import get_db_context
            with get_db_context() as db:
                n = db.execute(text("DELETE FROM anomalies WHERE entity_id LIKE 'demo-%'")).rowcount
            print("removed demo anomalies from postgres:", n)
        except Exception as exc:  # no db reachable from here (e.g. run outside the backend container)
            print("could not clean postgres anomalies:", exc)
        return 0
    docs = build_events(datetime.now(timezone.utc))
    res = es.bulk_index(docs, INDEX, id_field="alert_id")
    es.client.indices.refresh(index=INDEX)
    print(f"indexed {res['success']} demo events ({res['failed']} failed) into {INDEX}")
    return 0 if res["failed"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
