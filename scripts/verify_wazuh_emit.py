'''
Copyright 2019-Present The OpenUBA Platform Authors
live end-to-end check of the openuba -> wazuh path

sends one high-risk and one low-risk anomaly with WazuhEmitter (syslog and/or file),
then polls the wazuh indexer until the matching alerts (rules 100901 / 100900) appear.
on wazuh 5 (flavor 5x, auto-detected) it reads findings instead and matches the rule titles
"OpenUBA high risk behavior" / "OpenUBA behavior anomaly" (rule ids are uuids there).

needs the manager side first (see docs/WAZUH.md, "Emitting to Wazuh"):
  WAZUH_SYSLOG_HOST / WAZUH_SYSLOG_PORT   manager remote syslog listener
  WAZUH_INDEXER_URL / USER / PASSWORD     to read the alerts back
usage:  python scripts/verify_wazuh_emit.py [--timeout 90]
'''

import argparse
import os
import sys
import time
import uuid

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from core.integrations.wazuh import WazuhConnector, WazuhEmitter  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--timeout", type=int, default=90)
    args = ap.parse_args()

    tag = "e2e-" + uuid.uuid4().hex[:8]
    emitter = WazuhEmitter()
    if not (emitter.file_path or emitter.syslog_host):
        print("set WAZUH_SYSLOG_HOST (and/or WAZUH_EMIT_FILE) first")
        return 2

    sent = {
        "100901": {"id": f"{tag}-hi", "entity": f"{tag}-high", "model": "wazuh-behavior-anomaly",
                   "risk_score": 91.5, "description": "e2e high risk"},
        "100900": {"id": f"{tag}-lo", "entity": f"{tag}-low", "model": "wazuh-behavior-anomaly",
                   "risk_score": 42.0, "description": "e2e low risk"},
    }
    for rule, anomaly in sent.items():
        print(f"emit  {anomaly['entity']}  risk={anomaly['risk_score']}  -> expect rule {rule}:", emitter.emit(anomaly))

    wz = WazuhConnector()
    print("indexer:", wz.ping())
    v5 = wz.flavor == "5x"
    titles = {"100901": "OpenUBA high risk behavior", "100900": "OpenUBA behavior anomaly"}
    print("flavor:", wz.flavor, "index:", wz.index_pattern)
    found = {}
    deadline = time.time() + args.timeout
    while time.time() < deadline and len(found) < len(sent):
        for rule, anomaly in sent.items():
            if rule in found:
                continue
            # look the alert up by its unique entity name instead of paging through recent alerts
            if v5:
                # the decoder maps the entity to user.name; match_phrase works whether the
                # field is mapped as keyword or analyzed text
                body = {"size": 10, "sort": [{"@timestamp": "desc"}],
                        "query": {"match_phrase": {"user.name": anomaly["entity"]}}}
            else:
                body = {"size": 5, "sort": [{"timestamp": "desc"}],
                        "query": {"query_string": {"query": f'"{anomaly["entity"]}"', "fields": ["full_log", "data.openuba.entity"]}}}
            hits = wz._request("POST", f"/{wz.index_pattern}/_search", body)["hits"]["hits"]
            for hit in hits:
                src = hit["_source"]
                if v5:
                    # a risk >= 70 anomaly matches both rules; look for the one this rule names
                    if ((src.get("wazuh") or {}).get("rule") or {}).get("title") == titles[rule]:
                        found[rule] = src
                        break
                elif str(src.get("rule", {}).get("id")) == rule:
                    found[rule] = src
                    break
        if len(found) < len(sent):
            time.sleep(5)

    ok = True
    for rule, anomaly in sent.items():
        alert = found.get(rule)
        if v5:
            got = ((alert or {}).get("wazuh") or {}).get("rule", {})
            got = {"id": got.get("id"), "level": got.get("level"), "description": got.get("title")}
        else:
            got = (alert or {}).get("rule", {})
        match = alert is not None and (v5 or str(got.get("id")) == rule)
        ok &= match
        print(f"rule {rule}: {'OK' if match else 'FAIL'}"
              + (f"  fired {got.get('id')} level {got.get('level')} - {got.get('description')}" if alert else "  no alert found"))
    print("PASSED" if ok else "FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
