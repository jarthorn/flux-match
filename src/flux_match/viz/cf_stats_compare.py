"""Compare two cf-stats directories and write a standalone HTML report.

    uv run --group viz python -m flux_match.viz.cf_stats_compare SAMPLE_A SAMPLE_B

Each argument is a directory written by ``cf_stats`` (``hourly.csv``, ``cells.csv``, and
``duration.csv``). The report overlays Sample A and Sample B: hourly spatial standard deviation,
level of generation, and the distribution of output over time. Directory names must match
``cf-stats-{type}-{year}-{source}-{YYYYMMDD-HHMM}``.
"""

from __future__ import annotations

import argparse
import csv
import math
import re
import statistics
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import plotly.graph_objects as go

from flux_match import paths
from flux_match.errors import DataError, FluxMatchError
from flux_match.schema import HOURS_PER_YEAR
from flux_match.viz.cf_stats import (
    ALL_CELLS_COLUMN,
    ANNUAL_MEAN_COLUMN,
    BALANCING_AREA_COLUMN,
    CELL_COLUMNS,
    CELLS_CSV,
    DURATION_CSV,
    GENERATION_TYPES,
    GRID_CELL_COLUMN,
    HOUR_COLUMN,
    HOURLY_CSV,
    P25_COLUMN,
    P50_COLUMN,
    P75_COLUMN,
    RANK_COLUMN,
    WIND_SOURCES,
    mean_column,
    std_column,
)

# Focus columns for this report; change here to analyse a different balancing area.
BALANCING_AREA = "British Columbia.a"

HOURS_PER_DAY = 24
SOURCE_DISPLAY = {"coders": "CODERS", "ninja": "renewables.ninja", "pyvwf": "PyVWF"}
SAMPLE_COLORS = {"A": "#1f6f8b", "B": "#c45c26"}

# Non-leap year (cf-stats years are 8760 hours with Feb 29 dropped).
MONTH_NAMES = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
DAYS_IN_MONTH = (31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)
assert sum(DAYS_IN_MONTH) * HOURS_PER_DAY == HOURS_PER_YEAR

FILENAME_RE = re.compile(
    r"^cf-stats-(?P<generation_type>wind|solar)-(?P<year>\d{4})-"
    f"(?P<source>{'|'.join(WIND_SOURCES)})-"
    r"(?P<timestamp>\d{8}-\d{4})$"
)

INTRO_TEMPLATE = (
    "This report compares capacity factor data across two datasets. Each source dataset contains "
    "the hourly capacity factor for a single variable renewable energy source (wind or solar) "
    "for each MERRA-2 map cell across the Canadian provinces. We examine the standard "
    "deviation across a region's map cells for each hour. For both wind and solar power, we should "
    "expect to see periods of high variation as insolation and wind patterns move across the area. "
    "We examine the standard deviation across both a single province (British Columbia), and "
    "across all Canadian provinces. We also compare the level of generation and how output is "
    "distributed over the year."
)

CONCLUSION_TEMPLATE = (
    "Summarize the main differences between Sample A and Sample B here. Note patterns in "
    "the standard-deviation charts, the level-of-generation charts, and the distribution "
    "charts for {balancing_area} and all cells."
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
      --accent-a: #1f6f8b;
      --accent-b: #c45c26;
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
    .lede {
      font-size: 1.1rem;
      color: var(--muted);
      max-width: 42rem;
      margin: 0 0 1.5rem;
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
      border-left-width: 4px;
      border-radius: 4px;
      padding: 0.85rem 1rem;
      box-shadow: 0 1px 0 rgba(26, 31, 36, 0.04);
    }
    .sample.a { border-left-color: var(--accent-a); }
    .sample.b { border-left-color: var(--accent-b); }
    .sample strong { display: block; margin-bottom: 0.45rem; }
    .sample .meta {
      font-family: ui-sans-serif, system-ui, sans-serif;
      font-size: 0.85rem;
      color: var(--muted);
      margin: 0;
    }
    .sample .meta dt {
      display: inline;
      font-weight: 600;
      color: var(--ink);
    }
    .sample .meta dd {
      display: inline;
      margin: 0 1.25rem 0 0.35rem;
    }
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
    <h2>Datasets</h2>
    <p>
       The following datasets are examined in this report:
    </p>
    <div class="samples">
      <div class="sample a">
        <strong>Sample A</strong>
        __SAMPLE_A__
      </div>
      <div class="sample b">
        <strong>Sample B</strong>
        __SAMPLE_B__
      </div>
    </div>

    <h2>Spatial Variation in Capacity Factor</h2>
    <p class="section-body">
       The charts in this section answer the question: At any given hour, how much variation in capacity factor can we expect across the country or balancing area?
    </p>
    <h3>Distribution of standard deviations</h3>
    <p>
       For each hour of the year, the standard deviation of capacity factor across all cells in each balancing area and across all cells in Canada were calculated. The following box plot shows the distribution of those standard deviations over the year. For example, a median of 0.3 means that in half of the hours of the year, the standard deviation of capacity factor is less than 0.3. __BA_LABEL__ is shown as a representative balancing area.
    </p>
    <div class="chart">__CHART_SUMMARY__</div>
    <h3>Capacity factor standard deviation in __BA_LABEL__</h3>
    <p>
       Using the same data as the previous chart, this chart shows the standard deviation of the capacity factor across cells in a single balancing area, per hour of the year. __BA_LABEL__ is chosen here because it is a large geographical area where we should expect variation in wind patterns across the province in any given hour, from the windy coast to the interior where there is much less wind.
    </p>
    <div class="chart">__CHART_BA__</div>
    <h3>Capacity factor standard deviation across Canada</h3>
    <p>
       As a reference, this chart shows the standard deviation of the capacity factor across all of
       Canada for each hour of the year. We should see high variation in most hours for wind
       capacity factor, and high variation during daylight hours for solar capacity factor.
    </p>
    <div class="chart">__CHART_ALL__</div>

    <h2>Level of generation</h2>
    <p class="section-body">
       The charts in this section answer the question: How much power should we expect each cell to generate over the course of the year, and what is the variation in annual power generation across cells?
    </p>
    <p>
       We first calculated the mean capacity factor for each cell over the year. If we multiply this value by 8760 hours per year, we get the expected annual power generation for that cell. The following box plot shows the distribution of these annualized means across all cells in __BA_LABEL__ and across all cells in Canada.
    </p>
    <div class="chart">__CHART_ANNUAL__</div>
    <h3>Hourly mean capacity factor in __BA_LABEL__</h3>
    <p>
       Mean capacity factor across cells in the balancing area, for each hour of the year.
    </p>
    <div class="chart">__CHART_MEAN_BA__</div>
    <h3>Hourly mean capacity factor across Canada</h3>
    <p>
       Mean capacity factor across every cell, for each hour of the year.
    </p>
    <div class="chart">__CHART_MEAN_ALL__</div>

    <h2>Temporal Variation in Capacity Factor</h2>
    <p class="section-body">
       The charts in this section answer the question: For any given cell, how much variation in capacity factor can we expect over the course of the year?
    </p>
    <p>
       For each cell, the 25th, 50th, and 75th percentile of its hourly capacity factors are taken over the year. The box plot shows how those per-cell quartiles spread across cells. The duration curves sort each cell from its strongest hour to its weakest, then take the median across cells at each rank. The 25, 50, and 75 percent marks are the quartile outputs of a typical cell.
    </p>
    <div class="chart">__CHART_QUARTILES__</div>
    <h3>Median duration curve in __BA_LABEL__</h3>
    <p>
       Median across cells in the balancing area of each cell's capacity factor, ordered from its
       strongest hour to its weakest.
    </p>
    <div class="chart">__CHART_DURATION_BA__</div>
    <h3>Median duration curve across Canada</h3>
    <p>
       The same duration curve, taking the median across every cell.
    </p>
    <div class="chart">__CHART_DURATION_ALL__</div>
    <h2>Conclusion</h2>
    <p class="section-body">__CONCLUSION__</p>
  </main>
</body>
</html>
"""


@dataclass(frozen=True)
class SampleMeta:
    path: Path
    generation_type: str
    year: int
    source: str
    timestamp: str

    @property
    def source_label(self) -> str:
        return SOURCE_DISPLAY[self.source]

    def meta_list_html(self) -> str:
        return (
            '<dl class="meta">'
            f"<dt>Generation type:</dt><dd>{self.generation_type}</dd>"
            f"<dt>Year:</dt><dd>{self.year}</dd>"
            f"<dt>Data source:</dt><dd>{self.source_label}</dd>"
            "</dl>"
        )


@dataclass(frozen=True)
class SampleSeries:
    meta: SampleMeta
    hours: tuple[int, ...]
    balancing_area: tuple[float, ...]
    all_cells: tuple[float, ...]
    balancing_area_mean: tuple[float, ...]
    all_cells_mean: tuple[float, ...]
    annual_mean_ba: tuple[float, ...]
    annual_mean_all: tuple[float, ...]
    annual_means_by_area: tuple[tuple[str, tuple[float, ...]], ...]
    p25_ba: tuple[float, ...]
    p50_ba: tuple[float, ...]
    p75_ba: tuple[float, ...]
    p25_all: tuple[float, ...]
    p50_all: tuple[float, ...]
    p75_all: tuple[float, ...]
    duration_ba: tuple[float, ...]
    duration_all: tuple[float, ...]


def month_start_day_of_year() -> list[int]:
    """1-based day of year on which each month starts."""
    starts = [1]
    day = 1
    for days in DAYS_IN_MONTH[:-1]:
        day += days
        starts.append(day)
    return starts


def parse_cf_stats_filename(path: Path) -> SampleMeta:
    """Parse metadata from a cf-stats directory name; hard-fail on mismatch."""
    match = FILENAME_RE.match(path.stem)
    if not match:
        raise DataError(
            f"name does not match cf-stats-{{type}}-{{year}}-{{source}}-{{YYYYMMDD-HHMM}}: "
            f"{path.name}"
        )
    generation_type = match.group("generation_type")
    source = match.group("source")
    if generation_type not in GENERATION_TYPES:
        raise DataError(f"unknown generation type in name: {generation_type!r}")
    if source not in WIND_SOURCES:
        raise DataError(f"unknown data source in name: {source!r}")
    return SampleMeta(
        path=path,
        generation_type=generation_type,
        year=int(match.group("year")),
        source=source,
        timestamp=match.group("timestamp"),
    )


def _parse_float(value: str, *, path: Path, where: str, column: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError) as e:
        raise DataError(f"{path.name}: {where} column {column!r}: not a number ({value!r})") from e
    if not math.isfinite(number):
        raise DataError(f"{path.name}: {where} column {column!r}: non-finite value ({value!r})")
    return number


def _read_table(directory: Path, name: str) -> tuple[Path, list[str], list[dict[str, str]]]:
    path = directory / name
    if not path.is_file():
        raise DataError(f"{directory.name}: missing {name}")
    with path.open(newline="") as f:
        reader = csv.DictReader(f)
        if reader.fieldnames is None:
            raise DataError(f"{path.name}: missing header row")
        return path, list(reader.fieldnames), list(reader)


def _require_columns(path: Path, fieldnames: Sequence[str], required: Sequence[str]) -> None:
    missing = [column for column in required if column not in fieldnames]
    if missing:
        raise DataError(f"{path.name}: missing column(s): {', '.join(missing)}")


def _load_indexed(
    directory: Path,
    filename: str,
    index_column: str,
    value_columns: Sequence[str],
    *,
    expected_rows: int,
    index_noun: str,
) -> dict[str, tuple[float, ...]]:
    """Load columns from a 1..N index CSV, hard-failing on a gap or a bad length."""
    path, fieldnames, rows = _read_table(directory, filename)
    _require_columns(path, fieldnames, (index_column, *value_columns))
    parsed: dict[str, list[float]] = {column: [] for column in value_columns}
    for offset, row in enumerate(rows):
        line = offset + 2
        try:
            index = int(row[index_column])
        except (KeyError, TypeError, ValueError) as e:
            raise DataError(f"{path.name}: line {line}: invalid {index_noun}") from e
        expected = offset + 1
        if index != expected:
            raise DataError(
                f"{path.name}: expected {index_noun} {expected}, got {index} at line {line}"
            )
        where = f"{index_noun} {index}"
        for column in value_columns:
            parsed[column].append(_parse_float(row[column], path=path, where=where, column=column))
    if len(rows) != expected_rows:
        raise DataError(f"{path.name}: expected {expected_rows} {index_noun}s, got {len(rows)}")
    return {column: tuple(values) for column, values in parsed.items()}


def _load_cells(directory: Path, balancing_area: str) -> tuple[tuple[float, ...], ...]:
    """Return per-cell annual means and quartiles, plus annual means grouped by balancing area."""
    path, fieldnames, rows = _read_table(directory, CELLS_CSV)
    _require_columns(path, fieldnames, CELL_COLUMNS)
    seen: set[str] = set()
    annual_ba: list[float] = []
    annual_all: list[float] = []
    annual_by_area: dict[str, list[float]] = {}
    quartiles_ba: dict[str, list[float]] = {P25_COLUMN: [], P50_COLUMN: [], P75_COLUMN: []}
    quartiles_all: dict[str, list[float]] = {P25_COLUMN: [], P50_COLUMN: [], P75_COLUMN: []}
    for offset, row in enumerate(rows):
        line = offset + 2
        cell = (row[GRID_CELL_COLUMN] or "").strip()
        area = (row[BALANCING_AREA_COLUMN] or "").strip()
        if not cell:
            raise DataError(f"{path.name}: line {line}: blank grid_cell")
        if not area:
            raise DataError(f"{path.name}: line {line}: blank balancing_area")
        if cell in seen:
            raise DataError(f"{path.name}: duplicate grid cell {cell}")
        seen.add(cell)
        where = f"line {line}"
        annual = _parse_float(
            row[ANNUAL_MEAN_COLUMN], path=path, where=where, column=ANNUAL_MEAN_COLUMN
        )
        values = {
            column: _parse_float(row[column], path=path, where=where, column=column)
            for column in (P25_COLUMN, P50_COLUMN, P75_COLUMN)
        }
        annual_all.append(annual)
        annual_by_area.setdefault(area, []).append(annual)
        for column, number in values.items():
            quartiles_all[column].append(number)
        if area == balancing_area:
            annual_ba.append(annual)
            for column, number in values.items():
                quartiles_ba[column].append(number)
    if not annual_all:
        raise DataError(f"{path.name}: no cells")
    if not annual_ba:
        raise DataError(f"{path.name}: no cells in {balancing_area}")
    return (
        tuple(annual_ba),
        tuple(annual_all),
        tuple(quartiles_ba[P25_COLUMN]),
        tuple(quartiles_ba[P50_COLUMN]),
        tuple(quartiles_ba[P75_COLUMN]),
        tuple(quartiles_all[P25_COLUMN]),
        tuple(quartiles_all[P50_COLUMN]),
        tuple(quartiles_all[P75_COLUMN]),
        tuple((area, tuple(means)) for area, means in sorted(annual_by_area.items())),
    )


def load_sample(path: Path, balancing_area: str = BALANCING_AREA) -> SampleSeries:
    """Load hourly, per-cell, and duration series from a cf-stats directory."""
    if not path.is_dir():
        raise DataError(f"Input directory not found: {path}")
    meta = parse_cf_stats_filename(path)
    hourly = _load_indexed(
        path,
        HOURLY_CSV,
        HOUR_COLUMN,
        (
            std_column(balancing_area),
            mean_column(balancing_area),
            std_column(ALL_CELLS_COLUMN),
            mean_column(ALL_CELLS_COLUMN),
        ),
        expected_rows=HOURS_PER_YEAR,
        index_noun="hour",
    )
    duration = _load_indexed(
        path,
        DURATION_CSV,
        RANK_COLUMN,
        (balancing_area, ALL_CELLS_COLUMN),
        expected_rows=HOURS_PER_YEAR,
        index_noun="rank",
    )
    (
        annual_ba,
        annual_all,
        p25_ba,
        p50_ba,
        p75_ba,
        p25_all,
        p50_all,
        p75_all,
        annual_by_area,
    ) = _load_cells(path, balancing_area)
    return SampleSeries(
        meta=meta,
        hours=tuple(range(1, HOURS_PER_YEAR + 1)),
        balancing_area=hourly[std_column(balancing_area)],
        all_cells=hourly[std_column(ALL_CELLS_COLUMN)],
        balancing_area_mean=hourly[mean_column(balancing_area)],
        all_cells_mean=hourly[mean_column(ALL_CELLS_COLUMN)],
        annual_mean_ba=annual_ba,
        annual_mean_all=annual_all,
        annual_means_by_area=annual_by_area,
        p25_ba=p25_ba,
        p50_ba=p50_ba,
        p75_ba=p75_ba,
        p25_all=p25_all,
        p50_all=p50_all,
        p75_all=p75_all,
        duration_ba=duration[balancing_area],
        duration_all=duration[ALL_CELLS_COLUMN],
    )


def quartile_stats(values: Sequence[float]) -> dict[str, float]:
    """Min, 25th, median, 75th, max for a non-empty series."""
    if not values:
        raise DataError("cannot compute quartiles of an empty series")
    q1, q2, q3 = statistics.quantiles(values, n=4, method="inclusive")
    return {
        "min": min(values),
        "p25": q1,
        "median": q2,
        "p75": q3,
        "max": max(values),
    }


def hours_to_day_of_year(hours: Sequence[int]) -> list[float]:
    """Map hour 1..8760 to a continuous day-of-year coordinate (hour 1 -> 1.0)."""
    return [(h - 1) / HOURS_PER_DAY + 1.0 for h in hours]


def ranks_to_percent(ranks: Sequence[int]) -> list[float]:
    """Map rank 1..N (strongest hour first) to percent of the year."""
    count = len(ranks)
    return [rank / count * 100.0 for rank in ranks]


def _box_figure(
    series: Sequence[tuple[str, Sequence[float], str]],
    x_title: str,
    *,
    left_margin: int = 160,
) -> go.Figure:
    """Horizontal boxes. `series` is top-to-bottom; Plotly draws the first trace at the bottom."""
    fig = go.Figure()
    for label, values, color in reversed(series):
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


def _sample_scope_series(
    sample_a: SampleSeries,
    sample_b: SampleSeries,
    balancing_area: str,
    ba_attr: str,
    all_attr: str,
) -> list[tuple[str, Sequence[float], str]]:
    return [
        (f"Sample A · {balancing_area}", getattr(sample_a, ba_attr), SAMPLE_COLORS["A"]),
        (f"Sample B · {balancing_area}", getattr(sample_b, ba_attr), SAMPLE_COLORS["B"]),
        ("Sample A · All Cells", getattr(sample_a, all_attr), SAMPLE_COLORS["A"]),
        ("Sample B · All Cells", getattr(sample_b, all_attr), SAMPLE_COLORS["B"]),
    ]


def make_summary_box_figure(
    sample_a: SampleSeries,
    sample_b: SampleSeries,
    balancing_area: str = BALANCING_AREA,
) -> go.Figure:
    """Horizontal box plots of hourly std for both samples and both scopes."""
    return _box_figure(
        _sample_scope_series(sample_a, sample_b, balancing_area, "balancing_area", "all_cells"),
        "Population std (capacity factor)",
    )


def make_annual_mean_figure(sample_a: SampleSeries, sample_b: SampleSeries) -> go.Figure:
    """Horizontal box plots of per-cell annual mean capacity factor for every balancing area."""
    names_a = [name for name, _ in sample_a.annual_means_by_area]
    names_b = [name for name, _ in sample_b.annual_means_by_area]
    if names_a != names_b:
        raise DataError(
            "balancing areas differ between samples: "
            f"{sample_a.meta.path.name} has {names_a}, {sample_b.meta.path.name} has {names_b}"
        )
    by_b = dict(sample_b.annual_means_by_area)
    series: list[tuple[str, Sequence[float], str]] = []
    for name, values in sample_a.annual_means_by_area:
        series.append((f"Sample A · {name}", values, SAMPLE_COLORS["A"]))
        series.append((f"Sample B · {name}", by_b[name], SAMPLE_COLORS["B"]))
    series.append(("Sample A · Canada", sample_a.annual_mean_all, SAMPLE_COLORS["A"]))
    series.append(("Sample B · Canada", sample_b.annual_mean_all, SAMPLE_COLORS["B"]))
    return _box_figure(series, "Mean capacity factor", left_margin=240)


def make_quartile_figure(
    sample_a: SampleSeries,
    sample_b: SampleSeries,
    balancing_area: str = BALANCING_AREA,
) -> go.Figure:
    """Box plots of per-cell hourly p25, p50, and p75, for both samples and both scopes."""
    series: list[tuple[str, Sequence[float], str]] = []
    for scope, attrs in (
        (balancing_area, ("p25_ba", "p50_ba", "p75_ba")),
        ("All Cells", ("p25_all", "p50_all", "p75_all")),
    ):
        for label, attr in zip(("p25", "p50", "p75"), attrs, strict=True):
            series.append(
                (f"Sample A · {label} · {scope}", getattr(sample_a, attr), SAMPLE_COLORS["A"])
            )
            series.append(
                (f"Sample B · {label} · {scope}", getattr(sample_b, attr), SAMPLE_COLORS["B"])
            )
    return _box_figure(series, "Capacity factor", left_margin=280)


def _series_trace(
    *,
    days: Sequence[float],
    values: Sequence[float],
    name: str,
    color: str,
) -> go.Scatter:
    return go.Scatter(
        x=list(days),
        y=list(values),
        mode="lines",
        name=name,
        line={"color": color, "width": 1.4},
    )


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
        "title": "Percent of hours",
        "tickmode": "array",
        "tickvals": [25, 50, 75],
        "range": [0, 100],
        "showgrid": True,
        "gridcolor": "#e6ebef",
    }


def make_comparison_figure(
    sample_a: SampleSeries,
    sample_b: SampleSeries,
    *,
    series_attr: str,
    title: str,
    y_title: str,
    x_for,
    xaxis: dict[str, object],
) -> go.Figure:
    fig = go.Figure(
        data=[
            _series_trace(
                days=x_for(sample_a),
                values=getattr(sample_a, series_attr),
                name="Sample A",
                color=SAMPLE_COLORS["A"],
            ),
            _series_trace(
                days=x_for(sample_b),
                values=getattr(sample_b, series_attr),
                name="Sample B",
                color=SAMPLE_COLORS["B"],
            ),
        ]
    )
    fig.update_layout(
        title={"text": title, "x": 0.01, "xanchor": "left"},
        margin={"l": 60, "r": 24, "t": 48, "b": 72},
        legend={"orientation": "h", "yanchor": "top", "y": -0.18, "x": 0},
        xaxis=xaxis,
        yaxis={"title": y_title, "showgrid": True, "gridcolor": "#e6ebef", "zeroline": False},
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


def _day_x(sample: SampleSeries) -> list[float]:
    return hours_to_day_of_year(sample.hours)


def _duration_x(sample: SampleSeries) -> list[float]:
    return ranks_to_percent(sample.hours)


def render_report(
    sample_a: SampleSeries,
    sample_b: SampleSeries,
    balancing_area: str = BALANCING_AREA,
) -> str:
    """Build the full HTML page string."""
    time_axis = _time_xaxis()
    duration_axis = _duration_xaxis()
    charts = {
        "CHART_SUMMARY": _figure_html(
            make_summary_box_figure(sample_a, sample_b, balancing_area),
            div_id="chart-summary",
            height="320px",
            include_plotlyjs=True,
        ),
        "CHART_BA": _figure_html(
            make_comparison_figure(
                sample_a,
                sample_b,
                series_attr="balancing_area",
                title=f"{balancing_area} — hourly standard deviation",
                y_title="Population std (capacity factor)",
                x_for=_day_x,
                xaxis=time_axis,
            ),
            div_id="chart-ba",
            height="420px",
            include_plotlyjs=False,
        ),
        "CHART_ALL": _figure_html(
            make_comparison_figure(
                sample_a,
                sample_b,
                series_attr="all_cells",
                title="Canada — hourly standard deviation",
                y_title="Population std (capacity factor)",
                x_for=_day_x,
                xaxis=time_axis,
            ),
            div_id="chart-all",
            height="420px",
            include_plotlyjs=False,
        ),
        "CHART_ANNUAL": _figure_html(
            make_annual_mean_figure(sample_a, sample_b),
            div_id="chart-annual",
            height=f"{max(320, 32 * 2 * (len(sample_a.annual_means_by_area) + 1))}px",
            include_plotlyjs=False,
        ),
        "CHART_MEAN_BA": _figure_html(
            make_comparison_figure(
                sample_a,
                sample_b,
                series_attr="balancing_area_mean",
                title=f"{balancing_area} — hourly mean capacity factor",
                y_title="Mean capacity factor",
                x_for=_day_x,
                xaxis=time_axis,
            ),
            div_id="chart-mean-ba",
            height="420px",
            include_plotlyjs=False,
        ),
        "CHART_MEAN_ALL": _figure_html(
            make_comparison_figure(
                sample_a,
                sample_b,
                series_attr="all_cells_mean",
                title="Canada — hourly mean capacity factor",
                y_title="Mean capacity factor",
                x_for=_day_x,
                xaxis=time_axis,
            ),
            div_id="chart-mean-all",
            height="420px",
            include_plotlyjs=False,
        ),
        "CHART_QUARTILES": _figure_html(
            make_quartile_figure(sample_a, sample_b, balancing_area),
            div_id="chart-quartiles",
            height="640px",
            include_plotlyjs=False,
        ),
        "CHART_DURATION_BA": _figure_html(
            make_comparison_figure(
                sample_a,
                sample_b,
                series_attr="duration_ba",
                title=f"{balancing_area} — median duration curve",
                y_title="Capacity factor",
                x_for=_duration_x,
                xaxis=duration_axis,
            ),
            div_id="chart-duration-ba",
            height="420px",
            include_plotlyjs=False,
        ),
        "CHART_DURATION_ALL": _figure_html(
            make_comparison_figure(
                sample_a,
                sample_b,
                series_attr="duration_all",
                title="Canada — median duration curve",
                y_title="Capacity factor",
                x_for=_duration_x,
                xaxis=duration_axis,
            ),
            div_id="chart-duration-all",
            height="420px",
            include_plotlyjs=False,
        ),
    }
    values = {
        "TITLE": "Capacity Factor Statistics Comparison",
        "SAMPLE_A": sample_a.meta.meta_list_html(),
        "SAMPLE_B": sample_b.meta.meta_list_html(),
        "INTRO": INTRO_TEMPLATE.format(balancing_area=balancing_area),
        "BA_LABEL": balancing_area,
        "CONCLUSION": CONCLUSION_TEMPLATE.format(balancing_area=balancing_area),
        **charts,
    }
    return re.sub(r"__([A-Z_]+)__", lambda m: values[m.group(1)], PAGE_TEMPLATE)


def output_path(now: datetime) -> Path:
    return paths.OUTPUT_DIR / f"cf-stats-compare-{now.strftime(paths.TIMESTAMP_FORMAT)}.html"


def build(path_a: Path, path_b: Path, dest: Path, balancing_area: str = BALANCING_AREA) -> None:
    sample_a = load_sample(path_a, balancing_area)
    sample_b = load_sample(path_b, balancing_area)
    html = render_report(sample_a, sample_b, balancing_area)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(html)
    print(f"Wrote {dest}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sample_a", type=Path, help="first cf-stats directory (Sample A)")
    parser.add_argument("sample_b", type=Path, help="second cf-stats directory (Sample B)")
    parser.add_argument("--out", type=Path, help="output HTML file (default: under output/)")
    args = parser.parse_args(argv)
    try:
        dest = args.out or output_path(datetime.now())
        build(args.sample_a, args.sample_b, dest)
    except FluxMatchError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
