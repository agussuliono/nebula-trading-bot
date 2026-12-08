"""Re-audit fixes for PR #36 (Lengan C) — findings C-01/C-04/C-05/
C-06/C-07/C-08 from the independent audit (GO BERSYARAT 8,3/10).

- C-01/C-08: reported reward/risk must be the ACTUAL ratio after tick
  rounding, with nominal and effective reported as separate fields.
- C-04: CLI must reject --strategy bollinger_adx outside
  analyze-once/preflight-once and with --bar other than 4H.
- C-05: policy_config carries a schema-version marker; a trace with
  the marker but missing strategy fields is rejected fail-closed,
  while a legacy trace without the marker still defaults to EMA.
- C-06: full-series numerical fidelity fixture against the backtest
  script's indicator logic (transcribed with attribution, anchored
  to values produced by running the real script).
- C-07: a zero-volume signal candle must be rejected at the runtime
  validation layer for Bollinger+ADX (EMA behaviour unchanged).
"""
import math
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

from nebula.decision_trace import (
    DecisionTrace, GateResult, _policy_from_config,
    check_gate_completeness, compare_decisions, policy_config,
    replay_pipeline, verify_trace_integrity,
)
from nebula.entry_plan import EntryPlanPolicy, build_entry_plan
from nebula.instruments import SpotInstrument
from nebula.runtime import ReadOnlyRuntime, RuntimePolicy
from nebula.state import StateStore
from nebula.strategy import _adx_di, bollinger_bands

BAR_MS = 14_400_000  # 4H
BASE_TS = 1_700_000_000_000
NOW_MS = 1_800_000_000_000
SOURCE_SHA = "a26a70b700bce56860546fd56f796076023c4611"


# ---------------------------------------------------------------------------
# C-01 / C-08 — reward/risk nominal vs effective after tick rounding
# ---------------------------------------------------------------------------

def _instrument(tick="0.1", lot="0.001"):
    return SpotInstrument(
        inst_id="BTC-USDT", base_ccy="BTC", quote_ccy="USDT",
        tick_size=Decimal(tick), lot_size=Decimal(lot),
        min_size=Decimal(lot), state="live",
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


def test_fixed_pct_reward_risk_effective_after_tick_rounding():
    # Auditor example shape: tick 0.3 does not divide the 2%/6%
    # distances. Entry 99.9 is tick-aligned (100 would be rejected by
    # the pre-existing tick-alignment validation): raw stop 97.902
    # rounds UP to 98.1, raw target 105.894 rounds DOWN to 105.6.
    # Actual reward/risk = 5.7 / 1.8 = 3.1666..., not the nominal 3.
    plan = build_entry_plan(
        candles=_plan_candles(),
        signal=SimpleNamespace(action="buy", candle_ts=BASE_TS + 2 * BAR_MS),
        entry_price="99.9", instrument=_instrument(tick="0.3"),
        policy=_fixed_pct_policy(risk_budget_quote="50"),
        now_ms=BASE_TS + 3 * BAR_MS, bar_ms=BAR_MS)
    assert plan["stop_loss"] == "98.1"
    assert plan["take_profit"] == "105.6"
    assert Decimal(plan["reward_risk_nominal"]) == Decimal("3")
    effective = Decimal(plan["reward_risk_effective"])
    assert effective == pytest.approx(Decimal("5.7") / Decimal("1.8"),
                                      rel=Decimal("1e-20"))
    assert effective != Decimal("3")
    # The headline reward_risk is the actual (effective) ratio.
    assert Decimal(plan["reward_risk"]) == effective
    # Sizing uses the ACTUAL stop plus fee/slippage, quantity floored
    # to lotSz: money risk never exceeds the budget, and one more lot
    # would breach it (risk-bound, not notional-bound).
    entry = Decimal(plan["entry_price"])
    stop = Decimal(plan["stop_loss"])
    size = Decimal(plan["size"])
    risk_per_unit = (entry * Decimal("1.001")
                     - stop * Decimal("0.999") * Decimal("0.999"))
    assert Decimal(plan["risk_to_stop_quote"]) == size * risk_per_unit
    assert Decimal(plan["risk_to_stop_quote"]) <= Decimal("50")
    assert size % Decimal("0.001") == 0
    assert (size + Decimal("0.001")) * risk_per_unit > Decimal("50")
    assert Decimal(plan["notional_quote"]) <= Decimal("9000")


def test_fixed_pct_reward_risk_nominal_equals_effective_on_exact_tick():
    plan = build_entry_plan(
        candles=_plan_candles(),
        signal=SimpleNamespace(action="buy", candle_ts=BASE_TS + 2 * BAR_MS),
        entry_price="100.0", instrument=_instrument(tick="0.1"),
        policy=_fixed_pct_policy(),
        now_ms=BASE_TS + 3 * BAR_MS, bar_ms=BAR_MS)
    assert plan["stop_loss"] == "98.0"
    assert plan["take_profit"] == "106.0"
    assert Decimal(plan["reward_risk_nominal"]) == Decimal("3")
    assert Decimal(plan["reward_risk_effective"]) == Decimal("3")
    assert Decimal(plan["reward_risk"]) == Decimal("3")


def test_atr_reward_risk_effective_after_tick_rounding():
    # ATR mode: nominal reward/risk 2.5, but the floored target makes
    # the actual ratio smaller. ATR = (4.1 + 4.0) / 2 = 4.05, entry
    # 110.1 tick 0.3: raw stop 102.0 (aligned), distance 8.1, raw
    # target 130.35 floors to 130.2, effective = 20.1 / 8.1 < 2.5.
    bars = [(100, 102, 98, 100), (100, 103.1, 99.0, 101),
            (101, 104, 100, 102)]
    rows = []
    for index, (open_px, high, low, close) in enumerate(bars):
        ts = BASE_TS + index * BAR_MS
        rows.append([str(ts), str(open_px), str(high), str(low), str(close),
                     "10", "1000", "1000", "1"])
    policy = EntryPlanPolicy(
        risk_budget_quote="175", max_notional_quote="9000", atr_period=2,
        stop_atr_multiple="2", reward_risk="2.5",
        fee_bps="10", slippage_bps="10")
    plan = build_entry_plan(
        candles=list(reversed(rows)),
        signal=SimpleNamespace(action="buy", candle_ts=BASE_TS + 2 * BAR_MS),
        entry_price="110.1", instrument=_instrument(tick="0.3"),
        policy=policy, now_ms=BASE_TS + 3 * BAR_MS, bar_ms=BAR_MS)
    assert plan["stop_method"] == "atr_candidate"
    assert plan["stop_loss"] == "102.0"
    assert plan["take_profit"] == "130.2"
    assert Decimal(plan["reward_risk_nominal"]) == Decimal("2.5")
    effective = Decimal(plan["reward_risk_effective"])
    assert effective == pytest.approx(Decimal("20.1") / Decimal("8.1"),
                                      rel=Decimal("1e-20"))
    assert effective < Decimal("2.5")
    assert Decimal(plan["reward_risk"]) == effective
    assert Decimal(plan["risk_to_stop_quote"]) <= Decimal("175")


# ---------------------------------------------------------------------------
# C-04 — CLI strategy guard
# ---------------------------------------------------------------------------

def _run_cli(monkeypatch, argv):
    from nebula.cli import main
    monkeypatch.setattr("sys.argv", argv)
    # Any touch of state/client/settings on a rejected invocation is a
    # failure: the guard must fire before dispatch.
    def _boom(*args, **kwargs):
        raise AssertionError("rejected CLI invocation touched state/client")
    monkeypatch.setattr("nebula.cli.StateStore", _boom)
    monkeypatch.setattr("nebula.cli.OkxDemoClient", _boom)
    main()


@pytest.mark.parametrize("argv", [
    ["nebula", "orchestrate-once", "--strategy", "bollinger_adx",
     "--bar", "4H"],
    ["nebula", "orchestrate-once", "--strategy", "bollinger_adx",
     "--bar", "4H", "--execute-demo"],
    ["nebula", "backtest", "--strategy", "bollinger_adx", "--bar", "4H",
     "--data", "x.csv"],
    ["nebula", "verify-demo-once", "--strategy", "bollinger_adx",
     "--bar", "4H"],
    ["nebula", "emergency-status", "--strategy", "bollinger_adx",
     "--bar", "4H"],
    ["nebula", "analyze-once", "--strategy", "bollinger_adx",
     "--bar", "1H"],
    ["nebula", "analyze-once", "--strategy", "bollinger_adx",
     "--bar", "1D"],
    ["nebula", "preflight-once", "--strategy", "bollinger_adx",
     "--bar", "1H", "--plan-risk-quote", "175",
     "--plan-max-notional-quote", "9000"],
])
def test_cli_rejects_bollinger_adx_outside_frozen_scope(monkeypatch, argv):
    with pytest.raises(SystemExit) as excinfo:
        _run_cli(monkeypatch, argv)
    assert excinfo.value.code == 2


def test_cli_ema_any_bar_still_legal(monkeypatch, tmp_path):
    from nebula.cli import main
    from nebula.config import Settings

    captured = {}

    class FakeRuntime:
        def __init__(self, client, state, policy):
            captured["policy"] = policy

        def run_once(self):
            return {"mode": "read_only_analysis"}

    monkeypatch.setattr("sys.argv", [
        "nebula", "analyze-once", "--strategy", "ema", "--bar", "1H",
        "--db", str(tmp_path / "cli.sqlite3"),
    ])
    monkeypatch.setattr("nebula.cli.Settings.from_public_env", lambda: Settings())
    monkeypatch.setattr("nebula.cli.OkxDemoClient", lambda configured: object())
    monkeypatch.setattr("nebula.cli.StateStore", lambda path: "state")
    monkeypatch.setattr("nebula.cli.ReadOnlyRuntime", FakeRuntime)
    main()
    assert captured["policy"].strategy == "ema"
    assert captured["policy"].bar == "1H"


# ---------------------------------------------------------------------------
# Shared runtime fixture (C-05 / C-07)
# ---------------------------------------------------------------------------

def _buy_closes():
    return [1000 + i for i in range(50)] + [1079]


def _hold_closes():
    return [1000 + i for i in range(51)]


class _FakeClient:
    """BTC buys on Lengan C, ETH holds. ``zero_volume_last`` zeroes
    the volume of BTC's latest closed (signal) candle."""

    def __init__(self, *, btc_closes=None, zero_volume_last=False):
        self.series = {
            "BTC-USDT": btc_closes if btc_closes is not None else _buy_closes(),
            "ETH-USDT": _hold_closes(),
        }
        self.zero_volume_last = zero_volume_last

    def get_instruments(self):
        return [{
            "instId": inst_id, "instType": "SPOT",
            "baseCcy": inst_id.split("-")[0], "quoteCcy": "USDT",
            "tickSz": "0.1", "lotSz": "0.001", "minSz": "0.001",
            "state": "live", "listTime": "1600000000000",
        } for inst_id in self.series]

    def get_tickers(self):
        tickers = []
        for inst_id, closes in self.series.items():
            last = closes[-1]
            tickers.append({
                "instId": inst_id, "bidPx": str(last - 1),
                "askPx": str(float(last)), "volCcy24h": "5000000",
                "bidSz": "100", "askSz": "100",
                "ts": str(NOW_MS - 1000), "last": str(float(last)),
            })
        return tickers

    def get_candles(self, inst_id, bar, limit):
        closes = self.series[inst_id]
        latest = NOW_MS - BAR_MS
        rows = []
        for i, close in enumerate(reversed(closes)):
            ts = latest - i * BAR_MS
            volume = "10"
            if self.zero_volume_last and inst_id == "BTC-USDT" and i == 0:
                volume = "0"
            rows.append([str(ts), str(close), str(close), str(close - 2),
                         str(close), volume, "1000", "1000", "1"])
        return rows


def _runtime(tmp_path, client, *, name="runtime.sqlite3",
             strategy="bollinger_adx"):
    state = StateStore(str(tmp_path / name))
    policy = RuntimePolicy(
        bar="4H", strategy=strategy, candle_limit=100,
        max_symbols_to_analyze=5, min_quote_volume=1_000_000,
        max_spread_pct=.5, min_volatility_pct=.1, max_volatility_pct=5,
        min_listing_age_days=30, min_data_points=51)
    clock = lambda: datetime.fromtimestamp(NOW_MS // 1000, tz=timezone.utc)
    return ReadOnlyRuntime(client, state, policy=policy, clock=clock,
                           source_sha=SOURCE_SHA), state


def _stored_trace(state, result):
    stored = state.get_decision_trace(result["decision_trace"]["cycle_id"])
    assert stored is not None
    return DecisionTrace.from_dict(stored)


# ---------------------------------------------------------------------------
# C-05 — config schema marker: legacy vs new-schema trace
# ---------------------------------------------------------------------------

def test_policy_config_carries_schema_marker():
    config = policy_config(RuntimePolicy(strategy="bollinger_adx", bar="4H"))
    assert config["config_schema_version"] == 2
    assert config["strategy"] == "bollinger_adx"
    assert policy_config(RuntimePolicy())["config_schema_version"] == 2


def test_policy_from_config_legacy_without_marker_defaults_ema():
    config = policy_config(RuntimePolicy(strategy="bollinger_adx", bar="4H"))
    for key in ("config_schema_version", "strategy", "bb_period",
                "bb_std_mult", "adx_period", "adx_threshold"):
        config.pop(key)
    policy = _policy_from_config(config)
    assert policy.strategy == "ema"
    assert policy.bb_period == 30


def test_policy_from_config_pre_marker_bollinger_fields_still_read():
    # PR #36 traces: strategy fields present, no schema marker yet.
    config = policy_config(RuntimePolicy(strategy="bollinger_adx", bar="4H"))
    config.pop("config_schema_version")
    policy = _policy_from_config(config)
    assert policy.strategy == "bollinger_adx"


def test_policy_from_config_new_schema_missing_strategy_rejected():
    config = policy_config(RuntimePolicy(strategy="bollinger_adx", bar="4H"))
    del config["strategy"]
    with pytest.raises(ValueError, match="strategy"):
        _policy_from_config(config)


@pytest.mark.parametrize("field", ["bb_period", "bb_std_mult",
                                   "adx_period", "adx_threshold"])
def test_policy_from_config_new_schema_missing_bb_field_rejected(field):
    config = policy_config(RuntimePolicy(strategy="bollinger_adx", bar="4H"))
    del config[field]
    with pytest.raises(ValueError, match=field):
        _policy_from_config(config)


@pytest.mark.parametrize("marker", ["2", 0, 1, 3, True, 2.0, None])
def test_policy_from_config_unknown_schema_marker_rejected(marker):
    config = policy_config(RuntimePolicy(strategy="bollinger_adx", bar="4H"))
    config["config_schema_version"] = marker
    with pytest.raises(ValueError, match="config_schema_version"):
        _policy_from_config(config)


def test_legacy_ema_trace_without_marker_reproducible(tmp_path):
    runtime, state = _runtime(tmp_path, _FakeClient(), strategy="ema")
    trace = _stored_trace(state, runtime.run_once())
    legacy = DecisionTrace.from_dict(trace.to_dict())
    for key in ("config_schema_version", "strategy", "bb_period",
                "bb_std_mult", "adx_period", "adx_threshold"):
        legacy.config.pop(key, None)
    verdict = verify_trace_integrity(legacy, expected_source_sha=SOURCE_SHA)
    assert verdict["status"] == "REPRODUCIBLE"
    assert verdict["mismatches"] == []


def test_new_schema_trace_missing_strategy_not_reproducible(tmp_path):
    runtime, state = _runtime(tmp_path, _FakeClient())
    trace = _stored_trace(state, runtime.run_once())
    assert trace.config["config_schema_version"] == 2
    tampered = DecisionTrace.from_dict(trace.to_dict())
    del tampered.config["strategy"]
    verdict = verify_trace_integrity(tampered, expected_source_sha=SOURCE_SHA)
    assert verdict["status"] == "NOT_REPRODUCIBLE"
    assert any("strategy" in (m.get("detail") or "")
               for m in verdict["mismatches"])


def test_new_schema_complete_trace_reproducible(tmp_path):
    runtime, state = _runtime(tmp_path, _FakeClient())
    trace = _stored_trace(state, runtime.run_once())
    verdict = verify_trace_integrity(trace, expected_source_sha=SOURCE_SHA)
    assert verdict["status"] == "REPRODUCIBLE"
    assert verdict["mismatches"] == []
    replayed = replay_pipeline(
        instruments=trace.raw_instruments, tickers=trace.raw_tickers,
        candles=trace.raw_candles, policy=trace.config,
        now_ms=trace.now_ms, source_sha=trace.source_sha)
    assert compare_decisions(trace, replayed["trace"])["mismatches"] == []


# ---------------------------------------------------------------------------
# C-07 — zero-volume signal candle rejected at runtime validation
# ---------------------------------------------------------------------------

def test_runtime_bollinger_zero_volume_signal_candle_rejected(tmp_path):
    # 52 closes, latest (signal) candle volume zero: 51 valid traded
    # candles still satisfy data_points, so only the signal-candle
    # traded check can stop the buy.
    client = _FakeClient(btc_closes=[999] + _buy_closes(),
                         zero_volume_last=True)
    runtime, state = _runtime(tmp_path, client)
    result = runtime.run_once()
    by_symbol = {s["instrument"]: s for s in result["signals"]}
    assert "BTC-USDT" not in by_symbol
    assert result["eligible_count"] == 1
    rejected = {r["instrument"]: r for r in result["data_quality_rejected"]}
    assert rejected["BTC-USDT"]["reason"] == "signal_candle_not_traded"
    trace = _stored_trace(state, result)
    btc = trace.symbol("BTC-USDT")
    gate = btc.gate("signal_candle_traded")
    assert gate is not None and gate.passed is False
    assert gate.value is False
    assert btc.gate("data_points").passed is True
    assert btc.gate("bollinger_adx_signal") is None
    assert btc.decision == "blocked"
    eth = trace.symbol("ETH-USDT")
    assert eth.gate("signal_candle_traded").passed is True
    verdict = verify_trace_integrity(trace, expected_source_sha=SOURCE_SHA)
    assert verdict["status"] == "REPRODUCIBLE"
    assert verdict["mismatches"] == []


def test_runtime_bollinger_traded_signal_candle_still_buys(tmp_path):
    client = _FakeClient(btc_closes=[999] + _buy_closes(),
                         zero_volume_last=False)
    runtime, state = _runtime(tmp_path, client)
    result = runtime.run_once()
    by_symbol = {s["instrument"]: s for s in result["signals"]}
    assert by_symbol["BTC-USDT"]["signal"] == "buy"
    trace = _stored_trace(state, result)
    assert trace.symbol("BTC-USDT").gate("signal_candle_traded").passed is True
    verdict = verify_trace_integrity(trace, expected_source_sha=SOURCE_SHA)
    assert verdict["status"] == "REPRODUCIBLE"


def test_runtime_ema_zero_volume_signal_candle_unchanged(tmp_path):
    # EMA behaviour must not change: no signal_candle_traded gate, the
    # symbol stays eligible exactly as before this fix.
    client = _FakeClient(btc_closes=[999] + _buy_closes(),
                         zero_volume_last=True)
    runtime, state = _runtime(tmp_path, client, strategy="ema")
    result = runtime.run_once()
    assert result["eligible_count"] == 2
    trace = _stored_trace(state, result)
    btc = trace.symbol("BTC-USDT")
    assert btc.gate("signal_candle_traded") is None
    assert btc.gate("ema_signal") is not None
    verdict = verify_trace_integrity(trace, expected_source_sha=SOURCE_SHA)
    assert verdict["status"] == "REPRODUCIBLE"


def test_signal_candle_traded_gate_tamper_detected(tmp_path):
    client = _FakeClient(btc_closes=[999] + _buy_closes(),
                         zero_volume_last=True)
    runtime, state = _runtime(tmp_path, client)
    trace = _stored_trace(state, runtime.run_once())
    tampered = DecisionTrace.from_dict(trace.to_dict())
    btc = tampered.symbol("BTC-USDT")
    btc.gates = [
        GateResult("signal_candle_traded", True, True, None, "bool", "")
        if g.gate == "signal_candle_traded" else g
        for g in btc.gates
    ]
    verdict = verify_trace_integrity(tampered, expected_source_sha=SOURCE_SHA)
    assert verdict["status"] == "NOT_REPRODUCIBLE"
    assert any(m.get("gate") == "signal_candle_traded"
               for m in verdict["mismatches"])


def test_signal_candle_traded_gate_completeness(tmp_path):
    runtime, state = _runtime(tmp_path, _FakeClient())
    trace = _stored_trace(state, runtime.run_once())
    stripped = DecisionTrace.from_dict(trace.to_dict())
    btc = stripped.symbol("BTC-USDT")
    btc.gates = [g for g in btc.gates if g.gate != "signal_candle_traded"]
    mismatches = check_gate_completeness(stripped)
    assert any(m["kind"] == "missing_required_gate"
               and m["gate"] == "signal_candle_traded"
               for m in mismatches)
    # The gate must never appear on an EMA trace.
    runtime, state = _runtime(tmp_path, _FakeClient(), name="ema.sqlite3",
                              strategy="ema")
    ema_trace = _stored_trace(state, runtime.run_once())
    ema_trace.symbol("BTC-USDT").gates.append(GateResult(
        "signal_candle_traded", True, True, None, "bool", ""))
    mismatches = check_gate_completeness(ema_trace)
    assert any(m["kind"] == "unexpected_gate"
               and m["gate"] == "signal_candle_traded"
               for m in mismatches)


# ---------------------------------------------------------------------------
# C-06 — full-series fidelity vs the backtest script
#
# Reference logic transcribed from
# hidden_files/backtest-head-to-head-2026-12-08.py add_indicators()
# (lines 149-183), NaN -> None, pandas rolling(30).mean()/std(ddof=1)
# expanded by hand. The transcription and the implementation were
# both compared against the REAL script (system python + pandas
# 2.1.4) on this exact fixture on 2026-12-08: ADX/+DI/-DI max abs
# diff 0.0, SMA30 2.8e-14, upper band 8.1e-13 (pandas rolling float
# noise). Anchor values below were produced by that script run and
# are locked here so the fixture cannot drift from the script even
# though CI has no pandas and no access to the script.
# ---------------------------------------------------------------------------

def _fidelity_bars():
    """120 deterministic OHLC bars: flat (DX undefined past warm-up),
    uptrend (ADX seeds from first 14 valid DX), downtrend, choppy."""
    bars = []
    prev_close = 100.0
    for _ in range(20):
        bars.append((100.0, 100.0, 100.0, 100.0))
    close = 100.0
    for _ in range(40):
        close += 1.0
        bars.append((prev_close, close, close - 2.0, close))
        prev_close = close
    for _ in range(20):
        close -= 1.5
        bars.append((prev_close, close + 2.0, close, close))
        prev_close = close
    state = 12345
    for _ in range(40):
        state = (1103515245 * state + 12345) % (2 ** 31)
        delta = ((state >> 8) % 200 - 100) / 25.0
        close = prev_close + delta
        high = max(prev_close, close) + ((state >> 3) % 50) / 50.0
        low = min(prev_close, close) - ((state >> 5) % 50) / 50.0
        bars.append((prev_close, high, low, close))
        prev_close = close
    return bars


def _reference_series(highs, lows, closes):
    """Backtest add_indicators transcription (see header note)."""
    n = len(closes)
    sma = [None] * n
    upper = [None] * n
    for i in range(29, n):
        window = closes[i - 29:i + 1]
        mean = sum(window) / 30
        var = sum((x - mean) ** 2 for x in window) / 29
        sma[i] = mean
        upper[i] = mean + 2.5 * math.sqrt(var)
    tr = [0.0] * n
    plus_dm = [0.0] * n
    minus_dm = [0.0] * n
    for i in range(1, n):
        tr[i] = max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]),
                    abs(lows[i] - closes[i - 1]))
        up = highs[i] - highs[i - 1]
        dn = lows[i - 1] - lows[i]
        plus_dm[i] = up if (up > dn and up > 0) else 0.0
        minus_dm[i] = dn if (dn > up and dn > 0) else 0.0

    def wilder_sum(x, period=14):
        out = [None] * n
        if n <= period:
            return out
        out[period] = sum(x[1:period + 1])
        for i in range(period + 1, n):
            out[i] = out[i - 1] - out[i - 1] / period + x[i]
        return out

    str_ = wilder_sum(tr)
    sp = wilder_sum(plus_dm)
    sm = wilder_sum(minus_dm)
    pdi = [None] * n
    mdi = [None] * n
    dx = [None] * n
    for i in range(n):
        if str_[i] is not None and str_[i] > 0:
            pdi[i] = 100 * sp[i] / str_[i]
            mdi[i] = 100 * sm[i] / str_[i]
            if pdi[i] + mdi[i] > 0:
                dx[i] = 100 * abs(pdi[i] - mdi[i]) / (pdi[i] + mdi[i])
    adx = [None] * n
    idx = [i for i in range(n) if dx[i] is not None]
    if len(idx) > 14:
        first = idx[13]
        adx[first] = sum(dx[i] for i in idx[:14]) / 14
        for k in range(first + 1, n):
            if dx[k] is not None and adx[k - 1] is not None:
                adx[k] = adx[k - 1] - adx[k - 1] / 14 + dx[k] / 14
    return sma, upper, pdi, mdi, dx, adx


def _assert_series_equal(actual, expected, *, tol=1e-12):
    assert len(actual) == len(expected)
    for i, (a, e) in enumerate(zip(actual, expected)):
        if e is None:
            assert a is None, f"index {i}: expected None, got {a!r}"
        else:
            assert a is not None, f"index {i}: expected {e!r}, got None"
            assert a == pytest.approx(e, rel=tol, abs=tol), (
                f"index {i}: {a!r} != {e!r}")


def test_indicator_series_matches_backtest_reference_full_series():
    bars = _fidelity_bars()
    highs = [b[1] for b in bars]
    lows = [b[2] for b in bars]
    closes = [b[3] for b in bars]
    sma, upper, pdi, mdi, dx, adx = _reference_series(highs, lows, closes)
    # Fixture shape: DX undefined in the middle of the series (flat
    # prefix past the Wilder warm-up), first valid DX at index 21,
    # ADX seeds at the 14th valid DX (index 34), not at index 27.
    assert [i for i in range(14, len(bars)) if dx[i] is None] == \
        [14, 15, 16, 17, 18, 19, 20]
    assert next(i for i, v in enumerate(dx) if v is not None) == 21
    assert next(i for i, v in enumerate(adx) if v is not None) == 34
    impl_adx, impl_pdi, impl_mdi = _adx_di(highs, lows, closes, 14)
    _assert_series_equal(impl_pdi, pdi)
    _assert_series_equal(impl_mdi, mdi)
    _assert_series_equal(impl_adx, adx)
    impl_sma = [None] * len(bars)
    impl_upper = [None] * len(bars)
    for i in range(29, len(bars)):
        impl_sma[i], impl_upper[i] = bollinger_bands(closes[:i + 1], 30, 2.5)
    _assert_series_equal(impl_sma, sma)
    _assert_series_equal(impl_upper, upper)


def test_indicator_series_anchored_to_real_backtest_script_values():
    # Values produced by running the real backtest script's
    # add_indicators (pandas) on this fixture; locked verbatim.
    bars = _fidelity_bars()
    highs = [b[1] for b in bars]
    lows = [b[2] for b in bars]
    closes = [b[3] for b in bars]
    adx, pdi, mdi = _adx_di(highs, lows, closes, 14)
    anchors = {
        # index: (sma30, bb_upper, +DI, -DI, ADX)
        29: (101.83333333333333, 109.65911227807449,
             46.49776481980447, 0.0, None),
        40: (107.7, 125.87242606163298, 48.971916700966524, 0.0, 100.0),
        79: (128.0, 150.8493001477371,
             11.295468745576647, 57.325380087547785, 58.19981520961304),
        119: (96.19733333333333, 106.35281200873004,
              16.947158724431183, 33.14873451223119, 38.87921684126322),
    }
    for i, (exp_sma, exp_upper, exp_pdi, exp_mdi, exp_adx) in anchors.items():
        sma, upper = bollinger_bands(closes[:i + 1], 30, 2.5)
        assert sma == pytest.approx(exp_sma, rel=1e-12, abs=1e-12)
        assert upper == pytest.approx(exp_upper, rel=1e-12, abs=1e-12)
        assert pdi[i] == pytest.approx(exp_pdi, rel=1e-12, abs=1e-12)
        assert mdi[i] == pytest.approx(exp_mdi, rel=1e-12, abs=1e-12)
        if exp_adx is None:
            assert adx[i] is None
        else:
            assert adx[i] == pytest.approx(exp_adx, rel=1e-12, abs=1e-12)
    # DI undefined while smoothed TR is zero (flat prefix), then
    # exactly 0.0 on the first traded bar where both DMs are zero.
    assert pdi[19] is None and mdi[19] is None
    assert pdi[20] == 0.0 and mdi[20] == 0.0


def test_adx_seed_requires_more_than_14_valid_dx():
    # Backtest: `if len(idx) > 14` — exactly 14 valid DX values seed
    # no ADX at all; the 15th valid DX allows the seed at idx[13].
    bars = _fidelity_bars()
    for count, expect_seeded in ((35, False), (36, True)):
        sliced = bars[:count]
        highs = [b[1] for b in sliced]
        lows = [b[2] for b in sliced]
        closes = [b[3] for b in sliced]
        _, _, _, _, dx, ref_adx = _reference_series(highs, lows, closes)
        assert sum(1 for v in dx if v is not None) == count - 21
        impl_adx, _, _ = _adx_di(highs, lows, closes, 14)
        _assert_series_equal(impl_adx, ref_adx)
        if expect_seeded:
            assert impl_adx[34] == pytest.approx(100.0)
        else:
            assert all(v is None for v in impl_adx)


# ---------------------------------------------------------------------------
# C-04 (reaudit) — RuntimePolicy itself locks bollinger_adx to 4H
# ---------------------------------------------------------------------------

def test_runtime_policy_bollinger_adx_requires_4h_bar():
    # The CLI guard was exact, but the policy object itself accepted
    # the frozen strategy on any bar programmatically.
    with pytest.raises(ValueError, match="4H"):
        RuntimePolicy(strategy="bollinger_adx", bar="1H")
    with pytest.raises(ValueError, match="4H"):
        RuntimePolicy(strategy="bollinger_adx", bar="1D")
    assert RuntimePolicy(strategy="bollinger_adx", bar="4H").bar == "4H"
    # EMA is unchanged on every supported bar.
    for bar in ("1H", "4H", "1D"):
        assert RuntimePolicy(strategy="ema", bar=bar).strategy == "ema"
    assert RuntimePolicy().strategy == "ema"
    assert RuntimePolicy().bar == "1H"


def test_policy_from_config_bollinger_wrong_bar_rejected():
    # A stored config claiming bollinger_adx on 1H cannot be replayed
    # faithfully — the policy rebuild must reject it, not run it.
    config = policy_config(RuntimePolicy(strategy="bollinger_adx", bar="4H"))
    config["bar"] = "1H"
    with pytest.raises(ValueError, match="4H"):
        _policy_from_config(config)


# ---------------------------------------------------------------------------
# C-05 (reaudit) — era evidence beyond the in-config marker
# ---------------------------------------------------------------------------

_STRATEGY_IDENTITY_KEYS = ("config_schema_version", "strategy", "bb_period",
                           "bb_std_mult", "adx_period", "adx_threshold")


def _era_kinds(verdict):
    return [m["kind"] for m in verdict["mismatches"]
            if m["kind"].startswith("strategy_era")]


def test_marker_and_strategy_fields_removed_together_fail_closed(tmp_path):
    # The reaudit hole: marker AND strategy identity deleted together
    # must not read as legacy EMA when the trace still carries
    # new-era artifacts (Bollinger gates on progressed symbols).
    runtime, state = _runtime(tmp_path, _FakeClient())
    trace = _stored_trace(state, runtime.run_once())
    assert trace.symbol("BTC-USDT").gate("bollinger_adx_signal") is not None
    tampered = DecisionTrace.from_dict(trace.to_dict())
    for key in _STRATEGY_IDENTITY_KEYS:
        tampered.config.pop(key, None)
    verdict = verify_trace_integrity(tampered, expected_source_sha=SOURCE_SHA)
    assert verdict["status"] == "NOT_REPRODUCIBLE"
    assert "strategy_era_unidentified" in _era_kinds(verdict)
    detail = next(m["detail"] for m in verdict["mismatches"]
                  if m["kind"] == "strategy_era_unidentified")
    assert "legacy" in detail


def test_pre_marker_bollinger_trace_reproducible(tmp_path):
    # PR #36-era trace: strategy fields present, marker not yet
    # written. Identity is complete, so it must still reproduce.
    runtime, state = _runtime(tmp_path, _FakeClient())
    trace = _stored_trace(state, runtime.run_once())
    pre_marker = DecisionTrace.from_dict(trace.to_dict())
    del pre_marker.config["config_schema_version"]
    verdict = verify_trace_integrity(pre_marker, expected_source_sha=SOURCE_SHA)
    assert verdict["status"] == "REPRODUCIBLE"
    assert verdict["mismatches"] == []


def test_partial_strategy_fields_without_marker_rejected(tmp_path):
    # Marker and strategy deleted, parameter fields left behind:
    # partial identity is era evidence without identity — reject at
    # both the config rebuild and the trace verdict.
    config = policy_config(RuntimePolicy(strategy="bollinger_adx", bar="4H"))
    del config["config_schema_version"]
    del config["strategy"]
    with pytest.raises(ValueError, match="strategy"):
        _policy_from_config(config)
    runtime, state = _runtime(tmp_path, _FakeClient())
    trace = _stored_trace(state, runtime.run_once())
    tampered = DecisionTrace.from_dict(trace.to_dict())
    del tampered.config["config_schema_version"]
    del tampered.config["strategy"]
    verdict = verify_trace_integrity(tampered, expected_source_sha=SOURCE_SHA)
    assert verdict["status"] == "NOT_REPRODUCIBLE"
    assert "strategy_era_unidentified" in _era_kinds(verdict)


def test_fixed_pct_plan_string_is_era_evidence(tmp_path):
    # fixed_pct exists only for Lengan C. Even with the era gates
    # also removed, the plan-policy string in config proves the
    # trace is new-era; without strategy identity it must fail
    # closed instead of reading as legacy EMA.
    runtime, state = _runtime(tmp_path, _FakeClient())
    trace = _stored_trace(state, runtime.run_once())
    tampered = DecisionTrace.from_dict(trace.to_dict())
    for key in _STRATEGY_IDENTITY_KEYS:
        tampered.config.pop(key, None)
    for symbol in tampered.symbols:
        symbol.gates = [g for g in symbol.gates
                        if g.gate not in ("bollinger_adx_signal",
                                          "signal_candle_traded")]
    tampered.config["entry_plan_policy"] = str(_fixed_pct_policy())
    verdict = verify_trace_integrity(tampered, expected_source_sha=SOURCE_SHA)
    assert verdict["status"] == "NOT_REPRODUCIBLE"
    assert "strategy_era_unidentified" in _era_kinds(verdict)


def test_bollinger_gates_contradict_ema_config_identity(tmp_path):
    runtime, state = _runtime(tmp_path, _FakeClient())
    trace = _stored_trace(state, runtime.run_once())
    tampered = DecisionTrace.from_dict(trace.to_dict())
    tampered.config["strategy"] = "ema"
    verdict = verify_trace_integrity(tampered, expected_source_sha=SOURCE_SHA)
    assert verdict["status"] == "NOT_REPRODUCIBLE"
    assert "strategy_era_contradiction" in _era_kinds(verdict)


def test_ema_gate_contradicts_bollinger_config_identity(tmp_path):
    runtime, state = _runtime(tmp_path, _FakeClient(), strategy="ema")
    trace = _stored_trace(state, runtime.run_once())
    assert trace.symbol("BTC-USDT").gate("ema_signal") is not None
    tampered = DecisionTrace.from_dict(trace.to_dict())
    tampered.config["strategy"] = "bollinger_adx"
    verdict = verify_trace_integrity(tampered, expected_source_sha=SOURCE_SHA)
    assert verdict["status"] == "NOT_REPRODUCIBLE"
    assert "strategy_era_contradiction" in _era_kinds(verdict)


def test_all_blocked_bollinger_trace_without_era_artifacts_residual(tmp_path):
    # Residual pin (documented in the reaudit-2 brief): a Bollinger
    # cycle where NO symbol passed data_points records no era gate;
    # with marker + strategy fields also deleted and no fixed_pct
    # plan string, nothing in the record distinguishes it from a
    # legacy EMA cycle, and its (all-blocked) decisions genuinely
    # reproduce as EMA. No buy can hide this way — a buy requires a
    # ranked symbol, which always carries the bollinger_adx_signal
    # era gate. This test pins the residual so any future tightening
    # (e.g. treating bar=4H as era evidence, which would break
    # legitimate legacy EMA 4H replay) is a deliberate change.
    client = _FakeClient()
    client.series = {"FOO-USDT": _hold_closes(), "BAR-USDT": _hold_closes()}
    runtime, state = _runtime(tmp_path, client)
    trace = _stored_trace(state, runtime.run_once())
    for symbol in trace.symbols:
        assert symbol.gate("bollinger_adx_signal") is None
        assert symbol.gate("signal_candle_traded") is None
        assert symbol.decision == "blocked"
    stripped = DecisionTrace.from_dict(trace.to_dict())
    for key in _STRATEGY_IDENTITY_KEYS:
        stripped.config.pop(key, None)
    verdict = verify_trace_integrity(stripped, expected_source_sha=SOURCE_SHA)
    assert _era_kinds(verdict) == []
    assert verdict["status"] == "REPRODUCIBLE"


# ---------------------------------------------------------------------------
# Reaudit-3 — three merge-HOLD reasons from the delta re-audit
# ---------------------------------------------------------------------------

def test_fixed_pct_contradicts_complete_ema_identity(tmp_path):
    # The reaudit-3 false pass: marker present, complete strategy
    # identity, strategy="ema", but the entry-plan policy string
    # carries fixed_pct (which exists only for Lengan C) and no
    # Bollinger gate is recorded. fixed_pct was era evidence only
    # against INCOMPLETE identity, so this trace replayed as EMA.
    runtime, state = _runtime(tmp_path, _FakeClient(), strategy="ema")
    trace = _stored_trace(state, runtime.run_once())
    assert trace.config["config_schema_version"] == 2
    assert trace.config["strategy"] == "ema"
    tampered = DecisionTrace.from_dict(trace.to_dict())
    tampered.config["entry_plan_policy"] = str(_fixed_pct_policy())
    verdict = verify_trace_integrity(tampered, expected_source_sha=SOURCE_SHA)
    assert verdict["status"] == "NOT_REPRODUCIBLE"
    assert "strategy_era_contradiction" in _era_kinds(verdict)
    detail = next(m["detail"] for m in verdict["mismatches"]
                  if m["kind"] == "strategy_era_contradiction")
    assert "fixed_pct" in detail


def test_fixed_pct_contradicts_unknown_strategy_identity(tmp_path):
    runtime, state = _runtime(tmp_path, _FakeClient(), strategy="ema")
    trace = _stored_trace(state, runtime.run_once())
    tampered = DecisionTrace.from_dict(trace.to_dict())
    tampered.config["strategy"] = "bogus"
    tampered.config["entry_plan_policy"] = str(_fixed_pct_policy())
    verdict = verify_trace_integrity(tampered, expected_source_sha=SOURCE_SHA)
    assert verdict["status"] == "NOT_REPRODUCIBLE"
    assert "strategy_era_contradiction" in _era_kinds(verdict)


def test_fixed_pct_with_complete_bollinger_identity_reproducible(tmp_path):
    # The legitimate combination must keep reproducing: fixed_pct is
    # the Lengan C plan mode.
    runtime, state = _runtime(tmp_path, _FakeClient())
    trace = _stored_trace(state, runtime.run_once())
    assert trace.config["strategy"] == "bollinger_adx"
    with_plan = DecisionTrace.from_dict(trace.to_dict())
    with_plan.config["entry_plan_policy"] = str(_fixed_pct_policy())
    verdict = verify_trace_integrity(with_plan, expected_source_sha=SOURCE_SHA)
    assert verdict["status"] == "REPRODUCIBLE"
    assert verdict["mismatches"] == []


def _pair_client():
    # SOL carries the exact buy series BTC does: every scanner and
    # signal filter passes, so only the preregistered pair scope can
    # keep it out of ranking/signal/plan under Lengan C.
    client = _FakeClient()
    client.series = {
        "BTC-USDT": _buy_closes(),
        "ETH-USDT": _hold_closes(),
        "SOL-USDT": _buy_closes(),
    }
    return client


def test_runtime_bollinger_rejects_symbol_outside_frozen_pair(tmp_path):
    runtime, state = _runtime(tmp_path, _pair_client())
    result = runtime.run_once()
    by_symbol = {s["instrument"]: s for s in result["signals"]}
    assert "SOL-USDT" not in by_symbol
    assert by_symbol["BTC-USDT"]["signal"] == "buy"
    assert result["eligible_count"] == 2
    assert [r["instrument"] for r in result["lengan_c_pair_rejected"]] == [
        "SOL-USDT"]
    trace = _stored_trace(state, result)
    sol = trace.symbol("SOL-USDT")
    gate = sol.gate("lengan_c_pair")
    assert gate is not None and gate.passed is False
    assert gate.value is False
    assert "BTC-USDT" in gate.reason and "ETH-USDT" in gate.reason
    assert sol.stage == "analysis"
    assert sol.decision == "blocked"
    assert sol.gate("bollinger_adx_signal") is None
    assert sol.gate("volatility") is None
    for inst_id in ("BTC-USDT", "ETH-USDT"):
        assert trace.symbol(inst_id).gate("lengan_c_pair").passed is True
    verdict = verify_trace_integrity(trace, expected_source_sha=SOURCE_SHA)
    assert verdict["status"] == "REPRODUCIBLE"
    assert verdict["mismatches"] == []
    replayed = replay_pipeline(
        instruments=trace.raw_instruments, tickers=trace.raw_tickers,
        candles=trace.raw_candles, policy=trace.config,
        now_ms=trace.now_ms, source_sha=trace.source_sha)
    assert replayed["not_reproducible"] == []
    assert compare_decisions(trace, replayed["trace"])["mismatches"] == []


def test_runtime_ema_pair_scope_unchanged(tmp_path):
    # EMA keeps the full allowlist universe: SOL ranks and signals
    # exactly as before, and no pair gate is recorded.
    runtime, state = _runtime(tmp_path, _pair_client(), strategy="ema")
    result = runtime.run_once()
    by_symbol = {s["instrument"]: s for s in result["signals"]}
    assert "SOL-USDT" in by_symbol
    assert result["eligible_count"] == 3
    assert result["lengan_c_pair_rejected"] == []
    trace = _stored_trace(state, result)
    sol = trace.symbol("SOL-USDT")
    assert sol.gate("lengan_c_pair") is None
    assert sol.gate("ema_signal") is not None
    assert sol.stage == "ranked"
    verdict = verify_trace_integrity(trace, expected_source_sha=SOURCE_SHA)
    assert verdict["status"] == "REPRODUCIBLE"
    assert verdict["mismatches"] == []


def test_lengan_c_pair_gate_tamper_detected(tmp_path):
    runtime, state = _runtime(tmp_path, _pair_client())
    trace = _stored_trace(state, runtime.run_once())
    tampered = DecisionTrace.from_dict(trace.to_dict())
    sol = tampered.symbol("SOL-USDT")
    sol.gates = [
        GateResult("lengan_c_pair", True, True, None, "bool", "")
        if g.gate == "lengan_c_pair" else g
        for g in sol.gates
    ]
    verdict = verify_trace_integrity(tampered, expected_source_sha=SOURCE_SHA)
    assert verdict["status"] == "NOT_REPRODUCIBLE"
    assert any(m.get("gate") == "lengan_c_pair"
               for m in verdict["mismatches"])


def test_lengan_c_pair_gate_completeness(tmp_path):
    runtime, state = _runtime(tmp_path, _pair_client())
    trace = _stored_trace(state, runtime.run_once())
    stripped = DecisionTrace.from_dict(trace.to_dict())
    sol = stripped.symbol("SOL-USDT")
    sol.gates = [g for g in sol.gates if g.gate != "lengan_c_pair"]
    mismatches = check_gate_completeness(stripped)
    assert any(m["kind"] == "missing_required_gate"
               and m["gate"] == "lengan_c_pair"
               for m in mismatches)
    # The gate must never appear on an EMA trace.
    runtime, state = _runtime(tmp_path, _pair_client(), name="ema.sqlite3",
                              strategy="ema")
    ema_trace = _stored_trace(state, runtime.run_once())
    ema_trace.symbol("SOL-USDT").gates.append(GateResult(
        "lengan_c_pair", True, True, None, "bool", ""))
    mismatches = check_gate_completeness(ema_trace)
    assert any(m["kind"] == "unexpected_gate"
               and m["gate"] == "lengan_c_pair"
               for m in mismatches)


def test_lengan_c_pair_gate_is_era_evidence(tmp_path):
    # The pair gate is recorded only by the Bollinger+ADX runtime,
    # so it proves era like the other Bollinger-only gates: identity
    # stripped and the other era gates removed, the pair gate alone
    # must still fail closed instead of reading as legacy EMA.
    runtime, state = _runtime(tmp_path, _pair_client())
    trace = _stored_trace(state, runtime.run_once())
    tampered = DecisionTrace.from_dict(trace.to_dict())
    for key in _STRATEGY_IDENTITY_KEYS:
        tampered.config.pop(key, None)
    for symbol in tampered.symbols:
        symbol.gates = [g for g in symbol.gates
                        if g.gate not in ("bollinger_adx_signal",
                                          "signal_candle_traded")]
    assert tampered.symbol("SOL-USDT").gate("lengan_c_pair") is not None
    verdict = verify_trace_integrity(tampered, expected_source_sha=SOURCE_SHA)
    assert verdict["status"] == "NOT_REPRODUCIBLE"
    assert "strategy_era_unidentified" in _era_kinds(verdict)


@pytest.mark.parametrize("field,value", [
    ("bb_period", 20),
    ("bb_std_mult", 2.0),
    ("adx_period", 10),
    ("adx_threshold", 20.0),
])
def test_runtime_policy_bollinger_frozen_parameters(field, value):
    # Preregistration freezes BB(30, 2.5) and ADX(14) > 25; a policy
    # claiming bollinger_adx with other parameters would run a
    # different experiment than the one registered (and _adx_di
    # seeds ADX from 14 DX values regardless of adx_period).
    with pytest.raises(ValueError, match=field):
        RuntimePolicy(strategy="bollinger_adx", bar="4H",
                      **{field: value})


def test_runtime_policy_bollinger_frozen_values_accepted():
    policy = RuntimePolicy(strategy="bollinger_adx", bar="4H",
                           bb_period=30, bb_std_mult=2.5,
                           adx_period=14, adx_threshold=25.0)
    assert policy.strategy == "bollinger_adx"
    # An int threshold equal to the frozen value is the same value.
    assert RuntimePolicy(strategy="bollinger_adx", bar="4H",
                         adx_threshold=25).adx_threshold == 25


def test_runtime_policy_ema_strategy_fields_unlocked():
    # The frozen-parameter lock is Lengan C scope only: EMA never
    # reads these fields and its construction must not change.
    policy = RuntimePolicy(strategy="ema", bb_period=20, bb_std_mult=2.0,
                           adx_period=10, adx_threshold=20.0)
    assert policy.strategy == "ema"
    assert RuntimePolicy().bb_period == 30


@pytest.mark.parametrize("field,value", [
    ("bb_period", 20),
    ("adx_period", 10),
])
def test_policy_from_config_bollinger_nonfrozen_parameter_rejected(
        field, value):
    config = policy_config(RuntimePolicy(strategy="bollinger_adx", bar="4H"))
    config[field] = value
    with pytest.raises(ValueError, match=field):
        _policy_from_config(config)
