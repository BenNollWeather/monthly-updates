#!/usr/bin/env python3
"""Store the missing Dec. 26–31 days of 1993–2025 in the private archive.

The original archive jumps from Dec. 25 to Jan. 1. Downloading those days
once lets a later run read the baseline from the archive and fetch only the
new day. Existing days stay in place. The new days are inserted in
chronological order, so the newest day remains the last record.

Run the download first, then the insert:

    python subsurface/backfill_late_december.py download
    python subsurface/backfill_late_december.py insert
"""

from __future__ import annotations

import os
import sys
from datetime import date, timedelta
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lib.subsurface import (  # noqa: E402
    CLIM_END,
    CLIM_START,
    MONTHS,
    ZARR_URI,
    _encoding,
    clear_empty_aws_env,
    SECTION_LON,
    download_day,
    fill_along_longitude,
    log,
    merge_archive_dates,
    quantize,
)


def _interp_axis(values: np.ndarray, source: np.ndarray, target: np.ndarray) -> np.ndarray:
    """Linear interpolation along the last axis. Outside points stay missing."""
    order = np.argsort(source)
    source = source[order]
    values = values[..., order]
    unique, unique_index = np.unique(source, return_index=True)
    source = unique
    values = values[..., unique_index]
    flat = values.reshape(-1, values.shape[-1])
    out = np.empty((flat.shape[0], target.size), dtype=float)
    for row, line in enumerate(flat):
        out[row] = np.interp(target, source, line, left=np.nan, right=np.nan)
    return out.reshape(values.shape[:-1] + (target.size,))


def reduce_to_archive(field, depth: np.ndarray, longitude: np.ndarray) -> np.ndarray:
    """Same reduction as on_archive_grid, without SciPy."""
    weights = np.cos(np.deg2rad(np.asarray(field.latitude.values, dtype=float)))
    values = np.asarray(field.values, dtype=float)
    valid = np.isfinite(values)
    weighted = np.broadcast_to(weights.reshape(1, -1, 1), values.shape)
    numerator = np.sum(np.where(valid, values * weighted, 0.0), axis=1)
    denominator = np.sum(np.where(valid, weighted, 0.0), axis=1)
    mean = np.divide(numerator, denominator, out=np.full(numerator.shape, np.nan), where=denominator > 0)
    source_lon = np.mod(np.asarray(field.longitude.values, dtype=float), 360.0)
    keep = (source_lon >= SECTION_LON[0] - 1.0) & (source_lon <= SECTION_LON[1] + 1.0)
    on_longitude = _interp_axis(mean[..., keep], source_lon[keep], longitude)
    source_depth = np.asarray(field.depth.values, dtype=float)
    on_depth = _interp_axis(np.moveaxis(on_longitude, 0, -1), source_depth, depth)
    return fill_along_longitude(np.moveaxis(on_depth, -1, 0))

CACHE = Path(os.environ.get("BACKFILL_CACHE", "/tmp/subsurface-backfill"))
LOCAL = Path(os.environ.get("BACKFILL_ZARR", "/tmp/subsurface-zarr"))
MISSING_DAYS = tuple(date(2001, 12, day) for day in range(26, 32))
ORIGIN = date(1993, 1, 1)


def _load_local_credentials() -> None:
    if os.environ.get("COPERNICUSMARINE_SERVICE_USERNAME") and os.environ.get("COPERNICUSMARINE_SERVICE_PASSWORD"):
        return
    import base64
    import configparser

    path = Path.home() / ".copernicusmarine" / ".copernicusmarine-credentials"
    parser = configparser.ConfigParser()
    parser.read_string(base64.b64decode(path.read_text().strip()).decode())
    os.environ["COPERNICUSMARINE_SERVICE_USERNAME"] = parser.get("credentials", "username").strip()
    os.environ["COPERNICUSMARINE_SERVICE_PASSWORD"] = parser.get("credentials", "password").strip()


def _targets() -> list[date]:
    found = []
    for sample in MISSING_DAYS:
        for year in range(CLIM_START, CLIM_END + 1):
            found.append(date(year, sample.month, sample.day))
    return found


def _aws(*args: str) -> None:
    import subprocess

    clear_empty_aws_env()
    subprocess.run(["aws", *args], check=True)


def _coords() -> tuple[np.ndarray, np.ndarray, set[date]]:
    import zarr

    LOCAL.mkdir(parents=True, exist_ok=True)
    for name in ("time", "depth", "longitude"):
        _aws("s3", "sync", f"{ZARR_URI}/{name}", str(LOCAL / name), "--only-show-errors")
    time_values = np.asarray(zarr.open_array(LOCAL / "time", mode="r", zarr_format=2)[:])
    have = {ORIGIN + timedelta(days=int(value)) for value in time_values}
    depth = np.asarray(zarr.open_array(LOCAL / "depth", mode="r", zarr_format=2)[:], dtype=float)
    longitude = np.asarray(zarr.open_array(LOCAL / "longitude", mode="r", zarr_format=2)[:], dtype=float)
    return depth, longitude, have


def download() -> None:
    _load_local_credentials()
    CACHE.mkdir(parents=True, exist_ok=True)
    depth, longitude, have = _coords()
    np.savez(CACHE / "grid.npz", depth=depth, longitude=longitude)
    pending = [item for item in _targets() if item not in have and not (CACHE / f"{item.isoformat()}.npz").exists()]
    log(f"Downloading {len(pending)} missing days. Cached files are kept.")
    for index, when in enumerate(pending, start=1):
        downloaded = download_day(when.year, when.month, when.day)
        if downloaded is None:
            log(f"No Copernicus field for {when.isoformat()}.")
            continue
        field = downloaded["to"]
        if "time" in field.dims:
            field = field.isel(time=0, drop=True)
        values = reduce_to_archive(field, depth, longitude).astype(np.float32)
        np.savez_compressed(CACHE / f"{when.isoformat()}.npz", temperature=values)
        log(f"Saved {when.isoformat()} ({index}/{len(pending)})")
        del downloaded


def _records(depth_shape: tuple[int, ...]) -> list[tuple[date, np.ndarray, np.ndarray]]:
    grouped: dict[tuple[int, int], list[tuple[date, np.ndarray]]] = {}
    for when in _targets():
        path = CACHE / f"{when.isoformat()}.npz"
        if not path.exists():
            log(f"Missing cached field {when.isoformat()}.")
            continue
        values = np.load(path)["temperature"].astype(float)
        if values.shape != depth_shape:
            raise RuntimeError(f"{when.isoformat()} has shape {values.shape}, expected {depth_shape}.")
        grouped.setdefault((when.month, when.day), []).append((when, values))
    records = []
    for key, samples in sorted(grouped.items()):
        if len(samples) < 10:
            raise RuntimeError(f"Only {len(samples)} samples for {key[0]:02d}-{key[1]:02d}.")
        baseline = np.nanmean(np.stack([values for _, values in samples], axis=0), axis=0)
        for when, values in samples:
            anomaly = fill_along_longitude(values - baseline).astype(np.float32)
            records.append((when, values.astype(np.float32), anomaly))
        log(f"Baseline {key[0]:02d}-{key[1]:02d} from {len(samples)} years.")
    records.sort(key=lambda item: item[0])
    return records


def _sync_down() -> None:
    LOCAL.mkdir(parents=True, exist_ok=True)
    _aws("s3", "sync", ZARR_URI, str(LOCAL), "--only-show-errors")


def _sync_up() -> None:
    _aws("s3", "sync", str(LOCAL), ZARR_URI, "--only-show-errors")


def _write_array(array, merged: list[tuple[str, int]], new_rows: np.ndarray) -> None:
    old = np.asarray(array[:])
    shape = (len(merged),) + tuple(old.shape[1:])
    out = np.empty(shape, dtype=old.dtype)
    old_at = [position for position, (kind, _index) in enumerate(merged) if kind == "old"]
    old_from = [index for kind, index in merged if kind == "old"]
    new_at = [position for position, (kind, _index) in enumerate(merged) if kind == "new"]
    new_from = [index for kind, index in merged if kind == "new"]
    out[old_at] = old[old_from]
    out[new_at] = new_rows[new_from]
    array.resize(shape)
    if int(array.shape[0]) != len(merged):
        raise RuntimeError(f"The archive array did not grow to {len(merged)} rows, so it was not written.")
    array[:] = out
    del old, out


def insert() -> None:
    import zarr

    _sync_down()
    # Consolidated metadata keeps the old length after resize, so ignore it until the rewrite below.
    group = zarr.open_group(LOCAL, mode="a", zarr_format=2, use_consolidated=False)
    names = ("temperature", "anomaly", "time", "year", "month", "day", "date_folder", "source_file")
    lengths = {name: int(group[name].shape[0]) for name in names}
    if len(set(lengths.values())) != 1:
        raise RuntimeError(f"Archive lengths do not match: {lengths}")
    time_values = np.asarray(group["time"][:])
    old_dates = [ORIGIN + timedelta(days=int(value)) for value in time_values]
    depth = int(group["depth"].shape[0])
    longitude = int(group["longitude"].shape[0])
    records = _records((depth, longitude))
    new_dates = [item[0] for item in records]
    merged = merge_archive_dates(old_dates, new_dates)
    temp_scale, temp_offset, temp_fill = _encoding(group["temperature"])
    anom_scale, anom_offset, anom_fill = _encoding(group["anomaly"])
    temperature = np.stack([quantize(values, temp_scale, temp_offset, temp_fill) for _, values, _ in records])
    anomaly = np.stack([quantize(values, anom_scale, anom_offset, anom_fill) for _, _, values in records])
    log(f"Inserting {len(records)} days into {len(old_dates)} existing days.")
    _write_array(group["temperature"], merged, temperature)
    del temperature
    _write_array(group["anomaly"], merged, anomaly)
    del anomaly
    _write_array(group["time"], merged, np.asarray([(item - ORIGIN).days for item in new_dates], dtype=group["time"].dtype))
    _write_array(group["year"], merged, np.asarray([item.year for item in new_dates], dtype=group["year"].dtype))
    _write_array(group["month"], merged, np.asarray([item.month for item in new_dates], dtype=group["month"].dtype))
    _write_array(group["day"], merged, np.asarray([item.day for item in new_dates], dtype=group["day"].dtype))
    folders = np.asarray(
        [f"{MONTHS[item.month][:3].lower()}{item.day:02d}" for item in new_dates],
        dtype=group["date_folder"].dtype,
    )
    _write_array(group["date_folder"], merged, folders)
    sources = np.asarray(["cmems"] * len(new_dates), dtype=group["source_file"].dtype)
    _write_array(group["source_file"], merged, sources)
    zarr.consolidate_metadata(LOCAL)
    group = zarr.open_group(LOCAL, mode="r", zarr_format=2, use_consolidated=True)
    written = [ORIGIN + timedelta(days=int(value)) for value in np.asarray(group["time"][:])]
    if written != sorted(written) or written[-1] != old_dates[-1]:
        raise RuntimeError("The inserted time axis is not chronological, so it was not uploaded.")
    if any(int(group[name].shape[0]) != len(written) for name in names):
        raise RuntimeError("Archive lengths diverged during the insert, so it was not uploaded.")
    log(f"Local archive has {len(written)} days, {written[0].isoformat()} through {written[-1].isoformat()}.")
    _sync_up()
    log("Uploaded the inserted archive.")


def main(argv: list[str] | None = None) -> int:
    command = (argv or sys.argv[1:])[:1]
    if command == ["download"]:
        download()
        return 0
    if command == ["insert"]:
        insert()
        return 0
    raise SystemExit("Use download or insert.")


if __name__ == "__main__":
    raise SystemExit(main())
