"""
Merge monthly electricity and temperature Parquet files (with an Ontario
public-holiday flag) and save one merged file per month.

Use from another script:
    from merge_parquet import read_parquet_range
    read_parquet_range(2023, 1, 2023, 12)

Use from the command line:
    uv run merge_parquet.py --start 2023-01 --end 2023-12
    uv run merge_parquet.py --start 2023-01 --end 2023-12 --raw-dir path/to/raw

Expected layout (relative to the temp_electricity project folder):
    temp_electricity/data/raw/      <- input files (YYYYMM.parquet, YYYY-MM-temp.parquet)
    temp_electricity/data/merged/   <- output files (YYYY-MM-merged.parquet)
"""

import argparse
from pathlib import Path
from typing import List, Optional, Union

import pandas as pd
import requests

PROJECT_NAME = "temp_electricity"
PathLike = Union[str, Path]
# IESO hours are usually 1-24 (hour ending), while time_est.hour is 0-23.
# Set to 1 if the electricity "hour" column runs 1-24, or 0 if it runs 0-23.
HOUR_OFFSET = 1


# ---------------------------------------------------------
# Paths
# ---------------------------------------------------------
def find_project_root() -> Path:
    """
    Locate the main project folder (temp_electricity).

    Walks up from this file's location looking for a folder named
    `temp_electricity`. If none is found (e.g. the repo was cloned under a
    different name), falls back to two levels above src/reading_cleaning,
    which is the project root given this file's expected location:
    temp_electricity/src/reading_cleaning/merge_parquet.py
    """
    here = Path(__file__).resolve()
    for parent in here.parents:
        if parent.name == PROJECT_NAME:
            return parent
    return here.parents[2]


PROJECT_ROOT = find_project_root()
DEFAULT_RAW_DIR = PROJECT_ROOT / "data" / "raw"
DEFAULT_MERGED_DIR = PROJECT_ROOT / "data" / "merged"


# ---------------------------------------------------------
# Public holidays
# ---------------------------------------------------------
def get_ontario_holidays(start_year: int, end_year: int) -> pd.DataFrame:
    """
    Retrieve Ontario public holidays from the Canada Holidays API
    for the requested range of years.
    """
    holidays = []

    for year in range(start_year, end_year + 1):
        url = "https://canada-holidays.ca/api/v1/provinces/ON"

        response = requests.get(url, params={"year": year}, timeout=30)
        response.raise_for_status()

        data = response.json()
        province = data.get("province", data)

        for holiday in province["holidays"]:
            holidays.append({
                "DATE": pd.Timestamp(holiday["date"]),
                "HOLIDAY": holiday["nameEn"],
            })

    return pd.DataFrame(holidays).drop_duplicates(subset=["DATE", "HOLIDAY"])


# ---------------------------------------------------------
# Main merge function
# ---------------------------------------------------------
def read_parquet_range(
    start_year: int,
    start_month: int,
    end_year: int,
    end_month: int,
    raw_dir: Optional[PathLike] = None,
    merged_dir: Optional[PathLike] = None,
) -> List[Path]:
    """
    Read monthly electricity and temperature Parquet files, merge them,
    and save each month separately.

    Args:
        start_year, start_month: first month to process (inclusive).
        end_year, end_month: last month to process (inclusive).
        raw_dir: folder containing the input files.
            Defaults to <temp_electricity>/data/raw.
        merged_dir: folder to write merged files to.
            Defaults to <temp_electricity>/data/merged.

    Returns:
        List of paths to the merged files that were written.

    Example:
        read_parquet_range(2023, 1, 2023, 12)

    Saves:
        data/merged/2023-01-merged.parquet
        data/merged/2023-02-merged.parquet
        ...
    """
    raw_dir = Path(raw_dir) if raw_dir else DEFAULT_RAW_DIR
    merged_dir = Path(merged_dir) if merged_dir else DEFAULT_MERGED_DIR

    # Create output directory if it doesn't exist
    merged_dir.mkdir(parents=True, exist_ok=True)

    # Generate public holidays for the requested years
    holidays_df = get_ontario_holidays(start_year, end_year)
    holiday_dates = set(holidays_df["DATE"])

    output_paths: List[Path] = []

    for year in range(start_year, end_year + 1):
        first_month = start_month if year == start_year else 1
        last_month = end_month if year == end_year else 12

        for month in range(first_month, last_month + 1):
            year_month = f"{year}{month:02d}"
            year_month_temp = f"{year}-{month:02d}-temp"
            year_month_merged = f"{year}-{month:02d}-merged"

            # Input file paths
            parquet_path = raw_dir / f"{year_month}.parquet"
            temperature_path = raw_dir / f"{year_month_temp}.parquet"

            # Check that both input files exist
            if not parquet_path.exists():
                raise FileNotFoundError(
                    f"Electricity Parquet file not found: {parquet_path}"
                )
            if not temperature_path.exists():
                raise FileNotFoundError(
                    f"Temperature Parquet file not found: {temperature_path}"
                )

            print(f"Processing {year_month}...")

            # Read electricity data
            df = pd.read_parquet(parquet_path)
            df.columns = df.columns.str.lower()

            # Cleaning
            df["date"] = pd.to_datetime(df["date"])
            df = df[df["fsa"].str.len() == 3]

            # Add public holiday indicator
            df["is_public_holiday"] = (
                df["date"].dt.normalize()
                .isin(holiday_dates)
                .astype("int8")
            )

            # Read temperature data
            temp_df = pd.read_parquet(temperature_path)
            temp_df.columns = temp_df.columns.str.lower()
            temp_df["time_est"] = pd.to_datetime(temp_df["time_est"])
            temp_df["date"] = temp_df["time_est"].dt.normalize()
            temp_df["hour"] = temp_df["time_est"].dt.hour + HOUR_OFFSET
            temp_df = temp_df[["fsa", "date", "hour", "temp_c"]]

            # Merge temperature into electricity data
            merged_df = df.merge(
                temp_df,
                on=["fsa", "date", "hour"],
                how="left",
                suffixes=("", "_temp"),
            )

            # Save the merged monthly dataframe
            output_path = merged_dir / f"{year_month_merged}.parquet"
            merged_df.to_parquet(output_path, index=False)
            output_paths.append(output_path)

            print(f"Saved {output_path}")

    return output_paths


# ---------------------------------------------------------
# Command line interface
# ---------------------------------------------------------
def _parse_year_month(value: str) -> tuple:
    """Parse 'YYYY-MM' into (year, month)."""
    try:
        year_str, month_str = value.split("-")
        year, month = int(year_str), int(month_str)
        if not 1 <= month <= 12:
            raise ValueError
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"'{value}' is not a valid month. Use YYYY-MM, e.g. 2023-01."
        )
    return year, month


def main(argv: Optional[List[str]] = None) -> None:
    parser = argparse.ArgumentParser(
        description="Merge monthly electricity and temperature Parquet files."
    )
    parser.add_argument(
        "--start", type=_parse_year_month, default=(2022, 1),
        help="First month to process, as YYYY-MM (default: 2022-01).",
    )
    parser.add_argument(
        "--end", type=_parse_year_month, default=(2026, 12),
        help="Last month to process, as YYYY-MM (default: 2026-12).",
    )
    parser.add_argument(
        "--raw-dir", type=Path, default=None,
        help=f"Input folder (default: {DEFAULT_RAW_DIR}).",
    )
    parser.add_argument(
        "--merged-dir", type=Path, default=None,
        help=f"Output folder (default: {DEFAULT_MERGED_DIR}).",
    )
    args = parser.parse_args(argv)

    read_parquet_range(
        args.start[0], args.start[1],
        args.end[0], args.end[1],
        raw_dir=args.raw_dir,
        merged_dir=args.merged_dir,
    )


if __name__ == "__main__":
    main()