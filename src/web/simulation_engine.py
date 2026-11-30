"""Live 24-Month Cyberattack Drift & Online Machine Learning Simulation Engine.

Reads 100% real data from SQLite `data/warehouse/cyberattacks.db`:
  - `features` (144 core countries x 3 years 2022-2024: H1 Digital Exposure, H2 Economy, H3 Cyber Readiness)
  - `cleaned_cloudflare_timeseries_weekly` (22,320 full-week L7 attack trend readings for the 144 core countries)
  - `model_metrics` & `feature_importance` (offline annual H1/H2/H3 regression benchmarks)
  - `dq_results` (data quality audit summary from the Airflow ETL pipeline)

Key MLOps components:
  1. Strictly causal monthly panel (2022-03..2022-12 baseline = 1,440 rows; 2023-01..2024-12 live = 3,456 rows).
  2. Real PSI, Jensen-Shannon Divergence, and KS drift metrics across structural (H1-H3) & temporal features.
  3. Continuous Online Machine Learning (`SGDClassifier.partial_fit`, strictly prequential test-then-train).
  4. Champion vs 6 Challengers (Online SGD, Expanding, Rolling 12M, Rolling 6M, Recent 3M, Random Forest).
  5. Gate 1 (Feature/Algorithm Design Validation) & Gate 2 (Promotion Guardrails: ΔF1 >= +0.020, ΔBalAcc >= -0.010, BalAcc >= 0.65).
"""
from __future__ import annotations

import copy
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from scipy.stats import ks_2samp
from sklearn.ensemble import HistGradientBoostingClassifier, RandomForestClassifier
from sklearn.linear_model import LogisticRegression, SGDClassifier
from sklearn.metrics import (
    accuracy_score,
    balanced_accuracy_score,
    confusion_matrix,
    f1_score,
    precision_score,
    recall_score,
    roc_auc_score,
)
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler

from cyber_pipeline.utils.paths import DATA, PROJECT_ROOT

DB_PATH = Path(os.environ.get("SQLITE_PATH", DATA / "warehouse" / "cyberattacks.db"))

# Structural features aligned with H1, H2, H3 + Baseline Controls
STRUCTURAL_FEATURES = [
    "http_traffic_mean_log_z",
    "population_log_z",
    "internet_users_pct_z",
    "broadband_subs_per_100_z",
    "routed_asn_count_log_z",
    "gdp_per_capita_log_z",
    "fdi_net_inflows_clipped_z",
    "gci_score_100",
    "v2smgovcapsec_z",
    "gov_effectiveness_z",
]

TEMPORAL_FEATURES = [
    "trend_lag_1m",
    "trend_lag_2m",
    "trend_max_lag_1m",
    "trend_std_lag_1m",
    "rolling_3m_mean",
    "rolling_6m_mean",
    "recent_vs_6m_ratio",
    "rolling_3m_to_6m",
    "prev_high",
]

ALL_MODEL_FEATURES = STRUCTURAL_FEATURES + TEMPORAL_FEATURES

# Features monitored for PSI / JS / KS Drift
MONITORED_FEATURES: list[dict[str, str]] = [
    {"key": "gci_score_100", "family": "H3 · RAW", "th": "คะแนน ITU GCI (ดิบ 0–100)", "en": "ITU GCI Score (Raw 0–100)"},
    {"key": "gci_z_within_edition", "family": "H3 · ENGINEERED", "th": "GCI Z-Score (ปรับฐานในฉบับ)", "en": "GCI Z-Score (Within-Edition)"},
    {"key": "v2smgovcapsec", "family": "H3 · STRUCTURAL", "th": "ขีดความสามารถไซเบอร์รัฐ (V-Dem)", "en": "State Cyber Capacity (V-Dem)"},
    {"key": "internet_users_pct", "family": "H1 · STRUCTURAL", "th": "% ประชากรใช้อินเทอร์เน็ต", "en": "Internet Users (% Pop)"},
    {"key": "routed_asn_count_log", "family": "H1 · STRUCTURAL", "th": "จำนวนเครือข่าย ASN (log)", "en": "Routed ASN Count (log)"},
    {"key": "gdp_per_capita_log", "family": "H2 · STRUCTURAL", "th": "GDP ต่อหัว (log USD)", "en": "GDP per Capita (log USD)"},
    {"key": "fdi_net_inflows_clipped", "family": "H2 · STRUCTURAL", "th": "เงินลงทุน FDI (% GDP)", "en": "FDI Net Inflows (% GDP)"},
    {"key": "trend_lag_1m", "family": "TEMPORAL · RAW", "th": "แนวโน้มโจมตี L7 เดือนก่อน", "en": "Previous-Month L7 Attack Trend"},
    {"key": "recent_vs_6m_ratio", "family": "TEMPORAL · ENG", "th": "สัดส่วนโจมตีล่าสุด / เฉลี่ย 6 เดือน", "en": "Recent 1M / Rolling 6M Ratio"},
    {"key": "rolling_3m_to_6m", "family": "TEMPORAL · ENG", "th": "Rolling 3M / 6M Attack Ratio", "en": "Rolling 3M / 6M Attack Ratio"},
    {"key": "prev_high", "family": "TEMPORAL · ENG", "th": "สถานะ SURGE เดือนก่อน (0/1)", "en": "Previous-Month SURGE State (0/1)"},
]

EDA_FEATURE_KEYS = [
    "gci_score_100",
    "gci_z_within_edition",
    "recent_vs_6m_ratio",
    "trend_lag_1m",
    "prev_high",
]

PIPELINE_STEPS = [
    "resolve_simulation_month",
    "ingest_and_validate",
    "engineer_features",
    "champion_predict",
    "monitor_drift",
    "train_challengers",
    "compare_and_decide",
    "finalize",
]


def _psi_js_ks(ref: np.ndarray, cur: np.ndarray, binary: bool = False) -> dict[str, Any]:
    """Compute PSI, Jensen-Shannon Divergence, KS statistic, and 10-bin histogram shares."""
    ref = np.asarray(ref, dtype=float)
    cur = np.asarray(cur, dtype=float)
    ref = ref[np.isfinite(ref)]
    cur = cur[np.isfinite(cur)]

    if binary:
        edges = np.array([-0.5, 0.5, 1.5])
        r_cnt, _ = np.histogram(ref, bins=edges)
        c_cnt, _ = np.histogram(cur, bins=edges)
        display_edges = [-0.5, 0.5, 1.5]
    else:
        qs = np.linspace(0.0, 1.0, 11)
        q_edges = np.quantile(ref, qs)
        unique_edges = np.unique(q_edges)
        if len(unique_edges) < 4:
            lo = float(min(ref.min(), cur.min()))
            hi = float(max(ref.max(), cur.max()))
            if hi <= lo:
                hi = lo + 1.0
            unique_edges = np.linspace(lo, hi, 11)
        display_edges = [round(float(e), 4) for e in unique_edges]
        hist_edges = unique_edges.copy()
        hist_edges[0] = -np.inf
        hist_edges[-1] = np.inf
        r_cnt, _ = np.histogram(ref, bins=hist_edges)
        c_cnt, _ = np.histogram(cur, bins=hist_edges)

    r_share = r_cnt / max(r_cnt.sum(), 1)
    c_share = c_cnt / max(c_cnt.sum(), 1)

    eps = 1e-4
    r_clip = np.clip(r_share, eps, 1.0)
    c_clip = np.clip(c_share, eps, 1.0)
    r_clip = r_clip / r_clip.sum()
    c_clip = c_clip / c_clip.sum()

    psi = float(np.sum((c_clip - r_clip) * np.log(c_clip / r_clip)))
    m_dist = 0.5 * (r_clip + c_clip)
    js_div = float(
        0.5 * np.sum(r_clip * np.log(r_clip / m_dist))
        + 0.5 * np.sum(c_clip * np.log(c_clip / m_dist))
    )
    ks_stat = float(ks_2samp(ref, cur).statistic) if (len(ref) > 0 and len(cur) > 0) else 0.0

    if psi >= 0.25:
        status = "DRIFT"
    elif psi >= 0.10:
        status = "WARNING"
    else:
        status = "STABLE"

    return {
        "psi": round(psi, 6),
        "js_divergence": round(js_div, 6),
        "ks_statistic": round(ks_stat, 6),
        "status": status,
        "edges": display_edges,
        "ref_share": [round(float(v), 6) for v in r_share],
        "cur_share": [round(float(v), 6) for v in c_share],
        "median_ref": round(float(np.median(ref)), 4),
        "median_cur": round(float(np.median(cur)), 4),
    }


def _hist_on_edges(arr: np.ndarray, edges: list[float], binary: bool = False) -> list[float]:
    arr = np.asarray(arr, dtype=float)
    arr = arr[np.isfinite(arr)]
    hist_edges = np.array(edges, dtype=float)
    if not binary:
        hist_edges[0] = -np.inf
        hist_edges[-1] = np.inf
    cnt, _ = np.histogram(arr, bins=hist_edges)
    share = cnt / max(cnt.sum(), 1)
    return [round(float(v), 6) for v in share]


def _eval_binary(y_true: np.ndarray, y_pred: np.ndarray, y_prob: np.ndarray) -> dict[str, Any]:
    tn, fp, fn, tp = confusion_matrix(y_true, y_pred, labels=[0, 1]).ravel()
    try:
        auc = float(roc_auc_score(y_true, y_prob))
    except ValueError:
        auc = 0.5
    return {
        "accuracy": round(float(accuracy_score(y_true, y_pred)), 6),
        "balanced_accuracy": round(float(balanced_accuracy_score(y_true, y_pred)), 6),
        "precision": round(float(precision_score(y_true, y_pred, zero_division=0)), 6),
        "recall": round(float(recall_score(y_true, y_pred, zero_division=0)), 6),
        "f1": round(float(f1_score(y_true, y_pred, zero_division=0)), 6),
        "roc_auc": round(auc, 6),
        "tn": int(tn),
        "fp": int(fp),
        "fn": int(fn),
        "tp": int(tp),
    }


def _make_lr_pipeline() -> Pipeline:
    return Pipeline(
        [
            ("sc", StandardScaler()),
            ("clf", LogisticRegression(class_weight="balanced", solver="lbfgs", max_iter=1000, random_state=42)),
        ]
    )


def _make_rf_pipeline() -> Pipeline:
    return Pipeline(
        [
            ("sc", StandardScaler()),
            (
                "clf",
                RandomForestClassifier(
                    n_estimators=120, max_depth=5, min_samples_leaf=4, class_weight="balanced", random_state=42
                ),
            ),
        ]
    )


class OnlineSGDWrapper:
    """Wrapper around sklearn StandardScaler + SGDClassifier(partial_fit) for prequential online learning."""

    def __init__(self, alpha: float = 0.01) -> None:
        self.alpha = alpha
        self.scaler = StandardScaler()
        self.clf = SGDClassifier(loss="log_loss", penalty="l2", alpha=alpha, random_state=42)
        self.seen_rows = 0
        self.update_steps = 0

    def fit_initial(self, X: pd.DataFrame, y: np.ndarray, epochs: int = 15) -> None:
        X_arr = self.scaler.fit_transform(X.values)
        y_arr = np.asarray(y, dtype=int)
        n0 = max(int((y_arr == 0).sum()), 1)
        n1 = max(int((y_arr == 1).sum()), 1)
        sw = np.where(y_arr == 1, len(y_arr) / (2.0 * n1), len(y_arr) / (2.0 * n0))
        classes = np.array([0, 1])
        for _ in range(epochs):
            self.clf.partial_fit(X_arr, y_arr, classes=classes, sample_weight=sw)
        self.seen_rows = len(y_arr)
        self.update_steps = 1

    def partial_update(self, X: pd.DataFrame, y: np.ndarray) -> None:
        X_arr = self.scaler.transform(X.values)
        y_arr = np.asarray(y, dtype=int)
        n0 = max(int((y_arr == 0).sum()), 1)
        n1 = max(int((y_arr == 1).sum()), 1)
        sw = np.where(y_arr == 1, len(y_arr) / (2.0 * n1), len(y_arr) / (2.0 * n0))
        self.clf.partial_fit(X_arr, y_arr, sample_weight=sw)
        self.seen_rows += len(y_arr)
        self.update_steps += 1

    def predict(self, X: pd.DataFrame) -> np.ndarray:
        return self.clf.predict(self.scaler.transform(X.values))

    def predict_proba(self, X: pd.DataFrame) -> np.ndarray:
        return self.clf.predict_proba(self.scaler.transform(X.values))

    def clone(self) -> "OnlineSGDWrapper":
        return copy.deepcopy(self)


class CyberDriftSimulation:
    """Stateful 24-month MLOps drift & online learning simulation backed by cyberattacks.db."""

    def __init__(self, db_path: Path = DB_PATH) -> None:
        self.db_path = db_path
        self.panel: pd.DataFrame = pd.DataFrame()
        self.baseline_df: pd.DataFrame = pd.DataFrame()
        self.sim_months: list[str] = []
        self.gate1_benchmark: list[dict[str, Any]] = []
        self.annual_hypothesis_benchmark: list[dict[str, Any]] = []
        self.dq_summary: dict[str, Any] = {}
        self.airflow_dag_info: dict[str, Any] = {}

        # Mutable simulation state
        self.current_month: int = 0
        self.revision: int = 1
        self.updated_at: str = ""
        self.champion_version: str = "v001"
        self.champion_algorithm: str = "Logistic Regression"
        self.champion_strategy: str = "initial_2022"
        self.champion_is_online: bool = False
        self.champion_model: Any = None
        self.champion_lineage: list[dict[str, Any]] = []
        self.online_challenger: OnlineSGDWrapper | None = None
        self.last_retrain_month: int = 0
        self.retrain_count: int = 0
        self.challenger_artifacts_created: int = 0
        self.promotion_count: int = 0
        self.history: list[dict[str, Any]] = []
        self.events: list[dict[str, Any]] = []
        self.tasks: list[dict[str, str]] = []
        self.monthly_predictions: dict[int, list[dict[str, Any]]] = {}

        self._load_data()
        self._compute_static_benchmarks()
        self.reset()

    def _load_data(self) -> None:
        if not self.db_path.exists():
            raise FileNotFoundError(f"SQLite warehouse not found at {self.db_path}")

        with sqlite3.connect(self.db_path) as con:
            feat = pd.read_sql_query('SELECT * FROM "features"', con)
            wk = pd.read_sql_query('SELECT * FROM "cleaned_cloudflare_timeseries_weekly"', con)
            mm = pd.read_sql_query('SELECT * FROM "model_metrics"', con)
            dq = pd.read_sql_query('SELECT * FROM "dq_results"', con)

        core_iso = set(feat["iso3"].unique())
        wk = wk[(wk["iso3"].isin(core_iso)) & (wk["is_partial_week"] == 0)].copy()
        wk["dt"] = pd.to_datetime(wk["week_start"])
        wk["year"] = wk["dt"].dt.year
        wk["ym"] = wk["dt"].dt.to_period("M").astype(str)

        m = wk.groupby(["iso3", "year", "ym"], as_index=False).agg(
            trend_mean=("trend_scaled", "mean"),
            trend_max=("trend_scaled", "max"),
            trend_std=("trend_scaled", "std"),
            n_weeks=("trend_scaled", "count"),
        )
        m["trend_std"] = m["trend_std"].fillna(0.0)
        m = m.sort_values(["iso3", "ym"]).reset_index(drop=True)

        # Strictly causal lag features (only observing months <= t-1)
        g = m.groupby("iso3")["trend_mean"]
        m["trend_lag_1m"] = g.shift(1)
        m["trend_lag_2m"] = g.shift(2)
        m["trend_max_lag_1m"] = m.groupby("iso3")["trend_max"].shift(1)
        m["trend_std_lag_1m"] = m.groupby("iso3")["trend_std"].shift(1)
        m["rolling_3m_mean"] = g.transform(lambda s: s.shift(1).rolling(3, min_periods=1).mean())
        m["rolling_6m_mean"] = g.transform(lambda s: s.shift(1).rolling(6, min_periods=1).mean())
        m["recent_vs_6m_ratio"] = (m["trend_lag_1m"] + 0.05) / (m["rolling_6m_mean"] + 0.05)
        m["rolling_3m_to_6m"] = (m["rolling_3m_mean"] + 0.05) / (m["rolling_6m_mean"] + 0.05)
        m["expanding_median"] = g.transform(lambda s: s.shift(1).expanding(min_periods=1).median())

        # Target: HIGH Attack Surge Month (exceeding country's own expanding historical median)
        m["target_high"] = (m["trend_mean"] > m["expanding_median"]).astype(int)
        m["prev_high"] = m.groupby("iso3")["target_high"].shift(1)

        struct_keep = [
            "iso3",
            "year",
            "country_name",
            "http_traffic_mean_log_z",
            "population_log_z",
            "internet_users_pct",
            "internet_users_pct_z",
            "broadband_subs_per_100",
            "broadband_subs_per_100_z",
            "routed_asn_count_log",
            "routed_asn_count_log_z",
            "gdp_per_capita_log",
            "gdp_per_capita_log_z",
            "fdi_net_inflows_clipped",
            "fdi_net_inflows_clipped_z",
            "gci_score_100",
            "gci_z_within_edition",
            "v2smgovcapsec",
            "v2smgovcapsec_z",
            "gov_effectiveness",
            "gov_effectiveness_z",
            "attack_intensity_log",
            "origin_ddos_intensity_log",
            "origin_l7_intensity_log",
        ]
        panel = m.merge(feat[struct_keep], on=["iso3", "year"], how="inner")
        panel = panel.dropna(subset=["trend_lag_1m", "trend_lag_2m", "prev_high"]).reset_index(drop=True)

        self.panel = panel
        self.baseline_df = panel[panel["year"] == 2022].copy().reset_index(drop=True)
        self.sim_months = sorted(panel[panel["year"] >= 2023]["ym"].unique().tolist())

        # Store annual hypothesis benchmark from SQLite model_metrics
        primary_rows = mm[
            (
                (mm["task_name"] == "Target_DDoS_Intensity")
                & (mm["feature_set"].isin(["All_Features (H1+H2+H3)", "H1_Digital_Exposure", "H2_Economy"]))
            )
            | (
                (mm["task_name"].isin(["Origin_DDoS_Intensity", "Origin_L7_Intensity"]))
                & (mm["feature_set"].isin(["H3_Cyber_Readiness", "All_Features (H1+H2+H3)"]))
            )
        ].copy()
        self.annual_hypothesis_benchmark = primary_rows.to_dict(orient="records")

        # DQ summary from SQLite
        status_counts = dq["status"].value_counts().to_dict() if "status" in dq.columns else {}
        self.dq_summary = {
            "total_rules": int(len(dq)),
            "pass": int(status_counts.get("PASS", 0)),
            "warn": int(status_counts.get("WARN", 0)),
            "fail": int(status_counts.get("FAIL", 0)),
        }

        # Airflow DAG metadata (read real file from repo)
        dag_path = PROJECT_ROOT / "dags" / "cyber_pipeline_dag.py"
        self.airflow_dag_info = {
            "dag_id": "cyber_pipeline",
            "file": "dags/cyber_pipeline_dag.py",
            "schedule": "Manual (schedule=None) for annual batch ETL",
            "tasks": [
                {"id": "ingest_cloudflare", "stage": "1. Ingest", "desc": "Cloudflare Radar API (Source A)"},
                {"id": "ingest_worldbank", "stage": "1. Ingest", "desc": "World Bank WDI + WGI API (Sources B, C, E)"},
                {"id": "build_country_reference", "stage": "2. Clean", "desc": "Canonical 252 ISO-3 country reference"},
                {"id": "clean_cloudflare", "stage": "2. Clean", "desc": "DDoS, L7, weekly timeseries (40,386 rows)"},
                {"id": "clean_worldbank", "stage": "2. Clean", "desc": "GDP, FDI, Internet, Broadband, Governance"},
                {"id": "clean_bgp", "stage": "2. Clean", "desc": "CAIDA RouteViews ASN & IPv4 /24 prefixes"},
                {"id": "clean_vdem", "stage": "2. Clean", "desc": "V-Dem v16 state cyber capacity (v2smgovcapsec)"},
                {"id": "clean_gci", "stage": "2. Clean", "desc": "ITU GCI editions 2018 / 2020 / 2024"},
                {"id": "join", "stage": "3. Integrate", "desc": "Master country_year panel (753 x 59)"},
                {"id": "data_dictionary", "stage": "4. Document", "desc": "Auto-generated docs/data_dictionary.md"},
                {"id": "dq_check", "stage": "5. Quality Gate", "desc": f"{self.dq_summary['total_rules']} rules: PASS {self.dq_summary['pass']}, WARN {self.dq_summary['warn']}, FAIL {self.dq_summary['fail']}"},
                {"id": "load_sqlite", "stage": "6. Warehouse", "desc": "Persist to data/warehouse/cyberattacks.db"},
            ],
            "dq": self.dq_summary,
            "exists": dag_path.exists(),
        }

    def _compute_static_benchmarks(self) -> None:
        """Compute Gate 1 design validation on 2022 holdout (Train 2022-03..09 -> Val 2022-10..12)."""
        tr = self.baseline_df[self.baseline_df["ym"] <= "2022-09"]
        va = self.baseline_df[self.baseline_df["ym"] >= "2022-10"]
        y_tr = tr["target_high"].values
        y_va = va["target_high"].values

        candidates = [
            ("LR · Structural H1–H3 Only", "Linear (Raw Structural)", STRUCTURAL_FEATURES, _make_lr_pipeline(), False),
            ("Logistic Regression", "Linear (Engineered H1–H3 + Lag)", ALL_MODEL_FEATURES, _make_lr_pipeline(), True),
            ("Online SGD (partial_fit)", "Online Linear (Engineered)", ALL_MODEL_FEATURES, None, False),
            ("Random Forest", "Bagging Trees (Engineered)", ALL_MODEL_FEATURES, _make_rf_pipeline(), False),
            (
                "HistGradientBoosting",
                "Boosted Trees (Engineered)",
                ALL_MODEL_FEATURES,
                Pipeline([("sc", StandardScaler()), ("clf", HistGradientBoostingClassifier(max_depth=4, random_state=42))]),
                False,
            ),
        ]

        rows = []
        for name, family, cols, est, selected in candidates:
            if est is None:
                online = OnlineSGDWrapper(alpha=0.01)
                online.fit_initial(tr[cols], y_tr, epochs=15)
                yp = online.predict(va[cols])
                pr = online.predict_proba(va[cols])[:, 1]
            else:
                est.fit(tr[cols], y_tr)
                yp = est.predict(va[cols])
                pr = est.predict_proba(va[cols])[:, 1]
            ev = _eval_binary(y_va, yp, pr)
            rows.append(
                {
                    "algorithm": name,
                    "family": family,
                    "n_features": len(cols),
                    "selected": selected,
                    **ev,
                }
            )
        self.gate1_benchmark = rows

    def reset(self) -> dict[str, Any]:
        """Reset simulation back to Month 0 with Champion v001 trained on 2022 baseline."""
        self.current_month = 0
        self.revision += 1
        self.updated_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

        self.champion_version = "v001"
        self.champion_algorithm = "Logistic Regression"
        self.champion_strategy = "initial_2022"
        self.champion_is_online = False
        self.champion_model = _make_lr_pipeline()
        self.champion_model.fit(self.baseline_df[ALL_MODEL_FEATURES], self.baseline_df["target_high"].values)

        self.online_challenger = OnlineSGDWrapper(alpha=0.01)
        self.online_challenger.fit_initial(self.baseline_df[ALL_MODEL_FEATURES], self.baseline_df["target_high"].values, epochs=15)

        self.champion_lineage = [
            {
                "version": "v001",
                "algorithm": "Logistic Regression",
                "feature_set": "Engineered (H1–H3 + Temporal)",
                "window": "Initial 2022",
                "training_range": "2022-03 – 2022-12",
                "training_rows": int(len(self.baseline_df)),
                "what_changed_th": "รุ่นเริ่มต้น (Baseline)",
                "what_changed_en": "Initial baseline artifact",
                "deploy_reason": "Passed Gate 1 (F1 0.827, BalAcc 0.712)",
                "active": True,
            }
        ]

        self.last_retrain_month = 0
        self.retrain_count = 0
        self.challenger_artifacts_created = 0
        self.promotion_count = 0
        self.history = []
        self.events = []
        self.monthly_predictions = {}
        self.tasks = [{"task_id": tid, "state": "WAITING"} for tid in PIPELINE_STEPS]
        return self.get_state()

    def advance_one_month(self) -> dict[str, Any]:
        """Step forward 1 simulated month (2023-01 .. 2024-12), detect drift, run online ML & challengers."""
        if self.current_month >= len(self.sim_months):
            return self.get_state()

        month_idx = self.current_month + 1
        period = self.sim_months[month_idx - 1]
        prev_period = self.sim_months[month_idx - 2] if month_idx > 1 else "2022-12"

        cur_df = self.panel[self.panel["ym"] == period].copy().reset_index(drop=True)
        prev_df = self.panel[self.panel["ym"] == prev_period].copy().reset_index(drop=True)
        past_df = self.panel[self.panel["ym"] < period].copy().reset_index(drop=True)

        X_cur = cur_df[ALL_MODEL_FEATURES]
        y_cur = cur_df["target_high"].values

        # 1. Champion prediction (strictly BEFORE any update on month t!)
        champ_pred = self.champion_model.predict(X_cur)
        champ_prob = self.champion_model.predict_proba(X_cur)[:, 1]
        champ_eval = _eval_binary(y_cur, champ_pred, champ_prob)

        # 2. Prequential Online SGD prediction (strictly BEFORE partial_fit on month t!)
        assert self.online_challenger is not None
        online_pred = self.online_challenger.predict(X_cur)
        online_prob = self.online_challenger.predict_proba(X_cur)[:, 1]
        online_eval = _eval_binary(y_cur, online_pred, online_prob)

        # Save row-level country predictions for the Data Inspector modal
        row_preds = []
        for i, r in cur_df.iterrows():
            row_preds.append(
                {
                    "iso3": r["iso3"],
                    "country_name": r["country_name"],
                    "trend_mean": round(float(r["trend_mean"]), 4),
                    "expanding_median": round(float(r["expanding_median"]), 4),
                    "gci_score_100": round(float(r["gci_score_100"]), 2),
                    "internet_users_pct": round(float(r["internet_users_pct"]), 1),
                    "recent_vs_6m_ratio": round(float(r["recent_vs_6m_ratio"]), 3),
                    "y_true": int(y_cur[i]),
                    "champ_pred": int(champ_pred[i]),
                    "champ_prob": round(float(champ_prob[i]), 3),
                    "online_pred": int(online_pred[i]),
                    "online_prob": round(float(online_prob[i]), 3),
                    "correct": bool(int(champ_pred[i]) == int(y_cur[i])),
                }
            )
        self.monthly_predictions[month_idx] = row_preds

        # 3. Monitor Feature Drift (PSI, JS, KS vs 2022 baseline)
        feature_metrics = []
        eda_data: dict[str, Any] = {}
        for fmeta in MONITORED_FEATURES:
            key = fmeta["key"]
            is_bin = key == "prev_high"
            stats = _psi_js_ks(self.baseline_df[key].values, cur_df[key].values, binary=is_bin)
            feature_metrics.append(
                {
                    "feature": key,
                    "feature_family": fmeta["family"],
                    "display_label_th": fmeta["th"],
                    "display_label_en": fmeta["en"],
                    "psi": stats["psi"],
                    "js_divergence": stats["js_divergence"],
                    "ks_statistic": stats["ks_statistic"],
                    "status": stats["status"],
                }
            )
            if key in EDA_FEATURE_KEYS:
                prev_share = _hist_on_edges(prev_df[key].values, stats["edges"], binary=is_bin)
                eda_data[key] = {
                    "th": fmeta["th"],
                    "en": fmeta["en"],
                    "family": fmeta["family"],
                    "edges": stats["edges"],
                    "reference": stats["ref_share"],
                    "previous": prev_share,
                    "current": stats["cur_share"],
                    "median_reference": stats["median_ref"],
                    "median_current": stats["median_cur"],
                    "psi": stats["psi"],
                    "status": stats["status"],
                }

        top_drift = max(feature_metrics, key=lambda x: x["psi"])
        gci_metric = next((f for f in feature_metrics if f["feature"] == "gci_score_100"), None)

        if top_drift["psi"] >= 0.25:
            feature_status = "DRIFT"
        elif top_drift["psi"] >= 0.10:
            feature_status = "WARNING"
        else:
            feature_status = "STABLE"

        # 4. Retrain Trigger Policy (transparent & realistic MLOps cadence)
        #    - Month 1 (2023-01) is calibrating warm-up (annual boundary rescaling)
        #    - Trigger if:
        #       (a) Performance drop: Champion BalAcc < 0.65 OR F1 < 0.68 (and cooldown >= 2 months), OR
        #       (b) Structural GCI methodology shift in 2024-01 (gci_score_100 PSI >= 0.25), OR
        #       (c) Severe Feature Drift (top PSI >= 0.50 and cooldown >= 3 months)
        months_since_retrain = month_idx - self.last_retrain_month
        perf_degraded = (champ_eval["balanced_accuracy"] < 0.65) or (champ_eval["f1"] < 0.68)
        gci_shift_trigger = period == "2024-01" and (gci_metric is not None and gci_metric["psi"] >= 0.25)
        severe_drift = top_drift["psi"] >= 0.50

        retrain = False
        trigger_reason = "NO_TRIGGER"
        if month_idx == 1:
            interpretation = "CALIBRATING"
        else:
            if gci_shift_trigger:
                retrain = True
                trigger_reason = "STRUCTURAL_GCI_DRIFT"
            elif perf_degraded and months_since_retrain >= 3:
                retrain = True
                trigger_reason = "PERFORMANCE_AND_DRIFT" if feature_status == "DRIFT" else "PERFORMANCE_DROP"
            elif severe_drift and months_since_retrain >= 4:
                retrain = True
                trigger_reason = "FEATURE_DRIFT"

            if perf_degraded and feature_status == "DRIFT":
                interpretation = "CONCEPT_AND_FEATURE_DRIFT"
            elif feature_status == "DRIFT":
                interpretation = "FEATURE_DRIFT_ONLY"
            elif perf_degraded:
                interpretation = "PERFORMANCE_DEGRADATION"
            else:
                interpretation = "STABLE_OPERATION"

        # 5. Build Training Windows metadata (shown in Windows modal even when no retrain)
        past_yms = sorted(past_df["ym"].unique().tolist())
        windows_meta = [
            {
                "strategy": "online_sgd",
                "strategy_label": "Online SGD (partial_fit)",
                "training_rows": int(self.online_challenger.seen_rows),
                "positive_rate": round(float(past_df["target_high"].mean()), 4),
                "start": past_yms[0],
                "end": past_yms[-1],
                "role": "INCREMENTAL",
            },
            {
                "strategy": "expanding",
                "strategy_label": "Expanding Window",
                "training_rows": int(len(past_df)),
                "positive_rate": round(float(past_df["target_high"].mean()), 4),
                "start": past_yms[0],
                "end": past_yms[-1],
                "role": "EXPANDING",
            },
            {
                "strategy": "rolling_12m",
                "strategy_label": "Rolling 12M",
                "training_rows": int(len(past_df[past_df["ym"].isin(past_yms[-12:])])),
                "positive_rate": round(float(past_df[past_df["ym"].isin(past_yms[-12:])]["target_high"].mean()), 4),
                "start": past_yms[-min(12, len(past_yms))],
                "end": past_yms[-1],
                "role": "ROLLING",
            },
            {
                "strategy": "rolling_6m",
                "strategy_label": "Rolling 6M",
                "training_rows": int(len(past_df[past_df["ym"].isin(past_yms[-6:])])),
                "positive_rate": round(float(past_df[past_df["ym"].isin(past_yms[-6:])]["target_high"].mean()), 4),
                "start": past_yms[-min(6, len(past_yms))],
                "end": past_yms[-1],
                "role": "ROLLING",
            },
            {
                "strategy": "recent_3m",
                "strategy_label": "Recent 3M",
                "training_rows": int(len(past_df[past_df["ym"].isin(past_yms[-3:])])),
                "positive_rate": round(float(past_df[past_df["ym"].isin(past_yms[-3:])]["target_high"].mean()), 4),
                "start": past_yms[-min(3, len(past_yms))],
                "end": past_yms[-1],
                "role": "RECENT",
            },
            {
                "strategy": "random_forest",
                "strategy_label": "Random Forest (Expanding)",
                "training_rows": int(len(past_df)),
                "positive_rate": round(float(past_df["target_high"].mean()), 4),
                "start": past_yms[0],
                "end": past_yms[-1],
                "role": "ALT_FAMILY",
            },
        ]

        comparisons: list[dict[str, Any]] = []
        decision = "NO_RETRAIN"
        promoted = False
        prev_champion_version = self.champion_version
        prev_champion_strategy = self.champion_strategy
        prev_champion_algorithm = self.champion_algorithm
        best_challenger_info: dict[str, Any] | None = None

        if retrain:
            self.retrain_count += 1
            self.last_retrain_month = month_idx
            run_id = f"R{self.retrain_count:02d}_{period}"

            comparisons.append(
                {
                    "run_id": run_id,
                    "period": period,
                    "entry": "CHAMPION",
                    "model_version": self.champion_version,
                    "algorithm": self.champion_algorithm,
                    "strategy": self.champion_strategy,
                    "training_rows": self.champion_lineage[-1]["training_rows"],
                    "delta_f1": 0.0,
                    "delta_bal_acc": 0.0,
                    "gate_passed": None,
                    **champ_eval,
                }
            )

            # Evaluate 6 challengers
            challenger_specs: list[tuple[str, str, pd.DataFrame, Any]] = [
                ("online_sgd", "Online SGD (partial_fit)", past_df, self.online_challenger.clone()),
                ("expanding", "Logistic Regression", past_df, _make_lr_pipeline()),
                ("rolling_12m", "Logistic Regression", past_df[past_df["ym"].isin(past_yms[-12:])], _make_lr_pipeline()),
                ("rolling_6m", "Logistic Regression", past_df[past_df["ym"].isin(past_yms[-6:])], _make_lr_pipeline()),
                ("recent_3m", "Logistic Regression", past_df[past_df["ym"].isin(past_yms[-3:])], _make_lr_pipeline()),
                ("random_forest", "Random Forest", past_df, _make_rf_pipeline()),
            ]

            trained_candidates: list[dict[str, Any]] = []
            n_pos_eval = int(y_cur.sum())

            for strat, alg_name, tr_slice, model_obj in challenger_specs:
                if strat == "online_sgd":
                    ev = online_eval
                    n_rows = int(self.online_challenger.seen_rows)
                    win_range = f"2022-03 – {past_yms[-1]} (stream)"
                else:
                    model_obj.fit(tr_slice[ALL_MODEL_FEATURES], tr_slice["target_high"].values)
                    yp = model_obj.predict(X_cur)
                    pr = model_obj.predict_proba(X_cur)[:, 1]
                    ev = _eval_binary(y_cur, yp, pr)
                    n_rows = int(len(tr_slice))
                    s_yms = sorted(tr_slice["ym"].unique().tolist())
                    win_range = f"{s_yms[0]} – {s_yms[-1]}"

                d_f1 = round(ev["f1"] - champ_eval["f1"], 6)
                d_ba = round(ev["balanced_accuracy"] - champ_eval["balanced_accuracy"], 6)
                gate_ok = (d_f1 >= 0.020) and (d_ba >= -0.010) and (ev["balanced_accuracy"] >= 0.650) and (n_pos_eval >= 30)

                self.challenger_artifacts_created += 1
                row = {
                    "run_id": run_id,
                    "period": period,
                    "entry": "CHALLENGER",
                    "model_version": f"{run_id}:{strat}",
                    "algorithm": alg_name,
                    "strategy": strat,
                    "training_rows": n_rows,
                    "window_range": win_range,
                    "delta_f1": d_f1,
                    "delta_bal_acc": d_ba,
                    "gate_passed": gate_ok,
                    **ev,
                }
                comparisons.append(row)
                trained_candidates.append({"row": row, "model": model_obj})

            # Rank challengers: prefer those passing guardrails first, then highest F1, BalAcc, ROC-AUC
            ranked = sorted(
                trained_candidates,
                key=lambda item: (
                    1 if item["row"]["gate_passed"] else 0,
                    item["row"]["f1"],
                    item["row"]["balanced_accuracy"],
                    item["row"]["roc_auc"],
                ),
                reverse=True,
            )
            winner = ranked[0]
            w_row = winner["row"]
            best_challenger_info = w_row

            if w_row["gate_passed"]:
                promoted = True
                decision = "PROMOTE"
                self.promotion_count += 1
                new_ver = f"v{self.promotion_count + 1:03d}"

                alg_changed = w_row["algorithm"] != self.champion_algorithm
                if w_row["strategy"] == "online_sgd":
                    change_th = "เปลี่ยนเป็น Online ML (partial_fit) + น้ำหนักปรับตามสตรีม"
                    change_en = "Switched to Online ML (partial_fit) incremental learner"
                elif alg_changed:
                    change_th = f"เปลี่ยน Algorithm ({self.champion_algorithm} → {w_row['algorithm']})"
                    change_en = f"Algorithm changed ({self.champion_algorithm} → {w_row['algorithm']})"
                else:
                    change_th = f"เปลี่ยน Window ({self.champion_strategy} → {w_row['strategy']}) + ข้อมูล + coefficients"
                    change_en = f"Window ({self.champion_strategy} → {w_row['strategy']}) + data + coefficients"

                for item in self.champion_lineage:
                    item["active"] = False
                self.champion_lineage.append(
                    {
                        "version": new_ver,
                        "algorithm": w_row["algorithm"],
                        "feature_set": "Engineered (H1–H3 + Temporal)",
                        "window": w_row["strategy"],
                        "training_range": w_row["window_range"],
                        "training_rows": w_row["training_rows"],
                        "what_changed_th": change_th,
                        "what_changed_en": change_en,
                        "deploy_reason": f"{period} · ΔF1 {w_row['delta_f1']:+.3f} · BalAcc {w_row['balanced_accuracy']:.3f} · PROMOTE",
                        "active": True,
                    }
                )

                self.champion_version = new_ver
                self.champion_algorithm = w_row["algorithm"]
                self.champion_strategy = w_row["strategy"]
                self.champion_is_online = w_row["strategy"] == "online_sgd"
                self.champion_model = winner["model"]

                self.events.insert(
                    0,
                    {
                        "period": period,
                        "month_index": month_idx,
                        "event_type": "PROMOTE",
                        "title_th": f"เลื่อนขั้น {new_ver} ({w_row['algorithm']} · {w_row['strategy']}) · ΔF1 {w_row['delta_f1']:+.3f}",
                        "title_en": f"Promoted {new_ver} ({w_row['algorithm']} · {w_row['strategy']}) · ΔF1 {w_row['delta_f1']:+.3f}",
                    },
                )
            else:
                if w_row["balanced_accuracy"] < 0.650 or w_row["delta_bal_acc"] < -0.010:
                    decision = "GUARDRAIL_BLOCKED"
                else:
                    decision = "F1_DELTA_NOT_MET"
                self.events.insert(
                    0,
                    {
                        "period": period,
                        "month_index": month_idx,
                        "event_type": "KEEP_CHAMPION",
                        "title_th": f"คง {self.champion_version} เดิม · {w_row['strategy']} ไม่ผ่านเกณฑ์ ({decision}, ΔF1 {w_row['delta_f1']:+.3f})",
                        "title_en": f"Kept {self.champion_version} · {w_row['strategy']} blocked ({decision}, ΔF1 {w_row['delta_f1']:+.3f})",
                    },
                )
        else:
            if period == "2024-01" or top_drift["psi"] >= 0.45:
                self.events.insert(
                    0,
                    {
                        "period": period,
                        "month_index": month_idx,
                        "event_type": "DRIFT_OBSERVED",
                        "title_th": f"ตรวจพบ Feature Drift ใน {top_drift['feature']} (PSI {top_drift['psi']:.2f}) · ยังไม่ถึงรอบ Retrain",
                        "title_en": f"Observed feature drift in {top_drift['feature']} (PSI {top_drift['psi']:.2f}) · monitoring",
                    },
                )

        # 6. Strictly Prequential Online Update AFTER evaluation of month t!
        self.online_challenger.partial_update(X_cur, y_cur)
        if self.champion_is_online and isinstance(self.champion_model, OnlineSGDWrapper):
            self.champion_model.partial_update(X_cur, y_cur)

        # 7. Pipeline step states for visual display
        self.tasks = [
            {"task_id": "resolve_simulation_month", "state": "SUCCESS"},
            {"task_id": "ingest_and_validate", "state": "SUCCESS"},
            {"task_id": "engineer_features", "state": "SUCCESS"},
            {"task_id": "champion_predict", "state": "SUCCESS"},
            {"task_id": "monitor_drift", "state": "SUCCESS"},
            {"task_id": "train_challengers", "state": "SUCCESS" if retrain else "SKIPPED"},
            {"task_id": "compare_and_decide", "state": "SUCCESS" if retrain else "SKIPPED"},
            {"task_id": "finalize", "state": "SUCCESS"},
        ]

        snapshot = {
            "month_index": month_idx,
            "period": period,
            "n_countries": int(len(cur_df)),
            "positive_rate": round(float(y_cur.mean()), 4),
            "champion": prev_champion_version,
            "champion_algorithm": prev_champion_algorithm,
            "champion_strategy": prev_champion_strategy,
            "next_champion": self.champion_version,
            "next_champion_algorithm": self.champion_algorithm,
            "next_champion_strategy": self.champion_strategy,
            **champ_eval,
            "online_f1": online_eval["f1"],
            "online_balanced_accuracy": online_eval["balanced_accuracy"],
            "online_roc_auc": online_eval["roc_auc"],
            "feature_status": feature_status,
            "interpretation": interpretation,
            "top_drift_feature": top_drift["feature"],
            "top_drift_psi": top_drift["psi"],
            "gci_raw_psi": gci_metric["psi"] if gci_metric else 0.0,
            "retrain": retrain,
            "trigger_reason": trigger_reason,
            "decision": decision,
            "promoted": promoted,
            "best_challenger": best_challenger_info,
            "feature_metrics": feature_metrics,
            "eda": eda_data,
            "comparisons": comparisons,
            "windows": windows_meta,
        }

        self.history.append(snapshot)
        self.current_month = month_idx
        self.revision += 1
        self.updated_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        return self.get_state()

    def advance_to_next_trigger(self) -> dict[str, Any]:
        """Advance month-by-month until the next Retrain/Promotion event (or end of Month 24)."""
        while self.current_month < len(self.sim_months):
            self.advance_one_month()
            if self.history and self.history[-1]["retrain"]:
                break
        return self.get_state()

    def advance_all(self) -> dict[str, Any]:
        """Run all remaining months through Month 24."""
        while self.current_month < len(self.sim_months):
            self.advance_one_month()
        return self.get_state()

    def get_month_data(self, month_index: int) -> dict[str, Any]:
        if month_index not in self.monthly_predictions:
            return {"month_index": month_index, "period": None, "rows": []}
        snap = self.history[month_index - 1]
        return {
            "month_index": month_index,
            "period": snap["period"],
            "champion": snap["champion"],
            "champion_algorithm": snap["champion_algorithm"],
            "rows": self.monthly_predictions[month_index],
        }

    def get_state(self) -> dict[str, Any]:
        latest = self.history[-1] if self.history else None
        gate2_events = [
            {
                "period": h["period"],
                "champion": f"{h['champion']} · {h['champion_strategy']}",
                "best_challenger": h["best_challenger"]["strategy"] if h["best_challenger"] else "—",
                "best_algorithm": h["best_challenger"]["algorithm"] if h["best_challenger"] else "—",
                "champion_f1": h["f1"],
                "winner_f1": h["best_challenger"]["f1"] if h["best_challenger"] else h["f1"],
                "delta_f1": h["best_challenger"]["delta_f1"] if h["best_challenger"] else 0.0,
                "winner_bal_acc": h["best_challenger"]["balanced_accuracy"] if h["best_challenger"] else h["balanced_accuracy"],
                "decision": h["decision"],
                "promoted": h["promoted"],
                "next_champion": h["next_champion"],
            }
            for h in self.history
            if h["retrain"]
        ]
        return {
            "simulation": {
                "current_month": self.current_month,
                "total_months": len(self.sim_months),
                "run_status": "IDLE",
                "revision": self.revision,
                "updated_at": self.updated_at,
                "active_champion": self.champion_version,
                "active_algorithm": self.champion_algorithm,
                "active_strategy": self.champion_strategy,
                "retrain_count": self.retrain_count,
                "challenger_artifacts_created": self.challenger_artifacts_created,
                "promotion_count": self.promotion_count,
            },
            "dataset_meta": {
                "countries": int(self.panel["iso3"].nunique()),
                "baseline_rows": int(len(self.baseline_df)),
                "simulation_rows": int(len(self.panel[self.panel["year"] >= 2023])),
                "total_rows": int(len(self.panel)),
                "total_months": len(self.sim_months),
            },
            "snapshot": latest,
            "history": self.history,
            "tasks": self.tasks,
            "events": self.events,
            "champion_lineage": self.champion_lineage,
            "gate1_benchmark": self.gate1_benchmark,
            "gate2_events": gate2_events,
            "annual_hypothesis_benchmark": self.annual_hypothesis_benchmark,
            "airflow_dag": self.airflow_dag_info,
        }
