#!/usr/bin/env python3
"""Global atmospheric river categories from the latest operational ECMWF IFS run.

Integrated vapor transport is computed from pressure-level specific humidity
and wind, because the open-data files do not include the vapor-flux components.
Each grid point is scored with the Scripps scale from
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
import math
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
# Same neutral land as the climate headlines maps.
LAND_COLOR = "#E8E6E0"
IVT_MIN = 250.0
# A breakpoint opens the next category. 1,250 and above is category 5.
IVT_EDGES = (250.0, 500.0, 750.0, 1000.0, 1250.0)
CATEGORY_NAMES = ("", "Weak", "Moderate", "Strong", "Extreme", "Exceptional")
# Five stops from the NASA precipitation ramp used on the weekly rain map.
# The pale mint and yellow stops are left out so neighboring categories stay distinct.
COLORS = ["#00546C", "#039DC4", "#25C403", "#FF8400", "#FF1E00"]
LABELS = [f"{index} {CATEGORY_NAMES[index]}" for index in range(1, 6)]
# Equal Earth (Šavrič, Patterson, Jenny), Pacific-centered. Poles are short lines.
EQUAL_EARTH_A = (1.340264, -0.081106, 0.000893, 0.003796)
PAPER_CREDIT = (
    "Ralph, F. M., and Coauthors, 2019: A scale to characterize the strength "
    "and impacts of atmospheric rivers. Bull. Amer. Meteor. Soc., 100, 269–289, "
    "https://doi.org/10.1175/BAMS-D-18-0023.1"
)
SHORT_GAP_HOURS = 6.0
GRAVITY = 9.80665
# Open data publishes humidity and wind, not the vapor-flux components.
# These levels hold nearly all of the column.
IVT_LEVELS_HPA = (1000, 925, 850, 700, 600, 500, 400, 300)


def column_ivt(specific_humidity, eastward, northward, levels_hpa, surface_pa) -> np.ndarray:
    """IVT magnitude in kg m-1 s-1. Levels below the surface are left out."""
    humidity = np.asarray(specific_humidity, dtype=np.float64)
    east_wind = np.asarray(eastward, dtype=np.float64)
    north_wind = np.asarray(northward, dtype=np.float64)
    levels = np.asarray(levels_hpa, dtype=np.float64)
    surface = np.asarray(surface_pa, dtype=np.float64)
    if humidity.shape != east_wind.shape or humidity.shape != north_wind.shape:
        raise ValueError("Humidity and wind are not on the same grid")
    if humidity.ndim != 3 or humidity.shape[0] != levels.size:
        raise ValueError("Humidity must be level, latitude, longitude")
    if surface.shape != humidity.shape[1:]:
        raise ValueError("Surface pressure does not match the grid")
    order = np.argsort(levels)
    pressure = levels[order] * 100.0
    humidity = np.array(humidity[order], copy=True)
    east_wind = np.array(east_wind[order], copy=True)
    north_wind = np.array(north_wind[order], copy=True)
    underground = pressure[:, None, None] > surface[None, :, :]
    humidity = np.where(underground, 0.0, humidity)
    east_wind = np.where(underground, 0.0, east_wind)
    north_wind = np.where(underground, 0.0, north_wind)
    if pressure.size < 2:
        return np.zeros(surface.shape, dtype=np.float64)
    top = np.minimum(pressure[:-1, None, None], surface)
    bottom = np.minimum(pressure[1:, None, None], surface)
    thickness = np.maximum(bottom - top, 0.0)
    east_flux = 0.5 * (humidity[:-1] * east_wind[:-1] + humidity[1:] * east_wind[1:])
    north_flux = 0.5 * (humidity[:-1] * north_wind[:-1] + humidity[1:] * north_wind[1:])
    east = np.sum(np.nan_to_num(east_flux) * thickness, axis=0) / GRAVITY
    north = np.sum(np.nan_to_num(north_flux) * thickness, axis=0) / GRAVITY
    return np.hypot(east, north)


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


def equal_earth_aspect() -> float:
    """Width over height of the Pacific-centered Equal Earth bounding box."""
    a1, a2, a3, a4 = EQUAL_EARTH_A
    theta = math.asin(math.sqrt(3) / 2)
    y_limit = a1 * theta + a2 * theta**3 + a3 * theta**7 + a4 * theta**9
    x_limit = (2 * math.sqrt(3) * math.pi) / (3 * a1)
    return x_limit / y_limit


def rank_text(categories) -> str:
    strongest = int(np.max(categories)) if np.size(categories) else 0
    if strongest < 1:
        return "No atmospheric river"
    return "Categorized by strength"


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
        "aspect": equal_earth_aspect(),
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
                type="fc", stream="oper", step=144, param="q", levtype="pl"
            )
            cycle = _as_cycle(found)
            print(f"IFS latest 144-hour file is {cycle:%Y-%m-%d %H}z via {source}")
            return cycle
        except Exception as exc:
            errors.append(f"{source}: {exc}")
            print(f"{source} has no IFS 144-hour file yet: {exc}")
    raise RuntimeError(f"No recent IFS integrated vapor transport run ({'; '.join(errors)})")


def _retrieve(request: dict, step: int, target: Path, cycle: datetime, sources: tuple[str, ...]) -> str:
    label = request["param"]
    errors = []
    for source in sources:
        if target.exists():
            target.unlink()
        try:
            _client(source).retrieve(
                type="fc",
                stream="oper",
                step=step,
                date=cycle.strftime("%Y-%m-%d"),
                time=cycle.hour,
                target=str(target),
                **request,
            )
            print(f"Downloaded IFS {label} step {step} from {source} at {cycle:%Y-%m-%d %H}z")
            return source
        except Exception as exc:
            errors.append(f"{source}: {exc}")
            print(f"{source} IFS {label} step {step} failed: {exc}")
            if target.exists():
                target.unlink()
    raise RuntimeError(f"Could not download IFS {label} step {step} ({'; '.join(errors)})")


def _compact_units(units: str) -> str:
    return units.lower().replace("**", "").replace("-", "").replace("/", "").replace(" ", "")


def _open_grib(path: Path):
    import warnings

    import cfgrib

    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="In a future version of xarray", category=FutureWarning)
        return cfgrib.open_datasets(str(path), backend_kwargs={"indexpath": ""})


def _delete_grib(path: Path) -> None:
    path.unlink(missing_ok=True)
    path.with_suffix(path.suffix + ".idx").unlink(missing_ok=True)


def _pressure_winds(path: Path):
    expected = {"q": "kgkg1", "u": "ms1", "v": "ms1"}
    datasets = _open_grib(path)
    try:
        if len(datasets) != 1:
            raise ValueError(f"{path.name} did not open as one pressure-level set")
        dataset = datasets[0]
        for name, units_key in expected.items():
            if name not in dataset:
                raise ValueError(f"{path.name} is missing {name}")
            units = str(dataset[name].attrs.get("units") or dataset[name].attrs.get("GRIB_units") or "")
            if _compact_units(units) != units_key:
                raise ValueError(f"{name} units are {units}")
        levels = np.asarray(dataset["isobaricInhPa"].values, dtype=np.float64)
        wanted = np.asarray(IVT_LEVELS_HPA, dtype=np.float64)
        if not np.array_equal(np.sort(levels), np.sort(wanted)):
            raise ValueError(f"Pressure levels are {levels.tolist()}")
        order = [int(np.flatnonzero(np.isclose(levels, level))[0]) for level in wanted]
        humidity = np.asarray(dataset["q"].values, dtype=np.float64)[order]
        east = np.asarray(dataset["u"].values, dtype=np.float64)[order]
        north = np.asarray(dataset["v"].values, dtype=np.float64)[order]
        lat = np.asarray(dataset["latitude"].values, dtype=np.float64)
        lon = np.asarray(dataset["longitude"].values, dtype=np.float64)
        return humidity, east, north, lat, lon
    finally:
        for dataset in datasets:
            dataset.close()


def _surface_field(path: Path, name: str):
    datasets = _open_grib(path)
    try:
        dataset = datasets[0]
        if name not in dataset:
            raise ValueError(f"{path.name} is missing {name}")
        values = np.squeeze(np.asarray(dataset[name].values, dtype=np.float64))
        lat = np.asarray(dataset["latitude"].values, dtype=np.float64)
        lon = np.asarray(dataset["longitude"].values, dtype=np.float64)
        units = str(dataset[name].attrs.get("units") or dataset[name].attrs.get("GRIB_units") or "")
        return values, lat, lon, units
    finally:
        for dataset in datasets:
            dataset.close()


def _same_grid(shape, lat, lon, reference_lat, reference_lon) -> bool:
    return shape == (reference_lat.size, reference_lon.size) and np.allclose(lat, reference_lat) and np.allclose(lon, reference_lon)


def _load_cycle(directory: Path, cycle: datetime) -> dict:
    hours = forecast_hours(cycle)
    steps = forecast_steps(hours)
    preferred: tuple[str, ...] = SOURCES
    rows = []
    lat = lon = None
    wind_request = {"param": ["q", "u", "v"], "levtype": "pl", "levelist": list(IVT_LEVELS_HPA)}
    for step in steps:
        wind_path = directory / f"quv-{step}.grib2"
        pressure_path = directory / f"sp-{step}.grib2"
        try:
            source = _retrieve(wind_request, step, wind_path, cycle, preferred)
            preferred = (source, *tuple(item for item in SOURCES if item != source))
            _retrieve({"param": "sp", "levtype": "sfc"}, step, pressure_path, cycle, preferred)
            humidity, east, north, wind_lat, wind_lon = _pressure_winds(wind_path)
            surface, surface_lat, surface_lon, surface_units = _surface_field(pressure_path, "sp")
            if _compact_units(surface_units) != "pa":
                raise ValueError(f"Surface pressure units are {surface_units}")
            if not _same_grid(humidity.shape[1:], wind_lat, wind_lon, wind_lat, wind_lon):
                raise ValueError(f"Step {step} humidity is not a latitude-longitude grid")
            if surface.shape != humidity.shape[1:] or not np.allclose(surface_lat, wind_lat) or not np.allclose(surface_lon, wind_lon):
                raise ValueError(f"Step {step} surface pressure is not on the wind grid")
            if lat is None:
                lat, lon = wind_lat, wind_lon
            elif not _same_grid(humidity.shape[1:], wind_lat, wind_lon, lat, lon):
                raise ValueError(f"Step {step} is not on the first-step grid")
            ivt = column_ivt(humidity, east, north, IVT_LEVELS_HPA, surface)
            rows.append(np.asarray(ivt, dtype=np.float32))
            print(f"Step {step} peak IVT {float(np.nanmax(ivt)):.0f} kg m-1 s-1")
        finally:
            _delete_grib(wind_path)
            _delete_grib(pressure_path)
    mask_path = directory / "lsm.grib2"
    try:
        _retrieve({"param": "lsm", "levtype": "sfc"}, 0, mask_path, cycle, preferred)
        mask, mask_lat, mask_lon, _units = _surface_field(mask_path, "lsm")
    finally:
        _delete_grib(mask_path)
    if mask.shape != rows[0].shape or not np.allclose(mask_lat, lat) or not np.allclose(mask_lon, lon):
        raise ValueError("The land mask is not on the vapor-transport grid")
    categories = ar_categories(np.stack(rows), steps)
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
