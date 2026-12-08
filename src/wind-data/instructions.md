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

TBD.
