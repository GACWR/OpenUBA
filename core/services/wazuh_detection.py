'''
Copyright 2019-Present The OpenUBA Platform Authors
wazuh anomaly detection service

reads wazuh events (synced into the openuba-events index), scores per-entity
behavior with core.detection.wazuh_behavior, stores anomalies in openuba
(visible in the Anomalies page) and optionally sends them back to wazuh.

runs in-process, so it works with the plain docker-compose stack (no model
sandbox needed). the same engine also backs the wazuh-behavior-anomaly library
model for sandboxed / kubernetes execution.
'''

import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import pandas as pd

from core.detection.wazuh_behavior import score_events

logger = logging.getLogger(__name__)

MODEL_NAME = "wazuh-behavior-anomaly"
MODEL_VERSION = "1.0.0"


def load_events(es_connector: Any, index: str, max_events: int) -> pd.DataFrame:
    '''
    read up to max_events wazuh events from elasticsearch
    '''
    from elasticsearch.helpers import scan

    if not es_connector.client:
        es_connector.connect()
    docs: List[Dict[str, Any]] = []
    for hit in scan(es_connector.client, index=index, query={"query": {"term": {"source": "wazuh"}}}):
        docs.append(hit["_source"])
        if len(docs) >= max_events:
            # scan has no order, so the events left out are not the oldest ones
            logger.warning(
                f"wazuh detection read only {max_events} events of {index}; the rest is ignored. "
                "raise WAZUH_DETECT_MAX_EVENTS"
            )
            break
    return pd.DataFrame(docs)


def select_new_anomalies(
    scored: pd.DataFrame,
    report_since: datetime,
    already_reported: set,
) -> pd.DataFrame:
    '''
    keep anomalous windows that are recent enough and not reported before.
    already_reported holds (entity_id, window_start) pairs.
    '''
    if scored.empty:
        return scored
    anomalous = scored[scored["anomaly_type"] != "normal"].copy()
    if anomalous.empty:
        return anomalous
    window_starts = [d["window_start"] for d in anomalous["details"]]
    keep = [
        pd.Timestamp(ws) >= pd.Timestamp(report_since) and (eid, ws) not in already_reported
        for eid, ws in zip(anomalous["entity_id"], window_starts)
    ]
    return anomalous[keep]


class WazuhDetectionService:
    '''
    one detection pass: events -> scores -> new anomalies -> db (+ wazuh)
    '''

    def __init__(
        self,
        es_connector: Any,
        emitter: Any = None,
        index: str = "openuba-events",
        window: str = "1h",
        min_history: int = 6,
        threshold: float = 70.0,
        report_last_hours: int = 24,
        max_events: int = 50000,
        now: Optional[datetime] = None,
    ):
        self.es = es_connector
        self.emitter = emitter
        self.index = index
        self.window = window
        self.min_history = min_history
        self.threshold = threshold
        self.report_last_hours = report_last_hours
        self.max_events = max_events
        self._now = now

    def _utcnow(self) -> datetime:
        return self._now or datetime.now(timezone.utc)

    # -- persistence helpers (kept separate so the scoring path is testable without a db)
    def _ensure_model(self):
        from core.db import get_db_context
        from core.repositories.model_repository import ModelRepository
        with get_db_context() as db:
            repo = ModelRepository(db)
            model = repo.get_by_name_version(MODEL_NAME, MODEL_VERSION)
            if not model:
                model = repo.create(
                    name=MODEL_NAME, version=MODEL_VERSION, slug=MODEL_NAME, source_type="local",
                    status="active", runtime="sklearn", author="OpenUBA",
                    description="Per-entity behavior baseline over Wazuh alerts (robust z-score).",
                )
            return model.id

    def _already_reported(self, model_id) -> set:
        from sqlalchemy import text
        from core.db import get_db_context
        with get_db_context() as db:
            rows = db.execute(
                text("SELECT entity_id, details->>'window_start' FROM anomalies WHERE model_id = :m"),
                {"m": str(model_id)},
            ).fetchall()
        return {(r[0], r[1]) for r in rows}

    def _store(self, model_id, row: pd.Series) -> str:
        from core.db import get_db_context
        from core.repositories.anomaly_repository import AnomalyRepository
        details = row["details"]
        with get_db_context() as db:
            a = AnomalyRepository(db).create(
                model_id=model_id,
                entity_id=row["entity_id"],
                entity_type=details.get("entity_type", "user"),
                risk_score=float(row["risk_score"]),
                anomaly_type=row["anomaly_type"],
                details=details,
                timestamp=pd.Timestamp(details["window_start"]).to_pydatetime(),
            )
            return str(a.id)

    def run_once(self, dry_run: bool = False) -> Dict[str, Any]:
        '''
        dry_run: score and explain only (top windows by risk), store and emit nothing
        '''
        events = load_events(self.es, self.index, self.max_events)
        result: Dict[str, Any] = {"events": int(len(events)), "windows_scored": 0, "anomalies_new": 0,
                                  "emitted": 0, "anomalies": [], "max_risk": 0.0}
        if events.empty:
            return result

        scored = score_events(events, self.window, self.min_history, self.threshold)
        result["windows_scored"] = int(len(scored))
        result["max_risk"] = float(scored["risk_score"].max()) if not scored.empty else 0.0
        result["entities"] = int(scored["entity_id"].nunique()) if not scored.empty else 0

        if dry_run:
            top = scored.sort_values("risk_score", ascending=False).head(10)
            result["dry_run"] = True
            result["threshold"] = self.threshold
            result["report_since"] = (self._utcnow() - timedelta(hours=self.report_last_hours)).isoformat()
            result["top_windows"] = [
                {"entity": r["entity_id"], "risk_score": float(r["risk_score"]),
                 "window_start": r["details"]["window_start"], "baseline": r["details"]["baseline"],
                 "reason": r["details"]["reason"]}
                for _, r in top.iterrows()
            ]
            return result

        model_id = self._ensure_model()
        new = select_new_anomalies(
            scored,
            report_since=self._utcnow() - timedelta(hours=self.report_last_hours),
            already_reported=self._already_reported(model_id),
        )
        for _, row in new.iterrows():
            anomaly_id = self._store(model_id, row)
            result["anomalies_new"] += 1
            summary = {"id": anomaly_id, "entity": row["entity_id"], "risk_score": float(row["risk_score"]),
                       "window_start": row["details"]["window_start"], "reason": row["details"]["reason"]}
            result["anomalies"].append(summary)
            if self.emitter is not None:
                ok = self.emitter.emit({
                    "id": anomaly_id,
                    "entity": row["entity_id"],
                    "entity_type": row["details"].get("entity_type", "user"),
                    "model": MODEL_NAME,
                    "risk_score": float(row["risk_score"]),
                    "description": row["details"]["reason"],
                    "timestamp": row["details"]["window_start"],
                })
                result["emitted"] += int(bool(ok))
        return result


def build_default_detector() -> WazuhDetectionService:
    '''
    build a detector from env: WAZUH_DETECT_WINDOW, WAZUH_DETECT_THRESHOLD,
    WAZUH_DETECT_REPORT_HOURS, WAZUH_DETECT_MAX_EVENTS (events read per run, default 500000),
    WAZUH_DETECT_EMIT (true -> use WazuhEmitter sinks)
    '''
    from core.integrations.elasticsearch import ElasticsearchConnector
    from core.integrations.wazuh import WazuhEmitter

    emit = os.getenv("WAZUH_DETECT_EMIT", "false").lower() in ("1", "true", "yes")
    return WazuhDetectionService(
        ElasticsearchConnector(),
        emitter=WazuhEmitter() if emit else None,
        window=os.getenv("WAZUH_DETECT_WINDOW", "1h"),
        threshold=float(os.getenv("WAZUH_DETECT_THRESHOLD", "70")),
        report_last_hours=int(os.getenv("WAZUH_DETECT_REPORT_HOURS", "24")),
        max_events=int(os.getenv("WAZUH_DETECT_MAX_EVENTS", "500000")),
    )
