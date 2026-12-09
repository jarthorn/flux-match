"""Download hourly ECCC wind observations for one station per MERRA-2 grid cell.

Selects at most one weather station for each cell in ``data/coders/grid_cell_info.csv``,
preferring a station whose MSC Datamart annual file has data rows for every requested year,
then downloads that station's hourly wind speed and writes ``wind_observations_<year>.csv``.

Usage: ``uv run python src/wind-data/fetch_wind.py YEAR [YEAR ...]``

The station inventory is saved at ``data/eccc/wind/climate_stations.csv`` and reused.
Exact responses go in ``data/eccc/wind/raw/``. A past year's Datamart probe (data rows or
not) is remembered in ``datamart_index.csv``.
``wind_observations_<year>.csv`` is reused only when its cell columns are the stations
selected for this run. A different set of columns stops the run. A selected station is
set aside when any requested year is missing at least ``--max-missing-percent`` of its
hours (default 10), and selection is repeated for that cell. A station already kept for
another cell stays there. If no backup is within the limit, the original station is kept.
"""

from __future__ import annotations

import argparse
import calendar
import csv
import json
import math
import sys
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from flux_match import paths
from flux_match.balancing_area_demand import PROVINCE_UTC_OFFSET_HOURS, local_to_utc
from flux_match.errors import DataError, FluxMatchError, report_data_error
from flux_match.io import read_csv, write_csv_atomic
from flux_match.schema import FIRST_HOUR_AFTER_LEAP_DAY, HOURS_PER_YEAR

USER_AGENT = "flux-match/wind-data"
TIMEOUT_S = 120
WORKERS = 8
# Drop a station and choose another when a year is missing at least this share of its hours.
DEFAULT_MAX_MISSING_PERCENT = 10.0

# MERRA-2 cells in grid_cell_info.csv are 0.625° longitude by 0.5° latitude.
LON_STEP = 0.625
LAT_STEP = 0.5
LON_HALF = LON_STEP / 2
LAT_HALF = LAT_STEP / 2
RADIUS_KM = 50.0
EARTH_RADIUS_KM = 6371.0

# A station whose hourly record ends in this year or earlier is not eligible.
LAST_REPORT_YEAR_EXCLUSIVE = 2020

STATION_LIST_URL = "https://api.weather.gc.ca/collections/climate-stations/items?f=csv&limit=10000"
STATION_COUNT_URL = "https://api.weather.gc.ca/collections/climate-stations/items?f=json&limit=1"
STATION_LIST_LIMIT = 10000
STATION_LIST_NAME = "climate_stations.csv"
GEOMET_URL = "https://api.weather.gc.ca/collections/climate-hourly/items"
GEOMET_LIMIT = 10000
DATAMART_URL = (
    "https://dd.weather.gc.ca/today/climate/observations/hourly/csv/"
    "{province}/climate_hourly_{province}_{climate_id}_{year}_P1H.csv"
)

HOUR_COLUMN = "h"
NEWFOUNDLAND = "NL"
INDEX_NAME = "datamart_index.csv"
INDEX_COLUMNS = ("climate_identifier", "year", "has_data")
MAPPING_COLUMNS = (
    "grid_cell",
    "climate_identifier",
    "station_name",
    "province_code",
    "latitude",
    "longitude",
    "distance_km",
    "in_cell",
    "datamart",
)
# HAS_HOURLY_DATA is not in this list. Hundreds of stations with a current hourly record
# are flagged N, so the hourly date columns are what show that a station provides hourly data.
STATION_COLUMNS = (
    "x",
    "y",
    "STATION_NAME",
    "PROV_STATE_TERR_CODE",
    "CLIMATE_IDENTIFIER",
    "HLY_LAST_DATE",
)
DATAMART_COLUMNS = ("Date/Time (LST)", "Climate ID", "Wind Spd (km/h)", "Wind Spd Flag")
GEOMET_COLUMNS = ("UTC_DATE", "LOCAL_DATE", "WIND_SPEED", "WIND_SPEED_FLAG")

# February 29 is hour-ending 1417-1440 on the series clock, before the UTC shift.
LEAP_DAY_INDEX = FIRST_HOUR_AFTER_LEAP_DAY - 1
LEAP_DAY_HOURS = 24

Opener = Callable[..., Any]
FlagCounts = Counter[str]


@dataclass(frozen=True)
class Station:
    climate_id: str
    name: str
    province: str
    latitude: float
    longitude: float


@dataclass(frozen=True)
class Cell:
    grid_cell: str
    latitude: float
    longitude: float


@dataclass(frozen=True)
class Selection:
    grid_cell: str
    station: Station
    distance_km: float
    in_cell: bool
    datamart: bool


@dataclass(frozen=True)
class WindRow:
    timestamp: datetime
    speed: str | None


def selection_summary(n_selected: int, n_cells: int) -> str:
    """The one-line coverage summary printed after station selection."""
    pct = 100.0 * n_selected / n_cells
    return (
        f"Station selection: {n_selected}/{n_cells} cells "
        f"with a selected weather station ({pct:.1f}%)"
    )


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in kilometres."""
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    return 2 * EARTH_RADIUS_KM * math.asin(math.sqrt(a))


def cell_contains(cell: Cell, latitude: float, longitude: float) -> bool:
    """Whether the point lies in the cell rectangle.

    Edges are half-open: the north and east boundaries belong to the next cell, so a
    station on a shared edge is in exactly one cell.
    """
    return (
        cell.longitude - LON_HALF <= longitude < cell.longitude + LON_HALF
        and cell.latitude - LAT_HALF <= latitude < cell.latitude + LAT_HALF
    )


def select_stations(
    cells: Sequence[Cell],
    stations: Sequence[Station],
    datamart_ids: set[str],
    *,
    taken: set[str] | None = None,
    filled: set[str] | None = None,
) -> list[Selection]:
    """Pick at most one station per cell. See the two passes in the wind-data instructions.

    Pass 1 keeps the best station that falls inside the cell. A station that loses that
    pick is not reserved: pass 2 may give it to a later cell within 50 km. Pass 2 walks
    cells that are still empty, in grid_cell order, and applies the same Datamart-then-closest
    rule to stations that are not already representatives. ``datamart_ids`` are the stations
    whose annual file has data rows for every requested year.

    ``filled`` cells are left alone, for a station that already has hourly data. ``taken``
    is that station's climate id: skipping the cell does not by itself reserve the station,
    and a later empty cell could otherwise claim it in the 50 km pass.
    """
    if not cells:
        raise DataError("no grid cells")
    _reject_duplicate_ids(
        [cell.grid_cell for cell in cells], "grid cell", lambda cell_id: int(cell_id)
    )
    _reject_duplicate_ids([s.climate_id for s in stations], "climate identifier", str)
    ordered = sorted(cells, key=lambda cell: int(cell.grid_cell))
    cell_bands = _band_index(ordered, lambda cell: cell.latitude)
    station_bands = _band_index(stations, lambda station: station.latitude)

    by_cell: dict[str, list[Station]] = {}
    for station in stations:
        matches = [
            cell
            for cell in _near(cell_bands, station.latitude)
            if cell_contains(cell, station.latitude, station.longitude)
        ]
        if len(matches) > 1:
            ids = ", ".join(cell.grid_cell for cell in matches)
            raise DataError(
                f"station {station.climate_id} falls in more than one grid cell ({ids})"
            )
        if matches:
            by_cell.setdefault(matches[0].grid_cell, []).append(station)

    chosen: set[str] = set(taken or ())
    held = filled or set()
    selected: dict[str, Selection] = {}
    for cell in ordered:
        if cell.grid_cell in held:
            continue
        inside = [s for s in by_cell.get(cell.grid_cell, ()) if s.climate_id not in chosen]
        if not inside:
            continue
        station, distance = _best(cell, inside, datamart_ids)
        chosen.add(station.climate_id)
        selected[cell.grid_cell] = _selection(cell, station, distance, datamart_ids, in_cell=True)

    for cell in ordered:
        if cell.grid_cell in held or cell.grid_cell in selected:
            continue
        nearby = [
            station
            for station in _near(station_bands, cell.latitude)
            if station.climate_id not in chosen and _within_radius(cell, station)
        ]
        if not nearby:
            continue
        station, distance = _best(cell, nearby, datamart_ids)
        chosen.add(station.climate_id)
        selected[cell.grid_cell] = _selection(cell, station, distance, datamart_ids, in_cell=False)

    return [selected[cell.grid_cell] for cell in ordered if cell.grid_cell in selected]


def series_from_rows(
    rows: Sequence[WindRow], year: int, *, offset: int | None, where: str
) -> list[str | None]:
    """8760 UTC hour-ending speeds. ``offset`` is None when ``rows`` are already UTC.

    A local series (Datamart, and Newfoundland GeoMet) drops February 29 on that local
    clock and is then rotated by ``offset`` (local standard time minus UTC), the same
    rotation ``local_to_utc`` applies to demand. Rows from another calendar year are
    ignored. Two different speeds in one hour fail the year; the same speed twice is kept.
    """
    length = HOURS_PER_YEAR + LEAP_DAY_HOURS if calendar.isleap(year) else HOURS_PER_YEAR
    values: list[str | None] = [None] * length
    seen: set[int] = set()
    for row in rows:
        if row.timestamp.year != year:
            continue
        hour_ending = (row.timestamp.timetuple().tm_yday - 1) * 24 + row.timestamp.hour + 1
        if not 1 <= hour_ending <= length:
            raise DataError(f"{where}: hour {hour_ending} is outside 1..{length}")
        index = hour_ending - 1
        if index in seen:
            if not _speeds_match(values[index], row.speed):
                raise DataError(
                    f"{where}: hour {hour_ending} has two different wind speeds "
                    f"({values[index]!r} and {row.speed!r}) at {row.timestamp.isoformat(sep=' ')}"
                )
            continue
        seen.add(index)
        values[index] = row.speed
    if calendar.isleap(year):
        values = values[:LEAP_DAY_INDEX] + values[LEAP_DAY_INDEX + LEAP_DAY_HOURS :]
    if offset is not None:
        values = local_to_utc(values, offset)
    if len(values) != HOURS_PER_YEAR:
        raise DataError(f"{where}: expected {HOURS_PER_YEAR} hours, got {len(values)}")
    return values


def parse_datamart(
    text: str, climate_id: str, year: int, where: str
) -> tuple[list[WindRow], FlagCounts]:
    """Hourly rows from one Datamart annual CSV. The clock is local standard time."""
    return _parse_wind_csv(
        text,
        DATAMART_COLUMNS,
        "Date/Time (LST)",
        "Wind Spd (km/h)",
        "Wind Spd Flag",
        where,
        climate_id=climate_id,
        year=year,
    )


def parse_geomet(
    text: str, province: str, year: int, where: str
) -> tuple[list[WindRow], FlagCounts]:
    """Hourly rows from one GeoMet climate-hourly CSV.

    Newfoundland and Labrador uses ``LOCAL_DATE``. Every other province uses ``UTC_DATE``.
    Zero matching features come back as HTTP 200 with an empty body. That is no
    observations for the year, and the cell's hours stay blank.
    """
    if not text.strip():
        return [], Counter()
    stamp = "LOCAL_DATE" if province == NEWFOUNDLAND else "UTC_DATE"
    return _parse_wind_csv(
        text,
        GEOMET_COLUMNS,
        stamp,
        "WIND_SPEED",
        "WIND_SPEED_FLAG",
        where,
        climate_id=None,
        year=year,
    )


def load_stations(path: Path) -> tuple[list[Station], int]:
    """Eligible stations and the number of data rows in the inventory.

    A station provides hourly data when it has an ``HLY_LAST_DATE``. Stations that stopped
    reporting in 2020 or earlier are dropped. A station outside the ten provinces is reported
    and left out: its clock has no offset in this project.
    """
    reader = _csv_reader(_read_text(path, "utf-8-sig"), path.name, STATION_COLUMNS)
    stations: list[Station] = []
    seen: set[str] = set()
    unsupported: Counter[str] = Counter()
    total = 0
    for line, row in enumerate(reader, start=2):
        if _blank_row(row):
            continue
        total += 1
        if total >= STATION_LIST_LIMIT:
            raise DataError(
                f"{path.name}: {total} stations hit the download limit of {STATION_LIST_LIMIT}; "
                "the list may be truncated"
            )
        if not _text(row["HLY_LAST_DATE"]):
            continue
        if _last_year(row["HLY_LAST_DATE"], path.name, line) <= LAST_REPORT_YEAR_EXCLUSIVE:
            continue
        station = _parse_station(row, path.name, line)
        if station.province not in PROVINCE_UTC_OFFSET_HOURS:
            unsupported[station.province] += 1
            continue
        if station.climate_id in seen:
            raise DataError(f"{path.name}: duplicate climate identifier {station.climate_id}")
        seen.add(station.climate_id)
        stations.append(station)
    if total == 0:
        raise DataError(f"{path.name}: no stations")
    if unsupported:
        detail = ", ".join(f"{code} {count}" for code, count in sorted(unsupported.items()))
        report_data_error(
            f"{path.name}: {sum(unsupported.values())} hourly stations have no provincial "
            f"UTC offset ({detail}) and were not eligible"
        )
    return stations, total


def load_cells(path: Path) -> list[Cell]:
    """Grid cells in grid_cell order."""
    cells = []
    seen: set[str] = set()
    for line, row in enumerate(read_csv(path, ("grid_cell", "latitude", "longitude")), start=2):
        cell_id = row["grid_cell"].strip()
        if not cell_id:
            raise DataError(f"{path.name}: row {line}: blank grid_cell")
        try:
            int(cell_id)
        except ValueError:
            raise DataError(
                f"{path.name}: row {line}: grid_cell {cell_id!r} is not an integer"
            ) from None
        if cell_id in seen:
            raise DataError(f"{path.name}: duplicate grid cell {cell_id}")
        seen.add(cell_id)
        cells.append(
            Cell(
                cell_id,
                _coordinate(row["latitude"], "latitude", path.name, cell_id),
                _coordinate(row["longitude"], "longitude", path.name, cell_id),
            )
        )
    if not cells:
        raise DataError(f"{path.name}: no grid cells")
    cells.sort(key=lambda cell: int(cell.grid_cell))
    return cells


def load_datamart(path: Path, climate_id: str, year: int) -> tuple[list[WindRow], FlagCounts]:
    """Datamart files are Windows-1252; the degree sign in the header is not UTF-8."""
    return parse_datamart(_read_text(path, "cp1252"), climate_id, year, path.name)


def load_geomet(path: Path, province: str, year: int) -> tuple[list[WindRow], FlagCounts]:
    return parse_geomet(_read_text(path, "utf-8-sig"), province, year, path.name)


def run(
    years: Sequence[int],
    *,
    wind_dir: Path | None = None,
    grid_cell_info: Path | None = None,
    opener: Opener | None = None,
    workers: int = WORKERS,
    today: date | None = None,
    max_missing_percent: float = DEFAULT_MAX_MISSING_PERCENT,
) -> None:
    """Select stations and write one observations file per year. See the module docstring."""
    selected_years = normalize_years(years)
    missing_limit = normalize_missing_limit(max_missing_percent)
    if workers < 1:
        raise DataError(f"workers must be at least 1, got {workers}")
    wind_dir = wind_dir or (paths.DATA_DIR / "eccc" / "wind")
    grid_cell_info = grid_cell_info or (paths.CODERS_DATA_DIR / "grid_cell_info.csv")
    opener = opener or urlopen
    current_year = (today or date.today()).year
    wind_dir.mkdir(parents=True, exist_ok=True)

    listed = ", ".join(str(year) for year in selected_years)
    print(f"fetching wind observations for {listed}", flush=True)
    print(f"missing-hour limit: {missing_limit:g}%", flush=True)
    station_path = wind_dir / STATION_LIST_NAME
    if station_path.is_file() and station_path.stat().st_size > 0:
        print(f"station list already present: {station_path}", flush=True)
    else:
        _download_station_list(station_path, opener)
    stations, total = load_stations(station_path)
    print(
        f"station list: {total} stations, {len(stations)} eligible "
        "(hourly data, last report after 2020)",
        flush=True,
    )
    cells = load_cells(grid_cell_info)
    coverage = _datamart_coverage(
        _candidates(cells, stations), selected_years, wind_dir, opener, workers, current_year
    )
    datamart_ids = {cid for cid, found in coverage.items() if set(selected_years) <= found}
    mapping = wind_dir / _mapping_name(selected_years)
    previous_stations = _mapping_stations(mapping)
    preliminary = select_stations(cells, stations, datamart_ids)
    _guard_existing_observations(
        wind_dir, selected_years, [selection.grid_cell for selection in preliminary]
    )
    selections = _replace_stations_without_data(
        preliminary,
        cells,
        stations,
        datamart_ids,
        selected_years,
        coverage,
        wind_dir,
        opener,
        missing_limit,
    )
    _require_offsets(selections)
    _write_mapping(mapping, selections)
    print(f"wrote {mapping.name}", flush=True)
    print(selection_summary(len(selections), len(cells)), flush=True)
    n_datamart = sum(1 for selection in selections if selection.datamart)
    print(
        f"selected stations: {n_datamart} Datamart, {len(selections) - n_datamart} GeoMet-only",
        flush=True,
    )

    pending = _years_to_fetch(wind_dir, selected_years, selections, previous_stations)
    for year in pending:
        _write_year(year, selections, coverage, wind_dir, opener)


def normalize_years(years: Sequence[int]) -> tuple[int, ...]:
    """Unique years in ascending order."""
    found: list[int] = []
    for year in years:
        if isinstance(year, bool) or not isinstance(year, int):
            raise DataError(f"year must be an integer, got {year!r}")
        if not 1900 <= year <= 2100:
            raise DataError(f"year {year} is outside 1900..2100")
        if year in found:
            raise DataError(f"year {year} is repeated")
        found.append(year)
    return tuple(sorted(found))


def normalize_missing_limit(value: float) -> float:
    """A missing-hour limit in percent, from 0 to 100."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise DataError(f"missing-hour limit must be a number from 0 to 100, got {value!r}")
    if not 0 <= value <= 100:
        raise DataError(f"missing-hour limit must be between 0 and 100, got {value}")
    return float(value)


def exceeds_missing_limit(missing_hours: int, limit_percent: float) -> bool:
    """True when ``missing_hours`` is at least ``limit_percent`` of the year.

    No missing hours is always inside the limit. Ten percent of 8760 is 876 hours, so
    876 missing hours fails a 10% limit and 875 does not. A limit of 0 rejects any gap.
    A limit of 100 rejects only a year with no observations at all.
    """
    if missing_hours <= 0:
        return False
    # Thousandths of a percent keep a boundary such as 10% or 10.5% exact.
    limit = round(limit_percent * 1000)
    return missing_hours * 100_000 >= limit * HOURS_PER_YEAR


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Download hourly ECCC wind observations for one station per MERRA-2 grid cell."
    )
    parser.add_argument("years", type=int, nargs="+", help="calendar year(s) to download")
    parser.add_argument(
        "--max-missing-percent",
        type=float,
        default=DEFAULT_MAX_MISSING_PERCENT,
        help=(
            "drop a station when a year is missing at least this percent of its hours "
            f"(default: {DEFAULT_MAX_MISSING_PERCENT:g})"
        ),
    )
    args = parser.parse_args(argv)
    try:
        run(args.years, max_missing_percent=args.max_missing_percent)
    except FluxMatchError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    return 0


def _download_station_list(path: Path, opener: Opener) -> None:
    print(f"downloading station list to {path.name}", flush=True)
    status, body = _get_with_retry(STATION_LIST_URL, opener, None)
    if status != 200:
        raise DataError(f"HTTP {status} downloading the station list")
    expected = _station_count(opener)
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_bytes(body)
        total = _count_data_rows(tmp, STATION_COLUMNS)
        if total != expected:
            raise DataError(f"station list has {total} rows, climate-stations reports {expected}")
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def _station_count(opener: Opener) -> int:
    status, body = _http_get(STATION_COUNT_URL, opener)
    if status != 200:
        raise DataError(f"HTTP {status} reading the station-list count")
    try:
        count = json.loads(body)["numberMatched"]
    except json.JSONDecodeError, KeyError, TypeError:
        raise DataError("climate-stations count response is missing numberMatched") from None
    if isinstance(count, bool) or not isinstance(count, int) or count < 1:
        raise DataError(f"climate-stations numberMatched is {count!r}")
    return count


def _datamart_coverage(
    stations: Sequence[Station],
    years: Sequence[int],
    wind_dir: Path,
    opener: Opener,
    workers: int,
    current_year: int,
) -> dict[str, set[int]]:
    """Years for which each candidate station's Datamart file has a data row.

    A raw file that already has data rows is reused. A past year recorded in the index is
    not requested again. The current calendar year is always probed, because that annual
    file can still appear or grow.
    """
    index = _load_index(wind_dir / INDEX_NAME)
    coverage = {station.climate_id: set() for station in stations}
    pending: list[tuple[Station, int]] = []
    for station in stations:
        for year in years:
            raw = _datamart_raw_path(wind_dir, station, year)
            if raw.is_file() and _file_has_data_rows(raw):
                coverage[station.climate_id].add(year)
                continue
            if year < current_year and (station.climate_id, year) in index:
                if index[(station.climate_id, year)]:
                    coverage[station.climate_id].add(year)
                continue
            pending.append((station, year))

    print(
        f"checking Datamart for {len(stations)} candidate stations ({len(pending)} requests)",
        flush=True,
    )
    dirty = False
    try:
        for done, (climate_id, year, has_rows) in enumerate(
            _probe_all(pending, opener, workers), start=1
        ):
            if has_rows:
                coverage[climate_id].add(year)
            if year < current_year:
                index[(climate_id, year)] = has_rows
                dirty = True
            if done % 100 == 0 or done == len(pending):
                print(f"Datamart check {done}/{len(pending)}", flush=True)
    finally:
        # Keep finished probes when a later request fails, so a rerun does not repeat them.
        if dirty:
            _write_index(wind_dir / INDEX_NAME, index, current_year)
    full = sum(1 for found in coverage.values() if set(years) <= found)
    print(
        f"Datamart: {full}/{len(stations)} candidate stations have data for every year",
        flush=True,
    )
    return coverage


def _probe_all(
    pending: Sequence[tuple[Station, int]], opener: Opener, workers: int
) -> Iterable[tuple[str, int, bool]]:
    if not pending:
        return
    with ThreadPoolExecutor(max_workers=min(workers, len(pending))) as pool:
        futures = [pool.submit(_probe_datamart, station, year, opener) for station, year in pending]
        for future in as_completed(futures):
            yield future.result()


def _probe_datamart(station: Station, year: int, opener: Opener) -> tuple[str, int, bool]:
    """True when a short prefix of the annual file contains a data row. 404 is false."""
    url = _datamart_url(station, year)
    status, body = _get_with_retry(url, opener, {"Range": "bytes=0-2047"})
    if status in (404, 416):
        return station.climate_id, year, False
    if status in (200, 206):
        return station.climate_id, year, _has_data_rows(body)
    raise DataError(f"HTTP {status} for {url}")


def _replace_stations_without_data(
    preliminary: Sequence[Selection],
    cells: Sequence[Cell],
    stations: Sequence[Station],
    datamart_ids: set[str],
    years: Sequence[int],
    coverage: dict[str, set[int]],
    wind_dir: Path,
    opener: Opener,
    missing_limit: float,
) -> list[Selection]:
    """Drop a station that exceeds the missing-hour limit and choose the next one.

    Every requested year has to stay under the limit. Cells that already have such a
    station are not searched again, and their station is not given to a neighbour.
    If every candidate is over the limit, the first choice is kept.
    """
    rejected: set[str] = set()
    keepers: dict[str, Selection] = {}
    best_empty: dict[str, Selection] = {}
    incoming: Sequence[Selection] = preliminary
    while incoming:
        searching = False
        for selection in incoming:
            over = _years_over_missing_limit(
                selection, years, coverage, wind_dir, opener, missing_limit
            )
            if not over:
                previous = best_empty.pop(selection.grid_cell, None)
                if previous is not None:
                    print(
                        f"cell {selection.grid_cell}: selected {selection.station.climate_id} "
                        f"({selection.station.name}) in place of {previous.station.climate_id}",
                        flush=True,
                    )
                keepers[selection.grid_cell] = selection
                continue
            rejected.add(selection.station.climate_id)
            best_empty.setdefault(selection.grid_cell, selection)
            print(
                f"cell {selection.grid_cell}: {selection.station.climate_id} "
                f"({selection.station.name}) exceeds the {missing_limit:g}% missing-hour "
                f"limit ({_missing_summary(over)}); looking for another station",
                flush=True,
            )
            searching = True
        if not searching:
            break
        incoming = select_stations(
            cells,
            [station for station in stations if station.climate_id not in rejected],
            datamart_ids,
            taken={selection.station.climate_id for selection in keepers.values()},
            filled=set(keepers),
        )
    for cell_id, selection in best_empty.items():
        if cell_id not in keepers:
            print(
                f"cell {cell_id}: no other station is within the {missing_limit:g}% "
                f"missing-hour limit; keeping {selection.station.climate_id}",
                flush=True,
            )
    chosen = {**best_empty, **keepers}
    order = sorted((cell.grid_cell for cell in cells), key=int)
    return [chosen[cell_id] for cell_id in order if cell_id in chosen]


def _years_over_missing_limit(
    selection: Selection,
    years: Sequence[int],
    coverage: dict[str, set[int]],
    wind_dir: Path,
    opener: Opener,
    missing_limit: float,
) -> list[tuple[int, int]]:
    """Requested years that miss at least the limit, as ``(year, missing hours)``."""
    over: list[tuple[int, int]] = []
    for year in years:
        series, _used, _flags, _has_rows = _station_series(
            selection, year, coverage, wind_dir, opener
        )
        missing = sum(value is None for value in series)
        if exceeds_missing_limit(missing, missing_limit):
            over.append((year, missing))
    return over


def _missing_summary(failures: Sequence[tuple[int, int]]) -> str:
    return ", ".join(
        f"{year} {missing}/{HOURS_PER_YEAR} ({missing * 100 / HOURS_PER_YEAR:.1f}%)"
        for year, missing in failures
    )


def _write_year(
    year: int,
    selections: Sequence[Selection],
    coverage: dict[str, set[int]],
    wind_dir: Path,
    opener: Opener,
) -> None:
    columns: dict[str, list[str | None]] = {}
    flags: FlagCounts = Counter()
    from_datamart = 0
    from_geomet = 0
    for selection in selections:
        series, used, row_flags, _has_rows = _station_series(
            selection, year, coverage, wind_dir, opener
        )
        columns[selection.grid_cell] = series
        flags.update(row_flags)
        if used == "datamart":
            from_datamart += 1
        elif used == "geomet":
            from_geomet += 1
    print(
        f"{year}: {from_datamart} stations from Datamart, {from_geomet} from GeoMet",
        flush=True,
    )
    dest = _observations_path(wind_dir, year)
    cell_ids = [selection.grid_cell for selection in selections]
    print(f"writing {dest.name} ({len(cell_ids)} cells)", flush=True)
    _write_observations(dest, cell_ids, columns)
    missing = sum(value is None for series in columns.values() for value in series)
    empty = sum(all(value is None for value in series) for series in columns.values())
    print(
        f"{dest.name}: {missing} missing hours ({empty} cells with no observations)",
        file=sys.stderr,
    )
    for flag, count in sorted(flags.items()):
        report_data_error(f"{year}: kept {count} wind speeds flagged {flag!r}")


def _station_series(
    selection: Selection,
    year: int,
    coverage: dict[str, set[int]],
    wind_dir: Path,
    opener: Opener,
) -> tuple[list[str | None], str, FlagCounts, bool]:
    """Hourly speeds, the source, flag counts, and whether any row falls in ``year``."""
    station = selection.station
    offset = PROVINCE_UTC_OFFSET_HOURS[station.province]
    found = coverage.get(station.climate_id)
    if found is None:
        raise DataError(f"no Datamart check for selected station {station.climate_id}")
    if year in found:
        path = _ensure_datamart(station, year, wind_dir, opener)
        if path is not None:
            rows, flags = load_datamart(path, station.climate_id, year)
            series = series_from_rows(rows, year, offset=offset, where=path.name)
            return series, "datamart", flags, _in_year(rows, year)
        report_data_error(
            f"{year} {station.climate_id}: Datamart probe found rows but the download "
            "had none; using GeoMet"
        )
    path = _ensure_geomet(station, year, wind_dir, opener)
    if path is None:
        return [None] * HOURS_PER_YEAR, "none", Counter(), False
    rows, flags = load_geomet(path, station.province, year)
    # GeoMet is already UTC except in Newfoundland, where the half-hour local stamp is
    # shifted by the same -4 hours the project uses for demand.
    local_offset = offset if station.province == NEWFOUNDLAND else None
    series = series_from_rows(rows, year, offset=local_offset, where=path.name)
    return series, "geomet", flags, _in_year(rows, year)


def _in_year(rows: Sequence[WindRow], year: int) -> bool:
    return any(row.timestamp.year == year for row in rows)


def _ensure_datamart(station: Station, year: int, wind_dir: Path, opener: Opener) -> Path | None:
    path = _datamart_raw_path(wind_dir, station, year)
    if path.is_file() and _file_has_data_rows(path):
        return path
    body = _download_body(_datamart_url(station, year), opener)
    if body is None or not _has_data_rows(body):
        return None
    _write_bytes(path, body)
    return path


def _ensure_geomet(station: Station, year: int, wind_dir: Path, opener: Opener) -> Path | None:
    path = _geomet_raw_path(wind_dir, station, year)
    # A zero-byte file is the saved empty response. Reuse it; the station has no rows.
    if path.is_file():
        return path
    body = _download_body(_geomet_url(station.climate_id, year), opener)
    if body is None:
        return None
    _write_bytes(path, body)
    return path


def _guard_existing_observations(
    wind_dir: Path, years: Sequence[int], expected: Sequence[str]
) -> None:
    """Stop before any download when an observations file has a different set of cells.

    A corrupt hour column stops as well. The same check runs again after a backup station
    is chosen; the cell set does not change when one station replaces another.
    """
    expected_set = set(expected)
    for year in years:
        dest = _observations_path(wind_dir, year)
        if not dest.is_file() or dest.stat().st_size == 0:
            continue
        existing = _observation_cells(dest)
        if set(existing) != expected_set:
            raise DataError(
                f"{dest.name}: cell columns do not match the stations selected for this run; "
                "refusing to overwrite"
            )


def _years_to_fetch(
    wind_dir: Path,
    years: Sequence[int],
    selections: Sequence[Selection],
    previous_stations: dict[str, str] | None,
) -> list[int]:
    """Years that still need an observations file. A mismatched cell set stops the run.

    A file whose cells match is reused when each cell still has the station recorded in
    the previous mapping. A backup station for the same cell rewrites that file.
    """
    pending = []
    expected = [selection.grid_cell for selection in selections]
    expected_set = set(expected)
    stations_changed = previous_stations is not None and any(
        previous_stations.get(selection.grid_cell) != selection.station.climate_id
        for selection in selections
    )
    for year in years:
        dest = _observations_path(wind_dir, year)
        if not dest.is_file() or dest.stat().st_size == 0:
            pending.append(year)
            continue
        existing = _observation_cells(dest)
        if set(existing) != expected_set:
            raise DataError(
                f"{dest.name}: cell columns do not match the stations selected for this run; "
                "refusing to overwrite"
            )
        if stations_changed:
            print(
                f"{year}: station for a cell changed; rewriting {dest.name}",
                flush=True,
            )
            pending.append(year)
            continue
        print(f"{year}: {dest.name} matches {len(expected)} cells; skipping", flush=True)
    return pending


def _mapping_stations(path: Path) -> dict[str, str] | None:
    """Cell id to climate id from the mapping already on disk, or None when there is none."""
    if not path.is_file() or path.stat().st_size == 0:
        return None
    return {
        row["grid_cell"].strip(): row["climate_identifier"].strip()
        for row in read_csv(path, ("grid_cell", "climate_identifier"))
    }


def _observation_cells(path: Path) -> list[str]:
    """Cell ids from an observations file, after checking the 8760 hour column."""
    with path.open(newline="") as handle:
        reader = csv.reader(handle)
        header = next(reader, None)
        if not header or header[0] != HOUR_COLUMN:
            raise DataError(f"{path.name}: first column must be {HOUR_COLUMN!r}")
        cells = header[1:]
        if any(not cell.strip() for cell in cells):
            raise DataError(f"{path.name}: blank cell id in the header")
        if len(set(cells)) != len(cells):
            raise DataError(f"{path.name}: duplicate cell columns")
        for expected in range(1, HOURS_PER_YEAR + 1):
            row = next(reader, None)
            if row is None:
                raise DataError(f"{path.name}: expected {HOURS_PER_YEAR} hours, got {expected - 1}")
            if not row or row[0] != str(expected):
                got = row[0] if row else ""
                raise DataError(f"{path.name}: expected hour {expected}, got {got!r}")
            if len(row) != len(header):
                raise DataError(
                    f"{path.name}: hour {expected} has {len(row)} columns, expected {len(header)}"
                )
        if next(reader, None) is not None:
            raise DataError(f"{path.name}: more than {HOURS_PER_YEAR} hours")
    return cells


def _write_observations(
    path: Path, cell_ids: Sequence[str], columns: dict[str, list[str | None]]
) -> None:
    tmp = path.with_name(path.name + ".tmp")
    try:
        with tmp.open("w", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow([HOUR_COLUMN, *cell_ids])
            for hour in range(1, HOURS_PER_YEAR + 1):
                writer.writerow(
                    [hour, *[_speed_text(columns[cell_id][hour - 1]) for cell_id in cell_ids]]
                )
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def _write_mapping(path: Path, selections: Sequence[Selection]) -> None:
    rows = [
        {
            "grid_cell": selection.grid_cell,
            "climate_identifier": selection.station.climate_id,
            "station_name": selection.station.name,
            "province_code": selection.station.province,
            "latitude": selection.station.latitude,
            "longitude": selection.station.longitude,
            "distance_km": f"{selection.distance_km:.3f}",
            "in_cell": "yes" if selection.in_cell else "no",
            "datamart": "yes" if selection.datamart else "no",
        }
        for selection in selections
    ]
    write_csv_atomic(path, MAPPING_COLUMNS, rows)


def _candidates(cells: Sequence[Cell], stations: Sequence[Station]) -> list[Station]:
    """Stations inside a cell or within 50 km of a cell center. In-cell implies the latter."""
    cell_bands = _band_index(cells, lambda cell: cell.latitude)
    return [
        station
        for station in stations
        if any(_within_radius(cell, station) for cell in _near(cell_bands, station.latitude))
    ]


def _require_offsets(selections: Sequence[Selection]) -> None:
    for selection in selections:
        province = selection.station.province
        if province not in PROVINCE_UTC_OFFSET_HOURS:
            raise DataError(
                f"selected station {selection.station.climate_id} "
                f"({selection.station.name}) in {province} has no provincial UTC offset"
            )


def _best(cell: Cell, options: Sequence[Station], datamart_ids: set[str]) -> tuple[Station, float]:
    """Datamart beats GeoMet-only. Otherwise the closest station, then the climate id."""
    ranked = []
    for station in options:
        distance = haversine_km(cell.latitude, cell.longitude, station.latitude, station.longitude)
        preference = 0 if station.climate_id in datamart_ids else 1
        ranked.append((preference, distance, station.climate_id, station))
    ranked.sort()
    _, distance, _, station = ranked[0]
    return station, distance


def _selection(
    cell: Cell, station: Station, distance: float, datamart_ids: set[str], *, in_cell: bool
) -> Selection:
    return Selection(
        grid_cell=cell.grid_cell,
        station=station,
        distance_km=distance,
        in_cell=in_cell,
        datamart=station.climate_id in datamart_ids,
    )


def _within_radius(cell: Cell, station: Station) -> bool:
    if _far_apart(cell.latitude, cell.longitude, station.latitude, station.longitude):
        return False
    distance = haversine_km(cell.latitude, cell.longitude, station.latitude, station.longitude)
    return distance <= RADIUS_KM


def _far_apart(lat1: float, lon1: float, lat2: float, lon2: float) -> bool:
    """True only when the points are comfortably farther than 50 km apart."""
    if abs(lat1 - lat2) > 1.0:
        return True
    delta = abs(lon1 - lon2)
    if delta > 180:
        delta = 360 - delta
    return delta > 2.0


def _band_index[T](items: Iterable[T], latitude) -> dict[int, list[T]]:
    bands: dict[int, list[T]] = {}
    for item in items:
        bands.setdefault(math.floor(latitude(item)), []).append(item)
    return bands


def _near[T](bands: dict[int, list[T]], latitude: float) -> Iterable[T]:
    band = math.floor(latitude)
    for key in (band - 1, band, band + 1):
        yield from bands.get(key, ())


def _parse_wind_csv(
    text: str,
    columns: tuple[str, ...],
    stamp_column: str,
    speed_column: str,
    flag_column: str,
    where: str,
    *,
    climate_id: str | None,
    year: int,
) -> tuple[list[WindRow], FlagCounts]:
    reader = _csv_reader(text, where, columns)
    rows: list[WindRow] = []
    flags: FlagCounts = Counter()
    data_rows = 0
    for line, row in enumerate(reader, start=2):
        if _blank_row(row):
            continue
        data_rows += 1
        if data_rows >= GEOMET_LIMIT:
            raise DataError(
                f"{where}: {data_rows} data rows hit the {GEOMET_LIMIT} row limit; "
                "the file may be truncated"
            )
        if climate_id is not None:
            file_id = _text(row["Climate ID"])
            if file_id != climate_id:
                raise DataError(
                    f"{where}: row {line}: Climate ID is {file_id!r}, expected {climate_id!r}"
                )
        place = f"{where}: row {line}"
        timestamp = parse_timestamp(_text(row[stamp_column]), place)
        speed, flag = _parse_speed(
            row[speed_column], row[flag_column], f"{place} ({timestamp.isoformat(sep=' ')})"
        )
        if flag:
            flags[flag] += 1
        # The Datamart file is one local calendar year. GeoMet's window overlaps the next year.
        if climate_id is not None and timestamp.year != year:
            raise DataError(f"{place}: timestamp {timestamp.isoformat(sep=' ')} is not in {year}")
        if timestamp.year != year:
            continue
        rows.append(WindRow(timestamp, speed))
    return rows, flags


def parse_timestamp(text: str, where: str) -> datetime:
    """A naive timestamp. A trailing Z is UTC; any other offset is refused."""
    raw = text.strip()
    if raw.endswith(("Z", "z")):
        raw = raw[:-1]
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        raise DataError(f"{where}: cannot parse timestamp {text!r}") from None
    if parsed.tzinfo is not None:
        raise DataError(f"{where}: cannot parse timestamp {text!r}")
    return parsed


def _parse_speed(raw_speed: str | None, raw_flag: str | None, where: str) -> tuple[str | None, str]:
    """The speed text to store, and an unexpected flag (empty when the flag is blank or M).

    A blank speed or a flag of M is missing. Any other flag keeps the speed and is reported.
    """
    speed = _text(raw_speed)
    flag = _text(raw_flag)
    if flag == "M" or speed == "":
        return None, ""
    try:
        value = float(speed)
    except ValueError:
        raise DataError(f"{where}: wind speed is not a number: {speed!r}") from None
    if not math.isfinite(value) or value < 0:
        raise DataError(f"{where}: invalid wind speed {speed!r}")
    return speed, "" if flag == "" else flag


def _count_data_rows(path: Path, columns: Sequence[str]) -> int:
    reader = _csv_reader(_read_text(path, "utf-8-sig"), path.name, columns)
    total = 0
    for row in reader:
        if _blank_row(row):
            continue
        total += 1
        if total >= STATION_LIST_LIMIT:
            raise DataError(
                f"{path.name}: {total} stations hit the download limit of {STATION_LIST_LIMIT}; "
                "the list may be truncated"
            )
    if total == 0:
        raise DataError(f"{path.name}: no stations")
    return total


def _parse_station(row: dict[str, str | None], name: str, line: int) -> Station:
    where = f"{name}: row {line}"
    climate_id = _text(row["CLIMATE_IDENTIFIER"])
    if not climate_id:
        raise DataError(f"{where}: hourly station has no climate identifier")
    province = _text(row["PROV_STATE_TERR_CODE"])
    if not province:
        raise DataError(f"{where}: hourly station {climate_id} has no province")
    station_name = _text(row["STATION_NAME"])
    if not station_name:
        raise DataError(f"{where}: hourly station {climate_id} has no name")
    return Station(
        climate_id,
        station_name,
        province,
        _coordinate(row["y"], "latitude", name, climate_id),
        _coordinate(row["x"], "longitude", name, climate_id),
    )


def _last_year(text: str | None, name: str, line: int) -> int:
    raw = _text(text)
    if not raw:
        raise DataError(f"{name}: row {line}: hourly station has no HLY_LAST_DATE")
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        raise DataError(f"{name}: row {line}: cannot parse HLY_LAST_DATE {raw!r}") from None
    return parsed.year


def _coordinate(text: str | None, label: str, name: str, identity: str) -> float:
    try:
        value = float(_text(text))
    except ValueError:
        raise DataError(f"{name}: {identity}: {label} is not a number: {text!r}") from None
    limit = 90.0 if label == "latitude" else 180.0
    if not math.isfinite(value) or not -limit <= value <= limit:
        raise DataError(f"{name}: {identity}: {label} is out of range: {text!r}")
    return value


def _speeds_match(left: str | None, right: str | None) -> bool:
    if left is None or right is None:
        return left is None and right is None
    return float(left) == float(right)


def _speed_text(value: str | None) -> str:
    """Empty when the hour is missing. ``0`` is calm and must be kept."""
    return "" if value is None else value


def _csv_reader(text: str, where: str, columns: Sequence[str]) -> csv.DictReader:
    reader = csv.DictReader(text.splitlines())
    missing = [column for column in columns if column not in (reader.fieldnames or ())]
    if missing:
        raise DataError(f"{where}: missing required columns {missing}")
    return reader


def _read_text(path: Path, encoding: str) -> str:
    try:
        return path.read_text(encoding=encoding)
    except UnicodeError as error:
        raise DataError(f"{path.name}: cannot decode as {encoding}: {error}") from None


def _load_index(path: Path) -> dict[tuple[str, int], bool]:
    if not path.is_file():
        return {}
    index: dict[tuple[str, int], bool] = {}
    for row in read_csv(path, INDEX_COLUMNS):
        climate_id = row["climate_identifier"].strip()
        try:
            year = int(row["year"])
        except ValueError:
            raise DataError(f"{path.name}: year is not an integer: {row['year']!r}") from None
        flag = row["has_data"].strip()
        if flag not in ("yes", "no"):
            raise DataError(f"{path.name}: has_data must be yes or no, got {flag!r}")
        key = (climate_id, year)
        if key in index:
            raise DataError(f"{path.name}: duplicate row for {climate_id} {year}")
        index[key] = flag == "yes"
    return index


def _write_index(path: Path, index: dict[tuple[str, int], bool], current_year: int) -> None:
    rows = [
        {"climate_identifier": climate_id, "year": year, "has_data": "yes" if has else "no"}
        for (climate_id, year), has in sorted(index.items())
        if year < current_year
    ]
    write_csv_atomic(path, INDEX_COLUMNS, rows)


def _download_body(url: str, opener: Opener) -> bytes | None:
    """The response body, or None when the file is not there."""
    status, body = _get_with_retry(url, opener, None)
    if status == 404:
        return None
    if status in (200, 206):
        return body
    raise DataError(f"HTTP {status} for {url}")


def _get_with_retry(url: str, opener: Opener, headers: dict[str, str] | None) -> tuple[int, bytes]:
    status, body = 0, b""
    for attempt in (1, 2):
        status, body = _http_get(url, opener, headers)
        if status not in (502, 503, 504) or attempt == 2:
            return status, body
    return status, body


def _http_get(url: str, opener: Opener, headers: dict[str, str] | None = None) -> tuple[int, bytes]:
    request_headers = {"User-Agent": USER_AGENT}
    if headers:
        request_headers.update(headers)
    request = Request(url, headers=request_headers)
    try:
        with opener(request, timeout=TIMEOUT_S) as response:
            status = int(getattr(response, "status", None) or response.getcode())
            return status, response.read()
    except HTTPError as error:
        try:
            body = error.read()
        except OSError:
            body = b""
        finally:
            error.close()
        return error.code, body
    except URLError as error:
        raise DataError(f"request failed for {url}: {error.reason}") from None


def _has_data_rows(body: bytes) -> bool:
    """True when the CSV bytes contain a line after the header."""
    lines = body.decode("cp1252", errors="replace").splitlines()
    return any(line.strip() for line in lines[1:])


def _file_has_data_rows(path: Path) -> bool:
    with path.open("rb") as handle:
        return _has_data_rows(handle.read(4096))


def _write_bytes(path: Path, body: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_bytes(body)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def _datamart_url(station: Station, year: int) -> str:
    return DATAMART_URL.format(province=station.province, climate_id=station.climate_id, year=year)


def _geomet_url(climate_id: str, year: int) -> str:
    query = urlencode(
        {
            "f": "csv",
            "CLIMATE_IDENTIFIER": climate_id,
            "datetime": f"{year}-01-01T00:00:00Z/{year + 1}-01-02T00:00:00Z",
            "limit": GEOMET_LIMIT,
            "properties": (
                "UTC_DATE,LOCAL_DATE,WIND_SPEED,WIND_SPEED_FLAG,WIND_DIRECTION,WIND_DIRECTION_FLAG"
            ),
        }
    )
    return f"{GEOMET_URL}?{query}"


def _datamart_raw_path(wind_dir: Path, station: Station, year: int) -> Path:
    name = f"climate_hourly_{station.province}_{station.climate_id}_{year}_P1H.csv"
    return wind_dir / "raw" / "datamart" / station.province / name


def _geomet_raw_path(wind_dir: Path, station: Station, year: int) -> Path:
    return wind_dir / "raw" / "geomet" / f"{station.climate_id}_{year}.csv"


def _observations_path(wind_dir: Path, year: int) -> Path:
    return wind_dir / f"wind_observations_{year}.csv"


def _mapping_name(years: Sequence[int]) -> str:
    joined = "_".join(str(year) for year in years)
    return f"selected_stations_{joined}.csv"


def _reject_duplicate_ids(ids: Sequence[str], label: str, parse) -> None:
    seen: set[str] = set()
    for item in ids:
        try:
            parse(item)
        except ValueError:
            raise DataError(f"{label} {item!r} is not usable") from None
        if item in seen:
            raise DataError(f"duplicate {label} {item}")
        seen.add(item)


def _blank_row(row: dict[str, str | None]) -> bool:
    return all(not _text(value) for value in row.values())


def _text(value: str | None) -> str:
    return "" if value is None else value.strip()


if __name__ == "__main__":
    sys.exit(main())
