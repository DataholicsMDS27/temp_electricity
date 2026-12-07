#!/usr/bin/env python
"""
Ontario FSA hourly temperature pipeline (ERA5-Land via Copernicus CDS).

Command line:
    uv run temperature_pull.py
    uv run temperature_pull.py --start 2018-01-01 --end 2026-09-01 --data-dir data --plot

From a notebook or another script:
    from temperature_pull import run_pipeline
    result = run_pipeline(start="2018-01-01", end="2026-09-01")
    result["passed"], result["output_path"], result["errors"]

Behaviour on validation:
    * All checks pass  -> every month is written to its own file,
      data/raw/YYYY-MM-temp.parquet (columns FSA, time_utc, time_est, temp_c),
      each replaced atomically.
    * Any check fails  -> data/raw is NOT touched. The same monthly files are saved in
      data/raw/FAILED_<time>/ next to a pointblank report (.json, and .html when
      available), and the failures are printed and returned.

Requires: pandas, numpy, geopandas, requests, cdsapi, pyarrow, pointblank
(+ a CDS key in ~/.cdsapirc).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import geopandas as gpd
import numpy as np
import pandas as pd
import pointblank as pb
import requests

SRC = ("https://raw.githubusercontent.com/sachijay/canada_maps/main/"
       "exported_files/forward_sortation_areas_simplified.geojson")
ONTARIO_PREFIXES = list("KLMNP")


# --------------------------------------------------------------------------- #
# Settings
# --------------------------------------------------------------------------- #
@dataclass
class Settings:
    data_dir: Path = Path("data")
    start: str = "2018-01-01"
    end: str = "2026-09-01"
    max_workers: int = 2            # simultaneous CDS requests
    retries: int = 5                # retries when CDS says "temporarily limited"
    refresh_geometry: bool = False  # re-download and rebuild FSA polygons/points
    plot: bool = False              # save a map of FSAs and centre points

    def __post_init__(self):
        self.data_dir = Path(self.data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.cells_dir.mkdir(parents=True, exist_ok=True)

    @property
    def cells_dir(self) -> Path:
        return self.data_dir / "era5land_cells"

    @property
    def raw_geojson_path(self) -> Path:
        return self.data_dir / "fsa_canada_simplified.geojson"

    @property
    def polygons_path(self) -> Path:
        return self.data_dir / "ontario_fsa_polygons.gpkg"

    @property
    def centroids_path(self) -> Path:
        return self.data_dir / "ontario_fsa_centroids.gpkg"

    @property
    def lookup_path(self) -> Path:
        return self.data_dir / "fsa_to_cell.csv"

    @property
    def raw_dir(self) -> Path:
        """Folder for the monthly output files (YYYY-MM-temp.parquet)."""
        return self.data_dir / "raw"

    @property
    def expected_hours(self) -> int:
        """Hourly timestamps from start 00:00 through end 23:00 (inclusive)."""
        return len(pd.date_range(f"{self.start} 00:00", f"{self.end} 23:00", freq="h"))


# --------------------------------------------------------------------------- #
# Step 1: Ontario FSA polygons and centre points
# --------------------------------------------------------------------------- #
def download_fsa_geojson(settings: Settings) -> Path:
    """Download the StatCan 2021 FSA boundaries (simplified), handling Git LFS pointers."""
    r = requests.get(SRC, timeout=120)
    r.raise_for_status()
    if r.text.startswith("version https://git-lfs"):  # Git LFS pointer -> real file
        r = requests.get(
            SRC.replace("raw.githubusercontent.com", "media.githubusercontent.com/media"),
            timeout=120)
        r.raise_for_status()
    settings.raw_geojson_path.write_bytes(r.content)
    return settings.raw_geojson_path


def load_ontario_fsas(geojson_path: Path) -> gpd.GeoDataFrame:
    """Read the national file, fix the mislabelled CRS (EPSG:3347), keep Ontario (K, L, M, N, P)."""
    fsa = gpd.read_file(geojson_path)
    if abs(fsa.total_bounds).max() > 1000:  # coordinates are metres
        fsa = fsa.set_crs(epsg=3347, allow_override=True)

    on = fsa[fsa["CFSAUID"].str[0].isin(ONTARIO_PREFIXES)][["CFSAUID", "geometry"]]
    on = on.rename(columns={"CFSAUID": "FSA"}).reset_index(drop=True)
    on["geometry"] = on.geometry.make_valid()
    return on


def make_polygons_and_centroids(on: gpd.GeoDataFrame):
    """Return (polygons, centre points) in EPSG:4326; points are always inside their FSA."""
    poly = on.to_crs(epsg=4326)

    pts = on.copy()
    pts["geometry"] = pts.geometry.representative_point()
    cent = pts.to_crs(epsg=4326)
    cent["lon"], cent["lat"] = cent.geometry.x.round(4), cent.geometry.y.round(4)
    return poly, cent


def plot_fsa_map(poly, cent, out_path: Path) -> Path:
    """Save a quick map of FSA outlines and their centre points."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    ax = poly.plot(figsize=(8, 8), edgecolor="grey", facecolor="none", linewidth=0.3)
    cent.plot(ax=ax, markersize=2, color="red")
    ax.set_title("Ontario FSAs and centre points")
    ax.set_axis_off()
    ax.figure.savefig(out_path, dpi=150, bbox_inches="tight")
    plt.close(ax.figure)
    return out_path


def prepare_fsa_geometries(settings: Settings):
    """Build (or load, if already saved) the Ontario FSA polygons and centre points."""
    have_files = settings.polygons_path.exists() and settings.centroids_path.exists()
    if have_files and not settings.refresh_geometry:
        poly = gpd.read_file(settings.polygons_path)
        cent = gpd.read_file(settings.centroids_path)
    else:
        geojson = download_fsa_geojson(settings)
        on = load_ontario_fsas(geojson)
        poly, cent = make_polygons_and_centroids(on)
        poly.to_file(settings.polygons_path, driver="GPKG")
        cent.to_file(settings.centroids_path, driver="GPKG")

    print(len(poly), "FSAs | bounds:", poly.total_bounds.round(2))
    print("points inside polygon:", cent.within(poly).sum(), "/", len(cent))

    if settings.plot:
        print("map saved:", plot_fsa_map(poly, cent, settings.data_dir / "ontario_fsas.png"))
    return poly, cent


# --------------------------------------------------------------------------- #
# Step 2: Copernicus download, one file per ERA5-Land grid cell
# --------------------------------------------------------------------------- #
def make_cds_client():
    """Connect to Copernicus (key from ~/.cdsapirc). Imported lazily so importing this module is cheap."""
    import cdsapi
    return cdsapi.Client()


def read_cds_csv(path) -> pd.DataFrame:
    """Read a CDS time-series CSV (zipped or not) into time_utc + temp_c (Kelvin -> degrees C)."""
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as z:
            name = [n for n in z.namelist() if n.endswith(".csv")][0]
            df = pd.read_csv(z.open(name))
    else:
        df = pd.read_csv(path)
    tcol = [c for c in df.columns if "time" in c.lower()][0]
    vcol = [c for c in df.columns if c.lower() in ("t2m", "2m_temperature")][0]
    return pd.DataFrame({
        "time_utc": pd.to_datetime(df[tcol]),
        "temp_c": (df[vcol] - 273.15).astype("float32"),
    })


def build_fsa_cell_lookup(cent: gpd.GeoDataFrame, settings: Settings):
    """
    Map each FSA to its ERA5-Land grid cell (0.1 degrees, ~9 km); FSAs in the same cell share one download.
    Saves fsa_to_cell.csv and returns (lookup, unique cells).
    """
    cent = cent.copy()
    cent["cell_lat"] = cent["lat"].round(1)
    cent["cell_lon"] = cent["lon"].round(1)
    cent["cell"] = cent["cell_lat"].map("{:.1f}".format) + "_" + cent["cell_lon"].map("{:.1f}".format)

    lookup = cent[["FSA", "cell", "cell_lat", "cell_lon"]]
    lookup.to_csv(settings.lookup_path, index=False)
    cells = cent.drop_duplicates("cell")[["cell", "cell_lat", "cell_lon"]]
    return lookup, cells


def get_cell(client, row, settings: Settings) -> str:
    """Download one cell's full hourly series to a parquet file, retrying when CDS rate-limits."""
    tmp = settings.cells_dir / f"{row.cell}.tmp"
    for attempt in range(settings.retries):
        try:
            client.retrieve("reanalysis-era5-land-timeseries", {
                "variable": ["2m_temperature"],
                "location": {"longitude": float(row.cell_lon), "latitude": float(row.cell_lat)},
                "date": [f"{settings.start}/{settings.end}"],
                "data_format": "csv",
            }).download(str(tmp))
            read_cds_csv(tmp).to_parquet(settings.cells_dir / f"{row.cell}.parquet", index=False)
            tmp.unlink()
            return row.cell
        except Exception as e:
            if "temporarily limited" in str(e) and attempt < settings.retries - 1:
                time.sleep(60 * (attempt + 1))  # wait 1, 2, 3, 4 min, then retry
            else:
                raise


def download_cells(cells: pd.DataFrame, settings: Settings, client=None) -> dict:
    """
    Download every cell that is not already on disk, a few at a time.
    Re-run to resume. Returns {cell: error message} for failures.
    """
    todo = cells[~cells["cell"].apply(lambda c: (settings.cells_dir / f"{c}.parquet").exists())]
    print(f"{len(cells)} grid cells | {len(todo)} to download")
    failures: dict = {}
    if todo.empty:
        return failures

    client = client or make_cds_client()
    done = 0
    with ThreadPoolExecutor(max_workers=settings.max_workers) as pool:
        futures = {pool.submit(get_cell, client, r, settings): r.cell for r in todo.itertuples()}
        for f in as_completed(futures):
            cell = futures[f]
            try:
                f.result()
                done += 1
                print(f"{done}/{len(todo)} {cell}")
            except Exception as e:
                failures[cell] = str(e)
                print(f"FAILED {cell}: {e}")
    return failures


# --------------------------------------------------------------------------- #
# Step 3: Combine into one FSA-level table
# --------------------------------------------------------------------------- #
def combine_fsa_temperatures(settings: Settings) -> pd.DataFrame:
    """Join each FSA to its cell's temperatures and add fixed EST (UTC-5) time."""
    lookup = pd.read_csv(settings.lookup_path)
    temps = pd.concat(
        [pd.read_parquet(f).assign(cell=f.stem) for f in sorted(settings.cells_dir.glob("*.parquet"))],
        ignore_index=True)

    weather = lookup[["FSA", "cell"]].merge(temps, on="cell")
    weather["time_est"] = weather["time_utc"] - pd.Timedelta(hours=5)  # fixed EST
    weather["FSA"] = weather["FSA"].astype("category")
    weather = weather[["FSA", "time_utc", "time_est", "temp_c"]]

    print(weather.shape, weather["FSA"].nunique(), "FSAs |", weather["temp_c"].isna().sum(), "missing")
    print(weather["time_utc"].min(), "->", weather["time_utc"].max())
    return weather


# --------------------------------------------------------------------------- #
# Step 4: Validation (pointblank)
# --------------------------------------------------------------------------- #
def summarize_fsa(w: pd.DataFrame, poly_fsas: set, expected_hours: int) -> pd.DataFrame:
    """
    One row per FSA (union of map FSAs and data FSAs) with the counts the checks need.
    FSAs on the map but absent from the data get n_hours = 0 and NaN elsewhere, so they fail.
    """
    key = w["FSA"]
    g = w.groupby("FSA", observed=True)
    times = g["time_utc"].agg(["min", "max"])
    temps = g["temp_c"].agg(["min", "max"])
    monthly = (w.groupby(["FSA", w["time_est"].dt.month], observed=True)["temp_c"]
                 .mean().unstack().reindex(columns=[1, 7]))

    summary = pd.DataFrame({
        "n_hours": g.size(),
        "n_dup": w.duplicated(["FSA", "time_utc"]).groupby(key, observed=True).sum(),
        "n_missing": w["temp_c"].isna().groupby(key, observed=True).sum(),
        "est_bad": ((w["time_utc"] - w["time_est"]) != pd.Timedelta(hours=5))
                   .groupby(key, observed=True).sum(),
        "span_hours": (times["max"] - times["min"]) / pd.Timedelta(hours=1),
        "temp_min": temps["min"],
        "temp_max": temps["max"],
        "jan_mean": monthly[1],
        "jul_mean": monthly[7],
    })
    summary.index = summary.index.astype(str)
    summary = summary.reindex(sorted(set(summary.index) | set(poly_fsas)))
    summary["in_polygons"] = summary.index.isin(poly_fsas).astype(int)
    summary["n_hours"] = summary["n_hours"].fillna(0).astype(int)
    summary.index.name = "FSA"
    return summary.reset_index()


def summarize_global(w: pd.DataFrame) -> pd.DataFrame:
    """One-row table: mean temperature at 05:00 and 15:00 EST, plus Sudbury (P3E) and Windsor (N9A)."""
    hourly = w.groupby(w["time_est"].dt.hour)["temp_c"].mean()
    city = (w[w["FSA"].isin(["P3E", "N9A"])]
            .groupby("FSA", observed=True)["temp_c"].mean())
    return pd.DataFrame([{
        "h05": hourly.get(5, np.nan),
        "h15": hourly.get(15, np.nan),
        "p3e": city.get("P3E", np.nan),
        "n9a": city.get("N9A", np.nan),
    }])


def validate_weather(w: pd.DataFrame, poly_fsas: set, settings: Settings) -> list:
    """Run the pointblank checks. Returns a list of interrogated Validate objects."""
    expected = settings.expected_hours
    n_fsa = len(poly_fsas)

    # Per-FSA checks -------------------------------------------------------
    summary = summarize_fsa(w, poly_fsas, expected)
    per_fsa = (
        pb.Validate(data=summary, tbl_name="fsa_summary", label="Per-FSA completeness and sanity")
        .col_vals_eq("in_polygons", 1, brief=f"every FSA in the data is on the map (all {n_fsa} map FSAs present)")
        .col_vals_eq("n_hours", expected, brief=f"every FSA has all {expected:,} hours")
        .col_vals_eq("span_hours", expected - 1, brief="first-to-last hour spans the full range (no gaps)")
        .col_vals_eq("n_dup", 0, brief="no duplicate FSA-hours")
        .col_vals_eq("n_missing", 0, brief="no missing temperatures")
        .col_vals_gt("temp_min", -50, brief="coldest hour above -50 C")
        .col_vals_lt("temp_max", 45, brief="warmest hour below 45 C")
        .col_vals_eq("est_bad", 0, brief="EST is exactly UTC - 5 h")
        .col_vals_lt("jan_mean", pb.col("jul_mean"), brief="January colder than July in every FSA")
        .interrogate()
    )

    # Whole-dataset checks -------------------------------------------------
    glob = summarize_global(w)
    whole = (
        pb.Validate(data=glob, tbl_name="global_summary", label="Whole-dataset physical sense")
        .col_vals_gt("h15", pb.col("h05"), brief="15:00 warmer than 05:00 on average")
    )
    if glob[["p3e", "n9a"]].notna().all(axis=None):  # skip if either FSA absent (flagged above anyway)
        whole = whole.col_vals_lt("p3e", pb.col("n9a"), brief="north (P3E Sudbury) colder than south (N9A Windsor)")
    whole = whole.interrogate()

    return [per_fsa, whole]


def collect_failures(validations: list) -> list:
    """Plain-English list of failed or errored pointblank steps."""
    errors = []
    for v in validations:
        table = getattr(v, "tbl_name", "table")
        for step in v.validation_info:
            failed = getattr(step, "all_passed", True) is False
            errored = bool(getattr(step, "eval_error", False))
            if failed or errored:
                what = getattr(step, "brief", None) or getattr(step, "assertion_type", "check")
                col = getattr(step, "column", None)
                n, n_failed = getattr(step, "n", "?"), getattr(step, "n_failed", "?")
                msg = f"[{table}] step {getattr(step, 'i', '?')}: {what}"
                if col:
                    msg += f" (column: {col})"
                msg += " - evaluation error" if errored else f" - {n_failed}/{n} rows failed"
                errors.append(msg)
    return errors


def save_validation_reports(validations: list, stem: Path) -> list:
    """Write a JSON (and, when possible, HTML) pointblank report per validation. Returns paths."""
    paths = []
    for v in validations:
        base = stem.with_name(f"{stem.name}__{v.tbl_name}")
        json_path = base.with_suffix(".json")
        json_path.write_text(v.get_json_report())
        paths.append(json_path)
        try:
            html_path = base.with_suffix(".html")
            html_path.write_text(v.get_tabular_report().as_raw_html())
            paths.append(html_path)
        except Exception:
            pass  # the JSON report is enough if HTML rendering is unavailable
    return paths


# --------------------------------------------------------------------------- #
# Step 5: Save (never overwrite existing data on failure)
# --------------------------------------------------------------------------- #
def write_monthly_files(w: pd.DataFrame, out_dir: Path) -> list:
    """
    Write every month of data to its own YYYY-MM-temp.parquet in out_dir (UTC months),
    with the same columns as the combined table. Each file is replaced atomically.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    written = []
    for (year, month), monthly_df in w.groupby([w["time_est"].dt.year, w["time_est"].dt.month]):
        filename = out_dir / f"{year}-{month:02d}-temp.parquet"
        tmp = filename.with_suffix(".parquet.tmp")
        monthly_df.to_parquet(tmp, index=False)
        os.replace(tmp, filename)
        written.append(filename)
        print(f"Saved {filename} ({len(monthly_df)} rows)")
    return written


def save_weather(w: pd.DataFrame, settings: Settings, validations: list) -> dict:
    """
    Passed  -> write monthly files (data/raw/YYYY-MM-temp.parquet), each replaced atomically.
    Failed  -> leave data/raw untouched; write the same monthly files to
               data/raw/FAILED_<timestamp>/ along with the pointblank reports.
    """
    errors = collect_failures(validations)

    if not errors:
        files = write_monthly_files(w, settings.raw_dir)
        print(f"All checks passed. {len(files)} monthly file(s) in {settings.raw_dir}")
        return {"passed": True, "output_path": settings.raw_dir, "files": files,
                "errors": [], "report_paths": []}

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    failed_dir = settings.raw_dir / f"FAILED_{stamp}"
    files = write_monthly_files(w, failed_dir)
    report_paths = save_validation_reports(validations, failed_dir / "validation")

    print("VALIDATION FAILED. Existing data was not modified.")
    for e in errors:
        print("  -", e)
    print(f"Copy saved to {failed_dir}")
    for p in report_paths:
        print(f"Report saved to {p}")
    return {"passed": False, "output_path": failed_dir, "files": files,
            "errors": errors, "report_paths": report_paths}


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #
def run_pipeline(start: str = "2018-01-01", end: str = "2026-09-01", data_dir="data",
                 max_workers: int = 2, retries: int = 5,
                 refresh_geometry: bool = False, plot: bool = False,
                 client=None) -> dict:
    """
    Run the whole pipeline: geometry -> grid cells -> download -> combine -> validate -> save.

    Returns {"passed": bool, "output_path": Path, "errors": [str], "report_paths": [Path],
             "download_failures": {cell: error}}.
    """
    settings = Settings(data_dir=data_dir, start=start, end=end, max_workers=max_workers,
                        retries=retries, refresh_geometry=refresh_geometry, plot=plot)

    poly, cent = prepare_fsa_geometries(settings)
    _, cells = build_fsa_cell_lookup(cent, settings)
    download_failures = download_cells(cells, settings, client=client)

    weather = combine_fsa_temperatures(settings)
    validations = validate_weather(weather, set(poly["FSA"]), settings)

    result = save_weather(weather, settings, validations)
    result["download_failures"] = download_failures
    if download_failures:
        print(f"{len(download_failures)} cell download(s) failed; re-run to retry them.")
    return result


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Pull hourly ERA5-Land temperature for every Ontario FSA.")
    p.add_argument("--start", default="2018-01-01", help="first day, YYYY-MM-DD")
    p.add_argument("--end", default="2026-09-01", help="last day, YYYY-MM-DD")
    p.add_argument("--data-dir", default="data", help="folder for all inputs and outputs")
    p.add_argument("--max-workers", type=int, default=2, help="simultaneous CDS requests")
    p.add_argument("--retries", type=int, default=5, help="retries when CDS rate-limits a request")
    p.add_argument("--refresh-geometry", action="store_true", help="rebuild FSA polygons and points")
    p.add_argument("--plot", action="store_true", help="save a map of FSAs and centre points")
    return p


def main(argv=None) -> int:
    """Command-line entry point. Exit code 0 = all checks passed, 1 = validation failed."""
    args = build_parser().parse_args(argv)
    result = run_pipeline(start=args.start, end=args.end, data_dir=args.data_dir,
                          max_workers=args.max_workers, retries=args.retries,
                          refresh_geometry=args.refresh_geometry, plot=args.plot)
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())