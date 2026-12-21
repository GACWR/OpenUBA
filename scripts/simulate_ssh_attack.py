'''
Copyright 2019-Present The OpenUBA Platform Authors
simulate an SSH brute force against a wazuh manager, to test user extraction on real alerts

sends sshd-style syslog lines (UDP) to the manager's remote syslog listener. wazuh decodes them
with its own sshd decoder, so the alerts carry data.srcuser / data.srcip exactly like real ones.
then reads them back (4.x alerts or 5.0 events; 5.0 needs the sshd decoder, see
docs/WAZUH.md) and shows which openuba entity each one normalizes to.

  WAZUH_SYSLOG_HOST=192.168.3.21 python scripts/simulate_ssh_attack.py [--user mallory] [--count 40]

needs the manager syslog listener (docs/WAZUH.md) and the WAZUH_INDEXER_* variables (or the UI settings).
the lines are synthetic: use a lab manager, they will appear as real alerts there.
'''

import argparse
import os
import socket
import sys
import time
import uuid
from datetime import datetime

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from core.integrations.wazuh import normalize_alert, normalize_finding  # noqa: E402


def sshd_line(message: str, pid: int, hostname: str) -> str:
    stamp = datetime.now().strftime("%b %e %H:%M:%S")
    return f"<38>{stamp} {hostname} sshd[{pid}]: {message}"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default=os.getenv("WAZUH_SYSLOG_HOST"))
    ap.add_argument("--port", type=int, default=int(os.getenv("WAZUH_SYSLOG_PORT", "514")))
    ap.add_argument("--user", default="mallory-" + uuid.uuid4().hex[:4])
    ap.add_argument("--count", type=int, default=40)
    ap.add_argument("--timeout", type=int, default=90)
    args = ap.parse_args()
    if not args.host:
        print("set WAZUH_SYSLOG_HOST or pass --host")
        return 2

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sent = 0
    for i in range(args.count):
        ip = f"203.0.113.{10 + i % 25}"
        msg = f"Failed password for invalid user {args.user} from {ip} port {40000 + i} ssh2"
        sock.sendto(sshd_line(msg, 4000 + i, "lab-ssh").encode(), (args.host, args.port))
        sent += 1
        time.sleep(0.05)
    # one success from a normal user, to see a second entity
    sock.sendto(sshd_line("Accepted password for alice-lab from 192.168.3.50 port 50022 ssh2", 5000, "lab-ssh").encode(),
                (args.host, args.port))
    sock.close()
    print(f"sent {sent} failed logins for '{args.user}' + 1 login for 'alice-lab' to {args.host}:{args.port}")

    from core.services.wazuh_settings import build_connector
    wz = build_connector()
    print("indexer:", wz.ping())
    found = {}
    five = wz.flavor == "5x"
    # on 5.0 the decoded lines are events (wazuh-events-v5-*, WCS fields); on 4.x they are alerts
    index = wz.index_pattern if "events" in str(wz.index_pattern) else "wazuh-events-v5-*"
    normalize = normalize_finding if five else normalize_alert
    deadline = time.time() + args.timeout
    while time.time() < deadline:
        for name in (args.user, "alice-lab"):
            if five:
                body = {"size": 100, "sort": [{"@timestamp": "desc"}],
                        "query": {"match_phrase": {"user.name": name}}}
                hits = wz._request("POST", f"/{index}/_search", body)["hits"]["hits"]
            else:
                body = {"size": 100, "sort": [{"timestamp": "desc"}],
                        # failed logins carry the name in data.srcuser, successful ones in data.dstuser
                        "query": {"bool": {"should": [{"term": {"data.srcuser": name}}, {"term": {"data.dstuser": name}}],
                                          "minimum_should_match": 1}}}
                hits = wz._request("POST", f"/{wz.index_pattern}/_search", body)["hits"]["hits"]
            if hits:
                found[name] = hits
        if args.user in found and "alice-lab" in found:
            break
        time.sleep(5)

    ok = True
    for name in (args.user, "alice-lab"):
        hits = found.get(name, [])
        events = [normalize(h["_source"]) for h in hits]
        users = {e["entity"] for e in events}
        types = {e["entity_type"] for e in events}
        good = bool(events) and users == {name} and types == {"user"}
        ok &= good
        sample = events[0] if events else {}
        print(f"{name}: {len(events)} alerts -> entity={sorted(users)} type={sorted(types)} "
              f"rule={sample.get('rule_id')} level={sample.get('rule_level')} src_ip={sample.get('src_ip')} "
              f"{'OK' if good else 'FAIL'}")
    print("PASSED" if ok else "FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
