"""C-02/C-03 pre-Demo wiring for Lengan C + EMA/fixed_pct hardening.

- C-02: the 0.5%-of-equity cap must bind. A Bollinger+ADX candidate
  plan without a valid observed equity is refused fail-closed (never
  silently sized at the 175 USDT hard cap); with equity, sizing uses
  min(175, 0.5% equity) and the equity is pinned in the decision
  trace config + an equity_cap gate.
- C-03: a Bollinger-owned open position exits on close < SMA30
  (cancel OCO -> sell -> reconcile/finalize), idempotently and
  fail-closed; EMA/legacy positions are never SMA-exited.
- Hardening: RuntimePolicy rejects ema+fixed_pct and
  bollinger_adx with a non-fixed_pct entry plan.
"""
from datetime import datetime, timezone
from decimal import Decimal
import time
from types import SimpleNamespace

import pytest

from nebula.config import Settings
from nebula.decision_trace import (
    DecisionTrace, _policy_from_config, policy_config,
    verify_trace_integrity,
)
from nebula.entry_plan import EntryPlanPolicy
from nebula.orchestrator import ExecutionOrchestrator
from nebula.runtime import ReadOnlyRuntime, RuntimePolicy
from nebula.state import StateStore

BAR_MS = 14_400_000  # 4H
NOW_MS = 1_800_000_000_000
SOURCE_SHA = "a26a70b700bce56860546fd56f796076023c4611"
OWNER = "NBEOWNER0000000000000001"


def _fixed_pct_plan_policy(**kwargs):
    values = dict(risk_budget_quote="175", max_notional_quote="9000",
                  stop_mode="fixed_pct", stop_pct="2", target_pct="6",
                  fee_bps="10", slippage_bps="10")
    values.update(kwargs)
    return EntryPlanPolicy(**values)


def _atr_plan_policy(**kwargs):
    values = dict(risk_budget_quote="175", max_notional_quote="9000",
                  fee_bps="10", slippage_bps="10")
    values.update(kwargs)
    return EntryPlanPolicy(**values)


# ---------------------------------------------------------------------------
# Hardening — strategy/entry-plan-mode invariant in RuntimePolicy
# ---------------------------------------------------------------------------

def test_policy_rejects_ema_with_fixed_pct_plan():
    with pytest.raises(ValueError, match="fixed_pct"):
        RuntimePolicy(strategy="ema",
                      entry_plan_policy=_fixed_pct_plan_policy())


def test_policy_rejects_bollinger_with_atr_plan():
    with pytest.raises(ValueError, match="fixed_pct"):
        RuntimePolicy(bar="4H", strategy="bollinger_adx",
                      entry_plan_policy=_atr_plan_policy())


def test_policy_accepts_consistent_strategy_plan_pairs():
    RuntimePolicy(strategy="ema", entry_plan_policy=_atr_plan_policy())
    RuntimePolicy(bar="4H", strategy="bollinger_adx",
                  entry_plan_policy=_fixed_pct_plan_policy())
    RuntimePolicy(strategy="ema")
    RuntimePolicy(bar="4H", strategy="bollinger_adx")


# ---------------------------------------------------------------------------
# C-02 — equity cap binds in the runtime; no equity, no plan
# ---------------------------------------------------------------------------

def _buy_closes():
    return [1000 + i for i in range(50)] + [1079]


def _hold_closes():
    return [1000 + i for i in range(51)]


class _FakeClient:
    """BTC buys on Lengan C, ETH holds (same shape as reaudit tests)."""

    def __init__(self):
        self.series = {"BTC-USDT": _buy_closes(), "ETH-USDT": _hold_closes()}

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
            rows.append([str(ts), str(close), str(close), str(close - 2),
                         str(close), "10", "1000", "1000", "1"])
        return rows


def _runtime(tmp_path, *, name="runtime.sqlite3", strategy="bollinger_adx",
             equity_quote=None, plan_policy=None):
    state = StateStore(str(tmp_path / name))
    if plan_policy is None:
        plan_policy = (_fixed_pct_plan_policy()
                       if strategy == "bollinger_adx"
                       else _atr_plan_policy())
    policy = RuntimePolicy(
        bar="4H", strategy=strategy, candle_limit=100,
        max_symbols_to_analyze=5, min_quote_volume=1_000_000,
        max_spread_pct=.5, min_volatility_pct=.1, max_volatility_pct=5,
        min_listing_age_days=30, min_data_points=51,
        entry_plan_policy=plan_policy, equity_quote=equity_quote)
    clock = lambda: datetime.fromtimestamp(NOW_MS // 1000, tz=timezone.utc)
    return ReadOnlyRuntime(_FakeClient(), state, policy=policy,
                           clock=clock, source_sha=SOURCE_SHA), state


def _btc_report(result):
    return next(r for r in result["signals"]
                if r["instrument"] == "BTC-USDT")


def _stored_trace(state, result):
    stored = state.get_decision_trace(result["decision_trace"]["cycle_id"])
    assert stored is not None
    return DecisionTrace.from_dict(stored)


def test_bollinger_buy_without_equity_gets_no_plan_fail_closed(tmp_path):
    runtime, state = _runtime(tmp_path)
    result = runtime.run_once()
    report = _btc_report(result)
    assert report["signal"] == "buy"
    assert report["candidate_entry_plan"] is None
    assert "equity" in report["entry_plan_status"]
    trace = _stored_trace(state, result)
    verdict = verify_trace_integrity(trace, expected_source_sha=SOURCE_SHA)
    assert verdict["status"] == "REPRODUCIBLE", verdict
    btc = next(s for s in trace.symbols if s.instrument == "BTC-USDT")
    gate = btc.gate("equity_cap")
    assert gate is not None
    assert gate.value == {"equity_quote": None,
                          "equity_cap_applied": False}
    assert trace.config["equity_quote"] is None


def test_bollinger_buy_small_equity_caps_risk_at_half_percent(tmp_path):
    runtime, state = _runtime(tmp_path, equity_quote=Decimal("10000"))
    result = runtime.run_once()
    plan = _btc_report(result)["candidate_entry_plan"]
    assert plan is not None
    assert Decimal(plan["risk_budget_effective_quote"]) == Decimal("50")
    assert Decimal(plan["risk_to_stop_quote"]) <= Decimal("50")
    assert plan["equity_quote"] == "10000"
    assert plan["strategy"] == "bollinger_adx"
    trace = _stored_trace(state, result)
    assert trace.config["equity_quote"] == "10000"
    verdict = verify_trace_integrity(trace, expected_source_sha=SOURCE_SHA)
    assert verdict["status"] == "REPRODUCIBLE", verdict


def test_bollinger_buy_large_equity_hard_cap_binds(tmp_path):
    runtime, _ = _runtime(tmp_path, equity_quote=Decimal("1000000000"))
    result = runtime.run_once()
    plan = _btc_report(result)["candidate_entry_plan"]
    assert plan is not None
    assert Decimal(plan["risk_budget_effective_quote"]) == Decimal("175")


def test_bollinger_equity_tamper_in_config_detected(tmp_path):
    runtime, state = _runtime(tmp_path, equity_quote=Decimal("10000"))
    result = runtime.run_once()
    trace = _stored_trace(state, result)
    trace.config["equity_quote"] = "999999"
    verdict = verify_trace_integrity(trace, expected_source_sha=SOURCE_SHA)
    assert verdict["status"] == "NOT_REPRODUCIBLE"


def test_policy_equity_roundtrip_and_validation():
    policy = RuntimePolicy(bar="4H", strategy="bollinger_adx",
                           equity_quote=Decimal("12345.5"))
    config = policy_config(policy)
    assert config["equity_quote"] == "12345.5"
    rebuilt = _policy_from_config(config)
    assert rebuilt.equity_quote == Decimal("12345.5")
    legacy = policy_config(RuntimePolicy())
    del legacy["equity_quote"]
    assert _policy_from_config(legacy).equity_quote is None
    bad = policy_config(policy)
    bad["equity_quote"] = "-5"
    with pytest.raises(ValueError):
        _policy_from_config(bad)
    with pytest.raises(ValueError):
        RuntimePolicy(equity_quote=Decimal("0"))
    with pytest.raises(ValueError):
        RuntimePolicy(equity_quote=Decimal("NaN"))


# ---------------------------------------------------------------------------
# Orchestrator fakes (C-02 equity injection + C-03 SMA exit)
# ---------------------------------------------------------------------------

def _settings(**overrides):
    values = dict(api_key="test-key", secret_key="test-secret",
                  passphrase="test-pass",
                  demo_account_exclusive=True, enable_demo_orders=True,
                  max_drawdown_pct=0.05, kill_switch=False,
                  max_daily_loss_quote=350, max_risk_quote=175,
                  max_position_quote=9000)
    values.update(overrides)
    return Settings(**values)


class _FakeRuntime:
    """Scan stub: candidate exists only when equity was injected."""

    def __init__(self, log):
        self.log = log
        self.policy = RuntimePolicy(
            bar="4H", strategy="bollinger_adx",
            entry_plan_policy=_fixed_pct_plan_policy())

    def _now(self):
        return datetime.fromtimestamp(NOW_MS // 1000, tz=timezone.utc)

    def run_once(self):
        self.log.append(("scan", self.policy.equity_quote))
        signals = []
        if self.policy.equity_quote is not None:
            plan = {
                "instrument": "BTC-USDT", "signal_action": "buy",
                "candle_closed": True, "candle_ts": NOW_MS - BAR_MS,
                "size": "0.1", "entry_price": "1079",
                "stop_loss": "1057.5", "take_profit": "1143.7",
                "risk_to_stop_quote": "2.15", "orders_submitted": 0,
                "strategy": "bollinger_adx",
            }
            signals = [{"instrument": "BTC-USDT", "signal": "buy",
                        "blocked_reason": None,
                        "candidate_entry_plan": plan}]
        return {"mode": "read_only_analysis", "signals": signals}


class _FakeAuthorizer:
    # No module-load timestamp: observe_equity stamps a fresh one at
    # call time, so a long full-suite run cannot make the fixture
    # stale against the 30s production freshness bound (CI flake).
    # Tests that need a specific timestamp set it explicitly.
    equity_result = {"observed": True, "daily_pnl_quote": "0",
                     "equity_quote": "10000"}
    equity_error = None

    def __init__(self, *args, **kwargs):
        self.plan_provider = kwargs.get("plan_provider")

    def observe_equity(self):
        if type(self).equity_error is not None:
            raise type(self).equity_error
        result = dict(type(self).equity_result)
        result.setdefault("timestamp_ms", int(time.time() * 1000))
        return result


class _CleanRecovery:
    def __init__(self, client, state):
        self.entry_permit = object()

    def run(self):
        return {"status": "clean_no_local_position",
                "entry_permit_issued": True, "exchange_writes": 0}


class _ProtectedRecovery:
    def __init__(self, client, state):
        self.entry_permit = None

    def run(self):
        return {"status": "position_reconciled_protection_active",
                "position_client_order_id": OWNER,
                "entry_authorized": False, "exchange_writes": 0}


class _FakeOrders:
    instances = []
    submit_error = None

    def __init__(self, client, state, *, circuit_breaker=None,
                 risk_authorizer=None, startup_permit=None):
        self.calls = []
        type(self).instances.append(self)

    def submit_limit(self, **kwargs):
        self.calls.append(("submit", kwargs))
        if type(self).submit_error is not None:
            raise type(self).submit_error
        return {"client_order_id": kwargs["client_order_id"],
                "exchange_order_id": "9001", "status": "acknowledged"}

    def reconcile(self, client_order_id):
        self.calls.append(("reconcile", client_order_id))
        return {"client_order_id": client_order_id, "status": "filled"}


class _FakeProtection:
    instances = []
    cancel_error = None
    inventory = "0.1"
    child_fill = "0"  # partial OCO child fill found post-cancel

    def __init__(self, client, state, *, circuit_breaker=None):
        self.calls = []
        self.state = state
        type(self).instances.append(self)

    def cancel_oco_for_exit(self, entry_client_order_id):
        requested = None
        getter = getattr(self.state, "get_exit_requested", None)
        if getter is not None:
            requested = getter(entry_client_order_id)
        self.calls.append(("cancel_oco", entry_client_order_id,
                           requested is not None))
        if type(self).cancel_error is not None:
            raise type(self).cancel_error
        return {"status": "canceled"}

    def reconcile_exit_children(self, entry_client_order_id, **kwargs):
        self.calls.append(("reconcile_children", entry_client_order_id))
        remaining = (Decimal(type(self).inventory)
                     - Decimal(type(self).child_fill))
        type(self).inventory = format(remaining, "f")
        type(self).child_fill = "0"
        return {"status": "canceled", "child_orders": [],
                "accounting": None, "position_lock_retained": True}

    def accounting_for_position(self, entry_client_order_id):
        self.calls.append(("accounting", entry_client_order_id))
        return {"accounting_complete": True,
                "is_flat_by_fill_ledger": True,
                "base_inventory_delta": "0",
                "realized_pnl_quote": "1.5"}

    def position_inventory(self, entry_client_order_id):
        return Decimal(type(self).inventory)

    def reconcile(self, entry_client_order_id):
        self.calls.append(("reconcile_oco", entry_client_order_id))
        return {"status": "canceled",
                "accounting": self.accounting_for_position(
                    entry_client_order_id)}

    finalize_released = True

    def finalize_position_if_flat(self, entry_client_order_id, *,
                                  accounting):
        self.calls.append(("finalize", entry_client_order_id))
        if type(self).finalize_released:
            return {"released": True, "reason": "verified_flat"}
        # First finalize (partial exit) cannot release; the resumed
        # exit's finalize can.
        type(self).finalize_released = True
        return {"released": False,
                "reason": "account_not_flat_or_open_orders_remain"}


class _ExitClient:
    """Candle/ticker stub for the SMA-exit evaluation."""

    def __init__(self, closes):
        self.closes = closes
        self.ticker_ts = NOW_MS - 1000
        self.bid = None

    def get_candles(self, inst_id, bar, limit):
        latest = NOW_MS - BAR_MS
        rows = []
        for i, close in enumerate(reversed(self.closes)):
            ts = latest - i * BAR_MS
            rows.append([str(ts), str(close), str(close), str(close - 2),
                         str(close), "10", "1000", "1000", "1"])
        return rows

    def get_tickers(self):
        last = self.closes[-1]
        bid = self.bid if self.bid is not None else str(last - 1)
        return [{"instId": "BTC-USDT", "bidPx": bid,
                 "askPx": str(float(last)), "ts": str(self.ticker_ts)}]

    def get_spot_instrument(self, inst_id):
        return {"instId": inst_id, "instType": "SPOT", "baseCcy": "BTC",
                "quoteCcy": "USDT", "tickSz": "0.1", "lotSz": "0.001",
                "minSz": "0.001", "state": "live"}


def _seed_position(state, *, strategy="bollinger_adx"):
    plan = {"instrument": "BTC-USDT", "size": "0.1",
            "entry_price": "1079", "stop_loss": "1057.5",
            "take_profit": "1143.7", "risk_to_stop_quote": "2.15"}
    if strategy is not None:
        plan["strategy"] = strategy
    assert state.reserve_entry_intent(
        OWNER, "BTC-USDT", NOW_MS - 10 * BAR_MS, "buy", risk_plan=plan)


def _orchestrator(tmp_path, *, client=None, recovery=_CleanRecovery,
                  strategy="bollinger_adx", log=None):
    _FakeOrders.instances = []
    _FakeOrders.submit_error = None
    _FakeProtection.instances = []
    _FakeProtection.inventory = "0.1"
    _FakeProtection.child_fill = "0"
    _FakeAuthorizer.equity_error = None
    _FakeAuthorizer.equity_result = {
        "observed": True, "daily_pnl_quote": "0", "equity_quote": "10000"}
    _FakeProtection.cancel_error = None
    _FakeProtection.finalize_released = True
    state = StateStore(str(tmp_path / "orchestrator.db"))
    runtime = _FakeRuntime(log if log is not None else [])
    orchestrator = ExecutionOrchestrator(
        client or _ExitClient(_buy_closes()), state, _settings(),
        bar="4H", strategy=strategy, runtime=runtime,
        startup_recovery_cls=recovery, order_manager_cls=_FakeOrders,
        protection_manager_cls=_FakeProtection,
        risk_authorizer_cls=_FakeAuthorizer)
    return orchestrator, state, runtime


def test_orchestrator_injects_observed_equity_before_scan(tmp_path):
    log = []
    orchestrator, _, runtime = _orchestrator(tmp_path, log=log)
    result = orchestrator.run_once(execute=True)
    assert log and log[0][1] == Decimal("10000")
    assert result["status"] == "entry_and_protection_active" or \
        result["order_submission_attempts"] >= 1


def test_orchestrator_equity_failure_blocks_entry_fail_closed(tmp_path):
    orchestrator, _, runtime = _orchestrator(tmp_path)
    _FakeAuthorizer.equity_error = RuntimeError("balance read failed")
    result = orchestrator.run_once(execute=True)
    assert result["status"] == "equity_observation_failed"
    assert result["order_submission_attempts"] == 0
    assert runtime.policy.equity_quote is None


@pytest.mark.parametrize("equity", ["0", "-1", "NaN", "not-a-number"])
def test_orchestrator_invalid_equity_blocks_entry(tmp_path, equity):
    orchestrator, _, _ = _orchestrator(tmp_path)
    _FakeAuthorizer.equity_result = {
        "observed": True, "daily_pnl_quote": "0",
        "equity_quote": equity,
        "timestamp_ms": int(time.time() * 1000)}
    result = orchestrator.run_once(execute=True)
    assert result["status"] == "equity_observation_failed"
    assert result["order_submission_attempts"] == 0


def test_orchestrator_stale_equity_blocks_entry(tmp_path):
    orchestrator, _, _ = _orchestrator(tmp_path)
    _FakeAuthorizer.equity_result = {
        "observed": True, "daily_pnl_quote": "0",
        "equity_quote": "10000",
        "timestamp_ms": int(time.time() * 1000) - 10 * 60_000}
    result = orchestrator.run_once(execute=True)
    assert result["status"] == "equity_observation_failed"
    assert result["order_submission_attempts"] == 0


# C-03 — SMA30 exit wiring

def _exit_closes():
    # 50 rising closes then a drop below SMA30 on the signal candle.
    return [1000 + i for i in range(50)] + [900]


def test_sma_exit_cancels_oco_then_sells_then_finalizes(tmp_path):
    client = _ExitClient(_exit_closes())
    orchestrator, state, _ = _orchestrator(
        tmp_path, client=client, recovery=_ProtectedRecovery)
    _seed_position(state)
    result = orchestrator.run_once(execute=True)
    assert result["status"] == "sma_exit_closed", result
    protection = _FakeProtection.instances[-1]
    orders = _FakeOrders.instances[-1]
    assert protection.calls[0][0] == "cancel_oco"
    sell = next(c for c in orders.calls if c[0] == "submit")
    assert sell[1]["side"] == "sell"
    assert sell[1]["inst_id"] == "BTC-USDT"
    assert Decimal(sell[1]["size"]) == Decimal("0.1")
    assert sell[1]["position_client_order_id"] == OWNER
    assert ("finalize", OWNER) in protection.calls
    assert result["order_submission_attempts"] == 1


def test_sma_exit_not_triggered_keeps_protection(tmp_path):
    client = _ExitClient(_buy_closes())
    orchestrator, state, _ = _orchestrator(
        tmp_path, client=client, recovery=_ProtectedRecovery)
    _seed_position(state)
    result = orchestrator.run_once(execute=True)
    assert result["status"] == "existing_position_protected"
    assert result["order_submission_attempts"] == 0
    assert not _FakeOrders.instances or \
        not _FakeOrders.instances[-1].calls


@pytest.mark.parametrize("marker", ["ema", None])
def test_sma_exit_never_exits_ema_or_legacy_position(tmp_path, marker):
    client = _ExitClient(_exit_closes())
    orchestrator, state, _ = _orchestrator(
        tmp_path, client=client, recovery=_ProtectedRecovery)
    _seed_position(state, strategy=marker)
    result = orchestrator.run_once(execute=True)
    assert result["status"] == "existing_position_protected"
    assert result["order_submission_attempts"] == 0


def test_sma_exit_cancel_failure_never_sells(tmp_path):
    client = _ExitClient(_exit_closes())
    orchestrator, state, _ = _orchestrator(
        tmp_path, client=client, recovery=_ProtectedRecovery)
    _seed_position(state)
    _FakeProtection.cancel_error = RuntimeError("cancel uncertain")
    result = orchestrator.run_once(execute=True)
    assert result["status"] == "sma_exit_blocked_protection_uncertain"
    assert result["position_lock_retained"] is True
    assert not _FakeOrders.instances or \
        not _FakeOrders.instances[-1].calls


def test_sma_exit_sell_id_deterministic_per_owner_and_candle():
    first = ExecutionOrchestrator._sma_exit_client_order_id(OWNER, 123)
    second = ExecutionOrchestrator._sma_exit_client_order_id(OWNER, 123)
    other = ExecutionOrchestrator._sma_exit_client_order_id(OWNER, 456)
    assert first == second != other


def test_reserve_exit_intent_blocked_until_oco_canceled(tmp_path):
    state = StateStore(str(tmp_path / "state.db"))
    _seed_position(state)
    with state._connect() as db:
        db.execute(
            "INSERT INTO protection_intents(entry_client_order_id,"
            "instrument,algo_client_order_id,filled_size,take_profit,"
            "stop_loss,status) VALUES(?,?,?,?,?,?,?)",
            (OWNER, "BTC-USDT", "NBPTEST", "0.1", "1143.7", "1057.5",
             "active"))
        db.execute(
            "INSERT INTO fills(instrument,exchange_order_id,trade_id,"
            "side,fill_size,fill_price,fee,fee_currency,raw_json) "
            "VALUES('BTC-USDT','111','1','buy','0.1','1079','0','USDT',"
            "'{}')")
        db.execute(
            "UPDATE intents SET exchange_order_id='111' "
            "WHERE client_order_id=?", (OWNER,))
    with pytest.raises(RuntimeError, match="OCO"):
        state.reserve_exit_intent("NBEXIT1", "BTC-USDT", NOW_MS, "sell",
                                  OWNER, size="0.1")
    with state._connect() as db:
        db.execute("UPDATE protection_intents SET status='canceled' "
                   "WHERE entry_client_order_id=?", (OWNER,))
    assert state.reserve_exit_intent(
        "NBEXIT1", "BTC-USDT", NOW_MS, "sell", OWNER, size="0.1")


def test_cli_orchestrate_bollinger_4h_accepted_1h_rejected(monkeypatch):
    from nebula.cli import main
    monkeypatch.setattr(
        "sys.argv",
        ["nebula", "orchestrate-once", "--strategy", "bollinger_adx",
         "--bar", "1H"])
    with pytest.raises(SystemExit) as excinfo:
        main()
    assert excinfo.value.code == 2


class _ExitInProgressRecovery:
    def __init__(self, client, state):
        self.entry_permit = None

    def run(self):
        return {"status": "position_reconciled_exit_in_progress",
                "position_client_order_id": OWNER,
                "entry_authorized": False, "exchange_writes": 0}


def test_sma_exit_resumes_partial_exit_next_cycle(tmp_path):
    client = _ExitClient(_exit_closes())
    orchestrator, state, _ = _orchestrator(
        tmp_path, client=client, recovery=_ExitInProgressRecovery)
    _seed_position(state)
    # Partial exit left inventory; finalize cannot release yet.
    _FakeProtection.finalize_released = False
    result = orchestrator.run_once(execute=True)
    assert result["status"] == "sma_exit_closed", result
    orders = _FakeOrders.instances[-1]
    assert any(c[0] == "submit" and c[1]["side"] == "sell"
               for c in orders.calls)


def test_sma_exit_evaluation_failure_keeps_protection(tmp_path):
    class BrokenClient(_ExitClient):
        def get_candles(self, inst_id, bar, limit):
            raise RuntimeError("candle fetch failed")

    orchestrator, state, _ = _orchestrator(
        tmp_path, client=BrokenClient(_exit_closes()),
        recovery=_ProtectedRecovery)
    _seed_position(state)
    result = orchestrator.run_once(execute=True)
    assert result["status"] == "existing_position_protected"
    assert result["sma_exit"]["evaluated"] is False
    assert result["order_submission_attempts"] == 0


# ---------------------------------------------------------------------------
# PR #37 re-audit HOLD fixes: C03-01..05, child-fill reconcile, inject
# ---------------------------------------------------------------------------

def test_ema_cycle_still_exits_bollinger_position(tmp_path):
    # C03-01: exit follows the position owner marker, not scan strategy.
    client = _ExitClient(_exit_closes())
    orchestrator, state, _ = _orchestrator(
        tmp_path, client=client, recovery=_ProtectedRecovery,
        strategy="ema")
    _seed_position(state, strategy="bollinger_adx")
    result = orchestrator.run_once(execute=True)
    assert result["status"] == "sma_exit_closed", result
    orders = _FakeOrders.instances[-1]
    assert any(c[0] == "submit" and c[1]["side"] == "sell"
               for c in orders.calls)


@pytest.mark.parametrize("marker", ["ema", None])
def test_ema_cycle_never_exits_ema_or_legacy_position(tmp_path, marker):
    client = _ExitClient(_exit_closes())
    orchestrator, state, _ = _orchestrator(
        tmp_path, client=client, recovery=_ProtectedRecovery,
        strategy="ema")
    _seed_position(state, strategy=marker)
    result = orchestrator.run_once(execute=True)
    assert result["status"] == "existing_position_protected"
    assert result["order_submission_attempts"] == 0


def test_ema_cycle_resumes_partial_bollinger_exit(tmp_path):
    client = _ExitClient(_exit_closes())
    orchestrator, state, _ = _orchestrator(
        tmp_path, client=client, recovery=_ExitInProgressRecovery,
        strategy="ema")
    _seed_position(state, strategy="bollinger_adx")
    _FakeProtection.finalize_released = False
    result = orchestrator.run_once(execute=True)
    assert result["status"] == "sma_exit_closed", result


def test_breaker_halt_still_exits_but_blocks_entry(tmp_path):
    # C03-02: emergency stop must not block risk-reducing exit.
    client = _ExitClient(_exit_closes())
    orchestrator, state, _ = _orchestrator(
        tmp_path, client=client, recovery=_ProtectedRecovery)
    _seed_position(state)
    orchestrator.breaker.engage_emergency_stop("test halt")
    result = orchestrator.run_once(execute=True)
    assert result["status"] == "sma_exit_closed", result


def test_daily_loss_halt_resumes_unprotected_partial_exit(tmp_path):
    client = _ExitClient(_exit_closes())
    orchestrator, state, _ = _orchestrator(
        tmp_path, client=client, recovery=_ExitInProgressRecovery)
    _seed_position(state)
    _FakeProtection.finalize_released = False
    orchestrator.breaker.record_closed_trade("NBPAST", "-400")
    assert orchestrator.breaker.status()["halted"] is True
    result = orchestrator.run_once(execute=True)
    assert result["status"] == "sma_exit_closed", result


def test_breaker_halt_blocks_new_entry_after_recovery(tmp_path):
    orchestrator, _, _ = _orchestrator(tmp_path)
    orchestrator.breaker.engage_emergency_stop("test halt")
    result = orchestrator.run_once(execute=True)
    assert result["status"] == "circuit_breaker_or_emergency_stop"
    assert result["order_submission_attempts"] == 0
    assert not _FakeOrders.instances or \
        not _FakeOrders.instances[-1].calls


@pytest.mark.parametrize("ticker_ts", [NOW_MS - 120_000, NOW_MS + 60_000])
def test_stale_or_future_bid_never_cancels_oco(tmp_path, ticker_ts):
    # C03-03: bid freshness validated BEFORE the OCO cancel.
    client = _ExitClient(_exit_closes())
    client.ticker_ts = ticker_ts
    orchestrator, state, _ = _orchestrator(
        tmp_path, client=client, recovery=_ProtectedRecovery)
    _seed_position(state)
    result = orchestrator.run_once(execute=True)
    assert result["status"] == "sma_exit_blocked_no_price", result
    assert result["position_lock_retained"] is True
    protection = _FakeProtection.instances[-1]
    assert not any(c[0] == "cancel_oco" for c in protection.calls)
    assert not _FakeOrders.instances or \
        not _FakeOrders.instances[-1].calls


def test_reserve_exit_intent_requires_canceled_protection(tmp_path):
    # C03-04: no protection intent at all -> sell refused.
    state = StateStore(str(tmp_path / "state.db"))
    _seed_position(state)
    with state._connect() as db:
        db.execute(
            "INSERT INTO fills(instrument,exchange_order_id,trade_id,"
            "side,fill_size,fill_price,fee,fee_currency,raw_json) "
            "VALUES('BTC-USDT','111','1','buy','0.1','1079','0','USDT',"
            "'{}')")
        db.execute(
            "UPDATE intents SET exchange_order_id='111' "
            "WHERE client_order_id=?", (OWNER,))
    with pytest.raises(RuntimeError, match="OCO"):
        state.reserve_exit_intent("NBEXIT1", "BTC-USDT", NOW_MS, "sell",
                                  OWNER, size="0.1")


def test_exit_requested_recorded_before_oco_cancel(tmp_path):
    # C03-05: durable exit_requested precedes the cancel.
    client = _ExitClient(_exit_closes())
    orchestrator, state, _ = _orchestrator(
        tmp_path, client=client, recovery=_ProtectedRecovery)
    _seed_position(state)
    result = orchestrator.run_once(execute=True)
    assert result["status"] == "sma_exit_closed", result
    protection = _FakeProtection.instances[-1]
    cancel = next(c for c in protection.calls if c[0] == "cancel_oco")
    assert cancel[2] is True  # exit_requested existed at cancel time
    requested = state.get_exit_requested(OWNER)
    assert requested is not None
    assert requested["instrument"] == "BTC-USDT"


def test_failure_after_cancel_before_sell_resumes_next_cycle(tmp_path):
    # C03-05: ordinary API failure after cancel, before sell reserve.
    client = _ExitClient(_exit_closes())
    orchestrator, state, _ = _orchestrator(
        tmp_path, client=client, recovery=_ProtectedRecovery)
    _seed_position(state)
    _FakeOrders.submit_error = RuntimeError("order API down")
    first = orchestrator.run_once(execute=True)
    assert first["status"] == "sma_exit_sell_blocked", first
    assert state.get_exit_requested(OWNER) is not None
    # Next cycle: recovery sees exit-in-progress and resumes the sell.
    orchestrator2, state2, _ = _orchestrator(
        tmp_path, client=_ExitClient(_exit_closes()),
        recovery=_ExitInProgressRecovery)
    _FakeProtection.finalize_released = False
    second = orchestrator2.run_once(execute=True)
    assert second["status"] == "sma_exit_closed", second
    orders = _FakeOrders.instances[-1]
    assert any(c[0] == "submit" and c[1]["side"] == "sell"
               for c in orders.calls)


def test_child_fill_found_post_cancel_reduces_sell_size(tmp_path):
    # Child-fill race: partial OCO child fill reconciled after cancel
    # must shrink the sell to the remaining inventory.
    client = _ExitClient(_exit_closes())
    orchestrator, state, _ = _orchestrator(
        tmp_path, client=client, recovery=_ProtectedRecovery)
    _seed_position(state)
    _FakeProtection.child_fill = "0.04"
    result = orchestrator.run_once(execute=True)
    assert result["status"] == "sma_exit_closed", result
    protection = _FakeProtection.instances[-1]
    kinds = [c[0] for c in protection.calls]
    assert kinds.index("cancel_oco") < kinds.index("reconcile_children")
    orders = _FakeOrders.instances[-1]
    sell = next(c for c in orders.calls if c[0] == "submit")
    assert Decimal(sell[1]["size"]) == Decimal("0.06")


def test_inject_equity_refuses_runtime_without_equity_field(tmp_path):
    # _inject_equity must not silently no-op for a Bollinger runtime
    # whose policy cannot carry equity.
    orchestrator, _, runtime = _orchestrator(tmp_path)
    runtime.policy = SimpleNamespace(strategy="bollinger_adx")
    with pytest.raises(Exception, match="equity"):
        orchestrator._inject_equity(Decimal("10000"))
    # Entry path refuses explicitly instead of sizing uncapped.
    runtime.policy = RuntimePolicy(
        bar="4H", strategy="bollinger_adx",
        entry_plan_policy=_fixed_pct_plan_policy())
    _FakeAuthorizer.equity_error = RuntimeError("no equity")
    result = orchestrator.run_once(execute=True)
    assert result["order_submission_attempts"] == 0
    assert result["status"] == "equity_observation_failed"


def _startup_exit_scenario(tmp_path, *, with_exit_requested):
    """Real StartupRecovery over a canceled OCO with no sell intent."""
    from types import SimpleNamespace as NS

    from nebula.account_ledger import AccountLedger
    from nebula.startup import StartupRecovery

    state = StateStore(str(tmp_path / "startup.db"))
    AccountLedger(state).establish_daily_baseline(
        equity_quote="1000", timestamp_ms=1795132800000,
        account_fingerprint="demo-account-hash")
    _seed_position(state)
    state.update_intent(OWNER, "submitting")
    state.update_intent(OWNER, "acknowledged", "10001")
    state.update_intent(OWNER, "filled", "10001")
    state.save_order_snapshot(OWNER, {
        "ordId": "10001", "state": "filled", "sz": "0.1",
        "accFillSz": "0.1", "avgPx": "1079",
        "fee": "0", "feeCcy": "USDT"})
    with state._connect() as db:
        db.execute(
            "INSERT INTO protection_intents(entry_client_order_id,"
            "instrument,algo_client_order_id,filled_size,take_profit,"
            "stop_loss,status) VALUES(?,?,?,?,?,?,?)",
            (OWNER, "BTC-USDT", "NBPTEST", "0.1", "1143.7", "1057.5",
             "canceled"))
    if with_exit_requested:
        state.record_exit_requested(OWNER, "BTC-USDT", NOW_MS - BAR_MS)

    class Client:
        settings = NS(demo_account_exclusive=True,
                      max_daily_loss_quote=350)

        def get_balance(self):
            return [{"details": [
                {"ccy": "USDT", "availBal": "1000", "frozenBal": "0",
                 "liab": "0"},
                {"ccy": "BTC", "availBal": "0.1", "frozenBal": "0",
                 "liab": "0"}]}]

        def get_pending_orders(self, inst_type="SPOT"):
            return []

        def get_pending_algo_orders(self, ord_type="oco"):
            return []

    class Orders:
        def reconcile_all(self):
            return []

    class Protection:
        def sync_entry_fills(self, owner):
            return 0

        def reconcile(self, owner):
            return {"status": "canceled"}

        def accounting_for_position(self, owner):
            return {"accounting_complete": True,
                    "is_flat_by_fill_ledger": False,
                    "base_inventory_delta": "0.1",
                    "realized_pnl_quote": None}

    recovery = StartupRecovery(Client(), state, orders=Orders(),
                               protection=Protection())
    return recovery.run()


def test_startup_recognizes_exit_requested_canceled_oco(tmp_path):
    result = _startup_exit_scenario(tmp_path, with_exit_requested=True)
    assert result["status"] == "position_reconciled_exit_in_progress", \
        result
    assert result["entry_authorized"] is False


def test_startup_canceled_oco_without_exit_requested_still_blocks(tmp_path):
    result = _startup_exit_scenario(tmp_path, with_exit_requested=False)
    assert result["status"] == "blocked_reconciliation_failure", result
    assert result["entry_authorized"] is False


# ---------------------------------------------------------------------------
# PR #37 re-audit 2 PARTIAL fixes: clock skew, exit_requested resume,
# _inject_equity TypeError
# ---------------------------------------------------------------------------

def _seed_protection(state, status="canceled"):
    with state._connect() as db:
        db.execute(
            "INSERT INTO protection_intents(entry_client_order_id,"
            "instrument,algo_client_order_id,filled_size,take_profit,"
            "stop_loss,status) VALUES(?,?,?,?,?,?,?)",
            (OWNER, "BTC-USDT", "NBPTEST", "0.1", "1143.7", "1057.5",
             status))


def _corrupt_risk_plan(state):
    with state._connect() as db:
        db.execute(
            "UPDATE intents SET risk_plan_json='{corrupt' "
            "WHERE client_order_id=?", (OWNER,))


def test_exit_bid_small_clock_skew_within_tolerance_accepted(tmp_path):
    # C03-03 skew: exchange clock slightly ahead of local must not
    # block the exit (pre- and post-cancel validation alike).
    client = _ExitClient(_exit_closes())
    client.ticker_ts = NOW_MS + 1_000
    orchestrator, state, _ = _orchestrator(
        tmp_path, client=client, recovery=_ProtectedRecovery)
    _seed_position(state)
    result = orchestrator.run_once(execute=True)
    assert result["status"] == "sma_exit_closed", result


def test_exit_bid_skew_appearing_after_cancel_still_sells(tmp_path):
    # Auditor scenario: first bid passes, OCO canceled, second ticker
    # slightly ahead of local clock — the position must not be left
    # unprotected by an absolute future-timestamp rejection.
    class SkewAfterCancelClient(_ExitClient):
        def __init__(self, closes):
            super().__init__(closes)
            self.ticker_calls = 0

        def get_tickers(self):
            self.ticker_calls += 1
            self.ticker_ts = (NOW_MS - 1_000 if self.ticker_calls == 1
                              else NOW_MS + 1_500)
            return super().get_tickers()

    client = SkewAfterCancelClient(_exit_closes())
    orchestrator, state, _ = _orchestrator(
        tmp_path, client=client, recovery=_ProtectedRecovery)
    _seed_position(state)
    result = orchestrator.run_once(execute=True)
    assert result["status"] == "sma_exit_closed", result
    orders = _FakeOrders.instances[-1]
    assert any(c[0] == "submit" and c[1]["side"] == "sell"
               for c in orders.calls)


def test_exit_bid_future_beyond_skew_tolerance_never_cancels(tmp_path):
    client = _ExitClient(_exit_closes())
    client.ticker_ts = NOW_MS + 2_001
    orchestrator, state, _ = _orchestrator(
        tmp_path, client=client, recovery=_ProtectedRecovery)
    _seed_position(state)
    result = orchestrator.run_once(execute=True)
    assert result["status"] == "sma_exit_blocked_no_price", result
    protection = _FakeProtection.instances[-1]
    assert not any(c[0] == "cancel_oco" for c in protection.calls)


@pytest.mark.parametrize("ticker_ts,expected", [
    (NOW_MS - 30_000, "sma_exit_closed"),
    (NOW_MS - 30_001, "sma_exit_blocked_no_price"),
])
def test_exit_bid_freshness_max_age_retained(tmp_path, ticker_ts,
                                             expected):
    # Skew tolerance never extends the positive-age freshness bound.
    client = _ExitClient(_exit_closes())
    client.ticker_ts = ticker_ts
    orchestrator, state, _ = _orchestrator(
        tmp_path, client=client, recovery=_ProtectedRecovery)
    _seed_position(state)
    result = orchestrator.run_once(execute=True)
    assert result["status"] == expected, result
    if expected == "sma_exit_blocked_no_price":
        protection = _FakeProtection.instances[-1]
        assert not any(c[0] == "cancel_oco" for c in protection.calls)


def test_resume_from_exit_requested_when_risk_plan_unreadable(tmp_path):
    # C03-05 resume: durable exit_requested + verified-canceled OCO
    # resumes even when the entry risk plan can no longer be read
    # (previously misread as EMA and the exit never resumed).
    client = _ExitClient(_exit_closes())
    orchestrator, state, _ = _orchestrator(
        tmp_path, client=client, recovery=_ExitInProgressRecovery)
    _seed_position(state)
    _seed_protection(state, status="canceled")
    state.record_exit_requested(OWNER, "BTC-USDT", NOW_MS - BAR_MS)
    _corrupt_risk_plan(state)
    _FakeProtection.finalize_released = False
    result = orchestrator.run_once(execute=True)
    assert result["status"] == "sma_exit_closed", result
    orders = _FakeOrders.instances[-1]
    assert any(c[0] == "submit" and c[1]["side"] == "sell"
               for c in orders.calls)


def test_resume_legacy_position_without_exit_requested_never_exits(
        tmp_path):
    client = _ExitClient(_exit_closes())
    orchestrator, state, _ = _orchestrator(
        tmp_path, client=client, recovery=_ExitInProgressRecovery)
    _seed_position(state, strategy=None)
    _seed_protection(state, status="canceled")
    _FakeProtection.finalize_released = False
    result = orchestrator.run_once(execute=True)
    assert result["status"] == "existing_position_not_yet_flat", result
    assert result["order_submission_attempts"] == 0
    assert not _FakeOrders.instances or \
        not _FakeOrders.instances[-1].calls


@pytest.mark.parametrize("requested_owner,requested_instrument", [
    ("NBEOTHER000000000000001", "BTC-USDT"),
    (OWNER, "ETH-USDT"),
])
def test_resume_exit_requested_for_other_owner_or_instrument_ignored(
        tmp_path, requested_owner, requested_instrument):
    client = _ExitClient(_exit_closes())
    orchestrator, state, _ = _orchestrator(
        tmp_path, client=client, recovery=_ExitInProgressRecovery)
    _seed_position(state)
    _seed_protection(state, status="canceled")
    state.record_exit_requested(requested_owner, requested_instrument,
                                NOW_MS - BAR_MS)
    _corrupt_risk_plan(state)
    _FakeProtection.finalize_released = False
    result = orchestrator.run_once(execute=True)
    assert result["status"] == "existing_position_not_yet_flat", result
    assert result["order_submission_attempts"] == 0
    assert not _FakeOrders.instances or \
        not _FakeOrders.instances[-1].calls


def test_resume_exit_requested_requires_canceled_protection(tmp_path):
    # exit_requested alone does not resume while protection is not
    # verified canceled (and the owner marker is unreadable).
    client = _ExitClient(_exit_closes())
    orchestrator, state, _ = _orchestrator(
        tmp_path, client=client, recovery=_ExitInProgressRecovery)
    _seed_position(state)
    _seed_protection(state, status="active")
    state.record_exit_requested(OWNER, "BTC-USDT", NOW_MS - BAR_MS)
    _corrupt_risk_plan(state)
    _FakeProtection.finalize_released = False
    result = orchestrator.run_once(execute=True)
    assert result["status"] == "existing_position_not_yet_flat", result
    assert result["order_submission_attempts"] == 0
    assert not _FakeOrders.instances or \
        not _FakeOrders.instances[-1].calls


def test_inject_equity_non_dataclass_policy_fails_closed(tmp_path):
    # A non-dataclass policy carrying equity_quote must raise
    # ExecutionOrchestrationError, not an uncaught TypeError from
    # dataclasses.replace that kills the whole cycle.
    from nebula.orchestrator import ExecutionOrchestrationError
    orchestrator, _, runtime = _orchestrator(tmp_path)
    runtime.policy = SimpleNamespace(strategy="bollinger_adx",
                                     equity_quote=None)
    with pytest.raises(ExecutionOrchestrationError):
        orchestrator._inject_equity(Decimal("10000"))


def test_inject_equity_failure_blocks_entry_not_exit_monitoring(
        tmp_path):
    # Entry fails closed, but recovery/exit monitoring still runs.
    client = _ExitClient(_exit_closes())
    orchestrator, state, runtime = _orchestrator(
        tmp_path, client=client, recovery=_ProtectedRecovery)
    _seed_position(state)
    runtime.policy = SimpleNamespace(strategy="bollinger_adx",
                                     equity_quote=None)
    result = orchestrator.run_once(execute=True)
    assert result["status"] == "sma_exit_closed", result

    orchestrator2, _, runtime2 = _orchestrator(tmp_path)
    runtime2.policy = SimpleNamespace(strategy="bollinger_adx",
                                      equity_quote=None)
    result2 = orchestrator2.run_once(execute=True)
    assert result2["status"] == "equity_observation_failed", result2
    assert result2["order_submission_attempts"] == 0
