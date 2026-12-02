'''
Copyright 2019-Present The OpenUBA Platform Authors
wazuh siem integration endpoints
'''

import logging
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from core.auth import require_permission
from core.services.wazuh_settings import build_connector

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/wazuh", tags=["wazuh"])


class WazuhSyncRequest(BaseModel):
    since: Optional[str] = None
    until: Optional[str] = None
    min_level: int = 0
    groups: Optional[List[str]] = None
    max_alerts: Optional[int] = 10000
    index: str = "openuba-events"


@router.get("/status")
async def wazuh_status(current_user: dict = Depends(require_permission("settings"))):
    '''
    check connectivity to the wazuh indexer
    '''
    connector = build_connector()
    try:
        return {"connected": True, **connector.ping()}
    except Exception as e:
        logger.error(f"wazuh status check failed: {e}")
        return {"connected": False, "error": str(e)}


@router.post("/sync")
async def wazuh_sync(
    request: WazuhSyncRequest,
    current_user: dict = Depends(require_permission("settings", "write")),
):
    '''
    pull alerts from wazuh and index them as openuba events
    '''
    from core.integrations.elasticsearch import ElasticsearchConnector

    connector = build_connector()
    es = ElasticsearchConnector()
    try:
        return connector.sync_to_elasticsearch(
            es,
            index=request.index,
            since=request.since,
            until=request.until,
            min_level=request.min_level,
            groups=request.groups,
            max_alerts=request.max_alerts,
        )
    except Exception as e:
        logger.error(f"wazuh sync failed: {e}")
        raise HTTPException(status_code=502, detail=f"wazuh sync failed: {e}")


@router.post("/sync/incremental")
async def wazuh_sync_incremental(
    current_user: dict = Depends(require_permission("settings", "write")),
):
    '''
    sync only alerts newer than the stored cursor (safe to call repeatedly)
    '''
    from core.services.wazuh_sync import build_default_service

    try:
        return build_default_service().run_once()
    except Exception as e:
        logger.error(f"wazuh incremental sync failed: {e}")
        raise HTTPException(status_code=502, detail=f"wazuh sync failed: {e}")


@router.get("/sync/state")
async def wazuh_sync_state(current_user: dict = Depends(require_permission("settings"))):
    '''
    show the current sync cursor
    '''
    from core.services.wazuh_sync import build_default_service

    return {"cursor": build_default_service().store.get()}


@router.post("/detect")
async def wazuh_detect(
    dry_run: bool = False,
    current_user: dict = Depends(require_permission("anomalies", "write")),
):
    '''
    score Wazuh events per entity and store new anomalies (shown in Anomalies).
    run /sync/incremental first so recent alerts are available.
    dry_run=true only scores and explains (top windows by risk); nothing is stored or sent.
    '''
    from core.services.wazuh_detection import build_default_detector

    try:
        return build_default_detector().run_once(dry_run=dry_run)
    except Exception as e:
        logger.error(f"wazuh detection failed: {e}")
        raise HTTPException(status_code=502, detail=f"wazuh detection failed: {e}")
