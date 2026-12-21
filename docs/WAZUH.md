# OpenUBA + Wazuh

> **Wazuh versions.** Both directions are supported on 4.x and 5.0 (see "Not covered yet" for what was not run live on 5.0). Set `WAZUH_FLAVOR` for the pull direction
> (section 1): `4x` (default) reads the `wazuh-alerts-*` index, `5x` reads the findings in
> `wazuh-findings-v5-*` (Wazuh Common Schema: `user.name`, `source.ip`, `wazuh.rule.*`), `auto` asks the indexer.
> Section 2 (push) has a separate setup for each version.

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
| `WAZUH_FLAVOR` | `4x` (`auto` in `docker-compose.wazuh.yml`) | `4x` (alerts), `5x` (findings) or `auto` (probes `wazuh-findings-v5-*` once) |

On 5.0 the connector reads **findings** (events that matched a detector rule), the equivalent of 4.x alerts.
Severity keywords become numbers so `min_level` and the `n_high` feature keep working: informational 2, low 5,
medium 8, high 12, critical 15 (`min_level` is matched against the bands 1-3, 4-6, 7-9, 10-13, 14-16). Rule ids are UUIDs,
the entity is `user.name` (else the agent name), `rule_groups` comes from the rule tags (minus severity and
`attack.*` tags, plus `authentication_failed` when `event.action` is an authentication failure) and MITRE ids/tactics
from `wazuh.rule.mitre`. The 5.0 Docker deployment does not publish the indexer's 9200 port: add `ports: ["9200:9200"]`
to `wazuh.indexer` (or join OpenUBA to the Wazuh Compose network) before pointing `WAZUH_INDEXER_URL` at it.

Entity on 5.0, in order: the first of `user.name`, `user.target.name`, `source.user.name`, `destination.user.name`
or `related.user` that is not a placeholder or machine account (`entity_type: user`); else, for events whose
`event.category` contains `network` and that carry `source.ip`, that IP (`entity_type: ip`), so a firewall or DNS
log tells clients apart instead of becoming one `wazuh-host` entity; else the agent name (`host`).

**Findings or all events.** The default pattern reads findings (rule level, MITRE and tags feed the features).
Set the index pattern to `wazuh-events-v5-*` (Settings > Integrations > Wazuh, field *Alerts index pattern*) to read
every decoded event: any pattern containing `-v5-` is treated as 5.0. Events carry no rule, so `rule_level` is empty
(counted as 0) and the score rests on volume, distinct IPs, failed logins and the entity's own history. Expect many
more documents (DNS and firewall logs dominate) and mind the disk of the OpenUBA host: with Elasticsearch
over its flood-stage watermark the index turns read-only and every bulk write fails (`failed` equals `fetched` in
`/sync/incremental`) until space is freed and `index.blocks.read_only_allow_delete` is removed. Switching the pattern
keeps the cursor, so only new events are read; use `POST /sync` with `since` for a backlog. Do not mix findings and
events in one baseline for long: the same occurrence appears in both and inflates counts.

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

### Start with the machine

`docker-compose.wazuh.yml` sets `restart: unless-stopped` on every service, so the stack comes back after a
reboot or crash. Two requirements: the Docker daemon must start at boot (`sudo systemctl enable docker`), and
containers must have been created once with `up -d` (a restart policy does not create them). A container you
stop by hand (`docker stop`, `docker-compose stop`/`down`) stays stopped until you `up -d` again.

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

### Wazuh 4.x: manager syslog listener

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

### Wazuh 5.0: rsyslog, agent, decoder, Sigma rules and detector

Wazuh 5.0 removed the manager's syslog listener (`<remote><connection>syslog</connection>`), XML rules
and XML decoders. The path becomes: OpenUBA -> syslog UDP -> **rsyslog** on a host with a **Wazuh agent** ->
file -> agent `localfile` -> Engine decoder -> indexer -> detector -> finding. The emitter itself does not
change (`WAZUH_SYSLOG_HOST` points at the rsyslog host, port 514, bare JSON line).

1. **rsyslog** on the agent host writes the OpenUBA lines to a file and everything else to per-host files:

   ```
   module(load="imudp")
   module(load="imtcp")
   template(name="RemoteHostLogs" type="string" string="/var/log/remote/%FROMHOST-IP%.log")
   template(name="RawLine" type="string" string="%rawmsg%\n")
   ruleset(name="remote_in") {
     if ($rawmsg startswith "{\"openuba\"") then {
       action(type="omfile" file="/var/log/openuba/anomalies.json" template="RawLine")
       stop
     }
     action(type="omfile" dynaFile="RemoteHostLogs")
   }
   input(type="imudp" port="514" ruleset="remote_in")
   input(type="imtcp" port="514" ruleset="remote_in")
   ```

   Create `/var/log/openuba` and `/var/log/remote` owned by `syslog:adm` first (an existing file owned by
   root makes rsyslog fail with `Permission denied`), and restrict who may send with the host firewall
   (`<allowed-ips>` no longer exists).
2. **Agent** `localfile` for `/var/log/openuba/anomalies.json` (`<log_format>syslog</log_format>`). In 5.0 the
   agent is not installed with the manager; with Docker, run `wazuh/wazuh-agent` with a manager-minted
   enrollment token and mount the log directories read-only. The raw line is kept in `event.original`.
3. **Content** in `integrations/wazuh/wazuh5/`, created through the Indexer Content Manager API
   (`/_plugins/_content_manager/...`): `integration.json` (integration `openuba`, category `security`),
   `decoder.json` (decoder `decoder/openuba-anomaly/0`, no parent so it is the draft policy's root decoder,
   maps `openuba.entity` -> `user.name`, `openuba.risk_score` -> `event.risk_score`, the description ->
   `message`), `rule-anomaly.json` (replaces 100900, level low) and `rule-high-risk.json` (replaces 100901,
   level high, `event.risk_score >= 70`, MITRE T1078). Order: create the integration, `PUT /policy/draft`
   with that decoder's UUID as `root_decoder`, create decoder and rules, then promote draft -> test -> custom
   (`POST /promote`). Verify with `POST /logtest` (`space: test`) before promoting to custom.
4. **Detector** `detector.json`: create it with `POST /_plugins/_security_analytics/detectors`. Rules only
   produce findings once a detector for the integration runs; `custom_rules` take the Content Manager rule
   UUIDs, and the detector reads `wazuh-events-v5-security`.

Findings land in `wazuh-findings-v5-security-*`. Rule ids 100900/100901 no longer exist: rules are UUIDs and
alerts are called findings.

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

- Wazuh 5.0.0 (Docker single-node, manager/indexer/dashboard 5.0.0, agent 5.0.0 in a container): the
  emitter path was run live. Two anomalies sent over UDP 514 to rsyslog reached the agent, were decoded by
  `decoder/openuba-anomaly/0` and indexed in `wazuh-events-v5-security` (`user.name`, `event.risk_score`).
  The `openuba` detector produced 3 findings: risk 91.5 matched both rules, risk 42 only the anomaly rule.
  Logtest agreed before the detector was created. `scripts/verify_wazuh_emit.py` now reads findings on 5.0 (flavor auto-detected, rule titles instead of ids) and
  PASSED live against the 5.0.0 indexer: risk 91.5 fired "OpenUBA high risk behavior" (level high) and risk 42
  fired "OpenUBA behavior anomaly" (level low). Pitfalls hit on the way: the container's `WAZUH_FLAVOR=4x` default
  made the script read `wazuh-alerts-*` (compose now defaults to `auto`), and the finding lookup must match
  `user.name` (the decoder maps the entity there). `WazuhConnector(flavor="auto")` against the 5.0.0 indexer
  detected `5x`, fetched the 3 findings (jdoe level 5 and 12 with T1078, svc-backup level 5) and returned 1 for `min_level=10`.

- Whole loop on Wazuh 5.0.0 (OpenUBA VM with the `docker-compose.wazuh.yml` stack, `WAZUH_DETECT_EMIT=true`,
  `WAZUH_SYSLOG_HOST` set to the Wazuh host): the incremental sync indexed about 38k events (types `ip`, `host`, `user`);
  `scripts/simulate_ssh_attack.py` (40 failed logins for `mallory-ssh`) was scored 99.97 (`n_auth_fail=40`, usual 0),
  stored as an anomaly and emitted, and a traffic burst of `192.168.3.24` (74.72) did the same. Both showed up in
  `wazuh-findings-v5-security*` as "OpenUBA behavior anomaly" and "OpenUBA high risk behavior" (22 findings in 2 hours with
  the e2e tests). Rule ids are UUIDs: `d11f7635-1204-4e86-9f3d-7e219908550e` (anomaly, low) and
  `3d161b6c-482f-4457-9b6f-fe49b7987a79` (high risk, high) in that deployment; they change when the content is
  recreated, the titles do not. Risk 70 or more matches both rules, below 70 only the first.
- Gotchas met while doing it: the incremental sync failed on Wazuh 5 nanosecond timestamps (`...888564949+00:00`,
  fixed); the compose default `WAZUH_FLAVOR` was `4x`, so scripts in the container read `wazuh-alerts-*` (now `auto`);
  `docker-compose` 1.29 fails with `KeyError: 'ContainerConfig'` when recreating a container, so redeploy with `down`
  (never `-v`) and `up -d`, or use Compose v2; `lvextend -r` may not resize ext4 when `lvresize_fs_helper` is
  missing, run `resize2fs` on the logical volume.

- sshd decoder on 5.0: the first time we tried, Wazuh 5.0 had no decoder for sshd lines forwarded through rsyslog (RFC3339
  timestamp), so they were indexed with the root decoder only and `user.name` / `source.ip` stayed empty. Later the same lines
  were also decoded by the built-in `system-auth` decoder (integration `system-activity`, with `related.user`, `related.ip` and
  `event.reason`); we did not find out what changed (a content update after a restart is our guess). Check
  `wazuh.integration.decoders` on a recent sshd event before installing this one: if `system-auth` is there, the decoder below is
  redundant. `integrations/wazuh/wazuh5/decoder-sshd.json`
  (child of `decoder/lab-root/0`, check `contains("sshd[")`, `parse|event.original` for "Failed password for [invalid user] U from IP
  port N ssh2" and "Accepted password ...", then maps `event.category: authentication`, `event.action`, `event.outcome`,
  `process.name`) is installed by `scripts/install_wazuh5_sshd_decoder.py`: it creates the decoder in draft, promotes draft -> test,
  runs `POST /_plugins/_content_manager/logtest/normalization` on four sample lines and only promotes test -> custom with `--custom`
  (`--skip-create` resumes). The logtest extracted user, source ip and port, pid and outcome. After promoting to custom, a
  simulated attack (40 failed logins for `mallory-ssh2`, 1 login for `alice-lab`) reached OpenUBA as 40 `user` events with their
  source addresses and `authentication_failed`, scored 99.97 (`n_auth_fail=40`, usual 0), and was emitted back as a finding.
  Content Manager notes: the logtest answer is `message.output` on `/logtest/normalization`; a promotion preview must list only the
  new decoder and its integration (the script refuses other changes unless `--allow-other-changes`).
- The `openuba-anomaly` decoder (`integrations/wazuh/wazuh5/decoder.json`) writes the entity to the field that matches its
  type: `user.name` for `user`, `source.ip` for `ip`, `host.name` for `host` (it used to put every entity in `user.name`,
  so an IP looked like a user). It is a child of `decoder/lab-root/0`. Update an installed copy with
  `install_wazuh5_sshd_decoder.py --file integrations/wazuh/wazuh5/decoder.json --update-id <decoder uuid> --samples openuba`
  (draft -> test, logtest on three sample lines), then `--skip-create --custom --samples openuba` to promote. Anything that
  filtered OpenUBA anomalies on `user.name` must look at `source.ip` / `host.name` for those entity types.
- One log line can be decoded by more than one integration and stored once per integration (an sshd line was in
  `wazuh-events-v5-security` through the lab catch-all decoder and in `wazuh-events-v5-system-activity` through `system-auth`),
  which doubled `n_auth_fail`. `dedupe_events` in `core/integrations/wazuh.py` runs on every 5.x fetch: events with the same
  agent, file and log text from different integrations collapse to the copy that extracted the most (user, then source address,
  then entity type); a tie goes to the integration that is not `openuba`. Repeats of the same line inside one integration are
  real and all stay, so counts are not lowered. It works inside one fetch only: a copy that reaches the index in a later fetch
  than its twin is not removed (the 60 s overlap re-reads both, which covers the usual case).
- Cleaning up old duplicates: `dedupe_events` only affects what is read from now on, so `openuba-events` still holds the copies
  stored before it. `scripts/resync_wazuh_events.py` rebuilds the index from Wazuh in windows (default 6 h; a window is
  deduplicated as a whole). With no flags it is a dry run (raw vs kept events per window, nothing written). `--apply --backup`
  copies the index to `<index>-bak-<date>`, clears it, writes it again and moves the sync cursor only after every window
  succeeded; the backup is never removed by the script. On the lab VM the first dry run showed 44,595 raw events becoming
  30,534 (about a third were second copies). Check that the connector reads the events index (`--pattern wazuh-events-v5-*`) and
  not `wazuh-findings-v5-*`, because saved Settings only apply while the integration is enabled; otherwise the environment
  (and its default pattern) is used. A 24 h first sync is capped at 50,000 documents, so a larger backlog needs this script.
- The detector reads at most `WAZUH_DETECT_MAX_EVENTS` documents of `openuba-events` per run (default 500,000; it was a fixed
  50,000). The read is unordered, so a lower cap drops arbitrary events, not the oldest, and the run logs a warning when it
  cuts. The lab index had 52,994 documents, so about 3,000 were already ignored before the rebuild.
- Windows group events (4799, "group membership enumerated") put the group in `user.target.name` and `group.name`. When the
  actor was SYSTEM (ignored), the fallback to `user.target.name` turned the group into an entity: "Administradores" and
  "Operadores de cópia" scored 100 with 129 alerts each. A candidate that equals `group.name`, `user.target.group.name` or
  `user.group.name` is now never used as a user, so those events fall back to the agent host. Entities stored before the
  fix stay in `openuba-events` until it is rebuilt with `scripts/resync_wazuh_events.py`.
- The OpenUBA Elasticsearch (`9200`) and Kibana (`5601`) run without security and are published on every interface, so
  anything stored there is readable from the LAN without a login. This matters when events carry secrets: Wazuh also indexes
  the `sudo` log of the OpenUBA VM, and a password typed on a command line (`docker exec -e PASSWORD=...`) ends up in
  `openuba-events` (`full_log`). Never pass secrets as arguments or `-e` values; the scripts use the password saved in
  Settings. To keep both off the network set `ELASTICSEARCH_BIND=127.0.0.1` and `KIBANA_BIND=127.0.0.1` in `.env` (default
  is unchanged, `0.0.0.0`); the backend still reaches Elasticsearch over the compose network. Cleaning up a leak: delete the
  matching documents from the Wazuh events and findings indices and from `openuba-events` and its backups; do not edit
  `auth.log` or the journal (audit trail), only rotating the password closes those.
- Risk scale: the score was `100 * (1 - exp(-z/4))` over an unbounded robust z, which reaches 100.00 at z of about 20, so every
  real burst tied at 100 and the ranking could not tell a 40x spike from a 400x one. It is now identical up to the anomaly
  threshold (risk 70) and a slow tail above it, `100 - 30 * (z_knee / z)^(1/3)`: the set of anomalous windows is exactly the
  same, only the order above 70 changes. Examples (z of the top two features): 10 -> 76, 32 -> 84, 100 -> 89, 382 -> 93, 5,000 -> 97;
  it never reaches 100. Anomalies already stored keep the score they had.
- Repeated DNS lookups: a client asking for the same name again and again (a blocked NTP name retried every second, a domain
  controller lookup that never answers) used to count one alert per query, and scored as a burst. The connector now keeps the
  name asked (`dns_query`, from `dns.question.name`) and the behavior engine counts each name once per entity and window.
  Many different names (scan, DGA, tunnel) still add up; events that carry a rule level are never collapsed. Events stored
  before this change have no `dns_query`: run `scripts/resync_wazuh_events.py --apply --backup` to rebuild them.
- The connector excludes `event.module: openuba` from the events and findings it reads, so OpenUBA never scores its own output.
- `0.0.0.0` and `::` are not used as entities (DNS and firewall logs carry them); such events fall back to the agent host.

## Not covered yet

- The scheduled sync (`WAZUH_SYNC_INTERVAL_SECONDS`) against 5.0 for days at a time; `sync/incremental`, `detect` and the UI test
  connection were run live on 5.0 (37k events, entities of type user, host and ip).
- sshd lines other than password logins (`Accepted publickey ... : RSA SHA256:...`, `Invalid user`, `Connection closed`) are
  not decoded by `decoder-sshd.json`; they keep only the root decoder.
- The OpenUBA decoder stores the entity in `user.name` even when it is an IP.
- In events mode there is no rule level or MITRE context, and the OpenUBA host itself scores high right after a deploy
  (its own sudo and docker activity).

- Wazuh server API (port 55000) for agent inventory and active response.
- Prebuilt Wazuh dashboard for OpenUBA risk scores.
- Emitter writing the file directly on the agent host (`WAZUH_EMIT_FILE`): only the syslog path was tested end to end.
