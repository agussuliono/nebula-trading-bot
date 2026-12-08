"""Deterministic, fail-closed Spot universe filtering and ranking."""
from dataclasses import dataclass
from datetime import datetime, timezone
import math
import re


from .allowlist import ALLOWLIST_VERSION, check_allowlist
from .decision_trace import (
    COMPARISON_BOOL, COMPARISON_GTE, COMPARISON_INFO,
    COMPARISON_RANGE, GateResult,
)


SYMBOL_RE = re.compile(r"^[A-Z0-9]{2,20}-USDT$")

# Bounded tolerance for exchange timestamps stamped slightly ahead of the
# runtime clock. Fixed by design: not configurable, so the freshness window
# cannot be widened through environment or caller input.
MAX_TICKER_FUTURE_SKEW_MS = 5_000

# Hard ceiling for ticker age. Callers may request a stricter (smaller)
# window but can never widen freshness beyond this bound.
MAX_TICKER_AGE_MS = 30_000


@dataclass(frozen=True)
class MarketCandidate:
    inst_id: str
    quote_volume: float
    spread_pct: float
    volatility_pct: float
    listing_age_days: int
    data_points: int


def _safe_comparison(check) -> bool:
    """Evaluate a threshold comparison, excluding on a type error.

    A field of the wrong type (for example listing_age_days given as
    a string) must exclude the candidate, never crash the ranking —
    the pre-trace code skipped such items before reaching the
    comparisons. TypeError and ValueError are both swallowed: the
    second covers conversion-type failures in exotic numeric types
    (for example a float subclass whose comparison converts and
    fails). Any other exception is NOT swallowed here — it is caught
    by the per-item safety net in rank_candidates, which records the
    failure as a gate instead of letting the ranking abort unrecorded.
    """
    try:
        return bool(check())
    except (TypeError, ValueError):
        return False


def _all_finite(values) -> bool:
    """True only when every value is a finite real number.

    A field of the wrong type (a string, None, an exotic object) or
    a number too large to convert (OverflowError) is not finite — the
    candidate is malformed, never a crash.
    """
    for value in values:
        try:
            if not math.isfinite(value):
                return False
        except (TypeError, ValueError, OverflowError):
            return False
    return True


def _count_for(counts, inst_id) -> int:
    """Duplicate count for an instrument id, 0 when it is unhashable.

    An unhashable id (a list, a dict) can never be counted; it is
    malformed either way, so it reads as "not exactly one record"
    and is excluded by the duplicate gate below.
    """
    try:
        return counts.get(inst_id, 0)
    except TypeError:
        return 0


def rank_candidates(items: list[MarketCandidate], *, min_quote_volume: float,
                    max_spread_pct: float, min_volatility_pct: float,
                    max_volatility_pct: float, min_listing_age_days: int,
                    min_data_points: int, rejections=None, trace=None) -> list[MarketCandidate]:
    """Rank eligible candidates; the Demo asset allowlist applies first.

    Only the canonical Demo allowlist is consulted (M05-12): there is no
    caller-supplied override, so no production path can rank a wider or
    different set. Rejected instruments are appended to ``rejections`` as
    AllowlistDecision objects when a list is given.

    M-01: when ``trace`` is given, every gate is evaluated for every item
    — all of them, not just the first failure — and the results are
    appended as {"instrument", "stage": "rank", "gates": [...]} records.
    The eligible set is unchanged: an item is eligible only when every
    gate passes, exactly as before.

    Two volume ranks (F-08) — do not confuse them. The rank this
    function enforces is ``volume_rank_analysis``: the volume rank of a
    candidate over the ALLOWLISTED candidate set, applied by the
    runtime's top-N cut. The other rank, ``volume_rank_prefilter``,
    is recorded by ``build_candidates`` over the FULL live Spot USDT
    market universe before the allowlist, is informational only, and
    never changes candidacy.
    """
    thresholds = (min_quote_volume, max_spread_pct, min_volatility_pct, max_volatility_pct)
    if not all(math.isfinite(x) for x in thresholds):
        raise ValueError("Scanner thresholds must be finite")
    if (min_quote_volume <= 0 or max_spread_pct < 0 or min_volatility_pct < 0
            or max_volatility_pct <= min_volatility_pct or min_listing_age_days < 0
            or min_data_points < 1):
        raise ValueError("Invalid scanner thresholds")
    eligible = []
    counts = {}
    for item in items:
        if isinstance(item, MarketCandidate):
            try:
                counts[item.inst_id] = counts.get(item.inst_id, 0) + 1
            except TypeError:
                # Unhashable id (a list, a dict): malformed either way;
                # it is excluded below without ever being counted.
                continue
    for x in items:
        if not isinstance(x, MarketCandidate):
            continue
        gates = []
        try:
            _evaluate_candidate(
                x, counts, rejections, gates,
                min_quote_volume=min_quote_volume,
                max_spread_pct=max_spread_pct,
                min_volatility_pct=min_volatility_pct,
                max_volatility_pct=max_volatility_pct,
                min_listing_age_days=min_listing_age_days,
                min_data_points=min_data_points)
        except Exception as exc:
            # Fail-closed safety net (P1-B): one malformed item must
            # never abort the ranking or escape unrecorded. The item
            # is excluded, the failure is recorded as a gate naming
            # the exception type, and ranking continues with the rest.
            # A pre-existing candidate_well_formed gate is replaced,
            # never duplicated, so the trace stays well-formed.
            gates = [g for g in gates if g.gate != "candidate_well_formed"]
            gates.append(GateResult(
                "candidate_well_formed", False, False, None, COMPARISON_BOOL,
                f"candidate evaluation failed: {type(exc).__name__}"))
        if trace is not None:
            trace.append({"instrument": x.inst_id, "stage": "rank", "gates": gates})
        if all(g.passed for g in gates):
            eligible.append(x)
    volatility_midpoint = (min_volatility_pct + max_volatility_pct) / 2.0
    return sorted(eligible, key=lambda x: (
        -x.quote_volume, x.spread_pct,
        abs(x.volatility_pct - volatility_midpoint),
        -x.listing_age_days, -x.data_points, x.inst_id,
    ))


def _evaluate_candidate(x, counts, rejections, gates, *, min_quote_volume,
                        max_spread_pct, min_volatility_pct,
                        max_volatility_pct, min_listing_age_days,
                        min_data_points) -> None:
    """Evaluate one candidate's gates (extracted for the safety net).

    Appends the allowlist, duplicate, well-formed, and threshold
    gates for ``x`` to ``gates``. Raises only on a malformed item
    whose evaluation itself fails; the caller records that failure
    as a gate instead of letting it abort the ranking.
    """
    shape_ok = bool(SYMBOL_RE.fullmatch(str(x.inst_id)))
    # The allowlist is consulted only for well-formed ids, exactly
    # as before the trace change and exactly as build_candidates
    # does: a malformed id never reaches the allowlist check and
    # never produces an allowlist rejection. Without this guard a
    # malformed instrument would gain a spurious rejection entry.
    if shape_ok:
        decision = check_allowlist(x.inst_id, stage="universe_rank")
        gates.append(GateResult(
            "allowlist", decision.allowed, decision.allowed, None, COMPARISON_BOOL,
            "" if decision.allowed else decision.reason))
        if not decision.allowed:
            if rejections is not None:
                rejections.append(decision)
    else:
        gates.append(GateResult(
            "allowlist", None, None, None, COMPARISON_INFO,
            "allowlist not evaluated: instrument id is malformed"))
    duplicate = _count_for(counts, x.inst_id) != 1
    gates.append(GateResult(
        "duplicate_candidate", not duplicate, not duplicate, None, COMPARISON_BOOL,
        "" if not duplicate else "duplicate candidate records for instrument"))
    values = (x.quote_volume, x.spread_pct, x.volatility_pct)
    values_ok = _all_finite(values)
    types_ok = (
        not isinstance(x.listing_age_days, bool) and isinstance(x.listing_age_days, int)
        and not isinstance(x.data_points, bool) and isinstance(x.data_points, int)
    )
    well_formed = shape_ok and values_ok and types_ok
    gates.append(GateResult(
        "candidate_well_formed", well_formed, well_formed, None, COMPARISON_BOOL,
        "" if well_formed else "candidate record is malformed or has non-finite values"))
    # Threshold gates are evaluated defensively: a field of the
    # wrong type (for example listing_age_days given as a string)
    # must exclude the item, never crash the ranking. The old code
    # skipped such items before reaching the comparisons; the gate
    # records the same exclusion with its reason.
    volume_ok = _safe_comparison(lambda: x.quote_volume >= min_quote_volume)
    gates.append(GateResult(
        "quote_volume", volume_ok, x.quote_volume,
        min_quote_volume, COMPARISON_GTE,
        "" if volume_ok
        else f"quote_volume {x.quote_volume} below minimum {min_quote_volume}"))
    spread_ok = _safe_comparison(
        lambda: 0 <= x.spread_pct <= max_spread_pct)
    gates.append(GateResult(
        "spread", spread_ok, x.spread_pct,
        [0.0, max_spread_pct], COMPARISON_RANGE,
        "" if spread_ok
        else f"spread_pct {x.spread_pct} outside [0, {max_spread_pct}]"))
    volatility_ok = _safe_comparison(
        lambda: min_volatility_pct <= x.volatility_pct <= max_volatility_pct)
    gates.append(GateResult(
        "volatility", volatility_ok,
        x.volatility_pct, [min_volatility_pct, max_volatility_pct], COMPARISON_RANGE,
        "" if volatility_ok
        else f"volatility_pct {x.volatility_pct} outside [{min_volatility_pct}, {max_volatility_pct}]"))
    age_ok = _safe_comparison(
        lambda: x.listing_age_days >= min_listing_age_days)
    gates.append(GateResult(
        "listing_age", age_ok, x.listing_age_days,
        min_listing_age_days, COMPARISON_GTE,
        "" if age_ok
        else f"listing_age_days {x.listing_age_days} below minimum {min_listing_age_days}"))
    points_ok = _safe_comparison(
        lambda: x.data_points >= min_data_points)
    gates.append(GateResult(
        "data_points", points_ok, x.data_points,
        min_data_points, COMPARISON_GTE,
        "" if points_ok
        else f"data_points {x.data_points} below minimum {min_data_points}"))


def build_candidates(instruments: list[dict], tickers: list[dict], *, now_ms: int | None = None,
                     max_ticker_age_ms: int = 30_000,
                     rejections=None, trace=None, top_n: int | None = None) -> list[MarketCandidate]:
    """Build live USDT Spot candidates from fresh, unambiguous OKX snapshots.

    The universe is Spot USDT live instruments intersected with the Demo
    asset allowlist: an instrument outside the allowlist never becomes a
    candidate. Only the canonical Demo allowlist is consulted (M05-12);
    there is no caller-supplied override. Rejected instruments are
    appended to ``rejections`` as AllowlistDecision objects when a list is
    given.

    M-01: when ``trace`` is given, one record is appended for every
    distinct instrument in the feed — including instruments that never
    become candidates — with every prefilter gate evaluated (all of them,
    not just the first failure), the raw instrument/ticker rows, and the
    volume rank over the full live Spot USDT universe. ``top_n`` is the
    top-N limit the caller applies downstream (``RuntimePolicy.
    max_symbols_to_analyze``); the rank gate is recorded against it but
    never changes candidacy here — candidacy still requires exactly the
    gates the old code required, in the same order of strictness. The
    returned candidate list is therefore identical to the pre-trace
    behaviour; only the evidence is new.
    """
    if now_ms is None:
        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    if isinstance(now_ms, bool) or not isinstance(now_ms, int) or now_ms <= 0:
        raise ValueError("now_ms must be a positive integer")
    if (isinstance(max_ticker_age_ms, bool) or not isinstance(max_ticker_age_ms, int)
            or max_ticker_age_ms <= 0 or max_ticker_age_ms > MAX_TICKER_AGE_MS):
        raise ValueError("max_ticker_age_ms must be a positive integer no greater than MAX_TICKER_AGE_MS")
    if not isinstance(instruments, list) or not isinstance(tickers, list):
        raise ValueError("instruments and tickers must be lists")
    if top_n is not None and (isinstance(top_n, bool) or not isinstance(top_n, int) or top_n < 1):
        raise ValueError("top_n must be a positive integer")

    ticker_groups = {}
    for row in tickers:
        if not isinstance(row, dict):
            continue
        inst_id = row.get("instId")
        if inst_id:
            ticker_groups.setdefault(str(inst_id), []).append(row)

    instrument_groups = {}
    for inst in instruments:
        if isinstance(inst, dict) and inst.get("instId"):
            instrument_groups.setdefault(str(inst["instId"]), []).append(inst)

    # Pass 1: evaluate every prefilter gate per distinct instrument and
    # collect the ticker volumes that define the prefilter volume rank.
    # The ranking set is the full live Spot USDT universe with a usable
    # ticker — deliberately pre-allowlist, so a rank explains exclusions
    # the way the 2026-12-06 top-30 cut excluded XLM.
    evaluated = {}
    for inst_id in sorted(instrument_groups):
        rows = instrument_groups[inst_id]
        inst = rows[0] if rows else {}
        matches = ticker_groups.get(inst_id, [])
        tick = matches[0] if len(matches) == 1 else None
        gates = []
        format_ok = bool(SYMBOL_RE.fullmatch(inst_id))
        gates.append(GateResult(
            "symbol_format", format_ok, format_ok, None, COMPARISON_BOOL,
            "" if format_ok else "instrument id does not match <BASE>-USDT"))
        unique_ok = len(rows) == 1
        gates.append(GateResult(
            "instrument_unique", unique_ok, unique_ok, None, COMPARISON_BOOL,
            "" if unique_ok else "duplicate instrument records for instrument"))
        # The allowlist is consulted only for well-formed ids, exactly as
        # before: a malformed id never reaches the allowlist check and
        # never produces an allowlist rejection.
        if format_ok:
            decision = check_allowlist(inst_id, stage="universe")
            gates.append(GateResult(
                "allowlist", decision.allowed, decision.allowed, None, COMPARISON_BOOL,
                "" if decision.allowed else decision.reason))
            if not decision.allowed and rejections is not None:
                rejections.append(decision)
        else:
            gates.append(GateResult(
                "allowlist", None, None, None, COMPARISON_INFO,
                "allowlist not evaluated: instrument id is malformed"))
        ticker_ok = len(matches) == 1
        gates.append(GateResult(
            "ticker_unique", ticker_ok, ticker_ok, None, COMPARISON_BOOL,
            "" if ticker_ok else
            ("no ticker for instrument" if not matches else "duplicate tickers for instrument")))
        spot_ok = bool(
            isinstance(inst, dict)
            and inst.get("instType", "SPOT") == "SPOT"
            and inst.get("state") == "live"
            and inst.get("quoteCcy") == "USDT"
        )
        gates.append(GateResult(
            "spot_live_usdt", spot_ok, spot_ok, None, COMPARISON_BOOL,
            "" if spot_ok else "instrument is not a live Spot USDT instrument"))
        parsed = None
        parse_ok = False
        if tick is not None and isinstance(inst, dict):
            try:
                parsed = {
                    "bid": float(tick["bidPx"]),
                    "ask": float(tick["askPx"]),
                    "quote_volume": float(tick["volCcy24h"]),
                    "bid_size": float(tick["bidSz"]),
                    "ask_size": float(tick["askSz"]),
                    "ticker_ts": int(tick["ts"]),
                    "list_time": int(inst["listTime"]),
                }
                parse_ok = True
            except (KeyError, TypeError, ValueError, OverflowError):
                parsed = None
                parse_ok = False
        gates.append(GateResult(
            "ticker_parseable", parse_ok, parse_ok, None, COMPARISON_BOOL,
            "" if parse_ok else "ticker or listing fields are missing or not numeric"))
        values_ok = False
        if parse_ok:
            values = (parsed["bid"], parsed["ask"], parsed["quote_volume"],
                      parsed["bid_size"], parsed["ask_size"])
            values_ok = bool(
                all(math.isfinite(v) for v in values)
                and min(values) > 0
                and parsed["ask"] >= parsed["bid"]
                and parsed["list_time"] > 0
                and parsed["list_time"] <= now_ms
                and parsed["ticker_ts"] > 0
                and parsed["ticker_ts"] <= now_ms + MAX_TICKER_FUTURE_SKEW_MS
                and now_ms - parsed["ticker_ts"] <= max_ticker_age_ms
            )
        gates.append(GateResult(
            "ticker_values_valid", values_ok, values_ok, None, COMPARISON_BOOL,
            "" if values_ok else "ticker values are non-finite, non-positive, stale, or out of range"))
        spread = None
        spread_ok = False
        if values_ok:
            spread = ((parsed["ask"] - parsed["bid"]) / ((parsed["ask"] + parsed["bid"]) / 2)) * 100.0
            spread_ok = math.isfinite(spread)
        gates.append(GateResult(
            "spread_finite", spread_ok, spread_ok, None, COMPARISON_BOOL,
            "" if spread_ok else "spread cannot be computed as a finite value"))
        evaluated[inst_id] = {
            "gates": gates, "parsed": parsed, "spread": spread,
            "instrument_row": inst if isinstance(inst, dict) else None,
            "ticker_row": tick,
            # Rankable = every gate a candidate needs except the
            # allowlist: the rank describes the full market universe.
            "rankable": all(
                g.passed for g in gates
                if g.gate in {"symbol_format", "instrument_unique", "ticker_unique",
                              "spot_live_usdt", "ticker_parseable", "ticker_values_valid",
                              "spread_finite"}
            ),
        }

    ranked = sorted(
        (inst_id for inst_id, info in evaluated.items() if info["rankable"]),
        key=lambda i: (-evaluated[i]["parsed"]["quote_volume"], i),
    )
    ranks = {inst_id: position + 1 for position, inst_id in enumerate(ranked)}

    # Pass 2: record the prefilter rank gate and build the candidate list.
    # Inclusion requires exactly the old gates (all of symbol_format,
    # instrument_unique, allowlist, ticker_unique, spot_live_usdt,
    # ticker_parseable, ticker_values_valid, spread_finite).
    out = []
    for inst_id in sorted(evaluated):
        info = evaluated[inst_id]
        gates = info["gates"]
        rank = ranks.get(inst_id)
        # The prefilter rank is recorded as evidence, not as a candidacy
        # gate: in the allowlist era the applied top-30 cut happens
        # downstream, over the allowlisted candidate set (recorded by the
        # runtime as volume_rank_analysis). Marking the prefilter rank as
        # an eligibility gate here would silently narrow the allowlisted
        # universe — a strategy change, not a trace. The reason text still
        # states whether the rank passes the top-N limit, so the
        # 2026-12-06 XLM question ("would this symbol have survived the
        # top-30 cut over the full universe?") is answerable from the
        # trace alone.
        if rank is None:
            gates.append(GateResult(
                "volume_rank_prefilter", None, None,
                top_n, COMPARISON_INFO,
                "no prefilter rank: instrument has no usable ticker volume"))
        else:
            outcome = (
                f"prefilter volume rank {rank} passes top-{top_n}"
                if top_n is not None and rank <= top_n
                else f"prefilter volume rank {rank} exceeds top-{top_n}"
                if top_n is not None
                else f"prefilter volume rank {rank} (no top-N limit supplied)"
            )
            gates.append(GateResult(
                "volume_rank_prefilter", None, rank, top_n, COMPARISON_INFO, outcome))
        if trace is not None:
            trace.append({
                "instrument": inst_id, "stage": "prefilter", "gates": gates,
                "instrument_row": info["instrument_row"],
                "ticker_row": info["ticker_row"],
            })
        if all(g.passed for g in gates if g.comparison != COMPARISON_INFO):
            parsed = info["parsed"]
            age_days = (now_ms - parsed["list_time"]) // 86_400_000
            out.append(MarketCandidate(inst_id, parsed["quote_volume"], info["spread"],
                                       0.0, int(age_days), 0))
    return out


def is_valid_traded_candle(row) -> bool:
    """True when one confirmed candle row has finite positive OHLCV
    and a consistent range — i.e. it actually traded."""
    try:
        open_px, high, low, close, volume = (float(row[i]) for i in range(1, 6))
    except (ValueError, TypeError, IndexError, OverflowError):
        return False
    return (all(math.isfinite(v) and v > 0 for v in
                (open_px, high, low, close, volume))
            and high >= max(open_px, close, low)
            and low <= min(open_px, close, high))


def valid_traded_candle_count(candles: list[list[str]]) -> int:
    """Count confirmed candles with finite positive OHLCV suitable for analysis."""
    from .strategy import closed_candles
    return sum(1 for row in closed_candles(candles)
               if is_valid_traded_candle(row))


def signal_candle_traded(candles: list[list[str]]) -> bool:
    """True when the latest confirmed (signal) candle actually traded.

    C-07: valid_traded_candle_count alone cannot stop a buy signal on
    a zero-volume signal candle when enough earlier candles traded.
    The Bollinger+ADX runtime requires the signal candle itself to
    be a valid traded candle; the indicator formula is unchanged.
    """
    from .strategy import closed_candles
    rows = closed_candles(candles)
    return bool(rows) and is_valid_traded_candle(rows[-1])


def candle_range_volatility(candles: list[list[str]], window: int = 24) -> tuple[float, int]:
    """Mean true range as % of close over confirmed, traded candles."""
    from .strategy import closed_candles
    if isinstance(window, bool) or not isinstance(window, int) or window <= 0:
        raise ValueError("window must be a positive integer")
    valid = []
    previous_close = None
    for row in closed_candles(candles):
        try:
            high, low, close = float(row[2]), float(row[3]), float(row[4])
            volume = float(row[5])
            if not all(math.isfinite(v) for v in (high, low, close, volume)):
                continue
            if close <= 0 or low <= 0 or high < low or volume <= 0:
                continue
            true_range = high - low
            if previous_close is not None:
                true_range = max(true_range, abs(high - previous_close), abs(low - previous_close))
            valid.append((true_range / close) * 100.0)
            previous_close = close
        except (ValueError, TypeError, IndexError, OverflowError):
            continue
    selected = valid[-window:]
    return (sum(selected) / len(selected), len(selected)) if selected else (0.0, 0)
