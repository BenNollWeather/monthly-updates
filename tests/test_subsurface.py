#!/usr/bin/env python3
"""Tests for the subsurface page, bins, and schedule."""

from __future__ import annotations

import os
import struct
import unittest
from datetime import date
from pathlib import Path

import numpy as np

from lib.subsurface import (
    CMEMS_MY,
    CMEMS_NRT,
    HEADER,
    HOT,
    LAYOUT_REV,
    LEGACY_RIGHT,
    _anomaly_cmap,
    _stripe_rgba,
    anomaly_levels,
    anomaly_palette,
    classify,
    cmems_has_no_data,
    credentials_present,
    dataset_for_year,
    hot_offset,
    merge_archive_dates,
    mmdd,
    needs_publish,
    _font,
    pack_year,
    page_layout,
    pending_days,
    plane_offset,
    render_page,
    temperature_levels,
    temperature_palette,
    years_to_write,
)

ROOT = Path(__file__).resolve().parents[1]


class BinTests(unittest.TestCase):
    def test_anomaly_bins_match_the_palette(self) -> None:
        levels = anomaly_levels()
        palette = anomaly_palette()
        self.assertEqual(len(levels), 161)
        self.assertAlmostEqual(float(levels[1] - levels[0]), 0.125)
        self.assertEqual((float(levels[0]), float(levels[-1])), (-5.0, 15.0))
        self.assertEqual(len(palette), 162)
        self.assertLessEqual(len(palette), 255)
        self.assertEqual(palette[0], "#173f7a")
        self.assertEqual(palette[1], "#173f7a")
        self.assertEqual(palette[2], "#1a427d")
        self.assertEqual(palette[-1], "#f6cdf0")
        self.assertEqual(palette[-2], "#f6cdf0")
        self.assertEqual(palette[-3], "#f2c2ed")
        self.assertEqual(int(classify(np.array([np.nan]), levels)[0]), 0)
        self.assertEqual(int(classify(np.array([-6.0]), levels)[0]), 1)
        self.assertEqual(int(classify(np.array([20.0]), levels)[0]), len(palette))

    def test_temperature_palette_ends_on_the_thermal_legend(self) -> None:
        palette = temperature_palette()
        self.assertEqual(len(palette), len(temperature_levels()) + 1)
        self.assertEqual(palette[0], "#042333")
        self.assertEqual(palette[1], "#042333")
        self.assertNotEqual(palette[1], palette[2])
        self.assertEqual(palette[-1], "#e8fa5b")
        self.assertEqual(palette[-2], "#e8fa5b")
        self.assertNotEqual(palette[-2], palette[-3])

    def test_year_file_round_trip_offsets(self) -> None:
        anomaly = np.zeros((2, 2, 3), dtype=np.uint8)
        anomaly[1, 0, 1] = 5
        temperature = np.ones_like(anomaly)
        blob = pack_year(
            1993,
            [101, 102],
            anomaly,
            temperature,
            [(0, 0, 10), (1, 1, 20)],
            [(0, 1, 30), (1, 2, 40)],
        )
        self.assertTrue(blob.startswith(b"SUB1"))
        _magic, version, year, ntime, ndepth, nlon, _reserved = HEADER.unpack_from(blob)
        self.assertEqual((version, year, ntime, ndepth, nlon), (1, 1993, 2, 2, 3))
        offset = plane_offset(2, 2, 3, 1, "anomaly")
        self.assertEqual(blob[offset + 1], 5)
        hot = struct.unpack_from(HOT.format, blob, hot_offset(2, 2, 3, 1))
        self.assertEqual(hot, (1, 1, 20, 1, 2, 40))
        self.assertEqual(mmdd(date(2026, 12, 25)), 1225)


class ScheduleTests(unittest.TestCase):
    def test_february_29_is_skipped_and_catchup_is_capped(self) -> None:
        days = pending_days(date(2024, 2, 27), date(2024, 3, 2))
        self.assertEqual(days[0], date(2024, 2, 28))
        self.assertNotIn(date(2024, 2, 29), days)
        self.assertIn(date(2024, 3, 1), days)
        self.assertEqual(len(pending_days(date(2026, 1, 1), date(2026, 2, 1))), 14)

    def test_a_missing_calendar_day_uses_copernicus_for_its_climatology(self) -> None:
        import xarray as xr

        from lib import subsurface

        depth = np.array([0.0, 10.0])
        longitude = np.array([120.0, 121.0])
        dataset = xr.Dataset(
            {"temperature": (("time", "depth", "longitude"), np.zeros((1, 2, 2)))},
            coords={
                "time": np.array(["1993-01-01"], dtype="datetime64[D]"),
                "depth": depth,
                "longitude": longitude,
            },
        )
        calls = []

        def fake_download(year, month, day):
            calls.append((year, month, day))
            if year > 2002:
                return None
            field = xr.DataArray(
                np.full((depth.size, 2, longitude.size), float(year - 1990)),
                coords={"depth": depth, "latitude": np.array([-1.0, 1.0]), "longitude": longitude},
                dims=("depth", "latitude", "longitude"),
            )
            return xr.Dataset({"to": field})

        original = subsurface.download_day
        subsurface.download_day = fake_download
        try:
            mean = subsurface.climatology(dataset, 12, 26)
        finally:
            subsurface.download_day = original
        self.assertEqual(calls[0], (1993, 12, 26))
        self.assertEqual(len(calls), 2025 - 1993 + 1)
        self.assertTrue(np.allclose(mean, 7.5))

    def test_late_december_days_insert_in_chronological_order(self) -> None:
        old = [date(1993, 12, 25), date(1994, 1, 1), date(2026, 12, 26)]
        new = [date(1993, 12, 31), date(1993, 12, 26)]
        merged = merge_archive_dates(old, new)
        self.assertEqual(
            merged,
            [("old", 0), ("new", 1), ("new", 0), ("old", 1), ("old", 2)],
        )
        with self.assertRaises(ValueError):
            merge_archive_dates(old, [date(2026, 12, 26)])

    def test_a_backfilled_year_is_repacked(self) -> None:
        days = [date(1993, 12, 25), date(1993, 12, 26), date(2026, 12, 26)]
        public = {
            "archiveEnd": "2026-12-26",
            "layout": LAYOUT_REV,
            "years": [
                {"year": 1993, "days": [1225]},
                {"year": 2026, "days": [1226]},
            ],
        }
        state = {"end": "2026-12-26", "layout": LAYOUT_REV}
        self.assertFalse(needs_publish(state, public, "2026-12-26"))
        self.assertEqual(years_to_write(date(2026, 12, 26), state, public, days), [1993])

    def test_an_unchanged_archive_is_not_published_again(self) -> None:
        state = {"end": "2026-12-25", "layout": LAYOUT_REV}
        public = {"archiveEnd": "2026-12-25", "layout": LAYOUT_REV}
        self.assertFalse(needs_publish(state, public, "2026-12-25"))
        self.assertTrue(needs_publish({}, None, "2026-12-25"))
        self.assertTrue(needs_publish(state, {"archiveEnd": "2026-12-24", "layout": LAYOUT_REV}, "2026-12-25"))

    def test_missing_credentials_are_a_skip_not_a_failure(self) -> None:
        keys = ("COPERNICUSMARINE_SERVICE_USERNAME", "COPERNICUSMARINE_SERVICE_PASSWORD")
        saved = {key: os.environ.get(key) for key in keys}
        try:
            for key in keys:
                os.environ.pop(key, None)
            self.assertFalse(credentials_present())
            os.environ[keys[0]] = "user"
            os.environ[keys[1]] = "pw"
            self.assertTrue(credentials_present())
        finally:
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
        source = (ROOT / "lib" / "subsurface.py").read_text(encoding="utf-8")
        self.assertIn("Skipping the archive append", source)
        self.assertTrue(cmems_has_no_data(RuntimeError("values exceed the dataset coordinates on the time dimension")))
        self.assertFalse(cmems_has_no_data(RuntimeError("connection reset")))
        self.assertEqual(dataset_for_year(2024), CMEMS_MY)
        self.assertEqual(dataset_for_year(2025), CMEMS_NRT)

    def test_the_job_checks_after_the_armor3d_release_and_leaves_surface_oceans_alone(self) -> None:
        workflow = (ROOT / ".github" / "workflows" / "subsurface.yml").read_text(encoding="utf-8")
        oceans = (ROOT / ".github" / "workflows" / "oceans.yml").read_text(encoding="utf-8")
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("monthly-updates-subsurface", workflow)
        self.assertIn("14:41 and 21:41 UTC", workflow)
        self.assertIn("workflow_dispatch", workflow)
        self.assertNotIn("cron:", workflow)
        self.assertNotIn("subsurface_dual", workflow)
        self.assertIn("No new page to upload.", workflow)
        self.assertIn("no-cache, no-store, must-revalidate", workflow)
        self.assertIn("| Subsurface | 14:41 and 21:41 every day |", readme)
        self.assertIn("| Oceans | 20:41 every day |", readme)
        self.assertIn("20:41 UTC", oceans)
        self.assertNotIn("08:41", oceans)


class PageTests(unittest.TestCase):
    def test_the_page_has_four_plots_cards_and_mp4(self) -> None:
        html = render_page()
        self.assertIn('href="/climate/oceans-subsurface" aria-current="page">Subsurface</a>', html)
        self.assertIn('href="/climate/oceans">Surface</a>', html)
        self.assertIn("<summary>Oceans</summary>", html)
        self.assertIn('rel="canonical" href="https://benweather.com/climate/oceans-subsurface"', html)
        self.assertIn(">Anomaly</button>", html)
        self.assertIn(">Comparison</button>", html)
        self.assertIn(">Temperature</button>", html)
        self.assertIn(">El Niño stripes</button>", html)
        self.assertIn(">Download</button>", html)
        self.assertIn(">Make MP4</button>", html)
        self.assertIn("The last frame then holds for one more second.", html)
        self.assertIn("Libre Franklin", html)
        self.assertIn("/latest_posts/brand/bnw-brick-black.png", html)
        self.assertNotIn(LEGACY_RIGHT, html)
        self.assertNotIn("Franklin ITC", html)
        self.assertIn("const LAYOUT = ", html)
        layout = page_layout()
        self.assertAlmostEqual(layout["single"]["section"][1], 0.042, places=6)
        self.assertEqual(layout["single"]["canvas"], [2000, 1400])
        self.assertEqual(layout["single"]["colorbar"]["box"][2], 0.46)
        self.assertNotIn("plate", layout["single"]["colorbar"])
        self.assertTrue(layout["single"]["colorbar"]["contained"])
        self.assertEqual(layout["single"]["colorbar"]["ink"], "#000000")
        self.assertEqual(layout["single"]["colorbar"]["stroke"], "#ffffff")
        self.assertEqual(layout["single"]["colorbar"]["outline"], "#000000")
        self.assertNotIn("plate", layout["compare"]["colorbar"])
        self.assertEqual(layout["compare"]["colorbar"]["stroke"], "#ffffff")
        self.assertEqual(layout["compare"]["colorbar"]["outline"], "#000000")
        self.assertNotIn("stroke", layout["actual"]["anomalyBar"])
        self.assertNotIn("outline", layout["actual"]["anomalyBar"])
        self.assertNotIn("stroke", layout["actual"]["temperatureBar"])
        self.assertNotIn("outline", layout["actual"]["temperatureBar"])
        anomaly = anomaly_palette()
        temperature = temperature_palette()
        self.assertEqual(len(anomaly), len(anomaly_levels()) + 1)
        self.assertEqual(anomaly[0], "#173f7a")
        self.assertEqual(anomaly[0], anomaly[1])
        self.assertEqual(anomaly[-1], "#f6cdf0")
        self.assertEqual(anomaly[-1], anomaly[-2])
        self.assertEqual(len(temperature), len(temperature_levels()) + 1)
        self.assertEqual(temperature[0], "#042333")
        self.assertEqual(temperature[0], temperature[1])
        self.assertEqual(temperature[-1], "#e8fa5b")
        self.assertEqual(temperature[-1], temperature[-2])
        self.assertLess(layout["single"]["canvas"][1], 2000)
        self.assertLess(layout["compare"]["canvas"][1], 2000)
        self.assertLess(layout["actual"]["canvas"][1], 2000)
        compare_bar = layout["compare"]["colorbar"]["box"]
        self.assertGreater(compare_bar[3] * layout["compare"]["canvas"][1], 100)
        actual_bar = layout["actual"]["temperatureBar"]["box"]
        self.assertGreater(actual_bar[3] * layout["actual"]["canvas"][1], 80)
        self.assertIn("groundColor()", html)
        self.assertIn("const titleSize = 76", html)
        self.assertIn("const dateSize = 62", html)
        self.assertTrue(str(_font("light").get_file()).endswith("LibreFranklin-Light.ttf"))
        self.assertTrue(str(_font("bold").get_file()).endswith("LibreFranklin-Bold.ttf"))
        self.assertEqual(layout["single"]["lon"], [125, 280])
        self.assertEqual(layout["actual"]["lon"], [120, 280])
        self.assertIn("face", layout["single"])
        self.assertIn("face", layout["compare"])
        self.assertNotIn("face", layout["actual"])
        self.assertLess(html.index(">Anomaly</button>"), html.index(">Comparison</button>"))
        self.assertLess(html.index(">Comparison</button>"), html.index(">Temperature</button>"))
        self.assertLess(html.index(">Temperature</button>"), html.index(">El Niño stripes</button>"))
        self.assertNotIn("One stripe per year", html)
        self.assertIn("margin-bottom: 24px", html)
        self.assertIn('imageSmoothingQuality = "high"', html)
        self.assertIn("imageSmoothingEnabled = false", html)
        self.assertNotIn("lut[c00] * w00", html)
        self.assertIn("function composeCard(graphic, dateText, layoutDate)", html)
        self.assertIn("composeCard(graphic, cardDate())", html)
        self.assertIn("composeCard(graphic, caption, widest)", html)
        self.assertIn("fillText(dateText, card.width - pad, dateY)", html)
        self.assertIn("function comparePair(end)", html)
        self.assertIn("latestYear - 29", html)
        self.assertIn("const pair = comparePair(end);", html)
        self.assertNotIn("nearestCode", html)
        self.assertNotIn("isoFrom(1997", html)
        self.assertIn("createLinearGradient", html)
        self.assertIn('strokeStyle = "#ffffff"', html)
        self.assertIn("measureText(label)", html)
        self.assertIn("strokeText(label, centers[index], barY - 5)", html)
        self.assertIn("ctx.strokeStyle = spec.outline", html)
        self.assertIn("Math.min(6, INDEX.years.length)", html)
        self.assertIn('cache: "no-store"', html)
        self.assertIn('error.name === "AbortError"', html)
        self.assertIn("beforeunload", html)
        self.assertIn("function paintStripes(frames)", html)
        self.assertIn("deeper water is on the left, and the surface is on the right", html)
        self.assertNotIn("the surface is on the left", html)
        self.assertIn("(ndepth - 1) - ((x + 0.5) * (ndepth / colW) - 0.5)", html)
        source = (ROOT / "lib" / "subsurface.py").read_text(encoding="utf-8")
        self.assertIn(".T[:, ::-1]", source)
        self.assertIn("cardMode", html)

    def test_stripe_surface_is_on_the_right(self) -> None:
        grid = np.full((4, 2), np.nan)
        grid[0, :] = 8.0
        grid[-1, :] = -8.0
        rgba = _stripe_rgba(grid, 10, 4, *_anomaly_cmap())
        left = rgba[5, 0, :3]
        right = rgba[5, -1, :3]
        self.assertGreater(right[0], left[0])
        self.assertGreater(left[2], right[2])


if __name__ == "__main__":
    unittest.main()
