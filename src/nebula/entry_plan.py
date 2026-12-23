"""Deterministic, closed-candle-only Spot entry planning (no order submission).

ATR stop/target levels are provisional research parameters, not evidence of
strategy profitability. This module only builds a candidate plan; portfolio
authorization and the exchange order gate remain separate mandatory controls.
"""
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_DOWN, ROUND_UP

from .allowlist import ALLOWLIST_VERSION, check_allowlist
from .instruments import SpotInstrument
from .strategy import closed_candles


class EntryPlanError(ValueError):
    """A candidate entry plan cannot be constructed safely."""


def _decimal(value, field: str) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise EntryPlanError(f"{field} must be a valid decimal") from exc
    if not result.is_finite():
        raise EntryPlanError(f"{field} must be finite")
    return result


@dataclass(frozen=True)
class EntryPlanPolicy:
    risk_budget_quote: Decimal
    max_notional_quote: Decimal
    atr_period: int = 14
    stop_atr_multiple: Decimal = Decimal("2")
    reward_risk: Decimal = Decimal("2")
    fee_bps: Decimal = Decimal("10")
    slippage_bps: Decimal = Decimal("10")
    max_candle_age_intervals: int = 2
    # Lengan C (Demo preregistration 2026-12-08): fixed-percentage
    # stop/target instead of ATR. Default stays ATR, so every existing
    # caller is unaffected. In fixed_pct mode the stop is stop_pct
    # below entry and the target is target_pct above entry; the
    # NOMINAL reward/risk is target_pct / stop_pct (3 for the frozen
    # 2% / 6%), but tick rounding moves the actual stop/target, so
    # the plan also reports the EFFECTIVE reward/risk computed from
    # the rounded prices (audit C-01/C-08). The global
    # risk_budget_quote remains a hard cap.
    stop_mode: str = "atr"
    stop_pct: Decimal = Decimal("2")
    target_pct: Decimal = Decimal("6")

    def __post_init__(self):
        for name in ("risk_budget_quote", "max_notional_quote", "stop_atr_multiple",
                     "reward_risk", "fee_bps", "slippage_bps",
                     "stop_pct", "target_pct"):
            value = _decimal(getattr(self, name), name)
            object.__setattr__(self, name, value)
        if self.risk_budget_quote <= 0 or self.max_notional_quote <= 0:
            raise ValueError("risk budget and max notional must be positive")
        if self.stop_atr_multiple <= 0 or self.reward_risk <= 0:
            raise ValueError("ATR stop multiple and reward/risk must be positive")
        if self.fee_bps < 0 or self.slippage_bps < 0 or self.fee_bps + self.slippage_bps >= 10000:
            raise ValueError("fee and slippage assumptions must be nonnegative and below 10000 bps combined")
        if self.stop_mode not in {"atr", "fixed_pct"}:
            raise ValueError("stop_mode must be 'atr' or 'fixed_pct'")
        if not 0 < self.stop_pct < 100 or not 0 < self.target_pct < 100:
            raise ValueError("stop_pct and target_pct must be in (0, 100)")
        if self.stop_mode == "fixed_pct" and self.target_pct <= self.stop_pct:
            raise ValueError("fixed_pct mode requires target_pct above stop_pct")
        if isinstance(self.atr_period, bool) or not isinstance(self.atr_period, int) or not 2 <= self.atr_period <= 200:
            raise ValueError("atr_period must be an integer in 2..200")
        if (isinstance(self.max_candle_age_intervals, bool)
                or not isinstance(self.max_candle_age_intervals, int)
                or self.max_candle_age_intervals < 1):
            raise ValueError("max_candle_age_intervals must be a positive integer")


def _floor_step(value: Decimal, step: Decimal) -> Decimal:
    return (value / step).to_integral_value(rounding=ROUND_DOWN) * step


def _ceil_step(value: Decimal, step: Decimal) -> Decimal:
    return (value / step).to_integral_value(rounding=ROUND_UP) * step


def build_entry_plan(*, candles: list, signal, entry_price, instrument: SpotInstrument,
                     policy: EntryPlanPolicy, now_ms: int, bar_ms: int,
                     equity_quote=None, ask_depth_qty=None) -> dict:
    """Build a long Spot plan from the exact latest confirmed buy candle.

    Two stop modes: ``atr`` (the original ATR-based stop/target) and
    ``fixed_pct`` (Lengan C: stop ``stop_pct`` below entry, target
    ``target_pct`` above entry, both rounded to the tick). Stop is
    rounded up and target down to avoid understating risk or
    overstating reward. Quantity is floored to lotSz and checked
    against minSz and the configured risk/notional ceilings. No network
    access, private account read, or order write occurs.

    ``equity_quote`` is optional: when given, the effective risk
    budget is ``min(risk_budget_quote, 0.5% of equity)`` — the frozen
    Lengan C sizing rule — and it is reported as
    ``risk_budget_effective_quote`` so the cap is auditable. Without
    it, ``risk_budget_quote`` (the global hard cap) binds. The
    read-only runtime never passes equity; the orchestrator, which
    observes account equity, is the place to pass it before a Demo.
    """
    if not isinstance(instrument, SpotInstrument):
        raise EntryPlanError("A validated SpotInstrument is required")
    # Signal & entry planner: only allowlisted assets may produce a plan.
    # This is defense in depth behind the universe filter, so a plan can
    # never be built for an asset the Demo key cannot execute.
    decision = check_allowlist(instrument.inst_id, stage="entry_planner")
    if not decision.allowed:
        raise EntryPlanError(
            f"Instrument {instrument.inst_id} is not in the Demo asset "
            f"allowlist (version {ALLOWLIST_VERSION}, reason={decision.reason}); "
            "refusing entry plan"
        )
    if instrument.state != "live" or instrument.quote_ccy != "USDT":
        raise EntryPlanError("Only live USDT-quoted Spot instruments are supported")
    if getattr(signal, "action", None) != "buy":
        raise EntryPlanError("Only a confirmed buy signal can produce a long entry plan")
    if isinstance(now_ms, bool) or not isinstance(now_ms, int) or now_ms <= 0:
        raise EntryPlanError("now_ms must be a positive integer")
    if isinstance(bar_ms, bool) or not isinstance(bar_ms, int) or bar_ms <= 0:
        raise EntryPlanError("bar_ms must be a positive integer")

    rows = closed_candles(candles)
    if not rows:
        raise EntryPlanError("Insufficient confirmed candles for an entry plan")
    last_ts = int(rows[-1][0])
    if isinstance(getattr(signal, "candle_ts", None), bool) or signal.candle_ts != last_ts:
        raise EntryPlanError("Buy signal timestamp must match the latest confirmed candle")
    close_ts = last_ts + bar_ms
    if close_ts > now_ms or now_ms - close_ts > bar_ms * policy.max_candle_age_intervals:
        raise EntryPlanError("Signal candle is incomplete, future-dated, or stale")

    # Lengan C sizing: 0.5% of equity per trade, capped by the global
    # risk budget — never above it. Without equity the hard cap binds.
    risk_budget_effective = policy.risk_budget_quote
    if equity_quote is not None:
        equity = _decimal(equity_quote, "equity_quote")
        if equity <= 0:
            raise EntryPlanError("equity_quote must be positive")
        risk_budget_effective = min(
            policy.risk_budget_quote, equity * Decimal("0.005"))

    price = _decimal(entry_price, "entry price")
    if price <= 0 or price % instrument.tick_size != 0:
        raise EntryPlanError("Entry price must be positive and aligned to tickSz")

    atr = None
    if policy.stop_mode == "atr":
        if len(rows) < policy.atr_period + 1:
            raise EntryPlanError("Insufficient confirmed candles for ATR")
        # ATR uses true range over the most recent N confirmed bars. Volume must be
        # positive; a zero-volume or malformed bar cannot silently influence a stop.
        selected = rows[-(policy.atr_period + 1):]
        true_ranges = []
        previous_close = None
        for row in selected:
            try:
                high = _decimal(row[2], "candle high")
                low = _decimal(row[3], "candle low")
                close = _decimal(row[4], "candle close")
                volume = _decimal(row[5], "candle volume")
            except (IndexError, EntryPlanError) as exc:
                raise EntryPlanError("ATR candle data is invalid") from exc
            if min(high, low, close, volume) <= 0 or high < low:
                raise EntryPlanError("ATR requires positive traded candles with valid high/low")
            if previous_close is not None:
                true_ranges.append(max(high - low, abs(high - previous_close), abs(low - previous_close)))
            previous_close = close
        if len(true_ranges) != policy.atr_period:
            raise EntryPlanError("ATR sample is incomplete")
        atr = sum(true_ranges, Decimal("0")) / Decimal(policy.atr_period)
        raw_stop = price - atr * policy.stop_atr_multiple
        stop = _ceil_step(raw_stop, instrument.tick_size)
        risk_per_unit_price = price - stop
        raw_target = price + risk_per_unit_price * policy.reward_risk
        target = _floor_step(raw_target, instrument.tick_size)
        reward_risk_nominal = policy.reward_risk
        stop_atr_multiple = policy.stop_atr_multiple
        stop_pct = None
        target_pct = None
    else:  # fixed_pct (Lengan C): SL stop_pct below, TP target_pct above entry.
        raw_stop = price * (Decimal("1") - policy.stop_pct / Decimal("100"))
        stop = _ceil_step(raw_stop, instrument.tick_size)
        risk_per_unit_price = price - stop
        raw_target = price * (Decimal("1") + policy.target_pct / Decimal("100"))
        target = _floor_step(raw_target, instrument.tick_size)
        reward_risk_nominal = policy.target_pct / policy.stop_pct
        stop_atr_multiple = None
        stop_pct = policy.stop_pct
        target_pct = policy.target_pct
    if stop <= 0 or risk_per_unit_price <= 0:
        raise EntryPlanError("Stop is not positive and below entry")
    if target <= price:
        raise EntryPlanError("Rounded take-profit is not above entry")
    # C-01/C-08: the effective reward/risk follows from the ACTUAL
    # tick-rounded stop/target, never from the nominal percentages or
    # the policy ratio alone — tick rounding moves both distances.
    reward_risk_effective = (target - price) / risk_per_unit_price

    fee_rate = policy.fee_bps / Decimal("10000")
    slippage_rate = policy.slippage_bps / Decimal("10000")
    entry_cash_per_unit = price * (Decimal("1") + fee_rate + slippage_rate)
    stop_proceeds_per_unit = stop * (Decimal("1") - slippage_rate) * (Decimal("1") - fee_rate)
    risk_per_unit = entry_cash_per_unit - stop_proceeds_per_unit
    if risk_per_unit <= 0:
        raise EntryPlanError("Fee/slippage-adjusted stop risk is invalid")
    risk_limited_qty = risk_budget_effective / risk_per_unit
    notional_limited_qty = policy.max_notional_quote / price
    depth_capped = False
    qty_cap = min(risk_limited_qty, notional_limited_qty)
    if ask_depth_qty is not None:
        depth = _decimal(ask_depth_qty, "ask depth quantity")
        if depth <= 0:
            raise EntryPlanError("ask depth quantity must be positive")
        # Use at most a quarter of the top-of-book ask depth so the
        # plan can pass the portfolio depth gate even if depth thins
        # by up to three quarters before authorization (the half cap
        # rejected the 2026-12-23 BTC preflight); never size up
        # beyond risk/notional caps.
        depth_cap = depth * Decimal("0.25")
        if depth_cap < qty_cap:
            qty_cap = depth_cap
            depth_capped = True
    quantity = _floor_step(qty_cap, instrument.lot_size)
    if quantity < instrument.min_size:
        raise EntryPlanError("Risk and notional limits produce size below minSz")
    notional = quantity * price
    risk_quote = quantity * risk_per_unit
    if notional > policy.max_notional_quote or risk_quote > risk_budget_effective:
        raise EntryPlanError("Rounded size exceeds configured risk or notional limit")

    return {
        "instrument": instrument.inst_id,
        "signal_action": "buy",
        "allowlist_version": ALLOWLIST_VERSION,
        "candle_closed": True,
        "candle_ts": last_ts,
        "atr": None if atr is None else format(atr, "f"),
        "atr_period": policy.atr_period,
        "stop_method": "atr_candidate" if policy.stop_mode == "atr" else "fixed_pct",
        "stop_atr_multiple": None if stop_atr_multiple is None else format(stop_atr_multiple, "f"),
        "stop_pct": None if stop_pct is None else format(stop_pct, "f"),
        "target_pct": None if target_pct is None else format(target_pct, "f"),
        # reward_risk is the EFFECTIVE (actual, post-rounding) ratio;
        # the nominal ratio is reported separately so the rounding
        # effect is auditable instead of hidden.
        "reward_risk": format(reward_risk_effective, "f"),
        "reward_risk_nominal": format(reward_risk_nominal, "f"),
        "reward_risk_effective": format(reward_risk_effective, "f"),
        "risk_budget_quote": format(policy.risk_budget_quote, "f"),
        "risk_budget_effective_quote": format(risk_budget_effective, "f"),
        "equity_quote": None if equity_quote is None else format(_decimal(equity_quote, "equity_quote"), "f"),
        "entry_price": format(price, "f"),
        "size": format(quantity, "f"),
        "stop_loss": format(stop, "f"),
        "take_profit": format(target, "f"),
        "notional_quote": format(notional, "f"),
        "risk_to_stop_quote": format(risk_quote, "f"),
        "fee_bps_assumption": format(policy.fee_bps, "f"),
        "slippage_bps_assumption": format(policy.slippage_bps, "f"),
        "depth_capped": depth_capped,
        "orders_submitted": 0,
    }
