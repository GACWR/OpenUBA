'''
Copyright 2019-Present The OpenUBA Platform Authors
incremental wazuh -> openuba sync

keeps a cursor (the newest alert timestamp already synced) so each run only
pulls new alerts. safe to re-run: documents are indexed with the wazuh alert
id as _id (idempotent) and each run re-reads a small overlap window so alerts
that were indexed late by wazuh are not missed.
'''

import os
import re
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from core.integrations.wazuh import WazuhConnector

logger = logging.getLogger(__name__)

INTEGRATION_TYPE = "wazuh"


def parse_wazuh_timestamp(value: str) -> datetime:
    '''
    parse "2026-07-16T03:44:01.875+0000" (wazuh) or "...Z" / "+00:00" (iso)
    '''
    v = value.strip()
    if v.endswith("Z"):
        v = v[:-1] + "+00:00"
    v = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", v)
    # wazuh 5 writes nanoseconds (9 digits); fromisoformat takes at most 6
    v = re.sub(r"(\.\d{6})\d+", r"\1", v)
    dt = datetime.fromisoformat(v)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def format_query_timestamp(dt: datetime) -> str:
    '''
    utc, millisecond precision, trailing Z: accepted by opensearch date ranges
    '''
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


class FileCursorStore:
    '''
    json-file cursor store (no database needed)
    '''

    def __init__(self, path: str):
        self.path = path

    def get(self) -> Optional[str]:
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                return json.load(f).get("last_timestamp")
        except (FileNotFoundError, json.JSONDecodeError):
            return None

    def set(self, timestamp: str) -> None:
        tmp = f"{self.path}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"last_timestamp": timestamp}, f)
        os.replace(tmp, self.path)


class DbCursorStore:
    '''
    cursor kept in integration_settings (integration_type = "wazuh",
    config.sync_cursor), so it survives restarts and is shared by replicas
    '''

    def get(self) -> Optional[str]:
        from sqlalchemy import text
        from core.db import get_db_context
        with get_db_context() as db:
            row = db.execute(
                text("SELECT config FROM integration_settings WHERE integration_type = :t"),
                {"t": INTEGRATION_TYPE},
            ).fetchone()
        if not row or not row[0]:
            return None
        return (row[0].get("sync_cursor") or {}).get("last_timestamp")

    def set(self, timestamp: str) -> None:
        from sqlalchemy import text
        from core.db import get_db_context
        cursor = json.dumps({"last_timestamp": timestamp})
        with get_db_context() as db:
            db.execute(
                text(
                    "INSERT INTO integration_settings (id, integration_type, enabled, config) "
                    "VALUES (gen_random_uuid(), :t, false, jsonb_build_object('sync_cursor', CAST(:c AS jsonb))) "
                    "ON CONFLICT (integration_type) DO UPDATE SET "
                    "config = integration_settings.config || jsonb_build_object('sync_cursor', CAST(:c AS jsonb)), "
                    "updated_at = now()"
                ),
                {"t": INTEGRATION_TYPE, "c": cursor},
            )


class WazuhSyncService:
    '''
    runs incremental syncs from wazuh into the openuba-events index
    '''

    def __init__(
        self,
        connector: WazuhConnector,
        es_connector: Any,
        store: Any,
        index: str = "openuba-events",
        min_level: int = 0,
        groups: Optional[List[str]] = None,
        overlap_seconds: int = 60,
        initial_lookback_hours: int = 24,
        max_alerts: Optional[int] = 50000,
        now: Optional[datetime] = None,
    ):
        self.connector = connector
        self.es = es_connector
        self.store = store
        self.index = index
        self.min_level = min_level
        self.groups = groups
        self.overlap = timedelta(seconds=overlap_seconds)
        self.initial_lookback = timedelta(hours=initial_lookback_hours)
        self.max_alerts = max_alerts
        self._now = now

    def _utcnow(self) -> datetime:
        return self._now or datetime.now(timezone.utc)

    def run_once(self) -> Dict[str, Any]:
        '''
        sync new alerts. the cursor only advances when every document was
        indexed, so a failed run is retried from the same point.
        '''
        cursor = self.store.get()
        if cursor:
            since_dt = parse_wazuh_timestamp(cursor) - self.overlap
        else:
            since_dt = self._utcnow() - self.initial_lookback
        since = format_query_timestamp(since_dt)

        events = self.connector.fetch_events(
            since=since,
            min_level=self.min_level,
            groups=self.groups,
            max_alerts=self.max_alerts,
        )
        result: Dict[str, Any] = {"since": since, "fetched": len(events), "success": 0, "failed": 0,
                                  "cursor": cursor}
        if not events:
            return result

        bulk = self.es.bulk_index(events, self.index, id_field="alert_id")
        result["success"], result["failed"] = bulk["success"], bulk["failed"]

        if bulk["failed"] == 0:
            newest = max(
                (parse_wazuh_timestamp(e["timestamp"]) for e in events if e.get("timestamp")),
                default=None,
            )
            if newest is not None:
                new_cursor = format_query_timestamp(newest)
                # never move the cursor backwards
                if not cursor or newest > parse_wazuh_timestamp(cursor):
                    self.store.set(new_cursor)
                    result["cursor"] = new_cursor
        else:
            logger.warning(f"wazuh sync: {bulk['failed']} documents failed, cursor not advanced")
        return result


def build_default_service() -> WazuhSyncService:
    '''
    build a sync service from environment variables:
    WAZUH_SYNC_CURSOR_FILE (use a file instead of the database),
    WAZUH_SYNC_MIN_LEVEL, WAZUH_SYNC_GROUPS (comma separated)
    '''
    from core.integrations.elasticsearch import ElasticsearchConnector
    from core.services.wazuh_settings import build_connector

    cursor_file = os.getenv("WAZUH_SYNC_CURSOR_FILE")
    store = FileCursorStore(cursor_file) if cursor_file else DbCursorStore()
    groups = [g.strip() for g in os.getenv("WAZUH_SYNC_GROUPS", "").split(",") if g.strip()]
    return WazuhSyncService(
        build_connector(),  # saved UI settings when enabled, else WAZUH_INDEXER_* env
        ElasticsearchConnector(),
        store,
        min_level=int(os.getenv("WAZUH_SYNC_MIN_LEVEL", "0")),
        groups=groups or None,
    )


def start_wazuh_sync_scheduler(interval_seconds: int):
    '''
    run an incremental sync every interval_seconds in a background thread.
    returns the scheduler (call .shutdown()) or None if apscheduler is missing.
    '''
    try:
        from apscheduler.schedulers.background import BackgroundScheduler
    except ImportError:
        logger.warning("apscheduler not installed, wazuh sync scheduling unavailable")
        return None

    detect = os.getenv("WAZUH_DETECT_ENABLED", "false").lower() in ("1", "true", "yes")

    def job():
        try:
            logger.info(f"wazuh sync: {build_default_service().run_once()}")
        except Exception as e:
            logger.error(f"wazuh sync failed: {e}")
            return
        if detect:
            try:
                from core.services.wazuh_detection import build_default_detector
                res = build_default_detector().run_once()
                logger.info(f"wazuh detection: {res['anomalies_new']} new anomalies "
                            f"({res['windows_scored']} windows, {res['events']} events)")
            except Exception as e:
                logger.error(f"wazuh detection failed: {e}")

    scheduler = BackgroundScheduler()
    scheduler.add_job(job, "interval", seconds=interval_seconds, id="wazuh_sync",
                      max_instances=1, coalesce=True)
    scheduler.start()
    logger.info(f"wazuh sync scheduled every {interval_seconds}s")
    return scheduler
