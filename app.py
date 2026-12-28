import os
import math
import json
import logging
import hashlib
import statistics
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from typing import Any, Dict, List, Optional, Tuple

# Vercel WSGI entrypoint: a module-level Flask instance named exactly `app`.
from flask import Flask, request, jsonify

app = Flask(__name__)
__all__ = ["app"]

VERSION = "9.2.0"
ENGINE_NAME = "Gold Analysis Engine"
SYMBOL = "XAU/USD"
TIMEFRAMES = ["15min", "1h", "4h", "1day", "1week", "1month"]
TF_SECONDS = {
    "15min": 900, "1h": 3600, "4h": 14400,
    "1day": 86400, "1week": 604800, "1month": 2678400
}
MAX_CANDLES = 300
MIN_COMPLETE_CANDLES = int(os.getenv("MIN_COMPLETE_CANDLES", "25"))
if not 1 <= MIN_COMPLETE_CANDLES <= MAX_CANDLES:
    raise ValueError("MIN_COMPLETE_CANDLES must be between 1 and MAX_CANDLES")
PREFERRED_COMPLETE_CANDLES = 30
FUTURE_TOLERANCE_SECONDS = 60
LIVE_QUOTE_REQUIRED = False
LIVE_QUOTE_MAX_AGE_SECONDS = int(os.getenv("LIVE_QUOTE_MAX_AGE_SECONDS", "180"))
if LIVE_QUOTE_MAX_AGE_SECONDS < 1:
    raise ValueError("LIVE_QUOTE_MAX_AGE_SECONDS must be positive")
CANDLE_TIMESTAMP_TYPE = os.getenv("CANDLE_TIMESTAMP_TYPE", "open").strip().lower()
if CANDLE_TIMESTAMP_TYPE not in {"open", "close"}:
    raise ValueError("CANDLE_TIMESTAMP_TYPE must be 'open' or 'close'")

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
logger = logging.getLogger("gold_analysis_engine")


# ---------------------------------------------------------------------------
# Safe input normalization
# ---------------------------------------------------------------------------

def parse_time(value: Any, source_timezone: Optional[str] = None) -> datetime:
    if isinstance(value, bool):
        raise ValueError("invalid_timestamp")
    if isinstance(value, (int, float)):
        stamp = float(value)
        if not math.isfinite(stamp):
            raise ValueError("invalid_timestamp")
        if abs(stamp) > 1e12:
            stamp /= 1000.0
        return datetime.fromtimestamp(stamp, tz=timezone.utc)
    if not isinstance(value, str) or not value.strip():
        raise ValueError("missing_or_invalid_timestamp")
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        dt = None
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
            try:
                dt = datetime.strptime(raw, fmt)
                break
            except ValueError:
                continue
        if dt is None:
            raise ValueError("unparseable_timestamp")
    if dt.tzinfo is None:
        if not source_timezone:
            raise ValueError("timezone_required_for_naive_timestamp")
        try:
            source_tz = ZoneInfo(source_timezone)
        except ZoneInfoNotFoundError as exc:
            raise ValueError(f"unknown_source_timezone:{source_timezone}") from exc
        dt = dt.replace(tzinfo=source_tz)
    return dt.astimezone(timezone.utc)


def number(value: Any, field: str) -> float:
    if isinstance(value, bool):
        raise ValueError("invalid_" + field)
    try:
        result = float(value)
    except (TypeError, ValueError):
        raise ValueError("invalid_" + field)
    if not math.isfinite(result):
        raise ValueError("non_finite_" + field)
    return result


def extract_candles(value: Any) -> Optional[List[dict]]:
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        for key in ("candles", "data", "items", "records", "values", "prices"):
            candidate = value.get(key)
            if isinstance(candidate, list):
                return candidate
        for key in ("result", "output", "body", "response"):
            if key in value:
                found = extract_candles(value[key])
                if found is not None:
                    return found
    return None


def unwrap_payload(payload: Any) -> Any:
    if isinstance(payload, list) and len(payload) == 1 and isinstance(payload[0], dict):
        payload = payload[0].get("json", payload[0])
    candidate = payload
    for _ in range(6):
        if isinstance(candidate, dict):
            if isinstance(candidate.get("timeframes"), dict):
                return candidate["timeframes"]
            if any(tf in candidate for tf in TIMEFRAMES):
                return candidate
            nested = None
            for key in ("json", "data", "body", "result", "output", "response"):
                if isinstance(candidate.get(key), (dict, list)):
                    nested = candidate[key]
                    break
            if nested is None:
                break
            candidate = nested
        elif isinstance(candidate, list) and len(candidate) == 1 and isinstance(candidate[0], dict):
            candidate = candidate[0].get("json", candidate[0])
        else:
            break
    return candidate


DEFAULT_SOURCE_TIMEZONES = {
    "15min": "UTC", "1h": "UTC", "4h": "UTC",
    "1day": "Australia/Sydney", "1week": "Australia/Sydney",
    "1month": "Australia/Sydney",
}


def find_source_timezone(payload: Any, timeframe: str,
                         timeframe_payload: Any = None) -> Optional[str]:
    tf_env = os.getenv("SOURCE_TIMEZONE_" + timeframe.upper(), "").strip()
    if tf_env:
        zone = tf_env
    else:
        mapping_raw = os.getenv("SOURCE_TIMEZONE_BY_TIMEFRAME", "").strip()
        mapping = {}
        if mapping_raw:
            try:
                mapping = json.loads(mapping_raw)
            except json.JSONDecodeError as exc:
                raise ValueError("invalid_SOURCE_TIMEZONE_BY_TIMEFRAME_JSON") from exc
            if not isinstance(mapping, dict):
                raise ValueError("SOURCE_TIMEZONE_BY_TIMEFRAME_must_be_object")
        zone = str(mapping.get(timeframe, "")).strip()
        if not zone and isinstance(timeframe_payload, (dict, list)):
            keys = {"source_timezone", "exchange_timezone", "timezone", "tz"}
            found = []

            def walk(obj: Any, depth: int = 0) -> None:
                if depth > 5:
                    return
                if isinstance(obj, dict):
                    for key, value in obj.items():
                        if str(key).lower() in keys and isinstance(value, str) and value.strip():
                            found.append(value.strip())
                        elif isinstance(value, (dict, list)):
                            walk(value, depth + 1)
                elif isinstance(obj, list):
                    for item in obj[:5]:
                        walk(item, depth + 1)

            walk(timeframe_payload)
            unique = list(dict.fromkeys(found))
            if len(unique) > 1:
                raise ValueError(f"{timeframe}:conflicting_source_timezones:" + ",".join(unique))
            zone = unique[0] if unique else ""
        if not zone:
            zone = os.getenv("SOURCE_TIMEZONE", "").strip()
        if not zone:
            zone = DEFAULT_SOURCE_TIMEZONES.get(timeframe, "")
    if not zone:
        return None
    if zone.lower() in {"exchange_local", "local", "server_local"}:
        raise ValueError("source_timezone_must_be_an_iana_timezone_not_a_convention_label")
    try:
        ZoneInfo(zone)
    except ZoneInfoNotFoundError as exc:
        raise ValueError(f"unknown_source_timezone:{zone}") from exc
    return zone


def _month_after(dt: datetime) -> datetime:
    year = dt.year + (1 if dt.month == 12 else 0)
    month = 1 if dt.month == 12 else dt.month + 1
    import calendar
    day = min(dt.day, calendar.monthrange(year, month)[1])
    return dt.replace(year=year, month=month, day=day)


def candle_end_time(candle_dt: datetime, timeframe: str) -> datetime:
    if CANDLE_TIMESTAMP_TYPE == "close":
        return candle_dt
    if timeframe == "1month":
        return _month_after(candle_dt)
    from datetime import timedelta
    return candle_dt + timedelta(seconds=TF_SECONDS[timeframe])


def extract_live_quote(payload: Any, now: Optional[datetime] = None) -> dict:
    now = now or datetime.now(timezone.utc)
    candidates = []
    quote_keys = {"live_quote", "quote", "current_quote", "realtime_quote"}

    def walk(obj: Any, depth: int = 0) -> None:
        if depth > 6:
            return
        if isinstance(obj, list):
            for item in obj[:10]:
                walk(item, depth + 1)
        elif isinstance(obj, dict):
            for key, value in obj.items():
                if str(key).lower() in quote_keys:
                    candidates.append(value)
                elif isinstance(value, (dict, list)):
                    walk(value, depth + 1)

    walk(payload)
    if not candidates and isinstance(payload, dict) and "live_price" in payload:
        candidates.append({
            "price": payload.get("live_price"),
            "timestamp": payload.get("live_price_timestamp")
        })
    if not candidates:
        return {"valid": False, "price": None, "timestamp": None,
                "age_seconds": None, "reason": "LIVE_QUOTE_MISSING"}

    raw = candidates[0]
    if isinstance(raw, list) and raw and isinstance(raw[0], dict):
        raw = raw[0]
    if not isinstance(raw, dict):
        return {"valid": False, "price": None, "timestamp": None,
                "age_seconds": None, "reason": "LIVE_QUOTE_MUST_INCLUDE_PRICE_AND_TIMESTAMP"}

    raw_price = raw.get("price", raw.get("value", raw.get("close")))
    raw_time = raw.get("timestamp", raw.get("datetime", raw.get("time", raw.get("updated_at"))))
    try:
        price = number(raw_price, "live_quote_price")
        if price <= 0:
            raise ValueError("non_positive_live_quote_price")
        quote_dt = parse_time(raw_time, None)
        age = (now - quote_dt).total_seconds()
        if age < -FUTURE_TOLERANCE_SECONDS:
            return {"valid": False, "price": price, "timestamp": quote_dt.isoformat(),
                    "age_seconds": round(age, 1), "reason": "LIVE_QUOTE_TIMESTAMP_IN_FUTURE"}
        if age > LIVE_QUOTE_MAX_AGE_SECONDS:
            return {"valid": False, "price": price, "timestamp": quote_dt.isoformat(),
                    "age_seconds": round(age, 1), "reason": "LIVE_QUOTE_STALE"}
        return {"valid": True, "price": price, "timestamp": quote_dt.isoformat(),
                "age_seconds": round(max(0.0, age), 1), "reason": None}
    except (ValueError, TypeError, OverflowError) as exc:
        return {"valid": False, "price": None, "timestamp": None,
                "age_seconds": None, "reason": str(exc)}


def normalize_payload(payload: Any) -> Tuple[Dict[str, List[dict]], List[str], List[str], Dict[str, dict]]:
    errors: List[str] = []
    notes: List[str] = []
    diagnostics: Dict[str, dict] = {}
    now = datetime.now(timezone.utc)
    now_ts = now.timestamp()
    raw_frames = unwrap_payload(payload)
    if not isinstance(raw_frames, dict):
        return {}, ["timeframes_must_be_object"], notes, diagnostics

    frames: Dict[str, List[dict]] = {}
    for tf in TIMEFRAMES:
        raw = raw_frames.get(tf)
        if raw is None:
            errors.append(f"{tf}:missing_timeframe")
            diagnostics[tf] = {"input_count": 0, "parsed_count": 0, "complete_count": 0,
                               "incomplete_count": 0, "invalid_count": 0, "duplicate_count": 0}
            continue
        rows = extract_candles(raw)
        if rows is None:
            errors.append(f"{tf}:candles_must_be_array")
            diagnostics[tf] = {"input_count": 0, "parsed_count": 0, "complete_count": 0,
                               "incomplete_count": 0, "invalid_count": 0, "duplicate_count": 0}
            continue

        try:
            source_timezone = find_source_timezone(payload, tf, raw)
            if source_timezone:
                notes.append(f"{tf}:naive_timestamps_interpreted_in_timezone:{source_timezone}")
            else:
                notes.append(f"{tf}:timezone_not_assumed:naive_timestamps_will_be_rejected")
        except (ValueError, ZoneInfoNotFoundError) as exc:
            errors.append(f"{tf}:{str(exc)}")
            frames[tf] = []
            diagnostics[tf] = {"input_count": len(rows), "parsed_count": 0, "complete_count": 0,
                               "incomplete_count": 0, "invalid_count": len(rows), "duplicate_count": 0,
                               "source_timezone": None}
            continue

        input_count = len(rows)
        parsed: List[dict] = []
        invalid_count = 0
        future_count = 0
        for idx, row in enumerate(rows):
            try:
                if not isinstance(row, dict):
                    raise ValueError("candle_must_be_object")
                raw_dt = row.get("datetime", row.get("timestamp", row.get("time", row.get("date"))))
                dt = parse_time(raw_dt, source_timezone)
                o = number(row.get("open"), "open")
                h = number(row.get("high"), "high")
                lo = number(row.get("low"), "low")
                c = number(row.get("close"), "close")
                if min(o, h, lo, c) <= 0:
                    raise ValueError("non_positive_ohlc")
                if h < max(o, c, lo) or lo > min(o, c, h):
                    raise ValueError("inconsistent_ohlc")
                vol = row.get("volume")
                if vol is not None:
                    vol = number(vol, "volume")
                    if vol < 0:
                        raise ValueError("negative_volume")
                incomplete = row.get("is_incomplete", row.get("incomplete", False))
                if not isinstance(incomplete, bool):
                    raise ValueError("invalid_is_incomplete")
                if dt.timestamp() > now_ts + FUTURE_TOLERANCE_SECONDS:
                    future_count += 1
                    errors.append(f"{tf}[{idx}]:future_timestamp_by_{int(dt.timestamp() - now_ts)}_seconds")
                end_dt = candle_end_time(dt, tf)
                time_incomplete = end_dt.timestamp() > now_ts + FUTURE_TOLERANCE_SECONDS
                parsed.append({
                    "datetime": dt.isoformat(), "_ts": dt.timestamp(),
                    "open": o, "high": h, "low": lo, "close": c,
                    "volume": vol, "is_incomplete": bool(incomplete or time_incomplete)
                })
            except Exception as exc:
                invalid_count += 1
                errors.append(f"{tf}[{idx}]:{str(exc)}")

        parsed.sort(key=lambda x: x["_ts"])
        seen = set()
        unique = []
        duplicate_count = 0
        for candle in parsed:
            ts = candle["_ts"]
            if ts in seen:
                duplicate_count += 1
                errors.append(f"{tf}:duplicate_timestamp:{candle['datetime']}")
                continue
            seen.add(ts)
            unique.append(candle)

        if len(unique) > MAX_CANDLES:
            unique = unique[-MAX_CANDLES:]
            notes.append(f"{tf}:trimmed_to_latest_{MAX_CANDLES}_chronological_candles")

        complete = [x for x in unique if not x["is_incomplete"]]
        incomplete_count = len(unique) - len(complete)
        diagnostics[tf] = {
            "input_count": input_count,
            "parsed_count": len(parsed),
            "complete_count": len(complete),
            "incomplete_count": incomplete_count,
            "invalid_count": invalid_count,
            "duplicate_count": duplicate_count,
            "future_timestamp_count": future_count,
            "timestamp_type": CANDLE_TIMESTAMP_TYPE,
            "source_timezone": source_timezone
        }
        if len(complete) < MIN_COMPLETE_CANDLES:
            errors.append(f"{tf}:insufficient_complete_candles:{len(complete)}<{MIN_COMPLETE_CANDLES}")
        elif len(complete) < PREFERRED_COMPLETE_CANDLES:
            notes.append(f"{tf}:degraded_candle_count:{len(complete)}<{PREFERRED_COMPLETE_CANDLES}")
        frames[tf] = complete

    return frames, errors, notes, diagnostics


# ---------------------------------------------------------------------------
# Data quality
# ---------------------------------------------------------------------------

def data_quality_report(frames: Dict[str, List[dict]], errors: List[str],
                        notes: List[str], diagnostics: Optional[Dict[str, dict]] = None,
                        now: Optional[datetime] = None) -> dict:
    now = now or datetime.now(timezone.utc)
    now_ts = now.timestamp()
    diagnostics = diagnostics or {}
    report, warnings, blockers = {}, [], []
    degraded = False
    for tf in TIMEFRAMES:
        candles = frames.get(tf, [])
        latest = candles[-1] if candles else None
        counts = diagnostics.get(tf, {})
        if latest:
            latest_dt = datetime.fromtimestamp(latest["_ts"], tz=timezone.utc)
            end_dt = candle_end_time(latest_dt, tf)
            future = latest["_ts"] - now_ts
            age_after_close = max(0.0, now_ts - end_dt.timestamp())
            if future > FUTURE_TOLERANCE_SECONDS:
                blockers.append(f"{tf}:future_timestamp_by_{int(future)}_seconds")
            stale_limit = max(TF_SECONDS[tf] * 2.5, 45 * 86400 if tf == "1month" else 0)
            caution_limit = max(TF_SECONDS[tf] * 1.25, 21 * 86400 if tf == "1month" else 0)
            freshness_status = ("STALE" if age_after_close > stale_limit else
                                "AGING" if age_after_close > caution_limit else "FRESH")
            if freshness_status == "STALE":
                warnings.append(f"{tf}:latest_completed_candle_is_stale")
            elif freshness_status == "AGING":
                warnings.append(f"{tf}:latest_completed_candle_is_aging")
            if len(candles) < PREFERRED_COMPLETE_CANDLES:
                degraded = True
                warnings.append(f"{tf}:below_preferred_candle_count:{len(candles)}<{PREFERRED_COMPLETE_CANDLES}")
            report[tf] = {
                **counts,
                "complete_count": len(candles),
                "latest_datetime": latest["datetime"],
                "latest_close": round(latest["close"], 5),
                "timestamp_assumption": f"candle_{CANDLE_TIMESTAMP_TYPE}_time; explicit offset/epoch or configured IANA timezone required",
                "future_seconds": round(max(0.0, future), 1),
                "age_after_candle_close_seconds": round(age_after_close, 1),
                "freshness_status": freshness_status,
                "freshness_limit_seconds": round(stale_limit, 1)
            }
        else:
            report[tf] = {**counts, "complete_count": 0, "latest_datetime": None,
                          "latest_close": None, "future_seconds": None,
                          "age_after_candle_close_seconds": None}
            if tf == "15min":
                blockers.append(f"{tf}:no_usable_candles")
            else:
                warnings.append(f"{tf}:no_usable_candles_excluded_from_analysis")
                degraded = True

    primary_count = len(frames.get("15min", []))
    if primary_count < MIN_COMPLETE_CANDLES:
        blockers.append(f"15min:insufficient_primary_candles:{primary_count}<{MIN_COMPLETE_CANDLES}")
    for tf in TIMEFRAMES:
        count = len(frames.get(tf, []))
        if count < MIN_COMPLETE_CANDLES and tf != "15min":
            warnings.append(f"{tf}:excluded_from_analysis_insufficient_candles:{count}<{MIN_COMPLETE_CANDLES}")
            degraded = True
    for err in errors:
        warnings.append("input_issue_reviewed:" + err)
        degraded = True
    valid = primary_count >= MIN_COMPLETE_CANDLES
    status = "INVALID" if not valid else "DEGRADED" if degraded or warnings else "VALID"
    available = [tf for tf in TIMEFRAMES if len(frames.get(tf, [])) >= MIN_COMPLETE_CANDLES]
    return {
        "status": status,
        "analysis_blocked": not valid,
        "max_candles_per_timeframe": MAX_CANDLES,
        "minimum_complete_candles": MIN_COMPLETE_CANDLES,
        "preferred_complete_candles": PREFERRED_COMPLETE_CANDLES,
        "source_timezones_by_timeframe": {tf: diagnostics.get(tf, {}).get("source_timezone") for tf in TIMEFRAMES},
        "candle_timestamp_type": CANDLE_TIMESTAMP_TYPE,
        "live_quote_required": LIVE_QUOTE_REQUIRED,
        "live_quote_max_age_seconds": LIVE_QUOTE_MAX_AGE_SECONDS,
        "timeframes": report,
        "available_timeframes": available,
        "excluded_timeframes": [tf for tf in TIMEFRAMES if tf not in available],
        "errors": errors,
        "warnings": list(dict.fromkeys(warnings)),
        "blockers": blockers,
        "engine_health": {
            "status": "DEGRADED" if valid and (degraded or warnings) else "HEALTHY" if valid else "BLOCKED",
            "usable_timeframes": len(available),
            "expected_timeframes": len(TIMEFRAMES),
            "primary_reference_available": primary_count >= MIN_COMPLETE_CANDLES,
            "policy": "continue_with_valid_timeframes; 15min_reference_required; operational_zones_15min_1h_4h_only",
            "data_mutation_performed": False
        },
        "normalization_notes": notes,
        "self_healing": {
            "applied": ["explicit-offset/epoch UTC conversion", "chronological sorting before latest-candle selection", "safe numeric parsing", "calendar-aware monthly candle boundaries"],
            "not_applied": [
                "OHLC alteration", "timestamp shifting", "fabricating candles",
                "marking incomplete candles complete", "silently ignoring future timestamps"
            ]
        }
    }

def _parse_news_item(item: Any) -> Optional[dict]:
    title, raw = None, item
    if isinstance(item, dict):
        raw = item.get("time") or item.get("datetime") or item.get("timestamp")
        title = item.get("title") or item.get("event")
    try:
        dt = parse_time(raw, "UTC")
    except Exception:
        return None
    return {"time": dt, "title": str(title) if title else "حدث اقتصادي"}


def extract_news_events(payload: Any) -> List[dict]:
    """News calendar is optional. Feed it from n8n as payload['news_events'] or
    via env NEWS_EVENTS_UTC (comma-separated ISO datetimes)."""
    items: List[Any] = []
    env_raw = os.getenv("NEWS_EVENTS_UTC", "").strip()
    if env_raw:
        items.extend(x.strip() for x in env_raw.split(",") if x.strip())
    candidate = payload
    if isinstance(candidate, list) and candidate and isinstance(candidate[0], dict):
        candidate = candidate[0].get("json", candidate[0])
    if isinstance(candidate, dict) and isinstance(candidate.get("news_events"), list):
        items.extend(candidate["news_events"])
    out = []
    for item in items:
        parsed = _parse_news_item(item)
        if parsed:
            out.append(parsed)
    return out

def unwrap_payload_root(payload: Any) -> Any:
    if isinstance(payload, list) and payload and isinstance(payload[0], dict):
        payload = payload[0]
    if isinstance(payload, dict) and isinstance(payload.get("json"), dict):
        payload = payload["json"]
    return payload


# ---------------------------------------------------------------------------
# Research engine (XAU/USD). No entries, stops or targets are produced.
# ---------------------------------------------------------------------------
TF_WEIGHT = {"15min": 1, "1h": 2, "4h": 3, "1day": 4, "1week": 5, "1month": 6}
HORIZON = 10          # candles used to measure a reaction
RESPONSE_ATR = 1.5    # reaction size that counts as a response
DISPLACEMENT_ATR = 1.5


def atr(c: List[dict], i: int, period: int = 14) -> float:
    """ATR using only candles up to index i."""
    tr = [max(c[k]["high"] - c[k]["low"], abs(c[k]["high"] - c[k-1]["close"]),
              abs(c[k]["low"] - c[k-1]["close"])) for k in range(max(1, i-period+1), i+1)]
    return sum(tr) / len(tr) if tr else 0.0


# ---- Market structure ------------------------------------------------------
def structure(c: List[dict], n: int = 2) -> dict:
    """Swings are usable only after n closed candles confirm them (no repaint)."""
    hi = lo = None
    trend, events, swings = "UNDEFINED", [], []
    for i in range(2*n, len(c)):
        p = i - n
        win = c[p-n:i+1]
        for kind, key, fn in (("H", "high", max), ("L", "low", min)):
            if c[p][key] == fn(x[key] for x in win):
                s = {"kind": kind, "price": c[p][key], "i": p, "known": i}
                swings.append(s)
                if kind == "H":
                    hi = s
                else:
                    lo = s
        for s, up in ((hi, True), (lo, False)):
            if s and not s.get("broken") and (c[i]["close"] > s["price"] if up else c[i]["close"] < s["price"]):
                s["broken"] = True
                new = "BULLISH" if up else "BEARISH"
                kind = "BOS" if trend in (new, "UNDEFINED") else "CHoCH"
                body = abs(c[i]["close"] - c[i]["open"])
                if kind == "CHoCH" and body >= DISPLACEMENT_ATR * atr(c, i-1):
                    kind = "MSS"
                events.append({"type": kind, "direction": new, "level": s["price"], "i": i, "time": c[i]["datetime"]})
                trend = new
    return {"trend": trend, "events": events, "swings": swings}


# ---- Liquidity and traps ---------------------------------------------------
def liquidity(c: List[dict], st: dict, tf: str) -> Tuple[List[dict], List[dict]]:
    pools, traps = [], []
    tol = 0.15 * atr(c, len(c)-1)
    for s in st["swings"]:
        up = s["kind"] == "H"
        item = {"tf": tf, "side": "BUY_SIDE" if up else "SELL_SIDE", "price": s["price"],
                "state": "UNTOUCHED", "i": s["i"], "time": c[s["i"]]["datetime"]}
        for j in range(s["known"]+1, len(c)):
            beyond = c[j]["high"] > s["price"] if up else c[j]["low"] < s["price"]
            if not beyond:
                continue
            back = c[j]["close"] < s["price"] if up else c[j]["close"] > s["price"]
            item.update(state="SWEPT" if back else "BROKEN", taken_i=j)
            failed = back or any((x["close"] < s["price"]) if up else (x["close"] > s["price"]) for x in c[j+1:j+4])
            if failed:
                traps.append({"type": ("BULL_TRAP" if up else "BEAR_TRAP"), "tf": tf, "level": s["price"],
                              "time": c[j]["datetime"], "evidence": "sweep_rejection" if back else "failed_breakout"})
            break
        pools.append(item)
    for p in pools:
        p["equal_count"] = sum(1 for q in pools if q["side"] == p["side"] and abs(q["price"]-p["price"]) <= tol)
    return pools, traps


# ---- Zones -----------------------------------------------------------------
def test_zone(c: List[dict], side: str, low: float, high: float, start: int, a: float) -> dict:
    """Replay a zone only with candles after it became known."""
    buy = side == "BUY"
    tests, j, dead = [], start + 1, None
    while j < len(c):
        x = c[j]
        if not (x["low"] <= high and x["high"] >= low):
            if (x["close"] < low) if buy else (x["close"] > high):
                dead = x["datetime"]
                break
            j += 1
            continue
        edge = high if buy else low
        mfe = mae = 0.0
        speed, broken = None, False
        for k in range(j, min(j+HORIZON, len(c))):
            y = c[k]
            mae = max(mae, (edge-y["low"] if buy else y["high"]-edge) / a)
            if (y["close"] < low) if buy else (y["close"] > high):
                broken, dead = True, y["datetime"]
                break
            if k > j:   # intrabar order of the touch candle is unknown
                mfe = max(mfe, (y["high"]-edge if buy else edge-y["low"]) / a)
                if speed is None and mfe >= RESPONSE_ATR:
                    speed = k - j
        complete = broken or speed is not None or j + HORIZON <= len(c)
        tests.append({"time": x["datetime"], "mfe_atr": round(mfe, 2), "mae_atr": round(mae, 2),
                      "bars_to_response": speed,
                      "result": "STRONG" if speed is not None else ("FAILED" if broken else "WEAK") if complete else "OPEN"})
        if broken:
            break
        j += 1
        while j < len(c) and c[j]["low"] <= high and c[j]["high"] >= low:
            if (c[j]["close"] < low) if buy else (c[j]["close"] > high):
                break
            j += 1
    return {"tests": tests, "invalidated": dead}


def find_zones(c: List[dict], tf: str, st: dict, pools: List[dict]) -> List[dict]:
    zones, used = [], set()
    for i in range(15, len(c)):
        a = atr(c, i-1)
        x = c[i]
        body = x["close"] - x["open"]
        if not a or abs(body) < DISPLACEMENT_ATR * a:
            continue
        buy = body > 0
        base = next((k for k in range(i-1, max(i-6, -1), -1)
                     if (c[k]["close"] < c[k]["open"]) == buy), None)
        if base is None or (base, buy) in used:
            continue
        used.add((base, buy))
        low, high = c[base]["low"], c[base]["high"]
        want = "BULLISH" if buy else "BEARISH"
        brk = next((e for e in st["events"] if e["direction"] == want and i <= e["i"] <= i+2), None)
        known = max(i, brk["i"] if brk else i)
        ev = {"DISPLACEMENT": f"{abs(body)/a:.1f} ATR"}
        if brk:
            ev[brk["type"]] = f"كسر {brk['level']:.2f}"
        if i+1 < len(c) and ((c[i+1]["low"] > c[i-1]["high"]) if buy else (c[i+1]["high"] < c[i-1]["low"])):
            ev["FVG"] = "فجوة مصاحبة للحركة"
            known = max(known, i+1)
        sweep = next((p for p in pools if p["state"] == "SWEPT" and base-3 <= p.get("taken_i", -99) <= i
                      and (p["side"] == "SELL_SIDE") == buy), None)
        if sweep:
            ev["LIQUIDITY_SWEEP"] = f"سحب {sweep['price']:.2f}"
        cause = "SWEEP_REVERSAL" if sweep else "STRUCTURE_OB" if brk else "SUPPLY_DEMAND"
        side = "BUY" if buy else "SELL"
        r = test_zone(c, side, low, high, known, a)
        # Placebo: same width, 2 ATR further away. Baseline for the zone's value.
        shift = -2*a if buy else 2*a
        placebo = test_zone(c, side, low+shift, high+shift, known, a)
        zones.append({"side": side, "low": low, "high": high, "tf": tf, "cause": cause,
                      "origin_time": c[base]["datetime"], "discovered_time": c[known]["datetime"],
                      "evidence": ev, "strength_atr": abs(body)/a, "atr": a,
                      "tests": r["tests"], "invalidated": r["invalidated"], "_placebo": placebo["tests"]})
    return zones


def first_test_stats(groups: List[list]) -> dict:
    done = [t[0] for t in groups if t and t[0]["result"] != "OPEN"]
    n = len(done)
    return {"samples": n, "response_rate": round(sum(t["result"] == "STRONG" for t in done)/n, 2) if n else None,
            "sufficient": n >= 20}


def merge_zones(zones: List[dict]) -> List[dict]:
    """Merge only same side AND same cause AND overlapping/adjacent bands."""
    out: List[dict] = []
    for z in sorted(zones, key=lambda z: (-TF_WEIGHT[z["tf"]], z["origin_time"])):
        for m in out:
            gap = 0.25 * min(z["atr"], m["atr"])
            if (m["side"], m["cause"]) == (z["side"], z["cause"]) and z["low"] <= m["high"]+gap and z["high"] >= m["low"]-gap:
                if z["tf"] != m["tf"] and z["tf"] not in m["confirming_tfs"]:
                    m["confirming_tfs"].append(z["tf"])
                m["sources"].append({k: z[k] for k in ("tf", "origin_time", "low", "high", "evidence")})
                break
        else:
            key = f"{z['side']}|{z['tf']}|{z['origin_time']}|{z['cause']}"
            out.append({**z, "id": "Z-" + hashlib.sha1(key.encode()).hexdigest()[:10], "confirming_tfs": [],
                        "sources": [{k: z[k] for k in ("tf", "origin_time", "low", "high", "evidence")}]})
    return out


def finish_zone(z: dict, price: float, near_atr: float, trends: dict, history: dict, degraded: bool) -> dict:
    tests = z["tests"]
    strong = sum(t["result"] == "STRONG" for t in tests)
    failed = sum(t["result"] == "FAILED" for t in tests)
    want = "BULLISH" if z["side"] == "BUY" else "BEARISH"
    aligned = [tf for tf, t in trends.items() if t == want]
    against = [f"{tf}:{t}" for tf, t in trends.items() if t not in (want, "UNDEFINED")]
    if failed:
        against.append(f"اختبارات فاشلة: {failed}")
    near = z["low"] - near_atr <= price <= z["high"] + near_atr
    state = ("INVALIDATED" if z["invalidated"] else "CONSUMED" if len(tests) >= 3 else
             "APPROACHING" if near else
             ("HISTORICAL_STRONG_RESPONSE" if strong else "HISTORICAL_WEAK_RESPONSE") if tests and tests[-1]["result"] != "OPEN"
             else "TESTED" if tests else "DISCOVERED")
    stats = history.get((z["tf"], z["cause"]), {})
    score = (20 * (("LIQUIDITY_SWEEP" in z["evidence"]) + TF_WEIGHT[z["tf"]]/6) / 2        # context
             + 18 * any(k in z["evidence"] for k in ("BOS", "CHoCH", "MSS"))              # structure
             + 14 * min(z["strength_atr"]/3, 1)                                          # origin move
             + 14 * ((stats.get("response_rate") or 0) if stats.get("sufficient") else 0)  # statistics
             + 12 * (strong/len(tests) if tests else 0)                                  # own reactions
             + 10 * max(0, 1-len(tests)/3)                                               # freshness
             + 8 * min(len(z["confirming_tfs"])/2, 1) + (0 if degraded else 4))
    z.update(center=round((z["low"]+z["high"])/2, 2), state=state, test_count=len(tests),
             consumption=min(len(tests)/3, 1), supporting=list(z["evidence"]) + [f"اتجاه {t}" for t in aligned],
             opposing=against, evidence_score=round(score, 1), similar_history=stats,
             primary=TF_WEIGHT[z["tf"]] >= 3 or bool(z["confirming_tfs"]),
             position="BELOW" if z["high"] < price else "ABOVE" if z["low"] > price else "AT_PRICE",
             conflicts=[])
    z.pop("_placebo", None)
    return z


# ---- Quant, sessions, intermarket ------------------------------------------
def quant(c: List[dict]) -> dict:
    i = len(c)-1
    closes = [x["close"] for x in c[-21:]]
    path = sum(abs(b-a) for a, b in zip(closes, closes[1:]))
    eff = abs(closes[-1]-closes[0])/path if path else 0
    long_atr = atr(c, i, 100)
    vol = atr(c, i)/long_atr if long_atr else 1
    v_now = (c[i]["close"]-c[i-5]["close"])/5
    v_prev = (c[i-5]["close"]-c[i-10]["close"])/5
    return {"regime": "TRENDING" if eff >= 0.35 else "RANGING", "efficiency_ratio": round(eff, 2),
            "volatility_ratio": round(vol, 2), "volatility_shift": vol > 1.5 or vol < 0.6,
            "velocity": round(v_now, 2), "momentum_decay": v_now*v_prev > 0 and abs(v_now) < 0.6*abs(v_prev)}


def sessions(c: List[dict]) -> dict:
    """Fixed UTC windows (not DST adjusted)."""
    out = {}
    for name, a, b in (("ASIA", 0, 7), ("LONDON", 7, 12), ("OVERLAP", 12, 16), ("NEW_YORK", 16, 21)):
        days: Dict[Any, list] = {}
        for x in c:
            d = datetime.fromtimestamp(x["_ts"], tz=timezone.utc)
            if a <= d.hour < b:
                days.setdefault(d.date(), []).append(x)
        if days:
            rng = [max(x["high"] for x in v)-min(x["low"] for x in v) for v in days.values()]
            last = days[max(days)]
            out[name] = {"date": str(max(days)), "high": max(x["high"] for x in last),
                         "low": min(x["low"] for x in last), "average_range": round(sum(rng)/len(rng), 2),
                         "days": len(days)}
    return out


def intermarket(gold: List[dict], data: Any) -> dict:
    """payload['intermarket'] = {'DXY': [{'datetime': ISO, 'close': n}], ...} on 1h timestamps."""
    out = {}
    base = {int(x["_ts"]): x["close"] for x in gold}
    for name, rows in (data.items() if isinstance(data, dict) else []):
        try:
            other = {int(parse_time(r["datetime"], "UTC").timestamp()): float(r["close"]) for r in rows}
            ts = sorted(set(base) & set(other))
            x = [base[b]/base[a]-1 for a, b in zip(ts, ts[1:])]
            y = [other[b]/other[a]-1 for a, b in zip(ts, ts[1:])]
            out[name] = {"correlation_50": round(statistics.correlation(x[-50:], y[-50:]), 2),
                         "correlation_all": round(statistics.correlation(x, y), 2), "samples": len(x)}
        except Exception:
            out[name] = {"error": "unusable_series"}
    return out


# ---- Persistent memory -----------------------------------------------------
def save_memory(zones: List[dict], price: float) -> dict:
    url = os.getenv("DATABASE_URL", "").strip()
    if not url:
        return {"status": "NOT_PERSISTENT", "reason": "DATABASE_URL_not_set"}
    try:
        import psycopg
        now = datetime.now(timezone.utc)
        with psycopg.connect(url, connect_timeout=5) as db:
            db.execute("CREATE TABLE IF NOT EXISTS zones (id text PRIMARY KEY, first_seen timestamptz, "
                       "price_at_discovery float8, discovery jsonb, latest jsonb, updated timestamptz)")
            for z in zones:
                doc = json.dumps(z, ensure_ascii=False, default=str)
                db.execute("INSERT INTO zones VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT (id) "
                           "DO UPDATE SET latest=EXCLUDED.latest, updated=EXCLUDED.updated",
                           (z["id"], now, price, doc, doc, now))
        return {"status": "SAVED", "count": len(zones)}
    except Exception:
        logger.exception("memory save failed")
        return {"status": "ERROR"}


# ---- Orchestration ---------------------------------------------------------
def analyze_market(frames: Dict[str, List[dict]], quality: dict, live_quote: dict,
                   news_events: List[dict], payload: Any) -> dict:
    quote = live_quote.get("price") if live_quote.get("valid") else None
    price = float(quote) if quote else frames["15min"][-1]["close"]
    usable = {tf: frames[tf] for tf in quality["available_timeframes"]}
    degraded = quality["status"] != "VALID"
    st, pools, traps, raw = {}, [], [], []
    for tf, c in usable.items():
        st[tf] = structure(c)
        p, t = liquidity(c, st[tf], tf)
        raw += find_zones(c, tf, st[tf], p)
        pools += p
        traps += t[-5:]
    traps = sorted({(t["tf"], t["type"], t["level"], t["time"]): t for t in traps}.values(), key=lambda t: t["time"])
    groups: Dict[tuple, list] = {}
    for z in raw:
        groups.setdefault((z["tf"], z["cause"]), []).append(z)
    history = {k: {**first_test_stats([z["tests"] for z in v]),
                   "baseline_response_rate": first_test_stats([z["_placebo"] for z in v])["response_rate"]}
               for k, v in groups.items()}
    trends = {tf: s["trend"] for tf, s in st.items()}
    ref_tf = "1h" if "1h" in usable else next(iter(usable))
    near_atr = atr(usable[ref_tf], len(usable[ref_tf])-1)
    every = [finish_zone(z, price, near_atr, trends, history, degraded) for z in merge_zones(raw)]
    live = [z for z in every if z["state"] not in ("INVALIDATED", "CONSUMED")]
    for z in live:
        for o in live:
            if o["side"] != z["side"] and z["low"] <= o["high"] and z["high"] >= o["low"]:
                lead = max((z, o), key=lambda q: TF_WEIGHT[q["tf"]])
                z["conflicts"].append({"with": o["id"], "dominant_tf": lead["tf"]})
    live.sort(key=lambda z: -z["evidence_score"])
    reach = price * float(os.getenv("ZONE_DISPLAY_PCT", "10")) / 100
    close_by = [z for z in live if z["low"] <= price + reach and z["high"] >= price - reach]
    below = [z for z in close_by if z["side"] == "BUY" and z["position"] != "ABOVE"][:6]
    above = [z for z in close_by if z["side"] == "SELL" and z["position"] != "BELOW"][:6]
    open_pools = [p for p in pools if p["state"] == "UNTOUCHED"]
    open_pools = list({(p["side"], round(p["price"], 2)): p
                       for p in sorted(open_pools, key=lambda p: TF_WEIGHT[p["tf"]])}.values())
    open_pools.sort(key=lambda p: abs(p["price"]-price))
    ref = usable.get("4h") or usable[ref_tf]
    hi, lo = max(x["high"] for x in ref[-100:]), min(x["low"] for x in ref[-100:])
    for p in open_pools:
        p["scope"] = "EXTERNAL" if p["price"] >= hi or p["price"] <= lo else "INTERNAL"
    previous = {tf: {"high": usable[tf][-1]["high"], "low": usable[tf][-1]["low"]}
                for tf in ("1day", "1week") if tf in usable}
    now = datetime.now(timezone.utc)
    news = [{"title": e["title"], "time": e["time"].isoformat()} for e in news_events
            if -3600 <= (e["time"]-now).total_seconds() <= 86400]
    scenarios = []
    for z in below[:2] + above[:2]:
        buy = z["side"] == "BUY"
        scenarios.append({"zone_id": z["id"], "watch": f"وصول السعر إلى {z['low']:.2f}-{z['high']:.2f}",
                          "confirm": f"سحب سيولة ثم CHoCH/MSS {'صاعد' if buy else 'هابط'} على 15min",
                          "invalidate": f"إغلاق {z['tf']} {'تحت ' + format(z['low'], '.2f') if buy else 'فوق ' + format(z['high'], '.2f')}"})
    return {
        "engine": ENGINE_NAME, "version": VERSION, "symbol": SYMBOL, "decision": "RESEARCH_ONLY",
        "generated_at": now.isoformat(), "current_price": price, "data_validation": quality,
        "structure": {tf: {"trend": s["trend"], "last_events": s["events"][-3:]} for tf, s in st.items()},
        "zones_below": below, "zones_above": above, "all_zones": live,
        "liquidity": {"untouched": open_pools[:20], "swept": [p for p in pools if p["state"] == "SWEPT"][-15:],
                      "previous_levels": previous},
        "traps": traps, "quant": {tf: quant(c) for tf, c in usable.items() if len(c) > 20},
        "sessions": sessions(usable.get("15min", [])),
        "intermarket": intermarket(usable.get("1h", []), payload.get("intermarket") if isinstance(payload, dict) else None),
        "news": news, "scenarios": scenarios,
        "memory": save_memory(every, price),
    }


# ---- Report ----------------------------------------------------------------
def zone_line(z: dict) -> str:
    h = z["similar_history"]
    stat = (f"{h['response_rate']:.0%} مقابل عشوائي {h['baseline_response_rate']:.0%} ({h['samples']})"
            if h.get("sufficient") and h.get("baseline_response_rate") is not None else "العينة غير كافية")
    return (f"• {z['low']:.2f}-{z['high']:.2f} | {z['tf']} | درجة {z['evidence_score']} | {z['state']}"
            f"{' | تعارض' if z['conflicts'] else ''}\n  الأدلة: {', '.join(z['supporting'])}\n"
            f"  ضدها: {', '.join(z['opposing']) or 'لا يوجد'}\n  تاريخيًا: {stat} | {z['id']}")


def build_reports(r: dict) -> Tuple[str, str, str]:
    lines = ["XAU/USD — Institutional Market Intelligence", f"السعر: {r['current_price']:.2f}",
             f"جودة البيانات: {r['data_validation']['status']}", "", "الهيكل:"]
    lines += [f"• {tf}: {s['trend']}" + (f" ({s['last_events'][-1]['type']})" if s["last_events"] else "")
              for tf, s in r["structure"].items()]
    for title, key in (("مناطق بيع بحثية أعلى السعر", "zones_above"), ("مناطق شراء بحثية أسفل السعر", "zones_below")):
        lines += ["", title + ":"] + ([zone_line(z) for z in r[key]] or ["لا توجد أدلة كافية"])
    lines += ["", "أقرب سيولة غير مسحوبة:"] + [f"• {p['price']:.2f} {p['side']} {p['tf']} {p['scope']}"
                                             for p in r["liquidity"]["untouched"][:6]]
    lines += ["", "الفخاخ الأخيرة:"] + [f"• {t['type']} {t['level']:.2f} {t['tf']}" for t in r["traps"][-5:]]
    lines += ["", "نظام السوق:"] + [f"• {tf}: {q['regime']} | تذبذب {q['volatility_ratio']}" for tf, q in r["quant"].items()]
    lines += ["", "الأخبار: " + ("، ".join(n["title"] for n in r["news"]) or "لا توجد بيانات"),
              "ترابط الأسواق: " + (json.dumps(r["intermarket"]) if r["intermarket"] else "لا توجد بيانات"),
              f"ذاكرة المناطق: {r['memory']['status']}", "", "بحث فقط — ليست توصية تداول."]
    scen = "\n".join(f"• {s['watch']}\n  التأكيد: {s['confirm']}\n  الإبطال: {s['invalidate']}" for s in r["scenarios"]) or "لا توجد سيناريوهات"
    every = "\n".join(zone_line(z) for z in r["all_zones"]) or "لا توجد مناطق"
    return "\n".join(lines), scen, every


def split_report(text: str, limit: int = 3800) -> List[str]:
    parts, current = [], []
    size = 0
    for line in text.split("\n"):
        if size + len(line) + 1 > limit and current:
            parts.append("\n".join(current))
            current, size = [], 0
        current.append(line)
        size += len(line) + 1
    if current:
        parts.append("\n".join(current))
    return parts



@app.get("/")
def health():
    return jsonify({"status": "ok", "engine": ENGINE_NAME, "version": VERSION, "symbol": SYMBOL,
                    "timeframes": TIMEFRAMES, "candle_timestamp_type": CANDLE_TIMESTAMP_TYPE,
                    "memory_configured": bool(os.getenv("DATABASE_URL"))})


@app.post("/analyze")
def analyze():
    try:
        payload = request.get_json(silent=True)
        if payload is None:
            return jsonify({"error": "invalid_or_missing_json_body"}), 400
        live_quote = extract_live_quote(payload)
        frames, errors, notes, diagnostics = normalize_payload(payload)
        quality = data_quality_report(frames, errors, notes, diagnostics)
        if quality["analysis_blocked"]:
            response = {
                "engine": ENGINE_NAME, "version": VERSION,
                "decision": "DATA_INVALID",
                "data_validation": quality,
                "message": "Analysis stopped because the candle data failed validation. Correct source timestamps/data and resend; the engine will not shift timestamps or invent candles."
            }
            return jsonify(response), 422
        result = analyze_market(frames, quality, live_quote, extract_news_events(payload),
                                unwrap_payload_root(payload))
        report, scen, every = build_reports(result)
        result["telegram_report"] = report
        result["telegram_report_parts"] = split_report(report)
        result["telegram_scenario_report"] = scen
        result["telegram_all_zones_report"] = every
        result["telegram_all_zones_parts"] = split_report(every)
        return jsonify(result), 200
    except Exception as exc:
        logger.exception("Unhandled analysis error")
        return jsonify({
            "engine": ENGINE_NAME, "version": VERSION,
            "error": "internal_analysis_error",
            "detail": str(exc) if app.debug else "Unexpected processing error. Check server logs."
        }), 500


@app.errorhandler(404)
def not_found(_):
    return jsonify({"error": "not_found"}), 404


@app.errorhandler(405)
def method_not_allowed(_):
    return jsonify({"error": "method_not_allowed"}), 405


if __name__ == "__main__":
    port = int(os.getenv("PORT", "5000"))
    app.run(host="0.0.0.0", port=port)
