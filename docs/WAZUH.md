# OpenUBA + Wazuh

OpenUBA works with [Wazuh](https://wazuh.com) in both directions:

```
Wazuh agents -> Wazuh manager -> Wazuh indexer (wazuh-alerts-*)
                                      |  (1) pull alerts
                                      v
                                   OpenUBA  -> models -> anomalies / risk scores
                                      |  (2) push anomalies (JSON file / syslog)
                                      v
                          Wazuh rules 100900/100901 -> Wazuh alerts & dashboards
```

## 1. Wazuh alerts -> OpenUBA events

`core/integrations/wazuh.py` reads alerts from the Wazuh indexer (OpenSearch REST API) and
normalizes them into OpenUBA events. The entity is the user when one can be found
(`data.dstuser`, `data.srcuser`, Windows `targetUserName`/`subjectUserName`, AWS, Office 365,
GCP, auditd), otherwise the agent host. Each event keeps the rule id/level/groups, MITRE ids,
source IP, decoder, location and full log.

Configuration (environment variables):

| Variable | Default | Notes |
| --- | --- | --- |
| `WAZUH_INDEXER_URL` | `https://localhost:9200` | Wazuh indexer |
| `WAZUH_INDEXER_USER` | `admin` | use a read-only role in production |
| `WAZUH_INDEXER_PASSWORD` | empty | never commit this |
| `WAZUH_VERIFY_TLS` | `true` | set `false` only for lab setups with self-signed certs |

The connection can also be set in the UI: **Settings > Integrations > Wazuh** (indexer URL, username,
password, TLS verification, *Test Connection*). It is stored in `integration_settings` and used by the
API and the scheduler from the next run, with no restart. When that integration is enabled and has a URL it
wins; otherwise the `WAZUH_INDEXER_*` variables above are used, so existing setups keep working. The
password is masked when read back, and saving the form keeps the stored password and the sync cursor.

API (requires `settings` permission):

```
GET  /api/v1/wazuh/status
POST /api/v1/wazuh/sync   {"since": "2026-01-01T00:00:00Z", "min_level": 5, "groups": ["authentication_failed"]}
```

`sync` bulk-indexes the normalized events into the `openuba-events` Elasticsearch index, where
existing OpenUBA datasets and models can use them. From Python:

```python
from core.integrations import WazuhConnector
events = WazuhConnector().fetch_events(since="2026-01-01T00:00:00Z", min_level=5)
```

### Incremental sync

`POST /api/v1/wazuh/sync/incremental` pulls only alerts newer than a stored cursor, so it can be
called repeatedly (or scheduled). `GET /api/v1/wazuh/sync/state` shows the cursor.

- The cursor is the newest alert timestamp already indexed. The first run looks back 24 hours.
- Each run re-reads a 60 s overlap window so alerts Wazuh indexed late are not missed; documents are
  indexed with the Wazuh alert id as `_id`, so the overlap never creates duplicates.
- The cursor only advances when every document was indexed; a failed run is retried from the same point.
- Storage: the `integration_settings` table (`integration_type = 'wazuh'`, `config.sync_cursor`), or a
  JSON file when `WAZUH_SYNC_CURSOR_FILE` is set.
- Scheduling: set `WAZUH_SYNC_INTERVAL_SECONDS` (e.g. `60`) to run it in the background; optional
  `WAZUH_SYNC_MIN_LEVEL` and `WAZUH_SYNC_GROUPS` (comma separated) filter what is synced.

## Detecting anomalies from Wazuh data

`core/detection/wazuh_behavior.py` is a white-box, per-entity behavior baseline. Alerts are grouped per
entity (user, else host) and time window (default 1 h). Each window gets features: alert count, distinct
rules, distinct source IPs, max/mean rule level, authentication failures, high-severity alerts and MITRE
tactics. A window is compared with the entity's **own history** (median / MAD robust z-score; only
increases count) or, for entities with fewer than 6 windows, with its **peers** of the same type. The risk
score (0-100) is `100 * (1 - exp(-z / 4))`; `details.reason` lists the features that deviated
(e.g. `n_auth_fail=60 (usual 0)`).

- `POST /api/v1/wazuh/detect` scores the synced events, stores **new** anomalies (visible in the Anomalies
  page; the same entity + window is never reported twice) and, with `WAZUH_DETECT_EMIT=true`, sends them
  back to Wazuh (section 2). Only windows from the last `WAZUH_DETECT_REPORT_HOURS` (24) are reported.
- Automatic: `WAZUH_SYNC_INTERVAL_SECONDS=60` + `WAZUH_DETECT_ENABLED=true` syncs and then detects every minute.
- Same engine as the `wazuh-behavior-anomaly` library model for sandboxed/Kubernetes execution.
- Demo without real attacks: `scripts/seed_wazuh_demo.py` injects synthetic events (user `demo-bob` gets an
  SSH brute-force burst); `--remove` deletes them.

Limits: it needs a few hours of history to learn what is normal; a brand-new Wazuh install produces few
baselines. It sees only what Wazuh alerts on (rule-matched events), not raw logs.

## 2. OpenUBA anomalies -> Wazuh

`WazuhEmitter` writes each anomaly as one JSON line (`{"openuba": {...}}`) to a file and/or sends
it over syslog UDP:

| Variable | Purpose |
| --- | --- |
| `WAZUH_EMIT_FILE` | file a Wazuh agent monitors, e.g. `/var/log/openuba/anomalies.json` |
| `WAZUH_SYSLOG_HOST` / `WAZUH_SYSLOG_PORT` | Wazuh manager remote syslog listener (default port 514) |

Manager side for syslog (`ossec.conf`, then restart the manager; publish `514/udp` when it runs in Docker):

```xml
<remote>
  <connection>syslog</connection>
  <port>514</port>
  <protocol>udp</protocol>
  <allowed-ips>192.168.3.0/24</allowed-ips>
</remote>
```

Check the whole path with `python scripts/verify_wazuh_emit.py` (needs `WAZUH_SYSLOG_HOST` and the indexer variables).

Install `integrations/wazuh/openuba_rules.xml` on the manager (instructions inside the file).
Rule `100900` fires for any OpenUBA anomaly; `100901` (level 8, MITRE T1078) fires when the risk
score is 70 or higher.

## Verified against a live Wazuh

- Indexer 7.10.2 / manager 4.14.6 (Docker single-node): `scripts/verify_wazuh.py` fetched 200 alerts
  across 4 pages, oldest-first. Only manager-host alerts existed, so user extraction is covered by
  unit tests only.
- Rules: `integrations/wazuh/sample_anomalies.json` pasted into Wazuh's Ruleset Test (wazuh-logtest)
  fires 100901 (level 8, T1078) for risk 91.5 and 100900 (level 3) for risk 42. Wazuh normalizes
  numbers (`91.5` -> `91.500000`, `42.0` -> `42`); the score regex handles both.
- Incremental sync against real PostgreSQL 15 + Elasticsearch 8.11: `scripts/verify_wazuh_storage.py --wazuh`
  passed 11/11 (cursor insert/update/upsert in `integration_settings`, idempotent `_id` indexing, full sync:
  702 alerts first run, 5 on the second, 702 docs in the index, cursor persisted in Postgres).
  The background scheduler (`WAZUH_SYNC_INTERVAL_SECONDS`) is not yet exercised live.
- Emitter end to end (OpenUBA VM -> syslog UDP 514 -> Wazuh manager in Docker -> indexer):
  `scripts/verify_wazuh_emit.py` passed: a risk-91.5 anomaly fired rule 100901 (level 8) and a risk-42
  anomaly fired 100900 (level 3), both read back from `wazuh-alerts-*`. Findings: the syslog payload must be
  bare JSON, because the builtin `json` decoder only matches a line starting with `{` (with any syslog
  header wazuh-logtest reports "No decoder matched"); the manager needs one `<remote>` block with
  `<connection>syslog</connection>` and the UDP port published (`514:514/udp`); duplicate blocks log
  `Unable to Bind port '514'`.
- User extraction on real alerts: `scripts/simulate_ssh_attack.py` sent sshd syslog lines (40 failed logins for
  one user from 25 IPs, 1 successful login for another) to the manager. Wazuh's own sshd decoder produced rule 5710
  (`data.srcuser` + `data.srcip`) and 5715 (the user of a successful login is in `data.dstuser`); both normalized to
  `entity_type: user` with the right entity and source IP (PASSED against a live manager).
- Docker deployments: create `openuba_rules.xml` from the dashboard (Server management -> Rules) or
  mount it into the manager container at `/var/ossec/etc/rules/`; `docker cp` is lost when the
  container is recreated.

## Not covered yet

- Wazuh server API (port 55000) for agent inventory and active response.
- Prebuilt Wazuh dashboard for OpenUBA risk scores.
- Emitter via file + agent `localfile` (only the syslog path was tested end to end).
