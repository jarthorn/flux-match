import csv
import tempfile
import unittest
from pathlib import Path

from flux_match.errors import DataError
from flux_match.schema import HOURS_PER_YEAR
from flux_match.viz.cf_stats_compare import (
    BALANCING_AREA,
    load_sample,
    make_annual_mean_figure,
    parse_cf_stats_filename,
    quartile_stats,
    render_report,
)


class TempDirTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def write(self, name: str, text: str) -> Path:
        path = self.dir / name
        path.write_text(text)
        return path


class ParseFilenameTest(unittest.TestCase):
    def test_directory_name_without_suffix(self):
        meta = parse_cf_stats_filename(Path("output/cf-stats-wind-2025-ninja-20261114-1205"))
        self.assertEqual(meta.generation_type, "wind")
        self.assertEqual(meta.year, 2025)
        self.assertEqual(meta.source, "ninja")
        self.assertEqual(meta.timestamp, "20261114-1205")
        self.assertEqual(meta.source_label, "renewables.ninja")

    def test_extracts_type_year_source_and_timestamp(self):
        path = Path("output/cf-stats-wind-2025-ninja-20261114-1205.csv")
        meta = parse_cf_stats_filename(path)
        self.assertEqual(meta.generation_type, "wind")
        self.assertEqual(meta.year, 2025)
        self.assertEqual(meta.source, "ninja")
        self.assertEqual(meta.timestamp, "20261114-1205")
        self.assertEqual(meta.source_label, "renewables.ninja")

    def test_coders_display_label(self):
        meta = parse_cf_stats_filename(Path("cf-stats-solar-2021-coders-20261113-1459.csv"))
        self.assertEqual(meta.generation_type, "solar")
        self.assertEqual(meta.source_label, "CODERS")

    def test_pyvwf_display_label(self):
        meta = parse_cf_stats_filename(Path("cf-stats-wind-2021-pyvwf-20261113-1459.csv"))
        self.assertEqual(meta.source, "pyvwf")
        self.assertEqual(meta.source_label, "PyVWF")

    def test_rejects_legacy_name_without_year(self):
        with self.assertRaisesRegex(DataError, "does not match"):
            parse_cf_stats_filename(Path("cf-stats-wind-coders-20261114-1128.csv"))

    def test_rejects_unrelated_name(self):
        with self.assertRaisesRegex(DataError, "does not match"):
            parse_cf_stats_filename(Path("summary.csv"))


class QuartileStatsTest(unittest.TestCase):
    def test_known_values(self):
        # Inclusive quartiles on 1..4: Q1=1.75? Let's use a clear set.
        # For [1, 2, 3, 4] with inclusive method: quantiles n=4 -> Q1, Q2, Q3.
        stats = quartile_stats([1.0, 2.0, 3.0, 4.0])
        self.assertEqual(stats["min"], 1.0)
        self.assertEqual(stats["max"], 4.0)
        self.assertEqual(stats["median"], 2.5)
        self.assertAlmostEqual(stats["p25"], 1.75)
        self.assertAlmostEqual(stats["p75"], 3.25)

    def test_empty_fails(self):
        with self.assertRaisesRegex(DataError, "empty series"):
            quartile_stats([])


class LoadSampleTest(TempDirTest):
    def _write_cf_stats(
        self,
        name: str,
        *,
        hours: int = HOURS_PER_YEAR,
        include_ba: bool = True,
        ba_name: str = BALANCING_AREA,
    ) -> Path:
        path = self.dir / name
        path.mkdir()
        fieldnames = ["h", "all_cells_std", "all_cells_mean"]
        if include_ba:
            fieldnames = [
                "h",
                f"{ba_name}_std",
                f"{ba_name}_mean",
                "all_cells_std",
                "all_cells_mean",
            ]
        with (path / "hourly.csv").open("w", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            for hour in range(1, hours + 1):
                row = {"h": hour, "all_cells_std": 0.1 + hour * 1e-6, "all_cells_mean": 0.3}
                if include_ba:
                    row[f"{ba_name}_std"] = 0.2 + hour * 1e-6
                    row[f"{ba_name}_mean"] = 0.4
                writer.writerow(row)

        cell_fields = ["grid_cell", "balancing_area", "annual_mean", "p25", "p50", "p75"]
        with (path / "cells.csv").open("w", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=cell_fields)
            writer.writeheader()
            writer.writerow(
                {
                    "grid_cell": "1",
                    "balancing_area": ba_name,
                    "annual_mean": "0.4",
                    "p25": "0.1",
                    "p50": "0.2",
                    "p75": "0.3",
                }
            )
            writer.writerow(
                {
                    "grid_cell": "2",
                    "balancing_area": "Other.a",
                    "annual_mean": "0.5",
                    "p25": "0.2",
                    "p50": "0.3",
                    "p75": "0.4",
                }
            )

        duration_fields = ["rank", "all_cells"]
        if include_ba:
            duration_fields = ["rank", ba_name, "all_cells"]
        with (path / "duration.csv").open("w", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=duration_fields)
            writer.writeheader()
            for rank in range(1, hours + 1):
                row = {"rank": rank, "all_cells": 0.1 + rank * 1e-6}
                if include_ba:
                    row[ba_name] = 0.2 + rank * 1e-6
                writer.writerow(row)
        return path

    def test_loads_expected_length(self):
        path = self._write_cf_stats("cf-stats-wind-2025-coders-20261114-1205")
        sample = load_sample(path)
        self.assertEqual(len(sample.hours), HOURS_PER_YEAR)
        self.assertEqual(sample.hours[0], 1)
        self.assertEqual(sample.hours[-1], HOURS_PER_YEAR)
        self.assertEqual(sample.meta.year, 2025)
        self.assertEqual(len(sample.balancing_area), HOURS_PER_YEAR)
        self.assertEqual(len(sample.all_cells), HOURS_PER_YEAR)
        self.assertEqual(len(sample.balancing_area_mean), HOURS_PER_YEAR)
        self.assertEqual(len(sample.duration_ba), HOURS_PER_YEAR)
        self.assertEqual(len(sample.duration_all), HOURS_PER_YEAR)
        self.assertEqual(sample.annual_mean_ba, (0.4,))
        self.assertEqual(sample.annual_mean_all, (0.4, 0.5))
        self.assertEqual(
            sample.annual_means_by_area,
            ((BALANCING_AREA, (0.4,)), ("Other.a", (0.5,))),
        )
        self.assertEqual(sample.p75_ba, (0.3,))
        self.assertEqual(sample.p25_all, (0.1, 0.2))
        self.assertAlmostEqual(sample.balancing_area[0], 0.2 + 1e-6)
        self.assertAlmostEqual(sample.all_cells_mean[0], 0.3)

    def test_missing_balancing_area_column_fails(self):
        path = self._write_cf_stats(
            "cf-stats-wind-2025-coders-20261114-1205",
            include_ba=False,
        )
        with self.assertRaisesRegex(DataError, "missing column"):
            load_sample(path)

    def test_wrong_hour_count_fails(self):
        path = self._write_cf_stats(
            "cf-stats-wind-2025-ninja-20261114-1205",
            hours=10,
        )
        with self.assertRaisesRegex(DataError, f"expected {HOURS_PER_YEAR} hours"):
            load_sample(path)

    def test_missing_directory_fails(self):
        path = self.dir / "cf-stats-wind-2025-coders-20261114-1205"
        with self.assertRaisesRegex(DataError, "not found"):
            load_sample(path)

    def test_missing_csv_fails(self):
        path = self._write_cf_stats("cf-stats-wind-2025-coders-20261114-1205")
        (path / "hourly.csv").unlink()
        with self.assertRaisesRegex(DataError, "missing hourly.csv"):
            load_sample(path)

    def test_report_includes_level_and_distribution_sections(self):
        sample_a = load_sample(self._write_cf_stats("cf-stats-wind-2025-coders-20261114-1205"))
        sample_b = load_sample(self._write_cf_stats("cf-stats-wind-2025-ninja-20261114-1206"))
        html = render_report(sample_a, sample_b)
        self.assertIn("Level of generation", html)
        self.assertIn("Distribution of output over time", html)

    def test_annual_mean_figure_includes_every_balancing_area(self):
        sample_a = load_sample(self._write_cf_stats("cf-stats-wind-2025-coders-20261114-1205"))
        sample_b = load_sample(self._write_cf_stats("cf-stats-wind-2025-ninja-20261114-1206"))
        fig = make_annual_mean_figure(sample_a, sample_b)
        # Traces are added bottom-to-top, so the first data trace is the bottom box.
        self.assertEqual(
            [trace.name for trace in fig.data],
            [
                "Sample B · Canada",
                "Sample A · Canada",
                "Sample B · Other.a",
                "Sample A · Other.a",
                f"Sample B · {BALANCING_AREA}",
                f"Sample A · {BALANCING_AREA}",
            ],
        )


if __name__ == "__main__":
    unittest.main()
