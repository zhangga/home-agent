"""Public weather lookups through home-mcp, without network or household data."""

import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

from home_agent.home_mcp import HomeMcpService, handle_rpc_message
from home_agent.home_store import HouseholdStore
from home_agent.weather import DayWeather, WeatherForecast


def forecast(city):
    return WeatherForecast(city, 0, (
        DayWeather("2027-01-01", city, 0, "晴", 5, 15, wind_max_kmh=14, current_wind_kmh=10),
        DayWeather("2027-01-02", city, 2, "多云", 6, 16, wind_max_kmh=10),
        DayWeather("2027-01-03", city, 3, "阴", 8, 18),
    ))


class WeatherMcpTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = HouseholdStore(root / "test.db")
        self.store.update_briefing_settings(city="杭州", morning_include_weather=False, bedtime_include_weather=False)
        self.enterContext(patch("home_agent.home_mcp.local_now", return_value=datetime(2027, 1, 1, 8)))
        self.fetch = Mock(side_effect=forecast)
        self.service = HomeMcpService(self.store, weather_fetcher=self.fetch)

    def test_public_tool_reports_daily_and_current_wind_even_with_briefing_weather_off(self):
        tools = handle_rpc_message(self.service, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        tool, = [t for t in tools["result"]["tools"] if t["name"] == "get_weather_forecast"]
        self.assertTrue(tool["annotations"]["readOnlyHint"])
        with patch.object(self.store, "resolve_morning_briefing", side_effect=AssertionError):
            summary, raw = self.service.call_tool("get_weather_forecast").split("\n", 1)
        self.fetch.assert_called_once_with("杭州")
        day = json.loads(raw)
        self.assertIn("杭州今天晴", summary)
        self.assertIn("3级", summary)
        self.assertEqual(day["wind_max_level"], 3)
        self.assertEqual(day["current_wind_level"], 2)
        self.assertNotIn("schedules", day)

    def test_city_override_and_date_selection_do_not_change_family_settings(self):
        weixin = HomeMcpService(self.store, actor="alice", source="weixin", weather_fetcher=self.fetch)
        for date, expected in (("明天", "2027-01-02"), ("后天", "2027-01-03"), ("2027-01-03", "2027-01-03")):
            with self.subTest(date=date):
                result = weixin.call_tool("get_weather_forecast", {"city": "上海", "date": date})
                day = json.loads(result.split("\n", 1)[1])
                self.assertEqual((day["city"], day["date"]), ("上海", expected))
                self.assertIsNone(day["current_wind_level"])
        self.assertEqual(self.store.get_briefing_settings()["city"], "杭州")

    def test_guest_must_supply_city_and_never_reads_briefing_settings(self):
        self.store.set_guest_mode(True)
        with patch.object(self.store, "get_briefing_settings", side_effect=AssertionError):
            with self.assertRaisesRegex(ValueError, "指定.*城市"):
                self.service.call_tool("get_weather_forecast", {"city": "  "})
            self.fetch.assert_not_called()
            result = self.service.call_tool("get_weather_forecast", {"city": "上海"})
        self.assertIn("上海今天晴", result)
        self.assertNotIn("杭州", result)

    def test_missing_day_or_offline_reports_failure_instead_of_another_days_weather(self):
        with self.assertRaisesRegex(ValueError, "暂未查到"):
            self.service.call_tool("get_weather_forecast", {"date": "2027-01-05"})
        self.fetch.side_effect = None
        self.fetch.return_value = None
        with self.assertRaisesRegex(ValueError, "暂未查到"):
            self.service.call_tool("get_weather_forecast")
