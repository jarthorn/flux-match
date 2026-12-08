"""Aggregate one capacity-factor file into a directory of summary CSVs.

    uv run python -m flux_match.viz.cf_stats --type wind|solar [--year Y] \\
        [--wind-source coders|ninja|pyvwf]

Reads a capacity-factor CSV (one column per grid cell, one row per hour) once, then writes
``cf-stats-{type}-{year}-{source}-{YYYYMMDD-HHMM}/`` with three tables:

- ``hourly.csv``: for each hour, the population standard deviation and the equal-weighted mean
  of capacity factors across the cells in each balancing area, and across every cell. Columns
  are ``h``, then ``{area}_std`` and ``{area}_mean`` for each balancing area (alphabetical),
  then ``all_cells_std`` and ``all_cells_mean``.
- ``cells.csv``: one row per grid cell, in ``grid_cell_info.csv`` order. ``annual_mean`` is the
  mean of that cell's hourly capacity factors. ``p25``, ``p50``, and ``p75`` are the inclusive
  quartiles of those hours.
- ``duration.csv``: ``rank`` 1 is each cell's strongest hour. Each value is the median, across
  cells in that balancing area or across all cells, of the capacity factor at that rank.

A mean capacity factor is power in MW per MW of nameplate. For ``--type wind``, ``--wind-source``
chooses whether ``wind_capacity_factor_<year>.csv`` is read from CODERS (``data/coders/``),
renewables.ninja (``data/ninja/``), or PyVWF (``data/pyvwf/``). Solar always comes from CODERS.
"""

from __future__ import annotations

import argparse
import csv
import os
import shutil
import statistics
import sys
from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path

import numpy as np

from flux_match import paths
from flux_match.errors import DataError, FluxMatchError
from flux_match.grid_cell_rankings import (
    _check_cells,
    _header_cells,
    iter_hourly_capacity_factors,
    read_grid_cells,
)
from flux_match.io import write_csv
from flux_match.schema import HOURS_PER_YEAR

GENERATION_TYPES = ("wind", "solar")
WIND_SOURCES = ("coders", "ninja", "pyvwf")
DEFAULT_YEAR = 2021
HOUR_COLUMN = "h"
RANK_COLUMN = "rank"
ALL_CELLS_COLUMN = "all_cells"
GRID_CELL_COLUMN = "grid_cell"
BALANCING_AREA_COLUMN = "balancing_area"
ANNUAL_MEAN_COLUMN = "annual_mean"
P25_COLUMN = "p25"
P50_COLUMN = "p50"
P75_COLUMN = "p75"
STD_SUFFIX = "_std"
MEAN_SUFFIX = "_mean"
HOURLY_CSV = "hourly.csv"
CELLS_CSV = "cells.csv"
DURATION_CSV = "duration.csv"

CELL_COLUMNS = (
    GRID_CELL_COLUMN,
    BALANCING_AREA_COLUMN,
    ANNUAL_MEAN_COLUMN,
    P25_COLUMN,
    P50_COLUMN,
    P75_COLUMN,
)


def std_column(scope: str) -> str:
    """Hourly-table column for the population standard deviation of `scope`."""
    return f"{scope}{STD_SUFFIX}"


def mean_column(scope: str) -> str:
    """Hourly-table column for the equal-weighted mean of `scope`."""
    return f"{scope}{MEAN_SUFFIX}"


def capacity_factor_path(generation_type: str, year: int, wind_source: str = "coders") -> Path:
    """Path to the hourly capacity-factor CSV for `generation_type` and `year`.

    Solar always comes from CODERS. Wind comes from CODERS, renewables.ninja, or PyVWF
    according to `wind_source`.
    """
    if wind_source not in WIND_SOURCES:
        raise ValueError(f"wind_source must be one of {list(WIND_SOURCES)}, got {wind_source!r}")
    if generation_type == "wind" and wind_source == "ninja":
        directory = paths.NINJA_DATA_DIR
    elif generation_type == "wind" and wind_source == "pyvwf":
        directory = paths.PYVWF_DATA_DIR
    else:
        directory = paths.CODERS_DATA_DIR
    return directory / f"{generation_type}_capacity_factor_{year}.csv"


def output_path(
    generation_type: str, year: int, now: datetime, wind_source: str = "coders"
) -> Path:
    """Default output directory.

    Solar always uses `coders` in the name regardless of `wind_source`.
    """
    source = "coders" if generation_type == "solar" else wind_source
    if source not in WIND_SOURCES:
        raise ValueError(f"wind_source must be one of {list(WIND_SOURCES)}, got {source!r}")
    return paths.OUTPUT_DIR / (
        f"cf-stats-{generation_type}-{year}-{source}-{now.strftime(paths.TIMESTAMP_FORMAT)}"
    )


def population_std(values: Sequence[float]) -> float:
    """Population standard deviation (ddof=0). One value yields 0.0; empty is an error."""
    if not values:
        raise DataError("cannot compute standard deviation of an empty cell set")
    return statistics.pstdev(values)


def cells_by_balancing_area(cells: Sequence[str], areas: Sequence[str]) -> dict[str, list[int]]:
    """Map each balancing area to indices into `cells`, keyed in alphabetical BA order."""
    if len(cells) != len(areas):
        raise DataError(f"grid_cell_info: {len(cells)} grid cells but {len(areas)} balancing areas")
    grouped: dict[str, list[int]] = defaultdict(list)
    for index, area in enumerate(areas):
        grouped[area].append(index)
    return {ba: grouped[ba] for ba in sorted(grouped)}


def require_matching_cells(cf_path: Path, grid_cells: Sequence[str]) -> None:
    """Hard-fail if the capacity-factor header and grid_cell_info disagree on cell ids."""
    if not cf_path.is_file():
        raise DataError(f"Input file not found: {cf_path}")
    with cf_path.open(newline="") as f:
        header = next(csv.reader(f), None)
    cf_cells = _header_cells(header, cf_path.name)
    _check_cells(cf_path.name, cf_cells, grid_cells)


def load_capacity_factor_matrix(
    cf_path: Path,
    cells: Sequence[str],
    hours_in_year: int,
) -> np.ndarray:
    """Return capacity factors as a float64 array of shape ``(hours, cells)``."""
    matrix = np.empty((hours_in_year, len(cells)), dtype=np.float64)
    for index, values in enumerate(
        iter_hourly_capacity_factors(cf_path, cells, hours_in_year=hours_in_year)
    ):
        matrix[index] = values
    return matrix


def _require_cells(indices: Sequence[int], scope: str) -> None:
    if not indices:
        raise DataError(f"cannot aggregate an empty cell set ({scope})")


def _std_and_mean(
    matrix: np.ndarray, indices: Sequence[int], scope: str
) -> tuple[np.ndarray, np.ndarray]:
    """Population std and equal-weighted mean across `indices` for each hour."""
    _require_cells(indices, scope)
    subset = matrix[:, list(indices)]
    return subset.std(axis=1, ddof=0), subset.mean(axis=1)


def _duration_curve(ordered: np.ndarray, indices: Sequence[int], scope: str) -> np.ndarray:
    """Median across cells of each cell's capacity factor at that strength rank.

    `ordered` is hours-by-cells, strongest hour first. An even cell count averages the two
    middle values, matching `statistics.median`.
    """
    _require_cells(indices, scope)
    return np.median(ordered[:, list(indices)], axis=1)


def _scope_names(ba_names: Sequence[str]) -> tuple[str, ...]:
    return (*ba_names, ALL_CELLS_COLUMN)


def _hourly_columns(scopes: Sequence[str]) -> list[str]:
    columns = [HOUR_COLUMN]
    for scope in scopes:
        columns.append(std_column(scope))
        columns.append(mean_column(scope))
    return columns


def _hourly_rows(
    std_by_scope: Mapping[str, np.ndarray],
    mean_by_scope: Mapping[str, np.ndarray],
    scopes: Sequence[str],
) -> list[dict[str, object]]:
    hours = len(std_by_scope[scopes[0]])
    rows: list[dict[str, object]] = []
    for index in range(hours):
        row: dict[str, object] = {HOUR_COLUMN: index + 1}
        for scope in scopes:
            row[std_column(scope)] = float(std_by_scope[scope][index])
            row[mean_column(scope)] = float(mean_by_scope[scope][index])
        rows.append(row)
    return rows


def _cell_rows(
    cells: Sequence[str],
    areas: Sequence[str],
    annual_mean: np.ndarray,
    quartiles: np.ndarray,
) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for index, cell in enumerate(cells):
        rows.append(
            {
                GRID_CELL_COLUMN: cell,
                BALANCING_AREA_COLUMN: areas[index],
                ANNUAL_MEAN_COLUMN: float(annual_mean[index]),
                P25_COLUMN: float(quartiles[0, index]),
                P50_COLUMN: float(quartiles[1, index]),
                P75_COLUMN: float(quartiles[2, index]),
            }
        )
    return rows


def _duration_rows(
    curves: Mapping[str, np.ndarray], scopes: Sequence[str]
) -> list[dict[str, object]]:
    count = len(curves[scopes[0]])
    rows: list[dict[str, object]] = []
    for index in range(count):
        row: dict[str, object] = {RANK_COLUMN: index + 1}
        for scope in scopes:
            row[scope] = float(curves[scope][index])
        rows.append(row)
    return rows


def _remove_path(path: Path) -> None:
    if not path.exists():
        return
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink()


def _publish_directory(
    dest: Path,
    tables: Sequence[tuple[str, Sequence[str], Sequence[Mapping[str, object]]]],
) -> None:
    """Write `tables` into a temp sibling, then replace `dest` with that directory."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.tmp")
    _remove_path(tmp)
    tmp.mkdir()
    try:
        for name, columns, rows in tables:
            write_csv(tmp / name, columns, rows)
        _remove_path(dest)
        os.replace(tmp, dest)
    except BaseException:
        _remove_path(tmp)
        raise


def write_cf_stats(
    cf_path: Path,
    grid_path: Path,
    dest: Path,
    *,
    hours_in_year: int = HOURS_PER_YEAR,
) -> None:
    """Write hourly, per-cell, and duration summaries for `cf_path` under `dest`."""
    cells, areas = read_grid_cells(grid_path)
    require_matching_cells(cf_path, cells)
    matrix = load_capacity_factor_matrix(cf_path, cells, hours_in_year)
    by_ba = cells_by_balancing_area(cells, areas)
    scopes = _scope_names(list(by_ba))
    indices = {ba: idxs for ba, idxs in by_ba.items()}
    indices[ALL_CELLS_COLUMN] = list(range(len(cells)))

    std_by_scope: dict[str, np.ndarray] = {}
    mean_by_scope: dict[str, np.ndarray] = {}
    for scope in scopes:
        std_by_scope[scope], mean_by_scope[scope] = _std_and_mean(matrix, indices[scope], scope)

    annual_mean = matrix.mean(axis=0)
    # method="linear" is index q*(n-1), the same positions as statistics.quantiles inclusive.
    quartiles = np.quantile(matrix, [0.25, 0.5, 0.75], axis=0, method="linear")
    ordered = np.sort(matrix, axis=0)[::-1]
    curves = {scope: _duration_curve(ordered, indices[scope], scope) for scope in scopes}

    _publish_directory(
        dest,
        (
            (
                HOURLY_CSV,
                _hourly_columns(scopes),
                _hourly_rows(std_by_scope, mean_by_scope, scopes),
            ),
            (CELLS_CSV, CELL_COLUMNS, _cell_rows(cells, areas, annual_mean, quartiles)),
            (DURATION_CSV, [RANK_COLUMN, *scopes], _duration_rows(curves, scopes)),
        ),
    )


def build(
    generation_type: str,
    year: int,
    dest: Path,
    wind_source: str = "coders",
) -> None:
    if generation_type not in GENERATION_TYPES:
        raise ValueError(f"generation_type must be one of {list(GENERATION_TYPES)}")
    cf_path = capacity_factor_path(generation_type, year, wind_source)
    grid_path = paths.CODERS_DATA_DIR / "grid_cell_info.csv"
    print(f"Reading {generation_type} capacity factors for {year} from {cf_path}...")
    write_cf_stats(cf_path, grid_path, dest)
    print(f"Wrote {dest}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--type", dest="generation_type", required=True, choices=GENERATION_TYPES)
    parser.add_argument(
        "--year", type=int, default=DEFAULT_YEAR, help="capacity-factor year (default: %(default)s)"
    )
    parser.add_argument(
        "--wind-source",
        choices=WIND_SOURCES,
        default="coders",
        help="for --type wind: which data folder supplies wind_capacity_factor_<year>.csv "
        "(default: %(default)s)",
    )
    parser.add_argument("--out", type=Path, help="output directory (default: under output/)")
    args = parser.parse_args(argv)
    try:
        dest = args.out or output_path(
            args.generation_type, args.year, datetime.now(), wind_source=args.wind_source
        )
        build(args.generation_type, args.year, dest, wind_source=args.wind_source)
    except FluxMatchError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
