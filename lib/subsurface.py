#!/usr/bin/env python3
"""Equatorial Pacific subsurface page for /climate/oceans-subsurface.

The private archive is s3://bennollweather/subsurface_archive/subsurface_daily_archive.zarr.
Each publish writes yearly uint8 extracts under climate/oceans-subsurface, the page,
and the three legacy climate_imagery PNGs. The dual-panel PNG is not uploaded.

A new day is appended only when COPERNICUSMARINE_SERVICE_USERNAME and
COPERNICUSMARINE_SERVICE_PASSWORD are set. Without them the job keeps the
archive as it is and still publishes when the layout or the public extract
is behind that archive.
"""

from __future__ import annotations

import argparse
import json
import os
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lib.c3s_globes import _seo, _site_nav  # noqa: E402

PAGE_PATH = "/climate/oceans-subsurface"
TITLE = "Subsurface"
LAYOUT_REV = 2
START_YEAR = 1993
CLIM_START = 1993
CLIM_END = 2025
CATCHUP_DAYS = 14
ZARR_URI = "s3://bennollweather/subsurface_archive/subsurface_daily_archive.zarr"
STATE_URI = "s3://bennollweather/subsurface_archive/state.json"
PUBLIC_INDEX = "https://benweather.com/climate/oceans-subsurface/index.json"
BUCKET = "bennollweather"
CMEMS_MY = "cmems_obs-mob_glo_phy_my_0.125deg_P1D-m"
CMEMS_NRT = "cmems_obs-mob_glo_phy_nrt_0.125deg_P1D-m"
CMEMS_LAST_MY_YEAR = 2024
CMEMS_LAT = (-5.1, 5.1)
CMEMS_LON_BANDS = ((119.9, 179.99), (-180.0, -79.9))
CMEMS_MAX_DEPTH = 305.0
SECTION_LON = (120.0, 280.0)
PLOT_LON = (125.0, 280.0)
MAP_LON = (125.0, 280.0)
MAP_LAT = (-20.0, 60.0)
MAGIC = b"SUB1"
HEADER = struct.Struct("<4s6H")
HOT = struct.Struct("<HHhHHh")
LEGACY_LEFT = "Data: Copernicus Marine Service"
LEGACY_RIGHT = "BEN NOLL/THE WASHINGTON POST"
LEGACY_ACTUAL_LEFT = "Data: Copernicus Marine Service (ARMOR3D)"
ANOMALY_STOPS = (
    (0.0, "#173f7a"),
    (0.125, "#6f9fd0"),
    (0.25, "#f7f7f2"),
    (0.30, "#fee08b"),
    (0.35, "#fdae61"),
    (0.40, "#f46d43"),
    (0.45, "#d73027"),
    (0.55, "#b2182b"),
    (0.65, "#8b0a3c"),
    (0.75, "#5e0035"),
    (0.825, "#8e2a8f"),
    (0.90, "#c05bc4"),
    (0.9625, "#e59ae0"),
    (1.0, "#f6cdf0"),
)
MONTHS = (
    "",
    "Jan.",
    "Feb.",
    "March",
    "April",
    "May",
    "June",
    "July",
    "Aug.",
    "Sept.",
    "Oct.",
    "Nov.",
    "Dec.",
)


def log(message: str) -> None:
    print(redact(message), flush=True)


def clear_empty_aws_env() -> None:
    """An empty AWS_PROFILE makes the AWS CLI look up a profile named ''."""
    if os.environ.get("AWS_PROFILE", None) == "":
        os.environ.pop("AWS_PROFILE", None)
    for key in ("REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "AWS_CA_BUNDLE"):
        if os.environ.get(key) == "":
            os.environ.pop(key, None)


def redact(text: str) -> str:
    cleaned = text
    for key in (
        "COPERNICUSMARINE_SERVICE_PASSWORD",
        "COPERNICUSMARINE_SERVICE_USERNAME",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "AWS_ACCESS_KEY_ID",
    ):
        value = os.environ.get(key) or ""
        if len(value) >= 4:
            cleaned = cleaned.replace(value, "***")
    return cleaned


def ap_day(when: date, *, with_year: bool = True) -> str:
    text = f"{MONTHS[when.month]} {when.day}"
    if with_year:
        text += f", {when.year}"
    return text


def mmdd(when: date) -> int:
    return when.month * 100 + when.day


def date_from_mmdd(year: int, code: int) -> date:
    return date(year, code // 100, code % 100)


def anomaly_levels() -> np.ndarray:
    """0.125°C bands from −5 to +15.

    Half-degree bands left long flat stretches in the painted field. The
    source grid is already 0.125°, and this matches that spacing.
    """
    count = int(round((15.0 - (-5.0)) / 0.125)) + 1
    return np.linspace(-5.0, 15.0, count)


def temperature_levels() -> np.ndarray:
    return np.arange(8.0, 36.0, 1.0)


def _hex_color(rgba: np.ndarray) -> str:
    red, green, blue = (int(round(float(channel) * 255)) for channel in rgba[:3])
    return f"#{red:02x}{green:02x}{blue:02x}"


def _sample_palette(levels: np.ndarray, cmap) -> list[str]:
    from matplotlib import colors

    norm = colors.BoundaryNorm(levels, ncolors=cmap.N, clip=False)
    step = float(levels[1] - levels[0])
    samples = [float(levels[0] - step)]
    samples.extend(((levels[:-1] + levels[1:]) / 2.0).tolist())
    samples.append(float(levels[-1] + step))
    painted = cmap(norm(np.asarray(samples, dtype=float)))
    return [_hex_color(row) for row in painted]


@lru_cache(maxsize=1)
def anomaly_palette() -> list[str]:
    """Original anomaly legend. Values past either end keep that end's color."""
    from matplotlib import colors

    cmap = colors.LinearSegmentedColormap.from_list(
        "subsurface_positive_emphasis",
        list(ANOMALY_STOPS),
        N=256,
    )
    return _sample_palette(anomaly_levels(), cmap)


@lru_cache(maxsize=1)
def temperature_palette() -> list[str]:
    """cmocean thermal, unchanged. Values past either end keep that end's color."""
    import cmocean

    return _sample_palette(temperature_levels(), cmocean.cm.thermal)


def classify(values: np.ndarray, levels: np.ndarray) -> np.ndarray:
    """Map degrees to 0 (missing) or 1..len(palette). Palette index is value - 1."""
    finite = np.isfinite(values)
    out = np.zeros(values.shape, dtype=np.uint8)
    if finite.any():
        bins = np.digitize(np.asarray(values, dtype=float)[finite], levels).astype(np.uint8)
        out[finite] = bins + 1
    return out


def header_size(ntime: int) -> int:
    return HEADER.size + ntime * 2


def plane_offset(ntime: int, ndepth: int, nlon: int, index: int, variable: str) -> int:
    plane = ndepth * nlon
    base = header_size(ntime)
    if variable == "temperature":
        base += ntime * plane
    elif variable != "anomaly":
        raise ValueError(variable)
    return base + index * plane


def hot_offset(ntime: int, ndepth: int, nlon: int, index: int) -> int:
    return header_size(ntime) + 2 * ntime * ndepth * nlon + index * HOT.size


def hot_point(grid: np.ndarray) -> tuple[int, int, int]:
    if grid.size == 0 or not np.isfinite(grid).any():
        return 0, 0, -32768
    flat = int(np.nanargmax(grid))
    depth_index, lon_index = np.unravel_index(flat, grid.shape)
    tenths = int(np.clip(np.rint(float(grid[depth_index, lon_index]) * 10.0), -32767, 32767))
    return int(depth_index), int(lon_index), tenths


def pack_year(
    year: int,
    days: list[int],
    anomaly: np.ndarray,
    temperature: np.ndarray,
    anomaly_hot: list[tuple[int, int, int]],
    temperature_hot: list[tuple[int, int, int]],
) -> bytes:
    """Uncompressed year file. anomaly and temperature are (time, depth, lon) uint8."""
    ntime, ndepth, nlon = anomaly.shape
    if temperature.shape != anomaly.shape:
        raise ValueError("Temperature and anomaly grids do not match.")
    if len(days) != ntime or len(anomaly_hot) != ntime or len(temperature_hot) != ntime:
        raise ValueError("Day counts do not match the grids.")
    parts = [
        HEADER.pack(MAGIC, 1, year, ntime, ndepth, nlon, 0),
        struct.pack(f"<{ntime}H", *days),
        np.ascontiguousarray(anomaly, dtype=np.uint8).tobytes(),
        np.ascontiguousarray(temperature, dtype=np.uint8).tobytes(),
    ]
    for anomaly_point, temperature_point in zip(anomaly_hot, temperature_hot):
        parts.append(HOT.pack(*anomaly_point, *temperature_point))
    return b"".join(parts)


def pending_days(last: date, today: date, limit: int = CATCHUP_DAYS) -> list[date]:
    """Calendar days after last, through today, skipping Feb. 29 and capped at limit."""
    found: list[date] = []
    cursor = last + timedelta(days=1)
    steps = 0
    while cursor <= today and steps < limit:
        steps += 1
        if not (cursor.month == 2 and cursor.day == 29):
            found.append(cursor)
        cursor += timedelta(days=1)
    return found


def needs_publish(state: dict, public: dict | None, end: str) -> bool:
    archived = state.get("end") == end and state.get("layout") == LAYOUT_REV
    shared = bool(
        public
        and public.get("archiveEnd") == end
        and public.get("layout") == LAYOUT_REV
    )
    return not (archived and shared)


def _top_face(ax: list[float]) -> dict[str, float]:
    front_left = ax[0]
    front_right = ax[0] + ax[2]
    front_top = ax[1] + ax[3]
    height = 0.185
    lift = 0.020
    shrink = 0.065
    return {
        "frontLeft": front_left,
        "frontRight": front_right,
        "frontTop": front_top,
        "topLeft": front_left + shrink,
        "topRight": front_right - shrink,
        "topYLeft": front_top + height + lift,
        "topYRight": front_top + height + lift,
    }


def _legend_box(panel: list[float]) -> list[float]:
    """Anomaly legend box, wide enough that +15 sits clear of +10."""
    width = 0.46
    height = 0.072
    return [panel[0] + panel[2] - width - 0.016, panel[1] + 0.018, width, height]


@lru_cache(maxsize=1)
def page_layout() -> dict:
    """Figure boxes for the four in-page graphics. Y grows from the bottom."""
    anomaly = anomaly_palette()
    temperature = temperature_palette()
    single_section = [0.045, 0.042, 0.910, 0.658]
    single_face = _top_face(single_section)
    compare_bottom = 0.035
    panel_h = 0.325
    compare_lower = [0.045, compare_bottom, 0.910, panel_h]
    compare_upper = [0.045, compare_bottom + panel_h, 0.910, panel_h]
    upper_face = _top_face(compare_upper)
    anomaly_bar = {
        "ticks": [-5, 0, 5, 10, 15],
        "signed": True,
        "ink": "#000000",
        "stroke": "#ffffff",
        "outline": "#000000",
        "contained": True,
    }
    return {
        "layout": LAYOUT_REV,
        "anomalyColors": anomaly,
        "temperatureColors": temperature,
        "missingSection": "#ffffff",
        "missingActual": "#555555",
        "missingStripe": "#bdbdbd",
        "ocean": "#555555",
        "land": "#d9d9d9",
        "map": {"lon": list(MAP_LON), "lat": list(MAP_LAT)},
        "single": {
            "canvas": [2000, 1400],
            "section": single_section,
            "lon": list(PLOT_LON),
            "face": single_face,
            "date": {
                "x": 0.11,
                "y": single_face["topYLeft"] + 0.068,
                "pt": 46,
                "va": "top",
                "color": "#171717",
                "stroke": "#f4f5f7",
            },
            "colorbar": {"box": _legend_box(single_section), **anomaly_bar},
        },
        "compare": {
            "canvas": [2000, 1720],
            "top": compare_upper,
            "bottom": compare_lower,
            "lon": list(PLOT_LON),
            "face": upper_face,
            "date": {
                "x": 0.11,
                "y": upper_face["topYLeft"] + 0.02,
                "pt": 44,
                "va": "bottom",
                "color": "#171717",
                "stroke": "",
            },
            "year": {"x": 0.015, "y": 0.94, "pt": 52, "color": "#000000"},
            "colorbar": {"box": _legend_box(compare_lower), **anomaly_bar},
        },
        "actual": {
            "canvas": [2000, 1700],
            "left": 0.115,
            "top": [0.115, 0.5600, 0.855, 0.2471],
            "bottom": [0.115, 0.1412, 0.855, 0.2294],
            "lon": list(SECTION_LON),
            "title": {"x": 0.115, "y": 0.9576, "pt": 54},
            "date": {"x": 0.115, "y": 0.9106, "pt": 44, "color": "#4d565f"},
            "anomalyLabel": {"y": 0.8541, "pt": 40},
            "temperatureLabel": {"y": 0.4118, "pt": 40},
            "anomalyBar": {"box": [0.50, 0.8247, 0.46, 0.0588], "ticks": [-5, 0, 5, 10, 15], "signed": True},
            "temperatureBar": {"box": [0.50, 0.3824, 0.46, 0.0588], "ticks": [10, 15, 20, 25, 30, 35], "signed": False},
            "footerAnomaly": 0.4941,
            "footerTemperature": 0.0676,
            "footerPt": 38,
            "tickPt": 34,
            "barPt": 30,
        },
        "stripes": {"canvas": [3000, 1000], "labelY": 0.015},
    }


def render_page() -> str:
    template = (ROOT / "lib" / "subsurface_page.html").read_text(encoding="utf-8")
    layout = json.dumps(page_layout(), separators=(",", ":")).replace("<", "\\u003c")
    return (
        template.replace("__TITLE__", TITLE)
        .replace("__SEO__", _seo(PAGE_PATH, TITLE))
        .replace("__NAV__", _site_nav(PAGE_PATH))
        .replace("__LAYOUT__", layout)
    )


def credentials_present() -> bool:
    user = (os.environ.get("COPERNICUSMARINE_SERVICE_USERNAME") or "").strip()
    password = (os.environ.get("COPERNICUSMARINE_SERVICE_PASSWORD") or "").strip()
    return bool(user and password)


def dataset_for_year(year: int) -> str:
    if year <= CMEMS_LAST_MY_YEAR:
        return CMEMS_MY
    return CMEMS_NRT


def cmems_has_no_data(exc: BaseException) -> bool:
    message = str(exc).lower()
    if "exceed the dataset coordinates" in message and "time" in message:
        return True
    return "no data" in message or "not available" in message


def _aws_env() -> dict[str, str]:
    env = os.environ.copy()
    env.pop("AWS_PROFILE", None)
    for key in ("REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "AWS_CA_BUNDLE"):
        if env.get(key) == "":
            env.pop(key, None)
    return env


def aws(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["aws", *args],
        check=check,
        capture_output=True,
        text=True,
        env=_aws_env(),
    )


def read_state(work: Path) -> dict:
    dest = work / "remote-state.json"
    result = aws("s3", "cp", STATE_URI, str(dest), "--only-show-errors", check=False)
    if result.returncode != 0 or not dest.exists():
        return {}
    return json.loads(dest.read_text(encoding="utf-8"))


def read_public_index() -> dict | None:
    request = urllib.request.Request(PUBLIC_INDEX, headers={"User-Agent": "benweather-subsurface/1.0"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code in (403, 404):
            return None
        raise


def open_archive():
    import s3fs
    import xarray as xr

    file_system = s3fs.S3FileSystem(anon=False)
    store = s3fs.S3Map(root=ZARR_URI, s3=file_system, check=False)
    # The archive is Zarr format 2. xarray now passes zarr_format through, and
    # zarr 3 accepts that while still reading and appending this store.
    dataset = xr.open_zarr(store, consolidated=True, zarr_format=2)
    return dataset, store


def _as_date(value) -> date:
    stamp = np.datetime64(value, "D")
    year, month, day = (int(part) for part in str(stamp).split("-"))
    return date(year, month, day)


def archive_dates(dataset) -> list[date]:
    return [_as_date(value) for value in dataset.time.values]


def fill_along_longitude(grid: np.ndarray) -> np.ndarray:
    filled = np.array(grid, dtype=float, copy=True)
    positions = np.arange(filled.shape[1])
    for row in filled:
        good = np.isfinite(row)
        count = int(good.sum())
        if count >= 2:
            row[:] = np.interp(positions, positions[good], row[good])
        elif count == 1:
            row[:] = row[good][0]
    return filled


def quantize(values: np.ndarray, scale: float, offset: float, fill: int = -32768) -> np.ndarray:
    out = np.full(values.shape, fill, dtype=np.int16)
    good = np.isfinite(values)
    if not good.any():
        return out
    scaled = np.rint((values[good] - offset) / scale)
    if np.any(np.abs(scaled) > 32767):
        raise ValueError("A new subsurface value does not fit the archive int16 encoding.")
    out[good] = scaled.astype(np.int16)
    return out


def _encoding(array) -> tuple[float, float, int]:
    scale = float(array.attrs["scale_factor"])
    offset = float(array.attrs["add_offset"])
    fill = int(array.attrs.get("_FillValue", -32768))
    return scale, offset, fill


def _append_optional(group, name: str, value, length: int) -> None:
    if name not in group:
        return
    array = group[name]
    if int(array.shape[0]) != length:
        log(f"Leaving {name} unchanged because its length is {array.shape[0]}.")
        return
    try:
        sample = np.asarray(value, dtype=array.dtype)
    except (TypeError, ValueError):
        log(f"Leaving {name} unchanged because {array.dtype} cannot store the new value.")
        return
    array.resize((length + 1,) + tuple(array.shape[1:]))
    array[length] = sample


def append_record(store, when: date, temperature: np.ndarray, anomaly: np.ndarray, previous: date) -> None:
    import zarr

    group = zarr.open_group(store, mode="a", zarr_format=2)
    temp_array = group["temperature"]
    anom_array = group["anomaly"]
    time_array = group["time"]
    length = int(temp_array.shape[0])
    if int(anom_array.shape[0]) != length or int(time_array.shape[0]) != length:
        raise RuntimeError("Archive time axis lengths do not match. Not appending.")
    origin = date(1993, 1, 1)
    raw_last = float(np.asarray(time_array[-1]).reshape(-1)[0])
    expected = float((previous - origin).days)
    if abs(raw_last - expected) > 0.75:
        raise RuntimeError(
            "The archive time axis is not days since 1993-01-01 "
            f"(last value {raw_last}, expected {expected} for {previous.isoformat()}). Not appending."
        )
    temp_scale, temp_offset, temp_fill = _encoding(temp_array)
    anom_scale, anom_offset, anom_fill = _encoding(anom_array)
    temp_raw = quantize(temperature, temp_scale, temp_offset, temp_fill)
    anom_raw = quantize(anomaly, anom_scale, anom_offset, anom_fill)
    day_number = (when - origin).days
    temp_array.resize((length + 1,) + tuple(temp_array.shape[1:]))
    anom_array.resize((length + 1,) + tuple(anom_array.shape[1:]))
    time_array.resize((length + 1,) + tuple(time_array.shape[1:]))
    temp_array[length] = temp_raw
    anom_array[length] = anom_raw
    time_array[length] = np.asarray(day_number, dtype=time_array.dtype)
    _append_optional(group, "year", when.year, length)
    _append_optional(group, "month", when.month, length)
    _append_optional(group, "day", when.day, length)
    _append_optional(group, "date_folder", f"{MONTHS[when.month][:3].lower()}{when.day:02d}", length)
    _append_optional(group, "source_file", "cmems", length)
    zarr.consolidate_metadata(store)


def _open_cmems_day(year: int, month: int, day: int):
    import inspect

    import copernicusmarine
    import xarray as xr

    user = os.environ["COPERNICUSMARINE_SERVICE_USERNAME"]
    password = os.environ["COPERNICUSMARINE_SERVICE_PASSWORD"]
    signature = inspect.signature(copernicusmarine.open_dataset)
    start = f"{year:04d}-{month:02d}-{day:02d}T00:00:00"
    end = f"{year:04d}-{month:02d}-{day:02d}T23:59:59"
    parts = []
    for west, east in CMEMS_LON_BANDS:
        kwargs = {
            "dataset_id": dataset_for_year(year),
            "variables": ["to"],
            "minimum_longitude": west,
            "maximum_longitude": east,
            "minimum_latitude": CMEMS_LAT[0],
            "maximum_latitude": CMEMS_LAT[1],
            "minimum_depth": 0,
            "maximum_depth": CMEMS_MAX_DEPTH,
            "start_datetime": start,
            "end_datetime": end,
        }
        if "username" in signature.parameters:
            kwargs["username"] = user
            kwargs["password"] = password
        if "disable_progress_bar" in signature.parameters:
            kwargs["disable_progress_bar"] = True
        opened = copernicusmarine.open_dataset(**kwargs)
        if opened.sizes.get("time", 0) == 0:
            return None
        parts.append(opened.load())
    return xr.concat(parts, dim="longitude")


def download_day(year: int, month: int, day: int):
    last_error: BaseException | None = None
    for attempt in range(1, 4):
        try:
            return _open_cmems_day(year, month, day)
        except Exception as exc:
            if cmems_has_no_data(exc):
                log(f"CMEMS has no {year:04d}-{month:02d}-{day:02d} yet.")
                return None
            last_error = exc
            log(f"CMEMS attempt {attempt} failed for {year:04d}-{month:02d}-{day:02d}: {exc}")
            time.sleep(5 * attempt)
    assert last_error is not None
    raise last_error


def on_archive_grid(field, depth: np.ndarray, longitude: np.ndarray) -> np.ndarray:
    """Latitude-weighted mean, then the archive depth and longitude."""
    weights = np.cos(np.deg2rad(field.latitude))
    mean = field.weighted(weights).mean("latitude")
    longitude_360 = np.mod(mean.longitude.values.astype(float), 360.0)
    mean = mean.assign_coords(longitude=longitude_360).sortby("longitude")
    mean = mean.sel(longitude=slice(SECTION_LON[0] - 1, SECTION_LON[1] + 1))
    mean = mean.interp(longitude=longitude, method="linear")
    mean = mean.interp(depth=depth, method="linear")
    return fill_along_longitude(np.asarray(mean.values, dtype=float))


def _climatology_sample(downloaded, depth: np.ndarray, longitude: np.ndarray) -> np.ndarray:
    field = downloaded["to"]
    if "time" in field.dims:
        field = field.isel(time=0, drop=True)
    return on_archive_grid(field, depth, longitude)


def climatology_from_copernicus(dataset, month: int, day: int) -> np.ndarray:
    """Mean of one calendar day over 1993–2025, for days the archive never stored."""
    depth = np.asarray(dataset.depth.values, dtype=float)
    longitude = np.asarray(dataset.longitude.values, dtype=float)
    samples = []
    for year in range(CLIM_START, CLIM_END + 1):
        try:
            date(year, month, day)
        except ValueError:
            continue
        downloaded = download_day(year, month, day)
        if downloaded is None:
            log(f"No Copernicus field for {year:04d}-{month:02d}-{day:02d}.")
            continue
        samples.append(_climatology_sample(downloaded, depth, longitude))
        log(f"Climatology {year:04d}-{month:02d}-{day:02d} ({len(samples)})")
    if len(samples) < 10:
        raise RuntimeError(
            f"Not enough {CLIM_START}–{CLIM_END} days to climatologize {month:02d}-{day:02d}."
        )
    return np.nanmean(np.stack(samples, axis=0), axis=0)


def climatology(dataset, month: int, day: int) -> np.ndarray:
    days = archive_dates(dataset)
    picks = [
        index
        for index, item in enumerate(days)
        if item.month == month and item.day == day and CLIM_START <= item.year <= CLIM_END
    ]
    if len(picks) >= 10:
        mean = dataset.temperature.isel(time=picks).mean("time").values
        return np.asarray(mean, dtype=float)
    log(
        f"The archive has {len(picks)} {month:02d}-{day:02d} days in "
        f"{CLIM_START}–{CLIM_END}. Building that climatology from Copernicus."
    )
    return climatology_from_copernicus(dataset, month, day)


def catch_up(dataset, store, today: date) -> int:
    if not credentials_present():
        log(
            "Copernicus Marine credentials are not set "
            "(COPERNICUSMARINE_SERVICE_USERNAME and COPERNICUSMARINE_SERVICE_PASSWORD). "
            "Skipping the archive append. Add those GitHub secrets to publish new days."
        )
        return 0
    days = archive_dates(dataset)
    if not days:
        raise RuntimeError("The subsurface archive has no days.")
    added = 0
    previous = days[-1]
    depth = np.asarray(dataset.depth.values, dtype=float)
    longitude = np.asarray(dataset.longitude.values, dtype=float)
    for when in pending_days(previous, today):
        log(f"Checking CMEMS for {when.isoformat()}")
        downloaded = download_day(when.year, when.month, when.day)
        if downloaded is None:
            break
        field = downloaded["to"]
        if "time" in field.dims:
            field = field.isel(time=0, drop=True)
        temperature = on_archive_grid(field, depth, longitude)
        baseline = climatology(dataset, when.month, when.day)
        anomaly = fill_along_longitude(temperature - baseline)
        append_record(store, when, temperature, anomaly, previous)
        previous = when
        added += 1
        log(f"Appended {when.isoformat()}")
    if added:
        log(f"Appended {added} day{'s' if added != 1 else ''}.")
    else:
        log("No new CMEMS day to append.")
    return added


def _font(weight: str):
    """Franklin faces shipped with the repo.

    The notebook used Franklin ITC Bold for titles and year labels, and
    Franklin ITC Light for credits, ticks, and color bars. Those files are
    not on the runner, so the same two weights come from Libre Franklin.
    """
    from matplotlib import font_manager

    filename = {
        "bold": "LibreFranklin-Bold.ttf",
        "light": "LibreFranklin-Light.ttf",
    }[weight]
    path = ROOT / "assets" / "fonts" / filename
    if not path.is_file():
        raise RuntimeError(f"Missing font {path}")
    return font_manager.FontProperties(fname=str(path))


def _anomaly_cmap():
    from matplotlib import colors

    cmap = colors.LinearSegmentedColormap.from_list("subsurface_positive_emphasis", list(ANOMALY_STOPS), N=256)
    norm = colors.BoundaryNorm(anomaly_levels(), ncolors=cmap.N, clip=False)
    return cmap, norm


def _land_polygons():
    import cartopy.io.shapereader as shpreader

    path = shpreader.natural_earth(resolution="50m", category="physical", name="land")
    return list(shpreader.Reader(path).geometries())


def _draw_top_face(fig, ax_box: list[float]) -> None:
    from matplotlib.patches import Polygon
    from shapely.geometry import box
    from shapely.geometry import Polygon as ShapelyPolygon

    ax_face = fig.add_axes([0, 0, 1, 1], zorder=0)
    ax_face.set_xlim(0, 1)
    ax_face.set_ylim(0, 1)
    ax_face.axis("off")
    face = _top_face(ax_box)
    polygon = [
        (face["frontLeft"], face["frontTop"]),
        (face["frontRight"], face["frontTop"]),
        (face["topRight"], face["topYRight"]),
        (face["topLeft"], face["topYLeft"]),
    ]
    face_patch = Polygon(polygon, closed=True, facecolor="#555555", edgecolor="none", linewidth=0, zorder=1)
    ax_face.add_patch(face_patch)
    extent = box(MAP_LON[0], MAP_LAT[0], MAP_LON[1], MAP_LAT[1])

    def project(lon, lat):
        ess = (np.asarray(lon) - MAP_LON[0]) / (MAP_LON[1] - MAP_LON[0])
        tee = (np.asarray(lat) - MAP_LAT[0]) / (MAP_LAT[1] - MAP_LAT[0])
        bottom_x = face["frontLeft"] + ess * (face["frontRight"] - face["frontLeft"])
        top_x = face["topLeft"] + ess * (face["topRight"] - face["topLeft"])
        top_y = face["topYLeft"] + ess * (face["topYRight"] - face["topYLeft"])
        x = bottom_x * (1 - tee) + top_x * tee
        y = np.full_like(ess, face["frontTop"], dtype=float) * (1 - tee) + top_y * tee
        return x, y

    try:
        lands = _land_polygons()
    except Exception as exc:
        log(f"Land polygons were not loaded: {exc}")
        return
    for geom in lands:
        if geom.is_empty:
            continue
        pieces = geom.geoms if geom.geom_type == "MultiPolygon" else [geom]
        for piece in pieces:
            lons = np.asarray([coord[0] for coord in piece.exterior.coords], dtype=float)
            lats = np.asarray([coord[1] for coord in piece.exterior.coords], dtype=float)
            if lons.max() < MAP_LON[0]:
                lons = lons + 360
            elif lons.min() > MAP_LON[1]:
                lons = lons - 360
            poly = ShapelyPolygon(zip(lons, lats))
            if not poly.is_valid:
                poly = poly.buffer(0)
            if not poly.is_valid:
                continue
            clipped = poly.intersection(extent)
            if clipped.is_empty:
                continue
            clipped_parts = clipped.geoms if clipped.geom_type == "MultiPolygon" else [clipped]
            for part in clipped_parts:
                if part.geom_type != "Polygon":
                    continue
                lon_vals, lat_vals = zip(*part.exterior.coords)
                xs, ys = project(lon_vals, lat_vals)
                patch = Polygon(list(zip(xs, ys)), closed=True, facecolor="#d9d9d9", edgecolor="none", zorder=2)
                patch.set_clip_path(face_patch)
                ax_face.add_patch(patch)


def _style_section(ax, west: float, east: float) -> None:
    ax.set_xlim(west, east)
    ax.invert_yaxis()
    ax.set_xticks([])
    ax.set_yticks([])
    for spine in ax.spines.values():
        spine.set_visible(False)


def _anomaly_colorbar(fig, parent, box: list[float]) -> None:
    import matplotlib.pyplot as plt

    cmap, norm = _anomaly_cmap()
    axis = parent.inset_axes(box)
    axis.set_zorder(100)
    axis.patch.set_alpha(1)
    axis.patch.set_facecolor("white")
    bar = fig.colorbar(
        plt.cm.ScalarMappable(norm=norm, cmap=cmap),
        cax=axis,
        orientation="horizontal",
        ticks=[-5, 0, 5, 10, 15],
        extend="both",
    )
    bar.set_ticklabels(["-5", "0", "+5", "+10", "+15˚C"])
    bar.outline.set_linewidth(0.8)
    bar.ax.xaxis.set_ticks_position("top")
    bar.ax.xaxis.set_label_position("top")
    bar.ax.minorticks_off()
    bar.ax.tick_params(length=0, pad=4, colors="black", labeltop=True, labelbottom=False, top=True, bottom=False)
    for label in bar.ax.get_xticklabels():
        label.set_fontproperties(_font("light"))
        label.set_fontsize(29)
        label.set_color("black")


def render_single_png(path: Path, depth, longitude, anomaly: np.ndarray, when: date) -> None:
    import matplotlib.pyplot as plt

    cmap, norm = _anomaly_cmap()
    # Square notebook canvas. The in-page figure is tighter and does not drive these boxes.
    section = [0.045, 0.15, 0.910, 0.470]
    fig = plt.figure(figsize=(20, 20), dpi=100, facecolor="black")
    _draw_top_face(fig, section)
    ax = fig.add_axes(section, zorder=3)
    ax.contourf(longitude, depth, anomaly, levels=anomaly_levels(), cmap=cmap, norm=norm, extend="both", antialiased=False)
    _style_section(ax, PLOT_LON[0], PLOT_LON[1])
    fig.text(
        0.11,
        0.87,
        "Subsurface temperature anomalies on " + ap_day(when, with_year=False),
        color="white",
        fontproperties=_font("bold"),
        ha="left",
        va="top",
        size=46,
        zorder=20,
    )
    _anomaly_colorbar(fig, ax, [0.690, 0.022, 0.285, 0.085])
    fig.text(0.015, 0.012, LEGACY_LEFT, color="white", fontproperties=_font("light"), ha="left", va="bottom", size=26, zorder=200)
    fig.text(0.985, 0.012, LEGACY_RIGHT, color="white", fontproperties=_font("light"), ha="right", va="bottom", size=26, zorder=200)
    fig.savefig(path, dpi=100, facecolor="black", bbox_inches="tight", pad_inches=0)
    plt.close(fig)


def render_actual_png(path: Path, depth, longitude, anomaly: np.ndarray, temperature: np.ndarray, when: date) -> None:
    import cmocean
    import matplotlib.pyplot as plt
    from matplotlib import colors
    from matplotlib.lines import Line2D
    from matplotlib.markers import MarkerStyle

    anom_cmap, anom_norm = _anomaly_cmap()
    levels = temperature_levels()
    temp_cmap = cmocean.cm.thermal
    temp_norm = colors.BoundaryNorm(levels, ncolors=temp_cmap.N, clip=False)
    fig = plt.figure(figsize=(20, 20), dpi=100, facecolor="black")
    top = fig.add_axes([0.115, 0.555, 0.855, 0.225])
    bottom = fig.add_axes([0.115, 0.155, 0.855, 0.205])

    def panel(ax, values, scale_levels, cmap, norm, label, ticks, tick_labels, row_y, color):
        ax.contourf(longitude, depth, values, levels=scale_levels, cmap=cmap, norm=norm, extend="both", antialiased=False)
        ax.set_xlim(*SECTION_LON)
        ax.set_ylim(300, 0)
        ax.set_facecolor("#555555")
        ax.set_yticks([0, 150, 300])
        ax.set_yticklabels(["0", "150", "300 m"])
        xticks = np.arange(140, 280, 40)
        ax.set_xticks(xticks)
        ax.set_xticklabels([_lon_label(float(item)) for item in xticks])
        ax.tick_params(colors="white", length=8, width=2, pad=8)
        for spine in ax.spines.values():
            spine.set_visible(False)
        for tick in ax.get_xticklabels() + ax.get_yticklabels():
            tick.set_fontproperties(_font("light"))
            tick.set_fontsize(34)
            tick.set_color("white")
        fig.text(0.115, row_y, label, color="white", fontproperties=_font("light"), fontsize=40, va="center")
        point = hot_point(values)
        if point[2] != -32768:
            marker = MarkerStyle("o")
            y = float(depth[point[0]])
            x = float(longitude[point[1]])
            ax.add_artist(Line2D([x], [y], marker=marker, markersize=28, markerfacecolor="none", markeredgecolor=color, markeredgewidth=2.2, linestyle="none"))
        bar_ax = fig.add_axes([0.575, row_y - 0.009, 0.39, 0.018])
        bar = fig.colorbar(plt.cm.ScalarMappable(norm=norm, cmap=cmap), cax=bar_ax, orientation="horizontal", ticks=ticks, extend="both")
        bar.set_ticklabels(tick_labels)
        bar.outline.set_visible(False)
        bar.ax.tick_params(colors="white", length=0, pad=6)
        for tick in bar.ax.get_xticklabels():
            tick.set_fontproperties(_font("light"))
            tick.set_fontsize(30)
            tick.set_color("white")

    panel(top, anomaly, anomaly_levels(), anom_cmap, anom_norm, "Temperature anomalies", [-5, 0, 5, 10, 15], ["-5", "0", "+5", "+10", "+15˚C"], 0.835, "#ffee00")
    panel(bottom, temperature, levels, temp_cmap, temp_norm, "Actual temperatures", [10, 15, 20, 25, 30, 35], ["10", "15", "20", "25", "30", "35˚C"], 0.415, "#39ff14")
    fig.text(0.115, 0.950, "Equatorial Pacific subsurface temperatures", color="white", fontproperties=_font("bold"), fontsize=54, va="center")
    fig.text(0.115, 0.903, ap_day(when), color="#dddddd", fontproperties=_font("light"), fontsize=44, va="center")
    anomaly_hot = hot_point(anomaly)
    temperature_hot = hot_point(temperature)
    if anomaly_hot[2] != -32768:
        fig.text(0.165, 0.478, f"Largest anomaly: {anomaly_hot[2] / 10:+.1f}˚C at {_lon_text(float(longitude[anomaly_hot[1]]))}", color="white", fontproperties=_font("light"), fontsize=38, va="center")
    if temperature_hot[2] != -32768:
        fig.text(0.165, 0.078, f"Warmest water: {temperature_hot[2] / 10:.1f}˚C at {_lon_text(float(longitude[temperature_hot[1]]))}", color="white", fontproperties=_font("light"), fontsize=38, va="center")
    fig.text(0.03, 0.016, LEGACY_ACTUAL_LEFT, color="white", fontproperties=_font("light"), fontsize=28, va="center", ha="left")
    fig.text(0.97, 0.016, LEGACY_RIGHT, color="white", fontproperties=_font("light"), fontsize=28, va="center", ha="right")
    fig.savefig(path, dpi=100, facecolor="black")
    plt.close(fig)


def _lon_label(lon: float) -> str:
    lon = lon % 360
    if lon == 180:
        return "180°"
    if lon < 180:
        return f"{lon:.0f}°E"
    return f"{360 - lon:.0f}°W"


def _lon_text(lon: float) -> str:
    lon = lon % 360
    if lon <= 180:
        return f"{lon:.1f}E"
    return f"{360 - lon:.1f}W"


def render_stripes_png(path: Path, depth_count: int, years: list[int], grids: list[np.ndarray | None]) -> None:
    import matplotlib.pyplot as plt
    from matplotlib import colors
    import matplotlib.patheffects as path_effects

    cmap, norm = _anomaly_cmap()
    height = 3000
    width = 9000
    fig = plt.figure(figsize=(width / 450, height / 450), dpi=450, facecolor="black")
    count = len(years)
    for index, (year, grid) in enumerate(zip(years, grids)):
        left = index / count
        ax = fig.add_axes([left, 0, 1 / count, 1], frameon=False)
        ax.imshow(_stripe_rgba(grid, height, depth_count, cmap, norm), origin="upper", aspect="auto", interpolation="bilinear", extent=[0, 1, 1, 0])
        ax.set_xlim(0, 1)
        ax.set_ylim(1, 0)
        ax.axis("off")
        label = ax.text(0.50, 0.985, f"'{year % 100:02d}", transform=ax.transAxes, ha="center", va="top", fontproperties=_font("bold"), fontsize=18, color="black", zorder=20)
        label.set_path_effects([path_effects.withStroke(linewidth=2, foreground="white")])
    fig.savefig(path, dpi=450, facecolor="black", bbox_inches=None, pad_inches=0)
    plt.close(fig)


def _stripe_rgba(grid: np.ndarray | None, height: int, depth_count: int, cmap, norm) -> np.ndarray:
    from matplotlib import colors

    if grid is None:
        rgba = np.empty((height, max(depth_count, 2), 4), dtype=float)
        rgba[...] = colors.to_rgba("#bdbdbd")
        return rgba
    # Depth increases toward the left, so the surface is the right edge.
    rotated = np.asarray(grid, dtype=float).T[:, ::-1]
    source_y = np.linspace(0.0, 1.0, rotated.shape[0])
    target_y = np.linspace(0.0, 1.0, height)
    resized = np.empty((height, rotated.shape[1]), dtype=float)
    for column in range(rotated.shape[1]):
        values = rotated[:, column]
        good = np.isfinite(values)
        if int(good.sum()) >= 2:
            resized[:, column] = np.interp(target_y, source_y[good], values[good])
        elif int(good.sum()) == 1:
            resized[:, column] = values[good][0]
        else:
            resized[:, column] = np.nan
    mapped = cmap(norm(resized))
    mapped[~np.isfinite(resized)] = colors.to_rgba("#bdbdbd")
    return mapped


def _year_slice(dataset, year: int):
    start = np.datetime64(f"{year:04d}-01-01")
    end = np.datetime64(f"{year:04d}-12-31")
    return dataset.sel(time=slice(start, end))


def build_year_file(dataset, year: int) -> tuple[bytes, list[int]] | None:
    subset = _year_slice(dataset, year)
    if int(subset.time.size) == 0:
        return None
    anomaly = np.asarray(subset.anomaly.values, dtype=float)
    temperature = np.asarray(subset.temperature.values, dtype=float)
    days = archive_dates(subset)
    codes = [mmdd(item) for item in days]
    anomaly_bins = classify(anomaly, anomaly_levels())
    temperature_bins = classify(temperature, temperature_levels())
    anomaly_hot = [hot_point(anomaly[index]) for index in range(anomaly.shape[0])]
    temperature_hot = [hot_point(temperature[index]) for index in range(temperature.shape[0])]
    return pack_year(year, codes, anomaly_bins, temperature_bins, anomaly_hot, temperature_hot), codes


def _bin_href(year: int, end: date) -> str:
    href = f"{PAGE_PATH}/{year}.bin"
    if year == end.year:
        href += f"?e={end.strftime('%Y%m%d')}"
    return href


def build_index(dataset, end: date, year_days: dict[int, list[int]]) -> dict:
    depth = [round(float(value), 3) for value in dataset.depth.values]
    longitude = [round(float(value), 4) for value in dataset.longitude.values]
    years = []
    start = date(START_YEAR, 1, 1)
    for year in range(START_YEAR, end.year + 1):
        codes = year_days.get(year, [])
        years.append({"year": year, "days": codes, "href": _bin_href(year, end)})
        if codes and start == date(START_YEAR, 1, 1) and year == START_YEAR:
            start = date_from_mmdd(year, codes[0])
    return {
        "layout": LAYOUT_REV,
        "archiveStart": start.isoformat(),
        "archiveEnd": end.isoformat(),
        "climatology": [CLIM_START, CLIM_END],
        "depth": depth,
        "longitude": longitude,
        "anomalyColors": anomaly_palette(),
        "temperatureColors": temperature_palette(),
        "years": years,
    }


def merge_archive_dates(old: list[date], new: list[date]) -> list[tuple[str, int]]:
    """Order of a chronological insert. Existing rows stay in their relative order."""
    if any(right <= left for left, right in zip(old, old[1:])):
        raise ValueError("Archive dates are not strictly increasing.")
    have = set(old)
    duplicates = sorted(item for item in new if item in have)
    if duplicates:
        raise ValueError("These days are already in the archive: " + ", ".join(item.isoformat() for item in duplicates))
    tagged = [(item, "old", index) for index, item in enumerate(old)]
    tagged.extend((item, "new", index) for index, item in enumerate(new))
    tagged.sort(key=lambda row: row[0])
    if any(tagged[index][0] >= tagged[index + 1][0] for index in range(len(tagged) - 1)):
        raise ValueError("The merged archive dates are not strictly increasing.")
    return [(kind, index) for _, kind, index in tagged]


def years_behind(public: dict | None, days: list[date]) -> list[int]:
    """Years whose public day list does not match the archive."""
    if not days:
        return []
    have: dict[int, list[int]] = {}
    for item in days:
        have.setdefault(item.year, []).append(mmdd(item))
    if not public:
        return sorted(have)
    public_years = {
        int(item["year"]): [int(day) for day in item.get("days") or []]
        for item in public.get("years") or []
    }
    return [year for year, codes in sorted(have.items()) if public_years.get(year) != codes]


def years_to_write(end: date, state: dict, public: dict | None, days: list[date] | None = None) -> list[int]:
    full = list(range(START_YEAR, end.year + 1))
    if state.get("layout") != LAYOUT_REV or not public or public.get("layout") != LAYOUT_REV:
        return full
    behind = years_behind(public, days or [])
    previous = state.get("end") or public.get("archiveEnd")
    if previous != end.isoformat() and end.year not in behind:
        behind.append(end.year)
    return behind


def _days_from_public(public: dict | None) -> dict[int, list[int]]:
    found: dict[int, list[int]] = {}
    if not public:
        return found
    for item in public.get("years") or []:
        found[int(item["year"])] = [int(day) for day in item.get("days") or []]
    return found


def _stripe_grids(dataset, end: date) -> tuple[list[int], list[np.ndarray | None]]:
    years = list(range(START_YEAR, end.year + 1))
    target = np.datetime64(end.replace(year=START_YEAR).isoformat())
    # Select this month-day in every year. Feb. 29 never occurs here.
    code_month, code_day = end.month, end.day
    grids: list[np.ndarray | None] = []
    days = archive_dates(dataset)
    lookup = {item: index for index, item in enumerate(days)}
    for year in years:
        try:
            key = date(year, code_month, code_day)
        except ValueError:
            grids.append(None)
            continue
        index = lookup.get(key)
        if index is None:
            grids.append(None)
            continue
        grids.append(np.asarray(dataset.anomaly.isel(time=index).values, dtype=float))
    del target
    return years, grids


def publish(work: Path, today: date | None = None) -> int:
    clear_empty_aws_env()
    work.mkdir(parents=True, exist_ok=True)
    today = today or datetime.now(timezone.utc).date()
    dataset, store = open_archive()
    try:
        catch_up(dataset, store, today)
    finally:
        dataset.close()
    dataset, store = open_archive()
    try:
        days = archive_dates(dataset)
        if not days:
            raise RuntimeError("The subsurface archive has no days.")
        end = days[-1]
        state = read_state(work)
        public = read_public_index()
        selected = years_to_write(end, state, public, days)
        if not needs_publish(state, public, end.isoformat()) and not selected:
            log(f"Already published {end.isoformat()} layout {LAYOUT_REV}.")
            return 0
        if not selected:
            selected = [end.year]
        known_days = _days_from_public(public)
        bin_dir = work / "bins"
        bin_dir.mkdir(parents=True, exist_ok=True)
        for year in selected:
            log(f"Packing {year}")
            packed = build_year_file(dataset, year)
            if packed is None:
                known_days[year] = []
                continue
            payload, codes = packed
            (bin_dir / f"{year}.bin").write_bytes(payload)
            known_days[year] = codes
        # A full rebuild must list every year, including ones with no file yet.
        if selected[0] == START_YEAR:
            for year in range(START_YEAR, end.year + 1):
                known_days.setdefault(year, [])
        index = build_index(dataset, end, known_days)
        (work / "index.json").write_text(json.dumps(index, separators=(",", ":")), encoding="utf-8")
        (work / "index.html").write_text(render_page(), encoding="utf-8")
        (work / "latest-year.txt").write_text(str(end.year), encoding="utf-8")
        depth = np.asarray(dataset.depth.values, dtype=float)
        longitude = np.asarray(dataset.longitude.values, dtype=float)
        latest = dataset.isel(time=-1)
        anomaly = np.asarray(latest.anomaly.values, dtype=float)
        temperature = np.asarray(latest.temperature.values, dtype=float)
        log(f"Drawing legacy graphics for {end.isoformat()}")
        render_single_png(work / "subsurface_hovmoller.png", depth, longitude, anomaly, end)
        render_actual_png(work / "subsurface_anom_actual.png", depth, longitude, anomaly, temperature, end)
        stripe_years, stripe_grids = _stripe_grids(dataset, end)
        render_stripes_png(work / "el_nino_stripes.png", depth.size, stripe_years, stripe_grids)
        (work / "state.json").write_text(
            json.dumps({"end": end.isoformat(), "layout": LAYOUT_REV}, indent=1) + "\n",
            encoding="utf-8",
        )
        log(f"Prepared {end.isoformat()} layout {LAYOUT_REV}.")
        return 0
    finally:
        dataset.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build the subsurface oceans page.")
    parser.add_argument("--work", default=os.environ.get("WORK_ROOT", "/tmp/monthly-updates/subsurface"))
    args = parser.parse_args(argv)
    try:
        return publish(Path(args.work))
    except Exception as exc:
        import traceback

        log("FAILED\n" + redact(traceback.format_exc()))
        log(redact(str(exc)))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
