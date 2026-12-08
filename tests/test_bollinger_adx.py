"""Lengan C (Bollinger+ADX) — unit + integration tests.

The frozen Demo rule (preregistration 2026-12-08): Bollinger(30, 2.5,
sample std) + ADX(14) strictly above 25 + +DI strictly above -DI, on
the latest closed candle; SL 2% / TP 6%; risk 0.5% of equity per trade;
max 1 position per asset; 4H; warm-up 51 closed candles.

Fixture values below are derived by hand or from closed-form
arithmetic in the test itself — never by running the implementation
and copying its output. The steady-trend ADX fixtures are the cleanest
check of Wilder's smoothing: a +1/bar uptrend with H-C=0, C-L=2 has
TR=2, +DM=1, -DM=0 every bar, so +DI=100*14/28=50, -DI=0, DX=100 and
ADX=100 exactly. The downtrend mirror (H=C+2, L=C) gives -DI=50.
"""
import math
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

from nebula.decision_trace import (
    DecisionTrace, compare_decisions, replay_pipeline,
    verify_trace_integrity,
)
from nebula.entry_plan import EntryPlanError, EntryPlanPolicy, build_entry_plan
from nebula.instruments import SpotInstrument
from nebula.runtime import ReadOnlyRuntime, RuntimePolicy
from nebula.state import StateStore
from nebula.strategy import (
    bollinger_adx_exit_signal, bollinger_adx_signal,
    bollinger_adx_signal_detail, bollinger_bands, trend_signal,
)

BAR_MS = 14_400_000  # 4H, the frozen Lengan C bar
BASE_TS = 1_700_000_000_000
NOW_MS = 1_800_000_000_000
SOURCE_SHA = "a26a70b700bce56860546fd56f796076023c4611"


# ---------------------------------------------------------------------------
# Candle builders (chronological input -> newest-first OKX rows)
# ---------------------------------------------------------------------------

def _rows_from_ohlc(bars):
    out = []
    for i, (open_px, high, low, close) in enumerate(bars):
        ts = BASE_TS + i * BAR_MS
        out.append([str(ts), str(open_px), str(high), str(low), str(close),
                    "10", "1000", "1000", "1"])
    return list(reversed(out))


def _trend_rows(closes, *, high_offset=0, low_offset=-2):
    """Steady-trend bars: open=close, high=close+high_offset,
    low=close+low_offset, volume 10."""
    return _rows_from_ohlc([
        (c, c + high_offset, c + low_offset, c) for c in closes
    ])


def _buy_closes():
    # 50 bars +1 from 1000, then a +30 jump close: breaks the upper band
    # (close 1079 > upper ~1065.5) with ADX 100 and +DI dominating.
    return [1000 + i for i in range(50)] + [1079]


def _hold_closes():
    # Same steady uptrend, no jump: close 1050 stays below the upper
    # band (~1057.5) while ADX is 100 and +DI dominates.
    return [1000 + i for i in range(51)]


def _di_dominance_bars():
    # Close flat at 100 (band stays tight), high flat at 100, low
    # falling 0.5/bar: builds -DI with no +DI. A +0.5 close jump then
    # breaks the upper band (100.5 > ~100.24) with ADX 100 — but
    # +DI (0) is still below -DI, so the signal must hold.
    bars = [(100, 100, 100 - 0.5 * t, 100) for t in range(50)]
    bars.append((100, 100.5, 74.5, 100.5))
    return bars


def _adx_undefined_bars():
    # 50 flat bars (DI both 0, DX undefined) then a jump close that
    # breaks the band (530 > ~514.7): ADX is still undefined because
    # only one valid DX value exists, so the signal must hold.
    bars = [(500, 500, 498, 500)] * 50
    bars.append((530, 530, 528, 530))
    return bars


# ---------------------------------------------------------------------------
# Bollinger math — closed-form fixtures
# ---------------------------------------------------------------------------

def test_bollinger_bands_matches_closed_form_sample_std():
    closes = [float(c) for c in range(1, 31)]
    sma, upper = bollinger_bands(closes, 30, 2.5)
    expected_sma = 15.5
    expected_var = sum((x - expected_sma) ** 2 for x in closes) / 29
    expected_std = math.sqrt(expected_var)
    assert sma == pytest.approx(expected_sma)
    assert upper == pytest.approx(expected_sma + 2.5 * expected_std)
    # The band width scales linearly with the multiplier.
    _, upper_1sigma = bollinger_bands(closes, 30, 1.0)
    assert upper - sma == pytest.approx(2.5 * (upper_1sigma - sma))


def test_bollinger_bands_uses_latest_window_only():
    closes = [1000.0] * 10 + [float(c) for c in range(1, 31)]
    sma, upper = bollinger_bands(closes, 30, 2.5)
    assert sma == pytest.approx(15.5)
    # Sample variance of 1..30 is 2247.5/29 = 77.5 (not the 899/12
    # population value); the frozen rule is the sample std.
    assert upper == pytest.approx(15.5 + 2.5 * math.sqrt(2247.5 / 29))


def test_bollinger_bands_rejects_invalid_parameters():
    closes = [100.0] * 40
    with pytest.raises(ValueError):
        bollinger_bands(closes, 1, 2.5)
    with pytest.raises(ValueError):
        bollinger_bands(closes, 30, 0)
    with pytest.raises(ValueError):
        bollinger_bands(closes, 30, float("nan"))
    with pytest.raises(ValueError):
        bollinger_bands([100.0] * 10, 30, 2.5)


# ---------------------------------------------------------------------------
# Wilder ADX / +DI / -DI — hand-derived fixtures
# ---------------------------------------------------------------------------

def test_wilder_adx_steady_uptrend_is_100_with_plus_di_50():
    # TR=2, +DM=1, -DM=0 every bar -> +DI=100*14/28=50, -DI=0, DX=100.
    closes = [100 + t for t in range(60)]
    detail = bollinger_adx_signal_detail(_trend_rows(closes), 30, 2.5, 14, 25.0)
    assert detail.adx_last == pytest.approx(100.0)
    assert detail.plus_di_last == pytest.approx(50.0)
    assert detail.minus_di_last == pytest.approx(0.0)


def test_wilder_adx_steady_downtrend_minus_di_50():
    # Mirror image: H=C+2, L=C, -1/bar -> TR=2, -DM=1 -> -DI=50.
    closes = [200 - t for t in range(60)]
    detail = bollinger_adx_signal_detail(
        _trend_rows(closes, high_offset=2, low_offset=0), 30, 2.5, 14, 25.0)
    assert detail.adx_last == pytest.approx(100.0)
    assert detail.plus_di_last == pytest.approx(0.0)
    assert detail.minus_di_last == pytest.approx(50.0)


def test_wilder_adx_downtrend_true_range_asymmetry():
    # Same -1/bar closes but H=C, L=C-2: the low drops 3 below the
    # previous close, so TR=3, not 2, and -DI=100*14/42=100/3.
    # This pins Wilder's true range against a naive high-low range.
    closes = [200 - t for t in range(60)]
    detail = bollinger_adx_signal_detail(_trend_rows(closes), 30, 2.5, 14, 25.0)
    assert detail.adx_last == pytest.approx(100.0)
    assert detail.plus_di_last == pytest.approx(0.0)
    assert detail.minus_di_last == pytest.approx(100.0 / 3.0)


def test_wilder_adx_flat_market_adx_undefined_di_zero():
    closes = [500] * 60
    detail = bollinger_adx_signal_detail(_trend_rows(closes), 30, 2.5, 14, 25.0)
    assert detail.adx_last is None
    assert detail.plus_di_last == pytest.approx(0.0)
    assert detail.minus_di_last == pytest.approx(0.0)
    assert detail.action == "hold"


# ---------------------------------------------------------------------------
# Signal logic — gate order and strict thresholds
# ---------------------------------------------------------------------------

def test_signal_buy_when_all_three_conditions_hold():
    candles = _trend_rows(_buy_closes())
    detail = bollinger_adx_signal_detail(candles, 30, 2.5, 14, 25.0)
    assert detail.close_last > detail.bb_upper_last
    assert detail.adx_last > 25.0
    assert detail.plus_di_last > detail.minus_di_last
    assert detail.action == "buy"
    assert detail.reason == "bollinger_adx_buy"
    assert detail.closed_count == 51
    signal = bollinger_adx_signal(candles, 30, 2.5, 14, 25.0)
    assert (signal.action, signal.reason, signal.candle_ts) == (
        detail.action, detail.reason, detail.candle_ts)


def test_signal_hold_when_close_below_upper_band():
    detail = bollinger_adx_signal_detail(_trend_rows(_hold_closes()), 30, 2.5, 14, 25.0)
    assert detail.close_last < detail.bb_upper_last
    assert detail.adx_last > 25.0
    assert detail.plus_di_last > detail.minus_di_last
    assert detail.action == "hold"
    assert detail.reason == "no_bollinger_breakout"


def test_signal_hold_when_adx_exactly_at_threshold():
    # ADX is strictly above the threshold: at exactly ADX the gate fails.
    candles = _trend_rows(_buy_closes())
    detail = bollinger_adx_signal_detail(candles, 30, 2.5, 14, 25.0)
    assert detail.adx_last == pytest.approx(100.0)
    at_threshold = bollinger_adx_signal(candles, 30, 2.5, 14, detail.adx_last)
    assert at_threshold.action == "hold"
    assert at_threshold.reason == "adx_below_threshold"
    just_below = bollinger_adx_signal(
        candles, 30, 2.5, 14, detail.adx_last * 0.999)
    assert just_below.action == "buy"


def test_signal_hold_when_adx_below_threshold():
    detail = bollinger_adx_signal_detail(
        _trend_rows(_buy_closes()), 30, 2.5, 14, 150.0)
    assert detail.action == "hold"
    assert detail.reason == "adx_below_threshold"


def test_signal_hold_when_minus_di_dominates():
    detail = bollinger_adx_signal_detail(
        _rows_from_ohlc(_di_dominance_bars()), 30, 2.5, 14, 25.0)
    assert detail.close_last > detail.bb_upper_last
    assert detail.adx_last > 25.0
    assert detail.minus_di_last > detail.plus_di_last
    assert detail.action == "hold"
    assert detail.reason == "minus_di_dominates"


def test_signal_hold_when_adx_undefined():
    detail = bollinger_adx_signal_detail(
        _rows_from_ohlc(_adx_undefined_bars()), 30, 2.5, 14, 25.0)
    assert detail.close_last > detail.bb_upper_last
    assert detail.adx_last is None
    assert detail.action == "hold"
    assert detail.reason == "adx_undefined"


def test_signal_hold_on_insufficient_candles():
    candles = _trend_rows([100 + i for i in range(30)])
    detail = bollinger_adx_signal_detail(candles, 30, 2.5, 14, 25.0)
    assert detail.action == "hold"
    assert detail.reason == "insufficient_closed_candles"
    assert detail.sma30_last is None
    assert detail.adx_last is None
    assert detail.closed_count == 30


def test_signal_rejects_invalid_parameters():
    candles = _trend_rows(_buy_closes())
    with pytest.raises(ValueError):
        bollinger_adx_signal_detail(candles, 1, 2.5, 14, 25.0)
    with pytest.raises(ValueError):
        bollinger_adx_signal_detail(candles, 30, 2.5, 14, 0)
    with pytest.raises(ValueError):
        bollinger_adx_signal_detail(candles, 30, float("nan"), 14, 25.0)
    with pytest.raises(ValueError):
        bollinger_adx_signal_detail("not-a-list", 30, 2.5, 14, 25.0)


def test_signal_ignores_zero_volume_bar():
    # Observed behaviour: the signal uses OHLC only, like the backtest
    # script — a zero-volume confirmed bar does not change the signal.
    # Whether a traded-volume requirement belongs here is an open
    # audit question (see the audit brief).
    candles = _trend_rows(_buy_closes())
    baseline = bollinger_adx_signal_detail(candles, 30, 2.5, 14, 25.0)
    zero_volume = [list(row) for row in candles]
    zero_volume[len(zero_volume) // 2][5] = "0"
    changed = bollinger_adx_signal_detail(zero_volume, 30, 2.5, 14, 25.0)
    assert (changed.action, changed.reason) == (baseline.action, baseline.reason)
    assert changed.bb_upper_last == pytest.approx(baseline.bb_upper_last)
    assert changed.adx_last == pytest.approx(baseline.adx_last)


# ---------------------------------------------------------------------------
# Exit function (pure; not wired into the runtime yet)
# ---------------------------------------------------------------------------

def test_exit_triggers_when_close_below_sma30():
    closes = [100 + i for i in range(30)] + [50]
    triggered, reason = bollinger_adx_exit_signal(_trend_rows(closes))
    assert triggered is True
    assert reason == "bollinger_exit_below_sma30"


def test_exit_not_triggered_when_close_above_sma30():
    triggered, reason = bollinger_adx_exit_signal(_trend_rows(_buy_closes()))
    assert triggered is False
    assert reason == "bollinger_exit_not_triggered"


def test_exit_insufficient_candles():
    triggered, reason = bollinger_adx_exit_signal(
        _trend_rows([100 + i for i in range(10)]))
    assert triggered is False
    assert reason == "insufficient_closed_candles"


# ---------------------------------------------------------------------------
# Entry plan — fixed-percentage stop/target + equity cap
# ---------------------------------------------------------------------------

def _instrument():
    return SpotInstrument(
        inst_id="BTC-USDT", base_ccy="BTC", quote_ccy="USDT",
        tick_size=Decimal("0.1"), lot_size=Decimal("0.001"),
        min_size=Decimal("0.001"), state="live",
    )


def _plan_candles():
    rows = []
    for index, close in enumerate((100, 101, 102)):
        ts = BASE_TS + index * BAR_MS
        rows.append([str(ts), str(close), str(close + 2), str(close - 2),
                     str(close), "10", "1000", "1000", "1"])
    return list(reversed(rows))


def _fixed_pct_policy(**kwargs):
    values = dict(risk_budget_quote="175", max_notional_quote="9000",
                  stop_mode="fixed_pct", stop_pct="2", target_pct="6",
                  fee_bps="10", slippage_bps="10")
    values.update(kwargs)
    return EntryPlanPolicy(**values)


def _build_fixed_pct(**kwargs):
    candles = kwargs.pop("candles", _plan_candles())
    signal = kwargs.pop(
        "signal", SimpleNamespace(action="buy", candle_ts=BASE_TS + 2 * BAR_MS))
    return build_entry_plan(
        candles=candles, signal=signal, entry_price="100.0",
        instrument=_instrument(), policy=_fixed_pct_policy(),
        now_ms=BASE_TS + 3 * BAR_MS, bar_ms=BAR_MS, **kwargs)


def test_fixed_pct_plan_uses_2pct_stop_6pct_target():
    plan = _build_fixed_pct()
    assert plan["stop_method"] == "fixed_pct"
    assert plan["stop_loss"] == "98.0"
    assert plan["take_profit"] == "106.0"
    assert plan["reward_risk"] == "3"
    assert plan["stop_pct"] == "2"
    assert plan["target_pct"] == "6"
    assert plan["atr"] is None
    assert plan["risk_budget_effective_quote"] == "175"
    assert Decimal(plan["risk_to_stop_quote"]) <= Decimal("175")
    assert Decimal(plan["notional_quote"]) <= Decimal("9000")
    assert plan["orders_submitted"] == 0


def test_fixed_pct_plan_caps_risk_at_half_percent_of_equity():
    # 0.5% of 10,000 USDT equity is 50 — below the 175 global cap.
    plan = _build_fixed_pct(equity_quote="10000")
    assert Decimal(plan["risk_budget_effective_quote"]) == Decimal("50")
    assert plan["equity_quote"] == "10000"
    assert Decimal(plan["risk_to_stop_quote"]) <= Decimal("50")
    # 0.5% of 100,000 is 500 — the 175 global cap still binds.
    plan = _build_fixed_pct(equity_quote="100000")
    assert Decimal(plan["risk_budget_effective_quote"]) == Decimal("175")
    # Without equity the read-only runtime never passes it: the hard cap binds.
    plan = _build_fixed_pct()
    assert Decimal(plan["risk_budget_effective_quote"]) == Decimal("175")
    assert plan["equity_quote"] is None


def test_fixed_pct_plan_rejects_nonpositive_equity():
    with pytest.raises(EntryPlanError, match="equity_quote"):
        _build_fixed_pct(equity_quote="0")
    with pytest.raises(EntryPlanError, match="equity_quote"):
        _build_fixed_pct(equity_quote="-100")


def test_fixed_pct_plan_builds_without_atr_history():
    # No ATR is needed in fixed_pct mode: one closed candle is enough.
    # The 51-bar warm-up lives at the signal level, not the plan level.
    plan = _build_fixed_pct(candles=_plan_candles()[:1],
                            signal=SimpleNamespace(action="buy", candle_ts=BASE_TS + 2 * BAR_MS))
    assert plan["stop_loss"] == "98.0"
    assert plan["take_profit"] == "106.0"


@pytest.mark.parametrize("kwargs", [
    {"stop_mode": "bogus"},
    {"stop_pct": "0"},
    {"stop_pct": "100"},
    {"target_pct": "6", "stop_pct": "6"},
    {"target_pct": "2", "stop_pct": "6"},
    {"target_pct": "100"},
])
def test_policy_rejects_invalid_fixed_pct_parameters(kwargs):
    with pytest.raises(ValueError):
        _fixed_pct_policy(**kwargs)


def test_default_policy_stays_atr():
    policy = EntryPlanPolicy(risk_budget_quote="10", max_notional_quote="1000",
                             atr_period=2)
    assert policy.stop_mode == "atr"
    assert policy.stop_pct == Decimal("2")
    assert policy.target_pct == Decimal("6")
    plan = build_entry_plan(
        candles=_plan_candles(),
        signal=SimpleNamespace(action="buy", candle_ts=BASE_TS + 2 * BAR_MS),
        entry_price="110.0", instrument=_instrument(), policy=policy,
        now_ms=BASE_TS + 3 * BAR_MS, bar_ms=BAR_MS,
    )
    assert plan["stop_method"] == "atr_candidate"
    assert plan["atr"] == "4"


# ---------------------------------------------------------------------------
# Runtime integration — strategy dispatch, trace, replay
# ---------------------------------------------------------------------------

class BollingerFakeClient:
    """Two symbols: BTC buys on Lengan C, ETH holds (no jump)."""

    def __init__(self):
        self.calls = []
        self.series = {
            "BTC-USDT": _buy_closes(),
            "ETH-USDT": _hold_closes(),
        }

    def get_instruments(self):
        self.calls.append("instruments")
        return [{
            "instId": inst_id, "instType": "SPOT",
            "baseCcy": inst_id.split("-")[0], "quoteCcy": "USDT",
            "tickSz": "0.1", "lotSz": "0.001", "minSz": "0.001",
            "state": "live", "listTime": "1600000000000",
        } for inst_id in self.series]

    def get_tickers(self):
        self.calls.append("tickers")
        tickers = []
        for inst_id, closes in self.series.items():
            last = closes[-1]
            tickers.append({
                "instId": inst_id, "bidPx": str(last - 1), "askPx": str(float(last)),
                "volCcy24h": "5000000", "bidSz": "100", "askSz": "100",
                "ts": str(NOW_MS - 1000), "last": str(float(last)),
            })
        return tickers

    def get_candles(self, inst_id, bar, limit):
        self.calls.append(("candles", inst_id, bar, limit))
        closes = self.series[inst_id]
        latest = NOW_MS - BAR_MS
        rows = []
        for i, close in enumerate(reversed(closes)):
            ts = latest - i * BAR_MS
            rows.append([str(ts), str(close), str(close), str(close - 2),
                         str(close), "10", "1000", "1000", "1"])
        return rows


def _bollinger_runtime(tmp_path, client, *, name="runtime.sqlite3",
                       strategy="bollinger_adx", entry_plan_policy=None,
                       source_sha=SOURCE_SHA, equity_quote=None):
    state = StateStore(str(tmp_path / name))
    policy = RuntimePolicy(
        bar="4H", strategy=strategy, candle_limit=100,
        max_symbols_to_analyze=5, min_quote_volume=1_000_000,
        max_spread_pct=.5, min_volatility_pct=.1, max_volatility_pct=5,
        min_listing_age_days=30, min_data_points=51,
        entry_plan_policy=entry_plan_policy, equity_quote=equity_quote)
    clock = lambda: datetime.fromtimestamp(NOW_MS // 1000, tz=timezone.utc)
    return ReadOnlyRuntime(client, state, policy=policy, clock=clock,
                           source_sha=source_sha), state


def _stored_trace(state, result):
    stored = state.get_decision_trace(result["decision_trace"]["cycle_id"])
    assert stored is not None
    return DecisionTrace.from_dict(stored)


def _fixed_pct_entry_policy():
    return EntryPlanPolicy(
        risk_budget_quote=Decimal("175"), max_notional_quote=Decimal("9000"),
        stop_mode="fixed_pct", stop_pct=Decimal("2"), target_pct=Decimal("6"),
        fee_bps=Decimal("10"), slippage_bps=Decimal("10"),
    )


def test_runtime_bollinger_adx_signals_only_from_lengan_c(tmp_path):
    # C-02: a Bollinger candidate plan requires observed equity;
    # large equity leaves the 175 hard cap binding as before.
    runtime, state = _bollinger_runtime(
        tmp_path, BollingerFakeClient(),
        entry_plan_policy=_fixed_pct_entry_policy(),
        equity_quote=Decimal("1000000"))
    result = runtime.run_once()
    assert result["mode"] == "read_only_analysis"
    assert result["eligible_count"] == 2
    by_symbol = {s["instrument"]: s for s in result["signals"]}
    assert by_symbol["BTC-USDT"]["signal"] == "buy"
    assert by_symbol["ETH-USDT"]["signal"] == "hold"
    plan = by_symbol["BTC-USDT"]["candidate_entry_plan"]
    assert plan["stop_method"] == "fixed_pct"
    assert plan["stop_loss"] == "1057.5"
    assert plan["take_profit"] == "1143.7"
    # C-01/C-08: nominal RR is 3, but tick rounding (stop 1057.42 ->
    # 1057.5, target 1143.74 -> 1143.7) makes the actual ratio
    # 64.7 / 21.5; the headline reward_risk reports the actual one.
    assert Decimal(plan["reward_risk_nominal"]) == Decimal("3")
    assert Decimal(plan["reward_risk_effective"]) == pytest.approx(
        Decimal("64.7") / Decimal("21.5"), rel=Decimal("1e-20"))
    assert Decimal(plan["reward_risk"]) == Decimal(
        plan["reward_risk_effective"])
    assert by_symbol["ETH-USDT"]["candidate_entry_plan"] is None
    trace = _stored_trace(state, result)
    assert trace.config["strategy"] == "bollinger_adx"
    assert trace.config["bb_period"] == 30
    assert trace.config["adx_threshold"] == 25.0
    btc = trace.symbol("BTC-USDT")
    assert btc.gate("bollinger_adx_signal") is not None
    assert btc.gate("bollinger_adx_signal").value["action"] == "buy"
    assert btc.gate("ema_signal") is None
    eth = trace.symbol("ETH-USDT")
    assert eth.gate("bollinger_adx_signal") is not None
    assert eth.gate("bollinger_adx_signal").value["action"] == "hold"
    assert eth.gate("ema_signal") is None


def test_runtime_default_strategy_stays_ema(tmp_path):
    runtime, state = _bollinger_runtime(
        tmp_path, BollingerFakeClient(), strategy="ema")
    result = runtime.run_once()
    assert result["eligible_count"] == 2
    trace = _stored_trace(state, result)
    assert trace.config["strategy"] == "ema"
    for inst_id in ("BTC-USDT", "ETH-USDT"):
        symbol = trace.symbol(inst_id)
        assert symbol.gate("ema_signal") is not None
        assert symbol.gate("bollinger_adx_signal") is None


def test_runtime_bollinger_adx_is_deterministic(tmp_path):
    first, first_state = _bollinger_runtime(
        tmp_path, BollingerFakeClient(), name="first.sqlite3")
    second, second_state = _bollinger_runtime(
        tmp_path, BollingerFakeClient(), name="second.sqlite3")
    first_result = first.run_once()
    second_result = second.run_once()
    assert first_result["signals"] == second_result["signals"]
    first_trace = _stored_trace(first_state, first_result)
    second_trace = _stored_trace(second_state, second_result)
    for inst_id in ("BTC-USDT", "ETH-USDT"):
        assert (first_trace.symbol(inst_id).decision
                == second_trace.symbol(inst_id).decision)
        assert (first_trace.symbol(inst_id).gate("bollinger_adx_signal").value
                == second_trace.symbol(inst_id).gate("bollinger_adx_signal").value)


def test_trace_replay_reproduces_bollinger_adx_cycle(tmp_path):
    # C-02: a Bollinger candidate plan requires observed equity;
    # large equity leaves the 175 hard cap binding as before.
    runtime, state = _bollinger_runtime(
        tmp_path, BollingerFakeClient(),
        entry_plan_policy=_fixed_pct_entry_policy(),
        equity_quote=Decimal("1000000"))
    result = runtime.run_once()
    trace = _stored_trace(state, result)
    verdict = verify_trace_integrity(trace, expected_source_sha=SOURCE_SHA)
    assert verdict["status"] == "REPRODUCIBLE"
    assert verdict["mismatches"] == []
    replayed = replay_pipeline(
        instruments=trace.raw_instruments, tickers=trace.raw_tickers,
        candles=trace.raw_candles, policy=trace.config,
        now_ms=trace.now_ms, source_sha=trace.source_sha)
    assert replayed["not_reproducible"] == []
    comparison = compare_decisions(trace, replayed["trace"])
    assert comparison["mismatches"] == []
    assert comparison["checked"] == 2


def test_runtime_policy_rejects_invalid_strategy_config():
    with pytest.raises(ValueError):
        RuntimePolicy(strategy="bogus")
    with pytest.raises(ValueError):
        RuntimePolicy(strategy="bollinger_adx", bar="4H", min_data_points=50)
    with pytest.raises(ValueError):
        RuntimePolicy(bb_period=1)
    with pytest.raises(ValueError):
        RuntimePolicy(adx_threshold=0)
    # The default policy is unchanged: EMA, no Bollinger fields required.
    assert RuntimePolicy().strategy == "ema"
    assert RuntimePolicy().bb_period == 30
    assert RuntimePolicy().adx_threshold == 25.0


def test_legacy_trace_without_strategy_fields_replays_as_ema(tmp_path):
    # Traces written before the Bollinger+ADX strategy existed carry no
    # strategy fields and are EMA by construction. Stripping the fields
    # from a fresh EMA trace must still replay cleanly as EMA.
    runtime, state = _bollinger_runtime(
        tmp_path, BollingerFakeClient(), strategy="ema")
    result = runtime.run_once()
    trace = _stored_trace(state, result)
    legacy = DecisionTrace.from_dict(trace.to_dict())
    # A true legacy trace also lacks the C-05 schema marker; with the
    # marker present, missing strategy fields are rejected instead.
    for key in ("config_schema_version", "strategy", "bb_period",
                "bb_std_mult", "adx_period", "adx_threshold"):
        legacy.config.pop(key, None)
    replayed = replay_pipeline(
        instruments=legacy.raw_instruments, tickers=legacy.raw_tickers,
        candles=legacy.raw_candles, policy=legacy.config,
        now_ms=legacy.now_ms, source_sha=legacy.source_sha)
    assert replayed["not_reproducible"] == []
    assert replayed["trace"].config["strategy"] == "ema"
    comparison = compare_decisions(legacy, replayed["trace"])
    assert comparison["mismatches"] == []


# ---------------------------------------------------------------------------
# CLI — --strategy flag
# ---------------------------------------------------------------------------

def test_cli_analyze_once_passes_bollinger_strategy_to_runtime(monkeypatch, tmp_path):
    from nebula.cli import main
    from nebula.config import Settings

    captured = {}

    class FakeRuntime:
        def __init__(self, client, state, policy):
            captured["policy"] = policy

        def run_once(self):
            return {"mode": "read_only_analysis"}

    monkeypatch.setattr("sys.argv", [
        "nebula", "analyze-once", "--strategy", "bollinger_adx",
        "--bar", "4H", "--plan-risk-quote", "175",
        "--plan-max-notional-quote", "9000",
        "--db", str(tmp_path / "cli.sqlite3"),
    ])
    monkeypatch.setattr("nebula.cli.Settings.from_public_env", lambda: Settings())
    monkeypatch.setattr("nebula.cli.OkxDemoClient", lambda configured: object())
    monkeypatch.setattr("nebula.cli.StateStore", lambda path: "state")
    monkeypatch.setattr("nebula.cli.ReadOnlyRuntime", FakeRuntime)
    main()
    assert captured["policy"].strategy == "bollinger_adx"
    assert captured["policy"].bar == "4H"
    assert captured["policy"].entry_plan_policy.stop_mode == "fixed_pct"


def test_cli_analyze_once_defaults_to_ema(monkeypatch, tmp_path):
    from nebula.cli import main
    from nebula.config import Settings

    captured = {}

    class FakeRuntime:
        def __init__(self, client, state, policy):
            captured["policy"] = policy

        def run_once(self):
            return {"mode": "read_only_analysis"}

    monkeypatch.setattr("sys.argv", [
        "nebula", "analyze-once", "--db", str(tmp_path / "cli.sqlite3"),
    ])
    monkeypatch.setattr("nebula.cli.Settings.from_public_env", lambda: Settings())
    monkeypatch.setattr("nebula.cli.OkxDemoClient", lambda configured: object())
    monkeypatch.setattr("nebula.cli.StateStore", lambda path: "state")
    monkeypatch.setattr("nebula.cli.ReadOnlyRuntime", FakeRuntime)
    main()
    assert captured["policy"].strategy == "ema"
    assert captured["policy"].entry_plan_policy is None


def test_cli_preflight_passes_bollinger_strategy_and_fixed_pct_plan(monkeypatch, tmp_path):
    from nebula.cli import main
    from nebula.config import Settings

    calls = {}

    def run_preflight(client, state, configured, *, bar, strategy,
                      entry_plan_policy):
        calls.update({
            "bar": bar, "strategy": strategy,
            "stop_mode": entry_plan_policy.stop_mode,
        })
        return {"mode": "read_only_candidate_risk_preflight",
                "status": "no_candidate", "orders_enabled": False,
                "order_submission_attempts": 0}

    monkeypatch.setattr("sys.argv", [
        "nebula", "preflight-once", "--strategy", "bollinger_adx",
        "--bar", "4H", "--plan-risk-quote", "175",
        "--plan-max-notional-quote", "9000",
        "--db", str(tmp_path / "cli.sqlite3"),
    ])
    monkeypatch.setattr("nebula.cli.Settings.from_env", lambda: Settings())
    monkeypatch.setattr("nebula.cli.OkxDemoClient", lambda configured: object())
    monkeypatch.setattr("nebula.cli.StateStore", lambda path: "state")
    monkeypatch.setattr("nebula.preflight.run_read_only_preflight", run_preflight)
    main()
    assert calls == {"bar": "4H", "strategy": "bollinger_adx",
                     "stop_mode": "fixed_pct"}
