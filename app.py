#!/usr/bin/env python3
"""
Weather Travel Agent  -  single file, console based, standard library only.

Flow
    1. Open-Meteo (no API key) -> exact weather for your coordinates
    2. Groq LLM (models are health-checked first) -> travel guidance
    3. Clean table based e-mail (plain + HTML, no emojis) -> Gmail SMTP
    4. Precise scheduler: data is prepared ahead of time, the SMTP session is
       already logged in, and the mail is sent at the scheduled second.

Run
    python app.py              interactive menu
    python app.py --schedule   start the scheduler directly
    python app.py --now        build and send one e-mail immediately

Python 3.9+ recommended. On Windows, if timezone lookup fails run:
    pip install tzdata
"""

import html
import json
import os
import re
import smtplib
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from email.message import EmailMessage

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None

# =============================================================================
# CONFIGURATION  (edit this block)
# =============================================================================

# Your exact place (decimal degrees)
LATITUDE = 10.9990
LONGITUDE = 77.0290
LOCATION_NAME = "Singanallur, Coimbatore"

# Timezone used for the schedule below (IANA name)
TIMEZONE = "Asia/Kolkata"

# Schedule: one or more times per day, "HH:MM" or "HH:MM:SS" (24 hour)
SCHEDULE_TIMES = ["07:00:00"]

# Data is fetched and the mail is composed this many seconds BEFORE the
# scheduled time, so the mail leaves exactly on time.
PREPARE_LEAD_SECONDS = 120

# If the machine was asleep and woke up later than this after the scheduled
# time, that run is skipped instead of sending stale advice.
MISFIRE_GRACE_SECONDS = 300

# Groq (secrets can also come from environment variables)
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "PASTE_YOUR_GROQ_API_KEY")
GROQ_MODEL = os.getenv("GROQ_MODEL", "auto")  # "auto" = best working model

# Gmail SMTP (use a Google App Password, not your normal password)
SENDER_EMAIL = os.getenv("SENDER_EMAIL", "vikash7vikash5@gmail.com")
GMAIL_APP_PASSWORD = os.getenv("GMAIL_APP_PASSWORD", "PASTE_16_CHAR_APP_PASSWORD")
RECEIVER_EMAILS = ["vikash7vikash5@gmail.com"]  # one or many

# =============================================================================
# Constants
# =============================================================================

UA = {"User-Agent": "weather-travel-agent/1.0 (console)"}
OPEN_METEO = "https://api.open-meteo.com/v1/forecast"
OPEN_METEO_AQ = "https://air-quality-api.open-meteo.com/v1/air-quality"
GROQ_BASE = "https://api.groq.com/openai/v1"

PREFERRED_MODELS = [
    "llama-3.3-70b-versatile",
    "openai/gpt-oss-120b",
    "openai/gpt-oss-20b",
    "llama-3.1-8b-instant",
    "qwen/qwen3-32b",
    "meta-llama/llama-4-scout-17b-16e-instruct",
]
NON_CHAT_MARKERS = ("whisper", "guard", "tts", "orpheus", "playai", "safeguard", "compound", "embed")

WMO = {
    0: "Clear sky", 1: "Mainly clear", 2: "Partly cloudy", 3: "Overcast",
    45: "Fog", 48: "Rime fog", 51: "Light drizzle", 53: "Moderate drizzle",
    55: "Dense drizzle", 56: "Freezing drizzle", 57: "Heavy freezing drizzle",
    61: "Slight rain", 63: "Moderate rain", 65: "Heavy rain",
    66: "Freezing rain", 67: "Heavy freezing rain", 71: "Slight snow",
    73: "Moderate snow", 75: "Heavy snow", 77: "Snow grains",
    80: "Slight rain showers", 81: "Moderate rain showers",
    82: "Violent rain showers", 85: "Slight snow showers",
    86: "Heavy snow showers", 95: "Thunderstorm",
    96: "Thunderstorm with hail", 99: "Thunderstorm with heavy hail",
}

EMOJI_RE = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\uFE0F\u200D]")

# =============================================================================
# Small helpers
# =============================================================================


def tz():
    if ZoneInfo is None:
        return None
    try:
        return ZoneInfo(TIMEZONE)
    except Exception:
        return None


def now():
    z = tz()
    return datetime.now(z) if z else datetime.now().astimezone()


def log(msg):
    print(f"[{now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def clean(text):
    """Remove emojis and tidy whitespace."""
    return re.sub(r"\s+", " ", EMOJI_RE.sub("", str(text))).strip()


def http_json(url, params=None, headers=None, data=None, timeout=30):
    if params:
        url = f"{url}?{urllib.parse.urlencode(params)}"
    hdrs = dict(UA)
    if headers:
        hdrs.update(headers)
    body = json.dumps(data).encode() if data is not None else None
    if body is not None:
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=hdrs)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def http_error_text(exc):
    if isinstance(exc, urllib.error.HTTPError):
        try:
            return f"HTTP {exc.code}: {exc.read().decode()[:300]}"
        except Exception:
            return f"HTTP {exc.code}"
    return str(exc)


def placeholder(value):
    return (not value) or value.startswith("PASTE") or "example.com" in value or value.startswith("your.address")


def parse_times(items):
    out = []
    for t in items:
        t = t.strip()
        if not t:
            continue
        parts = t.split(":")
        if len(parts) not in (2, 3):
            raise ValueError(f"Bad time '{t}'")
        h, m = int(parts[0]), int(parts[1])
        s = int(parts[2]) if len(parts) == 3 else 0
        if not (0 <= h < 24 and 0 <= m < 60 and 0 <= s < 60):
            raise ValueError(f"Out of range '{t}'")
        out.append((h, m, s))
    if not out:
        raise ValueError("No schedule times given")
    return sorted(set(out))


def fmt_hms(h, m, s):
    return f"{h:02d}:{m:02d}:{s:02d}"


# =============================================================================
# Weather (Open-Meteo)
# =============================================================================


def aqi_label(v):
    if v is None:
        return "n/a"
    for limit, name in ((50, "Good"), (100, "Moderate"), (150, "Unhealthy for sensitive groups"),
                        (200, "Unhealthy"), (300, "Very unhealthy")):
        if v <= limit:
            return name
    return "Hazardous"


def compass(deg):
    if deg is None:
        return "n/a"
    names = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE", "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"]
    return names[int((deg % 360) / 22.5 + 0.5) % 16]


def fetch_weather():
    params = {
        "latitude": LATITUDE,
        "longitude": LONGITUDE,
        "current": "temperature_2m,relative_humidity_2m,apparent_temperature,is_day,precipitation,"
                   "weather_code,cloud_cover,wind_speed_10m,wind_direction_10m,wind_gusts_10m,pressure_msl",
        "hourly": "temperature_2m,apparent_temperature,precipitation_probability,precipitation,"
                  "weather_code,wind_speed_10m,wind_gusts_10m,visibility,uv_index",
        "daily": "weather_code,temperature_2m_max,temperature_2m_min,sunrise,sunset,uv_index_max,"
                 "precipitation_sum,precipitation_probability_max,wind_speed_10m_max",
        "timezone": "auto",
        "forecast_days": 2,
        "wind_speed_unit": "kmh",
    }
    last = None
    for attempt in range(1, 4):
        try:
            w = http_json(OPEN_METEO, params)
            break
        except Exception as e:
            last = e
            log(f"Open-Meteo attempt {attempt} failed: {http_error_text(e)}")
            time.sleep(2 * attempt)
    else:
        raise RuntimeError(f"Open-Meteo unavailable: {http_error_text(last)}")

    aq = None
    try:
        a = http_json(OPEN_METEO_AQ, {
            "latitude": LATITUDE, "longitude": LONGITUDE,
            "current": "us_aqi,pm2_5,pm10", "timezone": "auto"})
        aq = a.get("current")
    except Exception as e:
        log(f"Air quality unavailable (continuing): {http_error_text(e)}")

    cur = w["current"]
    hr = w["hourly"]
    dl = w["daily"]

    key = cur["time"][:13] + ":00"
    try:
        start = hr["time"].index(key)
    except ValueError:
        start = 0

    rows = []
    for i in range(start, min(start + 13, len(hr["time"])), 2):
        rows.append({
            "time": hr["time"][i][11:16],
            "condition": WMO.get(hr["weather_code"][i], "Unknown"),
            "temp_c": hr["temperature_2m"][i],
            "feels_c": hr["apparent_temperature"][i],
            "rain_prob_pct": hr["precipitation_probability"][i],
            "rain_mm": hr["precipitation"][i],
            "wind_kmh": hr["wind_speed_10m"][i],
            "gust_kmh": hr["wind_gusts_10m"][i],
            "uv": hr["uv_index"][i],
        })

    # statistics over the next 12 hours (hourly resolution)
    end = min(start + 13, len(hr["time"]))
    idx = range(start, end)
    pops = [hr["precipitation_probability"][i] or 0 for i in idx]
    prec = [hr["precipitation"][i] or 0 for i in idx]
    gust = [hr["wind_gusts_10m"][i] or 0 for i in idx]
    uvs = [hr["uv_index"][i] or 0 for i in idx]
    feel = [hr["apparent_temperature"][i] for i in idx]
    vis = [hr["visibility"][i] for i in idx if hr["visibility"][i] is not None]
    first_rain = None
    for i in idx:
        if (hr["precipitation_probability"][i] or 0) >= 50 or (hr["precipitation"][i] or 0) >= 0.2:
            first_rain = hr["time"][i][11:16]
            break
    stats = {
        "max_rain_prob_pct": max(pops),
        "total_rain_mm": round(sum(prec), 1),
        "first_likely_rain_time": first_rain,
        "max_gust_kmh": round(max(gust)),
        "max_uv": round(max(uvs), 1),
        "max_feels_like_c": max(feel),
        "min_feels_like_c": min(feel),
        "min_visibility_m": min(vis) if vis else None,
    }

    daily = {
        "date": dl["time"][0],
        "condition": WMO.get(dl["weather_code"][0], "Unknown"),
        "max_c": dl["temperature_2m_max"][0],
        "min_c": dl["temperature_2m_min"][0],
        "sunrise": dl["sunrise"][0][11:16],
        "sunset": dl["sunset"][0][11:16],
        "uv_max": dl["uv_index_max"][0],
        "rain_sum_mm": dl["precipitation_sum"][0],
        "rain_prob_max_pct": dl["precipitation_probability_max"][0],
        "wind_max_kmh": dl["wind_speed_10m_max"][0],
    }

    current = {
        "time": cur["time"].replace("T", " "),
        "condition": WMO.get(cur["weather_code"], "Unknown"),
        "temp_c": cur["temperature_2m"],
        "feels_c": cur["apparent_temperature"],
        "humidity_pct": cur["relative_humidity_2m"],
        "rain_now_mm": cur["precipitation"],
        "cloud_pct": cur["cloud_cover"],
        "wind_kmh": cur["wind_speed_10m"],
        "wind_dir": compass(cur.get("wind_direction_10m")),
        "gust_kmh": cur["wind_gusts_10m"],
        "pressure_hpa": cur["pressure_msl"],
        "is_day": bool(cur["is_day"]),
    }

    return {
        "location": LOCATION_NAME,
        "latitude": LATITUDE,
        "longitude": LONGITUDE,
        "grid_latitude": w.get("latitude"),
        "grid_longitude": w.get("longitude"),
        "elevation_m": w.get("elevation"),
        "timezone": w.get("timezone"),
        "current": current,
        "next_12h": rows,
        "stats": stats,
        "today": daily,
        "air_quality": ({
            "us_aqi": aq.get("us_aqi"),
            "category": aqi_label(aq.get("us_aqi")),
            "pm2_5": aq.get("pm2_5"),
            "pm10": aq.get("pm10"),
        } if aq else None),
    }


# =============================================================================
# Groq LLM
# =============================================================================


def groq_headers():
    return {"Authorization": f"Bearer {GROQ_API_KEY}"}


def groq_chat(model, messages, json_mode=True, max_tokens=1500, timeout=45):
    payload = {"model": model, "messages": messages, "temperature": 0.3, "max_tokens": max_tokens}
    if json_mode:
        payload["response_format"] = {"type": "json_object"}
    try:
        r = http_json(f"{GROQ_BASE}/chat/completions", headers=groq_headers(), data=payload, timeout=timeout)
    except urllib.error.HTTPError as e:
        if json_mode and e.code == 400:  # model without JSON mode
            return groq_chat(model, messages, json_mode=False, max_tokens=max_tokens, timeout=timeout)
        raise
    return r["choices"][0]["message"]["content"] or ""


def groq_list_models():
    r = http_json(f"{GROQ_BASE}/models", headers=groq_headers(), timeout=20)
    ids = [m["id"] for m in r.get("data", []) if m.get("active", True)]
    return [i for i in ids if not any(k in i.lower() for k in NON_CHAT_MARKERS)]


def groq_ping(model):
    t0 = time.perf_counter()
    try:
        out = groq_chat(model, [{"role": "user", "content": 'Return JSON: {"status":"ok"}'}],
                        json_mode=True, max_tokens=200, timeout=25)
        ok = "ok" in out.lower()
        return ok, f"{(time.perf_counter() - t0):.1f}s", "" if ok else "unexpected reply"
    except Exception as e:
        return False, f"{(time.perf_counter() - t0):.1f}s", http_error_text(e)[:90]


def ordered_candidates():
    available = groq_list_models()
    ordered = [m for m in PREFERRED_MODELS if m in available]
    ordered += [m for m in available if m not in ordered]
    if GROQ_MODEL and GROQ_MODEL.lower() != "auto":
        ordered = [GROQ_MODEL] + [m for m in ordered if m != GROQ_MODEL]
    return ordered


def check_models(test_all=False, limit=6):
    """Return list of working models (best first). Prints a status table."""
    if placeholder(GROQ_API_KEY):
        print("  Groq API key is not configured.")
        return []
    try:
        cands = ordered_candidates()
    except Exception as e:
        print(f"  Could not list Groq models: {http_error_text(e)}")
        return []
    working = []
    print(f"  {'Model':46} {'Status':8} {'Latency':8} Note")
    print("  " + "-" * 78)
    for m in cands[: (len(cands) if test_all else limit)]:
        ok, lat, note = groq_ping(m)
        print(f"  {m:46} {'OK' if ok else 'FAIL':8} {lat:8} {note}")
        if ok:
            working.append(m)
            if not test_all and len(working) >= 2:
                break
    return working


SYSTEM_PROMPT = (
    "You are a precise travel-weather assistant for a person in southern India who may travel by car "
    "or two-wheeler. Use ONLY the supplied data. Do not invent numbers. Be concise and practical. "
    "Never use emojis or decorative symbols. Respond with a single JSON object and nothing else:\n"
    '{"summary": "2-3 sentence plain overview of the next 12 hours",\n'
    ' "advisory": [\n'
    '   {"topic": "Umbrella / rain gear", "recommendation": "short", "reason": "short, cite data"},\n'
    '   {"topic": "Car", "recommendation": "...", "reason": "..."},\n'
    '   {"topic": "Two-wheeler", "recommendation": "...", "reason": "..."},\n'
    '   {"topic": "Clothing", "recommendation": "...", "reason": "..."},\n'
    '   {"topic": "Health and exposure", "recommendation": "...", "reason": "UV, heat, air quality"},\n'
    '   {"topic": "Best travel window", "recommendation": "time range", "reason": "..."},\n'
    '   {"topic": "Cautions", "recommendation": "...", "reason": "wind, visibility, flooding, lightning"}\n'
    " ]}\n"
    "Each recommendation is under 15 words and each reason under 25 words. Units: Celsius, km/h, mm."
)


def rule_based_advice(rep):
    s, c, aq = rep["stats"], rep["current"], rep["air_quality"]
    pop, mm = s["max_rain_prob_pct"], s["total_rain_mm"]
    if pop >= 60 or mm >= 1:
        umb = ("Yes, carry an umbrella or raincoat", f"Rain probability up to {pop}%, about {mm} mm expected.")
    elif pop >= 30:
        umb = ("Carry a compact umbrella", f"Rain probability up to {pop}%.")
    else:
        umb = ("Not needed", f"Rain probability stays at or below {pop}%.")
    heavy = pop >= 70 or mm >= 5
    car = ("Suitable" if not heavy else "Suitable, drive slowly",
           "Wet roads and reduced visibility likely." if heavy else "No significant weather limitation.")
    if heavy or s["max_gust_kmh"] >= 45:
        bike = ("Not advised unless necessary", "Rain or strong gusts reduce grip and stability.")
    elif pop >= 40:
        bike = ("Possible with rain gear", "Showers are possible during the period.")
    else:
        bike = ("Suitable", "Dry and manageable wind conditions.")
    fl = s["max_feels_like_c"]
    cloth = ("Light breathable cotton" if fl < 34 else "Light clothing, hydrate often",
             f"Feels-like temperature reaches {fl} C.")
    health_bits = []
    if s["max_uv"] >= 8:
        health_bits.append(f"UV index up to {s['max_uv']}")
    if aq and aq.get("us_aqi") and aq["us_aqi"] > 100:
        health_bits.append(f"AQI {aq['us_aqi']} ({aq['category']})")
    health = ("Use sunscreen, cap or helmet visor" if health_bits else "No special precautions",
              ", ".join(health_bits) or "UV and air quality are within comfortable limits.")
    best = min(rep["next_12h"], key=lambda r: (r["rain_prob_pct"] or 0))
    window = (f"Around {best['time']}", f"Lowest rain probability ({best['rain_prob_pct']}%) in the next 12 hours.")
    caution = ("Watch for wind gusts" if s["max_gust_kmh"] >= 35 else "None significant",
               f"Maximum gusts {s['max_gust_kmh']} km/h.")
    topics = [("Umbrella / rain gear", umb), ("Car", car), ("Two-wheeler", bike), ("Clothing", cloth),
              ("Health and exposure", health), ("Best travel window", window), ("Cautions", caution)]
    return {
        "summary": (f"Currently {c['condition'].lower()} at {c['temp_c']} C "
                    f"(feels like {c['feels_c']} C). Peak rain probability in the next 12 hours is {pop}%."),
        "advisory": [{"topic": t, "recommendation": r[0], "reason": r[1]} for t, r in topics],
    }


def extract_json(text):
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()
    text = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.M).strip()
    a, b = text.find("{"), text.rfind("}")
    if a == -1 or b == -1:
        raise ValueError("no JSON object in reply")
    return json.loads(text[a:b + 1])


def normalise_advice(obj):
    summary = clean(obj.get("summary", ""))
    adv = []
    for item in obj.get("advisory", []):
        if isinstance(item, dict) and item.get("topic"):
            adv.append({"topic": clean(item["topic"]),
                        "recommendation": clean(item.get("recommendation", "")),
                        "reason": clean(item.get("reason", ""))})
    if not summary or len(adv) < 4:
        raise ValueError("incomplete advisory")
    return {"summary": summary, "advisory": adv}


def generate_advice(rep):
    """Return (advice, model_label). Falls back to rules if no LLM works."""
    if placeholder(GROQ_API_KEY):
        log("Groq key not configured - using rule based advice.")
        return rule_based_advice(rep), "Rule based (Groq not configured)"
    try:
        cands = ordered_candidates()
    except Exception as e:
        log(f"Could not list Groq models: {http_error_text(e)}")
        return rule_based_advice(rep), "Rule based (Groq unreachable)"

    user_msg = "Weather data (JSON):\n" + json.dumps(rep, separators=(",", ":"))
    msgs = [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": user_msg}]
    tried = 0
    for m in cands:
        if tried >= 4:
            break
        tried += 1
        try:
            log(f"Asking Groq model: {m}")
            out = groq_chat(m, msgs)
            return normalise_advice(extract_json(out)), m
        except Exception as e:
            log(f"Model {m} failed: {http_error_text(e)[:160]}")
    log("All attempted models failed - using rule based advice.")
    return rule_based_advice(rep), "Rule based (LLM unavailable)"


# =============================================================================
# E-mail composition
# =============================================================================

CSS_TABLE = "border-collapse:collapse;width:100%;font-family:Arial,Helvetica,sans-serif;font-size:13px;color:#222222;"
CSS_TH = "background-color:#f2f2f2;border:1px solid #d0d0d0;padding:7px 9px;text-align:left;font-weight:bold;"
CSS_TD = "border:1px solid #d0d0d0;padding:7px 9px;vertical-align:top;"
CSS_H = "font-family:Arial,Helvetica,sans-serif;font-size:14px;color:#222222;margin:22px 0 8px 0;font-weight:bold;"


def esc(v):
    return html.escape("n/a" if v is None else str(v))


def h_table(headers, rows, first_col_bold=False):
    out = [f'<table role="presentation" cellspacing="0" cellpadding="0" style="{CSS_TABLE}">']
    if headers:
        out.append("<tr>" + "".join(f'<th style="{CSS_TH}">{esc(h)}</th>' for h in headers) + "</tr>")
    for r in rows:
        cells = []
        for i, c in enumerate(r):
            weight = "font-weight:bold;background-color:#fafafa;" if (first_col_bold and i == 0) else ""
            cells.append(f'<td style="{CSS_TD}{weight}">{esc(c)}</td>')
        out.append("<tr>" + "".join(cells) + "</tr>")
    out.append("</table>")
    return "\n".join(out)


def build_email(rep, advice, model_label, generated):
    c, s, d, aq = rep["current"], rep["stats"], rep["today"], rep["air_quality"]
    rain_first = s["first_likely_rain_time"] or "None expected"
    subject = f"Weather and Travel Advisory - {rep['location']} - {generated.strftime('%d %b %Y, %H:%M')}"

    cur_rows = [
        ("Condition", c["condition"]),
        ("Temperature", f"{c['temp_c']} C (feels like {c['feels_c']} C)"),
        ("Humidity", f"{c['humidity_pct']} %"),
        ("Wind", f"{c['wind_kmh']} km/h from {c['wind_dir']} (gusts {c['gust_kmh']} km/h)"),
        ("Cloud cover", f"{c['cloud_pct']} %"),
        ("Rain right now", f"{c['rain_now_mm']} mm"),
        ("Pressure", f"{c['pressure_hpa']} hPa"),
    ]
    if aq:
        cur_rows.append(("Air quality (US AQI)", f"{aq['us_aqi']} - {aq['category']} (PM2.5 {aq['pm2_5']})"))

    hour_rows = [(r["time"], r["condition"], f"{r['temp_c']} / {r['feels_c']}",
                  f"{r['rain_prob_pct']} %", f"{r['rain_mm']} mm",
                  f"{r['wind_kmh']} / {r['gust_kmh']}", r["uv"]) for r in rep["next_12h"]]
    hour_head = ["Time", "Condition", "Temp / Feels (C)", "Rain chance", "Rain", "Wind / Gust (km/h)", "UV"]

    day_rows = [
        ("Outlook", d["condition"]),
        ("Temperature range", f"{d['min_c']} C to {d['max_c']} C"),
        ("Rain", f"{d['rain_sum_mm']} mm total, up to {d['rain_prob_max_pct']} % chance"),
        ("Maximum wind", f"{d['wind_max_kmh']} km/h"),
        ("UV index (maximum)", d["uv_max"]),
        ("Sunrise / Sunset", f"{d['sunrise']} / {d['sunset']}"),
    ]
    sum_rows = [
        ("Peak rain chance (12 h)", f"{s['max_rain_prob_pct']} %"),
        ("Expected rain (12 h)", f"{s['total_rain_mm']} mm"),
        ("First likely rain", rain_first),
        ("Maximum gust (12 h)", f"{s['max_gust_kmh']} km/h"),
    ]
    adv_rows = [(a["topic"], a["recommendation"], a["reason"]) for a in advice["advisory"]]

    body = f"""<!DOCTYPE html>
<html><body style="margin:0;padding:0;background-color:#ffffff;">
<table role="presentation" width="100%" cellspacing="0" cellpadding="0"><tr><td align="center" style="padding:20px;">
<div style="max-width:680px;text-align:left;font-family:Arial,Helvetica,sans-serif;color:#222222;">
<div style="font-size:18px;font-weight:bold;border-bottom:2px solid #444444;padding-bottom:8px;">Weather and Travel Advisory</div>
<div style="font-size:12px;color:#555555;padding:8px 0 4px 0;">
{esc(rep['location'])} ({rep['latitude']:.4f}, {rep['longitude']:.4f}) &nbsp;|&nbsp; Generated {esc(generated.strftime('%A, %d %B %Y, %H:%M'))}
</div>
<div style="{CSS_H}">Overview</div>
<div style="font-size:13px;line-height:1.5;">{esc(advice['summary'])}</div>
<div style="{CSS_H}">Travel guidance</div>
{h_table(['Topic', 'Recommendation', 'Reason'], adv_rows, first_col_bold=True)}
<div style="{CSS_H}">Next 12 hours at a glance</div>
{h_table(None, sum_rows, first_col_bold=True)}
<div style="{CSS_H}">Hourly outlook</div>
{h_table(hour_head, hour_rows)}
<div style="{CSS_H}">Current conditions (observed {esc(c['time'])})</div>
{h_table(None, cur_rows, first_col_bold=True)}
<div style="{CSS_H}">Today</div>
{h_table(None, day_rows, first_col_bold=True)}
<div style="font-size:11px;color:#777777;border-top:1px solid #d0d0d0;margin-top:22px;padding-top:8px;line-height:1.5;">
Data source: Open-Meteo (model grid point {esc(rep['grid_latitude'])}, {esc(rep['grid_longitude'])}, elevation {esc(rep['elevation_m'])} m).
Guidance generated by: {esc(model_label)}. This is an automated message.
</div>
</div></td></tr></table></body></html>"""

    # plain text alternative
    def kv(rows):
        w = max(len(str(k)) for k, _ in rows)
        return "\n".join(f"  {str(k):<{w}} : {v}" for k, v in rows)

    text = [
        "WEATHER AND TRAVEL ADVISORY",
        f"{rep['location']} ({rep['latitude']:.4f}, {rep['longitude']:.4f})",
        f"Generated {generated.strftime('%A, %d %B %Y, %H:%M')}",
        "", "OVERVIEW", "  " + advice["summary"], "", "TRAVEL GUIDANCE",
    ]
    for a in advice["advisory"]:
        text.append(f"  {a['topic']}: {a['recommendation']}")
        text.append(f"      {a['reason']}")
    text += ["", "NEXT 12 HOURS", kv(sum_rows), "", "HOURLY OUTLOOK"]
    for r in hour_rows:
        text.append("  " + " | ".join(str(x) for x in r))
    text += ["", "CURRENT CONDITIONS", kv(cur_rows), "", "TODAY", kv(day_rows), "",
             f"Source: Open-Meteo. Guidance: {model_label}."]
    return subject, "\n".join(text), body


def make_message(subject, text, html_body):
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = SENDER_EMAIL
    msg["To"] = ", ".join(RECEIVER_EMAILS)
    msg.set_content(text)
    msg.add_alternative(html_body, subtype="html")
    return msg


# =============================================================================
# SMTP
# =============================================================================


class Mailer:
    """Keeps a logged-in Gmail SMTP session ready so sending is instant."""

    def __init__(self):
        self.conn = None

    def connect(self):
        self.close()
        ctx = ssl.create_default_context()
        c = smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ctx, timeout=30)
        c.login(SENDER_EMAIL, GMAIL_APP_PASSWORD.replace(" ", ""))
        self.conn = c

    def send(self, msg):
        last = None
        for attempt in range(1, 4):
            try:
                if self.conn is None:
                    self.connect()
                self.conn.send_message(msg, from_addr=SENDER_EMAIL, to_addrs=RECEIVER_EMAILS)
                return
            except smtplib.SMTPAuthenticationError as e:
                raise RuntimeError("Gmail rejected the login. Use a Google App Password "
                                   "(2-Step Verification must be on).") from e
            except Exception as e:
                last = e
                log(f"SMTP attempt {attempt} failed: {e}")
                self.close()
                time.sleep(2 * attempt)
        raise RuntimeError(f"Could not send e-mail: {last}")

    def close(self):
        if self.conn is not None:
            try:
                self.conn.quit()
            except Exception:
                pass
            self.conn = None


# =============================================================================
# Pipeline
# =============================================================================


def config_problems(need_llm=True, need_mail=True):
    p = []
    if need_llm and placeholder(GROQ_API_KEY):
        p.append("GROQ_API_KEY is not set (rule based advice will be used)")
    if need_mail:
        if placeholder(SENDER_EMAIL):
            p.append("SENDER_EMAIL is not set")
        if placeholder(GMAIL_APP_PASSWORD):
            p.append("GMAIL_APP_PASSWORD is not set")
        if not RECEIVER_EMAILS or any(placeholder(r) for r in RECEIVER_EMAILS):
            p.append("RECEIVER_EMAILS is not set")
    return p


def prepare():
    """Fetch data, get advice, compose message. Returns (message, rep, advice, model)."""
    log("Fetching weather from Open-Meteo ...")
    rep = fetch_weather()
    log("Weather received. Generating travel guidance ...")
    advice, model = generate_advice(rep)
    log(f"Guidance ready ({model}).")
    subject, text, html_body = build_email(rep, advice, model, now())
    return make_message(subject, text, html_body), rep, advice, model, text


def preview(text):
    print("\n" + "=" * 78)
    print(text)
    print("=" * 78 + "\n")


def run_once(send=True, show=True):
    msg, rep, advice, model, text = prepare()
    if show:
        preview(text)
    if send:
        problems = config_problems(need_llm=False)
        if problems:
            print("  Cannot send: " + "; ".join(problems))
            return
        m = Mailer()
        try:
            log("Sending e-mail ...")
            m.send(msg)
            log(f"E-mail sent to {', '.join(RECEIVER_EMAILS)}")
        finally:
            m.close()


# =============================================================================
# Precise scheduler
# =============================================================================


def next_run(after, times):
    for h, m, s in times:
        cand = after.replace(hour=h, minute=m, second=s, microsecond=0)
        if cand > after:
            return cand
    h, m, s = times[0]
    return (after + timedelta(days=1)).replace(hour=h, minute=m, second=s, microsecond=0)


def wait_until(target, label):
    """Sleep on the wall clock with a live countdown; returns at the target instant."""
    last_shown = -1
    while True:
        rem = (target - now()).total_seconds()
        if rem <= 0:
            break
        whole = int(rem)
        if whole != last_shown:
            last_shown = whole
            hh, rr = divmod(whole, 3600)
            mm, ss = divmod(rr, 60)
            print(f"\r  {label}: {hh:02d}:{mm:02d}:{ss:02d}   (Ctrl+C to stop)", end="", flush=True)
        time.sleep(min(rem, 0.25))
    print("\r" + " " * 70 + "\r", end="", flush=True)


def scheduler(times):
    problems = config_problems()
    if problems:
        print("\n  Configuration notes:")
        for p in problems:
            print("   - " + p)
        if any("SENDER" in p or "GMAIL" in p or "RECEIVER" in p for p in problems):
            print("  Fix the mail settings in the CONFIG block and try again.\n")
            return
    print("\n  Scheduler started. Daily times: " + ", ".join(fmt_hms(*t) for t in times)
          + f"  ({TIMEZONE})")
    mailer = Mailer()
    try:
        while True:
            target = next_run(now(), times)
            log(f"Next e-mail at {target.strftime('%Y-%m-%d %H:%M:%S %Z')}")
            prep_at = target - timedelta(seconds=PREPARE_LEAD_SECONDS)
            if prep_at > now():
                wait_until(prep_at, "Preparing data in")

            msg = None
            try:
                msg, *_ = prepare()
                log("Opening Gmail session ...")
                mailer.connect()
                log("Gmail session ready. Waiting for the exact time.")
            except Exception as e:
                log(f"Preparation problem: {e}")

            wait_until(target, "Sending in")
            late = (now() - target).total_seconds()
            if late > MISFIRE_GRACE_SECONDS:
                log(f"Missed the slot by {late:.0f}s (machine asleep?). Skipping this run.")
                mailer.close()
                continue

            if msg is None:  # preparation failed earlier, try once more right now
                try:
                    msg, *_ = prepare()
                except Exception as e:
                    log(f"Could not build the report: {e}")
                    continue
            try:
                mailer.send(msg)
                log(f"E-mail sent at {now().strftime('%H:%M:%S.%f')[:-3]} (scheduled {target.strftime('%H:%M:%S')})")
            except Exception as e:
                log(f"SEND FAILED: {e}")
            finally:
                mailer.close()
            time.sleep(1.2)  # make sure the next target is strictly in the future
    except KeyboardInterrupt:
        mailer.close()
        print("\n  Scheduler stopped.\n")


# =============================================================================
# Console UI
# =============================================================================

BANNER = """
==============================================================================
  WEATHER TRAVEL AGENT
==============================================================================
"""


def show_status(times):
    print(f"  Location   : {LOCATION_NAME} ({LATITUDE:.4f}, {LONGITUDE:.4f})")
    print(f"  Schedule   : {', '.join(fmt_hms(*t) for t in times)} ({TIMEZONE}), "
          f"prepare {PREPARE_LEAD_SECONDS}s ahead")
    print(f"  Sender     : {SENDER_EMAIL}")
    print(f"  Receiver(s): {', '.join(RECEIVER_EMAILS)}")
    print(f"  LLM model  : {GROQ_MODEL}")
    print(f"  Local time : {now().strftime('%Y-%m-%d %H:%M:%S %Z')}")


def menu():
    global RECEIVER_EMAILS
    try:
        times = parse_times(SCHEDULE_TIMES)
    except ValueError as e:
        print(f"Invalid SCHEDULE_TIMES: {e}")
        return
    print(BANNER)
    while True:
        show_status(times)
        print("""
  1  Start scheduler (send e-mail at the scheduled time)
  2  Preview report now (no e-mail)
  3  Send report now
  4  Check Groq models
  5  Send test e-mail (SMTP check)
  6  Change schedule times
  7  Change receiver e-mail(s)
  0  Exit
""")
        try:
            choice = input("  Select option: ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n  Bye.")
            return
        try:
            if choice == "1":
                scheduler(times)
            elif choice == "2":
                run_once(send=False)
            elif choice == "3":
                run_once(send=True)
            elif choice == "4":
                print()
                w = check_models(test_all=True)
                print(f"\n  Working models: {', '.join(w) if w else 'none'}\n")
            elif choice == "5":
                problems = config_problems(need_llm=False)
                if problems:
                    print("  " + "; ".join(problems))
                else:
                    msg = make_message("Weather agent - SMTP test",
                                       "SMTP configuration works.",
                                       "<p style='font-family:Arial,sans-serif;font-size:13px'>SMTP configuration works.</p>")
                    m = Mailer()
                    try:
                        m.send(msg)
                        log("Test e-mail sent.")
                    finally:
                        m.close()
            elif choice == "6":
                raw = input("  Enter times (HH:MM or HH:MM:SS, comma separated): ")
                times = parse_times(raw.split(","))
                print("  Schedule updated for this session. Edit SCHEDULE_TIMES to make it permanent.")
            elif choice == "7":
                raw = input("  Enter receiver address(es), comma separated: ")
                new = [x.strip() for x in raw.split(",") if "@" in x]
                if new:
                    RECEIVER_EMAILS = new
                    print("  Receivers updated for this session.")
                else:
                    print("  No valid address entered.")
            elif choice == "0":
                print("  Bye.")
                return
            else:
                print("  Please choose one of the listed options.")
        except KeyboardInterrupt:
            print("\n  Cancelled.")
        except Exception as e:
            print(f"  Error: {e}")
        print()


def main():
    args = sys.argv[1:]
    if "--now" in args:
        run_once(send=True)
    elif "--schedule" in args:
        scheduler(parse_times(SCHEDULE_TIMES))
    else:
        menu()


if __name__ == "__main__":
    main()
