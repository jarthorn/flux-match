# Overview
This is a sub-project of flux-match, with slightly different goals. The goals of this sub-project should override any general instructions on the flux-match project. Use project-wide conventions where possible. The goal of this sub-project is to download historical hourly real wind observation data across Canada, and perform statistical analysis on that data. We are interested in exploring variation and distribution of values over time for a single location, and variation and distribution of values across space in the same time. The purpose of this analysis is to compare the statistical distribution of historical wind data, versus the statistical distribution of simulated capacity factors generated from wind reanalysis data from both MERRA2 and ERA5.

# Source Data

Read [api-exploration](api-exploration.md) for more background on data sources.

## Station List

This API provides a list of all known ECCC weather stations:

https://api.weather.gc.ca/collections/climate-stations/items?f=csv&limit=10000

## Wind Data

We need hourly wind observations from a subset of Environment Canada weather stations. There are two main data sources:

# Datamart annual CSV
This source does not have data for all stations, but for stations that it does have, this is the preferred source.
https://dd.weather.gc.ca/today/climate/observations/hourly/csv/{PROV}/climate_hourly_{PROV}_{CLIMATE_ID}_2025_P1H.csv

# GeoMet climate-hourly
Use this source for the 331 stations with no Datamart file. This is an OGC API Features collection, not the WMS map service described on the GeoMet overview page:

https://api.weather.gc.ca/collections/climate-hourly/items?f=csv&CLIMATE_IDENTIFIER={id}&datetime=2025-01-01T00:00:00Z/2026-01-02T00:00:00Z&limit=10000&properties=UTC_DATE,LOCAL_DATE,WIND_SPEED,WIND_SPEED_FLAG,WIND_DIRECTION,WIND_DIRECTION_FLAG

# Key Statistics

1. Measures of distribution of values over time at each location
- For each cell: Mean, p25, p50, p75 of wind speeds over the year
- Exceedance curve: Rank each cell from highest to lowest wind speed. For each rank, take the median wind speed across all cells in each balancing area, and across all cells in Canada. Plot these medians as a duration curve (X axis: Percentage of hours, Y axis: wind speed in km/h). Each point on the curve is the median wind speed at that rank.

2. Measures of distribution of values over space at the same time
- For each hour of the year:
   - Mean and standard deviation of values across all cells in each balancing area
   - Mean and standard deviation of values across all cells in the study

# File organization

The following directories should be used:
- `data/eccc/wind/` - Downloaded data files that can be reused across runs.
- `output` - Final output goes here. Create a new directory per run, using project naming conventions. Statistics files and final report live in the same directory.
- `src/wind-data/` - Source code and documentation

# Implementation Approach

Produce two scripts, each stored in the directory containing these instructions. A convenience batch file in `bin` is not required.

## Fetch Script

The first script, fetch_wind.py, will select a set of weather stations that is representative of the MERRA2 cells across Canada, and then download hourly weather data for each of those stations. See [grid_cell_info.csv](../../data/coders/grid_cell_info.csv) for coordinates of each cell. Fetch should be skipped if existing wind data files already exist for the specified years.

### Station Selection

First, download the full weather station list, which can be saved as a CSV file in `data/eccc/wind`. Filter out stations that don't provide hourly data, and any stations that stopped reporting in 2020 or earlier. This station list can be used across runs, so this step should be skipped if the station list is already downloaded.

Second, select a weather station for each cell. There will be at most one weather station to represent each cell, and the same station should not represent multiple cells. A station counts as found in the Datamart when the annual CSV exists and has data rows for every year given on the command line. A header-only file does not count. When several stations are eligible, any Datamart station beats every GeoMet-only station, both inside the cell and in the 50 km search. Among the stations that remain, pick the one closest to the cell center.

Do this in two passes. First, for each cell that contains one or more stations, pick its representative with that rule. A station that loses this pick is not reserved for its own cell: a later cell may take it. Second, walk cells that still have no station, in `grid_cell` order. For each, consider stations within 50 km of the cell center that are not already a representative, including a station that sits inside another cell but was not chosen for it. Apply the same Datamart-then-closest rule. If no station remains, omit the cell. Because Datamart membership depends on the requested years, the mapping can change when the year list changes.

An intermediate CSV file (in `data/eccc/wind`) should list the selected representative station for each cell that has one. The fetch script should print a summary after this mapping, providing the number of cells with a selected stations. Sample log output: "Station selection: 945/2984 cells with a selected weather station (31.7%)".

### Fetching Wind Data

After stations are selected, the fetch script should download hourly wind data for the specified years and selected stations. One or more years need to be specified on the command line when invoking the fetch script. The exact downloaded file should be stored in a `raw` sub-directory. For each station and year, use the Datamart annual file when it exists and has data rows. If that file is missing or header-only, download the year from GeoMet instead. If both sources have no data, keep the cell's column and leave its hours blank.

Then, process the downloaded data to produce a single wind data file per calendar year, with name `wind_observations_<year>.csv`. This file should have hours of the year as rows, and cell ids as columns (similar to the `wind_capacity_factor_<year>csv` files). Only include columns for cells that have a selected station. The first row will contain cell IDs (non-contiguous), and the first column should contain hour numbers from 1-8760 (contiguous). For leap years, drop February 29th on the series' own clock before shifting to UTC, so that all data files have the same number of rows. A blank wind speed, or a speed flagged `M`, is an empty cell. Log the missing-hour count to stderr and still write all 8760 rows. Fail the year if a timestamp cannot be parsed, or if two different speeds fall in the same hour. Reuse an existing `wind_observations_<year>.csv` only when its cell columns match the mapping for this invocation. If the file exists with a different set of cells, stop.

Hours should be in UTC starting from January 1, 00:00-01:00 UTC. Shift local standard time by the same provincial offsets the project uses for demand. Every Newfoundland and Labrador station uses −4 hours, including stations whose stamps fall on the half hour. A half-hour stamp belongs to the local hour that contains it (`00:30` belongs to `00:00–01:00`, `23:30` to `23:00–24:00`); rotate that local hour-ending series by −4. For these stations, build the hours from local time rather than GeoMet `UTC_DATE`. GeoMet rows for every other province use `UTC_DATE`.

## Stats Script

The second script, `process_wind.py` takes a single year as argument. It processes the data in the corresponding wind observations file, returning an error explaining how to fetch the data if no observations are found. The processing will closely resemble the logic of [cf_stats.py](../flux_match/viz/cf_stats.py). A new directory is created for each run, and this directory contains any intermediate files that aggregate the statistical data (see the "Key Statistics" section above). After collecting statistics, this file should produce an HTML report summarizing the statistics. This report should be similar to [cf_stats_compare](../flux_match/viz/cf_stats_compare.py), except with only a single data series. As with that script, the report should display a summary for both a representative balancing area (default to British Columbia but allow it to be modified via a variable), and all of Canada.

### Resolved details

Run it as `uv run --group viz python src/wind-data/process_wind.py YEAR`. Plotly comes from the `viz` dependency group, the same one `cf_stats_compare` uses. Read `data/eccc/wind/wind_observations_<year>.csv`. If that file is missing, exit with an error that names `uv run python src/wind-data/fetch_wind.py YEAR`. Write `output/wind-stats-<year>-<YYYYMMDD-HHMM>/` containing `hourly.csv`, `cells.csv`, `duration.csv`, and `report.html`.

The observations file has hour `h` in the first column (1–8760) and one column per selected cell. Join each cell id to `data/coders/grid_cell_info.csv` for its balancing area. Fail if a cell id is absent, a speed is not a number, or a speed is negative. A blank cell is a missing observation. An explicit `0` is calm and stays in the statistics.

Include a cell only when it has at least 7,884 observed hours, 90% of 8,760. Every other cell is left out of the tables, the duration curve, and the report. Log each excluded cell to stderr with its id, balancing area, and observed-hour count. On the current 2025 file this keeps 553 of 680 cells, and all 13 balancing areas still have at least one. Means, quartiles, spatial averages, and the duration curve use only the included cells. "All of Canada" is those cells, weighted equally, not the full MERRA-2 grid.

`hourly.csv`, `cells.csv`, and `duration.csv` follow the `cf_stats` column layout, with wind speed in km/h. Population standard deviation uses `ddof=0` (one value yields 0.0). Quartiles are the inclusive linear positions, the same ones `statistics.quantiles(..., method="inclusive")` uses. An even median averages the two middle values.

- `hourly.csv` has 8,760 rows. Columns are `h`, then `{area}_std` and `{area}_mean` for each balancing area that has an included cell (alphabetical), then `all_cells_std` and `all_cells_mean`. Each hour uses the included cells in that scope that have a speed in that hour. When a scope has no speed, leave its mean and standard deviation blank, keep the hour row, and log the hour and scope. The line chart breaks at that blank. On the 2025 file, after the 90% cutoff, New Brunswick.a, Newfoundland and Labrador.a, and Prince Edward Island.a each have one such hour.
- `cells.csv` has one row per included cell, in `grid_cell_info.csv` order: `grid_cell`, `balancing_area`, `annual_mean`, `p25`, `p50`, `p75`. The mean and quartiles use that cell's observed hours only.
- `duration.csv` sorts each included cell's observed speeds from fastest to slowest. Rank 1 is its fastest observed hour. At rank r, a scope's value is the median across cells in that scope with at least r observations. A scope that has run out of hours is blank in that column. Write ranks from 1 through the last rank any included cell reaches, and stop. The chart's x-axis is `rank / 8760`, as a percentage of a full year, so the curve ends short of 100%. On the 2025 file every included cell reaches rank 7,884, the longest cell reaches rank 8,759, and that last rank is a single cell.

`report.html` is the `cf_stats_compare` chart set drawn for one series. The representative balancing area is a module-level variable defaulting to `British Columbia.a`, the name in `grid_cell_info.csv`. Fail if that area has no included cell. Charts, in the same order as the comparison report:

- box plot of the hourly spatial standard deviations, for the representative area and for all included cells
- hourly standard deviation through the year, for the representative area
- hourly standard deviation through the year, for Canada
- box plot of each cell's annual mean, with one box per balancing area that has included cells, plus Canada
- hourly mean through the year, for the representative area
- hourly mean through the year, for Canada
- box plot of the per-cell p25, p50, and p75, for the representative area and for all included cells
- median duration curve for the representative area
- median duration curve for Canada

Axis titles and the surrounding prose describe observed wind speed in km/h at about 10 m. Box plots skip hours left blank. A blank in a time series is a gap in the line.
