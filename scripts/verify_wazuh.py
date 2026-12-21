'''
Copyright 2019-Present The OpenUBA Platform Authors
live smoke test for the Wazuh integration.

usage (credentials come from the environment, never from arguments):
    set WAZUH_INDEXER_URL=https://<wazuh-host>:9200
    set WAZUH_INDEXER_USER=admin
    set WAZUH_INDEXER_PASSWORD=...
    set WAZUH_VERIFY_TLS=false        (only for self-signed lab certs)
    python scripts/verify_wazuh.py [max_alerts]
    python scripts/verify_wazuh.py --incremental   (cursor + idempotency check)
'''

import sys
from collections import Counter
from pathlib import Path

# allow running as `python scripts/verify_wazuh.py` from any directory
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.integrations.wazuh import WazuhConnector


def main() -> int:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    max_alerts = int(args[0]) if args else 200
    c = WazuhConnector()
    print(f"indexer: {c.url} (verify_tls={c.verify_tls})")
    print("ping:", c.ping())

    events = c.fetch_events(max_alerts=max_alerts, page_size=50)
    print(f"fetched {len(events)} events (page_size=50 to exercise pagination)")
    if not events:
        print("no alerts found in", c.index_pattern)
        return 1

    types = Counter(e["entity_type"] for e in events)
    print("entity types:", dict(types))
    print("distinct entities:", len({e["entity"] for e in events}))
    stamps = [e["timestamp"] for e in events if e["timestamp"]]
    print("ordered oldest-first:", stamps == sorted(stamps))
    print("sample:", {k: events[0][k] for k in ("timestamp", "entity", "entity_type", "rule_id", "rule_level", "host")})
    return 0


def incremental() -> int:
    '''
    run the incremental sync twice against the live indexer using a throwaway
    cursor file and an in-memory stand-in for elasticsearch. the second run
    should only re-read the overlap window.
    '''
    import os
    import tempfile
    from core.services.wazuh_sync import FileCursorStore, WazuhSyncService

    class FakeEs:
        def __init__(self):
            self.docs = {}

        def bulk_index(self, documents, index, doc_type=None, id_field=None):
            for d in documents:
                self.docs[d[id_field]] = d
            return {"success": len(documents), "failed": 0, "errors": []}

    es = FakeEs()
    path = os.path.join(tempfile.mkdtemp(), "cursor.json")
    svc = WazuhSyncService(WazuhConnector(), es, FileCursorStore(path), initial_lookback_hours=24 * 30)
    first = svc.run_once()
    print("run 1:", first, "unique docs:", len(es.docs))
    second = svc.run_once()
    print("run 2:", second, "unique docs:", len(es.docs))
    print("idempotent (no duplicates after re-read):", len(es.docs) <= first["fetched"])
    print("second run fetched fewer than first:", second["fetched"] < max(first["fetched"], 1) or first["fetched"] == 0)
    return 0


if __name__ == "__main__":
    sys.exit(incremental() if "--incremental" in sys.argv else main())
