#!/usr/bin/env python3
"""Global atmospheric river categories from the latest operational ECMWF IFS run.

Integrated vapor transport is the magnitude of the eastward and northward
vertical integrals. Each grid point is scored with the Scripps scale from
Ralph et al. (2019): the peak IVT sets a preliminary category, and the time
spent at or above 250 kg m-1 s-1 lowers that category when it is under 24
hours and raises it when it is over 48 hours. The map keeps the highest
category in the forecast window. The 00 and 12 UTC runs use 168 hours. The
06 and 18 UTC runs stop at 144 hours. Downloaded GRIB stays in the work
directory and is deleted after the page is written. It is not committed.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lib.c3s_globes import _seo, _site_nav  # noqa: E402
from lib.snow_forecast import (  # noqa: E402
    SOURCES,
    _as_cycle,
    _clock,
    _cycle_phrase,
    _day,
    _eastern,
)

PAGE_PATH = "/weather/atmospheric-rivers"
TITLE = "Atmospheric rivers"
COASTS_URL = "/climate_imagery/moisture_coasts.js?v=1"
BLANK_PNG = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)
BLANK_GIF = "data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7"
FRAME = (0.0, 360.0, -90.0, 90.0)
LAND_BIN = 255
LAND_COLOR = "#d9dee6"
IVT_MIN = 250.0
# A breakpoint opens the next category. 1,250 and above is category 5.
IVT_EDGES = (250.0, 500.0, 750.0, 1000.0, 1250.0)
CATEGORY_NAMES = ("", "Weak", "Moderate", "Strong", "Extreme", "Exceptional")
COLORS = ["#2F6FBB", "#3E9B4A", "#E2B400", "#E36A12", "#C4232C"]
LABELS = ["1 Weak", "2 Moderate", "3 Strong", "4 Extreme", "5 Exceptional"]
PAPER_CREDIT = (
    "Ralph, F. M., and Coauthors, 2019: A scale to characterize the strength "
    "and impacts of atmospheric rivers. Bull. Amer. Meteor. Soc., 100, 269–289, "
    "https://doi.org/10.1175/BAMS-D-18-0023.1"
)
SHORT_GAP_HOURS = 6.0


def forecast_hours(cycle: datetime) -> int:
    """00 and 12 UTC reach a week. 06 and 18 UTC are published through 144 hours."""
    hour = int(cycle.hour)
    if hour in (0, 12):
        return 168
    if hour in (6, 18):
        return 144
    raise ValueError(f"Operational IFS cycles are 00, 06, 12, and 18 UTC, not {hour:02d} UTC")


def forecast_steps(hours: int) -> tuple[int, ...]:
    """3-hourly steps through 144 hours, then 6-hourly steps when the run goes further."""
    if hours < 144 or hours % 6 != 0:
        raise ValueError(f"Forecast length must be 144 hours or a later 6-hour step, not {hours}")
    early = tuple(range(0, 145, 3))
    if hours == 144:
        return early
    return early + tuple(range(150, hours + 1, 6))


def preliminary_category(max_ivt) -> np.ndarray:
    """Category from peak IVT before the duration adjustment. Under 250 is 0."""
    values = np.atleast_1d(np.asarray(max_ivt, dtype=np.float64))
    categories = np.zeros(values.shape, dtype=np.int16)
    finite = np.isfinite(values)
    if finite.any():
        categories[finite] = np.searchsorted(IVT_EDGES, values[finite], side="right").astype(np.int16)
    if np.asarray(max_ivt).ndim == 0:
        return categories[0]
    return categories


def ar_categories(ivt, hours) -> np.ndarray:
    """Highest final category at each point. `ivt` is (time, latitude, longitude)."""
    values = np.asarray(ivt, dtype=np.float64)
    clock = np.asarray(hours, dtype=np.float64)
    if values.ndim != 3:
        raise ValueError("IVT must be a time, latitude, longitude stack")
    if clock.shape != (values.shape[0],):
        raise ValueError("Each IVT step needs one forecast hour")
    if clock.size == 0 or np.any(np.diff(clock) <= 0):
        raise ValueError("Forecast hours must increase")
    gaps = np.empty(clock.shape, dtype=np.float64)
    gaps[0] = clock[1] - clock[0] if clock.size > 1 else 3.0
    if clock.size > 1:
        gaps[1:] = np.diff(clock)

    def step_width(index: int) -> float:
        if index + 1 < clock.size:
            return float(min(clock[index + 1] - clock[index], SHORT_GAP_HOURS))
        if index:
            return float(min(gaps[index], SHORT_GAP_HOURS))
        return 3.0

    active = np.isfinite(values) & (values >= IVT_MIN)
    best = np.zeros(values.shape[1:], dtype=np.uint8)
    in_run = np.zeros(values.shape[1:], dtype=bool)
    run_max = np.zeros(values.shape[1:], dtype=np.float64)
    run_start = np.zeros(values.shape[1:], dtype=np.float64)
    run_lead = np.zeros(values.shape[1:], dtype=np.float64)

    def close(mask: np.ndarray, last_hour: float) -> None:
        nonlocal best
        if not np.any(mask):
            return
        duration = last_hour - run_start + run_lead
        final = preliminary_category(run_max).astype(np.int16)
        final = np.where(duration < 24.0, final - 1, final)
        final = np.where(duration > 48.0, np.minimum(final + 1, 5), final)
        final = np.where(mask, np.clip(final, 0, 5), 0).astype(np.uint8)
        best = np.maximum(best, final)

    for index, hour in enumerate(clock):
        now = active[index]
        continuous = in_run & now & (gaps[index] <= SHORT_GAP_HOURS)
        if index:
            close(in_run & ~continuous, float(clock[index - 1]))
        start = now & ~continuous
        in_run = continuous | start
        run_max = np.where(start, values[index], np.where(continuous, np.fmax(run_max, values[index]), run_max))
        run_start = np.where(start, hour, run_start)
        run_lead = np.where(start, step_width(index), run_lead)
    if clock.size:
        close(in_run, float(clock[-1]))
    return best


def rank_text(categories) -> str:
    strongest = int(np.max(categories)) if np.size(categories) else 0
    if strongest < 1:
        return "No atmospheric river"
    return f"Strongest category {strongest}, {CATEGORY_NAMES[strongest]}"


def window_phrase(cycle: datetime, hours: int) -> str:
    start = _eastern(cycle)
    end = _eastern(cycle + timedelta(hours=hours))
    if start.year == end.year:
        return (
            f"{_clock(start)} {_day(start)} through "
            f"{_clock(end)} {_day(end)}, {end.year} ET"
        )
    return (
        f"{_clock(start)} ET {_day(start)}, {start.year} through "
        f"{_clock(end)} ET {_day(end)}, {end.year}"
    )


def source_line(cycle: datetime) -> str:
    return (
        "ECMWF IFS open data integrated vapor transport from the "
        f"{_cycle_phrase(cycle)} run. A place is shown when that period "
        "reaches an atmospheric river category."
    )


def orient(values, lat, lon):
    """North to south and east from 0° through 360°, so the Pacific is centered."""
    data = np.asarray(values)
    latitudes = np.asarray(lat, dtype=np.float64)
    longitudes = np.mod(np.asarray(lon, dtype=np.float64), 360.0)
    lat_order = np.argsort(latitudes, kind="mergesort")[::-1]
    lon_order = np.argsort(longitudes, kind="mergesort")
    latitudes = latitudes[lat_order]
    longitudes = longitudes[lon_order]
    if data.ndim == 2:
        data = data[lat_order][:, lon_order]
    elif data.ndim == 3:
        data = data[:, lat_order][:, :, lon_order]
    else:
        raise ValueError("Grids must have latitude and longitude as the last two axes")
    if longitudes.size > 1 and np.isclose(longitudes[0], longitudes[-1]):
        longitudes = longitudes[:-1]
        data = data[..., :-1]
    return data, latitudes, longitudes


def pack_categories(categories, lat, lon, land) -> tuple[dict, str]:
    """Grayscale PNG. 0 is ocean, 1–5 are categories, and 255 is land without one."""
    from PIL import Image

    bins, latitudes, longitudes = orient(np.asarray(categories, dtype=np.uint8), lat, lon)
    land_grid, _, _ = orient(np.asarray(land, dtype=bool), lat, lon)
    if bins.shape != land_grid.shape:
        raise ValueError("The land mask does not match the category grid")
    painted = np.zeros(bins.shape, dtype=np.uint8)
    painted[land_grid] = LAND_BIN
    shown = bins >= 1
    painted[shown] = bins[shown]
    buffer = BytesIO()
    Image.fromarray(painted, mode="L").save(buffer, format="PNG", optimize=True)
    import base64

    payload = base64.b64encode(buffer.getvalue()).decode("ascii")
    meta = {
        "nlat": int(painted.shape[0]),
        "nlon": int(painted.shape[1]),
        "latNorth": float(latitudes[0]),
        "latSouth": float(latitudes[-1]),
        "lonWest": float(longitudes[0]),
        "lonEast": float(longitudes[-1]),
    }
    return meta, payload


def render_page(cycle: datetime, hours: int, categories, lat, lon, land) -> str:
    from lib.snow_anomaly import scale_html
    from lib.snow_forecast import snow_scale_html

    meta, field = pack_categories(categories, lat, lon, land)
    span = f"From {window_phrase(cycle, hours)}"
    rank = rank_text(categories)
    source = source_line(cycle)
    view = {
        "key": "ecmwf",
        "button": "ECMWF",
        "title": TITLE,
        "span": span,
        "rank": rank,
        "source": source,
        "cardNote": PAPER_CREDIT,
        "alt": f"{TITLE} from ECMWF IFS, {span[5:]}. {rank}.",
        "filename": "atmospheric-rivers.png",
        "kind": "ar",
        "smooth": False,
        "colors": list(COLORS),
        "over": COLORS[-1],
        "ticks": list(LABELS),
        "nlat": meta["nlat"],
        "nlon": meta["nlon"],
        "latNorth": round(meta["latNorth"], 5),
        "latSouth": round(meta["latSouth"], 5),
        "lonWest": round(meta["lonWest"], 5),
        "lonEast": round(meta["lonEast"], 5),
    }
    payload = {
        "global": True,
        "span": span,
        "rank": rank,
        "source": source,
        "alt": view["alt"],
        "frame": list(FRAME),
        "extent": list(FRAME),
        "nlat": view["nlat"],
        "nlon": view["nlon"],
        "latNorth": view["latNorth"],
        "latSouth": view["latSouth"],
        "lonWest": view["lonWest"],
        "lonEast": view["lonEast"],
        "colors": list(COLORS),
        "over": COLORS[-1],
        "labels": [],
        "land": LAND_COLOR,
        "views": {"ecmwf": view},
    }
    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
    template = (ROOT / "lib" / "snow_anomaly_page.html").read_text(encoding="utf-8")
    html = (
        template.replace("__TITLE__", TITLE)
        .replace("__H2__", TITLE)
        .replace("__SEO__", _seo(PAGE_PATH, TITLE))
        .replace("__NAV__", _site_nav(PAGE_PATH))
        .replace("__VIEW_BUTTONS__", "")
        .replace("__SPAN__", span)
        .replace("__RANK__", rank)
        .replace("__BASEMAP__", COASTS_URL)
        .replace(
            "__FORECAST_FIELDS__",
            f'<img id="field-ecmwf" alt="" hidden src="data:image/png;base64,{field}">',
        )
        .replace("__FIELD__", BLANK_PNG)
        .replace("__DATA__", data)
        .replace("__SNOW_SCALE__", snow_scale_html(hidden=False, colors=COLORS, labels=LABELS))
        .replace("__SCALE__", scale_html(hidden=True))
        .replace("__RANKS_HIDDEN__", " hidden")
        .replace("__RANKS__", "")
        .replace("__NOTES_HIDDEN__", "")
        .replace("__SOURCE__", source)
    )
    html = html.replace('src="/climate_imagery/snow_terrain.jpg?v=1"', f'src="{BLANK_GIF}"')
    html = html.replace('src="/climate_imagery/snow_counties.png?v=1"', f'src="{BLANK_GIF}"')
    return html


def _client(source: str):
    from ecmwf.opendata import Client

    return Client(source=source, model="ifs", resol="0p25", maximum_retries=4, retry_after=8)


def _latest_cycle() -> datetime:
    errors = []
    for source in SOURCES:
        try:
            found = _client(source).latest(
                type="fc", stream="oper", step=144, param="viwve", levtype="sfc"
            )
            cycle = _as_cycle(found)
            print(f"IFS latest 144-hour viwve file is {cycle:%Y-%m-%d %H}z via {source}")
            return cycle
        except Exception as exc:
            errors.append(f"{source}: {exc}")
            print(f"{source} has no IFS 144-hour viwve file yet: {exc}")
    raise RuntimeError(f"No recent IFS integrated vapor transport run ({'; '.join(errors)})")


def _retrieve(param: str, step: int, target: Path, cycle: datetime, sources: tuple[str, ...]) -> str:
    errors = []
    for source in sources:
        if target.exists():
            target.unlink()
        try:
            _client(source).retrieve(
                type="fc",
                stream="oper",
                step=step,
                param=param,
                levtype="sfc",
                date=cycle.strftime("%Y-%m-%d"),
                time=cycle.hour,
                target=str(target),
            )
            print(f"Downloaded IFS {param} step {step} from {source} at {cycle:%Y-%m-%d %H}z")
            return source
        except Exception as exc:
            errors.append(f"{source}: {exc}")
            print(f"{source} IFS {param} step {step} failed: {exc}")
            if target.exists():
                target.unlink()
    raise RuntimeError(f"Could not download IFS {param} step {step} ({'; '.join(errors)})")


def _field(path: Path, names: tuple[str, ...]):
    import xarray as xr

    dataset = xr.open_dataset(path, engine="cfgrib", backend_kwargs={"indexpath": ""})
    try:
        chosen = None
        for name in names:
            if name in dataset:
                chosen = dataset[name]
                break
        if chosen is None:
            for variable in dataset.data_vars:
                short = str(dataset[variable].attrs.get("GRIB_shortName", "")).lower()
                if short in names:
                    chosen = dataset[variable]
                    break
        if chosen is None:
            raise ValueError(f"{path.name} has none of {names}")
        units = str(chosen.attrs.get("units") or chosen.attrs.get("GRIB_units") or "")
        lat = np.asarray(chosen.latitude.values, dtype=np.float64)
        lon = np.asarray(chosen.longitude.values, dtype=np.float64)
        return np.asarray(chosen.values, dtype=np.float64), lat, lon, units
    finally:
        dataset.close()


def _load_cycle(directory: Path, cycle: datetime) -> dict:
    hours = forecast_hours(cycle)
    steps = forecast_steps(hours)
    preferred: tuple[str, ...] = SOURCES
    east_rows = []
    north_rows = []
    lat = lon = None
    for step in steps:
        east_path = directory / f"viwve-{step}.grib2"
        north_path = directory / f"viwvn-{step}.grib2"
        try:
            source = _retrieve("viwve", step, east_path, cycle, preferred)
            preferred = (source, *tuple(item for item in SOURCES if item != source))
            _retrieve("viwvn", step, north_path, cycle, preferred)
            east, east_lat, east_lon, east_units = _field(east_path, ("viwve", "p71.162"))
            north, north_lat, north_lon, north_units = _field(north_path, ("viwvn", "p72.162"))
            if east.shape != north.shape or not np.allclose(east_lat, north_lat) or not np.allclose(east_lon, north_lon):
                raise ValueError(f"Step {step} vapor-flux components are not on the same grid")
            if lat is None:
                lat, lon = east_lat, east_lon
            elif east.shape != (lat.size, lon.size) or not np.allclose(east_lat, lat) or not np.allclose(east_lon, lon):
                raise ValueError(f"Step {step} is not on the first-step grid")
            east_rows.append(east)
            north_rows.append(north)
            print(f"Step {step} units {east_units} and {north_units}")
        finally:
            east_path.unlink(missing_ok=True)
            north_path.unlink(missing_ok=True)
            east_path.with_suffix(east_path.suffix + ".idx").unlink(missing_ok=True)
            north_path.with_suffix(north_path.suffix + ".idx").unlink(missing_ok=True)
    mask_path = directory / "lsm.grib2"
    try:
        _retrieve("lsm", 0, mask_path, cycle, preferred)
        mask, mask_lat, mask_lon, _units = _field(mask_path, ("lsm",))
    finally:
        mask_path.unlink(missing_ok=True)
        mask_path.with_suffix(mask_path.suffix + ".idx").unlink(missing_ok=True)
    if mask.shape != east_rows[0].shape or not np.allclose(mask_lat, lat) or not np.allclose(mask_lon, lon):
        raise ValueError("The land mask is not on the vapor-flux grid")
    east = np.stack(east_rows)
    north = np.stack(north_rows)
    ivt = np.hypot(east, north)
    categories = ar_categories(ivt, steps)
    return {
        "cycle": cycle,
        "hours": hours,
        "categories": categories,
        "lat": lat,
        "lon": lon,
        "land": np.asarray(mask) >= 0.5,
    }


def load_forecast(work: Path) -> dict:
    directory = work / "ar-grib"
    directory.mkdir(parents=True, exist_ok=True)
    cycle = _latest_cycle()
    errors = []
    try:
        for _attempt in range(4):
            try:
                loaded = _load_cycle(directory, cycle)
                print(
                    f"IFS {cycle:%Y-%m-%d %H}z {loaded['hours']} h: "
                    f"{rank_text(loaded['categories'])}"
                )
                return loaded
            except Exception as exc:
                errors.append(f"{cycle:%Y-%m-%d %H}z: {exc}")
                print(f"IFS {cycle:%Y-%m-%d %H}z failed: {exc}")
                cycle = cycle - timedelta(hours=6)
        raise RuntimeError(f"No usable IFS integrated vapor transport run ({'; '.join(errors)})")
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def build(work: Path) -> Path:
    work.mkdir(parents=True, exist_ok=True)
    loaded = load_forecast(work)
    html = render_page(
        loaded["cycle"],
        loaded["hours"],
        loaded["categories"],
        loaded["lat"],
        loaded["lon"],
        loaded["land"],
    )
    target = work / "atmospheric-rivers.html"
    target.write_text(html, encoding="utf-8")
    print(f"Page: {target} ({target.stat().st_size:,} bytes)")
    return target


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build the global atmospheric river page")
    parser.add_argument("--work", required=True, help="Directory for the finished page")
    args = parser.parse_args(argv)
    build(Path(args.work).expanduser())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
