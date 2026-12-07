from pathlib import Path
import pandas as pd

# <project root>/src/<subfolder>/this_script.py
#   parents[0] = <subfolder>
#   parents[1] = src
#   parents[2] = <project root>
PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DATA_DIR = PROJECT_ROOT / "data" / "merged"


def read_parquet_range(
    start_year: int,
    start_month: int,
    end_year: int,
    end_month: int,
    data_dir: str | Path = DEFAULT_DATA_DIR,
) -> pd.DataFrame:
    """
    Read a range of monthly Parquet files into one DataFrame.

    Parameters
    ----------
    start_year : int
    start_month : int
    end_year : int
    end_month : int
    data_dir : str or Path
        Directory containing the monthly Parquet files.
        Defaults to <project root>/data/merged.

    Example
    -------
    read_parquet_range(2023, 1, 2023, 3, "data/raw")
    """

    data_dir = Path(data_dir)
    dataframes = []

    for year in range(start_year, end_year + 1):
        first_month = start_month if year == start_year else 1
        last_month = end_month if year == end_year else 12

        for month in range(first_month, last_month + 1):
            year_month = f"{year}-{month:02d}"
            parquet_path = data_dir / f"{year_month}-merged.parquet"

            if not parquet_path.exists():
                raise FileNotFoundError(
                    f"Parquet file not found: {parquet_path}"
                )

            print(f"Reading {year_month}...")
            df = pd.read_parquet(parquet_path)
            dataframes.append(df)

    return pd.concat(dataframes, ignore_index=True)