"""Tests for weather advisor, unified morning briefing, calm bedtime WeChat summary,
home-mcp briefing tools, and admin hotwords editor + member alias sync.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

from home_agent.admin_web import create_app
from home_agent.home_delivery import HouseholdDispatcher
from home_agent.home_mcp import HomeMcpService, handle_rpc_message
from home_agent.home_store import HouseholdStore
from home_agent.hotwords import (
    HotwordStore,
    inspect_hotwords_file,
    merge_member_hotwords,
    save_hotwords_file,
)
from home_agent.weather import (
    DayWeather,
    WeatherForecast,
    clear_weather_cache,
    fetch_weather_forecast,
    format_temp_zh,
    wind_level,
)

TZ_CN = timezone(timedelta(hours=8))


def _sample_forecast() -> WeatherForecast:
    return WeatherForecast(
        city="北京",
        fetched_at=0.0,
        days=(
            DayWeather(
                date="2026-12-30",
                city="北京",
                weather_code=0,
                condition="晴",
                temp_min=-2.0,
                temp_max=7.0,
                precip_prob=10,
                wind_max_kmh=14.0,
                current_temp=1.0,
            ),
            DayWeather(
                date="2026-12-31",
                city="北京",
                weather_code=61,
                condition="小雨",
                temp_min=-6.0,
                temp_max=0.0,
                precip_prob=75,
                wind_max_kmh=40.0,
            ),
        ),
    )


class WeatherTest(unittest.TestCase):
    def setUp(self) -> None:
        clear_weather_cache()

    def tearDown(self) -> None:
        clear_weather_cache()

    def test_wind_level_uses_kmh_boundaries_and_distinguishes_missing_from_calm(self):
        self.assertIsNone(wind_level(None))
        for speed, expected in ((0, 0), (0.9, 0), (1, 1), (6, 2), (12, 3), (19, 3),
                                (20, 4), (38, 5), (39, 6), (118, 12), (202, 17), (240, 17)):
            with self.subTest(speed=speed):
                self.assertEqual(wind_level(speed), expected)

    def test_bad_or_missing_wind_does_not_hide_the_forecast_or_invent_calm(self):
        daily = {
            "time": ["2026-12-30"], "weather_code": [0],
            "temperature_2m_max": [12], "temperature_2m_min": [4],
        }
        for winds in (None, [], [None], [-1], ["bad"], [float("nan")], [float("inf")], [True]):
            with self.subTest(winds=winds):
                daily["wind_speed_10m_max"] = winds
                forecast = fetch_weather_forecast(
                    "上海", allow_offline_bypass=True, force_refresh=True,
                    get_json=lambda *_: {"daily": daily, "current": {"wind_speed_10m": 0}},
                )
                day = forecast.days[0].to_dict()
                self.assertIsNone(day["wind_max_kmh"])
                self.assertIsNone(day["wind_max_level"])
                self.assertEqual(day["current_wind_level"], 0)
                self.assertIn("4到12度", day["spoken_summary"])
                self.assertNotIn("风力", day["spoken_summary"] + day["compact_summary"])
                self.assertFalse(day["is_notable"])

    def test_weather_parsing_cache_clothing_and_notable_change(self) -> None:
        self.assertEqual(format_temp_zh(-3.4), "零下3")
        self.assertEqual(format_temp_zh(8.6), "9")

        calls: list[str] = []

        def fake_get_json(url: str, timeout_s: float):
            calls.append(url)
            if "geocoding-api" in url:
                return {"results": [{"latitude": 36.0, "longitude": 114.0, "name": "安阳"}]}
            return {
                "current": {"temperature_2m": 2.0, "weather_code": 0, "wind_speed_10m": 10.0},
                "daily": {
                    "time": ["2026-12-30", "2026-12-31"],
                    "weather_code": [0, 61],
                    "temperature_2m_max": [8.0, 1.0],
                    "temperature_2m_min": [-2.0, -7.0],
                    "precipitation_probability_max": [5, 70],
                    "wind_speed_10m_max": [12.0, 42.0],
                },
            }

        fc1 = fetch_weather_forecast("北京", allow_offline_bypass=True, get_json=fake_get_json)
        self.assertIsNotNone(fc1)
        assert fc1 is not None
        self.assertEqual(len(calls), 1)  # Built-in Beijing coords skip geocoding
        self.assertIn("wind_speed_unit=kmh", calls[0])

        # Second call hits TTL cache
        fc2 = fetch_weather_forecast("北京", allow_offline_bypass=True, get_json=fake_get_json)
        self.assertEqual(fc1, fc2)
        self.assertEqual(len(calls), 1)

        today = fc1.for_date("2026-12-30")
        tomorrow = fc1.for_date("2026-12-31")
        assert today is not None and tomorrow is not None
        adv_today = today.advice(day_label="今天")
        self.assertIn("零下2到8度", adv_today["spoken_summary"])
        self.assertIn("最大风力3级", adv_today["spoken_summary"])
        self.assertIn("最大风力3级", adv_today["compact_summary"])
        self.assertEqual(adv_today["current_wind_level"], 2)
        self.assertEqual(adv_today["wind_max_level"], 3)
        self.assertIn("厚外套", adv_today["clothing_tip"])
        self.assertFalse(adv_today["is_notable"])

        adv_tom = tomorrow.advice(prev_day=today, day_label="明天")
        self.assertIsNone(adv_tom["current_wind_level"])
        self.assertIn("最大风力6级", adv_tom["notable_note"])
        self.assertTrue(adv_tom["is_notable"])
        self.assertIn("带伞", adv_tom["notable_note"])
        self.assertIn("降温", adv_tom["notable_note"])
        self.assertIn("防风", adv_tom["notable_note"])

        # Unknown city uses geocoding fallback
        fc_geo = fetch_weather_forecast("安阳", allow_offline_bypass=True, get_json=fake_get_json)
        self.assertIsNotNone(fc_geo)
        assert fc_geo is not None
        self.assertEqual(fc_geo.city, "安阳")

        # Network error degrades gracefully to None
        def failing(_url: str, _timeout: float):
            raise OSError("network down")

        self.assertIsNone(fetch_weather_forecast("上海", allow_offline_bypass=True, get_json=failing))


class BriefingsAndHotwordsTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.ovsa = self.root / "ovsa"
        (self.ovsa / "data" / "alice").mkdir(parents=True)
        (self.ovsa / "data" / "bob").mkdir(parents=True)
        self.store = HouseholdStore(self.root / "household.db")
        self.store.upsert_member("dad", "小舟", role="parent", aliases=["爸爸", "老舟"], instance_id="alice", voice_id="A")
        self.store.upsert_member("mom", "小岚", role="parent", aliases=["妈妈"], instance_id="bob", voice_id="B")
        self.store.upsert_member("kid", "小米", role="child", aliases=["宝宝", "米宝"], voice_id="C")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_peak_wind_is_reported_without_changing_bedtime_alert_threshold(self):
        for speed, level in ((None, None), (0, 0), (14, 3), (37, 5), (38, 5), (40, 6)):
            with self.subTest(speed=speed):
                weather = {"temp_min": 6, "temp_max": 15, "wind_max_kmh": speed}
                morning = self.store.resolve_morning_briefing("2026-12-27", weather=weather)
                self.assertEqual(morning["weather"]["wind_max_level"], level)
                if level is not None:
                    self.assertIn(f"最大风力{level}级", morning["spoken_text"])
                    self.assertIn(f"最大风力{level}级", morning["weixin_text"])
                night = self.store.resolve_bedtime_summary("2026-12-27", weather_tomorrow=weather)
                if speed is not None and speed >= 38:
                    self.assertTrue(night["should_send"])
                    for key in ("weixin_text", "spoken_text"):
                        self.assertEqual(night[key].count(f"最大风力{level}级"), 1)
                        self.assertEqual(night[key].count("注意防风"), 1)
                else:
                    self.assertFalse(night["should_send"])
                    self.assertFalse(night["weather_alert"])

    def test_unified_morning_briefing_merges_weather_courses_schedules_without_double_fire(self) -> None:
        self.store.save_courses([
            {"weekday": "周三", "category": "school", "name": "体育", "reminder_note": "穿运动鞋带跳绳"},
        ])
        self.store.upsert_schedule(
            "东门取快递",
            kind="event",
            due_at="2026-12-30T10:30:00+08:00",
            target_member="小舟",
            channel="none",
        )
        spoken: list[str] = []
        dispatcher = HouseholdDispatcher(
            self.store,
            ovsa_dir=self.ovsa,
            on_room_announce=spoken.append,
            weather_fetcher=lambda _city: _sample_forecast(),
        )

        # At 07:40 on Wednesday -> fires ONCE combining weather + course + schedule
        c1 = dispatcher.tick(datetime(2026, 12, 30, 7, 40, 10, tzinfo=TZ_CN))
        self.assertEqual(c1["morning_briefing_announced"], 1)
        self.assertEqual(c1["timetable_announced"], 1)
        self.assertEqual(len(spoken), 1)
        self.assertIn("北京今天晴", spoken[0])
        self.assertIn("零下2到7度", spoken[0])
        self.assertIn("最大风力3级", spoken[0])
        self.assertIn("体育", spoken[0])
        self.assertIn("穿运动鞋带跳绳", spoken[0])
        self.assertIn("东门取快递", spoken[0])

        # Second tick does NOT double-announce
        c2 = dispatcher.tick(datetime(2026, 12, 30, 7, 41, 0, tzinfo=TZ_CN))
        self.assertEqual(c2["morning_briefing_announced"], 0)
        self.assertEqual(c2["timetable_announced"], 0)
        self.assertEqual(len(spoken), 1)

    def test_bedtime_light_summary_incremental_guard_and_parents_weixin_push(self) -> None:
        spoken: list[str] = []
        # Mild calm weather (no rain/snow/drop) -> should stay completely quiet when no courses/schedules/lists
        calm_fc = WeatherForecast(
            city="北京",
            fetched_at=0.0,
            days=(
                DayWeather("2026-12-26", "北京", 0, "晴", 2.0, 10.0),
                DayWeather("2026-12-27", "北京", 1, "大部晴朗", 1.0, 9.0),
            ),
        )
        dispatcher = HouseholdDispatcher(
            self.store,
            ovsa_dir=self.ovsa,
            on_room_announce=spoken.append,
            weather_fetcher=lambda _city: calm_fc,
        )

        # 1) Saturday 21:00 -> Sunday has no courses, no schedules, no lists, calm weather -> stays SILENT
        c_quiet = dispatcher.tick(datetime(2026, 12, 26, 21, 0, 10, tzinfo=TZ_CN))
        self.assertEqual(c_quiet["bedtime_summaries_sent"], 0)
        self.assertEqual(list((self.ovsa / "data" / "alice").rglob("*.json")), [])
        self.assertEqual(list((self.ovsa / "data" / "bob").rglob("*.json")), [])
        self.assertEqual(spoken, [])

        # 2) Add tomorrow's course with packing note + unchecked grocery item + sharp weather drop
        self.store.save_courses([
            {"weekday": "周四", "category": "school", "name": "美术", "reminder_note": "带水彩笔"},
        ])
        self.store.add_list_items([{"content": "牛奶", "quantity": "2盒"}, "鸡蛋"], list_name="买菜清单")
        self.store.upsert_schedule(
            "上午打疫苗",
            kind="event",
            due_at="2026-12-31T09:30:00+08:00",
            channel="none",
        )
        dispatcher2 = HouseholdDispatcher(
            self.store,
            ovsa_dir=self.ovsa,
            on_room_announce=spoken.append,
            weather_fetcher=lambda _city: _sample_forecast(),
        )
        # Before 21:00 -> does not push
        self.assertEqual(dispatcher2.tick(datetime(2026, 12, 30, 20, 59, 0, tzinfo=TZ_CN))["bedtime_summaries_sent"], 0)

        # At 21:00 -> pushes clean card to BOTH linked parents (alice & bob), NEVER to room speaker
        c_push = dispatcher2.tick(datetime(2026, 12, 30, 21, 0, 5, tzinfo=TZ_CN))
        self.assertEqual(c_push["bedtime_summaries_sent"], 1)
        self.assertEqual(spoken, [])

        alice_notices = list((self.ovsa / "data" / "alice" / "owner-notices").glob("*.json"))
        bob_notices = list((self.ovsa / "data" / "bob" / "owner-notices").glob("*.json"))
        self.assertEqual(len(alice_notices), 1)
        self.assertEqual(len(bob_notices), 1)
        payload = json.loads(alice_notices[0].read_text(encoding="utf-8"))
        self.assertTrue(payload["text"].startswith("【睡前轻汇总"))
        self.assertNotIn("家庭传话", payload["text"])
        self.assertIn("带水彩笔", payload["text"])
        self.assertIn("上午打疫苗", payload["text"])
        self.assertIn("牛奶(2盒)", payload["text"])
        self.assertIn("记得带伞", payload["text"])
        self.assertIn("降温", payload["text"])
        self.assertEqual(payload["text"].count("最大风力6级"), 1)

        # Dedupe: ticking again 10s later does not push a second time
        c_dup = dispatcher2.tick(datetime(2026, 12, 30, 21, 0, 15, tzinfo=TZ_CN))
        self.assertEqual(c_dup["bedtime_summaries_sent"], 0)
        self.assertEqual(len(list((self.ovsa / "data" / "alice" / "owner-notices").glob("*.json"))), 1)

    def test_home_mcp_briefing_tools(self) -> None:
        # Keep the fixed forecast outside "today" and "tomorrow" on every run.
        self.enterContext(patch("home_agent.home_store.local_now", return_value=datetime(2026, 12, 28, tzinfo=TZ_CN)))
        self.store.save_courses([{"weekday": "周三", "category": "school", "name": "语文"}])
        notes = Mock()
        notes.find.return_value = [{"category": "dictation", "title": "错题本", "content": "复习蝴蝶"}]
        self.store.update_briefing_settings(morning_include_lists=True, bedtime_include_lists=True)
        svc = HomeMcpService(
            self.store,
            actor="mike",
            source="voice",
            family_notes=notes,
            weather_fetcher=lambda _city: _sample_forecast(),
        )
        tools_res = handle_rpc_message(svc, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        names = {t["name"] for t in tools_res["result"]["tools"]}
        for expected in ("get_morning_briefing", "get_bedtime_summary", "configure_briefings"):
            self.assertIn(expected, names)

        out_m = svc.call_tool("get_morning_briefing", json.dumps({"date": "2026-12-30"}))
        self.assertIn("北京12月30日晴", out_m)
        self.assertIn("零下2到7度", out_m)
        self.assertIn("最大风力3级", out_m)
        self.assertIn("语文", out_m)

        out_b = svc.call_tool("get_bedtime_summary", {"date": "2026-12-31"})
        self.assertIn("带伞", out_b)
        notes.find.assert_not_called()
        for briefing in (out_m, out_b):
            self.assertNotIn("错题本", briefing)
            self.assertNotIn("复习蝴蝶", briefing)

        out_cfg = svc.call_tool("configure_briefings", {"city": "杭州", "bedtime_time": "21:15", "morning_every_day": True})
        self.assertIn("杭州", out_cfg)
        cfg = self.store.get_briefing_settings()
        self.assertEqual(cfg["city"], "杭州")
        self.assertEqual(cfg["bedtime_time"], "21:15")
        self.assertTrue(cfg["morning_every_day"])

    def test_hotwords_file_editor_sync_and_admin_apis(self) -> None:
        hw_path = self.root / "hotwords.txt"
        hw_store = HotwordStore(hw_path, write_runtime_file=False)

        # Initial missing file
        init_info = inspect_hotwords_file(hw_path)
        self.assertFalse(init_info["exists"])
        self.assertEqual(init_info["count"], 0)

        # Save text with comments & a too-short single char term
        saved = save_hotwords_file(hw_path, "# 常用地名\n东门\n啊\n取快递\n")
        self.assertTrue(saved["exists"])
        self.assertEqual(saved["terms"], ["东门", "取快递"])
        self.assertEqual(len(saved["skipped"]), 1)
        self.assertEqual(hw_store.get_terms(), ["东门", "取快递"])

        # Merge member aliases preserves comments & avoids duplicates
        merged = merge_member_hotwords(hw_path, self.store.list_members())
        self.assertIn("小舟", merged["added"])
        self.assertIn("老舟", merged["added"])
        self.assertIn("米宝", merged["added"])
        self.assertIn("# 常用地名", merged["text"])
        # Running sync again adds nothing
        merged2 = merge_member_hotwords(hw_path, self.store.list_members())
        self.assertEqual(merged2["added"], [])

        # Admin HTTP API for hotwords & briefings
        fake_rt = Mock()
        fake_rt.hotwords_path = hw_path
        fake_rt.reload_hotwords.side_effect = hw_store.get_terms
        fake_rt.tts.preview_text.return_value = b"RIFFbriefing"
        fake_rt.speak_test_announcement.return_value = {"ok": True, "output": "array", "text": "ok"}

        self.store.save_courses([{"weekday": "周三", "category": "school", "name": "数学"}])
        app = create_app(fake_rt, port=8765, store=self.store, ovsa_dir=self.ovsa)
        client = TestClient(app, base_url="http://127.0.0.1:8765")
        headers = {"Origin": "http://127.0.0.1:8765", "Content-Type": "application/json"}

        # Hotwords GET / PUT / sync-members
        r_get = client.get("/api/hotwords")
        self.assertEqual(r_get.status_code, 200)
        self.assertIn("小舟", r_get.json()["terms"])

        r_put = client.put("/api/hotwords", headers=headers, json={"text": "# 测试\n南门\n西门\n"})
        self.assertEqual(r_put.status_code, 200)
        self.assertEqual(r_put.json()["terms"], ["南门", "西门"])
        self.assertIn("小舟", r_put.json()["memberSuggestions"])
        fake_rt.reload_hotwords.assert_called()

        r_sync = client.post("/api/hotwords/sync-members", headers=headers, json={})
        self.assertEqual(r_sync.status_code, 200)
        self.assertIn("小舟", r_sync.json()["added"])
        self.assertEqual(r_sync.json()["memberSuggestions"], [])

        # Briefings settings / audio preview / announce / manual bedtime send
        r_bset = client.put(
            "/api/household/briefings/settings",
            headers=headers,
            json={"city": "上海", "bedtime_time": "21:30", "morning_every_day": True},
        )
        self.assertEqual(r_bset.status_code, 200)
        self.assertEqual(r_bset.json()["city"], "上海")
        self.assertEqual(r_bset.json()["bedtime_time"], "21:30")

        r_wav = client.post("/api/household/briefings/morning/preview-audio", headers=headers, json={"date": "2026-12-30"})
        self.assertEqual(r_wav.status_code, 200)
        self.assertEqual(r_wav.content, b"RIFFbriefing")

        r_ann = client.post("/api/household/briefings/morning/announce", headers=headers, json={"date": "2026-12-30"})
        self.assertEqual(r_ann.status_code, 200)
        self.assertTrue(r_ann.json()["ok"])
        self.assertEqual(self.store.get_briefing_settings()["morning_last_sent_date"], "")

        r_bed = client.post("/api/household/briefings/bedtime/send", headers=headers, json={"date": "2026-12-31"})
        self.assertEqual(r_bed.status_code, 200)
        self.assertTrue(r_bed.json()["ok"])
        self.assertEqual(r_bed.json()["sent"], 2)
        # Manual test send must NOT consume tonight's scheduled dedupe date!
        self.assertEqual(self.store.get_briefing_settings()["bedtime_last_sent_date"], "")


if __name__ == "__main__":
    unittest.main()
