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

``replay_pipeline`` goes one step further (F-01): it re-runs the actual
pipeline — ``build_candidates``, the candle stage, ``rank_candidates``
and ``trend_signal_detail`` — from the raw feed stored in the trace
header, and ``compare_decisions`` diffs the replayed trace against the
stored one. ``verify_trace_integrity`` is the single choke point that
combines the replay, the metric verification (including the candle
SHA-256 check, F-02, and the full EMA action/reason/candle-timestamp
recompute, F-03), the per-stage required-gate contract (F-04/F-09) and
the source-SHA validity check (F-06). Any mandatory check that cannot
run — a missing raw snapshot, missing candles for an analysed symbol, an
unparseable configuration — makes the result NOT_REPRODUCIBLE, never
a silent PASS. The older ``replay_decisions`` remains as an internal
consistency check, but it is no longer the claim of independent
reproduction.

Two different volume ranks (F-08)
----------------------------------
Do not confuse them; they answer different questions over different
universes:

- ``volume_rank_prefilter`` — the ticker-volume rank of a symbol over
  the FULL live Spot USDT market universe, computed BEFORE the
  allowlist is applied. It is informational only: it answers "would
  this symbol have survived the historical top-30 cut over the full
  universe?" (the 2026-12-06 XLM question). It never changes candidacy.
- ``volume_rank_analysis`` — the volume rank of a candidate over the
  ALLOWLISTED candidate set, computed AFTER the prefilter, and the one
  the applied top-N cut (``max_symbols_to_analyze``) actually enforces.
  A symbol beyond this cut is recorded blocked at the "universe" stage.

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
import re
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
    # Raw market feed exactly as the runtime received it (F-01): the
    # full instrument and ticker lists, frozen at cycle time so the
    # pipeline can be re-run from the trace alone, with no re-fetch.
    # A trace without them cannot be replayed and is NOT_REPRODUCIBLE.
    raw_instruments: list = field(default_factory=list)
    raw_tickers: list = field(default_factory=list)
    # Evidence status (F-06): "evidence" only when source_sha is a valid
    # 40-hex commit SHA; anything else is recorded as
    # "not_evidence:invalid_source_sha" and must never be presented as
    # proof of a cycle. The runtime marks, never guesses.
    evidence_status: str = ""

    @property
    def raw_candles(self) -> dict:
        """Stored candles per instrument (the replay's candle input)."""
        return {
            s.instrument: s.candles
            for s in self.symbols
            if s.candles is not None
        }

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
            "raw_instruments": list(self.raw_instruments),
            "raw_tickers": list(self.raw_tickers),
            "evidence_status": self.evidence_status,
        }

    @classmethod
    def from_dict(cls, raw: dict) -> "DecisionTrace":
        evidence = str(raw.get("evidence_status") or "")
        if not evidence and raw.get("source_sha") is not None:
            evidence = (
                "evidence"
                if is_valid_source_sha(str(raw["source_sha"]))
                else "not_evidence:invalid_source_sha"
            )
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
            raw_instruments=list(raw.get("raw_instruments") or []),
            raw_tickers=list(raw.get("raw_tickers") or []),
            evidence_status=evidence,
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
            "evidence_status": self.evidence_status,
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


_SHA_RE = re.compile(r"^[0-9a-f]{40}$")


def is_valid_source_sha(sha) -> bool:
    """True only for a full 40-hex commit SHA (F-06).

    "unknown", short SHAs, and anything else are not evidence-grade:
    a trace carrying one must be marked not_evidence, never presented
    as proof of a cycle.
    """
    return isinstance(sha, str) and bool(_SHA_RE.fullmatch(sha))


def finalize_symbol(symbol: SymbolTrace) -> None:
    """Set the final decision from the recorded gates (the replay rule).

    Eligible only when the symbol reached the ranked stage and every
    eligibility gate passed; anything else is blocked, with the failed
    gates' reasons listed. This is the same rule replay_decisions()
    applies, so a stored trace that replays cleanly is one whose
    decisions follow from its own gate values. The runtime delegates
    to this function so the two cannot drift apart.
    """
    failed = [g for g in symbol.gates
              if g.comparison != COMPARISON_INFO and g.passed is not True]
    symbol.reasons = [g.reason for g in failed if g.reason]
    symbol.decision = (
        "eligible" if symbol.stage == "ranked" and not failed else "blocked"
    )


def _close_enough(stored, recomputed) -> bool:
    if stored is None or recomputed is None:
        return stored == recomputed
    if isinstance(stored, bool) or isinstance(recomputed, bool):
        return stored == recomputed
    try:
        return math.isclose(float(stored), float(recomputed), rel_tol=0, abs_tol=1e-9)
    except (TypeError, ValueError):
        return stored == recomputed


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

    F-02: the candle snapshot itself is verified — ``candles_sha256``
    is recomputed over the stored candles and must match the recorded
    hash. An empty, missing, or hash-mismatched snapshot is a mismatch,
    never a silent skip.
    F-03: the EMA signal is recomputed end-to-end with
    ``trend_signal_detail`` from the raw candles, and the WHOLE result
    is compared — action, reason, candle timestamp, and all four EMA
    values. Flipping the action (for example hold -> buy) while leaving
    the EMA values untouched is caught, because the action is part of
    the comparison.
    """
    from .scanner import candle_range_volatility, valid_traded_candle_count
    from .strategy import closed_candles, trend_signal_detail

    mismatches = []
    checked = 0

    def check(instrument, gate, stored, recomputed) -> None:
        nonlocal checked
        checked += 1
        if not _close_enough(stored, recomputed):
            mismatches.append({"instrument": instrument, "gate": gate,
                               "stored": stored, "recomputed": recomputed})

    for symbol in trace.symbols:
        ticker = symbol.ticker_row or {}
        instrument = symbol.instrument_row or {}
        spread_gate = symbol.gate("spread")
        if spread_gate is not None and ticker.get("bidPx") not in (None, "") and ticker.get("askPx") not in (None, ""):
            bid, ask = float(ticker["bidPx"]), float(ticker["askPx"])
            recomputed = ((ask - bid) / ((ask + bid) / 2)) * 100.0
            check(symbol.instrument, "spread", spread_gate.value, recomputed)
        volume_gate = symbol.gate("quote_volume")
        if volume_gate is not None and ticker.get("volCcy24h") not in (None, ""):
            check(symbol.instrument, "quote_volume", volume_gate.value,
                  float(ticker["volCcy24h"]))
        age_gate = symbol.gate("listing_age")
        if age_gate is not None and instrument.get("listTime") not in (None, ""):
            recomputed = (trace.now_ms - int(instrument["listTime"])) // 86_400_000
            check(symbol.instrument, "listing_age", age_gate.value, recomputed)
        # F-02: verify the candle snapshot hash before trusting any
        # metric derived from the candles.
        vol_available = symbol.gate("volatility_available")
        if symbol.candles is not None:
            checked += 1
            if not symbol.candles:
                mismatches.append({"instrument": symbol.instrument,
                                   "gate": "candles_sha256",
                                   "stored": symbol.candles_sha256,
                                   "recomputed": None,
                                   "detail": "empty candle snapshot"})
            elif symbol.candles_sha256 is None:
                mismatches.append({"instrument": symbol.instrument,
                                   "gate": "candles_sha256",
                                   "stored": None,
                                   "recomputed": candles_sha256(symbol.candles),
                                   "detail": "candles stored without a hash"})
            elif candles_sha256(symbol.candles) != symbol.candles_sha256:
                mismatches.append({"instrument": symbol.instrument,
                                   "gate": "candles_sha256",
                                   "stored": symbol.candles_sha256,
                                   "recomputed": candles_sha256(symbol.candles),
                                   "detail": "candle snapshot hash mismatch"})
        elif symbol.candles_sha256 is not None:
            checked += 1
            mismatches.append({"instrument": symbol.instrument,
                               "gate": "candles_sha256",
                               "stored": symbol.candles_sha256,
                               "recomputed": None,
                               "detail": "candle hash recorded without candles"})
        elif vol_available is not None and vol_available.passed is True:
            # The symbol passed the volatility gate, so the runtime
            # enriched it from candles — but none are stored.
            checked += 1
            mismatches.append({"instrument": symbol.instrument,
                               "gate": "candles_sha256",
                               "stored": None, "recomputed": None,
                               "detail": "candles unavailable for an enriched symbol"})
        if symbol.candles:
            # A tampered candle row can break OHLC validation, so the
            # candle-derived checks run only when the rows validate.
            # A validation failure is recorded as a mismatch (the
            # snapshot cannot be reproduced), never raised: a verifier
            # must not crash on the trace it is checking.
            try:
                rows = closed_candles(symbol.candles)
            except ValueError as exc:
                checked += 1
                mismatches.append({"instrument": symbol.instrument,
                                   "gate": "candles_valid",
                                   "stored": symbol.candles_sha256,
                                   "recomputed": None,
                                   "detail": f"stored candles fail validation: {exc}"})
                rows = None
            if rows is not None:
                points_gate = symbol.gate("data_points")
                if points_gate is not None:
                    check(symbol.instrument, "data_points", points_gate.value,
                          valid_traded_candle_count(symbol.candles))
                vol_gate = symbol.gate("volatility")
                if vol_gate is not None:
                    recomputed, _ = candle_range_volatility(symbol.candles, window=24)
                    check(symbol.instrument, "volatility", vol_gate.value, recomputed)
                # F-03: recompute the whole EMA signal from the raw candles
                # and compare action, reason, candle timestamp, and all four
                # EMA values — not the EMA values alone.
                ema_gate = symbol.gate("ema_signal")
                if ema_gate is not None:
                    fast = trace.config.get("fast_ema", 20)
                    slow = trace.config.get("slow_ema", 50)
                    try:
                        detail = trend_signal_detail(symbol.candles, fast, slow)
                    except (ValueError, TypeError) as exc:
                        checked += 1
                        mismatches.append({"instrument": symbol.instrument,
                                           "gate": "ema_signal",
                                           "stored": ema_gate.value, "recomputed": None,
                                           "detail": f"EMA recompute failed: {exc}"})
                    else:
                        stored_value = (
                            ema_gate.value if isinstance(ema_gate.value, dict) else {}
                        )
                        for key, recomputed in (
                            ("action", detail.action),
                            ("reason", detail.reason),
                            ("candle_ts", detail.candle_ts),
                            ("fast_last", detail.ema_fast_last),
                            ("slow_last", detail.ema_slow_last),
                            ("fast_prev", detail.ema_fast_prev),
                            ("slow_prev", detail.ema_slow_prev),
                        ):
                            check(symbol.instrument, f"ema_signal.{key}",
                                  stored_value.get(key), recomputed)
        elif symbol.gate("ema_signal") is not None:
            checked += 1
            mismatches.append({"instrument": symbol.instrument,
                               "gate": "ema_signal",
                               "stored": symbol.gate("ema_signal").value,
                               "recomputed": None,
                               "detail": "EMA signal recorded without stored candles"})
    return {"mismatches": mismatches, "checked": checked}


# ---------------------------------------------------------------------------
# F-04 / F-09: required-gate contract per stage
# ---------------------------------------------------------------------------
# For every symbol the trace claims a stage for, the gates that stage
# evaluates MUST be recorded. Three states are kept strictly apart:
#   evaluated     — the gate is recorded with a pass/fail outcome;
#   not evaluated — the symbol never reached the stage that runs the
#       gate, so its absence is expected and must NEVER be read as a
#       pass (a gate that never ran cannot have passed);
#   unavailable   — the gate was required but its data is absent, so
#       the decision cannot be reproduced (a mismatch, never a pass).
# A trace that drops a required gate fails this check instead of
# replaying "clean": the replay comparison alone cannot catch a gate
# that both the writer and the reader forgot.

_PREFILTER_GATES = {
    "symbol_format", "instrument_unique", "allowlist", "ticker_unique",
    "spot_live_usdt", "ticker_parseable", "ticker_values_valid",
    "spread_finite", "volume_rank_prefilter",
}
_UNIVERSE_GATES = _PREFILTER_GATES | {"volume_rank_analysis"}
_ANALYSIS_GATES = _UNIVERSE_GATES | {
    "quote_volume", "spread", "listing_age", "candle_fetch",
    "closed_candles", "candle_fresh", "data_points",
    "volatility_available", "candle_stage_error",
}
_RANKED_GATES = _ANALYSIS_GATES | {
    "duplicate_candidate", "candidate_well_formed", "volatility",
    "ema_signal", "signal_computed",
}
_STAGE_GATES = {
    "prefilter": _PREFILTER_GATES,
    "universe": _UNIVERSE_GATES,
    "analysis": _ANALYSIS_GATES,
    "ranked": _RANKED_GATES,
}


def check_gate_completeness(trace: DecisionTrace) -> list[dict]:
    """Verify every symbol carries the gates its stage requires.

    Returns a list of mismatches (empty when complete). A missing
    required gate, a gate recorded for a stage that never runs it, a
    duplicated gate record, or an allowlist gate whose evaluated /
    not-evaluated state contradicts the symbol format are all
    mismatches. Conditional paths follow the runtime exactly: a symbol
    cut by the top-N records ``volume_rank_analysis`` and no candle
    gates; a symbol that failed the candle stage early records no
    later candle gates; a symbol whose candle stage raised records
    ``candle_stage_error`` and the replay — not this structural check
    — verifies its exact gate set.
    """
    mismatches = []
    for symbol in trace.symbols:
        names = [g.gate for g in symbol.gates]
        present = set(names)
        if len(names) != len(present):
            dupes = sorted({n for n in names if names.count(n) > 1})
            mismatches.append({
                "instrument": symbol.instrument, "kind": "duplicate_gate",
                "gate": ",".join(dupes), "stage": symbol.stage,
                "detail": "gate recorded more than once for one symbol",
            })
        allowed = _STAGE_GATES.get(symbol.stage)
        if allowed is None:
            mismatches.append({
                "instrument": symbol.instrument, "kind": "unknown_stage",
                "gate": None, "stage": symbol.stage,
                "detail": f"unknown trace stage {symbol.stage!r}",
            })
            continue
        for name in sorted(present - allowed):
            mismatches.append({
                "instrument": symbol.instrument, "kind": "unexpected_gate",
                "gate": name, "stage": symbol.stage,
                "detail": f"gate {name} is not evaluated at stage {symbol.stage}",
            })
        required = set(_PREFILTER_GATES)
        if symbol.stage in ("universe", "analysis", "ranked"):
            if symbol.stage == "universe":
                required.add("volume_rank_analysis")
            else:
                # A symbol that passed the top-N cut never records the
                # cut gate: its absence is "not evaluated", not a gap.
                if "volume_rank_analysis" in present:
                    mismatches.append({
                        "instrument": symbol.instrument,
                        "kind": "unexpected_gate",
                        "gate": "volume_rank_analysis", "stage": symbol.stage,
                        "detail": "cut gate recorded for a symbol that passed the cut",
                    })
        if symbol.stage in ("analysis", "ranked"):
            required |= {"quote_volume", "spread", "listing_age"}
            if "candle_stage_error" not in present:
                required |= {"candle_fetch", "closed_candles", "candle_fresh"}
                fresh = symbol.gate("candle_fresh")
                if fresh is not None and fresh.passed is True:
                    required.add("data_points")
                    points = symbol.gate("data_points")
                    if points is not None and points.passed is True:
                        required.add("volatility_available")
        if symbol.stage == "ranked":
            required |= {"duplicate_candidate", "candidate_well_formed",
                         "volatility"}
            if "signal_computed" not in present:
                required.add("ema_signal")
            computed = symbol.gate("signal_computed")
            if computed is not None and computed.passed is not False:
                mismatches.append({
                    "instrument": symbol.instrument,
                    "kind": "unexpected_gate_value",
                    "gate": "signal_computed", "stage": symbol.stage,
                    "detail": "signal_computed is only ever recorded on failure",
                })
        for name in sorted(required - present):
            mismatches.append({
                "instrument": symbol.instrument,
                "kind": "missing_required_gate",
                "gate": name, "stage": symbol.stage,
                "detail": f"required gate {name} not recorded for stage {symbol.stage}; "
                          "a gate that was not recorded must not be read as passed",
            })
        # The allowlist gate must be evaluated exactly when the
        # instrument id is well-formed; for a malformed id it is
        # recorded as informational ("not evaluated").
        allowlist_gate = symbol.gate("allowlist")
        format_gate = symbol.gate("symbol_format")
        if allowlist_gate is None:
            mismatches.append({
                "instrument": symbol.instrument,
                "kind": "missing_required_gate",
                "gate": "allowlist", "stage": symbol.stage,
                "detail": "allowlist gate missing",
            })
        elif format_gate is not None and format_gate.passed is True \
                and allowlist_gate.passed is None:
            mismatches.append({
                "instrument": symbol.instrument,
                "kind": "gate_not_evaluated",
                "gate": "allowlist", "stage": symbol.stage,
                "detail": "allowlist not evaluated for a well-formed instrument id",
            })
        elif format_gate is not None and format_gate.passed is False \
                and allowlist_gate.passed is not None:
            mismatches.append({
                "instrument": symbol.instrument,
                "kind": "unexpected_gate_value",
                "gate": "allowlist", "stage": symbol.stage,
                "detail": "allowlist evaluated for a malformed instrument id",
            })
    return mismatches


# ---------------------------------------------------------------------------
# F-01: replay the actual pipeline from the stored raw snapshot
# ---------------------------------------------------------------------------

def _policy_from_config(config: dict):
    """Rebuild the RuntimePolicy a trace's config dict pins.

    ``entry_plan_policy`` is stored as a string and is not needed by
    the replay (no entry planning happens here), so it is always None.
    Every other field is required: a config missing a field cannot be
    replayed faithfully, and the RuntimePolicy validation rejects a
    tampered config instead of silently defaulting it.
    """
    from .runtime import RuntimePolicy

    fields = {
        "bar", "candle_limit", "max_symbols_to_analyze", "min_quote_volume",
        "max_spread_pct", "min_volatility_pct", "max_volatility_pct",
        "min_listing_age_days", "min_data_points", "fast_ema", "slow_ema",
        "max_candle_age_intervals", "max_ticker_age_ms",
    }
    if not isinstance(config, dict):
        raise ValueError("trace config must be a dict")
    missing = sorted(fields - set(config))
    if missing:
        raise ValueError(f"trace config is missing fields: {', '.join(missing)}")
    kwargs = {key: config[key] for key in fields}
    return RuntimePolicy(entry_plan_policy=None, **kwargs)


def replay_pipeline(*, instruments, tickers, candles, policy, now_ms,
                    source_sha) -> dict:
    """Re-run the ACTUAL pipeline from a stored raw snapshot (F-01).

    Runs ``build_candidates``, the candle stage, ``rank_candidates``
    and ``trend_signal_detail`` — the same functions the runtime ran —
    over the raw instrument / ticker / candle rows, with no client and
    no state. Returns {"trace": DecisionTrace | None,
    "not_reproducible": [...], "checked": {"symbols": n}}.

    Anything the replay cannot run is reported in
    "not_reproducible" instead of being silently skipped: a missing
    candle set for an analysed symbol, an invalid configuration, or a
    prefilter failure. A replay that cannot run is NOT_REPRODUCIBLE,
    never a clean PASS. The older ``replay_decisions`` only re-checks
    stored gate values against stored thresholds; this function
    recomputes the gates themselves from the raw rows.
    """
    from .allowlist import ALLOWLIST_VERSION
    from .runtime import ReadOnlyRuntime
    from .scanner import (
        build_candidates, candle_range_volatility, rank_candidates,
        valid_traded_candle_count,
    )
    from .strategy import Signal, closed_candles, trend_signal_detail

    not_reproducible: list[str] = []
    try:
        policy = _policy_from_config(policy) if isinstance(policy, dict) else policy
        interval = ReadOnlyRuntime.BAR_MS[policy.bar]
    except (ValueError, TypeError, KeyError) as exc:
        return {"trace": None,
                "not_reproducible": [f"invalid config: {exc}"],
                "checked": {"symbols": 0}}

    traces: dict[str, SymbolTrace] = {}

    def trace_symbol(instrument: str) -> SymbolTrace:
        symbol = traces.get(instrument)
        if symbol is None:
            symbol = SymbolTrace(instrument=instrument, stage="prefilter",
                                 decision="blocked")
            traces[instrument] = symbol
        return symbol

    def merge_gates(symbol: SymbolTrace, gates: list[GateResult]) -> None:
        seen = {g.gate for g in symbol.gates}
        for gate in gates:
            if gate.gate not in seen:
                symbol.gates.append(gate)
                seen.add(gate.gate)

    # Prefilter: the actual build_candidates, over the stored feed.
    prefilter_records: list[dict] = []
    try:
        raw_candidates = build_candidates(
            instruments, tickers, now_ms=now_ms,
            max_ticker_age_ms=policy.max_ticker_age_ms,
            rejections=[], trace=prefilter_records,
            top_n=policy.max_symbols_to_analyze)
    except (ValueError, TypeError) as exc:
        return {"trace": None,
                "not_reproducible": [f"prefilter replay failed: {exc}"],
                "checked": {"symbols": 0}}
    for record in prefilter_records:
        symbol = trace_symbol(record["instrument"])
        symbol.instrument_row = record.get("instrument_row")
        symbol.ticker_row = record.get("ticker_row")
        merge_gates(symbol, record["gates"])

    # Top-N cut, exactly as the runtime applies it.
    raw_candidates.sort(key=lambda x: (x.quote_volume, -x.spread_pct),
                        reverse=True)
    for position, candidate in enumerate(raw_candidates):
        symbol = trace_symbol(candidate.inst_id)
        if position < policy.max_symbols_to_analyze:
            symbol.stage = "analysis"
        else:
            merge_gates(symbol, [GateResult(
                "volume_rank_analysis", False, position + 1,
                policy.max_symbols_to_analyze, COMPARISON_LTE,
                f"candidate volume rank {position + 1} exceeds "
                f"top-{policy.max_symbols_to_analyze}")])
            symbol.stage = "universe"

    # Candle stage, from the stored candles — no client call.
    enriched = []
    candles_by_id: dict[str, list] = {}
    for candidate in raw_candidates[:policy.max_symbols_to_analyze]:
        symbol = trace_symbol(candidate.inst_id)
        merge_gates(symbol, [
            GateResult(
                "quote_volume",
                candidate.quote_volume >= policy.min_quote_volume,
                candidate.quote_volume, policy.min_quote_volume,
                COMPARISON_GTE,
                "" if candidate.quote_volume >= policy.min_quote_volume
                else f"quote_volume {candidate.quote_volume} below minimum "
                     f"{policy.min_quote_volume}"),
            GateResult(
                "spread", 0 <= candidate.spread_pct <= policy.max_spread_pct,
                candidate.spread_pct, [0.0, policy.max_spread_pct],
                COMPARISON_RANGE,
                "" if 0 <= candidate.spread_pct <= policy.max_spread_pct
                else f"spread_pct {candidate.spread_pct} outside "
                     f"[0, {policy.max_spread_pct}]"),
            GateResult(
                "listing_age",
                candidate.listing_age_days >= policy.min_listing_age_days,
                candidate.listing_age_days, policy.min_listing_age_days,
                COMPARISON_GTE,
                "" if candidate.listing_age_days >= policy.min_listing_age_days
                else f"listing_age_days {candidate.listing_age_days} below "
                     f"minimum {policy.min_listing_age_days}"),
        ])
        if candidate.inst_id not in candles or candles[candidate.inst_id] is None:
            # The runtime evaluated this symbol's candle gates from
            # candles it fetched; without them the replay cannot run.
            not_reproducible.append(
                f"candles unavailable for {candidate.inst_id}")
            continue
        fetched = candles[candidate.inst_id]
        try:
            if not isinstance(fetched, list):
                raise ValueError("invalid candle response")
            merge_gates(symbol, [GateResult(
                "candle_fetch", True, True, None, COMPARISON_BOOL, "")])
            # Stored as soon as the fetch succeeds, exactly as the
            # runtime stores them, so a later failure is itself
            # reproducible from the same snapshot.
            symbol.candles = fetched
            symbol.candles_sha256 = candles_sha256(fetched)
            closed = closed_candles(fetched)
            merge_gates(symbol, [GateResult(
                "closed_candles", None, len(closed), None, COMPARISON_INFO,
                f"{len(closed)} confirmed candles")])
            if not closed:
                merge_gates(symbol, [GateResult(
                    "candle_fresh", False, None,
                    interval * policy.max_candle_age_intervals,
                    COMPARISON_LTE, "no confirmed candles")])
                continue
            last_ts = int(closed[-1][0])
            age_ms = now_ms - last_ts
            fresh = 0 <= age_ms <= interval * policy.max_candle_age_intervals
            merge_gates(symbol, [GateResult(
                "candle_fresh", fresh, age_ms,
                interval * policy.max_candle_age_intervals, COMPARISON_LTE,
                "" if fresh
                else f"last closed candle is {age_ms}ms old, limit "
                     f"{interval * policy.max_candle_age_intervals}ms")])
            if not fresh:
                continue
            points = valid_traded_candle_count(fetched)
            points_ok = points >= policy.min_data_points
            merge_gates(symbol, [GateResult(
                "data_points", points_ok, points, policy.min_data_points,
                COMPARISON_GTE,
                "" if points_ok
                else f"valid traded candles {points} below minimum "
                     f"{policy.min_data_points}")])
            if not points_ok:
                continue
            volatility, volatility_points = candle_range_volatility(
                fetched, window=24)
            vol_ok = volatility_points >= 1
            merge_gates(symbol, [GateResult(
                "volatility_available", vol_ok, volatility_points, 1,
                COMPARISON_GTE,
                "" if vol_ok else "no volatility observations")])
            if not vol_ok:
                continue
            candles_by_id[candidate.inst_id] = fetched
            enriched.append(type(candidate)(
                candidate.inst_id, candidate.quote_volume,
                candidate.spread_pct, volatility,
                candidate.listing_age_days, points))
        except Exception as exc:
            if not any(g.gate == "candle_stage_error" for g in symbol.gates):
                merge_gates(symbol, [GateResult(
                    "candle_stage_error", False, False, None,
                    COMPARISON_BOOL,
                    f"candle stage failed: {type(exc).__name__}")])

    # Ranking: the actual rank_candidates.
    rank_records: list[dict] = []
    ranked = rank_candidates(
        enriched, min_quote_volume=policy.min_quote_volume,
        max_spread_pct=policy.max_spread_pct,
        min_volatility_pct=policy.min_volatility_pct,
        max_volatility_pct=policy.max_volatility_pct,
        min_listing_age_days=policy.min_listing_age_days,
        min_data_points=policy.min_data_points,
        rejections=[], trace=rank_records,
    )
    ranked_ids = {c.inst_id for c in ranked}
    for record in rank_records:
        symbol = trace_symbol(record["instrument"])
        merge_gates(symbol, record["gates"])
        if record["instrument"] in ranked_ids:
            symbol.stage = "ranked"

    # Signal stage: the actual trend_signal_detail.
    for candidate in ranked:
        try:
            fetched = candles_by_id[candidate.inst_id]
            detail = trend_signal_detail(
                fetched, policy.fast_ema, policy.slow_ema)
            signal = Signal(detail.action, detail.reason, detail.candle_ts)
            symbol = trace_symbol(candidate.inst_id)
            merge_gates(symbol, [GateResult(
                "ema_signal", None,
                {"action": detail.action, "reason": detail.reason,
                 "fast_last": detail.ema_fast_last,
                 "slow_last": detail.ema_slow_last,
                 "fast_prev": detail.ema_fast_prev,
                 "slow_prev": detail.ema_slow_prev,
                 "candle_ts": detail.candle_ts},
                None, COMPARISON_INFO, detail.reason)])
            if signal.candle_ts <= 0:
                merge_gates(symbol, [GateResult(
                    "signal_computed", False, False, None, COMPARISON_BOOL,
                    "signal has no candle timestamp")])
                continue
        except Exception as exc:
            symbol = trace_symbol(candidate.inst_id)
            if not any(g.gate == "signal_computed" for g in symbol.gates):
                merge_gates(symbol, [GateResult(
                    "signal_computed", False, False, None, COMPARISON_BOOL,
                    f"signal or plan stage failed: {type(exc).__name__}")])

    bar_ms = ReadOnlyRuntime.BAR_MS[policy.bar]
    expected_slot = (now_ms // bar_ms) * bar_ms - bar_ms
    for symbol in traces.values():
        finalize_symbol(symbol)
    replayed = DecisionTrace(
        cycle_id="replay",
        candle_ts=expected_slot if expected_slot > 0 else 0,
        bar=policy.bar,
        source_sha=source_sha,
        now_ms=now_ms,
        config=policy_config(policy),
        allowlist_version=ALLOWLIST_VERSION,
        allowlist_sha256=allowlist_sha256(),
        symbols=[traces[key] for key in sorted(traces)],
        raw_instruments=list(instruments),
        raw_tickers=list(tickers),
        evidence_status=(
            "evidence" if is_valid_source_sha(source_sha)
            else "not_evidence:invalid_source_sha"),
    )
    return {"trace": replayed, "not_reproducible": not_reproducible,
            "checked": {"symbols": len(traces)}}


def _values_equal(left, right) -> bool:
    """Deep value comparison with float tolerance (for gate values)."""
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(
            _values_equal(left[key], right[key]) for key in left)
    if isinstance(left, (list, tuple)) and isinstance(right, (list, tuple)):
        return len(left) == len(right) and all(
            _values_equal(a, b) for a, b in zip(left, right))
    return _close_enough(left, right)


def compare_decisions(trace: DecisionTrace, replayed: DecisionTrace) -> dict:
    """Diff a stored trace against its pipeline replay.

    Compares the full symbol set, the volume ranks, every gate
    (presence, outcome, value, threshold, comparison, reason), the
    EMA detail behind each signal, the final decisions, the candle
    hashes, and the provenance (source SHA, configuration, allowlist).
    Returns {"mismatches": [...], "checked": n}. Each mismatch names
    the symbol, the kind, both values, and the cause — a replay that
    disagrees anywhere is not a reproduction.
    """
    mismatches = []
    stored = {s.instrument: s for s in trace.symbols}
    played = {s.instrument: s for s in replayed.symbols}
    for inst in sorted(set(stored) - set(played)):
        mismatches.append({
            "instrument": inst, "kind": "missing_symbol",
            "stored": "present", "replayed": "absent",
            "detail": "symbol in stored trace but not in replay",
        })
    for inst in sorted(set(played) - set(stored)):
        mismatches.append({
            "instrument": inst, "kind": "extra_symbol",
            "stored": "absent", "replayed": "present",
            "detail": "symbol in replay but not in stored trace",
        })
    for inst in sorted(set(stored) & set(played)):
        left, right = stored[inst], played[inst]
        if left.stage != right.stage:
            mismatches.append({
                "instrument": inst, "kind": "stage_mismatch",
                "stored": left.stage, "replayed": right.stage,
                "detail": "stage differs between stored trace and replay",
            })
        if left.decision != right.decision:
            mismatches.append({
                "instrument": inst, "kind": "decision_mismatch",
                "stored": left.decision, "replayed": right.decision,
                "detail": "final decision differs between stored trace and replay",
            })
        left_gates = {g.gate: g for g in left.gates}
        right_gates = {g.gate: g for g in right.gates}
        for name in sorted(set(left_gates) - set(right_gates)):
            mismatches.append({
                "instrument": inst, "kind": "missing_gate",
                "gate": name, "stored": "present", "replayed": "absent",
                "detail": f"gate {name} recorded in stored trace but not reproduced",
            })
        for name in sorted(set(right_gates) - set(left_gates)):
            mismatches.append({
                "instrument": inst, "kind": "extra_gate",
                "gate": name, "stored": "absent", "replayed": "present",
                "detail": f"gate {name} reproduced but not recorded in stored trace",
            })
        for name in sorted(set(left_gates) & set(right_gates)):
            a, b = left_gates[name], right_gates[name]
            if a.passed != b.passed or a.comparison != b.comparison:
                mismatches.append({
                    "instrument": inst, "kind": "gate_mismatch", "gate": name,
                    "stored": (a.passed, a.comparison),
                    "replayed": (b.passed, b.comparison),
                    "detail": f"gate {name} outcome or comparison differs",
                })
            elif not _values_equal(a.value, b.value):
                mismatches.append({
                    "instrument": inst, "kind": "gate_mismatch", "gate": name,
                    "stored": a.value, "replayed": b.value,
                    "detail": f"gate {name} value differs",
                })
            elif not _values_equal(a.threshold, b.threshold):
                mismatches.append({
                    "instrument": inst, "kind": "gate_mismatch", "gate": name,
                    "stored": a.threshold, "replayed": b.threshold,
                    "detail": f"gate {name} threshold differs",
                })
            elif a.reason != b.reason:
                mismatches.append({
                    "instrument": inst, "kind": "gate_mismatch", "gate": name,
                    "stored": a.reason, "replayed": b.reason,
                    "detail": f"gate {name} reason differs",
                })
        if left.candles_sha256 != right.candles_sha256:
            mismatches.append({
                "instrument": inst, "kind": "candles_sha_mismatch",
                "stored": left.candles_sha256,
                "replayed": right.candles_sha256,
                "detail": "candle snapshot hash differs between stored trace and replay",
            })
    if trace.source_sha != replayed.source_sha:
        mismatches.append({
            "instrument": None, "kind": "source_sha_mismatch",
            "stored": trace.source_sha, "replayed": replayed.source_sha,
            "detail": "source SHA differs between stored trace and replay",
        })
    # The entry-plan policy is stored as a string and the replay never
    # plans entries, so it cannot be reconstructed — it is excluded
    # from the comparison. Every other config field must match exactly.
    compared_config = {
        key: value for key, value in trace.config.items()
        if key != "entry_plan_policy"
    }
    replayed_config = {
        key: value for key, value in replayed.config.items()
        if key != "entry_plan_policy"
    }
    if compared_config != replayed_config:
        differing = sorted(
            key for key in set(compared_config) | set(replayed_config)
            if compared_config.get(key) != replayed_config.get(key))
        mismatches.append({
            "instrument": None, "kind": "config_mismatch",
            "stored": {k: compared_config.get(k) for k in differing},
            "replayed": {k: replayed_config.get(k) for k in differing},
            "detail": f"configuration differs on: {', '.join(differing)}",
        })
    if (trace.allowlist_version != replayed.allowlist_version
            or trace.allowlist_sha256 != replayed.allowlist_sha256):
        mismatches.append({
            "instrument": None, "kind": "allowlist_mismatch",
            "stored": (trace.allowlist_version, trace.allowlist_sha256),
            "replayed": (replayed.allowlist_version,
                         replayed.allowlist_sha256),
            "detail": "allowlist version or set hash differs",
        })
    return {"mismatches": mismatches,
            "checked": len(set(stored) & set(played))}


def verify_trace_integrity(trace, *, expected_source_sha=None) -> dict:
    """Single choke point: is this stored trace reproducible? (F-01–F-06)

    Runs, in order: source-SHA validity (F-06) and identity against
    the expected commit when one is given; allowlist version/hash;
    metric verification from the raw snapshot — including the candle
    SHA-256 check (F-02) and the full EMA recompute (F-03); the
    per-stage required-gate contract (F-04/F-09); and the full pipeline
    replay with its comparison (F-01).

    Returns {"status": "REPRODUCIBLE" | "NOT_REPRODUCIBLE",
    "mismatches": [...], "checked": {...}}. A trace is REPRODUCIBLE
    only when every check runs and reports no mismatch. Any check
    that cannot run — a missing raw snapshot, missing candles for an
    analysed symbol, an unparseable configuration — makes the result
    NOT_REPRODUCIBLE with the cause named, never a silent PASS.

    Honest limit: without ``expected_source_sha`` a stored SHA that
    is well-formed but wrong (a different real commit) cannot be
    detected — the SHA is checked against itself. Pass the known
    main-head SHA when the identity of the commit matters.
    """
    from .allowlist import ALLOWLIST_VERSION

    if isinstance(trace, dict):
        trace = DecisionTrace.from_dict(trace)
    mismatches: list[dict] = []

    def add(kind, *, instrument=None, stored=None, replayed=None, detail=""):
        mismatches.append({"instrument": instrument, "kind": kind,
                           "stored": stored, "replayed": replayed,
                           "detail": detail})

    # F-06: the trace must carry a valid commit SHA to count as evidence.
    if not is_valid_source_sha(trace.source_sha):
        add("source_sha_invalid", stored=trace.source_sha,
            detail="source_sha is not a valid 40-hex commit SHA; "
                   "this trace is not evidence")
    elif expected_source_sha is not None \
            and trace.source_sha != expected_source_sha:
        add("source_sha_mismatch", stored=trace.source_sha,
            replayed=expected_source_sha,
            detail="source_sha does not match the expected commit")
    if not trace.allowlist_version:
        add("allowlist_version_missing",
            detail="allowlist version is empty")
    elif trace.allowlist_version == ALLOWLIST_VERSION:
        if trace.allowlist_sha256 != allowlist_sha256():
            add("allowlist_sha_mismatch", stored=trace.allowlist_sha256,
                replayed=allowlist_sha256(),
                detail="allowlist set hash does not match the code in force")
    else:
        add("allowlist_version_unverifiable",
            stored=trace.allowlist_version,
            detail="allowlist version differs from the code in force; "
                   "its set hash cannot be recomputed")
    if trace.allowlist_sha256 is not None and not re.fullmatch(
            r"[0-9a-f]{64}", trace.allowlist_sha256 or ""):
        add("allowlist_sha_malformed", stored=trace.allowlist_sha256,
            detail="allowlist hash is not a 64-hex SHA-256")

    metrics = verify_metrics(trace)
    for item in metrics["mismatches"]:
        item.setdefault("kind", "metric_mismatch")
        mismatches.append(item)
    mismatches.extend(check_gate_completeness(trace))

    checked = {"symbols": len(trace.symbols),
               "metric_checks": metrics["checked"],
               "replay_symbols": 0}
    if trace.symbols and not trace.raw_instruments:
        # Symbols exist, so a feed existed — but no raw feed was
        # stored, so the pipeline cannot be re-run.
        add("raw_snapshot_missing",
            detail="trace has symbols but no stored raw feed; "
                   "the pipeline cannot be re-run from this trace")
    else:
        replayed = replay_pipeline(
            instruments=trace.raw_instruments,
            tickers=trace.raw_tickers,
            candles=trace.raw_candles,
            policy=trace.config,
            now_ms=trace.now_ms,
            source_sha=trace.source_sha)
        if replayed["trace"] is None:
            for reason in replayed["not_reproducible"]:
                add("replay_incomplete", detail=reason)
        else:
            checked["replay_symbols"] = replayed["checked"]["symbols"]
            for reason in replayed["not_reproducible"]:
                add("replay_incomplete", detail=reason)
            mismatches.extend(
                compare_decisions(trace, replayed["trace"])["mismatches"])

    return {
        "status": "NOT_REPRODUCIBLE" if mismatches else "REPRODUCIBLE",
        "mismatches": mismatches,
        "checked": checked,
    }


def cycle_completion_status(state, cycle_id: str) -> dict:
    """One choke point for "is this cycle complete?" (F-05 area).

    A cycle is complete only when BOTH the decision trace is stored
    AND a ``runtime_cycle_completed`` event names the same cycle_id —
    and the trace is evidence-grade (valid source SHA). Signals that
    were persisted before a trace-store failure stay recorded
    (idempotent by instrument/candle/action), but the cycle reads as
    incomplete on every status path: ``run_once`` raises instead of
    returning a result, no completion event exists, and this function
    reports complete=False. A legacy event without a trace, or a trace
    without its event, is equally incomplete. A partial cycle is never
    read as a success. A corrupt stored trace reads as not recorded,
    with ``trace_corrupt`` set, instead of crashing the reader.
    """
    trace_corrupt = False
    try:
        trace = state.get_decision_trace(cycle_id)
    except ValueError:
        trace, trace_corrupt = None, True
    trace_recorded = trace is not None
    event_recorded = False
    for event in state.list_events(limit=1000):
        if event.get("event_type") != "runtime_cycle_completed":
            continue
        if (event.get("details") or {}).get("decision_trace_cycle_id") \
                == cycle_id:
            event_recorded = True
            break
    evidence_valid = bool(trace) and is_valid_source_sha(
        trace.get("source_sha"))
    return {
        "cycle_id": cycle_id,
        "trace_recorded": trace_recorded,
        "trace_corrupt": trace_corrupt,
        "event_recorded": event_recorded,
        "evidence_valid": evidence_valid,
        "complete": bool(trace_recorded and event_recorded and evidence_valid),
    }
