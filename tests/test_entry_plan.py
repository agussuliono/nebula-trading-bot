from types import SimpleNamespace

import pytest

from nebula.entry_plan import EntryPlanError, EntryPlanPolicy, build_entry_plan
from nebula.instruments import SpotInstrument
from decimal import Decimal


BAR_MS = 3_600_000
BASE_TS = 1_700_000_000_000


def _instrument():
    return SpotInstrument(
        inst_id="BTC-USDT", base_ccy="BTC", quote_ccy="USDT",
        tick_size=Decimal("0.1"), lot_size=Decimal("0.001"),
        min_size=Decimal("0.001"), state="live",
    )


def _candles(*, zero_volume=False):
    rows = []
    for index, close in enumerate((100, 101, 102)):
        ts = BASE_TS + index * BAR_MS
        volume = "0" if zero_volume and index == 2 else "10"
        rows.append([str(ts), str(close), str(close + 2), str(close - 2),
                     str(close), volume, "1000", "1000", "1"])
    return list(reversed(rows))


def _policy(**kwargs):
    values = dict(risk_budget_quote="10", max_notional_quote="1000",
                  atr_period=2, stop_atr_multiple="2", reward_risk="2",
                  fee_bps="10", slippage_bps="10")
    values.update(kwargs)
    return EntryPlanPolicy(**values)


def _build(**kwargs):
    candles = kwargs.pop("candles", _candles())
    signal = kwargs.pop("signal", SimpleNamespace(action="buy", candle_ts=BASE_TS + 2 * BAR_MS))
    return build_entry_plan(
        candles=candles, signal=signal, entry_price="110.0",
        instrument=_instrument(), policy=_policy(),
        now_ms=BASE_TS + 3 * BAR_MS, bar_ms=BAR_MS, **kwargs
    )


def test_builds_closed_candle_atr_plan_with_fee_and_slippage_sizing():
    plan = _build()
    assert plan["signal_action"] == "buy"
    assert plan["candle_closed"] is True
    assert plan["candle_ts"] == BASE_TS + 2 * BAR_MS
    assert plan["atr"] == "4"
    assert plan["stop_loss"] == "102.0"
    assert plan["take_profit"] == "126.0"
    assert Decimal(plan["size"]) % Decimal("0.001") == 0
    assert Decimal(plan["risk_to_stop_quote"]) <= Decimal("10")
    assert Decimal(plan["notional_quote"]) <= Decimal("1000")
    assert plan["orders_submitted"] == 0


def test_rejects_non_buy_signal():
    with pytest.raises(EntryPlanError, match="buy signal"):
        _build(signal=SimpleNamespace(action="hold", candle_ts=BASE_TS + 2 * BAR_MS))


def test_rejects_signal_for_different_candle():
    with pytest.raises(EntryPlanError, match="timestamp"):
        _build(signal=SimpleNamespace(action="buy", candle_ts=BASE_TS + BAR_MS))


def test_rejects_stale_or_incomplete_candle():
    with pytest.raises(EntryPlanError, match="stale"):
        build_entry_plan(
            candles=_candles(), signal=SimpleNamespace(action="buy", candle_ts=BASE_TS + 2 * BAR_MS),
            entry_price="110.0", instrument=_instrument(), policy=_policy(),
            now_ms=BASE_TS + 10 * BAR_MS, bar_ms=BAR_MS,
        )


def test_rejects_zero_volume_atr_bar():
    with pytest.raises(EntryPlanError, match="positive traded"):
        _build(candles=_candles(zero_volume=True))


def test_rejects_unaligned_entry_price():
    with pytest.raises(EntryPlanError, match="tickSz"):
        build_entry_plan(
            candles=_candles(), signal=SimpleNamespace(action="buy", candle_ts=BASE_TS + 2 * BAR_MS),
            entry_price="110.05", instrument=_instrument(), policy=_policy(),
            now_ms=BASE_TS + 3 * BAR_MS, bar_ms=BAR_MS,
        )


def test_rejects_plan_whose_size_is_below_minimum():
    with pytest.raises(EntryPlanError, match="below minSz"):
        build_entry_plan(
            candles=_candles(), signal=SimpleNamespace(action="buy", candle_ts=BASE_TS + 2 * BAR_MS),
            entry_price="110.0", instrument=_instrument(),
            policy=_policy(risk_budget_quote="0.001", max_notional_quote="1"),
            now_ms=BASE_TS + 3 * BAR_MS, bar_ms=BAR_MS,
        )


@pytest.mark.parametrize("kwargs", [
    {"atr_period": True},
    {"atr_period": 1},
    {"stop_atr_multiple": "NaN"},
    {"reward_risk": "0"},
    {"risk_budget_quote": "0"},
    {"fee_bps": "10000"},
])
def test_policy_rejects_invalid_parameters(kwargs):
    with pytest.raises((ValueError, EntryPlanError)):
        _policy(**kwargs)


def test_depth_cap_limits_size_to_quarter_top_of_book():
    plan = _build(ask_depth_qty="0.1")
    assert plan["depth_capped"] is True
    assert Decimal(plan["size"]) == Decimal("0.025")
    assert Decimal(plan["risk_to_stop_quote"]) <= Decimal("10")


def test_depth_cap_size_survives_three_quarter_depth_shrink():
    # Cap is 0.25x scan depth, so the portfolio depth gate
    # (latest askSz >= planned size) still passes after depth
    # shrinks by 75% between scan and authorization.
    plan = _build(ask_depth_qty="0.4")
    assert Decimal(plan["size"]) == Decimal("0.1")
    assert Decimal(plan["size"]) <= Decimal("0.4") * Decimal("0.25")


def test_depth_cap_rejects_nonpositive_depth():
    with pytest.raises(EntryPlanError):
        _build(ask_depth_qty="0")


def test_depth_cap_below_min_size_fails_closed():
    with pytest.raises(EntryPlanError):
        _build(ask_depth_qty="0.001")






# --- Audit PR #47 round 1 closure: sizing/SL/TP after removing the
# +10 bps plan-price buffer, for both strategies. EMA uses the ATR
# stop mode; bollinger_adx uses the frozen fixed_pct 2%/6% mode
# (runtime enforces that pairing). The plan price is now the scan
# ask exactly; the old buffered price was ask + 10 bps tick-floored.

def _build_at(entry_price, policy, **kwargs):
    return build_entry_plan(
        candles=_candles(),
        signal=SimpleNamespace(action="buy", candle_ts=BASE_TS + 2 * BAR_MS),
        entry_price=entry_price, instrument=_instrument(), policy=policy,
        now_ms=BASE_TS + 3 * BAR_MS, bar_ms=BAR_MS, **kwargs)


_STRATEGY_CASES = [
    # (policy, hard cap, new entry = scan ask, old entry = ask + 10 bps)
    pytest.param(_policy(), Decimal("10"), "110.0", "110.1", id="ema_atr"),
    pytest.param(
        _policy(risk_budget_quote="175", max_notional_quote="9000",
                stop_mode="fixed_pct", stop_pct="2", target_pct="6"),
        Decimal("175"), "100.0", "100.1", id="bollinger_adx_fixed_pct"),
]


@pytest.mark.parametrize("policy,hard_cap,new_entry,old_entry", _STRATEGY_CASES)
def test_risk_to_stop_stays_below_hard_cap_without_price_buffer(
        policy, hard_cap, new_entry, old_entry):
    for entry in (new_entry, old_entry):
        plan = _build_at(entry, policy)
        risk = Decimal(plan["risk_to_stop_quote"])
        assert risk <= hard_cap
        # Sizing still charges the full fee + 10 bps slippage
        # assumption on entry cash and exit proceeds, so removing
        # the price buffer did not shrink the risk budget: the
        # reported risk is exactly size x that adjusted per-unit
        # risk, and size never exceeds cap / per-unit risk.
        price = Decimal(plan["entry_price"])
        stop = Decimal(plan["stop_loss"])
        fee = Decimal("10") / Decimal("10000")
        slip = Decimal("10") / Decimal("10000")
        risk_per_unit = (price * (1 + fee + slip)
                         - stop * (1 - slip) * (1 - fee))
        size = Decimal(plan["size"])
        assert risk == size * risk_per_unit
        assert size <= hard_cap / risk_per_unit
        assert plan["slippage_bps_assumption"] == "10"
        assert plan["orders_submitted"] == 0


@pytest.mark.parametrize("policy,hard_cap,new_entry,old_entry", _STRATEGY_CASES)
def test_sl_tp_shift_with_entry_price_both_strategies(
        policy, hard_cap, new_entry, old_entry):
    new = _build_at(new_entry, policy)
    old = _build_at(old_entry, policy)
    for plan in (new, old):
        entry = Decimal(plan["entry_price"])
        stop = Decimal(plan["stop_loss"])
        target = Decimal(plan["take_profit"])
        assert stop < entry < target
        if plan["stop_method"] == "fixed_pct":
            # Frozen Lengan C levels: 2% below / 6% above entry,
            # stop tick-rounded up and target down so rounding
            # never understates risk or overstates reward.
            assert entry * Decimal("0.98") <= stop < entry * Decimal("0.98") + Decimal("0.1")
            assert entry * Decimal("1.06") - Decimal("0.1") < target <= entry * Decimal("1.06")
        else:
            # ATR mode: stop/target distances are ATR-derived and
            # unchanged by the entry shift (ATR 4, 2x stop, 2R).
            assert entry - stop == Decimal("8")
            assert target - entry == Decimal("16")
    if new["stop_method"] == "fixed_pct":
        assert new["stop_loss"] == "98.0"
        assert new["take_profit"] == "106.0"
        assert Decimal(new["reward_risk"]) == Decimal("3")
    # Lower entry shifts both levels down by the same 10 bps step;
    # it does not widen the stop distance in either strategy.
    assert Decimal(new["stop_loss"]) < Decimal(old["stop_loss"])
    assert Decimal(new["take_profit"]) < Decimal(old["take_profit"])
    assert (Decimal(new["entry_price"]) - Decimal(new["stop_loss"])
            <= Decimal(old["entry_price"]) - Decimal(old["stop_loss"]))


@pytest.mark.parametrize("policy,hard_cap,new_entry,old_entry", _STRATEGY_CASES)
def test_depth_cap_quarter_applies_both_strategies(
        policy, hard_cap, new_entry, old_entry):
    plan = _build_at(new_entry, policy, ask_depth_qty="0.4")
    assert plan["depth_capped"] is True
    assert Decimal(plan["size"]) <= Decimal("0.1")
    assert Decimal(plan["risk_to_stop_quote"]) <= hard_cap
