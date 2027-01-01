import unittest
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from lib.snow_scenarios import (
    COLORS,
    PAGE_PATH,
    TITLE,
    _request,
    add_month,
    ap_range,
    candidate_runs,
    covering_runs,
    describe,
    render_page,
    shares,
    source_line,
    step_pair,
    window_dates,
)

ROOT = Path(__file__).resolve().parents[1]
ET = ZoneInfo("America/New_York")


class WindowTests(unittest.TestCase):
    def test_tomorrow_eastern_through_the_next_month(self):
        start, end = window_dates(datetime(2027, 1, 1, 23, 30, tzinfo=ET))
        self.assertEqual(start, date(2027, 1, 2))
        self.assertEqual(end, date(2027, 2, 2))
        later, later_end = window_dates(datetime(2027, 1, 2, 0, 30, tzinfo=ET))
        self.assertEqual((later, later_end), (date(2027, 1, 3), date(2027, 2, 3)))

    def test_month_end_clamps_short_months(self):
        self.assertEqual(add_month(date(2027, 1, 31)), date(2027, 2, 28))
        self.assertEqual(add_month(date(2028, 1, 31)), date(2028, 2, 29))

    def test_steps_follow_the_window_not_january(self):
        steps = step_pair(date(2026, 12, 31), date(2027, 1, 2), date(2027, 2, 2))
        self.assertEqual(steps, (48, 48 + 31 * 24))
        self.assertIsNone(step_pair(date(2027, 1, 2), date(2027, 1, 2), date(2027, 2, 2)))
        runs = candidate_runs(date(2027, 1, 1), date(2027, 1, 2), date(2027, 2, 2))
        self.assertEqual(runs[0], date(2027, 1, 1))
        self.assertEqual(len(runs), 5)
        self.assertGreater(len(covering_runs(date(2027, 1, 1), date(2027, 1, 2), date(2027, 2, 2))), 5)
        self.assertNotIn(date(2026, 12, 1), runs)
        probe = _request(date(2026, 12, 31), (24, 24), reforecast=False)
        self.assertEqual(probe["leadtime_hour"], ["24"])
        full = _request(date(2026, 12, 31), (24, 768), reforecast=False)
        self.assertEqual(full["leadtime_hour"], ["24", "768"])

    def test_wording_uses_the_rolling_dates(self):
        self.assertEqual(ap_range(date(2027, 1, 2), date(2027, 2, 2)), "Jan. 2 through Feb. 2, 2027")
        self.assertEqual(
            ap_range(date(2026, 12, 15), date(2027, 1, 15)),
            "Dec. 15, 2026 through Jan. 15, 2027",
        )
        text = source_line(date(2027, 1, 2), date(2027, 2, 2), [date(2026, 12, 31), date(2027, 1, 1)])
        self.assertIn("00Z Jan. 2 through Feb. 2, 2027", text)
        self.assertIn("2006–2025", text)
        self.assertNotIn("January snowfall", text)

    def test_shares_sum_to_100(self):
        self.assertEqual(sum(shares([50, 30, 21])), 100)

    def test_description_keeps_the_snowier_side_first(self):
        stats = {
            "Northeast (NY/New Eng)": (6.0, 0.1, 0.8),
            "Upper Midwest/Gt Lakes": (3.0, 0.2, 0.6),
            "Southeast": (-3.0, 0.7, 0.1),
        }
        text = describe(stats)
        self.assertTrue(text.startswith("Very snowy Northeast"))
        self.assertIn("less snowy Southeast", text)
        quiet = {name: (0.2, 0.1, 0.1) for name in stats}
        self.assertEqual(describe(quiet), "Near average nearly everywhere")


class PageTests(unittest.TestCase):
    def test_page_uses_the_anomaly_scale_and_a_download(self):
        html = render_page(
            date(2027, 1, 2),
            date(2027, 2, 2),
            [date(2027, 1, 1)],
            [{"percent": 46, "description": "Snowy Northeast"}],
            "2027-01-02-2027-02-02-2027-01-01",
        )
        self.assertIn(f"<title>{TITLE}</title>", html)
        self.assertIn("Jan. 2 through Feb. 2, 2027", html)
        self.assertIn("Below average", html)
        self.assertIn("Above average", html)
        self.assertIn(COLORS[0], html)
        self.assertIn(COLORS[-1], html)
        self.assertIn('download="monthly-snowfall-scenarios-2027-01-02.png"', html)
        self.assertIn("/snow-forecast-monthly/card.png?v=2027-01-02-2027-02-02-2027-01-01", html)
        self.assertIn('class="scenario-map"', html)
        self.assertIn("/climate_imagery/snow_basemap.js", html)
        self.assertIn("/climate_imagery/snow_terrain.jpg", html)
        self.assertIn("/climate_imagery/snow_counties.png", html)
        self.assertIn('class="scenario-pct">46%</p>', html)
        self.assertIn('class="scenario-rank">Most likely</p>', html)
        self.assertIn('class="scenario-blurb">Snowy Northeast</p>', html)
        self.assertNotIn("/snow-forecast-monthly/map.png", html)
        self.assertNotIn("/snow-forecast-monthly/scenario-", html)
        self.assertIn(f'href="{PAGE_PATH}" aria-current="page">Monthly</a>', html)
        self.assertIn('href="/weather/snow-forecast">Weekly</a>', html)
        self.assertNotIn("<summary>Weekly</summary>", html)
        self.assertNotIn("<summary>Monthly</summary>", html)
        self.assertNotIn(">Scenarios</a>", html)
        self.assertNotIn("Possible January", html)
        self.assertNotIn("snow-forecast#", html)

    def test_workflow_is_dispatch_only(self):
        workflow = (ROOT / ".github/workflows/snow-scenarios.yml").read_text(encoding="utf-8")
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        requirements = (ROOT / "requirements/maps.txt").read_text(encoding="utf-8")
        self.assertIn("workflow_dispatch", workflow)
        self.assertNotIn("cron:", workflow)
        self.assertIn("monthly-updates-snow-scenarios", workflow)
        self.assertIn("s3://bennollweather/snow-forecast-monthly", workflow)
        self.assertNotIn("s3://bennollweather/climate_imagery/snow", workflow)
        self.assertIn("ecmwf-datastores-client", requirements)
        self.assertIn("scikit-learn", requirements)
        self.assertIn("| Monthly snowfall scenarios | 02:41, 10:41, 14:41, 18:41, and 22:41 every day |", readme)


if __name__ == "__main__":
    unittest.main()
