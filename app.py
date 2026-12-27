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

VERSION = "9.6.0"
ENGINE_NAME = "Gold Analysis Engine"
SYMBOL = "XAU/USD"
TIMEFRAMES = ["5min", "15min", "1h", "4h", "1day", "1week", "1month"]
TF_SECONDS = {
    "5min": 300, "15min": 900, "1h": 3600, "4h": 14400,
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

# v9.6: discovery is not capped by distance or a minimum score.
# These two thresholds remain ONLY for the legacy compact execution-plan selector.
MAX_PLAN_DISTANCE_ATR = float(os.getenv("MAX_PLAN_DISTANCE_ATR", "2.0"))
MIN_PLAN_ZONE_SCORE = float(os.getenv("MIN_PLAN_ZONE_SCORE", "70"))
# Kept for backward-compatible health/config reporting; no longer used to delete zones.
LEGACY_MONITOR_DISTANCE_ATR = 30.0  # reporting only; never excludes candidates
# Research labels rank candidates; they do not decide whether candidates are displayed.
MIN_STRONG_ENTRY_STRENGTH = float(os.getenv("MIN_STRONG_ENTRY_STRENGTH", "70"))
MIN_ROCKET_ENTRY_STRENGTH = float(os.getenv("MIN_ROCKET_ENTRY_STRENGTH", "82"))
if MAX_PLAN_DISTANCE_ATR <= 0:
    raise ValueError("MAX_PLAN_DISTANCE_ATR must be positive")
if not 0 <= MIN_PLAN_ZONE_SCORE <= 100:
    raise ValueError("MIN_PLAN_ZONE_SCORE must be between 0 and 100")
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
ROUND_NUMBER_STEP = float(os.getenv("ROUND_NUMBER_STEP", "50"))
ANOMALY_RANGE_MULT = float(os.getenv("ANOMALY_RANGE_MULT", "6"))     # last 15m candle vs median range of previous 50
CONTRADICTION_VOTES_FRESH_BREAK = os.getenv("CONTRADICTION_VOTES_FRESH_BREAK", "1") == "1"

# v8.4: hard limits so no level or target is ever far from price (price units = "points")
MAX_ENTRY_DISTANCE_ATR1H = float(os.getenv("MAX_ENTRY_DISTANCE_ATR1H", "5"))
MAX_ENTRY_DISTANCE_POINTS = float(os.getenv("MAX_ENTRY_DISTANCE_POINTS", "90"))
MAX_TARGET_DISTANCE_POINTS = float(os.getenv("MAX_TARGET_DISTANCE_POINTS", "150"))
MIN_EXECUTION_RR = float(os.getenv("MIN_EXECUTION_RR", "1.5"))
MAX_ENTRY_EXTENSION_ATR = float(os.getenv("MAX_ENTRY_EXTENSION_ATR", "0.5"))
if MIN_EXECUTION_RR <= 0 or MAX_ENTRY_EXTENSION_ATR <= 0:
    raise ValueError("execution-quality thresholds must be positive")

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
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d",
                    "%m/%d/%Y %H:%M:%S", "%m/%d/%Y %H:%M", "%m/%d/%Y"):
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


# Twelve Data feed is configured to provide seven timeframe timestamps in UTC, including 5m execution precision.
# Naive timestamps are therefore interpreted as UTC unless an explicit per-feed
# or per-timeframe timezone override is supplied. Offset-aware timestamps remain
# authoritative and are normalized to UTC without changing their instant.
DEFAULT_SOURCE_TIMEZONES = {tf: "UTC" for tf in TIMEFRAMES}


def find_source_timezone(payload: Any, timeframe: str,
                         timeframe_payload: Any = None) -> Optional[str]:
    if timeframe not in TIMEFRAMES:
        raise ValueError(f"unsupported_timeframe:{timeframe}")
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
            zone = DEFAULT_SOURCE_TIMEZONES[timeframe]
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
                notes.append(f"{tf}:timezone_defaulted_to_UTC:naive_timestamps_interpreted_as_UTC")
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

    # Align every timeframe to a single as-of timestamp: the close of the latest
    # completed 15-minute candle. This prevents higher-timeframe look-ahead.
    primary = frames.get("15min") or []
    if primary:
        cutoff_dt = candle_end_time(
            datetime.fromtimestamp(primary[-1]["_ts"], tz=timezone.utc), "15min")
        cutoff_ts = cutoff_dt.timestamp()
        for tf, candles in list(frames.items()):
            before = len(candles)
            aligned = [
                candle for candle in candles
                if candle_end_time(
                    datetime.fromtimestamp(candle["_ts"], tz=timezone.utc), tf
                ).timestamp() <= cutoff_ts
            ]
            frames[tf] = aligned
            dropped = before - len(aligned)
            diagnostics.setdefault(tf, {})["asof_cutoff_utc"] = cutoff_dt.isoformat()
            diagnostics[tf]["dropped_after_primary_cutoff"] = dropped
            diagnostics[tf]["synchronized_complete_count"] = len(aligned)
            if dropped:
                notes.append(f"{tf}:dropped_{dropped}_candles_after_15min_asof_cutoff")
            if tf != "15min" and len(aligned) < MIN_COMPLETE_CANDLES:
                errors.append(
                    f"{tf}:insufficient_synchronized_candles:{len(aligned)}<{MIN_COMPLETE_CANDLES}"
                )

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
                "timestamp_assumption": f"candle_{CANDLE_TIMESTAMP_TYPE}_time; naive timestamps interpreted as UTC; explicit offsets honored",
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
            "policy": "continue_with_valid_timeframes; 15min_reference_required",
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

GAP_AWARE_MAX_STEP_SECONDS = 4 * 3600   # gap handling applies to intraday series only


def _typical_step(candles: List[dict]) -> Optional[float]:
    ts = [c.get("_ts") for c in candles[-60:] if c.get("_ts") is not None]
    diffs = sorted(b - a for a, b in zip(ts, ts[1:]) if b > a)
    return diffs[len(diffs) // 2] if diffs else None


def _is_time_gap(cur: dict, prev: dict, step: Optional[float]) -> bool:
    if step is None or step > GAP_AWARE_MAX_STEP_SECONDS:
        return False
    a, b = cur.get("_ts"), prev.get("_ts")
    return a is not None and b is not None and (a - b) > 1.5 * step


def atr(candles: List[dict], period: int = 14) -> float:
    """ATR. On intraday series, a true-range term that spans a time gap (weekend,
    missing candles) uses the candle's own range only, so one gap does not inflate
    volatility and zone widths for the next `period` candles."""
    if len(candles) < 2:
        return 0.0
    step = _typical_step(candles)
    trs = []
    for i in range(1, len(candles)):
        cur, prev = candles[i], candles[i - 1]
        if _is_time_gap(cur, prev, step):
            trs.append(cur["high"] - cur["low"])
            continue
        trs.append(max(cur["high"] - cur["low"],
                       abs(cur["high"] - prev["close"]),
                       abs(cur["low"] - prev["close"])))
    sample = trs[-period:]
    return sum(sample) / len(sample) if sample else 0.0


def atr_gaps_in_window(candles: List[dict], period: int = 14) -> int:
    step = _typical_step(candles)
    window = candles[-(period + 1):]
    return sum(1 for i in range(1, len(window)) if _is_time_gap(window[i], window[i - 1], step))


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


def liquidity_map(candles: List[dict], current: float, volatility: float) -> dict:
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
            sweep = {"side": "BUY_SIDE_SWEPT", "level": round(level, 5)}
    if sweep is None and old_lows:
        level = min(old_lows[-5:])
        if any(c["low"] < level and c["close"] > level for c in recent):
            sweep = {"side": "SELL_SIDE_SWEPT", "level": round(level, 5)}
    # Add explicit role and relative-location labels. EQH/EQL type is determined
    # by pivot origin, not by whether the pool currently sits above/below price.
    annotated = []
    for pool in eqh + eql:
        item = dict(pool)
        item["timeframe"] = "15min"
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
        tests, inside = 0, True  # candles leaving the base are not a retest
        for candle in later:
            overlaps = candle["low"] <= hi and candle["high"] >= lo
            if overlaps and not inside:
                tests += 1
            inside = overlaps
        if tests > 3:
            reject("OVER_TESTED", "اتختبرت أكتر من 3 مرات (ضعفت)", lo, hi, i)
            continue
        mid = (lo + hi) / 2
        # Keep an overlapping reaction area visible, but never treat it as a clean
        # pending BUY/SELL zone until the whole zone is on the correct side.
        price_relation = ("INSIDE_ZONE" if lo <= current <= hi else
                          "ZONE_BELOW_PRICE" if hi < current else "ZONE_ABOVE_PRICE")
        impulse_score = min(1.0, impulse / max(volatility*2.2, 1e-9))
        freshness_horizon = {
            "5min": 72, "15min": 48, "1h": 72, "4h": 60,
            "1day": 45, "1week": 26, "1month": 12
        }.get(tf, 48)
        freshness = max(0.0, 1 - age / freshness_horizon)
        test_score = {0: 1.0, 1: 0.92, 2: 0.72, 3: 0.45}.get(tests, 0)
        narrow = max(0.0, 1 - width/max(volatility*1.8, 1e-9))
        reaction = rejection_strength(base, side)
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
            "status": "VALID_UNCONFIRMED",
            "price_relation": price_relation,
            "entry_side_geometry": bool((side == "BUY" and hi < current) or
                                         (side == "SELL" and lo > current))
        })
    return zones




def detect_wyckoff_price_action_events(candles: List[dict], timeframe: str,
                                      lookback: int = 20) -> List[dict]:
    """Flag OHLC-only spring/upthrust-like sweeps; not full Wyckoff phase analysis."""
    if len(candles) < lookback + 1:
        return []
    events = []
    start = max(lookback, len(candles) - 8)
    for i in range(start, len(candles)):
        prior = candles[max(0, i-lookback):i]
        if len(prior) < lookback:
            continue
        bar = candles[i]
        range_low = min(float(x["low"]) for x in prior)
        range_high = max(float(x["high"]) for x in prior)
        candle_range = max(float(bar["high"] - bar["low"]), 1e-9)
        lower_wick = min(float(bar["open"]), float(bar["close"])) - float(bar["low"])
        upper_wick = float(bar["high"]) - max(float(bar["open"]), float(bar["close"]))
        if float(bar["low"]) < range_low and float(bar["close"]) > range_low and lower_wick / candle_range >= 0.25:
            events.append({
                "timeframe": timeframe, "event": "SPRING_LIKE_LIQUIDITY_SWEEP",
                "side": "BUY", "reference_price": round(range_low, 5),
                "extreme_price": round(float(bar["low"]), 5),
                "datetime": bar.get("datetime"), "wick_ratio": round(lower_wick/candle_range, 3),
                "confirmation": "OHLC_PRICE_ACTION_ONLY_VOLUME_UNCONFIRMED"
            })
        if float(bar["high"]) > range_high and float(bar["close"]) < range_high and upper_wick / candle_range >= 0.25:
            events.append({
                "timeframe": timeframe, "event": "UPTHRUST_LIKE_LIQUIDITY_SWEEP",
                "side": "SELL", "reference_price": round(range_high, 5),
                "extreme_price": round(float(bar["high"]), 5),
                "datetime": bar.get("datetime"), "wick_ratio": round(upper_wick/candle_range, 3),
                "confirmation": "OHLC_PRICE_ACTION_ONLY_VOLUME_UNCONFIRMED"
            })
    return events[-6:]


def build_fvg_zones(candles: List[dict], current: float, side: str, tf: str) -> List[dict]:
    """Detect three-candle ICT-style fair-value gaps from OHLC only.

    These are price-imbalance proxies, not evidence of institutional orders.
    Fully mitigated, invalidated, wrong-side, or excessively wide gaps are excluded.
    """
    volatility = atr(candles)
    if volatility <= 0 or len(candles) < 3:
        return []
    zones = []
    for i in range(2, len(candles)):
        left, impulse, right = candles[i-2], candles[i-1], candles[i]
        if side == "BUY":
            if right["low"] <= left["high"]:
                continue
            low, high = float(left["high"]), float(right["low"])
            directional_body = float(impulse["close"] - impulse["open"])
            fully_mitigated = any(float(x["low"]) <= low for x in candles[i+1:])
            wrong_side = low >= current
        else:
            if right["high"] >= left["low"]:
                continue
            low, high = float(right["high"]), float(left["low"])
            directional_body = float(impulse["open"] - impulse["close"])
            fully_mitigated = any(float(x["high"]) >= high for x in candles[i+1:])
            wrong_side = high <= current
        width = high - low
        age = len(candles) - 1 - i
        body = max(0.0, directional_body)
        if width <= max(0.03 * volatility, 0.01) or width > 1.8 * volatility:
            continue
        if body < 0.45 * volatility or age > 180 or fully_mitigated or wrong_side:
            continue
        later = candles[i+1:]
        tests = sum(1 for j, x in enumerate(later)
                    if ((x["low"] <= high and x["high"] >= low) and
                        (j == 0 or not (later[j-1]["low"] <= high and later[j-1]["high"] >= low))))
        freshness = max(0.0, 1.0 - age / 180.0)
        impulse_score = min(1.0, body / (1.5 * volatility))
        gap_score = min(1.0, width / (0.8 * volatility))
        score = min(94.0, 54.0 + 18.0 * impulse_score + 12.0 * gap_score + 10.0 * freshness - min(tests, 3) * 3.0)
        mid = (low + high) / 2
        zones.append({
            "side": side, "timeframe": tf, "low": round(low, 5), "high": round(high, 5),
            "mid": round(mid, 5), "score": round(score, 1),
            "age_candles": age, "tests": tests, "source_atr": round(volatility, 5),
            "wide_zone": False, "impulse_strength": round(impulse_score, 3),
            "reaction_strength": round(min(1.0, body / max(volatility, 1e-9)), 3),
            "distance": round(abs(current-mid), 5),
            "distance_atr": round(abs(current-mid)/volatility, 2),
            "strength_label": "STRONG" if score >= 75 else "MODERATE" if score >= 60 else "WEAK",
            "status": "UNMITIGATED_FVG_OHLC_PROXY", "zone_type": "FVG",
            "price_relation": ("INSIDE_ZONE" if low <= current <= high else "ZONE_BELOW_PRICE" if high < current else "ZONE_ABOVE_PRICE"),
            "entry_side_geometry": bool((side == "BUY" and high < current) or (side == "SELL" and low > current)),
            "reference_basis": "FAIR_VALUE_GAP_OHLC_PROXY"
        })
    return zones


def build_order_block_zones(candles: List[dict], current: float, side: str, tf: str) -> List[dict]:
    """Detect conservative OHLC order-block proxies after a displacement break.

    This is a mechanical last-opposing-candle heuristic; it cannot identify
    actual institutional orders, resting liquidity, or hidden order flow.
    """
    volatility = atr(candles)
    if volatility <= 0 or len(candles) < 12:
        return []
    zones = []
    for i in range(10, len(candles)):
        impulse = candles[i]
        body = abs(float(impulse["close"] - impulse["open"]))
        if body < 1.2 * volatility:
            continue
        prior = candles[max(0, i-10):i]
        if side == "BUY":
            if impulse["close"] <= impulse["open"] or impulse["close"] <= max(x["high"] for x in prior):
                continue
            opposing = next((candles[j] for j in range(i-1, max(i-4, -1), -1)
                             if candles[j]["close"] < candles[j]["open"]), None)
            if not opposing:
                continue
            low, high = float(opposing["low"]), float(opposing["open"])
            invalidated = any(float(x["close"]) < low for x in candles[i+1:])
            wrong_side = low >= current
        else:
            if impulse["close"] >= impulse["open"] or impulse["close"] >= min(x["low"] for x in prior):
                continue
            opposing = next((candles[j] for j in range(i-1, max(i-4, -1), -1)
                             if candles[j]["close"] > candles[j]["open"]), None)
            if not opposing:
                continue
            low, high = float(opposing["open"]), float(opposing["high"])
            invalidated = any(float(x["close"]) > high for x in candles[i+1:])
            wrong_side = high <= current
        width = high - low
        age = len(candles) - 1 - i
        if width <= 0 or width > 1.8 * volatility or age > 180 or invalidated or wrong_side:
            continue
        later = candles[i+1:]
        tests = sum(1 for j, x in enumerate(later)
                    if ((x["low"] <= high and x["high"] >= low) and
                        (j == 0 or not (later[j-1]["low"] <= high and later[j-1]["high"] >= low))))
        freshness = max(0.0, 1.0 - age / 180.0)
        impulse_score = min(1.0, body / (2.0 * volatility))
        score = min(96.0, 62.0 + 18.0 * impulse_score + 10.0 * freshness - min(tests, 3) * 4.0)
        mid = (low + high) / 2
        zones.append({
            "side": side, "timeframe": tf, "low": round(low, 5), "high": round(high, 5),
            "mid": round(mid, 5), "score": round(score, 1),
            "age_candles": age, "tests": tests, "source_atr": round(volatility, 5),
            "wide_zone": False, "impulse_strength": round(impulse_score, 3),
            "reaction_strength": round(min(1.0, body / max(2.0 * volatility, 1e-9)), 3),
            "distance": round(abs(current-mid), 5),
            "distance_atr": round(abs(current-mid)/volatility, 2),
            "strength_label": "STRONG" if score >= 75 else "MODERATE" if score >= 60 else "WEAK",
            "status": "UNMITIGATED_ORDER_BLOCK_OHLC_PROXY", "zone_type": "ORDER_BLOCK",
            "price_relation": ("INSIDE_ZONE" if low <= current <= high else "ZONE_BELOW_PRICE" if high < current else "ZONE_ABOVE_PRICE"),
            "entry_side_geometry": bool((side == "BUY" and high < current) or (side == "SELL" and low > current)),
            "reference_basis": "ORDER_BLOCK_OHLC_PROXY"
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
            larger_width = max(zone["high"] - zone["low"], candidate["high"] - candidate["low"])
            # A very wide zone must not swallow a narrow, precise one.
            if (smaller_width > 0 and overlap / smaller_width >= 0.35
                    and larger_width <= 2.5 * smaller_width):
                match = candidate
                break
        if match:
            # v8.9: confluence must not widen the execution geometry.
            # Keep the narrowest overlapping source zone for the actual entry;
            # retain all contributing timeframes only as contextual evidence.
            tfs = set(match["timeframes"])
            is_new_timeframe = zone["timeframe"] not in tfs
            tfs.add(zone["timeframe"])
            types = set(match.get("zone_types", ["PIVOT_SUPPLY_DEMAND"]))
            types.add(zone.get("zone_type", "PIVOT_SUPPLY_DEMAND"))
            match["zone_types"] = sorted(types)
            old_width = float(match["high"]) - float(match["low"])
            new_width = float(zone["high"]) - float(zone["low"])
            best_score = max(float(match["score"]), float(zone["score"]))
            bonus = 2.0 if is_new_timeframe else 0.0
            if new_width < old_width:
                preserved_tfs = sorted(tfs)
                match.update({k: zone[k] for k in (
                    "side", "low", "high", "mid", "distance", "distance_atr",
                    "strength_label", "age_candles", "tests", "impulse_strength",
                    "reaction_strength", "source_atr", "wide_zone", "status") if k in zone})
                match["timeframes"] = preserved_tfs
            else:
                match["timeframes"] = sorted(tfs)
            match["score"] = round(min(98.0, best_score + bonus), 1)
            match["reference_basis"] = "MULTI_SOURCE_OHLC_ZONE"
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
                "zone_types": [zone.get("zone_type", "PIVOT_SUPPLY_DEMAND")],
                "reference_basis": zone.get("reference_basis", "DEMAND_SUPPLY_ZONE")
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
    # A structure break only confirms this setup if it occurred AFTER the
    # most recent touch of this zone. Older BOS/CHoCH events cannot confirm
    # a later retest. `end` is an exclusive candle index, so end - 1 is the
    # candle on which the event was observed.
    last_touch_abs_index = (len(candles) - len(recent) + touch_offsets[-1]) if touched else None
    post_touch_structure = [
        (end, item) for end, item in recent_structure
        if touched and end > (last_touch_abs_index + 1)
    ]
    bos_events = [(end, item) for end, item in post_touch_structure if item.get("bos") == expected_bos]
    choch_events = [(end, item) for end, item in post_touch_structure if item.get("choch") == expected_choch]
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
                   opposing_zones: List[dict], volatility: float) -> Tuple[List[float], str]:
    """Use both 15m and higher-timeframe pools; HTF pools retain their source."""
    primary_key = "buy_side_liquidity" if side == "BUY" else "sell_side_liquidity"
    candidates = []
    pools = list(liquidity.get(primary_key, []))
    for pool in liquidity.get("higher_timeframe_pools", []):
        expected_type = "EQUAL_HIGHS" if side == "BUY" else "EQUAL_LOWS"
        if pool.get("type") == expected_type:
            pools.append(pool)
    seen_prices = set()
    for pool in pools:
        price = pool.get("price")
        if price is None:
            continue
        price = float(price)
        is_ahead = price > entry if side == "BUY" else price < entry
        if is_ahead and round(price, 5) not in seen_prices:
            candidates.append((price, "OBSERVED_LIQUIDITY_HTF" if pool.get("timeframe") else "OBSERVED_LIQUIDITY"))
            seen_prices.add(round(price, 5))
    for zone in opposing_zones:
        boundary = zone["low"] if side == "BUY" else zone["high"]
        if boundary > entry if side == "BUY" else boundary < entry:
            candidates.append((boundary, "OPPOSING_ZONE_BOUNDARY"))
    candidates.sort(key=lambda x: x[0], reverse=(side == "SELL"))
    selected = []
    for price, source in candidates:
        distance = abs(price - entry)
        if distance > MAX_TARGET_DISTANCE_POINTS:
            continue
        if distance < max(risk * 1.35, volatility * 0.25):
            continue
        if selected and abs(price - selected[-1][0]) < max(volatility * 0.20, 1e-8):
            continue
        selected.append((price, source))
        if len(selected) == 3:
            break
    return [x[0] for x in selected], (selected[0][1] if selected else "NO_VALID_OBSERVED_TARGET")


def make_trade_plan(zone: Optional[dict], side: str, current: float,
                    volatility: float, liquidity: dict,
                    data_blocked: bool, primary_candles: List[dict],
                    opposing_zones: List[dict], directional_bias: str,
                    price_is_live: bool = False,
                    timeframe_analysis: Optional[dict] = None) -> Optional[dict]:
    if not zone or volatility <= 0:
        return None
    if zone.get("score", 0) < MIN_PLAN_ZONE_SCORE:
        return None
    distance_atr = abs(current - zone["mid"]) / volatility
    if distance_atr > MAX_PLAN_DISTANCE_ATR:
        return None
    low, high, zone_midpoint = zone["low"], zone["high"], zone["mid"]
    # v8.8: the plan is entered at the current analysis price after confirmation,
    # never at a stale zone midpoint that may already be behind the market.
    entry = float(current)
    source_atr = float(zone.get("source_atr") or volatility)
    if high <= low or source_atr <= 0 or (high - low) > source_atr * 2.2:
        return None
    extension_points = (max(0.0, entry-high) if side == "BUY" else max(0.0, low-entry))
    extension_atr = extension_points / volatility if volatility > 0 else float("inf")
    if extension_atr > MAX_ENTRY_EXTENSION_ATR:
        return None

    evidence = confirmation_evidence(primary_candles, zone, side, volatility, liquidity, directional_bias)
    # A price band is not an entry. Do not emit a trade plan until the full
    # touch + rejection + displacement + fresh structure + sweep/alignment
    # sequence has been confirmed by the existing evidence engine.
    if data_blocked or not evidence.get("confirmed"):
        return None
    expected_bias = "BULLISH" if side == "BUY" else "BEARISH"
    expected_choch = "BULLISH_CHOCH" if side == "BUY" else "BEARISH_CHOCH"
    htf = timeframe_analysis or {}
    assessed_htf = {tf: item for tf, item in htf.items() if tf not in {"5min", "15min"}}
    supportive_htf = [tf for tf, item in assessed_htf.items()
                      if not item.get("structure_consistency", {}).get("contradiction") and
                      (item.get("direction") == expected_bias or
                       item.get("structure", {}).get("choch") == expected_choch)]
    required_htf = max(2, int(math.ceil(0.60 * len(assessed_htf)))) if len(assessed_htf) >= 2 else 3
    four_hour = assessed_htf.get("4h", {})
    four_hour_support = bool(
        four_hour and not four_hour.get("structure_consistency", {}).get("contradiction") and
        (four_hour.get("direction") == expected_bias or
         four_hour.get("structure", {}).get("choch") == expected_choch)
    )
    if len(assessed_htf) < 2 or len(supportive_htf) < required_htf or not four_hour_support:
        return None
    opposite_bias = "BEARISH" if side == "BUY" else "BULLISH"
    aligned = directional_bias == expected_bias
    # A counter-trend candidate is retained only when a full reversal sequence exists.
    if directional_bias == opposite_bias and not evidence["reversal_confirmed"]:
        return None

    stop_buffer = source_atr * STOP_BUFFER_ATR
    stop = low - stop_buffer if side == "BUY" else high + stop_buffer
    risk = (entry - stop) if side == "BUY" else (stop - entry)
    if risk <= 0:
        return None
    targets, target_source = select_targets(side, entry, risk, liquidity,
                                            opposing_zones, volatility)
    if not targets:
        return None
    rr = abs(targets[0] - entry) / risk
    if rr < MIN_EXECUTION_RR:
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
        "entry_label": "سعر مرجعي بعد التأكيد — ليس تنفيذًا مضمونًا",
        "entry_zone": {"low": low, "high": high},
        "entry_reference": round(entry, 5),
        "entry_reference_method": "LIVE_QUOTE" if price_is_live else "LAST_15MIN_CLOSE_NOT_LIVE",
        "zone_midpoint_reference": round(zone_midpoint, 5),
        "zone_extension_atr": round(extension_atr, 3),
        "distance_from_current": 0.0,
        "distance_atr": 0.0,
        "current_price_inside_zone": current_inside,
        "stop_loss": round(stop, 5),
        "targets": [{"name": f"TP{i+1}", "price": round(price, 5)}
                    for i, price in enumerate(targets)],
        "first_target_rr": round(rr, 2),
        "minimum_required_rr": MIN_EXECUTION_RR,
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
    observed += list(liquidity.get("higher_timeframe_pools", []))
    unique = {}
    for pool in observed:
        try:
            price = float(pool["price"])
        except (KeyError, TypeError, ValueError):
            continue
        if abs(price-current) <= MAX_TARGET_DISTANCE_POINTS:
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
    overlap_cluster = None
    if (nearest_buy_zone and nearest_sell_zone and
            max(nearest_buy_zone["low"], nearest_sell_zone["low"]) <= min(nearest_buy_zone["high"], nearest_sell_zone["high"]) and
            max(max(nearest_buy_zone["low"], nearest_sell_zone["low"]) - current,
                current - min(nearest_buy_zone["high"], nearest_sell_zone["high"]), 0.0) <= max(0.25 * volatility, 0.05)):
        overlap_low = max(nearest_buy_zone["low"], nearest_sell_zone["low"])
        overlap_high = min(nearest_buy_zone["high"], nearest_sell_zone["high"])
        cluster_low = min(nearest_buy_zone["low"], nearest_sell_zone["low"])
        cluster_high = max(nearest_buy_zone["high"], nearest_sell_zone["high"])
        overlap_cluster = {"zone": [cluster_low, cluster_high],
                           "overlap": [overlap_low, overlap_high],
                           "reason": "CURRENT_PRICE_OVERLAP_REACTION_CLUSTER",
                           "timeframes": sorted(set(nearest_buy_zone.get("timeframes", []) + nearest_sell_zone.get("timeframes", [])))}
        bullish_steps.append(dict(overlap_cluster))
        bearish_steps.append(dict(overlap_cluster))
    else:
        if nearest_sell_zone:
            bullish_steps.append({"zone": [nearest_sell_zone["low"], nearest_sell_zone["high"]],
                                  "reason": "overhead_supply_zone_to_reclaim"})
        if nearest_buy_zone:
            bearish_steps.append({"zone": [nearest_buy_zone["low"], nearest_buy_zone["high"]],
                                  "reason": "underlying_demand_zone_to_test"})
    bullish_steps.sort(key=lambda x: x.get("level", sum(x.get("zone", [0,0]))/2))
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
        "directional_note": "Conditional paths are ordered from nearest to farther levels; distant historical context is excluded from the immediate path. These are not guaranteed forecasts."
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
        tf = pool.get("timeframe")
        if key not in unique:
            unique[key] = {**pool, "price": price, "timeframes": ([tf] if tf else [])}
        else:
            if tf and tf not in unique[key].setdefault("timeframes", []):
                unique[key]["timeframes"].append(tf)
            unique[key]["touches"] = max(int(unique[key].get("touches", 0) or 0), int(pool.get("touches", 0) or 0))

    max_context_distance = max(float(per_tf.get("15min", {}).get("atr") or 0) * 30, current * 0.02)
    above_context = sorted((x for x in unique.values() if current < x["price"] <= current + max_context_distance),
                           key=lambda x: x["price"])
    below_context = sorted((x for x in unique.values() if current - max_context_distance <= x["price"] < current),
                           key=lambda x: x["price"], reverse=True)
    above = [x for x in above_context if x.get("type") == "EQUAL_HIGHS"][:6]
    below = [x for x in below_context if x.get("type") == "EQUAL_LOWS"][:6]

    def zone_view(zones: List[dict]) -> List[dict]:
        out = []
        for z in sorted(zones, key=lambda x: (x.get("distance", 1e99), -x.get("score", 0)))[:6]:
            out.append({
                "low": z.get("low"), "high": z.get("high"),
                "mid": z.get("mid"), "distance": z.get("distance"),
                "distance_atr": z.get("distance_atr"),
                "score": z.get("score"), "strength": z.get("strength_label"),
                "timeframes": z.get("timeframes", []),
                "price_relation": z.get("price_relation"),
                "entry_side_geometry": z.get("entry_side_geometry"),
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

    demand_view = zone_view(buy_zones)
    supply_view = zone_view(sell_zones)
    overlap_clusters = []
    for demand in demand_view:
        for supply in supply_view:
            overlap_low = max(float(demand["low"]), float(supply["low"]))
            overlap_high = min(float(demand["high"]), float(supply["high"]))
            overlap_distance = max(overlap_low - current, current - overlap_high, 0.0)
            overlap_tolerance = max(0.25 * float(per_tf.get("15min", {}).get("atr") or 0), 0.05)
            if overlap_low <= overlap_high and overlap_distance <= overlap_tolerance:
                cluster_low = min(float(demand["low"]), float(supply["low"]))
                cluster_high = max(float(demand["high"]), float(supply["high"]))
                overlap_clusters.append({
                    "low": round(cluster_low, 5), "high": round(cluster_high, 5),
                    "mid": round((cluster_low + cluster_high) / 2, 5),
                    "overlap_low": round(overlap_low, 5), "overlap_high": round(overlap_high, 5),
                    "current_distance_to_overlap_points": round(overlap_distance, 5),
                    "timeframes": sorted(set(demand.get("timeframes", []) + supply.get("timeframes", []))),
                    "role": "NEUTRAL_OVERLAP_REACTION_CLUSTER",
                    "status": "NEAR_CURRENT_OVERLAPPING_DEMAND_SUPPLY"
                })
    return {
        "mode": "CONDITIONAL_RESEARCH_AND_PAPER_REVIEW_ONLY",
        "current_reference": round(current, 5),
        "upward_observed_levels": above,
        "downward_observed_levels": below,
        "other_observed_levels_above": [x for x in above_context if x not in above][:12],
        "other_observed_levels_below": [x for x in below_context if x not in below][:12],
        "demand_zones_to_monitor": demand_view,
        "supply_zones_to_monitor": supply_view,
        "neutral_overlap_reaction_clusters": overlap_clusters,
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
            "timeframe": pool.get("timeframe"),
            "timeframes": pool.get("timeframes", [pool.get("timeframe")] if pool.get("timeframe") else []),
            "touches": pool.get("touches", 0),
            "role": pool.get("liquidity_role", "BUY_SIDE_LIQUIDITY" if pool.get("type") == "EQUAL_HIGHS" else "SELL_SIDE_LIQUIDITY"),
            "reaction_watch": "احتمال تباطؤ/رفض أو سحب سيولة؛ لا يُفترض الانعكاس دون إغلاق وتأكيد." if side == "up" else
                             "احتمال تباطؤ/ارتداد أو سحب سيولة؛ لا يُفترض الانعكاس دون إغلاق وتأكيد."
        }
    def zone_item(z: dict, role: str) -> dict:
        return {"low": z.get("low"), "high": z.get("high"), "mid": z.get("mid"),
                "score": z.get("score"), "strength": z.get("strength_label"),
                "timeframes": z.get("timeframes", []),
                "timeframe": ", ".join(z.get("timeframes", [])) if z.get("timeframes") else None,
                "overlap_low": z.get("overlap_low"), "overlap_high": z.get("overlap_high"),
                "status": z.get("status"),
                "tests": z.get("tests"), "distance_atr": z.get("distance_atr"), "role": role,
                "reaction_watch": "منطقة محتملة لامتصاص/رفض السعر؛ يلزم سلوك سعري مؤكد."}
    bull_path = price_path.get("bullish_scenario", {})
    bear_path = price_path.get("bearish_scenario", {})
    bull_levels = [level_item(x, "up") for x in ladder.get("upward_observed_levels", [])]
    bear_levels = [level_item(x, "down") for x in ladder.get("downward_observed_levels", [])]
    # Include the first contextual zones independently from execution candidates.
    supply = [zone_item(z, "OVERHEAD_SUPPLY_OR_REACTION_AREA") for z in ladder.get("supply_zones_to_monitor", [])[:5]]
    demand = [zone_item(z, "UNDERLYING_DEMAND_OR_REACTION_AREA") for z in ladder.get("demand_zones_to_monitor", [])[:5]]
    neutral_clusters = [zone_item(z, "NEUTRAL_OVERLAP_REACTION_CLUSTER")
                        for z in ladder.get("neutral_overlap_reaction_clusters", [])[:5]]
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
            "route_in_order": route(bull_levels, supply + neutral_clusters, bull_path.get("possible_path", [])),
            "nearby_buy_side_liquidity": bull_levels,
            "potential_reaction_zones": supply + neutral_clusters,
            "invalidation": bull_path.get("invalidation"),
            "reading": "إذا تحقق التحول الهيكلي والإغلاق المطلوب، تُراقب المستويات بالتتابع. عند كل مستوى قد يحدث رفض أو اختراق؛ لا يُفترض استمرار السعر تلقائيًا."
        },
        "bearish": {
            "activation": bear_path.get("trigger"),
            "route_in_order": route(bear_levels, demand + neutral_clusters, bear_path.get("possible_path", [])),
            "nearby_sell_side_liquidity": bear_levels,
            "potential_reaction_zones": demand + neutral_clusters,
            "invalidation": bear_path.get("invalidation"),
            "reading": "إذا تحقق التحول الهيكلي والإغلاق المطلوب، تُراقب المستويات بالتتابع. عند كل مستوى قد يحدث ارتداد أو اختراق؛ لا يُفترض استمرار السعر تلقائيًا."
        },
        "major_stopping_or_reaction_areas": {"supply": supply, "demand": demand,
                                              "neutral_overlap_clusters": neutral_clusters},
        "higher_timeframe_structure": structure_snapshot,
        "integrity_warnings": data_integrity.get("structural_state_warnings", []),
        "methodology": [
            "ترتيب القراءة: سيولة الفريمات العليا ثم هيكل السوق ثم السيولة الخارجية ثم المناطق الفنية.",
            "إذا تداخلت منطقة طلب وعرض حول السعر الحالي، تُعرض كتجمع تفاعل محايد لا كدعم ومقاومة مستقلين.",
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
            tfs = ", ".join(item.get("timeframes", [])) or item.get("timeframe")
            tf_label = f" | {tfs}" if tfs else ""
            lines.append(f"{i}) {fmt(item.get('price'))} | {item.get('type', 'مستوى سيولة')}{tf_label} | {item.get('reaction_watch', '')}")
        else:
            tfs = ", ".join(item.get("timeframes", [])) or item.get("timeframe")
            tf_label = f" | {tfs}" if tfs else ""
            lines.append(f"{i}) منطقة {fmt(item.get('low'))}–{fmt(item.get('high'))}{tf_label} | {item.get('reaction_watch', '')}")
    lines.append(f"إبطال السيناريو: {scenarios.get('bullish', {}).get('invalidation') or 'غير متاح'}")
    lines.extend(["", "🔴 السيناريو الهابط", f"شرط التفعيل: {ar_trigger(scenarios.get('bearish', {}).get('activation'))}"])
    for i, item in enumerate(scenarios.get("bearish", {}).get("route_in_order", [])[:8], 1):
        if "price" in item:
            lines.append(f"{i}) {fmt(item.get('price'))} | {item.get('type', 'مستوى سيولة')} | {item.get('reaction_watch', '')}")
        else:
            tfs = ", ".join(item.get("timeframes", [])) or item.get("timeframe")
            tf_label = f" | {tfs}" if tfs else ""
            lines.append(f"{i}) منطقة {fmt(item.get('low'))}–{fmt(item.get('high'))}{tf_label} | {item.get('reaction_watch', '')}")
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
    within_2 = [x for x in all_zones if x[1].get("distance_15m_atr", 999) <= 2.0]
    within_4 = [x for x in all_zones if x[1].get("distance_15m_atr", 999) <= 4.0]
    score_pass = [x for x in all_zones if x[1].get("score", 0) >= MIN_PLAN_ZONE_SCORE]
    both = [x for x in all_zones if x[1].get("distance_15m_atr", 999) <= MAX_PLAN_DISTANCE_ATR
            and x[1].get("score", 0) >= MIN_PLAN_ZONE_SCORE]
    return {
        "buy_zone_count": len(buy_zones), "sell_zone_count": len(sell_zones),
        "zones_within_2_atr": len(within_2), "zones_within_4_atr": len(within_4),
        "zones_meeting_score_threshold": len(score_pass),
        "zones_meeting_current_plan_distance_and_score": len(both),
        "current_distance_filter_atr": MAX_PLAN_DISTANCE_ATR,
        "current_minimum_score": MIN_PLAN_ZONE_SCORE,
        "nearest_buy_zone_distance_atr": min((z.get("distance_15m_atr", 1e99) for z in buy_zones), default=None),
        "nearest_sell_zone_distance_atr": min((z.get("distance_15m_atr", 1e99) for z in sell_zones), default=None),
        "nearest_buy_zone_distance_source_atr": min((z.get("distance_source_atr", 1e99) for z in buy_zones), default=None),
        "nearest_sell_zone_distance_source_atr": min((z.get("distance_source_atr", 1e99) for z in sell_zones), default=None),
        "distance_metric_note": "plan distance uses 15m ATR; research zone distance uses nearest zone edge divided by that zone source timeframe ATR.",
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
                             data_blocked: bool = False,
                             price_is_live: bool = False) -> dict:
    """Build a transparent paper-research scenario without pretending it is executable."""
    low, high = float(zone["low"]), float(zone["high"])
    if volatility <= 0 or high <= low:
        return {}
    # v8.9: define a reproducible planned limit in the proximal 20% of the
    # zone. The full zone remains the invalidation geometry; the entry band
    # is deliberately narrower and is not a promise of a fill.
    width = high - low
    entry = (high - 0.20 * width) if side == "BUY" else (low + 0.20 * width)
    entry_band = ({"low": round(entry, 5), "high": round(high, 5)} if side == "BUY"
                  else {"low": round(low, 5), "high": round(entry, 5)})
    evidence = confirmation_evidence(primary_candles, zone, side, volatility,
                                      liquidity, directional_bias)
    source_atr = float(zone.get("source_atr") or volatility)
    stop_buffer = source_atr * STOP_BUFFER_ATR
    stop = low - stop_buffer if side == "BUY" else high + stop_buffer
    risk = abs(entry - stop)
    targets, target_source = select_targets(side, entry, risk, liquidity,
                                            opposing_zones, volatility)
    # v8.8: score the trade at the CURRENT executable reference, not at a stale
    # zone midpoint. A confirmed setup can be too extended or have poor live RR.
    execution_entry = float(current)
    execution_risk = (execution_entry - stop) if side == "BUY" else (stop - execution_entry)
    execution_stop_valid = execution_risk > 0
    if side == "BUY":
        extension_points = max(0.0, execution_entry - high)
    else:
        extension_points = max(0.0, low - execution_entry)
    extension_atr = extension_points / volatility if volatility > 0 else float("inf")
    execution_targets, execution_target_source = (select_targets(
        side, execution_entry, execution_risk, liquidity, opposing_zones, volatility
    ) if execution_stop_valid else ([], "INVALID_EXECUTION_STOP"))
    execution_rr = (abs(execution_targets[0] - execution_entry) / execution_risk
                    if execution_targets and execution_risk > 0 else 0.0)
    entry_not_extended = extension_atr <= MAX_ENTRY_EXTENSION_ATR
    execution_target_valid = bool(execution_targets and execution_rr >= MIN_EXECUTION_RR)
    execution_assessment = {
        "entry_reference": round(execution_entry, 5),
        "entry_method": "LIVE_QUOTE" if price_is_live else "LAST_15MIN_CLOSE_NOT_LIVE",
        "stop_loss": round(stop, 5),
        "risk_points": round(max(0.0, execution_risk), 5),
        "targets": [{"name": f"TP{i+1}", "price": round(float(price), 5),
                     "rr": round(abs(float(price)-execution_entry)/execution_risk, 2)
                     if execution_risk > 0 else None}
                    for i, price in enumerate(execution_targets)],
        "target_source": execution_target_source,
        "first_target_rr": round(execution_rr, 2),
        "minimum_required_rr": MIN_EXECUTION_RR,
        "zone_extension_points": round(extension_points, 5),
        "zone_extension_atr": round(extension_atr, 3),
        "maximum_allowed_extension_atr": MAX_ENTRY_EXTENSION_ATR,
        "valid_stop_side": execution_stop_valid,
        "entry_not_extended": entry_not_extended,
        "valid_target_rr": execution_target_valid,
        "ready": bool(execution_stop_valid and entry_not_extended and execution_target_valid
                       and evidence.get("confirmed") and not data_blocked and price_is_live)
    }
    # No observed level ahead means no target: targets are never invented.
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
        # 5m is execution precision and 15m is structure confirmation; neither is an HTF vote.
        is_htf = tf not in {"5min", "15min"}
        if is_htf:
            assessed_tfs += 1
            if (direction == expected_direction and not contradiction) or structure.get("choch") == (
                "BULLISH_CHOCH" if side == "BUY" else "BEARISH_CHOCH"):
                aligned_tfs += 1
                aligned_names.append(tf)
            elif direction == opposite_direction:
                opposed_names.append(tf)
            if contradiction:
                contradictory_tfs += 1
                contradictory_names.append(tf)
        tf_rows[tf] = {
            "available": True,
            "role": ("EXECUTION_PRECISION" if tf == "5min" else
                     "STRUCTURE_CONFIRMATION" if tf == "15min" else "HIGHER_TIMEFRAME_BIAS"),
            "direction": direction,
            "aligned_with_setup": bool(direction == expected_direction and not contradiction),
            "bos": structure.get("bos"),
            "choch": structure.get("choch"),
            "contradiction": contradiction,
            "latest_close": item.get("latest_close"),
            "freshness_status": item.get("freshness_status"),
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
        "valid_observed_target_at_current_price": bool(execution_targets),
        "minimum_actual_entry_rr": execution_target_valid,
        "entry_not_overextended": entry_not_extended,
        "stop_on_correct_side_of_actual_entry": execution_stop_valid,
        "confirmation_complete_for_activation": bool(evidence.get("confirmed")),
        "live_price_reference": bool(price_is_live),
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
    # Strict activation gate: high zone/setup scores are research rankings only.
    # A candidate is called STRONG only after all execution blockers are cleared
    # and the confirmation sequence is complete.
    required_assessed = 2
    required_aligned = max(2, int(math.ceil(0.60 * assessed_tfs))) if assessed_tfs >= 2 else 3
    alignment_floor = 0.60
    four_hour_row = tf_rows.get("4h", {})
    expected_choch = "BULLISH_CHOCH" if side == "BUY" else "BEARISH_CHOCH"
    four_hour_anchor = bool(
        four_hour_row.get("available") and not four_hour_row.get("contradiction") and
        (four_hour_row.get("direction") == expected_direction or four_hour_row.get("choch") == expected_choch)
    )
    activation_ready = bool(
        evidence.get("confirmed") and not data_blocked and not execution_missing and
        assessed_tfs >= required_assessed and aligned_tfs >= required_aligned and
        tf_alignment_ratio >= alignment_floor and four_hour_anchor and
        zone.get("reference_basis") != "CONFIRMED_15MIN_SWING_REFERENCE_NOT_ORDER_BLOCK"
    )
    execution_assessment["htf_alignment_ready"] = bool(
        assessed_tfs >= required_assessed and aligned_tfs >= required_aligned and
        tf_alignment_ratio >= alignment_floor and four_hour_anchor
    )
    m5_row = tf_rows.get("5min", {})
    expected_m5_bos = "BULLISH_BOS" if side == "BUY" else "BEARISH_BOS"
    expected_m5_choch = "BULLISH_CHOCH" if side == "BUY" else "BEARISH_CHOCH"
    five_minute_trigger = bool(
        m5_row.get("available") and m5_row.get("freshness_status") == "FRESH" and
        not m5_row.get("contradiction") and
        (m5_row.get("bos") == expected_m5_bos or m5_row.get("choch") == expected_m5_choch)
    )
    execution_precision_checks = {
        "five_minute_data_available": bool(m5_row.get("available")),
        "five_minute_directional_structure_shift": five_minute_trigger
    }
    execution_precision_missing = [k for k, passed in execution_precision_checks.items() if not passed]
    execution_assessment["five_minute_execution_trigger"] = five_minute_trigger
    execution_assessment["ready"] = bool(execution_assessment["ready"] and activation_ready and five_minute_trigger)
    strong = (activation_ready and
              setup_strength >= MIN_STRONG_ENTRY_STRENGTH and
              float(zone.get("score", 0)) >= 65)
    rocket = (strong and setup_strength >= MIN_ROCKET_ENTRY_STRENGTH and
              float(zone.get("score", 0)) >= 78 and tf_count >= 2 and
              confirmation_score >= 0.70 and
              bool(checks.get("liquidity_sweep")) and
              bool(checks.get("directional_displacement")) and
              bool(checks.get("fresh_bos") or checks.get("fresh_choch")) and
              bool(checks.get("rejection_candle")))
    if data_blocked:
        execution_status = "DATA_REVIEW_REQUIRED"
    elif not price_is_live:
        execution_status = "LIVE_QUOTE_REQUIRED_FOR_EXECUTION"
    elif not execution_stop_valid:
        execution_status = "INVALID_STOP_SIDE"
    elif not entry_not_extended:
        execution_status = "ENTRY_TOO_EXTENDED_NO_CHASE"
    elif not execution_target_valid:
        execution_status = "INSUFFICIENT_ACTUAL_RR_OR_NO_TARGET"
    elif not execution_checks["execution_distance_threshold"]:
        execution_status = "WAITING_FOR_PRICE"
    elif not execution_checks["zone_score_threshold"] or not execution_checks["valid_zone_geometry"]:
        execution_status = "NOT_ELIGIBLE_UNDER_CURRENT_EXECUTION_FILTERS"
    elif not execution_checks["confirmation_complete_for_activation"]:
        execution_status = "WAITING_FOR_CONFIRMATION"
    elif not activation_ready:
        execution_status = "INSUFFICIENT_HTF_ALIGNMENT"
    elif execution_precision_missing:
        execution_status = "WAITING_FOR_5M_EXECUTION_CONFIRMATION"
    elif execution_missing:
        execution_status = "CONDITIONAL_REVIEW_REQUIRED"
    else:
        execution_status = "CONDITIONALLY_CONFIRMED_NOT_AUTO_EXECUTABLE"
    return {
        "side": side,
        "entry_label": "منطقة الدخول المرجعية",
        "entry_zone": {"low": round(low, 5), "high": round(high, 5)},
        "zone_price_relation": zone.get("price_relation") or ("INSIDE_ZONE" if low <= current <= high else "ZONE_BELOW_PRICE" if high < current else "ZONE_ABOVE_PRICE"),
        "entry_side_geometry": bool(zone.get("entry_side_geometry", (side == "BUY" and high < current) or (side == "SELL" and low > current))),
        "entry_band": entry_band,
        "entry_price": round(entry, 5),
        "entry_reference": round(entry, 5),
        "entry_reference_method": "PROXIMAL_20_PERCENT_ZONE_LIMIT_PLANNED_NOT_FILLED",
        "entry_status": "PLANNED_LIMIT_WAITING_FOR_TOUCH_AND_15M_REJECTION",
        "zone_width_points": round(width, 5),
        "distance_from_current": round(max(low-current, current-high, 0.0), 5),
        "entry_distance_points": round(abs(current-entry), 5),
        "distance_atr": round(max(low-current, current-high, 0.0)/source_atr, 2) if source_atr > 0 else None,
        "distance_15m_atr": round(max(low-current, current-high, 0.0)/volatility, 2) if volatility > 0 else None,
        "stop_loss_reference": round(stop, 5),
        "targets": [{"name": f"TP{i+1}", "price": round(float(price), 5),
                     "points": round(abs(float(price) - entry), 2),
                     "rr": round(abs(float(price) - entry) / risk, 2) if risk else None}
                    for i, price in enumerate(targets)],
        "target_method": target_source,
        "first_target_rr": round(abs(targets[0]-entry)/risk, 2) if targets and risk else None,
        "execution_assessment": execution_assessment,
        "execution_targets": execution_assessment["targets"],
        "source_atr": round(source_atr, 5),
        "distance_source_atr": round(max(low-current, current-high, 0.0)/source_atr, 2) if source_atr > 0 else None,
        "risk_points": round(risk, 5),
        "rr_reliable": bool(execution_targets and execution_risk > 0 and
                             MIN_EXECUTION_RR <= execution_rr <= MAX_RELIABLE_RR),
        "stop_basis": f"zone edge + {STOP_BUFFER_ATR} x ATR of the zone's own timeframe",
        "zone_score": zone.get("score"),
        "research_quality_score": quality_score,
        "setup_strength_score": setup_strength,
        "strength_grade": "STRONG" if strong else "MODERATE" if setup_strength >= 55 else "WEAK",
        "is_strong_entry_candidate": strong,
        "research_strength_passed": strong,
        "execution_approved": bool(activation_ready and evidence.get("confirmed") and execution_assessment["ready"]),
        "is_rocket_candidate": rocket,
        "research_grade": "STRONG_CONFLUENCE_WATCH" if strong else "WATCH_ONLY_EVIDENCE_INCOMPLETE",
        "zone_timeframes": zone.get("timeframes", []),
        "timeframe_analysis": tf_rows,
        "timeframe_alignment": {
            "expected_direction": expected_direction,
            "alignment_scope": "HIGHER_TIMEFRAMES_ONLY; 15min_structure_confirmation; 5min_execution_precision",
            "aligned_timeframes": aligned_tfs,
            "assessed_timeframes": assessed_tfs,
            "four_hour_anchor": four_hour_anchor,
            "alignment_ratio": tf_alignment_ratio,
            "contradictory_timeframes": contradictory_tfs,
            "aligned_names": aligned_names,
            "opposed_names": opposed_names,
            "contradictory_names": contradictory_names
        },
        "confirmation": evidence,
        "activation_gate": {
            "passed": activation_ready,
            "requires_confirmed_sequence": True,
            "minimum_aligned_timeframes": required_aligned,
            "minimum_assessed_timeframes": required_assessed,
            "minimum_alignment_ratio": alignment_floor,
            "four_hour_directional_anchor_required": True,
            "note": "لا تُعتمد الإشارة إلا بعد التأكيد، وتوافق 4س، ووجود هدف بعائد فعلي كافٍ من السعر الحالي دون مطاردة الحركة."
        },
        "conditions_met": met_conditions,
        "conditions_missing": missing_conditions,
        "execution_eligibility_checks": execution_checks,
        "execution_blockers": execution_missing,
        "execution_precision_checks": execution_precision_checks,
        "execution_precision_blockers": execution_precision_missing,
        "execution_status": execution_status,
        "execution_ready": bool(not execution_missing and not execution_precision_missing and activation_ready),
        "discovery_status": "CONFIRMED_STRONG_CANDIDATE" if strong else "WATCH_ZONE_NOT_AN_ENTRY",
        "directional_alignment": alignment,
        "zone_age_candles": zone.get("age_candles"),
        "zone_tests": zone.get("tests"),
        "reference_basis": zone.get("reference_basis", "DEMAND_SUPPLY_ZONE"),
        "zone_types": zone.get("zone_types", [zone.get("zone_type", "PIVOT_SUPPLY_DEMAND")]),
        "status": "PAPER_RESEARCH_ONLY_NOT_AN_EXECUTION_SIGNAL",
        "limitations": [
            "لا توجد منطقة مضمونة أو مستحيلة الكسر.",
            "التقييم الفني ليس احتمال ربح.",
            "الأهداف المبنية على R multiples نماذج حسابية وليست تجمعات سيولة مرصودة."
        ]
    }


def build_pivot_reference_zones(candles: List[dict], current: float,
                                volatility: float, side: str) -> List[dict]:
    """Fallback reference bands from confirmed 15m pivots; explicitly not OB zones."""
    if volatility <= 0:
        return []
    highs, lows = pivots(candles)
    source = lows if side == "BUY" else highs
    eligible = [p for p in source if (p["price"] < current if side == "BUY" else p["price"] > current)]
    eligible = sorted(eligible, key=lambda p: abs(current - p["price"]))[:4]
    out = []
    half_width = max(volatility * 0.10, 0.00001)
    for pivot in eligible:
        price = float(pivot["price"])
        out.append({
            "side": side,
            "low": round(price-half_width, 5),
            "high": round(price+half_width, 5),
            "mid": round(price, 5),
            "score": 40.0,
            "strength_label": "REFERENCE_ONLY",
            "timeframes": ["15min"],
            "age_candles": len(candles)-1-pivot["index"],
            "tests": None,
            "impulse_strength": 0.0,
            "reaction_strength": 0.0,
            "distance": round(abs(current-price), 5),
            "distance_atr": round(abs(current-price)/volatility, 2),
            "status": "PIVOT_REFERENCE_NOT_VALIDATED_AS_DEMAND_SUPPLY_ZONE",
            "reference_basis": "CONFIRMED_15MIN_SWING_REFERENCE_NOT_ORDER_BLOCK"
        })
    return out


def build_candidate_map(current: float, volatility: float,
                        buy_zones: List[dict], sell_zones: List[dict],
                        liquidity: dict, primary_candles: List[dict],
                        directional_bias: str,
                        timeframe_analysis: Optional[dict] = None,
                        data_blocked: bool = False,
                        conditions: Optional[dict] = None,
                        price_is_live: bool = False) -> dict:
    buy_source = list(buy_zones)
    sell_source = list(sell_zones)
    # Keep the output useful when no formal demand/supply zone was extracted:
    # expose confirmed swing references, clearly downgraded and never called strong.
    if not buy_source:
        buy_source = build_pivot_reference_zones(primary_candles, current, volatility, "BUY")
    if not sell_source:
        sell_source = build_pivot_reference_zones(primary_candles, current, volatility, "SELL")
    buy = [build_research_candidate(z, "BUY", current, volatility, liquidity,
                                   primary_candles, sell_source, directional_bias,
                                   timeframe_analysis, data_blocked, price_is_live)
           for z in buy_source]
    sell = [build_research_candidate(z, "SELL", current, volatility, liquidity,
                                    primary_candles, buy_source, directional_bias,
                                    timeframe_analysis, data_blocked, price_is_live)
            for z in sell_source]
    buy = [x for x in buy if x]
    sell = [x for x in sell if x]
    for item in buy + sell:
        zone = item.get("entry_zone", {})
        zlow, zhigh = zone.get("low"), zone.get("high")
        touched = bool(item.get("confirmation", {}).get("checks", {}).get("zone_touched_recently"))
        confirmed = bool(item.get("confirmation", {}).get("confirmed"))
        if zlow is None or zhigh is None:
            state = "INVALID_ZONE_GEOMETRY"
        elif zlow <= current <= zhigh:
            state = "PRICE_IN_ZONE_AWAIT_CONFIRMATION" if not confirmed else "CONDITIONS_CONFIRMED_REVIEW_EXECUTION"
        elif item.get("side") == "BUY" and current > zhigh:
            state = "WAITING_FOR_PRICE_TO_BUY_ZONE"
        elif item.get("side") == "SELL" and current < zlow:
            state = "WAITING_FOR_PRICE_TO_SELL_ZONE"
        elif touched and not confirmed:
            state = "ZONE_TOUCHED_CONFIRMATION_MISSING"
        else:
            state = "PRICE_MOVED_BEYOND_ZONE_REVIEW_VALIDITY"
        item["opportunity_state"] = state
        item["price_reached_zone"] = bool(touched or (zlow is not None and zlow <= current <= zhigh))
        item["activation_confirmed"] = confirmed
        item["execution_authorized"] = False
        item["entry_precision"] = {
            "reference_price": item.get("entry_reference"),
            "method": "PROXIMAL_ZONE_REFERENCE_NOT_TICK_LEVEL",
            "exact_execution_tick_claimed": False,
            "note": "OHLC candles cannot prove queue position, hidden orders, or a unique institutional execution tick. Treat as a conditional reference inside the zone."
        }
        item.update(grade_candidate(item, conditions))
        item["wide_zone"] = bool(next((z.get("wide_zone") for z in (buy_source if item["side"] == "BUY" else sell_source)
                                       if abs(float(z["low"]) - float(item["entry_zone"]["low"])) < 1e-3), False))
        item["tier"] = classify_candidate_tier(item, conditions, data_blocked)
        item["is_rocket_candidate"] = item["tier"] == "ROCKET"
        item["research_strength_passed"] = item["tier"] in ("ROCKET", "STRONG")
        item["is_strong_entry_candidate"] = bool(item["research_strength_passed"])
        item["execution_approved"] = bool(
            item.get("activation_gate", {}).get("passed") is True and
            item.get("confirmation", {}).get("confirmed") is True and
            item.get("execution_ready") is True
        )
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
        # Ranking by conviction and distance are separate views: a far high-quality
        # zone must not hide the nearest pending zone, and proximity must not inflate quality.
        nearest_first = sorted(items, key=lambda x: (x.get("distance_atr", float("inf")),
                                                     -x.get("setup_strength_score", 0),
                                                     -x.get("zone_score", 0)))
        states = {}
        for item in items:
            state = item.get("opportunity_state", "UNCLASSIFIED")
            states[state] = states.get(state, 0) + 1
        return {
            "best_research_candidate": items[0] if items else None,
            "nearest_candidate": nearest_first[0] if nearest_first else None,
            "ranked_candidates": items,
            "nearest_first_candidates": nearest_first,
            "strong_candidates": strong,
            "rocket_candidates": rockets,
            "candidate_count": len(items),
            "strong_candidate_count": len(strong),
            "rocket_candidate_count": len(rockets),
            "opportunity_state_counts": states
        }
    return {
        "mode": "DISCOVERY_SEPARATE_FROM_EXECUTION",
        "buy": split(buy), "sell": split(sell),
        "selection_policy": "All detected candidates are retained, including distant levels; ranked primarily by setup strength, then zone quality, timeframe alignment, confirmation and proximity. Confirmation does not delete or demote an otherwise strong distant setup. This ranking is not a win probability.",
        "watchlist_policy": "Discovery is independent from execution eligibility. Missing conditions and distance/geometry blockers are reported on each candidate; they do not delete the candidate.",
        "strength_policy": "setup_strength_score measures technical setup characteristics without treating confirmation as a prerequisite; it is not a win probability.",
        "rocket_policy": "ROCKET remains a strict confirmed-reversal research label. STRONG = setup strength >= configured threshold, zone score >= 65, at least one aligned assessed higher timeframe, and valid primary data; it does not require a live quote, zone touch, 5m trigger, or execution approval. FAR = remaining detected candidates, retained for context.",
        "no_candidate_reason": {
            "buy": "لم تُستخرج منطقة طلب أو قاع محوري مؤكد أسفل السعر من بيانات 15 دقيقة." if not buy else None,
            "sell": "لم تُستخرج منطقة عرض أو قمة محورية مؤكدة أعلى السعر من بيانات 15 دقيقة." if not sell else None
        }
    }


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


def build_market_history(frames: Dict[str, List[dict]], current: float) -> dict:
    """Summarize the observed path from supplied candles without inventing causes."""
    out = {}
    for tf in TIMEFRAMES:
        candles = frames.get(tf, [])
        if not candles:
            out[tf] = {"available": False}
            continue
        first, last = candles[0], candles[-1]
        highest = max(candles, key=lambda c: c["high"])
        lowest = min(candles, key=lambda c: c["low"])
        net = float(last["close"] - first["open"])
        pct = (net / first["open"] * 100.0) if first["open"] else None
        out[tf] = {
            "available": True,
            "candles_used": len(candles),
            "period_start": first["datetime"],
            "period_end": last["datetime"],
            "start_open": round(first["open"], 5),
            "latest_close": round(last["close"], 5),
            "period_high": round(highest["high"], 5),
            "period_high_time": highest["datetime"],
            "period_low": round(lowest["low"], 5),
            "period_low_time": lowest["datetime"],
            "net_change": round(net, 5),
            "net_change_percent": round(pct, 4) if pct is not None else None,
            "observed_path": "صاعد خلال العينة" if net > 0 else "هابط خلال العينة" if net < 0 else "عرضي خلال العينة",
            "current_vs_period_range": "داخل النطاق" if lowest["low"] <= current <= highest["high"] else "خارج النطاق المحسوب",
            "interpretation_limit": "وصف لحركة OHLC المرصودة فقط؛ لا يثبت سببًا إخباريًا أو تدفق أوامر غير موجود في البيانات."
        }
    return {
        "timeframes": out,
        "sequence": "تُقرأ القمم والقيعان والإغلاقات زمنيًا؛ لا يُنسب الصعود أو الهبوط إلى سبب غير موجود في بيانات OHLC.",
        "data_scope": "الملخص يستخدم الشموع المتاحة بعد التحقق، وبحد أقصى 300 شمعة لكل فريم."
    }


def build_support_resistance_map(frames: Dict[str, List[dict]], current: float,
                                 timeframe_analysis: Dict[str, dict],
                                 buy_zones: List[dict], sell_zones: List[dict]) -> dict:
    """Evidence-backed structural map; levels are OHLC-derived, not institutional order data."""
    rows = []
    for side, zones in (("SUPPORT", buy_zones), ("RESISTANCE", sell_zones)):
        for zone in zones:
            tfs = sorted(set(zone.get("timeframes", [])),
                         key=lambda tf: TIMEFRAMES.index(tf) if tf in TIMEFRAMES else 99)
            rows.append({
                "price_low": round(float(zone["low"]), 5),
                "price_high": round(float(zone["high"]), 5),
                "reference_price": round(float(zone.get("mid", (zone["low"]+zone["high"])/2)), 5),
                "level_type": side,
                "strength_score": round(float(zone.get("score", 0)), 1),
                "source_timeframes": tfs,
                "independent_evidence_count": len(set(zone.get("zone_types", [zone.get("zone_type", "OHLC_ZONE")]))) + max(0, len(tfs)-1),
                "zone_types": zone.get("zone_types", [zone.get("zone_type", "OHLC_ZONE")]),
                "tests": zone.get("tests"),
                "age_candles": zone.get("age_candles"),
                "distance_from_reference": round(abs(current-float(zone.get("mid", current))), 5),
                "status": zone.get("status", "OHLC_DERIVED_REVIEW_REQUIRED"),
                "source_basis": zone.get("reference_basis", "PIVOT_SUPPLY_DEMAND_OHLC_PROXY"),
                "role_reversal_possible": True,
                "liquidity_context": "See liquidity pools at the same/adjacent prices; OHLC does not expose resting orders."
            })
    # Merge overlapping price bands so one institutional-looking area is not duplicated.
    rows.sort(key=lambda x: (x["level_type"], x["price_low"], x["price_high"]))
    merged = []
    for row in rows:
        if merged and merged[-1]["level_type"] == row["level_type"] and row["price_low"] <= merged[-1]["price_high"]:
            prev = merged[-1]
            prev["price_low"] = min(prev["price_low"], row["price_low"])
            prev["price_high"] = max(prev["price_high"], row["price_high"])
            prev["reference_price"] = round((prev["price_low"]+prev["price_high"])/2, 5)
            prev["strength_score"] = max(prev["strength_score"], row["strength_score"])
            prev["source_timeframes"] = sorted(set(prev["source_timeframes"]+row["source_timeframes"]),
                                                  key=lambda tf: TIMEFRAMES.index(tf) if tf in TIMEFRAMES else 99)
            prev["independent_evidence_count"] += row["independent_evidence_count"]
            prev["zone_types"] = sorted(set(prev["zone_types"]+row["zone_types"]))
            prev["tests"] = max([x for x in (prev.get("tests"), row.get("tests")) if isinstance(x, int)], default=None)
        else:
            merged.append(dict(row))
    supports = sorted([x for x in merged if x["level_type"] == "SUPPORT"],
                      key=lambda x: (-x["strength_score"], x["distance_from_reference"]))
    resistances = sorted([x for x in merged if x["level_type"] == "RESISTANCE"],
                         key=lambda x: (-x["strength_score"], x["distance_from_reference"]))
    return {
        "supports": supports,
        "resistances": resistances,
        "method": "MULTI_TF_OHLC_PIVOT_FVG_OB_PROXY_CONFLUENCE",
        "limitations": ["No true order-book/hidden-liquidity visibility.",
                        "Volume Profile unavailable without volume-at-price data.",
                        "Strength score is evidence ranking, not probability."]
    }


def _analyze_market_full(frames: Dict[str, List[dict]], quality: dict,
                   live_quote: Optional[dict] = None,
                   now: Optional[datetime] = None,
                   news_events: Optional[List[dict]] = None) -> dict:
    primary = frames["15min"]
    quote_valid = bool(live_quote and live_quote.get("valid"))
    current = live_quote["price"] if quote_valid else primary[-1]["close"]
    per_tf, votes = {}, {"BULLISH": 0, "BEARISH": 0, "RANGE": 0}
    weights = {"1month": 5, "1week": 4, "1day": 3, "4h": 2, "1h": 1, "15min": 0, "5min": 0}
    weighted_votes = {"BULLISH": 0, "BEARISH": 0, "RANGE": 0}
    all_zones = {"BUY": [], "SELL": []}
    excluded_raw: List[dict] = []
    zone_detection_counts = {
        "pivot_supply_demand": 0, "fvg_ohlc_proxy": 0, "order_block_ohlc_proxy": 0
    }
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
            "atr_gaps_excluded": atr_gaps_in_window(candles),
            "latest_close": round(candles[-1]["close"], 5),
            "latest_datetime": candles[-1]["datetime"],
            "latest_candle_close_time": candle_end_time(
                datetime.fromtimestamp(candles[-1]["_ts"], tz=timezone.utc), tf).isoformat(),
            "freshness_status": ((quality.get("timeframes") or {}).get(tf) or {}).get("freshness_status"),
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
        for side in ("BUY", "SELL"):
            _pivot_zones = build_zones(candles, current, side, tf, excluded_raw)
            _fvg_zones = build_fvg_zones(candles, current, side, tf)
            _ob_zones = build_order_block_zones(candles, current, side, tf)
            zone_detection_counts["pivot_supply_demand"] += len(_pivot_zones)
            zone_detection_counts["fvg_ohlc_proxy"] += len(_fvg_zones)
            zone_detection_counts["order_block_ohlc_proxy"] += len(_ob_zones)
            _tf_zones = _pivot_zones + _fvg_zones + _ob_zones
            _ok = []
            for _z in _tf_zones:
                _src = float(_z.get("source_atr") or 0)
                if _src > 0 and (_z["high"] - _z["low"]) > _src * 2.2:
                    excluded_raw.append({"side": side, "timeframe": tf, "low": _z["low"], "high": _z["high"],
                                         "mid": _z["mid"], "reason_code": "TOO_WIDE",
                                         "reason_ar": "عريضة جدًا — مش نقطة دخول دقيقة",
                                         "age_candles": _z.get("age_candles", 0)})
                else:
                    _ok.append(_z)
            all_zones[side].extend(_ok)

    current_vol = atr(primary)
    conditions = build_market_conditions(frames, current_vol, now, news_events, quote_valid)
    available_weights = {tf: weights[tf] for tf in per_tf}
    total_weight = sum(available_weights.values())
    winning_bias = max(weighted_votes, key=weighted_votes.get)
    weighted_alignment = round(weighted_votes[winning_bias] / total_weight, 3) if total_weight else 0.0
    bias = winning_bias if weighted_alignment >= 0.52 else "NEUTRAL"
    liquidity = liquidity_map(primary, current, current_vol)

    htf_pools = []
    for tf in ("1h", "4h", "1day", "1week", "1month"):
        if tf not in per_tf:
            continue
        tf_liq = liquidity_map(frames[tf], current, atr(frames[tf]))
        for key in ("equal_highs", "equal_lows"):
            for pool in tf_liq[key]:
                htf_pools.append({**pool, "timeframe": tf})
    liquidity["higher_timeframe_pools"] = htf_pools[:120]
    htf_above = sorted((p for p in htf_pools if p["price"] > current), key=lambda p:p["price"])
    htf_below = sorted((p for p in htf_pools if p["price"] < current), key=lambda p:p["price"], reverse=True)
    local_above = liquidity.get("nearest_above")
    local_below = liquidity.get("nearest_below")
    above_candidates = ([local_above] if local_above else []) + htf_above
    below_candidates = ([local_below] if local_below else []) + htf_below
    liquidity["nearest_above"] = min(above_candidates, key=lambda p:p["price"]) if above_candidates else None
    liquidity["nearest_below"] = max(below_candidates, key=lambda p:p["price"]) if below_candidates else None
    _all_pools = (list(liquidity.get("equal_highs", [])) + list(liquidity.get("equal_lows", [])) + htf_pools)
    _act_above = [p for p in _all_pools if p.get("status_relative_to_price") == "ACTIVE_ABOVE_PRICE"]
    _act_below = [p for p in _all_pools if p.get("status_relative_to_price") == "ACTIVE_BELOW_PRICE"]
    liquidity["nearest_active_above"] = min(_act_above, key=lambda p: p["price"]) if _act_above else None
    liquidity["nearest_active_below"] = max(_act_below, key=lambda p: p["price"]) if _act_below else None
    def aggregate_active_pools(role: str, status: str) -> List[dict]:
        grouped = {}
        for pool in _all_pools:
            if pool.get("liquidity_role") != role or pool.get("status_relative_to_price") != status:
                continue
            key = (round(float(pool.get("price", 0)), 5), pool.get("type"))
            if key not in grouped:
                grouped[key] = {**pool, "timeframes": [], "sources": []}
            tf = pool.get("timeframe")
            if tf and tf not in grouped[key]["timeframes"]:
                grouped[key]["timeframes"].append(tf)
            grouped[key]["sources"].append({"timeframe": tf, "touches": pool.get("touches", 0)})
        out = list(grouped.values())
        for item in out:
            item["timeframes"] = sorted(item["timeframes"], key=lambda x: TIMEFRAMES.index(x) if x in TIMEFRAMES else 99)
        return sorted(out, key=lambda x: abs(float(x["price"]) - current))
    liquidity["active_buy_side_all_timeframes"] = aggregate_active_pools("BUY_SIDE_LIQUIDITY", "ACTIVE_ABOVE_PRICE")
    liquidity["active_sell_side_all_timeframes"] = aggregate_active_pools("SELL_SIDE_LIQUIDITY", "ACTIVE_BELOW_PRICE")
    liquidity["nearest_active_buy_side"] = (liquidity["active_buy_side_all_timeframes"][0]
                                               if liquidity["active_buy_side_all_timeframes"] else None)
    liquidity["nearest_active_sell_side"] = (liquidity["active_sell_side_all_timeframes"][0]
                                                if liquidity["active_sell_side_all_timeframes"] else None)

    buy_zones = combine_zone_confluence(all_zones["BUY"])
    sell_zones = combine_zone_confluence(all_zones["SELL"])
    for side_zones in (buy_zones, sell_zones):
        for zone in side_zones:
            zone["mid"] = round((zone["low"] + zone["high"]) / 2, 5)
            midpoint_distance = abs(current - zone["mid"])
            edge_distance = max(float(zone["low"]) - current, current - float(zone["high"]), 0.0)
            zone["midpoint_distance_points"] = round(midpoint_distance, 5)
            zone["distance"] = round(edge_distance, 5)
            source_atr = float(zone.get("source_atr") or current_vol or 0)
            zone["distance_atr"] = round(edge_distance / source_atr, 2) if source_atr > 0 else None
            zone["distance_source_atr"] = zone.get("distance_atr")
            zone["distance_15m_atr"] = round(edge_distance / current_vol, 2) if current_vol else None
            zone["width_atr_current"] = round((zone["high"] - zone["low"]) / current_vol, 2) if current_vol else None
            zone["width_atr"] = round((zone["high"] - zone["low"]) / source_atr, 2) if source_atr > 0 else None
            zone["distance_atr_current"] = zone.get("distance_15m_atr")
            zone["price_relation"] = ("INSIDE_ZONE" if zone["low"] <= current <= zone["high"] else
                                       "ZONE_BELOW_PRICE" if zone["high"] < current else "ZONE_ABOVE_PRICE")
            zone["entry_side_geometry"] = bool(
                (zone.get("side") == "BUY" and zone["high"] < current) or
                (zone.get("side") == "SELL" and zone["low"] > current))
            tf_count = len(set(zone.get("timeframes", [])))
            zone["score"] = round(min(99.0, zone["score"] + min(8, max(0, tf_count-1)*2)), 1)
            zone["strength_label"] = "STRONG" if zone["score"] >= 78 else "MODERATE" if zone["score"] >= 65 else "WEAK"

    # Preserve distant structural zones in the research watchlist.
    # Execution planning remains separately distance-gated below.
    buy_watch_zones = list(buy_zones)
    sell_watch_zones = list(sell_zones)
    rejected_width_zones = {
        "buy": sum(1 for z in buy_zones if z.get("width_atr") is None or z["width_atr"] > 2.2),
        "sell": sum(1 for z in sell_zones if z.get("width_atr") is None or z["width_atr"] > 2.2)
    }
    # v9.6: do not delete wide or distant structural zones from analysis.
    # They remain visible with width/distance metadata; execution planning below
    # still checks geometry, price side, stop placement, confirmation and RR.
    buy_zones = list(buy_watch_zones)
    sell_zones = list(sell_watch_zones)
    rejected_extreme_zones = {
        "buy": sum(1 for z in buy_zones if z.get("distance_atr", 1e99) > LEGACY_MONITOR_DISTANCE_ATR),
        "sell": sum(1 for z in sell_zones if z.get("distance_atr", 1e99) > LEGACY_MONITOR_DISTANCE_ATR)
    }
    buy_zones.sort(key=lambda z: (-z["score"], z["distance"]))
    sell_zones.sort(key=lambda z: (-z["score"], z["distance"]))
    buy_groups = zone_collections(sorted(buy_zones, key=lambda z: (z["distance"], -z["score"])), current_vol)
    sell_groups = zone_collections(sorted(sell_zones, key=lambda z: (z["distance"], -z["score"])), current_vol)

    # Legacy execution plans are retained as a compact near-price summary only.
    # The complete research candidate map below is the authoritative discovery list.
    buy_candidates = sorted(
        [z for z in buy_zones if z.get("distance_atr") is not None
         and z["distance_atr"] <= MAX_PLAN_DISTANCE_ATR],
        key=lambda z: (-z["score"], z["distance"])
    )
    sell_candidates = sorted(
        [z for z in sell_zones if z.get("distance_atr") is not None
         and z["distance_atr"] <= MAX_PLAN_DISTANCE_ATR],
        key=lambda z: (-z["score"], z["distance"])
    )
    buy_plans = [
        make_trade_plan(z, "BUY", current, current_vol, liquidity,
                        quality["analysis_blocked"] or not quote_valid, primary, sell_zones, bias, quote_valid, per_tf)
        for z in buy_candidates[:8]
    ]
    sell_plans = [
        make_trade_plan(z, "SELL", current, current_vol, liquidity,
                        quality["analysis_blocked"] or not quote_valid, primary, buy_zones, bias, quote_valid, per_tf)
        for z in sell_candidates[:8]
    ]
    candidate_plans = [p for p in buy_plans + sell_plans if p is not None]
    candidate_plans.sort(key=_plan_rank, reverse=True)
    best_plan = candidate_plans[0] if candidate_plans else None
    buy_plan = best_plan if best_plan and best_plan["side"] == "BUY" else None
    sell_plan = best_plan if best_plan and best_plan["side"] == "SELL" else None

    discovery_map = build_candidate_map(
        current, current_vol, buy_watch_zones, sell_watch_zones,
        liquidity, primary, bias, per_tf, quality["analysis_blocked"], conditions,
        price_is_live=quote_valid)
    discovery_map = sanitize_candidate_map(discovery_map, current, per_tf)
    strong_discoveries = (discovery_map["buy"]["strong_candidates"] +
                          discovery_map["sell"]["strong_candidates"])
    path = build_price_path(current, current_vol, per_tf["15min"]["structure"],
                            liquidity, buy_watch_zones, sell_watch_zones)
    if quality["analysis_blocked"]:
        decision = "DATA_INVALID"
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
    elif bias == "NEUTRAL":
        decision = "WAIT_FOR_CONFIRMATION"
    else:
        decision = "NO_TRADE"

    result = {
        "engine": ENGINE_NAME, "version": VERSION, "symbol": SYMBOL,
        "release_notes": [
            "v9.4.0: expose all computed analysis sections through the public API; previously hidden fields are now returned.",
            "v9.4.0: preserve full discovered-candidate details and rejection reasons; add complete BUY/SELL zone inventories and full scenario/liquidity reports.",
            "v9.5.0: separate all discovered research candidates from geometry-valid entries and execution approval; retain rejected candidates in ranked watchlists.",
            "v9.5.0: normalize zone distance to nearest zone edge using source-timeframe ATR; retain explicit 15m ATR and entry-reference distance separately.",
            "v9.5.0: correct hidden-liquidity active status by both pool role and location; add crossed/context-only pools separately.",
            "v9.5.0: aggregate active liquidity across timeframes without losing source timeframe provenance.",
            "v9.5.0: classify overlapping current-price demand/supply as one neutral reaction cluster in both scenario routes.",
            "v9.5.0: add 5-minute execution-precision timeframe; 15-minute remains structure confirmation and HTF alignment excludes both.",
            "v9.5.0: execution-level publication requires a directional 5-minute BOS/CHoCH; research watchlists remain independent.",
            "v9.5.0: include all detected zones in scenario context and fix numeric scenario-route/timeframe report formatting.",
            "Separate conviction ranking from nearest-first watchlist ordering.",
            "Expose explicit opportunity lifecycle states: waiting, touched, confirmed, or validity review.",
            "Add consolidated multi-timeframe OHLC-derived support/resistance map with overlap merging.",
            "Expose entry precision limitations; no false exact institutional tick claim.",
            "Keep all structurally detected research zones in watchlists regardless of distance; execution remains separately gated.",
            "v9.6.0: remove distance and presentation-count caps from research watchlists; retain all discovered zones.",
            "v9.6.0: separate STRONG research ranking from full execution activation; live quote, touch, 5m trigger and RR remain execution checks.",
            "v9.6.0: preserve wide/remote zones as contextual candidates with explicit geometry warnings instead of silently dropping them."
        ],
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
            "bias_method": "HTF hierarchy: monthly > weekly > daily > 4h > 1h; 15m is execution/confirmation only",
            "timeframe_votes": votes,
            "weighted_timeframe_votes": weighted_votes,
            "timeframe_weights": weights,
            "timeframe_alignment_score": weighted_alignment,
            "confidence_note": "Alignment score measures weighted rule agreement; it is not a win probability."
        },
        "timeframe_analysis": per_tf,
        "market_history": build_market_history(frames, current),
        "market_structure": {tf: item["structure"] for tf, item in per_tf.items()},
        "liquidity": liquidity,
        "reversal_zones": {
            "buy": buy_groups, "sell": sell_groups,
            "all_buy_zones": sorted(buy_watch_zones, key=lambda z: (-z["score"], z["distance"])),
            "all_sell_zones": sorted(sell_watch_zones, key=lambda z: (-z["score"], z["distance"]))
        },
        "support_resistance_map": build_support_resistance_map(
            frames, current, per_tf, buy_watch_zones, sell_watch_zones),
        "scenario_ladder": build_scenario_ladder(current, liquidity, buy_watch_zones, sell_watch_zones, per_tf, path),
        "research_candidate_map": discovery_map,
        "structure_conflicts": [tf for tf, item in per_tf.items()
                                if item.get("structure_consistency", {}).get("contradiction")],
        "screening_summary": {**build_screening_summary(current, current_vol, buy_zones, sell_zones),
                              "max_monitor_zone_distance_atr": None, "monitor_distance_cap_enabled": False,
                               "discovery_distance_unlimited": True,
                               "discovery_distance_policy": "No current-price distance cap is applied to the research candidate map; discovery is bounded by available candle history and zone geometry.",
                              "zones_beyond_legacy_monitor_distance_count": rejected_extreme_zones},
        "entry_analysis": {
            "buy_plan": buy_plan, "sell_plan": sell_plan,
            "best_plan": best_plan,
            "buy_opportunities": [],
            "sell_opportunities": [],
            "rocket_opportunities": [],
            "candidate_count_before_selection": len(candidate_plans),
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
        "wyckoff_price_action_events": {
            tf: detect_wyckoff_price_action_events(candles, tf)
            for tf, candles in frames.items() if candles
        },
        "zone_detection_counts": zone_detection_counts,
        "method_availability": {
            "pivot_supply_demand": "AVAILABLE_OHLC",
            "fair_value_gaps": "AVAILABLE_OHLC_PROXY",
            "order_blocks": "AVAILABLE_OHLC_PROXY",
            "wyckoff_price_action_events": "AVAILABLE_OHLC_PROXY_NO_VOLUME_CONFIRMATION",
            "wyckoff_volume_confirmation": "UNAVAILABLE_NO_VOLUME_DATA",
            "market_profile_volume_profile": "UNAVAILABLE_NO_VOLUME_DATA",
            "order_flow_and_order_book": "UNAVAILABLE_NO_ORDER_BOOK_OR_TRADE_TAPE",
            "institutional_orders": "NOT_OBSERVABLE_FROM_OHLC"
        },
        "risk_notice": "Research and paper-testing only. No automatic execution; no setup is guaranteed and no score is a win probability. FVG/OB are OHLC heuristics, not proof of institutional activity."
    }
    # v9.1.4: separate confirmed opportunities from the broader research watchlist.
    # FAR / unconfirmed candidates remain available for inspection, but are no longer
    # exposed through fields named opportunities where downstream clients may treat
    # them as actionable signals.
    buy_research = result["research_candidate_map"]["buy"]
    sell_research = result["research_candidate_map"]["sell"]
    result["entry_analysis"]["watchlist_candidates"] = {
        "buy": buy_research["ranked_candidates"],
        "sell": sell_research["ranked_candidates"]
    }
    # Opportunity lists are research candidates, not execution approvals. Each item
    # carries entry_valid + entry_invalid_reason; strict geometry remains separately exposed.
    result["entry_analysis"]["buy_opportunities"] = buy_research["ranked_candidates"]
    result["entry_analysis"]["sell_opportunities"] = sell_research["ranked_candidates"]
    result["entry_analysis"]["buy_entry_valid_candidates"] = buy_research["entry_valid_candidates"]
    result["entry_analysis"]["sell_entry_valid_candidates"] = sell_research["entry_valid_candidates"]
    result["entry_analysis"]["buy_strong_candidates"] = buy_research["strong_candidates"]
    result["entry_analysis"]["sell_strong_candidates"] = sell_research["strong_candidates"]
    result["entry_analysis"]["rocket_opportunities"] = sorted(
        [x for x in buy_research["rocket_candidates"] + sell_research["rocket_candidates"]
         if x.get("is_strong_entry_candidate") is True],
        key=lambda x: x.get("setup_strength_score", 0), reverse=True)
    result["entry_analysis"]["opportunity_counts"] = {
        "buy_research_candidates": len(buy_research["ranked_candidates"]),
        "sell_research_candidates": len(sell_research["ranked_candidates"]),
        "buy_geometry_valid": len(buy_research["entry_valid_candidates"]),
        "sell_geometry_valid": len(sell_research["entry_valid_candidates"]),
        "buy_strong_research": len(buy_research["strong_candidates"]),
        "sell_strong_research": len(sell_research["strong_candidates"]),
        "buy_execution_approved": sum(bool(x.get("execution_approved")) for x in buy_research["ranked_candidates"]),
        "sell_execution_approved": sum(bool(x.get("execution_approved")) for x in sell_research["ranked_candidates"]),
        "buy_confirmed": len(buy_research["strong_candidates"]),
        "sell_confirmed": len(sell_research["strong_candidates"]),
        "watchlist_buy": len(buy_research["ranked_candidates"]),
        "watchlist_sell": len(sell_research["ranked_candidates"])
    }
    result["entry_analysis"]["discovery_policy"] = (
        "All discovered research candidates appear in ranked opportunities with explicit geometry validity and rejection reasons. "
        "Strong research candidates, geometry-valid entries, and execution-approved setups are separate counts. "
        "No candidate in these lists is an automatic trade instruction.")
    result["entry_analysis"]["filters"]["one_best_candidate_only"] = False
    result["entry_analysis"]["filters"]["legacy_best_plan_is_single_summary"] = True
    result["entry_analysis"]["filters"]["discovery_distance_unlimited"] = True
    result["entry_analysis"]["filters"]["discovery_distance_policy"] = "No current-price distance cap; bounded by source history and structural zone detection."
    result["entry_analysis"]["filters"]["discovery_rank"] = "setup_strength_score_desc"
    result["entry_analysis"]["opportunity_list_mode"] = "ALL_RESEARCH_CANDIDATES_NOT_CONFIRMED_ENTRIES"
    result["entry_analysis"]["candidate_geometry_field"] = "entry_valid"
    result["entry_analysis"]["execution_approval_field"] = "execution_approved"
    result["screening_summary"]["wide_zone_context_count"] = rejected_width_zones
    result["market_scenarios"] = build_market_scenarios(
        current, path, result["scenario_ladder"], per_tf, liquidity, result["data_integrity"])
    result["market_conditions"] = conditions
    result["scenario_lead"] = build_scenario_lead(result["market"], path, per_tf, liquidity, conditions)
    result["hidden_points"] = build_hidden_points(frames, per_tf, liquidity, current)
    result["entry_tiers"] = build_entry_tiers(result["research_candidate_map"])
    result["excluded_zones"] = build_excluded_summary(excluded_raw, current)
    result["scenario_playbook"] = build_scenario_playbook(
        current, per_tf, liquidity, result["research_candidate_map"], result["hidden_points"],
        result["scenario_lead"])
    result["clear_levels"] = build_clear_levels(frames, result)
    result["trade_desk"] = build_trade_desk(result)
    # Full zone inventory: every detected multi-timeframe OHLC-derived zone,
    # including wide/overlapping zones that must not be presented as precise entries.
    rz = result.get("reversal_zones", {})
    result["zone_inventory"] = {}
    for side in ("buy", "sell"):
        zones = list(rz.get("all_buy_zones" if side == "buy" else "all_sell_zones", []))
        zones.sort(key=lambda z: (
            float(z.get("distance_atr") if z.get("distance_atr") is not None else 999),
            -float(z.get("score") or 0)))
        result["zone_inventory"][side] = {
            "count": len(zones),
            "nearest_first": zones,
            "strongest_first": sorted(zones, key=lambda z: (
                -float(z.get("score") or 0),
                float(z.get("distance_atr") if z.get("distance_atr") is not None else 999))),
            "note": "مناطق مستنتجة من OHLC؛ المنطقة العريضة أو المتداخلة ليست سعر دخول دقيقًا."
        }
    result["report_sections"] = {
        "market_structure": True, "liquidity": True, "hidden_points": True,
        "bullish_and_bearish_scenarios": True, "all_detected_zones": True,
        "ranked_buy_sell_candidates": True, "execution_gate_separate": True,
        "market_profile_volume_profile": "UNAVAILABLE_WITHOUT_VOLUME_AT_PRICE",
        "order_flow": "UNAVAILABLE_WITHOUT_TRADE_TAPE_OR_ORDER_BOOK"
    }
    return result


def analyze_market(frames: Dict[str, List[dict]], quality: dict,
                   live_quote: Optional[dict] = None,
                   now: Optional[datetime] = None,
                   news_events: Optional[List[dict]] = None) -> dict:
    """Research-only public interface.

    Exposes non-executable candidate references for research/watchlist use.
    It never authorizes orders or provides position sizing.
    """
    full = _analyze_market_full(frames, quality, live_quote, now, news_events)
    allowed = (
        "engine", "version", "symbol", "release_notes", "current_price", "price_source",
        "price_basis_note", "market", "timeframe_analysis", "market_history",
        "market_structure", "liquidity", "scenario_ladder", "support_resistance_map",
        "reversal_zones", "entry_analysis", "clear_levels", "trade_desk",
        "structure_conflicts", "screening_summary", "price_path",
        "data_integrity", "data_validation", "risk_notice", "live_quote",
        "market_scenarios", "market_conditions", "scenario_lead",
        "hidden_points", "excluded_zones", "decision",
        "research_candidate_map", "entry_tiers", "scenario_playbook",
        "zone_inventory", "report_sections",
        "method_availability", "wyckoff_price_action_events", "zone_detection_counts",
    )
    out = {key: full[key] for key in allowed if key in full}
    out["research_only"] = True
    out["candidate_map_purpose"] = "RESEARCH_WATCHLIST_ONLY_NOT_TRADE_INSTRUCTIONS"
    out["execution_authorized"] = False
    out["excluded_output_fields"] = [
        "broker_order_payloads", "position_sizing", "automatic_execution",
    ]
    out["report_texts"] = {
        "telegram_summary": build_telegram_report_v79(full),
        "all_entries_and_zones": build_full_entry_report(full),
        "bullish_bearish_scenarios_and_liquidity": build_full_scenario_report(full),
        "scenario_playbook": build_scenario_playbook_report(full.get("scenario_playbook", {})),
    }
    return out


# ---------------------------------------------------------------------------
# Human-readable report for Telegram / AI formatting node
# ---------------------------------------------------------------------------

def fmt_price(value: Any) -> str:
    return "غير متاح" if value is None else f"{float(value):,.2f}"


def format_plan(name: str, plan: Optional[dict]) -> List[str]:
    if not plan:
        return [f"{name}: لا توجد فرصة تحليلية قريبة مستوفية للشروط حاليًا — NO TRADE."]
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
        "NO_TRADE": "لا توجد فرصة مستوفية — NO TRADE"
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

    history = result.get("market_history", {}).get("timeframes", {})
    lines.extend(["", "📚 مسار السعر داخل عينة الشموع المتاحة"])
    for tf in TIMEFRAMES:
        h = history.get(tf, {})
        if not h.get("available"):
            lines.append(f"- {tf}: غير متاح")
            continue
        lines.append(
            f"- {tf}: من {fmt_price(h.get('start_open'))} إلى {fmt_price(h.get('latest_close'))}"
            f" | أعلى {fmt_price(h.get('period_high'))} وأدنى {fmt_price(h.get('period_low'))}"
            f" | التغير الصافي {fmt_price(h.get('net_change'))} ({h.get('net_change_percent')}%)"
            f" | {h.get('observed_path')} | عدد الشموع {h.get('candles_used')}"
        )
    lines.append("- ملاحظة: الشموع توضح ما حدث سعريًا، لكنها لا تثبت سبب الحركة أو تدفق أوامر غير موجود في البيانات.")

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
TF_AR = {"5min": "5د", "15min": "15د", "1h": "1س", "4h": "4س", "1day": "يومي",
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
    atr_1h_local = atr(frames["1h"]) if len(frames.get("1h", [])) >= 15 else 0.0
    atr15_above_1h = bool(atr_1h_local > 0 and current_vol > atr_1h_local)
    if atr15_above_1h:
        warnings.append(f"⚠️ ATR الـ15د ({current_vol:,.1f}) أكبر من ATR الساعة ({atr_1h_local:,.1f}) — "
                        "بيانات الـ15د فيها قفزات أو فجوات، والمناطق الصغيرة ممكن تطلع أعرض من الحقيقي.")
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
        "atr_15m_above_1h": atr15_above_1h,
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
    activation = c.get("activation_gate", {})
    rocket = bool(
        activation.get("passed") is True and conf.get("confirmed") is True and
        c.get("execution_ready") is True and conf.get("reversal_confirmed") and htf_zone and near and
        align.get("aligned_timeframes", 0) >= ROCKET_MIN_ALIGNED_TFS and
        zone_score >= MIN_PLAN_ZONE_SCORE and c.get("rr_reliable") and
        checks.get("zone_touched_recently") and checks.get("liquidity_sweep") and
        checks.get("fresh_choch") and checks.get("directional_displacement") and
        checks.get("rejection_candle") and tradable)
    if rocket:
        return "ROCKET"
    activation = c.get("activation_gate", {})
    # STRONG is a research-quality classification, not an execution approval.
    # It must not require the price to be near, a live quote, a touch, or a fill.
    # STRONG now means strong research evidence, not execution approval.
    # A single aligned higher timeframe is enough to keep a quality setup visible;
    # the exact alignment ratio and all missing votes are still reported per candidate.
    aligned_count = int(align.get("aligned_timeframes", 0) or 0)
    assessed_count = int(align.get("assessed_timeframes", aligned_count) or 0)
    research_alignment = aligned_count >= 1 and assessed_count >= 1
    research_strength = float(c.get("setup_strength_score") or 0) >= MIN_STRONG_ENTRY_STRENGTH
    if (zone_score >= 65 and research_strength and research_alignment and
            not data_blocked and htf_zone and
            c.get("reference_basis") != "CONFIRMED_15MIN_SWING_REFERENCE_NOT_ORDER_BLOCK"):
        return "STRONG"
    return "FAR"


def build_entry_tiers(candidate_map: dict) -> dict:
    out = {"rocket": [], "near": {"buy": [], "sell": []}, "far_count": {"buy": 0, "sell": 0},
           "far_top": {"buy": [], "sell": []}}
    for key in ("buy", "sell"):
        items = candidate_map.get(key, {}).get("ranked_candidates", [])
        rockets = [x for x in items if x.get("tier") == "ROCKET"]
        near = [x for x in items if x.get("tier") == "STRONG"]
        far = [x for x in items if x.get("tier") == "FAR"]
        near.sort(key=lambda x: (x.get("distance_source_atr", 999),
                                 -x.get("setup_strength_score", 0)))
        far.sort(key=lambda x: -x.get("setup_strength_score", 0))
        out["rocket"].extend(rockets)
        out["near"][key] = near
        out["far_count"][key] = len(far)
        out["far_top"][key] = far
    return out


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
    supporting = [tf for tf in TIMEFRAMES if tf not in {"5min", "15min"} and per_tf.get(tf, {}).get("direction") == bias]
    opposing = [tf for tf in TIMEFRAMES if tf not in {"5min", "15min"} and per_tf.get(tf, {}).get("direction") == opposite]
    confidence = "توافق مرتفع" if align >= 0.70 else "توافق متوسط" if align >= 0.58 else "توافق منخفض"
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
        "confidence_basis": "اتفاق التصويت الموزون للفريمات المتاحة فقط",
        "alignment_score": align,
        "alignment_score_is_probability": False,
        "success_probability": None,
        "reason_ar": reason,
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
    key_levels = []
    for tf, hi_name, lo_name in (("1day", "أعلى سعر أمس", "أقل سعر أمس"),
                                 ("1week", "أعلى سعر الأسبوع الماضي", "أقل سعر الأسبوع الماضي")):
        candles = frames.get(tf) or []
        if candles:
            last = candles[-1]
            key_levels.append({"name": hi_name, "price": round(last["high"], 2),
                               "side": "above" if last["high"] > current else "below"})
            key_levels.append({"name": lo_name, "price": round(last["low"], 2),
                               "side": "above" if last["low"] > current else "below"})
    pools_above, pools_below, context_pools = [], [], []
    for pool in liquidity.get("higher_timeframe_pools", []):
        tf = pool.get("timeframe")
        tf_atr = float((per_tf.get(tf) or {}).get("atr") or 0)
        price = pool.get("price")
        if not tf_atr or price is None:
            continue
        dist_atr = abs(float(price) - current) / tf_atr
        if dist_atr > 3.0:
            continue
        role = pool.get("liquidity_role") or ("BUY_SIDE_LIQUIDITY" if pool.get("type") == "EQUAL_HIGHS" else "SELL_SIDE_LIQUIDITY")
        location = "ABOVE" if float(price) > current else "BELOW" if float(price) < current else "AT_PRICE"
        active = (role == "BUY_SIDE_LIQUIDITY" and location == "ABOVE") or (role == "SELL_SIDE_LIQUIDITY" and location == "BELOW")
        item = {"price": round(float(price), 2), "type": pool.get("type"), "timeframe": tf,
                "touches": pool.get("touches", 0), "distance_tf_atr": round(dist_atr, 2),
                "liquidity_role": role, "location_relative_to_price": location,
                "status": "ACTIVE" if active else "CROSSED_OR_CONTEXT_ONLY",
                "meaning_ar": ("قمم متساوية — سيولة شراء أعلى السعر" if role == "BUY_SIDE_LIQUIDITY"
                               else "قيعان متساوية — سيولة بيع أسفل السعر")}
        (pools_above if active and location == "ABOVE" else pools_below if active and location == "BELOW" else context_pools).append(item)
    pools_above.sort(key=lambda x: x["distance_tf_atr"])
    pools_below.sort(key=lambda x: x["distance_tf_atr"])
    above = sorted([x for x in key_levels if x["side"] == "above"], key=lambda x: x["price"])
    below = sorted([x for x in key_levels if x["side"] == "below"], key=lambda x: -x["price"])
    return {
        "key_levels_above": above[:4], "key_levels_below": below[:4],
        "liquidity_pools_above": pools_above[:6], "liquidity_pools_below": pools_below[:6],
        "context_or_crossed_liquidity_pools": sorted(context_pools, key=lambda x: x["distance_tf_atr"])[:12],
        "note": "المستويات النشطة تتطلب توافق نوع السيولة مع موقعها: EQH أعلى السعر أو EQL أسفله. الباقي تاريخي/سياقي وليس هدفًا نشطًا. كل المستويات مستنتجة من OHLC وليست أوامر حقيقية."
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
        "NO_TRADE": "مفيش فرصة مستوفية — NO TRADE"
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
    for side_key, title in (("buy", "🟢 شراء — كل المرشحات القوية (قريبة وبعيدة)"),
                            ("sell", "🔴 بيع — كل المرشحات القوية (قريبة وبعيدة)")):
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
    neutral = result.get("market_scenarios", {}).get("major_stopping_or_reaction_areas", {}).get("neutral_overlap_clusters", [])
    if neutral:
        lines.append("مناطق تداخل محايدة حول السعر (ليست طلبًا أو عرضًا منفصلًا):")
        for z in neutral:
            lines.append(f"- {fmt_price(z.get('low'))}–{fmt_price(z.get('high'))} | التداخل {fmt_price(z.get('overlap_low'))}–{fmt_price(z.get('overlap_high'))} | {', '.join(z.get('timeframes', []))}")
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

HTF_WEIGHT = {"1month": 12, "1week": 10, "1day": 8, "4h": 5, "1h": 2, "15min": 0, "5min": 0}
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
    raw_grade = "A+" if score >= 75 else "A" if score >= 62 else "B" if score >= 48 else "C"
    # Research grade is never downgraded merely because execution is not ready.
    # Execution readiness is reported separately so a strong distant setup stays visible.
    grade_ready = bool(c.get("execution_ready") and c.get("activation_gate", {}).get("passed"))
    grade = raw_grade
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
    if not grade_ready:
        verdict = f"{GRADE_LABELS[grade]} — مرشح بحثي للمراقبة ({move})؛ التنفيذ غير معتمد وشروط السعر/العائد/التأكيد تُعرض منفصلة"
    elif grade in ("A+", "A"):
        verdict = f"{GRADE_LABELS[grade]} — {move} مؤهل مبدئيًا بعد تحقق شروط التنفيذ"
    elif grade == "B":
        verdict = f"{GRADE_LABELS[grade]} — {move} محتمل، بس مش مضمون"
    else:
        verdict = f"{GRADE_LABELS[grade]} — مش متوقع منها حاجة قوية"
    zone = c.get("entry_zone", {})
    targets = c.get("targets", [])
    execution_targets = c.get("execution_targets", [])
    tp1 = execution_targets[0] if execution_targets else (targets[0] if targets else {})
    return {
        "conviction_score": score, "raw_zone_grade": raw_grade, "grade": grade,
        "research_grade": grade,
        "execution_grade": "READY_FOR_CONDITIONAL_REVIEW" if grade_ready else "NOT_EXECUTION_APPROVED",
        "verdict_ar": verdict,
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
        out[key] = items[:40]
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
             list(liquidity.get("higher_timeframe_pools", [])))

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
        for c in candidate_map.get("sell" if up else "buy", {}).get("ranked_candidates", []):
            z = c.get("entry_zone", {})
            edge = z.get("low") if up else z.get("high")
            if edge is None:
                continue
            if (up and edge > current) or ((not up) and edge < current):
                items.append({"price": float(edge), "type": "ZONE", "grade": c.get("grade"),
                              "zone": [z.get("low"), z.get("high")],
                              "kind": f"منطقة {'عرض' if up else 'طلب'} {tf_names_ar(c.get('zone_timeframes'))} ({c.get('grade')})"})
        for x in hidden.get("key_levels_above" if up else "key_levels_below", []):
            items.append({"price": float(x["price"]), "kind": x["name"], "type": "KEY"})
        for tf in ("5min", "15min", "1h", "4h", "1day"):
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
            if dist > MAX_TARGET_DISTANCE_POINTS:
                continue
            if (up and round(item["price"], 2) <= round(current, 2)) or ((not up) and round(item["price"], 2) >= round(current, 2)):
                continue
            steps.append({
                "price": round(item["price"], 2), "kind": item["kind"], "type": item["type"],
                "zone": item.get("zone"), "distance_points": round(dist, 2),
                "distance_pct": round(dist / current * 100, 2),
                "expect_ar": _step_expectation(item)
            })
        return steps

    up_steps, down_steps = collect("up"), collect("down")

    def trigger(up: bool) -> Optional[dict]:
        steps = up_steps if up else down_steps

        def swing(tfs):
            for tf in tfs:
                sw = ((per_tf.get(tf) or {}).get("structure") or {}).get("swing_high" if up else "swing_low")
                if sw and sw.get("price") is not None:
                    price = float(sw["price"])
                    if (up and price > current) or ((not up) and price < current):
                        return {"price": round(price, 2), "timeframe": tf}
            return None
        return (swing(("15min", "1h")) or
                ({"price": steps[0]["price"], "timeframe": None} if steps else None) or
                swing(("4h", "1day")))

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
            lines.append(f"يتأكد بإغلاق 15د/1س {word} {fmt_price(trig['price'])}{tf}")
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


# ---------------------------------------------------------------------------
# v8.4 Clear levels: the ONLY source of entry levels and targets in the reports.
# Every level comes from a real, unbroken candle zone. BUY is never above the
# price, SELL is never below it, levels never overlap, nothing is invented.
# ---------------------------------------------------------------------------

LEVEL_TF_WEIGHT = {"5min": 2, "15min": 4, "1h": 10, "4h": 18, "1day": 22}
LEVEL_MIN_GAP_ATR = float(os.getenv("LEVEL_MIN_GAP_ATR", "0.8"))      # spacing between levels, in 1h ATR
LEVEL_MAX_WIDTH_ATR = float(os.getenv("LEVEL_MAX_WIDTH_ATR", "1.2"))  # wider zones are not precise entries
LEVEL_MIN_RR = float(os.getenv("LEVEL_MIN_RR", "1.2"))
LEVEL_MAX_PER_SIDE = 3
SPREAD_POINTS = float(os.getenv("SPREAD_POINTS", "0.65"))  # set to your broker's real spread (price units)


def _ref_atr(per_tf: Dict[str, dict]) -> float:
    for tf, mult in (("1h", 1.0), ("15min", 2.0)):
        value = float((per_tf.get(tf) or {}).get("atr") or 0)
        if value > 0:
            return value * mult
    return 0.0


def _entry_cap(ref: float) -> float:
    if ref <= 0:
        return MAX_ENTRY_DISTANCE_POINTS
    return min(MAX_ENTRY_DISTANCE_ATR1H * ref, MAX_ENTRY_DISTANCE_POINTS)


def _observed_levels(frames: Dict[str, List[dict]]) -> List[dict]:
    """Unbroken swing highs/lows: where liquidity actually rests."""
    out = []
    for tf in LEVEL_TF_WEIGHT:
        candles = frames.get(tf, [])
        if len(candles) < MIN_COMPLETE_CANDLES:
            continue
        highs, lows = pivots(candles)
        for points, kind, field in ((highs, "HIGH", "high"), (lows, "LOW", "low")):
            for p in points[-30:]:
                later = candles[p["index"] + 1:]
                taken = any((c[field] > p["price"]) if kind == "HIGH" else (c[field] < p["price"])
                            for c in later)
                if not taken:
                    out.append({"price": float(p["price"]), "kind": kind, "tf": tf})
    return out


def _level_targets(buy: bool, entry: float, ref: float, observed: List[dict],
                   opposing: List[dict]) -> List[dict]:
    found = []
    for x in observed:
        if x["kind"] == ("HIGH" if buy else "LOW"):
            name = "سيولة فوق قمة " if buy else "سيولة تحت قاع "
            found.append((x["price"], name + TF_AR[x["tf"]]))
    for z in opposing:
        found.append((z["low"] if buy else z["high"],
                      "بداية منطقة " + ("عرض " if buy else "طلب ") + tf_names_ar(z["tfs"])))
    found.sort(key=lambda t: t[0], reverse=not buy)
    out: List[dict] = []
    for price, source in found:
        move = (price - entry) if buy else (entry - price)
        if move < 0.35 * ref or move > MAX_TARGET_DISTANCE_POINTS:
            continue
        if out and abs(price - out[-1]["price"]) < 0.5 * ref:
            continue
        out.append({"price": round(price, 2), "source": source, "points": round(move, 2)})
        if len(out) == 3:
            break
    return out


def build_clear_levels(frames: Dict[str, List[dict]], result: dict) -> dict:
    current = float(result["current_price"])
    ref = _ref_atr(result.get("timeframe_analysis") or {})
    cap = _entry_cap(ref)
    bias = (result.get("market") or {}).get("directional_bias", "NEUTRAL")
    quality = result.get("data_validation") or {}
    cond = result.get("market_conditions") or {}
    live = result.get("price_source") == "LIVE_QUOTE"
    fresh15 = ((quality.get("timeframes") or {}).get("15min") or {}).get("freshness_status")
    fresh5 = ((quality.get("timeframes") or {}).get("5min") or {}).get("freshness_status")
    out = {"price": round(current, 2), "atr_1h": round(ref, 2), "max_distance": round(cap, 2),
           "live_price": live, "buy": [], "sell": [], "stale": False,
           "quote_problem": None if live else (result.get("live_quote") or {}).get("reason")}
    # An old close is not the current price: publishing levels on it puts
    # "buy" levels above the real market.
    if not live:
        out["quote_problem"] = out.get("quote_problem") or "LIVE_QUOTE_REQUIRED_FOR_PRECISE_ENTRY_LEVELS"
        out["entry_levels_blocked_reason"] = (
            "السعر المرجعي إغلاق 15 دقيقة وليس سعرًا لحظيًا؛ "
            "مستويات الدخول الدقيقة محجوبة حتى وصول سعر مباشر صالح."
        )
        return out
    if fresh15 == "STALE":
        out["stale"] = True
        out["entry_levels_blocked_reason"] = "آخر شمعة 15 دقيقة قديمة؛ لا تُعرض مستويات دخول دقيقة."
        return out
    if fresh5 != "FRESH":
        out["stale"] = True
        out["entry_levels_blocked_reason"] = "بيانات 5 دقائق غير متاحة أو قديمة؛ لا تُعرض مستويات تنفيذ دقيقة."
        return out
    if ref <= 0:
        return out

    observed = _observed_levels(frames)
    min_pending_gap = max(ENTRY_MIN_DISTANCE_ATR * ref, 2.0 * SPREAD_POINTS, 0.50)
    raw: Dict[str, List[dict]] = {"BUY": [], "SELL": []}
    for side in raw:
        buy = side == "BUY"
        for tf, weight in LEVEL_TF_WEIGHT.items():
            candles = frames.get(tf, [])
            if len(candles) < MIN_COMPLETE_CANDLES:
                continue
            for z in build_zones(candles, current, side, tf):
                low, high = z["low"], z["high"]
                if high - low > LEVEL_MAX_WIDTH_ATR * ref:
                    continue
                gap = (current - high) if buy else (low - current)
                # Never turn a zone containing the current price into a limit entry.
                # BUY demand must be fully below price; SELL supply fully above it.
                if gap < min_pending_gap or gap > cap:
                    continue
                raw[side].append({"side": side, "low": low, "high": high, "tfs": [tf],
                                  "base": 0.5 * z["score"] + weight, "tests": z["tests"],
                                  "gap": max(0.0, gap)})

    picked: Dict[str, List[dict]] = {"BUY": [], "SELL": []}
    for side, items in raw.items():
        buy = side == "BUY"
        for z in items:
            others = {t for o in items if o["low"] <= z["high"] and o["high"] >= z["low"]
                      for t in o["tfs"]}
            far_edge = z["low"] if buy else z["high"]
            liquid = any(x["kind"] == ("LOW" if buy else "HIGH") and
                         0.05 * ref < ((far_edge - x["price"]) if buy else (x["price"] - far_edge)) <= 0.5 * ref
                         for x in observed)
            score = z["base"] + min(12, 6 * (len(others) - 1)) + (8 if liquid else 0)
            if bias == ("BULLISH" if buy else "BEARISH"):
                score += 8
            elif bias in ("BULLISH", "BEARISH"):
                score -= 5
            z.update(score=round(max(0.0, min(100.0, score)), 1), confluence=others,
                     liquidity=liquid)
        for z in sorted(items, key=lambda i: (-i["score"], i["gap"])):
            if all(max(z["low"] - k["high"], k["low"] - z["high"]) >= LEVEL_MIN_GAP_ATR * ref
                   for k in picked[side]):
                z["tfs"] = [t for t in LEVEL_TF_WEIGHT if t in z["confluence"]]
                picked[side].append(z)

    # A buy zone and a sell zone must not sit on top of each other: keep the stronger.
    for b in list(picked["BUY"]):
        for sl in list(picked["SELL"]):
            if b in picked["BUY"] and b["low"] <= sl["high"] and b["high"] >= sl["low"]:
                loser = b if b["score"] < sl["score"] else sl
                picked[loser["side"]].remove(loser)

    for side, key, other in (("BUY", "buy", "SELL"), ("SELL", "sell", "BUY")):
        buy = side == "BUY"
        for z in picked[side]:
            low, high = z["low"], z["high"]
            inside = low <= current <= high
            depth = 0.25 * (high - low)
            entry = (high - depth) if buy else (low + depth)
            # Candles are bid prices: a buy fills at ask, a sell stop triggers at ask.
            entry = (entry + SPREAD_POINTS) if buy else entry
            if (buy and entry >= current - min_pending_gap) or (not buy and entry <= current + min_pending_gap):
                continue
            edge = low if buy else high
            behind = [x["price"] for x in observed if x["kind"] == ("LOW" if buy else "HIGH")
                      and 0 <= ((edge - x["price"]) if buy else (x["price"] - edge)) <= 0.5 * ref]
            if behind:
                edge = min(behind) if buy else max(behind)
            stop = (edge - 0.25 * ref) if buy else (edge + 0.25 * ref + SPREAD_POINTS)
            risk = abs(entry - stop)
            if risk > 2.5 * ref:
                continue
            targets = _level_targets(buy, entry, ref, observed, picked[other])
            rr = round(targets[0]["points"] / risk, 2) if targets else None
            first = targets[0]["price"] if targets else (entry + 2 * ref if buy else entry - 2 * ref)
            blockers = [x["price"] for x in observed if x["kind"] == ("HIGH" if buy else "LOW")]
            blockers += [o["low"] if buy else o["high"] for o in picked[other]]
            blockers = sorted({round(v, 2) for v in blockers
                               if (entry < v < first if buy else first < v < entry)}, reverse=not buy)
            # v8.6: distinguish a technically strong zone from a merely nearby one.
            # This is a ranking score, NOT a calibrated probability of success.
            tf_count = len(z["tfs"])
            htf_bonus = 5.0 if any(t in ("4h", "1day") for t in z["tfs"]) else 0.0
            retest_penalty = {0: 0.0, 1: 2.0, 2: 6.0, 3: 12.0}.get(z["tests"], 18.0)
            rr_bonus = min(5.0, max(0.0, (rr or 0.0) - 1.0) * 2.0)
            quality_score = max(0.0, min(100.0, round(
                z["score"] + min(6.0, max(0, tf_count - 1) * 3.0) + htf_bonus
                + (4.0 if z["liquidity"] else 0.0) + rr_bonus - retest_penalty, 1)))
            grade = "A" if quality_score >= 78 else "B" if quality_score >= 68 else "C"
            # v8.7: hard quality gates. These are evidence filters, not a claimed
            # probability. A setup must have multi-timeframe support, fresh structure,
            # a nearby liquidity reference, and sufficient reward/risk before display.
            min_score = float(os.getenv("STRICT_MIN_SCORE", "84"))
            min_rr = float(os.getenv("STRICT_MIN_RR", "1.50"))
            min_tfs = int(os.getenv("STRICT_MIN_TFS", "2"))
            max_retests = int(os.getenv("STRICT_MAX_RETESTS", "1"))
            m5_structure = ((result.get("timeframe_analysis") or {}).get("5min") or {}).get("structure", {})
            m5_expected_bos = "BULLISH_BOS" if buy else "BEARISH_BOS"
            m5_expected_choch = "BULLISH_CHOCH" if buy else "BEARISH_CHOCH"
            m5_execution_trigger = bool(
                m5_structure and
                (m5_structure.get("bos") == m5_expected_bos or m5_structure.get("choch") == m5_expected_choch)
            )
            require_liquidity = os.getenv("STRICT_REQUIRE_LIQUIDITY", "1") == "1"
            require_htf = os.getenv("STRICT_REQUIRE_HTF", "1") == "1"
            if quality_score < min_score or not rr or rr < min_rr:
                continue
            if len(z["tfs"]) < min_tfs or z["tests"] > max_retests:
                continue
            if require_liquidity and not z["liquidity"]:
                continue
            if require_htf and not any(t in ("4h", "1day") for t in z["tfs"]):
                continue
            if not m5_execution_trigger:
                continue
            out[key].append({
                "side": side, "low": round(low, 2), "high": round(high, 2),
                "entry": round(entry, 2), "stop": round(stop, 2), "risk": round(risk, 2),
                "targets": targets, "blockers": blockers[:3], "rr": rr, "good_rr": bool(rr and rr >= LEVEL_MIN_RR),
                "score": quality_score, "base_zone_score": z["score"],
                "confluence_count": len(z["tfs"]),
                "grade": grade,
                "timeframes": z["tfs"], "tests": z["tests"], "liquidity_behind": z["liquidity"],
                "inside": inside, "distance": round(z["gap"], 2),
                "entry_status": "PRICE_INSIDE_ZONE_WAIT_FOR_REJECTION" if inside else "WAIT_FOR_ZONE_TOUCH_AND_CONFIRMATION",
                "score_type": "TECHNICAL_CONFLUENCE_NOT_WIN_PROBABILITY",
                "strict_filter": {"min_score": min_score, "min_rr": min_rr,
                                  "min_timeframes": min_tfs, "max_retests": max_retests,
                                  "requires_liquidity": require_liquidity,
                                  "requires_higher_timeframe": require_htf,
                                  "requires_5m_directional_structure_shift": True,
                                  "five_minute_trigger_present": m5_execution_trigger},
                "scenario_invalidation": ("15m close below stop reference" if buy else "15m close above stop reference"),
            })
        # v8.6: return the strongest technically-ranked candidates, not simply
        # the closest zones. Distance remains a tie-breaker, not the main rank.
        out[key].sort(key=lambda p: (-p["score"], not p["good_rr"], p["distance"]))
        out[key] = out[key][:LEVEL_MAX_PER_SIDE]
    return out


# ---------------------------------------------------------------------------
# v9.0: entry-geometry guard. Fixes two verified bugs of v8.7-v8.9.1:
#  (1) a BUY "limit" entry could sit ABOVE the current price (and a SELL below it)
#      when the price was inside a wide zone -> invalid pending order;
#  (2) BUY and SELL candidates could sit on the same level (wide HTF zones of both
#      sides overlap price).
# A candidate with an invalid entry is moved to `invalid_candidates` with a reason;
# it never reaches ranked/strong/rocket lists, entry_tiers or the reports.
# ---------------------------------------------------------------------------
ENTRY_MAX_ZONE_WIDTH_ATR = float(os.getenv("ENTRY_MAX_ZONE_WIDTH_ATR", "1.5"))   # in 1h ATR
ENTRY_MIN_DISTANCE_ATR = float(os.getenv("ENTRY_MIN_DISTANCE_ATR", "0.10"))      # in 1h ATR
OPPOSITE_ENTRY_MIN_SEPARATION_ATR = float(os.getenv("OPPOSITE_ENTRY_MIN_SEPARATION_ATR", "0.50"))
SAME_SIDE_ENTRY_MIN_SEPARATION_ATR = float(os.getenv("SAME_SIDE_ENTRY_MIN_SEPARATION_ATR", "0.35"))
MIN_OPPOSITE_SCORE_ADVANTAGE = float(os.getenv("MIN_OPPOSITE_SCORE_ADVANTAGE", "5.0"))


def sanitize_candidate_map(cmap: dict, current: float, per_tf: Dict[str, dict]) -> dict:
    """Fail-closed audit of every discovered entry before it reaches any report.

    Rejects malformed geometry, entries on the wrong side of price, weakly
    separated opposing entries, overlapping BUY/SELL zones and duplicate
    same-side entries. This is a structural quality gate, not a prediction.
    """
    ref = _ref_atr(per_tf)
    out = dict(cmap or {})
    flat: List[dict] = []
    min_side_gap = max(ENTRY_MIN_DISTANCE_ATR * ref, 2.0 * SPREAD_POINTS, 0.01)
    opposite_gap = max(OPPOSITE_ENTRY_MIN_SEPARATION_ATR * ref, 2.0 * SPREAD_POINTS, 0.50)
    same_side_gap = max(SAME_SIDE_ENTRY_MIN_SEPARATION_ATR * ref, 2.0 * SPREAD_POINTS, 0.25)

    for key in ("buy", "sell"):
        for original in (cmap or {}).get(key, {}).get("ranked_candidates", []):
            c = dict(original)
            side = c.get("side")
            z = c.get("entry_zone") if isinstance(c.get("entry_zone"), dict) else {}
            entry = c.get("entry_price", c.get("entry_reference"))
            reason = None
            try:
                low, high = float(z["low"]), float(z["high"])
                entry = float(entry)
                if not all(math.isfinite(v) for v in (low, high, entry)) or low >= high:
                    reason = "INVALID_ENTRY_GEOMETRY"
                elif side not in {"BUY", "SELL"} or side != key.upper():
                    reason = "SIDE_LABEL_MISMATCH"
                elif ref <= 0:
                    reason = "ATR_REFERENCE_UNAVAILABLE"
                elif high - low > ENTRY_MAX_ZONE_WIDTH_ATR * float(c.get("source_atr") or ref):
                    reason = "ZONE_TOO_WIDE_FOR_A_PRECISE_ENTRY"
                elif not (low - 0.10 * ref <= entry <= high + 0.10 * ref):
                    reason = "ENTRY_OUTSIDE_ITS_SOURCE_ZONE"
                elif side == "BUY" and entry >= current - min_side_gap:
                    reason = "BUY_ENTRY_NOT_SAFELY_BELOW_PRICE"
                elif side == "SELL" and entry <= current + min_side_gap:
                    reason = "SELL_ENTRY_NOT_SAFELY_ABOVE_PRICE"
                else:
                    stop = c.get("stop_loss_reference")
                    if stop is None:
                        reason = "MISSING_STOP_REFERENCE"
                    else:
                        stop = float(stop)
                        if not math.isfinite(stop) or (side == "BUY" and stop >= entry) or (side == "SELL" and stop <= entry):
                            reason = "STOP_ON_WRONG_SIDE"
            except (KeyError, TypeError, ValueError, OverflowError):
                reason = reason or "MALFORMED_OR_MISSING_ENTRY_FIELDS"
            c["entry_invalid_reason"] = reason
            c["entry_valid"] = reason is None
            c["candidate_class"] = ("ENTRY_GEOMETRY_VALID_RESEARCH_CANDIDATE" if reason is None
                                     else "ZONE_WATCH_ONLY_NOT_ENTRY")
            c["candidate_status_ar"] = ("مرشح بحثي اجتاز فحص هندسة المنطقة فقط؛ لا يعني تأكيدًا أو موافقة تنفيذ."
                                         if reason is None else
                                         "منطقة للمراقبة فقط؛ ليست نقطة دخول هندسية صالحة حاليًا: " + reason)
            c["execution_approved"] = False
            flat.append(c)

    def strength(c: dict) -> float:
        return float(c.get("setup_strength_score", c.get("conviction_score", c.get("research_quality_score", 0))) or 0)

    # Same-side duplicates: keep the stronger candidate, not multiple prices
    # representing effectively the same trade idea.
    for side in ("BUY", "SELL"):
        valid_side = [c for c in flat if c.get("side") == side and c.get("entry_valid")]
        valid_side.sort(key=lambda c: (strength(c), float(c.get("zone_score") or 0)), reverse=True)
        kept: List[dict] = []
        for c in valid_side:
            e = float(c.get("entry_price", c.get("entry_reference")))
            if any(abs(e - float(k.get("entry_price", k.get("entry_reference")))) < same_side_gap for k in kept):
                c["entry_valid"] = False
                c["entry_invalid_reason"] = "DUPLICATE_SAME_SIDE_ENTRY_TOO_CLOSE"
            else:
                kept.append(c)

    # Opposing setups must be genuinely distinct. If they nearly coincide,
    # retain one only when its evidence advantage is meaningful; otherwise
    # reject both and wait for the market to resolve direction.
    buys = [c for c in flat if c.get("side") == "BUY" and c.get("entry_valid")]
    sells = [c for c in flat if c.get("side") == "SELL" and c.get("entry_valid")]
    for b in buys:
        for sell in sells:
            if not b.get("entry_valid") or not sell.get("entry_valid"):
                continue
            bz, sz = b.get("entry_zone") or {}, sell.get("entry_zone") or {}
            try:
                overlap = float(bz["low"]) <= float(sz["high"]) and float(bz["high"]) >= float(sz["low"])
                eb = float(b.get("entry_price", b.get("entry_reference")))
                es = float(sell.get("entry_price", sell.get("entry_reference")))
                too_close = abs(eb - es) <= opposite_gap
            except (KeyError, TypeError, ValueError):
                overlap, too_close = True, True
            if overlap or too_close:
                advantage = strength(b) - strength(sell)
                if abs(advantage) >= MIN_OPPOSITE_SCORE_ADVANTAGE:
                    loser = sell if advantage > 0 else b
                    loser["entry_valid"] = False
                    loser["entry_invalid_reason"] = "OPPOSITE_SETUP_SUPPRESSED_BY_STRONGER_EVIDENCE"
                else:
                    for c in (b, sell):
                        c["entry_valid"] = False
                        c["entry_invalid_reason"] = "CONFLICTING_OR_NEAR_IDENTICAL_BUY_SELL_LEVELS"

    for key in ("buy", "sell"):
        items = [c for c in flat if c.get("side") == key.upper()]
        valid = [c for c in items if c.get("entry_valid")]
        valid.sort(key=lambda c: (
            -strength(c),
            -float(c.get("zone_score") or 0),
            float(c.get("distance_atr") or 999)
        ))
        rejected = [c for c in items if not c.get("entry_valid")]
        invalid = [{"side": c.get("side"), "zone": c.get("entry_zone"),
                    "entry_reference": c.get("entry_price", c.get("entry_reference")),
                    "reason": c.get("entry_invalid_reason"),
                    "zone_timeframes": c.get("zone_timeframes")} for c in rejected]
        # Keep every discovered record and its complete evidence in the research output.
        # Invalid geometry/width remains explicitly invalid; it is not promoted to an entry.
        all_discovered = sorted(items, key=lambda c: (
            float(c.get("distance_atr") if c.get("distance_atr") is not None else 999),
            -strength(c), -float(c.get("zone_score") or 0)))
        strong = [c for c in valid if c.get("is_strong_entry_candidate")]
        strong_zone_watch = [c for c in all_discovered if c.get("is_strong_entry_candidate") and not c.get("entry_valid")]
        rockets = [c for c in valid if c.get("is_rocket_candidate")]
        ranked_all = sorted(all_discovered, key=lambda c: (
            -strength(c), -float(c.get("zone_score") or 0),
            float(c.get("distance_atr") if c.get("distance_atr") is not None else 999)))
        nearest_first = sorted(all_discovered, key=lambda c: (
            float(c.get("distance_atr") if c.get("distance_atr") is not None else 999),
            -strength(c), -float(c.get("zone_score") or 0)))
        valid_nearest = sorted(valid, key=lambda c: (
            float(c.get("distance_atr") if c.get("distance_atr") is not None else 999),
            -strength(c)))
        nearest = nearest_first[0] if nearest_first else None
        state_counts = {}
        for candidate in all_discovered:
            state = candidate.get("opportunity_state", "UNCLASSIFIED")
            state_counts[state] = state_counts.get(state, 0) + 1
        out[key] = {
            "best_research_candidate": ranked_all[0] if ranked_all else None,
            "nearest_candidate": nearest,
            "ranked_candidates": ranked_all,
            "nearest_first_candidates": nearest_first,
            "entry_valid_candidates": valid,
            "nearest_entry_valid_candidate": valid_nearest[0] if valid_nearest else None,
            "all_discovered_candidates": all_discovered,
            "all_discovered_count": len(all_discovered),
            "rejected_candidate_details": rejected,
            "opportunity_state_counts": state_counts,
            "strong_candidates": strong,
            "strong_zone_watch_candidates": strong_zone_watch,
            "rocket_candidates": rockets,
            "candidate_count": len(valid),
            "strong_candidate_count": len(strong),
            "rocket_candidate_count": len(rockets),
            "invalid_candidates": invalid[:60],
            "invalid_candidate_count": len(invalid),
        }
    out["no_candidate_reason"] = {
        "buy": "لا يوجد مرشح شراء اجتاز فحص السعر والمنطقة والوقف والتعارض والمسافة." if not out["buy"]["ranked_candidates"] else None,
        "sell": "لا يوجد مرشح بيع اجتاز فحص السعر والمنطقة والوقف والتعارض والمسافة." if not out["sell"]["ranked_candidates"] else None,
    }
    out["entry_guard_policy"] = (
        f"BUY/SELL entry separation >= {opposite_gap:.5f}; same-side separation >= {same_side_gap:.5f}; "
        f"pending BUY below price and SELL above price; zone width <= {ENTRY_MAX_ZONE_WIDTH_ATR} x source-timeframe ATR; "
        "malformed geometry, invalid stops and conflicting levels are marked as watch-only, not deleted."
    )
    out["audit_summary"] = {
        "input_candidates": len(flat),
        "valid_candidates": sum(1 for c in flat if c.get("entry_valid")),
        "rejected_candidates": sum(1 for c in flat if not c.get("entry_valid")),
        "minimum_opposite_entry_separation": round(opposite_gap, 5),
        "minimum_same_side_entry_separation": round(same_side_gap, 5),
        "score_is_win_probability": False,
    }
    return out

def _nearest_and_strongest(items: List[dict]) -> Tuple[Optional[dict], Optional[dict]]:
    good = [p for p in items if p["good_rr"]]
    nearest = min(items, key=lambda p: p.get("distance", float("inf"))) if items else None
    strongest = max(good, key=lambda p: (p["score"], -p["distance"])) if good else None
    return nearest, strongest


def build_trade_desk(result: dict) -> dict:
    lv = result.get("clear_levels") or {}
    cond = result.get("market_conditions") or {}
    hard = [label for key, label in (("market_closed", "السوق مقفول"),
                                     ("news_active", "خبر شغال"),
                                     ("anomalous_last_candle", "آخر شمعة شاذة")) if cond.get(key)]
    if not cond.get("tradable", True) and not hard:
        hard.append("ظروف السوق خارج شروط المتابعة")
    live = bool(lv.get("live_price"))
    can_show_entry = bool(live and not hard and not lv.get("entry_levels_blocked_reason"))
    desk = {"price": lv.get("price"), "atr_1h": lv.get("atr_1h"), "blocked_now": hard,
            "live_price": live,
            "entry_levels_blocked_reason": lv.get("entry_levels_blocked_reason"),
            "bias": (result.get("market") or {}).get("directional_bias", "NEUTRAL"),
            "disclaimer": "ترتيب فني مش ضمان. أي منطقة ممكن تتكسر، والوقف هو الحماية."}
    for key in ("buy", "sell"):
        nearest, strongest = _nearest_and_strongest(lv.get(key, []))
        desk[key] = strongest if can_show_entry else None
        desk[key + "_nearest"] = nearest
    picks = [p for p in (desk["buy"], desk["sell"]) if p]
    desk["preferred_side"] = max(picks, key=lambda p: p["score"])["side"] if picks else None
    desk["headline_ar"] = (
        "البيانات قديمة: مفيش نقط" if lv.get("stale") else
        "السعر مش لحظي: مفيش نقاط دخول دقيقة" if not live else
        "انتظار — ظروف السوق لا تسمح بدخول" if hard else
        "انتظر السعر عند المناطق" if picks else
        "مفيش فرصة مستوفية دلوقتي"
    )
    return desk


def _level_lines(p: dict) -> List[str]:
    buy = p["side"] == "BUY"
    head = f"{'🟢 شراء' if buy else '🔴 بيع'} {p['grade']} ({p['score']:g}) | {fmt_price(p['low'])} – {fmt_price(p['high'])}"
    if p["inside"]:
        cond = f"السعر جوه المنطقة: استنى قفلة 15د {'صاعدة' if buy else 'هابطة'} قبل الدخول"
    else:
        cond = (f"لو السعر {'نزل' if buy else 'طلع'} لـ {fmt_price(p['entry'])} وظهر رفض على 15د، "
                f"متوقع {'يصعد' if buy else 'يهبط'} (بعيدة {p['distance']:,.1f})")
    tps = " · ".join(f"{fmt_price(t['price'])} ({t['source']})" for t in p["targets"]) or "مفيش هدف مرصود قريب"
    lines = [head, f"   {cond}",
             f"   دخول {fmt_price(p['entry'])} | وقف {fmt_price(p['stop'])} (−{p['risk']:,.1f})",
             f"   أهداف: {tps}",
             "   عوائق قبل الهدف الأول: " + (" · ".join(fmt_price(v) for v in p["blockers"]) or "مفيش مرصود"),
             f"   الأساس: منطقة غير مكسورة ({tf_names_ar(p['timeframes'])})"
             + (" + سيولة خلفها" if p["liquidity_behind"] else "")]
    if not p["good_rr"]:
        lines.append("   ⚠️ العائد ضعيف مقابل المخاطرة: للمراقبة بس، مش دخول")
    return lines


def _header_lines(result: dict) -> List[str]:
    lv = result["clear_levels"]
    market = result["market"]
    names = {"BULLISH": "صاعد", "BEARISH": "هابط", "NEUTRAL": "محايد", "RANGE": "عرضي"}
    lines = [f"📊 {SYMBOL} | v{VERSION}",
             f"السعر: {fmt_price(lv['price'])} ({'لحظي' if lv['live_price'] else 'آخر إغلاق 15د، مش لحظي'})",
             f"الاتجاه: {names.get(market['directional_bias'], market['directional_bias'])}"]
    if not lv["live_price"]:
        lines.append(f"⚠️ السعر اللحظي مش واصل ({lv.get('quote_problem')}). قارن السعر ده بسعر منصتك.")
    if lv["stale"]:
        lines.append("⛔ شموع 15د قديمة. حدّث مصدر البيانات، مفيش نقط هتطلع على سعر قديم.")
    lines.extend(w for w in (result.get("market_conditions") or {}).get("warnings", []) if "لحظي" not in w)
    return lines


def _market_history_lines(result: dict) -> List[str]:
    history = result.get("market_history", {}).get("timeframes", {})
    lines = ["📚 مسار السعر من الشموع المتاحة"]
    for tf in TIMEFRAMES:
        item = history.get(tf, {})
        if not item.get("available"):
            lines.append(f"- {TF_AR.get(tf, tf)}: غير متاح")
            continue
        lines.append(
            f"- {TF_AR.get(tf, tf)}: أعلى {fmt_price(item.get('period_high'))}"
            f" | أدنى {fmt_price(item.get('period_low'))}"
            f" | من {fmt_price(item.get('start_open'))} إلى {fmt_price(item.get('latest_close'))}"
            f" | {item.get('observed_path')} ({item.get('net_change_percent')}%)"
        )
    lines.append("- ده وصف لحركة السعر داخل العينة، وليس إثباتًا لسبب الحركة أو خبر غير موجود بالمدخلات.")
    return lines


def _scenario_lines(result: dict) -> List[str]:
    lv = result["clear_levels"]
    lines = ["🧭 السيناريو"]
    for key, buy in (("sell", False), ("buy", True)):
        items = lv.get(key) or []
        if not items:
            lines.append(f"{'📉 تحت' if buy else '📈 فوق'}: مفيش منطقة قريبة مرصودة، استنى.")
            continue
        p = items[0]
        tp = f" لهدف {fmt_price(p['targets'][0]['price'])}" if p["targets"] else ""
        lines.append(f"{'📉' if buy else '📈'} لو وصل {fmt_price(p['high'] if buy else p['low'])} "
                     f"ورفض: {'صعود' if buy else 'هبوط'}{tp}. "
                     f"ولو قفل 15د {'تحت' if buy else 'فوق'} {fmt_price(p['stop'])}: المنطقة اتكسرت.")
    return lines


def _liquidity_lines(result: dict) -> List[str]:
    liq = result.get("liquidity") or {}
    lines = ["💧 السيولة (مستنتجة من الشموع)"]
    for key, label in (("nearest_active_above", "فوق"), ("nearest_active_below", "تحت")):
        pool = liq.get(key)
        lines.append(f"{label}: {fmt_price(pool['price']) if pool else 'مفيش مرصود'}")
    return lines


def build_telegram_report(result: dict) -> str:
    lv = result["clear_levels"]
    lines = _header_lines(result) + [""] + _market_history_lines(result)
    if not lv["stale"]:
        blocked = (result.get("trade_desk") or {}).get("blocked_now")
        if blocked:
            lines.append("⛔ ممنوع الدخول دلوقتي: " + "، ".join(blocked))
        for key, word in (("sell", "بيع"), ("buy", "شراء")):
            nearest, strongest = _nearest_and_strongest(lv[key])
            if not nearest:
                lines.extend(["", f"▫️ مفيش نقطة {word} قريبة مستوفية، استنى."])
                continue
            if strongest is nearest:
                lines.extend(["", f"⭐ أقرب وأقوى {word}"] + _level_lines(nearest))
            else:
                lines.extend(["", f"📍 أقرب {word}"] + _level_lines(nearest))
                if strongest:
                    lines.extend(["", f"⭐ أقوى {word}"] + _level_lines(strongest))
        lines.extend([""] + _scenario_lines(result))
        lines.extend([""] + _liquidity_lines(result))
    lines.extend(["", "تنبيه: خريطة مستويات مش إشارات. لا تعتبر أي منطقة نقطة دخول مضمونة. التزم بالوقف وحجم صغير."])
    return "\n".join(lines)


def build_scenario_report(result: dict) -> str:
    lines = _header_lines(result) + [""] + _market_history_lines(result)
    if not result["clear_levels"]["stale"]:
        lines.extend([""] + _scenario_lines(result))
    return "\n".join(lines)


def build_all_zones_report(result: dict) -> str:
    lv = result["clear_levels"]
    lines = _header_lines(result)
    for key, title in (("sell", "🔴 مناطق البيع (من الأقرب)"), ("buy", "🟢 مناطق الشراء (من الأقرب)")):
        lines.extend(["", title])
        if not lv[key]:
            lines.append("مفيش.")
        for p in lv[key]:
            lines.extend(_level_lines(p))
    return "\n".join(lines)


def build_full_entry_report(result: dict) -> str:
    """Complete research inventory: all zones and candidates, not only near/strong picks."""
    lines = [
        f"{ENGINE_NAME} | {SYMBOL} | v{VERSION}",
        f"السعر المرجعي: {fmt_price(result.get('current_price'))} | المصدر: {result.get('price_source')}",
        "مهم: درجات القوة ترتيب أدلة وليست احتمالات نجاح. المناطق الواسعة/المرفوضة ليست أوامر دخول دقيقة."
    ]
    cmap = result.get("research_candidate_map", {})
    inventory = result.get("zone_inventory", {})
    for side, label in (("buy", "شراء"), ("sell", "بيع")):
        lines.extend(["", f"========== فرص {label} =========="])
        data = cmap.get(side, {})
        all_items = data.get("all_discovered_candidates", [])
        lines.append(f"كل المراجع المكتشفة: {len(all_items)} | الصالحة هندسيًا: {data.get('candidate_count', 0)} | المرفوضة هندسيًا: {data.get('invalid_candidate_count', 0)}")
        lines.append("ترتيب الأقرب للسعر:")
        by_distance = sorted(all_items, key=lambda c: (
            float(c.get("distance_atr") if c.get("distance_atr") is not None else 999),
            -float(c.get("setup_strength_score") or c.get("conviction_score") or 0)))
        if not by_distance:
            lines.append("- لا توجد مراجع مكتشفة في بيانات الفريمات الحالية.")
        for i, c in enumerate(by_distance, 1):
            z = c.get("entry_zone") or {}
            lines.append(
                f"{i}) {fmt_price(z.get('low'))}–{fmt_price(z.get('high'))} | مرجع {fmt_price(c.get('entry_reference'))}"
                f" | بعد حافة المنطقة {c.get('distance_atr')} ATR من ATR الفريم المصدر | مرجع الدخول يبعد {c.get('entry_distance_points')} نقطة"
                f" | قوة {c.get('setup_strength_score', c.get('conviction_score'))}"
                f" | {c.get('strength_grade', c.get('research_grade', 'غير مصنف'))}"
                f" | صلاحية هندسية: {'نعم' if c.get('entry_valid') else 'لا'}"
                f" | السبب: {c.get('entry_invalid_reason') or 'لا يوجد رفض هندسي'}"
            )
        lines.append("ترتيب الأقوى إلى الأضعف:")
        by_strength = sorted(all_items, key=lambda c: (
            -float(c.get("setup_strength_score") or c.get("conviction_score") or 0),
            float(c.get("distance_atr") if c.get("distance_atr") is not None else 999)))
        for i, c in enumerate(by_strength, 1):
            lines.append(
                f"{i}) مرجع {fmt_price(c.get('entry_reference'))} | قوة {c.get('setup_strength_score', c.get('conviction_score'))}"
                f" | تقييم المنطقة {c.get('zone_score')} | بعد {c.get('distance_atr')} ATR"
                f" | حالة: {c.get('opportunity_state', 'غير محددة')}"
            )
        zones = inventory.get(side, {}).get("nearest_first", [])
        lines.append(f"كل مناطق العرض/الطلب المستنتجة: {len(zones)}")
        for i, z in enumerate(zones, 1):
            lines.append(
                f"منطقة {i}: {fmt_price(z.get('low'))}–{fmt_price(z.get('high'))}"
                f" | القوة {z.get('score')} | البعد {z.get('distance_atr')} ATR"
                f" | الفريمات {','.join(z.get('timeframes', []))}"
                f" | المصدر {','.join(z.get('zone_types', z.get('sources', [])) if isinstance(z.get('zone_types', z.get('sources', [])), list) else [str(z.get('zone_types', z.get('sources')))])}"
            )
    return "\n".join(lines)


def build_full_scenario_report(result: dict) -> str:
    scenarios = result.get("market_scenarios", {})
    lines = [f"السيناريوهات المستقلة | {SYMBOL} | السعر المرجعي {fmt_price(result.get('current_price'))}"]
    for key, label, pool_key in (("bullish", "السيناريو الصاعد", "nearby_buy_side_liquidity"),
                                 ("bearish", "السيناريو الهابط", "nearby_sell_side_liquidity")):
        item = scenarios.get(key, {})
        lines.extend(["", f"========== {label} =========="])
        lines.append("القراءة: " + str(item.get("reading", "غير متاحة")))
        lines.append("شرط التفعيل: " + str(item.get("activation", "غير محدد")))
        route = item.get("route_in_order", [])
        def route_label(x):
            if not isinstance(x, dict):
                return str(x)
            if x.get("price") is not None:
                tfs = ", ".join(x.get("timeframes", [])) or x.get("timeframe")
                tf = f" ({tfs})" if tfs else ""
                return fmt_price(x.get("price")) + tf
            if x.get("low") is not None and x.get("high") is not None:
                tfs = ", ".join(x.get("timeframes", [])) or x.get("timeframe") or "فريم غير محدد"
                return f"منطقة {fmt_price(x.get('low'))}–{fmt_price(x.get('high'))} ({tfs})"
            return "مستوى غير مكتمل"
        lines.append("المسار بالترتيب: " + (" ← ".join(route_label(x) for x in route) if route else "غير متاح"))
        lines.append("مناطق التفاعل المحتملة:")
        for z in item.get("potential_reaction_zones", []):
            tf_label = ", ".join(z.get("timeframes", [])) or z.get("timeframe") or "فريم غير محدد"
            lines.append(f"- {fmt_price(z.get('low'))}–{fmt_price(z.get('high'))} | {z.get('role', z.get('type', z.get('reason', 'منطقة')))} | {tf_label}")
        lines.append("السيولة المستهدفة داخل السيناريو:")
        for x in item.get(pool_key, []):
            tfs = ", ".join(x.get("timeframes", [])) or x.get("timeframe") or "فريم غير محدد"
            lines.append(f"- {fmt_price(x.get('price'))} | {x.get('type')} | {tfs} | {x.get('reaction_watch', '')}")
        lines.append("مستوى الإبطال: " + str(item.get("invalidation", "غير محدد")))
    neutral = scenarios.get("major_stopping_or_reaction_areas", {}).get("neutral_overlap_clusters", [])
    if neutral:
        lines.extend(["", "========== مناطق التداخل المحايدة =========="])
        for z in neutral:
            lines.append(f"- {fmt_price(z.get('low'))}–{fmt_price(z.get('high'))} | التداخل {fmt_price(z.get('overlap_low'))}–{fmt_price(z.get('overlap_high'))} | {', '.join(z.get('timeframes', []))}")
    lines.extend(["", "========== خريطة السيولة الكاملة =========="])
    for title, key in (("Buy-side liquidity النشطة فوق السعر", "active_buy_side_all_timeframes"),
                       ("Sell-side liquidity النشطة تحت السعر", "active_sell_side_all_timeframes")):
        lines.append(title + ":")
        fallback_key = "buy_side_liquidity" if "Buy-side" in title else "sell_side_liquidity"
        pools = result.get("liquidity", {}).get(key, result.get("liquidity", {}).get(fallback_key, []))
        if not pools:
            lines.append("- لا توجد تجمعات مرصودة.")
        for x in pools:
            lines.append(f"- {fmt_price(x.get('price'))} | {x.get('type')} | {x.get('touches', 0)} لمسات | {x.get('status_relative_to_price')}")
    hidden = result.get("hidden_points", {})
    for title, key, pool_key in (("المستويات المخفية أعلى", "key_levels_above", "liquidity_pools_above"),
                                 ("المستويات المخفية أسفل", "key_levels_below", "liquidity_pools_below")):
        lines.append(title + ":")
        for x in hidden.get(key, []):
            lines.append(f"- {x.get('name')} {fmt_price(x.get('price'))} | {x.get('meaning_ar', '')}")
        for x in hidden.get(pool_key, []):
            lines.append(f"- {fmt_price(x.get('price'))} | {x.get('meaning_ar', '')} | {x.get('timeframe')}")
    context_pools = hidden.get("context_or_crossed_liquidity_pools", [])
    if context_pools:
        lines.append("سيولة تاريخية/متقاطعة (سياق فقط — ليست هدفًا نشطًا):")
        for x in context_pools:
            lines.append(f"- {fmt_price(x.get('price'))} | {x.get('liquidity_role')} | {x.get('timeframe')} | {x.get('status')}")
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
        "source_timezones_by_timeframe": dict(DEFAULT_SOURCE_TIMEZONES),
        "source_timezone_by_timeframe_config": os.getenv("SOURCE_TIMEZONE_BY_TIMEFRAME") or None,
        "candle_timestamp_type": CANDLE_TIMESTAMP_TYPE,
        "live_quote_required": LIVE_QUOTE_REQUIRED,
        "live_quote_max_age_seconds": LIVE_QUOTE_MAX_AGE_SECONDS,
        "max_plan_distance_atr": MAX_PLAN_DISTANCE_ATR,
        "max_monitor_zone_distance_atr": None,
        "monitor_distance_cap_enabled": False,
        "minimum_strong_entry_strength": MIN_STRONG_ENTRY_STRENGTH,
        "minimum_rocket_entry_strength": MIN_ROCKET_ENTRY_STRENGTH,
        "minimum_plan_zone_score": MIN_PLAN_ZONE_SCORE,
        "stop_buffer_atr": STOP_BUFFER_ATR, "near_source_atr": NEAR_SOURCE_ATR,
        "quiet_atr_ratio": QUIET_ATR_RATIO, "rocket_min_aligned_timeframes": ROCKET_MIN_ALIGNED_TFS,
        "timestamp_policy": "epoch or timezone-offset timestamps accepted; naive timestamps require a verified explicit IANA timezone in payload or environment; no timezone is assumed",
        "engine_health_monitor": "enabled",
        "partial_timeframe_policy": "15min reference required; 5min execution precision recommended and required for execution-level publication; other timeframes may be excluded with warnings",
        "plan_policy": "full_zone_inventory_and_all_candidate_audit; discovery_separate_from_execution; all_buy_sell_candidates; strength_first_ranking; conditional_analysis_only; no_auto_execution; standalone_market_scenarios",
        "execution_quality_policy": {"minimum_actual_rr": MIN_EXECUTION_RR,
                                     "maximum_zone_extension_atr": MAX_ENTRY_EXTENSION_ATR,
                                     "grade_A_requires_actual_execution_readiness": True,
                                     "htf_votes_exclude_15min": True,
                                     "htf_votes_exclude_5min": True,
                                     "execution_requires_5min_bos_or_choch": True,
                                     "minimum_supportive_higher_timeframes": 2,
                                     "four_hour_anchor_required": True}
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
