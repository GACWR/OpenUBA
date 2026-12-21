"""
Wazuh behavior engine: per-entity behavior baseline over Wazuh alerts.
(shared by the wazuh-behavior-anomaly library model and the detection service)

Input: events produced by the Wazuh integration (core/integrations/wazuh.py),
i.e. columns entity, entity_type, timestamp, rule_id, rule_level, src_ip,
rule_groups, mitre_tactics.

For every (entity, time window) it computes behavior features and compares
them with the entity's own history using a robust z-score (median / MAD), so
a few past outliers do not hide new ones. Entities without enough history are
compared with their peers (same entity_type). Only increases are anomalous. Repeated DNS lookups of one name
count once per window (see _collapse_repeated_dns).

White-box by design: details.top_features says exactly why a window scored high.
"""

from typing import Any, Dict, List

import numpy as np
import pandas as pd

# risk curve: 100 * (1 - exp(-z/4)) up to the anomaly threshold (risk 70, z = Z_KNEE), then a slow tail.
# the plain curve reaches 100.00 at z ~ 20, so every real burst tied at the top and the order was lost
RISK_KNEE = 70.0
Z_KNEE = -4.0 * float(np.log(1.0 - RISK_KNEE / 100.0))
TAIL_POWER = 3.0
FEATURES = ["n_alerts", "n_rules", "n_src_ips", "max_level", "mean_level", "n_auth_fail", "n_high", "n_tactics"]
HIGH_LEVEL = 10
MAD_TO_SIGMA = 1.4826


def _as_list(value) -> List[Any]:
    if isinstance(value, (list, tuple, set, np.ndarray)):
        return list(value)
    if value is None or (isinstance(value, float) and np.isnan(value)):
        return []
    return [value]


def _collapse_repeated_dns(d: pd.DataFrame) -> pd.DataFrame:
    """
    a client asking for the same name again and again (a blocked NTP name retried every second, a
    domain controller lookup that never answers) is one behavior, not hundreds: keep one row per
    (entity, window, name). distinct names still add up, so a burst of many different domains
    (scan, DGA, tunnel) scores as before. rows that carry a rule level are never collapsed.
    """
    if "dns_query" not in d:
        return d
    q = d["dns_query"].astype("string").str.strip().str.lower()
    repeat = q.notna() & (q != "") & (d["rule_level"] <= 0)
    dup = d.assign(_q=q)[repeat].duplicated(subset=["entity", "entity_type", "window_start", "_q"], keep="first")
    drop = pd.Series(False, index=d.index)
    drop.loc[dup[dup].index] = True
    return d[~drop]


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
    d = _collapse_repeated_dns(d)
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


def risk_from_z(z: float) -> float:
    """
    map the aggregated robust z-score to a 0-100 risk. identical to 100*(1-exp(-z/4)) up to the
    threshold (risk 70), so which windows are anomalous does not change; above it the score keeps
    growing (100 - 30*(Z_KNEE/z)^(1/3)) instead of flattening at 100, so a 40x burst ranks below a
    400x one. always below 100.
    """
    if z <= 0:
        return 0.0
    if z <= Z_KNEE:
        return float(100.0 * (1.0 - np.exp(-z / 4.0)))
    return float(100.0 - (100.0 - RISK_KNEE) * (Z_KNEE / z) ** (1.0 / TAIL_POWER))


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
            risk = risk_from_z(agg)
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
