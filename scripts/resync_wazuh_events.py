'''
Copyright 2019-Present The OpenUBA Platform Authors
rebuild openuba-events from Wazuh with duplicate copies removed

before dedupe_events a log line decoded by two Wazuh integrations was stored twice and counted
twice. new syncs no longer do that, but the documents already stored stay. this script re-reads
Wazuh in windows (one window is deduplicated as a whole) and rewrites the index.

  python scripts/resync_wazuh_events.py                      dry run: counts per window, writes nothing
  python scripts/resync_wazuh_events.py --apply --backup     copy the index, clear it, write it again
  python scripts/resync_wazuh_events.py --apply --yes        same without the prompt

the prompt needs a terminal: with docker exec use -i (docker exec -i ...), or pass --yes.

nothing is deleted without --apply. with --backup the index is first copied to <index>-bak-<date>
(reindex); the copy is not removed by this script. the sync cursor is only moved after every window
was written, so a failed run can be repeated. the alert_id (Wazuh event id) is the document id, so
repeating the run replaces documents instead of adding more.

the connection comes from the saved Wazuh settings or the WAZUH_INDEXER_* variables, like the sync.
'''

import argparse
import sys
import os
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from core.integrations.wazuh import dedupe_events, normalize_finding  # noqa: E402
from core.services.wazuh_sync import format_query_timestamp, parse_wazuh_timestamp  # noqa: E402


def windows(start: datetime, end: datetime, hours: int):
    '''
    consecutive [from, to) windows covering start..end
    '''
    step = timedelta(hours=hours)
    cur = start
    while cur < end:
        yield cur, min(cur + step, end)
        cur += step


def earliest(connector, pattern: str):
    '''
    timestamp of the oldest document in the Wazuh index, or None when it is empty
    '''
    body = {"size": 0, "aggs": {"first": {"min": {"field": "@timestamp"}}}}
    data = connector._request("POST", f"/{pattern}/_search", body)
    value = data["aggregations"]["first"].get("value_as_string")
    return parse_wazuh_timestamp(value) if value else None


def backup_index(es, index: str, backup: str, expected: int) -> int:
    '''
    copy index to backup, refresh it and return how many documents it holds. the caller must stop when
    that is below expected: counting right after a reindex, before a refresh, reports too few
    '''
    es.client.reindex(body={"source": {"index": index}, "dest": {"index": backup}},
                      wait_for_completion=True, request_timeout=3600)
    es.client.indices.refresh(index=backup)
    return int(es.client.count(index=backup)["count"])


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--index", default="openuba-events", help="OpenUBA index to rebuild")
    ap.add_argument("--pattern", help="Wazuh index pattern to read (default: the connector's)")
    ap.add_argument("--since", help="start of the rebuild (ISO, UTC); default: the oldest Wazuh document")
    ap.add_argument("--window-hours", type=int, default=6)
    ap.add_argument("--max-per-window", type=int, default=200000)
    ap.add_argument("--apply", action="store_true", help="write; without it nothing changes")
    ap.add_argument("--backup", action="store_true", help="copy the index to <index>-bak-<date> before clearing")
    ap.add_argument("--yes", action="store_true", help="do not ask before clearing the index")
    args = ap.parse_args()

    from core.services.wazuh_settings import build_connector
    wz = build_connector()
    if args.pattern:
        wz._index_pattern = args.pattern
    print("wazuh:", wz.ping())
    if wz.flavor != "5x":
        print("this script is for Wazuh 5.x events (flavor is", wz.flavor + ")")
        return 2
    print("reading:", wz.index_pattern, "-> writing:", args.index)

    now = datetime.now(timezone.utc)
    if args.since:
        start = parse_wazuh_timestamp(args.since)
    else:
        start = earliest(wz, wz.index_pattern)
        if start is None:
            print("the Wazuh index is empty")
            return 1
    print(f"window: {format_query_timestamp(start)} .. {format_query_timestamp(now)} in steps of {args.window_hours} h")

    es = None
    if args.apply:
        from core.integrations.elasticsearch import ElasticsearchConnector
        es = ElasticsearchConnector()
        es.connect()
        if not es.client:
            print("could not connect to the OpenUBA Elasticsearch")
            return 1
        exists = es.client.indices.exists(index=args.index)
        if exists:
            es.client.indices.refresh(index=args.index)
        before = int(es.client.count(index=args.index)["count"]) if exists else 0
        print(f"{args.index}: {before} documents now")
        if args.backup and exists and before:
            bak = f"{args.index}-bak-{now.strftime('%Y%m%d%H%M%S')}"
            copied = backup_index(es, args.index, bak, before)
            print(f"backup: {bak} ({copied} documents)")
            if copied < before:
                print(f"the backup has {copied} of {before} documents: stopping, nothing was cleared")
                return 1
        if exists and before and not args.yes:
            answer = input(f"delete the {before} documents of {args.index} and write them again? type yes: ")
            if answer.strip().lower() != "yes":
                print("cancelled, nothing was changed")
                return 1
        if exists:
            es.client.delete_by_query(index=args.index, body={"query": {"match_all": {}}},
                                      refresh=True, conflicts="proceed", request_timeout=3600)
            print(f"{args.index}: cleared")

    raw_total = kept_total = written = 0
    newest = None
    for lo, hi in windows(start, now + timedelta(seconds=1), args.window_hours):
        docs = [normalize_finding(d) for d in wz.iter_alerts(
            since=format_query_timestamp(lo), until=format_query_timestamp(hi), max_alerts=args.max_per_window)]
        events = dedupe_events(docs)
        raw_total += len(docs)
        kept_total += len(events)
        line = f"{format_query_timestamp(lo)}  raw {len(docs):>7}  kept {len(events):>7}"
        if len(docs) >= args.max_per_window:
            print(line, " <- hit --max-per-window, raise it or use a smaller --window-hours")
            return 1
        if args.apply and events:
            result = es.bulk_index(events, args.index, id_field="alert_id")
            if result["failed"]:
                print(line, f" FAILED {result['failed']} documents, stopping (the cursor was not moved)")
                return 1
            written += result["success"]
            stamps = [parse_wazuh_timestamp(e["timestamp"]) for e in events if e.get("timestamp")]
            if stamps:
                newest = max(stamps + ([newest] if newest else []))
        print(line)

    print(f"total: raw {raw_total} -> kept {kept_total} ({raw_total - kept_total} duplicate copies removed)")
    if not args.apply:
        print("dry run: nothing was written. rerun with --apply (and --backup) to rebuild the index")
        return 0

    print(f"written: {written}")
    if newest is not None:
        from core.services.wazuh_sync import build_default_service
        store = build_default_service().store
        store.set(format_query_timestamp(newest))
        print("sync cursor set to", format_query_timestamp(newest))
    return 0


if __name__ == "__main__":
    sys.exit(main())
