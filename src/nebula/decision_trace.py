"""Full per-symbol decision trace for one read-only runtime cycle (M-01).

Why this module exists: the 2026-12-06 controlled cycle proved that the
runtime could analyse a symbol (XLM-USDT) and exclude it without recording
*which* gate excluded it. The state only kept the 27 eligible signals and
cycle counts, so the exclusion cause had to be reconstructed from public
data after the fact — and two candidate causes (top-30 ticker-volume rank
and runtime spread) could not be distinguished from the records.

A DecisionTrace closes that gap. For every instrument in the market feed
it records:

- the prefilter universe: ticker value, volume rank over all live Spot
  USDT instruments, and the top-30 outcome, including symbols that never
  reach analysis (the exact class of evidence that was missing for XLM);
- every gate result for every analysed symbol — all of them, not just the
  first failure — with the measured value, the threshold, and the
  comparison rule;
- the EMA20/50 detail (values at the last two closed candles) behind the
  signal, plus the raw ticker / instrument / candle rows the metrics were
  computed from, so the decision can be replayed deterministically;
- the commit SHA, the full runtime-policy configuration, the allowlist
  version and its hash, so the trace is tied to the exact code and
  configuration that produced it.

Reproduction contract
---------------------
``replay_decisions(trace)`` recomputes each symbol's eligible/blocked
decision from the stored gate values and the stored configuration only —
no re-fetch, no live data. ``verify_metrics(trace)`` recomputes the
metric values themselves (spread, volume, listing age, data points,
volatility, EMA) from the stored raw rows and compares them with the
stored gate values. A trace is reproducible when both checks report no
mismatch: the decision follows from the values, and the values follow
from the snapshot. The raw snapshot is what makes this stronger than the
2026-12-06 reconstruction, where the ticker volume and runtime spread
could not be recovered from any public source.

Storage: the trace is persisted by ``StateStore.store_decision_trace``
in the ``decision_traces`` / ``decision_trace_symbols`` tables (additive
migration; a legacy database without a trace reads back as "not
recorded", never as a decision). The runtime persists the trace
fail-closed: if the store fails, the cycle aborts without a
``runtime_cycle_completed`` event, so no cycle can claim a trace that
was never stored.
"""
from dataclasses import dataclass, field
import hashlib
import json
import math
import uuid


# Comparison rules understood by replay_decisions(). Every eligibility
# gate stores one of these; "info" marks a recorded value that is not an
# eligibility gate (for example the EMA signal, where hold is still
# eligible, and the prefilter volume rank, which is diagnostic in the
# allowlist era — the applied top-30 gate is volume_rank_analysis).
COMPARISON_GTE = ">="
COMPARISON_LTE = "<="
COMPARISON_RANGE = "range"
COMPARISON_BOOL = "bool"
COMPARISON_INFO = "info"


@dataclass(frozen=True)
class GateResult:
    """One evaluated gate: measured value, threshold, rule, outcome."""

    gate: str
    passed: bool | None  # None = informational, not an eligibility gate
    value: object = None
    threshold: object = None
    comparison: str = COMPARISON_INFO
    reason: str = ""

    def to_dict(self) -> dict:
        return {
            "gate": self.gate,
            "passed": self.passed,
            "value": self.value,
            "threshold": self.threshold,
            "comparison": self.comparison,
            "reason": self.reason,
        }

    @classmethod
    def from_dict(cls, raw: dict) -> "GateResult":
        return cls(
            gate=str(raw["gate"]),
            passed=raw.get("passed"),
            value=raw.get("value"),
            threshold=raw.get("threshold"),
            comparison=str(raw.get("comparison", COMPARISON_INFO)),
            reason=str(raw.get("reason", "")),
        )


def _recompute_gate(gate: GateResult) -> bool | None:
    """Re-evaluate one gate from its stored value and threshold."""
    if gate.comparison == COMPARISON_INFO or gate.passed is None:
        return None
    if gate.comparison == COMPARISON_GTE:
        return gate.value is not None and gate.threshold is not None and gate.value >= gate.threshold
    if gate.comparison == COMPARISON_LTE:
        return gate.value is not None and gate.threshold is not None and gate.value <= gate.threshold
    if gate.comparison == COMPARISON_RANGE:
        return (
            gate.value is not None
            and isinstance(gate.threshold, (list, tuple))
            and len(gate.threshold) == 2
            and gate.threshold[0] <= gate.value <= gate.threshold[1]
        )
    if gate.comparison == COMPARISON_BOOL:
        return gate.value is True
    return False


@dataclass
class SymbolTrace:
    """The complete decision record for one instrument in one cycle."""

    instrument: str
    stage: str  # prefilter | universe | analysis | ranked
    decision: str  # eligible | blocked
    reasons: list[str] = field(default_factory=list)
    gates: list[GateResult] = field(default_factory=list)
    # Raw snapshot rows the metrics were computed from (None when the
    # symbol never reached that stage). Stored so replay needs no re-fetch.
    instrument_row: dict | None = None
    ticker_row: dict | None = None
    candles: list | None = None
    candles_sha256: str | None = None

    def to_dict(self) -> dict:
        return {
            "instrument": self.instrument,
            "stage": self.stage,
            "decision": self.decision,
            "reasons": list(self.reasons),
            "gates": [g.to_dict() for g in self.gates],
            "instrument_row": self.instrument_row,
            "ticker_row": self.ticker_row,
            "candles": self.candles,
            "candles_sha256": self.candles_sha256,
        }

    @classmethod
    def from_dict(cls, raw: dict) -> "SymbolTrace":
        return cls(
            instrument=str(raw["instrument"]),
            stage=str(raw["stage"]),
            decision=str(raw["decision"]),
            reasons=list(raw.get("reasons") or []),
            gates=[GateResult.from_dict(g) for g in raw.get("gates") or []],
            instrument_row=raw.get("instrument_row"),
            ticker_row=raw.get("ticker_row"),
            candles=raw.get("candles"),
            candles_sha256=raw.get("candles_sha256"),
        )

    def gate(self, name: str) -> GateResult | None:
        for item in self.gates:
            if item.gate == name:
                return item
        return None


@dataclass
class DecisionTrace:
    """One cycle's full decision trace, including its provenance."""

    cycle_id: str
    candle_ts: int
    bar: str
    source_sha: str
    now_ms: int
    config: dict
    allowlist_version: str
    allowlist_sha256: str
    symbols: list[SymbolTrace] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "cycle_id": self.cycle_id,
            "candle_ts": self.candle_ts,
            "bar": self.bar,
            "source_sha": self.source_sha,
            "now_ms": self.now_ms,
            "config": self.config,
            "allowlist_version": self.allowlist_version,
            "allowlist_sha256": self.allowlist_sha256,
            "symbols": [s.to_dict() for s in self.symbols],
        }

    @classmethod
    def from_dict(cls, raw: dict) -> "DecisionTrace":
        return cls(
            cycle_id=str(raw["cycle_id"]),
            candle_ts=int(raw["candle_ts"]),
            bar=str(raw["bar"]),
            source_sha=str(raw["source_sha"]),
            now_ms=int(raw["now_ms"]),
            config=dict(raw.get("config") or {}),
            allowlist_version=str(raw.get("allowlist_version", "")),
            allowlist_sha256=str(raw.get("allowlist_sha256", "")),
            symbols=[SymbolTrace.from_dict(s) for s in raw.get("symbols") or []],
        )

    def symbol(self, instrument: str) -> SymbolTrace | None:
        for item in self.symbols:
            if item.instrument == instrument:
                return item
        return None

    def summary(self) -> dict:
        blocked = [s for s in self.symbols if s.decision == "blocked"]
        eligible = [s for s in self.symbols if s.decision == "eligible"]
        return {
            "cycle_id": self.cycle_id,
            "candle_ts": self.candle_ts,
            "bar": self.bar,
            "source_sha": self.source_sha,
            "allowlist_version": self.allowlist_version,
            "allowlist_sha256": self.allowlist_sha256,
            "prefilter_count": len(self.symbols),
            "eligible_count": len(eligible),
            "blocked_count": len(blocked),
            "symbols": [
                {
                    "instrument": s.instrument,
                    "stage": s.stage,
                    "decision": s.decision,
                    "reasons": list(s.reasons),
                }
                for s in self.symbols
            ],
        }


def new_cycle_id() -> str:
    return str(uuid.uuid4())


def allowlist_sha256() -> str:
    """Pin the allowlist set: changing the set without a version bump fails a trace comparison."""
    from .allowlist import DEMO_ALLOWLISTED_INSTRUMENTS

    payload = "\n".join(sorted(DEMO_ALLOWLISTED_INSTRUMENTS)).encode()
    return hashlib.sha256(payload).hexdigest()


def policy_config(policy) -> dict:
    """Serialize a RuntimePolicy so the trace pins the exact configuration."""
    entry_plan = policy.entry_plan_policy
    return {
        "bar": policy.bar,
        "candle_limit": policy.candle_limit,
        "max_symbols_to_analyze": policy.max_symbols_to_analyze,
        "min_quote_volume": policy.min_quote_volume,
        "max_spread_pct": policy.max_spread_pct,
        "min_volatility_pct": policy.min_volatility_pct,
        "max_volatility_pct": policy.max_volatility_pct,
        "min_listing_age_days": policy.min_listing_age_days,
        "min_data_points": policy.min_data_points,
        "fast_ema": policy.fast_ema,
        "slow_ema": policy.slow_ema,
        "max_candle_age_intervals": policy.max_candle_age_intervals,
        "max_ticker_age_ms": policy.max_ticker_age_ms,
        "entry_plan_policy": None if entry_plan is None else str(entry_plan),
    }


def candles_sha256(candles) -> str:
    payload = json.dumps(candles, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(payload).hexdigest()


def replay_decisions(trace: DecisionTrace) -> dict:
    """Recompute every symbol's decision from stored gates + config.

    Returns {"mismatches": [...], "checked": n}. A mismatch means the
    stored decision does not follow from the stored gate values — the
    trace is internally inconsistent and must not be trusted.
    """
    mismatches = []
    for symbol in trace.symbols:
        applicable = [g for g in symbol.gates if g.comparison != COMPARISON_INFO]
        if not applicable:
            replayed = "blocked"
            detail = "no eligibility gates recorded"
        else:
            failed = [g for g in applicable if _recompute_gate(g) is not True]
            replayed = "blocked" if failed else "eligible"
            detail = "; ".join(g.reason for g in failed if g.reason) or ""
        if replayed != symbol.decision:
            mismatches.append({
                "instrument": symbol.instrument,
                "stored": symbol.decision,
                "replayed": replayed,
                "stage": symbol.stage,
                "detail": detail,
            })
        elif replayed == "eligible" and symbol.stage != "ranked":
            mismatches.append({
                "instrument": symbol.instrument,
                "stored": symbol.decision,
                "replayed": replayed,
                "stage": symbol.stage,
                "detail": "eligible decision without ranked stage",
            })
    return {"mismatches": mismatches, "checked": len(trace.symbols)}


def verify_metrics(trace: DecisionTrace) -> dict:
    """Recompute metric values from the stored raw snapshot rows.

    Compares each stored gate value against the value recomputed from
    the raw ticker / instrument / candle rows kept in the trace. Returns
    {"mismatches": [...], "checked": n}. A mismatch means the stored
    value does not follow from the snapshot — the trace cannot be
    reproduced from its own data.
    """
    from .scanner import candle_range_volatility, valid_traded_candle_count
    from .strategy import closed_candles, ema

    mismatches = []

    def close_enough(stored, recomputed) -> bool:
        if stored is None or recomputed is None:
            return stored == recomputed
        if isinstance(stored, bool) or isinstance(recomputed, bool):
            return stored == recomputed
        try:
            return math.isclose(float(stored), float(recomputed), rel_tol=0, abs_tol=1e-9)
        except (TypeError, ValueError):
            return stored == recomputed

    for symbol in trace.symbols:
        ticker = symbol.ticker_row or {}
        instrument = symbol.instrument_row or {}
        spread_gate = symbol.gate("spread")
        if spread_gate is not None and ticker.get("bidPx") not in (None, "") and ticker.get("askPx") not in (None, ""):
            bid, ask = float(ticker["bidPx"]), float(ticker["askPx"])
            recomputed = ((ask - bid) / ((ask + bid) / 2)) * 100.0
            if not close_enough(spread_gate.value, recomputed):
                mismatches.append({"instrument": symbol.instrument, "gate": "spread",
                                   "stored": spread_gate.value, "recomputed": recomputed})
        volume_gate = symbol.gate("quote_volume")
        if volume_gate is not None and ticker.get("volCcy24h") not in (None, ""):
            if not close_enough(volume_gate.value, float(ticker["volCcy24h"])):
                mismatches.append({"instrument": symbol.instrument, "gate": "quote_volume",
                                   "stored": volume_gate.value,
                                   "recomputed": float(ticker["volCcy24h"])})
        age_gate = symbol.gate("listing_age")
        if age_gate is not None and instrument.get("listTime") not in (None, ""):
            recomputed = (trace.now_ms - int(instrument["listTime"])) // 86_400_000
            if age_gate.value != recomputed:
                mismatches.append({"instrument": symbol.instrument, "gate": "listing_age",
                                   "stored": age_gate.value, "recomputed": recomputed})
        if symbol.candles:
            try:
                rows = closed_candles(symbol.candles)
            except ValueError:
                rows = []
            points_gate = symbol.gate("data_points")
            if points_gate is not None:
                recomputed = valid_traded_candle_count(symbol.candles)
                if points_gate.value != recomputed:
                    mismatches.append({"instrument": symbol.instrument, "gate": "data_points",
                                       "stored": points_gate.value, "recomputed": recomputed})
            vol_gate = symbol.gate("volatility")
            if vol_gate is not None:
                recomputed, _ = candle_range_volatility(symbol.candles, window=24)
                if not close_enough(vol_gate.value, recomputed):
                    mismatches.append({"instrument": symbol.instrument, "gate": "volatility",
                                       "stored": vol_gate.value, "recomputed": recomputed})
            ema_gate = symbol.gate("ema_signal")
            if ema_gate is not None and isinstance(ema_gate.value, dict):
                closes = [float(row[4]) for row in rows]
                slow = trace.config.get("slow_ema", 50)
                fast = trace.config.get("fast_ema", 20)
                if len(closes) >= slow + 1:
                    fast_ema, slow_ema = ema(closes, fast), ema(closes, slow)
                    expected = {
                        "fast_last": fast_ema[-1], "slow_last": slow_ema[-1],
                        "fast_prev": fast_ema[-2], "slow_prev": slow_ema[-2],
                    }
                    for key, want in expected.items():
                        if not close_enough(ema_gate.value.get(key), want):
                            mismatches.append({"instrument": symbol.instrument,
                                               "gate": f"ema_signal.{key}",
                                               "stored": ema_gate.value.get(key),
                                               "recomputed": want})
                elif ema_gate.value.get("action") not in (None, "hold"):
                    mismatches.append({"instrument": symbol.instrument,
                                       "gate": "ema_signal.action",
                                       "stored": ema_gate.value.get("action"),
                                       "recomputed": "hold"})
    checked_total = sum(
        1 for s in trace.symbols for g in s.gates
        if g.gate in {"spread", "quote_volume", "listing_age", "data_points", "volatility", "ema_signal"}
    )
    return {"mismatches": mismatches, "checked": checked_total}
