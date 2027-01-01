# Subsurface

Equatorial Pacific subsurface temperatures, folded in from the private
`BenNollWeather/subsurface-armor3d` notebook at commit
`28943e6285692497723152cd8609958c4b63e4e0`.

The daily archive stays private at
`s3://bennollweather/subsurface_archive/subsurface_daily_archive.zarr`.
It is a Zarr format 2 store. The job opens it with zarr 3, which current
xarray requires.
The page at `/climate/oceans-subsurface` draws from yearly uint8 extracts in
that same public prefix. The comparison opens on the latest day and that
same day 29 years earlier, so 2026 is shown with 1997 and 2027 with 1998.
Legacy PNGs still overwrite:

- `climate_imagery/subsurface_hovmoller.png`
- `climate_imagery/el_nino_stripes.png`
- `climate_imagery/subsurface_anom_actual.png`

The dual-panel comparison PNG is not uploaded.

New days are appended from Copernicus Marine ARMOR3D when the GitHub secrets
`COPERNICUSMARINE_SERVICE_USERNAME` and `COPERNICUSMARINE_SERVICE_PASSWORD`
are set. Until those exist, the scheduled job skips the download, says so in
the log, and still publishes the page when the public extract is behind the
archive. February 29 is skipped. Dec. 26 through Dec. 31 of 1993–2025 were missing
from the original archive. `backfill_late_december.py` stores those days,
so a later run finds the baseline there and downloads only the new day.
A run appends at most 14 missing days and stops when Copernicus has not
published the next day. A year file is repacked when its day list is
behind the archive, which is how the El Niño stripes gain a backfilled day.

EventBridge rule `monthly-updates-subsurface` starts the workflow at 14:41
and 21:41 UTC. ARMOR3D near-real-time is the analysis from six days earlier.
The product manual targets 16:00 UTC, and the subset service can lag the
files by a few hours. The surface oceans job stays at 20:41.
