"""Lightweight, zero-dependency Open-Meteo weather fetcher & Chinese clothing/umbrella advisor.

Used by direct weather queries, morning briefings and bedtime light
summaries (notable tomorrow weather warnings such as rain, snow, or sharp
temperature drops). Designed to fail gracefully when offline and cache results
in memory so repeated checks stay fast.
"""

from __future__ import annotations

import json
import math
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from bisect import bisect_right
from dataclasses import asdict, dataclass
from datetime import date, datetime
from typing import Any, Callable

DEFAULT_CITY = "北京"
CACHE_TTL_SECONDS = 1200.0
DEFAULT_TIMEOUT_S = 4.0

# Built-in coordinates for major Chinese cities so common queries skip geocoding.
CITY_COORDS: dict[str, tuple[float, float, str]] = {
    "北京": (39.9042, 116.4074, "北京"),
    "北京市": (39.9042, 116.4074, "北京"),
    "上海": (31.2304, 121.4737, "上海"),
    "上海市": (31.2304, 121.4737, "上海"),
    "广州": (23.1291, 113.2644, "广州"),
    "广州市": (23.1291, 113.2644, "广州"),
    "深圳": (22.5431, 114.0579, "深圳"),
    "深圳市": (22.5431, 114.0579, "深圳"),
    "杭州": (30.2741, 120.1551, "杭州"),
    "杭州市": (30.2741, 120.1551, "杭州"),
    "南京": (32.0603, 118.7969, "南京"),
    "成都": (30.5728, 104.0668, "成都"),
    "重庆": (29.4316, 106.9123, "重庆"),
    "武汉": (30.5928, 114.3055, "武汉"),
    "西安": (34.3416, 108.9398, "西安"),
    "天津": (39.0842, 117.2009, "天津"),
    "苏州": (31.2989, 120.5853, "苏州"),
    "长沙": (28.2282, 112.9388, "长沙"),
    "郑州": (34.7466, 113.6253, "郑州"),
    "青岛": (36.0671, 120.3826, "青岛"),
    "大连": (38.9140, 121.6147, "大连"),
    "沈阳": (41.8057, 123.4315, "沈阳"),
    "哈尔滨": (45.8038, 126.5350, "哈尔滨"),
    "厦门": (24.4798, 118.0894, "厦门"),
    "合肥": (31.8206, 117.2272, "合肥"),
    "济南": (36.6512, 117.1201, "济南"),
    "太原": (37.8706, 112.5489, "太原"),
    "石家庄": (38.0428, 114.5149, "石家庄"),
    "昆明": (25.0389, 102.7183, "昆明"),
    "福州": (26.0745, 119.2965, "福州"),
}

# WMO Weather interpretation codes (Open-Meteo standard)
_WMO_ZH: dict[int, str] = {
    0: "晴",
    1: "大部晴朗",
    2: "多云",
    3: "阴",
    45: "有雾",
    48: "冻雾",
    51: "毛毛雨",
    53: "小雨",
    55: "中雨",
    56: "冻毛毛雨",
    57: "冻雨",
    61: "小雨",
    63: "中雨",
    65: "大雨",
    66: "冻雨",
    67: "强冻雨",
    71: "小雪",
    73: "中雪",
    75: "大雪",
    77: "米雪",
    80: "阵雨",
    81: "中阵雨",
    82: "强阵雨",
    85: "阵雪",
    86: "强阵雪",
    95: "雷阵雨",
    96: "雷阵雨伴冰雹",
    99: "强雷暴伴冰雹",
}

_RAIN_CODES = frozenset({51, 53, 55, 56, 57, 61, 63, 65, 66, 67, 80, 81, 82, 95, 96, 99})
_SNOW_CODES = frozenset({71, 73, 75, 77, 85, 86})

# GB/T 28591-2012, Appendix A. Lower bounds for wind levels 1–17 in km/h.
_WIND_LEVELS_KMH = (1, 6, 12, 20, 29, 39, 50, 62, 75, 89, 103, 118, 134, 150, 167, 184, 202)


def parse_wind_kmh(value: Any) -> float | None:
    """Missing or invalid wind data is distinct from calm conditions."""
    if isinstance(value, bool):
        return None
    try:
        speed = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return speed if math.isfinite(speed) and speed >= 0 else None


def wind_level(kmh: float | None) -> int | None:
    return bisect_right(_WIND_LEVELS_KMH, kmh) if kmh is not None else None


def wmo_condition_zh(code: int) -> str:
    return _WMO_ZH.get(int(code), "多云")


def format_temp_zh(value: float | int) -> str:
    """Format Celsius temperature for natural Chinese TTS (avoids reading minus sign)."""
    rounded = int(round(float(value)))
    if rounded < 0:
        return f"零下{abs(rounded)}"
    return str(rounded)


@dataclass(frozen=True)
class DayWeather:
    date: str
    city: str
    weather_code: int
    condition: str
    temp_min: float
    temp_max: float
    precip_prob: int = 0
    wind_max_kmh: float | None = None
    current_temp: float | None = None
    current_wind_kmh: float | None = None

    @property
    def will_rain(self) -> bool:
        return self.weather_code in _RAIN_CODES

    @property
    def will_snow(self) -> bool:
        return self.weather_code in _SNOW_CODES

    @property
    def compact_conditions(self) -> str:
        return f"{self.city} {self.condition} {round(self.temp_min)}~{round(self.temp_max)}℃"

    def advice(self, *, prev_day: DayWeather | None = None, day_label: str = "今天") -> dict[str, Any]:
        tmax = float(self.temp_max)
        tmin = float(self.temp_min)
        spread = tmax - tmin

        if tmax <= 2:
            clothing = "穿羽绒服注意防寒保暖"
        elif tmax <= 10:
            clothing = "穿厚外套或羽绒服"
        elif tmax <= 17:
            clothing = "穿薄外套或卫衣"
        elif tmax <= 24:
            clothing = "穿长袖或薄衫"
        elif tmax <= 30:
            clothing = "穿短袖轻便衣物"
        else:
            clothing = "天气偏热注意防暑防晒"

        if 10 < tmax <= 24 and spread >= 10:
            clothing += "，早晚温差大注意加衣"

        extra_tips: list[str] = []
        if self.will_snow:
            extra_tips.append("有降雪注意保暖防滑")
        elif self.will_rain or self.precip_prob >= 50:
            extra_tips.append("出门记得带伞")
        peak = wind_level(self.wind_max_kmh)
        wind = f"最大风力{peak}级" if peak is not None else ""
        windy = self.wind_max_kmh is not None and self.wind_max_kmh >= 35
        if windy:
            extra_tips.append("注意防风")

        temp_range = f"{format_temp_zh(tmin)}到{format_temp_zh(tmax)}度"
        conditions = f"{self.city}{day_label}{self.condition}，{temp_range}"
        compact = self.compact_conditions
        if wind:
            conditions += f"，{wind}"
            compact += f" {wind}"
        tips = "，".join([clothing, *extra_tips])

        # Notable change detection (for calm bedtime summary filtering)
        notable_reasons: list[str] = []
        if self.will_snow:
            notable_reasons.append(f"{self.condition}，注意保暖防滑")
        elif self.will_rain or self.precip_prob >= 50:
            prob_hint = f"（降水概率{self.precip_prob}%）" if self.precip_prob >= 50 and not self.will_rain else ""
            notable_reasons.append(f"有{self.condition}{prob_hint}，记得带伞" if self.will_rain else f"可能下雨{prob_hint}，记得带伞")
        if prev_day is not None:
            drop_max = round(prev_day.temp_max - tmax)
            drop_min = round(prev_day.temp_min - tmin)
            big_drop = max(drop_max, drop_min)
            if big_drop >= 6:
                notable_reasons.append(f"降温约{big_drop}度，注意添衣")
        if tmax >= 35:
            notable_reasons.append(f"高温达{int(round(tmax))}度，注意防暑")
        elif tmin <= -5 and not any("降温" in r for r in notable_reasons):
            notable_reasons.append(f"最低温零下{abs(int(round(tmin)))}度，注意防寒")
        # Keep the existing bedtime alert threshold. A routine breeze alone
        # should never trigger a notification.
        if self.wind_max_kmh is not None and (notable_reasons or self.wind_max_kmh >= 38):
            notable_reasons.append(wind + ("，注意防风" if windy else ""))

        return {
            "wind_max_level": peak,
            "current_wind_level": wind_level(self.current_wind_kmh),
            "clothing_tip": clothing,
            "extra_tips": extra_tips,
            "spoken_summary": f"{conditions}，{tips}。",
            "compact_summary": f"{compact}（{tips}）",
            "is_notable": bool(notable_reasons),
            "notable_note": "；".join(notable_reasons),
        }

    def to_dict(self, *, prev_day: DayWeather | None = None, day_label: str = "今天") -> dict[str, Any]:
        adv = self.advice(prev_day=prev_day, day_label=day_label)
        return {
            **asdict(self),
            "will_rain": self.will_rain,
            "will_snow": self.will_snow,
            **adv,
        }


@dataclass(frozen=True)
class WeatherForecast:
    city: str
    fetched_at: float
    days: tuple[DayWeather, ...]

    def for_date(self, target: str | date | datetime) -> DayWeather | None:
        if isinstance(target, datetime):
            iso = target.date().isoformat()
        elif isinstance(target, date):
            iso = target.isoformat()
        else:
            iso = str(target).strip()[:10]
        for day in self.days:
            if day.date == iso:
                return day
        return None


_CACHE_LOCK = threading.Lock()
_FORECAST_CACHE: dict[str, tuple[float, WeatherForecast]] = {}
_GEO_CACHE: dict[str, tuple[float, float, str]] = {}


def clear_weather_cache() -> None:
    with _CACHE_LOCK:
        _FORECAST_CACHE.clear()
        _GEO_CACHE.clear()


def _http_get_json(url: str, timeout_s: float) -> Any:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "home-agent/1.0", "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        if resp.status != 200:
            raise urllib.error.HTTPError(url, resp.status, "non-200", resp.headers, None)
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def _resolve_city_coords(
    city: str,
    *,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    get_json: Callable[[str, float], Any] = _http_get_json,
) -> tuple[float, float, str] | None:
    clean = str(city or DEFAULT_CITY).strip() or DEFAULT_CITY
    if clean in CITY_COORDS:
        return CITY_COORDS[clean]
    short = clean[:-1] if clean.endswith(("市", "区", "县")) and len(clean) >= 3 else clean
    if short in CITY_COORDS:
        return CITY_COORDS[short]

    # Direct lat,lon support (e.g. "39.90,116.41")
    if "," in clean:
        parts = [p.strip() for p in clean.split(",", 1)]
        try:
            lat, lon = float(parts[0]), float(parts[1])
            if -90 <= lat <= 90 and -180 <= lon <= 180:
                return (lat, lon, clean)
        except ValueError:
            pass

    key = clean.lower()
    with _CACHE_LOCK:
        cached = _GEO_CACHE.get(key)
    if cached is not None:
        return cached

    qs = urllib.parse.urlencode({"name": clean, "count": 1, "language": "zh", "format": "json"})
    url = f"https://geocoding-api.open-meteo.com/v1/search?{qs}"
    try:
        data = get_json(url, timeout_s)
    except Exception:
        return None
    results = data.get("results") if isinstance(data, dict) else None
    if not isinstance(results, list) or not results:
        return None
    top = results[0]
    try:
        coords = (float(top["latitude"]), float(top["longitude"]), str(top.get("name") or clean))
    except (KeyError, TypeError, ValueError):
        return None
    with _CACHE_LOCK:
        _GEO_CACHE[key] = coords
    return coords


def weather_offline_mode() -> bool:
    return os.environ.get("HOME_AGENT_WEATHER_OFFLINE") == "1" or os.environ.get("HF_HUB_OFFLINE") == "1"


def fetch_weather_forecast(
    city: str = DEFAULT_CITY,
    *,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    force_refresh: bool = False,
    allow_offline_bypass: bool = False,
    get_json: Callable[[str, float], Any] = _http_get_json,
) -> WeatherForecast | None:
    """Fetch 3-day Open-Meteo forecast for `city`, returning cached data or `None` on failure."""
    if not allow_offline_bypass and weather_offline_mode():
        return None

    clean_city = str(city or DEFAULT_CITY).strip() or DEFAULT_CITY
    cache_key = clean_city.lower()
    now_mono = time.monotonic()

    if not force_refresh:
        with _CACHE_LOCK:
            hit = _FORECAST_CACHE.get(cache_key)
        if hit is not None and (now_mono - hit[0]) < CACHE_TTL_SECONDS:
            return hit[1]

    coords = _resolve_city_coords(clean_city, timeout_s=timeout_s, get_json=get_json)
    if coords is None:
        return None
    lat, lon, display_city = coords

    qs = urllib.parse.urlencode({
        "latitude": f"{lat:.4f}",
        "longitude": f"{lon:.4f}",
        "current": "temperature_2m,weather_code,wind_speed_10m",
        "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max,wind_speed_10m_max",
        "wind_speed_unit": "kmh",
        "forecast_days": 3,
        "timezone": "auto",
    })
    url = f"https://api.open-meteo.com/v1/forecast?{qs}"
    try:
        data = get_json(url, timeout_s)
    except Exception:
        return None

    if not isinstance(data, dict) or not isinstance(data.get("daily"), dict):
        return None

    daily = data["daily"]
    times = daily.get("time") or []
    codes = daily.get("weather_code") or []
    tmaxs = daily.get("temperature_2m_max") or []
    tmins = daily.get("temperature_2m_min") or []
    probs = daily.get("precipitation_probability_max") or []
    winds = daily.get("wind_speed_10m_max")
    if not isinstance(winds, list):
        winds = []
    current = data.get("current") if isinstance(data.get("current"), dict) else {}
    cur_temp_raw = current.get("temperature_2m")
    cur_temp = float(cur_temp_raw) if isinstance(cur_temp_raw, (int, float)) else None
    cur_wind = parse_wind_kmh(current.get("wind_speed_10m"))
    current_date = str(current.get("time") or "")[:10]

    days: list[DayWeather] = []
    for idx, iso in enumerate(times):
        try:
            code = int(codes[idx])
            tmax = float(tmaxs[idx])
            tmin = float(tmins[idx])
        except (IndexError, TypeError, ValueError):
            continue
        prob = int(round(float(probs[idx]))) if idx < len(probs) and probs[idx] is not None else 0
        wind = parse_wind_kmh(winds[idx]) if idx < len(winds) else None
        is_current = str(iso)[:10] == current_date if current_date else idx == 0
        days.append(
            DayWeather(
                date=str(iso)[:10],
                city=display_city,
                weather_code=code,
                condition=wmo_condition_zh(code),
                temp_min=tmin,
                temp_max=tmax,
                precip_prob=max(0, min(100, prob)),
                wind_max_kmh=wind,
                current_temp=cur_temp if is_current else None,
                current_wind_kmh=cur_wind if is_current else None,
            )
        )

    if not days:
        return None

    forecast = WeatherForecast(city=display_city, fetched_at=time.time(), days=tuple(days))
    with _CACHE_LOCK:
        _FORECAST_CACHE[cache_key] = (now_mono, forecast)
    return forecast
