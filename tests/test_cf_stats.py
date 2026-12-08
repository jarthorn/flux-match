import csv
import math
import statistics
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from flux_match.errors import DataError
from flux_match.viz.cf_stats import (
    capacity_factor_path,
    cells_by_balancing_area,
    output_path,
    population_std,
    require_matching_cells,
    write_cf_stats,
)

GRID_HEADER = "grid_cell,longitude,latitude,balancing_area,province\n"


class TempDirTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def write(self, name: str, text: str) -> Path:
        path = self.dir / name
        path.write_text(text)
        return path


class PopulationStdTest(unittest.TestCase):
    def test_known_values(self):
        # Mean 2; squared deviations 1+0+1; /3 = 2/3; sqrt = sqrt(2/3).
        self.assertAlmostEqual(population_std([1.0, 2.0, 3.0]), math.sqrt(2 / 3))

    def test_single_value_is_zero(self):
        self.assertEqual(population_std([0.42]), 0.0)

    def test_empty_fails(self):
        with self.assertRaisesRegex(DataError, "empty cell set"):
            population_std([])


class CellsByBalancingAreaTest(unittest.TestCase):
    def test_groups_indices_and_sorts_ba_names(self):
        by_ba = cells_by_balancing_area(["1", "2", "3"], ["Z.a", "A.a", "Z.a"])
        self.assertEqual(list(by_ba), ["A.a", "Z.a"])
        self.assertEqual(by_ba["A.a"], [1])
        self.assertEqual(by_ba["Z.a"], [0, 2])


class RequireMatchingCellsTest(TempDirTest):
    def test_matching_cells_ok(self):
        cf = self.write("cf.csv", "h,1,2\n1,0.1,0.2\n")
        require_matching_cells(cf, ["1", "2"])

    def test_missing_and_extra_fail_with_details(self):
        cf = self.write("cf.csv", "h,1,3\n1,0.1,0.2\n")
        with self.assertRaisesRegex(
            DataError,
            r"cf\.csv grid cells differ from grid_cell_info: missing \[2\].*extra \[3\]",
        ):
            require_matching_cells(cf, ["1", "2"])


class WriteCfStatsTest(TempDirTest):
    def test_hourly_std_and_mean_by_balancing_area(self):
        # Hour 1: A={0.0, 1.0} -> std 0.5, mean 0.5; B={0.5} -> std 0, mean 0.5;
        #         all={0.0, 0.5, 1.0} -> std sqrt(1/6), mean 0.5.
        # Hour 2: A={0.2, 0.4} -> std 0.1, mean 0.3; B={0.9} -> std 0, mean 0.9;
        #         all={0.2, 0.9, 0.4} -> std sqrt(0.26/3), mean 0.5.
        grid = self.write(
            "grid.csv",
            GRID_HEADER + "1,0,0,A.a,A\n2,0,0,B.a,B\n3,0,0,A.a,A\n",
        )
        cf = self.write("cf.csv", "h,1,2,3\n1,0.0,0.5,1.0\n2,0.2,0.9,0.4\n")
        dest = self.dir / "out"
        write_cf_stats(cf, grid, dest, hours_in_year=2)

        with (dest / "hourly.csv").open(newline="") as f:
            rows = list(csv.reader(f))
        self.assertEqual(
            rows[0],
            ["h", "A.a_std", "A.a_mean", "B.a_std", "B.a_mean", "all_cells_std", "all_cells_mean"],
        )
        self.assertEqual(rows[1][0], "1")
        self.assertAlmostEqual(float(rows[1][1]), 0.5)
        self.assertAlmostEqual(float(rows[1][2]), 0.5)
        self.assertAlmostEqual(float(rows[1][3]), 0.0)
        self.assertAlmostEqual(float(rows[1][4]), 0.5)
        self.assertAlmostEqual(float(rows[1][5]), math.sqrt(1 / 6))
        self.assertAlmostEqual(float(rows[1][6]), 0.5)
        self.assertEqual(rows[2][0], "2")
        self.assertAlmostEqual(float(rows[2][1]), 0.1)
        self.assertAlmostEqual(float(rows[2][2]), 0.3)
        self.assertAlmostEqual(float(rows[2][3]), 0.0)
        self.assertAlmostEqual(float(rows[2][4]), 0.9)
        self.assertAlmostEqual(float(rows[2][5]), math.sqrt(0.26 / 3))
        self.assertAlmostEqual(float(rows[2][6]), 0.5)
        self.assertTrue((dest / "cells.csv").is_file())
        self.assertTrue((dest / "duration.csv").is_file())

    def test_cell_quartiles_and_duration_curve(self):
        # Cell 1 and 2 share A.a; cell 3 is the only cell in B.a.
        grid = self.write(
            "grid.csv",
            GRID_HEADER + "1,0,0,A.a,A\n2,0,0,A.a,A\n3,0,0,B.a,B\n",
        )
        cf = self.write(
            "cf.csv",
            "h,1,2,3\n1,0.1,0.0,0.5\n2,0.4,0.2,0.1\n3,0.2,0.6,0.3\n4,0.3,0.8,0.7\n",
        )
        dest = self.dir / "out"
        write_cf_stats(cf, grid, dest, hours_in_year=4)

        with (dest / "cells.csv").open(newline="") as f:
            cells = list(csv.DictReader(f))
        series = {
            "1": [0.1, 0.4, 0.2, 0.3],
            "2": [0.0, 0.2, 0.6, 0.8],
            "3": [0.5, 0.1, 0.3, 0.7],
        }
        self.assertEqual([row["grid_cell"] for row in cells], ["1", "2", "3"])
        self.assertEqual([row["balancing_area"] for row in cells], ["A.a", "A.a", "B.a"])
        for row in cells:
            values = series[row["grid_cell"]]
            p25, p50, p75 = statistics.quantiles(values, n=4, method="inclusive")
            self.assertAlmostEqual(float(row["annual_mean"]), statistics.fmean(values))
            self.assertAlmostEqual(float(row["p25"]), p25)
            self.assertAlmostEqual(float(row["p50"]), p50)
            self.assertAlmostEqual(float(row["p75"]), p75)

        with (dest / "duration.csv").open(newline="") as f:
            duration = list(csv.DictReader(f))
        self.assertEqual(list(duration[0]), ["rank", "A.a", "B.a", "all_cells"])
        ordered = {cell: sorted(values, reverse=True) for cell, values in series.items()}
        for index, row in enumerate(duration):
            self.assertEqual(int(row["rank"]), index + 1)
            self.assertAlmostEqual(
                float(row["A.a"]),
                statistics.median([ordered["1"][index], ordered["2"][index]]),
            )
            # Single-cell area: the curve is that cell's own sorted series.
            self.assertAlmostEqual(float(row["B.a"]), ordered["3"][index])
            self.assertAlmostEqual(
                float(row["all_cells"]),
                statistics.median([ordered[cell][index] for cell in ("1", "2", "3")]),
            )

    def test_cell_mismatch_fails_before_writing(self):
        grid = self.write("grid.csv", GRID_HEADER + "1,0,0,A.a,A\n2,0,0,A.a,A\n")
        cf = self.write("cf.csv", "h,1\n1,0.1\n")
        dest = self.dir / "out"
        with self.assertRaisesRegex(DataError, "differ from grid_cell_info"):
            write_cf_stats(cf, grid, dest, hours_in_year=1)
        self.assertFalse(dest.exists())


class PathHelpersTest(unittest.TestCase):
    def test_output_path_includes_type_year_source_and_timestamp(self):
        now = datetime(2026, 11, 13, 14, 59)
        self.assertEqual(
            output_path("wind", 2021, now, wind_source="coders").name,
            "cf-stats-wind-2021-coders-20261113-1459",
        )
        self.assertEqual(
            output_path("wind", 2021, now, wind_source="ninja").name,
            "cf-stats-wind-2021-ninja-20261113-1459",
        )
        self.assertEqual(
            output_path("wind", 2021, now, wind_source="pyvwf").name,
            "cf-stats-wind-2021-pyvwf-20261113-1459",
        )

    def test_output_path_solar_always_coders(self):
        path = output_path("solar", 2021, datetime(2026, 11, 13, 14, 59), wind_source="ninja")
        self.assertEqual(path.name, "cf-stats-solar-2021-coders-20261113-1459")

    def test_capacity_factor_path_solar_always_coders(self):
        path = capacity_factor_path("solar", 2021, wind_source="ninja")
        self.assertEqual(path.name, "solar_capacity_factor_2021.csv")
        self.assertEqual(path.parent.name, "coders")

    def test_capacity_factor_path_wind_ninja(self):
        path = capacity_factor_path("wind", 2021, wind_source="ninja")
        self.assertEqual(path.name, "wind_capacity_factor_2021.csv")
        self.assertEqual(path.parent.name, "ninja")

    def test_capacity_factor_path_wind_pyvwf(self):
        path = capacity_factor_path("wind", 2021, wind_source="pyvwf")
        self.assertEqual(path.name, "wind_capacity_factor_2021.csv")
        self.assertEqual(path.parent.name, "pyvwf")


if __name__ == "__main__":
    unittest.main()
