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
MAX_PLAN_DISTANCE_ATR = float(os.getenv("MAX_PLAN_DISTANCE_ATR", "3.0"))
MIN_PLAN_ZONE_SCORE = float(os.getenv("MIN_PLAN_ZONE_SCORE", "55"))
MAX_MONITOR_ZONE_DISTANCE_ATR = float(os.getenv("MAX_MONITOR_ZONE_DISTANCE_ATR", "35"))
MIN_STRONG_ENTRY_STRENGTH = float(os.getenv("MIN_STRONG_ENTRY_STRENGTH", "60"))
MIN_ROCKET_ENTRY_STRENGTH = float(os.getenv("MIN_ROCKET_ENTRY_STRENGTH", "72"))
if MAX_PLAN_DISTANCE_ATR <= 0:
    raise ValueError("MAX_PLAN_DISTANCE_ATR must be positive")
if not 0 <= MIN_PLAN_ZONE_SCORE <= 100:
    raise ValueError("MIN_PLAN_ZONE_SCORE must be between 0 and 100")
if MAX_MONITOR_ZONE_DISTANCE_ATR <= MAX_PLAN_DISTANCE_ATR:
    raise ValueError("MAX_MONITOR_ZONE_DISTANCE_ATR must exceed MAX_PLAN_DISTANCE_ATR")
if not 0 <= MIN_STRONG_ENTRY_STRENGTH <= 100 or not 0 <= MIN_ROCKET_ENTRY_STRENGTH <= 100:
    raise ValueError("entry strength thresholds must be between 0 and 100")

# v9.6 realistic precision settings (all overridable by env)
STOP_BUFFER_ATR = float(os.getenv("STOP_BUFFER_ATR", "0.28"))         # liquidity-aware structural buffer for gold volatility
NEAR_SOURCE_ATR = float(os.getenv("NEAR_SOURCE_ATR", "3.0"))          # "near" = within N ATR of the zone's own timeframe
MAX_RELIABLE_RR = float(os.getenv("MAX_RELIABLE_RR", "8.5"))          # allow strong structural targets up to 8.5R
INTERMEDIATE_TP_RR_THRESHOLD = float(os.getenv("INTERMEDIATE_TP_RR_THRESHOLD", "2.0"))  # v9.5: never skip realistic nearby targets
INTERMEDIATE_LEVEL_SCORE = int(os.getenv("INTERMEDIATE_LEVEL_SCORE", "15"))             # v9.5: include real 15m/1h barriers
QUIET_ATR_RATIO = float(os.getenv("QUIET_ATR_RATIO", "0.08"))         # ATR15m / ATR4h below this = dead market
ROCKET_MIN_ALIGNED_TFS = int(os.getenv("ROCKET_MIN_ALIGNED_TFS", "3"))
NEWS_WINDOW_MINUTES = int(os.getenv("NEWS_WINDOW_MINUTES", "30"))
SESSION_START_UTC = float(os.getenv("SESSION_START_UTC", "7"))        # London open
SESSION_END_UTC = float(os.getenv("SESSION_END_UTC", "21"))           # New York close
MAX_NEAR_PER_SIDE = int(os.getenv("MAX_NEAR_PER_SIDE", "4"))
ANOMALY_RANGE_MULT = float(os.getenv("ANOMALY_RANGE_MULT", "6"))     # last 15m candle vs median range of previous 50
CONTRADICTION_VOTES_FRESH_BREAK = os.getenv("CONTRADICTION_VOTES_FRESH_BREAK", "1") == "1"

# v9.6 quality, ATR-based conflict resolution, and strict structural target settings
CONFLICT_GAP_ATR = float(os.getenv("CONFLICT_GAP_ATR", "0.75"))        # x ATR15m: BUY/SELL closer than this = conflict zone
CONFLICT_GAP_ATR_1H = float(os.getenv("CONFLICT_GAP_ATR_1H", "0.25"))  # x ATR1h: cross-side conflict floor
CONFLICT_RESOLVE_MARGIN = float(os.getenv("CONFLICT_RESOLVE_MARGIN", "10.0"))
DUPLICATE_GAP_ATR = float(os.getenv("DUPLICATE_GAP_ATR", "0.30"))     # x ATR1h: same-side cluster independence gap
DUPLICATE_GAP_ATR_15M = float(os.getenv("DUPLICATE_GAP_ATR_15M", "0.55"))  # x ATR15m: minimum same-side edge spacing
DUPLICATE_GAP_MIN = float(os.getenv("DUPLICATE_GAP_MIN", "1.5"))      # spread/sanity floor only (ATR dominates)
LEVEL_CLUSTER_ATR = float(os.getenv("LEVEL_CLUSTER_ATR", "0.35"))     # x ATR1h: tighter S/R clustering
MIN_TARGET_RR = float(os.getenv("MIN_TARGET_RR", "1.05"))             # minimum RR for qualification
MIN_TARGET_ATR_15M = float(os.getenv("MIN_TARGET_ATR_15M", "0.85"))   # minimum distance (x ATR15m) for normal structural targets
MIN_TARGET_ATR_1H = float(os.getenv("MIN_TARGET_ATR_1H", "0.30"))     # minimum distance (x ATR1h) for normal structural targets
MIN_TARGET_STEP_ATR_15M = float(os.getenv("MIN_TARGET_STEP_ATR_15M", "0.60"))  # minimum gap between consecutive TPs
MIN_TARGET_LEVEL_STRENGTH = int(os.getenv("MIN_TARGET_LEVEL_STRENGTH", "22"))  # ignore weak noise swings as TPs
ALLOW_SYNTHETIC_TARGETS = os.getenv("ALLOW_SYNTHETIC_TARGETS", "0") == "1"     # NEVER invent ATR targets by default
ALLOW_PROJECTED_ZONES = os.getenv("ALLOW_PROJECTED_ZONES", "0") == "1"         # NEVER invent fake reversal zones by default
MAX_PENDING_DISTANCE_ATR = float(os.getenv("MAX_PENDING_DISTANCE_ATR", "16.0"))  # x zone's OWN timeframe ATR
MAX_MONITOR_SOURCE_ATR = float(os.getenv("MAX_MONITOR_SOURCE_ATR", "24.0"))      # keep real HTF levels visible
MAX_ZONE_AGE_CANDLES = int(os.getenv("MAX_ZONE_AGE_CANDLES", "280"))  # v9.5: use full loaded candle history
MAX_ZONE_TESTS = int(os.getenv("MAX_ZONE_TESTS", "3"))                # v9.5: keep double/triple-tested strong S/R floors/ceilings
MIN_REFINED_POCKET_ATR = float(os.getenv("MIN_REFINED_POCKET_ATR", "0.25"))  # block microscopic refined slivers
MIN_REFINED_POCKET_SPREAD_MULT = float(os.getenv("MIN_REFINED_POCKET_SPREAD_MULT", "3.0"))
MIN_REVERSAL_DISPLAY_SCORE = float(os.getenv("MIN_REVERSAL_DISPLAY_SCORE", "25.0"))  # v9.5: never hide genuine nearby reaction zones
LIQUIDITY_STOP_PROTECT_ATR = float(os.getenv("LIQUIDITY_STOP_PROTECT_ATR", "0.45"))
FVG_FRESH_MAX_FILL_RATIO = float(os.getenv("FVG_FRESH_MAX_FILL_RATIO", "0.55"))
MAX_SCORE_CAP = float(os.getenv("MAX_SCORE_CAP", "97.0"))


def compress_evidence_score(score: float) -> float:
    """Smooth compression above 80 so distinct setups never all saturate blindly at 100/100."""
    val = float(score or 0.0)
    if val > 80.0:
        val = 80.0 + (val - 80.0) * 0.42
    return round(max(0.0, min(MAX_SCORE_CAP, val)), 1)
MAX_ZONE_WIDTH_ATR = float(os.getenv("MAX_ZONE_WIDTH_ATR", "2.2"))    # v9.5: keep strong volatile gold reversal candles
MAX_BROKEN_TOLERANCE_ATR = float(os.getenv("MAX_BROKEN_TOLERANCE_ATR", "0.18"))  # decisive close past edge required to break zone
MIN_DISPLACEMENT_BODY_ATR = float(os.getenv("MIN_DISPLACEMENT_BODY_ATR", "0.72"))  # v9.5: catch real bounce/rejection origins
MIN_DISPLACEMENT_NET_ATR = float(os.getenv("MIN_DISPLACEMENT_NET_ATR", "1.10"))    # v9.5: realistic departure threshold
MIN_DEPARTURE_ATR = float(os.getenv("MIN_DEPARTURE_ATR", "0.35"))      # price clears zone cleanly before counting retest
STRUCTURE_FLIP_LOOKBACK = int(os.getenv("STRUCTURE_FLIP_LOOKBACK", "120"))
MAX_FLIP_ANCHORS = int(os.getenv("MAX_FLIP_ANCHORS", "3"))            # cap flip anchors so old swings never outvote OB/FVG
MAX_HTF_POOLS = int(os.getenv("MAX_HTF_POOLS", "120"))
STRONG_LEVEL_SCORE = int(os.getenv("STRONG_LEVEL_SCORE", "42"))       # v9.5: balanced strong level threshold
CONFIRMATION_LOOKBACK_BARS = int(os.getenv("CONFIRMATION_LOOKBACK_BARS", "8"))  # reaction window for touch -> sweep -> CHoCH/MSS
REQUIRE_HTF_FOR_QUALIFIED = os.getenv("REQUIRE_HTF_FOR_QUALIFIED", "0") == "1"  # v9.5: allow real 15m intraday setups
# Pending Limit Reversal Mode (no live confirmation wait required)
PENDING_LIMIT_MODE = os.getenv("PENDING_LIMIT_MODE", "1") == "1"
DEFAULT_SPREAD_USD = float(os.getenv("DEFAULT_SPREAD_USD", "0.35"))
DEFAULT_SLIPPAGE_USD = float(os.getenv("DEFAULT_SLIPPAGE_USD", "0.05"))
ULTRA_MIN_SCORE = float(os.getenv("ULTRA_MIN_SCORE", "66.0"))
HIGH_LIMIT_MIN_SCORE = float(os.getenv("HIGH_LIMIT_MIN_SCORE", "48.0"))
ULTRA_MAX_ZONE_WIDTH_ATR = float(os.getenv("ULTRA_MAX_ZONE_WIDTH_ATR", "1.50"))
ULTRA_MIN_NET_RR = float(os.getenv("ULTRA_MIN_NET_RR", "1.10"))
ULTRA_MAX_NET_RR = float(os.getenv("ULTRA_MAX_NET_RR", "8.00"))
ULTRA_REQUIRE_VIRGIN = os.getenv("ULTRA_REQUIRE_VIRGIN", "0") == "1"
ULTRA_REQUIRE_HTF = os.getenv("ULTRA_REQUIRE_HTF", "0") == "1"
MAX_LADDER_PER_SIDE = int(os.getenv("MAX_LADDER_PER_SIDE", "6"))
HIGH_IMPACT_NEWS_WINDOW_MIN = int(os.getenv("HIGH_IMPACT_NEWS_WINDOW_MIN", "45"))
MED_IMPACT_NEWS_WINDOW_MIN = int(os.getenv("MED_IMPACT_NEWS_WINDOW_MIN", "20"))
STRIP_EXECUTION_FIELDS = os.getenv("STRIP_EXECUTION_FIELDS", "0").strip().lower() in {"1", "true", "yes"}
SWING_TARGET_TIMEFRAMES = ("15min", "1h", "4h")
if MAX_ZONE_AGE_CANDLES < 10:
    raise ValueError("MAX_ZONE_AGE_CANDLES must be at least 10")
if MAX_ZONE_TESTS < 0:
    raise ValueError("MAX_ZONE_TESTS must be non-negative")
if MAX_ZONE_WIDTH_ATR <= 0:
    raise ValueError("MAX_ZONE_WIDTH_ATR must be positive")
if MIN_DISPLACEMENT_BODY_ATR <= 0 or MIN_DISPLACEMENT_NET_ATR <= 0 or MIN_DEPARTURE_ATR < 0:
    raise ValueError("displacement/departure ATR thresholds must be valid positive numbers")
if CONFLICT_RESOLVE_MARGIN < 0:
    raise ValueError("CONFLICT_RESOLVE_MARGIN must be non-negative")
if not 0 <= STRONG_LEVEL_SCORE <= 100:
    raise ValueError("STRONG_LEVEL_SCORE must be between 0 and 100")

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


def _month_after(dt: datetime, source_timezone: Optional[str] = None) -> datetime:
    import calendar
    local_dt = dt
    tz = None
    if source_timezone:
        try:
            tz = ZoneInfo(source_timezone)
            local_dt = dt.astimezone(tz)
        except ZoneInfoNotFoundError:
            tz = None
    year = local_dt.year + (1 if local_dt.month == 12 else 0)
    month = 1 if local_dt.month == 12 else local_dt.month + 1
    day = min(local_dt.day, calendar.monthrange(year, month)[1])
    next_local = local_dt.replace(year=year, month=month, day=day)
    return next_local.astimezone(timezone.utc) if tz is not None else next_local


def candle_end_time(candle_dt: datetime, timeframe: str,
                    source_timezone: Optional[str] = None) -> datetime:
    if CANDLE_TIMESTAMP_TYPE == "close":
        return candle_dt
    if timeframe == "1month":
        return _month_after(candle_dt, source_timezone)
    from datetime import timedelta
    return candle_dt + timedelta(seconds=TF_SECONDS[timeframe])


def _looks_like_quote_dict(obj: Any) -> bool:
    if not isinstance(obj, dict):
        return False
    has_price = any(obj.get(k) is not None for k in ("price", "value", "close"))
    has_time = any(obj.get(k) is not None for k in ("timestamp", "datetime", "time", "updated_at"))
    if not (has_price and has_time):
        return False
    sym = obj.get("symbol", obj.get("ticker", obj.get("pair")))
    if isinstance(sym, str) and sym.strip():
        norm = sym.upper().replace("/", "").replace("-", "").replace("_", "")
        if "XAU" not in norm and "GOLD" not in norm:
            return False
    return True


def extract_live_quote(payload: Any, now: Optional[datetime] = None,
                       fallback_timezone: Optional[str] = None) -> dict:
    now = now or datetime.now(timezone.utc)
    if fallback_timezone is None:
        fallback_timezone = os.getenv("SOURCE_TIMEZONE", "").strip() or None
    candidates = []
    quote_keys = {"live_quote", "quote", "current_quote", "realtime_quote"}

    # Prefer explicit top-level quote fields first
    if isinstance(payload, dict):
        for key in ("live_quote", "current_quote", "realtime_quote", "quote"):
            if key in payload:
                val = payload[key]
                item = val[0] if isinstance(val, list) and val else val
                if _looks_like_quote_dict(item):
                    candidates.append(item)
        if not candidates and "live_price" in payload:
            item = {
                "price": payload.get("live_price"),
                "timestamp": payload.get("live_price_timestamp")
            }
            if _looks_like_quote_dict(item):
                candidates.append(item)

    if not candidates:
        def walk(obj: Any, depth: int = 0) -> None:
            if depth > 6:
                return
            if isinstance(obj, list):
                for item in obj[:10]:
                    walk(item, depth + 1)
            elif isinstance(obj, dict):
                for key, value in obj.items():
                    if str(key).lower() in quote_keys:
                        item = value[0] if isinstance(value, list) and value else value
                        if _looks_like_quote_dict(item):
                            candidates.append(item)
                    elif isinstance(value, (dict, list)):
                        walk(value, depth + 1)

        walk(payload)

    if not candidates:
        return {"valid": False, "price": None, "timestamp": None,
                "age_seconds": None, "reason": "LIVE_QUOTE_MISSING"}

    raw = candidates[0]
    raw_price = raw.get("price", raw.get("value", raw.get("close")))
    raw_time = raw.get("timestamp", raw.get("datetime", raw.get("time", raw.get("updated_at"))))
    try:
        price = number(raw_price, "live_quote_price")
        if price <= 0:
            raise ValueError("non_positive_live_quote_price")
        quote_dt = parse_time(raw_time, fallback_timezone)
        age = (now - quote_dt).total_seconds()
        if age < -FUTURE_TOLERANCE_SECONDS:
            return {"valid": False, "price": price, "timestamp": quote_dt.isoformat(),
                    "age_seconds": round(age, 1), "reason": "LIVE_QUOTE_TIMESTAMP_IN_FUTURE"}
        if age > LIVE_QUOTE_MAX_AGE_SECONDS:
            return {"valid": False, "price": price, "timestamp": quote_dt.isoformat(),
                    "age_seconds": round(age, 1), "reason": "LIVE_QUOTE_STALE"}
        quote_out = {"valid": True, "price": price, "timestamp": quote_dt.isoformat(),
                     "age_seconds": round(max(0.0, age), 1), "reason": None}
        raw_spread = raw.get("spread")
        if raw_spread is not None:
            try:
                sp_val = number(raw_spread, "live_quote_spread")
                if 0.0 <= sp_val <= 10.0:
                    quote_out["spread"] = round(sp_val, 5)
            except ValueError:
                pass
        return quote_out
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
                end_dt = candle_end_time(dt, tf, source_timezone)
                time_incomplete = end_dt.timestamp() > now_ts + FUTURE_TOLERANCE_SECONDS
                parsed.append({
                    "datetime": dt.isoformat(), "_ts": dt.timestamp(), "_source_tz": source_timezone,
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
            end_dt = candle_end_time(latest_dt, tf, latest.get("_source_tz"))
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
    volatility = atr(candles)
    # Ignore negligible equal-high / equal-low noise when classifying HH/HL/LH/LL.
    pivot_eps = max(volatility * 0.15, 1e-9) if volatility > 0 else 0.0
    rh, rl = highs[-3:], lows[-3:]
    hh = len(rh) >= 2 and (rh[-1]["price"] - rh[-2]["price"]) > pivot_eps
    hl = len(rl) >= 2 and (rl[-1]["price"] - rl[-2]["price"]) > pivot_eps
    lh = len(rh) >= 2 and (rh[-2]["price"] - rh[-1]["price"]) > pivot_eps
    ll = len(rl) >= 2 and (rl[-2]["price"] - rl[-1]["price"]) > pivot_eps
    raw_direction = "BULLISH" if hh and hl else "BEARISH" if lh and ll else "RANGE"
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
    choch = ("BULLISH_CHOCH" if raw_direction == "BEARISH" and bos == "BULLISH_BOS" else
             "BEARISH_CHOCH" if raw_direction == "BULLISH" and bos == "BEARISH_BOS" else None)
    # Distinguish a fresh break on the latest candle from a level that was
    # already broken earlier. This prevents a stale pivot from being mistaken
    # for an intact barrier or keeping an invalidated trend vote alive.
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
    # Track persistent active structure breaks opposing the last confirmed pivot trend
    # so direction never stays blindly BULLISH/BEARISH after price broke the swing.
    active_break = None
    active_break_direction = None
    direction = raw_direction
    if raw_direction == "BULLISH" and low_status == "BROKEN_BELOW":
        active_break = "BEARISH_BREAK_ACTIVE"
        active_break_direction = "BEARISH"
        direction = "RANGE"
    elif raw_direction == "BEARISH" and high_status == "BROKEN_ABOVE":
        active_break = "BULLISH_BREAK_ACTIVE"
        active_break_direction = "BULLISH"
        direction = "RANGE"
    elif raw_direction == "RANGE":
        break_buf = volatility * 0.5 if volatility > 0 else 0.0
        if (high_status == "BROKEN_ABOVE" and low_status != "BROKEN_BELOW"
                and close_now is not None and high_price is not None
                and close_now > high_price + break_buf):
            active_break = "BULLISH_BREAK_ACTIVE"
            active_break_direction = "BULLISH"
        elif (low_status == "BROKEN_BELOW" and high_status != "BROKEN_ABOVE"
                and close_now is not None and low_price is not None
                and close_now < low_price - break_buf):
            active_break = "BEARISH_BREAK_ACTIVE"
            active_break_direction = "BEARISH"
    if active_break == "BEARISH_BREAK_ACTIVE" and raw_direction == "BULLISH":
        display_dir_ar = "عرضي انتقالي (كسر قاع صاعد — ضغط هابط)"
    elif active_break == "BULLISH_BREAK_ACTIVE" and raw_direction == "BEARISH":
        display_dir_ar = "عرضي انتقالي (كسر قمة هابطة — ضغط صاعد)"
    elif active_break == "BEARISH_BREAK_ACTIVE":
        display_dir_ar = "عرضي مع كسر هابط نشط"
    elif active_break == "BULLISH_BREAK_ACTIVE":
        display_dir_ar = "عرضي مع كسر صاعد نشط"
    else:
        display_dir_ar = {"BULLISH": "صاعد", "BEARISH": "هابط", "RANGE": "عرضي"}.get(direction, direction)
    return {
        "direction": direction, "raw_pivot_direction": raw_direction,
        "display_direction_ar": display_dir_ar,
        "active_break": active_break, "active_break_direction": active_break_direction,
        "bos": bos, "choch": choch,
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


def engulfing_strength(prev: dict, cur: dict, side: str) -> float:
    """Detect institutional bullish/bearish engulfing reversal (pure OHLC)."""
    buy = side == "BUY"
    prev_body = abs(prev["close"] - prev["open"])
    cur_body = abs(cur["close"] - cur["open"])
    cur_span = max(cur["high"] - cur["low"], 1e-9)
    if cur_body <= 1e-9:
        return 0.0
    if buy:
        opposite_prev = prev["close"] < prev["open"]
        directional_cur = cur["close"] > cur["open"]
        engulfs = cur["close"] >= prev["open"] and cur["open"] <= prev["close"]
    else:
        opposite_prev = prev["close"] > prev["open"]
        directional_cur = cur["close"] < cur["open"]
        engulfs = cur["close"] <= prev["open"] and cur["open"] >= prev["close"]
    if not (opposite_prev and directional_cur and engulfs):
        return 0.0
    ratio = min(1.5, cur_body / max(prev_body, cur_span * 0.25))
    body_share = cur_body / cur_span
    pos = (cur["close"] - cur["low"]) / cur_span
    close_quality = pos if buy else (1.0 - pos)
    return round(max(0.0, min(1.0, 0.40 * min(1.0, ratio) + 0.35 * body_share + 0.25 * close_quality)), 3)


def atr_series(candles: List[dict], period: int = 14) -> List[float]:
    """Precompute rolling simple ATR at every index in O(N) with zero look-ahead."""
    n = len(candles)
    if n == 0:
        return []
    out = [0.0] * n
    if n < 2:
        return out
    trs = [0.0] * n
    for i in range(1, n):
        cur, prev = candles[i], candles[i - 1]
        trs[i] = max(cur["high"] - cur["low"],
                     abs(cur["high"] - prev["close"]),
                     abs(cur["low"] - prev["close"]))
    win_sum = 0.0
    for i in range(1, n):
        win_sum += trs[i]
        if i > period:
            win_sum -= trs[i - period]
        denom = min(i, period)
        out[i] = win_sum / denom if denom > 0 else 0.0
    return out


def local_atr_at(candles: List[dict], idx: int, period: int = 14) -> float:
    """ATR computed strictly up to candle `idx` (no look-ahead / volatility drift)."""
    end = min(len(candles), max(2, idx + 1))
    start = max(0, end - (period + 1))
    return atr(candles[start:end], period)


def wilder_rsi_series(candles: List[dict], period: int = 14) -> List[Optional[float]]:
    """Precompute Wilder RSI at every index in O(N) with zero look-ahead."""
    n = len(candles)
    out: List[Optional[float]] = [None] * n
    if n < period + 2:
        return out
    closes = [c["close"] for c in candles]
    gain_sum = 0.0
    loss_sum = 0.0
    for k in range(1, period + 1):
        diff = closes[k] - closes[k - 1]
        if diff > 0:
            gain_sum += diff
        else:
            loss_sum -= diff
    avg_gain = gain_sum / period
    avg_loss = loss_sum / period
    out[period] = 100.0 if (avg_loss <= 1e-12 and avg_gain > 0) else (50.0 if avg_loss <= 1e-12 else round(100.0 - (100.0 / (1.0 + avg_gain / avg_loss)), 2))
    for k in range(period + 1, n):
        diff = closes[k] - closes[k - 1]
        gain = diff if diff > 0 else 0.0
        loss = -diff if diff < 0 else 0.0
        avg_gain = (avg_gain * (period - 1) + gain) / period
        avg_loss = (avg_loss * (period - 1) + loss) / period
        if avg_loss <= 1e-12:
            out[k] = 100.0 if avg_gain > 0 else 50.0
        else:
            out[k] = round(100.0 - (100.0 / (1.0 + avg_gain / avg_loss)), 2)
    return out


def wilder_rsi(candles: List[dict], period: int = 14) -> Optional[float]:
    """Wilder's smoothed RSI from closes only (returns None if insufficient data)."""
    if len(candles) < period + 2:
        return None
    return wilder_rsi_series(candles, period)[-1]


def median_volume(candles: List[dict], idx: Optional[int] = None, lookback: int = 30) -> float:
    """Safe median tick volume ending before `idx` (returns 0.0 if volume unavailable)."""
    end = len(candles) if idx is None else max(0, min(len(candles), idx))
    start = max(0, end - lookback)
    vols = sorted(float(c["volume"]) for c in candles[start:end]
                  if c.get("volume") is not None and float(c["volume"]) > 0)
    if len(vols) < 5:
        return 0.0
    mid = len(vols) // 2
    return vols[mid] if len(vols) % 2 == 1 else (vols[mid - 1] + vols[mid]) / 2.0


def dynamic_gap_min(current: float, volatility_1h: float = 0.0) -> float:
    """Price-scaled minimum barrier gap so thresholds stay valid across gold price regimes."""
    price_floor = max(1.0, float(current) * 0.0011) if current > 0 else DUPLICATE_GAP_MIN
    return max(price_floor, 0.30 * float(volatility_1h or 0.0))


def key_reference_levels(frames: Dict[str, List[dict]], now: Optional[datetime] = None) -> dict:
    """Extract gold-critical session & HTF reference extremes: PDH/PDL, PWH/PWL, and Asian Range."""
    out = {
        "pdh": None, "pdl": None,
        "pwh": None, "pwl": None,
        "asian_high": None, "asian_low": None,
        "all_levels": [],
    }
    daily = frames.get("1day") or []
    if len(daily) >= 2:
        prev_day = daily[-2]
        out["pdh"] = round(float(prev_day["high"]), 5)
        out["pdl"] = round(float(prev_day["low"]), 5)
        out["all_levels"].append({"name": "PDH", "side": "SELL", "price": out["pdh"]})
        out["all_levels"].append({"name": "PDL", "side": "BUY", "price": out["pdl"]})
    weekly = frames.get("1week") or []
    if len(weekly) >= 2:
        prev_week = weekly[-2]
        out["pwh"] = round(float(prev_week["high"]), 5)
        out["pwl"] = round(float(prev_week["low"]), 5)
        out["all_levels"].append({"name": "PWH", "side": "SELL", "price": out["pwh"]})
        out["all_levels"].append({"name": "PWL", "side": "BUY", "price": out["pwl"]})
    m15 = frames.get("15min") or []
    if m15:
        ref_dt = now
        if ref_dt is None and m15[-1].get("_ts") is not None:
            ref_dt = datetime.fromtimestamp(m15[-1]["_ts"], tz=timezone.utc)
        if ref_dt is not None:
            target_date = ref_dt.date()
            asian_bars = []
            for c in m15[-120:]:
                ts = c.get("_ts")
                if ts is None:
                    continue
                cdt = datetime.fromtimestamp(ts, tz=timezone.utc)
                if cdt.date() == target_date and 0 <= cdt.hour < 7:
                    asian_bars.append(c)
            if len(asian_bars) >= 8:
                out["asian_high"] = round(max(c["high"] for c in asian_bars), 5)
                out["asian_low"] = round(min(c["low"] for c in asian_bars), 5)
                out["all_levels"].append({"name": "ASIAN_HIGH", "side": "SELL", "price": out["asian_high"]})
                out["all_levels"].append({"name": "ASIAN_LOW", "side": "BUY", "price": out["asian_low"]})
    return out


def dealing_range_info(frames: Dict[str, List[dict]], current: float) -> dict:
    """Compute structural 4h (fallback 1h) dealing range from the active impulse leg (with OTE zones)."""
    for tf in ("4h", "1h"):
        candles = frames.get(tf) or []
        if len(candles) < MIN_COMPLETE_CANDLES:
            continue
        tf_atr = atr(candles) or 0.0
        min_span = max(tf_atr * 2.0, 1e-6)
        highs, lows = pivots(candles)
        if not highs or not lows:
            continue
        top, bottom = None, None
        # Prefer the most recent significant non-inverted swing pair (>= 2 ATR span)
        for h_p in reversed(highs[-6:]):
            for l_p in reversed(lows[-6:]):
                if h_p["price"] > l_p["price"] and (h_p["price"] - l_p["price"]) >= min_span:
                    top, bottom = h_p["price"], l_p["price"]
                    break
            if top is not None:
                break
        if top is None or bottom is None:
            recent = candles[-50:]
            top = max(c["high"] for c in recent)
            bottom = min(c["low"] for c in recent)
        else:
            # v9.2: keep the active impulse leg honest during live breakouts
            recent_leg = candles[-20:]
            top = max(top, current, max(c["high"] for c in recent_leg))
            bottom = min(bottom, current, min(c["low"] for c in recent_leg))
        span = top - bottom
        if span <= 1e-6:
            continue
        eq = (top + bottom) / 2.0
        ratio = max(0.0, min(1.0, (current - bottom) / span))
        zone = "DISCOUNT" if ratio <= 0.45 else "PREMIUM" if ratio >= 0.55 else "EQUILIBRIUM"
        return {
            "valid": True, "timeframe": tf,
            "high": round(top, 5), "low": round(bottom, 5),
            "equilibrium": round(eq, 5), "price_ratio": round(ratio, 3),
            "zone": zone,
            "buy_ote": {"low": round(bottom + 0.214 * span, 5), "high": round(bottom + 0.382 * span, 5)},
            "sell_ote": {"low": round(bottom + 0.618 * span, 5), "high": round(bottom + 0.786 * span, 5)},
        }
    return {"valid": False, "timeframe": None, "high": None, "low": None,
            "equilibrium": None, "price_ratio": None, "zone": "UNKNOWN",
            "buy_ote": None, "sell_ote": None}


def zone_range_ratio(zone_mid: float, dr: dict) -> Optional[float]:
    """Where a zone sits inside the HTF dealing range (0=bottom Discount, 1=top Premium)."""
    if not dr or not dr.get("valid"):
        return None
    lo, hi = float(dr["low"]), float(dr["high"])
    if hi <= lo:
        return None
    return max(0.0, min(1.0, (zone_mid - lo) / (hi - lo)))




def liquidity_map(candles: List[dict], current: float, volatility: float, timeframe: Optional[str] = None) -> dict:
    highs, lows = pivots(candles)
    tolerance = max(volatility * 0.18, current * 0.0005)

    def pools(points: List[dict], label: str) -> List[dict]:
        is_high = label == "EQUAL_HIGHS"
        ordered = sorted(points, key=lambda p: p["price"])
        groups: List[List[dict]] = []
        for p in ordered:
            # anchored to the first member: no chaining across a wide band
            if groups and p["price"] - groups[-1][0]["price"] <= tolerance:
                groups[-1].append(p)
            else:
                groups.append([p])
        out = []
        for g in groups:
            if len(g) < 2:
                continue
            # The pool price is a REAL extreme (where stops rest), never an average.
            price = max(x["price"] for x in g) if is_high else min(x["price"] for x in g)
            last = max(x["index"] for x in g)
            later = candles[last + 1:]
            swept = any((c["high"] > price if is_high else c["low"] < price) for c in later)
            side_ok = price > current if is_high else price < current
            seen = sorted(x["datetime"] for x in g)
            out.append({
                "price": round(price, 5), "touches": len(g), "type": label,
                "first_seen": seen[0], "last_seen": seen[-1], "timeframe": timeframe,
                "source": "OHLC_EQUAL_PIVOTS", "swept": swept,
                "evidence": {"touches": len(g), "first_seen": seen[0], "last_seen": seen[-1]},
                "liquidity_data_type": "INFERRED_FROM_CANDLE_PRICE_ACTION_NOT_ORDER_BOOK",
                "liquidity_role": "BUY_SIDE_LIQUIDITY" if is_high else "SELL_SIDE_LIQUIDITY",
                "location_relative_to_price": "ABOVE" if price > current else "BELOW" if price < current else "AT_PRICE",
                "status_relative_to_price": ("SWEPT_ALREADY_TAKEN" if swept else
                                             ("ACTIVE_ABOVE_PRICE" if is_high else "ACTIVE_BELOW_PRICE") if side_ok
                                             else "CROSSED_OR_BEHIND_PRICE")
            })
        return out

    eqh, eql = pools(highs, "EQUAL_HIGHS"), pools(lows, "EQUAL_LOWS")
    live = [x for x in eqh + eql if not x["swept"]]
    buy_side = sorted([x for x in eqh if not x["swept"] and x["price"] > current], key=lambda x: x["price"])
    sell_side = sorted([x for x in eql if not x["swept"] and x["price"] < current], key=lambda x: -x["price"])
    above = sorted([x for x in live if x["price"] > current], key=lambda x: x["price"])
    below = sorted([x for x in live if x["price"] < current], key=lambda x: -x["price"])
    sweep = None
    sweeps_by_side: Dict[str, Optional[dict]] = {"BUY_SIDE_SWEPT": None, "SELL_SIDE_SWEPT": None}
    n = len(candles)
    for i in range(n - 1, max(n - 6, -1), -1):
        c = candles[i]
        prior_h = [p for p in highs if p["index"] + 3 < i][-5:]
        prior_l = [p for p in lows if p["index"] + 3 < i][-5:]
        # Only count fresh sweeps (level not previously swept before bar i)
        hit_h = [p["price"] for p in prior_h
                 if c["high"] > p["price"] and c["close"] < p["price"]
                 and all(prev["high"] <= p["price"] for prev in candles[p["index"] + 1:i])]
        hit_l = [p["price"] for p in prior_l
                 if c["low"] < p["price"] and c["close"] > p["price"]
                 and all(prev["low"] >= p["price"] for prev in candles[p["index"] + 1:i])]
        if hit_h and sweeps_by_side["BUY_SIDE_SWEPT"] is None:
            sweeps_by_side["BUY_SIDE_SWEPT"] = {
                "side": "BUY_SIDE_SWEPT", "level": round(max(hit_h), 5),
                "candle_index": i, "bars_ago": n - 1 - i,
                "datetime": c["datetime"], "timeframe": timeframe, "source": "OHLC_SWEEP_PATTERN",
                "data_type": "INFERRED_FROM_WICK_AND_CLOSE_NOT_ORDER_BOOK"}
        if hit_l and sweeps_by_side["SELL_SIDE_SWEPT"] is None:
            sweeps_by_side["SELL_SIDE_SWEPT"] = {
                "side": "SELL_SIDE_SWEPT", "level": round(min(hit_l), 5),
                "candle_index": i, "bars_ago": n - 1 - i,
                "datetime": c["datetime"], "timeframe": timeframe, "source": "OHLC_SWEEP_PATTERN",
                "data_type": "INFERRED_FROM_WICK_AND_CLOSE_NOT_ORDER_BOOK"}
        if sweep is None and (hit_h or hit_l):
            sweep = sweeps_by_side["BUY_SIDE_SWEPT"] if hit_h else sweeps_by_side["SELL_SIDE_SWEPT"]
        if sweeps_by_side["BUY_SIDE_SWEPT"] is not None and sweeps_by_side["SELL_SIDE_SWEPT"] is not None:
            break
    return {
        "buy_side_liquidity": buy_side, "sell_side_liquidity": sell_side,
        "equal_highs": eqh, "equal_lows": eql, "recent_sweep": sweep,
        "recent_sweeps_by_side": sweeps_by_side,
        "nearest_above": above[0] if above else None,
        "nearest_below": below[0] if below else None,
        "nearest_active_buy_side": buy_side[0] if buy_side else None,
        "nearest_active_sell_side": sell_side[0] if sell_side else None,
        "data_type": "INFERRED_FROM_CANDLE_PRICE_ACTION_NOT_ORDER_BOOK",
        "order_book_data_available": False,
        "note": "EQUAL_HIGHS تعني سيولة شراء وEQUAL_LOWS تعني سيولة بيع؛ السيولة المسحوبة مُعلّمة SWEPT ولا تُعد هدفًا قائمًا."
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
    buy, n = side == "BUY", len(candles)

    def reject(code: str, reason_ar: str, lo_: float, hi_: float, idx: int) -> None:
        if rejected is not None:
            rejected.append({"side": side, "timeframe": tf, "low": round(lo_, 5), "high": round(hi_, 5),
                             "mid": round((lo_ + hi_) / 2, 5), "reason_code": code,
                             "reason_ar": reason_ar, "age_candles": n - 1 - idx})

    # Precompute minor/mid pivots, rolling ATR, and RSI once outside all loops (O(N))
    minor_h, minor_l = pivots(candles, 1, 1)
    mid_pivots = pivots(candles, 2, 2)
    atrs = atr_series(candles, 14)
    rsi_vals = wilder_rsi_series(candles, 14)

    # Origins: confirmed swing candles + institutional order blocks
    # (last opposite candle before real 1-bar OR 2-bar displacement that clears its extreme).
    pivot_idx = {p["index"] for p in (lows if buy else highs)}
    ob_idx = set()
    for k in range(1, n):
        c = candles[k]
        loc_vol = atrs[k] or volatility
        body = (c["close"] - c["open"]) if buy else (c["open"] - c["close"])
        single_disp = body >= MIN_DISPLACEMENT_BODY_ATR * loc_vol and candle_body_ratio(c) >= 0.48
        two_bar_disp = False
        if not single_disp and k >= 2:
            prev_c = candles[k - 1]
            b1 = (prev_c["close"] - prev_c["open"]) if buy else (prev_c["open"] - prev_c["close"])
            two_bar_disp = (
                b1 > 0 and body > 0
                and (b1 + body) >= 1.25 * loc_vol
                and candle_body_ratio(prev_c) >= 0.40 and candle_body_ratio(c) >= 0.40
            )
        if single_disp or two_bar_disp:
            for j in range(k - 1, max(k - 4, -1), -1):
                prev = candles[j]
                is_opp = (prev["close"] < prev["open"]) if buy else (prev["close"] > prev["open"])
                if is_opp:
                    # Verify displacement leg actually closes beyond the OB candle's extreme
                    cleared = (c["close"] > prev["high"]) if buy else (c["close"] < prev["low"])
                    if cleared:
                        ob_idx.add(j)
                    break

    zones = []
    for i in sorted(pivot_idx | ob_idx):
        base = candles[i]
        origin_atr = atrs[i] or volatility
        if buy:
            lo, hi = base["low"], max(base["open"], base["close"])
        else:
            lo, hi = min(base["open"], base["close"]), base["high"]
        # Use local ATR blended slightly with current ATR so historical drift doesn't distort evidence
        eval_vol = max(origin_atr, volatility * 0.5)
        ev = _leg_evidence(candles, i, side, eval_vol, highs, lows, mid_pivots=mid_pivots)
        if ev["swept_level"] is not None and ev.get("swept_candle_index") == i - 1 and i > 0:
            # Include the sweep wick only when the sweep actually occurred on candle i - 1
            # AND only if the extra wick doesn't blow up the zone width unreasonably.
            cand_lo = min(lo, candles[i - 1]["low"]) if buy else lo
            cand_hi = hi if buy else max(hi, candles[i - 1]["high"])
            if (cand_hi - cand_lo) <= MAX_ZONE_WIDTH_ATR * volatility:
                lo, hi = cand_lo, cand_hi
        width = hi - lo
        if width <= 0:
            reject("ZERO_WIDTH", "عرضها صفر", lo, hi, i)
            continue
        age = n - 1 - i
        if age > MAX_ZONE_AGE_CANDLES:
            reject("TOO_OLD", f"قديمة جدًا (أكتر من {MAX_ZONE_AGE_CANDLES} شمعة)", lo, hi, i)
            continue
        later = candles[i + 1:]
        # v9.5: a tiny wick/close poke that reclaims immediately is a sweep, not a broken zone.
        # Invalidate only on a decisive close past edge (> MAX_BROKEN_TOLERANCE_ATR) OR 2 consecutive closes beyond edge.
        break_pad = MAX_BROKEN_TOLERANCE_ATR * eval_vol
        consec_beyond = 0
        is_broken = False
        for x in later:
            past_decisive = (x["close"] < lo - break_pad) if buy else (x["close"] > hi + break_pad)
            past_edge = (x["close"] < lo) if buy else (x["close"] > hi)
            if past_decisive:
                is_broken = True
                break
            if past_edge:
                consec_beyond += 1
                if consec_beyond >= 2:
                    is_broken = True
                    break
            else:
                consec_beyond = 0
        if is_broken:
            reject("BROKEN", "اتكسرت — إغلاق حاسم أو إغلاقان متتاليان خلفها", lo, hi, i)
            continue
        # v9.5: keep genuine displacement origins AND confirmed swing pivots with real rejection/engulfing bounce
        is_reaction_pivot = bool(i in pivot_idx and ev.get("reaction_bounce"))
        if not ev["displacement"] and not is_reaction_pivot:
            reject("WEAK_EVIDENCE", "لا يوجد اندفاع أو رفض انعكاسي كافٍ من هذا المصدر", lo, hi, i)
            continue

        # Count COMPLETED prior retests separately from the current live touch.
        left, inside, prior_tests = False, False, 0
        touch_started_in_window = False
        departure = None
        dep_pad = MIN_DEPARTURE_ATR * eval_vol
        close_dep_pad = max(0.25, MIN_DEPARTURE_ATR * 0.7) * eval_vol
        last_overlap_bar = None
        for offset, candle in enumerate(later):
            if not left:
                wick_clear = (candle["low"] > hi + dep_pad) if buy else (candle["high"] < lo - dep_pad)
                close_clear = (candle["close"] > hi + close_dep_pad) if buy else (candle["close"] < lo - close_dep_pad)
                if wick_clear or close_clear:
                    left, departure = True, i + 1 + offset
                continue
            overlaps = candle["low"] <= hi and candle["high"] >= lo
            if overlaps and not inside:
                last_overlap_bar = offset
                if offset < len(later) - 1:
                    prior_tests += 1
                else:
                    touch_started_in_window = True
            inside = overlaps
        # Ongoing touch continuing into the latest candle is NOT a completed prior test
        if inside and last_overlap_bar is not None and last_overlap_bar < len(later) - 1 and prior_tests > 0:
            prior_tests -= 1
            touch_started_in_window = True
        tests = prior_tests
        if tests > MAX_ZONE_TESTS:
            reject("OVER_TESTED", f"اتختبرت أكتر من {MAX_ZONE_TESTS} مرة سابقة (مستهلكة)", lo, hi, i)
            continue

        # Distinguish a live price currently testing the zone from a zone already bypassed.
        if lo <= current <= hi:
            zone_state = "TESTING_NOW"
        elif touch_started_in_window and ((buy and current >= lo) or (not buy and current <= hi)):
            zone_state = "TESTING_NOW"
        elif (buy and current < lo) or (not buy and current > hi):
            reject("WRONG_SIDE", "السعر تجاوز الحد الأقصى للمنطقة في الاتجاه المعاكس", lo, hi, i)
            continue
        else:
            zone_state = "PENDING"

        # Inducement: pick the NEAREST untaken minor swing sitting in front of the zone.
        inducement_candidates = []
        for p in (minor_l if buy else minor_h):
            if p["index"] <= i + 3:
                continue
            price = p["price"]
            in_front = (hi < price <= hi + 3 * volatility) if buy else (lo - 3 * volatility <= price < lo)
            untaken = all((c["low"] >= price) if buy else (c["high"] <= price) for c in candles[p["index"] + 1:])
            if in_front and untaken:
                inducement_candidates.append(price)
        inducement = (min(inducement_candidates) if buy else max(inducement_candidates)) if inducement_candidates else None

        # Origin volume expansion check (when volume data is present)
        origin_rsi = rsi_vals[i]
        base_med_vol = median_volume(candles, i, 30)
        vol_ratio = 0.0
        if base_med_vol > 0:
            leg_vols = [float(c["volume"]) for c in candles[i:min(i + 4, n)] if c.get("volume") is not None]
            if leg_vols:
                vol_ratio = max(leg_vols) / base_med_vol
        volume_expanded = vol_ratio >= 1.25

        # v9.5 balanced evidence score (stops burying genuine 15m and multi-tested reversal zones)
        tags = []
        score = 0.0
        if ev["displacement"]:
            score += 14; tags.append("DISPLACEMENT")
        elif is_reaction_pivot:
            score += 10; tags.append("REJECTION")
        if i in ob_idx and ev["displacement"]:
            score += 9; tags.append("ORDER_BLOCK")
        if ev["bos"]:
            score += 20; tags.append("BOS")
        elif ev.get("internal_mss"):
            score += 11; tags.append("MICRO_MSS")
        if ev["fvg"]:
            if ev.get("fvg_unmitigated"):
                score += 12; tags.append("FVG")
                tags.append("FVG_FRESH")
            else:
                score += 4; tags.append("FVG")
        if ev["swept_level"] is not None and (ev["displacement"] or is_reaction_pivot):
            score += 7; tags.append("LIQUIDITY_SWEEP")
        if (ev["rejection"] >= 0.50 or ev.get("engulfing", 0.0) >= 0.55) and "REJECTION" not in tags:
            score += 5; tags.append("REJECTION")
        if inducement is not None:
            score += 4; tags.append("INDUCEMENT")
        if volume_expanded:
            score += 4; tags.append("VOLUME_EXPANSION")
        if tests:
            tags.append("MITIGATION")
        if zone_state == "TESTING_NOW":
            tags.append("TESTING_NOW")
        # Double/triple tested levels often prove strong institutional defense; adjust mildly
        score += {0: 10, 1: 5, 2: 2, 3: -2}.get(tests, -6)
        score += {"15min": 6, "1h": 12, "4h": 18}.get(tf, 6)
        score = compress_evidence_score(score)

        qualified = bool(
            (ev["displacement"] and (
                ev["bos"] or ev.get("fvg_unmitigated") or ev.get("internal_mss")
                or (ev["swept_level"] is not None and i in ob_idx)
                or i in ob_idx
            ))
            or is_reaction_pivot
        )

        # Entry anchors: real observed prices inside the zone (price, weight, label).
        anchors = []
        if i in ob_idx and ev["displacement"]:
            anchors.append((base["open"], 4, "ORDER_BLOCK_OPEN"))
            anchors.append((base["close"], 2, "ORDER_BLOCK_CLOSE"))
        if ev["fvg"]:
            w_fvg = 3 if ev.get("fvg_unmitigated") else 1
            anchors.append((ev["fvg"][1] if buy else ev["fvg"][0], w_fvg, "FVG_NEAR_EDGE"))
            anchors.append((ev["fvg"][0] if buy else ev["fvg"][1], w_fvg, "FVG_FAR_EDGE"))
        if ev["swept_level"] is not None and (ev["bos"] or is_reaction_pivot):
            anchors.append((ev["swept_level"], 2, "SWEPT_LIQUIDITY_LEVEL"))
        if ev["rejection"] >= 0.45 or is_reaction_pivot:
            anchors.append((min(base["open"], base["close"]) if buy else max(base["open"], base["close"]),
                            2, "REJECTION_BODY_EDGE"))
        if ev["displacement"] and i not in ob_idx:
            anchors.append((max(base["open"], base["close"]) if buy else min(base["open"], base["close"]),
                            2, "ORIGIN_BODY_EDGE"))
            anchors.append((base["open"], 2, "ORIGIN_OPEN"))
        elif not anchors and qualified:
            anchors.append((max(base["open"], base["close"]) if buy else min(base["open"], base["close"]),
                            2, "ORIGIN_BODY_EDGE"))
        # Cap structure-flip anchors to the MOST RECENT MAX_FLIP_ANCHORS flips inside the zone
        flip_candidates = [p for p in (highs if buy else lows)
                           if i - STRUCTURE_FLIP_LOOKBACK <= p["index"] < i and lo <= p["price"] <= hi]
        for p in flip_candidates[-MAX_FLIP_ANCHORS:]:
            anchors.append((p["price"], 2, "STRUCTURE_FLIP_LEVEL"))
        anchors = [{"price": round(a, 5), "weight": w, "label": lab, "timeframe": tf}
                   for a, w, lab in anchors if lo <= a <= hi]

        freshness = {"15min": 72, "1h": 96, "4h": 84}.get(tf, 72)
        mid = (lo + hi) / 2
        raw_width_atr = width / volatility
        zones.append({
            "side": side, "timeframe": tf, "low": round(lo, 5), "high": round(hi, 5), "mid": round(mid, 5),
            "refined_low": round(lo, 5), "refined_high": round(hi, 5), "nested_refinement": False,
            "score": round(score, 1), "raw_zone_score": round(score, 1), "age_candles": age, "tests": tests,
            "source_atr": round(volatility, 5), "origin_atr": round(origin_atr, 5),
            "width_atr_raw": raw_width_atr,
            "width_atr": round(raw_width_atr, 2), "wide_zone": bool(raw_width_atr > 1.3),
            "impulse_strength": 1.0 if ev["displacement"] else 0.65,
            "reaction_strength": max(ev["rejection"], ev.get("engulfing", 0.0)),
            "freshness": round(max(0.0, 1 - age / freshness), 3),
            "distance": round(abs(current - mid), 5), "distance_atr": round(abs(current - mid) / volatility, 2),
            "strength_label": "STRONG" if score >= MIN_STRONG_ENTRY_STRENGTH else "MODERATE" if score >= 45 else "WEAK",
            "status": "VALID_TESTING_NOW" if zone_state == "TESTING_NOW" else "VALID_UNCONFIRMED",
            "zone_state": zone_state,
            "evidence_tags": tags, "evidence_qualified": qualified,
            "anchors": anchors, "origin_datetime": base["datetime"],
            "origin_rsi": origin_rsi,
            "volume_ratio": round(vol_ratio, 2) if vol_ratio > 0 else None,
            "volume_expanded": volume_expanded,
            "fvg_unmitigated": bool(ev.get("fvg_unmitigated")),
            "fvg_fill_ratio": ev.get("fvg_fill_ratio"),
            "inducement_level": inducement, "fvg": list(ev["fvg"]) if ev["fvg"] else None,
            "swept_level": ev["swept_level"], "has_swing": i in pivot_idx,
            "departed": departure is not None,
            "zone_kind": "ORDER_BLOCK" if i in ob_idx else ("SWING_REACTION" if is_reaction_pivot else "SWING_ORIGIN")
        })

    # v9.5: 1) Breaker / Role-Flip zones (broken confirmed swing lows -> SELL resistance; highs -> BUY support)
    flip_source = highs if buy else lows
    for p in flip_source[-36:]:
        idx_p = p["index"]
        lvl = float(p["price"])
        age_p = n - 1 - idx_p
        if age_p > MAX_ZONE_AGE_CANDLES or age_p < 2:
            continue
        after_p = candles[idx_p + 1:]
        # Evaluate break decisiveness against local ATR at the break bar, not drifted current ATR
        break_idx = None
        break_margin = 0.0
        for off, c in enumerate(after_p):
            b_i = idx_p + 1 + off
            b_vol = atrs[b_i] or volatility
            margin = ((c["close"] - lvl) if buy else (lvl - c["close"])) / max(b_vol, 1e-9)
            if margin >= 0.12:
                break_idx = b_i
                break_margin = margin
                break
        if break_idx is None:
            continue
        b_vol = atrs[break_idx] or volatility
        post_break = candles[break_idx + 1:]
        # Invalidate if price decisively closed BACK across the level after breaking
        reclaimed_back = any(
            (c["close"] < lvl - 0.32 * b_vol) if buy else (c["close"] > lvl + 0.32 * b_vol)
            for c in post_break
        )
        if reclaimed_back:
            continue
        lo_f = round(lvl - (0.22 if buy else 0.12) * b_vol, 5)
        hi_f = round(lvl + (0.12 if buy else 0.22) * b_vol, 5)
        if (hi_f - lo_f) <= 0:
            continue
        # Keep flip zones currently being tested or on the flipped side of current price
        if (buy and current < lo_f) or (not buy and current > hi_f):
            continue
        # Avoid duplicating an existing OB/pivot zone covering the exact same level
        if any(z["low"] - 0.05 * volatility <= lvl <= z["high"] + 0.05 * volatility for z in zones):
            continue
        # Count completed retests after breaking
        retests = 0
        was_in = False
        cleared_after = False
        for off, c in enumerate(post_break):
            if not cleared_after:
                if (c["low"] > hi_f + 0.2 * volatility) if buy else (c["high"] < lo_f - 0.2 * volatility):
                    cleared_after = True
                continue
            ov = c["low"] <= hi_f and c["high"] >= lo_f
            if ov and not was_in and off < len(post_break) - 1:
                retests += 1
            was_in = ov
        if retests > MAX_ZONE_TESTS:
            continue
        z_state = "TESTING_NOW" if lo_f <= current <= hi_f else "PENDING"
        brk_body = ((candles[break_idx]["close"] - candles[break_idx]["open"]) if buy
                    else (candles[break_idx]["open"] - candles[break_idx]["close"]))
        brk_disp = brk_body >= 0.60 * b_vol and candle_body_ratio(candles[break_idx]) >= 0.45
        brk_qualified = bool(brk_disp or break_margin >= 0.25)
        base_f_score = (46.0 if tf == "15min" else 52.0 if tf == "1h" else 60.0) + (8.0 if retests == 0 else 4.0 if retests == 1 else 1.0) + (5.0 if brk_disp else 0.0)
        b_tags = ["BREAKER_FLIP", "BOS"] + (["DISPLACEMENT"] if brk_disp else [])
        if z_state == "TESTING_NOW":
            b_tags.append("TESTING_NOW")
        mid_f = (lo_f + hi_f) / 2.0
        raw_wf = (hi_f - lo_f) / volatility
        zones.append({
            "side": side, "timeframe": tf, "low": lo_f, "high": hi_f, "mid": round(mid_f, 5),
            "refined_low": lo_f, "refined_high": hi_f, "nested_refinement": False,
            "score": compress_evidence_score(base_f_score), "raw_zone_score": compress_evidence_score(base_f_score),
            "age_candles": n - 1 - break_idx, "tests": retests,
            "source_atr": round(volatility, 5), "origin_atr": round(b_vol, 5),
            "width_atr_raw": raw_wf, "width_atr": round(raw_wf, 2), "wide_zone": False,
            "impulse_strength": 0.9 if brk_disp else 0.65, "reaction_strength": 0.55,
            "freshness": round(max(0.0, 1 - (n - 1 - break_idx) / 80), 3),
            "distance": round(abs(current - mid_f), 5), "distance_atr": round(abs(current - mid_f) / volatility, 2),
            "strength_label": "STRONG" if base_f_score >= MIN_STRONG_ENTRY_STRENGTH else "MODERATE",
            "status": "VALID_TESTING_NOW" if z_state == "TESTING_NOW" else "VALID_UNCONFIRMED",
            "zone_state": z_state, "evidence_tags": b_tags, "evidence_qualified": brk_qualified,
            "anchors": [{"price": round(lvl, 5), "weight": 4, "label": "BREAKER_FLIP_LEVEL", "timeframe": tf}],
            "origin_datetime": candles[break_idx]["datetime"],
            "origin_rsi": rsi_vals[break_idx], "volume_ratio": None, "volume_expanded": False,
            "fvg_unmitigated": False, "inducement_level": None, "fvg": None,
            "swept_level": None, "has_swing": True, "departed": cleared_after,
            "zone_kind": "BREAKER_FLIP"
        })

    # v9.5: 2) Standalone unfilled fresh FVG pockets (fast moves leave realistic nearby FVGs)
    start_fvg = max(1, n - min(120, MAX_ZONE_AGE_CANDLES))
    for k in range(start_fvg, n - 1):
        a, b = candles[k - 1], candles[k + 1]
        if buy:
            if not (b["low"] > a["high"] and (b["low"] - a["high"]) >= 0.15 * volatility):
                continue
            lo_g, hi_g = float(a["high"]), float(b["low"])
            if current < lo_g:
                continue
            later_g = candles[k + 2:]
            gw_tmp = max(hi_g - lo_g, 1e-9)
            deepest_fill = max(((hi_g - c["low"]) / gw_tmp for c in later_g), default=0.0)
            fill_ratio = round(max(0.0, min(1.0, deepest_fill)), 3)
            if fill_ratio >= 0.88:
                continue
        else:
            if not (b["high"] < a["low"] and (a["low"] - b["high"]) >= 0.15 * volatility):
                continue
            lo_g, hi_g = float(b["high"]), float(a["low"])
            if current > hi_g:
                continue
            later_g = candles[k + 2:]
            gw_tmp = max(hi_g - lo_g, 1e-9)
            deepest_fill = max(((c["high"] - lo_g) / gw_tmp for c in later_g), default=0.0)
            fill_ratio = round(max(0.0, min(1.0, deepest_fill)), 3)
            if fill_ratio >= 0.88:
                continue
        gw = hi_g - lo_g
        if gw > MAX_ZONE_WIDTH_ATR * volatility or gw <= 0:
            continue
        mid_g = (lo_g + hi_g) / 2.0
        # Skip if already overlapping an OB/Breaker zone
        if any(z["low"] <= hi_g and z["high"] >= lo_g for z in zones):
            continue
        fvg_fresh = fill_ratio < FVG_FRESH_MAX_FILL_RATIO
        z_state = "TESTING_NOW" if lo_g <= current <= hi_g else "PENDING"
        g_score = (44.0 if tf == "15min" else 52.0 if tf == "1h" else 60.0) + (6.0 if fvg_fresh else -3.0)
        g_tags = ["DISPLACEMENT", "FVG"] + (["FVG_FRESH"] if fvg_fresh else ["MITIGATION"])
        if z_state == "TESTING_NOW":
            g_tags.append("TESTING_NOW")
        raw_wg = gw / volatility
        near_edge = hi_g if buy else lo_g
        zones.append({
            "side": side, "timeframe": tf, "low": round(lo_g, 5), "high": round(hi_g, 5), "mid": round(mid_g, 5),
            "refined_low": round(lo_g, 5), "refined_high": round(hi_g, 5), "nested_refinement": False,
            "score": round(g_score, 1), "raw_zone_score": round(g_score, 1),
            "age_candles": n - 1 - k, "tests": 0,
            "source_atr": round(volatility, 5), "origin_atr": round(atrs[k] or volatility, 5),
            "width_atr_raw": raw_wg, "width_atr": round(raw_wg, 2), "wide_zone": bool(raw_wg > 1.3),
            "impulse_strength": 1.0, "reaction_strength": 0.45,
            "freshness": round(max(0.0, 1 - (n - 1 - k) / 72), 3),
            "distance": round(abs(current - mid_g), 5), "distance_atr": round(abs(current - mid_g) / volatility, 2),
            "strength_label": "MODERATE" if g_score >= 45 else "WEAK",
            "status": "VALID_TESTING_NOW" if z_state == "TESTING_NOW" else "VALID_UNCONFIRMED",
            "zone_state": z_state, "evidence_tags": g_tags, "evidence_qualified": True,
            "anchors": [
                {"price": round(near_edge, 5), "weight": 3, "label": "FVG_NEAR_EDGE", "timeframe": tf},
                {"price": round(mid_g, 5), "weight": 4, "label": "FVG_MID_CE", "timeframe": tf},
            ],
            "origin_datetime": candles[k]["datetime"],
            "origin_rsi": rsi_vals[k], "volume_ratio": None, "volume_expanded": False,
            "fvg_unmitigated": fvg_fresh, "fvg_fill_ratio": fill_ratio, "inducement_level": None, "fvg": [round(lo_g, 5), round(hi_g, 5)],
            "swept_level": None, "has_swing": False, "departed": True,
            "zone_kind": "STANDALONE_FVG"
        })
    return zones


def combine_zone_confluence(zones: List[dict], min_gap: Optional[float] = None) -> List[dict]:
    """One independent opportunity per price area (same side). The strongest/highest-TF zone
    is the anchor; overlapping tighter LTF zones refine the entry pocket (nested refinement).
    v9.6: compares full edge-to-edge cluster bounds using ATR-scaled min_gap and avoids
    double-counting non-independent evidence from the same origin."""
    if min_gap is None:
        min_gap = independence_gap(max([z.get("source_atr", 0) for z in zones] or [0]))
    tf_rank = {"4h": 3, "1h": 2, "15min": 1}
    ranked = sorted(zones, key=lambda z: (not z.get("evidence_qualified"), -z["score"],
                                          -tf_rank.get(z.get("timeframe", ""), 0),
                                          z["distance"], z["low"]))
    kept: List[dict] = []

    def source(z: dict) -> dict:
        return {k: z.get(k) for k in ("timeframe", "low", "high", "mid", "score", "age_candles", "tests",
                                      "impulse_strength", "reaction_strength", "source_atr",
                                      "evidence_tags", "origin_datetime", "zone_kind")}

    def _cluster_box(k: dict) -> dict:
        return {"low": float(k["cluster_low"]), "high": float(k["cluster_high"])}

    def _origin_is_independent(match: dict, zone: dict) -> bool:
        """True if zone adds genuinely independent evidence (not same candle/same tiny price)."""
        z_dt = zone.get("origin_datetime")
        z_tf = zone.get("timeframe")
        for s in match.get("source_zones", []):
            if s.get("timeframe") == z_tf and s.get("origin_datetime") == z_dt and z_dt is not None:
                return False
            if s.get("timeframe") == z_tf and abs(float(s.get("mid") or 0) - float(zone.get("mid") or 0)) <= max(0.5, float(zone.get("source_atr") or 1.0) * 0.10):
                return False
        return True

    def _boost_refined(match: dict, child: dict) -> None:
        match_w = match["high"] - match["low"]
        child_w = child["high"] - child["low"]
        # If the overlapping LTF/child zone is strictly tighter, treat it as a nested refinement pocket
        min_tf_atr = min(float(match.get("source_atr") or 0), float(child.get("source_atr") or 0))
        min_pocket_w = max(MIN_REFINED_POCKET_ATR * min_tf_atr, MIN_REFINED_POCKET_SPREAD_MULT * DEFAULT_SPREAD_USD, 1.0)
        if 0 < child_w < match_w * 0.85 and (
            tf_rank.get(child.get("timeframe", ""), 0) <= tf_rank.get(match.get("anchor_timeframe", ""), 0)
        ):
            r_lo = max(match["low"], child["low"])
            r_hi = min(match["high"], child["high"])
            pocket_w = r_hi - r_lo
            # v9.4 fix: reject microscopic edge slivers (e.g. $0.32 overlap on gold)
            if pocket_w >= min_pocket_w:
                cur_r_w = match.get("refined_high", match["high"]) - match.get("refined_low", match["low"])
                if not match.get("nested_refinement") or pocket_w < cur_r_w:
                    match["refined_low"] = round(r_lo, 5)
                    match["refined_high"] = round(r_hi, 5)
                    match["nested_refinement"] = True

    def _same_price_cluster(a_box: dict, b_box: dict, anchor_a: dict, anchor_b: dict,
                            entry_a: Optional[float], entry_b: Optional[float],
                            gap_limit: float) -> Tuple[bool, bool]:
        """Returns (is_same_cluster, strictly_overlaps)."""
        ov_anchor = zone_gap(a_box, anchor_b) <= 0 or zone_gap(anchor_a, b_box) <= 0
        ov_cluster = zone_gap(a_box, b_box) <= 0
        edge_close = zone_gap(a_box, b_box) <= gap_limit
        entry_close = (entry_a is not None and entry_b is not None and abs(entry_a - entry_b) <= gap_limit)
        return (ov_anchor or ov_cluster or edge_close or entry_close), (ov_anchor or ov_cluster)

    for zone in ranked:
        entry = select_entry(zone, zone["side"])[0]
        match = None
        strict_ov = False
        for k in kept:
            k_entry = select_entry(k, k["side"])[0]
            local_gap = max(min_gap, 0.35 * min(float(zone.get("source_atr") or 0), float(k.get("source_atr") or 0)))
            is_match, is_ov = _same_price_cluster(
                zone, _cluster_box(k), zone, k["anchor_bounds"], entry, k_entry, local_gap
            )
            if is_match:
                match = k
                strict_ov = is_ov
                break
        if match is None:
            item = {key: value for key, value in zone.items() if key != "timeframe"}
            item.update({"timeframes": [zone["timeframe"]], "source_zones": [source(zone)],
                         "anchor_bounds": {"low": zone["low"], "high": zone["high"]},
                         "anchor_timeframe": zone["timeframe"],
                         "cluster_low": zone["low"], "cluster_high": zone["high"],
                         "refined_low": zone["low"], "refined_high": zone["high"],
                         "nested_refinement": False,
                         "independent_source_count": 1})
            kept.append(item)
            continue

        is_indep = _origin_is_independent(match, zone)
        match["source_zones"].append(source(zone))
        if is_indep:
            match["independent_source_count"] = int(match.get("independent_source_count") or 1) + 1

        if strict_ov:
            # Expand cluster bounds only if it doesn't turn into a runaway mega-zone (> 2.6x anchor ATR)
            cand_lo = min(match["cluster_low"], zone["low"])
            cand_hi = max(match["cluster_high"], zone["high"])
            anchor_atr = float(match.get("source_atr") or zone.get("source_atr") or 1.0)
            anchor_w = float(match["anchor_bounds"]["high"]) - float(match["anchor_bounds"]["low"])
            if (cand_hi - cand_lo) <= max(2.6 * anchor_atr, anchor_w * 1.65):
                match["cluster_low"] = cand_lo
                match["cluster_high"] = cand_hi
            else:
                match["merged_nearby"] = True
        else:
            match["merged_nearby"] = True

        new_tf = zone["timeframe"] not in match["timeframes"]
        if new_tf:
            match["timeframes"] = sorted(
                match["timeframes"] + [zone["timeframe"]],
                key=lambda t: TIMEFRAMES.index(t) if t in TIMEFRAMES else 99,
            )
            # Award MTF bonus ONLY when the new timeframe brings a qualifying independent zone
            if is_indep and zone.get("evidence_qualified"):
                tf_bonus = (9.0 if len(match["timeframes"]) == 2 else 5.0) if strict_ov else 3.0
                match["score"] = compress_evidence_score(match["score"] + tf_bonus)
                if "MTF_CONFLUENCE" not in match["evidence_tags"]:
                    match["evidence_tags"].append("MTF_CONFLUENCE")
        if zone.get("zone_state") == "TESTING_NOW":
            match["zone_state"] = "TESTING_NOW"
        # Only append anchors that actually sit inside the parent zone bounds and aren't duplicates
        existing_anchor_keys = {(round(float(a["price"]), 4), a["label"]) for a in match["anchors"]}
        for a in zone.get("anchors", []):
            ak = (round(float(a["price"]), 4), a["label"])
            if match["low"] <= a["price"] <= match["high"] and ak not in existing_anchor_keys:
                match["anchors"].append(a)
                existing_anchor_keys.add(ak)
        if zone_gap(zone, match["anchor_bounds"]) <= 0:
            _boost_refined(match, zone)
        if match.get("nested_refinement") and "NESTED_REFINEMENT" not in match["evidence_tags"]:
            match["evidence_tags"].append("NESTED_REFINEMENT")
            match["score"] = compress_evidence_score(match["score"] + 5.0)
        # Merge strong tags (avoid duplicating identical tags)
        for tag in zone.get("evidence_tags", []):
            if tag in ("BOS", "FVG_FRESH", "ORDER_BLOCK", "VOLUME_EXPANSION", "LIQUIDITY_SWEEP", "REJECTION", "INDUCEMENT", "BREAKER_FLIP") and tag not in match["evidence_tags"]:
                match["evidence_tags"].append(tag)
        match["evidence_qualified"] = bool(match.get("evidence_qualified") or zone.get("evidence_qualified"))
        match["strength_label"] = ("STRONG" if match["score"] >= MIN_STRONG_ENTRY_STRENGTH else
                                   "MODERATE" if match["score"] >= 50 else "WEAK")
        match["volume_expanded"] = bool(match.get("volume_expanded") or zone.get("volume_expanded"))
        match["fvg_unmitigated"] = bool(match.get("fvg_unmitigated") or zone.get("fvg_unmitigated"))

    # Pass 2: re-verify edge-to-edge cluster & final-entry independence across ALL kept zones
    final: List[dict] = []
    for item in kept:  # already strongest first
        entry = select_entry(item, item["side"])[0]
        twin = None
        twin_ov = False
        for k in final:
            k_entry = select_entry(k, k["side"])[0]
            local_gap = max(min_gap, 0.35 * min(float(item.get("source_atr") or 0), float(k.get("source_atr") or 0)))
            is_match, is_ov = _same_price_cluster(
                _cluster_box(item), _cluster_box(k), item["anchor_bounds"], k["anchor_bounds"],
                entry, k_entry, local_gap,
            )
            if is_match:
                twin = k
                twin_ov = is_ov
                break
        if twin is None:
            final.append(item)
            continue
        twin["source_zones"] += item["source_zones"]
        twin["independent_source_count"] = len({
            (s.get("timeframe"), s.get("origin_datetime"))
            for s in twin["source_zones"] if s.get("origin_datetime") is not None
        }) or 1
        if twin_ov:
            anchor_atr = float(twin.get("source_atr") or item.get("source_atr") or 1.0)
            anchor_w = float(twin["anchor_bounds"]["high"]) - float(twin["anchor_bounds"]["low"])
            cand_lo = min(twin["cluster_low"], item["cluster_low"])
            cand_hi = max(twin["cluster_high"], item["cluster_high"])
            if (cand_hi - cand_lo) <= max(2.6 * anchor_atr, anchor_w * 1.65):
                twin["cluster_low"] = cand_lo
                twin["cluster_high"] = cand_hi
            if item.get("nested_refinement") and not twin.get("nested_refinement"):
                twin["nested_refinement"] = True
                twin["refined_low"] = item["refined_low"]
                twin["refined_high"] = item["refined_high"]
                if "NESTED_REFINEMENT" not in twin["evidence_tags"]:
                    twin["evidence_tags"].append("NESTED_REFINEMENT")
                    twin["score"] = compress_evidence_score(twin["score"] + 5.0)
        else:
            twin["merged_nearby"] = True
        existing_anchor_keys = {(round(float(a["price"]), 4), a["label"]) for a in twin["anchors"]}
        for a in item.get("anchors", []):
            ak = (round(float(a["price"]), 4), a["label"])
            if twin["low"] <= a["price"] <= twin["high"] and ak not in existing_anchor_keys:
                twin["anchors"].append(a)
                existing_anchor_keys.add(ak)
        added_tf = False
        for tf_name in item.get("timeframes", []):
            if tf_name not in twin["timeframes"]:
                twin["timeframes"] = sorted(
                    twin["timeframes"] + [tf_name],
                    key=lambda t: TIMEFRAMES.index(t) if t in TIMEFRAMES else 99,
                )
                added_tf = True
        if added_tf and item.get("evidence_qualified"):
            tf_bonus = (9.0 if len(twin["timeframes"]) == 2 else 5.0) if twin_ov else 3.0
            twin["score"] = compress_evidence_score(twin["score"] + tf_bonus)
            if "MTF_CONFLUENCE" not in twin["evidence_tags"]:
                twin["evidence_tags"].append("MTF_CONFLUENCE")
        for tag in item.get("evidence_tags", []):
            if tag in ("BOS", "FVG_FRESH", "ORDER_BLOCK", "VOLUME_EXPANSION", "LIQUIDITY_SWEEP", "REJECTION", "INDUCEMENT", "BREAKER_FLIP") and tag not in twin["evidence_tags"]:
                twin["evidence_tags"].append(tag)
        twin["evidence_qualified"] = bool(twin.get("evidence_qualified") or item.get("evidence_qualified"))
        twin["volume_expanded"] = bool(twin.get("volume_expanded") or item.get("volume_expanded"))
        twin["fvg_unmitigated"] = bool(twin.get("fvg_unmitigated") or item.get("fvg_unmitigated"))
        twin["strength_label"] = ("STRONG" if twin["score"] >= MIN_STRONG_ENTRY_STRENGTH else
                                  "MODERATE" if twin["score"] >= 50 else "WEAK")
        if item.get("zone_state") == "TESTING_NOW":
            twin["zone_state"] = "TESTING_NOW"
    kept = final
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


def displacement_score(candles: List[dict], volatility: float, side: str,
                       start_idx: Optional[int] = None) -> float:
    if len(candles) < 2 or volatility <= 0:
        return 0.0
    if start_idx is not None:
        sample = candles[max(0, start_idx):]
    else:
        sample = candles[-3:]
    if not sample:
        return 0.0
    directional = [
        c for c in sample
        if (c["close"] > c["open"] if side == "BUY" else c["close"] < c["open"])
        and candle_body_ratio(c) >= 0.45
    ]
    if not directional:
        return 0.0
    largest = max(abs(c["close"] - c["open"]) for c in directional)
    return round(min(1.0, largest / max(volatility * 0.85, 1e-9)), 3)


def confirmation_evidence(candles: List[dict], zone: dict, side: str,
                          volatility: float, liquidity: dict,
                          directional_bias: str = "NEUTRAL") -> dict:
    buy = side == "BUY"
    lookback = max(5, CONFIRMATION_LOOKBACK_BARS)
    recent = candles[-lookback:]
    touch_offsets = [i for i, c in enumerate(recent)
                     if c["low"] <= zone["high"] and c["high"] >= zone["low"]]
    touched = bool(touch_offsets) or zone.get("zone_state") == "TESTING_NOW"
    bars_since_touch = (len(recent) - 1 - touch_offsets[-1]) if touch_offsets else (0 if touched else None)
    last = candles[-1]
    reaction_window = recent[touch_offsets[0]:] if touch_offsets else [last]
    touch_abs = (len(candles) - len(recent) + touch_offsets[0]) if touch_offsets else (len(candles) - 1)
    # If price closed beyond the zone extreme AFTER touching it, prior wick rejection is invalidated.
    invalidated_after_touch = bool(touch_offsets) and any(
        (c["close"] < zone["low"] - volatility * 0.05) if buy else (c["close"] > zone["high"] + volatility * 0.05)
        for c in reaction_window
    )
    engulf = 0.0
    micro_mss = False
    if invalidated_after_touch:
        rejection = 0.0
        disp = 0.0
        bos_confirmed = False
        choch_confirmed = False
        recent_event_end, recent_event = None, {}
    else:
        valid_reaction = [
            c for c in reaction_window
            if ((c["close"] >= zone["low"] - volatility * 0.05) if buy else (c["close"] <= zone["high"] + volatility * 0.05))
        ] or [last]
        rejection = max(rejection_strength(c, side) for c in valid_reaction)
        start_abs = max(1, touch_abs)
        for idx in range(start_abs, len(candles)):
            engulf = max(engulf, engulfing_strength(candles[idx - 1], candles[idx], side))
        # Strict post-touch displacement (fixes v9.0 reading pre-touch candles or ignoring bars 4-8 ago)
        disp = displacement_score(candles, volatility, side, start_idx=touch_abs if touched else None)
        expected_bos = "BULLISH_BOS" if buy else "BEARISH_BOS"
        expected_choch = "BULLISH_CHOCH" if buy else "BEARISH_CHOCH"
        # Strict post-touch causality: only count BOS/CHoCH occurring at or after touch_abs + 1
        scan_start = max(touch_abs + 1, len(candles) - 5) if touched else max(2, len(candles) - 5)
        recent_structure = [(end, structure_summary(candles[:end]))
                            for end in range(scan_start, len(candles) + 1)]
        bos_events = [(end, item) for end, item in recent_structure if item.get("bos") == expected_bos]
        choch_events = [(end, item) for end, item in recent_structure if item.get("choch") == expected_choch]
        bos_confirmed = bool(bos_events)
        choch_confirmed = bool(choch_events)
        event_matches = choch_events or bos_events
        recent_event_end, recent_event = event_matches[-1] if event_matches else (None, {})
        # Fast internal Market Structure Shift (pivots 2,2) strictly AFTER touching the zone
        if touched and len(candles) >= 10:
            mh, ml = pivots(candles[:-1], 2, 2)
            m_pts = [p for p in (mh if buy else ml) if p["index"] < touch_abs]
            if m_pts:
                m_lvl = m_pts[-1]["price"]
                micro_mss = any(
                    ((candles[k]["close"] > m_lvl and candles[k]["close"] > candles[k]["open"]) if buy
                     else (candles[k]["close"] < m_lvl and candles[k]["close"] < candles[k]["open"]))
                    for k in range(touch_abs, len(candles))
                )
    expected_sweep = "SELL_SIDE_SWEPT" if buy else "BUY_SIDE_SWEPT"
    by_side = liquidity.get("recent_sweeps_by_side") or {}
    sweep = by_side.get(expected_sweep) or liquidity.get("recent_sweep") or {}
    sweep_level = sweep.get("level")
    zone_band = max(zone["high"] - zone["low"], 0.0)
    near_tol = max(volatility * 2.0, zone_band)
    sweep_near_zone = bool(
        sweep_level is not None and
        (zone["low"] - near_tol) <= float(sweep_level) <= (zone["high"] + near_tol)
    )
    sweep_confirmed = bool(not invalidated_after_touch and sweep.get("side") == expected_sweep and sweep_near_zone)
    if not choch_confirmed and touched and sweep_confirmed and (bos_confirmed or micro_mss) and directional_bias != ("BULLISH" if buy else "BEARISH"):
        choch_confirmed = True
    rejection_ok = (rejection >= 0.55) or (engulf >= 0.60)
    displacement_ok = disp >= 0.52
    bias_aligned = directional_bias == ("BULLISH" if buy else "BEARISH")
    structure_shift = choch_confirmed or (micro_mss and displacement_ok)
    reversal_confirmed = bool(touched and not invalidated_after_touch and rejection_ok and displacement_ok and
                              sweep_confirmed and structure_shift)
    continuation_confirmed = bool(touched and not invalidated_after_touch and rejection_ok and displacement_ok and
                                  (bos_confirmed or micro_mss) and bias_aligned)
    checks = {
        "zone_touched_recently": touched and not invalidated_after_touch,
        "rejection_candle": rejection_ok,
        "directional_displacement": displacement_ok,
        "fresh_bos": bos_confirmed,
        "fresh_choch": choch_confirmed,
        "fresh_micro_mss": micro_mss,
        "liquidity_sweep": sweep_confirmed,
        "higher_timeframe_alignment": bias_aligned
    }
    weights = {
        "zone_touched_recently": 0.10, "rejection_candle": 0.15,
        "directional_displacement": 0.13, "fresh_bos": 0.13,
        "fresh_choch": 0.14, "fresh_micro_mss": 0.10,
        "liquidity_sweep": 0.13, "higher_timeframe_alignment": 0.12
    }
    score = sum(weights[k] for k, passed in checks.items() if passed)
    setup_type = "REVERSAL" if reversal_confirmed else (
        "CONTINUATION" if continuation_confirmed else "UNCONFIRMED")
    return {
        "checks": checks,
        "confirmation_score": round(score, 2),
        "score_note": "Technical evidence score only; not a win probability.",
        "rejection_strength": rejection,
        "engulfing_strength": engulf,
        "displacement_strength": disp,
        "invalidated_after_touch": invalidated_after_touch,
        "sweep_near_zone": sweep_near_zone,
        "bars_since_last_zone_touch": bars_since_touch,
        "structure_event": recent_event.get("bos") or recent_event.get("choch") or ("MICRO_MSS" if micro_mss else None),
        "structure_event_age_candles": (len(candles) - recent_event_end) if recent_event_end else (0 if micro_mss else None),
        "recent_liquidity_sweep": sweep if sweep else None,
        "setup_type": setup_type,
        "reversal_confirmed": reversal_confirmed,
        "continuation_confirmed": continuation_confirmed,
        "confirmed": reversal_confirmed or continuation_confirmed
    }


def select_targets(side: str, zone: dict, entry: float,
                   levels: List[dict], risk: Optional[float] = None) -> Tuple[List[dict], Optional[dict]]:
    """TP1..TP3 = real observed structural levels ahead of the zone in order.
    If the nearest strong barrier is unrealistically far (> INTERMEDIATE_TP_RR_THRESHOLD * risk),
    uses the nearest REAL holding 1h/4h barrier with strength >= INTERMEDIATE_LEVEL_SCORE
    (and RR >= MIN_TARGET_RR) as TP1 so reversal targets remain realistic and never invented."""
    up = side == "BUY"
    ahead = levels_beyond(levels, zone["high"] if up else zone["low"], up)
    strong_targets: List[dict] = []
    intermediate_candidates: List[dict] = []
    obstacle = None
    for level in ahead:
        # v9.2: ignore zone-only levels that come purely from same-side zones (not real opposing barriers)
        z_sides = set(level.get("zone_sides") or [])
        if level.get("zone_only") and z_sides and z_sides == {side}:
            continue
        price = float(level["low"] if up else level["high"])  # first touch of the level
        if up and price <= max(float(zone["high"]), float(entry)):
            continue
        if not up and price >= min(float(zone["low"]), float(entry)):
            continue
        dist = abs(price - entry)
        tfs = set(level.get("timeframes", []))
        if level["is_strong"]:
            if strong_targets and abs(price - strong_targets[-1]["price"]) <= DUPLICATE_GAP_MIN:
                strong_targets[-1]["reason_ar"] += f" | ومعه حتى {fmt_price(price)}: {level['reason_ar']}"
                continue
            strong_targets.append({
                "price": round(price, 5),
                "points": round(dist, 2), "reason_ar": level["reason_ar"],
                "timeframes": level["timeframes"], "level_strength": level["strength"],
                "nature": ("مستوى انعكاس محتمل" if level["strength"] >= 60 else "هدف محتمل")})
            if len(strong_targets) == 3:
                break
        else:
            if not strong_targets and obstacle is None:
                obstacle = {"price": round(price, 5), "source": level["reason_ar"],
                            "points": round(dist, 2), "role": "WATCH_LEVEL_NOT_A_TARGET"}
            if (risk is not None and risk > 1e-9
                    and level.get("strength", 0) >= INTERMEDIATE_LEVEL_SCORE
                    and (tfs & {"15min", "1h", "4h", "1day", "1week"})
                    and dist >= MIN_TARGET_RR * risk
                    and dist <= MAX_RELIABLE_RR * risk):
                intermediate_candidates.append({
                    "price": round(price, 5),
                    "points": round(dist, 2),
                    "reason_ar": level["reason_ar"] + " (حاجز هيكلي قريب)",
                    "timeframes": level["timeframes"], "level_strength": level["strength"],
                    "nature": "هدف أول واقعي مرصود"})

    targets: List[dict] = []
    # Insert nearest real intermediate barrier as TP1 if first strong barrier is absent or > threshold R
    use_intermediate = False
    if intermediate_candidates and risk is not None and risk > 1e-9:
        if not strong_targets or (strong_targets[0]["points"] / risk) > INTERMEDIATE_TP_RR_THRESHOLD:
            use_intermediate = True
    if use_intermediate:
        first = intermediate_candidates[0]
        targets.append(dict(first, name="TP1"))
        remaining = sorted(
            [ic for ic in intermediate_candidates[1:] if abs(ic["price"] - first["price"]) > DUPLICATE_GAP_MIN]
            + [st for st in strong_targets if abs(st["price"] - first["price"]) > DUPLICATE_GAP_MIN],
            key=lambda x: x["points"],
        )
        for nxt in remaining:
            if len(targets) >= 3:
                break
            if all(abs(nxt["price"] - existing["price"]) > DUPLICATE_GAP_MIN for existing in targets):
                targets.append(dict(nxt, name=f"TP{len(targets) + 1}"))
        # Clear weak obstacle if it became TP1
        if obstacle and abs(obstacle["price"] - first["price"]) < 1e-3:
            obstacle = None
    else:
        for i, st in enumerate(strong_targets[:3], 1):
            targets.append(dict(st, name=f"TP{i}"))
    return targets, obstacle




def build_price_path(current: float, levels: List[dict], structure: dict) -> dict:
    def steps(up: bool) -> List[dict]:
        return [{"level": x["low"] if up else x["high"], "reason": x["reason_ar"],
                 "timeframe": "+".join(x["timeframes"])} for x in levels_beyond(levels, current, up)][:6]
    high = (structure.get("swing_high") or {}).get("price")
    low = (structure.get("swing_low") or {}).get("price")
    return {
        "current_price": round(current, 5),
        "bullish_scenario": {
            "trigger": f"إغلاق 15د أعلى القمة المؤكدة {fmt_price(high)}" if high else "لا توجد قمة مؤكدة",
            "possible_path": steps(True),
            "invalidation": f"إغلاق 15د أسفل القاع المؤكد {fmt_price(low)}" if low else "لا يوجد قاع مؤكد"},
        "bearish_scenario": {
            "trigger": f"إغلاق 15د أسفل القاع المؤكد {fmt_price(low)}" if low else "لا يوجد قاع مؤكد",
            "possible_path": steps(False),
            "invalidation": f"إغلاق 15د أعلى القمة المؤكدة {fmt_price(high)}" if high else "لا توجد قمة مؤكدة"},
        "directional_note": "المسار من مستويات مرصودة فقط؛ ليس توقعًا مضمونًا."
    }



def build_scenario_ladder(current: float, liquidity: dict,
                          buy_zones: List[dict], sell_zones: List[dict],
                          per_tf: Dict[str, dict], price_path: dict) -> dict:
    """Descriptive, conditional market map for research and paper review only."""
    pools = list(liquidity.get("higher_timeframe_pools", []))
    pools += list(liquidity.get("equal_highs", []))
    pools += list(liquidity.get("equal_lows", []))
    unique = {}
    for pool in (p for p in pools if not p.get("swept")):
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
                             primary_candles: List[dict], levels: List[dict],
                             directional_bias: str,
                             timeframe_analysis: Optional[dict] = None,
                             data_blocked: bool = False,
                             dealing_range: Optional[dict] = None,
                             ref_levels: Optional[dict] = None,
                             spread_usd: Optional[float] = None,
                             liquidity_report: Optional[dict] = None) -> dict:
    """One independent opportunity: entry, stop and targets are fixed here and never rewritten."""
    low, high = float(zone["low"]), float(zone["high"])
    if volatility <= 0 or high <= low:
        return {}
    buy = side == "BUY"
    entry, entry_method, entry_evidence = select_entry(zone, side)
    evidence = confirmation_evidence(primary_candles, zone, side, volatility, liquidity, directional_bias)
    source_atr = float(zone.get("source_atr") or volatility)
    spread = float(DEFAULT_SPREAD_USD if spread_usd is None else spread_usd) + float(DEFAULT_SLIPPAGE_USD)
    stop, refined_stop, stop_basis, risk, refined_risk, targets, obstacle = None, None, None, None, None, [], None
    net_rr, refined_net_rr = None, None
    stop_liq_protected, protected_pool_price = False, None
    refined_stop_note = None
    # v9.4: collect unswept liquidity pools on the stop side so SL never sits right in front of equal highs/lows
    side_pools: List[float] = []
    if liquidity_report:
        key_p = "sell_side" if buy else "buy_side"
        for p in (liquidity_report.get(key_p) or []) + (liquidity_report.get("equal_lows" if buy else "equal_highs") or []):
            if not p.get("swept") and p.get("price") is not None:
                side_pools.append(float(p["price"]))
    for p in ((liquidity or {}).get("equal_lows" if buy else "equal_highs") or []) + ((liquidity or {}).get("higher_timeframe_pools") or []):
        if p.get("swept") or p.get("price") is None:
            continue
        p_type = p.get("type", "")
        if (buy and p_type in ("EQUAL_LOWS", "SWING_LOW")) or (not buy and p_type in ("EQUAL_HIGHS", "SWING_HIGH")):
            side_pools.append(float(p["price"]))
    if entry is not None:
        extreme = float(zone.get("cluster_low", low) if buy else zone.get("cluster_high", high))
        buffer = max(source_atr * STOP_BUFFER_ATR, spread * 3.0)
        stop_anchor = extreme
        # Check for unswept liquidity right at or just beyond the zone extreme (sweep hazard)
        near_pool_pad = source_atr * LIQUIDITY_STOP_PROTECT_ATR
        hazard_pools = [
            p for p in side_pools
            if ((extreme - near_pool_pad <= p <= entry) if buy else (entry <= p <= extreme + near_pool_pad))
        ]
        if hazard_pools:
            guard_pool = min(hazard_pools) if buy else max(hazard_pools)
            if (buy and guard_pool <= extreme) or (not buy and guard_pool >= extreme):
                stop_anchor = guard_pool
                stop_liq_protected = True
                protected_pool_price = round(guard_pool, 5)
                buffer = max(buffer, volatility * 0.35)
        stop = round(stop_anchor - buffer if buy else stop_anchor + buffer, 5)
        raw_risk = abs(entry - stop)
        risk = raw_risk if raw_risk > 1e-9 else None
        if zone.get("nested_refinement"):
            r_lo = float(zone.get("refined_low", low))
            r_hi = float(zone.get("refined_high", high))
            r_width = r_hi - r_lo
            min_safe_w = max(MIN_REFINED_POCKET_ATR * volatility, spread * MIN_REFINED_POCKET_SPREAD_MULT, 1.0)
            r_ext = r_lo if buy else r_hi
            r_buf = max(volatility * 0.35, spread * 3.0)
            cand_r_stop = round(r_ext - r_buf if buy else r_ext + r_buf, 5)
            # v9.4 safety: NEVER place refined SL inside parent zone behind unswept liquidity or off a tiny sliver
            entry_in_refined = (r_lo - spread <= entry <= r_hi + spread)
            pool_between = any(
                (cand_r_stop <= p <= entry) if buy else (entry <= p <= cand_r_stop)
                or (buy and stop < p <= r_ext) or (not buy and r_ext <= p < stop)
                for p in side_pools
            )
            inside_parent_zone = (buy and cand_r_stop > low) or (not buy and cand_r_stop < high)
            if r_width < min_safe_w:
                refined_stop_note = "تم إخفاء الوقف الدقيق لأن الجيب المتداخل ضيق جدًا مقارنة بحركة الذهب/السبريد."
            elif not entry_in_refined:
                refined_stop_note = "تم إخفاء الوقف الدقيق لأن سعر الدخول خارج الجيب المتداخل."
            elif pool_between or inside_parent_zone:
                refined_stop_note = "تم إخفاء الوقف الدقيق لأنه يقع داخل المنطقة الأم أو قبل سيولة غير مسحوبة (مخاطرة ضرب وقف)."
            elif (buy and stop < cand_r_stop < entry) or (not buy and entry < cand_r_stop < stop):
                refined_stop = cand_r_stop
                refined_risk = abs(entry - refined_stop)
        stop_basis = (
            f"خلف سيولة نشطة عند {fmt_price(protected_pool_price)} لحماية الوقف من سحب السيولة + هامش أمان"
            if stop_liq_protected else
            f"خلف {'أدنى' if buy else 'أعلى'} نقطة في مصدر المنطقة {fmt_price(extreme)} "
            f"(كسرها يلغي فكرة {'الطلب' if buy else 'العرض'}) + هامش {STOP_BUFFER_ATR} ATR"
        )
        targets, obstacle = select_targets(side, zone, entry, levels, risk=risk)
        for t in targets:
            t["rr"] = round(t["points"] / risk, 2) if risk is not None else None
            if risk is not None and risk > 1e-9:
                net_reward = max(0.0, t["points"] - spread)
                t["net_rr"] = round(net_reward / (risk + spread * 0.5), 2)
        if targets and risk is not None and risk > 1e-9:
            net_rr = targets[0].get("net_rr")
            if refined_risk is not None and refined_risk > 1e-9:
                refined_net_rr = round(max(0.0, targets[0]["points"] - spread) / (refined_risk + spread * 0.5), 2)
    ref_confluences: List[str] = []
    if ref_levels and ref_levels.get("all_levels"):
        ref_tol = max(0.35 * source_atr, (high - low) * 0.25)
        for rl in ref_levels["all_levels"]:
            if rl["side"] == side and (low - ref_tol) <= rl["price"] <= (high + ref_tol):
                ref_confluences.append(rl["name"])
    expected = "BULLISH" if buy else "BEARISH"
    rows, aligned, opposed, contradictory = {}, [], [], []
    for tf in TIMEFRAMES:
        item = (timeframe_analysis or {}).get(tf)
        if not item:
            rows[tf] = {"available": False, "status": "DATA_UNAVAILABLE"}
            continue
        st = item.get("structure", {})
        direction = item.get("direction", st.get("direction"))
        clash = bool(item.get("structure_consistency", {}).get("contradiction"))
        if direction == expected and not clash:
            aligned.append(tf)
        elif direction in ("BULLISH", "BEARISH") and direction != expected:
            opposed.append(tf)
        if clash:
            contradictory.append(tf)
        rows[tf] = {"available": True, "direction": direction, "bos": st.get("bos"), "choch": st.get("choch"),
                    "contradiction": clash, "latest_close": item.get("latest_close"),
                    "swing_high": (st.get("swing_high") or {}).get("price"),
                    "swing_low": (st.get("swing_low") or {}).get("price")}
    assessed = sum(1 for r in rows.values() if r["available"])
    ref = entry if entry is not None else (high if buy else low)
    distance = abs(current - ref)
    checks = evidence.get("checks", {})
    rr = targets[0]["rr"] if targets else None
    dr_ratio = zone_range_ratio((low + high) / 2.0, dealing_range) if dealing_range else None
    dr_zone = ("DISCOUNT" if dr_ratio is not None and dr_ratio <= 0.45
               else "PREMIUM" if dr_ratio is not None and dr_ratio >= 0.55
               else "EQUILIBRIUM" if dr_ratio is not None else "UNKNOWN")
    in_ote = bool(dr_ratio is not None and ((buy and 0.18 <= dr_ratio <= 0.40) or (not buy and 0.60 <= dr_ratio <= 0.82)))
    tags_out = list(zone.get("evidence_tags", []))
    if any(x in ref_confluences for x in ("PDH", "PDL")) and "PDH_PDL_CONFLUENCE" not in tags_out:
        tags_out.append("PDH_PDL_CONFLUENCE")
    if any(x in ref_confluences for x in ("PWH", "PWL")) and "PWH_PWL_CONFLUENCE" not in tags_out:
        tags_out.append("PWH_PWL_CONFLUENCE")
    if any(x in ref_confluences for x in ("ASIAN_HIGH", "ASIAN_LOW")) and "ASIAN_RANGE_CONFLUENCE" not in tags_out:
        tags_out.append("ASIAN_RANGE_CONFLUENCE")
    if in_ote and "OTE_ZONE" not in tags_out:
        tags_out.append("OTE_ZONE")
    be_trigger = None
    if entry is not None and risk is not None:
        be_trigger = round(entry + risk if buy else entry - risk, 5)
    return {
        "side": side,
        "entry_label": "سعر الدخول",
        "entry_zone": {"low": round(low, 5), "high": round(high, 5)},
        "refined_zone": {"low": round(float(zone.get("refined_low", low)), 5),
                         "high": round(float(zone.get("refined_high", high)), 5)},
        "nested_refinement": bool(zone.get("nested_refinement")),
        "entry_reference": entry,
        "entry_reference_method": entry_method,
        "entry_evidence": entry_evidence,
        "distance_from_current": round(distance, 5),
        "distance_atr": round(distance / volatility, 2),
        "distance_source_atr": round(distance / source_atr, 2),
        "stop_loss_reference": stop,
        "stop_liquidity_protected": stop_liq_protected,
        "protected_liquidity_price": protected_pool_price,
        "refined_stop_loss": refined_stop,
        "refined_stop_note": refined_stop_note,
        "stop_basis": stop_basis,
        "risk_points": round(risk, 5) if risk else None,
        "refined_risk_points": round(refined_risk, 5) if refined_risk else None,
        "spread_cost_usd": round(spread, 3),
        "targets": targets,
        "target_method": "NEXT_STRONG_STRUCTURE_LEVELS" if targets else "NO_VALID_OBSERVED_TARGET",
        "first_obstacle": obstacle,
        "first_target_rr": rr,
        "first_target_net_rr": net_rr,
        "refined_net_rr": refined_net_rr,
        "rr_reliable": bool(rr is not None and MIN_TARGET_RR <= rr <= MAX_RELIABLE_RR),
        "source_atr": round(source_atr, 5),
        "raw_zone_score": zone.get("raw_zone_score", zone["score"]),
        "zone_score": zone["score"],
        "score_adjustments": [],
        "zone_state": zone.get("zone_state", "PENDING"),
        "evidence_tags": tags_out,
        "evidence_qualified": bool(zone.get("evidence_qualified")),
        "zone_timeframes": list(zone.get("timeframes", [])),
        "source_zones": zone.get("source_zones", []),
        "anchor_bounds": dict(zone.get("anchor_bounds", {"low": low, "high": high})),
        "cluster_bounds": {"low": zone.get("cluster_low", low), "high": zone.get("cluster_high", high)},
        "origin_datetime": zone.get("origin_datetime"),
        "origin_rsi": zone.get("origin_rsi"),
        "volume_ratio": zone.get("volume_ratio"),
        "volume_expanded": bool(zone.get("volume_expanded")),
        "fvg_unmitigated": bool(zone.get("fvg_unmitigated")),
        "dealing_range_ratio": round(dr_ratio, 3) if dr_ratio is not None else None,
        "dealing_range_zone": dr_zone,
        "in_ote_zone": in_ote,
        "reference_confluences": ref_confluences,
        "trade_management": {
            "breakeven_trigger": be_trigger,
            "partial_close_at_tp1_pct": 50,
            "early_invalidation": (f"إغلاق شمعة 15د {'تحت' if buy else 'فوق'} "
                                   f"{fmt_price(low if buy else high)} يلغي فكرة الأمر المعلق قبل لمس الدخول"),
        },
        "timeframe_analysis": rows,
        "timeframe_alignment": {
            "expected_direction": expected, "aligned_timeframes": len(aligned),
            "assessed_timeframes": assessed,
            "alignment_ratio": round(len(aligned) / assessed, 3) if assessed else 0.0,
            "contradictory_timeframes": len(contradictory), "aligned_names": aligned,
            "opposed_names": opposed, "contradictory_names": contradictory},
        "confirmation": evidence,
        "conditions_met": [CHECK_AR[k] for k in CHECK_AR if checks.get(k)],
        "conditions_missing": [CHECK_AR[k] for k in CHECK_AR if not checks.get(k)],
        "directional_alignment": directional_bias == expected,
        "zone_age_candles": zone.get("age_candles"), "zone_tests": zone.get("tests"),
        "reference_basis": "DEMAND_SUPPLY_ZONE",
        "status": "PAPER_RESEARCH_ONLY_NOT_AN_EXECUTION_SIGNAL",
        "limitations": ["التقييم الفني ليس احتمال ربح.", "الأهداف مستويات هيكلية مرصودة فقط."]
    }




def build_candidate_map(current: float, volatility: float,
                        buy_zones: List[dict], sell_zones: List[dict],
                        liquidity: dict, primary_candles: List[dict],
                        directional_bias: str,
                        timeframe_analysis: Optional[dict] = None,
                        data_blocked: bool = False,
                        conditions: Optional[dict] = None,
                        levels: Optional[List[dict]] = None,
                        operational_bias: str = "NEUTRAL",
                        dealing_range: Optional[dict] = None,
                        ref_levels: Optional[dict] = None,
                        spread_usd: Optional[float] = None,
                        liquidity_report: Optional[dict] = None) -> dict:
    out = {"mode": "ONE_DECISION_PIPELINE",
           "selection_policy": "منطقة واحدة مستقلة لكل مصدر سعري؛ التأهيل ببوابات أدلة وليس بالدرجة وحدها."}
    for key, side, zones in (("buy", "BUY", buy_zones), ("sell", "SELL", sell_zones)):
        items = [build_research_candidate(z, side, current, volatility, liquidity, primary_candles,
                                          levels or [], directional_bias, timeframe_analysis, data_blocked,
                                          dealing_range=dealing_range, ref_levels=ref_levels,
                                          spread_usd=spread_usd, liquidity_report=liquidity_report)
                 for z in zones]
        items = [x for x in items if x]
        for item in items:
            raw_w = (item["entry_zone"]["high"] - item["entry_zone"]["low"]) / item["source_atr"]
            item["width_atr_raw"] = raw_w
            item["wide_zone"] = raw_w > 1.3
            _apply_context_score_adjustments(item, directional_bias, conditions,
                                             operational_bias=operational_bias,
                                             dealing_range=dealing_range)
            item.update(grade_candidate(item, conditions))
            item["tier"] = classify_candidate_tier(item, conditions, data_blocked)
        out[key] = {"ranked_candidates": items, "candidate_count": len(items)}
    return out




def zone_gap(a: dict, b: dict) -> float:
    """Edge-to-edge distance between two zones; negative or zero = overlap/touch."""
    return max(float(a["low"]), float(b["low"])) - min(float(a["high"]), float(b["high"]))


def arbitrate_candidates(candidate_map: dict, atr15: float,
                         straddling_zones: Optional[List[dict]] = None,
                         atr1h: float = 0.0, bias: str = "NEUTRAL",
                         data_blocked: bool = False) -> dict:
    """Single decision point: independence, BUY/SELL conflict, qualification, ranking."""
    conflicts: List[dict] = []
    every: List[dict] = []
    reach_unit = 4 * float(atr1h or atr15 or 1)
    for key in ("buy", "sell"):
        for n, c in enumerate(candidate_map.get(key, {}).get("ranked_candidates", []), 1):
            c["zone_id"] = f"{key.upper()}-{n}"
            reach = 1.0 / (1.0 + c["distance_from_current"] / reach_unit)
            c["proximity_score"] = round(100.0 * reach, 1)
            c["selection_score"] = round(0.80 * c["zone_score"] + 20.0 * reach, 3)
            c["lifecycle"] = {"status": "ACCEPTED", "reason_ar": "منطقة مستقلة", "related_zone_id": None}
            every.append(c)

    def mark(c: dict, status: str, reason: str, ref: Optional[str] = None) -> None:
        c["lifecycle"] = {"status": status, "reason_ar": reason, "related_zone_id": ref}

    for c in every:
        z = c["entry_zone"]
        raw_w = c.get("width_atr_raw", (z["high"] - z["low"]) / c["source_atr"])
        if raw_w > MAX_ZONE_WIDTH_ATR:
            mark(c, "EXCLUDED_WIDTH", f"عرض المنطقة أكبر من {MAX_ZONE_WIDTH_ATR} ATR لفريمها")
        elif c.get("distance_source_atr") is not None and c["distance_source_atr"] > MAX_MONITOR_SOURCE_ATR:
            mark(c, "EXCLUDED_DISTANCE", f"خارج نطاق المراقبة (أبعد من {MAX_MONITOR_SOURCE_ATR} ATR لفريمها)")
        elif c.get("distance_source_atr") is None and c["distance_atr"] > MAX_MONITOR_ZONE_DISTANCE_ATR:
            mark(c, "EXCLUDED_DISTANCE", "خارج نطاق المراقبة")

    def conflict_strength(c: dict) -> float:
        expected = "BULLISH" if c["side"] == "BUY" else "BEARISH"
        with_bias = bias == expected
        against_bias = bias in ("BULLISH", "BEARISH") and bias != expected
        tfs = set(c.get("zone_timeframes", []))
        tf_bonus = 7.0 if "4h" in tfs else 3.5 if "1h" in tfs else 0.0
        confirmed_bonus = 10.0 if c.get("confirmation", {}).get("confirmed") else 0.0
        bias_bonus = 4.0 if with_bias else -4.0 if against_bias else 0.0
        tests_penalty = 2.5 * float(c.get("zone_tests") or 0)
        qual_bonus = 6.0 if c.get("evidence_qualified") else 0.0
        return float(c.get("zone_score") or 0) + tf_bonus + confirmed_bonus + bias_bonus + qual_bonus - tests_penalty

    # v9.6: ATR-based BUY/SELL overlap & near-conflict window (no fixed $ hacks)
    cross_conflict_gap = max(
        CONFLICT_GAP_ATR * float(atr15 or 0.0),
        CONFLICT_GAP_ATR_1H * float(atr1h or 0.0),
        0.0,
    )
    live = [c for c in every if c["lifecycle"]["status"] == "ACCEPTED"]
    pairs = []
    for b in (c for c in live if c["side"] == "BUY"):
        for s in (c for c in live if c["side"] == "SELL"):
            gap = zone_gap(b["entry_zone"], s["entry_zone"])
            if gap <= cross_conflict_gap:
                pairs.append((gap, b, s))
    pairs.sort(key=lambda item: (item[0], -max(conflict_strength(item[1]), conflict_strength(item[2]))))

    for gap, b, s in pairs:
        if b["lifecycle"]["status"] != "ACCEPTED" or s["lifecycle"]["status"] != "ACCEPTED":
            continue
        b_str = conflict_strength(b)
        s_str = conflict_strength(s)
        diff = abs(b_str - s_str)
        winner, loser = (b, s) if b_str >= s_str else (s, b)
        can_resolve = diff >= CONFLICT_RESOLVE_MARGIN and winner.get("evidence_qualified")
        overlap_label = "تداخل" if gap <= 0 else f"تقارب خطير ({gap:.2f}$)"
        if can_resolve:
            mark(loser, "EXCLUDED_CONFLICT_LOST",
                 f"{overlap_label} مع منطقة {('شراء' if winner['side'] == 'BUY' else 'بيع')} أقوى ({winner['zone_id']}) بفارق {diff:.1f}",
                 winner["zone_id"])
            winner["conflict_note"] = f"تم حسم التعارض لصالح هذه المنطقة ضد {loser['zone_id']} (فارق قوة {diff:.1f})"
            conflicts.append({"zone_ids": [b["zone_id"], s["zone_id"]], "zone": b["entry_zone"],
                              "opposing_zone": s["entry_zone"], "gap_points": round(gap, 2),
                              "conflict_threshold": round(cross_conflict_gap, 2),
                              "winner_id": winner["zone_id"], "margin": round(diff, 1),
                              "resolution": f"RESOLVED_TO_{winner['zone_id']}"})
        else:
            unresolved_why = (f"فارق القوة {diff:.1f} < {CONFLICT_RESOLVE_MARGIN}"
                              if diff < CONFLICT_RESOLVE_MARGIN
                              else f"المنطقة الأقوى ({winner['zone_id']}) أدلتها ناقصة")
            mark(b, "CONFLICT_UNRESOLVED",
                 f"{overlap_label} شراء/بيع مع {s['zone_id']} ({unresolved_why}) — منطقة تعارض تحتاج حسم فني",
                 s["zone_id"])
            mark(s, "CONFLICT_UNRESOLVED",
                 f"{overlap_label} شراء/بيع مع {b['zone_id']} ({unresolved_why}) — منطقة تعارض تحتاج حسم فني",
                 b["zone_id"])
            conflicts.append({"zone_ids": [b["zone_id"], s["zone_id"]], "zone": b["entry_zone"],
                              "opposing_zone": s["entry_zone"], "gap_points": round(gap, 2),
                              "conflict_threshold": round(cross_conflict_gap, 2),
                              "winner_id": None, "margin": round(diff, 1),
                              "reason": unresolved_why,
                              "resolution": "UNRESOLVED"})

    for c in [x for x in every if x["lifecycle"]["status"] == "ACCEPTED"]:
        inside = next((o for o in straddling_zones or []
                       if o["side"] != c["side"] and zone_gap(c["entry_zone"], o) <= 0), None)
        if inside:
            mark(c, "CONFLICT_UNRESOLVED", "أدلة شراء وبيع متداخلة مع منطقة معاكسة حالية — غير محسومة", None)
            conflicts.append({"zone_ids": [c["zone_id"]], "zone": c["entry_zone"],
                              "opposing_zone": {"low": inside["low"], "high": inside["high"]},
                              "winner_id": None, "margin": 0.0,
                              "resolution": "UNRESOLVED"})

    for c in every:
        status = c["lifecycle"]["status"]
        if status == "ACCEPTED":
            reasons = qualification_reasons(c, bias, data_blocked, conditions=None)
            c["qualification"] = "QUALIFIED" if not reasons else "WATCH"
            c["qualification_reasons"] = reasons
        else:
            c["qualification"] = "WATCH" if status == "CONFLICT_UNRESOLVED" else "EXCLUDED"
            c["qualification_reasons"] = [c["lifecycle"]["reason_ar"]]
        ready = c["qualification"] == "QUALIFIED"
        c["execution_status"] = ("WAITING_FOR_CONFIRMATION" if ready and not c["confirmation"]["confirmed"]
                                 else "CONDITIONALLY_CONFIRMED_NOT_AUTO_EXECUTABLE" if ready
                                 else status if status != "ACCEPTED" else "NOT_ELIGIBLE_UNDER_CURRENT_EXECUTION_FILTERS")
        c["execution_ready"] = ready and c["confirmation"]["confirmed"]
        c["execution_blockers"] = c["qualification_reasons"]
        if status not in ("ACCEPTED", "CONFLICT_UNRESOLVED"):
            # Rejected/lost areas carry NO order prices anywhere downstream.
            c.update(entry_reference=None, stop_loss_reference=None, refined_stop_loss=None,
                     targets=[], risk_points=None, refined_risk_points=None,
                     first_target_rr=None, first_target_net_rr=None, refined_net_rr=None,
                     rr_reliable=False)
            c.pop("playbook", None)
            c["tier"] = "EXCLUDED"
        elif status == "CONFLICT_UNRESOLVED":
            c["tier"] = "WATCH"
        elif not ready:
            c["tier"] = "WATCH"
        c["is_rocket_candidate"] = c["tier"] == "ROCKET"
        c["is_strong_entry_candidate"] = c["tier"] in ("ROCKET", "STRONG")
        c["discovery_status"] = c["qualification"] if status == "ACCEPTED" else status

    funnel: Dict[str, dict] = {}
    for key in ("buy", "sell"):
        side = candidate_map.get(key, {})
        items = side.get("ranked_candidates", [])
        items.sort(key=lambda c: (c["qualification"] != "QUALIFIED", -c["selection_score"], c["zone_id"]))
        accepted = [c for c in items if c["lifecycle"]["status"] == "ACCEPTED"]
        side["accepted_candidates"] = accepted
        side["qualified_candidates"] = [c for c in accepted if c["qualification"] == "QUALIFIED"]
        first = side["qualified_candidates"][0] if side["qualified_candidates"] else None
        side["primary_entry_id"] = first["zone_id"] if first else None
        side["best_research_candidate"] = accepted[0] if accepted else None
        side["nearest_candidate"] = min(accepted, key=lambda c: c["distance_atr"]) if accepted else None
        side["strong_candidates"] = [c for c in accepted if c["is_strong_entry_candidate"]]
        side["rocket_candidates"] = [c for c in accepted if c["is_rocket_candidate"]]
        side["strong_candidate_count"] = len(side["strong_candidates"])
        side["rocket_candidate_count"] = len(side["rocket_candidates"])
        counts: Dict[str, int] = {}
        for c in items:
            counts[c["lifecycle"]["status"]] = counts.get(c["lifecycle"]["status"], 0) + 1
        funnel[key] = {"detected": len(items), **counts, "qualified": len(side["qualified_candidates"])}
    candidate_map["conflicts"] = conflicts
    candidate_map["funnel"] = funnel
    return candidate_map




def unswept_swings(candles: List[dict], tf: str) -> List[dict]:
    highs, lows = pivots(candles)
    out = [{"price": p["price"], "type": "SWING_HIGH", "timeframe": tf} for p in highs
           if all(c["high"] <= p["price"] for c in candles[p["index"] + 1:])]
    out += [{"price": p["price"], "type": "SWING_LOW", "timeframe": tf} for p in lows
            if all(c["low"] >= p["price"] for c in candles[p["index"] + 1:])]
    return out






# ---------------------------------------------------------------------------
# Reversal zones: evidence first, then ONE entry taken from a real level
# ---------------------------------------------------------------------------


def _leg_evidence(candles: List[dict], i: int, side: str, volatility: float,
                  highs: List[dict], lows: List[dict],
                  mid_pivots: Optional[Tuple[List[dict], List[dict]]] = None) -> dict:
    """Evidence produced by the candle at i and the move that left it."""
    buy = side == "BUY"
    base, n = candles[i], len(candles)
    leg = candles[i + 1:i + 4]
    big_body = any(((c["close"] - c["open"]) if buy else (c["open"] - c["close"])) >= MIN_DISPLACEMENT_BODY_ATR * volatility
                   and candle_body_ratio(c) >= 0.48 for c in leg)
    net = 0.0
    if leg:
        net = (max(c["close"] for c in leg) - base["high"]) if buy else (base["low"] - min(c["close"] for c in leg))
    # Also recognize strong 2-candle institutional departure when net >= 0.55 ATR
    two_bar_body = False
    if len(leg) >= 2:
        b1 = (leg[0]["close"] - leg[0]["open"]) if buy else (leg[0]["open"] - leg[0]["close"])
        b2 = (leg[1]["close"] - leg[1]["open"]) if buy else (leg[1]["open"] - leg[1]["close"])
        two_bar_body = b1 > 0 and b2 > 0 and (b1 + b2) >= 1.25 * volatility
    displacement = bool(big_body or net >= MIN_DISPLACEMENT_NET_ATR * volatility or (two_bar_body and net > 0.55 * volatility))

    swings = highs if buy else lows
    prior = [p for p in swings if p["index"] + 3 <= i]
    bos = False
    if prior:
        level = prior[-1]["price"]
        inside = base["high"] <= level if buy else base["low"] >= level
        bos = inside and any((c["close"] > level) if buy else (c["close"] < level)
                             for c in candles[i + 1:i + 7])

    # Internal MSS (faster 2,2 swing break) when major 3,3 BOS is not present yet
    internal_mss = False
    if not bos and i >= 6:
        mh, ml = mid_pivots if mid_pivots is not None else pivots(candles[:min(n, i + 1)], 2, 2)
        m_swings = mh if buy else ml
        m_prior = [p for p in m_swings if p["index"] + 2 <= i]
        if m_prior:
            m_lvl = m_prior[-1]["price"]
            m_inside = base["high"] <= m_lvl if buy else base["low"] >= m_lvl
            internal_mss = m_inside and any((c["close"] > m_lvl) if buy else (c["close"] < m_lvl)
                                            for c in candles[i + 1:i + 5])

    fvg = None
    fvg_unmitigated = False
    fvg_fill_ratio = None
    for k in range(i + 1, min(i + 5, n - 1)):
        a, b = candles[k - 1], candles[k + 1]
        if buy and b["low"] > a["high"] and (b["low"] - a["high"]) >= 0.12 * volatility:
            fvg = (a["high"], b["low"])
            gw_f = max(b["low"] - a["high"], 1e-9)
            deep = max(((b["low"] - c["low"]) / gw_f for c in candles[k + 2:]), default=0.0)
            fvg_fill_ratio = round(max(0.0, min(1.0, deep)), 3)
            fvg_unmitigated = fvg_fill_ratio < FVG_FRESH_MAX_FILL_RATIO
            break
        if not buy and b["high"] < a["low"] and (a["low"] - b["high"]) >= 0.12 * volatility:
            fvg = (b["high"], a["low"])
            gw_f = max(a["low"] - b["high"], 1e-9)
            deep = max(((c["high"] - b["high"]) / gw_f for c in candles[k + 2:]), default=0.0)
            fvg_fill_ratio = round(max(0.0, min(1.0, deep)), 3)
            fvg_unmitigated = fvg_fill_ratio < FVG_FRESH_MAX_FILL_RATIO
            break

    swept_level = None
    swept_candle_index = None
    opposite = lows if buy else highs
    for p in [p for p in opposite if p["index"] + 3 <= i - 1][-4:]:
        level = p["price"]
        for j in (i - 1, i):
            if j < 0:
                continue
            already_swept = any(
                (prev["low"] < level) if buy else (prev["high"] > level)
                for prev in candles[p["index"] + 1:j]
            )
            if already_swept:
                continue
            c = candles[j]
            pierced = c["low"] < level if buy else c["high"] > level
            same_bar_reclaim = (c["close"] > level) if buy else (c["close"] < level)
            next_bar_reclaim = False
            if not same_bar_reclaim and j == i - 1 and j + 1 < n:
                nxt = candles[j + 1]
                next_bar_reclaim = ((nxt["close"] > level and nxt["close"] > nxt["open"]) if buy
                                    else (nxt["close"] < level and nxt["close"] < nxt["open"]))
            if pierced and (same_bar_reclaim or next_bar_reclaim):
                if swept_level is None or (level < swept_level if buy else level > swept_level):
                    swept_level = level
                    swept_candle_index = j
    rejection = rejection_strength(base, side)
    eng = 0.0
    if i > 0:
        eng = max(eng, engulfing_strength(candles[i - 1], base, side))
    if i + 1 < n:
        eng = max(eng, engulfing_strength(base, candles[i + 1], side))
    reaction_bounce = bool(
        (rejection >= 0.45 or eng >= 0.50 or swept_level is not None or internal_mss or bos)
        and net >= 0.45 * volatility
    )
    return {"displacement": displacement, "reaction_bounce": reaction_bounce,
            "bos": bool(bos), "internal_mss": bool(internal_mss),
            "fvg": fvg, "fvg_unmitigated": bool(fvg_unmitigated), "fvg_fill_ratio": fvg_fill_ratio,
            "swept_level": swept_level, "swept_candle_index": swept_candle_index,
            "rejection": rejection, "engulfing": eng}


def select_entry(zone: dict, side: str) -> Tuple[Optional[float], str, List[str]]:
    """The single strongest real reaction price inside the zone (preferring nested LTF pocket
    when its anchor support is comparable); never a fabricated midpoint."""
    lo, hi = float(zone["low"]), float(zone["high"])
    anchors = [a for a in zone.get("anchors", []) if lo <= a["price"] <= hi]
    if not anchors:
        return None, "NO_ANALYTICAL_ANCHOR_INSIDE_ZONE", []
    src_atr = float(zone.get("source_atr") or 0)
    tolerance = 0.15 * src_atr
    has_refined = bool(zone.get("nested_refinement"))
    r_lo = float(zone.get("refined_low", lo))
    r_hi = float(zone.get("refined_high", hi))
    is_wide = src_atr > 0 and (hi - lo) > 0.65 * src_atr

    def anchor_strength(a: dict) -> float:
        near = {}
        for b in anchors:
            if abs(a["price"] - b["price"]) <= tolerance:
                near[b["label"]] = max(near.get(b["label"], 0), b["weight"])
        return sum(near.values())

    def tie_value(a: dict) -> float:
        if is_wide:
            return -a["price"] if side == "BUY" else a["price"]
        return a["price"] if side == "BUY" else -a["price"]

    scored = [(a, anchor_strength(a), bool(has_refined and r_lo <= a["price"] <= r_hi)) for a in anchors]
    max_sup = max(s[1] for s in scored)
    pocket_cands = [s for s in scored if s[2] and s[1] >= max_sup - 2.0]
    if pocket_cands:
        best = max(pocket_cands, key=lambda s: (s[1], tie_value(s[0])))[0]
    else:
        best = max(scored, key=lambda s: (s[1], int(s[2]), tie_value(s[0])))[0]
    labels = sorted({b["label"] for b in anchors if abs(best["price"] - b["price"]) <= tolerance})
    in_refined = bool(has_refined and r_lo <= best["price"] <= r_hi)
    method = ("NESTED_REFINED_CONFLUENCE_LEVEL" if in_refined
              else "STRONGEST_CONFLUENCE_LEVEL_IN_ZONE")
    return best["price"], method, labels


def independence_gap(volatility_1h: float, volatility_15m: float = 0.0, spread: float = 0.0) -> float:
    """Same-side ideas closer than this are one cluster — scaled by ATR and spread."""
    return max(
        DUPLICATE_GAP_MIN,
        DUPLICATE_GAP_ATR * float(volatility_1h or 0.0),
        DUPLICATE_GAP_ATR_15M * float(volatility_15m or 0.0),
        4.0 * float(spread or DEFAULT_SPREAD_USD),
    )


# ---------------------------------------------------------------------------
# Support / resistance map, targets, liquidity and hidden areas
# ---------------------------------------------------------------------------

LEVEL_TF_WEIGHT = {"15min": 18, "1h": 28, "4h": 40, "1day": 46, "1week": 52, "1month": 58}
STRONG_LEVEL = STRONG_LEVEL_SCORE


def build_levels(frames: Dict[str, List[dict]], current: float,
                 zones: Optional[List[dict]] = None) -> List[dict]:
    """Every level is an observed swing extreme or zone edge; nearby ones are one level."""
    raw: List[dict] = []
    for tf, weight in LEVEL_TF_WEIGHT.items():
        candles = frames.get(tf) or []
        if len(candles) < MIN_COMPLETE_CANDLES:
            continue
        a = atr(candles)
        highs, lows = pivots(candles)
        for kind, points in (("HIGH", highs), ("LOW", lows)):
            for p in [p for p in points if p["index"] >= max(0, len(candles) - MAX_CANDLES)]:
                i, price = p["index"], p["price"]
                after = candles[i + 1:i + 11]
                move = 0.0
                if after:
                    move = (price - min(c["low"] for c in after)) if kind == "HIGH" else (max(c["high"] for c in after) - price)
                # How many times closes crossed the level: 0 = intact, 1 = role flip,
                # 3+ = price has chopped through it repeatedly, so reduce its weight instead of deleting it.
                crossings, beyond = 0, False
                for c in candles[i + 1:]:
                    now_beyond = (c["close"] > price) if kind == "HIGH" else (c["close"] < price)
                    crossings += now_beyond != beyond
                    beyond = now_beyond
                raw.append({"price": price, "kind": kind, "timeframe": tf, "weight": weight,
                            "spent": crossings >= 3,
                            "reaction": bool(a and move >= 1.6 * a), "zone": False,
                            "datetime": p["datetime"],
                            "broken": crossings >= 1})
    for z in zones or []:
        if not z.get("evidence_qualified"):
            continue
        sell = z["side"] == "SELL"
        tf = z.get("anchor_timeframe") or z.get("timeframe")
        raw.append({"price": z["low"] if sell else z["high"], "kind": "HIGH" if sell else "LOW",
                    "timeframe": tf, "weight": LEVEL_TF_WEIGHT.get(tf, 18), "reaction": False,
                    "zone": True, "zone_side": z["side"],
                    "datetime": z.get("origin_datetime"), "broken": False, "spent": False})
    base_atr = atr(frames.get("1h") or []) or atr(frames.get("15min") or [])
    tolerance = max(DUPLICATE_GAP_MIN / 2, LEVEL_CLUSTER_ATR * base_atr)
    groups: List[List[dict]] = []
    for item in sorted(raw, key=lambda x: x["price"]):
        if groups and item["price"] - groups[-1][0]["price"] <= tolerance:
            groups[-1].append(item)
        else:
            groups.append([item])
    levels = []
    for g in groups:
        swings = [x for x in g if not x["zone"]]
        holding = [x for x in g if not x["spent"]]
        has_zone = any(x["zone"] for x in g)
        # Do not double-count a zone built from the exact same pivot timestamp/timeframe as the swing
        swing_keys = {(x.get("timeframe"), x.get("datetime")) for x in holding if not x["zone"] and x.get("datetime") is not None}
        has_independent_zone = any(
            x["zone"] and (x.get("timeframe"), x.get("datetime")) not in swing_keys
            for x in g
        )
        zone_only = bool(has_zone and not swings)
        zone_sides = sorted({x.get("zone_side") for x in g if x.get("zone") and x.get("zone_side")})
        lead = max(holding or g, key=lambda x: (x["weight"], x["reaction"]))
        # Deduplicate touches by pivot timestamp (datetime), NOT rounded price,
        # so exact equal highs/lows count as separate touches!
        touches = len({x["datetime"] for x in holding
                       if not x["zone"] and x["timeframe"] == lead["timeframe"]}) or 1
        reaction = any(x["reaction"] for x in holding)
        strength = min(100, lead["weight"] + 10 * min(touches - 1, 2) + (18 if reaction else 0) + (12 if has_independent_zone else 0))
        if not holding:
            strength = min(strength, 30)
        lo, hi = g[0]["price"], g[-1]["price"]
        role = "RESISTANCE" if lo > current else "SUPPORT" if hi < current else "AT_PRICE"
        same = [x for x in swings if x["timeframe"] == lead["timeframe"]]
        highs_n = sum(1 for x in same if x["kind"] == "HIGH")
        kind_ar = ("قمم متساوية" if highs_n >= 2 else "قيعان متساوية" if len(same) - highs_n >= 2 else
                   "قمة محورية" if highs_n else "قاع محوري" if swings else "حد منطقة")
        reasons = [kind_ar + f" ({lead['timeframe']})"]
        if touches > 1:
            reasons.append(f"{touches} لمسات")
        if reaction:
            reasons.append("رد فعل قوي ≥2 ATR")
        if has_zone:
            reasons.append("منطقة عرض/طلب مقابلة")
        flipped = any(x["broken"] for x in holding if not x["zone"])
        if not holding:
            reasons.append("مستهلك: اخترقه السعر في الاتجاهين")
        if flipped:
            reasons.append("مستوى مكسور سابقًا (تبادل أدوار)")
        levels.append({
            "low": round(lo, 5), "high": round(hi, 5), "role": role, "strength": strength,
            "is_strong": strength >= STRONG_LEVEL,
            "zone_only": zone_only,
            "zone_sides": zone_sides,
            "timeframes": sorted({x["timeframe"] for x in g if x["timeframe"] in TIMEFRAMES}, key=TIMEFRAMES.index),
            "evidence_count": touches + int(has_zone) + int(reaction),
            "type": kind_ar, "reason_ar": " + ".join(reasons), "flipped": flipped,
            "expected_role_ar": ("قد يوقف الصعود أو يعكسه" if role == "RESISTANCE" else
                                 "قد يوقف الهبوط أو يعكسه" if role == "SUPPORT" else "السعر يتفاعل معه الآن")
        })
    return levels


def levels_beyond(levels: List[dict], price: float, up: bool) -> List[dict]:
    """Levels strictly ahead of price, ordered in the sequence price would meet them."""
    if up:
        return sorted((x for x in levels if x["low"] > price), key=lambda x: x["low"])
    return sorted((x for x in levels if x["high"] < price), key=lambda x: -x["high"])


def build_liquidity_report(frames: Dict[str, List[dict]], current: float) -> dict:
    """Liquidity only (stops resting beyond swings) - separate from S/R and entries."""
    h4 = frames.get("4h") or []
    highs4, lows4 = pivots(h4) if h4 else ([], [])
    top = highs4[-1]["price"] if highs4 else None
    bottom = lows4[-1]["price"] if lows4 else None
    # Guard against inverted dealing range (e.g. V-reversal where last swing low > last swing high)
    range_valid = top is not None and bottom is not None and bottom < top
    if not range_valid and highs4 and lows4:
        for h_p in reversed(highs4[-4:]):
            match_low = next((l_p for l_p in reversed(lows4[-4:]) if l_p["price"] < h_p["price"]), None)
            if match_low:
                top, bottom = h_p["price"], match_low["price"]
                range_valid = True
                break
    pools, sweeps = [], []
    for tf in TIMEFRAMES:
        candles = frames.get(tf) or []
        if len(candles) < MIN_COMPLETE_CANDLES:
            continue
        lm = liquidity_map(candles, current, atr(candles), tf)
        pools += lm["equal_highs"] + lm["equal_lows"]
        highs, lows = pivots(candles)
        sw_limit = 40 if tf in CONTEXT_TIMEFRAMES else 24
        for kind, points in (("SWING_HIGH", highs[-sw_limit:]), ("SWING_LOW", lows[-sw_limit:])):
            for p in points:
                swept = any((c["high"] > p["price"]) if kind == "SWING_HIGH" else (c["low"] < p["price"])
                            for c in candles[p["index"] + 1:])
                pools.append({"price": p["price"], "type": kind, "timeframe": tf, "swept": swept, "touches": 1})
        if lm["recent_sweep"]:
            sweeps.append(lm["recent_sweep"])
    for p in pools:
        p["side"] = "BUY_SIDE" if p["type"] in ("EQUAL_HIGHS", "SWING_HIGH") else "SELL_SIDE"
        p["scope"] = ("UNKNOWN" if not range_valid else
                      "INTERNAL" if bottom < p["price"] < top else "EXTERNAL")
    resting = [p for p in pools if not p["swept"]]
    buy = sorted((p for p in resting if p["side"] == "BUY_SIDE" and p["price"] > current), key=lambda p: p["price"])
    sell = sorted((p for p in resting if p["side"] == "SELL_SIDE" and p["price"] < current), key=lambda p: -p["price"])

    def dedupe(items: List[dict]) -> List[dict]:
        out: List[dict] = []
        for p in items:
            if not any(abs(p["price"] - q["price"]) <= DUPLICATE_GAP_MIN / 2 for q in out):
                out.append(p)
        return out

    buy, sell = dedupe(buy), dedupe(sell)
    eqh_active = dedupe(sorted((p for p in resting if p["type"] == "EQUAL_HIGHS" and p["price"] > current),
                               key=lambda p: p["price"]))
    eql_active = dedupe(sorted((p for p in resting if p["type"] == "EQUAL_LOWS" and p["price"] < current),
                               key=lambda p: -p["price"]))
    taken = dedupe(sorted((p for p in pools if p["swept"]), key=lambda p: abs(p["price"] - current)))
    return {
        "buy_side": buy[:8], "sell_side": sell[:8],
        "equal_highs": eqh_active,
        "equal_lows": eql_active,
        "internal": [p for p in buy + sell if p["scope"] == "INTERNAL"],
        "external": [p for p in buy + sell if p["scope"] == "EXTERNAL"],
        "dealing_range": {"high": top if range_valid else None, "low": bottom if range_valid else None,
                          "timeframe": "4h", "valid": range_valid},
        "recent_sweeps": sweeps, "swept": taken[:10],
        "likely_magnets": {"above": buy[0] if buy else None, "below": sell[0] if sell else None}
    }


def build_scenarios_v2(current: float, per_tf: Dict[str, dict], levels: List[dict],
                       bias: str, accepted: List[dict], liquidity_report: dict) -> dict:
    """Conditional routes built from real swings and levels."""
    def swing(up: bool) -> Optional[dict]:
        key = "swing_high" if up else "swing_low"
        options = []
        for tf in OPERATIONAL_TIMEFRAMES:
            sw = ((per_tf.get(tf) or {}).get("structure") or {}).get(key)
            if sw and ((sw["price"] > current) if up else (sw["price"] < current)):
                options.append({"price": sw["price"], "timeframe": tf})
            if options and tf == "1h":
                break
        return min(options, key=lambda x: abs(x["price"] - current)) if options else None

    up_t, down_t = swing(True), swing(False)

    def scenario(up: bool) -> Optional[dict]:
        trig, inval = (up_t, down_t) if up else (down_t, up_t)
        if not trig:
            return None
        all_ahead = [{"price": (x["low"] if up else x["high"]), "reason_ar": x["reason_ar"], "strong": x["is_strong"]}
                     for x in levels_beyond(levels, current, up)]
        route = all_ahead[:6]
        word = "BULLISH" if up else "BEARISH"
        other = "BEARISH" if up else "BULLISH"
        pro = [tf for tf, i in per_tf.items() if i.get("direction") == word]
        con = [tf for tf, i in per_tf.items() if i.get("direction") == other]
        zones = [c["entry_zone"] for c in accepted if c["side"] == ("SELL" if up else "BUY")]
        # Sort by the NEAR edge of each reaction zone (low for SELL above, high for BUY below)
        zones.sort(key=lambda z: abs((z["low"] if up else z["high"]) - current))
        targets = [r for r in all_ahead if r["strong"] and
                   ((r["price"] > trig["price"]) if up else (r["price"] < trig["price"]))][:3]
        return {"start": round(current, 5), "trigger": trig, "invalidation": inval,
                "route": route, "targets": targets,
                "reaction_zones": zones[:3], "evidence_for": pro, "evidence_against": con}

    s15 = ((per_tf.get("15min") or {}).get("structure") or {})
    s1h = ((per_tf.get("1h") or {}).get("structure") or {})
    sideways = None
    if (s15.get("direction") == "RANGE" or s1h.get("direction") == "RANGE") and up_t and down_t:
        sideways = {"high": up_t, "low": down_t,
                    "condition_ar": "السعر بين آخر قمة وقاع مؤكدين دون إغلاق خارجهما",
                    "invalidation_ar": "إغلاق شمعة خارج النطاق"}
    primary = ("BULLISH" if bias == "BULLISH" else "BEARISH" if bias == "BEARISH" else
               "RANGE" if sideways else None)
    return {"bullish": scenario(True), "bearish": scenario(False), "sideways": sideways,
            "primary": primary,
            "nearest_above": next(iter(levels_beyond(levels, current, True)), None),
            "nearest_below": next(iter(levels_beyond(levels, current, False)), None),
            "magnets": liquidity_report.get("likely_magnets", {})}


def qualification_reasons(c: dict, bias: str, data_blocked: bool,
                          conditions: Optional[dict] = None) -> List[str]:
    """Every gate that keeps a zone out of the pending orders. Empty list = qualified."""
    reasons = []
    conf = c["confirmation"]["checks"]
    tags = c.get("evidence_tags", [])
    tfs = set(c.get("zone_timeframes", []))
    has_htf = bool(tfs & {"1h", "4h"})
    if data_blocked:
        reasons.append("البيانات قديمة أو غير صالحة")
    if conditions is not None:
        if conditions.get("market_closed"):
            reasons.append("السوق مغلق حالياً (عطلة نهاية الأسبوع)")
        elif conditions.get("news_active"):
            reasons.append("خبر اقتصادي نشط الآن — لا تأهيل أثناء الخبر")
        elif conditions.get("anomalous_last_candle"):
            reasons.append("آخر شمعة 15د شاذة — التقييم مؤجل حتى هدوء السوق")
        elif conditions.get("market_quiet"):
            reasons.append("السوق هادي جداً (ضوضاء) — السيولة منخفضة")
    if c.get("confirmation", {}).get("invalidated_after_touch"):
        reasons.append("تم كسر المنطقة بإغلاق بعد لمسها")
    if not c["evidence_qualified"]:
        reasons.append("أدلة ناقصة: يلزم اندفاع قوي مع BOS أو FVG غير مغطاة أو MSS")
    if REQUIRE_HTF_FOR_QUALIFIED and not has_htf and not c.get("confirmation", {}).get("reversal_confirmed"):
        reasons.append("منطقة 15د منفردة بدون توافق 1س/4س أو تأكيد انعكاس حي")
    if c["entry_reference"] is None:
        reasons.append("لا يوجد مستوى تفاعل حقيقي داخل المنطقة لتحديد دخول")
    elif not c["targets"]:
        reasons.append("لا يوجد هدف هيكلي قوي أمام المنطقة")
    else:
        rr = c["targets"][0].get("rr")
        if rr is None:
            reasons.append("تعذر حساب العائد للمخاطرة (المخاطرة تساوي صفراً تقريباً)")
        elif rr < MIN_TARGET_RR:
            reasons.append(f"أقرب مقاومة/دعم قوي قريب جدًا (العائد {rr} أقل من {MIN_TARGET_RR})")
        elif rr > MAX_RELIABLE_RR:
            reasons.append(f"أقرب هدف مرصود بعيد جدًا (العائد {rr} أكبر من الحد الموثوق {MAX_RELIABLE_RR})")
    against = bias == ("BEARISH" if c["side"] == "BUY" else "BULLISH")
    strong_counter = (
        ("4h" in tfs and ("BOS" in tags or "ORDER_BLOCK" in tags or "FVG_FRESH" in tags))
        or ("LIQUIDITY_SWEEP" in tags and ("BOS" in tags or "MICRO_MSS" in tags or "ORDER_BLOCK" in tags))
        or ("ORDER_BLOCK" in tags and ("BOS" in tags or "FVG_FRESH" in tags or "MICRO_MSS" in tags))
        or ("BREAKER_FLIP" in tags and "BOS" in tags)
        or (conf.get("liquidity_sweep") and (conf.get("fresh_choch") or conf.get("fresh_micro_mss")))
    )
    if against and not strong_counter:
        reasons.append("عكس الاتجاه العام — يُفضّل توافق فريم أعلى أو سحب سيولة وتأكيد انعكاس حي")
    if c["distance_source_atr"] > MAX_PENDING_DISTANCE_ATR:
        reasons.append(f"بعيدة عن السعر (>{MAX_PENDING_DISTANCE_ATR} ATR): احتمال الوصول ضعيف حاليًا")
    return reasons


EVIDENCE_AR = {
    "DISPLACEMENT": "اندفاع", "ORDER_BLOCK": "Order Block", "BOS": "كسر هيكل BOS",
    "MICRO_MSS": "تحول هيكل داخلي MSS", "FVG": "فجوة FVG", "FVG_FRESH": "فجوة FVG غير مغطاة",
    "BREAKER_FLIP": "كسر وتحول دور (Breaker/Flip)",
    "STANDALONE_FVG": "فجوة سعرية مفتوحة",
    "HTF_REACTION": "دعم/مقاومة فريم كبير (يومي/أسبوعي/شهري)",
    "LIQUIDITY_SWEEP": "سحب سيولة", "REJECTION": "رفض/ابتلاع", "INDUCEMENT": "Inducement",
    "MITIGATION": "Mitigation", "VOLUME_EXPANSION": "توسع حجم",
    "MTF_CONFLUENCE": "توافق فريمات", "NESTED_REFINEMENT": "تداخل دقيق HTF+LTF",
    "PDH_PDL_CONFLUENCE": "قمة/قاع أمس (PDH/PDL)",
    "PWH_PWL_CONFLUENCE": "قمة/قاع الأسبوع (PWH/PWL)",
    "ASIAN_RANGE_CONFLUENCE": "حد نطاق آسيا",
    "OTE_ZONE": "منطقة OTE الذهبية",
    "TESTING_NOW": "السعر داخلها الآن"
}
HIDDEN_AR = {
    "IMBALANCE": "عدم توازن", "ACCUMULATION": "تجميع", "DISTRIBUTION": "تصريف",
    "HIDDEN_ORDER_BLOCK": "Order Block مخفي", "MITIGATION": "Mitigation", "INDUCEMENT": "Inducement",
    "LIQUIDITY_ENGINEERING": "هندسة سيولة"
}


def _band(lo: float, hi: float) -> str:
    return fmt_price(lo) if abs(hi - lo) < 0.005 else f"{fmt_price(lo)}–{fmt_price(hi)}"


def _order_lines(c: dict, title: str) -> List[str]:
    z = c["entry_zone"]
    evidence = "، ".join(EVIDENCE_AR.get(t, t) for t in c["evidence_tags"])
    lines = [title,
             f"   الدخول: {fmt_price(c['entry_reference'])} | المنطقة {_band(z['low'], z['high'])} | {tf_names_ar(c['zone_timeframes'])}",
             f"   سبب السعر: {' + '.join(c['entry_evidence'])}",
             f"   الوقف: {fmt_price(c['stop_loss_reference'])} — {c['stop_basis']}"]
    for t in c["targets"]:
        lines.append(f"   {t['name']}: {fmt_price(t['price'])} (RR {t['rr']}) — {t['reason_ar']} | {t['nature']}")
    if c.get("first_obstacle"):
        o = c["first_obstacle"]
        lines.append(f"   عائق ضعيف قبل TP1: {fmt_price(o['price'])} — {o['source']}")
    ready = c["confirmation"]["confirmed"]
    state_tag = " | ⚡ السعر داخل المنطقة الآن" if c.get("zone_state") == "TESTING_NOW" else ""
    adj = " | ".join(c.get("score_adjustments", []))
    lines.append(f"   القوة: {c['zone_score']}/100 (خام {c.get('raw_zone_score', c['zone_score'])}) | سبب الاختيار: {evidence}{state_tag}")
    if adj:
        lines.append(f"   تعديل التقييم: {adj}")
    if c.get("conflict_note"):
        lines.append(f"   حسم التعارض: {c['conflict_note']}")
    lines.append(f"   الحالة: مؤهلة{'' if ready else ' (تنتظر وصول السعر وتأكيد الرفض/CHoCH)'}")
    return lines


def analyze_market(frames: Dict[str, List[dict]], quality: dict,
                   live_quote: Optional[dict] = None,
                   now: Optional[datetime] = None,
                   news_events: Optional[List[dict]] = None) -> dict:
    primary = frames["15min"]
    quote_valid = bool(live_quote and live_quote.get("valid"))
    current = live_quote["price"] if quote_valid else primary[-1]["close"]
    per_tf, votes = {}, {"BULLISH": 0, "BEARISH": 0, "RANGE": 0}
    weights = {"1month": 4, "1week": 3, "1day": 3, "4h": 3, "1h": 1, "15min": 1}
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
                datetime.fromtimestamp(candles[-1]["_ts"], tz=timezone.utc), tf, candles[-1].get("_source_tz")).isoformat(),
            "display_direction_ar": structure.get("display_direction_ar"),
            "structure": structure,
            "structure_consistency": {
                "contradiction": bool(
                    (structure.get("direction") == "BULLISH" and structure.get("bos") == "BEARISH_BOS") or
                    (structure.get("direction") == "BEARISH" and structure.get("bos") == "BULLISH_BOS") or
                    (structure.get("direction") == "BULLISH" and structure.get("choch") == "BEARISH_CHOCH") or
                    (structure.get("direction") == "BEARISH" and structure.get("choch") == "BULLISH_CHOCH") or
                    (structure.get("raw_pivot_direction") == "BULLISH" and structure.get("active_break_direction") == "BEARISH") or
                    (structure.get("raw_pivot_direction") == "BEARISH" and structure.get("active_break_direction") == "BULLISH")
                ),
                "transition_type": structure.get("active_break"),
                "note": "A fresh opposite BOS/CHoCH or active break against prior pivot direction is reported as a transition conflict."
            },
            "direction_weight": weight
        }
        vote_dir = structure["direction"]
        vote_note = None
        if CONTRADICTION_VOTES_FRESH_BREAK:
            if per_tf[tf]["structure_consistency"]["contradiction"]:
                if structure.get("bos") == "BEARISH_BOS" or structure.get("choch") == "BEARISH_CHOCH":
                    vote_dir = "BEARISH"
                elif structure.get("bos") == "BULLISH_BOS" or structure.get("choch") == "BULLISH_CHOCH":
                    vote_dir = "BULLISH"
                if vote_dir != structure["direction"]:
                    vote_note = "الفريم ده بيعدّي بتحول — الصوت اتحسب لاتجاه الكسر الجديد مش الاتجاه القديم"
            elif structure.get("active_break_direction"):
                vote_dir = structure["active_break_direction"]
                vote_note = "الفريم كسر آخر قمة/قاع مؤكد ومكمل خلفه — الصوت اتحسب لاتجاه الكسر النشط"
        per_tf[tf]["vote_direction"] = vote_dir
        per_tf[tf]["vote_note"] = vote_note
        votes[vote_dir] += 1
        weighted_votes[vote_dir] += weight
        if tf in OPERATIONAL_TIMEFRAMES:
            for side in ("BUY", "SELL"):
                all_zones[side].extend(build_zones(candles, current, side, tf, excluded_raw))

    current_vol = atr(primary)
    stale = (not quote_valid and
             (quality.get("timeframes", {}).get("15min", {}).get("freshness_status") == "STALE"))
    conditions = build_market_conditions(frames, current_vol, now, news_events, quote_valid)
    if stale:
        conditions["warnings"].insert(0, "⛔ شموع 15د قديمة (STALE) ومفيش سعر لحظي — مفيش قرار تنفيذي.")
        conditions["tradable"] = False
    available_weights = {tf: weights[tf] for tf in per_tf}
    total_weight = sum(available_weights.values())
    winning_bias = max(weighted_votes, key=weighted_votes.get)
    weighted_alignment = round(weighted_votes[winning_bias] / total_weight, 3) if total_weight else 0.0
    bias = winning_bias if weighted_alignment >= 0.52 else "NEUTRAL"
    op_weights = {"4h": 3, "1h": 2, "15min": 1}
    op_votes = {"BULLISH": 0, "BEARISH": 0, "RANGE": 0}
    op_total = 0
    for tf_name, ow in op_weights.items():
        if tf_name in per_tf:
            vd = per_tf[tf_name].get("vote_direction", per_tf[tf_name]["direction"])
            op_votes[vd] = op_votes.get(vd, 0) + ow
            op_total += ow
    op_win = max(op_votes, key=op_votes.get)
    operational_bias = op_win if (op_total > 0 and op_votes[op_win] / op_total >= 0.55) else "NEUTRAL"
    dealing_range = dealing_range_info(frames, current)
    ref_levels = key_reference_levels(frames, now=now)
    spread_usd = None
    if isinstance(live_quote, dict) and live_quote.get("spread") is not None:
        try:
            sp_val = float(live_quote["spread"])
            if 0 <= sp_val <= 10.0:
                spread_usd = sp_val
        except (TypeError, ValueError):
            pass
    current_rsi_15m = wilder_rsi(primary, 14)
    liquidity = liquidity_map(primary, current, current_vol, timeframe="15min")

    # Collect HTF pools prioritized by timeframe seniority & proximity so 1day/1week/1month are never dropped.
    htf_pools = []
    for tf in ("1month", "1week", "1day", "4h", "1h"):
        if tf not in per_tf:
            continue
        tf_liq = liquidity_map(frames[tf], current, atr(frames[tf]), timeframe=tf)
        tf_items = []
        for key in ("equal_highs", "equal_lows"):
            for pool in (p for p in tf_liq[key] if not p["swept"]):
                tf_items.append({**pool, "timeframe": tf,
                                 "source": "OHLC_EQUAL_PIVOTS",
                                 "liquidity_data_type": "INFERRED_FROM_CANDLE_PRICE_ACTION_NOT_ORDER_BOOK"})
        tf_items.sort(key=lambda p: abs(p["price"] - current))
        htf_pools.extend(tf_items[:30])
    liquidity["higher_timeframe_pools"] = htf_pools[:MAX_HTF_POOLS]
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

    atr_1h = atr(frames["1h"]) if "1h" in per_tf else current_vol
    merge_gap = independence_gap(atr_1h, current_vol, float(spread_usd if spread_usd is not None else DEFAULT_SPREAD_USD))
    buy_zones = combine_zone_confluence(all_zones["BUY"], merge_gap)
    sell_zones = combine_zone_confluence(all_zones["SELL"], merge_gap)
    for side_zones in (buy_zones, sell_zones):
        for zone in side_zones:
            zone["mid"] = round((zone["low"] + zone["high"]) / 2, 5)
            zone["distance"] = round(abs(current - zone["mid"]), 5)
            zone["distance_atr"] = round(zone["distance"] / current_vol, 2) if current_vol else None
            source_atr = float(zone.get("source_atr") or current_vol or 0)
            raw_w = ((zone["high"] - zone["low"]) / source_atr) if source_atr > 0 else None
            zone["width_atr_raw"] = raw_w
            zone["width_atr"] = round(raw_w, 2) if raw_w is not None else None
            zone["wide_zone"] = bool(raw_w is not None and raw_w > 1.3)

    # Pass 1: build structural swing levels WITHOUT unverified/conflicted zones
    levels = build_levels(frames, current, [])

    # Keep every detected confluence zone for the watchlist before execution-quality filters.
    # Use unrounded width_atr_raw so analyze_market and arbitrate_candidates always agree.
    buy_watch_zones = list(buy_zones)
    sell_watch_zones = list(sell_zones)
    rejected_width_zones = {
        "buy": sum(1 for z in buy_zones if z.get("width_atr_raw") is None or z["width_atr_raw"] > MAX_ZONE_WIDTH_ATR),
        "sell": sum(1 for z in sell_zones if z.get("width_atr_raw") is None or z["width_atr_raw"] > MAX_ZONE_WIDTH_ATR)
    }
    for side_name, side_zones in (("BUY", buy_zones), ("SELL", sell_zones)):
        for z in side_zones:
            if z.get("width_atr_raw") is None or z["width_atr_raw"] > MAX_ZONE_WIDTH_ATR:
                excluded_raw.append({
                    "side": side_name, "timeframe": "+".join(z.get("timeframes", [])),
                    "low": z["low"], "high": z["high"], "mid": z["mid"],
                    "reason_code": "WIDTH_FILTER",
                    "reason_ar": f"عرض المنطقة أكبر من {MAX_ZONE_WIDTH_ATR} ATR — مستبعدة من ترشيح المناطق التشغيلية",
                    "age_candles": z.get("age_candles")
                })
    buy_zones = [z for z in buy_zones if z.get("width_atr_raw") is not None and z["width_atr_raw"] <= MAX_ZONE_WIDTH_ATR]
    sell_zones = [z for z in sell_zones if z.get("width_atr_raw") is not None and z["width_atr_raw"] <= MAX_ZONE_WIDTH_ATR]
    def _outside_monitor(z: dict) -> bool:
        src_atr = float(z.get("source_atr") or current_vol or 0)
        if src_atr > 0:
            return (z["distance"] / src_atr) > MAX_MONITOR_SOURCE_ATR
        return z.get("distance_atr") is None or z["distance_atr"] > MAX_MONITOR_ZONE_DISTANCE_ATR

    rejected_extreme_zones = {
        "buy": sum(1 for z in buy_zones if _outside_monitor(z)),
        "sell": sum(1 for z in sell_zones if _outside_monitor(z))
    }
    for side_name, side_zones in (("BUY", buy_zones), ("SELL", sell_zones)):
        for z in side_zones:
            if _outside_monitor(z):
                excluded_raw.append({
                    "side": side_name, "timeframe": "+".join(z.get("timeframes", [])),
                    "low": z["low"], "high": z["high"], "mid": z["mid"],
                    "reason_code": "OUTSIDE_MONITOR_RANGE",
                    "reason_ar": f"بعيدة عن السعر المرجعي بأكثر من {MAX_MONITOR_SOURCE_ATR} ATR لفريمها — محفوظة كسجل مستبعد",
                    "age_candles": z.get("age_candles")
                })
    buy_zones = [z for z in buy_zones if not _outside_monitor(z)]
    sell_zones = [z for z in sell_zones if not _outside_monitor(z)]

    data_blocked = quality["analysis_blocked"] or stale
    liq_report_pre = build_liquidity_report(frames, current)
    discovery_map = build_candidate_map(
        current, current_vol, buy_watch_zones, sell_watch_zones,
        liquidity, primary, bias, per_tf, data_blocked, conditions, levels,
        operational_bias=operational_bias, dealing_range=dealing_range,
        ref_levels=ref_levels, spread_usd=spread_usd, liquidity_report=liq_report_pre)
    # v9.5: rejected wide/distant zones must never silently kill valid nearby BUY/SELL reversal zones.
    arbitrate_candidates(discovery_map, current_vol, [], atr_1h, bias, data_blocked)

    # Record arbitration exclusions/conflicts into excluded_raw so nothing is silently dropped
    for key in ("buy", "sell"):
        for c in discovery_map.get(key, {}).get("ranked_candidates", []):
            st = c["lifecycle"]["status"]
            if st != "ACCEPTED" and st not in ("EXCLUDED_WIDTH", "EXCLUDED_DISTANCE"):
                z = c["entry_zone"]
                excluded_raw.append({
                    "side": c["side"], "timeframe": "+".join(c.get("zone_timeframes", [])),
                    "low": z["low"], "high": z["high"], "mid": round((z["low"] + z["high"]) / 2, 5),
                    "reason_code": st, "reason_ar": c["lifecycle"]["reason_ar"],
                    "age_candles": c.get("zone_age_candles")
                })

    accepted = discovery_map["buy"]["accepted_candidates"] + discovery_map["sell"]["accepted_candidates"]
    clean_buy = [z for z in buy_zones if any(c["side"] == "BUY" and c["entry_zone"]["low"] == z["low"]
                                             and c["entry_zone"]["high"] == z["high"] for c in accepted)]
    clean_sell = [z for z in sell_zones if any(c["side"] == "SELL" and c["entry_zone"]["low"] == z["low"]
                                               and c["entry_zone"]["high"] == z["high"] for c in accepted)]

    # Pass 2: rebuild S/R levels with ONLY clean, accepted, non-conflicted zones
    levels = build_levels(frames, current, clean_buy + clean_sell)
    # Refresh targets, RR, and qualification against final clean S/R map & live market conditions
    for c in accepted:
        if c.get("entry_reference") is not None:
            risk = c.get("risk_points")
            r_risk = c.get("refined_risk_points")
            spread = float(c.get("spread_cost_usd") or (DEFAULT_SPREAD_USD + DEFAULT_SLIPPAGE_USD))
            targets, obstacle = select_targets(c["side"], c["entry_zone"], c["entry_reference"], levels, risk=risk)
            for t in targets:
                t["rr"] = round(t["points"] / risk, 2) if (risk is not None and risk > 1e-9) else None
                t["net_rr"] = round(max(0.0, t["points"] - spread) / (risk + spread * 0.5), 2) if (risk is not None and risk > 1e-9) else None
            c["targets"] = targets
            c["target_method"] = "NEXT_STRONG_STRUCTURE_LEVELS" if targets else "NO_VALID_OBSERVED_TARGET"
            c["first_obstacle"] = obstacle
            rr = targets[0]["rr"] if targets else None
            c["first_target_rr"] = rr
            c["first_target_net_rr"] = targets[0].get("net_rr") if targets else None
            c["refined_net_rr"] = (
                round(max(0.0, targets[0]["points"] - spread) / (r_risk + spread * 0.5), 2)
                if (targets and r_risk is not None and r_risk > 1e-9) else None
            )
            c["rr_reliable"] = bool(rr is not None and MIN_TARGET_RR <= rr <= MAX_RELIABLE_RR)
        reasons = qualification_reasons(c, bias, data_blocked, conditions)
        c["qualification"] = "QUALIFIED" if not reasons else "WATCH"
        c["qualification_reasons"] = reasons
        ready = c["qualification"] == "QUALIFIED"
        c["execution_status"] = ("WAITING_FOR_CONFIRMATION" if ready and not c["confirmation"]["confirmed"]
                                 else "CONDITIONALLY_CONFIRMED_NOT_AUTO_EXECUTABLE" if ready
                                 else "NOT_ELIGIBLE_UNDER_CURRENT_EXECUTION_FILTERS")
        c["execution_ready"] = ready and c["confirmation"]["confirmed"]
        c["execution_blockers"] = reasons
        c["tier"] = classify_candidate_tier(c, conditions, data_blocked) if ready else "WATCH"
        c["is_rocket_candidate"] = c["tier"] == "ROCKET"
        c["is_strong_entry_candidate"] = c["tier"] in ("ROCKET", "STRONG")
        c["discovery_status"] = c["qualification"]
        # Update playbook text to match refreshed targets
        if "playbook" in c:
            c["playbook"]["tp_rule"] = (f"الهدف الأول {fmt_price(c['targets'][0]['price'])}" if c["targets"] else "لا يوجد هدف مرصود")

    # Refresh side lists/funnel after pass-2 qualification
    for key in ("buy", "sell"):
        side_box = discovery_map[key]
        side_box["ranked_candidates"].sort(key=lambda c: (c["qualification"] != "QUALIFIED", -c["selection_score"], c["zone_id"]))
        side_box["accepted_candidates"] = [c for c in side_box["ranked_candidates"] if c["lifecycle"]["status"] == "ACCEPTED"]
        side_box["qualified_candidates"] = [c for c in side_box["accepted_candidates"] if c["qualification"] == "QUALIFIED"]
        first = side_box["qualified_candidates"][0] if side_box["qualified_candidates"] else None
        side_box["primary_entry_id"] = first["zone_id"] if first else None
        side_box["best_research_candidate"] = side_box["accepted_candidates"][0] if side_box["accepted_candidates"] else None
        side_box["nearest_candidate"] = min(side_box["accepted_candidates"], key=lambda c: c["distance_atr"]) if side_box["accepted_candidates"] else None
        side_box["strong_candidates"] = [c for c in side_box["accepted_candidates"] if c["is_strong_entry_candidate"]]
        side_box["rocket_candidates"] = [c for c in side_box["accepted_candidates"] if c["is_rocket_candidate"]]
        side_box["strong_candidate_count"] = len(side_box["strong_candidates"])
        side_box["rocket_candidate_count"] = len(side_box["rocket_candidates"])
        discovery_map["funnel"][key]["qualified"] = len(side_box["qualified_candidates"])

    accepted = discovery_map["buy"]["accepted_candidates"] + discovery_map["sell"]["accepted_candidates"]
    qualified = discovery_map["buy"]["qualified_candidates"] + discovery_map["sell"]["qualified_candidates"]

    # Ensure ALL downstream zone views contain ONLY clean, accepted, non-conflicted zones!
    buy_zones = sorted(clean_buy, key=lambda z: (-z["score"], z["distance"]))
    sell_zones = sorted(clean_sell, key=lambda z: (-z["score"], z["distance"]))
    buy_groups = zone_collections(sorted(buy_zones, key=lambda z: (z["distance"], -z["score"])), current_vol)
    sell_groups = zone_collections(sorted(sell_zones, key=lambda z: (z["distance"], -z["score"])), current_vol)

    path = build_price_path(current, levels, per_tf["15min"]["structure"])
    unresolved_conflicts = [cf for cf in discovery_map["conflicts"] if cf.get("resolution") == "UNRESOLVED"]
    if quality["analysis_blocked"]:
        decision = "DATA_INVALID"
    elif stale:
        decision = "DATA_STALE_NO_EXECUTION_DECISION"
    elif conditions.get("market_closed"):
        decision = "MARKET_CLOSED_REVIEW_ONLY"
    elif not conditions.get("tradable"):
        decision = "WAIT_MARKET_CONDITIONS"
    elif any(c["confirmation"]["confirmed"] for c in qualified):
        decision = "CONDITIONAL_SETUP_CONFIRMED"
    elif qualified:
        decision = "WAIT_FOR_PRICE"
    elif unresolved_conflicts:
        decision = "CONFLICT_NO_CLEAR_OPPORTUNITY"
    else:
        decision = "NO_CLEAR_OPPORTUNITY"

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
            "operational_bias": operational_bias,
            "dealing_range": dealing_range,
            "current_rsi_15m": current_rsi_15m,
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
                              "qualified_count": len(qualified),
                              "conflict_count": len(discovery_map["conflicts"]),
                              "funnel": discovery_map["funnel"]},
        "entry_analysis": {
            "buy_opportunities": [],
            "sell_opportunities": [],
            "rocket_opportunities": [],
            "candidate_count_before_selection": sum(f["detected"] for f in discovery_map["funnel"].values()),
            "conflicts": discovery_map["conflicts"],
            "filters": {"minimum_target_rr": MIN_TARGET_RR, "independence_gap": round(merge_gap, 2),
                        "maximum_pending_distance_atr": MAX_PENDING_DISTANCE_ATR},
            "note": "الأوامر المعلقة هي المناطق المؤهلة فقط."
        },
        "support_resistance": levels,
        "key_reference_levels": ref_levels,
        "strong_reversal_areas": strong_reversal_areas(discovery_map),
        "ultra_pending_reversals": ultra_pending_reversals(discovery_map, data_blocked=data_blocked),
        "liquidity_report": liq_report_pre,
        "price_path": path,
        "data_integrity": build_data_integrity_diagnostics(
            per_tf, liquidity, current, "LIVE_QUOTE" if quote_valid else "LAST_15MIN_CANDLE_CLOSE_NOT_LIVE"),
        "data_validation": quality,
        "risk_notice": "Research and paper-testing only. No automatic execution; no setup is guaranteed and no score is a win probability."
    }
    # v9.3: fallback SSL/BSL to nearest unswept HTF structural swing low/high when no EQUAL_LOWS/HIGHS exist
    liq_rep = result["liquidity_report"]
    if not liquidity.get("nearest_active_sell_side"):
        ssl_list = liq_rep.get("sell_side") or []
        if ssl_list:
            p = ssl_list[0]
            liquidity["nearest_active_sell_side"] = {
                **p, "source": "UNSWEPT_SWING_LOW_FALLBACK",
                "location_relative_to_price": "BELOW",
                "status_relative_to_price": "ACTIVE_BELOW_PRICE",
                "liquidity_role": "SELL_SIDE_LIQUIDITY",
                "liquidity_data_type": "INFERRED_FROM_CANDLE_PRICE_ACTION_NOT_ORDER_BOOK",
            }
            liquidity["nearest_active_sell_side_note"] = f"لا توجد قيعان متساوية نشطة — تم استخدام أقرب قاع هيكلي لم يُسحب ({p.get('timeframe')})."
    if not liquidity.get("nearest_active_buy_side"):
        bsl_list = liq_rep.get("buy_side") or []
        if bsl_list:
            p = bsl_list[0]
            liquidity["nearest_active_buy_side"] = {
                **p, "source": "UNSWEPT_SWING_HIGH_FALLBACK",
                "location_relative_to_price": "ABOVE",
                "status_relative_to_price": "ACTIVE_ABOVE_PRICE",
                "liquidity_role": "BUY_SIDE_LIQUIDITY",
                "liquidity_data_type": "INFERRED_FROM_CANDLE_PRICE_ACTION_NOT_ORDER_BOOK",
            }
            liquidity["nearest_active_buy_side_note"] = f"لا توجد قمم متساوية نشطة — تم استخدام أقرب قمة هيكلية لم تُسحب ({p.get('timeframe')})."
    result["reversal_ladder"] = build_reversal_ladder(
        discovery_map, current=current, volatility=current_vol,
        bias=bias, operational_bias=operational_bias,
        dealing_range=dealing_range, conditions=conditions,
        data_blocked=data_blocked, limit=MAX_LADDER_PER_SIDE,
        levels=levels, atr_1h=atr_1h)
    result["entry_analysis"]["buy_opportunities"] = result["research_candidate_map"]["buy"]["accepted_candidates"]
    result["entry_analysis"]["sell_opportunities"] = result["research_candidate_map"]["sell"]["accepted_candidates"]
    result["entry_analysis"]["excluded_candidates"] = [
        c for k in ("buy", "sell")
        for c in result["research_candidate_map"][k]["ranked_candidates"]
        if c["lifecycle"]["status"] != "ACCEPTED"
    ]
    result["entry_analysis"]["rocket_opportunities"] = sorted(
        result["research_candidate_map"]["buy"]["rocket_candidates"] +
        result["research_candidate_map"]["sell"]["rocket_candidates"],
        key=lambda x: x.get("setup_strength_score", 0), reverse=True)
    result["entry_analysis"]["pending_orders"] = select_pending_reversal_orders(
        result["research_candidate_map"], current, current_vol, data_blocked)
    result["entry_analysis"]["reversal_ladder"] = result["reversal_ladder"]
    result["entry_analysis"]["pending_orders"]["nearest_roadmap"] = {
        "order_policy": "CLOSEST_TO_FARTHEST_FROM_CURRENT_PRICE",
        "summary_ar": result["reversal_ladder"]["summary_ar"],
        "buy_levels": result["reversal_ladder"]["buy"],
        "sell_levels": result["reversal_ladder"]["sell"],
        "htf_buy_supports": result["reversal_ladder"]["htf_buy_levels"],
        "htf_sell_resistances": result["reversal_ladder"]["htf_sell_levels"],
    }
    result["screening_summary"]["rejected_width_zone_count"] = rejected_width_zones
    result["market_scenarios"] = build_market_scenarios(
        current, path, result["scenario_ladder"], per_tf, liquidity, result["data_integrity"])
    result["market_conditions"] = conditions
    result["scenario_lead"] = build_scenario_lead(result["market"], path, per_tf, liquidity, conditions)
    result["hidden_points"] = build_hidden_points(frames, per_tf, liquidity, current, buy_zones + sell_zones)
    result["scenario_analysis"] = build_scenarios_v2(
        current, per_tf, levels, bias, accepted, result["liquidity_report"])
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
        current, per_tf, result["scenario_analysis"], levels, result["scenario_lead"])
    effective_spread = float(spread_usd if spread_usd is not None else DEFAULT_SPREAD_USD) + float(DEFAULT_SLIPPAGE_USD)
    reversal_v94 = build_reversal_engine_v94(
        candidate_map=result["research_candidate_map"],
        levels=levels,
        liquidity_report=result["liquidity_report"],
        hidden_points=result["hidden_points"],
        current=current,
        atr_15m=current_vol,
        atr_1h=atr_1h,
        bias=bias,
        operational_bias=operational_bias,
        dealing_range=dealing_range,
        conditions=conditions,
        spread=effective_spread,
        data_blocked=data_blocked,
        ref_levels=ref_levels,
        per_tf=per_tf,
    )
    reversal_v94["connected_scenarios"] = build_connected_scenarios_v94(
        current=current,
        per_tf=per_tf,
        levels=levels,
        liquidity_report=result["liquidity_report"],
        hidden_points=result["hidden_points"],
        reversal_v94=reversal_v94,
        bias=bias,
        atr_15m=current_vol,
        atr_1h=atr_1h,
    )
    result["reversal_engine_v94"] = reversal_v94
    result["reversal_overview"] = {
        "current_price": round(current, 5),
        "strongest_buy": reversal_v94["strongest_buy"],
        "strongest_sell": reversal_v94["strongest_sell"],
        "strongest_nearby_buy": reversal_v94["strongest_nearby_buy"],
        "strongest_nearby_sell": reversal_v94["strongest_nearby_sell"],
        "nearest_realistic_buy": reversal_v94["nearest_realistic_buy"],
        "nearest_realistic_sell": reversal_v94["nearest_realistic_sell"],
        "conflict_zones": reversal_v94["conflict_zones"],
        "unresolved_conflicts": reversal_v94["unresolved_conflicts"],
        "macro_operational_conflict": reversal_v94["macro_operational_conflict"],
        "buy_ladder": reversal_v94["buy_ladder"],
        "sell_ladder": reversal_v94["sell_ladder"],
    }

    # v9.6 SINGLE SOURCE OF TRUTH: sync matching candidate targets/scores in ultra_pending_reversals,
    # strong_reversal_areas, and reversal_ladder so NO section ever contradicts reversal_engine_v94!
    v94_by_src_id = {
        z["source_candidate_id"]: z
        for z in (reversal_v94["buy_ladder"] + reversal_v94["sell_ladder"])
        if z.get("source_candidate_id")
    }
    v94_by_band = {
        (z["side"], round(float(z["zone_start"]), 3), round(float(z["zone_end"]), 3)): z
        for z in (reversal_v94["buy_ladder"] + reversal_v94["sell_ladder"])
    }
    def _find_v94_match(item: dict) -> Optional[dict]:
        cid = item.get("zone_id")
        if cid and cid in v94_by_src_id:
            return v94_by_src_id[cid]
        zbox = item.get("zone") or item.get("entry_zone") or {}
        if "low" in zbox and "high" in zbox:
            key_b = (item.get("side"), round(float(zbox["low"]), 3), round(float(zbox["high"]), 3))
            if key_b in v94_by_band:
                return v94_by_band[key_b]
        ref_p = item.get("reference_price")
        if ref_p is not None:
            for z in (reversal_v94["buy_ladder"] if item.get("side") == "BUY" else reversal_v94["sell_ladder"]):
                if float(z["zone_start"]) - 0.05 <= float(ref_p) <= float(z["zone_end"]) + 0.05:
                    return z
        return None

    for section_name in ("strong_reversal_areas", "ultra_pending_reversals"):
        sec = result.get(section_name) or {}
        for skey in ("buy", "sell"):
            synced_list = []
            for item in sec.get(skey) or []:
                match = _find_v94_match(item)
                if match is not None:
                    item["zone_id"] = match["zone_id"]
                    item["strength"] = match["strength_score"]
                    item["targets"] = [dict(t) for t in match["targets"]]
                    item["confirmed_targets"] = [dict(t) for t in match["confirmed_targets"]]
                    item["conditional_targets"] = [dict(t) for t in match["conditional_targets"]]
                    item["first_opposing_zone"] = match["first_opposing_zone"]
                    item["first_target_rr"] = match["first_target_rr"]
                    item["first_target_net_rr"] = match["first_target_net_rr"]
                    item["conditional_first_rr"] = match["conditional_first_rr"]
                    item["tf_context"] = match["tf_context"]
                    item["synced_with_v94"] = True
                    synced_list.append(item)
                elif not any(
                    cz["status"] == "UNRESOLVED" and (
                        max(float((item.get("zone") or {}).get("low", 0)), cz["zone_start"])
                        - min(float((item.get("zone") or {}).get("high", 0)), cz["zone_end"]) <= 0
                    )
                    for cz in reversal_v94["conflict_zones"]
                ):
                    item["synced_with_v94"] = False
                    synced_list.append(item)
            sec[skey] = synced_list

    rl = result.get("reversal_ladder") or {}
    for skey in ("buy", "sell"):
        synced_rl = []
        for item in rl.get(skey) or []:
            match = _find_v94_match(item)
            if match is not None:
                item["zone_id"] = match["zone_id"]
                item["strength"] = match["strength_score"]
                item["targets"] = [dict(t) for t in match["targets"]]
                item["confirmed_targets"] = [dict(t) for t in match["confirmed_targets"]]
                item["conditional_targets"] = [dict(t) for t in match["conditional_targets"]]
                item["first_opposing_zone"] = match["first_opposing_zone"]
                item["first_target_rr"] = match["first_target_rr"]
                item["first_target_net_rr"] = match["first_target_net_rr"]
                item["tf_context"] = match["tf_context"]
                item["synced_with_v94"] = True
                synced_rl.append(item)
        rl[skey] = synced_rl
    rl["conflict_zones"] = reversal_v94["conflict_zones"]
    rl["counts"]["buy"] = len(rl.get("buy") or [])
    rl["counts"]["sell"] = len(rl.get("sell") or [])
    result["entry_analysis"]["conflicts"] = list(result["research_candidate_map"].get("conflicts") or []) + list(reversal_v94["conflict_zones"])
    result["entry_analysis"]["conflict_zones"] = reversal_v94["conflict_zones"]
    return result


# ---------------------------------------------------------------------------
# Human-readable report for Telegram / AI formatting node
# ---------------------------------------------------------------------------

def fmt_price(value: Any) -> str:
    return "غير متاح" if value is None else f"{float(value):,.2f}"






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
    title, raw, impact = None, item, "HIGH"
    if isinstance(item, dict):
        raw = item.get("time") or item.get("datetime") or item.get("timestamp")
        title = item.get("title") or item.get("event")
        impact = str(item.get("impact") or item.get("severity") or "HIGH").strip().upper()
        if impact not in ("HIGH", "MEDIUM", "LOW"):
            impact = "HIGH"
    try:
        dt = parse_time(raw, "UTC")
    except Exception:
        return None
    return {"time": dt, "title": str(title) if title else "حدث اقتصادي", "impact": impact}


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


def _session_info(now: datetime, closed: bool) -> dict:
    """DST-aware gold session & killzone classifier using Europe/London and America/New_York."""
    lon = now.astimezone(ZoneInfo("Europe/London"))
    ny = now.astimezone(ZoneInfo("America/New_York"))
    lon_h = lon.hour + lon.minute / 60.0
    ny_h = ny.hour + ny.minute / 60.0
    utc_h = now.hour + now.minute / 60.0
    if closed:
        return {"killzone": "CLOSED", "in_session": False, "rollover": False}
    rollover = (16.8 <= ny_h < 18.2)
    lon_open = (8.0 <= lon_h < 16.5) and lon.weekday() < 5
    ny_open = (8.0 <= ny_h < 17.0) and ny.weekday() < 5
    if rollover:
        kz = "ROLLOVER"
    elif 8.0 <= lon_h < 11.0 and lon.weekday() < 5:
        kz = "LONDON_OPEN"
    elif 8.0 <= ny_h < 11.5 and ny.weekday() < 5:
        kz = "NY_AM_KILLZONE"
    elif lon_open and ny_open:
        kz = "LONDON_NY_OVERLAP"
    elif ny_open:
        kz = "NY_PM"
    elif lon_open:
        kz = "LONDON"
    elif 0.0 <= utc_h < 7.0:
        kz = "ASIAN"
    else:
        kz = "OFF_SESSION"
    return {"killzone": kz, "in_session": bool(lon_open or ny_open), "rollover": rollover}


def build_market_conditions(frames: Dict[str, List[dict]], current_vol: float,
                            now: Optional[datetime] = None,
                            news_events: Optional[List[dict]] = None,
                            price_is_live: bool = False) -> dict:
    now = now or datetime.now(timezone.utc)
    atr_4h = atr(frames["4h"]) if len(frames.get("4h", [])) >= 15 else 0.0
    ratio = (current_vol / atr_4h) if atr_4h > 0 else None
    quiet = ratio is not None and ratio < QUIET_ATR_RATIO
    # DST-aware gold market hours using America/New_York (closes Fri 17:00 ET, opens Sun 18:00 ET).
    ny_now = now.astimezone(ZoneInfo("America/New_York"))
    ny_wd, ny_hour = ny_now.weekday(), ny_now.hour + ny_now.minute / 60.0
    closed = ny_wd == 5 or (ny_wd == 4 and ny_hour >= 17) or (ny_wd == 6 and ny_hour < 18)
    s_info = _session_info(now, closed)
    in_session = s_info["in_session"]
    killzone = s_info["killzone"]
    rollover = s_info["rollover"]
    news_active, news_upcoming = [], []
    for ev in news_events or []:
        impact = ev.get("impact", "HIGH")
        win = HIGH_IMPACT_NEWS_WINDOW_MIN if impact == "HIGH" else (MED_IMPACT_NEWS_WINDOW_MIN if impact == "MEDIUM" else 0)
        minutes = (ev["time"] - now).total_seconds() / 60.0
        if win > 0 and -win <= minutes <= win:
            news_active.append(f"{ev['title']} [{impact}]")
        elif win < minutes <= 240 and impact in ("HIGH", "MEDIUM"):
            news_upcoming.append(f"{ev['title']} [{impact}] (بعد {int(minutes)} دقيقة)")
    anomaly, anomaly_note = False, None
    prim = frames.get("15min", [])
    if len(prim) >= 30:
        ranges = sorted(c["high"] - c["low"] for c in prim[-51:-1])
        if not ranges:
            median_range = 0.0
        elif len(ranges) % 2 == 1:
            median_range = ranges[len(ranges) // 2]
        else:
            mid_i = len(ranges) // 2
            median_range = (ranges[mid_i - 1] + ranges[mid_i]) / 2.0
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
    elif rollover:
        warnings.append("⏳ وقت الرول أوفر اليومي — السبريد يتضخم بشدة، تجنّب التنفيذ اللحظي.")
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
        "killzone": killzone, "rollover_window": rollover,
        "market_quiet": quiet,
        "atr_15m_to_4h_ratio": round(ratio, 4) if ratio is not None else None,
        "quiet_threshold": QUIET_ATR_RATIO,
        "news_active": news_active, "news_upcoming": news_upcoming,
        "anomalous_last_candle": anomaly, "anomaly_note": anomaly_note,
        "tradable": bool(not closed and in_session and not rollover and not quiet and not news_active and not anomaly),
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
        zone_score >= MIN_ROCKET_ENTRY_STRENGTH and c.get("rr_reliable") and
        checks.get("zone_touched_recently") and checks.get("liquidity_sweep") and
        checks.get("fresh_choch") and checks.get("directional_displacement") and
        checks.get("rejection_candle") and tradable)
    if rocket:
        return "ROCKET"
    if (near and zone_score >= MIN_STRONG_ENTRY_STRENGTH and c.get("evidence_qualified") and
            c.get("rr_reliable") and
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
    """Read-only view of the qualified candidates; nothing is recalculated here."""
    out = {}
    for key in ("buy", "sell"):
        ready = candidate_map.get(key, {}).get("qualified_candidates", []) if volatility > 0 else []
        if not ready:
            out[key] = None
            continue
        primary = dict(ready[0], selection_role="PRIMARY_PENDING_ORDER",
                       pending_order_type="CONDITIONAL_LIMIT_AREA",
                       pending_area_status="CONDITIONAL_PENDING_AREA" if ready[0]["confirmation"]["confirmed"]
                       else "WAIT_FOR_PRICE_AND_CONFIRMATION",
                       pending_selection_score=ready[0]["selection_score"],
                       selection_reason="، ".join(ready[0]["evidence_tags"]))
        backup = dict(ready[1], selection_role="SECONDARY_BACKUP_AREA") if len(ready) > 1 else None
        out[key] = {"primary": primary, "backup": backup, "candidate_count_in_monitor_range": len(ready),
                    "selection_score": primary["selection_score"],
                    "note": "منطقة تعليق تحليلية مشروطة؛ لا تنفيذ تلقائي."}
    return {**out,
            "selection_status": ("DATA_REVIEW_REQUIRED" if data_blocked else
                                 "PENDING_AREAS_SELECTED" if any(out.values()) else "NO_QUALIFIED_OPPORTUNITY"),
            "policy": "المناطق المؤهلة فقط؛ الترتيب = قوة الأدلة + قرب السعر."}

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
                        liquidity: dict, current: float,
                        zones: Optional[List[dict]] = None) -> dict:
    """Areas not obvious from swings, each with its proof; nothing generated."""
    areas: List[dict] = []

    def add(kind: str, lo: float, hi: float, tf: str, evidence: str, when: Optional[str]) -> None:
        areas.append({"kind": kind, "low": round(lo, 5), "high": round(hi, 5), "timeframe": tf,
                      "evidence_ar": evidence, "datetime": when,
                      "side": "above" if lo > current else "below" if hi < current else "at_price"})

    for tf in OPERATIONAL_TIMEFRAMES:
        candles = frames.get(tf) or []
        if len(candles) < MIN_COMPLETE_CANDLES:
            continue
        a, n = atr(candles), len(candles)
        for k in range(max(1, n - 80), n - 1):  # unfilled imbalance
            left, right = candles[k - 1], candles[k + 1]
            later = candles[k + 2:]
            if right["low"] - left["high"] >= 0.3 * a and all(c["low"] > left["high"] for c in later):
                top = min([right["low"]] + [c["low"] for c in later])
                add("IMBALANCE", left["high"], top, tf, "فجوة سعرية صاعدة لم تُملأ بالكامل", candles[k]["datetime"])
            if left["low"] - right["high"] >= 0.3 * a and all(c["high"] < left["low"] for c in later):
                bottom = max([right["high"]] + [c["high"] for c in later])
                add("IMBALANCE", bottom, left["low"], tf, "فجوة سعرية هابطة لم تُملأ بالكامل", candles[k]["datetime"])
        i = max(0, n - 100)  # accumulation / distribution: tight range then displacement out
        while i + 9 < n:
            box = candles[i:i + 8]
            hi, lo = max(c["high"] for c in box), min(c["low"] for c in box)
            out = candles[i + 8]
            if hi - lo <= 2.5 * a and abs(out["close"] - out["open"]) >= a and (out["close"] > hi or out["close"] < lo):
                add("ACCUMULATION" if out["close"] > hi else "DISTRIBUTION", lo, hi, tf,
                    "8 شموع في نطاق ضيق ثم اندفاع خارجه", out["datetime"])
                i += 8
            else:
                i += 1
    for z in zones or []:
        tf = z.get("anchor_timeframe", "")
        if "ORDER_BLOCK" in z["evidence_tags"] and not z.get("has_swing"):
            add("HIDDEN_ORDER_BLOCK", z["low"], z["high"], tf, "آخر شمعة معاكسة قبل اندفاع، ليست قمة/قاعًا ظاهرًا", z["origin_datetime"])
        if z.get("tests"):
            add("MITIGATION", z["low"], z["high"], tf, f"منطقة أعيد اختبارها {z['tests']} مرة دون إغلاق خلفها", z["origin_datetime"])
        if z.get("inducement_level") is not None:
            p = z["inducement_level"]
            add("INDUCEMENT", p, p, tf, "قمة/قاع صغير غير مسحوب أمام منطقة قوية (طُعم سيولة)", z["origin_datetime"])
    for p in (liquidity.get("equal_highs", []) + liquidity.get("equal_lows", []) +
              liquidity.get("higher_timeframe_pools", [])):
        if p.get("touches", 0) >= 3 and not p.get("swept") and p.get("timeframe") in OPERATIONAL_TIMEFRAMES:
            add("LIQUIDITY_ENGINEERING", p["price"], p["price"], p["timeframe"],
                f"{p['touches']} لمسات متساوية تراكم أوقاف", p.get("last_seen"))
    unique: List[dict] = []
    for x in sorted(areas, key=lambda x: (abs((x["low"] + x["high"]) / 2 - current), x["kind"])):
        if not any(u["kind"] == x["kind"] and zone_gap(u, x) <= DUPLICATE_GAP_MIN / 2 for u in unique):
            unique.append(x)
    swing_above, swing_below = [], []
    for tf in OPERATIONAL_TIMEFRAMES:
        candles = frames.get(tf) or []
        highs, lows = pivots(candles) if candles else ([], [])
        for p, kind in [(p, "SWING_HIGH") for p in highs] + [(p, "SWING_LOW") for p in lows]:
            item = {"price": round(p["price"], 5), "type": kind, "timeframe": tf, "datetime": p["datetime"],
                    "source": "CONFIRMED_OHLC_PIVOT", "age_candles": len(candles) - 1 - p["index"]}
            (swing_above if p["price"] > current else swing_below).append(item)
    key_levels = []
    for tf in CONTEXT_TIMEFRAMES:
        candles = frames.get(tf) or []
        if candles:
            last = candles[-1]
            for name, price in ((f"قمة آخر شمعة {tf}", last["high"]), (f"قاع آخر شمعة {tf}", last["low"])):
                key_levels.append({"name": name, "price": round(price, 5), "timeframe": tf,
                                   "source": "OHLC_COMPLETED_CANDLE",
                                   "side": "above" if price > current else "below" if price < current else "at_price"})
    pools = liquidity.get("higher_timeframe_pools", [])
    return {
        "areas": unique[:20],
        "key_levels_above": sorted((x for x in key_levels if x["side"] == "above"), key=lambda x: x["price"]),
        "key_levels_below": sorted((x for x in key_levels if x["side"] == "below"), key=lambda x: -x["price"]),
        "key_levels_at_price": [x for x in key_levels if x["side"] == "at_price"],
        "operational_swing_points_above": sorted(swing_above, key=lambda x: x["price"]),
        "operational_swing_points_below": sorted(swing_below, key=lambda x: -x["price"]),
        "liquidity_pools_above": [dict(p) for p in pools if p["price"] > current and not p.get("swept")],
        "liquidity_pools_below": [dict(p) for p in pools if p["price"] < current and not p.get("swept")],
        "generated_round_number_levels": [],
        "note": "كل المستويات مستندة إلى OHLC؛ لا توجد بيانات دفتر أوامر."
    }


CHECK_AR = {
    "zone_touched_recently": "لمس المنطقة", "rejection_candle": "شمعة رفض/ابتلاع",
    "directional_displacement": "إزاحة", "fresh_bos": "BOS",
    "fresh_choch": "CHoCH", "fresh_micro_mss": "MSS", "liquidity_sweep": "سحب سيولة",
    "higher_timeframe_alignment": "توافق الاتجاه الأعلى"
}






# ---------------------------------------------------------------------------
# v8.0: decisive verdicts, nothing silently excluded, scenario playbook
# ---------------------------------------------------------------------------

GRADE_LABELS = {
    "A+": "🔥 قوية جدًا", "A": "💪 قوية", "B": "🟡 متوسطة", "C": "⚪ ضعيفة"
}


def _apply_context_score_adjustments(c: dict, directional_bias: str,
                                     conditions: Optional[dict],
                                     operational_bias: str = "NEUTRAL",
                                     dealing_range: Optional[dict] = None) -> None:
    """Dynamically adapt zone score to macro+operational bias, Premium/Discount, RSI,
    HTF confluence, zone width, distance, live confirmation, and market regime."""
    raw = float(c.get("raw_zone_score", c.get("zone_score") or 0))
    score = raw
    adjustments: List[str] = []
    buy = c["side"] == "BUY"
    expected = "BULLISH" if buy else "BEARISH"
    opposed = directional_bias in ("BULLISH", "BEARISH") and directional_bias != expected
    op_aligned = operational_bias == expected
    op_opposed = operational_bias in ("BULLISH", "BEARISH") and operational_bias != expected
    tags = set(c.get("evidence_tags", []))
    tfs = set(c.get("zone_timeframes", []))
    has_htf = bool(tfs & {"1h", "4h"})
    has_4h = "4h" in tfs
    conf = c.get("confirmation", {})
    checks = conf.get("checks", {})

    # 1. Macro + operational bias alignment (v9.5: balanced so counter-trend reversal zones stay visible!)
    if directional_bias == expected and op_aligned:
        score += 8.0
        adjustments.append("+8 متوافقة مع الاتجاه العام والتشغيلي")
    elif directional_bias == expected:
        score += 5.0
        adjustments.append("+5 متوافقة مع الاتجاه العام")
    elif op_aligned and directional_bias == "NEUTRAL":
        score += 4.0
        adjustments.append("+4 متوافقة مع اتجاه الفريمات التشغيلية")
    elif opposed:
        strong_counter = (
            (has_4h and "BOS" in tags)
            or ("LIQUIDITY_SWEEP" in tags and "BOS" in tags and has_htf)
            or ("ORDER_BLOCK" in tags or "BREAKER_FLIP" in tags or "FVG_FRESH" in tags)
            or (checks.get("liquidity_sweep") and (checks.get("fresh_choch") or checks.get("fresh_micro_mss")))
        )
        if strong_counter:
            score -= 3.0
            adjustments.append("-3 عكس الاتجاه العام لكن مدعومة ببنية انعكاسية")
        else:
            score -= 8.0
            adjustments.append("-8 عكس الاتجاه العام — يُفضّل تأكيد انعكاس حي")
    elif op_opposed:
        score -= 4.0
        adjustments.append("-4 عكس اتجاه الفريمات التشغيلية")

    # 2. Light 15m standalone adjustment (real nearby 15m zones produce genuine intraday reactions)
    if not has_htf:
        score -= 3.0
        adjustments.append("-3 منطقة 15د منفردة (تفاعل سريع)")

    # 3. Dealing-range Premium / Discount positioning
    dr_ratio = c.get("dealing_range_ratio")
    if dr_ratio is None and dealing_range and dealing_range.get("valid"):
        z = c.get("entry_zone", {})
        mid = (float(z.get("low", 0)) + float(z.get("high", 0))) / 2.0
        dr_ratio = zone_range_ratio(mid, dealing_range)
    if dr_ratio is not None:
        if (buy and dr_ratio <= 0.45) or (not buy and dr_ratio >= 0.55):
            score += 6.0
            adjustments.append("+6 في منطقة خصم/علاوة مناسبة (Discount/Premium)")
        elif (buy and dr_ratio >= 0.72) or (not buy and dr_ratio <= 0.28):
            score -= 4.0
            adjustments.append("-4 شراء في علاوة عميقة/بيع في خصم عميق")

    # 4. Origin RSI exhaustion bonus
    o_rsi = c.get("origin_rsi")
    if o_rsi is not None:
        if (buy and o_rsi <= 38.0) or (not buy and o_rsi >= 62.0):
            score += 5.0
            adjustments.append(f"+5 تشبع RSI عند أصل المنطقة ({o_rsi:.1f})")

    # 5. Zone precision width hygiene (proximity MUST NOT inflate evidence strength!)
    raw_w = c.get("width_atr_raw")
    if raw_w is not None and raw_w > 1.5:
        score -= 4.0
        adjustments.append("-4 منطقة عريضة (>1.5 ATR)")
    dist_src = c.get("distance_source_atr")
    c["proximity_note"] = (
        "قريبة جدًا من السعر (المسافة لا ترفع قوة الأدلة)" if (dist_src is not None and dist_src <= 1.5)
        else "متوسطة البعد عن السعر" if (dist_src is not None and dist_src <= 4.0)
        else "بعيدة عن السعر الحالي" if dist_src is not None else None
    )

    # 6. Live confirmation & invalidation
    if conf.get("invalidated_after_touch"):
        score -= 30.0
        adjustments.append("-30 انكسرت بعد لمسها")
    elif conf.get("reversal_confirmed"):
        score += 12.0
        adjustments.append("+12 تأكيد انعكاس حي كامل")
    elif conf.get("confirmed"):
        score += 8.0
        adjustments.append("+8 تأكيد استمرار/انعكاس حي")

    # 7. Regime guard
    if conditions:
        if conditions.get("anomalous_last_candle"):
            score -= 5.0
            adjustments.append("-5 آخر شمعة 15د شاذة")
        if conditions.get("market_quiet"):
            score -= 5.0
            adjustments.append("-5 السوق هادئ جداً")

    score = compress_evidence_score(score)
    c["raw_zone_score"] = round(raw, 1)
    c["zone_score"] = score
    c["score_adjustments"] = adjustments


def grade_candidate(c: dict, conditions: Optional[dict]) -> dict:
    """Labels only. The score is the zone's evidence score; it never qualifies by itself."""
    score = float(c.get("zone_score") or 0)
    grade = "A+" if score >= 85 else "A" if score >= 70 else "B" if score >= 50 else "C"
    strengths = list(c.get("evidence_tags", []))
    opposed = c.get("timeframe_alignment", {}).get("opposed_names", [])
    weaknesses = (["ناقص: " + "، ".join(c["conditions_missing"][:4])] if c.get("conditions_missing") else [])
    if opposed:
        weaknesses.append("ضدها: " + tf_names_ar(opposed))
    targets = c.get("targets", [])
    return {
        "conviction_score": score, "setup_strength_score": score, "research_quality_score": score,
        "grade": grade, "verdict_ar": f"{GRADE_LABELS[grade]} (قوة أدلة، ليست احتمال ربح)",
        "strength_grade": "STRONG" if score >= 70 else "MODERATE" if score >= 50 else "WEAK",
        "strengths": strengths, "weaknesses": weaknesses, "penalties": [],
        "playbook": {
            "entry_rule": f"انتظر وصول السعر إلى {fmt_price(c.get('entry_reference'))} وشمعة رفض على 15د/1س",
            "tp_rule": (f"الهدف الأول {fmt_price(targets[0]['price'])}" if targets else "لا يوجد هدف مرصود"),
            "cancel_rule": f"إغلاق خلف {fmt_price(c.get('stop_loss_reference'))} يلغي الفكرة"}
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
    out["note"] = (f"مناطق اتفحصت واستُبعدت بسبب واضح — مش محذوفة بصمت. "
                   f"المناطق الأعرض من {MAX_ZONE_WIDTH_ATR} ATR بتُستبعد من الخطط التشغيلية وتظهر هنا.")
    return out




def build_scenario_playbook(current: float, per_tf: Dict[str, dict], scenarios: dict,
                            levels: List[dict], lead: dict) -> dict:
    def steps(up: bool) -> List[dict]:
        out = []
        for x in levels_beyond(levels, current, up)[:6]:
            price = x["low"] if up else x["high"]
            out.append({"price": round(price, 2), "kind": x["reason_ar"], "type": "LEVEL", "zone": None,
                        "distance_points": round(abs(price - current), 2),
                        "distance_pct": round(abs(price - current) / current * 100, 2),
                        "expect_ar": x["expected_role_ar"]})
        return out

    def trigger(key: str) -> Optional[dict]:
        sc = scenarios.get(key)
        if not sc:
            return None
        tf = sc["trigger"]["timeframe"]
        direction = ((per_tf.get(tf) or {}).get("structure") or {}).get("direction")
        against = direction == ("BEARISH" if key == "bullish" else "BULLISH")
        with_it = direction == ("BULLISH" if key == "bullish" else "BEARISH")
        return {"price": round(sc["trigger"]["price"], 2), "timeframe": tf, "role": "STRUCTURE_TRIGGER",
                "required_event": "CHoCH" if against else "BOS" if with_it else "RANGE_BREAK",
                "confirmation": "CANDLE_CLOSE_BEYOND_LEVEL_AND_HOLD",
                "distance_points": round(abs(sc["trigger"]["price"] - current), 2)}

    return {"current": round(current, 2), "lead": lead, "up": steps(True), "down": steps(False),
            "confirm_up": trigger("bullish"), "confirm_down": trigger("bearish"),
            "note": "مستويات مستنتجة من الشموع؛ الحركة بينها غير مضمونة."}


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
        inv_dir = "تحت" if lead.get("lead") == "BULLISH" else "فوق"
        lines.extend(["", f"السيناريو يبطل لو السعر أغلق {inv_dir} {fmt_price(other['price'])}."])
    lines.append("تنبيه: ترجيح فني من اتفاق الفريمات، مش توقع مؤكد.")
    return "\n".join(lines)


def _dir_word(side: str) -> str:
    return "شراء" if side == "BUY" else "بيع"






def _all_candidates(result: dict) -> Dict[str, List[dict]]:
    cmap = result.get("research_candidate_map", {})
    out = {}
    for key in ("buy", "sell"):
        items = list(cmap.get(key, {}).get("ranked_candidates", []))
        items.sort(key=lambda x: (-x.get("conviction_score", 0), x.get("distance_source_atr", 999)))
        out[key] = items
    return out


def _market_point_targets(price: Any, direction: str, result: dict, limit: int = 3) -> List[dict]:
    """Next real levels from the single level map (no spacing arithmetic)."""
    if price is None or direction not in ("up", "down"):
        return []
    up = direction == "up"
    found = levels_beyond(result.get("support_resistance", []), float(price), up)[:limit]
    return [{"name": f"مستوى مراقبة {i + 1}", "price": x["low"] if up else x["high"], "source": x["reason_ar"]}
            for i, x in enumerate(found)]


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
        "execution_ready", "playbook", "entry_label", "entry_evidence"
    ):
        out.pop(key, None)
    out["status"] = "OBSERVATIONAL_MARKET_AREA_ONLY"
    return out


def _sanitize_public_result(value: Any, parent_key: str = "") -> Any:
    """Consistently honor STRIP_EXECUTION_FIELDS across ALL sections (no half-sanitization)."""
    if not STRIP_EXECUTION_FIELDS:
        if isinstance(value, dict) and parent_key == "":
            out = dict(value)
            out["execution_prices_stripped"] = False
            return out
        return value
    if isinstance(value, list):
        return [_sanitize_public_result(item, parent_key) for item in value]
    if isinstance(value, dict):
        out = {k: v for k, v in value.items()}
        if parent_key == "":
            out["execution_prices_stripped"] = True
            for rep_key in ("telegram_report", "telegram_report_parts", "telegram_report_legacy",
                            "telegram_scenario_report", "telegram_all_zones_report", "telegram_all_zones_parts"):
                out.pop(rep_key, None)
        if parent_key == "entry_analysis":
            out = {k: v for k, v in out.items() if k not in {"buy_plan", "sell_plan", "best_plan"}}
        if "side" in out and "entry_zone" in out and (
            "conviction_score" in out or "setup_strength_score" in out
        ):
            return _safe_public_candidate(out)
        if "reference_price" in out and "zone" in out and "targets" in out:
            out.pop("reference_price", None)
            out.pop("targets", None)
        if "zone_start" in out and "zone_end" in out and "reference_price" in out and "targets" in out:
            for exec_k in ("reference_price", "stop_loss_reference", "refined_stop_loss", "stop_basis", "risk_points", "targets", "first_target_rr", "first_target_net_rr"):
                out.pop(exec_k, None)
            out["status"] = "OBSERVATIONAL_MARKET_AREA_ONLY"
        return {k: _sanitize_public_result(v, k) for k, v in out.items()}
    return value


STRONG_REVERSAL_MIN_SCORE = float(os.getenv("STRONG_REVERSAL_MIN_SCORE", "70"))


def _pending_precision_score(c: dict) -> float:
    """Pre-touch institutional reversal precision score (0-100). NEVER uses live touch confirmation."""
    tags = set(c.get("evidence_tags", []))
    tfs = set(c.get("zone_timeframes", []))
    score = 0.0
    # 1. Timeframe seniority & MTF nesting (fair floor for real 15m intraday reversal zones)
    if "4h" in tfs and ("1h" in tfs or "15min" in tfs):
        score += 21.0
    elif "4h" in tfs:
        score += 17.0
    elif "1h" in tfs and "15min" in tfs:
        score += 15.0
    elif "1h" in tfs:
        score += 11.0
    elif "15min" in tfs:
        score += 7.0
    if c.get("nested_refinement"):
        score += 8.0
    elif "MTF_CONFLUENCE" in tags:
        score += 4.0
    # 2. Institutional origin evidence
    if "DISPLACEMENT" in tags:
        score += 10.0
    if "ORDER_BLOCK" in tags:
        score += 8.0
    elif "BREAKER_FLIP" in tags:
        score += 7.0
    if "BOS" in tags:
        score += 12.0
    elif "MICRO_MSS" in tags:
        score += 6.0
    if "FVG_FRESH" in tags:
        score += 9.0
    elif "FVG" in tags:
        score += 4.0
    if "LIQUIDITY_SWEEP" in tags:
        score += 6.0
    if "VOLUME_EXPANSION" in tags:
        score += 4.0
    if "REJECTION" in tags:
        score += 5.0
    if "INDUCEMENT" in tags:
        score += 3.0
    # 3. Freshness balance (multi-tested institutional floors/ceilings are real reaction zones)
    tests = int(c.get("zone_tests") or 0)
    if tests == 0:
        score += 8.0
    elif tests == 1:
        score += 2.0
    elif tests == 2:
        score -= 2.0
    else:
        score -= 6.0
    # 4. Dealing-range Premium/Discount/OTE & gold session references
    if c.get("in_ote_zone"):
        score += 7.0
    else:
        dr_z = c.get("dealing_range_zone")
        buy = c.get("side") == "BUY"
        if (buy and dr_z == "DISCOUNT") or (not buy and dr_z == "PREMIUM"):
            score += 4.0
        elif (buy and dr_z == "PREMIUM") or (not buy and dr_z == "DISCOUNT"):
            score -= 2.0
    if "PWH_PWL_CONFLUENCE" in tags:
        score += 6.0
    elif "PDH_PDL_CONFLUENCE" in tags:
        score += 5.0
    if "ASIAN_RANGE_CONFLUENCE" in tags:
        score += 3.0
    # 5. Precision width hygiene
    raw_w = c.get("width_atr_raw")
    if raw_w is not None:
        if raw_w <= 1.0:
            score += 4.0
        elif raw_w > ULTRA_MAX_ZONE_WIDTH_ATR:
            score -= 3.0
    # 6. Light counter-trend adjustment (reversals naturally form against the prior leg!)
    has_htf_shift = ("4h" in tfs and "BOS" in tags) or ("LIQUIDITY_SWEEP" in tags and "BOS" in tags)
    if not c.get("directional_alignment") and not has_htf_shift:
        score -= 2.0
    # Smooth compression above 82 so strong setups differentiate cleanly
    if score > 82.0:
        score = 82.0 + (score - 82.0) * 0.40
    return round(max(0.0, min(97.0, score)), 1)


def ultra_pending_reversals(candidate_map: dict, data_blocked: bool = False,
                            limit: int = 4) -> dict:
    """Dedicated pre-touch PENDING LIMIT reversal list — ordered closest to farthest within each tier."""
    out = {}
    for key in ("buy", "sell"):
        picked = []
        if not data_blocked:
            for c in candidate_map.get(key, {}).get("accepted_candidates", []):
                if not c.get("evidence_qualified"):
                    continue
                if c.get("entry_reference") is None or c.get("stop_loss_reference") is None or not c.get("targets"):
                    continue
                if c.get("confirmation", {}).get("invalidated_after_touch"):
                    continue
                tfs = set(c.get("zone_timeframes", []))
                if ULTRA_REQUIRE_HTF and not (tfs & {"1h", "4h"}):
                    continue
                tests = int(c.get("zone_tests") or 0)
                if tests > 1:
                    continue
                raw_w = c.get("width_atr_raw")
                if raw_w is not None and raw_w > MAX_ZONE_WIDTH_ATR:
                    continue
                net_rr = c.get("first_target_net_rr")
                if net_rr is None or net_rr < ULTRA_MIN_NET_RR or net_rr > ULTRA_MAX_NET_RR:
                    continue
                dist_atr = c.get("distance_source_atr")
                if dist_atr is not None and dist_atr > MAX_PENDING_DISTANCE_ATR:
                    continue
                pscore = _pending_precision_score(c)
                if pscore < HIGH_LIMIT_MIN_SCORE:
                    continue
                is_ultra = (
                    pscore >= ULTRA_MIN_SCORE
                    and (not ULTRA_REQUIRE_VIRGIN or tests == 0)
                )
                tier = "ULTRA_LIMIT" if is_ultra else "HIGH_LIMIT"
                picked.append({
                    "side": c["side"],
                    "pending_tier": tier,
                    "order_type": "BUY_LIMIT" if c["side"] == "BUY" else "SELL_LIMIT",
                    "precision_score": pscore,
                    "strength": c["zone_score"],
                    "zone": dict(c["entry_zone"]),
                    "refined_zone": dict(c.get("refined_zone", c["entry_zone"])),
                    "nested_refinement": bool(c.get("nested_refinement")),
                    "reference_price": c["entry_reference"],
                    "stop_loss": c["stop_loss_reference"],
                    "refined_stop_loss": c.get("refined_stop_loss"),
                    "first_target_rr": c.get("first_target_rr"),
                    "first_target_net_rr": net_rr,
                    "refined_net_rr": c.get("refined_net_rr"),
                    "targets": [dict(t) for t in c["targets"]],
                    "dealing_range_zone": c.get("dealing_range_zone"),
                    "in_ote_zone": bool(c.get("in_ote_zone")),
                    "reference_confluences": list(c.get("reference_confluences", [])),
                    "timeframes": list(c["zone_timeframes"]),
                    "evidence": list(c["evidence_tags"]),
                    "zone_tests": tests,
                    "trade_management": dict(c.get("trade_management", {})),
                    "distance_from_current": c.get("distance_from_current"),
                    "distance_source_atr": dist_atr,
                    "zone_state": c.get("zone_state", "PENDING"),
                    "requires_live_confirmation": False,
                    "status": "READY_PENDING_LIMIT",
                })
        # v9.2: sort strictly closest-to-farthest within each precision tier
        picked.sort(key=lambda x: (x["pending_tier"] != "ULTRA_LIMIT", x["distance_from_current"], -x["precision_score"]))
        out[key] = picked[:limit]
    return out


def _zone_analyst_read(c: dict, pscore: float, tier: str,
                       bias: str, conditions: Optional[dict]) -> str:
    """Build a concise, realistic Arabic analyst sentence explaining the zone's story."""
    buy = c["side"] == "BUY"
    tags = set(c.get("evidence_tags", []))
    tfs = set(c.get("zone_timeframes", []))
    tests = int(c.get("zone_tests") or 0)
    parts: List[str] = []

    if c.get("zone_state") == "TESTING_NOW":
        parts.append("السعر يختبرها حاليًا")
    elif tests == 0:
        parts.append("منطقة بكر لم تُختبر بعد")
    else:
        parts.append("اختُبرت مرة واحدة سابقًا (سيولة أقل نسبيًا)")

    origin_bits = []
    if "ORDER_BLOCK" in tags:
        origin_bits.append("أوردر بلوك")
    elif "BREAKER_FLIP" in tags:
        origin_bits.append("كسر وتحول دور (Breaker/Flip)")
    if "FVG_FRESH" in tags:
        origin_bits.append("فجوة FVG مفتوحة")
    if "BOS" in tags and "BREAKER_FLIP" not in tags:
        origin_bits.append("كسر هيكل BOS")
    elif "MICRO_MSS" in tags:
        origin_bits.append("تحول هيكل MSS")
    if "LIQUIDITY_SWEEP" in tags:
        origin_bits.append("سحب سيولة")
    if origin_bits:
        parts.append("مدعومة بـ " + " + ".join(origin_bits[:3]))

    if c.get("in_ote_zone"):
        parts.append("داخل منطقة OTE الذهبية")
    else:
        dr_z = c.get("dealing_range_zone")
        if buy and dr_z == "DISCOUNT":
            parts.append("في منطقة خصم (شراء مريح)")
        elif not buy and dr_z == "PREMIUM":
            parts.append("في منطقة علاوة (بيع مريح)")
        elif (buy and dr_z == "PREMIUM") or (not buy and dr_z == "DISCOUNT"):
            parts.append("موقعها السعري غير مثالي بالنسبة للنطاق")

    expected = "BULLISH" if buy else "BEARISH"
    if bias == expected:
        parts.append("ومع الاتجاه العام")
    elif bias in ("BULLISH", "BEARISH"):
        if "4h" in tfs and "BOS" in tags:
            parts.append("عكس الاتجاه العام لكن مدعومة بكسر هيكل 4س")
        else:
            parts.append("عكس الاتجاه العام — احترم التأكيد أو خفف المخاطرة")

    rr = c.get("first_target_rr")
    net_rr = c.get("first_target_net_rr")
    obs = c.get("first_obstacle")
    if c.get("confirmation", {}).get("invalidated_after_touch"):
        parts.append("⚠️ كُسرت بإغلاق بعد اللمس — ملغاة")
    elif conditions and conditions.get("market_closed"):
        parts.append("للمراجعة قبل الافتتاح (السوق مغلق)")
    elif conditions and conditions.get("news_active"):
        parts.append("لا تنفيذ أثناء الخبر النشط")
    elif not c.get("targets"):
        parts.append("بدون هدف هيكلي قوي واضح حتى الآن")
    elif rr is not None and rr < MIN_TARGET_RR:
        parts.append(f"أقرب حاجز قوي قريب جدًا (RR {rr:.2f}) — تفاعل أو جني جزئي فقط")
    elif obs:
        parts.append(f"انتبه لعائق بسيط عند {fmt_price(obs['price'])}")
    elif tier == "ULTRA_LIMIT":
        parts.append("جاهزة كأمر معلق عالي الدقة")
    elif tier == "HIGH_LIMIT":
        parts.append(f"مرشحة كأمر معلق جيد (صافي R:R {net_rr})")
    elif tier == "CONFIRM_FIRST":
        parts.append("انتظر شمعة رفض أو CHoCH/MSS داخلها قبل الدخول")

    return "، ".join(parts) + "."


def _build_htf_reaction_levels(levels: Optional[List[dict]], current: float,
                               bias: str, atr_1h: float,
                               existing: Dict[str, List[dict]],
                               limit: int = 4) -> Tuple[List[dict], List[dict]]:
    """Extract real major structural S/R reaction levels (1day/1week/1month or un-zoned strong 4h/1h)
    not already covered by the intraday ladder — so strong trends never leave a blind 'no levels' side."""
    if not levels:
        return [], []
    dedupe_gap = max(DUPLICATE_GAP_MIN, 0.45 * float(atr_1h or 0))
    out_buy: List[dict] = []
    out_sell: List[dict] = []
    for role, side, target_list, existing_items in (
        ("SUPPORT", "BUY", out_buy, existing.get("buy", [])),
        ("RESISTANCE", "SELL", out_sell, existing.get("sell", [])),
    ):
        buy = side == "BUY"
        cands = []
        for lv in levels:
            if lv.get("role") != role or lv.get("zone_only"):
                continue
            tfs = set(lv.get("timeframes") or [])
            is_htf_ctx = bool(tfs & {"1day", "1week", "1month"})
            is_major_intraday = bool(lv.get("is_strong") or (lv.get("flipped") and (tfs & {"1h", "4h"})))
            if not (is_htf_ctx or is_major_intraday):
                continue
            ref = float(lv["high"] if buy else lv["low"])
            dist = abs(current - ref)
            # Skip levels already represented by an intraday ladder zone
            if any(z["zone"]["low"] - dedupe_gap <= ref <= z["zone"]["high"] + dedupe_gap for z in existing_items):
                continue
            cands.append((dist, lv, ref, is_htf_ctx))
        cands.sort(key=lambda t: t[0])
        for dist, lv, ref, is_htf_ctx in cands:
            if any(abs(ref - x["reference_price"]) <= dedupe_gap for x in target_list):
                continue
            expected = "BULLISH" if buy else "BEARISH"
            counter = bias in ("BULLISH", "BEARISH") and bias != expected
            tf_txt = tf_names_ar(lv.get("timeframes") or [])
            role_note = (
                f"مستوى {'دعم' if buy else 'مقاومة'} كبير ({tf_txt}) — "
                + ("عكس الاتجاه العام؛ انتظر رفض/CHoCH قبل الدخول" if counter else "متوافق مع الاتجاه العام؛ راقب إعادة الاختبار")
            )
            target_list.append({
                "side": side,
                "order_type": "BUY_WATCH_HTF" if buy else "SELL_WATCH_HTF",
                "ladder_tier": "HTF_REACTION",
                "ladder_tier_ar": "ارتداد فريم كبير (انتظر تأكيد)" if is_htf_ctx else "إعادة اختبار هيكلي",
                "zone": {"low": round(float(lv["low"]), 5), "high": round(float(lv["high"]), 5)},
                "reference_price": round(ref, 5),
                "distance_from_current": round(dist, 2),
                "strength": lv.get("strength", 0),
                "timeframes": list(lv.get("timeframes") or []),
                "evidence": ["HTF_REACTION"] + (["BREAKER_FLIP"] if lv.get("flipped") else []),
                "reason_ar": lv.get("reason_ar", ""),
                "counter_trend": counter,
                "analyst_read_ar": f"{lv.get('reason_ar', '')}. {role_note}.",
            })
            if len(target_list) >= limit:
                break
    return out_buy, out_sell


def build_reversal_ladder(candidate_map: dict, current: float, volatility: float,
                          bias: str = "NEUTRAL", operational_bias: str = "NEUTRAL",
                          dealing_range: Optional[dict] = None,
                          conditions: Optional[dict] = None,
                          data_blocked: bool = False,
                          limit: int = MAX_LADDER_PER_SIDE,
                          levels: Optional[List[dict]] = None,
                          atr_1h: float = 0.0) -> dict:
    """Closest-to-farthest BUY (below price) & SELL (above price) reversal entry map.
    Never hides real structural zones because of weekend/news/strict ULTRA filters; instead
    labels each zone honestly as ULTRA_LIMIT / HIGH_LIMIT / CONFIRM_FIRST / WATCH,
    plus real HTF Daily/Weekly/Monthly reaction levels so trend extremes never go blind."""
    market_paused = bool(
        data_blocked
        or (conditions and (
            conditions.get("market_closed")
            or conditions.get("news_active")
            or conditions.get("anomalous_last_candle")
            or conditions.get("market_quiet")
        ))
    )
    ladder: Dict[str, List[dict]] = {"buy": [], "sell": []}
    for key, side in (("buy", "BUY"), ("sell", "SELL")):
        buy = side == "BUY"
        raw_items = []
        for c in candidate_map.get(key, {}).get("accepted_candidates", []):
            z = c["entry_zone"]
            ref = c.get("entry_reference")
            if ref is None:
                continue
            testing = c.get("zone_state") == "TESTING_NOW" or (z["low"] <= current <= z["high"])
            if not testing:
                if buy and z["low"] > current:
                    continue
                if not buy and z["high"] < current:
                    continue
            pscore = _pending_precision_score(c)
            tfs = set(c.get("zone_timeframes", []))
            has_htf = bool(tfs & {"1h", "4h"})
            tests = int(c.get("zone_tests") or 0)
            net_rr = c.get("first_target_net_rr")
            rr = c.get("first_target_rr")
            invalidated = bool(c.get("confirmation", {}).get("invalidated_after_touch"))
            dist = float(c.get("distance_from_current") or abs(current - ref))
            dist_atr = c.get("distance_source_atr")
            rr_ok = (net_rr is not None and ULTRA_MIN_NET_RR <= net_rr <= ULTRA_MAX_NET_RR)
            ev_ok = bool(c.get("evidence_qualified"))
            confirmed = bool(c.get("confirmation", {}).get("reversal_confirmed") or c.get("confirmation", {}).get("confirmed"))
            expected = "BULLISH" if buy else "BEARISH"
            counter = bias in ("BULLISH", "BEARISH") and bias != expected
            has_htf_shift = ("4h" in tfs and "BOS" in set(c.get("evidence_tags", []))) or (
                "LIQUIDITY_SWEEP" in set(c.get("evidence_tags", [])) and "BOS" in set(c.get("evidence_tags", []))
            )

            if invalidated:
                tier = "INVALIDATED"
                tier_ar = "ملغاة (كُسرت)"
            elif not market_paused and ev_ok and has_htf and tests == 0 and rr_ok and pscore >= ULTRA_MIN_SCORE and (dist_atr is None or dist_atr <= MAX_PENDING_DISTANCE_ATR):
                tier = "ULTRA_LIMIT"
                tier_ar = "أمر معلق فائق الدقة"
            elif not market_paused and ev_ok and has_htf and tests <= 1 and rr_ok and pscore >= HIGH_LIMIT_MIN_SCORE and (dist_atr is None or dist_atr <= MAX_PENDING_DISTANCE_ATR):
                tier = "HIGH_LIMIT"
                tier_ar = "أمر معلق عالي الجودة"
            elif ev_ok and (rr is None or rr >= MIN_TARGET_RR) and (confirmed or (not counter or has_htf_shift)):
                tier = "CONFIRM_FIRST"
                tier_ar = "تفاعل وانتظار تأكيد"
            else:
                tier = "WATCH"
                tier_ar = "منطقة مراقبة"

            if tier == "INVALIDATED":
                continue

            raw_items.append({
                "side": side,
                "order_type": "BUY_LIMIT" if buy else "SELL_LIMIT",
                "ladder_tier": tier,
                "ladder_tier_ar": tier_ar,
                "zone_state": c.get("zone_state", "PENDING"),
                "testing_now": testing,
                "distance_from_current": round(dist, 2),
                "distance_15m_atr": c.get("distance_atr"),
                "distance_source_atr": dist_atr,
                "zone": dict(z),
                "refined_zone": dict(c.get("refined_zone", z)),
                "nested_refinement": bool(c.get("nested_refinement")),
                "reference_price": ref,
                "entry_evidence": list(c.get("entry_evidence", [])),
                "stop_loss": c.get("stop_loss_reference"),
                "refined_stop_loss": c.get("refined_stop_loss"),
                "risk_points": c.get("risk_points"),
                "first_target_rr": rr,
                "first_target_net_rr": net_rr,
                "refined_net_rr": c.get("refined_net_rr"),
                "targets": [dict(t) for t in c.get("targets", [])[:2]],
                "first_obstacle": c.get("first_obstacle"),
                "precision_score": pscore,
                "strength": c.get("zone_score"),
                "timeframes": list(c.get("zone_timeframes", [])),
                "evidence": list(c.get("evidence_tags", [])),
                "zone_tests": tests,
                "dealing_range_zone": c.get("dealing_range_zone"),
                "in_ote_zone": bool(c.get("in_ote_zone")),
                "reference_confluences": list(c.get("reference_confluences", [])),
                "directional_alignment": bool(c.get("directional_alignment")),
                "confirmed": confirmed,
                "trade_management": dict(c.get("trade_management", {})),
                "qualification_reasons": list(c.get("qualification_reasons", [])),
                "analyst_read_ar": _zone_analyst_read(c, pscore, tier, bias, conditions),
            })

        raw_items.sort(key=lambda x: (not x["testing_now"], x["distance_from_current"], -x["precision_score"]))
        for rank, item in enumerate(raw_items[:limit], 1):
            item["rank_from_price"] = rank
        ladder[key] = raw_items[:limit]

    htf_buy, htf_sell = _build_htf_reaction_levels(levels, current, bias, atr_1h or volatility, ladder, limit=4)

    # Pick closest overall BUY/SELL anchor (intraday zone first, otherwise HTF reaction level!)
    nearest_buy = ladder["buy"][0] if ladder["buy"] else (htf_buy[0] if htf_buy else None)
    nearest_sell = ladder["sell"][0] if ladder["sell"] else (htf_sell[0] if htf_sell else None)
    dr_ratio = zone_range_ratio(current, dealing_range) if dealing_range and dealing_range.get("valid") else None
    if dr_ratio is not None:
        dr_pos = "DISCOUNT" if dr_ratio <= 0.45 else "PREMIUM" if dr_ratio >= 0.55 else "EQUILIBRIUM"
        dr_pct = round(dr_ratio * 100.0, 1)
    else:
        dr_pos, dr_pct = "UNKNOWN", None

    pos_ar = {"DISCOUNT": "منطقة خصم (تحت منتصف النطاق)", "PREMIUM": "منطقة علاوة (فوق منتصف النطاق)", "EQUILIBRIUM": "منتصف النطاق (توازن)"}.get(dr_pos, "غير محدد")
    bias_ar = {"BULLISH": "صاعد", "BEARISH": "هابط"}.get(bias, "عرضي / غير محسوم")
    b_txt = (f"أقرب شراء عند {fmt_price(nearest_buy['reference_price'])} (بعد {nearest_buy['distance_from_current']:.2f}$"
             + (" — دعم فريم كبير" if nearest_buy.get("ladder_tier") == "HTF_REACTION" else "") + ")") if nearest_buy else "لا يوجد شراء قريب"
    s_txt = (f"أقرب بيع عند {fmt_price(nearest_sell['reference_price'])} (بعد {nearest_sell['distance_from_current']:.2f}$"
             + (" — مقاومة فريم كبير" if nearest_sell.get("ladder_tier") == "HTF_REACTION" else "") + ")") if nearest_sell else "لا يوجد بيع قريب"
    summary_ar = (
        f"السعر الآن ({fmt_price(current)}) في {pos_ar}"
        + (f" ({dr_pct}%)" if dr_pct is not None else "")
        + f" باتجاه عام {bias_ar}. {b_txt} | {s_txt}."
    )

    return {
        "order_policy": "CLOSEST_TO_FARTHEST_FROM_CURRENT_PRICE",
        "market_paused": market_paused,
        "dealing_range_position": dr_pos,
        "dealing_range_pct": dr_pct,
        "summary_ar": summary_ar,
        "buy": ladder["buy"],
        "sell": ladder["sell"],
        "htf_buy_levels": htf_buy,
        "htf_sell_levels": htf_sell,
        "counts": {"buy": len(ladder["buy"]), "sell": len(ladder["sell"]),
                   "htf_buy": len(htf_buy), "htf_sell": len(htf_sell)},
        "nearest_battlefield": {
            "nearest_buy": nearest_buy,
            "nearest_sell": nearest_sell,
        },
    }


def strong_reversal_areas(candidate_map: dict, limit: int = 4) -> dict:
    """Read-only view: high-precision, independent, non-conflicted, RR-reliable reversal zones."""
    out = {}
    for key in ("buy", "sell"):
        items = [c for c in candidate_map.get(key, {}).get("accepted_candidates", [])
                 if c.get("evidence_qualified") and c.get("entry_reference") is not None
                 and c.get("rr_reliable")
                 and c.get("zone_score", 0) >= max(STRONG_REVERSAL_MIN_SCORE, MIN_STRONG_ENTRY_STRENGTH)]
        # Closest-to-farthest first among qualified high-strength zones
        items.sort(key=lambda c: (
            c["qualification"] != "QUALIFIED",
            c["distance_from_current"],
            -_pending_precision_score(c) if PENDING_LIMIT_MODE else -c["zone_score"],
        ))
        out[key] = [{"zone": dict(c["entry_zone"]),
                     "refined_zone": dict(c.get("refined_zone", c["entry_zone"])),
                     "nested_refinement": bool(c.get("nested_refinement")),
                     "reference_price": c["entry_reference"],
                     "stop_loss": c.get("stop_loss_reference"),
                     "refined_stop_loss": c.get("refined_stop_loss"),
                     "first_target_rr": c.get("first_target_rr"),
                     "first_target_net_rr": c.get("first_target_net_rr"),
                     "strength": c["zone_score"],
                     "precision_score": _pending_precision_score(c),
                     "precision_tier": c.get("tier"),
                     "dealing_range_zone": c.get("dealing_range_zone"),
                     "dealing_range_ratio": c.get("dealing_range_ratio"),
                     "in_ote_zone": bool(c.get("in_ote_zone")),
                     "reference_confluences": list(c.get("reference_confluences", [])),
                     "origin_rsi": c.get("origin_rsi"),
                     "volume_expanded": bool(c.get("volume_expanded")),
                     "confirmed": bool(c.get("confirmation", {}).get("confirmed")),
                     "timeframes": list(c["zone_timeframes"]),
                     "evidence": list(c["evidence_tags"]),
                     "targets": [dict(t) for t in c["targets"]],
                     "trade_management": dict(c.get("trade_management", {})),
                     "zone_state": c.get("zone_state", "PENDING"),
                     "distance_from_current": c.get("distance_from_current"),
                     "status": c["qualification"],
                     "notes": list(c["qualification_reasons"])}
                    for c in items[:limit]]
    return out


_LADDER_BADGE = {
    "ULTRA_LIMIT": "💎",
    "HIGH_LIMIT": "⚡",
    "CONFIRM_FIRST": "🎯",
    "WATCH": "👁",
    "HTF_REACTION": "🏛",
}


def _reversal_section(result: dict) -> List[str]:
    ladder = result.get("reversal_ladder") or {}
    lines = ["", "══ 🎯 سلّم نقاط الانعكاس (من الأقرب للسعر للأبعد) ══"]
    if ladder.get("summary_ar"):
        lines.append(ladder["summary_ar"])
    if ladder.get("market_paused"):
        lines.append("ℹ️ تنبيه: ظروف السوق الحالية توقف الأوامر الفورية، لكن خريطة المناطق بالأسفل كاملة للمتابعة والتجهيز.")

    for key, htf_key, title, htf_title in (
        ("buy", "htf_buy_levels", "🟢 انعكاس الشراء — من الأقرب تحت السعر للأبعد", "🏛 دعوم فريمات كبيرة للارتداد/الانعكاس (انتظر تأكيد)"),
        ("sell", "htf_sell_levels", "🔴 انعكاس البيع — من الأقرب فوق السعر للأبعد", "🏛 مقاومات/تحولات فريمات كبيرة (انتظر تأكيد)"),
    ):
        lines += ["", title]
        items = ladder.get(key) or []
        htf_items = ladder.get(htf_key) or []
        if not items and not htf_items:
            lines.append("لا توجد منطقة انعكاس نظيفة أو مستوى كبير مرصود في هذا الاتجاه حاليًا.")
            continue
        for item in items:
            badge = _LADDER_BADGE.get(item["ladder_tier"], "•")
            now_tag = " | 🔥 داخلها الآن" if item.get("testing_now") else ""
            dist_atr_txt = f" ({item['distance_source_atr']} ATR)" if item.get("distance_source_atr") is not None else ""
            rz = item.get("refined_zone") or item["zone"]
            ref_txt = f" | جيب دقيق: {_band(rz['low'], rz['high'])}" if item.get("nested_refinement") else ""
            r_sl_txt = f" (دقيق: {fmt_price(item['refined_stop_loss'])})" if item.get("refined_stop_loss") else ""
            rr_txt = (
                f" | صافي R:R: {item['first_target_net_rr']}"
                if item.get("first_target_net_rr") is not None
                else (f" | R:R: {item['first_target_rr']}" if item.get("first_target_rr") is not None else "")
            )
            lines += [
                f"{item['rank_from_price']}) {badge} [{item['ladder_tier_ar']}] {item['order_type']} عند {fmt_price(item['reference_price'])}"
                f" | بعد {item['distance_from_current']:.2f}${dist_atr_txt}{now_tag}",
                f"   المنطقة: {_band(item['zone']['low'], item['zone']['high'])}{ref_txt} | {tf_names_ar(item['timeframes'])} | دقة {item['precision_score']:.0f}/100",
                f"   الوقف: {fmt_price(item.get('stop_loss'))}{r_sl_txt}{rr_txt}",
            ]
            if item.get("targets"):
                tp_bits = [f"{t['name']}: {fmt_price(t['price'])} (RR {t.get('net_rr', t.get('rr'))})" for t in item["targets"]]
                lines.append("   الأهداف: " + " | ".join(tp_bits))
            else:
                lines.append("   الأهداف: لا يوجد هدف هيكلي قوي مرصود بعد")
            tm = item.get("trade_management") or {}
            if tm.get("early_invalidation"):
                lines.append(f"   الإلغاء: {tm['early_invalidation']}")
            lines.append(f"   القراءة: {item['analyst_read_ar']}")
        if htf_items:
            lines.append(f"   {htf_title}:")
            for h in htf_items[:3]:
                lines.append(
                    f"   • {fmt_price(h['reference_price'])} ({_band(h['zone']['low'], h['zone']['high'])})"
                    f" | بعد {h['distance_from_current']:.2f}$ | {tf_names_ar(h['timeframes'])} | قوة {h['strength']}"
                    f" — {h['analyst_read_ar']}"
                )

    ultra = result.get("ultra_pending_reversals", {})
    if ultra.get("buy") or ultra.get("sell"):
        lines += ["", "══ 📌 ملخص الأوامر المعلقة الجاهزة (بدون انتظار تأكيد) ══"]
        for key, label in (("buy", "🟢 BUY LIMIT"), ("sell", "🔴 SELL LIMIT")):
            for a in (ultra.get(key) or [])[:2]:
                lines.append(
                    f"- [{a['pending_tier']}] {label} عند {fmt_price(a['reference_price'])}"
                    f" | وقف {fmt_price(a['stop_loss'])}"
                    f" | TP1 {fmt_price(a['targets'][0]['price'])} (صافي RR {a.get('first_target_net_rr')})"
                    f" | دقة {a['precision_score']:.0f}/100"
                )
    return lines



# ---------------------------------------------------------------------------
# v9.4: Unified Reversal Engine, Conflict-Aware 3-Target System,
#       Connected Full Price-Path Scenarios & Clean 10-Section Report
# ---------------------------------------------------------------------------

def _v94_cluster_gap(current: float, atr_1h: float, atr_15m: float = 0.0) -> float:
    return max(
        DUPLICATE_GAP_MIN,
        0.25 * float(atr_1h or 0.0),
        0.55 * float(atr_15m or 0.0),
    )


def _v94_evidence_ar_list(tags: List[str], tfs: List[str], tests: int = 0,
                          dr_zone: str = "UNKNOWN", in_ote: bool = False,
                          origin_rsi: Optional[float] = None,
                          fvg_fill_ratio: Optional[float] = None,
                          is_htf_reaction: bool = False,
                          reason_override: str = "",
                          side: str = "") -> List[str]:
    out: List[str] = []
    if tfs:
        out.append("توافق الفريمات: " + tf_names_ar(tfs))
    tag_set = set(tags or [])
    if "ORDER_BLOCK" in tag_set:
        out.append("منطقة عرض/طلب مؤسسية (Order Block)")
    if "BREAKER_FLIP" in tag_set:
        out.append("مستوى مكسور تحوّل دوره (Breaker / Flip)")
    if "HTF_REACTION" in tag_set or is_htf_reaction:
        out.append("مستوى هيكلي رئيسي من فريم كبير")
    if "DISPLACEMENT" in tag_set:
        out.append("اندفاع سعري قوي من أصل المنطقة")
    if "BOS" in tag_set and "BREAKER_FLIP" not in tag_set:
        out.append("كسر هيكل مؤكد (BOS)")
    elif "MICRO_MSS" in tag_set:
        out.append("تحول هيكل داخلي (MSS)")
    if "FVG_FRESH" in tag_set:
        pct = f" (امتلاء {int(fvg_fill_ratio * 100)}%)" if fvg_fill_ratio is not None else ""
        out.append("فجوة سعرية غير مغطاة (FVG)" + pct)
    elif "FVG" in tag_set:
        pct = f" (امتلاء {int(fvg_fill_ratio * 100)}%)" if fvg_fill_ratio is not None else ""
        out.append("فجوة سعرية مُختبرة جزئيًا" + pct)
    if "LIQUIDITY_SWEEP" in tag_set:
        out.append("سحب سيولة سابق عند أصل المنطقة")
    if "REJECTION" in tag_set:
        out.append("شمعة رفض/ابتلاع واضحة")
    if "INDUCEMENT" in tag_set:
        out.append("وجود طُعم سيولة (Inducement) أمامها")
    if "VOLUME_EXPANSION" in tag_set:
        out.append("توسع في حجم التداول")
    if "MTF_CONFLUENCE" in tag_set:
        out.append("تطابق أكثر من فريم زمني في نفس النطاق")
    if "NESTED_REFINEMENT" in tag_set:
        out.append("تداخل دقيق بين فريم كبير وصغير")
    if "PDH_PDL_CONFLUENCE" in tag_set:
        out.append("توافق مع قمة/قاع أمس (PDH/PDL)")
    if "PWH_PWL_CONFLUENCE" in tag_set:
        out.append("توافق مع قمة/قاع الأسبوع (PWH/PWL)")
    if "ASIAN_RANGE_CONFLUENCE" in tag_set:
        out.append("توافق مع حد الجلسة الآسيوية")
    if in_ote:
        if side == "BUY":
            out.append("داخل منطقة التصحيح الذهبي للشراء (OTE)")
        elif side == "SELL":
            out.append("داخل منطقة التصحيح الذهبي للبيع (OTE)")
        else:
            out.append("داخل منطقة التصحيح الذهبي (OTE)")
    elif dr_zone in ("DISCOUNT", "PREMIUM"):
        if side == "BUY":
            out.append("منطقة خصم (مناسبة للشراء)" if dr_zone == "DISCOUNT" else "⚠️ في منطقة علاوة (أقل ملاءمة للشراء)")
        elif side == "SELL":
            out.append("منطقة علاوة (مناسبة للبيع)" if dr_zone == "PREMIUM" else "⚠️ في منطقة خصم (بيع متأخر/مخاطرة ارتداد)")
        else:
            out.append("منطقة خصم (Discount)" if dr_zone == "DISCOUNT" else "منطقة علاوة (Premium)")
    if origin_rsi is not None:
        if origin_rsi <= 38 and side in ("", "BUY"):
            out.append(f"تشبع بيعي عند الأصل (RSI {origin_rsi:.1f})")
        elif origin_rsi >= 62 and side in ("", "SELL"):
            out.append(f"تشبع شرائي عند الأصل (RSI {origin_rsi:.1f})")
    if tests == 0 and not is_htf_reaction:
        out.append("منطقة بكر لم يُعاد اختبارها بعد")
    elif tests == 1:
        out.append("أُعيد اختبارها مرة واحدة سابقًا (سيولة أقل نسبيًا)")
    elif tests >= 2:
        out.append(f"أُعيد اختبارها {tests} مرات (مستهلكة نسبيًا — تتطلب تأكيدًا حيًا)")
    if reason_override and not out:
        out.append(reason_override)
    return out


def _v94_expected_reaction(zone: dict, bias: str, current: float,
                           liquidity_report: dict) -> str:
    side = zone["side"]
    buy = side == "BUY"
    tags = set(zone.get("evidence_tags") or [])
    lo, hi = float(zone["zone_start"]), float(zone["zone_end"])
    ref = float(zone["reference_price"])
    cls = zone.get("classification", "WATCH")
    expected = "BULLISH" if buy else "BEARISH"
    counter = bias in ("BULLISH", "BEARISH") and bias != expected
    pool_key = "sell_side" if buy else "buy_side"
    near_pools = [
        float(p["price"]) for p in (liquidity_report.get(pool_key) or [])
        if not p.get("swept") and p.get("price") is not None
        and ((lo - max(3.5, ref * 0.0018) <= float(p["price"]) <= hi + 1.5) if buy
             else (lo - 1.5 <= float(p["price"]) <= hi + max(3.5, ref * 0.0018)))
    ]
    if zone.get("testing_now"):
        lead = "السعر داخل المنطقة الآن؛ "
    elif buy:
        lead = "عند هبوط السعر إلى المنطقة؛ "
    else:
        lead = "عند صعود السعر إلى المنطقة؛ "

    if near_pools:
        p_txt = fmt_price(min(near_pools) if buy else max(near_pools))
        action = (f"يُحتمل أولًا سحب سيولة {'البيع' if buy else 'الشراء'} عند {p_txt} "
                  f"ثم رفض سريع و{'ارتداد صاعد' if buy else 'هبوط'} بشرط عدم إغلاق حاسم {'أسفل' if buy else 'أعلى'} المنطقة.")
    elif "BREAKER_FLIP" in tags:
        action = (f"منطقة إعادة اختبار كسر؛ يُتوقع تباطؤ الحركة ثم {'ارتداد صاعد' if buy else 'استكمال هبوط'} "
                  f"مع تأكيد رفض على 15د — أما الإغلاق العكسي داخل النطاق السابق فيضعفها.")
    elif cls == "HTF_REACTION":
        action = (f"منطقة ارتداد من فريم كبير؛ يُتوقع توقف مؤقت أو انعكاس تصحيحي "
                  f"{'يغذي صعودًا نحو مناطق البيع الأعلى' if buy else 'يدفع السعر للهبوط نحو الدعوم الأدنى'}، ويُفضّل انتظار شمعة رفض/CHoCH قبل الاعتماد عليها.")
    elif cls == "STRONG_REVERSAL":
        action = (f"يُتوقع ظهور {'مشترين' if buy else 'بائعين'} بقوة، وتكوّن شمعة رفض أو تحول هيكل داخلي (MSS/CHoCH) "
                  f"يدفع السعر {'صعودًا' if buy else 'هبوطًا'} نحو الأهداف بالترتيب.")
    elif "FVG" in tags:
        action = (f"يُتوقع ملء جزء من الفجوة السعرية ثم {'رد فعل صاعد' if buy else 'رفض هابط'} من منتصفها أو حدها البعيد.")
    else:
        action = (f"منطقة مراقبة وتفاعل أولي؛ يُحتمل تباطؤ أو ارتداد محدود عندها قبل اتضاح ما إذا كان السعر سيحترمها أم يكسرها.")

    if counter and cls != "HTF_REACTION":
        action += " (عكس الاتجاه العام — يجب تخفيف المخاطرة وانتظار تأكيد واضح.)"
    return lead + action


def _v94_collect_obstacles_between(current: float, target_price: float, side: str,
                                   levels: List[dict], liquidity_report: dict,
                                   hidden_points: dict) -> List[dict]:
    """Identify real S/R, liquidity, or imbalance levels sitting strictly between current price and a zone."""
    going_up = target_price > current
    lo_b, hi_b = (current, target_price) if going_up else (target_price, current)
    pad = max(1.5, current * 0.0004)
    lo_b += pad
    hi_b -= pad
    if hi_b <= lo_b:
        return []
    found: List[dict] = []
    for lv in levels or []:
        if lv.get("zone_only"):
            continue
        p = float(lv["low"] if going_up else lv["high"])
        if lo_b <= p <= hi_b and (lv.get("is_strong") or lv.get("flipped") or lv.get("strength", 0) >= 25):
            found.append({
                "price": round(p, 5),
                "band": _band(lv["low"], lv["high"]),
                "type_ar": lv.get("type", "مستوى هيكلي"),
                "timeframes": list(lv.get("timeframes") or []),
                "strength": lv.get("strength", 0),
                "reason_ar": lv.get("reason_ar", ""),
            })
    pool_key = "buy_side" if going_up else "sell_side"
    for pool in (liquidity_report.get(pool_key) or [])[:6]:
        p = float(pool.get("price") or 0)
        if lo_b <= p <= hi_b and pool.get("type") in ("EQUAL_HIGHS", "EQUAL_LOWS"):
            found.append({
                "price": round(p, 5),
                "band": fmt_price(p),
                "type_ar": "سيولة شراء (Equal Highs)" if going_up else "سيولة بيع (Equal Lows)",
                "timeframes": [pool.get("timeframe")] if pool.get("timeframe") else [],
                "strength": 40,
                "reason_ar": f"مجمع سيولة نشط قد يتوقف عنده السعر قبل الوصول للهدف",
            })
    found.sort(key=lambda x: abs(x["price"] - current))
    deduped: List[dict] = []
    for item in found:
        if not any(abs(item["price"] - d["price"]) <= max(2.5, current * 0.0007) for d in deduped):
            deduped.append(item)
    return deduped[:4]


def select_targets_v94(side: str, zone_low: float, zone_high: float, entry: float,
                       current: float, risk: Optional[float], spread: float,
                       levels: List[dict], liquidity_report: dict,
                       hidden_points: dict, opposing_zones: List[dict],
                       atr_15m: float, atr_1h: float,
                       max_targets: int = 3,
                       conflict_zones: Optional[List[dict]] = None) -> Tuple[List[dict], List[dict]]:
    """v9.6 strict technical target selector:
    - Extracts targets ONLY from real market structure, unswept liquidity pools,
      hidden OHLC imbalances, and opposing reversal zone boundaries.
    - NEVER fabricates synthetic ATR/R:R extension targets (unless explicitly opted in).
    - Rejects any target inside the entry zone, in the wrong direction, duplicated,
      or too close to entry to be a realistic technical move.
    - Checks ALL active opposing zones & conflict zones (never ignoring WATCH zones):
      * Marks targets sitting INSIDE or AT an opposing zone as OPPOSING_REACTION_BARRIER.
      * Marks targets sitting BEYOND an opposing zone as CONDITIONAL_AFTER_BREAK.
      * Preserves exact opposing zone boundary price instead of adjacent FVG edge."""
    up = side == "BUY"
    edge = float(zone_high if up else zone_low)
    entry_f = float(entry)
    a15 = float(atr_15m or 1.0)
    a1h = float(atr_1h or a15)
    min_step = max(MIN_TARGET_STEP_ATR_15M * a15, 4.0 * float(spread or 0.35), DUPLICATE_GAP_MIN)
    # Realistic minimum distance from entry for NON-opposing ordinary targets (avoid micro-targets)
    min_target_dist = max(MIN_TARGET_ATR_15M * a15, MIN_TARGET_ATR_1H * a1h, 4.0 * float(spread or 0.35))
    cluster_gap = _v94_cluster_gap(current, a1h, a15)

    def _is_valid_direction(p: float, allow_edge_buffer: float = 0.0) -> bool:
        # Must be strictly OUTSIDE the entry zone and strictly in the trade direction
        if up:
            return p > max(edge, entry_f) + allow_edge_buffer
        return p < min(edge, entry_f) - allow_edge_buffer

    # Build normalized list of ALL active opposing zones (+ unresolved conflict zones) ahead of entry
    all_opp: List[dict] = []
    for oz in (opposing_zones or []):
        oz_lo = float(oz["zone_start"])
        oz_hi = float(oz["zone_end"])
        oz_edge = oz_lo if up else oz_hi
        if not _is_valid_direction(oz_edge, allow_edge_buffer=1e-4):
            # Also include if opposing zone starts slightly past entry even if touching entry zone edge
            if (up and oz_hi <= entry_f + 1e-4) or (not up and oz_lo >= entry_f - 1e-4):
                continue
        all_opp.append({
            "zone_id": oz.get("zone_id", "OPP"),
            "zone_start": oz_lo,
            "zone_end": oz_hi,
            "near_edge": oz_edge,
            "far_edge": oz_hi if up else oz_lo,
            "strength_score": float(oz.get("strength_score") or 0),
            "classification": oz.get("classification", "WATCH"),
            "classification_ar": oz.get("classification_ar", "منطقة انعكاس معاكسة"),
            "timeframes": list(oz.get("timeframes") or []),
            "is_conflict_zone": False,
        })
    for cz in (conflict_zones or []):
        cz_lo = float(cz["zone_start"])
        cz_hi = float(cz["zone_end"])
        cz_edge = cz_lo if up else cz_hi
        if (up and cz_edge > max(edge, entry_f) + 1e-4) or (not up and cz_edge < min(edge, entry_f) - 1e-4):
            all_opp.append({
                "zone_id": cz.get("conflict_id", "CONFLICT"),
                "zone_start": cz_lo,
                "zone_end": cz_hi,
                "near_edge": cz_edge,
                "far_edge": cz_hi if up else cz_lo,
                "strength_score": float(cz.get("max_strength") or 50),
                "classification": "CONFLICT_ZONE",
                "classification_ar": "منطقة تعارض شراء/بيع غير محسومة",
                "timeframes": list(cz.get("timeframes") or []),
                "is_conflict_zone": True,
            })
    all_opp.sort(key=lambda z: z["near_edge"] if up else -z["near_edge"])

    raw: List[dict] = []

    # 1. Support/Resistance levels (exclude zone-only same-side levels & weak noise)
    for lv in levels or []:
        z_sides = set(lv.get("zone_sides") or [])
        if lv.get("zone_only") and z_sides and z_sides == {side}:
            continue
        p = float(lv["low"] if up else lv["high"])
        if not _is_valid_direction(p, allow_edge_buffer=min_target_dist):
            continue
        st = int(lv.get("strength") or 0)
        if st < MIN_TARGET_LEVEL_STRENGTH and not lv.get("is_strong"):
            continue
        raw.append({
            "price": p,
            "priority": st + (25 if lv.get("is_strong") else 0),
            "source_kind": "STRUCTURE_STRONG" if lv.get("is_strong") else "STRUCTURE_LEVEL",
            "reason_ar": lv.get("reason_ar") or ("مقاومة هيكلية" if up else "دعم هيكلي"),
            "timeframes": list(lv.get("timeframes") or []),
            "level_strength": st,
            "is_strong": bool(lv.get("is_strong")),
            "is_opposing_zone": False,
        })

    # 2. Unswept liquidity pools (BSL for BUY targets, SSL for SELL targets)
    liq_key = "buy_side" if up else "sell_side"
    for pool in (liquidity_report.get(liq_key) or []):
        if pool.get("swept") or pool.get("price") is None:
            continue
        p = float(pool["price"])
        if not _is_valid_direction(p, allow_edge_buffer=min_target_dist):
            continue
        is_eq = pool.get("type") in ("EQUAL_HIGHS", "EQUAL_LOWS")
        tf_name = pool.get("timeframe") or "15min"
        tf_bonus = {"1month": 35, "1week": 30, "1day": 25, "4h": 20, "1h": 12, "15min": 6}.get(tf_name, 8)
        raw.append({
            "price": p,
            "priority": (45 if is_eq else 28) + tf_bonus,
            "source_kind": "LIQUIDITY_POOL",
            "reason_ar": (f"مجمع سيولة {'شراء (Equal Highs)' if up else 'بيع (Equal Lows)'}"
                          if is_eq else f"سيولة {'قمة' if up else 'قاع'} غير مسحوبة") + f" ({TF_AR.get(tf_name, tf_name)})",
            "timeframes": [tf_name],
            "level_strength": min(95, (40 if is_eq else 25) + tf_bonus),
            "is_strong": bool(is_eq or tf_name in ("4h", "1day", "1week", "1month")),
            "is_opposing_zone": False,
        })

    # 3. Hidden OHLC areas (only meaningful 1h/4h or strong imbalances — skip tiny nearby 15m noise)
    for area in (hidden_points or {}).get("areas") or []:
        kind = area.get("kind")
        if kind not in ("IMBALANCE", "ACCUMULATION", "DISTRIBUTION", "HIDDEN_ORDER_BLOCK"):
            continue
        p = float(area["low"] if up else area["high"])
        if not _is_valid_direction(p, allow_edge_buffer=min_target_dist):
            continue
        tf_name = area.get("timeframe") or "15min"
        raw.append({
            "price": p,
            "priority": 36 if tf_name in ("1h", "4h") else 20,
            "source_kind": "HIDDEN_AREA",
            "reason_ar": f"{HIDDEN_AR.get(kind, kind)} ({TF_AR.get(tf_name, tf_name)}): {area.get('evidence_ar', '')}",
            "timeframes": [tf_name],
            "level_strength": 44 if tf_name in ("1h", "4h") else 26,
            "is_strong": tf_name == "4h",
            "is_opposing_zone": False,
        })

    # 4. ALL opposing reversal zone near edges — NEVER skipped even if WATCH!
    for oz in all_opp:
        oz_edge = oz["near_edge"]
        if not _is_valid_direction(oz_edge, allow_edge_buffer=max(0.25 * a15, spread * 2.0)):
            continue
        raw.append({
            "price": oz_edge,
            "priority": 100 + oz["strength_score"] * 0.15,
            "source_kind": "CONFLICT_BARRIER" if oz["is_conflict_zone"] else "OPPOSING_REVERSAL_ZONE",
            "reason_ar": (f"بداية منطقة تعارض ({oz['zone_id']})" if oz["is_conflict_zone"]
                          else f"بداية منطقة انعكاس {'بيع' if up else 'شراء'} معاكسة ({oz['zone_id']} | {oz['classification_ar']})"),
            "timeframes": oz["timeframes"],
            "level_strength": int(round(max(35.0, oz["strength_score"]))),
            "is_strong": True,
            "is_opposing_zone": True,
            "opposing_zone_id": oz["zone_id"],
            "opposing_zone_strength": round(oz["strength_score"], 1),
            "opposing_zone_band": _band(oz["zone_start"], oz["zone_end"]),
        })

    # Sort outward from entry and cluster duplicates
    raw.sort(key=lambda x: x["price"] if up else -x["price"])
    clusters: List[List[dict]] = []
    for item in raw:
        if clusters and abs(item["price"] - clusters[-1][0]["price"]) <= cluster_gap * 0.85:
            clusters[-1].append(item)
        else:
            clusters.append([item])

    merged: List[dict] = []
    for grp in clusters:
        opp_item = next((x for x in grp if x["is_opposing_zone"]), None)
        best = opp_item if opp_item is not None else max(grp, key=lambda x: (x["priority"], x["level_strength"]))
        # v9.6 FIX: If this cluster represents an opposing reversal zone, preserve its EXACT boundary price
        # instead of replacing it with an adjacent FVG/imbalance price!
        if opp_item is not None:
            touch_price = float(opp_item["price"])
        else:
            touch_price = min(x["price"] for x in grp) if up else max(x["price"] for x in grp)
        extra_reasons = []
        seen_r = {best["reason_ar"]}
        for x in grp:
            if x["reason_ar"] not in seen_r and len(extra_reasons) < 2:
                extra_reasons.append(x["reason_ar"])
                seen_r.add(x["reason_ar"])
        all_tfs = sorted(
            {t for x in grp for t in (x.get("timeframes") or []) if t in TIMEFRAMES},
            key=TIMEFRAMES.index,
        )
        max_str = max(x["level_strength"] for x in grp)
        merged.append({
            "price": round(touch_price, 5),
            "points": round(abs(touch_price - entry_f), 2),
            "reason_ar": best["reason_ar"] + (" | متوافق مع: " + " + ".join(extra_reasons) if extra_reasons else ""),
            "source_kind": best["source_kind"],
            "timeframes": all_tfs,
            "level_strength": max_str,
            "is_strong": any(x["is_strong"] for x in grp),
            "is_opposing_zone": opp_item is not None,
            "opposing_zone_id": opp_item["opposing_zone_id"] if opp_item else None,
            "opposing_zone_strength": opp_item["opposing_zone_strength"] if opp_item else None,
            "opposing_zone_band": opp_item["opposing_zone_band"] if opp_item else None,
            "confluence_count": len(grp),
        })

    # Pick ordered targets strictly nearest-to-farthest from validated real structure ONLY
    picked: List[dict] = []
    obstacles: List[dict] = []

    def _valid_spacing(cand_p: float) -> bool:
        if not picked:
            return True
        last_p = picked[-1]["price"]
        return ((cand_p - last_p) >= min_step) if up else ((last_p - cand_p) >= min_step)

    for m in sorted(merged, key=lambda x: x["price"] if up else -x["price"]):
        if len(picked) >= max_targets:
            break
        # Reject any candidate that isn't strictly valid directionally or duplicates a picked price
        if not _is_valid_direction(m["price"], allow_edge_buffer=0.0):
            continue
        if _valid_spacing(m["price"]):
            picked.append(dict(m))

    # Guarantee that the FIRST opposing zone ahead of entry is NEVER skipped before TP1!
    first_opp = next((oz for oz in all_opp if _is_valid_direction(oz["near_edge"], allow_edge_buffer=max(0.25 * a15, spread * 2.0))), None)
    if picked and first_opp is not None:
        first_p = picked[0]["price"]
        opp_edge = first_opp["near_edge"]
        opp_before_tp1 = (opp_edge < first_p - 1e-3) if up else (opp_edge > first_p + 1e-3)
        if opp_before_tp1:
            opp_target = {
                "price": round(opp_edge, 5),
                "points": round(abs(opp_edge - entry_f), 2),
                "reason_ar": (f"بداية منطقة انعكاس {'بيع' if up else 'شراء'} معاكسة "
                              f"({first_opp['zone_id']} — {_band(first_opp['zone_start'], first_opp['zone_end'])})"),
                "source_kind": "CONFLICT_BARRIER" if first_opp["is_conflict_zone"] else "OPPOSING_REVERSAL_ZONE",
                "timeframes": first_opp["timeframes"],
                "level_strength": int(round(max(35.0, first_opp["strength_score"]))),
                "is_strong": True,
                "is_opposing_zone": True,
                "opposing_zone_id": first_opp["zone_id"],
                "opposing_zone_strength": round(first_opp["strength_score"], 1),
                "opposing_zone_band": _band(first_opp["zone_start"], first_opp["zone_end"]),
                "confluence_count": 1,
            }
            kept_after = [x for x in picked if abs(x["price"] - opp_edge) >= min_step * 0.7]
            picked = [opp_target] + kept_after[:max_targets - 1]
            obstacles.append({
                "price": round(opp_edge, 5),
                "zone_id": first_opp["zone_id"],
                "note_ar": (f"تم إيقاف الهدف الأول عند بداية المنطقة المعاكسة {first_opp['zone_id']} "
                            f"({_band(first_opp['zone_start'], first_opp['zone_end'])}) بدلاً من تجاوزها."),
            })

    # v9.6: NEVER invent synthetic ATR/RR targets unless explicitly enabled via env!
    if ALLOW_SYNTHETIC_TARGETS and len(picked) < max_targets:
        ext_unit = max(a1h * 0.80, a15 * 1.65, float(risk or 0) * 1.0, 2.5)
        anchor_p = picked[-1]["price"] if picked else entry_f
        for _ in range(max_targets - len(picked)):
            next_p = round(anchor_p + ext_unit if up else anchor_p - ext_unit, 5)
            picked.append({
                "price": next_p,
                "points": round(abs(next_p - entry_f), 2),
                "reason_ar": "هدف امتداد مقاس (اختياري — ليس مستوى تاريخيًا)",
                "source_kind": "MEASURED_EXTENSION",
                "timeframes": ["15min", "1h"],
                "level_strength": 20,
                "is_strong": False,
                "is_opposing_zone": False,
                "opposing_zone_id": None,
                "opposing_zone_strength": None,
                "opposing_zone_band": None,
                "confluence_count": 0,
            })
            anchor_p = next_p

    # Re-sort strictly in sequential price-path order
    picked.sort(key=lambda x: x["price"] if up else -x["price"])

    # Annotate every target with opposing-zone collision status: CLEAR_PATH vs INSIDE/BOUNDARY vs BEYOND
    final_targets: List[dict] = []
    for idx, t in enumerate(picked[:max_targets], 1):
        p = t["price"]
        dist = abs(p - entry_f)
        rr = round(dist / risk, 2) if (risk is not None and risk > 1e-9) else None
        net_rr = round(max(0.0, dist - spread) / (risk + spread * 0.5), 2) if (risk is not None and risk > 1e-9) else None

        # Check ALL opposing zones: does p fall INSIDE any opposing zone OR STRICTLY BEYOND any opposing zone?
        inside_opp = [
            oz for oz in all_opp
            if (oz["zone_start"] - 1e-3 <= p <= oz["zone_end"] + 1e-3)
        ]
        # Strictly beyond = opposing zone's near edge (or full zone) was passed before reaching p
        blocking_opp = [
            oz for oz in all_opp
            if oz not in inside_opp and (
                (entry_f + 1e-3 < oz["near_edge"] < p - 1e-3) if up
                else (p + 1e-3 < oz["near_edge"] < entry_f - 1e-3)
            )
        ]
        # If p sits deep inside an opposing zone (not at its first-touch near edge), breaking into it is required
        deep_inside_opp = [
            oz for oz in inside_opp
            if abs(p - oz["near_edge"]) > max(0.10 * a15, 0.25)
        ]

        requires_break = bool(blocking_opp or deep_inside_opp)
        conflict_with_opp = bool(t.get("is_opposing_zone") or inside_opp or blocking_opp)
        blocked_ids = [z["zone_id"] for z in (blocking_opp + deep_inside_opp)]
        conflict_note = None

        if blocking_opp:
            blk = blocking_opp[0]
            target_status = "CONDITIONAL_AFTER_BREAK"
            nature = "هدف مشروط باختراق منطقة معاكسة"
            conflict_note = (f"يقع خلف المنطقة المعاكسة {blk['zone_id']} "
                             f"({_band(blk['zone_start'], blk['zone_end'])}، قوة {blk['strength_score']:.1f}/100) — "
                             f"لا يتحقق إلا بعد كسرها وإغلاق حاسم خلفها مع استمرار الزخم.")
            obstacles.append({
                "target": f"TP{idx}",
                "blocked_by": blk["zone_id"],
                "price": round(blk["near_edge"], 5),
                "note_ar": conflict_note,
            })
        elif deep_inside_opp:
            blk = deep_inside_opp[0]
            target_status = "CONDITIONAL_INSIDE_OPPOSING_ZONE"
            nature = "داخل منطقة انعكاس معاكسة (مشروط بالاختراق)"
            conflict_note = (f"يقع داخل نطاق المنطقة المعاكسة {blk['zone_id']} "
                             f"({_band(blk['zone_start'], blk['zone_end'])}، قوة {blk['strength_score']:.1f}/100) — "
                             f"يجب اعتبار بداية المنطقة ({fmt_price(blk['near_edge'])}) عائقًا أوليًا.")
            obstacles.append({
                "target": f"TP{idx}",
                "blocked_by": blk["zone_id"],
                "price": round(blk["near_edge"], 5),
                "note_ar": conflict_note,
            })
        elif inside_opp or t.get("is_opposing_zone"):
            oz_ref = inside_opp[0] if inside_opp else None
            oz_id = oz_ref["zone_id"] if oz_ref else t.get("opposing_zone_id")
            oz_band = _band(oz_ref["zone_start"], oz_ref["zone_end"]) if oz_ref else t.get("opposing_zone_band", "")
            target_status = "OPPOSING_REACTION_BARRIER"
            nature = "بداية منطقة انعكاس معاكسة (نقطة جني/حذر)"
            conflict_note = (f"نهاية الموجة المرجّحة عند بداية {oz_id} ({oz_band}) — "
                             f"استكمال السعر بعده يتطلب اختراقًا وإغلاقًا واضحًا خلف المنطقة.")
        elif t.get("source_kind") == "MEASURED_EXTENSION":
            target_status = "SYNTHETIC_EXTENSION"
            nature = "هدف امتداد مقاس (ليس مستوى تاريخيًا)"
        elif t.get("source_kind") == "LIQUIDITY_POOL":
            target_status = "CONFIRMED_TECHNICAL_TARGET"
            nature = "هدف سحب سيولة حقيقي"
        elif t.get("is_strong"):
            target_status = "CONFIRMED_TECHNICAL_TARGET"
            nature = "هدف هيكلي قوي"
        elif t.get("source_kind") == "HIDDEN_AREA":
            target_status = "CONFIRMED_TECHNICAL_TARGET"
            nature = "هدف منطقة مخفية/عدم توازن"
        else:
            target_status = "CONFIRMED_TECHNICAL_TARGET"
            nature = "هدف هيكلي قريب مرصود"

        post_rejection = (not up and p > current + 0.5) or (up and p < current - 0.5)
        pos_note = None
        if post_rejection:
            pos_note = (f"يقع {'فوق' if not up else 'تحت'} السعر الحالي ({fmt_price(current)}) — "
                        f"هو هدف ارتداد بعد وصول السعر أولًا إلى منطقة الانعكاس عند {fmt_price(entry_f)}.")

        final_targets.append({
            "name": f"TP{idx}",
            "price": round(p, 5),
            "points": round(dist, 2),
            "rr": rr,
            "net_rr": net_rr,
            "reason_ar": t["reason_ar"],
            "source_kind": t["source_kind"],
            "timeframes": t["timeframes"],
            "level_strength": t["level_strength"],
            "nature": nature,
            "target_status": target_status,
            "conflict_with_opposing": conflict_with_opp,
            "requires_break_of_opposing_zone": requires_break,
            "blocked_by_zones": blocked_ids,
            "conflict_note_ar": conflict_note,
            "position_vs_current": "POST_REJECTION_PULLBACK" if post_rejection else "AHEAD_OF_CURRENT_PRICE",
            "position_note_ar": pos_note,
        })
    return final_targets, obstacles


def build_reversal_engine_v94(candidate_map: dict, levels: List[dict],
                              liquidity_report: dict, hidden_points: dict,
                              current: float, atr_15m: float, atr_1h: float,
                              bias: str, operational_bias: str,
                              dealing_range: Optional[dict],
                              conditions: Optional[dict],
                              spread: float,
                              data_blocked: bool = False,
                              ref_levels: Optional[dict] = None,
                              per_tf: Optional[Dict[str, dict]] = None) -> dict:
    """v9.6 unified, conflict-free reversal-zone engine:
    - Same-side overlapping/ATR-close zones are MERGED (not dropped) preserving strongest anchor.
    - Cross-side BUY/SELL overlapping/ATR-close pairs are arbitrated strictly by structural quality:
      resolved to the clearly stronger zone OR quarantined in conflict_zones (CONFLICT_UNRESOLVED).
    - NEVER invents synthetic projected zones or targets unless explicitly enabled via env.
    - Separates strongest_buy/sell (structural quality), strongest_nearby_buy/sell (quality-led),
      and nearest_realistic_buy/sell (closest independent zone).
    - Attaches complete 6-timeframe context (origin TF, confirming, opposing, conflicting, scope)."""
    a15 = float(atr_15m or 1.0)
    a1h = float(atr_1h or a15)
    base_atr = max(a1h, a15, 1.0)
    same_side_gap = independence_gap(a1h, a15, spread)
    cross_conflict_gap = max(CONFLICT_GAP_ATR * a15, CONFLICT_GAP_ATR_1H * a1h, 0.0)
    raw_sides: Dict[str, List[dict]] = {"buy": [], "sell": []}
    macro_op_conflict = bool(
        bias in ("BULLISH", "BEARISH")
        and operational_bias in ("BULLISH", "BEARISH")
        and bias != operational_bias
    )

    def _build_tf_context(side: str, zone_tfs: List[str], origin_tf: str, is_htf: bool) -> dict:
        expected = "BULLISH" if side == "BUY" else "BEARISH"
        confirming, opposing, neutral, conflicting = [], [], [], []
        for tf in TIMEFRAMES:
            info = (per_tf or {}).get(tf)
            if not info:
                continue
            d = info.get("direction")
            clash = bool(info.get("structure_consistency", {}).get("contradiction"))
            if clash:
                conflicting.append(tf)
            if d == expected and not clash:
                confirming.append(tf)
            elif d in ("BULLISH", "BEARISH") and d != expected:
                opposing.append(tf)
            else:
                neutral.append(tf)
        tf_set = set(zone_tfs)
        if is_htf or (tf_set & {"1day", "1week", "1month"}):
            scope, scope_ar = "HTF_STRUCTURAL", "هيكلية كبيرة (فريم يومي/أسبوعي/شهري)"
        elif len(tf_set & {"15min", "1h", "4h"}) >= 2 or "4h" in tf_set:
            scope, scope_ar = "MTF_OPERATIONAL", "تشغيلية متعددة الفريمات"
        else:
            scope, scope_ar = "LOCAL_OPERATIONAL", "محلية (فريم واحد)"
        op_conflict = bool(
            operational_bias in ("BULLISH", "BEARISH") and operational_bias != expected
        )
        bias_conflict = bool(bias in ("BULLISH", "BEARISH") and bias != expected)
        conflict_note = None
        if macro_op_conflict:
            conflict_note = f"تعارض بين الاتجاه الأكبر ({bias}) والاتجاه التشغيلي ({operational_bias})"
        elif bias_conflict and not op_conflict:
            conflict_note = f"عكس الاتجاه العام ({bias}) رغم توافق الفريمات التشغيلية"
        elif bias_conflict:
            conflict_note = f"عكس الاتجاه العام ({bias}) — تتطلب تأكيدًا حيًا واضحًا"
        return {
            "origin_timeframe": origin_tf,
            "zone_timeframes": list(zone_tfs),
            "confirming_timeframes": confirming,
            "opposing_timeframes": opposing,
            "neutral_timeframes": neutral,
            "conflicting_timeframes": conflicting,
            "scope": scope,
            "scope_ar": scope_ar,
            "macro_operational_conflict": macro_op_conflict,
            "counter_macro_bias": bias_conflict,
            "conflict_note_ar": conflict_note,
        }

    # Step 1: Collect operational accepted zones (OB, FVG, Breaker/Flip, Swing Reaction)
    for key, side in (("buy", "BUY"), ("sell", "SELL")):
        buy = side == "BUY"
        for c in candidate_map.get(key, {}).get("accepted_candidates", []):
            z = c["entry_zone"]
            ref = c.get("entry_reference")
            if ref is None:
                continue
            if c.get("confirmation", {}).get("invalidated_after_touch"):
                continue
            score = float(c.get("zone_score") or 0)
            pscore = _pending_precision_score(c)
            eff_score = compress_evidence_score(0.50 * score + 0.50 * pscore)
            tfs = list(c.get("zone_timeframes") or [])
            tags = list(c.get("evidence_tags") or [])
            has_htf = bool(set(tfs) & {"1h", "4h"})
            testing = c.get("zone_state") == "TESTING_NOW" or (z["low"] <= current <= z["high"])
            if eff_score < MIN_REVERSAL_DISPLAY_SCORE and not has_htf and not testing:
                continue
            if not testing:
                if buy and z["low"] > current:
                    continue
                if not buy and z["high"] < current:
                    continue
            if eff_score >= 64.0 and (has_htf or c.get("confirmation", {}).get("confirmed")) and c.get("evidence_qualified"):
                cls, cls_ar = "STRONG_REVERSAL", "منطقة انعكاس قوية"
            elif eff_score >= 48.0 and c.get("evidence_qualified"):
                cls, cls_ar = "MODERATE_REACTION", "منطقة تفاعل متوسطة"
            else:
                cls, cls_ar = "WATCH", "منطقة مراقبة قريبة"

            ref_f = float(ref)
            dist = abs(current - ref_f)
            rz = dict(c.get("refined_zone", z))
            refined_active = bool(c.get("nested_refinement")) and (float(rz["low"]) - spread <= ref_f <= float(rz["high"]) + spread)
            origin_tf = tfs[-1] if tfs else "15min"
            for cand_tf in ("4h", "1h", "15min"):
                if cand_tf in tfs:
                    origin_tf = cand_tf
                    break
            raw_sides[key].append({
                "side": side,
                "origin_type": "OPERATIONAL_ZONE",
                "origin_timeframe": origin_tf,
                "is_point_level": abs(float(z["high"]) - float(z["low"])) < 0.01,
                "zone_start": round(float(z["low"]), 5),
                "zone_end": round(float(z["high"]), 5),
                "reference_price": round(ref_f, 5),
                "refined_zone": rz if refined_active else {"low": round(float(z["low"]), 5), "high": round(float(z["high"]), 5)},
                "nested_refinement": bool(c.get("nested_refinement")),
                "refined_entry_active": refined_active,
                "stop_loss_reference": c.get("stop_loss_reference"),
                "stop_liquidity_protected": bool(c.get("stop_liquidity_protected")),
                "protected_liquidity_price": c.get("protected_liquidity_price"),
                "refined_stop_loss": c.get("refined_stop_loss") if refined_active else None,
                "refined_stop_note": c.get("refined_stop_note"),
                "stop_basis": c.get("stop_basis"),
                "risk_points": c.get("risk_points"),
                "distance_from_current": round(dist, 2),
                "distance_atr_15m": round(dist / a15, 2) if a15 > 0 else None,
                "distance_source_atr": c.get("distance_source_atr"),
                "strength_score": eff_score,
                "raw_evidence_score": round(score, 1),
                "precision_score": pscore,
                "classification": cls,
                "classification_ar": cls_ar,
                "timeframes": tfs,
                "evidence_tags": tags,
                "evidence_qualified": bool(c.get("evidence_qualified")),
                "evidence_ar": _v94_evidence_ar_list(
                    tags, tfs, int(c.get("zone_tests") or 0),
                    c.get("dealing_range_zone", "UNKNOWN"),
                    bool(c.get("in_ote_zone")),
                    c.get("origin_rsi"),
                    (c.get("source_zones") or [{}])[0].get("fvg_fill_ratio"),
                    side=side,
                ),
                "zone_tests": int(c.get("zone_tests") or 0),
                "testing_now": testing,
                "confirmed": bool(c.get("confirmation", {}).get("confirmed")),
                "dealing_range_zone": c.get("dealing_range_zone"),
                "in_ote_zone": bool(c.get("in_ote_zone")),
                "qualification": c.get("qualification"),
                "qualification_reasons": list(c.get("qualification_reasons") or []),
                "trade_management": dict(c.get("trade_management") or {}),
                "invalidation_ar": (f"إغلاق حاسم {'تحت' if buy else 'فوق'} {fmt_price(c.get('stop_loss_reference'))} يلغي فكرة {'الشراء' if buy else 'البيع'}."
                                    if c.get("stop_loss_reference") is not None else "غير محدد"),
                "source_candidate_id": c.get("zone_id"),
                "merged_sources": [c.get("zone_id")] if c.get("zone_id") else [],
            })

    # Step 2: Add real structural S/R levels (with honest point-level flag & cross-side conflict awareness)
    def _add_structural_level(side: str, lo: float, hi: float, st: int, tfs: List[str],
                              reason_ar: str, is_htf: bool = False, is_flipped: bool = False,
                              extra_tags: Optional[List[str]] = None,
                              origin_type_override: Optional[str] = None) -> None:
        buy = side == "BUY"
        key = "buy" if buy else "sell"
        existing = raw_sides[key]
        if lo <= current <= hi:
            ref = round(min(hi, current) if buy else max(lo, current), 5)
        else:
            ref = hi if buy else lo
        # Skip adding if strictly overlapping/within same_side_gap of an existing operational zone (preserve stronger!)
        if any(
            max(lo, z["zone_start"]) - min(hi, z["zone_end"]) <= same_side_gap * 0.55
            for z in existing
        ):
            return
        dist = abs(current - ref)
        tf_pad_mult = 0.45 if is_htf else 0.30
        pad_base = max(base_atr * tf_pad_mult, a15 * 0.55, spread * 4.0)
        stop = round(lo - pad_base if buy else hi + pad_base, 5)
        risk = abs(ref - stop)
        htf_score = compress_evidence_score(st + (6 if is_htf else 0) + (4 if is_flipped else 0))
        if is_htf:
            cls, cls_ar = "HTF_REACTION", "ارتداد فريم كبير (يتطلب تأكيد)"
        elif htf_score >= 64:
            cls, cls_ar = "STRONG_REVERSAL", "منطقة انعكاس قوية (هيكلية)"
        elif htf_score >= 46:
            cls, cls_ar = "MODERATE_REACTION", "منطقة تفاعل هيكلية"
        else:
            cls, cls_ar = "WATCH", ("دعم قريب (مراقبة ارتداد)" if buy else "مقاومة قريبة (مراقبة رفض)")
        tags = list(extra_tags) if extra_tags else (["HTF_REACTION"] if is_htf else (["BREAKER_FLIP"] if is_flipped else ["BOS"]))
        testing = (lo <= current <= hi) or (a15 > 0 and dist <= 0.15 * a15)
        ev_list = _v94_evidence_ar_list(
            tags, tfs, 0, "UNKNOWN", False, None, None,
            is_htf_reaction=is_htf,
            reason_override=reason_ar,
            side=side,
        )
        if reason_ar and reason_ar not in ev_list:
            ev_list.append(reason_ar)
        origin_tf = sorted(
            [t for t in tfs if t in TIMEFRAMES], key=TIMEFRAMES.index
        )[-1] if any(t in TIMEFRAMES for t in tfs) else "1h"
        is_pt = abs(hi - lo) < 0.01
        existing.append({
            "side": side,
            "origin_type": origin_type_override or ("HTF_STRUCTURAL_LEVEL" if is_htf else "STRUCTURAL_LEVEL"),
            "origin_timeframe": origin_tf,
            "is_point_level": is_pt,
            "zone_start": round(lo, 5),
            "zone_end": round(hi, 5),
            "reference_price": round(ref, 5),
            "refined_zone": {"low": round(lo, 5), "high": round(hi, 5)},
            "nested_refinement": False,
            "refined_entry_active": False,
            "stop_loss_reference": stop,
            "stop_liquidity_protected": False,
            "protected_liquidity_price": None,
            "refined_stop_loss": None,
            "refined_stop_note": None,
            "stop_basis": f"خلف حدود المستوى الهيكلي ({_band(lo, hi)}) + هامش أمان",
            "risk_points": round(risk, 5) if risk > 1e-9 else None,
            "distance_from_current": round(dist, 2),
            "distance_atr_15m": round(dist / a15, 2) if a15 > 0 else None,
            "distance_source_atr": round(dist / base_atr, 2) if base_atr > 0 else None,
            "strength_score": htf_score,
            "raw_evidence_score": float(st),
            "precision_score": htf_score,
            "classification": cls,
            "classification_ar": cls_ar,
            "timeframes": tfs,
            "evidence_tags": tags,
            "evidence_qualified": bool(is_htf or st >= STRONG_LEVEL_SCORE or is_flipped),
            "evidence_ar": ev_list,
            "zone_tests": 0,
            "testing_now": testing,
            "confirmed": False,
            "dealing_range_zone": None,
            "in_ote_zone": False,
            "qualification": "WATCH",
            "qualification_reasons": ["يتطلب تأكيد رفض أو CHoCH/MSS عند الوصول"],
            "trade_management": {
                "early_invalidation": f"إغلاق شمعة {'تحت' if buy else 'فوق'} {fmt_price(lo if buy else hi)} يضعف فكرة الارتداد"
            },
            "invalidation_ar": f"إغلاق حاسم {'تحت' if buy else 'فوق'} {fmt_price(stop)} يلغي سيناريو الارتداد.",
            "source_candidate_id": None,
            "merged_sources": [origin_type_override or "STRUCTURAL_LEVEL"],
        })

    for lv in levels or []:
        if lv.get("zone_only"):
            continue
        role = lv.get("role")
        tfs = list(lv.get("timeframes") or [])
        tf_set = set(tfs)
        st = int(lv.get("strength") or 0)
        is_htf = bool(tf_set & {"1day", "1week", "1month"})
        is_flipped_intraday = bool(lv.get("flipped") and (tf_set & {"15min", "1h", "4h"}) and st >= 22)
        is_strong_intraday = bool(lv.get("is_strong") and (tf_set & {"15min", "1h", "4h"}))
        is_valid_intraday = bool((tf_set & {"15min", "1h", "4h"}) and st >= 24)
        if not ((is_htf and st >= 25) or is_strong_intraday or is_flipped_intraday or is_valid_intraday):
            continue
        lo, hi = float(lv["low"]), float(lv["high"])
        dist_mid = abs(current - (lo + hi) / 2.0)
        if not is_htf and not is_strong_intraday and dist_mid > 8.0 * base_atr:
            continue
        if role == "SUPPORT":
            _add_structural_level("BUY", lo, hi, st, tfs, lv.get("reason_ar", ""), is_htf, bool(lv.get("flipped")))
        elif role == "RESISTANCE":
            _add_structural_level("SELL", lo, hi, st, tfs, lv.get("reason_ar", ""), is_htf, bool(lv.get("flipped")))
        elif role == "AT_PRICE":
            mid_lv = (lo + hi) / 2.0
            lv_type = str(lv.get("type") or "")
            if "قاع" in lv_type or "قيعان" in lv_type:
                at_side = "BUY"
            elif "قمة" in lv_type or "قمم" in lv_type:
                at_side = "SELL"
            else:
                at_side = "BUY" if current >= mid_lv else "SELL"
            _add_structural_level(at_side, lo, hi, st, tfs, lv.get("reason_ar", ""), is_htf, bool(lv.get("flipped")))

    # Add gold-critical session/daily/weekly reference levels (PDH/PDL, PWH/PWL, ASIAN_HIGH/LOW)
    if ref_levels and ref_levels.get("all_levels"):
        band_half = max(0.12 * a15, 0.50)
        ref_labels = {
            "PDH": ("قمة أمس (PDH)", "PDH_PDL_CONFLUENCE", 48, ["1day"]),
            "PDL": ("قاع أمس (PDL)", "PDH_PDL_CONFLUENCE", 48, ["1day"]),
            "PWH": ("قمة الأسبوع (PWH)", "PWH_PWL_CONFLUENCE", 56, ["1week"]),
            "PWL": ("قاع الأسبوع (PWL)", "PWH_PWL_CONFLUENCE", 56, ["1week"]),
            "ASIAN_HIGH": ("قمة الجلسة الآسيوية", "ASIAN_RANGE_CONFLUENCE", 38, ["15min", "1h"]),
            "ASIAN_LOW": ("قاع الجلسة الآسيوية", "ASIAN_RANGE_CONFLUENCE", 38, ["15min", "1h"]),
        }
        for rl in ref_levels["all_levels"]:
            name = rl.get("name")
            price = rl.get("price")
            if name not in ref_labels or price is None:
                continue
            p_val = float(price)
            ar_name, r_tag, r_st, r_tfs = ref_labels[name]
            side = "BUY" if p_val <= current else "SELL"
            _add_structural_level(
                side, p_val - band_half, p_val + band_half, r_st, r_tfs, ar_name,
                is_htf=(name in ("PWH", "PWL", "PDH", "PDL")),
                extra_tags=[r_tag],
                origin_type_override="REFERENCE_LEVEL",
            )

    # Step 2b: Real unswept OHLC liquidity swings fallback when a side has < 2 zones
    for liq_key, side in (("sell_side", "BUY"), ("buy_side", "SELL")):
        key = "buy" if side == "BUY" else "sell"
        if len(raw_sides[key]) >= 2:
            continue
        band_half = max(0.15 * a15, 0.50)
        for pool in (liquidity_report.get(liq_key) or [])[:5]:
            if pool.get("swept") or pool.get("price") is None:
                continue
            p_val = float(pool["price"])
            tf_name = pool.get("timeframe") or "15min"
            is_eq = pool.get("type") in ("EQUAL_HIGHS", "EQUAL_LOWS")
            st = (46 if is_eq else 34) + {"1month": 18, "1week": 14, "1day": 10, "4h": 8, "1h": 4}.get(tf_name, 0)
            reason = (f"مجمع سيولة {'قيعان متساوية (EQL)' if side == 'BUY' else 'قمم متساوية (EQH)'}"
                      if is_eq else f"{'قاع' if side == 'BUY' else 'قمة'} هيكلية لم تُسحب ({TF_AR.get(tf_name, tf_name)})")
            _add_structural_level(
                side, p_val - band_half, p_val + band_half, st, [tf_name], reason,
                is_htf=(tf_name in ("1day", "1week", "1month")),
                extra_tags=["LIQUIDITY_SWEEP"],
                origin_type_override="LIQUIDITY_SWING",
            )

    # Step 2c: v9.6 — NEVER fabricate synthetic projected zones unless explicitly opted in!
    if ALLOW_PROJECTED_ZONES:
        step_ext = max(a1h * 0.90, a15 * 2.0, float(current or 0) * 0.0020)
        band_ext = max(a15 * 0.45, step_ext * 0.18, 1.5)
        for key, side in (("buy", "BUY"), ("sell", "SELL")):
            if raw_sides[key]:
                continue
            buy = side == "BUY"
            center = current - step_ext if buy else current + step_ext
            lo_e, hi_e = round(center - band_ext * 0.5, 5), round(center + band_ext * 0.5, 5)
            ref_e = hi_e if buy else lo_e
            stop_e = round(lo_e - max(a15 * 0.85, step_ext * 0.35) if buy else hi_e + max(a15 * 0.85, step_ext * 0.35), 5)
            raw_sides[key].append({
                "side": side, "origin_type": "PROJECTED_EXTENSION", "origin_timeframe": "1h",
                "is_point_level": False, "zone_start": lo_e, "zone_end": hi_e,
                "reference_price": ref_e, "refined_zone": {"low": lo_e, "high": hi_e},
                "nested_refinement": False, "refined_entry_active": False,
                "stop_loss_reference": stop_e, "stop_liquidity_protected": False,
                "protected_liquidity_price": None, "refined_stop_loss": None, "refined_stop_note": None,
                "stop_basis": "امتداد مقاس اختياري", "risk_points": round(abs(ref_e - stop_e), 5),
                "distance_from_current": round(abs(current - ref_e), 2),
                "distance_atr_15m": round(abs(current - ref_e) / a15, 2),
                "distance_source_atr": round(abs(current - ref_e) / base_atr, 2),
                "strength_score": 35.0, "raw_evidence_score": 35.0, "precision_score": 35.0,
                "classification": "PROJECTED_REACTION", "classification_ar": "ارتداد مقاس (ليس مستوى تاريخيًا)",
                "timeframes": ["15min", "1h"], "evidence_tags": ["REJECTION"], "evidence_qualified": False,
                "evidence_ar": ["منطقة امتداد مقاسة اختيارية — ليست مستوى تاريخيًا"],
                "zone_tests": 0, "testing_now": False, "confirmed": False,
                "dealing_range_zone": "DISCOUNT" if buy else "PREMIUM", "in_ote_zone": False,
                "qualification": "WATCH", "qualification_reasons": ["امتداد مقاس اختياري"],
                "trade_management": {}, "invalidation_ar": f"إغلاق خلف {fmt_price(stop_e)}",
                "source_candidate_id": None, "merged_sources": ["PROJECTED_EXTENSION"],
            })

    # Step 3a: MERGE same-side overlapping / ATR-close zones instead of silently discarding them!
    def _merge_same_side(items: List[dict]) -> List[dict]:
        items = sorted(items, key=lambda z: (
            z["origin_type"] != "OPERATIONAL_ZONE",
            z["origin_type"] == "PROJECTED_EXTENSION",
            -z["strength_score"],
            z["distance_from_current"],
        ))
        merged: List[dict] = []
        for cand in items:
            host = next((
                k for k in merged
                if max(cand["zone_start"], k["zone_start"]) - min(cand["zone_end"], k["zone_end"]) <= same_side_gap
            ), None)
            if host is None:
                merged.append(cand)
                continue
            # Merge metadata & evidence without blindly distorting strong anchor bounds
            buy = host["side"] == "BUY"
            host["merged_sources"] = list(host.get("merged_sources") or []) + list(cand.get("merged_sources") or [])
            cand_lo, cand_hi = cand["zone_start"], cand["zone_end"]
            new_lo = min(host["zone_start"], cand_lo)
            new_hi = max(host["zone_end"], cand_hi)
            # Expand bounds when genuinely overlapping/tight cluster (avoid absurd mega-zones)
            if (new_hi - new_lo) <= max(2.2 * base_atr, (host["zone_end"] - host["zone_start"]) * 1.55):
                host["zone_start"] = round(new_lo, 5)
                host["zone_end"] = round(new_hi, 5)
                host["is_point_level"] = abs(host["zone_end"] - host["zone_start"]) < 0.01
                if host.get("stop_loss_reference") is not None and cand.get("stop_loss_reference") is not None:
                    host["stop_loss_reference"] = round(
                        min(host["stop_loss_reference"], cand["stop_loss_reference"]) if buy
                        else max(host["stop_loss_reference"], cand["stop_loss_reference"]), 5
                    )
                    host["risk_points"] = round(abs(host["reference_price"] - host["stop_loss_reference"]), 5)
                    host["invalidation_ar"] = (f"إغلاق حاسم {'تحت' if buy else 'فوق'} {fmt_price(host['stop_loss_reference'])} "
                                               f"يلغي فكرة {'الشراء' if buy else 'البيع'}.")
            for tf_name in cand.get("timeframes") or []:
                if tf_name not in host["timeframes"]:
                    host["timeframes"] = sorted(
                        host["timeframes"] + [tf_name],
                        key=lambda t: TIMEFRAMES.index(t) if t in TIMEFRAMES else 99,
                    )
            for tag in cand.get("evidence_tags") or []:
                if tag not in host["evidence_tags"]:
                    host["evidence_tags"].append(tag)
            for ev_txt in cand.get("evidence_ar") or []:
                if ev_txt not in host["evidence_ar"] and not ev_txt.startswith("توافق الفريمات:"):
                    host["evidence_ar"].append(ev_txt)
            # Keep distance/testing accurate
            if cand.get("testing_now"):
                host["testing_now"] = True
            # Note merged duplicate cleanly
            host["evidence_ar"] = [e for e in host["evidence_ar"] if not e.startswith("توافق الفريمات:")]
            host["evidence_ar"].insert(0, "توافق الفريمات: " + tf_names_ar(host["timeframes"]))
            host["merged_duplicate_count"] = int(host.get("merged_duplicate_count") or 0) + 1
        return merged

    merged_buy = _merge_same_side(raw_sides["buy"])
    merged_sell = _merge_same_side(raw_sides["sell"])

    # Step 3b: v9.6 CRITICAL — Cross-side (BUY vs SELL) overlap & ATR-proximity arbitration!
    # Never display BUY and SELL zones occupying the same price area as independent trades.
    def _v96_arb_strength(z: dict) -> float:
        expected = "BULLISH" if z["side"] == "BUY" else "BEARISH"
        tfs = set(z.get("timeframes") or [])
        tf_b = 8.0 if (tfs & {"1day", "1week", "1month"}) else 6.0 if "4h" in tfs else 3.0 if "1h" in tfs else 0.0
        bias_b = 4.0 if bias == expected else (-4.0 if bias in ("BULLISH", "BEARISH") else 0.0)
        qual_b = 5.0 if z.get("evidence_qualified") else 0.0
        op_b = 3.0 if z.get("origin_type") == "OPERATIONAL_ZONE" else 0.0
        tests_p = 2.5 * float(z.get("zone_tests") or 0)
        return float(z.get("strength_score") or 0) + tf_b + bias_b + qual_b + op_b - tests_p

    conflict_zones: List[dict] = []
    removed_buy: set = set()
    removed_sell: set = set()
    cross_pairs = []
    for bi, b in enumerate(merged_buy):
        for si, s in enumerate(merged_sell):
            gap = max(b["zone_start"], s["zone_start"]) - min(b["zone_end"], s["zone_end"])
            if gap <= cross_conflict_gap:
                cross_pairs.append((gap, bi, si))
    cross_pairs.sort(key=lambda x: x[0])

    for gap, bi, si in cross_pairs:
        if bi in removed_buy or si in removed_sell:
            continue
        b, s = merged_buy[bi], merged_sell[si]
        b_str = _v96_arb_strength(b)
        s_str = _v96_arb_strength(s)
        diff = abs(b_str - s_str)
        winner, loser = (b, s) if b_str >= s_str else (s, b)
        can_resolve = diff >= CONFLICT_RESOLVE_MARGIN and (winner.get("evidence_qualified") or winner["strength_score"] >= 55.0)
        if can_resolve:
            if loser["side"] == "BUY":
                removed_buy.add(bi)
            else:
                removed_sell.add(si)
            winner["conflict_resolution_note_ar"] = (
                f"تم حسم تعارض السعر ضد منطقة {'بيع' if loser['side'] == 'SELL' else 'شراء'} أضعف "
                f"({_band(loser['zone_start'], loser['zone_end'])}، فرق القوة {diff:.1f})."
            )
            conflict_zones.append({
                "conflict_id": f"CONFLICT-R{len(conflict_zones)+1}",
                "status": "RESOLVED",
                "resolution": f"RESOLVED_TO_{winner['side']}",
                "zone_start": round(min(b["zone_start"], s["zone_start"]), 5),
                "zone_end": round(max(b["zone_end"], s["zone_end"]), 5),
                "gap_points": round(gap, 2),
                "conflict_threshold": round(cross_conflict_gap, 2),
                "margin": round(diff, 1),
                "max_strength": round(max(b["strength_score"], s["strength_score"]), 1),
                "timeframes": sorted(set(b["timeframes"] + s["timeframes"]), key=lambda t: TIMEFRAMES.index(t) if t in TIMEFRAMES else 99),
                "reason_ar": f"تم حسم التعارض لصالح {winner['side']} بفارق قوة {diff:.1f} (الأقوى فنيًا).",
                "buy_zone": _band(b["zone_start"], b["zone_end"]),
                "sell_zone": _band(s["zone_start"], s["zone_end"]),
                "buy_strength": b["strength_score"],
                "sell_strength": s["strength_score"],
            })
        else:
            removed_buy.add(bi)
            removed_sell.add(si)
            cz_id = f"CONFLICT-{len(conflict_zones)+1}"
            conflict_zones.append({
                "conflict_id": cz_id,
                "status": "UNRESOLVED",
                "resolution": "UNRESOLVED_REQUIRES_CONFIRMATION",
                "zone_start": round(min(b["zone_start"], s["zone_start"]), 5),
                "zone_end": round(max(b["zone_end"], s["zone_end"]), 5),
                "gap_points": round(gap, 2),
                "conflict_threshold": round(cross_conflict_gap, 2),
                "margin": round(diff, 1),
                "max_strength": round(max(b["strength_score"], s["strength_score"]), 1),
                "timeframes": sorted(set(b["timeframes"] + s["timeframes"]), key=lambda t: TIMEFRAMES.index(t) if t in TIMEFRAMES else 99),
                "reason_ar": (f"تداخل/تقارب شراء ({_band(b['zone_start'], b['zone_end'])} | {b['strength_score']:.1f}) "
                              f"وبيع ({_band(s['zone_start'], s['zone_end'])} | {s['strength_score']:.1f}) "
                              f"بفارق قوة {diff:.1f} < {CONFLICT_RESOLVE_MARGIN} — منطقة تعارض تحتاج كسرًا أو رفضًا واضحًا لحسم الاتجاه."),
                "buy_zone": _band(b["zone_start"], b["zone_end"]),
                "sell_zone": _band(s["zone_start"], s["zone_end"]),
                "buy_strength": b["strength_score"],
                "sell_strength": s["strength_score"],
            })

    unresolved_conflicts = [c for c in conflict_zones if c["status"] == "UNRESOLVED"]

    cleaned_sides: Dict[str, List[dict]] = {}
    for key, arr, removed in (("buy", merged_buy, removed_buy), ("sell", merged_sell, removed_sell)):
        kept = [z for idx, z in enumerate(arr) if idx not in removed]
        # Sort FINAL ladder strictly closest-to-farthest from current price!
        kept.sort(key=lambda z: (not z["testing_now"], z["distance_from_current"], -z["strength_score"]))
        kept = kept[:6]
        for idx, z in enumerate(kept, 1):
            z["zone_id"] = f"{key.upper()}-{idx}"
            z["rank_from_price"] = idx
            z["tf_context"] = _build_tf_context(
                z["side"], z["timeframes"], z.get("origin_timeframe", "15min"),
                z["origin_type"] == "HTF_STRUCTURAL_LEVEL",
            )
        cleaned_sides[key] = kept

    # Step 4: Compute expected reaction, obstacles, and strict real targets (confirmed vs conditional!)
    for key, opp_key in (("buy", "sell"), ("sell", "buy")):
        opp_list = cleaned_sides[opp_key]
        for z in cleaned_sides[key]:
            z["expected_reaction_ar"] = _v94_expected_reaction(z, bias, current, liquidity_report)
            z["obstacles_before_entry"] = _v94_collect_obstacles_between(
                current, z["reference_price"], z["side"], levels, liquidity_report, hidden_points
            )
            targets, t_obstacles = select_targets_v94(
                side=z["side"],
                zone_low=z["zone_start"],
                zone_high=z["zone_end"],
                entry=z["reference_price"],
                current=current,
                risk=z.get("risk_points"),
                spread=spread,
                levels=levels,
                liquidity_report=liquidity_report,
                hidden_points=hidden_points,
                opposing_zones=opp_list,
                atr_15m=a15,
                atr_1h=a1h,
                max_targets=3,
                conflict_zones=unresolved_conflicts,
            )
            confirmed_tgs = [t for t in targets if t.get("target_status") == "CONFIRMED_TECHNICAL_TARGET"]
            barrier_tgs = [t for t in targets if t.get("target_status") == "OPPOSING_REACTION_BARRIER"]
            conditional_tgs = [t for t in targets if t.get("requires_break_of_opposing_zone")]
            z["targets"] = targets
            z["confirmed_targets"] = confirmed_tgs
            z["opposing_barrier_targets"] = barrier_tgs
            z["conditional_targets"] = conditional_tgs
            z["target_obstacles"] = t_obstacles

            # First opposing zone sitting strictly ahead of this zone
            up = z["side"] == "BUY"
            ahead_opp = [
                oz for oz in opp_list
                if ((oz["zone_start"] > z["reference_price"] + 1e-3) if up else (oz["zone_end"] < z["reference_price"] - 1e-3))
            ]
            ahead_opp.sort(key=lambda oz: oz["zone_start"] if up else -oz["zone_end"])
            if ahead_opp:
                fo = ahead_opp[0]
                z["first_opposing_zone"] = {
                    "zone_id": fo["zone_id"],
                    "edge_price": fo["zone_start"] if up else fo["zone_end"],
                    "band": _band(fo["zone_start"], fo["zone_end"]),
                    "strength_score": fo["strength_score"],
                    "classification_ar": fo["classification_ar"],
                }
            else:
                z["first_opposing_zone"] = None

            # Realistic RR = ONLY from non-conditional clear-path targets (or first opposing barrier cap)
            realistic_list = [t for t in targets if not t.get("requires_break_of_opposing_zone")]
            z["first_target_rr"] = realistic_list[0]["rr"] if realistic_list else None
            z["first_target_net_rr"] = realistic_list[0]["net_rr"] if realistic_list else None
            z["conditional_first_rr"] = conditional_tgs[0]["rr"] if conditional_tgs else None
            z["targets_status_note_ar"] = (
                "لا توجد أهداف هيكلية واضحة ومؤكدة أمام هذه المنطقة دون اختراق منطقة معاكسة."
                if (targets and not realistic_list)
                else ("لا توجد مستويات هيكلية مرصودة أبعد في البيانات الحالية (لا يتم اختراع أهداف حسابية)."
                      if not targets else None)
            )

    # Step 5: Pick strongest (pure quality), strongest_nearby (quality-led 68/32), and nearest!
    def _pick_strongest(items: List[dict]) -> Optional[dict]:
        real = [z for z in items if z["origin_type"] != "PROJECTED_EXTENSION"]
        pool = real or items
        if not pool:
            return None
        return max(pool, key=lambda z: (z["strength_score"], z.get("evidence_qualified", False), -z["distance_from_current"]))

    def _pick_strongest_nearby(items: List[dict]) -> Optional[dict]:
        real = [z for z in items if z["origin_type"] != "PROJECTED_EXTENSION"]
        pool = real or items
        if not pool:
            return None
        prox_unit = max(a1h * 2.0, a15 * 4.0, 12.0)
        def _rank_key(z: dict) -> float:
            dist = z["distance_from_current"]
            prox = 100.0 / (1.0 + dist / prox_unit)
            cls_bonus = {
                "STRONG_REVERSAL": 10.0,
                "HTF_REACTION": 6.0,
                "MODERATE_REACTION": 4.0,
                "WATCH": -4.0,
                "PROJECTED_REACTION": -12.0,
            }.get(z["classification"], 0.0)
            op_bonus = 3.0 if z["origin_type"] == "OPERATIONAL_ZONE" else 0.0
            rr_bonus = 2.5 if (z.get("first_target_rr") is not None and z["first_target_rr"] >= MIN_TARGET_RR) else -2.0
            return z["strength_score"] * 0.68 + prox * 0.32 + cls_bonus + op_bonus + rr_bonus
        return max(pool, key=_rank_key)

    strongest_buy = _pick_strongest(cleaned_sides["buy"])
    strongest_sell = _pick_strongest(cleaned_sides["sell"])
    best_buy = _pick_strongest_nearby(cleaned_sides["buy"])
    best_sell = _pick_strongest_nearby(cleaned_sides["sell"])
    near_buy = cleaned_sides["buy"][0] if cleaned_sides["buy"] else None
    near_sell = cleaned_sides["sell"][0] if cleaned_sides["sell"] else None

    buy_note = None
    if bias == "BEARISH" and best_buy:
        buy_note = ("الاتجاه العام هابط؛ هذه مناطق شراء/ارتداد هيكلية مستقلة قد تصعد بالسعر تصحيحيًا "
                    "نحو مناطق البيع الأعلى (يُفضّل انتظار شمعة رفض/MSS عند الوصول).")

    sell_note = None
    if best_sell and best_sell.get("obstacles_before_entry"):
        obs_prices = "، ".join(fmt_price(o["price"]) for o in best_sell["obstacles_before_entry"][:3])
        sell_note = (f"توجد محطات/مقاومات قريبة قبل الوصول إلى {best_sell['zone_id']} عند: {obs_prices} — "
                     f"قد يتوقف السعر أو يتفاعل معها قبل لمس المنطقة الأقوى.")

    return {
        "version": VERSION,
        "current_price": round(current, 5),
        "directional_bias": bias,
        "operational_bias": operational_bias,
        "macro_operational_conflict": macro_op_conflict,
        "conflict_gap_threshold": round(cross_conflict_gap, 2),
        "same_side_merge_gap": round(same_side_gap, 2),
        "strongest_buy": strongest_buy,
        "strongest_sell": strongest_sell,
        "strongest_nearby_buy": best_buy,
        "strongest_nearby_sell": best_sell,
        "nearest_realistic_buy": near_buy,
        "nearest_realistic_sell": near_sell,
        "conflict_zones": conflict_zones,
        "unresolved_conflicts": unresolved_conflicts,
        "buy_context_note_ar": buy_note,
        "sell_context_note_ar": sell_note,
        "buy_ladder": cleaned_sides["buy"],
        "sell_ladder": cleaned_sides["sell"],
        "counts": {
            "buy": len(cleaned_sides["buy"]),
            "sell": len(cleaned_sides["sell"]),
            "conflicts": len(conflict_zones),
            "unresolved_conflicts": len(unresolved_conflicts),
        },
        "data_blocked": data_blocked,
    }


def build_connected_scenarios_v94(current: float, per_tf: Dict[str, dict],
                                  levels: List[dict], liquidity_report: dict,
                                  hidden_points: dict, reversal_v94: dict,
                                  bias: str, atr_15m: float, atr_1h: float) -> dict:
    """Build complete, linked Bullish & Bearish step-by-step price-path scenarios connecting
    reversal zones, S/R barriers, liquidity pools, and hidden areas — plus exact invalidation levels."""
    gap = _v94_cluster_gap(current, atr_1h)
    buy_zones = reversal_v94.get("buy_ladder") or []
    sell_zones = reversal_v94.get("sell_ladder") or []

    def _build_route(up: bool) -> dict:
        side_word = "BULLISH" if up else "BEARISH"
        dir_ar = "صاعد" if up else "هابط"
        aligned_bias = bias == side_word
        counter_bias = bias in ("BULLISH", "BEARISH") and bias != side_word

        # Gather ALL meaningful checkpoints ahead of current price
        raw_pts: List[dict] = []

        # Linked reversal zones on the path (SELL zones block bullish rallies; BUY zones block bearish drops)
        opp_zones = sell_zones if up else buy_zones
        for rz in opp_zones:
            edge = float(rz["zone_start"] if up else rz["zone_end"])
            if (edge <= current + 0.5) if up else (edge >= current - 0.5):
                continue
            raw_pts.append({
                "price": edge,
                "low": rz["zone_start"],
                "high": rz["zone_end"],
                "priority": 100 + float(rz.get("strength_score") or 0),
                "kind_ar": f"منطقة انعكاس {'بيع' if up else 'شراء'} ({rz['zone_id']} — {rz['classification_ar']})",
                "role_ar": "منطقة انعكاس أو ارتداد قوي محتمل",
                "is_reversal": True,
                "is_pause": True,
                "strength": float(rz.get("strength_score") or 0),
                "linked_zone_id": rz["zone_id"],
                "timeframes": list(rz.get("timeframes") or []),
                "reason_ar": "، ".join((rz.get("evidence_ar") or [])[:2]),
            })

        # Support / Resistance barriers ahead (v9.5: include real 15m/1h intraday barriers)
        for lv in levels_beyond(levels, current, up):
            if lv.get("zone_only"):
                continue
            p = float(lv["low"] if up else lv["high"])
            st = int(lv.get("strength") or 0)
            if st < 12 and not lv.get("is_strong"):
                continue
            raw_pts.append({
                "price": p,
                "low": lv["low"],
                "high": lv["high"],
                "priority": st + (20 if lv.get("is_strong") else 0),
                "kind_ar": ("مقاومة " if up else "دعم ") + (("قوية" if up else "قوي") if lv.get("is_strong") else ("وسيطة" if up else "وسيط")) + f" ({tf_names_ar(lv.get('timeframes') or [])})",
                "role_ar": ("قد يوقف " + ("الصعود" if up else "الهبوط") + " مؤقتًا" if not lv.get("is_strong")
                            else "حاجز قوي — قد يوقف الحركة أو يعكسها"),
                "is_reversal": False,
                "is_pause": True,
                "strength": float(st),
                "linked_zone_id": None,
                "timeframes": list(lv.get("timeframes") or []),
                "reason_ar": lv.get("reason_ar", ""),
            })

        # Unswept liquidity pools ahead
        pool_key = "buy_side" if up else "sell_side"
        for pool in (liquidity_report.get(pool_key) or [])[:6]:
            if pool.get("swept") or pool.get("price") is None:
                continue
            p = float(pool["price"])
            if (p <= current + 0.5) if up else (p >= current - 0.5):
                continue
            is_eq = pool.get("type") in ("EQUAL_HIGHS", "EQUAL_LOWS")
            tf_name = pool.get("timeframe") or "15min"
            raw_pts.append({
                "price": p,
                "low": p,
                "high": p,
                "priority": 60 if is_eq else 35,
                "kind_ar": (f"سيولة {'شراء BSL' if up else 'بيع SSL'} "
                            + (("(Equal Highs)" if up else "(Equal Lows)") if is_eq else f"({'قمة' if up else 'قاع'} {TF_AR.get(tf_name, tf_name)})")),
                "role_ar": "مغناطيس سحب سيولة — قد يعقب سحبه رفض سريع أو كسر متسارع",
                "is_reversal": False,
                "is_pause": is_eq,
                "strength": 55.0 if is_eq else 35.0,
                "linked_zone_id": None,
                "timeframes": [tf_name],
                "reason_ar": f"سيولة غير مسحوبة مستنتجة من الشموع ({TF_AR.get(tf_name, tf_name)})",
            })

        # Hidden imbalance/consolidation areas ahead
        for area in (hidden_points or {}).get("areas") or []:
            kind = area.get("kind")
            if kind not in ("IMBALANCE", "ACCUMULATION", "DISTRIBUTION", "HIDDEN_ORDER_BLOCK"):
                continue
            p = float(area["low"] if up else area["high"])
            if (p <= current + 0.5) if up else (p >= current - 0.5):
                continue
            tf_name = area.get("timeframe") or "15min"
            if tf_name not in ("1h", "4h") and abs(p - current) > 4.0 * max(atr_1h, atr_15m, 1.0):
                continue
            raw_pts.append({
                "price": p,
                "low": area["low"],
                "high": area["high"],
                "priority": 30,
                "kind_ar": f"منطقة مخفية: {HIDDEN_AR.get(kind, kind)} ({TF_AR.get(tf_name, tf_name)})",
                "role_ar": "قد تبطئ الحركة مؤقتًا أو تسبب تفاعلًا قصيرًا",
                "is_reversal": False,
                "is_pause": True,
                "strength": 30.0,
                "linked_zone_id": None,
                "timeframes": [tf_name],
                "reason_ar": area.get("evidence_ar", ""),
            })

        # Order outward from current price and ALWAYS merge overlapping checkpoints
        raw_pts.sort(key=lambda x: x["price"] if up else -x["price"])
        clusters: List[List[dict]] = []
        tight_gap = gap * 0.80
        for item in raw_pts:
            if clusters:
                c_lo = min(x["low"] for x in clusters[-1])
                c_hi = max(x["high"] for x in clusters[-1])
                # Always merge genuinely overlapping bands (eliminates duplicate SELL-4 / S/R pairs!)
                strict_ov = max(item["low"], c_lo) - min(item["high"], c_hi) <= 0.0
                close_edge = max(item["low"], c_lo) - min(item["high"], c_hi) <= tight_gap
                new_span = max(item["high"], c_hi) - min(item["low"], c_lo)
                can_merge_close = close_edge and new_span <= max(tight_gap * 2.5, (c_hi - c_lo) * 1.45)
            else:
                strict_ov = can_merge_close = False
            if clusters and (strict_ov or can_merge_close):
                clusters[-1].append(item)
            else:
                clusters.append([item])

        steps: List[dict] = []
        for grp in clusters:
            lead = max(grp, key=lambda x: (x["is_reversal"], x["priority"], x["strength"]))
            lo_g = min(x["low"] for x in grp)
            hi_g = max(x["high"] for x in grp)
            price_g = min(x["price"] for x in grp) if up else max(x["price"] for x in grp)
            extras = [x["kind_ar"] for x in grp if x is not lead][:2]
            max_str = max(x["strength"] for x in grp)
            has_rev = any(x["is_reversal"] for x in grp)

            if has_rev and max_str >= 68:
                cont = "ضعيف إلا بإغلاق حاسم خلف المنطقة (احتمال انعكاس مرتفع قبل الكسر)"
            elif aligned_bias and max_str < 60:
                cont = f"مرتفع نسبيًا — متوافق مع الاتجاه العام ({'صاعد' if up else 'هابط'}) إذا ثبت الإغلاق خلف المستوى"
            elif counter_bias:
                cont = "متوسط إلى ضعيف — حركة عكس الاتجاه العام تتطلب زخمًا وتأكيد CHoCH واضحًا"
            else:
                cont = "متوسط — يتوقف على ثبات إغلاق واضح خلف المستوى وتدفق السيولة"

            steps.append({
                "step": len(steps) + 1,
                "price": round(price_g, 5),
                "low": round(lo_g, 5),
                "high": round(hi_g, 5),
                "band": _band(lo_g, hi_g),
                "distance_from_current": round(abs(price_g - current), 2),
                "kind_ar": lead["kind_ar"] + (" + " + " + ".join(extras) if extras else ""),
                "role_ar": lead["role_ar"],
                "continuation_ar": cont,
                "strength": round(max_str, 1),
                "is_reversal_zone": has_rev,
                "linked_zone_id": lead.get("linked_zone_id"),
                "timeframes": sorted({t for x in grp for t in (x.get("timeframes") or []) if t in TIMEFRAMES}, key=TIMEFRAMES.index),
            })
            if len(steps) >= 6:
                break

        # Determine clear activation trigger & scenario invalidation level from real operational swings
        trig_key = "swing_high" if up else "swing_low"
        inv_key = "swing_low" if up else "swing_high"
        trigger_info = None
        for tf_name in ("15min", "1h", "4h"):
            sw = ((per_tf.get(tf_name) or {}).get("structure") or {}).get(trig_key)
            if sw and ((sw["price"] > current) if up else (sw["price"] < current)):
                trigger_info = {"price": round(float(sw["price"]), 5), "timeframe": tf_name}
                break
        inval_info = None
        for tf_name in ("15min", "1h", "4h"):
            sw = ((per_tf.get(tf_name) or {}).get("structure") or {}).get(inv_key)
            if sw and ((sw["price"] < current) if up else (sw["price"] > current)):
                inval_info = {"price": round(float(sw["price"]), 5), "timeframe": tf_name}
                break
        if inval_info is None and (buy_zones if up else sell_zones):
            near_own = (buy_zones if up else sell_zones)[0]
            if near_own.get("stop_loss_reference") is not None:
                inval_info = {"price": near_own["stop_loss_reference"], "timeframe": (near_own.get("timeframes") or ["1h"])[0]}

        # Annotate every step relative to the activation trigger so pre-trigger barriers are never confused with post-trigger targets!
        if trigger_info is not None:
            tp_v = float(trigger_info["price"])
            for s in steps:
                is_pre = (s["high"] <= tp_v + 0.05) if up else (s["low"] >= tp_v - 0.05)
                s["phase"] = "PRE_TRIGGER_BARRIER" if is_pre else "POST_TRIGGER_TARGET"
                s["phase_ar"] = "حاجز قبل التفعيل" if is_pre else "محطة بعد التفعيل"
        else:
            for s in steps:
                s["phase"] = "PATH_STEP"
                s["phase_ar"] = "محطة في المسار"

        trigger_ar = (
            f"إغلاق وثبات شمعة {TF_AR.get(trigger_info['timeframe'], trigger_info['timeframe'])} "
            f"{'أعلى' if up else 'أسفل'} {fmt_price(trigger_info['price'])}"
            if trigger_info else f"كسر واضح وثبات {'صاعد' if up else 'هابط'} مع زخم سعري"
        )
        inval_ar = (
            f"تجاوز وإغلاق حاسم {'أسفل' if up else 'أعلى'} {fmt_price(inval_info['price'])} "
            f"({TF_AR.get(inval_info['timeframe'], inval_info['timeframe'])}) يغيّر/يلغي السيناريو ال{dir_ar}"
            if inval_info else f"فشل الثبات {'أعلى' if up else 'أسفل'} أقرب مستوى ارتداد يلغي السيناريو"
        )

        # Build natural Arabic summary
        if steps:
            path_str = " ← ".join(fmt_price(s["price"]) for s in steps[:4])
            rev_hits = [s for s in steps if s["is_reversal_zone"]]
            rev_note = (f"أبرز محطة انعكاس محتملة في الطريق: {rev_hits[0]['linked_zone_id']} عند {rev_hits[0]['band']}."
                        if rev_hits else "لا توجد منطقة انعكاس تشغيلية قوية مرصودة قبل نهاية المسار الحالي.")
            summary_ar = (f"السيناريو ال{dir_ar} يتفعّل بشرط {trigger_ar}. "
                          f"التسلسل المحتمل: {path_str}. {rev_note}")
        else:
            summary_ar = f"لا توجد مستويات كافية مرصودة في الاتجاه ال{dir_ar} حاليًا."

        return {
            "direction": side_word,
            "direction_ar": dir_ar,
            "aligned_with_macro_bias": aligned_bias,
            "trigger": trigger_info,
            "trigger_ar": trigger_ar,
            "invalidation": inval_info,
            "invalidation_ar": inval_ar,
            "steps": steps,
            "pre_trigger_barriers": [s for s in steps if s.get("phase") == "PRE_TRIGGER_BARRIER"],
            "post_trigger_steps": [s for s in steps if s.get("phase") == "POST_TRIGGER_TARGET"],
            "pause_levels": [s for s in steps if not s["is_reversal_zone"]][:4],
            "reversal_zones_on_path": [s for s in steps if s["is_reversal_zone"]],
            "summary_ar": summary_ar,
        }

    bull = _build_route(True)
    bear = _build_route(False)

    # Section 10: unified invalidation / scenario-change levels
    invalidations: List[dict] = []
    if bull.get("invalidation"):
        invalidations.append({
            "price": bull["invalidation"]["price"],
            "affects": "السيناريو الصاعد",
            "rule_ar": bull["invalidation_ar"],
        })
    if bear.get("invalidation"):
        invalidations.append({
            "price": bear["invalidation"]["price"],
            "affects": "السيناريو الهابط",
            "rule_ar": bear["invalidation_ar"],
        })
    for key, label in (("strongest_nearby_buy", "أقوى منطقة شراء قريبة"), ("strongest_nearby_sell", "أقوى منطقة بيع قريبة")):
        z = reversal_v94.get(key)
        if z and z.get("stop_loss_reference") is not None:
            invalidations.append({
                "price": z["stop_loss_reference"],
                "affects": f"{label} ({z['zone_id']})",
                "rule_ar": z["invalidation_ar"],
            })

    return {
        "bullish": bull,
        "bearish": bear,
        "primary_bias": bias,
        "key_invalidation_levels": invalidations,
    }


def _v94_format_zone_brief(z: Optional[dict], label: str, side_emoji: str, targets_title: str) -> List[str]:
    if not z:
        return [f"{side_emoji} {label}: لا توجد منطقة مستقلة موثوقة مرصودة حاليًا."]
    band_txt = (f"المستوى الدقيق: {fmt_price(z['zone_start'])} (مستوى محوري)"
                if z.get("is_point_level") else f"النطاق: {_band(z['zone_start'], z['zone_end'])}")
    lines = [
        f"{side_emoji} {label} ({z['zone_id']}): {fmt_price(z['reference_price'])}"
        f" | {band_txt}"
        f" | بعد {z['distance_from_current']:.2f}$"
        f" | القوة: {z['strength_score']:.1f}/100 ({z['classification_ar']})",
        f"   {targets_title} (من الأقرب للأبعد):",
    ]
    tgs = z.get("targets") or []
    if tgs:
        for i, t in enumerate(tgs, 1):
            st = t.get("target_status")
            if st == "CONDITIONAL_AFTER_BREAK" or st == "CONDITIONAL_INSIDE_OPPOSING_ZONE":
                flag = " ⚠️ [مشروط باختراق منطقة معاكسة]"
            elif st == "OPPOSING_REACTION_BARRIER" or t.get("conflict_with_opposing"):
                flag = " ⚠️ [بداية منطقة معاكسة — جني/حذر]"
            else:
                flag = " ✅ [مؤكد فنيًا]"
            rr_bit = f" | RR {t['rr']}" if t.get("rr") is not None else ""
            lines.append(f"   {i}. {fmt_price(t['price'])} (مسافة {t['points']:.2f}${rr_bit}){flag}")
    else:
        lines.append("   لا توجد أهداف هيكلية حقيقية واضحة أمام المنطقة (لا يتم اختراع أهداف حسابية).")
    return lines


def build_telegram_report_v94(result: dict) -> str:
    """Clean, realistic, analyst-grade 10-section Arabic report with conflict transparency,
    confirmed vs conditional targets, and full 6-timeframe context."""
    market = result.get("market", {})
    current = float(result.get("current_price") or 0)
    quality = result.get("data_validation", {})
    per_tf = result.get("timeframe_analysis", {})
    rev = result.get("reversal_engine_v94") or {}
    sc = rev.get("connected_scenarios") or {}
    bias = market.get("directional_bias")
    op_bias = market.get("operational_bias")
    bias_ar = {"BULLISH": "صاعد", "BEARISH": "هابط"}.get(bias, "عرضي / غير محسوم")
    op_ar = {"BULLISH": "صاعد", "BEARISH": "هابط"}.get(op_bias, "عرضي / متذبذب")
    m15_dt = (per_tf.get("15min") or {}).get("latest_datetime") or "غير متاح"
    m15_close_dt = (per_tf.get("15min") or {}).get("latest_candle_close_time") or m15_dt
    cond = result.get("market_conditions") or {}
    dr = market.get("dealing_range") or {}
    dr_txt = (f" | موقع السعر في النطاق: {dr.get('zone')} ({round(float(dr['price_ratio'])*100, 1)}%)"
              if dr.get("valid") and dr.get("price_ratio") is not None else "")

    best_sell = rev.get("strongest_nearby_sell")
    best_buy = rev.get("strongest_nearby_buy")
    near_sell = rev.get("nearest_realistic_sell")
    near_buy = rev.get("nearest_realistic_buy")
    strong_sell = rev.get("strongest_sell")
    strong_buy = rev.get("strongest_buy")
    unresolved_cf = rev.get("unresolved_conflicts") or []

    lines = [
        f"📊 {ENGINE_NAME} | {SYMBOL} | v{VERSION}",
        f"السعر الحالي: {fmt_price(current)} ({'سعر لحظي' if result.get('price_source') == 'LIVE_QUOTE' else 'آخر إغلاق 15د — ليس لحظيًا'})",
        f"الاتجاه العام: {bias_ar} (توافق {market.get('timeframe_alignment_score')}) | التشغيلي (4س/1س/15د): {op_ar}{dr_txt}",
        f"حد فصل مناطق الشراء/البيع (ATR): {rev.get('conflict_gap_threshold', 0):.2f}$ | حد دمج التكرار: {rev.get('same_side_merge_gap', 0):.2f}$",
        "",
    ]
    if unresolved_cf:
        lines.append(f"⚠️ مناطق تعارض شراء/بيع تحتاج حسم فني ({len(unresolved_cf)}):")
        for cz in unresolved_cf[:3]:
            lines.append(f"   • {cz['conflict_id']}: {_band(cz['zone_start'], cz['zone_end'])} — {cz['reason_ar']}")
        lines.append("")

    # Top quick summary: strongest nearby SELL & BUY (plus closest touch point & strongest overall if different)
    lines += _v94_format_zone_brief(best_sell, "أقوى منطقة انعكاس بيع قريبة", "🔴", "الأهداف الهابطة")
    if near_sell and best_sell and near_sell["zone_id"] != best_sell["zone_id"]:
        lines.append(
            f"   ↳ أول محطة بيع أقرب ({near_sell['zone_id']}): {fmt_price(near_sell['reference_price'])}"
            f" (بعد {near_sell['distance_from_current']:.2f}$ | {near_sell['strength_score']:.1f}/100)"
        )
    if strong_sell and best_sell and strong_sell["zone_id"] != best_sell["zone_id"]:
        lines.append(
            f"   ↳ أقوى بيع إجمالًا ({strong_sell['zone_id']}): {fmt_price(strong_sell['reference_price'])}"
            f" (بعد {strong_sell['distance_from_current']:.2f}$ | {strong_sell['strength_score']:.1f}/100)"
        )
    lines.append("")
    lines += _v94_format_zone_brief(best_buy, "أقوى منطقة انعكاس شراء قريبة", "🟢", "الأهداف الصاعدة")
    if near_buy and best_buy and near_buy["zone_id"] != best_buy["zone_id"]:
        lines.append(
            f"   ↳ أول محطة شراء أقرب ({near_buy['zone_id']}): {fmt_price(near_buy['reference_price'])}"
            f" (بعد {near_buy['distance_from_current']:.2f}$ | {near_buy['strength_score']:.1f}/100)"
        )
    if strong_buy and best_buy and strong_buy["zone_id"] != best_buy["zone_id"]:
        lines.append(
            f"   ↳ أقوى شراء إجمالًا ({strong_buy['zone_id']}): {fmt_price(strong_buy['reference_price'])}"
            f" (بعد {strong_buy['distance_from_current']:.2f}$ | {strong_buy['strength_score']:.1f}/100)"
        )

    # Section 1: Current price & market state
    lines += [
        "",
        "══ 1) السعر الحالي وحالة السوق ══",
        f"• السعر المرجعي: {fmt_price(current)} | آخر شمعة 15د مغلقة: {m15_close_dt}",
        f"• حالة البيانات: {quality.get('status', 'غير متاح')} | الجلسة: {cond.get('killzone', 'غير محدد')}",
        "• اتجاهات الفريمات الستة:",
    ]
    for tf in TIMEFRAMES:
        info = per_tf.get(tf)
        if not info:
            lines.append(f"  - {TF_AR.get(tf, tf)}: غير متاح")
            continue
        disp = info.get("display_direction_ar") or info.get("direction")
        extra = []
        if info.get("bos"):
            extra.append(info["bos"])
        if info.get("choch"):
            extra.append(info["choch"])
        if info.get("structure_consistency", {}).get("contradiction"):
            extra.append("⚠️ تحول/تعارض هيكلي")
        ext_txt = f" ({' | '.join(extra)})" if extra else ""
        lines.append(f"  - {TF_AR.get(tf, tf)}: {disp}{ext_txt}")
    if rev.get("macro_operational_conflict"):
        lines.append(f"• تنبيه هيكلي: ⚠️ يوجد تعارض بين الاتجاه الأكبر ({bias_ar}) والاتجاه التشغيلي ({op_ar}).")
    for w in (cond.get("warnings") or [])[:3]:
        lines.append(f"• تنبيه: {w}")

    # Sections 2 & 3: BUY & SELL Reversal Zones ordered closest-to-farthest
    for sec_num, key, best_z, title, note_key, icon in (
        (2, "buy_ladder", best_buy, "مناطق انعكاس الشراء", "buy_context_note_ar", "🟢"),
        (3, "sell_ladder", best_sell, "مناطق انعكاس البيع", "sell_context_note_ar", "🔴"),
    ):
        lines += ["", f"══ {sec_num}) {title} (مرتبة من الأقرب للسعر للأبعد) ══"]
        ladder = rev.get(key) or []
        if not ladder:
            lines.append("لا توجد منطقة انعكاس مستقلة مرصودة في هذا الاتجاه حاليًا.")
            continue
        if rev.get(note_key):
            lines.append(f"ℹ️ {rev[note_key]}")
        for z in ladder:
            star = " ★ (الأقوى قريبًا)" if best_z and z["zone_id"] == best_z["zone_id"] else ""
            now_t = " | 🔥 السعر داخلها الآن" if z.get("testing_now") else ""
            span_txt = (f"المستوى المحوري: {fmt_price(z['zone_start'])}"
                        if z.get("is_point_level")
                        else f"تبدأ {fmt_price(z['zone_start'])} — تنتهي {fmt_price(z['zone_end'])}")
            lines.append(
                f"{z['rank_from_price']}) {icon} {z['zone_id']}{star}: "
                f"{span_txt} "
                f"| المرجع: {fmt_price(z['reference_price'])} "
                f"| بعد {z['distance_from_current']:.2f}$ "
                f"| {z['strength_score']:.1f}/100 — {z['classification_ar']}{now_t}"
            )

    # Section 4: Strength, evidence, 6-TF context, expected reaction, safe SL & obstacles before entry
    lines += ["", "══ 4) قوة كل منطقة والأدلة الداعمة وتوقع رد الفعل ══"]
    featured = []
    for candidate in (best_buy, near_buy, best_sell, near_sell):
        if candidate and candidate not in featured:
            featured.append(candidate)
    for key in ("buy_ladder", "sell_ladder"):
        lad = rev.get(key) or []
        if lad and lad[0] not in featured:
            featured.append(lad[0])
    if not featured:
        lines.append("لا توجد مناطق متاحة للشرح حاليًا.")
    for z in featured:
        icon = "🟢" if z["side"] == "BUY" else "🔴"
        tfc = z.get("tf_context") or {}
        lines += [
            f"{icon} {z['zone_id']} ({_band(z['zone_start'], z['zone_end'])}) — القوة: {z['strength_score']:.1f}/100 | {z['classification_ar']}",
            f"   الأدلة: " + ("؛ ".join((z.get("evidence_ar") or [])[:6]) or "مستوى هيكلي مرصود"),
        ]
        if tfc:
            orig_ar = TF_AR.get(tfc.get("origin_timeframe"), tfc.get("origin_timeframe"))
            conf_ar = tf_names_ar(tfc.get("confirming_timeframes") or []) or "لا يوجد"
            opp_ar = tf_names_ar(tfc.get("opposing_timeframes") or []) or "لا يوجد"
            lines.append(f"   سياق الفريمات: الأصل {orig_ar} | نطاق: {tfc.get('scope_ar', '')} | تؤيدها: {conf_ar} | تعارضها: {opp_ar}")
            if tfc.get("conflict_note_ar"):
                lines.append(f"   ⚠️ تعارض سياقي: {tfc['conflict_note_ar']}")
        lines.append(f"   المتوقع عند الوصول: {z.get('expected_reaction_ar', '')}")
        if z.get("conflict_resolution_note_ar"):
            lines.append(f"   حسم التعارض: {z['conflict_resolution_note_ar']}")
        if z.get("stop_loss_reference") is not None:
            sl_note = " (محمي خلف سيولة نشطة)" if z.get("stop_liquidity_protected") else ""
            r_sl = f" | وقف دقيق آمن: {fmt_price(z['refined_stop_loss'])}" if z.get("refined_stop_loss") else ""
            lines.append(f"   الوقف/الإلغاء: {fmt_price(z['stop_loss_reference'])}{sl_note}{r_sl}")
            if z.get("refined_stop_note"):
                lines.append(f"   ملاحظة الوقف: {z['refined_stop_note']}")
        obs = z.get("obstacles_before_entry") or []
        if obs:
            lines.append("   عوائق قبل الوصول للمنطقة: " + " | ".join(f"{fmt_price(o['price'])} ({o['type_ar']})" for o in obs))

    # Section 5: Targets per reversal zone (strictly separated: confirmed vs barrier vs conditional!)
    lines += ["", "══ 5) الأهداف الفنية لكل منطقة (مفصولة: مؤكد / عائق معاكس / مشروط بالكسر) ══"]
    for z in featured:
        icon = "🟢" if z["side"] == "BUY" else "🔴"
        lines.append(f"{icon} أهداف {z['zone_id']} (من الدخول {fmt_price(z['reference_price'])}):")
        fo = z.get("first_opposing_zone")
        if fo:
            lines.append(f"   ↳ أول منطقة معاكسة في المسار: {fo['zone_id']} ({fo['band']} | قوة {fo['strength_score']:.1f}/100)")
        tgs = z.get("targets") or []
        if not tgs:
            lines.append(f"   {z.get('targets_status_note_ar') or 'لا توجد أهداف هيكلية حقيقية مرصودة أمام هذه المنطقة.'}")
            continue
        for t in tgs:
            rr_txt = f" | RR {t['rr']}" if t.get("rr") is not None else ""
            net_txt = f" (صافي {t['net_rr']})" if t.get("net_rr") is not None else ""
            badge = (
                "⛔ مشروط" if t.get("requires_break_of_opposing_zone")
                else "⚠️ عائق معاكس" if t.get("target_status") == "OPPOSING_REACTION_BARRIER"
                else "✅ مؤكد"
            )
            lines.append(f"   {t['name']} [{badge}]: {fmt_price(t['price'])}{rr_txt}{net_txt} — {t['nature']} | {t['reason_ar']}")
            if t.get("conflict_note_ar"):
                lines.append(f"      ⚠️ تعارض/شرط: {t['conflict_note_ar']}")
            if t.get("position_note_ar"):
                lines.append(f"      ℹ️ {t['position_note_ar']}")

    # Sections 6 & 7: Connected Bullish & Bearish Scenarios
    for sec_num, key, title, icon in (
        (6, "bullish", "السيناريو الصاعد كاملًا", "📈"),
        (7, "bearish", "السيناريو الهابط كاملًا", "📉"),
    ):
        route = sc.get(key) or {}
        lines += [
            "",
            f"══ {sec_num}) {icon} {title} ══",
            f"التفعيل: {route.get('trigger_ar', 'غير محدد')}",
        ]
        steps = route.get("steps") or []
        if not steps:
            lines.append("لا توجد مستويات مرصودة كافية في هذا الاتجاه.")
        for s in steps:
            phase_txt = f" [{s['phase_ar']}]" if s.get("phase_ar") else ""
            lines.append(
                f"{s['step']}) {s['band']} (بعد {s['distance_from_current']:.2f}$){phase_txt} — {s['kind_ar']}"
                f"\n   الدور: {s['role_ar']}"
                f"\n   الاستمرار بعد التجاوز: {s['continuation_ar']}"
            )
        lines.append(f"إلغاء/تغيّر السيناريو: {route.get('invalidation_ar', 'غير محدد')}")

    # Section 8: Key S/R linked to zones & scenarios
    lines += ["", "══ 8) أهم الدعوم والمقاومات (مربوطة بالسيناريو) ══"]
    levels = result.get("support_resistance") or []
    for role, title in (("RESISTANCE", "المقاومات"), ("SUPPORT", "الدعوم")):
        cands = [x for x in levels if x.get("role") == role and not x.get("zone_only")]
        cands.sort(key=lambda x: (not x.get("is_strong"), abs((x["low"] if role == "RESISTANCE" else x["high"]) - current)))
        picked_sr: List[dict] = []
        for x in cands:
            if len(picked_sr) >= 4:
                break
            if all(zone_gap(x, y) > max(2.5, current * 0.0007) for y in picked_sr):
                picked_sr.append(x)
        picked_sr.sort(key=lambda x: abs((x["low"] if role == "RESISTANCE" else x["high"]) - current))
        lines.append(title + ":")
        if not picked_sr:
            lines.append("- لا توجد مستويات مرصودة.")
        for x in picked_sr:
            lines.append(f"- {_band(x['low'], x['high'])} | {tf_names_ar(x.get('timeframes') or [])} | قوة {x['strength']} — {x['reason_ar']}")

    # Section 9: Liquidity & Hidden Areas
    liq = result.get("liquidity_report") or {}
    lines += ["", "══ 9) مستويات السيولة والمناطق المخفية ══"]
    def _pl(items: List[dict], n: int = 4) -> str:
        return "، ".join(f"{fmt_price(p['price'])} ({TF_AR.get(p.get('timeframe'), p.get('timeframe'))})" for p in items[:n]) or "لا يوجد"
    lines += [
        "سيولة شراء أعلى السعر (BSL): " + _pl(liq.get("buy_side") or []),
        "سيولة بيع أسفل السعر (SSL): " + _pl(liq.get("sell_side") or []),
        "قمم متساوية (EQH): " + _pl(sorted(liq.get("equal_highs") or [], key=lambda p: abs(p["price"] - current))),
        "قيعان متساوية (EQL): " + _pl(sorted(liq.get("equal_lows") or [], key=lambda p: abs(p["price"] - current))),
    ]
    areas = (result.get("hidden_points") or {}).get("areas") or []
    if areas:
        lines.append("المناطق المخفية القريبة (مستنتجة من OHLC):")
        for a in areas[:5]:
            lines.append(f"- {HIDDEN_AR.get(a['kind'], a['kind'])} {_band(a['low'], a['high'])} ({TF_AR.get(a.get('timeframe'), a.get('timeframe'))}): {a['evidence_ar']}")
    else:
        lines.append("المناطق المخفية القريبة: لا توجد مناطق واضحة بدليل كافٍ.")
    lines.append("ملاحظة: السيولة مستنتجة من حركة الشموع OHLC وليست دفتر أوامر حقيقي.")

    # Section 10: Scenario-changing / invalidation levels
    lines += ["", "══ 10) المستويات التي قد تغيّر السيناريو أو تلغيه ══"]
    invs = sc.get("key_invalidation_levels") or []
    if invs:
        for item in invs:
            lines.append(f"• {item['affects']}: {fmt_price(item['price'])} — {item['rule_ar']}")
    else:
        lines.append("• لا توجد مستويات إلغاء محددة في البيانات الحالية.")
    lines.append("")
    lines.append("تنبيه: درجة القوة تعبر عن جودة الأدلة الفنية وليست نسبة نجاح مضمونة؛ لا تنفيذ تلقائي.")
    return "\n".join(lines)


def build_telegram_report_legacy_v93(result: dict) -> str:
    """Clean, analyst-grade Arabic market report led by the closest-to-farthest reversal ladder."""
    market = result.get("market", {})
    current = float(result.get("current_price") or 0)
    cmap = result.get("research_candidate_map", {})
    quality = result.get("data_validation", {})
    bias = market.get("directional_bias")
    op_bias = market.get("operational_bias")
    bias_ar = {"BULLISH": "صاعد", "BEARISH": "هابط"}.get(bias, "عرضي / غير محسوم")
    op_ar = {"BULLISH": "صاعد", "BEARISH": "هابط"}.get(op_bias, "عرضي / متذبذب")
    lines = [
        f"📊 {ENGINE_NAME} | {SYMBOL} | v{VERSION}",
        f"السعر: {fmt_price(current)} ({'لحظي' if result.get('price_source') == 'LIVE_QUOTE' else 'آخر إغلاق مكتمل 15د — ليس لحظيًا'})",
        f"الاتجاه العام: {bias_ar} (توافق {market.get('timeframe_alignment_score')}) | الاتجاه التشغيلي (4س/1س/15د): {op_ar}",
        f"سلامة البيانات: {quality.get('status', 'غير متاح')}",
    ]
    lines += ["⚠️ " + str(w) for w in result.get("market_conditions", {}).get("warnings", [])[:5]]

    # Lead immediately with the closest-to-farthest reversal ladder (real market roadmap)
    lines += _reversal_section(result)

    lines += ["", "══ 1) ملخص القرار والتعارضات ══"]
    ready = {k: cmap.get(k, {}).get("qualified_candidates", []) for k in ("buy", "sell")}
    for key, word in (("buy", "🟢 أقوى أمر شراء مؤهل"), ("sell", "🔴 أقوى أمر بيع مؤهل")):
        if ready[key]:
            lines += _order_lines(ready[key][0], word)
        else:
            lines.append(f"{word}: لا يوجد حاليًا (انظر سلّم نقاط الانعكاس أعلاه لأقرب مناطق المراقبة/التفاعل).")
    for conflict in cmap.get("conflicts", []):
        a, b = conflict["zone"], conflict["opposing_zone"]
        if conflict.get("resolution") == "UNRESOLVED":
            why = f" — {conflict['reason']}" if conflict.get("reason") else ""
            lines.append(f"⚔️ تعارض غير محسوم: {_band(a['low'], a['high'])} يقابلها {_band(b['low'], b['high'])}{why}.")
        else:
            lines.append(f"⚖️ تعارض محسوم لصالح {conflict.get('winner_id')}: {_band(a['low'], a['high'])} مقابل {_band(b['low'], b['high'])} (فارق {conflict.get('margin', 0):.1f})")
    excluded = result.get("excluded_zones", {})
    by_reason = excluded.get("by_reason", {})
    if by_reason:
        lines.append("🚫 إحصاء المستبعد: " + " | ".join(f"{k} ({v})" for k, v in sorted(by_reason.items(), key=lambda kv: -kv[1])[:5]))

    lines += ["", "══ 2) أقوى الدعوم والمقاومات ══"]
    levels = result.get("support_resistance", [])
    for role, title in (("RESISTANCE", "المقاومات"), ("SUPPORT", "الدعوم")):
        strong = [x for x in levels if x["role"] == role and x["is_strong"]]
        near = []
        for x in sorted(strong, key=lambda x: (abs(x["low"] - current) / (1 + x["strength"] / 100))):
            if len(near) < 5 and all(zone_gap(x, y) > DUPLICATE_GAP_MIN / 2 for y in near):
                near.append(x)
        lines.append(title + ":")
        for x in sorted(near, key=lambda x: abs(x["low"] - current)):
            lines.append(f"- {_band(x['low'], x['high'])} | {x['type']} | {tf_names_ar(x['timeframes'])} | قوة {x['strength']} "
                         f"| أدلة {x['evidence_count']} | {x['reason_ar']} | {x['expected_role_ar']}")
        if not near:
            lines.append("- لا يوجد مستوى قوي مرصود.")

    liq = result.get("liquidity_report", {})

    def pool_list(items: List[dict], n: int = 4) -> str:
        return "، ".join(f"{fmt_price(p['price'])} ({TF_AR.get(p['timeframe'], p['timeframe'])})" for p in items[:n]) or "لا يوجد"

    lines += ["", "══ 3) السيولة (مستنتجة من الشموع، ليست دفتر أوامر) ══",
              "Buy-Side (لم تُسحب): " + pool_list(liq.get("buy_side", [])),
              "Sell-Side (لم تُسحب): " + pool_list(liq.get("sell_side", [])),
              "Equal Highs: " + pool_list(sorted(liq.get("equal_highs", []), key=lambda p: abs(p["price"] - current))),
              "Equal Lows: " + pool_list(sorted(liq.get("equal_lows", []), key=lambda p: abs(p["price"] - current))),
              "Internal: " + pool_list(liq.get("internal", [])),
              "External: " + pool_list(liq.get("external", [])),
              "Sweeps حديثة: " + ("، ".join(
                  f"{'شراء' if s['side'] == 'BUY_SIDE_SWEPT' else 'بيع'} عند {fmt_price(s['level'])} ({TF_AR.get(s['timeframe'])})"
                  for s in liq.get("recent_sweeps", [])) or "لا يوجد"),
              "سيولة سُحبت: " + pool_list(liq.get("swept", []))]
    mags = liq.get("likely_magnets", {})
    lines.append("جاذبة للسعر: " + pool_list([m for m in (mags.get("above"), mags.get("below")) if m]))

    sc = result.get("scenario_analysis", {})
    lines += ["", "══ 4) السيناريوهات ══"]
    for key, title, word, inv in (("bullish", "📈 صاعد", "فوق", "تحت"), ("bearish", "📉 هابط", "تحت", "فوق")):
        s = sc.get(key)
        if not s:
            lines.append(f"{title}: لا يوجد مستوى تفعيل مؤكد.")
            continue
        lines += [f"{title} — البداية {fmt_price(s['start'])}",
                  f"   التفعيل: إغلاق {word} {fmt_price(s['trigger']['price'])} ({TF_AR.get(s['trigger']['timeframe'])})",
                  "   المستويات بالتتابع: " + (" ← ".join(fmt_price(r["price"]) for r in s["route"]) or "لا يوجد"),
                  "   الأهداف المحتملة: " + ("، ".join(fmt_price(r["price"]) for r in s["targets"]) or "لا يوجد"),
                  "   مناطق التفاعل: " + ("، ".join(_band(z["low"], z["high"]) for z in s["reaction_zones"]) or "لا يوجد"),
                  f"   الإلغاء: " + (f"إغلاق {inv} {fmt_price(s['invalidation']['price'])}" if s["invalidation"] else "غير محدد"),
                  f"   مؤيد: {tf_names_ar(s['evidence_for'])} | معارض: {tf_names_ar(s['evidence_against'])}"]
    if sc.get("sideways"):
        side = sc["sideways"]
        lines.append(f"↔️ جانبي: بين {fmt_price(side['low']['price'])} و{fmt_price(side['high']['price'])} — {side['invalidation_ar']} يلغيه.")

    lines += ["", "══ 5) المناطق المخفية ══"]
    areas = result.get("hidden_points", {}).get("areas", [])
    for a in areas[:10]:
        lines.append(f"- {HIDDEN_AR[a['kind']]} {_band(a['low'], a['high'])} ({TF_AR.get(a['timeframe'])}): {a['evidence_ar']}")
    if not areas:
        lines.append("لا توجد منطقة مخفية بدليل واضح.")

    lines += ["", "══ 6) الترجيح من السعر الحالي ══"]
    bias = market.get("directional_bias")
    state = {"BULLISH": "صاعد", "BEARISH": "هابط"}.get(bias, "غير محسوم / عرضي")
    lines.append(f"حالة السوق: {state} (توافق موزون {market.get('timeframe_alignment_score')})")
    for label, key, field in (("أقرب مؤثر فوق", "nearest_above", "low"), ("أقرب مؤثر تحت", "nearest_below", "high")):
        x = sc.get(key)
        lines.append(f"{label}: " + (f"{fmt_price(x[field])} — {x['reason_ar']}" if x else "لا يوجد"))
    primary = sc.get("primary")
    main = sc.get("bullish" if primary == "BULLISH" else "bearish") if primary in ("BULLISH", "BEARISH") else None
    magnet = (sc.get("magnets") or {}).get("above" if primary == "BULLISH" else "below") if main else None
    mags_both = [m for m in (sc.get("magnets") or {}).values() if m]
    target_liq = magnet or (min(mags_both, key=lambda p: abs(p["price"] - current)) if mags_both else None)
    lines.append("السيولة الأقرب المرشحة: " + (fmt_price(target_liq["price"]) if target_liq else "لا يوجد"))
    if main:
        opposite = main["reaction_zones"][0] if main["reaction_zones"] else None
        lines.append("منطقة انعكاس محتملة: " + (_band(opposite["low"], opposite["high"]) if opposite else "لا توجد في الطريق"))
        lines.append(f"المرجح: {state} بشرط الإغلاق {'فوق' if primary == 'BULLISH' else 'تحت'} {fmt_price(main['trigger']['price'])}")
        lines.append("المسار: " + " ← ".join(fmt_price(r["price"]) for r in main["route"][:4]))
        lines.append("يؤكد الاستمرار: إغلاق وثبات خلف كل مستوى قبل الانتقال للتالي.")
        alt = sc.get("bearish" if primary == "BULLISH" else "bullish")
        if main["invalidation"]:
            lines.append(f"يبطله: إغلاق {'تحت' if primary == 'BULLISH' else 'فوق'} {fmt_price(main['invalidation']['price'])}")
        if alt:
            lines.append("البديل: " + " ← ".join(fmt_price(r["price"]) for r in alt["route"][:3]))
    else:
        lines.append("لا يوجد ترجيح اتجاهي مدعوم بالأدلة: انتظر إغلاقًا خارج آخر قمة/قاع (القسم 4).")
    lines.append("تنبيه: بحث وتحليل فقط — لا تنفيذ تلقائي ولا ضمان نتيجة.")
    return "\n".join(lines)


def build_telegram_report(result: dict) -> str:
    return build_telegram_report_v94(result)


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
        lines.append(f"   التأهيل: {candidate.get('qualification')} | {'؛ '.join(candidate.get('qualification_reasons', [])) or 'اجتازت كل البوابات'}")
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
        "max_zone_age_candles": MAX_ZONE_AGE_CANDLES, "max_zone_tests": MAX_ZONE_TESTS,
        "max_zone_width_atr": MAX_ZONE_WIDTH_ATR,
        "min_displacement_body_atr": MIN_DISPLACEMENT_BODY_ATR,
        "min_displacement_net_atr": MIN_DISPLACEMENT_NET_ATR,
        "conflict_resolve_margin": CONFLICT_RESOLVE_MARGIN,
        "strong_level_score": STRONG_LEVEL,
        "min_target_rr": MIN_TARGET_RR,
        "strip_execution_fields": STRIP_EXECUTION_FIELDS,
        "quiet_atr_ratio": QUIET_ATR_RATIO, "rocket_min_aligned_timeframes": ROCKET_MIN_ALIGNED_TFS,
        "timestamp_policy": "epoch or timezone-offset timestamps accepted; naive timestamps use configured per-timeframe IANA timezone",
        "engine_health_monitor": "enabled",
        "partial_timeframe_policy": "15min reference required; other timeframes may be excluded with warnings",
        "plan_policy": "v9.5_realistic_reversal_engine; near_price_first_buy_and_sell; dual_sided_reversals_with_measured_fallback; nearest_to_farthest_targets; liquidity_aware_stops; connected_price_path_scenarios; no_auto_execution"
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
            result["telegram_report_legacy"] = build_telegram_report_legacy_v93(result)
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
