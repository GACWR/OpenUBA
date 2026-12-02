'''
Copyright 2019-Present The OpenUBA Platform Authors
live smoke test for the Wazuh integration.

usage (credentials come from the environment, never from arguments):
    set WAZUH_INDEXER_URL=https://<wazuh-host>:9200
    set WAZUH_INDEXER_USER=admin
    set WAZUH_INDEXER_PASSWORD=...
    set WAZUH_VERIFY_TLS=false        (only for self-signed lab certs)
    python scripts/verify_wazuh.py [max_alerts]
'''

import sys
from collections import Counter
from pathlib import Path

# allow running as `python scripts/verify_wazuh.py` from any directory
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.integrations.wazuh import WazuhConnector


def main() -> int:
    max_alerts = int(sys.argv[1]) if len(sys.argv) > 1 else 200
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


if __name__ == "__main__":
    sys.exit(main())
