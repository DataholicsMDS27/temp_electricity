"""Download IESO Hourly Consumption by FSA monthly ZIPs and save as Parquet,
validating each month with Pointblank before it is written.

Requires: pandas pyarrow requests pointblank

Use as a function (script or notebook):

    from ieso_fsa_download import download_ieso_fsa_data
    paths = download_ieso_fsa_data(2023, 2026, output_dir="data/raw")

Use from the command line:

    python ieso_fsa_download.py --start-year 2023 --end-year 2026
    python ieso_fsa_download.py -s 2024 --report-dir reports --fail-on-missing-values

Validation checks (per month, before the Parquet file is saved):
  1. The raw file inside the ZIP is a .csv           -> failure raises
  2. FSA, DATE, HOUR, CUSTOMER_TYPE columns exist    -> failure raises
  3. No missing values in any column                 -> warns (or raises with
                                                        fail_on_missing_values=True)
"""

from __future__ import annotations

import argparse
import datetime as dt
import io
import logging
import sys
import zipfile
from pathlib import Path

import pandas as pd
import pointblank as pb
import requests

BASE_URL = "https://reports-public.ieso.ca/public/HourlyConsumptionByFSA/"
REQUIRED_COLUMNS = ["FSA", "DATE", "HOUR", "CUSTOMER_TYPE"]
DEFAULT_OUTPUT_DIR = "data/raw"

logger = logging.getLogger(__name__)


class ValidationError(ValueError):
    """Raised when a downloaded month fails a blocking validation check."""


# --------------------------------------------------------------------------- #
# Validation
# --------------------------------------------------------------------------- #
def validate_csv_file_type(member_name: str, label: str) -> pb.Validate:
    """Check that the raw file inside the ZIP has a .csv extension."""
    table = pd.DataFrame({"file_name": [member_name]})
    return (
        pb.Validate(
            data=table,
            tbl_name=label,
            label=f"IESO FSA {label}: raw file type",
        )
        .col_vals_regex(columns="file_name", pattern=r"(?i)\.csv$")
        .interrogate()
    )


def validate_dataframe(df: pd.DataFrame, label: str) -> pb.Validate:
    """Check required columns exist and that no column has missing values."""
    return (
        pb.Validate(
            data=df,
            tbl_name=label,
            label=f"IESO FSA {label}: columns and completeness",
        )
        .col_exists(columns=REQUIRED_COLUMNS)
        .col_vals_not_null(columns=list(df.columns))
        .interrogate()
    )


def _failed_steps(validation: pb.Validate, assertion_type: str) -> list:
    """Return the validation steps of one type that did not pass."""
    return [
        step
        for step in validation.validation_info
        if step.assertion_type == assertion_type and step.all_passed is not True
    ]


def _save_report(validation: pb.Validate, report_dir: Path, name: str) -> None:
    report_dir.mkdir(parents=True, exist_ok=True)
    path = report_dir / f"{name}.html"
    path.write_text(validation.get_tabular_report().as_raw_html(), encoding="utf-8")
    logger.info("Saved validation report: %s", path)


# --------------------------------------------------------------------------- #
# Reading
# --------------------------------------------------------------------------- #
def read_ieso_csv(zip_file: zipfile.ZipFile, csv_file: str) -> pd.DataFrame:
    """Read an IESO CSV, finding its header row automatically.

    If no row contains all required columns, falls back to row 0 so the
    Pointblank column check can report exactly what is missing.
    """
    header_row = 0
    with zip_file.open(csv_file) as f:
        for row_number, line in enumerate(f):
            text = line.decode("utf-8-sig").strip()
            columns = {c.strip() for c in text.split(",")}
            if set(REQUIRED_COLUMNS).issubset(columns):
                header_row = row_number
                break
        else:
            logger.warning(
                "Could not find a header row with all required columns in %s; "
                "falling back to row 0",
                csv_file,
            )

    logger.info("Using header on row %d", header_row)

    with zip_file.open(csv_file) as f:
        return pd.read_csv(f, skiprows=header_row, header=0)


# --------------------------------------------------------------------------- #
# Download one month
# --------------------------------------------------------------------------- #
def download_and_convert_month(
    year: int,
    month: int,
    output_dir: str | Path = DEFAULT_OUTPUT_DIR,
    overwrite: bool = False,
    timeout: int = 60,
    session: requests.Session | None = None,
    validate: bool = True,
    fail_on_missing_values: bool = False,
    report_dir: str | Path | None = None,
) -> Path | None:
    """Download one month's ZIP into memory, validate it, save as Parquet.

    Returns the Parquet path, or None if the monthly file is not available.
    Raises ValidationError if a blocking check fails (nothing is saved).
    """
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    year_month = f"{year}{month:02d}"
    parquet_path = output_dir / f"{year_month}.parquet"

    if parquet_path.exists() and not overwrite:
        logger.info("Already exists: %s", parquet_path)
        return parquet_path

    url = f"{BASE_URL}PUB_HourlyConsumptionByFSA_{year_month}_v1.zip"
    logger.info("Downloading %s...", year_month)

    getter = session.get if session is not None else requests.get
    response = getter(url, timeout=timeout)

    if response.status_code == 404:
        logger.info("%s is not available", year_month)
        return None
    response.raise_for_status()

    report_path = Path(report_dir) if report_dir is not None else None

    with zipfile.ZipFile(io.BytesIO(response.content)) as z:
        members = [n for n in z.namelist() if not n.endswith("/")]
        if not members:
            raise ValidationError(f"{year_month}: ZIP file is empty")

        # Prefer a .csv member; otherwise take the first file so the
        # file-type check can report it.
        csv_files = [n for n in members if n.lower().endswith(".csv")]
        if len(csv_files) > 1:
            logger.warning("Found multiple CSV files: %s (using first)", csv_files)
        raw_file = csv_files[0] if csv_files else members[0]

        # Check 1: raw data is a .csv
        if validate:
            file_check = validate_csv_file_type(raw_file, year_month)
            if report_path:
                _save_report(file_check, report_path, f"{year_month}_file_type")
            if not file_check.all_passed():
                raise ValidationError(
                    f"{year_month}: raw file '{raw_file}' is not a .csv file"
                )

        logger.info("Reading %s...", raw_file)
        df = read_ieso_csv(z, raw_file)

    # Checks 2 and 3: required columns and missing values
    if validate:
        data_check = validate_dataframe(df, year_month)
        if report_path:
            _save_report(data_check, report_path, f"{year_month}_data")

        missing_cols = _failed_steps(data_check, "col_exists")
        if missing_cols:
            names = [step.column for step in missing_cols]
            raise ValidationError(f"{year_month}: missing required columns {names}")

        null_steps = _failed_steps(data_check, "col_vals_not_null")
        if null_steps:
            summary = ", ".join(f"{s.column} ({s.n_failed:,})" for s in null_steps)
            message = f"{year_month}: missing values found in {summary}"
            if fail_on_missing_values:
                raise ValidationError(message)
            logger.warning(message)
        else:
            logger.info("%s: validation passed", year_month)

    df.to_parquet(parquet_path, engine="pyarrow", index=False)
    logger.info("Saved: %s (%s rows)", parquet_path, f"{len(df):,}")
    return parquet_path


# --------------------------------------------------------------------------- #
# Download a range
# --------------------------------------------------------------------------- #
def download_ieso_fsa_data(
    start_year: int = 2023,
    end_year: int | None = None,
    output_dir: str | Path = DEFAULT_OUTPUT_DIR,
    overwrite: bool = False,
    stop_on_missing: bool = True,
    timeout: int = 60,
    verbose: bool = True,
    validate: bool = True,
    fail_on_missing_values: bool = False,
    report_dir: str | Path | None = None,
) -> list[Path]:
    """Download and convert every month from start_year through end_year.

    Parameters
    ----------
    start_year, end_year : inclusive year range (end_year defaults to this year).
    output_dir : where the monthly Parquet files are written.
    overwrite : re-download (and re-validate) months already on disk.
    stop_on_missing : stop at the first unavailable month; if False, skip it.
    timeout : per-request timeout in seconds.
    verbose : print progress messages (handy in notebooks).
    validate : run the Pointblank checks before saving each month.
    fail_on_missing_values : raise instead of warn when nulls are found.
    report_dir : if set, save each Pointblank report there as HTML.

    Returns
    -------
    List of Parquet paths for all months available on disk.

    Note: months that already exist on disk are skipped and not re-validated
    unless overwrite=True.
    """
    if end_year is None:
        end_year = dt.date.today().year
    if start_year > end_year:
        raise ValueError("start_year must be <= end_year")

    if verbose and not logger.handlers and not logging.getLogger().handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(logging.Formatter("%(message)s"))
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False

    paths: list[Path] = []
    with requests.Session() as session:
        for year in range(start_year, end_year + 1):
            for month in range(1, 13):
                result = download_and_convert_month(
                    year,
                    month,
                    output_dir=output_dir,
                    overwrite=overwrite,
                    timeout=timeout,
                    session=session,
                    validate=validate,
                    fail_on_missing_values=fail_on_missing_values,
                    report_dir=report_dir,
                )
                if result is None:
                    if stop_on_missing:
                        logger.info("Stopping at %d-%02d.", year, month)
                        return paths
                    continue
                paths.append(result)

    logger.info("Finished downloading data from %d through %d.", start_year, end_year)
    return paths


# --------------------------------------------------------------------------- #
# Command line
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Download IESO hourly consumption by FSA and save as Parquet."
    )
    p.add_argument("-s", "--start-year", type=int, default=2023)
    p.add_argument("-e", "--end-year", type=int, default=None,
                   help="Defaults to the current year.")
    p.add_argument("-o", "--output-dir", default=DEFAULT_OUTPUT_DIR)
    p.add_argument("--overwrite", action="store_true",
                   help="Re-download months that already exist.")
    p.add_argument("--continue-on-missing", action="store_true",
                   help="Skip unavailable months instead of stopping.")
    p.add_argument("--timeout", type=int, default=60)
    p.add_argument("--no-validate", action="store_true",
                   help="Skip the Pointblank validation checks.")
    p.add_argument("--fail-on-missing-values", action="store_true",
                   help="Treat missing values as an error instead of a warning.")
    p.add_argument("--report-dir", default=None,
                   help="Save Pointblank HTML reports to this folder.")
    p.add_argument("-q", "--quiet", action="store_true")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not args.quiet:
        logging.basicConfig(level=logging.INFO, format="%(message)s")
    try:
        download_ieso_fsa_data(
            start_year=args.start_year,
            end_year=args.end_year,
            output_dir=args.output_dir,
            overwrite=args.overwrite,
            stop_on_missing=not args.continue_on_missing,
            timeout=args.timeout,
            verbose=False,
            validate=not args.no_validate,
            fail_on_missing_values=args.fail_on_missing_values,
            report_dir=args.report_dir,
        )
    except ValidationError as exc:
        print(f"Validation failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())