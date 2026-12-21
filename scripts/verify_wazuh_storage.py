'''
Copyright 2019-Present The OpenUBA Platform Authors
live check of the Wazuh incremental sync against a real PostgreSQL and
Elasticsearch (cursor store + idempotent indexing), then a full sync from a
live Wazuh indexer.

environment (credentials never go in arguments):
    DATABASE_URL=postgresql://user:pass@host:5432/dbname      (disposable database!)
    ELASTICSEARCH_HOST=http://host:9201
    WAZUH_INDEXER_URL / WAZUH_INDEXER_USER / WAZUH_INDEXER_PASSWORD / WAZUH_VERIFY_TLS
usage:
    python scripts/verify_wazuh_storage.py            # storage checks only
    python scripts/verify_wazuh_storage.py --wazuh    # + full sync from Wazuh

it creates the integration_settings table if missing, uses the test index
"openuba-events-verify", and removes the wazuh cursor row and test index at the end.
'''

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

TEST_INDEX = "openuba-events-verify"
results = []


def check(name: str, ok: bool) -> None:
    results.append(ok)
    print(("PASS " if ok else "FAIL ") + name)


def main() -> int:
    if not os.getenv("DATABASE_URL") or not os.getenv("ELASTICSEARCH_HOST"):
        print("set DATABASE_URL and ELASTICSEARCH_HOST first")
        return 2

    from sqlalchemy import text
    from core.db import get_db_context
    from core.db.connection import engine
    from core.db.models import IntegrationSetting
    from core.integrations.elasticsearch import ElasticsearchConnector
    from core.services.wazuh_sync import DbCursorStore, WazuhSyncService, INTEGRATION_TYPE

    # ---- postgres cursor store
    IntegrationSetting.__table__.create(bind=engine, checkfirst=True)
    store = DbCursorStore()
    with get_db_context() as db:
        db.execute(text("DELETE FROM integration_settings WHERE integration_type = :t"), {"t": INTEGRATION_TYPE})

    check("postgres: empty cursor is None", store.get() is None)
    store.set("2026-01-01T00:00:00.000Z")
    check("postgres: insert then read", store.get() == "2026-01-01T00:00:00.000Z")
    with get_db_context() as db:
        db.execute(
            text("UPDATE integration_settings SET config = config || '{\"keep\": true}'::jsonb WHERE integration_type = :t"),
            {"t": INTEGRATION_TYPE},
        )
    store.set("2026-02-02T00:00:00.000Z")
    check("postgres: update advances cursor", store.get() == "2026-02-02T00:00:00.000Z")
    with get_db_context() as db:
        cfg = db.execute(
            text("SELECT config FROM integration_settings WHERE integration_type = :t"), {"t": INTEGRATION_TYPE}
        ).fetchone()[0]
        n = db.execute(
            text("SELECT count(*) FROM integration_settings WHERE integration_type = :t"), {"t": INTEGRATION_TYPE}
        ).fetchone()[0]
    check("postgres: other config keys preserved", cfg.get("keep") is True)
    check("postgres: single row (upsert, no duplicates)", n == 1)

    # ---- elasticsearch idempotent indexing
    es = ElasticsearchConnector()
    es.connect()
    es.delete_index(TEST_INDEX)
    docs = [{"alert_id": "id-1", "entity": "a"}, {"alert_id": "id-2", "entity": "b"}]
    r1 = es.bulk_index(docs, TEST_INDEX, id_field="alert_id")
    r2 = es.bulk_index(docs, TEST_INDEX, id_field="alert_id")
    es.client.indices.refresh(index=TEST_INDEX)
    count = es.client.count(index=TEST_INDEX)["count"]
    check("elasticsearch: bulk index succeeds", r1["failed"] == 0 and r2["failed"] == 0)
    check("elasticsearch: re-index is idempotent (2 docs, not 4)", count == 2)
    check("elasticsearch: _id equals alert_id", es.client.get(index=TEST_INDEX, id="id-1")["_source"]["entity"] == "a")
    es.delete_index(TEST_INDEX)

    # ---- full sync from a live wazuh (optional)
    if "--wazuh" in sys.argv:
        from core.integrations.wazuh import WazuhConnector

        with get_db_context() as db:
            db.execute(text("DELETE FROM integration_settings WHERE integration_type = :t"), {"t": INTEGRATION_TYPE})
        svc = WazuhSyncService(WazuhConnector(), es, store, index=TEST_INDEX, initial_lookback_hours=24 * 30)
        first = svc.run_once()
        es.client.indices.refresh(index=TEST_INDEX)
        c1 = es.client.count(index=TEST_INDEX)["count"]
        second = svc.run_once()
        es.client.indices.refresh(index=TEST_INDEX)
        c2 = es.client.count(index=TEST_INDEX)["count"]
        print("run 1:", first, "docs in index:", c1)
        print("run 2:", second, "docs in index:", c2)
        check("full sync: first run indexed everything", first["failed"] == 0 and c1 == first["fetched"] > 0)
        check("full sync: cursor persisted in postgres", store.get() == first["cursor"])
        check("full sync: second run fetched less and added no duplicates",
              second["fetched"] < first["fetched"] and c2 == c1)
        es.delete_index(TEST_INDEX)

    # ---- cleanup
    with get_db_context() as db:
        db.execute(text("DELETE FROM integration_settings WHERE integration_type = :t"), {"t": INTEGRATION_TYPE})

    print(f"\n{sum(results)}/{len(results)} checks passed")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
