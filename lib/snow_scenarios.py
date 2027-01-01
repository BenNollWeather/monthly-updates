"""Rolling monthly snowfall scenarios from the ECMWF extended-range ensemble.

The window starts the day after today in US Eastern time and runs one calendar
month. Each member's snowfall is an anomaly against that run's reforecast
average, in inches at 10:1. Three patterns are the k-means groups of the
latest runs that still cover the window.
"""

from __future__ import annotations

import argparse
import calendar
import html
import json
import os
import re
import subprocess
import textwrap
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
PAGE_PATH = "/weather/snow-forecast-monthly"
TITLE = "Monthly snowfall scenarios"
STATE_URI = "s3://bennollweather/snow-scenarios/state.json"
LAYOUT_REV = "3"
ET = ZoneInfo("America/New_York")
HINDCAST_YEARS = list(range(2006, 2026))
MAX_LEAD = 1104
LOOKBACK_DAYS = 18
POOL = 5
RATIO = 10.0
LEVELS = [-100, -4, -2, -1, -0.5, 0.5, 1, 2, 4, 100]
COLORS = [
    "#8a5a2c",
    "#b88a56",
    "#d8b585",
    "#f4e2b8",
    "#ffffff",
    "#c4d8ee",
    "#92a8d4",
    "#5d7fc0",
    "#2c4496",
]
BELOW = "#8a5a2c"
ABOVE = "#2c4496"
MONTHS = {
    1: "Jan.",
    2: "Feb.",
    3: "March",
    4: "April",
    5: "May",
    6: "June",
    7: "July",
    8: "Aug.",
    9: "Sept.",
    10: "Oct.",
    11: "Nov.",
    12: "Dec.",
}
REGIONS = {
    "Northwest": (42, 49, -125, -116),
    "N. Rockies/N. Plains": (42, 49, -116, -97),
    "Upper Midwest/Gt Lakes": (41, 48, -97, -80),
    "Northeast (NY/New Eng)": (41.5, 47.5, -80, -67),
    "Mid-Atlantic/Appalachians": (36, 41.5, -83, -74),
    "Southwest": (31, 38, -120, -105),
    "Central/S. Plains": (31, 41, -105, -94),
    "Southeast": (30, 36, -92, -78),
}
REGION_NAMES = {
    "Northwest": "Northwest",
    "N. Rockies/N. Plains": "northern Plains",
    "Upper Midwest/Gt Lakes": "Great Lakes",
    "Northeast (NY/New Eng)": "Northeast",
    "Mid-Atlantic/Appalachians": "Appalachians",
    "Southwest": "Southwest",
    "Central/S. Plains": "central Plains",
    "Southeast": "Southeast",
}
LIKELIHOOD = ("Most likely", "Second most likely", "Least likely")


def log(message: str) -> None:
    print(message, flush=True)


def safe_error(exc: BaseException) -> str:
    text = str(exc).splitlines()[-1] if str(exc).splitlines() else exc.__class__.__name__
    text = re.sub(r"(?i)(key|token|password)=[^&\s]+", r"\1=redacted", text)
    return text[:180]


def add_month(day: date) -> date:
    month = day.month + 1
    year = day.year
    if month == 13:
        month = 1
        year += 1
    last = calendar.monthrange(year, month)[1]
    return date(year, month, min(day.day, last))


def window_dates(now: datetime) -> tuple[date, date]:
    """Start the day after today's Eastern date. End is one calendar month later."""
    if now.tzinfo is None:
        raise ValueError("The clock needs a time zone.")
    start = now.astimezone(ET).date() + timedelta(days=1)
    return start, add_month(start)


def ap_day(day: date, *, with_year: bool) -> str:
    text = f"{MONTHS[day.month]} {day.day}"
    if with_year:
        text = f"{text}, {day.year}"
    return text


def ap_range(start: date, end: date) -> str:
    if start.year == end.year:
        return f"{ap_day(start, with_year=False)} through {ap_day(end, with_year=True)}"
    return f"{ap_day(start, with_year=True)} through {ap_day(end, with_year=True)}"


def lead_hours(run: date, valid: date) -> int:
    return (valid - run).days * 24


def reforecast_day(run: date) -> date:
    """Extended-range reforecasts are published on odd days."""
    return run if run.day % 2 == 1 else run - timedelta(days=1)


def step_pair(run: date, start: date, end: date) -> tuple[int, int] | None:
    first = lead_hours(run, start)
    second = lead_hours(run, end)
    if first <= 0 or second <= first or second > MAX_LEAD:
        return None
    source = reforecast_day(run)
    hind_first = lead_hours(source, start)
    hind_second = lead_hours(source, end)
    if hind_first <= 0 or hind_second <= hind_first or hind_second > MAX_LEAD:
        return None
    return first, second


def covering_runs(today_utc: date, start: date, end: date) -> list[date]:
    """Every run day in the lookback whose steps still reach the window."""
    found = []
    day = today_utc
    oldest = today_utc - timedelta(days=LOOKBACK_DAYS)
    while day >= oldest:
        if step_pair(day, start, end) is not None:
            found.append(day)
        day -= timedelta(days=1)
    return found


def candidate_runs(today_utc: date, start: date, end: date) -> list[date]:
    return covering_runs(today_utc, start, end)[:POOL]


def shares(counts: list[int]) -> list[int]:
    total = sum(counts)
    if total <= 0:
        raise ValueError("A scenario needs at least one member.")
    raw = [100.0 * count / total for count in counts]
    percents = [int(value) for value in raw]
    leftover = 100 - sum(percents)
    order = sorted(range(len(percents)), key=lambda index: -(raw[index] - percents[index]))
    for index in order[:leftover]:
        percents[index] += 1
    return percents


def _join(names: list[str]) -> str:
    if len(names) == 1:
        return names[0]
    return ", ".join(names[:-1]) + " and " + names[-1]


def _groups(keys: list[str], stats: dict, kind: str) -> list[tuple[str, float]]:
    remaining = set(keys)
    grouped = []

    def take(members: list[str], name: str) -> None:
        if not set(members) <= remaining:
            return
        score = max(abs(stats[key][0]) for key in members)
        grouped.append((name, score))
        remaining.difference_update(members)

    if kind == "snowy":
        take(["Southwest", "Central/S. Plains", "Mid-Atlantic/Appalachians"], "Southwest to Appalachians")
        take(["Northwest", "Southwest"], "West")
        take(["N. Rockies/N. Plains", "Central/S. Plains"], "Plains")
    else:
        take(["Northwest", "N. Rockies/N. Plains", "Upper Midwest/Gt Lakes"], "northern tier")
    for key in sorted(remaining):
        take([key], REGION_NAMES[key])
    grouped.sort(key=lambda item: -item[1])
    return grouped


def describe(stats: dict) -> str:
    """stats values are (mean inches, share at least 1 in. below, share at least 1 in. above)."""
    snowy = [key for key, (mean, _low, high) in stats.items() if mean >= 2.0 and high >= 0.5]
    less = [key for key, (mean, low, _high) in stats.items() if mean <= -2.0 and low >= 0.6]
    if len(snowy) >= 5 and not less:
        top = [name for name, _score in _groups(snowy, stats, "snowy")[:2]]
        return "Snowy almost everywhere, especially " + _join(top)
    parts = []
    snowy_groups = _groups(snowy, stats, "snowy")[:3]
    very = [name for name, score in snowy_groups if score >= 5.0]
    plain = [name for name, score in snowy_groups if score < 5.0]
    if very:
        parts.append("Very snowy " + _join(very))
    if plain:
        parts.append(("snowy " if parts else "Snowy ") + _join(plain))
    dry_groups = _groups(less, stats, "less")[:2]
    if dry_groups:
        names = [name for name, _score in dry_groups]
        parts.append(("less snowy " if parts else "Less snowy ") + _join(names))
    if not parts:
        return "Near average nearly everywhere"
    sentence = ", ".join(parts)
    return sentence[0].upper() + sentence[1:]


def run_phrase(runs: list[date]) -> str:
    ordered = sorted(runs)
    if len(ordered) == 1:
        return f"the {ap_day(ordered[0], with_year=True)} run"
    labels = [ap_day(day, with_year=False) for day in ordered]
    if len({day.year for day in ordered}) == 1:
        return "runs on " + _join(labels) + f", {ordered[-1].year}"
    labels = [ap_day(day, with_year=True) for day in ordered]
    return "runs on " + _join(labels)


def source_line(start: date, end: date, runs: list[date]) -> str:
    years = f"{HINDCAST_YEARS[0]}–{HINDCAST_YEARS[-1]}"
    return (
        f"ECMWF extended-range ensemble snowfall, valid 00Z {ap_range(start, end)}, "
        f"from {run_phrase(runs)}. Each map is the average of members with a similar "
        f"pattern, as a departure from the {years} reforecast average, at a 10:1 "
        "snow-to-liquid ratio."
    )


def _request(run: date, steps: tuple[int, int], *, reforecast: bool) -> dict:
    body = {
        "origin": ["ecmwf"],
        "year": [f"{run:%Y}"],
        "month": [f"{run:%m}"],
        "day": [f"{run:%d}"],
        "time": ["00:00"],
        "level_type": ["single_level"],
        "variable": ["snow_fall_water_equivalent"],
        "forecast_type": ["control_forecast", "perturbed_forecast"],
        "leadtime_hour": list(dict.fromkeys(str(step) for step in steps)),
        "data_format": "grib",
    }
    if reforecast:
        body["hyear"] = [str(year) for year in HINDCAST_YEARS]
        body["hmonth"] = [f"{run:%m}"]
        body["hday"] = [f"{run:%d}"]
    return body


def _client():
    from ecmwf.datastores import Client

    key = os.environ.get("CDSAPI_KEY", "").strip()
    if not key:
        path = Path.home() / ".cdsapirc"
        if path.is_file():
            for line in path.read_text(encoding="utf-8").splitlines():
                if line.startswith("key:"):
                    key = line.split(":", 1)[1].strip()
                    break
    if not key:
        raise RuntimeError("ECMWF data store credential is not set.")
    url = os.environ.get("ECDS_URL", "https://ecds.ecmwf.int/api")
    return Client(url=url, key=key)


def _published(client, run: date, steps: tuple[int, int]) -> bool:
    import time

    request = _request(run, (steps[0], steps[0]), reforecast=False)
    request["forecast_type"] = ["control_forecast"]
    try:
        submitted = client.submit("s2s-forecasts", request)
    except Exception as exc:
        log(f"Probe {run.isoformat()} was not accepted: {safe_error(exc)}")
        return False
    status = ""
    for _ in range(40):
        status = submitted.status
        if status in ("successful", "failed", "rejected"):
            break
        time.sleep(3)
    log(f"Probe {run.isoformat()}: {status or 'pending'}")
    return status == "successful"


def _retrieve(client, collection: str, request: dict, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists() and target.stat().st_size > 10000:
        log(f"Reusing {target.name}")
        return
    target.unlink(missing_ok=True)
    partial = target.with_suffix(".partial")
    partial.unlink(missing_ok=True)
    try:
        client.retrieve(collection, request, str(partial))
    except Exception:
        partial.unlink(missing_ok=True)
        raise
    if not partial.exists() or partial.stat().st_size < 10000:
        partial.unlink(missing_ok=True)
        raise RuntimeError(f"{target.name} was empty.")
    partial.replace(target)


def read_window(path: Path, steps: tuple[int, int]):
    import eccodes as ec

    accumulated = defaultdict(lambda: defaultdict(dict))
    latitudes = longitudes = None
    with path.open("rb") as handle:
        while True:
            message = ec.codes_grib_new_from_file(handle)
            if message is None:
                break
            try:
                ni = ec.codes_get(message, "Ni")
                nj = ec.codes_get(message, "Nj")
                values = ec.codes_get_values(message).reshape(nj, ni).astype("float64")
                values[values >= 1e20] = np.nan
                if latitudes is None:
                    latitudes = ec.codes_get_array(message, "latitudes").reshape(nj, ni)[:, 0]
                    longitudes = ec.codes_get_array(message, "longitudes").reshape(nj, ni)[0]
                accumulated[ec.codes_get(message, "dataDate")][ec.codes_get(message, "number")][
                    int(ec.codes_get(message, "step"))
                ] = values
            finally:
                ec.codes_release(message)
    if latitudes is None:
        raise RuntimeError(f"{path.name} has no snowfall messages.")
    totals = {}
    for data_date, members in accumulated.items():
        stacks = []
        for number in sorted(members):
            steps_present = members[number]
            if steps[0] not in steps_present or steps[1] not in steps_present:
                continue
            stacks.append(steps_present[steps[1]] - steps_present[steps[0]])
        if stacks:
            totals[data_date] = np.stack(stacks)
    if not totals:
        raise RuntimeError(f"{path.name} is missing the {steps[0]} and {steps[1]} hour steps.")
    return totals, latitudes, longitudes


def _orient(field: np.ndarray, latitudes: np.ndarray, longitudes: np.ndarray):
    longitudes = ((longitudes + 180) % 360) - 180
    order = np.argsort(longitudes)
    field = field[..., order]
    longitudes = longitudes[order]
    if latitudes[0] > latitudes[-1]:
        field = field[..., ::-1, :]
        latitudes = latitudes[::-1]
    return field, latitudes, longitudes


def anomalies_for(realtime: Path, reforecast: Path, steps: tuple[int, int], hind_steps: tuple[int, int]):
    forecast, latitudes, longitudes = read_window(realtime, steps)
    hindcast, _, _ = read_window(reforecast, hind_steps)
    members = next(iter(forecast.values()))
    climate = np.nanmean(
        np.concatenate([np.nanmean(values, axis=0, keepdims=True) for values in hindcast.values()]),
        axis=0,
    )
    inches = np.nan_to_num((members - climate[None]) * RATIO / 25.4)
    inches, latitudes, longitudes = _orient(inches, latitudes, longitudes)
    return inches, latitudes, longitudes


def cluster_patterns(anomalies: np.ndarray, latitudes: np.ndarray, longitudes: np.ndarray):
    from sklearn.cluster import KMeans

    box_lat = (latitudes >= 24) & (latitudes <= 50.5)
    box_lon = (longitudes >= -125.5) & (longitudes <= -66.5)
    subset = anomalies[:, box_lat][:, :, box_lon]
    weights = np.sqrt(np.cos(np.deg2rad(latitudes[box_lat])))[None, :, None]
    samples = (subset * weights).reshape(anomalies.shape[0], -1)
    centered = samples - samples.mean(axis=0)
    _u, singular, _vt = np.linalg.svd(centered, full_matrices=False)
    variance = singular**2 / np.sum(singular**2)
    components = int(np.searchsorted(np.cumsum(variance), 0.85) + 1)
    scores = _u[:, :components] * singular[:components]
    groups = min(3, scores.shape[0])
    labels = KMeans(groups, n_init=50, random_state=0).fit_predict(scores)
    counts = [(index, int(np.sum(labels == index))) for index in range(groups)]
    counts.sort(key=lambda item: -item[1])
    patterns = []
    for index, count in counts:
        patterns.append(
            {
                "count": count,
                "mean": anomalies[labels == index].mean(axis=0),
            }
        )
    percents = shares([item["count"] for item in patterns])
    for pattern, percent in zip(patterns, percents):
        pattern["percent"] = percent
    return patterns


def regional_stats(field: np.ndarray, latitudes: np.ndarray, longitudes: np.ndarray) -> dict:
    stats = {}
    for name, (south, north, west, east) in REGIONS.items():
        lat_index = (latitudes >= south) & (latitudes <= north)
        lon_index = (longitudes >= west) & (longitudes <= east)
        block = field[np.ix_(lat_index, lon_index)]
        weights = np.cos(np.deg2rad(latitudes[lat_index]))[:, None]
        mean = float((block * weights).sum() / (weights * np.ones_like(block)).sum())
        stats[name] = (
            round(mean, 2),
            round(float((block < -1).mean()), 2),
            round(float((block > 1).mean()), 2),
        )
    return stats


def _fonts():
    from matplotlib import font_manager as fm

    folder = ROOT / "assets" / "fonts"
    return (
        fm.FontProperties(fname=str(folder / "LibreFranklin-Bold.ttf")),
        fm.FontProperties(fname=str(folder / "LibreFranklin-SemiBold.ttf")),
        fm.FontProperties(fname=str(folder / "LibreFranklin-Regular.ttf")),
        fm.FontProperties(fname=str(folder / "LibreFranklin-Light.ttf")),
    )


def _conus():
    import shapely
    from cartopy.io import shapereader
    from shapely.ops import unary_union

    path = shapereader.natural_earth("10m", "cultural", "admin_1_states_provinces_lakes")
    lakes = shapereader.natural_earth("10m", "physical", "lakes")
    water = []
    for record in shapereader.Reader(lakes).records():
        name = record.attributes.get("name") or ""
        if name in {
            "Lake Superior",
            "Lake Michigan",
            "Lake Huron",
            "Lake Erie",
            "Lake Ontario",
            "Lake St. Clair",
            "Lake Saint Clair",
        }:
            water.append(shapely.make_valid(record.geometry))
    lakes_union = unary_union(water) if water else None
    geoms = []
    for record in shapereader.Reader(path).records():
        attrs = record.attributes
        if attrs.get("adm0_a3") != "USA":
            continue
        iso = attrs.get("iso_3166_2") or ""
        if iso in {"US-AK", "US-HI"}:
            continue
        geom = record.geometry
        if geom is None or geom.is_empty:
            continue
        geom = shapely.make_valid(geom)
        if lakes_union is not None:
            geom = geom.difference(lakes_union)
        if geom.is_empty:
            continue
        shapely.prepare(geom)
        geoms.append(geom)
    if not geoms:
        raise RuntimeError("The state outlines did not load.")
    return geoms, unary_union(geoms), lakes_union


def _sample(field, latitudes, longitudes, grid_lat, grid_lon):
    from scipy.interpolate import RectBivariateSpline
    from scipy.ndimage import gaussian_filter

    filled = np.nan_to_num(field)
    sampled = RectBivariateSpline(latitudes, longitudes, filled, kx=1, ky=1)(grid_lat, grid_lon)
    return gaussian_filter(sampled, 1.1)


def _draw_map(fig, rect, field, latitudes, longitudes, geoms, union, lakes_union, grid_lat, grid_lon):
    import cartopy.crs as ccrs
    from cartopy.mpl.patch import geos_to_path
    from matplotlib.patches import PathPatch
    from matplotlib.path import Path as MPath

    projection = ccrs.AlbersEqualArea(
        central_longitude=-96,
        central_latitude=37.5,
        standard_parallels=(29.5, 45.5),
    )
    plate = ccrs.PlateCarree()
    axis = fig.add_axes(rect, projection=projection)
    for spine in axis.spines.values():
        spine.set_visible(False)
    axis.patch.set_visible(False)
    axis.set_extent((-125.2, -66.6, 24.2, 49.6), crs=plate)
    transform = plate._as_mpl_transform(axis)
    outline = MPath.make_compound_path(*geos_to_path(union))
    axis.add_patch(PathPatch(outline, transform=transform, facecolor="white", edgecolor="none", zorder=1))
    sampled = _sample(field, latitudes, longitudes, grid_lat, grid_lon)
    clip = PathPatch(outline, transform=transform, facecolor="none", edgecolor="none")
    filled = axis.contourf(
        grid_lon,
        grid_lat,
        sampled,
        levels=LEVELS,
        colors=COLORS,
        transform=plate,
        zorder=3,
        antialiased=True,
    )
    filled.set_clip_path(clip)
    if lakes_union is not None and not lakes_union.is_empty:
        axis.add_geometries([lakes_union], plate, facecolor="white", edgecolor="none", zorder=4)
    axis.add_geometries(geoms, plate, facecolor="none", edgecolor="#4a4a4a", linewidth=0.35, zorder=6)
    return axis


def render_figures(patterns, latitudes, longitudes, start: date, end: date, runs: list[date], work: Path):
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.patches import Rectangle

    bold, semi, regular, light = _fonts()
    geoms, union, lakes_union = _conus()
    grid_lon = np.arange(-125.0, -66.5, 0.2)
    grid_lat = np.arange(24.0, 50.0, 0.2)
    descriptions = [describe(regional_stats(item["mean"], latitudes, longitudes)) for item in patterns]
    span = ap_range(start, end)

    def draw(fig, rect, field):
        _draw_map(fig, rect, field, latitudes, longitudes, geoms, union, lakes_union, grid_lat, grid_lon)

    # Point sizes match the original stacked card on a 10-inch width.
    card = plt.figure(figsize=(10.0, 12.0), facecolor="white")
    card.text(0.06, 0.962, TITLE, fontproperties=bold, fontsize=34, color="#171717", ha="left", va="center")
    card.text(0.06, 0.918, span, fontproperties=semi, fontsize=19, color="#5c656e", ha="left", va="center")
    swatch_left, swatch_right, swatch_bottom = 0.06, 0.62, 0.872
    width = (swatch_right - swatch_left) / len(COLORS)
    for index, color in enumerate(COLORS):
        card.patches.append(
            Rectangle(
                (swatch_left + index * width, swatch_bottom),
                width,
                0.018,
                transform=card.transFigure,
                facecolor=color,
                edgecolor="#d9dce1",
                linewidth=0.4,
            )
        )
    card.text(swatch_left, 0.848, "Below average", fontproperties=bold, fontsize=15, color=BELOW, ha="left", va="center")
    card.text(swatch_right, 0.848, "Above average", fontproperties=bold, fontsize=15, color=ABOVE, ha="right", va="center")
    row_h = 2.65 / 12.0
    gap = 0.14 / 12.0
    top = 0.812
    for index, pattern in enumerate(patterns):
        bottom = top - row_h
        draw(card, [0.22, bottom, 0.52, row_h * 0.96], pattern["mean"])
        rank = LIKELIHOOD[index] if index < len(LIKELIHOOD) else ""
        card.text(0.045, bottom + row_h * 0.78, f"Scenario {index + 1}", fontproperties=bold, fontsize=21, color="#171717", ha="left", va="center")
        card.text(0.045, bottom + row_h * 0.58, f"{pattern['percent']}%", fontproperties=bold, fontsize=40, color="#3c3c3c", ha="left", va="center")
        card.text(0.045, bottom + row_h * 0.40, rank, fontproperties=light, fontsize=15, color="#5c656e", ha="left", va="center")
        card.text(
            0.745,
            bottom + row_h * 0.50,
            textwrap.fill(descriptions[index], 19),
            fontproperties=bold,
            fontsize=16.5,
            color="#3c3c3c",
            ha="left",
            va="center",
            linespacing=1.3,
        )
        top = bottom - gap
    note = textwrap.fill(source_line(start, end, runs), 78)
    card.text(0.06, 0.018, note, fontproperties=regular, fontsize=11, color="#5c656e", ha="left", va="bottom")
    logo = plt.imread(ROOT / "assets" / "brand" / "bnw-brick-black.png")
    logo_axis = card.add_axes([0.76, 0.014, 0.20, 0.072])
    logo_axis.imshow(logo)
    logo_axis.axis("off")
    card_path = work / "card.png"
    card.savefig(card_path, dpi=200, facecolor="white")
    plt.close(card)
    return card_path, descriptions


def swatch_html() -> str:
    return "".join(f'<i style="background:{color}"></i>' for color in COLORS)


def scenario_bin(values: np.ndarray) -> np.ndarray:
    """Category index for the page canvas. 0 is uncolored. 1–9 are the anomaly colors."""
    found = np.digitize(np.asarray(values, dtype=np.float64), LEVELS)
    bins = np.zeros(np.shape(values), dtype=np.uint8)
    finite = np.isfinite(values)
    clipped = np.clip(found, 1, len(COLORS))
    bins[finite] = clipped[finite].astype(np.uint8)
    return bins


def pack_pattern(field, latitudes, longitudes) -> tuple[dict, str]:
    """Same category PNG the weekly snowfall map draws, masked to the drawn United States."""
    from lib.snow_forecast import pack_snow

    return pack_snow(
        np.asarray(field, dtype=np.float64),
        np.asarray(latitudes, dtype=np.float64),
        np.asarray(longitudes, dtype=np.float64),
        np.ones(np.shape(field), dtype=np.float64),
        classify=scenario_bin,
        vector_land=True,
    )


def _scenario_markup(scenarios: list[dict]) -> tuple[str, str, str]:
    from lib.snow_anomaly import EXTENT, FRAME, STATE_LABELS, _label_row

    rows = []
    images = []
    maps = []
    for index, item in enumerate(scenarios, start=1):
        percent = int(item["percent"])
        description = str(item["description"])
        rank = LIKELIHOOD[index - 1] if index - 1 < len(LIKELIHOOD) else ""
        alt = html.escape(f"Scenario {index}, {percent} percent. {description}", quote=True)
        field_id = f"scenario-field-{index}"
        rows.append(
            '<article class="scenario">'
            '<div class="scenario-head">'
            '<div class="scenario-copy">'
            f'<p class="scenario-name">Scenario {index}</p>'
            f'<p class="scenario-pct">{percent}%</p>'
            f'<p class="scenario-rank">{html.escape(rank)}</p>'
            "</div>"
            f'<p class="scenario-blurb">{html.escape(description)}</p>'
            "</div>"
            '<div class="map-scroll">'
            f'<canvas class="scenario-map" data-index="{index - 1}" role="img" aria-label="{alt}"></canvas>'
            "</div>"
            "</article>"
        )
        meta = item.get("meta")
        field = item.get("field")
        if meta and field:
            images.append(f'<img id="{field_id}" alt="" hidden src="data:image/png;base64,{field}">')
            maps.append(
                {
                    "id": field_id,
                    "nlat": int(meta["nlat"]),
                    "nlon": int(meta["nlon"]),
                    "latNorth": round(float(meta["latNorth"]), 5),
                    "latSouth": round(float(meta["latSouth"]), 5),
                    "lonWest": round(float(meta["lonWest"]), 5),
                    "lonEast": round(float(meta["lonEast"]), 5),
                }
            )
    payload = {
        "colors": COLORS,
        "frame": [FRAME[0], FRAME[1], FRAME[2], FRAME[3]],
        "extent": [EXTENT[0], EXTENT[1], EXTENT[2], EXTENT[3]],
        "labels": [_label_row(item) for item in STATE_LABELS],
        "line": "#4a4a4a",
        "maps": maps,
    }
    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
    return "\n".join(rows), "\n".join(images), data


def render_page(start: date, end: date, runs: list[date], scenarios: list[dict], stamp: str) -> str:
    from lib.c3s_globes import _seo, _site_nav
    from lib.snow_anomaly import BASEMAP_URL

    template = (ROOT / "lib" / "snow_scenarios_page.html").read_text(encoding="utf-8")
    span = ap_range(start, end)
    source = source_line(start, end, runs)
    filename = f"monthly-snowfall-scenarios-{start.isoformat()}.png"
    rows, fields, data = _scenario_markup(scenarios)
    return (
        template.replace("__TITLE__", TITLE)
        .replace("__SEO__", _seo(PAGE_PATH, TITLE))
        .replace("__NAV__", _site_nav(PAGE_PATH))
        .replace("__SPAN__", html.escape(span))
        .replace("__SWATCHES__", swatch_html())
        .replace("__CARD__", f"/snow-forecast-monthly/card.png?v={stamp}")
        .replace("__FILENAME__", filename)
        .replace("__ROWS__", rows)
        .replace("__FIELDS__", fields)
        .replace("__DATA__", data)
        .replace("__BASEMAP__", BASEMAP_URL)
        .replace("__SOURCE__", html.escape(source))
    )


def _state(work: Path) -> dict:
    local = work / "state.json"
    if local.exists():
        return json.loads(local.read_text(encoding="utf-8"))
    result = subprocess.run(
        ["aws", "s3", "cp", STATE_URI, str(local), "--only-show-errors"],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0 or not local.exists():
        return {}
    return json.loads(local.read_text(encoding="utf-8"))


def build(now: datetime, work: Path) -> int:
    work.mkdir(parents=True, exist_ok=True)
    start, end = window_dates(now)
    today_utc = now.astimezone(timezone.utc).date()
    log(f"Window {start.isoformat()} through {end.isoformat()}")
    candidates = covering_runs(today_utc, start, end)
    if not candidates:
        raise RuntimeError("No extended-range run reaches the next month.")
    client = _client()
    newest = None
    for run in candidates:
        steps = step_pair(run, start, end)
        if steps and _published(client, run, steps):
            newest = run
            break
    if newest is None:
        raise RuntimeError("No published extended-range run covers the next month.")
    state = _state(work)
    stamp = f"{start.isoformat()}-{end.isoformat()}-{newest.isoformat()}-v{LAYOUT_REV}"
    if state.get("stamp") == stamp:
        log(f"Already built {stamp}")
        return 0
    pooled = []
    for run in candidate_runs(newest, start, end):
        steps = step_pair(run, start, end)
        if steps is None:
            continue
        if run != newest and not _published(client, run, steps):
            continue
        pooled.append(run)
        if len(pooled) == POOL:
            break
    if not pooled:
        raise RuntimeError("The newest run could not be downloaded.")
    arrays = []
    latitudes = longitudes = None
    grib = work / "grib"
    for run in pooled:
        steps = step_pair(run, start, end)
        assert steps is not None
        source = reforecast_day(run)
        hind = (lead_hours(source, start), lead_hours(source, end))
        realtime = grib / f"rt-{run.isoformat()}-{steps[0]}-{steps[1]}.grib"
        hindcast = grib / f"rf-{source.isoformat()}-{hind[0]}-{hind[1]}.grib"
        log(f"Downloading forecast {run.isoformat()} steps {steps[0]} and {steps[1]}")
        _retrieve(client, "s2s-forecasts", _request(run, steps, reforecast=False), realtime)
        log(f"Downloading reforecast {source.isoformat()} steps {hind[0]} and {hind[1]}")
        _retrieve(client, "s2s-reforecasts", _request(source, hind, reforecast=True), hindcast)
        inches, latitudes, longitudes = anomalies_for(realtime, hindcast, steps, hind)
        arrays.append(inches)
        log(f"{run.isoformat()}: {inches.shape[0]} members")
    anomalies = np.concatenate(arrays)
    patterns = cluster_patterns(anomalies, latitudes, longitudes)
    for index, pattern in enumerate(patterns, start=1):
        log(f"Scenario {index}: {pattern['percent']}% ({pattern['count']} members)")
    _card, descriptions = render_figures(patterns, latitudes, longitudes, start, end, pooled, work)
    scenarios = []
    for pattern, sentence in zip(patterns, descriptions):
        meta, field = pack_pattern(pattern["mean"], latitudes, longitudes)
        scenarios.append(
            {
                "percent": int(pattern["percent"]),
                "description": sentence,
                "field": field,
                "meta": meta,
            }
        )
    html = render_page(start, end, pooled, scenarios, stamp)
    (work / "index.html").write_text(html, encoding="utf-8")
    (work / "state.json").write_text(
        json.dumps(
            {
                "stamp": stamp,
                "start": start.isoformat(),
                "end": end.isoformat(),
                "runs": [day.isoformat() for day in pooled],
            },
            indent=1,
        )
        + "\n",
        encoding="utf-8",
    )
    for pattern, sentence in zip(patterns, descriptions):
        log(f"  {pattern['percent']}% {sentence}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build the monthly snowfall scenario page.")
    parser.add_argument("--work", default=os.environ.get("WORK_ROOT", "/tmp/monthly-updates/snow-scenarios"))
    args = parser.parse_args(argv)
    try:
        return build(datetime.now(timezone.utc), Path(args.work))
    except Exception as exc:
        import traceback

        log("FAILED " + "\n".join(safe_error(Exception(line)) for line in traceback.format_exc().splitlines()))
        log(safe_error(exc))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
