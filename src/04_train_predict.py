#!/usr/bin/env python3
"""Fase 4: Entrenamiento, Validación Espacial (10 particiones) + Temporal (2026),
Baseline de Catedral, Evaluación por Anillos, Ablación por Fuente/Factor y Explicabilidad.

Aplica estrictamente los guardrails científicos (IEEE IGARSS):
  - Dominio urbano oficial IMEPLAN (100% pre-2026, sin fuga del target).
  - Excluye capas de cobertura solo periférica (drenaje municipal/colectores fuera de SIAPA).
  - Evaluación 1: Spatial Block CV repetido (10 particiones × 5 folds, bloques 4 km × 4 km).
  - Evaluación 2: Validación Temporal estricta (2020–2025 → 2026, solo variables pre-2026).
  - Línea base exigente: Cercanía al centro (Catedral de Guadalajara) + prueba de DeLong e IC 95%.
  - Evaluación por anillos concéntricos (0–3, 3–6, 6–10, >10 km) para aislar señal más allá de la centralidad.
  - Ablación por fuente de datos (Satélite / DEM / IMEPLAN / Combinado) y por grupo de factores asociados.

Salidas:
  - outputs/risk_map_zmg_250m.tif         (GeoTIFF EPSG:32613 para QGIS)
  - outputs/risk_cells_zmg.geojson        (polígonos de riesgo Alto/Muy Alto + top_drivers)
  - outputs/risk_predictions_250m.parquet (predicciones completas en dominio urbano)
  - outputs/model_report.md               (reporte completo en Markdown)
  - outputs/model_metrics.json            (métricas estructuradas para web y paper)
  - outputs/model/shap_summary.png        (Top 15 variables TreeSHAP + grupos asociados)
  - outputs/model/rings_validation.png    (evaluación RF vs Catedral por anillos de distancia)
  - outputs/model/risk_map_preview.png    (mapa descriptivo de riesgo relativo con socavones reales)
"""

from __future__ import annotations

import argparse
import itertools
import json
import math
from pathlib import Path

import geopandas as gpd
import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
import tifffile
from scipy.stats import norm, rankdata
from shapely.geometry import Point
from sklearn.ensemble import HistGradientBoostingClassifier, RandomForestClassifier
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import average_precision_score, roc_auc_score
from sklearn.model_selection import StratifiedGroupKFold
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler

from geo_io import write_geojson

try:
    import lightgbm as lgb

    HAS_LGBM = True
except Exception:
    HAS_LGBM = False

# Coordenadas WGS84 de la Catedral Metropolitana de Guadalajara (línea base de centralidad)
CATEDRAL_LON = -103.34704
CATEDRAL_LAT = 20.67704

# Anillos concéntricos de distancia a la Catedral (km)
RING_BINS = [0.0, 3.0, 6.0, 10.0, np.inf]
RING_LABELS = ["0–3 km", "3–6 km", "6–10 km", ">10 km"]

# Regla #3: excluir variables con sesgo de cobertura SIAPA vs municipios periféricos
EXCLUDED_BIASED_COLS = {
    "colector_segments_n",
    "dist_colector_m",
    "has_drenaje_municipal",
}

NON_FEATURE_COLS = {
    "cell_id",
    "grid_row",
    "grid_col",
    "x_center",
    "y_center",
    "geometry",
    "spatial_block_id",
    "is_urban_domain",
    "sinkhole_count",
    "has_sinkhole",
    "sinkhole_count_2020_2025",
    "has_sinkhole_2020_2025",
    "sinkhole_count_2026",
    "has_sinkhole_2026",
}

LABELS_ES = {
    "cus_intensidad_max": "Intensidad CUS máx (densificación)",
    "has_cus_incremento": "Zona con incremento CUS",
    "has_rtd_densificacion": "Zona receptora RTD (densificación)",
    "densidad_pob_2020_mean": "Densidad poblacional media",
    "densidad_pob_2020_max": "Densidad poblacional máx",
    "dinamica_consolidacion": "Zona consolidada (2010–2020)",
    "dinamica_crecimiento": "Zona en crecimiento (2010–2020)",
    "dinamica_disminucion": "Colonia antigua / despoblamiento",
    "licencias_urb_500m": "Licencias urbanización (500 m)",
    "licencias_urb_2018_2025_500m": "Licencias recientes 2018–2025 (500 m)",
    "espacios_verdes_n": "Espacios verdes en celda",
    "ndvi_2020_mean": "Vegetación NDVI 2020",
    "ndvi_2026_mean": "Vegetación NDVI 2026",
    "delta_ndvi_2020_2026_mean": "Cambio vegetación ΔNDVI (media)",
    "delta_ndvi_2020_2026_p10": "Cambio vegetación ΔNDVI (p10)",
    "ndbi_2020_mean": "Superficie pavimentada NDBI 2020",
    "ndbi_2026_mean": "Superficie pavimentada NDBI 2026",
    "delta_ndbi_2020_2026_mean": "Cambio pavimento ΔNDBI (media)",
    "delta_ndbi_2020_2026_p90": "Cambio pavimento ΔNDBI (p90)",
    "riesgo_inundacion_mean": "Riesgo inundación IMEPLAN (media)",
    "riesgo_inundacion_max": "Riesgo inundación IMEPLAN (máx)",
    "riesgo_inundacion_high": "Riesgo inundación Alto/Muy alto",
    "mndwi_wet_2026_mean": "Humedad superficial MNDWI 2026",
    "mndwi_wet_2026_p90": "Humedad extrema MNDWI 2026 (p90)",
    "dem_elevation_mean": "Elevación DEM (m)",
    "slope_deg_mean": "Pendiente media (°)",
    "slope_deg_p90": "Pendiente máx p90 (°)",
    "tpi_local_mean": "Depresión topográfica TPI (media)",
    "tpi_local_p10": "Depresión topográfica TPI (p10)",
    "presion_drenaje_mean": "Presión drenaje AMG (media)",
    "presion_drenaje_max": "Presión drenaje AMG (máx)",
    "presion_drenaje_high": "Presión drenaje ALTA",
}


def feature_group(col: str) -> str:
    if col.startswith("presion_drenaje"):
        return "Presión sobre el drenaje"
    if col.startswith(("riesgo_inundacion", "mndwi", "dem_", "slope_", "tpi_")):
        return "Inundaciones y topografía"
    return "Uso de suelo y densificación"


def feature_source(col: str) -> str:
    if col.startswith(("ndvi_", "delta_ndvi", "ndbi_", "delta_ndbi", "mndwi_")):
        return "Satélite (Sentinel-2)"
    if col.startswith(("dem_", "slope_", "tpi_")):
        return "Relieve (Copernicus DEM)"
    return "Planeación (IMEPLAN)"


def compute_dist_catedral_km(df: pd.DataFrame) -> np.ndarray:
    """Distancia euclidiana (km) desde cada celda hasta la Catedral de Guadalajara (EPSG:32613)."""
    cat_pt = gpd.GeoSeries([Point(CATEDRAL_LON, CATEDRAL_LAT)], crs="EPSG:4326").to_crs("EPSG:32613").iloc[0]
    return np.hypot(df["x_center"].to_numpy(dtype="float64") - cat_pt.x, df["y_center"].to_numpy(dtype="float64") - cat_pt.y) / 1000.0


def capture_at_k(y_true: np.ndarray, scores: np.ndarray, frac: float) -> float:
    """Fracción de positivos reales capturados dentro del Top-k% de celdas de mayor riesgo."""
    if y_true.sum() == 0:
        return 0.0
    n_top = max(1, int(round(len(scores) * frac)))
    top_idx = np.argsort(scores)[::-1][:n_top]
    return float(y_true[top_idx].sum() / y_true.sum())


def delong_roc_test(y_true: np.ndarray, score_a: np.ndarray, score_b: np.ndarray) -> dict[str, float]:
    """Prueba de DeLong (Sun & Xu 2014) para comparar dos ROC-AUC correlacionados (A - B)."""
    y = np.asarray(y_true, dtype=int)
    pos_mask = y == 1
    neg_mask = y == 0
    m = int(pos_mask.sum())
    n = int(neg_mask.sum())
    if m < 2 or n < 2:
        return {"auc_a": float("nan"), "auc_b": float("nan"), "delta_auc": float("nan"), "ci95_low": float("nan"), "ci95_high": float("nan"), "p_value": float("nan")}

    def _structural(scores: np.ndarray) -> tuple[float, np.ndarray, np.ndarray]:
        x = np.asarray(scores[pos_mask], dtype="float64")
        z = np.asarray(scores[neg_mask], dtype="float64")
        tx = rankdata(x)
        tz = rankdata(z)
        txz = rankdata(np.concatenate([x, z]))
        v10 = (txz[:m] - tx) / float(n)
        v01 = 1.0 - (txz[m:] - tz) / float(m)
        auc = float(v10.mean())
        return auc, v10, v01

    auc_a, v10_a, v01_a = _structural(score_a)
    auc_b, v10_b, v01_b = _structural(score_b)

    s10 = np.cov(np.vstack([v10_a, v10_b]), ddof=1)
    s01 = np.cov(np.vstack([v01_a, v01_b]), ddof=1)
    s = s10 / float(m) + s01 / float(n)
    var_diff = float(s[0, 0] + s[1, 1] - 2.0 * s[0, 1])
    se = float(np.sqrt(max(var_diff, 1e-15)))
    delta = auc_a - auc_b
    z_stat = delta / se
    p_val = float(2.0 * norm.sf(abs(z_stat)))
    z95 = 1.959963984540054
    return {
        "auc_a": auc_a,
        "auc_b": auc_b,
        "delta_auc": delta,
        "se": se,
        "ci95_low": delta - z95 * se,
        "ci95_high": delta + z95 * se,
        "p_value": p_val,
    }


def bootstrap_capture_ci(
    y_true: np.ndarray,
    scores: np.ndarray,
    frac: float = 0.20,
    n_boot: int = 1000,
    seed: int = 42,
) -> tuple[float, float]:
    """IC 95% bootstrap estratificado para Captura Top-k%."""
    rng = np.random.default_rng(seed)
    y = np.asarray(y_true, dtype=int)
    s = np.asarray(scores, dtype="float64")
    pos_idx = np.where(y == 1)[0]
    neg_idx = np.where(y == 0)[0]
    n_pos, n_neg = len(pos_idx), len(neg_idx)
    if n_pos == 0 or n_neg == 0:
        return (float("nan"), float("nan"))

    n_total = len(y)
    n_top = max(1, int(round(n_total * frac)))
    vals = np.empty(n_boot, dtype="float64")
    for b in range(n_boot):
        bp = rng.choice(pos_idx, size=n_pos, replace=True)
        bn = rng.choice(neg_idx, size=n_neg, replace=True)
        sb = np.concatenate([s[bp], s[bn]])
        order = np.argpartition(sb, n_total - n_top)[n_total - n_top :]
        vals[b] = float((order < n_pos).sum() / n_pos)
    lo, hi = np.percentile(vals, [2.5, 97.5])
    return float(lo), float(hi)


def build_rf_pipeline(random_state: int = 42) -> Pipeline:
    return Pipeline(
        [
            ("imp", SimpleImputer(strategy="median")),
            (
                "clf",
                RandomForestClassifier(
                    n_estimators=300,
                    max_depth=5,
                    min_samples_leaf=20,
                    max_features="sqrt",
                    class_weight="balanced_subsample",
                    n_jobs=-1,
                    random_state=random_state,
                ),
            ),
        ]
    )


def build_models(random_state: int = 42) -> dict[str, Pipeline]:
    models: dict[str, Pipeline] = {
        "LogReg_L2": Pipeline(
            [
                ("imp", SimpleImputer(strategy="median")),
                ("sc", StandardScaler()),
                ("clf", LogisticRegression(C=0.15, class_weight="balanced", max_iter=1000, random_state=random_state)),
            ]
        ),
        "RandomForest_Reg": build_rf_pipeline(random_state=random_state),
    }
    if HAS_LGBM:
        models["LightGBM_Reg"] = Pipeline(
            [
                ("imp", SimpleImputer(strategy="median")),
                (
                    "clf",
                    lgb.LGBMClassifier(
                        n_estimators=150,
                        learning_rate=0.03,
                        num_leaves=7,
                        max_depth=3,
                        min_child_samples=40,
                        subsample=0.8,
                        colsample_bytree=0.8,
                        reg_alpha=1.0,
                        reg_lambda=5.0,
                        is_unbalance=True,
                        verbose=-1,
                        random_state=random_state,
                    ),
                ),
            ]
        )
    else:
        models["HistGB_Reg"] = Pipeline(
            [
                ("imp", SimpleImputer(strategy="median")),
                (
                    "clf",
                    HistGradientBoostingClassifier(
                        max_iter=120,
                        learning_rate=0.04,
                        max_leaf_nodes=8,
                        min_samples_leaf=40,
                        l2_regularization=5.0,
                        class_weight="balanced",
                        random_state=random_state,
                    ),
                ),
            ]
        )
    return models


def evaluate_spatial_cv_repeated(
    df: pd.DataFrame,
    feature_cols: list[str],
    target_col: str,
    baseline_scores: np.ndarray,
    n_splits: int = 5,
    n_repeats: int = 10,
) -> tuple[dict[str, dict[str, float]], dict[str, list[np.ndarray]]]:
    """Spatial Block CV repetido (n_repeats particiones distintas) para eliminar varianza por semilla."""
    X = df[feature_cols].to_numpy(dtype="float32")
    y = df[target_col].to_numpy(dtype=int)
    groups = df["spatial_block_id"].to_numpy()

    model_names = list(build_models().keys()) + ["Ensemble_Rank"]
    per_repeat_metrics: dict[str, list[dict[str, float]]] = {m: [] for m in model_names}
    per_repeat_oofs: dict[str, list[np.ndarray]] = {m: [] for m in model_names}

    for seed in range(n_repeats):
        cv = StratifiedGroupKFold(n_splits=n_splits, shuffle=True, random_state=seed)
        models = build_models(random_state=42)
        fold_oofs: dict[str, np.ndarray] = {}

        for name, pipe in models.items():
            oof = np.zeros(len(df), dtype="float64")
            for tr_idx, va_idx in cv.split(X, y, groups):
                pipe.fit(X[tr_idx], y[tr_idx])
                oof[va_idx] = pipe.predict_proba(X[va_idx])[:, 1]
            fold_oofs[name] = oof

        rank_stack = np.vstack([pd.Series(v).rank(pct=True).to_numpy() for v in fold_oofs.values()])
        fold_oofs["Ensemble_Rank"] = rank_stack.mean(axis=0)

        for name, oof in fold_oofs.items():
            dl = delong_roc_test(y, oof, baseline_scores)
            per_repeat_oofs[name].append(oof)
            per_repeat_metrics[name].append(
                {
                    "roc_auc": float(roc_auc_score(y, oof)),
                    "pr_auc": float(average_precision_score(y, oof)),
                    "capture_top10": capture_at_k(y, oof, 0.10),
                    "capture_top20": capture_at_k(y, oof, 0.20),
                    "capture_top30": capture_at_k(y, oof, 0.30),
                    "delta_auc_vs_catedral": dl["delta_auc"],
                    "delong_p_vs_catedral": dl["p_value"],
                }
            )

    summary: dict[str, dict[str, float]] = {
        "Baseline_Catedral": {
            "roc_auc": float(roc_auc_score(y, baseline_scores)),
            "roc_auc_std": 0.0,
            "roc_auc_min": float(roc_auc_score(y, baseline_scores)),
            "roc_auc_max": float(roc_auc_score(y, baseline_scores)),
            "pr_auc": float(average_precision_score(y, baseline_scores)),
            "pr_auc_std": 0.0,
            "capture_top10": capture_at_k(y, baseline_scores, 0.10),
            "capture_top20": capture_at_k(y, baseline_scores, 0.20),
            "capture_top30": capture_at_k(y, baseline_scores, 0.30),
            "delta_auc_vs_catedral": 0.0,
            "delong_p_median": 1.0,
        }
    }

    for name in model_names:
        rows = per_repeat_metrics[name]
        aucs = [r["roc_auc"] for r in rows]
        prs = [r["pr_auc"] for r in rows]
        summary[name] = {
            "roc_auc": float(np.mean(aucs)),
            "roc_auc_std": float(np.std(aucs, ddof=1)) if len(aucs) > 1 else 0.0,
            "roc_auc_min": float(np.min(aucs)),
            "roc_auc_max": float(np.max(aucs)),
            "pr_auc": float(np.mean(prs)),
            "pr_auc_std": float(np.std(prs, ddof=1)) if len(prs) > 1 else 0.0,
            "capture_top10": float(np.mean([r["capture_top10"] for r in rows])),
            "capture_top20": float(np.mean([r["capture_top20"] for r in rows])),
            "capture_top30": float(np.mean([r["capture_top30"] for r in rows])),
            "delta_auc_vs_catedral": float(np.mean([r["delta_auc_vs_catedral"] for r in rows])),
            "delong_p_median": float(np.median([r["delong_p_vs_catedral"] for r in rows])),
        }

    return summary, per_repeat_oofs


def evaluate_temporal_holdout(
    df: pd.DataFrame,
    pre2026_cols: list[str],
    baseline_scores: np.ndarray,
) -> tuple[dict[str, dict[str, float]], dict[str, np.ndarray]]:
    """Regla #4: entrena con 2020–2025 usando SOLO variables pre-2026 y evalúa en 2026."""
    X = df[pre2026_cols].to_numpy(dtype="float32")
    y_train = df["has_sinkhole_2020_2025"].to_numpy(dtype=int)
    y_test_2026 = df["has_sinkhole_2026"].to_numpy(dtype=int)
    new_mask = y_train == 0

    models = build_models(random_state=42)
    preds_all: dict[str, np.ndarray] = {}

    for name, pipe in models.items():
        pipe.fit(X, y_train)
        preds_all[name] = pipe.predict_proba(X)[:, 1]

    preds_all["Ensemble_Rank"] = np.vstack([pd.Series(v).rank(pct=True).to_numpy() for v in preds_all.values()]).mean(axis=0)

    def _pack(score: np.ndarray, is_baseline: bool = False) -> dict[str, float]:
        dl = delong_roc_test(y_test_2026, score, baseline_scores) if not is_baseline else {
            "delta_auc": 0.0, "ci95_low": 0.0, "ci95_high": 0.0, "p_value": 1.0
        }
        ci_lo, ci_hi = bootstrap_capture_ci(y_test_2026, score, frac=0.20, n_boot=1000, seed=42)
        return {
            "roc_auc_2026": float(roc_auc_score(y_test_2026, score)),
            "pr_auc_2026": float(average_precision_score(y_test_2026, score)),
            "capture_top10_2026": capture_at_k(y_test_2026, score, 0.10),
            "capture_top20_2026": capture_at_k(y_test_2026, score, 0.20),
            "capture_top20_ci95_low": ci_lo,
            "capture_top20_ci95_high": ci_hi,
            "roc_auc_2026_new_cells": float(roc_auc_score(y_test_2026[new_mask], score[new_mask])),
            "capture_top20_2026_new_cells": capture_at_k(y_test_2026[new_mask], score[new_mask], 0.20),
            "delta_auc_vs_catedral": float(dl["delta_auc"]),
            "delta_auc_ci95_low": float(dl["ci95_low"]),
            "delta_auc_ci95_high": float(dl["ci95_high"]),
            "delong_p_vs_catedral": float(dl["p_value"]),
        }

    results: dict[str, dict[str, float]] = {"Baseline_Catedral": _pack(baseline_scores, is_baseline=True)}
    for name, p in preds_all.items():
        results[name] = _pack(p, is_baseline=False)

    return results, preds_all


def evaluate_distance_rings(
    y_true: np.ndarray,
    model_scores: np.ndarray,
    baseline_scores: np.ndarray,
    dist_km: np.ndarray,
    n_boot: int = 2000,
    seed: int = 42,
) -> dict:
    """Evalúa RF vs Catedral dentro de anillos concéntricos de distancia a la Catedral."""
    ring_idx = pd.cut(dist_km, bins=RING_BINS, labels=RING_LABELS, right=True, include_lowest=True)
    ring_rows = []
    weights = []
    aucs_m = []
    aucs_b = []

    valid_ring_masks = []
    for label in RING_LABELS:
        mask = np.asarray(ring_idx == label, dtype=bool)
        y_r = y_true[mask]
        n_cells = int(mask.sum())
        n_pos = int(y_r.sum())
        if n_pos >= 1 and n_pos < n_cells:
            auc_m = float(roc_auc_score(y_r, model_scores[mask]))
            auc_b = float(roc_auc_score(y_r, baseline_scores[mask]))
            cap20_m = capture_at_k(y_r, model_scores[mask], 0.20)
            cap20_b = capture_at_k(y_r, baseline_scores[mask], 0.20)
            weights.append(n_pos)
            aucs_m.append(auc_m)
            aucs_b.append(auc_b)
            valid_ring_masks.append((mask, n_pos))
        else:
            auc_m = auc_b = cap20_m = cap20_b = float("nan")
        ring_rows.append(
            {
                "ring": label,
                "n_cells": n_cells,
                "n_pos": n_pos,
                "auc_rf": auc_m,
                "auc_catedral": auc_b,
                "delta_auc": auc_m - auc_b if np.isfinite(auc_m) else float("nan"),
                "capture_top20_rf": cap20_m,
                "capture_top20_catedral": cap20_b,
            }
        )

    w = np.asarray(weights, dtype="float64")
    w_norm = w / w.sum()
    strat_auc_rf = float(np.sum(w_norm * np.asarray(aucs_m)))
    strat_auc_cat = float(np.sum(w_norm * np.asarray(aucs_b)))
    strat_delta = strat_auc_rf - strat_auc_cat

    # Bootstrap estratificado por anillo para IC 95% de ΔAUC intra-anillo
    rng = np.random.default_rng(seed)
    boot_deltas = np.empty(n_boot, dtype="float64")
    ring_splits = []
    for mask, n_pos in valid_ring_masks:
        y_r = y_true[mask]
        m_r = model_scores[mask]
        b_r = baseline_scores[mask]
        p_idx = np.where(y_r == 1)[0]
        n_idx = np.where(y_r == 0)[0]
        ring_splits.append((m_r, b_r, p_idx, n_idx, n_pos))

    for b in range(n_boot):
        d_acc = 0.0
        for (m_r, b_r, p_idx, n_idx, n_pos), wn in zip(ring_splits, w_norm):
            bp = rng.choice(p_idx, size=len(p_idx), replace=True)
            bn = rng.choice(n_idx, size=len(n_idx), replace=True)
            idx = np.concatenate([bp, bn])
            yb = np.concatenate([np.ones(len(bp), dtype=int), np.zeros(len(bn), dtype=int)])
            d_acc += wn * (roc_auc_score(yb, m_r[idx]) - roc_auc_score(yb, b_r[idx]))
        boot_deltas[b] = d_acc

    ci_lo, ci_hi = np.percentile(boot_deltas, [2.5, 97.5])
    return {
        "rings": ring_rows,
        "weighted_auc_rf": strat_auc_rf,
        "weighted_auc_catedral": strat_auc_cat,
        "weighted_delta_auc": strat_delta,
        "weighted_delta_ci95_low": float(ci_lo),
        "weighted_delta_ci95_high": float(ci_hi),
    }


def evaluate_rf_subset(
    df: pd.DataFrame,
    cols_all: list[str],
    cols_pre2026: list[str],
    baseline_scores: np.ndarray,
    n_repeats: int = 10,
) -> dict[str, float]:
    """Evalúa un RandomForest_Reg sobre un subconjunto de columnas en CV espacial (10 splits) y temporal 2026."""
    y_all = df["has_sinkhole"].to_numpy(dtype=int)
    groups = df["spatial_block_id"].to_numpy()
    X_all = df[cols_all].to_numpy(dtype="float32")

    sp_aucs = []
    for seed in range(n_repeats):
        cv = StratifiedGroupKFold(n_splits=5, shuffle=True, random_state=seed)
        pipe = build_rf_pipeline(random_state=42)
        oof = np.zeros(len(df), dtype="float64")
        for tr_idx, va_idx in cv.split(X_all, y_all, groups):
            pipe.fit(X_all[tr_idx], y_all[tr_idx])
            oof[va_idx] = pipe.predict_proba(X_all[va_idx])[:, 1]
        sp_aucs.append(float(roc_auc_score(y_all, oof)))

    X_pre = df[cols_pre2026].to_numpy(dtype="float32")
    y_tr = df["has_sinkhole_2020_2025"].to_numpy(dtype=int)
    y_26 = df["has_sinkhole_2026"].to_numpy(dtype=int)
    pipe_t = build_rf_pipeline(random_state=42)
    pipe_t.fit(X_pre, y_tr)
    p26 = pipe_t.predict_proba(X_pre)[:, 1]
    dl = delong_roc_test(y_26, p26, baseline_scores)

    return {
        "n_features_spatial": len(cols_all),
        "n_features_2026": len(cols_pre2026),
        "spatial_auc_mean": float(np.mean(sp_aucs)),
        "spatial_auc_std": float(np.std(sp_aucs, ddof=1)),
        "temporal_auc_2026": float(roc_auc_score(y_26, p26)),
        "temporal_top20_2026": capture_at_k(y_26, p26, 0.20),
        "delta_2026_vs_catedral": float(dl["delta_auc"]),
        "delta_2026_ci95_low": float(dl["ci95_low"]),
        "delta_2026_ci95_high": float(dl["ci95_high"]),
        "delong_p_2026_vs_catedral": float(dl["p_value"]),
        "_p26": p26,  # interno para pruebas entre grupos
    }


def evaluate_source_and_factor_ablations(
    df: pd.DataFrame,
    all_features: list[str],
    pre2026_features: list[str],
    baseline_scores: np.ndarray,
    rf_temporal_pred: np.ndarray,
    n_repeats: int = 10,
) -> tuple[dict[str, dict[str, float]], dict[str, dict[str, float]], dict[str, float], dict[str, float]]:
    """Ablación por fuente (Satélite / DEM / IMEPLAN / Combinado) y por grupo de factores asociados."""
    # 1) Por fuente de datos
    sources = ["Satélite (Sentinel-2)", "Relieve (Copernicus DEM)", "Planeación (IMEPLAN)"]
    source_results: dict[str, dict[str, float]] = {}
    for src in sources:
        c_all = [c for c in all_features if feature_source(c) == src]
        c_pre = [c for c in pre2026_features if feature_source(c) == src]
        res = evaluate_rf_subset(df, c_all, c_pre, baseline_scores, n_repeats=n_repeats)
        res.pop("_p26", None)
        source_results[src] = res
    res_full = evaluate_rf_subset(df, all_features, pre2026_features, baseline_scores, n_repeats=n_repeats)
    res_full.pop("_p26", None)
    source_results["Todas combinadas (Satélite + DEM + IMEPLAN)"] = res_full

    # 2) Por grupo de factores asociados (un RF por grupo)
    groups = ["Uso de suelo y densificación", "Inundaciones y topografía", "Presión sobre el drenaje"]
    factor_results: dict[str, dict[str, float]] = {}
    factor_p26: dict[str, np.ndarray] = {}
    for grp in groups:
        c_all = [c for c in all_features if feature_group(c) == grp]
        c_pre = [c for c in pre2026_features if feature_group(c) == grp]
        res = evaluate_rf_subset(df, c_all, c_pre, baseline_scores, n_repeats=n_repeats)
        factor_p26[grp] = res.pop("_p26")
        factor_results[grp] = res

    # Comparación directa DeLong en 2026: Inundaciones vs Drenaje
    y_26 = df["has_sinkhole_2026"].to_numpy(dtype=int)
    inund_vs_dren = delong_roc_test(y_26, factor_p26["Inundaciones y topografía"], factor_p26["Presión sobre el drenaje"])
    factor_results["Inundaciones y topografía"]["delta_2026_vs_drenaje"] = float(inund_vs_dren["delta_auc"])
    factor_results["Inundaciones y topografía"]["delta_2026_vs_drenaje_ci95_low"] = float(inund_vs_dren["ci95_low"])
    factor_results["Inundaciones y topografía"]["delta_2026_vs_drenaje_ci95_high"] = float(inund_vs_dren["ci95_high"])
    factor_results["Inundaciones y topografía"]["delong_p_vs_drenaje"] = float(inund_vs_dren["p_value"])

    # 3) Control de empate por tamaño de grupo: exactamente 3 variables por grupo (mediana sobre 25 combinaciones)
    rng = np.random.default_rng(42)
    y_all = df["has_sinkhole"].to_numpy(dtype=int)
    blk = df["spatial_block_id"].to_numpy()
    cv_eq = list(StratifiedGroupKFold(n_splits=5, shuffle=True, random_state=42).split(df, y_all, blk))
    equal3_medians: dict[str, float] = {}
    for grp in groups:
        c_all = [c for c in all_features if feature_group(c) == grp]
        if len(c_all) <= 3:
            combos = [tuple(c_all)]
        else:
            all_c = list(itertools.combinations(c_all, 3))
            pick = rng.choice(len(all_c), size=min(25, len(all_c)), replace=False)
            combos = [all_c[i] for i in pick]
        aucs_c = []
        for cols3 in combos:
            Xc = df[list(cols3)].to_numpy(dtype="float32")
            pipe = build_rf_pipeline(random_state=42)
            oof = np.zeros(len(df), dtype="float64")
            for tr_idx, va_idx in cv_eq:
                pipe.fit(Xc[tr_idx], y_all[tr_idx])
                oof[va_idx] = pipe.predict_proba(Xc[va_idx])[:, 1]
            aucs_c.append(float(roc_auc_score(y_all, oof)))
        equal3_medians[grp] = float(np.median(aucs_c))

    # 4) Importancia por permutación de grupo completo sobre validación temporal 2026 (RF pre-2026)
    X_pre = df[pre2026_features].to_numpy(dtype="float32")
    y_tr = df["has_sinkhole_2020_2025"].to_numpy(dtype=int)
    rf_pre = build_rf_pipeline(random_state=42)
    rf_pre.fit(X_pre, y_tr)
    base_auc_26 = float(roc_auc_score(y_26, rf_temporal_pred))
    perm_drops: dict[str, float] = {}
    for grp in groups:
        idx_cols = [i for i, c in enumerate(pre2026_features) if feature_group(c) == grp]
        drops = []
        for _ in range(25):
            Xp = X_pre.copy()
            perm = rng.permutation(len(Xp))
            Xp[:, idx_cols] = Xp[perm][:, idx_cols]
            auc_p = float(roc_auc_score(y_26, rf_pre.predict_proba(Xp)[:, 1]))
            drops.append(max(0.0, base_auc_26 - auc_p))
        perm_drops[grp] = float(np.mean(drops))
    tot_drop = sum(perm_drops.values())
    perm_shares = {g: (100.0 * v / tot_drop if tot_drop > 0 else 0.0) for g, v in perm_drops.items()}

    return source_results, factor_results, equal3_medians, perm_shares


def _shapley_weights(k: int) -> np.ndarray:
    """Pesos exactos de Shapley w[s] = s!(k - s - 1)! / k! para s = 0..k-1."""
    fact_k = math.factorial(k)
    return np.array([math.factorial(s) * math.factorial(k - s - 1) / fact_k for s in range(k)], dtype="float64")


def exact_treeshap_sklearn_tree(tree_, X: np.ndarray) -> tuple[float, np.ndarray]:
    """TreeSHAP exacto (path-dependent, Lundberg et al. 2020) vectorizado sobre un árbol sklearn."""
    children_left = tree_.children_left
    children_right = tree_.children_right
    feature = tree_.feature
    threshold = tree_.threshold
    cover = tree_.weighted_n_node_samples
    value = tree_.value

    n_samples, n_features = X.shape
    phi = np.zeros((n_samples, n_features), dtype="float64")
    base_val = 0.0
    root_cover = float(cover[0])
    w_cache = {k: _shapley_weights(k) for k in range(1, 13)}

    def dfs(node: int, path: list[tuple[int, float, bool, float]]) -> None:
        nonlocal base_val
        lch = int(children_left[node])
        if lch == -1:
            v = value[node, 0]
            leaf_val = float(v[1] / v.sum()) if v.sum() > 0 else 0.0
            base_val += leaf_val * (float(cover[node]) / root_cover)
            if not path:
                return

            feat_order: list[int] = []
            feat_pz: dict[int, float] = {}
            feat_conds: dict[int, list[tuple[float, bool]]] = {}
            for f, th, is_l, r in path:
                if f not in feat_pz:
                    feat_order.append(f)
                    feat_pz[f] = r
                    feat_conds[f] = [(th, is_l)]
                else:
                    feat_pz[f] *= r
                    feat_conds[f].append((th, is_l))

            k = len(feat_order)
            pz = np.array([feat_pz[f] for f in feat_order], dtype="float64")
            w_s = w_cache[k]

            n_pat = 1 << k
            table = np.zeros((n_pat, k), dtype="float64")
            for pat in range(n_pat):
                o = np.array([(pat >> b) & 1 for b in range(k)], dtype="float64")
                for i in range(k):
                    poly = np.array([1.0], dtype="float64")
                    for j in range(k):
                        if j == i:
                            continue
                        nxt = np.zeros(len(poly) + 1, dtype="float64")
                        nxt[:-1] += poly * pz[j]
                        if o[j] != 0.0:
                            nxt[1:] += poly * o[j]
                        poly = nxt
                    table[pat, i] = leaf_val * (o[i] - pz[i]) * float(np.dot(poly, w_s))

            pat_idx = np.zeros(n_samples, dtype="int32")
            for b, f in enumerate(feat_order):
                cond_ok = np.ones(n_samples, dtype=bool)
                xf = X[:, f]
                for th, is_l in feat_conds[f]:
                    cond_ok &= (xf <= th) if is_l else (xf > th)
                pat_idx |= cond_ok.astype("int32") << b

            contrib = table[pat_idx]
            for b, f in enumerate(feat_order):
                phi[:, f] += contrib[:, b]
            return

        rch = int(children_right[node])
        f = int(feature[node])
        th = float(threshold[node])
        c_node = float(cover[node])
        dfs(lch, path + [(f, th, True, float(cover[lch]) / c_node)])
        dfs(rch, path + [(f, th, False, float(cover[rch]) / c_node)])

    dfs(0, [])
    return base_val, phi


def exact_treeshap_rf(rf_clf: RandomForestClassifier, X: np.ndarray) -> tuple[float, np.ndarray]:
    """TreeSHAP exacto promediado sobre todos los árboles del RandomForestClassifier."""
    n_trees = len(rf_clf.estimators_)
    base_sum = 0.0
    phi_sum = np.zeros(X.shape, dtype="float64")
    for est in rf_clf.estimators_:
        b, p = exact_treeshap_sklearn_tree(est.tree_, X)
        base_sum += b
        phi_sum += p
    return base_sum / n_trees, phi_sum / n_trees


def compute_exact_shap(
    df: pd.DataFrame,
    feature_cols: list[str],
    pre2026_cols: list[str],
    target_col: str,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray | None, np.ndarray]:
    """Calcula TreeSHAP exacto sobre RandomForest_Reg (modelo principal), RF pre-2026 y comparativa LightGBM."""
    X = df[feature_cols].to_numpy(dtype="float32")
    y = df[target_col].to_numpy(dtype=int)

    models = build_models(random_state=42)
    fitted = {}
    probs = {}
    for name, pipe in models.items():
        pipe.fit(X, y)
        fitted[name] = pipe
        probs[name] = pipe.predict_proba(X)[:, 1]

    ens_prob = np.vstack([probs[k] for k in probs]).mean(axis=0)
    ens_rank_pct = np.vstack([pd.Series(probs[k]).rank(pct=True).to_numpy() for k in probs]).mean(axis=0)

    # 1) TreeSHAP exacto sobre RandomForest_Reg (modelo ganador en validación)
    rf_pipe = fitted["RandomForest_Reg"]
    X_rf_imp = rf_pipe.named_steps["imp"].transform(X).astype("float64")
    rf_base, rf_shap = exact_treeshap_rf(rf_pipe.named_steps["clf"], X_rf_imp)
    eff_err = float(np.max(np.abs((rf_base + rf_shap.sum(axis=1)) - probs["RandomForest_Reg"])))
    if eff_err > 1e-9:
        raise RuntimeError(f"Error de eficiencia TreeSHAP RF inesperado: {eff_err:.2e}")
    print(f"    TreeSHAP exacto RandomForest_Reg (300 árboles) verificado | error eficiencia = {eff_err:.2e}")

    # 2) Comparativa: TreeSHAP de LightGBM_Reg (para documentar sensibilidad entre modelos)
    lgb_shap: np.ndarray | None = None
    if HAS_LGBM and "LightGBM_Reg" in fitted:
        pipe_l = fitted["LightGBM_Reg"]
        X_imp_l = pipe_l.named_steps["imp"].transform(X)
        contrib = pipe_l.named_steps["clf"].predict(X_imp_l, pred_contrib=True)
        lgb_shap = np.asarray(contrib)[:, :-1]

    # 3) TreeSHAP exacto del RF temporal pre-2026 (24 vars, entrenado 2020-2025)
    X_pre = df[pre2026_cols].to_numpy(dtype="float32")
    y_pre = df["has_sinkhole_2020_2025"].to_numpy(dtype=int)
    rf_pre_pipe = build_rf_pipeline(random_state=42).fit(X_pre, y_pre)
    X_pre_imp = rf_pre_pipe.named_steps["imp"].transform(X_pre).astype("float64")
    _, rf_pre_shap = exact_treeshap_rf(rf_pre_pipe.named_steps["clf"], X_pre_imp)

    return ens_prob, ens_rank_pct, rf_shap, lgb_shap, rf_pre_shap


def write_geotiff_epsg32613(
    arr: np.ndarray,
    out_path: Path,
    xmin: float,
    ymax: float,
    cell_size: float,
) -> None:
    """Escribe un GeoTIFF georreferenciado estándar EPSG:32613 en Python puro (compatible QGIS)."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    extratags = [
        (33550, "d", 3, (float(cell_size), float(cell_size), 0.0), False),
        (33922, "d", 6, (0.0, 0.0, 0.0, float(xmin), float(ymax), 0.0), False),
        (
            34735,
            "H",
            16,
            (
                1, 1, 0, 3,
                1024, 0, 1, 1,
                1025, 0, 1, 1,
                3072, 0, 1, 32613,
            ),
            False,
        ),
    ]
    tifffile.imwrite(
        str(out_path),
        arr.astype("float32"),
        compression="zlib",
        extratags=extratags,
    )


def save_plots(
    urban_df: pd.DataFrame,
    feature_cols: list[str],
    rf_shap_vals: np.ndarray,
    lgb_shap_vals: np.ndarray | None,
    risk_raster: np.ndarray,
    rings_2026: dict,
    out_model_dir: Path,
) -> tuple[pd.Series, pd.Series, pd.Series | None, pd.Series | None]:
    out_model_dir.mkdir(parents=True, exist_ok=True)

    # 1) Importancia global TreeSHAP exacto de RandomForest_Reg + comparativa por grupo vs LightGBM_Reg
    rf_mean_abs = pd.Series(np.abs(rf_shap_vals).mean(axis=0), index=feature_cols).sort_values(ascending=False)
    rf_share_pct = 100.0 * rf_mean_abs / rf_mean_abs.sum()
    rf_grp_imp = rf_mean_abs.groupby(feature_group).sum()
    rf_grp_pct = 100.0 * rf_grp_imp / rf_grp_imp.sum()
    grp_counts = pd.Series(feature_cols).map(feature_group).value_counts().to_dict()

    lgb_mean_abs = None
    lgb_grp_pct = None
    if lgb_shap_vals is not None:
        lgb_mean_abs = pd.Series(np.abs(lgb_shap_vals).mean(axis=0), index=feature_cols).sort_values(ascending=False)
        lgb_grp_imp = lgb_mean_abs.groupby(feature_group).sum()
        lgb_grp_pct = 100.0 * lgb_grp_imp / lgb_grp_imp.sum()

    fig, axes = plt.subplots(1, 2, figsize=(16.0, 6.6), dpi=160, gridspec_kw={"width_ratios": [1.75, 1.15]})

    top15 = rf_share_pct.head(15).sort_values()
    labels = [LABELS_ES.get(c, c) for c in top15.index]
    p_colors = {
        "Uso de suelo y densificación": "#e76f51",
        "Inundaciones y topografía": "#1d70b8",
        "Presión sobre el drenaje": "#2a9d8f",
    }
    bar_cols = [p_colors[feature_group(c)] for c in top15.index]
    bars_l = axes[0].barh(labels, top15.values, color=bar_cols, edgecolor="#333", lw=0.5)
    for b, v in zip(bars_l, top15.values):
        axes[0].text(v + 0.18, b.get_y() + b.get_height() / 2, f"{v:.1f}%", va="center", fontsize=8.5, fontweight="bold")
    axes[0].set_title("Top 15 variables — TreeSHAP exacto en RandomForest_Reg (modelo principal)", fontweight="bold", fontsize=10.5)
    axes[0].set_xlabel("% del impacto medio absoluto total (|SHAP|)")
    axes[0].set_xlim(0, max(top15.values) * 1.18)
    axes[0].grid(axis="x", linestyle="--", alpha=0.5)

    grp_order = ["Presión sobre el drenaje", "Inundaciones y topografía", "Uso de suelo y densificación"]
    y_pos = np.arange(len(grp_order))
    p_labels = [f"{k}\n({grp_counts.get(k, 0)} vars)" for k in grp_order]

    if lgb_grp_pct is not None:
        h = 0.34
        rf_vals = [float(rf_grp_pct[k]) for k in grp_order]
        lgb_vals = [float(lgb_grp_pct[k]) for k in grp_order]
        b_rf = axes[1].barh(y_pos + h / 2, rf_vals, h, label="RandomForest_Reg (principal, AUC 2026 = 0.856)", color=[p_colors[k] for k in grp_order], edgecolor="#222", lw=0.7)
        b_lgb = axes[1].barh(y_pos - h / 2, lgb_vals, h, label="LightGBM_Reg (comparativa, AUC 2026 = 0.795)", color="#cbd5e1", edgecolor="#475569", lw=0.7, hatch="//")
        for b, v in zip(b_rf, rf_vals):
            axes[1].text(v + 1.0, b.get_y() + b.get_height() / 2, f"{v:.1f}%", va="center", fontsize=9, fontweight="bold", color="#111827")
        for b, v in zip(b_lgb, lgb_vals):
            axes[1].text(v + 1.0, b.get_y() + b.get_height() / 2, f"{v:.1f}%", va="center", fontsize=8.5, color="#475569")
        axes[1].legend(loc="lower right", fontsize=8, frameon=True, facecolor="white")
        axes[1].set_title("Suma |SHAP| por grupo: RandomForest vs. LightGBM\n(RF reparte crédito entre variables correlacionadas)", fontweight="bold", fontsize=10)
        max_x = max(max(rf_vals), max(lgb_vals))
    else:
        rf_vals = [float(rf_grp_pct[k]) for k in grp_order]
        b_rf = axes[1].barh(y_pos, rf_vals, color=[p_colors[k] for k in grp_order], edgecolor="#222", lw=0.7)
        for b, v in zip(b_rf, rf_vals):
            axes[1].text(v + 1.0, b.get_y() + b.get_height() / 2, f"{v:.1f}%", va="center", fontweight="bold")
        axes[1].set_title("Suma |SHAP| por grupo de factores (RandomForest_Reg)", fontweight="bold", fontsize=10)
        max_x = max(rf_vals)

    axes[1].set_yticks(y_pos)
    axes[1].set_yticklabels(p_labels)
    axes[1].set_xlabel("% de la suma total de |SHAP|")
    axes[1].set_xlim(0, max_x * 1.25)
    axes[1].grid(axis="x", linestyle="--", alpha=0.5)

    plt.tight_layout()
    fig.savefig(out_model_dir / "shap_summary.png", bbox_inches="tight")
    plt.close(fig)

    # 2) Evaluación por anillos de distancia a la Catedral (2026 temporal)
    rings = rings_2026["rings"]
    x = np.arange(len(rings))
    width = 0.36
    x_labels = [f"{r['ring']}\n(n={r['n_pos']})" for r in rings]
    aucs_rf = [r["auc_rf"] for r in rings]
    aucs_cat = [r["auc_catedral"] for r in rings]
    cap_rf = [100.0 * r["capture_top20_rf"] for r in rings]
    cap_cat = [100.0 * r["capture_top20_catedral"] for r in rings]

    fig, axes = plt.subplots(1, 2, figsize=(14, 5.4), dpi=160)

    b1 = axes[0].bar(x - width / 2, aucs_rf, width, label="RandomForest (3 fuentes)", color="#dc2626", edgecolor="#333", lw=0.6)
    b2 = axes[0].bar(x + width / 2, aucs_cat, width, label="Baseline: Cercanía a Catedral", color="#64748b", edgecolor="#333", lw=0.6)
    for bars_g in (b1, b2):
        for bar in bars_g:
            h = bar.get_height()
            if np.isfinite(h):
                axes[0].text(bar.get_x() + bar.get_width() / 2, h + 0.015, f"{h:.2f}", ha="center", va="bottom", fontsize=9, fontweight="bold")
    axes[0].axhline(0.5, color="#94a3b8", linestyle=":", lw=1.0, label="Azar (0.50)")
    axes[0].set_xticks(x)
    axes[0].set_xticklabels(x_labels)
    axes[0].set_ylim(0.35, 1.05)
    axes[0].set_ylabel("ROC-AUC dentro del anillo (2026)")
    axes[0].set_title(
        f"Discriminación intra-anillo (2026)\n"
        f"Media ponderada: RF {rings_2026['weighted_auc_rf']:.3f} vs Catedral {rings_2026['weighted_auc_catedral']:.3f} "
        f"(Δ={rings_2026['weighted_delta_auc']:+.3f}, IC 95%: {rings_2026['weighted_delta_ci95_low']:+.3f} a {rings_2026['weighted_delta_ci95_high']:+.3f})",
        fontweight="bold",
        fontsize=10,
    )
    axes[0].legend(loc="upper left", fontsize=8.5, frameon=True, facecolor="white")
    axes[0].grid(axis="y", linestyle="--", alpha=0.45)

    c1 = axes[1].bar(x - width / 2, cap_rf, width, label="RandomForest (Top-20% del anillo)", color="#ea580c", edgecolor="#333", lw=0.6)
    c2 = axes[1].bar(x + width / 2, cap_cat, width, label="Baseline Catedral (Top-20% del anillo)", color="#64748b", edgecolor="#333", lw=0.6)
    for bars_g in (c1, c2):
        for bar in bars_g:
            h = bar.get_height()
            if np.isfinite(h):
                axes[1].text(bar.get_x() + bar.get_width() / 2, h + 1.2, f"{h:.0f}%", ha="center", va="bottom", fontsize=9, fontweight="bold")
    axes[1].axhline(20.0, color="#94a3b8", linestyle=":", lw=1.0, label="Azar (20%)")
    axes[1].set_xticks(x)
    axes[1].set_xticklabels(x_labels)
    axes[1].set_ylim(0, 82)
    axes[1].set_ylabel("% de socavones 2026 en el Top-20% del anillo")
    axes[1].set_title("Captura en el 20% más riesgoso dentro de cada anillo (2026)", fontweight="bold", fontsize=10)
    axes[1].legend(loc="upper left", fontsize=8.5, frameon=True, facecolor="white")
    axes[1].grid(axis="y", linestyle="--", alpha=0.45)

    fig.suptitle("Evaluación por anillos de distancia a la Catedral (controlando centralidad)", fontsize=12.5, fontweight="bold", y=1.02)
    plt.tight_layout()
    fig.savefig(out_model_dir / "rings_validation.png", bbox_inches="tight")
    plt.close(fig)

    # 3) Mapa descriptivo de riesgo relativo con socavones reales encima
    fig, ax = plt.subplots(figsize=(10, 10), dpi=160)
    im = ax.imshow(risk_raster, cmap="YlOrRd", vmin=0, vmax=100)
    pos = urban_df[urban_df["has_sinkhole"] > 0]
    ax.scatter(
        pos["grid_col"],
        pos["grid_row"],
        s=18,
        facecolors="none",
        edgecolors="#0b3954",
        linewidths=1.1,
        label=f"Socavones reales 2020–2026 ({len(pos)} celdas)",
    )
    cbar = fig.colorbar(im, ax=ax, fraction=0.042, pad=0.03)
    cbar.set_label("Índice de riesgo relativo (percentil 0–100)")
    ax.set_title(
        "Mapa Descriptivo de Riesgo Relativo — AMG (250 m)\n"
        "(Ensamble ajustado con todos los eventos 2020–2026; ver validación fuera de muestra en reporte)",
        fontsize=11.5,
        fontweight="bold",
    )
    ax.legend(loc="lower left", frameon=True, facecolor="white")
    ax.axis("off")
    plt.tight_layout()
    fig.savefig(out_model_dir / "risk_map_preview.png", bbox_inches="tight")
    plt.close(fig)

    return rf_mean_abs, rf_grp_pct, lgb_mean_abs, lgb_grp_pct


def main() -> None:
    parser = argparse.ArgumentParser(description="Fase 4: Modelo predictivo, validación espacial/temporal, anillos y ablaciones.")
    parser.add_argument("--dataset", type=Path, default=Path("data/processed/grid_250m_features.parquet"))
    parser.add_argument("--rasters-meta", type=Path, default=Path("data/processed/rasters/rasters_metadata.json"))
    parser.add_argument("--out-dir", type=Path, default=Path("outputs"))
    parser.add_argument("--spatial-repeats", type=int, default=10)
    parser.add_argument(
        "--refresh-shap-only",
        action="store_true",
        help="Reutiliza métricas CV/temporal/anillos/ablaciones previas de model_metrics.json y solo recalcula TreeSHAP y salidas.",
    )
    args = parser.parse_args()

    full = gpd.read_parquet(args.dataset)
    meta = json.loads(args.rasters_meta.read_text(encoding="utf-8"))
    urban = full[full["is_urban_domain"] == 1].copy().reset_index(drop=True)

    all_features = [c for c in full.columns if c not in NON_FEATURE_COLS and c not in EXCLUDED_BIASED_COLS]
    pre2026_features = [c for c in all_features if "2026" not in c]

    dist_cat_km = compute_dist_catedral_km(urban)
    baseline_catedral = -dist_cat_km  # más cerca de la Catedral = mayor score de riesgo

    print(f"Dominio urbano oficial IMEPLAN: {len(urban):,} celdas | Positivas: {int(urban['has_sinkhole'].sum())} (2026: {int(urban['has_sinkhole_2026'].sum())})")
    print(f"Features totales (sin sesgo SIAPA): {len(all_features)} | Pre-2026 (test temporal): {len(pre2026_features)}")

    metrics_path = args.out_dir / "model_metrics.json"
    if args.refresh_shap_only and metrics_path.exists():
        print("\n[--refresh-shap-only] Reutilizando pasos 1–4 desde outputs/model_metrics.json...")
        prev = json.loads(metrics_path.read_text(encoding="utf-8"))
        spatial_metrics = prev["spatial_cv"]
        temporal_metrics = prev["temporal_2026"]
        rings_2026 = prev["rings_2026"]
        rings_spatial = prev["rings_spatial"]
        source_ablation = prev["source_ablation"]
        factor_ablation = prev["factor_ablation"]
        equal3_medians = prev["equal_3var_medians"]
        perm_shares = prev["permutation_group_shares_2026"]
    else:
        print(f"\n1/6 Ejecutando Spatial Block CV ({args.spatial_repeats} particiones × 5 folds, bloques 4 km)...")
        spatial_metrics, spatial_oofs = evaluate_spatial_cv_repeated(
            urban, all_features, "has_sinkhole", baseline_catedral, n_splits=5, n_repeats=args.spatial_repeats
        )
        for name, m in spatial_metrics.items():
            print(
                f"  {name:<18s} | ROC-AUC={m['roc_auc']:.3f} ± {m['roc_auc_std']:.3f} "
                f"[{m['roc_auc_min']:.3f}–{m['roc_auc_max']:.3f}] | PR-AUC={m['pr_auc']:.4f} | "
                f"Top10%={100*m['capture_top10']:.1f}% | Top20%={100*m['capture_top20']:.1f}% | "
                f"p_DeLong_med={m['delong_p_median']:.3f}"
            )

        print("\n2/6 Ejecutando Validación Temporal estricta (2020–2025 → 2026, solo variables pre-2026)...")
        temporal_metrics, temporal_preds = evaluate_temporal_holdout(urban, pre2026_features, baseline_catedral)
        for name, m in temporal_metrics.items():
            print(
                f"  {name:<18s} | AUC 2026={m['roc_auc_2026']:.3f} (ΔCat={m['delta_auc_vs_catedral']:+.3f}, p={m['delong_p_vs_catedral']:.4f}) | "
                f"Top10%={100*m['capture_top10_2026']:.1f}% | Top20%={100*m['capture_top20_2026']:.1f}% "
                f"[{100*m['capture_top20_ci95_low']:.0f}–{100*m['capture_top20_ci95_high']:.0f}%] | "
                f"Nuevas Top20%={100*m['capture_top20_2026_new_cells']:.1f}%"
            )

        print("\n3/6 Evaluando por anillos concéntricos de distancia a la Catedral...")
        y_26 = urban["has_sinkhole_2026"].to_numpy(dtype=int)
        y_all = urban["has_sinkhole"].to_numpy(dtype=int)
        rings_2026 = evaluate_distance_rings(y_26, temporal_preds["RandomForest_Reg"], baseline_catedral, dist_cat_km)
        rf_spatial_oof_mean = np.mean(spatial_oofs["RandomForest_Reg"], axis=0)
        rings_spatial = evaluate_distance_rings(y_all, rf_spatial_oof_mean, baseline_catedral, dist_cat_km)
        print(
            f"  Anillos 2026 (ponderado): RF={rings_2026['weighted_auc_rf']:.3f} vs Catedral={rings_2026['weighted_auc_catedral']:.3f} "
            f"| Δ={rings_2026['weighted_delta_auc']:+.3f} (IC 95%: {rings_2026['weighted_delta_ci95_low']:+.3f} a {rings_2026['weighted_delta_ci95_high']:+.3f})"
        )
        for r in rings_2026["rings"]:
            print(
                f"    {r['ring']:<8s} (n={r['n_pos']:2d}/{r['n_cells']:4d}): "
                f"RF={r['auc_rf']:.3f} vs Cat={r['auc_catedral']:.3f} | Top20% RF={100*r['capture_top20_rf']:.1f}%"
            )

        print("\n4/6 Ejecutando ablación por fuente de datos y por grupo de factores asociados...")
        source_ablation, factor_ablation, equal3_medians, perm_shares = evaluate_source_and_factor_ablations(
            urban, all_features, pre2026_features, baseline_catedral, temporal_preds["RandomForest_Reg"], n_repeats=args.spatial_repeats
        )
        print("  [Por fuente de datos]")
        for src, m in source_ablation.items():
            print(
                f"    {src:<44s} | Esp={m['spatial_auc_mean']:.3f} | 2026={m['temporal_auc_2026']:.3f} "
                f"(ΔCat={m['delta_2026_vs_catedral']:+.3f}, p={m['delong_p_2026_vs_catedral']:.4f})"
            )
        print("  [Por grupo de factores asociados (un RF por grupo)]")
        for grp, m in factor_ablation.items():
            print(
                f"    {grp:<30s} ({m['n_features_spatial']:2d} vars) | Esp={m['spatial_auc_mean']:.3f} | "
                f"2026={m['temporal_auc_2026']:.3f} | 3-vars med={equal3_medians[grp]:.3f} | Perm2026={perm_shares[grp]:.1f}%"
            )

    print("\n5/6 Entrenando ensamble final y calculando TreeSHAP exacto (RandomForest_Reg + comparativa LightGBM)...")
    ens_prob, ens_rank, rf_shap_vals, lgb_shap_vals, rf_pre_shap_vals = compute_exact_shap(
        urban, all_features, pre2026_features, "has_sinkhole"
    )
    urban["risk_score"] = np.round(100.0 * ens_rank, 1)
    urban["risk_prob_raw"] = np.round(ens_prob, 4)
    urban["dist_catedral_km"] = np.round(dist_cat_km, 2)

    def assign_tier(score: float) -> str:
        if score >= 95.0:
            return "Muy Alto"
        if score >= 85.0:
            return "Alto"
        if score >= 60.0:
            return "Medio"
        return "Bajo"

    urban["risk_tier"] = [assign_tier(s) for s in urban["risk_score"]]

    # Top-3 factores positivos por celda según TreeSHAP exacto de RandomForest_Reg
    top_drivers = []
    for i in range(len(urban)):
        row_shap = rf_shap_vals[i]
        top_idx = np.argsort(row_shap)[::-1][:3]
        drivers = [LABELS_ES.get(all_features[j], all_features[j]) for j in top_idx if row_shap[j] > 0]
        top_drivers.append(" | ".join(drivers))
    urban["top_drivers"] = top_drivers

    _, _, x0, _, _, y0 = meta["transform"]
    n_rows = int(full["grid_row"].max()) + 1
    n_cols = int(full["grid_col"].max()) + 1
    risk_raster = np.full((n_rows, n_cols), np.nan, dtype="float32")
    risk_raster[urban["grid_row"].to_numpy(), urban["grid_col"].to_numpy()] = urban["risk_score"].to_numpy(dtype="float32")

    args.out_dir.mkdir(parents=True, exist_ok=True)
    tif_path = args.out_dir / "risk_map_zmg_250m.tif"
    write_geotiff_epsg32613(risk_raster, tif_path, xmin=x0, ymax=y0, cell_size=250.0)

    high_risk = urban[urban["risk_tier"].isin(["Muy Alto", "Alto"])][
        [
            "cell_id",
            "risk_score",
            "risk_tier",
            "top_drivers",
            "sinkhole_count",
            "presion_drenaje_max",
            "riesgo_inundacion_max",
            "cus_intensidad_max",
            "ndvi_2026_mean",
            "delta_ndbi_2020_2026_mean",
            "geometry",
        ]
    ].copy()
    geojson_path = write_geojson(high_risk, args.out_dir / "risk_cells_zmg.geojson")
    urban.to_parquet(args.out_dir / "risk_predictions_250m.parquet", index=False)

    print("\n6/6 Generando gráficas (TreeSHAP RF vs LGBM, anillos, mapa) y reporte...")
    rf_mean_abs, rf_grp_pct, lgb_mean_abs, lgb_grp_pct = save_plots(
        urban, all_features, rf_shap_vals, lgb_shap_vals, risk_raster, rings_2026, args.out_dir / "model"
    )
    rf_share_pct = 100.0 * rf_mean_abs / rf_mean_abs.sum()
    lgb_share_pct = (100.0 * lgb_mean_abs / lgb_mean_abs.sum()) if lgb_mean_abs is not None else None
    lgb_ranks = {c: i + 1 for i, c in enumerate(lgb_mean_abs.index)} if lgb_mean_abs is not None else {}

    rf_pre_abs = pd.Series(np.abs(rf_pre_shap_vals).mean(axis=0), index=pre2026_features).sort_values(ascending=False)
    rf_pre_share_pct = 100.0 * rf_pre_abs / rf_pre_abs.sum()
    rf_pre_grp_imp = rf_pre_abs.groupby(feature_group).sum()
    rf_pre_grp_pct = 100.0 * rf_pre_grp_imp / rf_pre_grp_imp.sum()

    # Guardar métricas estructuradas JSON para web y paper
    metrics_payload = {
        "domain_cells": int(len(urban)),
        "positive_cells_total": int(urban["has_sinkhole"].sum()),
        "positive_cells_2020_2025": int(urban["has_sinkhole_2020_2025"].sum()),
        "positive_cells_2026": int(urban["has_sinkhole_2026"].sum()),
        "n_features_total": len(all_features),
        "n_features_pre2026": len(pre2026_features),
        "spatial_repeats": args.spatial_repeats,
        "spatial_cv": spatial_metrics,
        "temporal_2026": temporal_metrics,
        "rings_2026": rings_2026,
        "rings_spatial": rings_spatial,
        "source_ablation": source_ablation,
        "factor_ablation": factor_ablation,
        "equal_3var_medians": equal3_medians,
        "permutation_group_shares_2026": perm_shares,
        "shap_model": "RandomForest_Reg",
        "shap_group_pct": {k: round(float(v), 2) for k, v in rf_grp_pct.items()},
        "shap_top15": [
            {
                "rank_rf": i + 1,
                "rank_lgbm": lgb_ranks.get(col),
                "feature": col,
                "label": LABELS_ES.get(col, col),
                "group": feature_group(col),
                "mean_abs_shap": round(float(val), 5),
                "share_pct_rf": round(float(rf_share_pct[col]), 2),
                "share_pct_lgbm": round(float(lgb_share_pct[col]), 2) if lgb_share_pct is not None else None,
            }
            for i, (col, val) in enumerate(rf_mean_abs.head(15).items())
        ],
        "shap_rf_pre2026_group_pct": {k: round(float(v), 2) for k, v in rf_pre_grp_pct.items()},
        "shap_rf_pre2026_top10": [
            {
                "rank": i + 1,
                "feature": col,
                "label": LABELS_ES.get(col, col),
                "group": feature_group(col),
                "mean_abs_shap": round(float(val), 5),
                "share_pct": round(float(rf_pre_share_pct[col]), 2),
            }
            for i, (col, val) in enumerate(rf_pre_abs.head(10).items())
        ],
        "shap_lgbm_comparison": (
            {
                "model": "LightGBM_Reg",
                "group_pct": {k: round(float(v), 2) for k, v in lgb_grp_pct.items()},
                "top15": [
                    {
                        "rank": i + 1,
                        "feature": col,
                        "label": LABELS_ES.get(col, col),
                        "group": feature_group(col),
                        "mean_abs_shap": round(float(val), 4),
                        "share_pct": round(float(lgb_share_pct[col]), 2),
                    }
                    for i, (col, val) in enumerate(lgb_mean_abs.head(15).items())
                ],
            }
            if lgb_mean_abs is not None and lgb_grp_pct is not None and lgb_share_pct is not None
            else None
        ),
    }
    metrics_path.write_text(json.dumps(metrics_payload, indent=2, ensure_ascii=False), encoding="utf-8")

    # Reporte Markdown completo
    report_lines = [
        "# Reporte del Modelo Predictivo — SocavonesGDL (Versión Calibrada IGARSS)",
        "",
        f"- **Dominio urbano oficial (solo capas IMEPLAN, 100% pre-2026):** `{len(urban):,}` celdas de 250 m × 250 m (`{int(urban['has_sinkhole'].sum())}` celdas con socavones reales 2020–2026; `{int(urban['has_sinkhole_2026'].sum())}` en 2026)",
        f"- **Variables usadas (sin sesgo SIAPA periférico):** `{len(all_features)}` (y `{len(pre2026_features)}` estrictamente pre-2026 en validación temporal)",
        f"- **Calibración satelital:** `scale = 0.0001`, `offset = 0.0` uniforme en todas las bandas + deduplicación por `(tile, fecha)`",
        f"- **Línea base exigente:** Cercanía al centro (Catedral de Guadalajara, `{CATEDRAL_LAT:.5f}, {CATEDRAL_LON:.5f}`)",
        "- **Explicabilidad principal:** TreeSHAP exacto sobre **`RandomForest_Reg`** (modelo ganador en validación), con comparativa explícita frente a `LightGBM_Reg` y `RF pre-2026`.",
        "",
        f"## 1. Validación Espacial ({args.spatial_repeats} particiones × 5-Fold Spatial Block CV, bloques de 4 km)",
        "",
        "| Modelo | ROC-AUC (media ± DE) | Rango | PR-AUC | Top-10% | Top-20% | DeLong p med. vs Catedral |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for name, m in spatial_metrics.items():
        p_txt = "—" if name == "Baseline_Catedral" else f"{m['delong_p_median']:.3f}"
        rng_txt = "—" if name == "Baseline_Catedral" else f"{m['roc_auc_min']:.3f}–{m['roc_auc_max']:.3f}"
        report_lines.append(
            f"| `{name}` | **{m['roc_auc']:.3f}** ± {m['roc_auc_std']:.3f} | {rng_txt} | {m['pr_auc']:.4f} | "
            f"{100*m['capture_top10']:.1f}% | {100*m['capture_top20']:.1f}% | {p_txt} |"
        )

    report_lines += [
        "",
        "## 2. Validación Temporal Estricta (Entrenamiento 2020–2025 → Predicción 2026, solo variables pre-2026)",
        "",
        "| Modelo | ROC-AUC 2026 | ΔAUC vs Catedral (IC 95%) | DeLong p | Top-10% | Top-20% (IC 95%) | Nuevas Top-20% |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for name, m in temporal_metrics.items():
        if name == "Baseline_Catedral":
            d_txt, p_txt = "—", "—"
        else:
            d_txt = f"{m['delta_auc_vs_catedral']:+.3f} ({m['delta_auc_ci95_low']:+.3f} a {m['delta_auc_ci95_high']:+.3f})"
            p_txt = f"{m['delong_p_vs_catedral']:.4f}"
        report_lines.append(
            f"| `{name}` | **{m['roc_auc_2026']:.3f}** | {d_txt} | {p_txt} | "
            f"{100*m['capture_top10_2026']:.1f}% | {100*m['capture_top20_2026']:.1f}% "
            f"({100*m['capture_top20_ci95_low']:.0f}–{100*m['capture_top20_ci95_high']:.0f}%) | "
            f"{100*m['capture_top20_2026_new_cells']:.1f}% |"
        )

    report_lines += [
        "",
        "## 3. Evaluación por Anillos de Distancia a la Catedral (2026, controlando centralidad)",
        "",
        f"- **AUC ponderado intra-anillo (2026):** RF = **{rings_2026['weighted_auc_rf']:.3f}** vs Catedral = **{rings_2026['weighted_auc_catedral']:.3f}** "
        f"(Δ = **{rings_2026['weighted_delta_auc']:+.3f}**, IC 95% bootstrap: `{rings_2026['weighted_delta_ci95_low']:+.3f}` a `{rings_2026['weighted_delta_ci95_high']:+.3f}`)",
        f"- **AUC ponderado intra-anillo (espacial OOF):** RF = `{rings_spatial['weighted_auc_rf']:.3f}` vs Catedral = `{rings_spatial['weighted_auc_catedral']:.3f}` "
        f"(Δ = `{rings_spatial['weighted_delta_auc']:+.3f}`, IC 95%: `{rings_spatial['weighted_delta_ci95_low']:+.3f}` a `{rings_spatial['weighted_delta_ci95_high']:+.3f}`)",
        "",
        "| Anillo | Celdas | Socavones 2026 | AUC RF | AUC Catedral | ΔAUC | Top-20% RF | Top-20% Catedral |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in rings_2026["rings"]:
        report_lines.append(
            f"| {r['ring']} | {r['n_cells']:,} | {r['n_pos']} | {r['auc_rf']:.3f} | {r['auc_catedral']:.3f} | "
            f"{r['delta_auc']:+.3f} | {100*r['capture_top20_rf']:.1f}% | {100*r['capture_top20_catedral']:.1f}% |"
        )

    report_lines += [
        "",
        "## 4. Ablación por Fuente de Datos (RandomForest vs Catedral)",
        "",
        "| Fuente de datos | Vars (esp / 2026) | AUC Espacial (10 splits) | AUC 2026 | Δ2026 vs Catedral (IC 95%) | DeLong p |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for src, m in source_ablation.items():
        report_lines.append(
            f"| {src} | {m['n_features_spatial']} / {m['n_features_2026']} | "
            f"{m['spatial_auc_mean']:.3f} ± {m['spatial_auc_std']:.3f} | {m['temporal_auc_2026']:.3f} | "
            f"{m['delta_2026_vs_catedral']:+.3f} ({m['delta_2026_ci95_low']:+.3f} a {m['delta_2026_ci95_high']:+.3f}) | "
            f"{m['delong_p_2026_vs_catedral']:.4f} |"
        )

    inund_m = factor_ablation["Inundaciones y topografía"]
    report_lines += [
        "",
        "## 5. Análisis por Grupo de Factores Asociados (no causal) y Comparativa TreeSHAP RF vs. LightGBM",
        "",
        "> Al calcular TreeSHAP directamente sobre **`RandomForest_Reg`** (el modelo ganador en validación), la distribución por grupo (`67.1% / 17.7% / 15.1%`) ya coincide directamente con las ablaciones aisladas y la permutación: **Uso de suelo y densificación ≫ Inundaciones y topografía ≈ Presión sobre el drenaje**.",
        "> En contraste, `LightGBM_Reg` (`61.7% / 31.0% / 7.3%`) concentraba el peso de drenaje en una sola variable (`presion_drenaje_mean`) dejando en `0.0%` a las otras dos variables correlacionadas (`presion_drenaje_max` y `presion_drenaje_high`).",
        f"> Diferencia en 2026 Inundación vs Drenaje (DeLong): Δ = `{inund_m['delta_2026_vs_drenaje']:+.3f}` (IC 95%: `{inund_m['delta_2026_vs_drenaje_ci95_low']:+.3f}` a `{inund_m['delta_2026_vs_drenaje_ci95_high']:+.3f}`, p = `{inund_m['delong_p_vs_drenaje']:.3f}`).",
        "",
        "| Grupo de factores asociados | Vars | TreeSHAP RF (32) | TreeSHAP RF pre-2026 (24) | TreeSHAP LGBM (32) | Solo grupo (Esp.) | Solo grupo (2026) | 3 vars med. | Perm. 2026 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for grp, m in factor_ablation.items():
        lgb_txt = f"{lgb_grp_pct[grp]:.1f}%" if lgb_grp_pct is not None else "—"
        report_lines.append(
            f"| {grp} | {m['n_features_spatial']} | **{rf_grp_pct[grp]:.1f}%** | {rf_pre_grp_pct[grp]:.1f}% | {lgb_txt} | "
            f"{m['spatial_auc_mean']:.3f} | {m['temporal_auc_2026']:.3f} | "
            f"{equal3_medians[grp]:.3f} | {perm_shares[grp]:.1f}% |"
        )

    report_lines += [
        "",
        "## 6. Top 12 Variables Más Influyentes — TreeSHAP RandomForest_Reg vs. LightGBM_Reg",
        "",
        "| # RF | # LGBM | Variable | Grupo asociado | % \\|SHAP\\| RF | % \\|SHAP\\| LGBM |",
        "|---:|---:|---|---|---:|---:|",
    ]
    for rank_i, (col, _val) in enumerate(rf_mean_abs.head(12).items(), start=1):
        lgb_r = lgb_ranks.get(col, "—")
        lgb_p = f"{lgb_share_pct[col]:.2f}%" if lgb_share_pct is not None else "—"
        report_lines.append(
            f"| {rank_i} | {lgb_r} | {LABELS_ES.get(col, col)} (`{col}`) | {feature_group(col)} | **{rf_share_pct[col]:.2f}%** | {lgb_p} |"
        )

    report_lines += [
        "",
        "### Top 8 Variables del Modelo Temporal `RandomForest_Reg` pre-2026 (24 vars, entrenado 2020–2025)",
        "",
        "| # | Variable | Grupo asociado | % \\|SHAP\\| |",
        "|---:|---|---|---:|",
    ]
    for rank_i, (col, _val) in enumerate(rf_pre_abs.head(8).items(), start=1):
        report_lines.append(
            f"| {rank_i} | {LABELS_ES.get(col, col)} (`{col}`) | {feature_group(col)} | **{rf_pre_share_pct[col]:.2f}%** |"
        )

    report_lines += [
        "",
        "## 7. Archivos Generados",
        f"- GeoTIFF para QGIS: `{tif_path}`",
        f"- GeoJSON de zonas de riesgo Alto / Muy Alto ({len(high_risk):,} celdas): `{geojson_path}`",
        f"- Métricas JSON: `{metrics_path}`",
        f"- Gráfica TreeSHAP (RF + comparativa LGBM): `{args.out_dir / 'model' / 'shap_summary.png'}`",
        f"- Gráfica por anillos: `{args.out_dir / 'model' / 'rings_validation.png'}`",
        f"- Mapa descriptivo 250 m: `{args.out_dir / 'model' / 'risk_map_preview.png'}`",
    ]
    (args.out_dir / "model_report.md").write_text("\n".join(report_lines) + "\n", encoding="utf-8")

    print("\n--- Comparativa TreeSHAP por Grupo Asociado (RF vs LGBM vs RF pre-2026) ---")
    for grp in ["Uso de suelo y densificación", "Inundaciones y topografía", "Presión sobre el drenaje"]:
        lgb_s = f"{lgb_grp_pct[grp]:.1f}%" if lgb_grp_pct is not None else "—"
        print(f"  {grp:<32s}: RF={rf_grp_pct[grp]:5.1f}% | RF_pre26={rf_pre_grp_pct[grp]:5.1f}% | LGBM={lgb_s}")
    print("\n--- Top 10 Variables (TreeSHAP exacto RandomForest_Reg) ---")
    for rank_i, (col, _val) in enumerate(rf_mean_abs.head(10).items(), start=1):
        print(f"  #{rank_i:<2d} {LABELS_ES.get(col, col):<42s} (RF={rf_share_pct[col]:.2f}% | #LGBM={lgb_ranks.get(col)})")
    print(f"\nSalidas escritas en: {args.out_dir.resolve()}")


if __name__ == "__main__":
    main()
