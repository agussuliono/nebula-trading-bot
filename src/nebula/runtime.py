"""Read-only, one-cycle market runtime for NEBULA V1.

This module intentionally does not import or call an order manager. It fetches
public market data, evaluates confirmed candles, and may produce a candidate
entry plan. It never authorizes or submits an exchange order.
"""
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import json
import math
import os

from .allowlist import (
    ALLOWLIST_VERSION, LENGAN_C_PAIRS,
    AllowlistAuditError,
    record_allowlist_rejection,
)
from .decision_trace import (
    COMPARISON_BOOL, COMPARISON_GTE, COMPARISON_INFO, COMPARISON_LTE,
    COMPARISON_RANGE, DecisionTrace, GateResult, SymbolTrace,
    allowlist_sha256, build_feed_completeness, build_snapshot_manifest,
    candles_sha256, finalize_symbol, is_valid_source_sha, new_cycle_id,
    policy_config,
)
from .entry_plan import EntryPlanPolicy, build_entry_plan
from .instruments import SpotInstrument
from .scanner import (
    MAX_TICKER_AGE_MS, build_candidates, candle_range_volatility,
    rank_candidates, signal_candle_traded, valid_traded_candle_count,
)
from .strategy import Signal, bollinger_adx_signal_detail, closed_candles, trend_signal_detail


@dataclass(frozen=True)
class RuntimePolicy:
    bar: str = "1H"
    candle_limit: int = 200
    max_symbols_to_analyze: int = 30
    min_quote_volume: float = 1_000_000.0
    max_spread_pct: float = 0.25
    min_volatility_pct: float = 0.20
    max_volatility_pct: float = 5.0
    min_listing_age_days: int = 30
    min_data_points: int = 51
    fast_ema: int = 20
    slow_ema: int = 50
    # Lengan C (Demo preregistration 2026-12-08): "bollinger_adx"
    # selects the Bollinger(30, 2.5) + ADX(14)>25 + +DI>-DI entry
    # signal. Default stays "ema": every existing caller, test, and
    # stored trace keeps the EMA 20/50 behaviour. The signal functions
    # are timeframe-agnostic; the frozen scope is enforced in
    # __post_init__ (audit C-04 + reaudit-3): bollinger_adx on any
    # other bar, or with non-frozen indicator parameters, is
    # rejected, so no caller — CLI, preflight, or programmatic — can
    # run it off the preregistration. The frozen pair scope
    # (BTC-USDT/ETH-USDT, allowlist.LENGAN_C_PAIRS) is enforced as a
    # recorded gate in the candle stage.
    strategy: str = "ema"
    bb_period: int = 30
    bb_std_mult: float = 2.5
    adx_period: int = 14
    adx_threshold: float = 25.0
    max_candle_age_intervals: int = 2
    max_ticker_age_ms: int = 30_000
    entry_plan_policy: EntryPlanPolicy | None = None
    # C-02: observed account equity (USDT) for the frozen Lengan C
    # sizing rule, min(hard cap, 0.5% of equity). The read-only
    # runtime never reads the account itself; the orchestrator
    # observes equity on the execute path and injects it here for
    # one cycle. None means "not observed": a bollinger_adx buy then
    # gets NO candidate plan (fail-closed) instead of silently
    # sizing at the hard cap. EMA never reads this field.
    equity_quote: Decimal | None = None

    def __post_init__(self):
        if self.bar not in {"1H", "4H", "1D"}:
            raise ValueError("V1 runtime supports only 1H, 4H, or 1D candles")
        if not 2 <= self.candle_limit <= 300:
            raise ValueError("candle_limit must be in 2..300")
        if not 1 <= self.max_symbols_to_analyze <= 100:
            raise ValueError("max_symbols_to_analyze must be in 1..100")
        if self.fast_ema <= 0 or self.slow_ema <= self.fast_ema:
            raise ValueError("EMA periods must satisfy 0 < fast_ema < slow_ema")
        if self.strategy not in {"ema", "bollinger_adx"}:
            raise ValueError("strategy must be 'ema' or 'bollinger_adx'")
        if (isinstance(self.bb_period, bool) or not isinstance(self.bb_period, int)
                or not 2 <= self.bb_period <= 200):
            raise ValueError("Bollinger period must be an integer in 2..200")
        if (isinstance(self.adx_period, bool) or not isinstance(self.adx_period, int)
                or not 2 <= self.adx_period <= 200):
            raise ValueError("ADX period must be an integer in 2..200")
        if (isinstance(self.bb_std_mult, bool)
                or not isinstance(self.bb_std_mult, (int, float))
                or not math.isfinite(self.bb_std_mult) or self.bb_std_mult <= 0):
            raise ValueError("Bollinger multiplier must be a finite positive number")
        if (isinstance(self.adx_threshold, bool)
                or not isinstance(self.adx_threshold, (int, float))
                or not math.isfinite(self.adx_threshold) or self.adx_threshold <= 0):
            raise ValueError("ADX threshold must be a finite positive number")
        if self.strategy == "bollinger_adx" and self.min_data_points < 51:
            raise ValueError(
                "bollinger_adx requires min_data_points >= 51 (backtest warm-up)")
        if self.strategy == "bollinger_adx" and self.bar != "4H":
            raise ValueError(
                "bollinger_adx is frozen to 4H bars "
                "(Lengan C preregistration 2026-12-08); "
                f"bar must be '4H', got {self.bar!r}")
        if self.strategy == "bollinger_adx":
            # Reaudit-3: the indicator parameters are frozen too.
            # _adx_di seeds ADX from 14 DX values regardless of
            # adx_period, so a non-14 policy would silently run a
            # different experiment than the one registered; the
            # same holds for the Bollinger period/multiplier and
            # the ADX threshold. EMA never reads these fields and
            # is not locked.
            frozen = (("bb_period", self.bb_period, 30),
                      ("bb_std_mult", self.bb_std_mult, 2.5),
                      ("adx_period", self.adx_period, 14),
                      ("adx_threshold", self.adx_threshold, 25.0))
            for field, value, expected in frozen:
                if value != expected:
                    raise ValueError(
                        f"bollinger_adx {field} is frozen to "
                        f"{expected!r} (Lengan C preregistration "
                        f"2026-12-08); got {value!r}")
        numeric = (self.min_quote_volume, self.max_spread_pct,
                   self.min_volatility_pct, self.max_volatility_pct)
        if not all(math.isfinite(x) for x in numeric):
            raise ValueError("runtime thresholds must be finite")
        if (self.min_quote_volume <= 0 or self.max_spread_pct <= 0 or
                self.min_volatility_pct < 0 or self.max_volatility_pct <= self.min_volatility_pct):
            raise ValueError("invalid scanner thresholds")
        if self.min_listing_age_days < 0 or self.min_data_points < self.slow_ema + 1:
            raise ValueError("invalid listing age or data point minimum")
        if (isinstance(self.max_candle_age_intervals, bool)
                or not isinstance(self.max_candle_age_intervals, int)
                or self.max_candle_age_intervals < 1
                or isinstance(self.max_ticker_age_ms, bool)
                or not isinstance(self.max_ticker_age_ms, int)
                or self.max_ticker_age_ms <= 0
                or self.max_ticker_age_ms > MAX_TICKER_AGE_MS):
            raise ValueError("candle age intervals and ticker age must be positive, with ticker age no greater than MAX_TICKER_AGE_MS")
        if self.entry_plan_policy is not None and not isinstance(self.entry_plan_policy, EntryPlanPolicy):
            raise ValueError("entry_plan_policy must be an EntryPlanPolicy or None")
        if self.entry_plan_policy is not None:
            # Hardening (reaudit-3 suggestion): the strategy and the
            # entry-plan stop mode are one frozen pairing. EMA sizes
            # from ATR; Lengan C sizes from fixed percentages. The
            # opposite pairing was previously constructible
            # programmatically and only failed later as a trace-era
            # contradiction — reject it at construction instead.
            stop_mode = self.entry_plan_policy.stop_mode
            if self.strategy == "ema" and stop_mode == "fixed_pct":
                raise ValueError(
                    "ema strategy must not use a fixed_pct entry plan "
                    "(fixed_pct is the frozen Lengan C sizing mode)")
            if self.strategy == "bollinger_adx" and stop_mode != "fixed_pct":
                raise ValueError(
                    "bollinger_adx requires a fixed_pct entry plan "
                    "(frozen 2% stop / 6% target preregistration)")
        if self.equity_quote is not None:
            try:
                equity = Decimal(str(self.equity_quote))
            except (InvalidOperation, TypeError, ValueError) as exc:
                raise ValueError("equity_quote must be a decimal") from exc
            if isinstance(self.equity_quote, bool) or not equity.is_finite() \
                    or equity <= 0:
                raise ValueError(
                    "equity_quote must be finite and positive when given")
            object.__setattr__(self, "equity_quote", equity)


class RuntimeErrorSafe(RuntimeError):
    """A fail-closed runtime analysis error."""


class ReadOnlyRuntime:
    """Runs one public-data-only scan/signal/plan cycle; never sends orders."""

    BAR_MS = {"1H": 3_600_000, "4H": 14_400_000, "1D": 86_400_000}

    def __init__(self, client, state_store, *, policy: RuntimePolicy | None = None,
                 circuit_breaker=None, clock=None, source_sha: str | None = None):
        self.client = client
        self.state = state_store
        self.policy = policy or RuntimePolicy()
        self.circuit_breaker = circuit_breaker
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        # M-01: the trace pins the commit that produced it. Prefer the
        # explicit argument, then the execution environment's pin, and
        # record "unknown" rather than guessing when neither is set.
        self.source_sha = (
            source_sha or os.environ.get("NEBULA_SOURCE_SHA") or "unknown"
        )
        with self.state._connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS runtime_signals (
                instrument TEXT NOT NULL,
                candle_ts INTEGER NOT NULL,
                action TEXT NOT NULL,
                reason TEXT NOT NULL,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY(instrument, candle_ts, action)
            )""")

    def _now(self):
        now = self.clock()
        if now.tzinfo is None:
            raise RuntimeErrorSafe("Runtime clock must be timezone-aware")
        return now.astimezone(timezone.utc)

    def _persist_signal(self, instrument: str, candle_ts: int, action: str, reason: str) -> bool:
        with self.state._connect() as db:
            cur = db.execute(
                "INSERT OR IGNORE INTO runtime_signals(instrument,candle_ts,action,reason) VALUES(?,?,?,?)",
                (instrument, int(candle_ts), action, reason),
            )
            inserted = cur.rowcount == 1
        if inserted:
            self.state.record_event("runtime_signal_detected", None,
                                    {"instrument": instrument, "candle_ts": int(candle_ts),
                                     "action": action, "reason": reason})
        return inserted

    def _candidate_plan(self, *, instrument_row, ticker, candles, signal, now_ms):
        if self.policy.entry_plan_policy is None:
            return None, "disabled_not_configured"
        if self.policy.strategy == "bollinger_adx" \
                and self.policy.equity_quote is None:
            # C-02 fail-closed: without an observed equity the frozen
            # 0.5%-of-equity cap cannot bind, and sizing at the hard
            # cap instead would silently run a different experiment
            # than the preregistration. No plan, explicit reason.
            return None, "rejected:equity_unavailable_fail_closed"
        try:
            spec = SpotInstrument.from_okx(instrument_row)
            ask = ticker.get("askPx")
            if ask in (None, ""):
                raise ValueError("fresh ticker ask price is missing")
            ask_sz = ticker.get("askSz")
            if ask_sz in (None, "") or float(ask_sz) <= 0:
                raise ValueError("fresh ticker ask depth is missing or nonpositive")
            # Limit-price buffer: plan at ask plus the slippage band,
            # tick-rounded down so it never exceeds the band, so normal drift between planning and
            # portfolio authorization stays inside the band instead
            # of rejecting a fresh signal. Risk sizing uses this
            # higher price, so the buffer never understates risk.
            if self.policy.strategy != "bollinger_adx":
                # Lengan C keeps the frozen 2%/6% levels from the raw
                # ask; only the EMA plan gets the drift buffer.
                from decimal import Decimal, ROUND_DOWN
                ask_dec = Decimal(str(ask))
                buffered = ask_dec * (Decimal("1") + self.policy.entry_plan_policy.slippage_bps / Decimal("10000"))
                ask = str((buffered / spec.tick_size).to_integral_value(rounding=ROUND_DOWN) * spec.tick_size)
            plan = build_entry_plan(
                candles=candles, signal=signal, entry_price=ask,
                ask_depth_qty=ticker.get("askSz"),
                instrument=spec, policy=self.policy.entry_plan_policy,
                now_ms=now_ms, bar_ms=self.BAR_MS[self.policy.bar],
                # EMA sizing is unchanged: equity only ever caps the
                # Lengan C fixed-percentage plan.
                equity_quote=(self.policy.equity_quote
                              if self.policy.strategy == "bollinger_adx"
                              else None),
            )
            # C-03: bind the plan to its owning strategy so the
            # persisted risk plan can mark the position for the
            # SMA30 exit rule (legacy plans without it read as EMA).
            plan = {**plan, "strategy": self.policy.strategy}
            return plan, "candidate_only_not_authorized"
        except Exception as exc:
            return None, "rejected:" + type(exc).__name__

    @staticmethod
    def _trace_symbol(traces: dict[str, SymbolTrace], instrument: str) -> SymbolTrace:
        symbol = traces.get(instrument)
        if symbol is None:
            symbol = SymbolTrace(instrument=instrument, stage="prefilter", decision="blocked")
            traces[instrument] = symbol
        return symbol

    @staticmethod
    def _merge_gates(symbol: SymbolTrace, gates: list[GateResult]) -> None:
        seen = {g.gate for g in symbol.gates}
        for gate in gates:
            if gate.gate not in seen:
                symbol.gates.append(gate)
                seen.add(gate.gate)

    @staticmethod
    def _finalize_symbol(symbol: SymbolTrace) -> None:
        # Single implementation lives in decision_trace.finalize_symbol;
        # the replay uses the same rule, so the two cannot drift apart.
        finalize_symbol(symbol)

    def run_once(self) -> dict:
        now = self._now()
        now_ms = int(now.timestamp() * 1000)
        try:
            instruments = self.client.get_instruments()
            # PR #34 round 2 (M01-34-06): stamp when each response was
            # actually received, not just when the cycle started. The
            # two receipts must be one coherent snapshot; the spread
            # is bounded by MAX_FEED_RECEIPT_SPREAD_MS in the feed
            # record itself.
            instruments_received_at_ms = int(self._now().timestamp() * 1000)
            tickers = self.client.get_tickers()
            tickers_received_at_ms = int(self._now().timestamp() * 1000)
        except Exception as exc:
            self.state.record_event("runtime_market_data_error", None,
                                    {"stage": "universe", "error_type": type(exc).__name__})
            raise RuntimeErrorSafe("Public market universe unavailable; cycle aborted") from exc
        if not isinstance(instruments, list) or not isinstance(tickers, list):
            raise RuntimeErrorSafe("Invalid public market response shape")

        # M-01: freeze the raw market feed for the trace (F-01). The
        # snapshot is a deep copy so later mutation cannot rewrite the
        # evidence; a feed that is not JSON-serialisable aborts the
        # cycle fail-closed instead of storing a partial snapshot.
        try:
            raw_instruments = json.loads(json.dumps(instruments))
            raw_tickers = json.loads(json.dumps(tickers))
        except (TypeError, ValueError) as exc:
            raise RuntimeErrorSafe(
                "Market feed is not a JSON snapshot; cycle aborted"
            ) from exc

        # M-01 decision trace: one record per instrument in the feed, built
        # up as the symbol moves through prefilter -> universe -> analysis
        # -> ranked. Symbols that fail early keep their full gate record;
        # nothing is dropped just because it never reached analysis.
        traces: dict[str, SymbolTrace] = {}

        # Universe = live Spot USDT instruments intersected with the Demo
        # asset allowlist. Rejections are audit-logged below, never silent.
        allowlist_rejections = []
        prefilter_records = []
        raw_candidates = build_candidates(
            instruments, tickers, now_ms=now_ms,
            max_ticker_age_ms=self.policy.max_ticker_age_ms,
            rejections=allowlist_rejections, trace=prefilter_records,
            top_n=self.policy.max_symbols_to_analyze)
        tick_by_id = {x.get("instId"): x for x in tickers if isinstance(x, dict) and x.get("instId")}
        instrument_by_id = {x.get("instId"): x for x in instruments
                            if isinstance(x, dict) and x.get("instId")}
        for record in prefilter_records:
            symbol = self._trace_symbol(traces, record["instrument"])
            symbol.instrument_row = record.get("instrument_row")
            symbol.ticker_row = record.get("ticker_row")
            self._merge_gates(symbol, record["gates"])

        enriched = []
        candles_by_id = {}
        stale = []
        data_quality_rejected = []
        pair_rejected = []
        errors = []
        interval = self.BAR_MS[self.policy.bar]

        # Prioritize liquid instruments before making bounded candle requests.
        raw_candidates.sort(key=lambda x: (x.quote_volume, -x.spread_pct), reverse=True)
        for position, candidate in enumerate(raw_candidates):
            symbol = self._trace_symbol(traces, candidate.inst_id)
            if position < self.policy.max_symbols_to_analyze:
                # Provisional: promoted to "ranked" only if every rank
                # gate passes; otherwise it stays at "analysis".
                symbol.stage = "analysis"
            else:
                self._merge_gates(symbol, [GateResult(
                    "volume_rank_analysis", False, position + 1,
                    self.policy.max_symbols_to_analyze, COMPARISON_LTE,
                    f"candidate volume rank {position + 1} exceeds top-{self.policy.max_symbols_to_analyze}")])
                symbol.stage = "universe"

        for candidate in raw_candidates[:self.policy.max_symbols_to_analyze]:
            symbol = self._trace_symbol(traces, candidate.inst_id)
            # Candidate-level gates, known without candles: recorded here
            # so a symbol that fails on candles still shows them.
            self._merge_gates(symbol, [
                GateResult(
                    "quote_volume",
                    candidate.quote_volume >= self.policy.min_quote_volume,
                    candidate.quote_volume, self.policy.min_quote_volume, COMPARISON_GTE,
                    "" if candidate.quote_volume >= self.policy.min_quote_volume
                    else f"quote_volume {candidate.quote_volume} below minimum {self.policy.min_quote_volume}"),
                GateResult(
                    "spread", 0 <= candidate.spread_pct <= self.policy.max_spread_pct,
                    candidate.spread_pct, [0.0, self.policy.max_spread_pct], COMPARISON_RANGE,
                    "" if 0 <= candidate.spread_pct <= self.policy.max_spread_pct
                    else f"spread_pct {candidate.spread_pct} outside [0, {self.policy.max_spread_pct}]"),
                GateResult(
                    "listing_age",
                    candidate.listing_age_days >= self.policy.min_listing_age_days,
                    candidate.listing_age_days, self.policy.min_listing_age_days, COMPARISON_GTE,
                    "" if candidate.listing_age_days >= self.policy.min_listing_age_days
                    else f"listing_age_days {candidate.listing_age_days} below minimum {self.policy.min_listing_age_days}"),
            ])
            try:
                candles = self.client.get_candles(candidate.inst_id, self.policy.bar,
                                                  self.policy.candle_limit)
                if not isinstance(candles, list):
                    raise ValueError("invalid candle response")
                self._merge_gates(symbol, [GateResult(
                    "candle_fetch", True, True, None, COMPARISON_BOOL, "")])
                # M-01: store the fetched candles now — even if the
                # symbol later fails freshness / data points /
                # volatility — so the replay can recompute every gate
                # the runtime evaluated from the same snapshot.
                symbol.candles = candles
                symbol.candles_sha256 = candles_sha256(candles)
                closed = closed_candles(candles)
                self._merge_gates(symbol, [GateResult(
                    "closed_candles", None, len(closed), None, COMPARISON_INFO,
                    f"{len(closed)} confirmed candles")])
                if not closed:
                    self._merge_gates(symbol, [GateResult(
                        "candle_fresh", False, None,
                        interval * self.policy.max_candle_age_intervals, COMPARISON_LTE,
                        "no confirmed candles")])
                    stale.append(candidate.inst_id)
                    continue
                last_ts = int(closed[-1][0])
                age_ms = now_ms - last_ts
                fresh = 0 <= age_ms <= interval * self.policy.max_candle_age_intervals
                self._merge_gates(symbol, [GateResult(
                    "candle_fresh", fresh, age_ms,
                    interval * self.policy.max_candle_age_intervals, COMPARISON_LTE,
                    "" if fresh
                    else f"last closed candle is {age_ms}ms old, limit {interval * self.policy.max_candle_age_intervals}ms")])
                if not fresh:
                    stale.append(candidate.inst_id)
                    continue
                points = valid_traded_candle_count(candles)
                points_ok = points >= self.policy.min_data_points
                self._merge_gates(symbol, [GateResult(
                    "data_points", points_ok, points, self.policy.min_data_points,
                    COMPARISON_GTE,
                    "" if points_ok
                    else f"valid traded candles {points} below minimum {self.policy.min_data_points}")])
                if not points_ok:
                    data_quality_rejected.append({
                        "instrument": candidate.inst_id,
                        "valid_traded_candles": points,
                        "required": self.policy.min_data_points,
                    })
                    continue
                if self.policy.strategy == "bollinger_adx":
                    # C-07: the signal candle itself must have traded.
                    # data_points alone passes when enough EARLIER
                    # candles traded, which would let a buy signal be
                    # computed on a zero-volume signal candle. EMA
                    # behaviour is unchanged (no gate, no rejection).
                    traded = signal_candle_traded(candles)
                    self._merge_gates(symbol, [GateResult(
                        "signal_candle_traded", traded, traded, None,
                        COMPARISON_BOOL,
                        "" if traded
                        else "signal candle has no traded volume "
                             "(latest closed candle is not a valid "
                             "traded candle)")])
                    if not traded:
                        data_quality_rejected.append({
                            "instrument": candidate.inst_id,
                            "valid_traded_candles": points,
                            "required": self.policy.min_data_points,
                            "reason": "signal_candle_not_traded",
                        })
                        continue
                volatility, volatility_points = candle_range_volatility(candles, window=24)
                vol_ok = volatility_points >= 1
                self._merge_gates(symbol, [GateResult(
                    "volatility_available", vol_ok, volatility_points, 1, COMPARISON_GTE,
                    "" if vol_ok else "no volatility observations")])
                if not vol_ok:
                    data_quality_rejected.append({
                        "instrument": candidate.inst_id,
                        "valid_traded_candles": points,
                        "required": self.policy.min_data_points,
                    })
                    continue
                if self.policy.strategy == "bollinger_adx":
                    # Reaudit-3: the preregistration freezes the
                    # experiment to BTC-USDT/ETH-USDT. A symbol
                    # outside the pair that passed every data gate
                    # is rejected here — recorded as an explicit
                    # gate, never enriched — so it cannot enter
                    # ranking, signal, or plan. EMA keeps the full
                    # allowlist universe (no gate, no rejection).
                    in_pair = candidate.inst_id in LENGAN_C_PAIRS
                    self._merge_gates(symbol, [GateResult(
                        "lengan_c_pair", in_pair, in_pair, None,
                        COMPARISON_BOOL,
                        "" if in_pair
                        else "outside the frozen Lengan C pair "
                             "(BTC-USDT, ETH-USDT); preregistration "
                             "2026-12-08")])
                    if not in_pair:
                        pair_rejected.append({
                            "instrument": candidate.inst_id,
                            "reason": "outside_frozen_lengan_c_pair",
                        })
                        continue
                candles_by_id[candidate.inst_id] = candles
                enriched.append(type(candidate)(candidate.inst_id, candidate.quote_volume,
                                                candidate.spread_pct, volatility,
                                                candidate.listing_age_days, points))
            except Exception as exc:
                errors.append({"instrument": candidate.inst_id,
                               "error_type": type(exc).__name__, "stage": "candles"})
                if not any(g.gate == "candle_stage_error" for g in symbol.gates):
                    self._merge_gates(symbol, [GateResult(
                        "candle_stage_error", False, False, None, COMPARISON_BOOL,
                        f"candle stage failed: {type(exc).__name__}")])

        rank_records = []
        ranked = rank_candidates(
            enriched, min_quote_volume=self.policy.min_quote_volume,
            max_spread_pct=self.policy.max_spread_pct,
            min_volatility_pct=self.policy.min_volatility_pct,
            max_volatility_pct=self.policy.max_volatility_pct,
            min_listing_age_days=self.policy.min_listing_age_days,
            min_data_points=self.policy.min_data_points,
            rejections=allowlist_rejections,
            trace=rank_records,
        )
        ranked_ids = {c.inst_id for c in ranked}
        for record in rank_records:
            symbol = self._trace_symbol(traces, record["instrument"])
            self._merge_gates(symbol, record["gates"])
            if record["instrument"] in ranked_ids:
                symbol.stage = "ranked"
        # Fail-closed audit (M05-08): if a rejection cannot be written to
        # the audit log, the cycle aborts without reporting success, so no
        # status can claim the audit is complete when a rejection event
        # was not persisted. No runtime_cycle_completed event is recorded.
        try:
            for decision in allowlist_rejections:
                record_allowlist_rejection(self.state, decision)
        except AllowlistAuditError as exc:
            raise RuntimeErrorSafe(
                "Allowlist rejection audit recording failed; cycle aborted"
            ) from exc
        lock = self.state.get_position_lock()
        breaker_status = self.circuit_breaker.status(now=now) if self.circuit_breaker else None
        reports = []
        for candidate in ranked:
            try:
                candles = candles_by_id[candidate.inst_id]
                ticker = tick_by_id[candidate.inst_id]
                symbol = self._trace_symbol(traces, candidate.inst_id)
                if self.policy.strategy == "bollinger_adx":
                    detail = bollinger_adx_signal_detail(
                        candles, self.policy.bb_period, self.policy.bb_std_mult,
                        self.policy.adx_period, self.policy.adx_threshold)
                    # Signal is built from the same detail object, never
                    # recomputed, so the trace gate and the reported
                    # signal cannot diverge.
                    signal = Signal(detail.action, detail.reason, detail.candle_ts)
                    self._merge_gates(symbol, [GateResult(
                        "bollinger_adx_signal", None,
                        {"action": detail.action, "reason": detail.reason,
                         "sma30_last": detail.sma30_last,
                         "bb_upper_last": detail.bb_upper_last,
                         "close_last": detail.close_last,
                         "adx_last": detail.adx_last,
                         "plus_di_last": detail.plus_di_last,
                         "minus_di_last": detail.minus_di_last,
                         "candle_ts": detail.candle_ts},
                        None, COMPARISON_INFO, detail.reason)])
                else:
                    detail = trend_signal_detail(candles, self.policy.fast_ema, self.policy.slow_ema)
                    # Signal is built from the same detail object, never
                    # recomputed: trend_signal() delegates to
                    # trend_signal_detail(), so the two cannot diverge.
                    signal = Signal(detail.action, detail.reason, detail.candle_ts)
                    self._merge_gates(symbol, [GateResult(
                        "ema_signal", None,
                        {"action": detail.action, "reason": detail.reason,
                         "fast_last": detail.ema_fast_last, "slow_last": detail.ema_slow_last,
                         "fast_prev": detail.ema_fast_prev, "slow_prev": detail.ema_slow_prev,
                         "candle_ts": detail.candle_ts},
                        None, COMPARISON_INFO, detail.reason)])
                if signal.candle_ts <= 0:
                    self._merge_gates(symbol, [GateResult(
                        "signal_computed", False, False, None, COMPARISON_BOOL,
                        "signal has no candle timestamp")])
                    continue
                if self.policy.strategy == "bollinger_adx" \
                        and signal.action == "buy":
                    # C-02: pin the equity the sizing cap used (or
                    # its absence, which refuses the plan) into the
                    # trace, so the decision is auditable and a
                    # tampered config equity disagrees with the gate.
                    equity = self.policy.equity_quote
                    self._merge_gates(symbol, [GateResult(
                        "equity_cap", None,
                        {"equity_quote": (None if equity is None
                                          else format(equity, "f")),
                         "equity_cap_applied": equity is not None},
                        None, COMPARISON_INFO,
                        "0.5% of observed equity caps Lengan C sizing"
                        if equity is not None else
                        "no observed equity: candidate plan refused "
                        "fail-closed (C-02)")])
                is_new = self._persist_signal(candidate.inst_id, signal.candle_ts,
                                              signal.action, signal.reason)
                blocked_reason = None
                if signal.action == "buy" and lock:
                    blocked_reason = "position_already_active"
                elif signal.action == "buy" and breaker_status and breaker_status["halted"]:
                    blocked_reason = "risk_circuit_breaker_halted"

                candidate_plan = None
                plan_status = "not_applicable"
                if signal.action == "buy" and not blocked_reason:
                    candidate_plan, plan_status = self._candidate_plan(
                        instrument_row=instrument_by_id.get(candidate.inst_id),
                        ticker=ticker, candles=candles, signal=signal, now_ms=now_ms,
                    )

                reports.append({
                    "instrument": candidate.inst_id,
                    "last_price": ticker.get("last"),
                    "quote_volume_24h": candidate.quote_volume,
                    "spread_pct": candidate.spread_pct,
                    "volatility_pct": candidate.volatility_pct,
                    "listing_age_days": candidate.listing_age_days,
                    "closed_candle_count": candidate.data_points,
                    "candle_ts": signal.candle_ts,
                    "signal": signal.action,
                    "reason": signal.reason,
                    "new_signal": is_new,
                    "blocked_reason": blocked_reason,
                    "candidate_entry_plan": candidate_plan,
                    "entry_plan_status": plan_status,
                    "authorization": "not_requested_read_only_runtime",
                    "execution": "not_submitted_read_only_runtime",
                })
            except Exception as exc:
                errors.append({"instrument": candidate.inst_id,
                               "error_type": type(exc).__name__, "stage": "signal_or_plan"})
                symbol = self._trace_symbol(traces, candidate.inst_id)
                if not any(g.gate == "signal_computed" for g in symbol.gates):
                    self._merge_gates(symbol, [GateResult(
                        "signal_computed", False, False, None, COMPARISON_BOOL,
                        f"signal or plan stage failed: {type(exc).__name__}")])

        # M-01: persist the full decision trace fail-closed. A cycle whose
        # trace cannot be stored aborts without a runtime_cycle_completed
        # event, so no status can claim a trace that was never stored.
        # Residual: signals already persisted in the loop above stay
        # recorded (they are idempotent by instrument/candle/action), but
        # without the cycle event the cycle is visibly incomplete.
        bar_ms = self.BAR_MS[self.policy.bar]
        expected_slot = (now_ms // bar_ms) * bar_ms - bar_ms
        for symbol in traces.values():
            self._finalize_symbol(symbol)
        ordered_symbols = [traces[key] for key in sorted(traces)]
        trace = DecisionTrace(
            cycle_id=new_cycle_id(),
            candle_ts=expected_slot if expected_slot > 0 else 0,
            bar=self.policy.bar,
            source_sha=self.source_sha,
            now_ms=now_ms,
            config=policy_config(self.policy),
            allowlist_version=ALLOWLIST_VERSION,
            allowlist_sha256=allowlist_sha256(),
            symbols=ordered_symbols,
            raw_instruments=raw_instruments,
            raw_tickers=raw_tickers,
            # R-01: pin the snapshot completeness manifest at build
            # time, from the same rows and symbols the trace stores.
            snapshot_manifest=build_snapshot_manifest(
                raw_instruments, raw_tickers, ordered_symbols),
            # PR #34: pin the feed-completeness record at build time,
            # from the raw feed AS RECEIVED, before any filtering.
            # It declares the full universe the runtime actually
            # received, so a trace truncated after the build — or
            # reconstructed from a partial feed without an
            # independently captured expected feed — cannot pass as
            # evidence-grade.
            feed_completeness=build_feed_completeness(
                raw_instruments, raw_tickers,
                cycle_started_at_ms=now_ms,
                instruments_received_at_ms=instruments_received_at_ms,
                tickers_received_at_ms=tickers_received_at_ms),
            # F-06: mark, never guess. A trace whose source SHA is not
            # a valid commit SHA is stored as not-evidence and must
            # never be presented as proof of a cycle.
            evidence_status=(
                "evidence" if is_valid_source_sha(self.source_sha)
                else "not_evidence:invalid_source_sha"),
        )
        try:
            self.state.store_decision_trace(trace)
        except Exception as exc:
            raise RuntimeErrorSafe(
                "Decision trace persistence failed; cycle aborted"
            ) from exc

        result = {
            "mode": "read_only_analysis",
            "orders_enabled": False,
            "timestamp_utc": now.isoformat(),
            "bar": self.policy.bar,
            "universe_count": len(raw_candidates),
            "prefilter_count": len(traces),
            "analyzed_count": min(len(raw_candidates), self.policy.max_symbols_to_analyze),
            "eligible_count": len(ranked),
            "allowlist_version": ALLOWLIST_VERSION,
            "allowlist_rejections": [d.as_audit_details() for d in allowlist_rejections],
            "decision_trace": trace.summary(),
            "stale_instruments": stale,
            "data_quality_rejected": data_quality_rejected,
            "lengan_c_pair_rejected": pair_rejected,
            "errors": errors,
            "position_lock_active": bool(lock),
            "risk_controls": breaker_status,
            "signals": reports,
            "order_submission_attempts": 0,
        }
        candle_timestamps = [
            report["candle_ts"] for report in reports
            if isinstance(report.get("candle_ts"), int) and report["candle_ts"] > 0
        ]
        # Record the cycle's expected closed-candle slot even when every
        # asset was filtered out, so a completed cycle is never invisible
        # to gap monitoring.
        if expected_slot > 0:
            candle_timestamps.append(expected_slot)
        self.state.record_event("runtime_cycle_completed", None, {
            "bar": self.policy.bar, "universe_count": result["universe_count"],
            "eligible_count": result["eligible_count"],
            "allowlist_version": ALLOWLIST_VERSION,
            "allowlist_rejections": len(allowlist_rejections),
            "decision_trace_cycle_id": trace.cycle_id,
            "decision_trace_prefilter_count": len(traces),
            "decision_trace_source_sha": self.source_sha,
            "decision_trace_evidence_status": trace.evidence_status,
            "signal_count": len(reports), "errors": len(errors),
            "mode": result["mode"],
            "timestamp_utc": result["timestamp_utc"],
            "latest_candle_ts": max(candle_timestamps) if candle_timestamps else None,
        })
        return result


def result_json(result: dict) -> str:
    return json.dumps(result, sort_keys=True, indent=2, default=str)
