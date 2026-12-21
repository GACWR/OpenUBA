"""
wazuh-behavior-anomaly: thin model wrapper over core.detection.wazuh_behavior.

Per-entity behavior baseline over Wazuh alerts (see that module for the method).
Input: events from the Wazuh integration (columns entity, entity_type, timestamp,
rule_id, rule_level, src_ip, rule_groups, mitre_tactics).
"""

import os
import sys
from typing import Any, Dict

import pandas as pd

try:
    from core.detection.wazuh_behavior import build_windows, score_events
except ImportError:  # sandbox: core is mounted at /app/core
    sys.path.insert(0, os.getenv("OPENUBA_ROOT", "/app"))
    from core.detection.wazuh_behavior import build_windows, score_events


class Model:
    def __init__(self):
        self.is_trained = False

    def _params(self, ctx) -> Dict[str, Any]:
        hp = getattr(ctx, "params", None) or {}
        return {
            "window": str(hp.get("window", "1h")),
            "min_history": int(hp.get("min_history", 6)),
            "threshold": float(hp.get("anomaly_threshold", 70)),
        }

    def train(self, ctx) -> Dict[str, Any]:
        """stateless: reports the data profile; baselines are computed per run."""
        if ctx.df is None or (hasattr(ctx.df, "empty") and ctx.df.empty):
            raise ValueError("No Wazuh events provided. Sync alerts first (POST /api/v1/wazuh/sync/incremental).")
        p = self._params(ctx)
        win = build_windows(ctx.df, p["window"])
        self.is_trained = True
        ctx.logger.info(f"profiled {len(win)} entity-windows")
        return {
            "status": "success",
            "model_type": "robust_zscore_baseline",
            "n_samples": int(len(ctx.df)),
            "n_entities": int(win["entity"].nunique()) if not win.empty else 0,
            "n_windows": int(len(win)),
        }

    def infer(self, ctx) -> pd.DataFrame:
        if ctx.df is None or (hasattr(ctx.df, "empty") and ctx.df.empty):
            raise ValueError("No Wazuh events provided. Sync alerts first (POST /api/v1/wazuh/sync/incremental).")
        p = self._params(ctx)
        ctx.logger.info(f"scoring {len(ctx.df)} wazuh events (window={p['window']})")
        return score_events(ctx.df, p["window"], p["min_history"], p["threshold"])

    def execute(self, data=None):
        class Ctx:
            def __init__(self, d):
                self.df = pd.DataFrame(d) if d else pd.DataFrame()
                self.logger = type("L", (), {"info": print, "warning": print})
        return self.infer(Ctx(data)).to_dict("records")
