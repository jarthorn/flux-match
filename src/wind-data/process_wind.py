"""Summarize one year of ECCC wind observations and write an HTML report.

    uv run --group viz python src/wind-data/process_wind.py YEAR

Reads ``data/eccc/wind/wind_observations_<year>.csv`` and writes
``output/wind-stats-<year>-<YYYYMMDD-HHMM>/`` with ``hourly.csv``, ``cells.csv``,
``duration.csv``, and ``report.html``. A cell is included only when at least 90% of
its hours were observed (7,884 of 8,760). Speeds are km/h at about 10 m. Blank hours
stay out of the averages; an explicit 0 is calm and is kept.
"""

from __future__ import annotations

import argparse
import csv
import html
import math
import os
import re
import shutil
import sys
import warnings
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import numpy as np
import plotly.graph_objects as go

from flux_match import paths
from flux_match.errors import DataError, FluxMatchError
from flux_match.grid_cell_rankings import read_grid_cells
from flux_match.io import write_csv
from flux_match.schema import HOURS_PER_YEAR
from flux_match.viz.cf_stats import (
    ALL_CELLS_COLUMN,
    ANNUAL_MEAN_COLUMN,
    BALANCING_AREA_COLUMN,
    CELL_COLUMNS,
    CELLS_CSV,
    DURATION_CSV,
    GRID_CELL_COLUMN,
    HOUR_COLUMN,
    HOURLY_CSV,
    P25_COLUMN,
    P50_COLUMN,
    P75_COLUMN,
    RANK_COLUMN,
    cells_by_balancing_area,
    mean_column,
    std_column,
)
from flux_match.viz.cf_stats_compare import (
    MONTH_NAMES,
    hours_to_day_of_year,
    month_start_day_of_year,
)

# Focus charts on this balancing area. Change this to analyse a different one.
BALANCING_AREA = "British Columbia.a"

# 90% of 8760 hours. ceil(9n/10) so the cutoff stays exact in integer arithmetic.
MIN_OBSERVED_FRACTION_NUMERATOR = 9
MIN_OBSERVED_FRACTION_DENOMINATOR = 10

SERIES_COLOR = "#1f6f8b"
SPEED_AXIS = "Wind speed (km/h, about 10 m)"
MEAN_AXIS = "Mean wind speed (km/h, about 10 m)"
STD_AXIS = "Population std (km/h, about 10 m)"
REPORT_HTML = "report.html"
FETCH_COMMAND = "uv run python src/wind-data/fetch_wind.py"

INTRO_TEMPLATE = (
    "This report summarizes hourly wind-speed observations from Environment and Climate "
    "Change Canada for {year}. One weather station represents each selected MERRA-2 map "
    "cell. Speeds are in km/h at about 10 m. A station is included when it was observed "
    "for at least 90% of the hours in the year ({minimum} of {hours}). The charts show "
    "how wind speed varies across stations in the same hour, and how it varies over the "
    "year at each station. {balancing_area} is the representative balancing area. Canada "
    "is the included stations, each with equal weight."
)

CONCLUSION_TEMPLATE = (
    "{included} of {total} stations in the observations file met the {minimum}-hour "
    "minimum in {year} and are included here. Speeds are km/h at about 10 m. "
    "{balancing_area} is the representative balancing area, and Canada is that full set "
    "of included stations, each weighted equally. Hours with no observation are omitted "
    "from the box plots and left as gaps on the line charts. The duration curves stop "
    "where the observed record runs out, short of a full year when a station was not "
    "reporting for every hour."
)

PAGE_TEMPLATE = """\
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>__TITLE__</title>
  <style>
    :root {
      --bg: #f7f6f2;
      --ink: #1a1f24;
      --muted: #4a5560;
      --rule: #d5d1c8;
      --panel: #ffffff;
      --accent: #1f6f8b;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      font-family: "Iowan Old Style", "Palatino Linotype", Palatino, Georgia, serif;
      color: var(--ink);
      background:
        radial-gradient(ellipse at top left, #ebe6dc 0%, transparent 50%),
        linear-gradient(180deg, #faf8f4 0%, var(--bg) 40%, #efece5 100%);
      line-height: 1.55;
    }
    main {
      max-width: 960px;
      margin: 0 auto;
      padding: 2.5rem 1.5rem 4rem;
    }
    h1 {
      font-size: 2rem;
      font-weight: 600;
      letter-spacing: -0.02em;
      margin: 0 0 0.75rem;
    }
    h2 {
      font-size: 1.25rem;
      font-weight: 600;
      margin: 2.25rem 0 0.75rem;
      padding-bottom: 0.35rem;
      border-bottom: 1px solid var(--rule);
    }
    h3 {
      font-size: 1.05rem;
      font-weight: 600;
      margin: 1.5rem 0 0.5rem;
    }
    .section-body {
      color: var(--muted);
      max-width: 42rem;
      margin: 0 0 1rem;
    }
    .samples {
      display: grid;
      gap: 0.85rem;
      margin: 0 0 1.5rem;
    }
    .sample {
      background: var(--panel);
      border: 1px solid var(--rule);
      border-left: 4px solid var(--accent);
      border-radius: 4px;
      padding: 0.85rem 1rem;
      box-shadow: 0 1px 0 rgba(26, 31, 36, 0.04);
    }
    .sample strong { display: block; margin-bottom: 0.45rem; }
    .sample .meta {
      display: grid;
      grid-template-columns: max-content 1fr;
      column-gap: 0.75rem;
      row-gap: 0.2rem;
      font-family: ui-sans-serif, system-ui, sans-serif;
      font-size: 0.85rem;
      color: var(--muted);
      margin: 0;
    }
    .sample .meta dt {
      font-weight: 600;
      color: var(--ink);
    }
    .sample .meta dd { margin: 0; }
    .chart {
      background: var(--panel);
      border: 1px solid var(--rule);
      border-radius: 4px;
      padding: 0.5rem 0.5rem 0.25rem;
      margin: 0 0 2rem;
      box-shadow: 0 1px 0 rgba(26, 31, 36, 0.04);
    }
  </style>
</head>
<body>
  <main>
    <h1>__TITLE__</h1>
    <h2>Introduction</h2>
    <p class="section-body">__INTRO__</p>
    <h2>Dataset</h2>
    <p>The following observations are examined in this report:</p>
    <div class="samples">
      <div class="sample">
        <strong>ECCC hourly wind observations</strong>
        __SAMPLE__
      </div>
    </div>

    <h2>Spatial variation in wind speed</h2>
    <p class="section-body">
      At a given hour, how much does wind speed differ across the stations in a balancing
      area, and across Canada? Each hour's value is the population standard deviation of
      the included stations that reported a speed in that hour. Wind speed is in km/h at
      about 10 m.
    </p>
    <h3>Distribution of standard deviations</h3>
    <p>
      The box plot summarizes those hourly standard deviations over the year. A median of
      10 km/h means that in half of the plotted hours, the standard deviation across
      stations is below 10 km/h. Hours with no observation in a scope are left out of the
      box. __BA_LABEL__ is the representative balancing area.
    </p>
    <div class="chart">__CHART_SUMMARY__</div>
    <h3>Wind-speed standard deviation in __BA_LABEL__</h3>
    <p>
      Population standard deviation of wind speed across the included stations in the
      balancing area, for each hour of the year. An hour with no observation is a gap in
      the line.
    </p>
    <div class="chart">__CHART_BA__</div>
    <h3>Wind-speed standard deviation across Canada</h3>
    <p>
      Population standard deviation of wind speed across every included station, for each
      hour of the year. An hour with no observation is a gap in the line.
    </p>
    <div class="chart">__CHART_ALL__</div>

    <h2>Level of wind speed</h2>
    <p class="section-body">
      How strong is the wind at each station over the year, in km/h at about 10 m, and
      how does that annual mean differ from station to station?
    </p>
    <p>
      The mean for each station uses only the hours that station reported. The box plot
      shows those annual means for every balancing area that still has an included
      station, and for Canada.
    </p>
    <div class="chart">__CHART_ANNUAL__</div>
    <h3>Hourly mean wind speed in __BA_LABEL__</h3>
    <p>
      Mean wind speed across the included stations in the balancing area, for each hour.
      An hour with no observation is a gap in the line.
    </p>
    <div class="chart">__CHART_MEAN_BA__</div>
    <h3>Hourly mean wind speed across Canada</h3>
    <p>
      Mean wind speed across every included station, for each hour of the year.
      An hour with no observation is a gap in the line.
    </p>
    <div class="chart">__CHART_MEAN_ALL__</div>

    <h2>Temporal variation in wind speed</h2>
    <p class="section-body">
      At a given station, how much does wind speed vary over the year?
    </p>
    <p>
      For each station, the 25th, 50th, and 75th percentiles use the hours that station
      reported. The box plot shows how those per-station quartiles spread across stations.
      The duration curves sort each station from its fastest observed hour to its slowest,
      then take the median across stations at that rank. The horizontal axis is that rank
      as a percentage of a full year, so the curve ends before 100% when the record is
      shorter than every hour. The 25, 50, and 75 percent marks are the quartile speeds
      of a typical station.
    </p>
    <div class="chart">__CHART_QUARTILES__</div>
    <h3>Median duration curve in __BA_LABEL__</h3>
    <p>
      Median across stations in the balancing area of each station's wind speed, ordered
      from its fastest observed hour to its slowest. The axis is a percentage of a full
      year.
    </p>
    <div class="chart">__CHART_DURATION_BA__</div>
    <h3>Median duration curve across Canada</h3>
    <p>
      The same duration curve, taking the median across every included station.
    </p>
    <div class="chart">__CHART_DURATION_ALL__</div>
    <h2>Conclusion</h2>
    <p class="section-body">__CONCLUSION__</p>
  </main>
</body>
</html>
"""


@dataclass(frozen=True)
class WindStats:
    """Aggregates for the included stations. None is an hour or rank with no observation."""

    year: int
    hours_in_year: int
    min_observed_hours: int
    cells_in_file: int
    balancing_area: str
    cells: tuple[str, ...]
    areas: tuple[str, ...]
    scopes: tuple[str, ...]
    hourly_std: dict[str, tuple[float | None, ...]]
    hourly_mean: dict[str, tuple[float | None, ...]]
    annual_mean: tuple[float, ...]
    p25: tuple[float, ...]
    p50: tuple[float, ...]
    p75: tuple[float, ...]
    duration: dict[str, tuple[float | None, ...]]


def min_observed_hours(hours_in_year: int) -> int:
    """Smallest observation count that is still 90% of the year. 8760 -> 7884."""
    if hours_in_year < 1:
        raise DataError(f"hours in the year must be positive, got {hours_in_year}")
    numerator = hours_in_year * MIN_OBSERVED_FRACTION_NUMERATOR
    return (numerator + MIN_OBSERVED_FRACTION_DENOMINATOR - 1) // MIN_OBSERVED_FRACTION_DENOMINATOR


def observations_path(year: int) -> Path:
    """Hourly wind observations for `year`, one column per selected grid cell."""
    return paths.DATA_DIR / "eccc" / "wind" / f"wind_observations_{year}.csv"


def output_path(year: int, now: datetime) -> Path:
    """Run directory for one observations year."""
    stamp = now.strftime(paths.TIMESTAMP_FORMAT)
    return paths.OUTPUT_DIR / f"wind-stats-{year}-{stamp}"


def normalize_year(year: int) -> int:
    """A calendar year in the range the fetch script accepts."""
    if isinstance(year, bool) or not isinstance(year, int):
        raise DataError(f"year must be an integer, got {year!r}")
    if not 1900 <= year <= 2100:
        raise DataError(f"year {year} is outside 1900..2100")
    return year


def missing_observations_error(year: int, path: Path) -> DataError:
    """Tell the caller which fetch command produces the missing file."""
    return DataError(
        f"wind observations for {year} not found at {path}. Fetch them with: {FETCH_COMMAND} {year}"
    )


def inclusion_summary(included: int, total: int, minimum: int) -> str:
    """One-line count of stations kept after the 90% cutoff."""
    pct = 100.0 * included / total
    return f"Included {included}/{total} cells ({pct:.1f}%) with at least {minimum} observed hours"


def compute_wind_stats(
    observations: Path,
    grid_path: Path,
    *,
    year: int,
    balancing_area: str,
    hours_in_year: int = HOURS_PER_YEAR,
) -> WindStats:
    """Load `observations`, drop cells below the 90% cutoff, and aggregate the rest.

    Excluded cells and hours with no speed in a scope are logged to stderr. A speed that
    is not a finite number, or is negative, fails the run. An explicit 0 is kept.
    """
    if not observations.is_file():
        raise missing_observations_error(year, observations)
    minimum = min_observed_hours(hours_in_year)
    grid_cells, grid_areas = read_grid_cells(grid_path)
    area_by_cell = dict(zip(grid_cells, grid_areas, strict=True))
    file_cells, matrix = _load_matrix(observations, hours_in_year)
    _require_known_cells(observations, grid_path, file_cells, area_by_cell)

    counts = np.isfinite(matrix).sum(axis=0)
    included_index: list[int] = []
    excluded: list[tuple[str, str, int]] = []
    file_index = {cell: index for index, cell in enumerate(file_cells)}
    for cell in grid_cells:
        column = file_index.get(cell)
        if column is None:
            continue
        count = int(counts[column])
        area = area_by_cell[cell]
        if count < minimum:
            excluded.append((cell, area, count))
        else:
            included_index.append(column)
    _log_excluded(excluded, minimum)

    included_cells = tuple(file_cells[index] for index in included_index)
    included_areas = tuple(area_by_cell[cell] for cell in included_cells)
    if balancing_area not in included_areas:
        raise DataError(
            f"{observations.name}: {balancing_area} has no cell with at least "
            f"{minimum} observed hours"
        )

    included = matrix[:, included_index]
    by_ba = cells_by_balancing_area(list(included_cells), list(included_areas))
    scopes = (*by_ba, ALL_CELLS_COLUMN)
    indices = {area: columns for area, columns in by_ba.items()}
    indices[ALL_CELLS_COLUMN] = list(range(len(included_cells)))

    hourly_std: dict[str, tuple[float | None, ...]] = {}
    hourly_mean: dict[str, tuple[float | None, ...]] = {}
    for scope in scopes:
        std, mean = _std_and_mean(included, indices[scope])
        hourly_std[scope] = _optional_floats(std)
        hourly_mean[scope] = _optional_floats(mean)
    _log_blank_hours(hourly_std, scopes)

    annual_mean, p25, p50, p75 = _cell_distributions(included)
    ordered = _ordered_speeds(included)
    duration = {
        scope: _optional_floats(_duration_curve(ordered, indices[scope])) for scope in scopes
    }
    return WindStats(
        year=year,
        hours_in_year=hours_in_year,
        min_observed_hours=minimum,
        cells_in_file=len(file_cells),
        balancing_area=balancing_area,
        cells=included_cells,
        areas=included_areas,
        scopes=scopes,
        hourly_std=hourly_std,
        hourly_mean=hourly_mean,
        annual_mean=annual_mean,
        p25=p25,
        p50=p50,
        p75=p75,
        duration=duration,
    )


def write_wind_stats(stats: WindStats, dest: Path) -> None:
    """Write the three tables and `report.html` into `dest`, replacing any previous copy."""
    html_report = render_report(stats)
    _publish_directory(
        dest,
        (
            (HOURLY_CSV, _hourly_columns(stats.scopes), _hourly_rows(stats)),
            (CELLS_CSV, CELL_COLUMNS, _cell_rows(stats)),
            (DURATION_CSV, [RANK_COLUMN, *stats.scopes], _duration_rows(stats)),
        ),
        html_report,
    )


def build(
    year: int,
    dest: Path,
    *,
    observations: Path | None = None,
    grid_path: Path | None = None,
    balancing_area: str = BALANCING_AREA,
    hours_in_year: int = HOURS_PER_YEAR,
) -> WindStats:
    """Read the year's observations and write a stats directory."""
    selected = normalize_year(year)
    source = observations if observations is not None else observations_path(selected)
    grid = grid_path if grid_path is not None else paths.CODERS_DATA_DIR / "grid_cell_info.csv"
    if not source.is_file():
        raise missing_observations_error(selected, source)
    print(f"Reading wind observations for {selected} from {source}...", flush=True)
    stats = compute_wind_stats(
        source,
        grid,
        year=selected,
        balancing_area=balancing_area,
        hours_in_year=hours_in_year,
    )
    print(
        inclusion_summary(len(stats.cells), stats.cells_in_file, stats.min_observed_hours),
        flush=True,
    )
    write_wind_stats(stats, dest)
    print(f"Wrote {dest}", flush=True)
    return stats


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("year", type=int, help="calendar year of wind_observations_<year>.csv")
    parser.add_argument(
        "--out",
        type=Path,
        help="output directory (default: output/wind-stats-YEAR-YYYYMMDD-HHMM)",
    )
    args = parser.parse_args(argv)
    try:
        year = normalize_year(args.year)
        dest = args.out or output_path(year, datetime.now())
        build(year, dest, balancing_area=BALANCING_AREA)
    except FluxMatchError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


def _load_matrix(path: Path, hours_in_year: int) -> tuple[list[str], np.ndarray]:
    """Return cell ids and a `(hours, cells)` array. Blank speeds are NaN."""
    with path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.reader(handle)
        header = next(reader, None)
        if not header or header[0].strip() != HOUR_COLUMN:
            raise DataError(f"{path.name}: first column must be {HOUR_COLUMN!r}")
        cells = [cell.strip() for cell in header[1:]]
        if not cells:
            raise DataError(f"{path.name}: no cell columns")
        if any(not cell for cell in cells):
            raise DataError(f"{path.name}: blank cell id in the header")
        if len(set(cells)) != len(cells):
            raise DataError(f"{path.name}: duplicate cell columns")
        matrix = np.empty((hours_in_year, len(cells)), dtype=np.float64)
        for expected in range(1, hours_in_year + 1):
            row = next(reader, None)
            if row is None:
                raise DataError(f"{path.name}: expected {hours_in_year} hours, got {expected - 1}")
            if not row or row[0].strip() != str(expected):
                got = row[0] if row else ""
                raise DataError(f"{path.name}: expected hour {expected}, got {got!r}")
            if len(row) != len(header):
                raise DataError(
                    f"{path.name}: hour {expected} has {len(row)} columns, expected {len(header)}"
                )
            for column, cell in enumerate(cells):
                parsed = _parse_speed(row[column + 1], path=path, hour=expected, cell=cell)
                matrix[expected - 1, column] = np.nan if parsed is None else parsed
        if next(reader, None) is not None:
            raise DataError(f"{path.name}: more than {hours_in_year} hours")
    return cells, matrix


def _parse_speed(text: str, *, path: Path, hour: int, cell: str) -> float | None:
    """A blank is missing. 0 is calm. Anything else must be a finite speed >= 0."""
    raw = text.strip()
    if raw == "":
        return None
    try:
        value = float(raw)
    except ValueError:
        raise DataError(
            f"{path.name}: hour {hour} cell {cell}: wind speed is not a number ({raw!r})"
        ) from None
    if not math.isfinite(value):
        raise DataError(
            f"{path.name}: hour {hour} cell {cell}: wind speed is not a number ({raw!r})"
        )
    if value < 0:
        raise DataError(f"{path.name}: hour {hour} cell {cell}: wind speed is negative ({raw!r})")
    return value


def _require_known_cells(
    observations: Path,
    grid_path: Path,
    file_cells: Sequence[str],
    area_by_cell: Mapping[str, str],
) -> None:
    unknown = [cell for cell in file_cells if cell not in area_by_cell]
    if not unknown:
        return
    preview = ", ".join(unknown[:10])
    extra = f" ({len(unknown)} cells)" if len(unknown) > 10 else ""
    raise DataError(f"{observations.name}: grid cell(s) not in {grid_path.name}: {preview}{extra}")


def _log_excluded(excluded: Sequence[tuple[str, str, int]], minimum: int) -> None:
    for cell, area, count in excluded:
        print(
            f"excluded cell {cell} ({area}): {count} observed hours (minimum {minimum})",
            file=sys.stderr,
            flush=True,
        )


def _log_blank_hours(
    hourly_std: Mapping[str, Sequence[float | None]],
    scopes: Sequence[str],
) -> None:
    hours = len(hourly_std[scopes[0]])
    for hour_index in range(hours):
        for scope in scopes:
            if hourly_std[scope][hour_index] is None:
                print(
                    f"hour {hour_index + 1} {scope}: no observed wind speed",
                    file=sys.stderr,
                    flush=True,
                )


def _std_and_mean(matrix: np.ndarray, indices: Sequence[int]) -> tuple[np.ndarray, np.ndarray]:
    """Population std and mean of the finite speeds in each hour. An empty hour is NaN."""
    if not indices:
        raise DataError("cannot aggregate an empty cell set")
    subset = matrix[:, list(indices)]
    valid = np.isfinite(subset)
    count = valid.sum(axis=1)
    filled = np.where(valid, subset, 0.0)
    total = filled.sum(axis=1)
    mean = np.full(subset.shape[0], np.nan, dtype=np.float64)
    np.divide(total, count, out=mean, where=count > 0)
    centered = np.where(valid, subset - mean[:, None], 0.0)
    var = np.full(subset.shape[0], np.nan, dtype=np.float64)
    np.divide((centered * centered).sum(axis=1), count, out=var, where=count > 0)
    return np.sqrt(var), mean


def _cell_distributions(
    matrix: np.ndarray,
) -> tuple[tuple[float, ...], tuple[float, ...], tuple[float, ...], tuple[float, ...]]:
    """Mean and inclusive quartiles of each column, using observed hours only."""
    means: list[float] = []
    p25: list[float] = []
    p50: list[float] = []
    p75: list[float] = []
    for column in range(matrix.shape[1]):
        observed = matrix[:, column]
        observed = observed[np.isfinite(observed)]
        if observed.size == 0:
            raise DataError("cannot summarize a cell with no observations")
        means.append(float(observed.mean()))
        # method="linear" is index q*(n-1), the same positions as statistics.quantiles
        # inclusive. An even median averages the two middle values.
        q1, q2, q3 = np.quantile(observed, [0.25, 0.5, 0.75], method="linear")
        p25.append(float(q1))
        p50.append(float(q2))
        p75.append(float(q3))
    return tuple(means), tuple(p25), tuple(p50), tuple(p75)


def _ordered_speeds(matrix: np.ndarray) -> np.ndarray:
    """Each column sorted fastest first, NaN below that column's last observation.

    The result has one row per rank from 1 through the longest included record, and
    then stops. A NaN is a cell that has fewer observations than that rank.
    """
    counts = np.isfinite(matrix).sum(axis=0)
    max_rank = int(counts.max())
    # Finite speeds sort above -inf, so the missing hours land at the slow end.
    filled = np.where(np.isfinite(matrix), matrix, -np.inf)
    descending = np.sort(filled, axis=0)[::-1]
    top = descending[:max_rank]
    return np.where(np.isfinite(top), top, np.nan)


def _duration_curve(ordered: np.ndarray, indices: Sequence[int]) -> np.ndarray:
    """Median across cells that still have an observation at that rank.

    An even count averages the two middle values, matching ``statistics.median``.
    A rank no remaining cell reaches is NaN.
    """
    if not indices:
        raise DataError("cannot aggregate an empty cell set")
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        return np.nanmedian(ordered[:, list(indices)], axis=1)


def _optional_floats(values: np.ndarray) -> tuple[float | None, ...]:
    converted: list[float | None] = []
    for value in values:
        converted.append(float(value) if np.isfinite(value) else None)
    return tuple(converted)


def _csv_value(value: float | None) -> float | str:
    if value is None:
        return ""
    return value


def _hourly_columns(scopes: Sequence[str]) -> list[str]:
    columns = [HOUR_COLUMN]
    for scope in scopes:
        columns.append(std_column(scope))
        columns.append(mean_column(scope))
    return columns


def _hourly_rows(stats: WindStats) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for index in range(stats.hours_in_year):
        row: dict[str, object] = {HOUR_COLUMN: index + 1}
        for scope in stats.scopes:
            row[std_column(scope)] = _csv_value(stats.hourly_std[scope][index])
            row[mean_column(scope)] = _csv_value(stats.hourly_mean[scope][index])
        rows.append(row)
    return rows


def _cell_rows(stats: WindStats) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for index, cell in enumerate(stats.cells):
        rows.append(
            {
                GRID_CELL_COLUMN: cell,
                BALANCING_AREA_COLUMN: stats.areas[index],
                ANNUAL_MEAN_COLUMN: stats.annual_mean[index],
                P25_COLUMN: stats.p25[index],
                P50_COLUMN: stats.p50[index],
                P75_COLUMN: stats.p75[index],
            }
        )
    return rows


def _duration_rows(stats: WindStats) -> list[dict[str, object]]:
    length = len(stats.duration[stats.scopes[0]])
    rows: list[dict[str, object]] = []
    for index in range(length):
        row: dict[str, object] = {RANK_COLUMN: index + 1}
        for scope in stats.scopes:
            row[scope] = _csv_value(stats.duration[scope][index])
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
    report_html: str,
) -> None:
    """Write `tables` and the report into a temp sibling, then replace `dest`."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.tmp")
    _remove_path(tmp)
    tmp.mkdir()
    try:
        for name, columns, rows in tables:
            write_csv(tmp / name, columns, rows)
        (tmp / REPORT_HTML).write_text(report_html, encoding="utf-8")
        _remove_path(dest)
        os.replace(tmp, dest)
    except BaseException:
        _remove_path(tmp)
        raise


def _present(values: Sequence[float | None]) -> list[float]:
    return [float(value) for value in values if value is not None]


def _box_figure(
    series: Sequence[tuple[str, Sequence[float], str]],
    x_title: str,
    *,
    left_margin: int = 160,
) -> go.Figure:
    """Horizontal boxes. `series` is top-to-bottom; Plotly draws the first trace at the bottom."""
    fig = go.Figure()
    for label, values, color in reversed(series):
        if not values:
            raise DataError(f"no observations to plot for {label}")
        fig.add_trace(
            go.Box(
                x=list(values),
                name=label,
                orientation="h",
                marker_color=color,
                line={"color": color},
                boxpoints=False,
                showlegend=False,
                hoverinfo="x",
            )
        )
    fig.update_layout(
        margin={"l": left_margin, "r": 24, "t": 16, "b": 40},
        xaxis={
            "title": x_title,
            "showgrid": True,
            "gridcolor": "#e6ebef",
            "zeroline": False,
        },
        yaxis={"automargin": True},
        plot_bgcolor="#ffffff",
        paper_bgcolor="#ffffff",
    )
    return fig


def _means_by_area(stats: WindStats) -> list[tuple[str, tuple[float, ...]]]:
    grouped: dict[str, list[float]] = {
        area: [] for area in stats.scopes if area != ALL_CELLS_COLUMN
    }
    for area, mean in zip(stats.areas, stats.annual_mean, strict=True):
        grouped[area].append(mean)
    return [(area, tuple(values)) for area, values in grouped.items()]


def _quartile_slice(
    stats: WindStats, values: Sequence[float], area: str | None
) -> tuple[float, ...]:
    if area is None:
        return tuple(values)
    return tuple(
        value for value, cell_area in zip(values, stats.areas, strict=True) if cell_area == area
    )


def make_summary_box_figure(stats: WindStats) -> go.Figure:
    """Hourly spatial standard deviations for the representative area and for Canada."""
    area = stats.balancing_area
    series = (
        (area, _present(stats.hourly_std[area]), SERIES_COLOR),
        ("All Cells", _present(stats.hourly_std[ALL_CELLS_COLUMN]), SERIES_COLOR),
    )
    return _box_figure(series, STD_AXIS, left_margin=240)


def make_annual_mean_figure(stats: WindStats) -> go.Figure:
    """Per-cell annual mean wind speed, one box per balancing area, plus Canada."""
    series = [(area, values, SERIES_COLOR) for area, values in _means_by_area(stats)]
    series.append(("Canada", stats.annual_mean, SERIES_COLOR))
    return _box_figure(series, MEAN_AXIS, left_margin=280)


def make_quartile_figure(stats: WindStats) -> go.Figure:
    """Per-cell p25, p50, and p75 for the representative area and for every included cell."""
    area = stats.balancing_area
    series: list[tuple[str, Sequence[float], str]] = []
    for scope, selector in ((area, area), ("All Cells", None)):
        for label, values in (
            ("p25", stats.p25),
            ("p50", stats.p50),
            ("p75", stats.p75),
        ):
            series.append(
                (f"{label} · {scope}", _quartile_slice(stats, values, selector), SERIES_COLOR)
            )
    return _box_figure(series, SPEED_AXIS, left_margin=280)


def _time_xaxis() -> dict[str, object]:
    return {
        "title": None,
        "tickmode": "array",
        "tickvals": month_start_day_of_year(),
        "ticktext": list(MONTH_NAMES),
        "range": [1, 365],
        "showgrid": True,
        "gridcolor": "#e6ebef",
    }


def _duration_xaxis() -> dict[str, object]:
    return {
        "title": "Percent of the year",
        "tickmode": "array",
        "tickvals": [25, 50, 75],
        "range": [0, 100],
        "showgrid": True,
        "gridcolor": "#e6ebef",
    }


def make_time_figure(
    stats: WindStats,
    values: Sequence[float | None],
    *,
    title: str,
    y_title: str,
) -> go.Figure:
    """One hourly line. A missing hour is a gap."""
    if not _present(values):
        raise DataError(f"no observations to plot: {title}")
    hours = tuple(range(1, stats.hours_in_year + 1))
    fig = go.Figure(
        data=[
            go.Scatter(
                x=hours_to_day_of_year(hours),
                y=[None if value is None else value for value in values],
                mode="lines",
                name=title,
                line={"color": SERIES_COLOR, "width": 1.4},
                connectgaps=False,
                showlegend=False,
            )
        ]
    )
    fig.update_layout(
        title={"text": title, "x": 0.01, "xanchor": "left"},
        margin={"l": 60, "r": 24, "t": 48, "b": 48},
        xaxis=_time_xaxis(),
        yaxis={"title": y_title, "showgrid": True, "gridcolor": "#e6ebef", "zeroline": False},
        plot_bgcolor="#ffffff",
        paper_bgcolor="#ffffff",
        hovermode="x unified",
    )
    return fig


def make_duration_figure(stats: WindStats, scope: str, *, title: str) -> go.Figure:
    """Median duration curve. The x-axis is rank / hours in a full year."""
    series = stats.duration[scope]
    if not _present(series):
        raise DataError(f"no observations to plot: {title}")
    ranks = range(1, len(series) + 1)
    # Rank over a full year, not over the ranks that were written. The line ends
    # short of 100% when every station is missing at least one hour.
    x = [rank / stats.hours_in_year * 100.0 for rank in ranks]
    fig = go.Figure(
        data=[
            go.Scatter(
                x=x,
                y=[None if value is None else value for value in series],
                mode="lines",
                name=title,
                line={"color": SERIES_COLOR, "width": 1.4},
                connectgaps=False,
                showlegend=False,
            )
        ]
    )
    fig.update_layout(
        title={"text": title, "x": 0.01, "xanchor": "left"},
        margin={"l": 60, "r": 24, "t": 48, "b": 48},
        xaxis=_duration_xaxis(),
        yaxis={"title": SPEED_AXIS, "showgrid": True, "gridcolor": "#e6ebef", "zeroline": False},
        plot_bgcolor="#ffffff",
        paper_bgcolor="#ffffff",
        hovermode="x unified",
    )
    return fig


def _figure_html(fig: go.Figure, *, div_id: str, height: str, include_plotlyjs: bool) -> str:
    return fig.to_html(
        include_plotlyjs="cdn" if include_plotlyjs else False,
        full_html=False,
        div_id=div_id,
        default_width="100%",
        default_height=height,
        config={"responsive": True},
    )


def _sample_html(stats: WindStats) -> str:
    return (
        '<dl class="meta">'
        f"<dt>Year:</dt><dd>{stats.year}</dd>"
        f"<dt>Included cells:</dt><dd>{len(stats.cells)} of {stats.cells_in_file}</dd>"
        f"<dt>Minimum observed hours:</dt><dd>{stats.min_observed_hours} "
        f"(90% of {stats.hours_in_year})</dd>"
        "<dt>Measurement:</dt><dd>wind speed in km/h at about 10 m</dd>"
        "</dl>"
    )


def render_report(stats: WindStats) -> str:
    """The comparison-report chart set, drawn for this single observations series."""
    if stats.balancing_area not in stats.scopes:
        raise DataError(f"{stats.balancing_area} has no included cell")
    area = stats.balancing_area
    area_count = sum(1 for scope in stats.scopes if scope != ALL_CELLS_COLUMN)
    charts = {
        "CHART_SUMMARY": _figure_html(
            make_summary_box_figure(stats),
            div_id="chart-summary",
            height="320px",
            include_plotlyjs=True,
        ),
        "CHART_BA": _figure_html(
            make_time_figure(
                stats,
                stats.hourly_std[area],
                title=f"{area} — hourly standard deviation",
                y_title=STD_AXIS,
            ),
            div_id="chart-ba",
            height="420px",
            include_plotlyjs=False,
        ),
        "CHART_ALL": _figure_html(
            make_time_figure(
                stats,
                stats.hourly_std[ALL_CELLS_COLUMN],
                title="Canada — hourly standard deviation",
                y_title=STD_AXIS,
            ),
            div_id="chart-all",
            height="420px",
            include_plotlyjs=False,
        ),
        "CHART_ANNUAL": _figure_html(
            make_annual_mean_figure(stats),
            div_id="chart-annual",
            height=f"{max(320, 36 * (area_count + 1))}px",
            include_plotlyjs=False,
        ),
        "CHART_MEAN_BA": _figure_html(
            make_time_figure(
                stats,
                stats.hourly_mean[area],
                title=f"{area} — hourly mean wind speed",
                y_title=MEAN_AXIS,
            ),
            div_id="chart-mean-ba",
            height="420px",
            include_plotlyjs=False,
        ),
        "CHART_MEAN_ALL": _figure_html(
            make_time_figure(
                stats,
                stats.hourly_mean[ALL_CELLS_COLUMN],
                title="Canada — hourly mean wind speed",
                y_title=MEAN_AXIS,
            ),
            div_id="chart-mean-all",
            height="420px",
            include_plotlyjs=False,
        ),
        "CHART_QUARTILES": _figure_html(
            make_quartile_figure(stats),
            div_id="chart-quartiles",
            height="420px",
            include_plotlyjs=False,
        ),
        "CHART_DURATION_BA": _figure_html(
            make_duration_figure(
                stats,
                area,
                title=f"{area} — median duration curve",
            ),
            div_id="chart-duration-ba",
            height="420px",
            include_plotlyjs=False,
        ),
        "CHART_DURATION_ALL": _figure_html(
            make_duration_figure(
                stats,
                ALL_CELLS_COLUMN,
                title="Canada — median duration curve",
            ),
            div_id="chart-duration-all",
            height="420px",
            include_plotlyjs=False,
        ),
    }
    text = {
        "year": stats.year,
        "minimum": stats.min_observed_hours,
        "hours": stats.hours_in_year,
        "included": len(stats.cells),
        "total": stats.cells_in_file,
        "balancing_area": area,
    }
    values = {
        "TITLE": html.escape(f"Observed wind speed, {stats.year}"),
        "INTRO": html.escape(INTRO_TEMPLATE.format(**text)),
        "SAMPLE": _sample_html(stats),
        "BA_LABEL": html.escape(area),
        "CONCLUSION": html.escape(CONCLUSION_TEMPLATE.format(**text)),
        **charts,
    }
    return re.sub(r"__([A-Z_]+)__", lambda match: values[match.group(1)], PAGE_TEMPLATE)


if __name__ == "__main__":
    sys.exit(main())
