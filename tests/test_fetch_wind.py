"""Station selection and UTC alignment for the ECCC wind fetch."""

import csv
import importlib.util
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import date, datetime, timedelta
from email.message import EmailMessage
from io import BytesIO, StringIO
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlparse

from flux_match.errors import DataError
from flux_match.schema import HOURS_PER_YEAR

_SPEC = importlib.util.spec_from_file_location(
    "fetch_wind",
    Path(__file__).resolve().parents[1] / "src" / "wind-data" / "fetch_wind.py",
)
assert _SPEC is not None and _SPEC.loader is not None
fetch_wind = importlib.util.module_from_spec(_SPEC)
sys.modules["fetch_wind"] = fetch_wind
_SPEC.loader.exec_module(fetch_wind)

STATION_HEADER = (
    "x,y,STATION_NAME,PROV_STATE_TERR_CODE,CLIMATE_IDENTIFIER,HLY_LAST_DATE,HAS_HOURLY_DATA\n"
)
GEOMET_HEADER = "UTC_DATE,LOCAL_DATE,WIND_SPEED,WIND_SPEED_FLAG\n"


def geomet_series(value: str, *, missing: int = 0, year: int = 2025) -> bytes:
    """GeoMet CSV for a non-leap year. The first ``missing`` hours are absent."""
    start = datetime(year, 1, 1)
    rows = []
    for hour in range(missing, HOURS_PER_YEAR):
        stamp = start + timedelta(hours=hour)
        utc = stamp.strftime("%Y-%m-%dT%H:%M:%S")
        rows.append(f"{utc},{utc[:10]} {utc[11:]},{value},")
    body = GEOMET_HEADER
    if rows:
        body += "\n".join(rows) + "\n"
    return body.encode()


def station(climate_id, latitude, longitude, province="ON", name=None):
    return fetch_wind.Station(climate_id, name or climate_id, province, latitude, longitude)


def cell(grid_cell, latitude=0.0, longitude=0.0):
    return fetch_wind.Cell(str(grid_cell), latitude, longitude)


def station_csv_row(
    climate_id="ABC",
    latitude=45.0,
    longitude=-75.0,
    province="ON",
    name="Station",
    last="2026-06-01 00:00:00",
    hourly="Y",
):
    # Inventory x is longitude and y is latitude.
    return f"{longitude},{latitude},{name},{province},{climate_id},{last},{hourly}\n"


def write_observations(path: Path, cells: list[str], value: str = "1") -> None:
    with path.open("w", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["h", *cells])
        for hour in range(1, HOURS_PER_YEAR + 1):
            writer.writerow([hour, *([value] * len(cells))])


def http_error(code: int, url: str) -> HTTPError:
    return HTTPError(url, code, "error", EmailMessage(), BytesIO(b"missing"))


class Response:
    def __init__(self, body: bytes, status: int = 200) -> None:
        self._body = body
        self.status = status

    def read(self) -> bytes:
        return self._body

    def getcode(self) -> int:
        return self.status

    def __enter__(self) -> Response:
        return self

    def __exit__(self, *args: object) -> None:
        return None


class Router:
    """Serves a station list, Datamart probes, and one GeoMet body."""

    def __init__(
        self,
        stations: bytes,
        *,
        count: int,
        datamart: bytes | None = None,
        geomet: bytes | None = None,
        geomet_by_id: dict[str, bytes] | None = None,
    ) -> None:
        self.stations = stations
        self.count = count
        self.datamart = datamart
        self.geomet = geomet
        self.geomet_by_id = geomet_by_id
        self.urls: list[str] = []

    def __call__(self, request, timeout=None):
        url = request.full_url
        self.urls.append(url)
        if "climate-stations" in url and "f=json" in url:
            return Response(json.dumps({"numberMatched": self.count}).encode())
        if "climate-stations" in url:
            return Response(self.stations)
        if "dd.weather.gc.ca" in url:
            if self.datamart is None:
                raise http_error(404, url)
            status = 206 if request.has_header("Range") else 200
            return Response(self.datamart, status)
        if "climate-hourly" in url:
            return Response(self._geomet_body(url))
        raise AssertionError(url)

    def _geomet_body(self, url: str) -> bytes:
        if self.geomet_by_id is not None:
            climate_id = parse_qs(urlparse(url).query).get("CLIMATE_IDENTIFIER", [""])[0]
            if climate_id not in self.geomet_by_id:
                raise AssertionError(url)
            return self.geomet_by_id[climate_id]
        if self.geomet is None:
            raise AssertionError(url)
        return self.geomet


class MissingLimitTest(unittest.TestCase):
    def test_ten_percent_of_the_year_is_876_hours(self):
        self.assertFalse(fetch_wind.exceeds_missing_limit(0, 0))
        self.assertTrue(fetch_wind.exceeds_missing_limit(1, 0))
        self.assertFalse(fetch_wind.exceeds_missing_limit(875, 10))
        self.assertTrue(fetch_wind.exceeds_missing_limit(876, 10))
        self.assertFalse(fetch_wind.exceeds_missing_limit(876, 20))
        self.assertFalse(fetch_wind.exceeds_missing_limit(8759, 100))
        self.assertTrue(fetch_wind.exceeds_missing_limit(8760, 100))

    def test_the_limit_must_be_a_percentage(self):
        self.assertEqual(fetch_wind.normalize_missing_limit(10), 10.0)
        with self.assertRaisesRegex(DataError, "between 0 and 100"):
            fetch_wind.normalize_missing_limit(101)
        with self.assertRaisesRegex(DataError, "number"):
            fetch_wind.normalize_missing_limit(True)  # type: ignore[arg-type]
        with self.assertRaisesRegex(DataError, "number"):
            fetch_wind.normalize_missing_limit(float("nan"))


class SummaryTest(unittest.TestCase):
    def test_sample_coverage_line(self):
        self.assertEqual(
            fetch_wind.selection_summary(945, 2984),
            "Station selection: 945/2984 cells with a selected weather station (31.7%)",
        )


class CellGeometryTest(unittest.TestCase):
    def test_rectangle_is_half_open_on_the_north_and_east(self):
        here = cell(1)
        self.assertTrue(fetch_wind.cell_contains(here, 0.0, 0.0))
        self.assertTrue(fetch_wind.cell_contains(here, -0.25, -0.3125))
        self.assertFalse(fetch_wind.cell_contains(here, 0.25, 0.0))
        self.assertFalse(fetch_wind.cell_contains(here, 0.0, 0.3125))

    def test_boundary_station_belongs_to_the_eastern_cell(self):
        west = cell(1, 0.0, 0.0)
        east = cell(2, 0.0, 0.625)
        chosen = fetch_wind.select_stations([west, east], [station("S", 0.0, 0.3125)], set())
        self.assertEqual([item.grid_cell for item in chosen], ["2"])
        self.assertTrue(chosen[0].in_cell)


class SelectionTest(unittest.TestCase):
    def test_datamart_beats_a_closer_station_and_the_loser_can_move(self):
        # 0.22° is inside the western cell and about 45 km from the eastern center.
        west = cell(1, 0.0, 0.0)
        east = cell(2, 0.0, 0.625)
        geomet = station("GM", 0.0, 0.22)
        datamart = station("DM", 0.0, 0.30)
        self.assertLess(
            fetch_wind.haversine_km(0.0, 0.0, 0.0, 0.22),
            fetch_wind.haversine_km(0.0, 0.0, 0.0, 0.30),
        )
        self.assertLessEqual(fetch_wind.haversine_km(0.0, 0.625, 0.0, 0.22), 50.0)
        self.assertTrue(fetch_wind.cell_contains(west, 0.0, 0.30))
        self.assertFalse(fetch_wind.cell_contains(east, 0.0, 0.22))

        chosen = fetch_wind.select_stations([east, west], [geomet, datamart], {"DM"})
        by_cell = {item.grid_cell: item for item in chosen}
        self.assertEqual(by_cell["1"].station.climate_id, "DM")
        self.assertTrue(by_cell["1"].in_cell)
        self.assertTrue(by_cell["1"].datamart)
        self.assertEqual(by_cell["2"].station.climate_id, "GM")
        self.assertFalse(by_cell["2"].in_cell)
        self.assertFalse(by_cell["2"].datamart)

    def test_in_cell_station_is_not_replaced_by_a_nearby_datamart_station(self):
        here = cell(1)
        geomet = station("GM", 0.0, 0.0)
        datamart = station("DM", 0.40, 0.0)
        self.assertFalse(fetch_wind.cell_contains(here, 0.40, 0.0))
        self.assertLessEqual(fetch_wind.haversine_km(0.0, 0.0, 0.40, 0.0), 50.0)
        chosen = fetch_wind.select_stations([here], [geomet, datamart], {"DM"})
        self.assertEqual([item.station.climate_id for item in chosen], ["GM"])

    def test_a_filled_cell_does_not_give_its_station_to_a_neighbour(self):
        # 0.625° at 45°N is about 49 km, so the eastern station is a legal backup.
        here = cell(1, 45.0, 0.0)
        east = cell(2, 45.0, 0.625)
        keeper = station("KEEP", 45.0, 0.625)
        backup = station("BAK", 45.05, 0.0)
        distance = fetch_wind.haversine_km(
            here.latitude, here.longitude, keeper.latitude, keeper.longitude
        )
        self.assertLessEqual(distance, 50)
        stolen = fetch_wind.select_stations([here, east], [keeper], set(), filled={"2"})
        self.assertEqual(
            [(item.grid_cell, item.station.climate_id) for item in stolen], [("1", "KEEP")]
        )
        kept = fetch_wind.select_stations(
            [here, east], [keeper, backup], set(), taken={"KEEP"}, filled={"2"}
        )
        self.assertEqual(
            [(item.grid_cell, item.station.climate_id) for item in kept], [("1", "BAK")]
        )

    def test_closer_datamart_station_wins_and_climate_id_breaks_a_tie(self):
        here = cell(1)
        closer = fetch_wind.select_stations(
            [here], [station("A", 0.0, 0.1), station("B", 0.0, 0.2)], {"A", "B"}
        )
        self.assertEqual(closer[0].station.climate_id, "A")
        tied = fetch_wind.select_stations(
            [here], [station("B", 0.0, 0.0), station("A", 0.0, 0.0)], {"A", "B"}
        )
        self.assertEqual(tied[0].station.climate_id, "A")

    def test_pass_two_walks_grid_cells_in_order(self):
        # The station sits between the cells, inside neither, and within 50 km of both.
        left = cell(1, 0.0, 0.0)
        right = cell(2, 0.0, 0.70)
        shared = station("S", 0.0, 0.35)
        self.assertFalse(fetch_wind.cell_contains(left, 0.0, 0.35))
        self.assertFalse(fetch_wind.cell_contains(right, 0.0, 0.35))
        chosen = fetch_wind.select_stations([right, left], [shared], set())
        self.assertEqual([item.grid_cell for item in chosen], ["1"])

    def test_station_beyond_50_km_is_omitted(self):
        near = station("N", _latitude_km(49), 0.0)
        far = station("F", _latitude_km(51), 0.0)
        self.assertLess(fetch_wind.haversine_km(0, 0, near.latitude, 0), 50)
        self.assertGreater(fetch_wind.haversine_km(0, 0, far.latitude, 0), 50)
        chosen = fetch_wind.select_stations([cell(1)], [far, near], set())
        self.assertEqual([item.station.climate_id for item in chosen], ["N"])
        self.assertFalse(chosen[0].in_cell)
        self.assertEqual(fetch_wind.select_stations([cell(1)], [far], set()), [])

    def test_overlapping_cells_fail(self):
        with self.assertRaisesRegex(DataError, "more than one grid cell"):
            fetch_wind.select_stations([cell(1), cell(2)], [station("A", 0.0, 0.0)], set())


class SeriesTest(unittest.TestCase):
    def test_local_hour_shifts_like_demand_and_keeps_calm(self):
        rows, flags = fetch_wind.parse_datamart(
            "\n".join(
                [
                    '"Date/Time (LST)","Climate ID","Wind Spd (km/h)","Wind Spd Flag"',
                    '"2025-01-01 00:00","ABC","0",""',
                    '"2025-01-01 01:00","ABC","5","M"',
                    '"2025-01-01 02:00","ABC","4","E"',
                ]
            )
            + "\n",
            "ABC",
            2025,
            "datamart.csv",
        )
        self.assertEqual(flags, {"E": 1})
        # Ontario is UTC-5, so local hour 1 is UTC hour 6.
        series = fetch_wind.series_from_rows(rows, 2025, offset=-5, where="datamart.csv")
        self.assertEqual(series[5], "0")
        self.assertIsNone(series[6])
        self.assertEqual(series[7], "4")
        self.assertEqual(len(series), HOURS_PER_YEAR)

    def test_leap_day_is_dropped_before_the_shift(self):
        rows = [
            fetch_wind.WindRow(datetime(2024, 1, 1, 0, 0), "1"),
            fetch_wind.WindRow(datetime(2024, 2, 29, 0, 0), "9"),
            fetch_wind.WindRow(datetime(2024, 3, 1, 0, 0), "4"),
        ]
        series = fetch_wind.series_from_rows(rows, 2024, offset=-5, where="leap.csv")
        self.assertEqual(series[5], "1")
        self.assertEqual(series[1421], "4")
        self.assertNotIn("9", series)
        self.assertEqual(series.count("4"), 1)

    def test_newfoundland_uses_local_time_including_the_half_hour(self):
        text = (
            GEOMET_HEADER
            + "2025-01-01T03:30:00,2025-01-01 00:00:00,6,\n"
            + "2025-12-31T03:00:00,2025-12-31 23:30:00,8,\n"
        )
        rows, _flags = fetch_wind.parse_geomet(text, "NL", 2025, "nl.csv")
        series = fetch_wind.series_from_rows(rows, 2025, offset=-4, where="nl.csv")
        # Local 00:00 is UTC hour-ending 5. UTC_DATE 03:30 would have been the previous hour.
        self.assertEqual(series[4], "6")
        self.assertEqual(series[3], "8")
        self.assertIsNone(series[0])

    def test_other_provinces_use_geomet_utc_date(self):
        text = GEOMET_HEADER + "2025-01-01T12:00:00,2025-01-01 00:00:00,9,\n"
        rows, _flags = fetch_wind.parse_geomet(text, "ON", 2025, "on.csv")
        series = fetch_wind.series_from_rows(rows, 2025, offset=None, where="on.csv")
        self.assertEqual(series[12], "9")
        self.assertIsNone(series[5])

    def test_an_empty_geomet_body_is_no_observations(self):
        rows, flags = fetch_wind.parse_geomet("", "AB", 2025, "3016860_2025.csv")
        self.assertEqual(rows, [])
        self.assertEqual(flags, {})

    def test_different_speeds_in_one_hour_fail_and_the_same_speed_does_not(self):
        clash = [
            fetch_wind.WindRow(datetime(2025, 1, 1, 0, 0), "3"),
            fetch_wind.WindRow(datetime(2025, 1, 1, 0, 30), "4"),
        ]
        with self.assertRaisesRegex(DataError, "two different wind speeds"):
            fetch_wind.series_from_rows(clash, 2025, offset=None, where="dup.csv")
        same = [
            fetch_wind.WindRow(datetime(2025, 1, 1, 0, 0), "3"),
            fetch_wind.WindRow(datetime(2025, 1, 1, 0, 30), "3.0"),
        ]
        series = fetch_wind.series_from_rows(same, 2025, offset=None, where="dup.csv")
        self.assertEqual(series[0], "3")

    def test_unparseable_timestamp_and_wrong_datamart_year_fail(self):
        with self.assertRaisesRegex(DataError, "cannot parse timestamp"):
            fetch_wind.parse_geomet(
                GEOMET_HEADER + "not-a-date,2025-01-01 00:00:00,1,\n", "ON", 2025, "bad.csv"
            )
        with self.assertRaisesRegex(DataError, "not in 2025"):
            fetch_wind.parse_datamart(
                '"Date/Time (LST)","Climate ID","Wind Spd (km/h)","Wind Spd Flag"\n'
                '"2024-01-01 00:00","ABC","1",""\n',
                "ABC",
                2025,
                "year.csv",
            )

    def test_datamart_header_is_windows_1252(self):
        path = Path(self.id().replace(".", "_") + ".csv")
        self.addCleanup(path.unlink, missing_ok=True)
        text = (
            '"Date/Time (LST)","Climate ID","Wind Spd (km/h)","Wind Spd Flag","Temp (\u00b0C)"\n'
            '"2025-01-01 00:00","ABC","7",""\n'
        )
        path.write_bytes(text.encode("cp1252"))
        rows, _flags = fetch_wind.load_datamart(path, "ABC", 2025)
        self.assertEqual(rows[0].speed, "7")


class StationListTest(unittest.TestCase):
    def test_filters_hourly_record_province_and_duplicate_ids(self):
        path = Path(self.id().replace(".", "_") + ".csv")
        self.addCleanup(path.unlink, missing_ok=True)
        path.write_text(
            STATION_HEADER
            + station_csv_row(climate_id="KEEP", name="Keep")
            + station_csv_row(climate_id="OLD", last="2020-12-31 00:00:00")
            + station_csv_row(climate_id="DATED", hourly="N", last="2026-06-01 00:00:00")
            + station_csv_row(climate_id="DAILY", hourly="N", last="")
            + station_csv_row(climate_id="BLANK", hourly="", last="2026-06-01 00:00:00")
            + station_csv_row(climate_id="NORTH", province="YT", name="North")
            + station_csv_row(climate_id="NODATE", hourly="", last=""),
            encoding="utf-8",
        )
        stderr = StringIO()
        with redirect_stderr(stderr):
            stations, total = fetch_wind.load_stations(path)
        self.assertEqual(total, 7)
        # HAS_HOURLY_DATA=N does not drop a station that still has an hourly end date.
        self.assertEqual({item.climate_id for item in stations}, {"KEEP", "DATED", "BLANK"})
        self.assertIn("YT 1", stderr.getvalue())

        path.write_text(
            STATION_HEADER + station_csv_row(climate_id="A") + station_csv_row(climate_id="A"),
            encoding="utf-8",
        )
        with self.assertRaisesRegex(DataError, "duplicate climate identifier A"):
            fetch_wind.load_stations(path)


class NormalizeYearsTest(unittest.TestCase):
    def test_years_are_sorted_and_rejected_when_repeated_or_out_of_range(self):
        self.assertEqual(fetch_wind.normalize_years([2025, 2024]), (2024, 2025))
        with self.assertRaisesRegex(DataError, "repeated"):
            fetch_wind.normalize_years([2025, 2025])
        with self.assertRaisesRegex(DataError, "outside"):
            fetch_wind.normalize_years([1800])
        with self.assertRaisesRegex(DataError, "integer"):
            fetch_wind.normalize_years([True])  # type: ignore[list-item]


class FetchRunTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.wind = Path(tmp.name) / "wind"
        self.wind.mkdir()
        self.grid = Path(tmp.name) / "grid_cell_info.csv"
        with self.grid.open("w", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(["grid_cell", "latitude", "longitude"])
            writer.writerow(["7", "45.0", "-75.0"])

    def test_geomet_fallback_preserves_calm_and_writes_the_mapping(self):
        inventory = (STATION_HEADER + station_csv_row()).encode()
        geomet = (GEOMET_HEADER + "2025-01-01T00:00:00,2025-01-01 05:00:00,0,\n").encode()
        router = Router(inventory, count=1, geomet=geomet)
        stdout, stderr = StringIO(), StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            fetch_wind.run(
                [2025],
                wind_dir=self.wind,
                grid_cell_info=self.grid,
                opener=router,
                workers=1,
                today=date(2026, 6, 1),
            )
        output = (self.wind / "wind_observations_2025.csv").read_text().splitlines()
        self.assertEqual(output[0], "h,7")
        self.assertEqual(output[1], "1,0")
        self.assertEqual(output[2], "2,")
        self.assertEqual(len(output), HOURS_PER_YEAR + 1)
        self.assertIn("8759 missing hours (0 cells with no observations)", stderr.getvalue())
        self.assertIn(
            "Station selection: 1/1 cells with a selected weather station (100.0%)",
            stdout.getvalue(),
        )
        mapping = (self.wind / "selected_stations_2025.csv").read_text()
        self.assertIn("ABC", mapping)
        self.assertTrue((self.wind / "raw" / "geomet" / "ABC_2025.csv").is_file())
        self.assertNotIn("climate-hourly", router.urls[0])
        self.assertTrue(any("climate-hourly" in url for url in router.urls))
        self.assertFalse(
            (self.wind / "raw" / "datamart").exists()
            and any((self.wind / "raw" / "datamart").rglob("*.csv"))
        )

    def test_datamart_file_is_used_when_it_has_a_data_row(self):
        inventory = (STATION_HEADER + station_csv_row()).encode()
        body = (
            '"Date/Time (LST)","Climate ID","Wind Spd (km/h)","Wind Spd Flag"\n'
            '"2025-01-01 00:00","ABC","7",""\n'
        ).encode("cp1252")
        router = Router(inventory, count=1, datamart=body, geomet=b"unused")
        with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            fetch_wind.run(
                [2025],
                wind_dir=self.wind,
                grid_cell_info=self.grid,
                opener=router,
                workers=1,
                today=date(2026, 6, 1),
            )
        output = (self.wind / "wind_observations_2025.csv").read_text().splitlines()
        self.assertEqual(output[6], "6,7")
        self.assertFalse(any("climate-hourly" in url for url in router.urls))
        saved = self.wind / "raw" / "datamart" / "ON" / "climate_hourly_ON_ABC_2025_P1H.csv"
        self.assertEqual(saved.read_bytes(), body)

    def test_header_only_datamart_falls_back_to_geomet(self):
        inventory = (STATION_HEADER + station_csv_row()).encode()
        geomet = (GEOMET_HEADER + "2025-01-01T00:00:00,2025-01-01 00:00:00,3,\n").encode()
        router = Router(inventory, count=1, datamart=b"header-only\n", geomet=geomet)
        with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            fetch_wind.run(
                [2025],
                wind_dir=self.wind,
                grid_cell_info=self.grid,
                opener=router,
                workers=1,
                today=date(2026, 6, 1),
            )
        self.assertTrue(any("climate-hourly" in url for url in router.urls))
        hour1 = (self.wind / "wind_observations_2025.csv").read_text().splitlines()[1]
        self.assertEqual(hour1, "1,3")

    def test_empty_geomet_response_leaves_the_hours_blank(self):
        inventory = (STATION_HEADER + station_csv_row()).encode()
        router = Router(inventory, count=1, geomet=b"")
        stdout, stderr = StringIO(), StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            fetch_wind.run(
                [2025],
                wind_dir=self.wind,
                grid_cell_info=self.grid,
                opener=router,
                workers=1,
                today=date(2026, 6, 1),
            )
        saved = self.wind / "raw" / "geomet" / "ABC_2025.csv"
        self.assertEqual(saved.read_bytes(), b"")
        self.assertIn("exceeds the 10% missing-hour limit", stdout.getvalue())
        self.assertIn("keeping ABC", stdout.getvalue())
        self.assertNotIn("GeoMet returned no hourly rows", stderr.getvalue())
        self.assertIn("8760 missing hours (1 cells with no observations)", stderr.getvalue())
        lines = (self.wind / "wind_observations_2025.csv").read_text().splitlines()
        self.assertEqual(lines[0], "h,7")
        self.assertEqual(lines[1], "1,")
        self.assertEqual(len(lines), HOURS_PER_YEAR + 1)

        (self.wind / "wind_observations_2025.csv").unlink()
        with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            fetch_wind.run(
                [2025],
                wind_dir=self.wind,
                grid_cell_info=self.grid,
                opener=_boom,
                workers=1,
                today=date(2026, 6, 1),
            )
        self.assertTrue((self.wind / "wind_observations_2025.csv").is_file())

    def test_a_station_with_no_hourly_data_is_replaced(self):
        inventory = (
            STATION_HEADER
            + station_csv_row(climate_id="ABC", name="Empty")
            + station_csv_row(climate_id="BAK", latitude=45.05, name="Backup")
        ).encode()
        backup = geomet_series("6")
        router = Router(inventory, count=2, geomet_by_id={"ABC": b"", "BAK": backup})
        (self.wind / "selected_stations_2025.csv").write_text(
            "grid_cell,climate_identifier\n7,ABC\n", encoding="utf-8"
        )
        dest = self.wind / "wind_observations_2025.csv"
        write_observations(dest, ["7"], value="1")
        stdout, stderr = StringIO(), StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            fetch_wind.run(
                [2025],
                wind_dir=self.wind,
                grid_cell_info=self.grid,
                opener=router,
                workers=1,
                today=date(2026, 6, 1),
            )
        self.assertNotIn("GeoMet returned no hourly rows", stderr.getvalue())
        self.assertIn("looking for another station", stdout.getvalue())
        self.assertIn("selected BAK (Backup) in place of ABC", stdout.getvalue())
        self.assertIn("rewriting wind_observations_2025.csv", stdout.getvalue())
        lines = dest.read_text().splitlines()
        self.assertEqual(lines[1], "1,6")
        mapping = (self.wind / "selected_stations_2025.csv").read_text()
        self.assertIn("BAK", mapping)
        self.assertNotIn("ABC", mapping)

    def test_a_neighbour_cell_keeps_its_station_when_this_cell_is_empty(self):
        self._write_grid([("7", 45.0, -75.0), ("8", 45.0, -74.375)])
        inventory = (
            STATION_HEADER
            + station_csv_row(climate_id="EMPTY", name="Empty")
            + station_csv_row(climate_id="KEEP", latitude=45.0, longitude=-74.375, name="Keeper")
        ).encode()
        keeper = geomet_series("8")
        router = Router(inventory, count=2, geomet_by_id={"EMPTY": b"", "KEEP": keeper})
        stdout = StringIO()
        with redirect_stdout(stdout), redirect_stderr(StringIO()):
            fetch_wind.run(
                [2025],
                wind_dir=self.wind,
                grid_cell_info=self.grid,
                opener=router,
                workers=1,
                today=date(2026, 6, 1),
            )
        self.assertIn(
            "no other station is within the 10% missing-hour limit; keeping EMPTY",
            stdout.getvalue(),
        )
        lines = (self.wind / "wind_observations_2025.csv").read_text().splitlines()
        self.assertEqual(lines[0], "h,7,8")
        self.assertEqual(lines[1], "1,,8")
        mapping = (self.wind / "selected_stations_2025.csv").read_text()
        self.assertIn("EMPTY", mapping)
        self.assertIn("KEEP", mapping)

    def test_ten_percent_missing_is_replaced_unless_the_limit_is_looser(self):
        inventory = (
            STATION_HEADER
            + station_csv_row(climate_id="ABC", name="Gappy")
            + station_csv_row(climate_id="BAK", latitude=45.05, name="Backup")
        ).encode()
        gappy = geomet_series("4", missing=876)
        router = Router(inventory, count=2, geomet_by_id={"ABC": gappy, "BAK": geomet_series("6")})
        stdout = StringIO()
        with redirect_stdout(stdout), redirect_stderr(StringIO()):
            fetch_wind.run(
                [2025],
                wind_dir=self.wind,
                grid_cell_info=self.grid,
                opener=router,
                workers=1,
                today=date(2026, 6, 1),
            )
        self.assertIn("2025 876/8760 (10.0%)", stdout.getvalue())
        self.assertIn("selected BAK (Backup) in place of ABC", stdout.getvalue())
        lines = (self.wind / "wind_observations_2025.csv").read_text().splitlines()
        self.assertEqual(lines[1], "1,6")
        mapping = (self.wind / "selected_stations_2025.csv").read_text()
        self.assertIn("BAK", mapping)
        self.assertNotIn("ABC", mapping)

        with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            fetch_wind.run(
                [2025],
                wind_dir=self.wind,
                grid_cell_info=self.grid,
                opener=_boom,
                workers=1,
                today=date(2026, 6, 1),
                max_missing_percent=20,
            )
        lines = (self.wind / "wind_observations_2025.csv").read_text().splitlines()
        self.assertEqual(lines[1], "1,")
        self.assertEqual(lines[877], "877,4")
        mapping = (self.wind / "selected_stations_2025.csv").read_text()
        self.assertIn("ABC", mapping)
        self.assertNotIn("BAK", mapping)

    def test_just_under_ten_percent_missing_is_kept(self):
        inventory = (
            STATION_HEADER
            + station_csv_row(climate_id="ABC", name="Gappy")
            + station_csv_row(climate_id="BAK", latitude=45.05, name="Backup")
        ).encode()
        router = Router(
            inventory,
            count=2,
            geomet_by_id={"ABC": geomet_series("4", missing=875), "BAK": geomet_series("6")},
        )
        stdout = StringIO()
        with redirect_stdout(stdout), redirect_stderr(StringIO()):
            fetch_wind.run(
                [2025],
                wind_dir=self.wind,
                grid_cell_info=self.grid,
                opener=router,
                workers=1,
                today=date(2026, 6, 1),
            )
        self.assertNotIn("looking for another station", stdout.getvalue())
        lines = (self.wind / "wind_observations_2025.csv").read_text().splitlines()
        self.assertEqual(lines[875], "875,")
        self.assertEqual(lines[876], "876,4")
        mapping = (self.wind / "selected_stations_2025.csv").read_text()
        self.assertIn("ABC", mapping)
        self.assertNotIn("BAK", mapping)

    def test_matching_observations_skip_the_download(self):
        self._seed_station_and_index()
        dest = self.wind / "wind_observations_2025.csv"
        write_observations(dest, ["7"], value="4")
        before = dest.read_bytes()
        stdout = StringIO()
        with redirect_stdout(stdout), redirect_stderr(StringIO()):
            fetch_wind.run(
                [2025],
                wind_dir=self.wind,
                grid_cell_info=self.grid,
                opener=_boom,
                workers=1,
                today=date(2026, 6, 1),
            )
        self.assertIn("matches 1 cells; skipping", stdout.getvalue())
        self.assertEqual(dest.read_bytes(), before)

    def test_a_different_cell_set_is_not_overwritten(self):
        self._seed_station_and_index()
        dest = self.wind / "wind_observations_2025.csv"
        write_observations(dest, ["999"])
        before = dest.read_bytes()
        with (
            self.assertRaisesRegex(DataError, "refusing to overwrite"),
            redirect_stdout(StringIO()),
            redirect_stderr(StringIO()),
        ):
            fetch_wind.run(
                [2025],
                wind_dir=self.wind,
                grid_cell_info=self.grid,
                opener=_boom,
                workers=1,
                today=date(2026, 6, 1),
            )
        self.assertEqual(dest.read_bytes(), before)

    def test_corrupt_hours_stop_the_run(self):
        self._seed_station_and_index()
        dest = self.wind / "wind_observations_2025.csv"
        dest.write_text("h,7\n1,1\n3,1\n")
        with (
            self.assertRaisesRegex(DataError, "expected hour 2"),
            redirect_stdout(StringIO()),
            redirect_stderr(StringIO()),
        ):
            fetch_wind.run(
                [2025],
                wind_dir=self.wind,
                grid_cell_info=self.grid,
                opener=_boom,
                workers=1,
                today=date(2026, 6, 1),
            )

    def test_a_past_year_probe_is_cached_and_the_current_year_is_not(self):
        inventory = (STATION_HEADER + station_csv_row()).encode()
        geomet = (GEOMET_HEADER + "2025-01-01T00:00:00,2025-01-01 00:00:00,2,\n").encode()
        first = Router(inventory, count=1, geomet=geomet)
        with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            fetch_wind.run(
                [2025],
                wind_dir=self.wind,
                grid_cell_info=self.grid,
                opener=first,
                workers=1,
                today=date(2026, 6, 1),
            )
        (self.wind / "wind_observations_2025.csv").unlink()
        with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            fetch_wind.run(
                [2025],
                wind_dir=self.wind,
                grid_cell_info=self.grid,
                opener=_boom,
                workers=1,
                today=date(2026, 6, 1),
            )
        self.assertTrue((self.wind / "wind_observations_2025.csv").is_file())

        (self.wind / "wind_observations_2025.csv").unlink()
        second = Router(inventory, count=1, geomet=geomet)
        with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            fetch_wind.run(
                [2025],
                wind_dir=self.wind,
                grid_cell_info=self.grid,
                opener=second,
                workers=1,
                today=date(2025, 6, 1),
            )
        self.assertTrue(any("dd.weather.gc.ca" in url for url in second.urls))

    def test_station_list_count_must_match(self):
        inventory = (STATION_HEADER + station_csv_row()).encode()
        router = Router(inventory, count=2, geomet=b"unused")
        with (
            self.assertRaisesRegex(DataError, "reports 2"),
            redirect_stdout(StringIO()),
            redirect_stderr(StringIO()),
        ):
            fetch_wind.run(
                [2025],
                wind_dir=self.wind,
                grid_cell_info=self.grid,
                opener=router,
                workers=1,
                today=date(2026, 6, 1),
            )
        self.assertFalse((self.wind / "climate_stations.csv").exists())

    def _seed_station_and_index(self) -> None:
        (self.wind / "climate_stations.csv").write_text(
            STATION_HEADER + station_csv_row(), encoding="utf-8"
        )
        (self.wind / "datamart_index.csv").write_text(
            "climate_identifier,year,has_data\nABC,2025,no\n", encoding="utf-8"
        )
        raw = self.wind / "raw" / "geomet" / "ABC_2025.csv"
        raw.parent.mkdir(parents=True)
        raw.write_text(
            GEOMET_HEADER + "2025-01-01T00:00:00,2025-01-01 00:00:00,4,\n", encoding="utf-8"
        )

    def _write_grid(self, rows: list[tuple[str, float, float]]) -> None:
        with self.grid.open("w", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(["grid_cell", "latitude", "longitude"])
            writer.writerows(rows)


def _latitude_km(km: float) -> float:
    """Latitude north of the equator whose great-circle distance is about `km`."""
    guess = km / 111.0
    for _ in range(12):
        actual = fetch_wind.haversine_km(0.0, 0.0, guess, 0.0)
        guess *= km / actual
    return guess


def _boom(*_args, **_kwargs):
    raise AssertionError("network used")


if __name__ == "__main__":
    unittest.main()
