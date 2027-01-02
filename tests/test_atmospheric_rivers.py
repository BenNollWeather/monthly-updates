"""Global atmospheric river categories and the Weather page."""

from __future__ import annotations

import json
import unittest
from datetime import datetime
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
import sys

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lib.atmospheric_rivers import (  # noqa: E402
    COLORS,
    PAPER_CREDIT,
    TITLE,
    ar_categories,
    column_ivt,
    equal_earth_aspect,
    forecast_hours,
    forecast_steps,
    preliminary_category,
    rank_text,
    render_page,
    window_phrase,
)


def _series(hours, values):
    ivt = np.asarray(values, dtype=np.float64).reshape(-1, 1, 1)
    return ar_categories(ivt, hours)[0, 0]


class ColumnTests(unittest.TestCase):
    def test_one_layer_matches_the_hand_integral(self):
        humidity = np.full((2, 1, 1), 0.01)
        east = np.full((2, 1, 1), 10.0)
        north = np.zeros((2, 1, 1))
        ivt = column_ivt(humidity, east, north, [1000, 850], np.array([[100000.0]]))
        self.assertAlmostEqual(float(ivt[0, 0]), 0.1 * 15000 / 9.80665, places=4)

    def test_the_integral_stops_at_the_surface(self):
        humidity = np.full((2, 1, 1), 0.01)
        east = np.full((2, 1, 1), 10.0)
        north = np.zeros((2, 1, 1))
        ivt = column_ivt(humidity, east, north, [1000, 850], np.array([[90000.0]]))
        self.assertAlmostEqual(float(ivt[0, 0]), 0.05 * 5000 / 9.80665, places=4)

    def test_underground_levels_add_nothing(self):
        humidity = np.full((2, 1, 1), 0.01)
        east = np.full((2, 1, 1), 10.0)
        north = np.zeros((2, 1, 1))
        ivt = column_ivt(humidity, east, north, [1000, 850], np.array([[80000.0]]))
        self.assertEqual(float(ivt[0, 0]), 0.0)


class ScaleTests(unittest.TestCase):
    def test_edges_open_the_next_category(self):
        self.assertEqual(int(preliminary_category(249.9)), 0)
        self.assertEqual(int(preliminary_category(250)), 1)
        self.assertEqual(int(preliminary_category(499.9)), 1)
        self.assertEqual(int(preliminary_category(500)), 2)
        self.assertEqual(int(preliminary_category(750)), 3)
        self.assertEqual(int(preliminary_category(1000)), 4)
        self.assertEqual(int(preliminary_category(1250)), 5)
        self.assertEqual(int(preliminary_category(1800)), 5)

    def test_short_category_one_is_not_shown(self):
        hours = np.arange(0, 21, 3)
        self.assertEqual(int(_series(hours, np.full(hours.shape, 400))), 0)

    def test_twenty_four_hours_keeps_the_preliminary_category(self):
        hours = np.arange(0, 24, 3)
        self.assertEqual(int(_series(hours, np.full(hours.shape, 400))), 1)

    def test_a_short_strong_river_is_lowered_one_category(self):
        hours = np.arange(0, 15, 3)
        self.assertEqual(int(_series(hours, np.full(hours.shape, 800))), 2)

    def test_longer_than_forty_eight_hours_raises_one_category(self):
        hours = np.arange(0, 52, 3)
        self.assertEqual(int(_series(hours, np.full(hours.shape, 800))), 4)
        self.assertEqual(int(_series(hours, np.full(hours.shape, 1400))), 5)

    def test_forty_eight_hours_does_not_raise_the_category(self):
        hours = np.arange(0, 46, 3)
        self.assertEqual(int(_series(hours, np.full(hours.shape, 800))), 3)

    def test_the_stronger_period_wins(self):
        hours = np.arange(0, 78, 3)
        values = np.full(hours.shape, 100.0)
        values[:8] = 400
        values[12:] = 900
        self.assertEqual(int(_series(hours, values)), 3)

    def test_a_gap_longer_than_six_hours_starts_a_new_period(self):
        hours = np.array([0, 3, 6, 24, 27, 30])
        values = np.array([400, 400, 400, 400, 400, 400])
        self.assertEqual(int(_series(hours, values)), 0)


class WindowTests(unittest.TestCase):
    def test_cycle_hour_chooses_the_forecast_length(self):
        self.assertEqual(forecast_hours(datetime(2026, 12, 6, 0)), 168)
        self.assertEqual(forecast_hours(datetime(2026, 12, 6, 12)), 168)
        self.assertEqual(forecast_hours(datetime(2026, 12, 6, 6)), 144)
        self.assertEqual(forecast_hours(datetime(2026, 12, 6, 18)), 144)
        with self.assertRaises(ValueError):
            forecast_hours(datetime(2026, 12, 6, 3))

    def test_later_cycles_stop_at_144_hours(self):
        short = forecast_steps(144)
        week = forecast_steps(168)
        self.assertEqual(short[0], 0)
        self.assertEqual(short[-1], 144)
        self.assertNotIn(150, short)
        self.assertEqual(week[-1], 168)
        self.assertIn(150, week)
        self.assertNotIn(147, week)

    def test_window_names_the_real_end(self):
        text = window_phrase(datetime(2026, 12, 6, 6), 144)
        self.assertIn("ET", text)
        self.assertIn("Dec. 6", text)
        self.assertIn("Dec. 12", text)


class PageTests(unittest.TestCase):
    def _html(self):
        lat = np.array([10.0, -10.0])
        lon = np.array([0.0, 180.0])
        categories = np.array([[1, 4], [0, 2]], dtype=np.uint8)
        land = np.array([[True, False], [True, False]])
        return render_page(datetime(2026, 12, 6, 12), 168, categories, lat, lon, land)

    def test_page_is_a_global_weather_canvas(self):
        html = self._html()
        payload = json.loads(html.split("const DATA = ", 1)[1].split(";", 1)[0])
        self.assertTrue(payload["global"])
        self.assertEqual(payload["frame"], [0, 360, -90, 90])
        self.assertNotIn(-125.6, payload["frame"])
        self.assertEqual(payload["views"]["ecmwf"]["kind"], "ar")
        self.assertFalse(payload["views"]["ecmwf"]["smooth"])
        self.assertNotIn("aifs", payload["views"])
        self.assertIn("function drawGlobalMap", html)
        self.assertIn("function projectEqualEarth", html)
        self.assertIn("1.340264", html)
        self.assertIn("/climate/land.json", html)
        self.assertIn("/climate/borders.json", html)
        self.assertIn("area >= 3", html)
        self.assertAlmostEqual(payload["aspect"], equal_earth_aspect(), places=6)
        self.assertGreater(payload["aspect"], 2.05)
        self.assertLess(payload["aspect"], 2.06)
        self.assertEqual(payload["colors"], COLORS)
        self.assertEqual(payload["land"], "#E8E6E0")
        source = (ROOT / "lib" / "atmospheric_rivers.py").read_text(encoding="utf-8")
        self.assertNotIn("viwve", source)
        self.assertNotIn("viwvn", source)
        self.assertIn('param": ["q", "u", "v"]', source)
        self.assertIn("DATA.global", html.split("function pinEast", 1)[1].split("function schedule", 1)[0])
        self.assertIn(COASTS, html)
        self.assertNotIn("snow_basemap.js", html)
        self.assertIn('href="/weather/atmospheric-rivers" aria-current="page">Atmospheric rivers</a>', html)
        self.assertIn('<link rel="canonical" href="https://benweather.com/weather/atmospheric-rivers">', html)
        self.assertEqual(payload["views"]["ecmwf"]["title"], TITLE)
        visible = html.split('id="snow-source">', 1)[1].split("</p>", 1)[0]
        self.assertNotIn("Ralph", visible)
        self.assertNotIn("Bull. Amer.", visible)
        self.assertIn("integrated vapor transport", visible)
        self.assertEqual(payload["views"]["ecmwf"]["cardNote"], PAPER_CREDIT)
        self.assertIn("https://doi.org/10.1175/BAMS-D-18-0023.1", payload["views"]["ecmwf"]["cardNote"])
        self.assertEqual(payload["rank"], "Categorized by strength")
        self.assertEqual(rank_text(np.zeros((2, 2))), "No atmospheric river")
        weather = html.split("<summary>Weather</summary>", 1)[1].split("<summary>Graphics</summary>", 1)[0]
        self.assertLess(weather.index('href="/weather/temperature-minimum"'), weather.index('href="/weather/tropical-cyclones"'))
        self.assertLess(weather.index('href="/weather/tropical-cyclones">Tropical cyclones</a>'), weather.index('href="/weather/atmospheric-rivers"'))
        self.assertLess(weather.index('href="/weather/atmospheric-rivers"'), weather.index('href="/weather/snow-day">Snow day predictor</a>'))
        self.assertLess(weather.index("<summary>Temperatures</summary>"), weather.index("Atmospheric rivers"))
        self.assertEqual(weather.count('href="/weather/atmospheric-rivers"'), 1)
        self.assertEqual(weather.count('href="/weather/snow-day"'), 1)

    def test_workflow_publishes_html_and_does_not_keep_grib(self):
        workflow = (ROOT / ".github/workflows/weather-forecast.yml").read_text(encoding="utf-8")
        script = (ROOT / "weather/bin/run_weather_forecast.sh").read_text(encoding="utf-8")
        self.assertIn("lib/atmospheric_rivers.py", script)
        self.assertIn("s3://bennollweather/atmospheric-rivers", workflow)
        self.assertIn("text/html; charset=utf-8", workflow)
        self.assertIn("cleanup.sh", workflow)
        self.assertNotIn("upload-artifact", workflow)
        self.assertNotIn(".grib", workflow.split("atmospheric-rivers.html", 1)[1])
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("| Atmospheric rivers |", readme)
        for rel in (
            "lib/c3s_globes.py",
            "operational_bundle/bin/operational_lib.sh",
            "operational_bundle/bin/update_s3_portal_standalone.sh",
        ):
            text = (ROOT / rel).read_text(encoding="utf-8")
            self.assertLess(
                text.index('link("/weather/temperature-minimum", "Minimum")'),
                text.index('link("/weather/tropical-cyclones", "Tropical cyclones")'),
            )
            self.assertLess(
                text.index('link("/weather/tropical-cyclones", "Tropical cyclones")'),
                text.index('link("/weather/atmospheric-rivers", "Atmospheric rivers")'),
            )
            self.assertLess(
                text.index('link("/weather/atmospheric-rivers", "Atmospheric rivers")'),
                text.index('link("/weather/snow-day", "Snow day predictor")'),
            )
            self.assertLess(
                text.index('link("/weather/snow-day", "Snow day predictor")'),
                text.index("<summary>Graphics</summary>"),
            )


COASTS = "/climate_imagery/moisture_coasts.js?v=1"


if __name__ == "__main__":
    unittest.main()
