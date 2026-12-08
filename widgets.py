#!/usr/bin/env python3
"""
后台数据拉取模块（零第三方依赖，纯 Python 3 标准库）：
- 本地实时天气（Open-Meteo 免费接口，免 Key）
- 实时科技行情（Yahoo Finance JSON，支持 NVDA / TSLA / AAPL / BTC-USD）
- Google Calendar ICS 日程解析（可选）
- 每日简报 MP4 视频本地缓存（自动走本机代理下载，供小米电视局域网秒播）
- Mac 本机与代理健康状态检测
"""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

TZ_CST = timezone(timedelta(hours=8))

WMO_WEATHER_MAP = {
    0: ("晴", "☀️"),
    1: ("大部晴朗", "🌤"),
    2: ("多云", "⛅"),
    3: ("阴", "☁️"),
    45: ("有雾", "🌫"),
    48: ("冻雾", "🌫"),
    51: ("毛毛雨", "🌦"),
    53: ("小雨", "🌦"),
    55: ("中雨", "🌧"),
    61: ("小雨", "🌧"),
    63: ("中雨", "🌧"),
    65: ("大雨", "🌧"),
    71: ("小雪", "🌨"),
    73: ("中雪", "🌨"),
    75: ("大雪", "❄️"),
    80: ("阵雨", "🌦"),
    81: ("强阵雨", "🌧"),
    82: ("暴雨", "⛈"),
    95: ("雷阵雨", "⛈"),
    96: ("雷阵雨伴冰雹", "⛈"),
    99: ("强雷暴", "⛈"),
}

CITY_PRESETS = {
    "北京": (39.9042, 116.4074, "北京"),
    "上海": (31.2304, 121.4737, "上海"),
    "深圳": (22.5431, 114.0579, "深圳"),
    "广州": (23.1291, 113.2644, "广州"),
    "杭州": (30.2741, 120.1551, "杭州"),
    "成都": (30.5728, 104.0668, "成都"),
    "苏州": (31.2989, 120.5853, "苏州"),
    "南京": (32.0603, 118.7969, "南京"),
    "武汉": (30.5928, 114.3055, "武汉"),
    "西安": (34.3416, 108.9398, "西安"),
    "香港": (22.3193, 114.1694, "香港"),
}


def _http_get_json(url: str, timeout: int = 12) -> Any:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _resolve_city_coords(city: str) -> tuple[float, float, str] | None:
    city = city.strip()
    if not city:
        city = "上海"
    if city in CITY_PRESETS:
        return CITY_PRESETS[city]
    try:
        q = urllib.parse.quote(city)
        url = f"https://geocoding-api.open-meteo.com/v1/search?name={q}&count=1&language=zh&format=json"
        data = _http_get_json(url, timeout=10)
        results = data.get("results") or []
        if results:
            r = results[0]
            return (float(r["latitude"]), float(r["longitude"]), str(r.get("name") or city))
    except Exception as exc:
        print(f"[weather] 城市解析失败 ({city}): {exc}")
    return CITY_PRESETS.get("上海")


def fetch_weather(city: str = "上海") -> dict[str, Any] | None:
    coords = _resolve_city_coords(city)
    if not coords:
        return None
    lat, lon, display_name = coords
    url = (
        f"https://api.open-meteo.com/v1/forecast?latitude={lat:.4f}&longitude={lon:.4f}"
        "&current=temperature_2m,relative_humidity_2m,apparent_temperature,weather_code"
        "&daily=temperature_2m_max,temperature_2m_min,precipitation_probability_max"
        "&timezone=Asia%2FShanghai&forecast_days=1"
    )
    try:
        data = _http_get_json(url, timeout=12)
        cur = data.get("current") or {}
        daily = data.get("daily") or {}
        code = int(cur.get("weather_code", 0))
        desc, icon = WMO_WEATHER_MAP.get(code, ("多云", "🌤"))
        hi_list = daily.get("temperature_2m_max") or []
        lo_list = daily.get("temperature_2m_min") or []
        rain_list = daily.get("precipitation_probability_max") or []
        return {
            "city": display_name,
            "temp": round(float(cur.get("temperature_2m", 0))),
            "feels_like": round(float(cur.get("apparent_temperature", 0))),
            "humidity": int(cur.get("relative_humidity_2m", 0)),
            "desc": desc,
            "icon": icon,
            "high": round(float(hi_list[0])) if hi_list else None,
            "low": round(float(lo_list[0])) if lo_list else None,
            "rain_prob": int(rain_list[0]) if rain_list and rain_list[0] is not None else 0,
            "updated_at": datetime.now(TZ_CST).strftime("%H:%M"),
        }
    except Exception as exc:
        print(f"[weather] 拉取天气失败: {exc}")
        return None


def fetch_quotes(symbols: list[str] | None = None) -> list[dict[str, Any]]:
    tickers = symbols or ["NVDA", "TSLA", "AAPL", "BTC-USD"]
    labels = {"NVDA": "NVDA", "TSLA": "TSLA", "AAPL": "AAPL", "BTC-USD": "BTC", "^IXIC": "纳指"}
    out: list[dict[str, Any]] = []
    for sym in tickers:
        sym = sym.strip()
        if not sym:
            continue
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(sym)}?interval=1d&range=2d"
        try:
            data = _http_get_json(url, timeout=10)
            meta = data["chart"]["result"][0]["meta"]
            price = float(meta.get("regularMarketPrice") or 0)
            prev = float(meta.get("chartPreviousClose") or meta.get("previousClose") or price)
            pct = ((price - prev) / prev * 100.0) if prev else 0.0
            out.append({
                "symbol": labels.get(sym, sym),
                "raw_symbol": sym,
                "price": round(price, 2) if price < 10000 else round(price),
                "change_pct": round(pct, 2),
            })
        except Exception as exc:
            print(f"[market] 拉取 {sym} 行情失败: {exc}")
    return out


def fetch_ics_events(ics_url: str) -> list[dict[str, Any]]:
    """解析 Google Calendar 私有 .ics 链接，提取今天与明天的日程。"""
    if not ics_url.strip():
        return []
    try:
        req = urllib.request.Request(ics_url.strip(), headers={"User-Agent": "AI-TV-Dashboard/1.0"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8", errors="ignore")
    except Exception as exc:
        print(f"[calendar] 拉取 ICS 失败: {exc}")
        return []

    # 展开折行 (RFC 5545 line folding)
    unfolded = re.sub(r"\r?\n[ \t]", "", raw)
    blocks = re.findall(r"BEGIN:VEVENT(.*?)END:VEVENT", unfolded, flags=re.S)

    now = datetime.now(TZ_CST)
    today_str = now.strftime("%Y%m%d")
    tomorrow_str = (now + timedelta(days=1)).strftime("%Y%m%d")

    events: list[dict[str, Any]] = []
    for block in blocks:
        m_sum = re.search(r"^SUMMARY(?:;[^:]*)?:(.*)$", block, flags=re.M)
        m_start = re.search(r"^DTSTART(?:;[^:]*)?:(.*)$", block, flags=re.M)
        if not m_sum or not m_start:
            continue
        summary = m_sum.group(1).strip().replace(r"\,", ",").replace(r"\n", " ")
        dt_val = m_start.group(1).strip()

        day_label = ""
        time_label = "全天"
        sort_key = ""

        if re.fullmatch(r"\d{8}", dt_val):
            if dt_val == today_str:
                day_label = "今天"
            elif dt_val == tomorrow_str:
                day_label = "明天"
            sort_key = f"{dt_val}0000"
        else:
            m_dt = re.match(r"(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})(Z?)", dt_val)
            if m_dt:
                y, mo, d, hh, mm, ss, is_utc = m_dt.groups()
                dt_obj = datetime(int(y), int(mo), int(d), int(hh), int(mm), int(ss),
                                  tzinfo=timezone.utc if is_utc else TZ_CST).astimezone(TZ_CST)
                d_str = dt_obj.strftime("%Y%m%d")
                if d_str == today_str:
                    day_label = "今天"
                elif d_str == tomorrow_str:
                    day_label = "明天"
                time_label = dt_obj.strftime("%H:%M")
                sort_key = dt_obj.strftime("%Y%m%d%H%M")

        if day_label:
            events.append({
                "id": f"gcal-{abs(hash(summary + dt_val)) % 100000}",
                "time": f"{day_label} {time_label}" if day_label == "明天" else time_label,
                "title": summary,
                "source": "gcal",
                "_sort": sort_key,
            })

    events.sort(key=lambda x: x["_sort"])
    for ev in events:
        ev.pop("_sort", None)
    return events[:8]


def ensure_daily_video(video_url: str, cache_key: str, cache_dir: Path) -> Path | None:
    """将每日简报 MP4 缓存到 Mac 本地，供小米电视通过局域网无卡顿直播。"""
    if not video_url or not cache_key:
        return None
    cache_dir.mkdir(parents=True, exist_ok=True)
    target = cache_dir / f"{cache_key}.mp4"
    if target.is_file() and target.stat().st_size > 100_000:
        return target

    tmp_file = cache_dir / f"{cache_key}.mp4.tmp"
    try:
        req = urllib.request.Request(video_url, headers={"User-Agent": "AI-TV-Dashboard/1.0"})
        with urllib.request.urlopen(req, timeout=120) as resp, tmp_file.open("wb") as fp:
            shutil.copyfileobj(resp, fp)
        if tmp_file.stat().st_size > 100_000:
            tmp_file.replace(target)
            # 按频道前缀分别保留最新 5 天缓存，互不误删
            glob_pat = "sv-ai-20*.mp4" if cache_key.startswith("sv-ai-") else "20*.mp4"
            old_files = sorted(cache_dir.glob(glob_pat), reverse=True)[5:]
            for old in old_files:
                try:
                    old.unlink()
                except OSError:
                    pass
            return target
    except Exception as exc:
        print(f"[video] 缓存每日短视频失败: {exc}")
        try:
            if tmp_file.exists():
                tmp_file.unlink()
        except OSError:
            pass
    return None


def get_mac_health() -> dict[str, Any]:
    """检测 Mac 磁盘余量与本地代理端口 (15236) 在线状态。"""
    proxy_ok = False
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(0.4)
    try:
        proxy_ok = s.connect_ex(("127.0.0.1", 15236)) == 0
    except OSError:
        proxy_ok = False
    finally:
        s.close()

    disk_free_gb = 0
    try:
        usage = shutil.disk_usage(str(Path.home()))
        disk_free_gb = round(usage.free / (1024 ** 3))
    except OSError:
        pass

    load_1m = 0.0
    try:
        load_1m = round(os.getloadavg()[0], 1)
    except (OSError, AttributeError):
        pass

    return {
        "proxy_ok": proxy_ok,
        "disk_free_gb": disk_free_gb,
        "load_1m": load_1m,
    }


def fetch_daily_hanzi(
    cache_dir: Path,
    omnihan_url: str,
    access_code: str = "",
    *,
    char: str = "",
    offset: int = 0,
) -> dict[str, Any] | None:
    """从云端万字识拉取「每日一字」详情并缓存高清七体演变 PNG，供小米电视局域网秒开。"""
    base = omnihan_url.strip().rstrip("/")
    if not base:
        return None
    params: dict[str, str] = {}
    if char.strip():
        params["char"] = char.strip()[0]
    elif offset:
        params["offset"] = str(int(offset))
    qs = urllib.parse.urlencode(params)
    daily_url = f"{base}/api/daily" + (f"?{qs}" if qs else "")
    strip_params = dict(params)
    strip_params["theme"] = "dark"
    strip_url = f"{base}/api/daily/strip.png?{urllib.parse.urlencode(strip_params)}"

    headers = {
        "User-Agent": "AI-TV-Dashboard/1.0",
        "Accept": "application/json",
    }
    if access_code.strip():
        headers["X-Access-Code"] = access_code.strip()

    try:
        req = urllib.request.Request(daily_url, headers=headers)
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        if not isinstance(data, dict) or not data.get("char"):
            return None

        cache_dir.mkdir(parents=True, exist_ok=True)
        strip_path = cache_dir / "strip.png"
        tmp_path = cache_dir / "strip.png.tmp"
        png_headers = {"User-Agent": "AI-TV-Dashboard/1.0"}
        if access_code.strip():
            png_headers["X-Access-Code"] = access_code.strip()
        try:
            req_png = urllib.request.Request(strip_url, headers=png_headers)
            with urllib.request.urlopen(req_png, timeout=25) as resp_png, tmp_path.open("wb") as fp:
                shutil.copyfileobj(resp_png, fp)
            if tmp_path.stat().st_size > 2000:
                tmp_path.replace(strip_path)
                data["strip_ready"] = True
                data["strip_version"] = str(int(datetime.now(TZ_CST).timestamp() * 1000))
            else:
                tmp_path.unlink(missing_ok=True)
                data["strip_ready"] = strip_path.is_file()
        except Exception as png_exc:
            print(f"[hanzi] 缓存七体图失败: {png_exc}")
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except OSError:
                pass
            data["strip_ready"] = strip_path.is_file()

        data["offset"] = int(offset) if not char.strip() else 0
        data["custom_char"] = char.strip()[0] if char.strip() else ""
        data["updated_at"] = datetime.now(TZ_CST).strftime("%H:%M")
        return data
    except Exception as exc:
        print(f"[hanzi] 拉取万字识每日一字失败: {exc}")
        return None
