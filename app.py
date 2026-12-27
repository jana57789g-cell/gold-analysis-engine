import os
import math
import json
import logging
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from typing import Any, Dict, List, Optional, Tuple

# Vercel WSGI entrypoint: a module-level Flask instance named exactly `app`.
from flask import Flask, request, jsonify

app = Flask(__name__)
__all__ = ["app"]

VERSION = "8.4.0"
ENGINE_NAME = "Gold Analysis Engine"
SYMBOL = "XAU/USD"
TIMEFRAMES = ["15min", "1h", "4h", "1day", "1week", "1month"]
# Only these timeframes may generate operational demand/supply zones.
# Daily/weekly/monthly are context, trend, and liquidity-warning sources only.
OPERATIONAL_TIMEFRAMES = ("15min", "1h", "4h")
CONTEXT_TIMEFRAMES = ("1day", "1week", "1month")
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

# Discovery and execution are deliberately separate.
# These limits apply only to the legacy near-price execution-plan selector;
# they must never suppress discovered opportunities from the BUY/SELL lists.
MAX_PLAN_DISTANCE_ATR = float(os.getenv("MAX_PLAN_DISTANCE_ATR", "2.0"))
MIN_PLAN_ZONE_SCORE = float(os.getenv("MIN_PLAN_ZONE_SCORE", "70"))
MAX_MONITOR_ZONE_DISTANCE_ATR = float(os.getenv("MAX_MONITOR_ZONE_DISTANCE_ATR", "30"))
MIN_STRONG_ENTRY_STRENGTH = float(os.getenv("MIN_STRONG_ENTRY_STRENGTH", "70"))
MIN_ROCKET_ENTRY_STRENGTH = float(os.getenv("MIN_ROCKET_ENTRY_STRENGTH", "82"))
if MAX_PLAN_DISTANCE_ATR <= 0:
    raise ValueError("MAX_PLAN_DISTANCE_ATR must be positive")
if not 0 <= MIN_PLAN_ZONE_SCORE <= 100:
    raise ValueError("MIN_PLAN_ZONE_SCORE must be between 0 and 100")
if MAX_MONITOR_ZONE_DISTANCE_ATR <= MAX_PLAN_DISTANCE_ATR:
    raise ValueError("MAX_MONITOR_ZONE_DISTANCE_ATR must exceed MAX_PLAN_DISTANCE_ATR")
if not 0 <= MIN_STRONG_ENTRY_STRENGTH <= 100 or not 0 <= MIN_ROCKET_ENTRY_STRENGTH <= 100:
    raise ValueError("entry strength thresholds must be between 0 and 100")

# v7.9 settings (all overridable by env)
STOP_BUFFER_ATR = float(os.getenv("STOP_BUFFER_ATR", "0.5"))          # stop buffer, in ATR of the ZONE's own timeframe
NEAR_SOURCE_ATR = float(os.getenv("NEAR_SOURCE_ATR", "2.0"))          # "near" = within N ATR of the zone's own timeframe
MAX_RELIABLE_RR = float(os.getenv("MAX_RELIABLE_RR", "10"))           # RR above this is flagged as unreliable
QUIET_ATR_RATIO = float(os.getenv("QUIET_ATR_RATIO", "0.08"))         # ATR15m / ATR4h below this = dead market
ROCKET_MIN_ALIGNED_TFS = int(os.getenv("ROCKET_MIN_ALIGNED_TFS", "4"))
NEWS_WINDOW_MINUTES = int(os.getenv("NEWS_WINDOW_MINUTES", "30"))
SESSION_START_UTC = float(os.getenv("SESSION_START_UTC", "7"))        # London open
SESSION_END_UTC = float(os.getenv("SESSION_END_UTC", "21"))           # New York close
MAX_NEAR_PER_SIDE = int(os.getenv("MAX_NEAR_PER_SIDE", "3"))
ROUND_NUMBER_STEP = float(os.getenv("ROUND_NUMBER_STEP", "50"))
ANOMALY_RANGE_MULT = float(os.getenv("ANOMALY_RANGE_MULT", "6"))     # last 15m candle vs median range of previous 50
CONTRADICTION_VOTES_FRESH_BREAK = os.getenv("CONTRADICTION_VOTES_FRESH_BREAK", "1") == "1"

# v8.4.0 arbitration (all overridable by env)
CONFLICT_GAP_ATR = float(os.getenv("CONFLICT_GAP_ATR", "1.0"))        # BUY/SELL gap below this = not independent
CONFLICT_SCORE_MARGIN = float(os.getenv("CONFLICT_SCORE_MARGIN", "5"))  # closer scores = unresolved
DUPLICATE_GAP_ATR = float(os.getenv("DUPLICATE_GAP_ATR", "0.25"))
DUPLICATE_GAP_MIN = float(os.getenv("DUPLICATE_GAP_MIN", "2.0"))
TARGET_SPACING_ATR = float(os.getenv("TARGET_SPACING_ATR", "0.75"))   # x ATR of the zone's own timeframe
SWING_TARGET_TIMEFRAMES = ("1h", "4h")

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


# ---------------------------------------------------------------------------
# Technical analysis primitives
# ---------------------------------------------------------------------------

def atr(candles: List[dict], period: int = 14) -> float:
    if len(candles) < 2:
        return 0.0
    trs = []
    for i in range(1, len(candles)):
        cur, prev = candles[i], candles[i - 1]
        trs.append(max(cur["high"] - cur["low"],
                       abs(cur["high"] - prev["close"]),
                       abs(cur["low"] - prev["close"])))
    sample = trs[-period:]
    return sum(sample) / len(sample) if sample else 0.0


def pivots(candles: List[dict], left: int = 3, right: int = 3) -> Tuple[List[dict], List[dict]]:
    highs, lows = [], []
    for i in range(left, len(candles) - right):
        h, lo = candles[i]["high"], candles[i]["low"]
        if all(h > candles[j]["high"] for j in range(i-left, i)) and all(
            h >= candles[j]["high"] for j in range(i+1, i+right+1)
        ):
            highs.append({"index": i, "price": h, "datetime": candles[i]["datetime"]})
        if all(lo < candles[j]["low"] for j in range(i-left, i)) and all(
            lo <= candles[j]["low"] for j in range(i+1, i+right+1)
        ):
            lows.append({"index": i, "price": lo, "datetime": candles[i]["datetime"]})
    return highs, lows


def structure_summary(candles: List[dict]) -> dict:
    highs, lows = pivots(candles)
    rh, rl = highs[-3:], lows[-3:]
    hh = len(rh) >= 2 and rh[-1]["price"] > rh[-2]["price"]
    hl = len(rl) >= 2 and rl[-1]["price"] > rl[-2]["price"]
    lh = len(rh) >= 2 and rh[-1]["price"] < rh[-2]["price"]
    ll = len(rl) >= 2 and rl[-1]["price"] < rl[-2]["price"]
    direction = "BULLISH" if hh and hl else "BEARISH" if lh and ll else "RANGE"
    last_high = highs[-1] if highs else None
    last_low = lows[-1] if lows else None
    previous_close = candles[-2]["close"] if len(candles) >= 2 else None
    close = candles[-1]["close"] if candles else None
    crossed_up = bool(last_high and previous_close is not None and
                      previous_close <= last_high["price"] < close)
    crossed_down = bool(last_low and previous_close is not None and
                        previous_close >= last_low["price"] > close)
    bos = ("BULLISH_BOS" if crossed_up and not crossed_down else
           "BEARISH_BOS" if crossed_down and not crossed_up else None)
    choch = ("BULLISH_CHOCH" if direction == "BEARISH" and bos == "BULLISH_BOS" else
             "BEARISH_CHOCH" if direction == "BULLISH" and bos == "BEARISH_BOS" else None)
    # Distinguish a fresh break on the latest candle from a level that was
    # already broken earlier. This prevents a stale pivot from being mistaken
    # for an intact barrier when price is already beyond it.
    close_now = candles[-1]["close"] if candles else None
    high_price = last_high["price"] if last_high else None
    low_price = last_low["price"] if last_low else None
    high_status = ("BROKEN_ABOVE" if close_now is not None and high_price is not None and close_now > high_price
                   else "INTACT" if high_price is not None else "UNAVAILABLE")
    low_status = ("BROKEN_BELOW" if close_now is not None and low_price is not None and close_now < low_price
                  else "INTACT" if low_price is not None else "UNAVAILABLE")
    high_break_age = None
    low_break_age = None
    if last_high and high_status == "BROKEN_ABOVE":
        for j in range(len(candles)-1, last_high["index"], -1):
            if candles[j]["close"] > high_price and candles[j-1]["close"] <= high_price:
                high_break_age = len(candles) - 1 - j
                break
        if high_break_age is None:
            first = next((j for j in range(last_high["index"] + 1, len(candles))
                          if candles[j]["close"] > high_price), None)
            high_break_age = len(candles) - 1 - first if first is not None else None
    if last_low and low_status == "BROKEN_BELOW":
        for j in range(len(candles)-1, last_low["index"], -1):
            if candles[j]["close"] < low_price and candles[j-1]["close"] >= low_price:
                low_break_age = len(candles) - 1 - j
                break
        if low_break_age is None:
            first = next((j for j in range(last_low["index"] + 1, len(candles))
                          if candles[j]["close"] < low_price), None)
            low_break_age = len(candles) - 1 - first if first is not None else None
    return {
        "direction": direction, "bos": bos, "choch": choch,
        "swing_high_status": high_status, "swing_low_status": low_status,
        "swing_high_break_age_candles": high_break_age,
        "swing_low_break_age_candles": low_break_age,
        "current_close_vs_last_swing": ("ABOVE_LAST_SWING_HIGH" if high_status == "BROKEN_ABOVE" else
                                         "BELOW_LAST_SWING_LOW" if low_status == "BROKEN_BELOW" else "INSIDE_LAST_SWINGS"),
        "swing_high": last_high, "swing_low": last_low,
        "higher_high": bool(hh), "higher_low": bool(hl),
        "lower_high": bool(lh), "lower_low": bool(ll),
        "pivot_high_count": len(highs), "pivot_low_count": len(lows),
        "break_event_is_latest_candle": bool(bos)
    }


def rejection_strength(candle: dict, side: str) -> float:
    span = max(candle["high"] - candle["low"], 1e-9)
    body = abs(candle["close"] - candle["open"])
    lower = min(candle["open"], candle["close"]) - candle["low"]
    upper = candle["high"] - max(candle["open"], candle["close"])
    wick = lower if side == "BUY" else upper
    pos = (candle["close"] - candle["low"]) / span
    quality = pos if side == "BUY" else 1 - pos
    return round(max(0.0, min(1.0, 0.55*wick/span + 0.25*(1-body/span) + 0.20*quality)), 3)


def cluster_pivots(points: List[dict], tolerance: float, label: str) -> List[dict]:
    groups: List[List[dict]] = []
    for point in points:
        group = next((g for g in groups if abs(point["price"] -
                     sum(x["price"] for x in g)/len(g)) <= tolerance), None)
        if group is None:
            groups.append([point])
        else:
            group.append(point)
    out = []
    for group in groups:
        if len(group) >= 2:
            out.append({
                "price": round(sum(x["price"] for x in group)/len(group), 5),
                "touches": len(group), "type": label,
                "first_seen": group[0]["datetime"], "last_seen": group[-1]["datetime"]
            })
    return out


def liquidity_map(candles: List[dict], current: float, volatility: float, timeframe: Optional[str] = None) -> dict:
    highs, lows = pivots(candles)
    tolerance = max(volatility * 0.18, current * 0.0005)
    eqh = cluster_pivots(highs, tolerance, "EQUAL_HIGHS")
    eql = cluster_pivots(lows, tolerance, "EQUAL_LOWS")
    # Liquidity type follows the swing structure (highs = buy-side, lows = sell-side).
    # Nearest-above/below is separately determined strictly by current-price location.
    above = sorted([x for x in (eqh + eql) if x["price"] > current], key=lambda x: x["price"])
    below = sorted([x for x in (eqh + eql) if x["price"] < current],
                   key=lambda x: x["price"], reverse=True)
    buy_side = sorted([x for x in eqh if x["price"] > current], key=lambda x: x["price"])
    sell_side = sorted([x for x in eql if x["price"] < current],
                       key=lambda x: x["price"], reverse=True)
    recent = candles[-3:]
    old_highs = [p["price"] for p in highs if p["index"] < len(candles)-3]
    old_lows = [p["price"] for p in lows if p["index"] < len(candles)-3]
    sweep = None
    if old_highs:
        level = max(old_highs[-5:])
        if any(c["high"] > level and c["close"] < level for c in recent):
            sweep = {"side": "BUY_SIDE_SWEPT", "level": round(level, 5),
                     "timeframe": timeframe, "source": "OHLC_SWEEP_PATTERN",
                     "data_type": "INFERRED_FROM_WICK_AND_CLOSE_NOT_ORDER_BOOK"}
    if sweep is None and old_lows:
        level = min(old_lows[-5:])
        if any(c["low"] < level and c["close"] > level for c in recent):
            sweep = {"side": "SELL_SIDE_SWEPT", "level": round(level, 5),
                     "timeframe": timeframe, "source": "OHLC_SWEEP_PATTERN",
                     "data_type": "INFERRED_FROM_WICK_AND_CLOSE_NOT_ORDER_BOOK"}
    # Add explicit role and relative-location labels. EQH/EQL type is determined
    # by pivot origin, not by whether the pool currently sits above/below price.
    annotated = []
    for pool in eqh + eql:
        item = dict(pool)
        item["timeframe"] = timeframe
        item["source"] = "OHLC_EQUAL_PIVOTS"
        item["evidence"] = {
            "touches": pool.get("touches"),
            "first_seen": pool.get("first_seen"),
            "last_seen": pool.get("last_seen")
        }
        item["liquidity_data_type"] = "INFERRED_FROM_CANDLE_PRICE_ACTION_NOT_ORDER_BOOK"
        item["liquidity_role"] = "BUY_SIDE_LIQUIDITY" if pool["type"] == "EQUAL_HIGHS" else "SELL_SIDE_LIQUIDITY"
        item["location_relative_to_price"] = "ABOVE" if pool["price"] > current else "BELOW" if pool["price"] < current else "AT_PRICE"
        item["status_relative_to_price"] = (
            "ACTIVE_ABOVE_PRICE" if pool["type"] == "EQUAL_HIGHS" and pool["price"] > current else
            "ACTIVE_BELOW_PRICE" if pool["type"] == "EQUAL_LOWS" and pool["price"] < current else
            "CROSSED_OR_BEHIND_PRICE" if pool["price"] != current else "AT_REFERENCE_PRICE"
        )
        annotated.append(item)
    eqh = [x for x in annotated if x["type"] == "EQUAL_HIGHS"]
    eql = [x for x in annotated if x["type"] == "EQUAL_LOWS"]
    buy_side = sorted([x for x in eqh if x["price"] > current], key=lambda x: x["price"])
    sell_side = sorted([x for x in eql if x["price"] < current], key=lambda x: x["price"], reverse=True)
    annotated_above = sorted([x for x in annotated if x["price"] > current], key=lambda x: x["price"])
    annotated_below = sorted([x for x in annotated if x["price"] < current], key=lambda x: x["price"], reverse=True)
    return {
        "buy_side_liquidity": buy_side, "sell_side_liquidity": sell_side,
        "equal_highs": eqh, "equal_lows": eql, "recent_sweep": sweep,
        "nearest_above": annotated_above[0] if annotated_above else None,
        "nearest_below": annotated_below[0] if annotated_below else None,
        "nearest_active_buy_side": buy_side[0] if buy_side else None,
        "nearest_active_sell_side": sell_side[0] if sell_side else None,
        "data_type": "INFERRED_FROM_CANDLE_PRICE_ACTION_NOT_ORDER_BOOK",
        "order_book_data_available": False,
        "note": "EQUAL_HIGHS تعني سيولة شراء وEQUAL_LOWS تعني سيولة بيع بحسب أصل القمم/القيعان؛ موقع المستوى من السعر حالة منفصلة. المستويات المستنتجة لا تكشف الأوامر الفعلية."
    }


# ---------------------------------------------------------------------------
# Reversal zones
# ---------------------------------------------------------------------------

def build_zones(candles: List[dict], current: float, side: str, tf: str,
                rejected: Optional[List[dict]] = None) -> List[dict]:
    highs, lows = pivots(candles)
    volatility = atr(candles)
    if volatility <= 0:
        return []
    # Robust ATR for width judgement: a short quiet spell must not make normal zones look "too wide".
    filter_vol = max(volatility, atr(candles, 100))

    def reject(code: str, reason_ar: str, lo_: float, hi_: float, idx: int) -> None:
        if rejected is not None:
            rejected.append({"side": side, "timeframe": tf, "low": round(lo_, 5), "high": round(hi_, 5),
                             "mid": round((lo_ + hi_) / 2, 5), "reason_code": code,
                             "reason_ar": reason_ar, "age_candles": len(candles) - 1 - idx})
    points = lows if side == "BUY" else highs
    zones = []
    for pivot in points[-45:]:
        i = pivot["index"]
        base = candles[i]
        if side == "BUY":
            lo, hi = base["low"], max(base["open"], base["close"])
            future = candles[i+1:min(i+7, len(candles))]
            impulse = max((x["high"] - base["low"] for x in future), default=0.0)
        else:
            lo, hi = min(base["open"], base["close"]), base["high"]
            future = candles[i+1:min(i+7, len(candles))]
            impulse = max((base["high"] - x["low"] for x in future), default=0.0)
        width = hi - lo
        if width <= 0:
            reject("ZERO_WIDTH", "عرضها صفر (شمعة مفيهاش جسم)", lo, hi, i)
            continue
        wide = width > filter_vol * 1.8
        age = len(candles) - 1 - i
        if age > 180:
            reject("TOO_OLD", "قديمة جدًا (أكتر من 180 شمعة)", lo, hi, i)
            continue
        later = candles[i+1:]
        broken = any((x["close"] < lo - volatility*0.05 if side == "BUY"
                      else x["close"] > hi + volatility*0.05) for x in later)
        if broken:
            reject("BROKEN", "اتكسرت — فيه إغلاق خلفها", lo, hi, i)
            continue
        tests, inside = 0, False
        for candle in later:
            overlaps = candle["low"] <= hi and candle["high"] >= lo
            if overlaps and not inside:
                tests += 1
            inside = overlaps
        if tests > 3:
            reject("OVER_TESTED", "اتختبرت أكتر من 3 مرات (ضعفت)", lo, hi, i)
            continue
        mid = (lo + hi) / 2
        if side == "BUY" and hi >= current:
            reject("WRONG_SIDE", "منطقة الطلب ليست بالكامل أسفل السعر المرجعي", lo, hi, i)
            continue
        if side == "SELL" and lo <= current:
            reject("WRONG_SIDE", "منطقة العرض ليست بالكامل أعلى السعر المرجعي", lo, hi, i)
            continue
        impulse_score = min(1.0, impulse / max(volatility*2.2, 1e-9))
        freshness_horizon = {
            "15min": 48, "1h": 72, "4h": 60,
            "1day": 45, "1week": 26, "1month": 12
        }.get(tf, 48)
        freshness = max(0.0, 1 - age / freshness_horizon)
        test_score = {0: 1.0, 1: 0.92, 2: 0.72, 3: 0.45}.get(tests, 0)
        narrow = max(0.0, 1 - width/max(volatility*1.8, 1e-9))
        reaction_index = min(i + 4, len(candles) - 1)
        reaction = rejection_strength(candles[reaction_index], side) if reaction_index > i else 0
        score = 100*(0.38*impulse_score + 0.22*freshness +
                     0.22*test_score + 0.10*narrow + 0.08*reaction)
        distance = abs(current-mid)
        zones.append({
            "side": side, "timeframe": tf, "low": round(lo, 5),
            "high": round(hi, 5), "mid": round(mid, 5),
            "score": round(score, 1), "age_candles": age, "tests": tests,
            "source_atr": round(volatility, 5),
            "wide_zone": bool(wide),
            "impulse_strength": round(impulse_score, 3),
            "reaction_strength": reaction, "distance": round(distance, 5),
            "distance_atr": round(distance/volatility, 2),
            "strength_label": "STRONG" if score >= 75 else "MODERATE" if score >= 60 else "WEAK",
            "status": "VALID_UNCONFIRMED"
        })
    return zones


def combine_zone_confluence(zones: List[dict]) -> List[dict]:
    ranked = sorted(zones, key=lambda z: (-z["score"], z["distance"]))
    kept = []
    for zone in ranked:
        match = None
        for candidate in kept:
            overlap = min(zone["high"], candidate["high"]) - max(zone["low"], candidate["low"])
            smaller_width = min(zone["high"] - zone["low"], candidate["high"] - candidate["low"])
            if smaller_width > 0 and overlap / smaller_width >= 0.35:
                match = candidate
                break
        if match:
            tfs = set(match["timeframes"])
            is_new_timeframe = zone["timeframe"] not in tfs
            tfs.add(zone["timeframe"])
            match["timeframes"] = sorted(tfs)
            match.setdefault("source_zones", []).append({
                "timeframe": zone["timeframe"],
                "low": zone["low"], "high": zone["high"], "mid": zone["mid"],
                "score": zone["score"], "age_candles": zone.get("age_candles"),
                "tests": zone.get("tests"), "impulse_strength": zone.get("impulse_strength"),
                "reaction_strength": zone.get("reaction_strength"),
                "source_atr": zone.get("source_atr")
            })
            match["score"] = round(min(98.0, max(match["score"], zone["score"]) +
                                       (2.0 if is_new_timeframe else 0.0)), 1)
        else:
            kept.append({
                "side": zone["side"], "low": zone["low"], "high": zone["high"],
                "mid": zone["mid"], "score": zone["score"],
                "distance": zone["distance"], "distance_atr": zone["distance_atr"],
                "strength_label": zone["strength_label"],
                "timeframes": [zone["timeframe"]],
                "age_candles": zone["age_candles"], "tests": zone["tests"],
                "impulse_strength": zone["impulse_strength"],
                "reaction_strength": zone["reaction_strength"],
                "source_atr": zone.get("source_atr"),
                "wide_zone": bool(zone.get("wide_zone")),
                "status": zone["status"],
                "source_zones": [{
                    "timeframe": zone["timeframe"],
                    "low": zone["low"], "high": zone["high"], "mid": zone["mid"],
                    "score": zone["score"], "age_candles": zone.get("age_candles"),
                    "tests": zone.get("tests"), "impulse_strength": zone.get("impulse_strength"),
                    "reaction_strength": zone.get("reaction_strength"),
                    "source_atr": zone.get("source_atr")
                }]
            })
    return sorted(kept, key=lambda z: (z["distance"], -z["score"]))


def zone_collections(zones: List[dict], volatility: float) -> dict:
    near_limit = max(volatility * 2.0, 0.0)
    active_limit = max(volatility * 4.0, 0.0)
    near = [z for z in zones if z["distance"] <= near_limit]
    active = [z for z in zones if z["distance"] <= active_limit]
    far = [z for z in zones if z["distance"] > near_limit]
    return {
        "nearest": active[:5],
        "nearby": near[:8],
        "distant": far[:8],
        "strong_nearby": [z for z in near if z["score"] >= 75][:5],
        "strong_distant": [z for z in far if z["score"] >= 75][:5],
        "active_distance_limit_atr": 4.0
    }


# ---------------------------------------------------------------------------
# Scenario, path and trade-plan analysis
# ---------------------------------------------------------------------------

def candle_body_ratio(candle: dict) -> float:
    span = max(candle["high"] - candle["low"], 1e-9)
    return min(1.0, abs(candle["close"] - candle["open"]) / span)


def displacement_score(candles: List[dict], volatility: float, side: str) -> float:
    if len(candles) < 3 or volatility <= 0:
        return 0.0
    sample = candles[-3:]
    directional = [c for c in sample if
                   (c["close"] > c["open"] if side == "BUY" else c["close"] < c["open"])]
    if not directional:
        return 0.0
    largest = max(abs(c["close"] - c["open"]) for c in directional)
    return round(min(1.0, largest / max(volatility * 0.85, 1e-9)), 3)


def confirmation_evidence(candles: List[dict], zone: dict, side: str,
                          volatility: float, liquidity: dict,
                          directional_bias: str = "NEUTRAL") -> dict:
    recent = candles[-5:]
    touch_offsets = [i for i, c in enumerate(recent)
                     if c["low"] <= zone["high"] and c["high"] >= zone["low"]]
    touched = bool(touch_offsets)
    bars_since_touch = (len(recent) - 1 - touch_offsets[-1]) if touched else None
    last = candles[-1]
    reaction_window = recent[touch_offsets[-1]:] if touched else [last]
    rejection = max(rejection_strength(c, side) for c in reaction_window)
    disp = displacement_score(candles, volatility, side)
    expected_bos = "BULLISH_BOS" if side == "BUY" else "BEARISH_BOS"
    expected_choch = "BULLISH_CHOCH" if side == "BUY" else "BEARISH_CHOCH"
    recent_structure = [(end, structure_summary(candles[:end]))
                        for end in range(max(2, len(candles)-2), len(candles)+1)]
    bos_events = [(end, item) for end, item in recent_structure if item.get("bos") == expected_bos]
    choch_events = [(end, item) for end, item in recent_structure if item.get("choch") == expected_choch]
    bos_confirmed = bool(bos_events)
    choch_confirmed = bool(choch_events)
    event_matches = choch_events or bos_events
    recent_event_end, recent_event = event_matches[-1] if event_matches else (None, {})
    sweep = liquidity.get("recent_sweep") or {}
    expected_sweep = "SELL_SIDE_SWEPT" if side == "BUY" else "BUY_SIDE_SWEPT"
    sweep_confirmed = sweep.get("side") == expected_sweep
    rejection_ok = rejection >= 0.55
    displacement_ok = disp >= 0.55
    bias_aligned = directional_bias == ("BULLISH" if side == "BUY" else "BEARISH")
    reversal_confirmed = bool(touched and rejection_ok and displacement_ok and
                              sweep_confirmed and choch_confirmed)
    continuation_confirmed = bool(touched and rejection_ok and displacement_ok and
                                  bos_confirmed and bias_aligned)
    checks = {
        "zone_touched_recently": touched,
        "rejection_candle": rejection_ok,
        "directional_displacement": displacement_ok,
        "fresh_bos": bos_confirmed,
        "fresh_choch": choch_confirmed,
        "liquidity_sweep": sweep_confirmed,
        "higher_timeframe_alignment": bias_aligned
    }
    weights = {
        "zone_touched_recently": 0.10, "rejection_candle": 0.15,
        "directional_displacement": 0.15, "fresh_bos": 0.15,
        "fresh_choch": 0.15, "liquidity_sweep": 0.15,
        "higher_timeframe_alignment": 0.15
    }
    score = sum(weights[k] for k, passed in checks.items() if passed)
    setup_type = "REVERSAL" if reversal_confirmed else (
        "CONTINUATION" if continuation_confirmed else "UNCONFIRMED")
    return {
        "checks": checks,
        "confirmation_score": round(score, 2),
        "score_note": "Technical evidence score only; not a win probability.",
        "rejection_strength": rejection,
        "displacement_strength": disp,
        "bars_since_last_zone_touch": bars_since_touch,
        "structure_event": recent_event.get("bos") or recent_event.get("choch"),
        "structure_event_age_candles": (len(candles) - recent_event_end) if recent_event_end else None,
        "recent_liquidity_sweep": sweep if sweep else None,
        "setup_type": setup_type,
        "reversal_confirmed": reversal_confirmed,
        "continuation_confirmed": continuation_confirmed,
        "confirmed": reversal_confirmed or continuation_confirmed
    }


def select_targets(side: str, entry: float, risk: float, liquidity: dict,
                   opposing_zones: List[dict], volatility: float,
                   source_atr: Optional[float] = None) -> Tuple[List[float], str]:
    """Use both 15m and higher-timeframe pools; HTF pools retain their source."""
    primary_key = "buy_side_liquidity" if side == "BUY" else "sell_side_liquidity"
    candidates = []
    pools = list(liquidity.get(primary_key, []))
    for pool in liquidity.get("higher_timeframe_pools", []):
        if pool.get("timeframe") not in OPERATIONAL_TIMEFRAMES:
            continue
        expected_type = "EQUAL_HIGHS" if side == "BUY" else "EQUAL_LOWS"
        if pool.get("type") == expected_type:
            pools.append(pool)
    swing_type = "SWING_HIGH" if side == "BUY" else "SWING_LOW"
    pools += [p for p in liquidity.get("swing_targets", []) if p["type"] == swing_type]
    seen_prices = set()
    for pool in pools:
        price = pool.get("price")
        if price is None:
            continue
        price = float(price)
        is_ahead = price > entry if side == "BUY" else price < entry
        if is_ahead and round(price, 5) not in seen_prices:
            source = ("UNSWEPT_SWING_" + pool["timeframe"] if pool.get("type", "").startswith("SWING")
                      else "OBSERVED_LIQUIDITY_HTF" if pool.get("timeframe") not in (None, "15min")
                      else "OBSERVED_LIQUIDITY")
            candidates.append((price, source))
            seen_prices.add(round(price, 5))
    for zone in opposing_zones:
        boundary = zone["low"] if side == "BUY" else zone["high"]
        if boundary > entry if side == "BUY" else boundary < entry:
            candidates.append((boundary, "OPPOSING_ZONE_BOUNDARY"))
    candidates.sort(key=lambda x: x[0], reverse=(side == "SELL"))
    selected = []
    for price, source in candidates:
        distance = abs(price - entry)
        # Forex swing targets need room; incidental nearby levels are not promoted to TP.
        if distance < max(risk * 1.50, volatility * 0.65):
            continue
        spacing = max(volatility, TARGET_SPACING_ATR * float(source_atr or volatility))
        if selected and abs(price - selected[-1][0]) < spacing:
            continue
        selected.append((price, source))
        if len(selected) == 3:
            break
    return [x[0] for x in selected], (selected[0][1] if selected else "NO_VALID_OBSERVED_TARGET")


def make_trade_plan(zone: Optional[dict], side: str, current: float,
                    volatility: float, liquidity: dict,
                    data_blocked: bool, primary_candles: List[dict],
                    opposing_zones: List[dict], directional_bias: str) -> Optional[dict]:
    if not zone or volatility <= 0:
        return None
    if zone.get("score", 0) < MIN_PLAN_ZONE_SCORE:
        return None
    distance_atr = abs(current - zone["mid"]) / volatility
    if distance_atr > MAX_PLAN_DISTANCE_ATR:
        return None
    low, high, entry = zone["low"], zone["high"], zone["mid"]
    source_atr = float(zone.get("source_atr") or volatility)
    if high <= low or source_atr <= 0 or (high - low) > source_atr * 2.2:
        return None

    evidence = confirmation_evidence(primary_candles, zone, side, volatility, liquidity, directional_bias)
    expected_bias = "BULLISH" if side == "BUY" else "BEARISH"
    opposite_bias = "BEARISH" if side == "BUY" else "BULLISH"
    aligned = directional_bias == expected_bias
    # A counter-trend candidate is retained only when a full reversal sequence exists.
    if directional_bias == opposite_bias and not evidence["reversal_confirmed"]:
        return None

    stop_buffer = source_atr * STOP_BUFFER_ATR
    stop = low - stop_buffer if side == "BUY" else high + stop_buffer
    risk = abs(entry - stop)
    if risk <= 0:
        return None
    targets, target_source = select_targets(side, entry, risk, liquidity,
                                            opposing_zones, volatility, source_atr)
    if not targets:
        return None
    rr = abs(targets[0] - entry) / risk
    if rr < 1.35:
        return None

    current_inside = low <= current <= high
    touched = evidence["checks"]["zone_touched_recently"]
    if data_blocked:
        status = "DATA_REVIEW_REQUIRED"
    elif not touched:
        status = "WAITING_FOR_ZONE"
    elif not evidence["confirmed"]:
        status = "WAITING_FOR_CONFIRMATION"
    else:
        status = "CONFIRMED_CONDITIONALLY_NOT_AUTO_EXECUTABLE"

    return {
        "side": side,
        "setup_type": evidence["setup_type"],
        "entry_label": "منطقة الدخول المرجعية",
        "entry_zone": {"low": low, "high": high},
        "entry_reference": entry,
        "entry_reference_method": "ZONE_MIDPOINT_REFERENCE_NOT_CONFIRMED_EXECUTION_TICK",
        "distance_from_current": round(abs(current-entry), 5),
        "distance_atr": round(distance_atr, 2),
        "current_price_inside_zone": current_inside,
        "stop_loss": round(stop, 5),
        "targets": [{"name": f"TP{i+1}", "price": round(price, 5)}
                    for i, price in enumerate(targets)],
        "first_target_rr": round(rr, 2),
        "target_method": target_source,
        "target_count": len(targets),
        "zone_score": zone["score"], "zone_strength": zone["strength_label"],
        "zone_timeframes": zone["timeframes"],
        "entry_basis": {
            "zone_age_candles": zone.get("age_candles"),
            "zone_tests": zone.get("tests"),
            "impulse_strength": zone.get("impulse_strength"),
            "reaction_strength": zone.get("reaction_strength"),
            "confluence_timeframes": zone["timeframes"],
            "directional_alignment": aligned,
            "confirmation": evidence
        },
        "confirmation_required": (
            "انعكاس: سحب سيولة ثم CHoCH حديث ورفض وإزاحة من المنطقة."
            if evidence["setup_type"] == "REVERSAL" else
            "استمرار: توافق الاتجاه الأعلى ثم BOS حديث وإعادة اختبار ورفض وإزاحة."
            if evidence["setup_type"] == "CONTINUATION" else
            "انتظار لمس المنطقة واكتمال شروط الانعكاس أو الاستمرار."
        ),
        "setup_status": status,
        "trade_allowed_now": False,
        "plan_mode": "CONDITIONAL_ANALYTICAL_ONLY",
        "invalidation": "إلغاء السيناريو عند إغلاق واضح خلف حد الإبطال؛ لا توسّع وقف الخسارة بعد الدخول.",
        "structure_context": "تُراجع بنية 15 دقيقة والساعة مع عدم السماح لإشارة صغيرة بإلغاء اتجاه الفريمات الأعلى."
    }


def build_price_path(current: float, volatility: float, structure: dict,
                     liquidity: dict, zones_buy: List[dict],
                     zones_sell: List[dict]) -> dict:
    observed = list(liquidity.get("equal_highs", [])) + list(liquidity.get("equal_lows", []))
    observed += [p for p in liquidity.get("higher_timeframe_pools", [])
                 if p.get("timeframe") in OPERATIONAL_TIMEFRAMES]
    unique = {}
    for pool in observed:
        try:
            price = float(pool["price"])
        except (KeyError, TypeError, ValueError):
            continue
        if abs(price-current) <= max(volatility*30, current*0.02):
            unique[(round(price, 5), pool.get("type"))] = {**pool, "price": price}
    # Only EQH are buy-side liquidity targets above price; only EQL are
    # sell-side liquidity targets below price. Other pools remain contextual.
    upside = sorted((p for p in unique.values() if p["price"] > current and p.get("type") in {"EQUAL_HIGHS", "SWING_HIGH"}), key=lambda p:p["price"])
    downside = sorted((p for p in unique.values() if p["price"] < current and p.get("type") in {"EQUAL_LOWS", "SWING_LOW"}), key=lambda p:p["price"], reverse=True)
    def relevant_zone(zones):
        candidates = [z for z in zones if z.get("distance_atr") is not None and z["distance_atr"] <= 12]
        return min(candidates, key=lambda z:(z["distance"], -z["score"])) if candidates else None
    nearest_buy_zone = relevant_zone(zones_buy)
    nearest_sell_zone = relevant_zone(zones_sell)
    if not upside and structure.get("swing_high") and structure["swing_high"]["price"] > current:
        upside = [{"price": structure["swing_high"]["price"], "type":"SWING_HIGH"}]
    if not downside and structure.get("swing_low") and structure["swing_low"]["price"] < current:
        downside = [{"price": structure["swing_low"]["price"], "type":"SWING_LOW"}]
    bullish_steps = [{"level": round(p["price"], 5), "reason": p.get("type", "observed_liquidity"),
                      "timeframe": p.get("timeframe")} for p in upside[:6]]
    bearish_steps = [{"level": round(p["price"], 5), "reason": p.get("type", "observed_liquidity"),
                      "timeframe": p.get("timeframe")} for p in downside[:6]]
    if nearest_sell_zone:
        bullish_steps.append({"zone": [nearest_sell_zone["low"], nearest_sell_zone["high"]],
                              "reason": "overhead_supply_zone_to_reclaim"})
        bullish_steps.sort(key=lambda x: x.get("level", sum(x.get("zone", [0,0]))/2))
    if nearest_buy_zone:
        bearish_steps.append({"zone": [nearest_buy_zone["low"], nearest_buy_zone["high"]],
                              "reason": "underlying_demand_zone_to_test"})
        bearish_steps.sort(key=lambda x: x.get("level", sum(x.get("zone", [0,0]))/2), reverse=True)
    return {
        "current_price": round(current, 5),
        "bullish_scenario": {
            "trigger": "A 15min/1h bullish structure shift, followed by a close above the nearest local swing high.",
            "possible_path": bullish_steps,
            "invalidation": "A decisive close below the latest confirmed 15min swing low."
        },
        "bearish_scenario": {
            "trigger": "A 15min/1h bearish structure shift, followed by a close below the nearest local swing low.",
            "possible_path": bearish_steps,
            "invalidation": "A decisive close above the latest confirmed 15min swing high."
        },
         "directional_note": "Immediate path uses 15m/1h/4h liquidity only; daily/weekly/monthly pools are context-only and never presented as nearby execution points. These are not guaranteed forecasts."
    }



def build_scenario_ladder(current: float, liquidity: dict,
                          buy_zones: List[dict], sell_zones: List[dict],
                          per_tf: Dict[str, dict], price_path: dict) -> dict:
    """Descriptive, conditional market map for research and paper review only."""
    pools = list(liquidity.get("higher_timeframe_pools", []))
    pools += list(liquidity.get("equal_highs", []))
    pools += list(liquidity.get("equal_lows", []))
    unique = {}
    for pool in pools:
        try:
            price = round(float(pool["price"]), 5)
        except (KeyError, TypeError, ValueError):
            continue
        key = (price, pool.get("type"))
        unique.setdefault(key, {**pool, "price": price})

    max_context_distance = max(float(per_tf.get("15min", {}).get("atr") or 0) * 30, current * 0.02)
    above_context = sorted((x for x in unique.values() if current < x["price"] <= current + max_context_distance),
                           key=lambda x: x["price"])
    below_context = sorted((x for x in unique.values() if current - max_context_distance <= x["price"] < current),
                           key=lambda x: x["price"], reverse=True)
    above = [x for x in above_context
             if x.get("type") == "EQUAL_HIGHS" and
             (not x.get("timeframe") or x.get("timeframe") in OPERATIONAL_TIMEFRAMES)][:6]
    below = [x for x in below_context
             if x.get("type") == "EQUAL_LOWS" and
             (not x.get("timeframe") or x.get("timeframe") in OPERATIONAL_TIMEFRAMES)][:6]

    def zone_view(zones: List[dict]) -> List[dict]:
        out = []
        for z in sorted(zones, key=lambda x: (x.get("distance", 1e99), -x.get("score", 0)))[:6]:
            out.append({
                "low": z.get("low"), "high": z.get("high"),
                "mid": z.get("mid"), "distance": z.get("distance"),
                "distance_atr": z.get("distance_atr"),
                "score": z.get("score"), "strength": z.get("strength_label"),
                "timeframes": z.get("timeframes", []),
                "tests": z.get("tests"), "age_candles": z.get("age_candles"),
                "status": z.get("status", "UNCONFIRMED")
            })
        return out

    structure = {}
    for tf in TIMEFRAMES:
        item = per_tf.get(tf)
        if not item:
            structure[tf] = {"available": False}
            continue
        st = item.get("structure", {})
        structure[tf] = {
            "available": True,
            "direction": st.get("direction"),
            "bos": st.get("bos"), "choch": st.get("choch"),
            "swing_high": (st.get("swing_high") or {}).get("price"),
            "swing_low": (st.get("swing_low") or {}).get("price"),
            "latest_close": item.get("latest_close"),
            "atr": item.get("atr")
        }

    return {
        "mode": "CONDITIONAL_RESEARCH_AND_PAPER_REVIEW_ONLY",
        "current_reference": round(current, 5),
        "upward_observed_levels": above,
        "downward_observed_levels": below,
        "other_observed_levels_above": [x for x in above_context if x not in above][:12],
        "other_observed_levels_below": [x for x in below_context if x not in below][:12],
        "demand_zones_to_monitor": zone_view(buy_zones),
        "supply_zones_to_monitor": zone_view(sell_zones),
        "timeframe_structure": structure,
        "bullish_condition": price_path.get("bullish_scenario", {}).get("trigger"),
        "bullish_invalidation": price_path.get("bullish_scenario", {}).get("invalidation"),
        "bearish_condition": price_path.get("bearish_scenario", {}).get("trigger"),
        "bearish_invalidation": price_path.get("bearish_scenario", {}).get("invalidation"),
        "interpretation": (
            "المستويات مناطق مراقبة مستنتجة من الشموع وليست أوامر دخول أو ضمانًا للحركة. "
            "يُشترط انتظار إغلاق وتأكيد هيكلي؛ وقد تتغير الخريطة مع وصول شموع جديدة."
        )
    }


def build_data_integrity_diagnostics(per_tf: Dict[str, dict], liquidity: dict,
                                     current: float, price_source: str) -> dict:
    """Explain structural and liquidity states that basic candle validation cannot catch."""
    structural = []
    for tf in TIMEFRAMES:
        item = per_tf.get(tf)
        if not item:
            continue
        st = item.get("structure", {})
        if st.get("swing_high_status") == "BROKEN_ABOVE" and not st.get("bos"):
            structural.append({
                "timeframe": tf, "code": "PRICE_ALREADY_ABOVE_LAST_CONFIRMED_SWING_HIGH",
                "level": (st.get("swing_high") or {}).get("price"),
                "break_age_candles": st.get("swing_high_break_age_candles"),
                "meaning": "السعر أغلق أعلى آخر قمة مؤكدة؛ عدم وجود BOS على آخر شمعة لا يعني أن القمة ما زالت حاجزًا غير مكسور."
            })
        if st.get("swing_low_status") == "BROKEN_BELOW" and not st.get("bos"):
            structural.append({
                "timeframe": tf, "code": "PRICE_ALREADY_BELOW_LAST_CONFIRMED_SWING_LOW",
                "level": (st.get("swing_low") or {}).get("price"),
                "break_age_candles": st.get("swing_low_break_age_candles"),
                "meaning": "السعر أغلق أسفل آخر قاع مؤكد؛ عدم وجود BOS على آخر شمعة لا يعني أن القاع ما زال حاجزًا غير مكسور."
            })
    pools = list(liquidity.get("equal_highs", [])) + list(liquidity.get("equal_lows", []))
    role_checks = [{
        "price": p.get("price"), "type": p.get("type"),
        "liquidity_role": p.get("liquidity_role"),
        "location_relative_to_price": p.get("location_relative_to_price"),
        "status_relative_to_price": p.get("status_relative_to_price")
    } for p in pools]
    conflicts = [tf for tf, item in per_tf.items()
                 if item.get("structure_consistency", {}).get("contradiction")]
    reference_time = (per_tf.get("15min") or {}).get("latest_candle_close_time")
    reference_dt = parse_time(reference_time) if reference_time else None
    snapshot = []
    for tf in TIMEFRAMES:
        item = per_tf.get(tf)
        if not item:
            snapshot.append({"timeframe": tf, "available": False})
            continue
        close_time = item.get("latest_candle_close_time")
        close_dt = parse_time(close_time) if close_time else None
        delta = (reference_dt - close_dt).total_seconds() if reference_dt and close_dt else None
        snapshot.append({
            "timeframe": tf, "available": True,
            "latest_completed_candle_close": close_time,
            "seconds_behind_15min_reference": round(max(0.0, delta), 1) if delta is not None else None,
            "freshness_note": "فريم أعلى بطبيعته قد يكون آخر إغلاق مكتمل له أقدم من 15 دقيقة؛ يُحكم عليه أيضًا بحداثة البيانات الخاصة به."
        })
    return {
        "status": "REVIEW" if structural or conflicts else "OK",
        "structural_state_warnings": structural,
        "structure_conflict_timeframes": conflicts,
        "timeframe_snapshot_alignment": snapshot,
        "liquidity_classification": role_checks,
        "nearest_active_buy_side": liquidity.get("nearest_active_buy_side"),
        "nearest_active_sell_side": liquidity.get("nearest_active_sell_side"),
        "price_reference": {"price_source": price_source, "current_price": round(current, 5),
                            "is_live_quote": price_source == "LIVE_QUOTE"},
        "notes": [
            "تُفصل حالة كسر القمة/القاع عن حدث BOS على آخر شمعة.",
            "EQUAL_HIGHS/EQUAL_LOWS تصنيف بحسب أصل pivot؛ nearest_above/nearest_below وصف مكاني فقط.",
            "لا يمكن استنتاج تزامن كل الفريمات من قيمة السعر وحدها؛ تُعرض أوقات الإغلاق وحداثة كل فريم في data_validation."
        ]
    }


def build_market_scenarios(current: float, price_path: dict, ladder: dict,
                           per_tf: Dict[str, dict], liquidity: dict,
                           data_integrity: dict) -> dict:
    """Standalone market-route map; deliberately independent from trade plans/entries."""
    def level_item(pool: dict, side: str) -> dict:
        return {
            "price": pool.get("price"), "type": pool.get("type"),
            "timeframe": pool.get("timeframe", "15min/local"),
            "touches": pool.get("touches", 0),
            "role": pool.get("liquidity_role", "BUY_SIDE_LIQUIDITY" if pool.get("type") == "EQUAL_HIGHS" else "SELL_SIDE_LIQUIDITY"),
            "reaction_watch": "احتمال تباطؤ/رفض أو سحب سيولة؛ لا يُفترض الانعكاس دون إغلاق وتأكيد." if side == "up" else
                             "احتمال تباطؤ/ارتداد أو سحب سيولة؛ لا يُفترض الانعكاس دون إغلاق وتأكيد."
        }
    def zone_item(z: dict, role: str) -> dict:
        return {"low": z.get("low"), "high": z.get("high"), "mid": z.get("mid"),
                "score": z.get("score"), "strength": z.get("strength_label"),
                "timeframes": z.get("timeframes", []), "tests": z.get("tests"),
                "distance_atr": z.get("distance_atr"), "role": role,
                "reaction_watch": "منطقة محتملة لامتصاص/رفض السعر؛ يلزم سلوك سعري مؤكد."}
    bull_path = price_path.get("bullish_scenario", {})
    bear_path = price_path.get("bearish_scenario", {})
    bull_levels = [level_item(x, "up") for x in ladder.get("upward_observed_levels", [])]
    bear_levels = [level_item(x, "down") for x in ladder.get("downward_observed_levels", [])]
    # Include the first contextual zones independently from execution candidates.
    supply = [zone_item(z, "OVERHEAD_SUPPLY_OR_REACTION_AREA") for z in ladder.get("supply_zones_to_monitor", [])[:5]]
    demand = [zone_item(z, "UNDERLYING_DEMAND_OR_REACTION_AREA") for z in ladder.get("demand_zones_to_monitor", [])[:5]]
    def route(levels, zones, path_items):
        ordered = []
        for item in path_items or []:
            if "level" in item:
                match = next((x for x in levels if x.get("price") is not None and abs(float(x["price"])-float(item["level"])) < 1e-4), None)
                ordered.append(match or {"price": item["level"], "type": item.get("reason"), "reaction_watch": "مستوى سعري مرصود؛ راقب التباطؤ أو الاختراق."})
            elif "zone" in item:
                lo, hi = item["zone"]
                match = next((x for x in zones if x.get("low") is not None and abs(float(x["low"])-float(lo)) < 1e-4 and abs(float(x["high"])-float(hi)) < 1e-4), None)
                ordered.append(match or {"low": lo, "high": hi, "role": item.get("reason"), "reaction_watch": "منطقة تفاعل محتملة."})
        return ordered
    structure_snapshot = {tf: {
        "direction": (per_tf.get(tf, {}).get("structure") or {}).get("direction"),
        "bos": (per_tf.get(tf, {}).get("structure") or {}).get("bos"),
        "choch": (per_tf.get(tf, {}).get("structure") or {}).get("choch"),
        "swing_high": ((per_tf.get(tf, {}).get("structure") or {}).get("swing_high") or {}).get("price"),
        "swing_low": ((per_tf.get(tf, {}).get("structure") or {}).get("swing_low") or {}).get("price"),
        "swing_high_status": (per_tf.get(tf, {}).get("structure") or {}).get("swing_high_status"),
        "swing_low_status": (per_tf.get(tf, {}).get("structure") or {}).get("swing_low_status")
    } for tf in TIMEFRAMES if tf in per_tf}
    return {
        "section_name": "خريطة السيناريوهات وتحركات السوق",
        "independent_from_entry_analysis": True,
        "purpose": "توقع مسارات شرطية ومناطق جذب/توقف/تفاعل السعر فقط؛ لا تحتوي نقاط دخول أو وقف أو أهداف صفقة.",
        "current_reference": round(current, 5),
        "reference_is_live": data_integrity.get("price_reference", {}).get("is_live_quote", False),
        "bullish": {
            "activation": bull_path.get("trigger"),
            "route_in_order": route(bull_levels, supply, bull_path.get("possible_path", [])),
            "nearby_buy_side_liquidity": bull_levels,
            "potential_reaction_zones": supply,
            "invalidation": bull_path.get("invalidation"),
            "reading": "إذا تحقق التحول الهيكلي والإغلاق المطلوب، تُراقب المستويات بالتتابع. عند كل مستوى قد يحدث رفض أو اختراق؛ لا يُفترض استمرار السعر تلقائيًا."
        },
        "bearish": {
            "activation": bear_path.get("trigger"),
            "route_in_order": route(bear_levels, demand, bear_path.get("possible_path", [])),
            "nearby_sell_side_liquidity": bear_levels,
            "potential_reaction_zones": demand,
            "invalidation": bear_path.get("invalidation"),
            "reading": "إذا تحقق التحول الهيكلي والإغلاق المطلوب، تُراقب المستويات بالتتابع. عند كل مستوى قد يحدث ارتداد أو اختراق؛ لا يُفترض استمرار السعر تلقائيًا."
        },
        "major_stopping_or_reaction_areas": {"supply": supply, "demand": demand},
        "higher_timeframe_structure": structure_snapshot,
        "integrity_warnings": data_integrity.get("structural_state_warnings", []),
        "methodology": [
            "ترتيب القراءة: سيولة الفريمات العليا ثم هيكل السوق ثم السيولة الخارجية ثم المناطق الفنية.",
            "المناطق المخفية المقصودة هنا هي تجمعات/مناطق مستنتجة من OHLC؛ ليست أوامر مؤسسية مرئية مباشرة.",
            "لا يتم اختراع مستويات عند غيابها؛ تُعرض البيانات المتاحة فقط."
        ],
        "disclaimer": "سيناريوهات احتمالية مشروطة وليست توقعًا مؤكدًا أو توصية تداول."
    }


def build_scenario_telegram_report(scenarios: dict) -> str:
    def fmt(v):
        return "غير متاح" if v is None else f"{float(v):,.2f}"
    def ar_trigger(value):
        if not value:
            return "غير متاح"
        if "bullish structure shift" in value:
            return "تحول هيكلي صاعد على 15 دقيقة أو الساعة، ثم إغلاق شمعة أعلى أقرب قمة محلية مؤكدة."
        if "bearish structure shift" in value:
            return "تحول هيكلي هابط على 15 دقيقة أو الساعة، ثم إغلاق شمعة أسفل أقرب قاع محلي مؤكد."
        return value
    lines = [
        "🧭 خريطة السيناريوهات وتحركات السوق — قسم مستقل",
        f"السعر المرجعي: {fmt(scenarios.get('current_reference'))} | مباشر: {'نعم' if scenarios.get('reference_is_live') else 'لا'}",
        "",
        "🟢 السيناريو الصاعد",
        f"شرط التفعيل: {ar_trigger(scenarios.get('bullish', {}).get('activation'))}"
    ]
    for i, item in enumerate(scenarios.get("bullish", {}).get("route_in_order", [])[:8], 1):
        if "price" in item:
            lines.append(f"{i}) {fmt(item.get('price'))} | {item.get('type', 'مستوى سيولة')} | {item.get('reaction_watch', '')}")
        else:
            lines.append(f"{i}) منطقة {fmt(item.get('low'))}–{fmt(item.get('high'))} | {item.get('reaction_watch', '')}")
    lines.append(f"إبطال السيناريو: {scenarios.get('bullish', {}).get('invalidation') or 'غير متاح'}")
    lines.extend(["", "🔴 السيناريو الهابط", f"شرط التفعيل: {ar_trigger(scenarios.get('bearish', {}).get('activation'))}"])
    for i, item in enumerate(scenarios.get("bearish", {}).get("route_in_order", [])[:8], 1):
        if "price" in item:
            lines.append(f"{i}) {fmt(item.get('price'))} | {item.get('type', 'مستوى سيولة')} | {item.get('reaction_watch', '')}")
        else:
            lines.append(f"{i}) منطقة {fmt(item.get('low'))}–{fmt(item.get('high'))} | {item.get('reaction_watch', '')}")
    lines.append(f"إبطال السيناريو: {scenarios.get('bearish', {}).get('invalidation') or 'غير متاح'}")
    lines.extend(["", "مناطق التوقف/التفاعل المحتملة:"])
    for label, key in (("عرض", "supply"), ("طلب", "demand")):
        zones = scenarios.get("major_stopping_or_reaction_areas", {}).get(key, [])
        lines.append(label + ": " + ("؛ ".join(f"{fmt(z.get('low'))}–{fmt(z.get('high'))}" for z in zones[:5]) if zones else "لا توجد مناطق مرصودة"))
    lines.extend(["", "تنبيه: هذا القسم مستقل عن نقاط الدخول، ولا يصدر دخولًا أو وقفًا أو أهداف صفقة. المناطق مستنتجة من بيانات الشموع وليست أوامر مؤسسية مرئية."])
    return "\n".join(lines)


def build_screening_summary(current: float, volatility: float,
                            buy_zones: List[dict], sell_zones: List[dict]) -> dict:
    all_zones = [("BUY", z) for z in buy_zones] + [("SELL", z) for z in sell_zones]
    within_2 = [x for x in all_zones if x[1].get("distance_atr", 999) <= 2.0]
    within_4 = [x for x in all_zones if x[1].get("distance_atr", 999) <= 4.0]
    score_pass = [x for x in all_zones if x[1].get("score", 0) >= MIN_PLAN_ZONE_SCORE]
    both = [x for x in all_zones if x[1].get("distance_atr", 999) <= MAX_PLAN_DISTANCE_ATR
            and x[1].get("score", 0) >= MIN_PLAN_ZONE_SCORE]
    return {
        "buy_zone_count": len(buy_zones), "sell_zone_count": len(sell_zones),
        "zones_within_2_atr": len(within_2), "zones_within_4_atr": len(within_4),
        "zones_meeting_score_threshold": len(score_pass),
        "zones_meeting_current_plan_distance_and_score": len(both),
        "current_distance_filter_atr": MAX_PLAN_DISTANCE_ATR,
        "current_minimum_score": MIN_PLAN_ZONE_SCORE,
        "nearest_buy_zone_distance_atr": min((z.get("distance_atr", 1e99) for z in buy_zones), default=None),
        "nearest_sell_zone_distance_atr": min((z.get("distance_atr", 1e99) for z in sell_zones), default=None),
        "explanation": (
            "عدد المناطق المعروضة لا يعني وجود إعداد مؤكد. تُعرض المناطق القريبة والبعيدة للسياق، "
            "ويُفصل بين قرب المنطقة وجودة المنطقة والتأكيد الهيكلي."
        )
    }

def build_research_candidate(zone: dict, side: str, current: float,
                             volatility: float, liquidity: dict,
                             primary_candles: List[dict], opposing_zones: List[dict],
                             directional_bias: str,
                             timeframe_analysis: Optional[dict] = None,
                             data_blocked: bool = False) -> dict:
    """Build a transparent paper-research scenario without pretending it is executable."""
    low, high = float(zone["low"]), float(zone["high"])
    entry = (low + high) / 2.0
    if volatility <= 0 or high <= low:
        return {}
    evidence = confirmation_evidence(primary_candles, zone, side, volatility,
                                      liquidity, directional_bias)
    source_atr = float(zone.get("source_atr") or volatility)
    stop_buffer = source_atr * STOP_BUFFER_ATR
    stop = low - stop_buffer if side == "BUY" else high + stop_buffer
    risk = abs(entry - stop)
    targets, target_source = select_targets(side, entry, risk, liquidity,
                                            opposing_zones, volatility, source_atr)
    # Do not synthesize target prices. If no observed liquidity/zone boundary
    # exists, keep targets empty and mark the candidate as lacking a target.
    tf_count = len(set(zone.get("timeframes", [])))
    confirmation_score = float(evidence.get("confirmation_score", 0))
    alignment = directional_bias == ("BULLISH" if side == "BUY" else "BEARISH")
    freshness = max(0.0, 1.0 - float(zone.get("age_candles", 999)) / 180.0)
    tf_analysis = timeframe_analysis or {}
    expected_direction = "BULLISH" if side == "BUY" else "BEARISH"
    tf_rows = {}
    aligned_tfs = 0
    contradictory_tfs = 0
    assessed_tfs = 0
    aligned_names, opposed_names, contradictory_names = [], [], []
    opposite_direction = "BEARISH" if side == "BUY" else "BULLISH"
    for tf in TIMEFRAMES:
        item = tf_analysis.get(tf)
        if not item:
            tf_rows[tf] = {"available": False, "status": "DATA_UNAVAILABLE"}
            continue
        structure = item.get("structure", {})
        direction = item.get("direction", structure.get("direction"))
        contradiction = bool(item.get("structure_consistency", {}).get("contradiction"))
        assessed_tfs += 1
        if direction == expected_direction and not contradiction:
            aligned_tfs += 1
            aligned_names.append(tf)
        elif direction == opposite_direction:
            opposed_names.append(tf)
        if contradiction:
            contradictory_tfs += 1
            contradictory_names.append(tf)
        tf_rows[tf] = {
            "available": True,
            "direction": direction,
            "bos": structure.get("bos"),
            "choch": structure.get("choch"),
            "contradiction": contradiction,
            "latest_close": item.get("latest_close"),
            "swing_high": (structure.get("swing_high") or {}).get("price"),
            "swing_low": (structure.get("swing_low") or {}).get("price")
        }
    tf_alignment_ratio = round(aligned_tfs / assessed_tfs, 3) if assessed_tfs else 0.0
    checks = evidence.get("checks", {})
    check_labels = {
        "zone_touched_recently": "لمس المنطقة حديثًا",
        "rejection_candle": "شمعة رفض",
        "directional_displacement": "إزاحة سعرية في اتجاه الإعداد",
        "fresh_bos": "كسر هيكلي BOS حديث",
        "fresh_choch": "تغير سلوك CHoCH حديث",
        "liquidity_sweep": "سحب سيولة مؤكد",
        "higher_timeframe_alignment": "توافق الاتجاه الأعلى"
    }
    met_conditions = [label for key, label in check_labels.items() if checks.get(key)]
    missing_conditions = [label for key, label in check_labels.items() if not checks.get(key)]
    opposite_bias = "BEARISH" if side == "BUY" else "BULLISH"
    execution_checks = {
        "zone_score_threshold": float(zone.get("score", 0)) >= MIN_PLAN_ZONE_SCORE,
        "execution_distance_threshold": abs(current-entry) / volatility <= MAX_PLAN_DISTANCE_ATR,
        "valid_zone_geometry": high > low and float(zone.get("source_atr") or volatility) > 0
                              and (high-low) <= float(zone.get("source_atr") or volatility) * 2.2,
        "countertrend_reversal_rule": not (directional_bias == opposite_bias and not evidence.get("reversal_confirmed")),
        "valid_observed_target": bool(targets) and target_source != "NO_VALID_OBSERVED_TARGET",
        "minimum_target_rr": bool(targets and risk > 0 and abs(targets[0]-entry) / risk >= 1.35),
        "confirmation_complete_for_activation": bool(evidence.get("confirmed")),
        "data_integrity": not data_blocked
    }
    execution_missing = [key for key, passed in execution_checks.items() if not passed]
    quality_score = (0.45 * float(zone.get("score", 0)) +
                     8.0 * min(tf_count, 4) +
                     25.0 * confirmation_score +
                     7.0 * freshness +
                     (5.0 if alignment else 0.0))
    quality_score = round(min(100.0, quality_score), 1)
    impulse = max(0.0, min(1.0, float(zone.get("impulse_strength", 0) or 0)))
    reaction = max(0.0, min(1.0, float(zone.get("reaction_strength", 0) or 0)))
    # Setup strength deliberately excludes live confirmation so a strong distant
    # level is not demoted merely because price has not reached it yet.
    setup_strength = round(min(100.0, max(0.0,
        0.40 * float(zone.get("score", 0)) +
        20.0 * tf_alignment_ratio +
        10.0 * freshness +
        10.0 * impulse +
        5.0 * reaction +
        (10.0 if alignment else 0.0) +
        5.0 * min(tf_count / 3.0, 1.0)
    )), 1)
    strong = (setup_strength >= MIN_STRONG_ENTRY_STRENGTH and
              float(zone.get("score", 0)) >= 65 and
              zone.get("reference_basis") != "CONFIRMED_15MIN_SWING_REFERENCE_NOT_ORDER_BLOCK")
    rocket = (setup_strength >= MIN_ROCKET_ENTRY_STRENGTH and
              float(zone.get("score", 0)) >= 78 and tf_count >= 2 and
              confirmation_score >= 0.55 and
              bool(checks.get("liquidity_sweep")) and
              bool(checks.get("directional_displacement")) and
              bool(checks.get("fresh_bos") or checks.get("fresh_choch")))
    if data_blocked:
        execution_status = "DATA_REVIEW_REQUIRED"
    elif not execution_checks["execution_distance_threshold"]:
        execution_status = "WAITING_FOR_PRICE"
    elif not execution_checks["zone_score_threshold"] or not execution_checks["valid_zone_geometry"]:
        execution_status = "NOT_ELIGIBLE_UNDER_CURRENT_EXECUTION_FILTERS"
    elif not execution_checks["confirmation_complete_for_activation"]:
        execution_status = "WAITING_FOR_CONFIRMATION"
    elif execution_missing:
        execution_status = "CONDITIONAL_REVIEW_REQUIRED"
    else:
        execution_status = "CONDITIONALLY_CONFIRMED_NOT_AUTO_EXECUTABLE"
    return {
        "side": side,
        "entry_label": "منطقة الدخول المرجعية",
        "entry_zone": {"low": round(low, 5), "high": round(high, 5)},
        "entry_reference": round(entry, 5),
        "entry_reference_method": "ZONE_MIDPOINT_REFERENCE_NOT_CONFIRMED_EXECUTION_TICK",
        "distance_from_current": round(abs(current-entry), 5),
        "distance_atr": round(abs(current-entry)/volatility, 2),
        "stop_loss_reference": round(stop, 5),
        "targets": [{"name": f"TP{i+1}", "price": round(float(price), 5),
                     "points": round(abs(float(price) - entry), 2),
                     "rr": round(abs(float(price) - entry) / risk, 2) if risk else None}
                    for i, price in enumerate(targets)],
        "target_method": target_source,
        "first_obstacle": first_obstacle(side, entry, liquidity, opposing_zones),
        "first_target_rr": round(abs(targets[0]-entry)/risk, 2) if targets and risk else None,
        "source_atr": round(source_atr, 5),
        "distance_source_atr": round(abs(current-entry)/source_atr, 2) if source_atr > 0 else None,
        "risk_points": round(risk, 5),
        "rr_reliable": bool(targets and risk > 0 and 1.35 <= abs(targets[0]-entry)/risk <= MAX_RELIABLE_RR
                            and target_source != "NO_VALID_OBSERVED_TARGET"),
        "stop_basis": f"zone edge + {STOP_BUFFER_ATR} x ATR of the zone's own timeframe",
        "zone_score": zone.get("score"),
        "research_quality_score": quality_score,
        "setup_strength_score": setup_strength,
        "strength_grade": "STRONG" if strong else "MODERATE" if setup_strength >= 55 else "WEAK",
        "is_strong_entry_candidate": strong,
        "is_rocket_candidate": rocket,
        "research_grade": "STRONG_CONFLUENCE_WATCH" if strong else "WATCH_ONLY_EVIDENCE_INCOMPLETE",
        "zone_timeframes": zone.get("timeframes", []),
        "source_zones": zone.get("source_zones", []),
        "timeframe_analysis": tf_rows,
        "timeframe_alignment": {
            "expected_direction": expected_direction,
            "aligned_timeframes": aligned_tfs,
            "assessed_timeframes": assessed_tfs,
            "alignment_ratio": tf_alignment_ratio,
            "contradictory_timeframes": contradictory_tfs,
            "aligned_names": aligned_names,
            "opposed_names": opposed_names,
            "contradictory_names": contradictory_names
        },
        "confirmation": evidence,
        "conditions_met": met_conditions,
        "conditions_missing": missing_conditions,
        "execution_eligibility_checks": execution_checks,
        "execution_blockers": execution_missing,
        "execution_status": execution_status,
        "execution_ready": not execution_missing,
        "discovery_status": "STRONG_ENTRY_CANDIDATE" if strong else "RESEARCH_CANDIDATE",
        "directional_alignment": alignment,
        "zone_age_candles": zone.get("age_candles"),
        "zone_tests": zone.get("tests"),
        "reference_basis": zone.get("reference_basis", "DEMAND_SUPPLY_ZONE"),
        "status": "PAPER_RESEARCH_ONLY_NOT_AN_EXECUTION_SIGNAL",
        "limitations": [
            "لا توجد منطقة مضمونة أو مستحيلة الكسر.",
            "التقييم الفني ليس احتمال ربح.",
            "الأهداف تُختار من مستويات سيولة/مناطق مقابلة مرصودة وبحد أدنى للمسافة؛ لا تُنشأ أهداف سعرية حسابية."
        ]
    }


def build_pivot_reference_zones(candles: List[dict], current: float,
                                volatility: float, side: str) -> List[dict]:
    """Deprecated: pivot prices are exposed as exact swing points, not fabricated ATR bands."""
    return []


def build_candidate_map(current: float, volatility: float,
                        buy_zones: List[dict], sell_zones: List[dict],
                        liquidity: dict, primary_candles: List[dict],
                        directional_bias: str,
                        timeframe_analysis: Optional[dict] = None,
                        data_blocked: bool = False,
                        conditions: Optional[dict] = None) -> dict:
    buy_source = list(buy_zones)
    sell_source = list(sell_zones)

    def usable(items: List[dict]) -> List[dict]:
        return [z for z in items
                if (z.get("width_atr") is None or z["width_atr"] <= 2.2)
                and (z.get("distance_atr") is None or z["distance_atr"] <= MAX_MONITOR_ZONE_DISTANCE_ATR)]
    # No synthetic pivot bands: if no validated OHLC-derived demand/supply
    # zone exists, report no zone rather than inventing ATR-based boundaries.
    buy = [build_research_candidate(z, "BUY", current, volatility, liquidity,
                                   primary_candles, usable(sell_source), directional_bias,
                                   timeframe_analysis, data_blocked)
           for z in buy_source]
    sell = [build_research_candidate(z, "SELL", current, volatility, liquidity,
                                    primary_candles, usable(buy_source), directional_bias,
                                    timeframe_analysis, data_blocked)
            for z in sell_source]
    buy = [x for x in buy if x]
    sell = [x for x in sell if x]
    for item in buy + sell:
        item.update(grade_candidate(item, conditions))
        item["wide_zone"] = bool(next((z.get("wide_zone") for z in (buy_source if item["side"] == "BUY" else sell_source)
                                       if abs(float(z["low"]) - float(item["entry_zone"]["low"])) < 1e-3), False))
        item["tier"] = classify_candidate_tier(item, conditions, data_blocked)
        item["is_rocket_candidate"] = item["tier"] == "ROCKET"
        item["is_strong_entry_candidate"] = item["tier"] in ("ROCKET", "STRONG")
        item["discovery_status"] = {"ROCKET": "ROCKET_CANDIDATE", "STRONG": "NEAR_STRONG_CANDIDATE"}.get(
            item["tier"], "FAR_CONTEXT_CANDIDATE")
    rank = lambda x: (
        {"ROCKET": 3, "STRONG": 2}.get(x.get("tier"), 1),
        x.get("conviction_score", 0),
        x.get("setup_strength_score", 0),
        x.get("zone_score", 0),
        x.get("timeframe_alignment", {}).get("alignment_ratio", 0),
        x.get("confirmation", {}).get("confirmation_score", 0),
        bool(x.get("confirmation", {}).get("confirmed")),
        -x.get("distance_atr", 999)
    )
    buy.sort(key=rank, reverse=True)
    sell.sort(key=rank, reverse=True)
    def split(items):
        rockets = [x for x in items if x.get("is_rocket_candidate")]
        strong = [x for x in items if x.get("is_strong_entry_candidate")]
        return {
            "best_research_candidate": items[0] if items else None,
            "nearest_candidate": min(items, key=lambda x: x["distance_atr"]) if items else None,
            "ranked_candidates": items,
            "strong_candidates": strong,
            "rocket_candidates": rockets,
            "candidate_count": len(items),
            "strong_candidate_count": len(strong),
            "rocket_candidate_count": len(rockets)
        }
    return {
        "mode": "DISCOVERY_SEPARATE_FROM_EXECUTION",
        "buy": split(buy), "sell": split(sell),
        "selection_policy": "All detected candidates are retained, including distant levels; ranked primarily by setup strength, then zone quality, timeframe alignment, confirmation and proximity. Confirmation does not delete or demote an otherwise strong distant setup. This ranking is not a win probability.",
        "watchlist_policy": "Discovery is independent from execution eligibility. Missing conditions and distance/geometry blockers are reported on each candidate; they do not delete the candidate.",
        "strength_policy": "setup_strength_score measures technical setup characteristics without treating confirmation as a prerequisite; it is not a win probability.",
        "rocket_policy": "ROCKET = confirmed REVERSAL (touch + rejection + displacement + liquidity sweep + fresh CHoCH) on a zone from 4h or higher, near price (within NEAR_SOURCE_ATR of the zone's own timeframe ATR), enough aligned timeframes, reliable RR, and tradable market conditions (open, active session, not quiet, no news window). STRONG = near + zone score >= 65 but confirmation incomplete. FAR = everything else (context only).",
        "no_candidate_reason": {
            "buy": "لم تُستخرج منطقة طلب أو قاع محوري مؤكد أسفل السعر من بيانات 15 دقيقة." if not buy else None,
            "sell": "لم تُستخرج منطقة عرض أو قمة محورية مؤكدة أعلى السعر من بيانات 15 دقيقة." if not sell else None
        }
    }


def selection_score(candidate: dict) -> float:
    """Evidence-first ordering score. Not a probability."""
    distance = float(candidate.get("distance_source_atr", candidate.get("distance_atr", 999)) or 0)
    conviction = float(candidate.get("conviction_score", candidate.get("setup_strength_score", 0)) or 0)
    quality = float(candidate.get("zone_score", 0) or 0)
    confirmation = float((candidate.get("confirmation") or {}).get("confirmation_score", 0) or 0)
    alignment = float((candidate.get("timeframe_alignment") or {}).get("alignment_ratio", 0) or 0)
    proximity = max(0.0, 1.0 - min(distance, MAX_MONITOR_ZONE_DISTANCE_ATR) / MAX_MONITOR_ZONE_DISTANCE_ATR)
    return round(0.40 * conviction + 0.25 * quality + 10.0 * confirmation +
                 10.0 * alignment + 5.0 * proximity, 3)


def zone_gap(a: dict, b: dict) -> float:
    """Edge-to-edge distance between two zones; negative or zero = overlap/touch."""
    return max(float(a["low"]), float(b["low"])) - min(float(a["high"]), float(b["high"]))


def arbitrate_candidates(candidate_map: dict, atr15: float,
                         straddling_zones: Optional[List[dict]] = None) -> dict:
    """Single decision point: every candidate gets one lifecycle status that all
    report sections read. Prices are never moved."""
    conflicts: List[dict] = []
    every: List[dict] = []
    for key in ("buy", "sell"):
        for n, c in enumerate(candidate_map.get(key, {}).get("ranked_candidates", []), 1):
            c["zone_id"] = f"{key.upper()}-{n}"
            c["selection_score"] = selection_score(c)
            every.append(c)
    every.sort(key=lambda c: (-c["selection_score"], c["distance_atr"], c["zone_id"]))

    def mark(c: dict, status: str, reason: str, ref: Optional[str] = None) -> None:
        c["lifecycle"] = {"status": status, "reason_ar": reason, "related_zone_id": ref}

    survivors: Dict[str, List[dict]] = {"BUY": [], "SELL": []}
    duplicate_gap = max(DUPLICATE_GAP_MIN, DUPLICATE_GAP_ATR * atr15)
    for c in every:
        z = c["entry_zone"]
        source_atr = float(c.get("source_atr") or atr15)
        if (z["high"] - z["low"]) / source_atr > 2.2:
            mark(c, "EXCLUDED_WIDTH", "عرض المنطقة أكبر من 2.2 ATR لفريمها")
            continue
        if c["distance_atr"] > MAX_MONITOR_ZONE_DISTANCE_ATR:
            mark(c, "EXCLUDED_DISTANCE", "خارج نطاق المراقبة")
            continue
        twin = next((k for k in survivors[c["side"]]
                     if zone_gap(z, k["entry_zone"]) <= duplicate_gap), None)
        if twin:
            mark(c, "MERGED_DUPLICATE", "نفس المنطقة أو ملاصقة لمنطقة أقوى في نفس الاتجاه", twin["zone_id"])
            twin.setdefault("merged_zone_ids", []).append(c["zone_id"])
            continue
        mark(c, "ACCEPTED", "منطقة مستقلة")
        survivors[c["side"]].append(c)

    ordered = sorted(survivors["BUY"] + survivors["SELL"],
                     key=lambda c: (-c["selection_score"], c["distance_atr"], c["zone_id"]))
    placed: List[dict] = []
    for c in ordered:
        z = c["entry_zone"]
        inside = next((o for o in straddling_zones or []
                       if o["side"] != c["side"] and zone_gap(z, o) <= 0), None)
        if inside:
            mark(c, "CONFLICT_UNRESOLVED", "متداخلة مع منطقة معاكسة غير مكسورة السعر واقف عندها")
            conflicts.append({"zone_ids": [c["zone_id"]], "zone": z,
                              "opposing_zone": {"low": inside["low"], "high": inside["high"],
                                                "timeframe": inside.get("timeframe")},
                              "resolution": "UNRESOLVED"})
            placed.append(c)
            continue
        clashes = []
        for o in placed:
            if o["side"] == c["side"]:
                continue
            ref_atr = max(atr15, min(float(c.get("source_atr") or atr15), float(o.get("source_atr") or atr15)))
            if zone_gap(z, o["entry_zone"]) < CONFLICT_GAP_ATR * ref_atr:
                clashes.append(o)
        if not clashes:
            placed.append(c)
            continue
        best = max(clashes, key=lambda o: o["selection_score"])
        unresolved = best["selection_score"] - c["selection_score"] < CONFLICT_SCORE_MARGIN
        conflicts.append({"zone_ids": [best["zone_id"], c["zone_id"]],
                          "zone": z, "opposing_zone": best["entry_zone"],
                          "gap_points": round(zone_gap(z, best["entry_zone"]), 2),
                          "resolution": "UNRESOLVED" if unresolved else "STRONGER_KEPT",
                          "kept_zone_id": None if unresolved else best["zone_id"]})
        if unresolved:
            for o in clashes:
                mark(o, "CONFLICT_UNRESOLVED", "تعارض BUY/SELL بدرجتين متقاربتين", c["zone_id"])
            mark(c, "CONFLICT_UNRESOLVED", "تعارض BUY/SELL بدرجتين متقاربتين", best["zone_id"])
            placed.append(c)
        else:
            mark(c, "DEMOTED_TO_WATCH", "قريبة/متداخلة مع منطقة معاكسة أقوى — مستوى مراقبة فقط", best["zone_id"])

    funnel: Dict[str, dict] = {}
    for key in ("buy", "sell"):
        side = candidate_map.get(key, {})
        items = side.get("ranked_candidates", [])
        accepted = sorted((c for c in items if c["lifecycle"]["status"] == "ACCEPTED"),
                          key=lambda c: -c["selection_score"])
        for c in items:
            if c["lifecycle"]["status"] != "ACCEPTED":
                c["tier"] = "WATCH"
                c["is_rocket_candidate"] = c["is_strong_entry_candidate"] = False
                c["discovery_status"] = c["lifecycle"]["status"]
                c["execution_ready"] = False
                c["execution_status"] = c["lifecycle"]["status"]
        side["primary_entry_id"] = accepted[0]["zone_id"] if accepted else None
        side["accepted_candidates"] = accepted
        side["best_research_candidate"] = accepted[0] if accepted else None
        side["nearest_candidate"] = min(accepted, key=lambda c: c["distance_atr"]) if accepted else None
        side["strong_candidates"] = [c for c in accepted if c["is_strong_entry_candidate"]]
        side["rocket_candidates"] = [c for c in accepted if c["is_rocket_candidate"]]
        side["strong_candidate_count"] = len(side["strong_candidates"])
        side["rocket_candidate_count"] = len(side["rocket_candidates"])
        counts: Dict[str, int] = {}
        for c in items:
            counts[c["lifecycle"]["status"]] = counts.get(c["lifecycle"]["status"], 0) + 1
        funnel[key] = {"detected": len(items), **counts}
    candidate_map["conflicts"] = conflicts
    candidate_map["funnel"] = funnel
    return candidate_map


def accepted_zones(candidate_map: dict, key: str, zones: List[dict]) -> List[dict]:
    """Operational zone dicts that survived arbitration."""
    ok = {(c["entry_zone"]["low"], c["entry_zone"]["high"])
          for c in candidate_map.get(key, {}).get("accepted_candidates", [])}
    return [z for z in zones if (round(z["low"], 5), round(z["high"], 5)) in ok]


def unswept_swings(candles: List[dict], tf: str) -> List[dict]:
    highs, lows = pivots(candles)
    out = [{"price": p["price"], "type": "SWING_HIGH", "timeframe": tf} for p in highs
           if all(c["high"] <= p["price"] for c in candles[p["index"] + 1:])]
    out += [{"price": p["price"], "type": "SWING_LOW", "timeframe": tf} for p in lows
            if all(c["low"] >= p["price"] for c in candles[p["index"] + 1:])]
    return out


def first_obstacle(side: str, entry: float, liquidity: dict, opposing_zones: List[dict]) -> Optional[dict]:
    """Nearest observed level that may stall the move. Watch level, not a target."""
    up = side == "BUY"
    levels = [(z["low"] if up else z["high"], "OPPOSING_ZONE") for z in opposing_zones]
    want = ("EQUAL_HIGHS", "SWING_HIGH") if up else ("EQUAL_LOWS", "SWING_LOW")
    for key in ("equal_highs", "equal_lows", "higher_timeframe_pools", "swing_targets"):
        levels += [(p["price"], p["type"]) for p in liquidity.get(key, [])
                   if p.get("type") in want and p.get("timeframe") not in CONTEXT_TIMEFRAMES]
    ahead = [x for x in levels if (x[0] > entry if up else x[0] < entry)]
    if not ahead:
        return None
    price, source = min(ahead, key=lambda x: abs(x[0] - entry))
    return {"price": round(price, 5), "source": source, "points": round(abs(price - entry), 2),
            "role": "WATCH_LEVEL_NOT_A_TARGET"}


def _plan_rank(plan: dict) -> tuple:
    confirmation = plan.get("entry_basis", {}).get("confirmation", {})
    evidence_score = confirmation.get("confirmation_score", 0)
    aligned = bool(plan.get("entry_basis", {}).get("directional_alignment"))
    tf_count = len(plan.get("zone_timeframes", []))
    # Confirmed evidence first, then zone quality, confluence and proximity.
    return (
        bool(confirmation.get("confirmed")),
        evidence_score,
        aligned,
        plan.get("zone_score", 0),
        tf_count,
        -plan.get("distance_atr", 999)
    )


def analyze_market(frames: Dict[str, List[dict]], quality: dict,
                   live_quote: Optional[dict] = None,
                   now: Optional[datetime] = None,
                   news_events: Optional[List[dict]] = None) -> dict:
    primary = frames["15min"]
    quote_valid = bool(live_quote and live_quote.get("valid"))
    current = live_quote["price"] if quote_valid else primary[-1]["close"]
    per_tf, votes = {}, {"BULLISH": 0, "BEARISH": 0, "RANGE": 0}
    weights = {"1month": 5, "1week": 4, "1day": 3, "4h": 2, "1h": 1, "15min": 0}
    weighted_votes = {"BULLISH": 0, "BEARISH": 0, "RANGE": 0}
    all_zones = {"BUY": [], "SELL": []}
    excluded_raw: List[dict] = []
    for tf in TIMEFRAMES:
        candles = frames.get(tf, [])
        if len(candles) < MIN_COMPLETE_CANDLES:
            continue
        structure = structure_summary(candles)
        volatility = atr(candles)
        weight = weights[tf]
        per_tf[tf] = {
            "direction": structure["direction"],
            "bos": structure["bos"], "choch": structure["choch"],
            "atr": round(volatility, 5),
            "latest_close": round(candles[-1]["close"], 5),
            "latest_datetime": candles[-1]["datetime"],
            "latest_candle_close_time": candle_end_time(
                datetime.fromtimestamp(candles[-1]["_ts"], tz=timezone.utc), tf).isoformat(),
            "structure": structure,
            "structure_consistency": {
                "contradiction": bool(
                    (structure.get("direction") == "BULLISH" and structure.get("bos") == "BEARISH_BOS") or
                    (structure.get("direction") == "BEARISH" and structure.get("bos") == "BULLISH_BOS") or
                    (structure.get("direction") == "BULLISH" and structure.get("choch") == "BEARISH_CHOCH") or
                    (structure.get("direction") == "BEARISH" and structure.get("choch") == "BULLISH_CHOCH")
                ),
                "note": "A fresh opposite BOS/CHoCH against pivot direction is a transition conflict; it is not silently treated as agreement."
            },
            "direction_weight": weight
        }
        vote_dir = structure["direction"]
        vote_note = None
        if CONTRADICTION_VOTES_FRESH_BREAK and per_tf[tf]["structure_consistency"]["contradiction"]:
            if structure.get("bos") == "BEARISH_BOS" or structure.get("choch") == "BEARISH_CHOCH":
                vote_dir = "BEARISH"
            elif structure.get("bos") == "BULLISH_BOS" or structure.get("choch") == "BULLISH_CHOCH":
                vote_dir = "BULLISH"
            if vote_dir != structure["direction"]:
                vote_note = "الفريم ده بيعدّي بتحول — الصوت اتحسب لاتجاه الكسر الجديد مش الاتجاه القديم"
        per_tf[tf]["vote_direction"] = vote_dir
        per_tf[tf]["vote_note"] = vote_note
        votes[vote_dir] += 1
        weighted_votes[vote_dir] += weight
        if tf in OPERATIONAL_TIMEFRAMES:
            for side in ("BUY", "SELL"):
                all_zones[side].extend(build_zones(candles, current, side, tf, excluded_raw))

    current_vol = atr(primary)
    conditions = build_market_conditions(frames, current_vol, now, news_events, quote_valid)
    available_weights = {tf: weights[tf] for tf in per_tf}
    total_weight = sum(available_weights.values())
    winning_bias = max(weighted_votes, key=weighted_votes.get)
    weighted_alignment = round(weighted_votes[winning_bias] / total_weight, 3) if total_weight else 0.0
    bias = winning_bias if weighted_alignment >= 0.52 else "NEUTRAL"
    liquidity = liquidity_map(primary, current, current_vol, timeframe="15min")

    htf_pools = []
    for tf in ("1h", "4h", "1day", "1week", "1month"):
        if tf not in per_tf:
            continue
        tf_liq = liquidity_map(frames[tf], current, atr(frames[tf]), timeframe=tf)
        for key in ("equal_highs", "equal_lows"):
            for pool in tf_liq[key]:
                htf_pools.append({**pool, "timeframe": tf,
                                  "source": "OHLC_EQUAL_PIVOTS",
                                  "liquidity_data_type": "INFERRED_FROM_CANDLE_PRICE_ACTION_NOT_ORDER_BOOK"})
    liquidity["higher_timeframe_pools"] = htf_pools[:120]
    liquidity["swing_targets"] = [s for tf in SWING_TARGET_TIMEFRAMES if tf in per_tf
                                  for s in unswept_swings(frames[tf], tf)]
    liquidity["context_timeframe_pools"] = [
        p for p in htf_pools if p.get("timeframe") in CONTEXT_TIMEFRAMES
    ]
    operational_htf_pools = [
        p for p in htf_pools if p.get("timeframe") in OPERATIONAL_TIMEFRAMES
    ]
    htf_above = sorted((p for p in operational_htf_pools if p["price"] > current), key=lambda p:p["price"])
    htf_below = sorted((p for p in operational_htf_pools if p["price"] < current), key=lambda p:p["price"], reverse=True)
    local_above = liquidity.get("nearest_above")
    local_below = liquidity.get("nearest_below")
    above_candidates = ([local_above] if local_above else []) + htf_above
    below_candidates = ([local_below] if local_below else []) + htf_below
    liquidity["nearest_above"] = min(above_candidates, key=lambda p:p["price"]) if above_candidates else None
    liquidity["nearest_below"] = max(below_candidates, key=lambda p:p["price"]) if below_candidates else None
    _all_pools = (list(liquidity.get("equal_highs", [])) + list(liquidity.get("equal_lows", [])) + operational_htf_pools)
    _act_above = [p for p in _all_pools if p.get("status_relative_to_price") == "ACTIVE_ABOVE_PRICE"]
    _act_below = [p for p in _all_pools if p.get("status_relative_to_price") == "ACTIVE_BELOW_PRICE"]
    liquidity["nearest_active_above"] = min(_act_above, key=lambda p: p["price"]) if _act_above else None
    liquidity["nearest_active_below"] = max(_act_below, key=lambda p: p["price"]) if _act_below else None
    for name, kind, pick, status in (
            ("nearest_active_buy_side", "EQUAL_HIGHS", min, "ACTIVE_ABOVE_PRICE"),
            ("nearest_active_sell_side", "EQUAL_LOWS", max, "ACTIVE_BELOW_PRICE")):
        found = [p for p in _all_pools if p.get("type") == kind and p.get("status_relative_to_price") == status]
        liquidity[name] = pick(found, key=lambda p: p["price"]) if found else None
        liquidity[name + "_note"] = None if found else (
            f"لا يوجد {kind} نشط على 15د/1س/4س في الجهة المطلوبة من السعر")

    buy_zones = combine_zone_confluence(all_zones["BUY"])
    sell_zones = combine_zone_confluence(all_zones["SELL"])
    for side_zones in (buy_zones, sell_zones):
        for zone in side_zones:
            zone["mid"] = round((zone["low"] + zone["high"]) / 2, 5)
            zone["distance"] = round(abs(current - zone["mid"]), 5)
            zone["distance_atr"] = round(zone["distance"] / current_vol, 2) if current_vol else None
            zone["width_atr_current"] = round((zone["high"] - zone["low"]) / current_vol, 2) if current_vol else None
            source_atr = float(zone.get("source_atr") or current_vol or 0)
            zone["width_atr"] = round((zone["high"] - zone["low"]) / source_atr, 2) if source_atr > 0 else None
            zone["distance_atr_current"] = zone.get("distance_atr")
            tf_count = len(set(zone.get("timeframes", [])))
            # Multi-timeframe bonus is applied once, in combine_zone_confluence.
            zone["strength_label"] = "STRONG" if zone["score"] >= 78 else "MODERATE" if zone["score"] >= 65 else "WEAK"

    # Keep every detected confluence zone for the watchlist before execution-quality filters.
    # Distance and zone-width failures are displayed as blockers, not silently discarded.
    buy_watch_zones = list(buy_zones)
    sell_watch_zones = list(sell_zones)
    rejected_width_zones = {
        "buy": sum(1 for z in buy_zones if z.get("width_atr") is None or z["width_atr"] > 2.2),
        "sell": sum(1 for z in sell_zones if z.get("width_atr") is None or z["width_atr"] > 2.2)
    }
    for side_name, side_zones in (("BUY", buy_zones), ("SELL", sell_zones)):
        for z in side_zones:
            if z.get("width_atr") is None or z["width_atr"] > 2.2:
                excluded_raw.append({
                    "side": side_name, "timeframe": "+".join(z.get("timeframes", [])),
                    "low": z["low"], "high": z["high"], "mid": z["mid"],
                    "reason_code": "WIDTH_FILTER",
                    "reason_ar": "عرض المنطقة أكبر من 2.2 ATR — مستبعدة من ترشيح المناطق التشغيلية",
                    "age_candles": z.get("age_candles")
                })
    buy_zones = [z for z in buy_zones if z.get("width_atr") is not None and z["width_atr"] <= 2.2]
    sell_zones = [z for z in sell_zones if z.get("width_atr") is not None and z["width_atr"] <= 2.2]
    rejected_extreme_zones = {
        "buy": sum(1 for z in buy_zones if z.get("distance_atr", 1e99) > MAX_MONITOR_ZONE_DISTANCE_ATR),
        "sell": sum(1 for z in sell_zones if z.get("distance_atr", 1e99) > MAX_MONITOR_ZONE_DISTANCE_ATR)
    }
    for side_name, side_zones in (("BUY", buy_zones), ("SELL", sell_zones)):
        for z in side_zones:
            if z.get("distance_atr") is None or z["distance_atr"] > MAX_MONITOR_ZONE_DISTANCE_ATR:
                excluded_raw.append({
                    "side": side_name, "timeframe": "+".join(z.get("timeframes", [])),
                    "low": z["low"], "high": z["high"], "mid": z["mid"],
                    "reason_code": "OUTSIDE_MONITOR_RANGE",
                    "reason_ar": f"بعيدة عن السعر المرجعي بأكثر من {MAX_MONITOR_ZONE_DISTANCE_ATR} ATR — محفوظة كسجل مستبعد",
                    "age_candles": z.get("age_candles")
                })
    buy_zones = [z for z in buy_zones if z.get("distance_atr") is not None and z["distance_atr"] <= MAX_MONITOR_ZONE_DISTANCE_ATR]
    sell_zones = [z for z in sell_zones if z.get("distance_atr") is not None and z["distance_atr"] <= MAX_MONITOR_ZONE_DISTANCE_ATR]
    buy_zones.sort(key=lambda z: (-z["score"], z["distance"]))
    sell_zones.sort(key=lambda z: (-z["score"], z["distance"]))
    buy_groups = zone_collections(sorted(buy_zones, key=lambda z: (z["distance"], -z["score"])), current_vol)
    sell_groups = zone_collections(sorted(sell_zones, key=lambda z: (z["distance"], -z["score"])), current_vol)

    discovery_map = build_candidate_map(
        current, current_vol, buy_watch_zones, sell_watch_zones,
        liquidity, primary, bias, per_tf, quality["analysis_blocked"], conditions)
    straddling = [x for x in excluded_raw if x.get("reason_code") == "WRONG_SIDE"
                  and x["low"] <= current <= x["high"]]
    arbitrate_candidates(discovery_map, current_vol, straddling)
    clean_buy = accepted_zones(discovery_map, "buy", buy_zones)
    clean_sell = accepted_zones(discovery_map, "sell", sell_zones)

    # Legacy execution plan: built only from arbitrated zones.
    plans = []
    for side, own, other in (("BUY", clean_buy, clean_sell), ("SELL", clean_sell, clean_buy)):
        for z in sorted(own, key=lambda z: (-z["score"], z["distance"])):
            plan = make_trade_plan(z, side, current, current_vol, liquidity,
                                   quality["analysis_blocked"], primary, other, bias)
            if plan:
                plans.append(plan)
    plans.sort(key=_plan_rank, reverse=True)
    candidate_plans = plans
    best_plan = plans[0] if plans else None
    buy_plan = best_plan if best_plan and best_plan["side"] == "BUY" else None
    sell_plan = best_plan if best_plan and best_plan["side"] == "SELL" else None
    strong_discoveries = (discovery_map["buy"]["strong_candidates"] +
                          discovery_map["sell"]["strong_candidates"])
    path = build_price_path(current, current_vol, per_tf["15min"]["structure"],
                            liquidity, clean_buy, clean_sell)
    stale = (not quote_valid and
             (quality.get("timeframes", {}).get("15min", {}).get("freshness_status") == "STALE"))
    if quality["analysis_blocked"]:
        decision = "DATA_INVALID"
    elif stale:
        decision = "DATA_STALE_NO_EXECUTION_DECISION"
    elif discovery_map["conflicts"] and not clean_buy and not clean_sell:
        decision = "CONFLICT_NO_CLEAR_OPPORTUNITY"
    elif not clean_buy and not clean_sell:
        decision = "NO_CLEAR_OPPORTUNITY"
    elif best_plan and best_plan["entry_basis"]["confirmation"]["confirmed"]:
        decision = "CONDITIONAL_SETUP_CONFIRMED"
    elif best_plan:
        decision = "WAIT_FOR_CONFIRMATION" if best_plan["setup_status"] != "WAITING_FOR_ZONE" else "WAIT_FOR_SETUP"
    elif strong_discoveries:
        statuses = {x.get("execution_status") for x in strong_discoveries}
        if "WAITING_FOR_PRICE" in statuses:
            decision = "WAIT_FOR_PRICE"
        elif "WAITING_FOR_CONFIRMATION" in statuses:
            decision = "WAIT_FOR_CONFIRMATION"
        else:
            decision = "STRONG_OPPORTUNITIES_DETECTED_REVIEW_REQUIRED"
    else:
        # Always return a complete market read and conditional pending-area
        # analysis when data is usable. Lack of a qualifying setup is expressed
        # as a weak/monitor-only pending area (or no validated zone), never as
        # a missing-opportunity verdict. Invalid data remains a hard analysis blocker.
        decision = "PENDING_LEVELS_ANALYSIS"

    result = {
        "engine": ENGINE_NAME, "version": VERSION, "symbol": SYMBOL,
        "decision": decision, "current_price": round(current, 5),
        "price_source": "LIVE_QUOTE" if quote_valid else "LAST_15MIN_CANDLE_CLOSE_NOT_LIVE",
        "price_basis_note": ("السعر المباشر المستخدم للتحليل." if quote_valid else
                             "تم استخدام آخر إغلاق مكتمل لفريم 15 دقيقة كسعر مرجعي؛ ليس سعر تنفيذ مباشر."),
        "live_quote_required": False,
        "live_quote_max_age_seconds": LIVE_QUOTE_MAX_AGE_SECONDS,
        "live_quote": live_quote or {"valid": False, "price": None, "timestamp": None,
                                      "age_seconds": None, "reason": "LIVE_QUOTE_MISSING"},
        "market": {
            "directional_bias": bias,
            "bias_method": "Monthly/weekly/daily = context and directional/liquidity warnings; 4h/1h/15m = operational zone analysis and execution confirmation.",
            "timeframe_roles": {
                "operational_zone_timeframes": list(OPERATIONAL_TIMEFRAMES),
                "context_only_timeframes": list(CONTEXT_TIMEFRAMES),
                "context_only_outputs": ["direction", "structure", "liquidity", "conflicts", "warnings"],
                "context_timeframes_generate_operational_zones": False
            },
            "timeframe_votes": votes,
            "weighted_timeframe_votes": weighted_votes,
            "timeframe_weights": weights,
            "timeframe_alignment_score": weighted_alignment,
            "confidence_note": "Alignment score measures weighted rule agreement; it is not a win probability."
        },
        "timeframe_analysis": per_tf,
        "market_structure": {tf: item["structure"] for tf, item in per_tf.items()},
        "liquidity": liquidity,
        "reversal_zones": {
            "buy": buy_groups, "sell": sell_groups,
            "all_buy_zones": sorted(buy_zones, key=lambda z: (-z["score"], z["distance"])),
            "all_sell_zones": sorted(sell_zones, key=lambda z: (-z["score"], z["distance"]))
        },
        "scenario_ladder": build_scenario_ladder(current, liquidity, clean_buy, clean_sell, per_tf, path),
        "research_candidate_map": discovery_map,
        "structure_conflicts": [tf for tf, item in per_tf.items()
                                if item.get("structure_consistency", {}).get("contradiction")],
        "screening_summary": {**build_screening_summary(current, current_vol, buy_zones, sell_zones),
                              "max_monitor_zone_distance_atr": MAX_MONITOR_ZONE_DISTANCE_ATR,
                              "rejected_extreme_zone_count": rejected_extreme_zones,
                              "accepted_buy_count": len(clean_buy), "accepted_sell_count": len(clean_sell),
                              "conflict_count": len(discovery_map["conflicts"]),
                              "funnel": discovery_map["funnel"]},
        "entry_analysis": {
            "buy_plan": buy_plan, "sell_plan": sell_plan,
            "best_plan": best_plan,
            "buy_opportunities": [],
            "sell_opportunities": [],
            "rocket_opportunities": [],
            "candidate_count_before_selection": sum(f["detected"] for f in discovery_map["funnel"].values()),
            "legacy_plan_count": len(candidate_plans),
            "conflicts": discovery_map["conflicts"],
            "filters": {
                "maximum_distance_atr": MAX_PLAN_DISTANCE_ATR,
                "minimum_zone_score": MIN_PLAN_ZONE_SCORE,
                "one_best_candidate_only": True,
                "research_candidate_map_added": True
            },
            "note": "The legacy best_plan remains strictly filtered. research_candidate_map separately ranks every detected zone for paper research; it never authorizes execution."
        },
        "price_path": path,
        "data_integrity": build_data_integrity_diagnostics(
            per_tf, liquidity, current, "LIVE_QUOTE" if quote_valid else "LAST_15MIN_CANDLE_CLOSE_NOT_LIVE"),
        "data_validation": quality,
        "risk_notice": "Research and paper-testing only. No automatic execution; no setup is guaranteed and no score is a win probability."
    }
    result["entry_analysis"]["buy_opportunities"] = result["research_candidate_map"]["buy"]["ranked_candidates"]
    result["entry_analysis"]["sell_opportunities"] = result["research_candidate_map"]["sell"]["ranked_candidates"]
    result["entry_analysis"]["rocket_opportunities"] = sorted(
        result["research_candidate_map"]["buy"]["rocket_candidates"] +
        result["research_candidate_map"]["sell"]["rocket_candidates"],
        key=lambda x: x.get("setup_strength_score", 0), reverse=True)
    result["entry_analysis"]["discovery_policy"] = "All detected BUY and SELL candidates are shown independently of the legacy near-price best_plan. Strong and distant opportunities remain visible; execution status is explicit."
    result["entry_analysis"]["filters"]["one_best_candidate_only"] = False
    result["entry_analysis"]["filters"]["legacy_best_plan_is_single_summary"] = True
    result["entry_analysis"]["filters"]["discovery_distance_unlimited"] = True
    result["entry_analysis"]["filters"]["discovery_rank"] = "setup_strength_score_desc"
    result["entry_analysis"]["pending_orders"] = select_pending_reversal_orders(
        result["research_candidate_map"], current, current_vol, quality["analysis_blocked"] or stale)
    result["entry_analysis"]["pending_order_policy"] = (
        "One strongest nearby BUY and one strongest nearby SELL are selected independently. "
        "Near-duplicate areas are consolidated; one distinct backup may be shown below each."
    )
    result["screening_summary"]["rejected_width_zone_count"] = rejected_width_zones
    result["market_scenarios"] = build_market_scenarios(
        current, path, result["scenario_ladder"], per_tf, liquidity, result["data_integrity"])
    if stale:
        conditions["warnings"].insert(0, "⛔ شموع 15د قديمة (STALE) ومفيش سعر لحظي — مفيش قرار تنفيذي.")
        conditions["tradable"] = False
    result["market_conditions"] = conditions
    result["scenario_lead"] = build_scenario_lead(result["market"], path, per_tf, liquidity, conditions)
    result["hidden_points"] = build_hidden_points(frames, per_tf, liquidity, current)
    result = attach_market_point_targets(result)
    result["market_point_inventory"] = {
        "operational_zones": {
            "buy": result["reversal_zones"]["all_buy_zones"],
            "sell": result["reversal_zones"]["all_sell_zones"]
        },
        "inferred_liquidity_pools": liquidity.get("higher_timeframe_pools", []),
        "context_only_liquidity_pools": liquidity.get("context_timeframe_pools", []),
        "primary_15min_liquidity": {
            "equal_highs": liquidity.get("equal_highs", []),
            "equal_lows": liquidity.get("equal_lows", [])
        },
        "hidden_ohlc_levels": result["hidden_points"],
        "excluded_zones": None,
        "order_book_liquidity_available": False
    }
    result["entry_tiers"] = build_entry_tiers(result["research_candidate_map"])
    result["excluded_zones"] = build_excluded_summary(excluded_raw, current)
    result["market_point_inventory"]["excluded_zones"] = result["excluded_zones"]
    result["scenario_playbook"] = build_scenario_playbook(
        current, per_tf, liquidity, result["research_candidate_map"], result["hidden_points"],
        result["scenario_lead"])
    return result


# ---------------------------------------------------------------------------
# Human-readable report for Telegram / AI formatting node
# ---------------------------------------------------------------------------

def fmt_price(value: Any) -> str:
    return "غير متاح" if value is None else f"{float(value):,.2f}"


def format_plan(name: str, plan: Optional[dict]) -> List[str]:
    if not plan:
        return [f"{name}: لا توجد خطة مكتملة مستوفية للشروط حاليًا؛ راجع مناطق المراقبة المعلقة والأدلة قبل اعتماد أي مستوى."]
    zone = plan["entry_zone"]
    lines = [
        f"{name} ({'انعكاس' if plan.get('setup_type') == 'REVERSAL' else 'استمرار' if plan.get('setup_type') == 'CONTINUATION' else 'غير مكتمل'}):",
        f"- منطقة الدخول المرجعية: من {fmt_price(zone['low'])} إلى {fmt_price(zone['high'])}",
        f"- السعر المرجعي التحليلي: {fmt_price(plan['entry_reference'])}",
        f"- البعد عن السعر المرجعي: {plan['distance_atr']} ATR",
        f"- وقف الإبطال النظري للاختبار: {fmt_price(plan['stop_loss'])}",
        f"- مستويات القياس: " + (" | ".join(f"{x['name']} {fmt_price(x['price'])}" for x in plan["targets"])
                                  if plan["targets"] else "لا توجد مستويات كافية"),
        f"- نسبة المسافة إلى مستوى القياس الأول: {plan['first_target_rr']}",
        f"- الحالة: {plan['setup_status']}",
        f"- تقييم المنطقة: {plan['zone_score']}/100 | الفريمات: {','.join(plan['zone_timeframes'])}",
        f"- تقييم الأدلة الفنية: {plan.get('entry_basis', {}).get('confirmation', {}).get('confirmation_score', 0)} (ليس احتمال نجاح)",
        f"- التأكيد المطلوب: {plan['confirmation_required']}",
        f"- الإبطال: {plan['invalidation']}",
        "- الوضع: تحليل/اختبار افتراضي فقط — لا يوجد إذن تنفيذ."
    ]
    return lines


def build_telegram_report_legacy(result: dict) -> str:
    market = result["market"]
    quality = result["data_validation"]
    path = result["price_path"]
    decision_labels = {
        "DATA_INVALID": "توقف — بيانات غير صالحة",
        "WAIT_FOR_CONFIRMATION": "انتظار تأكيد",
        "CONDITIONAL_SETUP_CONFIRMED": "إعداد تحليلي مكتمل — اختبار افتراضي فقط",
        "WAIT_FOR_SETUP": "انتظار تكوّن الإعداد",
        "PENDING_LEVELS_ANALYSIS": "تحليل مناطق الشراء والبيع المعلقة"
    }
    direction_labels = {"BULLISH": "صاعد", "BEARISH": "هابط", "RANGE": "عرضي", "NEUTRAL": "محايد"}

    def votes_text(votes: dict) -> str:
        return " | ".join(
            f"{direction_labels.get(k, k)}: {v}"
            for k, v in (("BULLISH", votes.get("BULLISH", 0)),
                         ("BEARISH", votes.get("BEARISH", 0)),
                         ("RANGE", votes.get("RANGE", 0)))
        )

    def path_text(items: list) -> str:
        if not items:
            return "لا توجد مستويات مستهدفة مرصودة حاليًا."
        rendered = []
        for item in items:
            if "level" in item:
                reason = item.get("reason", "مستوى سيولة مرصود")
                reason_ar = "سيولة بيع مرصودة" if "sell_side" in reason else "مستوى مرصود"
                rendered.append(f"{fmt_price(item['level'])} ({reason_ar})")
            elif "zone" in item and len(item["zone"]) == 2:
                rendered.append(f"منطقة {fmt_price(item['zone'][0])}–{fmt_price(item['zone'][1])}")
        return " ← ".join(rendered) if rendered else "لا توجد مستويات مستهدفة مرصودة حاليًا."

    decision = decision_labels.get(result.get("decision"), "قيد الانتظار")
    votes = market.get("timeframe_votes", {})
    weighted = market.get("weighted_timeframe_votes", {})
    lines = [
        f"📊 {ENGINE_NAME} | {SYMBOL} | v{VERSION}",
        f"السعر المرجعي: {fmt_price(result['current_price'])} ({'سعر مباشر' if result.get('price_source') == 'LIVE_QUOTE' else 'آخر إغلاق 15 دقيقة — ليس سعرًا مباشرًا'})",
        f"القرار: {decision}",
        f"الاتجاه العام: {direction_labels.get(market['directional_bias'], market['directional_bias'])} | توافق الفريمات: {market['timeframe_alignment_score']}",
        f"تصويت الفريمات: {votes_text(votes)}",
        f"التصويت الموزون HTF: {votes_text(weighted)}",
        f"سلامة البيانات: {quality['status']}"
    ]
    if result.get("price_source") != "LIVE_QUOTE":
        lines.append("ℹ️ التحليل مبني على آخر إغلاق مكتمل لفريم 15 دقيقة؛ قد يكون السعر المرجعي تغيّر.")
    health = quality.get("engine_health", {})
    lines.append(f"سلامة المحرك: {health.get('status', 'غير معروف')} | الفريمات المستخدمة: {health.get('usable_timeframes', 0)}/{health.get('expected_timeframes', len(TIMEFRAMES))}")
    if quality.get("excluded_timeframes"):
        lines.append("⚠️ فريمات مستبعدة: " + ", ".join(quality["excluded_timeframes"]))
    if quality.get("blockers"):
        lines.append("⛔ سبب تعذر التحليل: " + "؛ ".join(quality["blockers"][:8]))
    if quality.get("warnings"):
        lines.append("⚠️ تحذيرات البيانات: " + "؛ ".join(quality["warnings"][:8]))
    lines.extend(["", "🧭 قراءة الفريمات الستة"])
    for tf in TIMEFRAMES:
        item = result.get("timeframe_analysis", {}).get(tf, {})
        st = item.get("structure", {})
        if not item:
            lines.append(f"- {tf}: غير متاح")
            continue
        tf_quality = quality.get("timeframes", {}).get(tf, {})
        lines.append(
            f"- {tf}: الاتجاه {direction_labels.get(st.get('direction'), st.get('direction', 'غير محدد'))}"
            f" | BOS: {st.get('bos') or 'لا يوجد'} | CHoCH: {st.get('choch') or 'لا يوجد'}"
            f" | قمة: {fmt_price((st.get('swing_high') or {}).get('price'))}"
            f" | قاع: {fmt_price((st.get('swing_low') or {}).get('price'))}"
            f" | حداثة البيانات: {tf_quality.get('freshness_status', 'غير متاح')}"
        )

    ladder = result.get("scenario_ladder", {})
    lines.extend(["", "🪜 خريطة الحركة الشرطية — مستويات مراقبة وليست أوامر"])
    for title, key in (("مستويات أعلى السعر", "upward_observed_levels"),
                       ("مستويات أسفل السعر", "downward_observed_levels")):
        lines.append(title + ":")
        levels = ladder.get(key, [])
        if not levels:
            lines.append("- لا توجد تجمعات مرصودة في هذا الاتجاه ضمن البيانات الحالية.")
        for pool in levels[:6]:
            lines.append(
                f"- {fmt_price(pool.get('price'))} | {pool.get('type', 'LIQUIDITY')}"
                f" | الفريم: {pool.get('timeframe', '15min/مجمع')} | اللمسات: {pool.get('touches', 0)}"
            )

    for title, key in (("مناطق طلب للمراقبة", "demand_zones_to_monitor"),
                       ("مناطق عرض للمراقبة", "supply_zones_to_monitor")):
        lines.append(title + ":")
        zones = ladder.get(key, [])
        if not zones:
            lines.append("- لا توجد مناطق صالحة مستخرجة.")
        for z in zones[:6]:
            lines.append(
                f"- {fmt_price(z.get('low'))}–{fmt_price(z.get('high'))}"
                f" | التقييم {z.get('score')}/100 | البعد {z.get('distance_atr')} ATR"
                f" | الفريمات: {','.join(z.get('timeframes', [])) or 'غير محدد'}"
                f" | الاختبارات: {z.get('tests')} | {z.get('strength', 'غير محدد')}"
            )

    screening = result.get("screening_summary", {})
    lines.extend([
        "", "🔎 لماذا لم يظهر مرشح؟",
        f"- مناطق شراء: {screening.get('buy_zone_count', 0)} | مناطق بيع: {screening.get('sell_zone_count', 0)}",
        f"- مناطق ضمن 2 ATR: {screening.get('zones_within_2_atr', 0)} | ضمن 4 ATR: {screening.get('zones_within_4_atr', 0)}",
        f"- مناطق حققت حد التقييم: {screening.get('zones_meeting_score_threshold', 0)}",
        f"- مناطق حققت شرطي المسافة والتقييم لخطة التنفيذ: {screening.get('zones_meeting_current_plan_distance_and_score', 0)}",
        f"- أقرب شراء: {screening.get('nearest_buy_zone_distance_atr')} ATR | أقرب بيع: {screening.get('nearest_sell_zone_distance_atr')} ATR",
        "- ملاحظة: قائمة المراقبة تحتفظ بالمناطق المرصودة حتى لو كانت بعيدة أو ناقصة التأكيد؛ شروط التنفيذ منفصلة."
    ])

    lines.extend(["", "📍 أقرب مناطق الانعكاس"])
    for side, label in (("buy", "شراء"), ("sell", "بيع")):
        group = result["reversal_zones"][side]
        lines.append(f"{label}:")
        for zone in group["nearest"][:3]:
            lines.append(
                f"- {fmt_price(zone['low'])}–{fmt_price(zone['high'])} | القوة {zone['score']}/100 "
                f"| البُعد {zone['distance_atr']} ATR | {zone['strength_label']} | {','.join(zone['timeframes'])}"
            )
        if not group["nearest"]:
            lines.append("- لا توجد منطقة قريبة مستوفية للشروط.")
        lines.append(f"مناطق قوية بعيدة (للسياق فقط): {len(group['strong_distant'])}")

    research_map = result.get("research_candidate_map", {})
    lines.extend(["", "🧪 قائمة فرص الدخول المكتشفة — مرتبة بقوة الإعداد (الاكتشاف منفصل عن التنفيذ)"])
    for side_key, side_label in (("buy", "شراء"), ("sell", "بيع")):
        side_data = research_map.get(side_key, {})
        lines.append(f"{side_label}: عدد المناطق/المراجع المرصودة {side_data.get('candidate_count', 0)}")
        nearest = side_data.get("nearest_candidate")
        if nearest:
            lines.append(
                f"- الأقرب للسعر فقط (ليس بالضرورة الأقوى): {fmt_price(nearest.get('entry_reference'))}"
                f" | البعد {nearest.get('distance_atr')} ATR"
                f" | الأساس: {nearest.get('reference_basis', 'DEMAND_SUPPLY_ZONE')}"
            )
        for candidate_rank, candidate in enumerate(side_data.get("ranked_candidates", []), 1):
            lines.append(
                f"#{candidate_rank} {candidate.get('entry_label')} {fmt_price(candidate.get('entry_zone', {}).get('low'))}–"
                f"{fmt_price(candidate.get('entry_zone', {}).get('high'))} | مرجع المنطقة {fmt_price(candidate.get('entry_reference'))}"
                f" | قوة المنطقة {candidate.get('zone_score')}/100"
                f" | قوة الإعداد {candidate.get('setup_strength_score')}/100 ({candidate.get('strength_grade')})"
                f" | التقييم البحثي {candidate.get('research_quality_score')}/100"
                f" | البعد {candidate.get('distance_atr')} ATR"
                f" | فريمات المنطقة {','.join(candidate.get('zone_timeframes', [])) or 'غير محدد'}"
                f" | {candidate.get('research_grade')}"
            )
            tf_align = candidate.get("timeframe_alignment", {})
            lines.append(
                f"  توافق الفريمات: {tf_align.get('aligned_timeframes', 0)}/{tf_align.get('assessed_timeframes', 0)}"
                f" | تعارضات هيكلية: {tf_align.get('contradictory_timeframes', 0)}"
            )
            checks = candidate.get("confirmation", {}).get("checks", {})
            check_ar = {
                "zone_touched_recently": "لمس",
                "rejection_candle": "رفض",
                "directional_displacement": "إزاحة",
                "fresh_bos": "BOS",
                "fresh_choch": "CHoCH",
                "liquidity_sweep": "سحب سيولة",
                "higher_timeframe_alignment": "توافق HTF"
            }
            met = [label for key, label in check_ar.items() if checks.get(key)]
            missing = [label for key, label in check_ar.items() if not checks.get(key)]
            lines.append("  المتحقق: " + ("، ".join(met) if met else "لا يوجد بعد"))
            lines.append("  غير المتحقق: " + ("، ".join(missing) if missing else "كل شروط التأكيد الأساسية"))
            blockers = candidate.get("execution_blockers", [])
            lines.append("  حالة التنفيذ: " + str(candidate.get("execution_status", "غير محددة")))
            lines.append("  الشروط/الموانع المتبقية قبل التفعيل: " + ("، ".join(blockers) if blockers else "لا توجد موانع مسجلة"))
            lines.append(f"  وقف مرجعي: {fmt_price(candidate.get('stop_loss_reference'))} | RR أول هدف: {candidate.get('first_target_rr')}")
            targets_text = "، ".join(fmt_price(t.get("price")) for t in candidate.get("targets", []))
            lines.append(f"  الأهداف: {targets_text} | المصدر: {candidate.get('target_method')}")
        if not side_data.get("candidate_count"):
            lines.append("- " + str(research_map.get("no_candidate_reason", {}).get(side_key) or "لا توجد مناطق مرصودة."))
    rocket_entries = result.get("entry_analysis", {}).get("rocket_opportunities", [])
    lines.extend(["", "🚀 النقاط الصاروخية — تصنيف مستقل"])
    if rocket_entries:
        for item in rocket_entries:
            lines.append(
                f"- {item.get('side')} | الدخول المرجعي {fmt_price(item.get('entry_reference'))}"
                f" | قوة الإعداد {item.get('setup_strength_score')}/100"
                f" | البعد {item.get('distance_atr')} ATR"
                f" | حالة التنفيذ {item.get('execution_status')}"
            )
    else:
        lines.append("- لا توجد نقطة استوفت شروط التصنيف الصاروخي في البيانات الحالية؛ لا يتم تخفيض الشروط لمجرد ملء القسم.")
    conflicts = result.get("structure_conflicts", [])
    if conflicts:
        lines.append("⚠️ تعارض بنية الفريمات: " + ", ".join(conflicts))
    lines.append("تنبيه: هذه مستويات بحث واختبار افتراضي، وليست أوامر تداول أو ضمانات.")

    lines.extend(["", "🎯 خطة التنفيذ التحليلية الحالية (منفصلة عن قائمة المراقبة)"])
    best = result.get("entry_analysis", {}).get("best_plan")
    lines.extend(format_plan("أفضل مرشح", best))
    bull = path["bullish_scenario"]
    bear = path["bearish_scenario"]
    lines.extend([
        "", "🧭 السيناريو الصاعد",
        "- شرط التفعيل: تحوّل هيكلي صاعد على 15 دقيقة أو الساعة، ثم إغلاق فوق أقرب قمة محلية مؤكدة.",
        f"- المسار المحتمل: {path_text(bull['possible_path'])}",
        "- الإبطال: إغلاق حاسم أسفل آخر قاع مؤكد على 15 دقيقة.",
        "", "🧭 السيناريو الهابط",
        "- شرط التفعيل: تحوّل هيكلي هابط على 15 دقيقة أو الساعة، ثم إغلاق أسفل أقرب قاع محلي مؤكد.",
        f"- المسار المحتمل: {path_text(bear['possible_path'])}",
        "- الإبطال: إغلاق حاسم أعلى آخر قمة مؤكدة على 15 دقيقة.",
        "", "💧 السيولة",
        f"- أقرب سيولة أعلى: {fmt_price(result['liquidity']['nearest_above']['price']) if result['liquidity']['nearest_above'] else 'غير مرصودة'}",
        f"- أقرب سيولة أسفل: {fmt_price(result['liquidity']['nearest_below']['price']) if result['liquidity']['nearest_below'] else 'غير مرصودة'}",
        f"- تجمعات HTF المرصودة: {len(result['liquidity'].get('higher_timeframe_pools', []))}",
        f"- آخر سحب سيولة: {('لا يوجد سحب مؤكد حديث' if not result['liquidity'].get('recent_sweep') else 'تم رصد سحب سيولة حديث')}",
        "", "تفسير السيناريو الصاعد:",
        f"- الشرط: {bull.get('trigger')}",
        f"- الإبطال: {bull.get('invalidation')}",
        "تفسير السيناريو الهابط:",
        f"- الشرط: {bear.get('trigger')}",
        f"- الإبطال: {bear.get('invalidation')}",
        "", "تنبيه: النتائج خريطة تحليلية واختبارية فقط؛ ليست توصية تنفيذ أو ضمانًا للنتيجة."
    ])
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# v7.9: market conditions, entry tiers, lead scenario, hidden points,
# and a compact single-list Telegram report
# ---------------------------------------------------------------------------

HTF_ZONE_TIMEFRAMES = {"4h", "1day", "1week", "1month"}
TF_AR = {"15min": "15د", "1h": "1س", "4h": "4س", "1day": "يومي",
         "1week": "أسبوعي", "1month": "شهري"}


def tf_names_ar(items) -> str:
    return "، ".join(TF_AR.get(x, x) for x in items) if items else "—"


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


def build_market_conditions(frames: Dict[str, List[dict]], current_vol: float,
                            now: Optional[datetime] = None,
                            news_events: Optional[List[dict]] = None,
                            price_is_live: bool = False) -> dict:
    now = now or datetime.now(timezone.utc)
    atr_4h = atr(frames["4h"]) if len(frames.get("4h", [])) >= 15 else 0.0
    ratio = (current_vol / atr_4h) if atr_4h > 0 else None
    quiet = ratio is not None and ratio < QUIET_ATR_RATIO
    weekday, hour = now.weekday(), now.hour + now.minute / 60.0
    closed = weekday == 5 or (weekday == 4 and hour >= 21) or (weekday == 6 and hour < 22)
    in_session = (not closed) and weekday < 5 and SESSION_START_UTC <= hour < SESSION_END_UTC
    news_active, news_upcoming = [], []
    for ev in news_events or []:
        minutes = (ev["time"] - now).total_seconds() / 60.0
        if -NEWS_WINDOW_MINUTES <= minutes <= NEWS_WINDOW_MINUTES:
            news_active.append(ev["title"])
        elif NEWS_WINDOW_MINUTES < minutes <= 240:
            news_upcoming.append(f"{ev['title']} (بعد {int(minutes)} دقيقة)")
    anomaly, anomaly_note = False, None
    prim = frames.get("15min", [])
    if len(prim) >= 30:
        ranges = sorted(c["high"] - c["low"] for c in prim[-51:-1])
        median_range = ranges[len(ranges) // 2] if ranges else 0.0
        last = prim[-1]
        move = max(last["high"] - last["low"], abs(last["close"] - prim[-2]["close"]))
        if median_range > 0 and move > ANOMALY_RANGE_MULT * median_range:
            anomaly = True
            anomaly_note = f"حركة آخر شمعة {move:,.2f} نقطة مقابل وسيط {median_range:,.2f}"
    warnings = []
    if anomaly:
        warnings.append(f"⚡ آخر شمعة 15د شاذة ({anomaly_note}) — أدلة التأكيد المبنية عليها مش موثوقة.")
    if closed:
        warnings.append("⛔ السوق مقفول (عطلة الأسبوع) — التحليل على آخر بيانات قبل الإغلاق.")
    elif not in_session:
        warnings.append("🕒 خارج جلستي لندن ونيويورك — الحركة أضعف والنقط أقل موثوقية.")
    if quiet:
        warnings.append(f"😴 السوق هادي جدًا (ATR 15د = {ratio:.1%} من ATR 4س) — المناطق الضيقة دلوقتي ضوضاء.")
    if news_active:
        warnings.append("📰 خبر شغال دلوقتي: " + "، ".join(news_active) + " — مفيش دخول وقت الخبر.")
    if news_upcoming:
        warnings.append("📰 خبر قريب: " + "، ".join(news_upcoming))
    if not price_is_live:
        warnings.append("ℹ️ السعر آخر إغلاق 15 دقيقة، مش سعر لحظي.")
    return {
        "as_of_utc": now.isoformat(),
        "market_closed": closed, "in_active_session": in_session,
        "market_quiet": quiet,
        "atr_15m_to_4h_ratio": round(ratio, 4) if ratio is not None else None,
        "quiet_threshold": QUIET_ATR_RATIO,
        "news_active": news_active, "news_upcoming": news_upcoming,
        "anomalous_last_candle": anomaly, "anomaly_note": anomaly_note,
        "tradable": bool(not closed and in_session and not quiet and not news_active and not anomaly),
        "warnings": warnings
    }


def classify_candidate_tier(c: dict, conditions: Optional[dict], data_blocked: bool) -> str:
    conf = c.get("confirmation", {})
    checks = conf.get("checks", {})
    align = c.get("timeframe_alignment", {})
    dist = c.get("distance_source_atr")
    near = dist is not None and dist <= NEAR_SOURCE_ATR
    htf_zone = bool(set(c.get("zone_timeframes", [])) & HTF_ZONE_TIMEFRAMES)
    zone_score = float(c.get("zone_score") or 0)
    tradable = bool((conditions or {}).get("tradable", True)) and not data_blocked
    rocket = bool(
        conf.get("reversal_confirmed") and htf_zone and near and
        align.get("aligned_timeframes", 0) >= ROCKET_MIN_ALIGNED_TFS and
        zone_score >= MIN_PLAN_ZONE_SCORE and c.get("rr_reliable") and
        checks.get("zone_touched_recently") and checks.get("liquidity_sweep") and
        checks.get("fresh_choch") and checks.get("directional_displacement") and
        checks.get("rejection_candle") and tradable)
    if rocket:
        return "ROCKET"
    if (near and zone_score >= 65 and
            c.get("reference_basis") != "CONFIRMED_15MIN_SWING_REFERENCE_NOT_ORDER_BLOCK"):
        return "STRONG"
    return "FAR"


def build_entry_tiers(candidate_map: dict) -> dict:
    out = {"rocket": [], "near": {"buy": [], "sell": []}, "far_count": {"buy": 0, "sell": 0},
           "far_top": {"buy": [], "sell": []}}
    for key in ("buy", "sell"):
        items = candidate_map.get(key, {}).get("accepted_candidates", [])
        rockets = [x for x in items if x.get("tier") == "ROCKET"]
        near = [x for x in items if x.get("tier") == "STRONG"]
        far = [x for x in items if x.get("tier") == "FAR"]
        near.sort(key=lambda x: (x.get("distance_source_atr", 999),
                                 -x.get("setup_strength_score", 0)))
        far.sort(key=lambda x: -x.get("setup_strength_score", 0))
        out["rocket"].extend(rockets)
        out["near"][key] = near[:MAX_NEAR_PER_SIDE]
        out["far_count"][key] = len(far) + max(0, len(near) - MAX_NEAR_PER_SIDE)
        out["far_top"][key] = (near[MAX_NEAR_PER_SIDE:] + far)[:2]
    return out




def select_pending_reversal_orders(candidate_map: dict, current: float,
                                   volatility: float, data_blocked: bool = False) -> dict:
    """Select the best conditional pending BUY and SELL areas independently.

    Selection is analytical, not an execution instruction. A candidate may be
    retained without a validated profit target, but it is explicitly marked
    incomplete and no target is fabricated. A wider context limit is used so
    the report can still show the strongest mapped area when no near-price
    setup exists.
    """
    if volatility <= 0:
        return {"buy": None, "sell": None, "policy": "VOLATILITY_REFERENCE_UNAVAILABLE",
                "selection_status": "DATA_REVIEW_REQUIRED"}

    out = {}
    for side in ("buy", "sell"):
        candidates = []
        for item in candidate_map.get(side, {}).get("accepted_candidates", []) or []:
            distance = item.get("distance_source_atr", item.get("distance_atr"))
            zone = item.get("entry_zone") or item.get("observed_zone") or {}
            try:
                low, high = float(zone.get("low")), float(zone.get("high"))
                dist = float(distance)
                zone_score = float(item.get("zone_score", 0) or 0)
            except (TypeError, ValueError):
                continue
            if high <= low or dist < 0 or dist > MAX_MONITOR_ZONE_DISTANCE_ATR:
                continue
            # Keep a broad but evidence-based watch candidate; weak areas remain
            # visibly weak rather than being upgraded to a confirmed setup.
            if zone_score < 40:
                continue
            copy = dict(item)
            copy["entry_zone"] = {"low": round(low, 5), "high": round(high, 5)}
            copy["entry_reference"] = round((low + high) / 2.0, 5)
            copy["pending_selection_score"] = selection_score(item)
            copy["pending_order_type"] = "CONDITIONAL_LIMIT_AREA"
            copy["pending_activation_rule"] = (
                "منطقة معلقة للمراقبة؛ لا تُعامل كدخول مؤكد. يُفضّل انتظار سحب السيولة/الرفض "
                "وتأكيد CHoCH أو BOS على فريم التنفيذ قبل اعتماد التفعيل."
            )
            copy["pending_area_status"] = (
                "DATA_REVIEW_REQUIRED" if data_blocked else
                "CONDITIONAL_PENDING_AREA" if item.get("confirmation", {}).get("confirmed") else
                "WAIT_FOR_PRICE_AND_CONFIRMATION"
            )
            copy["profit_target_status"] = (
                "OBSERVED_PROFIT_TARGETS_AVAILABLE" if item.get("targets") else
                "NO_VALIDATED_PROFIT_TARGET_YET"
            )
            candidates.append(copy)
        candidates.sort(key=lambda x: (
            -x["pending_selection_score"],
            -float(x.get("zone_score", 0) or 0),
            float(x.get("distance_source_atr", 999))
        ))
        if not candidates:
            out[side] = None
            continue
        primary = candidates[0]
        backup = candidates[1] if len(candidates) > 1 else None
        primary["selection_role"] = "PRIMARY_PENDING_ORDER"
        primary["selection_reason"] = (
            "اختيرت من أقوى المناطق المرصودة وفق جودة المنطقة وتوافق الفريمات والأدلة والتأكيد؛ "
            "القرب عامل مساعد وليس العامل الحاسم."
        )
        primary["near_duplicate_areas_merged"] = primary.get("merged_zone_ids", [])
        if backup:
            backup["selection_role"] = "SECONDARY_BACKUP_AREA"
        out[side] = {
            "primary": primary, "backup": backup,
            "candidate_count_in_monitor_range": len(candidates),
            "selection_score": primary["pending_selection_score"],
            "note": "منطقة تعليق تحليلية مش أمر تنفيذ تلقائي؛ راجع التأكيد والإبطال وجودة الهدف قبل التفعيل."
        }
    return {
        **out,
        "selection_status": "DATA_REVIEW_REQUIRED" if data_blocked else "PENDING_AREAS_SELECTED",
        "policy": (
            "يتم اختيار أقوى منطقة شراء وأقوى منطقة بيع كلٌ على حدة ضمن نطاق المراقبة؛ "
            "يمكن عرض المنطقة دون هدف ربح معتمد بشرط التصريح بذلك، ولا يتم اختراع أسعار أو أهداف. "
            "الترتيب مبني على جودة المنطقة والأدلة والتوافق والتأكيد، ثم القرب كعامل مساعد."
        )
    }

def build_scenario_lead(market: dict, path: dict, per_tf: Dict[str, dict],
                        liquidity: dict, conditions: dict) -> dict:
    bias = market.get("directional_bias")
    align = float(market.get("timeframe_alignment_score") or 0)
    wv = market.get("weighted_timeframe_votes", {})
    conflicts = [tf for tf, item in per_tf.items()
                 if item.get("structure_consistency", {}).get("contradiction")]
    if bias not in ("BULLISH", "BEARISH"):
        return {"lead": None, "confidence": "لا ترجيح",
                "reason_ar": "الفريمات مش متفقة بما يكفي — مفيش اتجاه مرجّح.",
                "conflicts": conflicts}
    opposite = "BEARISH" if bias == "BULLISH" else "BULLISH"
    key, opp_key = (("bullish_scenario", "bearish_scenario") if bias == "BULLISH"
                    else ("bearish_scenario", "bullish_scenario"))
    supporting = [tf for tf in TIMEFRAMES if tf != "15min" and per_tf.get(tf, {}).get("direction") == bias]
    opposing = [tf for tf in TIMEFRAMES if tf != "15min" and per_tf.get(tf, {}).get("direction") == opposite]
    confidence = "قوية" if align >= 0.70 else "متوسطة" if align >= 0.58 else "ضعيفة"
    magnet = liquidity.get("nearest_above") if bias == "BULLISH" else liquidity.get("nearest_below")
    word = "صاعد" if bias == "BULLISH" else "هابط"
    reason = (f"التصويت الموزون: {wv.get('BULLISH', 0)} صاعد مقابل {wv.get('BEARISH', 0)} هابط "
              f"(توافق {align}). مع الاتجاه: {tf_names_ar(supporting)} | ضده: {tf_names_ar(opposing)}.")
    if conflicts:
        reason += f" تعارض هيكلي في: {tf_names_ar(conflicts)}."
    if not conditions.get("tradable", True):
        reason += " (السوق مش في ظروف مناسبة دلوقتي — الترجيح ضعيف الاعتماد.)"
    return {
        "lead": bias, "lead_ar": word, "confidence": confidence,
        "alignment_score": align, "reason_ar": reason,
        "supporting_timeframes": supporting, "opposing_timeframes": opposing,
        "conflicts": conflicts,
        "next_magnet": magnet,
        "path": path.get(key, {}).get("possible_path", []),
        "trigger": path.get(key, {}).get("trigger"),
        "invalidation": path.get(key, {}).get("invalidation"),
        "alternative_trigger": path.get(opp_key, {}).get("trigger"),
        "note": "ترجيح مبني على اتفاق الفريمات، مش احتمال نجاح ولا توقع مؤكد."
    }


def build_hidden_points(frames: Dict[str, List[dict]], per_tf: Dict[str, dict],
                        liquidity: dict, current: float) -> dict:
    """Expose observed OHLC reference levels and inferred liquidity with provenance."""
    key_levels = []
    timeframe_labels = {
        "1day": ("آخر شمعة يومية مكتملة — القمة", "آخر شمعة يومية مكتملة — القاع"),
        "1week": ("آخر شمعة أسبوعية مكتملة — القمة", "آخر شمعة أسبوعية مكتملة — القاع"),
        "1month": ("آخر شمعة شهرية مكتملة — القمة", "آخر شمعة شهرية مكتملة — القاع")
    }
    for tf, (hi_name, lo_name) in timeframe_labels.items():
        candles = frames.get(tf) or []
        if candles:
            last = candles[-1]
            for name, price in ((hi_name, last["high"]), (lo_name, last["low"])):
                key_levels.append({
                    "name": name, "price": round(float(price), 5),
                    "side": "above" if price > current else "below" if price < current else "at_price",
                    "timeframe": tf, "source": "OHLC_COMPLETED_CANDLE",
                    "evidence": {"datetime": last.get("datetime"), "high": last.get("high"),
                                 "low": last.get("low"), "close": last.get("close")},
                    "data_type": "OBSERVED_CANDLE_PRICE_NOT_ORDER_BOOK"
                })
    swing_points_above, swing_points_below = [], []
    for tf in OPERATIONAL_TIMEFRAMES:
        candles = frames.get(tf) or []
        highs, lows = pivots(candles) if candles else ([], [])
        for point, point_type in ([(p, "SWING_HIGH") for p in highs] +
                                  [(p, "SWING_LOW") for p in lows]):
            price = float(point["price"])
            item = {
                "price": round(price, 5), "type": point_type, "timeframe": tf,
                "datetime": point.get("datetime"), "source": "CONFIRMED_OHLC_PIVOT",
                "age_candles": len(candles) - 1 - point.get("index", 0),
                "data_type": "OBSERVED_CANDLE_EXTREME_NOT_ORDER_BOOK"
            }
            (swing_points_above if price > current else swing_points_below).append(item)
    swing_points_above.sort(key=lambda x: abs(x["price"] - current))
    swing_points_below.sort(key=lambda x: abs(x["price"] - current))

    pools_above, pools_below = [], []
    for pool in liquidity.get("higher_timeframe_pools", []):
        tf = pool.get("timeframe")
        tf_atr = float((per_tf.get(tf) or {}).get("atr") or 0)
        price = pool.get("price")
        if not tf_atr or price is None:
            continue
        dist_atr = abs(float(price) - current) / tf_atr
        item = {
            "price": round(float(price), 5), "type": pool.get("type"),
            "timeframe": tf, "source": pool.get("source", "OHLC_EQUAL_PIVOTS"),
            "touches": pool.get("touches", 0),
            "first_seen": pool.get("first_seen"), "last_seen": pool.get("last_seen"),
            "distance_tf_atr": round(dist_atr, 2),
            "meaning_ar": ("قمم متساوية — تجمع سيولة شراء مستنتج من القمم"
                           if pool.get("type") == "EQUAL_HIGHS"
                           else "قيعان متساوية — تجمع سيولة بيع مستنتج من القيعان"),
            "data_type": "INFERRED_FROM_CANDLE_PRICE_ACTION_NOT_ORDER_BOOK"
        }
        (pools_above if price > current else pools_below).append(item)
    pools_above.sort(key=lambda x: x["distance_tf_atr"])
    pools_below.sort(key=lambda x: x["distance_tf_atr"])
    above = sorted([x for x in key_levels if x["side"] == "above"], key=lambda x: x["price"])
    below = sorted([x for x in key_levels if x["side"] == "below"], key=lambda x: -x["price"])
    return {
        "key_levels_above": above, "key_levels_below": below,
        "key_levels_at_price": [x for x in key_levels if x["side"] == "at_price"],
        "operational_swing_points_above": swing_points_above,
        "operational_swing_points_below": swing_points_below,
        "liquidity_pools_above": pools_above, "liquidity_pools_below": pools_below,
        "generated_round_number_levels": [],
        "note": "كل المستويات هنا مستندة إلى OHLC أو قمم/قيعان متساوية مستنتجة؛ لا توجد بيانات دفتر أوامر حقيقية."
    }


CHECK_AR = {
    "zone_touched_recently": "لمس المنطقة", "rejection_candle": "شمعة رفض",
    "directional_displacement": "إزاحة", "fresh_bos": "BOS",
    "fresh_choch": "CHoCH", "liquidity_sweep": "سحب سيولة",
    "higher_timeframe_alignment": "توافق الاتجاه الأعلى"
}


def _candidate_block(c: dict, rank: int) -> List[str]:
    side_ar = "شراء" if c.get("side") == "BUY" else "بيع"
    zone = c.get("entry_zone", {})
    entry, stop = c.get("entry_reference"), c.get("stop_loss_reference")
    risk = abs(float(entry) - float(stop)) if entry is not None and stop is not None else None
    targets = c.get("targets", [])
    tp_text = " · ".join(
        f"{fmt_price(t.get('price'))} (+{t.get('points', 0):,.1f})" for t in targets) or "مفيش هدف مرصود"
    rr = c.get("first_target_rr")
    rr_note = "" if c.get("rr_reliable") else " ⚠️ غير موثوق"
    align = c.get("timeframe_alignment", {})
    checks = c.get("confirmation", {}).get("checks", {})
    missing = [label for key, label in CHECK_AR.items() if not checks.get(key)]
    lines = [
        f"#{rank} {side_ar} | {fmt_price(zone.get('low'))}–{fmt_price(zone.get('high'))} | دخول مرجعي {fmt_price(entry)}",
        f"   وقف {fmt_price(stop)}" + (f" (مخاطرة {risk:,.1f})" if risk is not None else "") + f" | أهداف: {tp_text}",
        f"   RR {rr}{rr_note} | البعد {c.get('distance_source_atr')} ATR-فريم-المنطقة | درجة المنطقة {c.get('zone_score')}",
        f"   فريمات المنطقة: {tf_names_ar(c.get('zone_timeframes'))} | موافقة: {tf_names_ar(align.get('aligned_names'))}"
        f" | ضدها: {tf_names_ar(align.get('opposed_names'))}",
    ]
    if c.get("tier") == "ROCKET":
        lines.append("   ✅ كل شروط الانعكاس متحققة")
    else:
        lines.append("   ناقص: " + ("، ".join(missing) if missing else "—"))
    return lines


def build_telegram_report_v79(result: dict) -> str:
    decision_labels = {
        "DATA_INVALID": "توقف — بيانات غير صالحة",
        "WAIT_FOR_CONFIRMATION": "انتظار تأكيد",
        "CONDITIONAL_SETUP_CONFIRMED": "إعداد تحليلي مكتمل — اختبار افتراضي فقط",
        "WAIT_FOR_SETUP": "انتظار تكوّن الإعداد",
        "WAIT_FOR_PRICE": "انتظار وصول السعر للمنطقة",
        "STRONG_OPPORTUNITIES_DETECTED_REVIEW_REQUIRED": "فيه نقط قوية — مراجعة مطلوبة",
        "PENDING_LEVELS_ANALYSIS": "تحليل مناطق الشراء والبيع المعلقة"
    }
    direction_labels = {"BULLISH": "صاعد", "BEARISH": "هابط", "RANGE": "عرضي", "NEUTRAL": "محايد"}
    market = result["market"]
    cond = result.get("market_conditions", {})
    tiers = result.get("entry_tiers", {})
    quality = result["data_validation"]
    live = result.get("price_source") == "LIVE_QUOTE"
    health = quality.get("engine_health", {})
    lines = [
        f"📊 {ENGINE_NAME} | {SYMBOL} | v{VERSION}",
        f"السعر: {fmt_price(result['current_price'])} ({'لحظي' if live else 'آخر إغلاق 15د'})"
        f" | الاتجاه: {direction_labels.get(market['directional_bias'], market['directional_bias'])}"
        f" (توافق {market['timeframe_alignment_score']})",
        f"القرار: {decision_labels.get(result.get('decision'), result.get('decision'))}"
        f" | البيانات: {quality['status']} ({health.get('usable_timeframes', 0)}/{health.get('expected_timeframes', len(TIMEFRAMES))} فريم)"
    ]
    if quality.get("blockers"):
        lines.append("⛔ " + "؛ ".join(quality["blockers"][:5]))
    for w in cond.get("warnings", []):
        if not live or "لحظي" not in w:
            lines.append(w)

    # 1) Rocket
    lines.extend(["", "🚀 نقط صاروخية (انعكاس مؤكد بكل الشروط)"])
    rockets = tiers.get("rocket", [])
    if rockets:
        for i, c in enumerate(rockets, 1):
            lines.extend(_candidate_block(c, i))
    else:
        lines.append("مفيش حاليًا. الشروط: فريم 4س+ ولمس ورفض وإزاحة وسحب سيولة وCHoCH وتوافق "
                     f"{ROCKET_MIN_ALIGNED_TFS} فريمات — ومش بنخفّضها عشان نملا القسم.")

    # 2) Near points
    for side_key, title in (("buy", "🟢 شراء — نقط قريبة (ناقصها تأكيد)"),
                            ("sell", "🔴 بيع — نقط قريبة (ناقصها تأكيد)")):
        lines.extend(["", title])
        items = tiers.get("near", {}).get(side_key, [])
        if not items:
            lines.append("مفيش نقطة قريبة.")
        for i, c in enumerate(items, 1):
            lines.extend(_candidate_block(c, i))

    # 3) Lead scenario
    lead = result.get("scenario_lead", {})
    lines.extend(["", "🧭 السيناريو المرجّح"])
    if lead.get("lead"):
        lines.append(f"{lead['lead_ar']} — ثقة {lead['confidence']}")
        lines.append("السبب: " + lead.get("reason_ar", ""))
        path_items = []
        for item in lead.get("path", [])[:3]:
            if "level" in item:
                path_items.append(fmt_price(item["level"]))
            elif "zone" in item and len(item["zone"]) == 2:
                path_items.append(f"{fmt_price(item['zone'][0])}–{fmt_price(item['zone'][1])}")
        if path_items:
            lines.append("المسار لو اتفعّل: " + " ← ".join(path_items))
        if lead.get("trigger"):
            lines.append("بيتفعّل بـ: " + (
                "تحول هيكلي صاعد على 15د/1س ثم إغلاق فوق أقرب قمة" if lead["lead"] == "BULLISH"
                else "تحول هيكلي هابط على 15د/1س ثم إغلاق تحت أقرب قاع"))
        if lead.get("invalidation"):
            lines.append("بيبطل لو: " + (
                "إغلاق حاسم تحت آخر قاع 15د" if lead["lead"] == "BULLISH"
                else "إغلاق حاسم فوق آخر قمة 15د"))
    else:
        lines.append(lead.get("reason_ar", "مفيش ترجيح."))
    lines.append("ملحوظة: ده ترجيح من اتفاق الفريمات، مش توقع مؤكد.")

    # 4) Liquidity
    liq = result.get("liquidity", {})
    up, down = liq.get("nearest_above"), liq.get("nearest_below")
    lines.extend(["", "💧 السيولة",
                  f"أقرب فوق: {fmt_price(up['price']) if up else 'مفيش'} | أقرب تحت: {fmt_price(down['price']) if down else 'مفيش'}"
                  f" | آخر سحب سيولة: {'تم رصد سحب حديث' if liq.get('recent_sweep') else 'مفيش'}"])

    # 5) Hidden points
    hidden = result.get("hidden_points", {})
    lines.extend(["", "🕵️ مستويات مخفية/مهمة (مستنتجة من الشموع)"])
    for label, lv_key, pool_key in (("فوق", "key_levels_above", "liquidity_pools_above"),
                                    ("تحت", "key_levels_below", "liquidity_pools_below")):
        parts = [f"{x['name']} {fmt_price(x['price'])}" for x in hidden.get(lv_key, [])[:3]]
        parts += [f"{x['meaning_ar'].split(' —')[0]} {fmt_price(x['price'])} ({TF_AR.get(x['timeframe'], x['timeframe'])})"
                  for x in hidden.get(pool_key, [])[:2]]
        lines.append(f"{label}: " + (" | ".join(parts) if parts else "مفيش"))

    # 6) Far (collapsed)
    far = tiers.get("far_count", {})
    lines.extend(["", f"📂 نقط بعيدة (للسياق بس): شراء {far.get('buy', 0)} | بيع {far.get('sell', 0)}"])
    for side_key, label in (("buy", "شراء"), ("sell", "بيع")):
        for c in tiers.get("far_top", {}).get(side_key, [])[:2]:
            z = c.get("entry_zone", {})
            lines.append(f"- {label} {fmt_price(z.get('low'))}–{fmt_price(z.get('high'))}"
                         f" | {tf_names_ar(c.get('zone_timeframes'))} | بعد {c.get('distance_source_atr')} ATR")

    best = result.get("entry_analysis", {}).get("best_plan")
    if best and best.get("entry_basis", {}).get("confirmation", {}).get("confirmed"):
        lines.extend(["", "🎯 خطة التنفيذ التحليلية"] + format_plan("أفضل مرشح", best))
    if result.get("structure_conflicts"):
        lines.append("⚠️ تعارض هيكلي في فريم: " + tf_names_ar(result["structure_conflicts"]))
    lines.append("تنبيه: بحث واختبار افتراضي فقط — مش أوامر تداول ولا ضمان نتيجة.")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# v8.0: decisive verdicts, nothing silently excluded, scenario playbook
# ---------------------------------------------------------------------------

HTF_WEIGHT = {"1month": 12, "1week": 10, "1day": 8, "4h": 5, "1h": 2, "15min": 0}
GRADE_LABELS = {
    "A+": "🔥 قوية جدًا", "A": "💪 قوية", "B": "🟡 متوسطة", "C": "⚪ ضعيفة"
}


def grade_candidate(c: dict, conditions: Optional[dict]) -> dict:
    """Decisive engine verdict. Same inputs always give the same grade; it is a
    technical-conviction ranking, not a win probability."""
    side = c.get("side")
    zone_score = float(c.get("zone_score") or 0)
    tfs = c.get("zone_timeframes", [])
    htf_w = max([HTF_WEIGHT.get(t, 0) for t in tfs] or [0])
    tests = c.get("zone_tests")
    fresh = 8 if tests == 0 else 5 if tests == 1 else 2 if tests == 2 else 0
    align = c.get("timeframe_alignment", {})
    ratio = float(align.get("alignment_ratio") or 0)
    conf = c.get("confirmation", {})
    checks = conf.get("checks", {})
    conf_score = float(conf.get("confirmation_score") or 0)
    anomaly = bool((conditions or {}).get("anomalous_last_candle"))
    if anomaly:
        conf_score *= 0.5
    score = 0.35 * zone_score + htf_w + fresh + 20.0 * ratio + 25.0 * conf_score
    penalties = []
    opposed = align.get("opposed_names", [])
    if "1week" in opposed or "1month" in opposed:
        score -= 8
        penalties.append("ضد اتجاه الفريم الكبير (أسبوعي/شهري)")
    if c.get("wide_zone"):
        score -= 4
        penalties.append("المنطقة عريضة")
    if anomaly:
        penalties.append("أدلة التأكيد مبنية على شمعة شاذة (اتخفّضت للنص)")
    score = max(0.0, min(100.0, round(score, 1)))
    grade = "A+" if score >= 75 else "A" if score >= 62 else "B" if score >= 48 else "C"
    move = "ارتداد صاعد" if side == "BUY" else "ارتداد هابط"
    missing = [label for key, label in CHECK_AR.items() if not checks.get(key)]
    done = [label for key, label in CHECK_AR.items() if checks.get(key)]
    strengths = [f"منطقة {tf_names_ar(tfs)} بدرجة {zone_score}"]
    if tests == 0:
        strengths.append("لسه ما اتلمستش (جديدة)")
    if align.get("aligned_timeframes", 0) >= 3:
        strengths.append(f"{align.get('aligned_timeframes')} فريمات معاها")
    if done:
        strengths.append("اتحقق: " + "، ".join(done))
    weaknesses = []
    if missing:
        weaknesses.append("ناقص: " + "، ".join(missing[:4]))
    if opposed:
        weaknesses.append("ضدها: " + tf_names_ar(opposed))
    weaknesses.extend(penalties)
    if grade in ("A+", "A"):
        verdict = f"{GRADE_LABELS[grade]} — متوقع {move} قوي من المنطقة دي لو السعر لمسها وطلع رفض"
    elif grade == "B":
        verdict = f"{GRADE_LABELS[grade]} — {move} محتمل، بس مش مضمون"
    else:
        verdict = f"{GRADE_LABELS[grade]} — مش متوقع منها حاجة قوية"
    zone = c.get("entry_zone", {})
    targets = c.get("targets", [])
    tp1 = targets[0] if targets else {}
    return {
        "conviction_score": score, "grade": grade, "verdict_ar": verdict,
        "strengths": strengths, "weaknesses": weaknesses, "penalties": penalties,
        "playbook": {
            "entry_rule": f"ادخل لما السعر يلمس {fmt_price(zone.get('low'))}–{fmt_price(zone.get('high'))} وتطلع شمعة رفض على 15د/1س",
            "tp_rule": (f"عند الهدف الأول {fmt_price(tp1.get('price'))} اقفل جزء وحرّك الوقف للتعادل"
                        if tp1 else "مفيش هدف مرصود"),
            "cancel_rule": f"إغلاق شمعة خلف الوقف {fmt_price(c.get('stop_loss_reference'))} = السيناريو ملغي"
        }
    }


def build_excluded_summary(raw: List[dict], current: float) -> dict:
    out = {"buy": [], "sell": [], "counts": {"buy": 0, "sell": 0}, "by_reason": {}}
    for x in raw:
        out["by_reason"][x["reason_ar"]] = out["by_reason"].get(x["reason_ar"], 0) + 1
    for key, side in (("buy", "BUY"), ("sell", "SELL")):
        items = [dict(x, distance_points=round(abs(x["mid"] - current), 2))
                 for x in raw if x.get("side") == side]
        items.sort(key=lambda x: x["distance_points"])
        out["counts"][key] = len(items)
        out[key] = items
    out["note"] = ("مناطق اتفحصت واتقفلت بسبب مذكور — مش محذوفة بصمت. "
                   "المناطق العريضة مش مستبعدة، بتتعلّم 'عريضة' بس وبتظهر في التقييم.")
    return out


def _step_expectation(item: dict) -> str:
    if item.get("type") == "ZONE":
        grade = item.get("grade")
        if grade in ("A+", "A"):
            return "تفاعل قوي متوقع: رفض/ارتداد لو اتلمست"
        if grade == "B":
            return "تفاعل محتمل لو اتلمست"
        return "تفاعل ضعيف متوقع — مش نقطة يتعوّل عليها"
    if item.get("type") == "LIQUIDITY":
        return "جذب سيولة — بعد سحبها احتمال رفض أو كسر"
    if item.get("type") == "SWING":
        return "كسره بإغلاق يأكد الاتجاه"
    return "مستوى تفاعل"


def build_scenario_playbook(current: float, per_tf: Dict[str, dict], liquidity: dict,
                            candidate_map: dict, hidden: dict, lead: dict) -> dict:
    tol = max(current * 0.0004, 0.01)
    pools = (list(liquidity.get("equal_highs", [])) + list(liquidity.get("equal_lows", [])) +
             [p for p in liquidity.get("higher_timeframe_pools", [])
              if p.get("timeframe") in OPERATIONAL_TIMEFRAMES])

    def collect(direction: str) -> List[dict]:
        up = direction == "up"
        items: List[dict] = []
        want = "ACTIVE_ABOVE_PRICE" if up else "ACTIVE_BELOW_PRICE"
        for p in pools:
            if p.get("status_relative_to_price") == want and p.get("price") is not None:
                tf = p.get("timeframe")
                kind = "سيولة — " + ("قمم متساوية" if p.get("type") == "EQUAL_HIGHS" else "قيعان متساوية")
                if tf:
                    kind += f" ({TF_AR.get(tf, tf)})"
                items.append({"price": float(p["price"]), "kind": kind, "type": "LIQUIDITY"})
        for c in candidate_map.get("sell" if up else "buy", {}).get("accepted_candidates", []):
            z = c.get("entry_zone", {})
            edge = z.get("low") if up else z.get("high")
            if edge is None:
                continue
            if (up and edge > current) or ((not up) and edge < current):
                items.append({"price": float(edge), "type": "ZONE", "grade": c.get("grade"),
                              "zone": [z.get("low"), z.get("high")],
                              "kind": f"منطقة {'عرض' if up else 'طلب'} {tf_names_ar(c.get('zone_timeframes'))} ({c.get('grade')})"})
        for x in hidden.get("key_levels_above" if up else "key_levels_below", []):
            if x.get("timeframe") in OPERATIONAL_TIMEFRAMES:
                items.append({"price": float(x["price"]), "kind": x["name"], "type": "KEY"})
        for tf in OPERATIONAL_TIMEFRAMES:
            sw = ((per_tf.get(tf) or {}).get("structure") or {}).get("swing_high" if up else "swing_low")
            if sw and sw.get("price") is not None:
                price = float(sw["price"])
                if (up and price > current) or ((not up) and price < current):
                    items.append({"price": price, "type": "SWING",
                                  "kind": f"{'قمة' if up else 'قاع'} {TF_AR[tf]}"})
        items.sort(key=lambda x: x["price"], reverse=not up)
        merged: List[dict] = []
        for it in items:
            if merged and abs(it["price"] - merged[-1]["price"]) <= tol:
                merged[-1]["kind"] += " + " + it["kind"]
                if it["type"] == "ZONE":
                    merged[-1].update({"type": "ZONE", "zone": it.get("zone"), "grade": it.get("grade")})
            else:
                merged.append(dict(it))
        steps = []
        for item in merged[:6]:
            dist = abs(item["price"] - current)
            steps.append({
                "price": round(item["price"], 2), "kind": item["kind"], "type": item["type"],
                "zone": item.get("zone"), "distance_points": round(dist, 2),
                "distance_pct": round(dist / current * 100, 2),
                "expect_ar": _step_expectation(item)
            })
        return steps

    up_steps, down_steps = collect("up"), collect("down")

    def trigger(up: bool) -> Optional[dict]:
        """Only a confirmed swing can confirm a direction; liquidity pools cannot."""
        weight = {"15min": 1.0, "1h": 2.0, "4h": 2.5}
        atr15 = float((per_tf.get("15min") or {}).get("atr") or 0)
        options = []
        for tf in OPERATIONAL_TIMEFRAMES:
            st = (per_tf.get(tf) or {}).get("structure") or {}
            sw = st.get("swing_high" if up else "swing_low")
            if not sw or sw.get("price") is None or atr15 <= 0:
                continue
            price = float(sw["price"])
            if not (price > current if up else price < current):
                continue
            confluence = any(abs(float(p["price"]) - price) <= 0.25 * atr15 for p in pools)
            dist = abs(price - current) / atr15
            score = weight[tf] + (0.5 if confluence else 0.0) - 0.25 * dist
            against = st.get("direction") == ("BEARISH" if up else "BULLISH")
            with_it = st.get("direction") == ("BULLISH" if up else "BEARISH")
            options.append((score, {
                "price": round(price, 2), "timeframe": tf, "role": "STRUCTURE_TRIGGER",
                "required_event": "CHoCH" if against else "BOS" if with_it else "RANGE_BREAK",
                "confirmation": "CANDLE_CLOSE_BEYOND_LEVEL_AND_HOLD",
                "liquidity_confluence": confluence, "distance_points": round(abs(price - current), 2)}))
        return max(options, key=lambda x: x[0])[1] if options else None

    up_trigger, down_trigger = trigger(True), trigger(False)
    return {
        "current": round(current, 2), "lead": lead,
        "up": up_steps, "down": down_steps,
        "confirm_up": up_trigger, "confirm_down": down_trigger,
        "note": "سلم مستويات مستنتج من الشموع (سيولة + مناطق + قمم/قيعان + أرقام نفسية). الحركة بين المستويات مش مضمونة."
    }


def build_scenario_playbook_report(playbook: dict) -> str:
    lead = playbook.get("lead", {})
    lines = ["🧭 السيناريو — خريطة الحركة", f"السعر: {fmt_price(playbook.get('current'))}"]
    if lead.get("lead"):
        lines.append(f"الأرجح: {lead['lead_ar']} (ثقة {lead['confidence']})")
        lines.append("السبب: " + lead.get("reason_ar", ""))
    else:
        lines.append("الأرجح: محايد — استنى كسر واضح لأي اتجاه.")
    for title, key, trig_key, word in (("📈 لو صعد", "up", "confirm_up", "فوق"),
                                       ("📉 لو هبط", "down", "confirm_down", "تحت")):
        lines.extend(["", title])
        trig = playbook.get(trig_key)
        if trig:
            tf = f" ({TF_AR.get(trig['timeframe'], trig['timeframe'])})" if trig.get("timeframe") else ""
            lines.append(f"Trigger ({trig['required_event']}): إغلاق وثبات {word} {fmt_price(trig['price'])}{tf}")
        else:
            lines.append("مفيش Trigger هيكلي قريب مؤكد؛ مستويات السيولة للمراقبة فقط.")
        steps = playbook.get(key, [])
        if not steps:
            lines.append("مفيش مستويات مرصودة في الاتجاه ده.")
        for i, s in enumerate(steps, 1):
            zone = f" [{fmt_price(s['zone'][0])}–{fmt_price(s['zone'][1])}]" if s.get("zone") else ""
            lines.append(f"{i}) {fmt_price(s['price'])}{zone} | {s['kind']} | {s['distance_points']:,.1f} نقطة | {s['expect_ar']}")
    other = playbook.get("confirm_down") if lead.get("lead") == "BULLISH" else playbook.get("confirm_up")
    if lead.get("lead") and other:
        lines.extend(["", f"السيناريو يبطل لو السعر أغلق عند {fmt_price(other['price'])} في الاتجاه المعاكس."])
    lines.append("تنبيه: ترجيح فني من اتفاق الفريمات، مش توقع مؤكد.")
    return "\n".join(lines)


def _dir_word(side: str) -> str:
    return "شراء" if side == "BUY" else "بيع"


def _full_block(c: dict, rank: int, current: float) -> List[str]:
    zone = c.get("entry_zone", {})
    entry, stop = c.get("entry_reference"), c.get("stop_loss_reference")
    risk = abs(float(entry) - float(stop)) if entry is not None and stop is not None else None
    tp_text = " · ".join(f"{fmt_price(t.get('price'))} (+{t.get('points', 0):,.0f})"
                         for t in c.get("targets", [])) or "مفيش هدف مرصود"
    dist = abs(float(entry) - current) if entry is not None else 0
    rr = c.get("first_target_rr")
    rr_note = "" if c.get("rr_reliable") else " ⚠️"
    emoji = "🟢" if c.get("side") == "BUY" else "🔴"
    pb = c.get("playbook", {})
    lines = [
        f"#{rank} {emoji} {_dir_word(c.get('side'))} | {c.get('grade')} ({c.get('conviction_score')}) {c.get('verdict_ar')}",
        f"   منطقة {fmt_price(zone.get('low'))}–{fmt_price(zone.get('high'))} ({tf_names_ar(c.get('zone_timeframes'))}) | بعيدة {dist:,.0f} نقطة",
        f"   دخول {fmt_price(entry)} | وقف {fmt_price(stop)}" + (f" (−{risk:,.0f})" if risk is not None else "") +
        f" | أهداف: {tp_text} | RR {rr}{rr_note}",
        "   ليه: " + "؛ ".join(c.get("strengths", [])[:3]),
    ]
    if c.get("weaknesses"):
        lines.append("   عيبها: " + "؛ ".join(c["weaknesses"][:3]))
    lines.append("   خطة: " + pb.get("tp_rule", "") + " | " + pb.get("cancel_rule", ""))
    return lines


def _one_liner(c: dict, current: float) -> str:
    zone = c.get("entry_zone", {})
    emoji = "🟢" if c.get("side") == "BUY" else "🔴"
    tp1 = (c.get("targets") or [{}])[0]
    dist = abs(float(c.get("entry_reference", current)) - current)
    return (f"{emoji} {_dir_word(c.get('side'))} {c.get('grade')} | {fmt_price(zone.get('low'))}–{fmt_price(zone.get('high'))}"
            f" ({tf_names_ar(c.get('zone_timeframes'))}) | بعيدة {dist:,.0f} | وقف {fmt_price(c.get('stop_loss_reference'))}"
            f" | هدف {fmt_price(tp1.get('price'))}")


def _all_candidates(result: dict) -> Dict[str, List[dict]]:
    cmap = result.get("research_candidate_map", {})
    out = {}
    for key in ("buy", "sell"):
        items = list(cmap.get(key, {}).get("ranked_candidates", []))
        items.sort(key=lambda x: (-x.get("conviction_score", 0), x.get("distance_source_atr", 999)))
        out[key] = items
    return out


def _market_point_targets(price: Any, direction: str, result: dict, limit: int = 3) -> List[dict]:
    """Return next observed OHLC/liquidity/zone levels beyond a point, never synthetic prices."""
    if price is None or direction not in ("up", "down"):
        return []
    origin = float(price)
    pool: List[dict] = []
    def add(value: Any, source: str):
        if value is None:
            return
        try:
            v = float(value)
        except (TypeError, ValueError):
            return
        if (v > origin + 1e-5) if direction == "up" else (v < origin - 1e-5):
            pool.append({"price": round(v, 5), "source": source})
    liq = result.get("liquidity", {})
    for key in ("equal_highs", "equal_lows", "higher_timeframe_pools", "context_timeframe_pools"):
        for item in liq.get(key, []) or []:
            add(item.get("price"), f"سيولة {item.get('timeframe') or '15د'}")
    hidden = result.get("hidden_points", {})
    for key in ("key_levels_above", "key_levels_below",
                "operational_swing_points_above", "operational_swing_points_below",
                "liquidity_pools_above", "liquidity_pools_below"):
        for item in hidden.get(key, []) or []:
            add(item.get("price"), f"{item.get('name') or item.get('type') or 'مستوى مخفي'} {item.get('timeframe') or ''}".strip())
    for side in ("buy", "sell"):
        for candidate in (result.get("research_candidate_map", {}).get(side, {}) or {}).get("ranked_candidates", []) or []:
            z = candidate.get("entry_zone") or candidate.get("observed_zone") or {}
            add(z.get("low"), f"حد منطقة {side.upper()}")
            add(z.get("high"), f"حد منطقة {side.upper()}")
    for scenario_side in ("bullish", "bearish"):
        for item in (result.get("market_scenarios", {}).get(scenario_side, {}) or {}).get("route_in_order", []) or []:
            add(item.get("price"), f"مسار {scenario_side}")
            add(item.get("low"), f"نطاق مسار {scenario_side}")
            add(item.get("high"), f"نطاق مسار {scenario_side}")
    # Deduplicate prices while retaining the first provenance label.
    unique = {}
    for item in pool:
        unique.setdefault(item["price"], item)
    ordered = sorted(unique.values(), key=lambda x: x["price"], reverse=(direction == "down"))
    spacing = max(float((result.get("timeframe_analysis", {}).get("15min") or {}).get("atr") or 0), 1e-5)
    picked: List[dict] = []
    last = origin
    for item in ordered:
        if abs(item["price"] - last) >= spacing:
            picked.append(item)
            last = item["price"]
        if len(picked) == limit:
            break
    return [{"name": f"مستوى مراقبة {i+1}", **item} for i, item in enumerate(picked)]


def attach_market_point_targets(result: dict) -> dict:
    """Attach next observed levels to each reported market point for downstream consumers."""
    current = float(result.get("current_price") or 0)
    hidden = result.get("hidden_points", {})
    for key, direction in (("key_levels_above", "up"), ("operational_swing_points_above", "up"),
                           ("liquidity_pools_above", "up"), ("key_levels_below", "down"),
                           ("operational_swing_points_below", "down"), ("liquidity_pools_below", "down")):
        for item in hidden.get(key, []) or []:
            item["projected_targets"] = _market_point_targets(item.get("price"), direction, result)
    liq = result.get("liquidity", {})
    for key in ("equal_highs", "equal_lows", "higher_timeframe_pools", "context_timeframe_pools"):
        for item in liq.get(key, []) or []:
            price = item.get("price")
            direction = "up" if price is not None and float(price) >= current else "down"
            item["projected_targets"] = _market_point_targets(price, direction, result)
    scenarios = result.get("market_scenarios", {})
    for key, direction in (("bullish", "up"), ("bearish", "down")):
        for item in (scenarios.get(key, {}) or {}).get("route_in_order", []) or []:
            point_price = item.get("price")
            if point_price is None and item.get("low") is not None and item.get("high") is not None:
                point_price = item.get("high") if direction == "up" else item.get("low")
            item["projected_targets"] = _market_point_targets(point_price, direction, result)
    for side in ("buy", "sell"):
        direction = "up" if side == "buy" else "down"
        for candidate in (result.get("research_candidate_map", {}).get(side, {}) or {}).get("ranked_candidates", []) or []:
            if candidate.get("targets"):
                candidate["observed_targets"] = [
                    {"name": t.get("name"), "price": t.get("price"),
                     "points_from_reference": t.get("points"), "rr_reference": t.get("rr")}
                    for t in candidate["targets"] if t.get("price") is not None
                ]
                candidate["observed_target_source"] = candidate.get("target_method")
            zone = candidate.get("entry_zone") or {}
            anchor = zone.get("high") if direction == "up" else zone.get("low")
            candidate["market_point_targets"] = _market_point_targets(anchor, direction, result)
    return result


def _candidate_evidence_lines(candidate: dict, rank: int, current: float) -> List[str]:
    """Render an observed market area without executable trade instructions."""
    zone = candidate.get("entry_zone") or candidate.get("observed_zone") or {}
    side = candidate.get("side")
    direction = "منطقة طلب/اهتمام شرائي" if side == "BUY" else "منطقة عرض/اهتمام بيعي"
    score = candidate.get("conviction_score", candidate.get("setup_strength_score", 0))
    grade = candidate.get("grade", candidate.get("strength_grade", "غير مصنف"))
    tfs = tf_names_ar(candidate.get("zone_timeframes", []))
    distance = candidate.get("distance_source_atr")
    distance_text = f" | البعد: {float(distance):.2f} ATR" if distance is not None else ""
    lines = [
        f"{rank}) {direction} | {grade} | تقييم الأدلة {score}/100",
        f"   النطاق المرصود: {fmt_price(zone.get('low'))}–{fmt_price(zone.get('high'))} | الفريمات: {tfs or 'غير متاح'}{distance_text}"
    ]
    observed_targets = candidate.get("observed_targets", []) or []
    if observed_targets:
        lines.append("   أهداف النقطة المرصودة: " + " | ".join(
            f"{t.get('name', 'هدف')} {fmt_price(t.get('price'))}" for t in observed_targets
        ) + f" | المصدر: {candidate.get('observed_target_source', 'مستويات مرصودة')} ")
    else:
        lines.append("   أهداف النقطة المرصودة: غير متاحة من البيانات الحالية — لا يتم اختراع أهداف.")
    strengths = candidate.get("strengths", []) or candidate.get("conditions_met", [])
    weaknesses = candidate.get("weaknesses", []) or candidate.get("conditions_missing", [])
    if strengths:
        lines.append("   الأدلة المؤيدة: " + "؛ ".join(str(x) for x in strengths[:3]))
    if weaknesses:
        lines.append("   الأدلة الناقصة/المعارضة: " + "؛ ".join(str(x) for x in weaknesses[:3]))
    alignment = candidate.get("timeframe_alignment", {})
    if alignment:
        lines.append(
            f"   توافق الفريمات: {alignment.get('aligned_timeframes', 0)}/"
            f"{alignment.get('assessed_timeframes', 0)} | الفريمات المتعارضة: "
            f"{tf_names_ar(alignment.get('contradictory_names', [])) or 'لا يوجد/غير متاح'}"
        )
    lines.append("   ملاحظة: النطاق رصد تحليلي من بيانات الشموع، وليس أمرًا أو توصية تنفيذ.")
    return lines


def _safe_public_candidate(candidate: dict) -> dict:
    """Expose zone evidence only; strip executable price-plan fields from API output."""
    out = dict(candidate)
    zone = out.pop("entry_zone", None)
    if zone is not None:
        out["observed_zone"] = zone
    # Preserve observed, price-action-derived target levels as research metadata;
    # do not expose entry/SL execution instructions in the public candidate.
    raw_targets = out.get("targets", [])
    if raw_targets:
        out["observed_targets"] = [
            {"name": t.get("name"), "price": t.get("price"),
             "points_from_reference": t.get("points"), "rr_reference": t.get("rr")}
            for t in raw_targets if t.get("price") is not None
        ]
        out["observed_target_source"] = out.get("target_method")
    for key in (
        "entry_reference", "entry_reference_method", "stop_loss_reference", "targets",
        "target_method", "first_target_rr", "risk_points", "stop_basis",
        "execution_eligibility_checks", "execution_blockers", "execution_status",
        "execution_ready", "playbook", "entry_label"
    ):
        out.pop(key, None)
    out["status"] = "OBSERVATIONAL_MARKET_AREA_ONLY"
    return out


def _sanitize_public_result(value: Any, parent_key: str = "") -> Any:
    """Recursively sanitize candidate maps while preserving raw analysis evidence."""
    if isinstance(value, list):
        return [_sanitize_public_result(item, parent_key) for item in value]
    if isinstance(value, dict):
        if parent_key == "entry_analysis":
            value = {k: v for k, v in value.items()
                     if k not in {"buy_plan", "sell_plan", "best_plan"}}
        # Pending-order candidates are the explicit analytical deliverable;
        # preserve their entry reference, invalidation and three observed targets.
        if parent_key in {"primary", "backup"}:
            return {k: _sanitize_public_result(v, k) for k, v in value.items()}
        if "side" in value and "entry_zone" in value and (
            "conviction_score" in value or "setup_strength_score" in value
        ):
            return _safe_public_candidate(value)
        return {k: _sanitize_public_result(v, k) for k, v in value.items()}
    return value


def build_telegram_report(result: dict) -> str:
    """Three-part report: separate BUY/SELL, full evidence inventory, and scenarios."""
    market = result.get("market", {})
    quality = result.get("data_validation", {})
    conditions = result.get("market_conditions", {})
    current = result.get("current_price")
    direction_labels = {"BULLISH": "صاعد", "BEARISH": "هابط", "RANGE": "عرضي", "NEUTRAL": "محايد"}
    candidates = {k: [c for c in v if c["lifecycle"]["status"] == "ACCEPTED"]
                  for k, v in _all_candidates(result).items()}
    lines = [
        f"📊 {ENGINE_NAME} | {SYMBOL} | v{VERSION}",
        f"السعر المرجعي: {fmt_price(current)} ({'لحظي' if result.get('price_source') == 'LIVE_QUOTE' else 'آخر إغلاق مكتمل 15د — ليس سعرًا لحظيًا'})",
        f"الاتجاه العام: {direction_labels.get(market.get('directional_bias'), market.get('directional_bias', 'غير متاح'))} | توافق الفريمات: {market.get('timeframe_alignment_score', 'غير متاح')}",
        "نطاق المناطق: تشغيلية 15د/1س/4س فقط | 1ي/1أ/1ش للسياق والاتجاه والسيولة والتحذيرات.",
        f"سلامة البيانات: {quality.get('status', 'غير متاح')} | الفريمات الصالحة: {quality.get('engine_health', {}).get('usable_timeframes', 0)}/{quality.get('engine_health', {}).get('expected_timeframes', len(TIMEFRAMES))}"
    ]
    if quality.get("blockers"):
        lines.append("⛔ موانع التحليل: " + "؛ ".join(quality["blockers"][:8]))
    if conditions.get("warnings"):
        lines.extend("⚠️ " + str(w) for w in conditions["warnings"][:8])

    lines.extend(["", "════════════════════", "1) أقوى نقطتي دخول معلقتين — BUY / SELL", "════════════════════"])
    pending = result.get("entry_analysis", {}).get("pending_orders", {})
    for conflict in result.get("entry_analysis", {}).get("conflicts", []):
        if conflict["resolution"] == "UNRESOLVED":
            a, b = conflict["zone"], conflict["opposing_zone"]
            lines.append(f"⚔️ تعارض غير محسوم: {fmt_price(a['low'])}–{fmt_price(a['high'])} ضد "
                         f"{fmt_price(b['low'])}–{fmt_price(b['high'])} — مفيش دخول من المنطقتين.")
    for side_key, title in (("buy", "🟢 أمر شراء معلق — أقوى منطقة انعكاس قريبة"),
                             ("sell", "🔴 أمر بيع معلق — أقوى منطقة انعكاس قريبة")):
        selection = pending.get(side_key) or {}
        lines.extend(["", title])
        primary = selection.get("primary")
        if not primary:
            blocked = [c for c in _all_candidates(result).get(side_key, [])
                       if c["lifecycle"]["status"] != "ACCEPTED"]
            reason = ("السبب: " + blocked[0]["lifecycle"]["reason_ar"]) if blocked else ""
            lines.append("لم تُستخرج منطقة صالحة لهذا الاتجاه من البيانات الحالية؛ لا يتم اختراع سعر دخول. " + str(reason))
            continue
        lines.extend(_candidate_evidence_lines(primary, 1, float(current or 0)))
        lines.append(f"   سعر المنطقة المرجعي: {fmt_price(primary.get('entry_reference'))} | وقف الإبطال التحليلي: {fmt_price(primary.get('stop_loss_reference'))}")
        lines.append(f"   حالة المنطقة: {primary.get('pending_area_status', 'مراقبة مشروطة')} | {primary.get('pending_activation_rule', '')}")
        obstacle = primary.get("first_obstacle")
        if obstacle:
            lines.append(f"   أقرب عائق محتمل (مراقبة، مش هدف): {fmt_price(obstacle['price'])}")
        targets = primary.get("targets", []) or []
        if targets:
            lines.append("   أهداف الصفقة: " + " | ".join(
                f"{t.get('name')} {fmt_price(t.get('price'))} (RR {t.get('rr')})" for t in targets[:3]))
        else:
            lines.append("   هدف الربح: غير متاح حتى الآن من المستويات الفنية المرصودة؛ المنطقة للمراقبة وليست خطة مكتملة.")
        if primary.get("near_duplicate_areas_merged"):
            lines.append("   تم جمع مناطق متقاربة/متداخلة في نفس الفكرة لتجنب تكرار نقاط الدخول.")
        backup = selection.get("backup")
        if backup:
            bz = backup.get("entry_zone") or {}
            lines.append(f"   المنطقة الاحتياطية التالية فقط: {fmt_price(bz.get('low'))}–{fmt_price(bz.get('high'))} | قوة {backup.get('zone_score')} | البعد {backup.get('distance_source_atr')} ATR")

    lines.extend(["", "════════════════════", "2) باقي النقاط والسيولة والمناطق المستبعدة", "════════════════════"])
    all_zones = [(side, z) for side in ("buy", "sell") for z in candidates.get(side, [])[:2]]
    all_zones.sort(key=lambda pair: (
        -float(pair[1].get("conviction_score", pair[1].get("setup_strength_score", 0)) or 0),
        float(pair[1].get("distance_source_atr", 999) or 999)
    ))
    lines.append(f"أهم المناطق الإضافية فقط (بحد أقصى منطقتين لكل اتجاه): {len(all_zones)}")
    for rank, (side, candidate) in enumerate(all_zones, 1):
        zone = candidate.get("entry_zone") or candidate.get("observed_zone") or {}
        lines.append(
            f"{rank}) {side.upper()} {fmt_price(zone.get('low'))}–{fmt_price(zone.get('high'))} "
            f"| قوة الأدلة {candidate.get('conviction_score', candidate.get('setup_strength_score', 0))}/100 "
            f"| الفريمات {tf_names_ar(candidate.get('zone_timeframes', []))} "
            f"| المسافة {candidate.get('distance_source_atr', 'غير متاح')} ATR"
        )
        for evidence in candidate.get("source_zones", []):
            lines.append(f"   المصدر: {evidence.get('timeframe')} | الدرجة {evidence.get('score')} | "
                         f"الاختبارات {evidence.get('tests')} | العمر {evidence.get('age_candles')} شمعة")

    liquidity = result.get("liquidity", {})
    lines.extend(["", "💧 تجمعات السيولة المرصودة/المستنتجة (وليست دفتر أوامر حقيقيًا)"])
    pools = list(liquidity.get("equal_highs", [])) + list(liquidity.get("equal_lows", []))
    pools += list(liquidity.get("higher_timeframe_pools", []))
    seen = set()
    pools.sort(key=lambda p: (abs(float(p.get("price", current or 0)) - float(current or 0)),
                              str(p.get("timeframe") or "")))
    for pool in pools:
        key = (pool.get("type"), pool.get("timeframe"), pool.get("price"))
        if key in seen:
            continue
        seen.add(key)
        p_price = pool.get("price")
        p_dir = "up" if p_price is not None and float(p_price) >= float(current or 0) else "down"
        p_targets = _market_point_targets(p_price, p_dir, result)
        p_targets_text = " | ".join(fmt_price(t["price"]) for t in p_targets) or "لا توجد مستويات تالية مرصودة"
        lines.append(f"- {pool.get('type')} {fmt_price(p_price)} | "
                     f"الفريم {pool.get('timeframe') or '15د'} | لمسات {pool.get('touches', 0)} "
                     f"| المصدر {pool.get('source', 'OHLC_EQUAL_PIVOTS')} | "
                     f"{pool.get('liquidity_data_type', 'INFERRED_FROM_CANDLE_PRICE_ACTION_NOT_ORDER_BOOK')} "
                     f"| مستويات مراقبة تالية (ليست أهداف): {p_targets_text}")

    hidden = result.get("hidden_points", {})
    for label, key in (("نقاط مخفية أعلى السعر", "key_levels_above"),
                       ("نقاط مخفية أسفل السعر", "key_levels_below")):
        lines.append(label + ":")
        vals = hidden.get(key, [])
        if not vals:
            lines.append("- لا توجد مستويات مرصودة.")
        for item in vals:
            p_price = item.get("price")
            p_dir = "up" if label.endswith("أعلى السعر") else "down"
            p_targets = _market_point_targets(p_price, p_dir, result)
            p_targets_text = " | ".join(fmt_price(t["price"]) for t in p_targets) or "لا توجد مستويات تالية مرصودة"
            lines.append(f"- {item.get('name')} {fmt_price(p_price)} | "
                         f"الفريم {item.get('timeframe')} | المصدر {item.get('source')} "
                         f"| مستويات مراقبة تالية: {p_targets_text}")

    for label, key in (("قمم محورية تشغيلية أعلى السعر", "operational_swing_points_above"),
                       ("قيعان محورية تشغيلية أسفل السعر", "operational_swing_points_below")):
        points = hidden.get(key, [])
        lines.append(label + ":")
        for point in points:
            p_price = point.get("price")
            p_dir = "up" if label.endswith("أعلى السعر") else "down"
            p_targets = _market_point_targets(p_price, p_dir, result)
            p_targets_text = " | ".join(fmt_price(t["price"]) for t in p_targets) or "لا توجد مستويات تالية مرصودة"
            lines.append(f"- {point.get('type')} {fmt_price(p_price)} | "
                         f"{point.get('timeframe')} | {point.get('datetime')} | "
                         f"العمر {point.get('age_candles')} شمعة | المصدر {point.get('source')} "
                         f"| مستويات مراقبة تالية: {p_targets_text}")

    excluded = result.get("excluded_zones", {})
    for key, title in (("buy", "مناطق طلب مستبعدة"), ("sell", "مناطق عرض مستبعدة")):
        items = excluded.get(key, [])
        lines.append(f"{title}: {len(items)}")
        for item in items:
            lines.append(f"- {fmt_price(item.get('low'))}–{fmt_price(item.get('high'))} "
                         f"| {item.get('timeframe')} | السبب: {item.get('reason_ar')}")

    lines.extend(["", "════════════════════", "3) السيناريوهات وشروط التأكيد والإبطال", "════════════════════"])
    scenarios = result.get("market_scenarios", {})
    for key, title in (("bullish", "📈 السيناريو الصاعد"), ("bearish", "📉 السيناريو الهابط")):
        scenario = scenarios.get(key, {})
        lines.extend(["", title, "شرط التأكيد: " + str(scenario.get("activation") or "غير متاح")])
        route_items = scenario.get("route_in_order", [])
        if not route_items:
            lines.append("لا توجد مستويات مسار مرصودة كافية.")
        for i, item in enumerate(route_items, 1):
            if "price" in item:
                route_dir = "up" if key == "bullish" else "down"
                p_targets = _market_point_targets(item.get("price"), route_dir, result)
                p_targets_text = " | ".join(fmt_price(t["price"]) for t in p_targets) or "لا توجد مستويات تالية مرصودة"
                lines.append(f"{i}) {fmt_price(item.get('price'))} | {item.get('type', 'مستوى مرصود')} | {item.get('reaction_watch', '')} | مستويات مراقبة تالية: {p_targets_text}")
            else:
                lines.append(f"{i}) نطاق {fmt_price(item.get('low'))}–{fmt_price(item.get('high'))} | {item.get('reaction_watch', '')}")
        lines.append("شرط الإبطال: " + str(scenario.get('invalidation') or "غير متاح"))
    conflicts = result.get("structure_conflicts", [])
    lines.append("التعارضات بين الفريمات: " + (tf_names_ar(conflicts) if conflicts else "لا يوجد تعارض هيكلي مرصود/غير متاح"))
    lines.append("تنبيه: تقييم الأدلة ليس احتمال نجاح. السيولة هنا مستنتجة من OHLC؛ لا تتوفر بيانات دفتر أوامر.")
    return "\n".join(lines)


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


def build_all_zones_report(result: dict) -> str:
    """Complete observational zone inventory, with evidence and exclusions."""
    current = result.get("current_price")
    candidates = _all_candidates(result)
    lines = ["📋 التقرير الكامل — سجل المناطق المرصودة", f"السعر المرجعي: {fmt_price(current)}"]
    merged = [(side, c) for side in ("buy", "sell") for c in candidates.get(side, [])]
    merged.sort(key=lambda pair: -float(pair[1].get("conviction_score", pair[1].get("setup_strength_score", 0)) or 0))
    lines.extend(["", f"إجمالي المناطق: {len(merged)} | الترتيب: قوة الأدلة من الأعلى للأقل"])
    for rank, (side, candidate) in enumerate(merged, 1):
        lines.extend(_candidate_evidence_lines(candidate, rank, float(current or 0)))
        life = candidate.get("lifecycle", {})
        lines.append(f"   المسار: {candidate.get('zone_id')} → {life.get('status')} | {life.get('reason_ar')}")
    excluded = result.get("excluded_zones", {})
    for key, title in (("buy", "مناطق شرائية لم تجتز الفلاتر"), ("sell", "مناطق بيعية لم تجتز الفلاتر")):
        items = excluded.get(key, [])
        lines.extend(["", f"🚫 {title} ({excluded.get('counts', {}).get(key, len(items))})"])
        for item in items:
            lines.append(
                f"- {fmt_price(item.get('low'))}–{fmt_price(item.get('high'))} "
                f"({TF_AR.get(item.get('timeframe'), item.get('timeframe', 'غير معروف'))}): "
                f"{item.get('reason_ar', 'سبب غير متاح')}"
            )
    lines.append("\nملاحظة: المناطق المستبعدة ظاهرة بسبب الاستبعاد، ولا تُعرض كفرص أو تعليمات تنفيذ.")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Flask API
# ---------------------------------------------------------------------------

@app.get("/")
def health():
    return jsonify({
        "status": "ok", "engine": ENGINE_NAME, "version": VERSION,
        "symbol": SYMBOL, "timeframes": TIMEFRAMES,
        "max_candles_per_timeframe": MAX_CANDLES,
        "minimum_complete_candles": MIN_COMPLETE_CANDLES,
        "preferred_complete_candles": PREFERRED_COMPLETE_CANDLES,
        "configured_source_timezone": os.getenv("SOURCE_TIMEZONE") or None,
        "source_timezones_by_timeframe": {
            tf: os.getenv("SOURCE_TIMEZONE_" + tf.upper()) or DEFAULT_SOURCE_TIMEZONES.get(tf)
            for tf in TIMEFRAMES
        },
        "candle_timestamp_type": CANDLE_TIMESTAMP_TYPE,
        "live_quote_required": LIVE_QUOTE_REQUIRED,
        "live_quote_max_age_seconds": LIVE_QUOTE_MAX_AGE_SECONDS,
        "max_plan_distance_atr": MAX_PLAN_DISTANCE_ATR,
        "max_monitor_zone_distance_atr": MAX_MONITOR_ZONE_DISTANCE_ATR,
        "minimum_strong_entry_strength": MIN_STRONG_ENTRY_STRENGTH,
        "minimum_rocket_entry_strength": MIN_ROCKET_ENTRY_STRENGTH,
        "minimum_plan_zone_score": MIN_PLAN_ZONE_SCORE,
        "stop_buffer_atr": STOP_BUFFER_ATR, "near_source_atr": NEAR_SOURCE_ATR,
        "quiet_atr_ratio": QUIET_ATR_RATIO, "rocket_min_aligned_timeframes": ROCKET_MIN_ALIGNED_TFS,
        "timestamp_policy": "epoch or timezone-offset timestamps accepted; naive timestamps use configured per-timeframe IANA timezone",
        "engine_health_monitor": "enabled",
        "partial_timeframe_policy": "15min reference required; other timeframes may be excluded with warnings",
        "plan_policy": "discovery_separate_from_execution; independent_conditional_pending_buy_and_sell_areas; quality_first_ranking; observed_targets_only; no_auto_execution; standalone_market_scenarios"
    })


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
        result = analyze_market(frames, quality, live_quote,
                                news_events=extract_news_events(payload))
        result["telegram_report"] = build_telegram_report(result)
        result["telegram_report_parts"] = split_report(result["telegram_report"])
        if os.getenv("INCLUDE_LEGACY_REPORT", "").strip() in {"1", "true", "yes"}:
            result["telegram_report_legacy"] = result["telegram_report"]
        result["telegram_scenario_report"] = build_scenario_playbook_report(result["scenario_playbook"])
        result["telegram_all_zones_report"] = build_all_zones_report(result)
        result["telegram_all_zones_parts"] = split_report(result["telegram_all_zones_report"])
        result = _sanitize_public_result(result)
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
