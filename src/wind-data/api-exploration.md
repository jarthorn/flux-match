A station inside its MERRA-2 cell is available for about **16% of onshore cells** in 2025. The practical source is Environment and Climate Change Canada's hourly climate archive: one file per station from the MSC Datamart where that file actually has rows, and the GeoMet `climate-hourly` API for the stations the Datamart bundle leaves out.

`grid_cell_info.csv` has **2,984** cells on the MERRA-2 lattice (0.625° longitude by 0.5° latitude), from 41.5°N to 59.5°N. **2,753** have some onshore area. Territories are outside this grid. The national station list is the [Station Inventory](https://collaboration.cmc.ec.gc.ca/cmc/climate/Get_More_Data_Plus_de_donnees/Station%20Inventory%20EN.csv) (snapshot 2026-11-17): **985** stations have an hourly record overlapping 2025, and **976** of those were still reporting into 2026.

## Coverage

A station counts as inside a cell when it falls in the cell rectangle (center ±0.3125° longitude, ±0.25° latitude).

| Set | Cells with a station inside | Nearest station within 50 km of the center | Within 100 km |
|---|---|---|---|
| All 2,984 cells | 466 (15.6%) | 1,141 (38.2%) | 2,260 (75.7%) |
| 2,753 onshore cells | 447 (16.2%) | — | — |
| 1,051 onshore cells with population | 326 (31.0%) | — | — |

The median cell center is **63 km** from the nearest 2025 hourly station (about one cell over); the farthest is 256 km. **203** covered cells contain two or more stations, almost all in towns, so a one-station rule is needed there. **221** hourly stations sit outside the grid entirely.

Onshore coverage is uneven. Southern and coastal areas are usable; the large northern balancing areas are not:

- Nova Scotia 61% in-cell, 97% within 50 km. Ontario.a 54% / 92%. Quebec.a 41% / 84%. Newfoundland island 33% / 73%. New Brunswick 36% / 75%.
- Alberta, Saskatchewan, and British Columbia are about 16–18% in-cell and 41–47% within 50 km.
- Manitoba 13% / 35%. Ontario.b 11% / 32%. Quebec.b 9% / 23%. Labrador 5% / 17%.

The Datamart's pre-built 2025 files alone cover **307** cells (10.3%). **331** stations with real 2025 hourly data are missing from that bundle, including Calgary Springbank, Beaverlodge, and Bow Island. Those are what push coverage from 10% to 16%.

For a first cut I would keep only stations inside the cell and publish the uncovered fraction beside every statistic. A 50 km nearest-station rule roughly doubles the sample, but then many series represent a neighbouring cell. That is a different analysis.

## What the observations are

These are surface observations, not capacity factors. Wind speed is **km/h at about 10 m**, a one-, two-, or ten-minute average ending at the timestamp. Direction is in tens of degrees, and **0 means calm**. `cf_stats` summarizes hub-height capacity factor, which is an hourly mean of power. The same three tables (hourly spatial mean and standard deviation, per-cell quartiles, duration curve) can be built from wind speed, but only over cells that have a station, and the numbers are not comparable to a capacity-factor run. A blank speed is missing data, not calm. In samples, calm is an explicit `0`.

Complete local years have **8,760** timestamps (2025 is not a leap year). Checked files:

- Sparwood CS and Camrose: 8,760 hours, wind speed blank on 0.1% of them.
- Calgary Springbank, January: 744 hours, no blank speeds.
- Argentia: 8,760 hours labeled on the half hour (`00:30` … `23:30`), 0.5% blank.
- Big Trout Lake: 8,760 hours, **4.2%** blank. Completeness has to be counted per station and should be part of the coverage report.

## Which API to use

**Datamart annual CSV, for stations that have one.** One request returns the local calendar year:

`https://dd.weather.gc.ca/today/climate/observations/hourly/csv/{PROV}/climate_hourly_{PROV}_{CLIMATE_ID}_2025_P1H.csv`

There is no year subdirectory. A real file is about 1.5 MB and is encoded as Windows-1252 (the degree sign in the header is not UTF-8). The columns you want are `Date/Time (LST)`, `Wind Dir (10s deg)`, `Wind Spd (km/h)`, and `Wind Spd Flag`. A blank flag means valid; `M` means missing. This is the path the [MSC usage policy](https://eccc-msc.github.io/open-data/usage-policy/readme_en/) asks for when building a local archive.

Discover stations from the inventory, not by listing the province directory. **14** filenames for closed stations still exist and are header-only (417 bytes): Golden A, Castlegar A, Val-d'Or A, and others whose hourly record ended between 1979 and 2019. The inventory's `HLY Last Year`, confirmed by file size, is the check.

**GeoMet `climate-hourly`, for the 331 stations with no Datamart file.** This is an OGC API Features collection, not the WMS map service described on the GeoMet overview page:

`https://api.weather.gc.ca/collections/climate-hourly/items?f=csv&CLIMATE_IDENTIFIER={id}&datetime=2025-01-01T00:00:00Z/2026-01-02T00:00:00Z&limit=10000&properties=UTC_DATE,LOCAL_DATE,WIND_SPEED,WIND_SPEED_FLAG,WIND_DIRECTION,WIND_DIRECTION_FLAG`

The response cap is 10,000 features, so one station-year fits in one request. Calgary Springbank, Beaverlodge, and Bow Island all return about 8,750 hours for the 2025 UTC window even though none of them has a Datamart file. `UTC_DATE` and `LOCAL_DATE` are both present. A few hundred of these requests is far under the policy's 86,400-requests-per-day line; keep a proper User-Agent and use Datamart wherever the annual file exists.

The same collection description repeats the "subset of stations" wording from the climate-observations readme. That wording matches the Datamart bundle. The API itself is wider.

**Monthly bulk download, if you want to avoid GeoMet for the gap.** The documented [Get More Data](https://collaboration.cmc.ec.gc.ca/cmc/climate/Get_More_Data_Plus_de_donnees/) procedure is 12 requests per station, one month each (`timeframe=1`; `Day` is ignored):

`https://climate.weather.gc.ca/climate_data/bulk_data_e.html?format=csv&stationID={STATION_ID}&Year=2025&Month=1&Day=1&timeframe=1&submit=Download+Data`

Springbank, January 2025, returned all 744 hours. The file is UTF-8 and has the same columns. The key is `Station ID`, which ECCC says is an internal number and can change. `Climate ID` is the stable one, and both Datamart and GeoMet use it.

## Clock

Archive time is **local standard time, with no daylight-saving shift**. GeoMet's `UTC_DATE` matches that, and it matches the provincial offsets this project already uses for demand, with two exceptions worth keeping:

- Alberta is UTC−7 and Ontario is UTC−5, including stations whose civil zone differs. Sparwood (Mountain Time, in BC) is stored as UTC−8. Big Trout Lake (Central Time, in Ontario) is stored as UTC−5.
- Newfoundland is a half hour. Argentia local `00:30` is 04:00 UTC (UTC−3:30). Demand in this project is shifted by −4 for all of Newfoundland and Labrador, so those wind hours will not line up with demand on a whole hour.

SWOB on the Datamart is the live observing feed and does not hold 2025. NOAA's hourly archive only has the Canadian stations that report internationally, on a synoptic cadence, so it is a weaker catalogue than this one.