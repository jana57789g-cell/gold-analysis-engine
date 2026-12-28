"""XAU/USD Institutional Market Intelligence — research engine.

This module preserves the original Flask/Vercel interface and candle validation
pipeline while replacing the legacy signal/entry/target logic with descriptive,
non-execution market research.
"""
import os
import math
import json
import logging
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from typing import Any, Dict, List, Optional, Tuple
from flask import Flask, request, jsonify

app = Flask(__name__)
__all__ = ["app"]

VERSION = "9.0.0-research"
ENGINE_NAME = "XAU/USD Institutional Market Intelligence"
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
logger = logging.getLogger("xau_market_intelligence")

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
# Research and market-intelligence modules (descriptive, not trade signals)
# ---------------------------------------------------------------------------

def _complete(candles: List[dict]) -> List[dict]:
    return [c for c in candles if not c.get("is_incomplete", False)]


def _median(values: List[float]) -> Optional[float]:
    values = sorted(v for v in values if math.isfinite(v))
    if not values:
        return None
    n = len(values)
    mid = n // 2
    return values[mid] if n % 2 else (values[mid - 1] + values[mid]) / 2.0


def _range_stats(candles: List[dict]) -> dict:
    if not candles:
        return {"median_range": None, "mean_range": None, "last_range": None,
                "range_expansion": None, "median_body": None}
    ranges = [max(0.0, c["high"] - c["low"]) for c in candles]
    bodies = [abs(c["close"] - c["open"]) for c in candles]
    med = _median(ranges)
    last = ranges[-1]
    return {
        "median_range": round(med, 6) if med is not None else None,
        "mean_range": round(sum(ranges) / len(ranges), 6),
        "last_range": round(last, 6),
        "range_expansion": round(last / med, 3) if med and med > 0 else None,
        "median_body": round(_median(bodies), 6) if bodies else None
    }


def _swing_points(candles: List[dict], left: int = 3, right: int = 3) -> dict:
    highs, lows = [], []
    if len(candles) < left + right + 3:
        return {"highs": highs, "lows": lows}
    for i in range(left, len(candles) - right):
        c = candles[i]
        window = candles[i-left:i+right+1]
        if c["high"] == max(x["high"] for x in window):
            highs.append({"price": c["high"], "datetime": c["datetime"], "index": i})
        if c["low"] == min(x["low"] for x in window):
            lows.append({"price": c["low"], "datetime": c["datetime"], "index": i})
    return {"highs": highs, "lows": lows}


def _cluster_levels(points: List[dict], tolerance: float) -> List[dict]:
    """Group nearby historical swing prices; no claim of visible resting orders."""
    if not points:
        return []
    ordered = sorted(points, key=lambda p: p["price"])
    groups = [[ordered[0]]]
    for point in ordered[1:]:
        center = sum(x["price"] for x in groups[-1]) / len(groups[-1])
        if abs(point["price"] - center) <= tolerance:
            groups[-1].append(point)
        else:
            groups.append([point])
    result = []
    for group in groups:
        prices = [x["price"] for x in group]
        result.append({
            "price": round(sum(prices) / len(prices), 5),
            "observations": len(group),
            "first_seen": group[0]["datetime"],
            "last_seen": group[-1]["datetime"],
            "interpretation": "historical_swing_price_cluster_not_order_book_data"
        })
    return sorted(result, key=lambda x: (-x["observations"], x["price"]))


def _structure_state(candles: List[dict]) -> dict:
    swings = _swing_points(candles)
    highs, lows = swings["highs"], swings["lows"]
    state = "INSUFFICIENT_SWING_HISTORY"
    if len(highs) >= 2 and len(lows) >= 2:
        hh = highs[-1]["price"] > highs[-2]["price"]
        hl = lows[-1]["price"] > lows[-2]["price"]
        lh = highs[-1]["price"] < highs[-2]["price"]
        ll = lows[-1]["price"] < lows[-2]["price"]
        if hh and hl:
            state = "SEQUENCE_OF_HIGHER_SWINGS"
        elif lh and ll:
            state = "SEQUENCE_OF_LOWER_SWINGS"
        elif hh and ll:
            state = "EXPANDING_OR_TRANSITIONAL_STRUCTURE"
        else:
            state = "MIXED_OR_RANGE_STRUCTURE"
    last = candles[-1] if candles else None
    recent_high = max((x["price"] for x in highs[-5:]), default=None)
    recent_low = min((x["price"] for x in lows[-5:]), default=None)
    return {
        "state": state,
        "recent_swing_high": round(recent_high, 5) if recent_high is not None else None,
        "recent_swing_low": round(recent_low, 5) if recent_low is not None else None,
        "latest_close": round(last["close"], 5) if last else None,
        "swing_high_count": len(highs),
        "swing_low_count": len(lows),
        "method_note": "Confirmed pivots use candles to the right; current-edge pivots are not assumed."
    }


def _rejection_observations(candles: List[dict], median_range: Optional[float]) -> List[dict]:
    """Describe completed-candle rejection signatures without predicting outcomes."""
    if not candles or not median_range or median_range <= 0:
        return []
    observations = []
    for c in candles[-20:]:
        span = c["high"] - c["low"]
        if span <= 0:
            continue
        upper_wick = c["high"] - max(c["open"], c["close"])
        lower_wick = min(c["open"], c["close"]) - c["low"]
        body = abs(c["close"] - c["open"])
        expansion = span / median_range
        if expansion >= 1.5 and max(upper_wick, lower_wick) / span >= 0.45:
            side = "UPPER_PRICE_REJECTION" if upper_wick > lower_wick else "LOWER_PRICE_REJECTION"
            observations.append({
                "datetime": c["datetime"], "type": side,
                "range_vs_median": round(expansion, 3),
                "wick_to_range": round(max(upper_wick, lower_wick) / span, 3),
                "body_to_range": round(body / span, 3),
                "interpretation": "single_candle_rejection_observation_not_confirmation"
            })
    return observations[-8:]


def _timeframe_research(candles: List[dict], timeframe: str) -> dict:
    candles = _complete(candles)
    stats = _range_stats(candles)
    structure = _structure_state(candles)
    median_range = stats["median_range"]
    tolerance = max((median_range or 0) * 0.35, 0.00001)
    swings = _swing_points(candles)
    all_points = swings["highs"] + swings["lows"]
    high_clusters = _cluster_levels(swings["highs"], tolerance)
    low_clusters = _cluster_levels(swings["lows"], tolerance)
    return {
        "timeframe": timeframe,
        "observations": len(candles),
        "latest_completed_candle": candles[-1]["datetime"] if candles else None,
        "structure": structure,
        "range_statistics": stats,
        "historical_high_price_clusters": high_clusters[:8],
        "historical_low_price_clusters": low_clusters[:8],
        "rejection_observations": _rejection_observations(candles, median_range),
        "volume_data": {
            "available": bool(candles) and all(c.get("volume") is not None for c in candles[-20:]),
            "source": "provided_candle_volume_only",
            "warning": "Spot XAU/USD candle volume is source-specific and is not global centralized traded volume."
        },
        "microstructure_limitations": [
            "No centralized spot-gold order book is available in this payload.",
            "Liquidity clusters are inferred from historical swing repetition, not observed resting orders.",
            "Institutional participation cannot be identified directly from OHLC candles."
        ]
    }


def _cross_timeframe_context(per_tf: dict) -> dict:
    states = {tf: data["structure"]["state"] for tf, data in per_tf.items()}
    directional = [s for s in states.values()
                   if s in {"SEQUENCE_OF_HIGHER_SWINGS", "SEQUENCE_OF_LOWER_SWINGS"}]
    higher = directional.count("SEQUENCE_OF_HIGHER_SWINGS")
    lower = directional.count("SEQUENCE_OF_LOWER_SWINGS")
    if higher > lower:
        summary = "MORE_TIMEFRAMES_SHOW_HIGHER_SWING_SEQUENCES"
    elif lower > higher:
        summary = "MORE_TIMEFRAMES_SHOW_LOWER_SWING_SEQUENCES"
    elif directional:
        summary = "MIXED_DIRECTIONAL_EVIDENCE"
    else:
        summary = "NO_CLEAR_DIRECTIONAL_ALIGNMENT"
    return {
        "summary": summary,
        "timeframe_states": states,
        "aligned_timeframe_count": max(higher, lower),
        "interpretation": "Descriptive multi-timeframe context; not a trade direction."
    }


def _scenario_research(per_tf: dict, current_price: Optional[float]) -> dict:
    scenarios = []
    for tf in ("4h", "1day", "1week", "1month"):
        data = per_tf.get(tf)
        if not data:
            continue
        structure = data["structure"]
        hi, lo = structure["recent_swing_high"], structure["recent_swing_low"]
        if hi is not None:
            scenarios.append({
                "timeframe": tf, "reference_level": hi,
                "condition_to_observe": "Observe whether price accepts above or rejects below this historical swing reference.",
                "invalidation_observation": "A sustained move away from the reference makes the immediate interaction less relevant.",
                "scenario_type": "UPPER_REFERENCE_INTERACTION"
            })
        if lo is not None:
            scenarios.append({
                "timeframe": tf, "reference_level": lo,
                "condition_to_observe": "Observe whether price accepts below or rejects above this historical swing reference.",
                "invalidation_observation": "A sustained move away from the reference makes the immediate interaction less relevant.",
                "scenario_type": "LOWER_REFERENCE_INTERACTION"
            })
    return {
        "current_reference_price": round(current_price, 5) if current_price is not None else None,
        "observations": scenarios,
        "policy": "Conditional research scenarios only; no forecasts, entries, stops, targets, or orders."
    }



def _detect_reversal_research_zones(candles: List[dict], timeframe: str,
                                    current_price: Optional[float]) -> List[dict]:
    """Find historical reaction candidates for research; never emits trade instructions."""
    data = _complete(candles)
    if len(data) < 20:
        return []

    ranges = [max(0.0, c["high"] - c["low"]) for c in data]
    base_range = _median(ranges[-50:]) or 0.0
    if base_range <= 0:
        return []

    swings = _swing_points(data, 3, 3)
    candidates = []

    def add_zone(low, high, origin_index, kind, evidence, raw_strength):
        if high <= low or origin_index < 0 or origin_index >= len(data):
            return
        candidates.append({
            "timeframe": timeframe,
            "lower_bound": round(float(low), 5),
            "upper_bound": round(float(high), 5),
            "midpoint": round((float(low) + float(high)) / 2.0, 5),
            "historical_origin_time": data[origin_index]["datetime"],
            "classification": kind,
            "evidence": list(dict.fromkeys(evidence)),
            "research_strength_score": round(max(0.0, min(100.0, raw_strength)), 1),
            "tests": 0,
            "freshness": "UNTESTED_STATUS_NOT_ESTABLISHED",
            "current_relation": (
                "BELOW_REFERENCE_PRICE" if current_price is not None and high < current_price
                else "ABOVE_REFERENCE_PRICE" if current_price is not None and low > current_price
                else "OVERLAPS_REFERENCE_PRICE" if current_price is not None
                else "REFERENCE_PRICE_UNAVAILABLE"
            ),
            "status_note": "Historical research candidate; not a confirmed reversal and not an order."
        })

    # Confirmed swing reactions: pivots are only known after right-side candles exist.
    for p in swings["lows"][-20:]:
        i = p["index"]
        forward = data[i+1:min(i+5, len(data))]
        if not forward:
            continue
        rebound = max(c["high"] for c in forward) - p["price"]
        if rebound >= 1.25 * base_range:
            candle = data[i]
            add_zone(candle["low"], min(candle["open"], candle["close"]),
                     i, "LOWER_PRICE_REACTION_CANDIDATE",
                     ["confirmed_swing_low", "subsequent_upward_displacement"],
                     45 + min(25, 10 * rebound / base_range))

    for p in swings["highs"][-20:]:
        i = p["index"]
        forward = data[i+1:min(i+5, len(data))]
        if not forward:
            continue
        decline = p["price"] - min(c["low"] for c in forward)
        if decline >= 1.25 * base_range:
            candle = data[i]
            add_zone(max(candle["open"], candle["close"]), candle["high"],
                     i, "UPPER_PRICE_REACTION_CANDIDATE",
                     ["confirmed_swing_high", "subsequent_downward_displacement"],
                     45 + min(25, 10 * decline / base_range))

    # Displacement-origin candidates (OB-like context, not automatic OB validation).
    for i in range(2, len(data) - 1):
        c = data[i]
        span = c["high"] - c["low"]
        body = abs(c["close"] - c["open"])
        if span < 1.7 * base_range or body / max(span, 1e-12) < 0.65:
            continue
        if c["close"] > c["open"] and data[i-1]["close"] < data[i-1]["open"]:
            origin = data[i-1]
            add_zone(origin["low"], origin["high"], i-1,
                     "BULLISH_DISPLACEMENT_ORIGIN_CANDIDATE",
                     ["opposing_origin_candle", "large_range_displacement", "strong_body"],
                     50 + min(20, 8 * span / base_range))
        elif c["close"] < c["open"] and data[i-1]["close"] > data[i-1]["open"]:
            origin = data[i-1]
            add_zone(origin["low"], origin["high"], i-1,
                     "BEARISH_DISPLACEMENT_ORIGIN_CANDIDATE",
                     ["opposing_origin_candle", "large_range_displacement", "strong_body"],
                     50 + min(20, 8 * span / base_range))

    # Three-candle imbalance candidates. A gap alone is weak evidence.
    for i in range(2, len(data)):
        left, right = data[i-2], data[i]
        if right["low"] > left["high"]:
            gap = right["low"] - left["high"]
            if gap >= 0.15 * base_range:
                add_zone(left["high"], right["low"], i-1,
                         "UPWARD_IMBALANCE_CANDIDATE",
                         ["three_candle_imbalance"], 35 + min(15, 10 * gap / base_range))
        if right["high"] < left["low"]:
            gap = left["low"] - right["high"]
            if gap >= 0.15 * base_range:
                add_zone(right["high"], left["low"], i-1,
                         "DOWNWARD_IMBALANCE_CANDIDATE",
                         ["three_candle_imbalance"], 35 + min(15, 10 * gap / base_range))

    # Merge overlapping/near-identical candidates while retaining all evidence.
    candidates.sort(key=lambda z: (z["lower_bound"], z["upper_bound"]))
    merged = []
    merge_tolerance = max(base_range * 0.12, 0.00001)
    for zone in candidates:
        match = None
        for existing in reversed(merged[-12:]):
            overlap = min(existing["upper_bound"], zone["upper_bound"]) - max(
                existing["lower_bound"], zone["lower_bound"])
            close = abs(existing["midpoint"] - zone["midpoint"]) <= merge_tolerance
            if overlap >= 0 or close:
                match = existing
                break
        if match is None:
            merged.append(zone)
        else:
            match["lower_bound"] = round(min(match["lower_bound"], zone["lower_bound"]), 5)
            match["upper_bound"] = round(max(match["upper_bound"], zone["upper_bound"]), 5)
            match["midpoint"] = round((match["lower_bound"] + match["upper_bound"]) / 2, 5)
            match["evidence"] = list(dict.fromkeys(match["evidence"] + zone["evidence"]))
            match["research_strength_score"] = round(min(
                100.0, max(match["research_strength_score"], zone["research_strength_score"])
                + 3.0 * max(0, len(match["evidence"]) - 1)), 1)
            match["classification"] = "MERGED_MULTI_EVIDENCE_RESEARCH_ZONE"
            match["historical_origin_time"] = min(
                match["historical_origin_time"], zone["historical_origin_time"])

    merged.sort(key=lambda z: (-z["research_strength_score"], z["lower_bound"]))
    return merged[:30]


def _build_reversal_zone_map(frames: Dict[str, List[dict]],
                             current_price: Optional[float]) -> dict:
    zones = []
    for tf in ("15min", "1h", "4h", "1day", "1week", "1month"):
        if tf not in frames:
            continue
        zones.extend(_detect_reversal_research_zones(frames[tf], tf, current_price))
    zones.sort(key=lambda z: (-z["research_strength_score"], z["timeframe"], z["lower_bound"]))
    return {
        "status": "RESEARCH_CANDIDATES_DETECTED" if zones else "INSUFFICIENT_EVIDENCE",
        "total_candidates": len(zones),
        "zones": zones,
        "methodology": [
            "Confirmed swing reactions",
            "Displacement-origin candle candidates",
            "Three-candle imbalance candidates",
            "Overlap and near-duplicate consolidation",
            "Evidence and timeframe provenance retained"
        ],
        "limitations": [
            "A detected zone is a historical price-behavior candidate, not a guaranteed reversal.",
            "The score is a heuristic evidence score, not a probability of success.",
            "No order-book, institutional-flow, or hidden-order data is inferred as directly observed.",
            "No entry, pending order, stop-loss, take-profit, or execution instruction is produced."
        ]
    }


def analyze_market_research(frames: Dict[str, List[dict]], quality: dict,
                            live_quote: dict, news_events: Optional[List[dict]] = None) -> dict:
    per_tf = {}
    for tf in TIMEFRAMES:
        if len(frames.get(tf, [])) >= 5:
            per_tf[tf] = _timeframe_research(frames[tf], tf)

    primary = frames.get("15min", [])
    current_price = live_quote.get("price") if live_quote.get("valid") else (
        primary[-1]["close"] if primary else None
    )
    quote_source = "VALIDATED_LIVE_QUOTE" if live_quote.get("valid") else (
        "LAST_COMPLETED_15MIN_CLOSE" if primary else "UNAVAILABLE"
    )
    return {
        "engine": ENGINE_NAME,
        "version": VERSION,
        "symbol": SYMBOL,
        "analysis_mode": "RESEARCH_ONLY",
        "execution_enabled": False,
        "current_reference": {
            "price": round(current_price, 5) if current_price is not None else None,
            "source": quote_source,
            "live_quote": live_quote
        },
        "data_validation": quality,
        "multi_timeframe_context": _cross_timeframe_context(per_tf),
        "timeframe_research": per_tf,
        "reversal_research": _build_reversal_zone_map(frames, current_price),
        "liquidity_research": {
            "method": "repeated_historical_swing_price_clusters",
            "limitations": [
                "This is not an order-book liquidity map.",
                "No claim is made that resting stop orders or institutional orders are visible.",
                "Cluster strength reflects repeated historical price observations only."
            ],
            "clusters_by_timeframe": {
                tf: {
                    "upper_price_clusters": data["historical_high_price_clusters"],
                    "lower_price_clusters": data["historical_low_price_clusters"]
                } for tf, data in per_tf.items()
            }
        },
        "scenario_research": _scenario_research(per_tf, current_price),
        "news_context": {
            "provided_event_count": len(news_events or []),
            "events": (news_events or [])[:30],
            "status": "No external news retrieval is performed by this endpoint."
        },
        "market_relationships": {
            "status": "NOT_PROVIDED",
            "required_external_series": ["DXY", "US Treasury yields", "silver", "equity indices", "volatility measures"],
            "policy": "No correlation or macro conclusion is fabricated when external series are absent."
        },
        "historical_validation": {
            "status": "NOT_RUN",
            "requirements": ["point-in-time data", "walk-forward evaluation", "out-of-sample testing",
                            "spread and transaction-cost assumptions where available"],
            "look_ahead_bias_policy": "Do not use future candles to classify a past observation."
        },
        "transparency": {
            "evidence_is_descriptive": True,
            "institutional_flow_directly_observed": False,
            "hidden_orders_directly_observed": False,
            "automatic_parameter_learning": False,
            "no_trade_instruction": True
        }
    }


def _research_report(result: dict) -> str:
    lines = [
        "XAU/USD | INSTITUTIONAL MARKET INTELLIGENCE",
        f"Version: {VERSION}",
        "MODE: RESEARCH ONLY — NO TRADE EXECUTION OR TRADE INSTRUCTIONS",
        "",
        "REFERENCE",
        f"Price: {result['current_reference']['price']}",
        f"Source: {result['current_reference']['source']}",
        "",
        "MULTI-TIMEFRAME CONTEXT",
        result["multi_timeframe_context"]["summary"]
    ]
    reversal = result.get("reversal_research", {})
    lines.extend(["", "REVERSAL RESEARCH ZONES",
                  f"Candidates: {reversal.get('total_candidates', 0)}"])
    for zone in reversal.get("zones", [])[:12]:
        lines.append(
            f"{zone['timeframe']} | {zone['classification']} | "
            f"{zone['lower_bound']} - {zone['upper_bound']} | "
            f"evidence score {zone['research_strength_score']}"
        )
    for tf, data in result["timeframe_research"].items():
        lines.extend([
            "", f"[{tf}]",
            f"Structure: {data['structure']['state']}",
            f"Latest candle: {data['latest_completed_candle']}",
            f"Median range: {data['range_statistics']['median_range']}",
            f"High clusters: {len(data['historical_high_price_clusters'])}",
            f"Low clusters: {len(data['historical_low_price_clusters'])}",
            f"Rejection observations: {len(data['rejection_observations'])}"
        ])
    lines.extend(["", "LIMITATIONS",
                  "Swing clusters are inferred from candles, not observed order-book liquidity.",
                  "No institutional orders, hidden orders, or global spot volume are directly visible.",
                  "No entries, stops, targets, or pending orders are generated."])
    return "\\n".join(lines)


# ---------------------------------------------------------------------------
# Flask API — same public routes and JSON request contract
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
        "api_routes": ["/", "/analyze"],
        "analysis_modules": [
            "multi_timeframe_structure", "historical_swing_clusters",
            "statistical_range_regime", "price_rejection_observations",
            "scenario_research", "data_integrity", "transparency"
        ],
        "execution_enabled": False,
        "news_fetching": False,
        "external_market_correlations": "requires_external_series_in_payload"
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
            return jsonify({
                "engine": ENGINE_NAME, "version": VERSION,
                "analysis_mode": "RESEARCH_ONLY",
                "decision": "DATA_INVALID",
                "data_validation": quality,
                "message": "Research stopped because primary candle data failed validation. No timestamps or candles were fabricated."
            }), 422

        # Only news items already present in the submitted payload are summarized.
        raw_news = payload.get("news_events", []) if isinstance(payload, dict) else []
        if not isinstance(raw_news, list):
            raw_news = []
        news_events = []
        for item in raw_news[:30]:
            if isinstance(item, dict):
                news_events.append({
                    "title": str(item.get("title", ""))[:300],
                    "currency": str(item.get("currency", ""))[:20],
                    "impact": str(item.get("impact", ""))[:40],
                    "timestamp": str(item.get("timestamp", item.get("datetime", "")))[:80],
                    "source": str(item.get("source", ""))[:120]
                })

        result = analyze_market_research(frames, quality, live_quote, news_events)
        result["telegram_report"] = _research_report(result)
        result["telegram_report_parts"] = [
            result["telegram_report"][i:i+3500]
            for i in range(0, len(result["telegram_report"]), 3500)
        ]
        return jsonify(result), 200
    except Exception as exc:
        logger.exception("Unhandled research error")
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
