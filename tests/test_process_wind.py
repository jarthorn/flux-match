"""Coverage cutoff, missing hours, and the single-series wind report."""

import csv
import importlib.util
import math
import statistics
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
from io import StringIO
from pathlib import Path

from flux_match.errors import DataError
from flux_match.viz.cf_stats import ALL_CELLS_COLUMN

_SPEC = importlib.util.spec_from_file_location(
    "process_wind",
    Path(__file__).resolve().parents[1] / "src" / "wind-data" / "process_wind.py",
)
assert _SPEC is not None and _SPEC.loader is not None
process_wind = importlib.util.module_from_spec(_SPEC)
sys.modules["process_wind"] = process_wind
_SPEC.loader.exec_module(process_wind)

GRID_HEADER = "grid_cell,longitude,latitude,balancing_area,province\n"


def _missing(value: object) -> bool:
    return value is None or (isinstance(value, float) and math.isnan(value))


class TempDirTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def write(self, name: str, text: str) -> Path:
        path = self.dir / name
        path.write_text(text)
        return path

    def write_inputs(
        self,
        grid_rows: list[tuple[str, str]],
        columns: list[str],
        series: dict[str, list[str]],
    ) -> tuple[Path, Path]:
        grid = self.write(
            "grid.csv",
            GRID_HEADER + "".join(f"{cell},0,0,{area},X\n" for cell, area in grid_rows),
        )
        hours = len(series[columns[0]])
        lines = ["h," + ",".join(columns)]
        for hour in range(hours):
            lines.append(f"{hour + 1}," + ",".join(series[cell][hour] for cell in columns))
        observations = self.write("wind.csv", "\n".join(lines) + "\n")
        return observations, grid


class MinimumAndPathsTest(unittest.TestCase):
    def test_ninety_percent_of_a_year_is_7884(self):
        self.assertEqual(process_wind.min_observed_hours(8760), 7884)
        self.assertEqual(process_wind.min_observed_hours(10), 9)
        self.assertEqual(process_wind.min_observed_hours(4), 4)

    def test_output_and_observations_paths(self):
        written = process_wind.output_path(2025, datetime(2026, 12, 9, 7, 32))
        self.assertEqual(written.name, "wind-stats-2025-20261209-0732")
        self.assertEqual(written.parent.name, "output")
        source = process_wind.observations_path(2025)
        self.assertEqual(source.name, "wind_observations_2025.csv")
        self.assertEqual(source.parent.name, "wind")
        self.assertEqual(source.parent.parent.name, "eccc")

    def test_year_must_be_an_integer_in_range(self):
        with self.assertRaisesRegex(DataError, "integer"):
            process_wind.normalize_year(True)  # type: ignore[arg-type]
        with self.assertRaisesRegex(DataError, "outside"):
            process_wind.normalize_year(1899)


class WindStatsTest(TempDirTest):
    def test_gaps_quartiles_duration_and_report(self):
        # File columns are not in grid order. Cell 1 and 2 miss hour 5 and still
        # clear the 9-hour cutoff. Cell 3 is observed every hour.
        series = {
            "1": ["10", "8", "6", "4", "", "2", "1", "0", "0", "0"],
            "2": ["20", "18", "16", "14", "", "12", "10", "8", "6", "4"],
            "3": ["5", "5", "5", "5", "4", "5", "5", "5", "5", "5"],
        }
        observed = {
            "1": [10.0, 8.0, 6.0, 4.0, 2.0, 1.0, 0.0, 0.0, 0.0],
            "2": [20.0, 18.0, 16.0, 14.0, 12.0, 10.0, 8.0, 6.0, 4.0],
            "3": [5.0, 5.0, 5.0, 5.0, 4.0, 5.0, 5.0, 5.0, 5.0, 5.0],
        }
        observations, grid = self.write_inputs(
            [("1", "A.a"), ("2", "A.a"), ("3", "B.a")],
            ["3", "1", "2"],
            series,
        )
        dest = self.dir / "out"
        err, out = StringIO(), StringIO()
        with redirect_stderr(err), redirect_stdout(out):
            stats = process_wind.build(
                2025,
                dest,
                observations=observations,
                grid_path=grid,
                balancing_area="A.a",
                hours_in_year=10,
            )

        self.assertIn("Included 3/3 cells (100.0%) with at least 9 observed hours", out.getvalue())
        self.assertIn(f"Wrote {dest}", out.getvalue())
        self.assertIn("hour 5 A.a: no observed wind speed", err.getvalue())
        self.assertNotIn("hour 5 B.a", err.getvalue())
        self.assertNotIn("hour 5 all_cells", err.getvalue())
        self.assertEqual(err.getvalue().count("no observed wind speed"), 1)
        self.assertFalse((dest.parent / f".{dest.name}.tmp").exists())

        with (dest / "hourly.csv").open(newline="") as handle:
            hourly = list(csv.DictReader(handle))
        self.assertEqual(
            list(hourly[0]),
            [
                "h",
                "A.a_std",
                "A.a_mean",
                "B.a_std",
                "B.a_mean",
                "all_cells_std",
                "all_cells_mean",
            ],
        )
        self.assertEqual(len(hourly), 10)
        self.assertEqual(hourly[4]["A.a_std"], "")
        self.assertEqual(hourly[4]["A.a_mean"], "")
        self.assertEqual(float(hourly[4]["B.a_std"]), 0.0)
        self.assertEqual(float(hourly[4]["B.a_mean"]), 4.0)
        self.assertEqual(float(hourly[4]["all_cells_std"]), 0.0)
        self.assertEqual(float(hourly[4]["all_cells_mean"]), 4.0)
        # Two speeds: population std is 5, not the sample standard deviation.
        self.assertEqual(float(hourly[0]["A.a_std"]), 5.0)
        self.assertEqual(float(hourly[0]["A.a_mean"]), 15.0)
        for index, row in enumerate(hourly):
            self.assertEqual(int(row["h"]), index + 1)
            for scope, cells in (
                ("A.a", ("1", "2")),
                ("B.a", ("3",)),
                (ALL_CELLS_COLUMN, ("1", "2", "3")),
            ):
                values = [float(series[cell][index]) for cell in cells if series[cell][index] != ""]
                if not values:
                    self.assertEqual(row[f"{scope}_std"], "")
                    self.assertEqual(row[f"{scope}_mean"], "")
                    continue
                self.assertAlmostEqual(float(row[f"{scope}_std"]), statistics.pstdev(values))
                self.assertAlmostEqual(float(row[f"{scope}_mean"]), statistics.fmean(values))

        with (dest / "cells.csv").open(newline="") as handle:
            cells = list(csv.DictReader(handle))
        self.assertEqual([row["grid_cell"] for row in cells], ["1", "2", "3"])
        self.assertEqual([row["balancing_area"] for row in cells], ["A.a", "A.a", "B.a"])
        for row in cells:
            values = observed[row["grid_cell"]]
            p25, p50, p75 = statistics.quantiles(values, n=4, method="inclusive")
            self.assertAlmostEqual(float(row["annual_mean"]), statistics.fmean(values))
            self.assertAlmostEqual(float(row["p25"]), p25)
            self.assertAlmostEqual(float(row["p50"]), p50)
            self.assertAlmostEqual(float(row["p75"]), p75)
            self.assertAlmostEqual(float(row["p50"]), statistics.median(values))

        with (dest / "duration.csv").open(newline="") as handle:
            duration = list(csv.DictReader(handle))
        self.assertEqual(list(duration[0]), ["rank", "A.a", "B.a", "all_cells"])
        self.assertEqual(len(duration), 10)
        ordered = {cell: sorted(values, reverse=True) for cell, values in observed.items()}
        # Rank 1 averages the two fastest hours. Rank 10 keeps only the full record.
        self.assertAlmostEqual(float(duration[0]["A.a"]), 15.0)
        self.assertEqual(duration[9]["A.a"], "")
        self.assertAlmostEqual(float(duration[9]["all_cells"]), 4.0)
        for index, row in enumerate(duration):
            self.assertEqual(int(row["rank"]), index + 1)
            for scope, members in (
                ("A.a", ("1", "2")),
                ("B.a", ("3",)),
                (ALL_CELLS_COLUMN, ("1", "2", "3")),
            ):
                present = [ordered[cell][index] for cell in members if index < len(ordered[cell])]
                if not present:
                    self.assertEqual(row[scope], "")
                else:
                    self.assertAlmostEqual(float(row[scope]), statistics.median(present))

        report = (dest / "report.html").read_text(encoding="utf-8")
        self.assertIn("about 10 m", report)
        self.assertIn("km/h", report)
        self.assertIn("A.a", report)
        self.assertNotIn("Sample A", report)
        self.assertNotIn("Sample B", report)
        self.assertNotIn("capacity factor", report.lower())
        self.assertEqual(report.count("cdn.plot.ly"), 1)
        for div_id in (
            "chart-summary",
            "chart-ba",
            "chart-all",
            "chart-annual",
            "chart-mean-ba",
            "chart-mean-all",
            "chart-quartiles",
            "chart-duration-ba",
            "chart-duration-all",
        ):
            self.assertIn(f'id="{div_id}"', report)

        summary = process_wind.make_summary_box_figure(stats)
        by_name = {trace.name: trace for trace in summary.data}
        self.assertEqual(len(by_name["A.a"].x), 9)
        self.assertEqual(len(by_name["All Cells"].x), 10)
        annual = process_wind.make_annual_mean_figure(stats)
        self.assertEqual(
            [trace.name for trace in annual.data],
            ["Canada", "B.a", "A.a"],
        )
        quartiles = process_wind.make_quartile_figure(stats)
        self.assertEqual(len(quartiles.data), 6)

        line = process_wind.make_time_figure(
            stats,
            stats.hourly_std["A.a"],
            title="A.a — hourly standard deviation",
            y_title="std",
        )
        self.assertFalse(line.data[0].connectgaps)
        self.assertTrue(_missing(line.data[0].y[4]))
        self.assertEqual(line.data[0].y[0], 5.0)

        canada = process_wind.make_duration_figure(
            stats, ALL_CELLS_COLUMN, title="Canada — median duration curve"
        )
        self.assertEqual(list(canada.layout.xaxis.range), [0, 100])
        self.assertAlmostEqual(canada.data[0].x[-1], 100.0)
        self.assertTrue(
            _missing(
                process_wind.make_duration_figure(stats, "A.a", title="A.a — median duration curve")
                .data[0]
                .y[-1]
            )
        )

    def test_zero_is_calm_and_blank_is_missing(self):
        # Nine observations: one calm hour and eight hours at 10. The blank is not a 0,
        # and the calm hour is not dropped. Mean is 80/9, not 8 and not 10.
        observations, grid = self.write_inputs(
            [("1", "A.a")],
            ["1"],
            {"1": ["0", "", "10", "10", "10", "10", "10", "10", "10", "10"]},
        )
        dest = self.dir / "out"
        err = StringIO()
        with redirect_stderr(err), redirect_stdout(StringIO()):
            process_wind.build(
                2025,
                dest,
                observations=observations,
                grid_path=grid,
                balancing_area="A.a",
                hours_in_year=10,
            )
        with (dest / "cells.csv").open(newline="") as handle:
            row = next(csv.DictReader(handle))
        self.assertAlmostEqual(float(row["annual_mean"]), 80 / 9)
        self.assertNotIn("excluded cell", err.getvalue())

    def test_cells_below_ninety_percent_are_excluded(self):
        # Grid order is 3, 2, 1. The file lists them the other way. Cells 3 and 2
        # fall short of 9 hours; cell 1 has exactly 9 and is kept.
        observations, grid = self.write_inputs(
            [("3", "A.a"), ("2", "A.a"), ("1", "B.a")],
            ["1", "2", "3"],
            {
                "1": [""] + ["1"] * 9,
                "2": ["", ""] + ["1"] * 8,
                "3": ["", "", ""] + ["1"] * 7,
            },
        )
        dest = self.dir / "out"
        err = StringIO()
        with redirect_stderr(err), redirect_stdout(StringIO()):
            stats = process_wind.build(
                2025,
                dest,
                observations=observations,
                grid_path=grid,
                balancing_area="B.a",
                hours_in_year=10,
            )
        logged = err.getvalue()
        self.assertIn("excluded cell 3 (A.a): 7 observed hours (minimum 9)", logged)
        self.assertIn("excluded cell 2 (A.a): 8 observed hours (minimum 9)", logged)
        self.assertNotIn("excluded cell 1", logged)
        self.assertLess(logged.find("excluded cell 3"), logged.find("excluded cell 2"))
        with (dest / "cells.csv").open(newline="") as handle:
            rows = list(csv.DictReader(handle))
        self.assertEqual([row["grid_cell"] for row in rows], ["1"])
        # The kept cell was observed for 9 of 10 hours, so the curve stops at 90%.
        figure = process_wind.make_duration_figure(
            stats, ALL_CELLS_COLUMN, title="Canada — median duration curve"
        )
        self.assertEqual(len(stats.duration[ALL_CELLS_COLUMN]), 9)
        self.assertAlmostEqual(figure.data[0].x[-1], 90.0)
        self.assertLess(figure.data[0].x[-1], 100.0)
        self.assertEqual(list(figure.layout.xaxis.range), [0, 100])

    def test_representative_area_with_no_included_cell_fails(self):
        observations, grid = self.write_inputs(
            [("1", "A.a"), ("2", "B.a")],
            ["1", "2"],
            {
                "1": ["", ""] + ["1"] * 8,
                "2": ["1"] * 10,
            },
        )
        dest = self.dir / "out"
        err = StringIO()
        with (
            self.assertRaisesRegex(DataError, "A.a has no cell with at least 9"),
            redirect_stderr(err),
            redirect_stdout(StringIO()),
        ):
            process_wind.build(
                2025,
                dest,
                observations=observations,
                grid_path=grid,
                balancing_area="A.a",
                hours_in_year=10,
            )
        self.assertIn("excluded cell 1 (A.a): 8 observed hours", err.getvalue())
        self.assertFalse(dest.exists())
        self.assertFalse((self.dir / ".out.tmp").exists())

    def test_bad_speeds_and_unknown_cells_fail(self):
        cases = (
            ("-1", "negative"),
            ("M", "not a number"),
            ("inf", "not a number"),
        )
        for value, message in cases:
            with self.subTest(value=value):
                hours = ["0"] * 10
                hours[3] = value
                observations, grid = self.write_inputs(
                    [("1", "A.a")],
                    ["1"],
                    {"1": hours},
                )
                dest = self.dir / "out"
                err = StringIO()
                with (
                    self.assertRaisesRegex(DataError, message),
                    redirect_stderr(err),
                    redirect_stdout(StringIO()),
                ):
                    process_wind.build(
                        2025,
                        dest,
                        observations=observations,
                        grid_path=grid,
                        balancing_area="A.a",
                        hours_in_year=10,
                    )
                self.assertNotIn("excluded", err.getvalue())
                self.assertFalse(dest.exists())

        observations, grid = self.write_inputs([("1", "A.a")], ["99"], {"99": ["0"] * 10})
        with self.assertRaisesRegex(DataError, "99"):
            process_wind.compute_wind_stats(
                observations,
                grid,
                year=2025,
                balancing_area="A.a",
                hours_in_year=10,
            )

    def test_malformed_observations_fail(self):
        grid = self.write("grid.csv", GRID_HEADER + "1,0,0,A.a,X\n")
        duplicate = self.write(
            "duplicate.csv",
            "h,1,1\n" + "".join(f"{h},0,0\n" for h in range(1, 11)),
        )
        with self.assertRaisesRegex(DataError, "duplicate cell"):
            process_wind.compute_wind_stats(
                duplicate, grid, year=2025, balancing_area="A.a", hours_in_year=10
            )
        short = self.write("short.csv", "h,1\n1,0\n")
        with self.assertRaisesRegex(DataError, "expected 10 hours"):
            process_wind.compute_wind_stats(
                short, grid, year=2025, balancing_area="A.a", hours_in_year=10
            )


class MainTest(TempDirTest):
    def test_missing_observations_names_the_fetch_command(self):
        err = StringIO()
        with redirect_stderr(err):
            code = process_wind.main(["1999", "--out", str(self.dir / "out")])
        self.assertEqual(code, 1)
        self.assertIn("uv run python src/wind-data/fetch_wind.py 1999", err.getvalue())
        self.assertTrue(err.getvalue().startswith("error:"))
        self.assertFalse((self.dir / "out").exists())

    def test_year_outside_range_fails(self):
        err = StringIO()
        with redirect_stderr(err):
            code = process_wind.main(["1899", "--out", str(self.dir / "out")])
        self.assertEqual(code, 1)
        self.assertIn("outside", err.getvalue())


if __name__ == "__main__":
    unittest.main()
