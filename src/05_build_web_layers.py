#!/usr/bin/env python3
"""Fase 5: Genera todos los activos estáticos para el visor web (Cloudflare Workers).

Produce:
  1) 8 overlays PNG transparentes en Web Mercator (EPSG:3857) en web/public/layers/:
     - ndvi_low.png                (Poca vegetación / suelo gris — NDVI 2026)
     - delta_ndvi.png              (Pérdida de vegetación — ΔNDVI 2020-2026)
     - delta_ndbi.png              (Nuevo pavimento / obra — ΔNDBI 2020-2026)
     - mndwi_wet.png               (Humedad y agua superficial lluvias 2026 — MNDWI)
     - tpi_depressions.png         (Depresiones y arroyos topográficos — TPI 500 m)
     - imeplan_presion_drenaje.png (Presión sobre el drenaje AMG — IMEPLAN)
     - imeplan_inundaciones.png    (Riesgo de inundaciones AMG — IMEPLAN)
     - imeplan_cus.png             (Incremento CUS / densificación — IMEPLAN)
     - layers_meta.json            (bounds exactos WGS84 [[S,W],[N,E]] para Leaflet)
  2) GeoJSON minificados en WGS84 en web/public/data/:
     - risk_cells.geojson          (celdas Riesgo Alto y Muy Alto + top_drivers)
     - sinkholes.geojson           (129 socavones validados 2020-2026)
  3) Gráficas actualizadas en web/public/img/ (TreeSHAP, anillos, mapa y EDA).
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import geopandas as gpd
import numpy as np
import tifffile
from PIL import Image
from pyproj import Transformer

RASTERS_DIR = Path("data/processed/rasters")
GRID_PARQUET = Path("data/processed/grid_250m_features.parquet")
RISK_CELLS_SRC = Path("outputs/risk_cells_zmg.geojson")
SINKHOLES_SRC = Path("data/processed/sinkholes_clean.geojson")
METRICS_SRC = Path("outputs/model_metrics.json")
MODEL_IMG_DIR = Path("outputs/model")
EDA_IMG_DIR = Path("outputs/eda")

OUT_LAYERS_DIR = Path("web/public/layers")
OUT_DATA_DIR = Path("web/public/data")
OUT_IMG_DIR = Path("web/public/img")


def build_mercator_sampler(meta: dict, out_w: int = 1100):
    """Precalcula índices (row, col) en el ráster UTM 13N para cada píxel Web Mercator."""
    res_x, _, x0, _, res_y, y0 = meta["transform"]
    h, w = meta["shape"]
    xmin, ymax = x0, y0
    xmax, ymin = x0 + w * res_x, y0 + h * res_y

    to_wgs = Transformer.from_crs("EPSG:32613", "EPSG:4326", always_xy=True)
    to_merc = Transformer.from_crs("EPSG:4326", "EPSG:3857", always_xy=True)
    merc_to_utm = Transformer.from_crs("EPSG:3857", "EPSG:32613", always_xy=True)

    corners_x = [xmin, xmax, xmin, xmax]
    corners_y = [ymin, ymin, ymax, ymax]
    lons, lats = to_wgs.transform(corners_x, corners_y)
    west, east = float(min(lons)), float(max(lons))
    south, north = float(min(lats)), float(max(lats))

    mx0, my0 = to_merc.transform(west, south)
    mx1, my1 = to_merc.transform(east, north)
    aspect = (my1 - my0) / (mx1 - mx0)
    out_h = int(round(out_w * aspect))

    xs = np.linspace(mx0, mx1, out_w, dtype="float64")
    ys = np.linspace(my1, my0, out_h, dtype="float64")
    gx, gy = np.meshgrid(xs, ys)
    ux, uy = merc_to_utm.transform(gx, gy)

    col_idx = np.floor((ux - x0) / res_x).astype("int32")
    row_idx = np.floor((y0 - uy) / abs(res_y)).astype("int32")
    in_bounds = (row_idx >= 0) & (row_idx < h) & (col_idx >= 0) & (col_idx < w)
    row_safe = np.clip(row_idx, 0, h - 1)
    col_safe = np.clip(col_idx, 0, w - 1)

    bounds_leaflet = [[round(south, 6), round(west, 6)], [round(north, 6), round(east, 6)]]
    return {
        "row_safe": row_safe,
        "col_safe": col_safe,
        "in_bounds": in_bounds,
        "out_h": out_h,
        "out_w": out_w,
        "ux": ux,
        "uy": uy,
        "x0": x0,
        "y0": y0,
        "bounds_leaflet": bounds_leaflet,
    }


def sample_raster(tif_path: Path, sampler: dict) -> np.ndarray:
    arr = tifffile.imread(tif_path).astype("float32")
    return np.where(sampler["in_bounds"], arr[sampler["row_safe"], sampler["col_safe"]], np.nan)


def save_rgba_png(rgba: np.ndarray, out_path: Path) -> None:
    img = Image.fromarray(rgba, mode="RGBA")
    img.save(out_path, format="PNG", optimize=True)
    print(f"  {out_path.name}: {out_path.stat().st_size / 1024:.1f} KB")


def colorize_threshold(
    arr: np.ndarray,
    stops: list[tuple[float, tuple[int, int, int, int]]],
    invert: bool = False,
) -> np.ndarray:
    """Convierte un arreglo float32 a RGBA transparente aplicando umbrales ordenados."""
    h, w = arr.shape
    rgba = np.zeros((h, w, 4), dtype="uint8")
    valid = np.isfinite(arr)
    for thresh, color in stops:
        mask = valid & (arr <= thresh if invert else arr >= thresh)
        rgba[mask] = color
    return rgba


def sample_grid_250m(grid_df: gpd.GeoDataFrame, col: str, sampler: dict, cell_size: float = 250.0) -> np.ndarray:
    n_rows = int(grid_df["grid_row"].max()) + 1
    n_cols = int(grid_df["grid_col"].max()) + 1
    mat = np.full((n_rows, n_cols), np.nan, dtype="float32")
    mat[grid_df["grid_row"].to_numpy(), grid_df["grid_col"].to_numpy()] = grid_df[col].to_numpy(dtype="float32")

    g_col = np.floor((sampler["ux"] - sampler["x0"]) / cell_size).astype("int32")
    g_row = np.floor((sampler["y0"] - sampler["uy"]) / cell_size).astype("int32")
    ok = (g_row >= 0) & (g_row < n_rows) & (g_col >= 0) & (g_col < n_cols)
    r_s = np.clip(g_row, 0, n_rows - 1)
    c_s = np.clip(g_col, 0, n_cols - 1)
    return np.where(ok, mat[r_s, c_s], np.nan)


def _round_coords(obj, digits: int = 5):
    if isinstance(obj, list):
        return [_round_coords(x, digits) for x in obj]
    if isinstance(obj, float):
        return round(obj, digits)
    return obj


def minify_geojson(src_path: Path, dst_path: Path, keep_props: list[str] | None = None, digits: int = 5) -> None:
    raw = json.loads(src_path.read_text(encoding="utf-8"))
    feats = []
    for f in raw.get("features", []):
        props = f.get("properties", {})
        if keep_props is not None:
            props = {k: props.get(k) for k in keep_props if k in props}
        for k, v in list(props.items()):
            if isinstance(v, float):
                props[k] = round(v, 3)
        geom = dict(f["geometry"])
        geom["coordinates"] = _round_coords(geom["coordinates"], digits)
        feats.append({"type": "Feature", "properties": props, "geometry": geom})
    out = {"type": "FeatureCollection", "features": feats}
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    dst_path.write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"  {dst_path.name}: {len(feats)} features ({dst_path.stat().st_size / 1024:.1f} KB)")


def main() -> None:
    OUT_LAYERS_DIR.mkdir(parents=True, exist_ok=True)
    OUT_DATA_DIR.mkdir(parents=True, exist_ok=True)
    OUT_IMG_DIR.mkdir(parents=True, exist_ok=True)

    meta = json.loads((RASTERS_DIR / "rasters_metadata.json").read_text(encoding="utf-8"))
    grid = gpd.read_parquet(GRID_PARQUET)

    print("Construyendo proyección Web Mercator (EPSG:3857)...")
    sampler = build_mercator_sampler(meta, out_w=1100)

    print("1/4 Generando overlays satelitales y topográficos (20 m)...")
    # 0) Poca vegetación / suelo gris (NDVI 2026 bajo — variable #1 del modelo calibrado)
    ndvi26 = sample_raster(RASTERS_DIR / "ndvi_2026.tif", sampler)
    rgba = colorize_threshold(
        ndvi26,
        [
            (0.28, (203, 213, 225, 130)),   # vegetación escasa (gris claro)
            (0.18, (100, 116, 139, 175)),   # suelo urbano denso (gris medio)
            (0.10, (30, 41, 59, 215)),      # pavimento casi continuo (pizarra oscuro)
        ],
        invert=True,
    )
    save_rgba_png(rgba, OUT_LAYERS_DIR / "ndvi_low.png")

    # 1) ΔNDVI: pérdida de vegetación (valores negativos fuertes)
    dndvi = sample_raster(RASTERS_DIR / "delta_ndvi_2020_2026.tif", sampler)
    rgba = colorize_threshold(
        dndvi,
        [
            (-0.08, (253, 186, 116, 145)),
            (-0.15, (234, 88, 12, 185)),
            (-0.25, (153, 27, 27, 220)),
        ],
        invert=True,
    )
    save_rgba_png(rgba, OUT_LAYERS_DIR / "delta_ndvi.png")

    # 2) ΔNDBI: nueva pavimentación / construcción (valores positivos)
    dndbi = sample_raster(RASTERS_DIR / "delta_ndbi_2020_2026.tif", sampler)
    rgba = colorize_threshold(
        dndbi,
        [
            (0.03, (251, 191, 36, 135)),
            (0.08, (220, 38, 38, 185)),
            (0.15, (126, 34, 206, 215)),
        ],
        invert=False,
    )
    save_rgba_png(rgba, OUT_LAYERS_DIR / "delta_ndbi.png")

    # 3) MNDWI lluvias 2026: humedad y cuerpos de agua superficiales
    mndwi = sample_raster(RASTERS_DIR / "mndwi_wet_2026.tif", sampler)
    rgba = colorize_threshold(
        mndwi,
        [
            (-0.08, (56, 189, 248, 140)),
            (0.02, (2, 132, 199, 190)),
            (0.15, (30, 58, 138, 225)),
        ],
        invert=False,
    )
    save_rgba_png(rgba, OUT_LAYERS_DIR / "mndwi_wet.png")

    # 4) TPI depresiones topográficas (arroyos/bajos donde escurre agua)
    tpi = sample_raster(RASTERS_DIR / "tpi_local.tif", sampler)
    rgba = colorize_threshold(
        tpi,
        [
            (-2.0, (45, 212, 191, 140)),
            (-5.0, (13, 148, 136, 185)),
            (-10.0, (17, 94, 89, 220)),
        ],
        invert=True,
    )
    save_rgba_png(rgba, OUT_LAYERS_DIR / "tpi_depressions.png")

    print("2/4 Generando overlays oficiales IMEPLAN (malla 250 m)...")
    pres = sample_grid_250m(grid, "presion_drenaje_max", sampler)
    rgba = colorize_threshold(
        pres,
        [
            (1.0, (254, 240, 138, 120)),
            (2.0, (249, 115, 22, 175)),
            (3.0, (153, 27, 27, 215)),
        ],
        invert=False,
    )
    save_rgba_png(rgba, OUT_LAYERS_DIR / "imeplan_presion_drenaje.png")

    inund = sample_grid_250m(grid, "riesgo_inundacion_max", sampler)
    rgba = colorize_threshold(
        inund,
        [
            (3.0, (125, 211, 252, 135)),
            (4.0, (37, 99, 235, 185)),
            (5.0, (49, 46, 129, 220)),
        ],
        invert=False,
    )
    save_rgba_png(rgba, OUT_LAYERS_DIR / "imeplan_inundaciones.png")

    cus = sample_grid_250m(grid, "cus_intensidad_max", sampler)
    rgba = colorize_threshold(
        cus,
        [
            (0.5, (232, 121, 249, 135)),
            (2.0, (162, 28, 175, 180)),
            (3.5, (88, 28, 135, 215)),
        ],
        invert=False,
    )
    save_rgba_png(rgba, OUT_LAYERS_DIR / "imeplan_cus.png")

    meta_out = {
        "bounds": sampler["bounds_leaflet"],
        "layers": [
            "ndvi_low.png",
            "delta_ndvi.png",
            "delta_ndbi.png",
            "mndwi_wet.png",
            "tpi_depressions.png",
            "imeplan_presion_drenaje.png",
            "imeplan_inundaciones.png",
            "imeplan_cus.png",
        ],
    }
    (OUT_LAYERS_DIR / "layers_meta.json").write_text(json.dumps(meta_out, indent=2), encoding="utf-8")

    print("3/4 Exportando GeoJSON minificados para el visor web...")
    if RISK_CELLS_SRC.exists():
        minify_geojson(
            RISK_CELLS_SRC,
            OUT_DATA_DIR / "risk_cells.geojson",
            keep_props=[
                "cell_id",
                "risk_score",
                "risk_tier",
                "top_drivers",
                "sinkhole_count",
                "presion_drenaje_max",
                "riesgo_inundacion_max",
                "cus_intensidad_max",
                "ndvi_2026_mean",
            ],
            digits=5,
        )
    if SINKHOLES_SRC.exists():
        minify_geojson(
            SINKHOLES_SRC,
            OUT_DATA_DIR / "sinkholes.geojson",
            keep_props=["fecha", "anio", "calle", "cruces", "colonia", "municipio", "causa_raw", "causa_normalizada", "tamano"],
            digits=5,
        )
    if METRICS_SRC.exists():
        shutil.copy2(METRICS_SRC, OUT_DATA_DIR / "model_metrics.json")
        print(f"  model_metrics.json: {(OUT_DATA_DIR / 'model_metrics.json').stat().st_size / 1024:.1f} KB")

    print("4/4 Copiando gráficas actualizadas a web/public/img/...")
    copied = []
    for src_dir, names in [
        (MODEL_IMG_DIR, ["shap_summary.png", "rings_validation.png", "risk_map_preview.png"]),
        (EDA_IMG_DIR, ["01_socavones_por_anio.png", "02_socavones_por_zona.png", "03_socavones_por_temporada.png", "04_tipo_y_tamano_socavon.png"]),
    ]:
        for fname in names:
            p = src_dir / fname
            if p.exists():
                shutil.copy2(p, OUT_IMG_DIR / fname)
                copied.append(fname)
    print(f"  Gráficas copiadas ({len(copied)}): {', '.join(copied)}")
    print(f"Listo! Bounds Leaflet: {sampler['bounds_leaflet']}")


if __name__ == "__main__":
    main()
