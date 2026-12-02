"""
Wazuh behavior engine: per-entity behavior baseline over Wazuh alerts.
(shared by the wazuh-behavior-anomaly library model and the detection service)

Input: events produced by the Wazuh integration (core/integrations/wazuh.py),
i.e. columns entity, entity_type, timestamp, rule_id, rule_level, src_ip,
rule_groups, mitre_tactics.

For every (entity, time window) it computes behavior features and compares
them with the entity's own history using a robust z-score (median / MAD), so
a few past outliers do not hide new ones. Entities without enough history are
compared with their peers (same entity_type). Only increases are anomalous.

White-box by design: details.top_features says exactly why a window scored high.
"""

from typing import Any, Dict, List

import numpy as np
import pandas as pd

FEATURES = ["n_alerts", "n_rules", "n_src_ips", "max_level", "mean_level", "n_auth_fail", "n_high", "n_tactics"]
HIGH_LEVEL = 10
MAD_TO_SIGMA = 1.4826


def _as_list(value) -> List[Any]:
    if isinstance(value, (list, tuple, set, np.ndarray)):
        return list(value)
    if value is None or (isinstance(value, float) and np.isnan(value)):
        return []
    return [value]


def build_windows(df: pd.DataFrame, window: str = "1h") -> pd.DataFrame:
    """aggregate raw alerts into one feature row per (entity, window)."""
    d = df.copy()
    d["ts"] = pd.to_datetime(d["timestamp"], utc=True, errors="coerce")
    d = d.dropna(subset=["ts", "entity"])
    if d.empty:
        return pd.DataFrame(columns=["entity", "entity_type", "window_start"] + FEATURES)
    d["rule_level"] = pd.to_numeric(d["rule_level"], errors="coerce").fillna(0) if "rule_level" in d else 0.0
    if "entity_type" not in d:
        d["entity_type"] = "user"
    if "rule_id" not in d:
        d["rule_id"] = None
    if "src_ip" not in d:
        d["src_ip"] = None
    d["window_start"] = d["ts"].dt.floor(window)
    groups = d["rule_groups"] if "rule_groups" in d else pd.Series([[]] * len(d), index=d.index)
    d["_auth_fail"] = groups.apply(lambda g: any("authentication_fail" in str(x) for x in _as_list(g)))
    tactics = d["mitre_tactics"] if "mitre_tactics" in d else pd.Series([[]] * len(d), index=d.index)
    d["_tactics"] = tactics.apply(_as_list)

    rows = []
    for (entity, etype, wstart), g in d.groupby(["entity", "entity_type", "window_start"], sort=True):
        tset = {t for lst in g["_tactics"] for t in lst}
        rows.append({
            "entity": str(entity),
            "entity_type": etype,
            "window_start": wstart,
            "n_alerts": float(len(g)),
            "n_rules": float(g["rule_id"].dropna().nunique()),
            "n_src_ips": float(g["src_ip"].dropna().nunique()),
            "max_level": float(g["rule_level"].max()),
            "mean_level": float(g["rule_level"].mean()),
            "n_auth_fail": float(g["_auth_fail"].sum()),
            "n_high": float((g["rule_level"] >= HIGH_LEVEL).sum()),
            "n_tactics": float(len(tset)),
        })
    return pd.DataFrame(rows)


def _robust_stats(values: pd.DataFrame):
    med = values.median()
    mad = (values - med).abs().median() * MAD_TO_SIGMA
    # floor so flat histories (e.g. always 0) still yield finite, sensible z-scores
    floor = np.maximum(1.0, 0.1 * med.abs())
    return med, np.maximum(mad, floor)


def score_windows(win: pd.DataFrame, min_history: int = 6, threshold: float = 70.0) -> pd.DataFrame:
    """score each (entity, window) against its own (or its peers') baseline."""
    if win.empty:
        return pd.DataFrame(columns=["entity_id", "risk_score", "anomaly_type", "details"])

    peer_stats = {t: _robust_stats(g[FEATURES]) for t, g in win.groupby("entity_type")}
    out = []
    for entity, g in win.groupby("entity", sort=False):
        etype = g["entity_type"].iloc[0]
        if len(g) >= min_history:
            med, sd = _robust_stats(g[FEATURES])
            baseline = "entity"
        else:
            med, sd = peer_stats[etype]
            baseline = "peers"
        for _, row in g.iterrows():
            z = ((row[FEATURES] - med) / sd).clip(lower=0)
            top = z.sort_values(ascending=False).head(2)
            agg = float(top.mean())
            risk = float(100.0 * (1.0 - np.exp(-agg / 4.0)))
            is_anom = risk >= threshold
            top_features = {
                f: {"value": float(row[f]), "baseline": float(med[f]), "z": round(float(z[f]), 2)}
                for f in top.index if z[f] > 0
            }
            out.append({
                "entity_id": entity,
                "risk_score": round(risk, 2),
                "anomaly_type": "behavior_deviation" if is_anom else "normal",
                "details": {
                    "window_start": row["window_start"].isoformat(),
                    "baseline": baseline,
                    "entity_type": etype,
                    "top_features": top_features,
                    "reason": ", ".join(
                        f"{f}={v['value']:.0f} (usual {v['baseline']:.0f})" for f, v in top_features.items()
                    ) or "within normal range",
                },
            })
    return pd.DataFrame(out)


def score_events(df: pd.DataFrame, window: str = "1h", min_history: int = 6, threshold: float = 70.0) -> pd.DataFrame:
    """raw wazuh events -> one scored row per (entity, window)."""
    return score_windows(build_windows(df, window), min_history, threshold)
