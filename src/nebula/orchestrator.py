"""Fail-closed single-cycle orchestration for NEBULA Spot Demo.

Default operation is shadow-only. Demo order execution requires an explicit
caller opt-in plus every existing Settings, account, startup, portfolio-risk,
position-lock, and OCO protection gate. This module never supports live trading.
"""
from dataclasses import is_dataclass as _is_dataclass
from dataclasses import replace as _dataclass_replace
from decimal import Decimal, InvalidOperation
import hashlib
import time

from .config import SafetyError
from .entry_plan import EntryPlanPolicy
from .runtime import ReadOnlyRuntime, RuntimePolicy

# C03-03 clock-skew tolerance for exit ticker timestamps. The OKX
# client exposes no server-time endpoint, so a small explicit
# tolerance is safer than adding a new time-sync call path. 2s is
# far above NTP-disciplined clock error (sub-second) and 1/15 of
# the 30s freshness bound; it only forgives a negative age (clamped
# to zero) and never extends the positive-age freshness bound.
EXIT_TICKER_CLOCK_SKEW_TOLERANCE_MS = 2_000

# Same M-02/M-03 test-cycle restriction as preflight: forward-test
# candidate selection may only pick BTC or ETH until a fill is proven.
TEST_CYCLE_INSTRUMENTS = frozenset({"BTC-USDT", "ETH-USDT"})


class ExecutionOrchestrationError(RuntimeError):
    pass


class ExecutionOrchestrator:
    """Coordinate one scan → recovery → risk → entry → OCO cycle.

    execute=False is strictly read-only and does not perform private account reads.
    execute=True is an explicit Demo-only opt-in; it still cannot override the
    immutable Demo adapter, Settings write gate, kill switch, account attestation,
    StartupRecovery permit, or portfolio authorization.
    """

    BAR_MS = {"1H": 3_600_000, "4H": 14_400_000, "1D": 86_400_000}

    def __init__(self, client, state_store, settings, *, bar="1H",
                 strategy="ema", runtime=None,
                 startup_recovery_cls=None, order_manager_cls=None,
                 protection_manager_cls=None, risk_authorizer_cls=None):
        if bar not in self.BAR_MS:
            raise ValueError("V1 orchestrator supports only 1H, 4H, or 1D")
        self.client = client
        self.state = state_store
        self.settings = settings
        self.bar = bar
        self.startup_recovery_cls = startup_recovery_cls
        self.order_manager_cls = order_manager_cls
        self.protection_manager_cls = protection_manager_cls
        self.risk_authorizer_cls = risk_authorizer_cls

        self.breaker = None
        if getattr(settings, "max_daily_loss_quote", 0) > 0:
            from .risk_controls import CircuitBreaker
            self.breaker = CircuitBreaker(state_store, settings.max_daily_loss_quote)

        self.strategy = strategy
        plan_policy = None
        if (getattr(settings, "max_risk_quote", 0) > 0
                and getattr(settings, "max_position_quote", 0) > 0):
            plan_policy = EntryPlanPolicy(
                risk_budget_quote=Decimal(str(settings.max_risk_quote)),
                max_notional_quote=Decimal(str(settings.max_position_quote)),
                fee_bps=Decimal(str(settings.fee_bps)),
                slippage_bps=Decimal(str(settings.slippage_bps)),
                # C-02/C-03: Lengan C sizes from the frozen fixed
                # percentages; EMA keeps the ATR plan. RuntimePolicy
                # rejects any other pairing (hardening).
                stop_mode=("fixed_pct" if strategy == "bollinger_adx"
                           else "atr"),
            )
        # RuntimePolicy enforces the frozen Lengan C scope (4H,
        # parameters, plan mode); an off-scope orchestrator cannot
        # even be constructed.
        policy = RuntimePolicy(bar=bar, strategy=strategy,
                               entry_plan_policy=plan_policy)
        self.runtime = runtime or ReadOnlyRuntime(
            client, state_store, policy=policy, circuit_breaker=self.breaker
        )

    @staticmethod
    def _client_order_id(instrument: str, candle_ts: int) -> str:
        digest = hashlib.sha256(f"{instrument}|{int(candle_ts)}".encode()).hexdigest()[:24].upper()
        return "NBE" + digest

    @staticmethod
    def _sma_exit_client_order_id(owner: str, candle_ts: int) -> str:
        """Deterministic SMA-exit sell id: one sell per owner+candle.

        A repeated cycle on the same signal candle reuses the id and
        the durable intent blocks a second submission; the next
        candle gets a fresh id for any remaining inventory.
        """
        digest = hashlib.sha256(
            f"sma_exit|{owner}|{int(candle_ts)}".encode()
        ).hexdigest()[:24].upper()
        return "NBX" + digest

    def _record(self, event_type, details):
        try:
            self.state.record_event(event_type, None, details)
        except Exception:
            # Audit-write failure must never turn a denied execution into an allowed one.
            pass

    def _candidate(self, scan: dict):
        for item in scan.get("signals", []):
            if (item.get("signal") == "buy" and item.get("blocked_reason") is None
                    and item.get("instrument") in TEST_CYCLE_INSTRUMENTS
                    and isinstance(item.get("candidate_entry_plan"), dict)):
                plan = item["candidate_entry_plan"]
                if (plan.get("signal_action") == "buy"
                        and plan.get("candle_closed") is True
                        and plan.get("orders_submitted") == 0
                        and plan.get("instrument") == item.get("instrument")):
                    return item
        return None


    def _observe_equity(self, plan):
        """Observe reconciled equity; return (observation, equity|None).

        C-02: the equity figure is the valuation-complete,
        freshness-bounded account equity from the same reconciliation
        that marks daily PnL — never a raw balance read. Anything
        missing, non-positive, non-finite, or stale yields equity
        None and the caller fails closed for entry.
        """
        from .risk_authorizer import PortfolioRiskAuthorizer
        observer_cls = self.risk_authorizer_cls or PortfolioRiskAuthorizer
        observer = observer_cls(
            self.client, self.state, self.settings,
            plan_provider=lambda **_: plan,
            bar_ms=self.BAR_MS[self.bar],
        )
        observation = observer.observe_equity()
        equity = None
        try:
            raw = observation.get("equity_quote")
            candidate = Decimal(str(raw)) if raw is not None else None
            timestamp_ms = observation.get("timestamp_ms")
            max_age = getattr(self.settings, "market_data_max_age_ms",
                              30_000)
            age_ms = int(time.time() * 1000) - int(timestamp_ms)
            if (candidate is not None and candidate.is_finite()
                    and candidate > 0
                    and -max_age <= age_ms <= max_age):
                equity = candidate
            elif self.strategy == "bollinger_adx":
                # Only Lengan C sizing consumes the equity figure;
                # EMA observation semantics are unchanged.
                observation = {**observation, "observed": False,
                               "error_type": "EquityUnavailableOrStale"}
        except (InvalidOperation, TypeError, ValueError):
            if self.strategy == "bollinger_adx":
                observation = {**observation, "observed": False,
                               "error_type": "EquityUnavailableOrStale"}
        return observation, equity

    def _inject_equity(self, equity):
        """Pin this cycle's observed equity into the runtime policy.

        Fail-closed (PR #37 re-audit): a Bollinger runtime whose
        policy cannot carry equity_quote must refuse explicitly —
        silently sizing without the 0.5% cap is exactly the C-02
        failure this wiring exists to prevent.
        """
        policy = getattr(self.runtime, "policy", None)
        if policy is None or not hasattr(policy, "equity_quote"):
            raise ExecutionOrchestrationError(
                "Bollinger runtime policy has no equity_quote field; "
                "refusing to size without the equity cap")
        if not _is_dataclass(policy) or isinstance(policy, type):
            # A non-dataclass policy carrying equity_quote would make
            # dataclasses.replace raise an uncaught TypeError and
            # kill the cycle before recovery/exit monitoring. Fail
            # closed for entry instead, exactly like a missing field.
            raise ExecutionOrchestrationError(
                "Bollinger runtime policy is not a dataclass; "
                "refusing to size without the equity cap")
        try:
            self.runtime.policy = _dataclass_replace(
                policy, equity_quote=equity)
        except (TypeError, ValueError) as exc:
            raise ExecutionOrchestrationError(
                "Bollinger runtime policy rejected equity injection; "
                "refusing to size without the equity cap") from exc

    def _now_ms(self):
        """Cycle clock: the runtime's clock when it has one."""
        runtime_now = getattr(self.runtime, "_now", None)
        if callable(runtime_now):
            return int(runtime_now().timestamp() * 1000)
        return int(time.time() * 1000)

    def _validated_exit_bid_price(self, instrument):
        """Fresh, sane limit price for the SMA-exit sell (C03-03).

        Validates the ticker BEFORE it is used for anything: bid
        positive/finite, timestamp present, not in the future beyond
        EXIT_TICKER_CLOCK_SKEW_TOLERANCE_MS, and effective age within
        market_data_max_age_ms. A small negative age (exchange clock
        slightly ahead of local) is clamped to zero so a persistent
        skew cannot strand a position whose OCO was already canceled
        on an earlier, passing validation; the positive-age bound is
        never extended. Raises ValueError otherwise; the caller must
        not cancel the OCO on a failed validation.
        """
        tickers = self.client.get_tickers()
        ticker = next((row for row in tickers
                       if isinstance(row, dict)
                       and row.get("instId") == instrument), None)
        if ticker is None:
            raise ValueError("exit ticker is missing")
        bid = Decimal(str(ticker["bidPx"]))
        if not bid.is_finite() or bid <= 0:
            raise ValueError("exit bid is not positive and finite")
        ts_raw = ticker.get("ts")
        if ts_raw is None or not str(ts_raw).strip().isdigit():
            raise ValueError("exit ticker timestamp is missing")
        age_ms = self._now_ms() - int(ts_raw)
        max_age = getattr(self.settings, "market_data_max_age_ms",
                          30_000)
        if age_ms < -EXIT_TICKER_CLOCK_SKEW_TOLERANCE_MS:
            raise ValueError("exit ticker timestamp is in the future")
        # Effective age: small negative skew clamps to zero; the
        # freshness maximum itself is unchanged.
        if max(age_ms, 0) > max_age:
            raise ValueError("exit ticker is stale")
        from .instruments import SpotInstrument
        spec = SpotInstrument.from_okx(
            self.client.get_spot_instrument(instrument))
        price = (bid // spec.tick_size) * spec.tick_size
        if price <= 0:
            raise ValueError("bid below one tick")
        return price

    def _position_strategy(self, owner):
        """Owning strategy of the locked position (legacy = EMA)."""
        try:
            risk_plan = self.state.get_entry_risk_plan(owner)
        except Exception:
            return "ema"
        strategy = (risk_plan or {}).get("strategy")
        return strategy if strategy in {"ema", "bollinger_adx"} else "ema"

    def _valid_exit_requested(self, owner, instrument):
        """Durable exit decision bound to this owner+instrument.

        C03-05 resume: a valid record is itself proof the SMA exit
        was decided for this locked position, so resuming must not
        depend on re-reading the entry risk plan — a corrupt or
        missing plan previously read as EMA and stranded the
        unprotected position. Anything malformed or bound to another
        instrument returns None (fail-closed).
        """
        if not owner or not instrument:
            return None
        try:
            requested = self.state.get_exit_requested(owner)
        except Exception:
            return None
        if not isinstance(requested, dict):
            return None
        if requested.get("instrument") != instrument:
            return None
        if requested.get("strategy") not in (None, "bollinger_adx"):
            return None
        candle_ts = requested.get("candle_ts")
        if (not isinstance(candle_ts, int)
                or isinstance(candle_ts, bool) or candle_ts <= 0):
            return None
        return requested

    def _protection_verified_canceled(self, owner):
        """Durable protection intent exists and is verified canceled."""
        try:
            intent = self.state.get_protection_intent(owner)
        except Exception:
            return False
        return (isinstance(intent, dict)
                and intent.get("status") == "canceled")

    def _evaluate_sma_exit(self, instrument):
        """Evaluate close < SMA30 on the latest closed 4H candle.

        Returns (triggered, detail). Any data problem returns
        (False, detail with error) — the exit never fires blind and
        the OCO keeps protecting the position.
        """
        from .scanner import signal_candle_traded
        from .strategy import bollinger_adx_exit_signal, closed_candles
        try:
            limit = getattr(getattr(self.runtime, "policy", None),
                            "candle_limit", 200)
            candles = self.client.get_candles(instrument, "4H", limit)
            if not isinstance(candles, list):
                raise ValueError("invalid candle response")
            closed = closed_candles(candles)
            if len(closed) < 30:
                return False, {"evaluated": False,
                               "reason": "insufficient_closed_candles",
                               "closed_candles": len(closed)}
            last_ts = int(closed[-1][0])
            # Same clock the scan used, so freshness is judged on
            # one time base per cycle.
            runtime_now = getattr(self.runtime, "_now", None)
            now_ms = (int(runtime_now().timestamp() * 1000)
                      if callable(runtime_now)
                      else int(time.time() * 1000))
            age_ms = now_ms - last_ts
            interval = self.BAR_MS["4H"]
            if not 0 <= age_ms <= interval * 2:
                return False, {"evaluated": False,
                               "reason": "signal_candle_stale",
                               "candle_ts": last_ts, "age_ms": age_ms}
            if not signal_candle_traded(candles):
                return False, {"evaluated": False,
                               "reason": "signal_candle_not_traded",
                               "candle_ts": last_ts}
            triggered, reason = bollinger_adx_exit_signal(candles)
            closes = [float(row[4]) for row in closed]
            return triggered, {
                "evaluated": True, "triggered": triggered,
                "reason": reason, "candle_ts": last_ts,
                "close": closes[-1],
                "sma30": sum(closes[-30:]) / 30,
            }
        except Exception as exc:
            return False, {"evaluated": False,
                           "reason": "exit_evaluation_failed",
                           "error_type": type(exc).__name__}


    def _execute_sma_exit(self, owner, instrument, evaluation):
        """Cancel OCO -> sell inventory -> reconcile/finalize (C-03).

        Order is fixed and fail-closed at every step: an unverified
        OCO cancel never sells; a sell that does not prove flat
        keeps the lock. Returns the cycle result dict.
        """
        from .protection_manager import DemoProtectionManager
        protection_cls = self.protection_manager_cls or DemoProtectionManager
        protection = protection_cls(self.client, self.state,
                                    circuit_breaker=self.breaker)
        candle_ts = evaluation["candle_ts"]
        self._record("sma_exit_triggered", {
            "instrument": instrument, "candle_ts": candle_ts,
            "close": evaluation.get("close"),
            "sma30": evaluation.get("sma30"),
            "reason": evaluation.get("reason"),
        })
        # C03-03: validate a fresh bid BEFORE touching the OCO. A
        # stale/future/missing ticker must leave protection intact.
        try:
            self._validated_exit_bid_price(instrument)
        except Exception as exc:
            self._record("sma_exit_blocked_no_price", {
                "instrument": instrument, "candle_ts": candle_ts,
                "stage": "pre_cancel",
                "error_type": type(exc).__name__})
            return {
                "mode": "demo_execution",
                "status": "sma_exit_blocked_no_price",
                "sma_exit": evaluation,
                "error_type": type(exc).__name__,
                "position_lock_retained": True,
                "order_submission_attempts": 0,
            }
        # C03-05: durable exit decision BEFORE the cancel, so any
        # failure after the cancel (API error included) resumes as
        # exit-in-progress instead of a manual block. If the record
        # cannot be written, do not cancel.
        try:
            self.state.record_exit_requested(owner, instrument,
                                             candle_ts)
        except Exception as exc:
            self._record("sma_exit_blocked_exit_request_unrecorded", {
                "instrument": instrument, "candle_ts": candle_ts,
                "error_type": type(exc).__name__})
            return {
                "mode": "demo_execution",
                "status": "sma_exit_blocked_protection_uncertain",
                "sma_exit": evaluation,
                "error_type": type(exc).__name__,
                "position_lock_retained": True,
                "do_not_retry": True,
                "order_submission_attempts": 0,
            }
        try:
            cancel = protection.cancel_oco_for_exit(owner)
        except Exception as exc:
            self._record("sma_exit_blocked_protection_uncertain", {
                "instrument": instrument, "candle_ts": candle_ts,
                "error_type": type(exc).__name__})
            return {
                "mode": "demo_execution",
                "status": "sma_exit_blocked_protection_uncertain",
                "sma_exit": evaluation,
                "error_type": type(exc).__name__,
                "position_lock_retained": True,
                "do_not_retry": True,
                "order_submission_attempts": 0,
            }
        # OCO verified canceled. Reconcile any spawned child
        # orders/fills first (a child may have partially filled in
        # the race before the cancel landed), then size the sell
        # from reconciled net inventory (the same figure
        # reserve_exit_intent enforces).
        try:
            protection.reconcile_exit_children(owner)
            inventory = protection.position_inventory(owner)
        except Exception as exc:
            return {
                "mode": "demo_execution",
                "status": "sma_exit_blocked_inventory_uncertain",
                "sma_exit": evaluation, "oco_cancel": cancel,
                "error_type": type(exc).__name__,
                "position_lock_retained": True,
                "do_not_retry": True,
                "order_submission_attempts": 0,
            }
        if inventory <= 0:
            accounting = protection.accounting_for_position(owner)
            finalized = protection.finalize_position_if_flat(
                owner, accounting=accounting)
            return {
                "mode": "demo_execution",
                "status": ("sma_exit_closed" if finalized.get("released")
                           else "sma_exit_incomplete"),
                "sma_exit": evaluation, "oco_cancel": cancel,
                "finalization": finalized,
                "position_lock_retained": not finalized.get("released"),
                "order_submission_attempts": 0,
            }
        # Limit sell at the fresh bid (no market-order path exists);
        # re-validated after the cancel (C03-03) and tick-floored so
        # the price is always valid.
        try:
            price = self._validated_exit_bid_price(instrument)
        except Exception as exc:
            self._record("sma_exit_blocked_no_price", {
                "instrument": instrument, "candle_ts": candle_ts,
                "error_type": type(exc).__name__})
            return {
                "mode": "demo_execution",
                "status": "sma_exit_blocked_no_price",
                "sma_exit": evaluation, "oco_cancel": cancel,
                "error_type": type(exc).__name__,
                "position_lock_retained": True,
                "order_submission_attempts": 0,
            }
        from .orders import DemoOrderManager
        manager_cls = self.order_manager_cls or DemoOrderManager
        manager = manager_cls(self.client, self.state,
                              circuit_breaker=self.breaker)
        sell_id = self._sma_exit_client_order_id(owner, candle_ts)
        attempts = 0
        try:
            attempts = 1
            submitted = manager.submit_limit(
                inst_id=instrument, side="sell",
                size=format(inventory, "f"), price=format(price, "f"),
                client_order_id=sell_id, candle_ts=candle_ts,
                position_client_order_id=owner)
        except Exception as exc:
            # Duplicate deterministic id = a previous cycle already
            # submitted this candle's exit; reconcile it instead of
            # selling twice.
            existing = self.state.get_intent(sell_id)
            if not existing:
                self._record("sma_exit_sell_blocked", {
                    "instrument": instrument, "candle_ts": candle_ts,
                    "error_type": type(exc).__name__})
                return {
                    "mode": "demo_execution",
                    "status": "sma_exit_sell_blocked",
                    "sma_exit": evaluation, "oco_cancel": cancel,
                    "error_type": type(exc).__name__,
                    "position_lock_retained": True,
                    "order_submission_attempts": attempts,
                }
            submitted = {"client_order_id": sell_id,
                         "status": existing["status"],
                         "duplicate_prevented": True}
            attempts = 0
        reconciled = manager.reconcile(sell_id)
        if reconciled.get("status") in {"live", "partially_filled"}:
            remainder = protection.cancel_exit_remainder_and_reconcile(
                sell_id)
            reconciled = manager.reconcile(sell_id)
            if remainder.get("status") == "cancel_pending":
                return {
                    "mode": "demo_execution",
                    "status": "sma_exit_incomplete",
                    "sma_exit": evaluation, "oco_cancel": cancel,
                    "exit_order": reconciled,
                    "position_lock_retained": True,
                    "do_not_retry": True,
                    "order_submission_attempts": attempts,
                }
        accounting = protection.accounting_for_position(owner)
        if accounting.get("accounting_complete") is True \
                and accounting.get("is_flat_by_fill_ledger") is True:
            finalized = protection.finalize_position_if_flat(
                owner, accounting=accounting)
            if finalized.get("released") is True:
                self._record("sma_exit_closed", {
                    "instrument": instrument, "candle_ts": candle_ts})
                return {
                    "mode": "demo_execution",
                    "status": "sma_exit_closed",
                    "sma_exit": evaluation, "oco_cancel": cancel,
                    "exit_order": reconciled,
                    "finalization": finalized,
                    "position_lock_retained": False,
                    "order_submission_attempts": attempts,
                }
        return {
            "mode": "demo_execution",
            "status": "sma_exit_incomplete",
            "sma_exit": evaluation, "oco_cancel": cancel,
            "exit_order": reconciled, "accounting": accounting,
            "position_lock_retained": True,
            "order_submission_attempts": attempts,
        }

    def run_once(self, *, execute: bool = False) -> dict:
        if type(execute) is not bool:
            raise ValueError("execute must be a boolean")
        entry_halted = False

        if execute:
            try:
                self.settings.validate_order_permission()
            except SafetyError:
                return {
                    "mode": "demo_execution_blocked",
                    "status": "settings_safety_gate_closed",
                    "execution": "not_started",
                    "order_submission_attempts": 0,
                }
            if getattr(self.settings, "demo_account_exclusive", False) is not True:
                return {
                    "mode": "demo_execution_blocked",
                    "status": "dedicated_demo_account_not_attested",
                    "execution": "not_started",
                    "order_submission_attempts": 0,
                }
            if self.breaker is None:
                return {
                    "mode": "demo_execution_blocked",
                    "status": "daily_loss_limit_not_configured",
                    "execution": "not_started",
                    "order_submission_attempts": 0,
                }
            # C03-02: a halted breaker (daily loss or emergency
            # stop) blocks NEW ENTRY only. Startup recovery,
            # reconciliation, and risk-reducing exit management
            # below must still run — a halted cycle that cannot
            # exit leaves the position unmanaged. This mirrors
            # CircuitBreaker.check_order_allowed("sell"), which
            # allows risk-reducing sells under both halts. The
            # entry gate is re-checked before any entry submission.
            entry_halted = False
            try:
                self.breaker.check_entry_allowed()
            except SafetyError:
                entry_halted = True

        # C-02: on the execute path, Lengan C sizing needs observed
        # equity BEFORE the scan builds the candidate plan, so the
        # 0.5%-of-equity cap binds the plan itself. Observation
        # failure never blocks position protection/exit monitoring
        # below — it only means no candidate plan can be built
        # (runtime refuses it fail-closed) and entry is blocked
        # after recovery, exactly like the previous post-recovery
        # observation failure. Shadow mode performs no private
        # reads, so a shadow Bollinger buy simply has no plan.
        equity_observation = None
        equity_observed = False
        if execute and self.strategy == "bollinger_adx":
            try:
                equity_observation, equity = self._observe_equity(None)
            except Exception as exc:
                equity_observation = {"observed": False,
                                      "error_type": type(exc).__name__}
                equity = None
            equity_observed = equity is not None
            try:
                self._inject_equity(equity)
            except ExecutionOrchestrationError as exc:
                # No equity field = no capped sizing = no entry;
                # exit monitoring below is unaffected.
                equity_observed = False
                equity_observation = {
                    **(equity_observation or {}), "observed": False,
                    "error_type": type(exc).__name__}

        # Public market scan only. It never calls an order-writing endpoint.
        scan = self.runtime.run_once()
        candidate = self._candidate(scan)
        if not execute:
            if candidate is None:
                return {
                    "mode": "shadow_only", "status": "no_eligible_buy_candidate",
                    "scan": scan, "execution": "not_submitted",
                    "order_submission_attempts": 0,
                }
            return {
                "mode": "shadow_only",
                "status": "candidate_ready_but_execution_disabled",
                "candidate": candidate,
                "execution": "not_submitted",
                "order_submission_attempts": 0,
            }

        stage = "startup_recovery"
        entry_attempts = 0
        oco_attempts = 0
        plan = candidate["candidate_entry_plan"] if candidate else None
        client_order_id = (
            self._client_order_id(plan["instrument"], plan["candle_ts"])
            if plan else None
        )
        if candidate:
            self._record("orchestrator_execution_requested", {
                "instrument": plan["instrument"], "candle_ts": plan["candle_ts"],
                "mode": "okx_spot_demo",
            })

        try:
            from .startup import StartupRecovery
            recovery_cls = self.startup_recovery_cls or StartupRecovery
            recovery = recovery_cls(self.client, self.state)
            recovery_result = recovery.run()

            # Record reconciled equity evidence every execution cycle, even
            # with an active position or no candidate, so cumulative drawdown
            # cannot miss a decline between entry authorizations.
            if self.strategy == "bollinger_adx":
                # Already observed pre-scan (C-02); a failed
                # observation blocks entry but never protection or
                # SMA-exit monitoring of an existing position.
                if not equity_observed and recovery_result.get("status") not in {
                        "position_reconciled_protection_active",
                        "position_reconciled_exit_in_progress"}:
                    return {
                        "mode": "demo_execution_blocked",
                        "status": "equity_observation_failed",
                        "recovery": recovery_result,
                        "equity_observation": equity_observation,
                        "execution": "not_submitted",
                        "order_submission_attempts": 0,
                    }
            elif hasattr(self.client, "get_account_bills"):
                try:
                    equity_observation, _ = self._observe_equity(plan)
                except Exception as exc:
                    equity_observation = {"observed": False, "error_type": type(exc).__name__}
                    if recovery_result.get("status") not in {
                            "position_reconciled_protection_active",
                            "position_reconciled_exit_in_progress"}:
                        return {
                            "mode": "demo_execution_blocked",
                            "status": "equity_observation_failed",
                            "recovery": recovery_result,
                            "equity_observation": equity_observation,
                            "execution": "not_submitted",
                            "order_submission_attempts": 0,
                        }

            # Existing positions must be reconciled even when the market scan
            # has no new buy candidate. An active OCO remains exchange-protected;
            # a triggered OCO is reconciled and may release the lock only after
            # the fill ledger and a fresh account snapshot prove the account flat.
            recovery_status = recovery_result.get("status")
            if recovery_status == "position_reconciled_protection_active":
                owner = recovery_result.get("position_client_order_id")
                # C-03/C03-01: exit management follows the position
                # OWNER marker, not this cycle's scan strategy. A
                # default EMA cycle still evaluates/continues the
                # SMA30 exit of a Bollinger-owned position; entry
                # (below) still follows the cycle strategy.
                # EMA/legacy positions are never SMA-exited.
                if (owner and self._position_strategy(owner)
                        == "bollinger_adx"):
                    lock = self.state.get_position_lock() or {}
                    instrument = lock.get("instrument")
                    triggered, evaluation = self._evaluate_sma_exit(
                        instrument)
                    if triggered:
                        stage = "sma_exit"
                        return self._execute_sma_exit(
                            owner, instrument, evaluation)
                    return {
                        "mode": "demo_execution",
                        "status": "existing_position_protected",
                        "recovery": recovery_result,
                        "sma_exit": evaluation,
                        "execution": "no_new_entry",
                        "order_submission_attempts": 0,
                    }
                return {
                    "mode": "demo_execution",
                    "status": "existing_position_protected",
                    "recovery": recovery_result,
                    "execution": "no_new_entry",
                    "order_submission_attempts": 0,
                }
            if recovery_status == "position_reconciled_exit_in_progress":
                from .protection_manager import DemoProtectionManager
                protection_cls = self.protection_manager_cls or DemoProtectionManager
                protection = protection_cls(self.client, self.state, circuit_breaker=self.breaker)
                owner = recovery_result.get("position_client_order_id")
                exit_reconciliation = protection.reconcile(owner)
                accounting = exit_reconciliation.get("accounting")
                if not isinstance(accounting, dict):
                    # C-03 continuation: an SMA exit whose OCO was
                    # verified canceled reconciles from the linked
                    # sell intent's fills, not OCO children.
                    try:
                        accounting = protection.accounting_for_position(
                            owner)
                    except Exception:
                        accounting = None
                if not isinstance(accounting, dict) or accounting.get("accounting_complete") is not True:
                    return {
                        "mode": "demo_execution",
                        "status": "existing_position_exit_reconciliation_incomplete",
                        "recovery": recovery_result,
                        "exit_reconciliation": exit_reconciliation,
                        "position_lock_retained": True,
                        "do_not_retry": True,
                        "order_submission_attempts": 0,
                    }
                finalized = protection.finalize_position_if_flat(
                    owner, accounting=accounting
                )
                if finalized.get("released") is not True:
                    # C-03 continuation: a partial SMA exit can leave
                    # inventory with the OCO already canceled. Resume
                    # selling the remainder instead of leaving the
                    # position unprotected with no next step.
                    # exit_requested is read FIRST (C03-05): a valid
                    # record bound to the locked owner+instrument with
                    # protection verified canceled resumes on its own,
                    # without depending on re-reading the entry risk
                    # plan (corrupt/missing plan read as EMA and
                    # stranded the position). Unknown-order checks
                    # remain startup recovery's, which is what issued
                    # this exit-in-progress status. Otherwise the
                    # owner marker decides (C03-01), not scan strategy.
                    # A durable exit_requested means the exit decision
                    # was already made and protection is gone, so the
                    # resume does not re-litigate the SMA condition.
                    if owner:
                        lock = self.state.get_position_lock() or {}
                        instrument = lock.get("instrument")
                        requested = (
                            self._valid_exit_requested(owner, instrument)
                            if lock.get("owner_client_order_id") == owner
                            else None)
                        requested_resume = (
                            requested is not None
                            and self._protection_verified_canceled(owner))
                        if (requested_resume
                                or self._position_strategy(owner)
                                == "bollinger_adx"):
                            try:
                                inventory = protection.position_inventory(
                                    owner)
                            except Exception:
                                inventory = Decimal("0")
                            if inventory > 0:
                                triggered, evaluation = \
                                    self._evaluate_sma_exit(instrument)
                                if (requested_resume or triggered
                                        or requested is not None):
                                    if not evaluation.get("candle_ts"):
                                        evaluation = {
                                            **evaluation,
                                            "candle_ts": (
                                                requested or {}).get(
                                                    "candle_ts")}
                                    stage = "sma_exit_resume"
                                    return self._execute_sma_exit(
                                        owner, instrument, evaluation)
                    return {
                        "mode": "demo_execution",
                        "status": "existing_position_not_yet_flat",
                        "recovery": recovery_result,
                        "exit_reconciliation": exit_reconciliation,
                        "finalization": finalized,
                        "position_lock_retained": True,
                        "order_submission_attempts": 0,
                    }
                # Do not open another position in the same cycle that closes one.
                return {
                    "mode": "demo_execution",
                    "status": "existing_position_closed_next_cycle",
                    "finalization": finalized,
                    "execution": "no_new_entry_this_cycle",
                    "order_submission_attempts": 0,
                }

            if (recovery_status != "clean_no_local_position"
                    or recovery_result.get("entry_permit_issued") is not True
                    or recovery.entry_permit is None):
                return {
                    "mode": "demo_execution_blocked",
                    "status": "startup_recovery_denied",
                    "recovery": recovery_result,
                    "execution": "not_submitted",
                    "order_submission_attempts": 0,
                }
            if candidate is None:
                return {
                    "mode": "demo_execution",
                    "status": "no_eligible_buy_candidate",
                    "scan": scan,
                    "recovery": recovery_result,
                    "execution": "not_submitted",
                    "order_submission_attempts": 0,
                }
            if entry_halted:
                # C03-02 entry gate, checked only now that recovery
                # and exit management have had their chance to run.
                return {
                    "mode": "demo_execution_blocked",
                    "status": "circuit_breaker_or_emergency_stop",
                    "recovery": recovery_result,
                    "execution": "not_submitted",
                    "order_submission_attempts": 0,
                }

            # Do not write to the state ledger between permit issuance and its
            # consumption: the permit is fingerprint-bound to the clean snapshot.
            stage = "portfolio_risk_authorization_and_entry"
            from .risk_authorizer import PortfolioRiskAuthorizer
            authorizer_cls = self.risk_authorizer_cls or PortfolioRiskAuthorizer
            authorizer = authorizer_cls(
                self.client, self.state, self.settings,
                plan_provider=lambda **_: plan,
                bar_ms=self.BAR_MS[self.bar],
                max_candle_age_intervals=getattr(
                    getattr(self.runtime, "policy", None),
                    "max_candle_age_intervals", 2,
                ),
            )
            from .orders import DemoOrderManager
            manager_cls = self.order_manager_cls or DemoOrderManager
            manager = manager_cls(
                self.client, self.state, circuit_breaker=self.breaker,
                risk_authorizer=authorizer, startup_permit=recovery.entry_permit,
            )
            entry_attempts = 1
            submitted = manager.submit_limit(
                inst_id=plan["instrument"], side="buy", size=plan["size"],
                price=plan["entry_price"], client_order_id=client_order_id,
                candle_ts=plan["candle_ts"],
            )

            stage = "entry_reconciliation"
            reconciled = manager.reconcile(client_order_id)
            entry_status = reconciled.get("status")
            if entry_status in {"live", "partially_filled"}:
                stage = "entry_remainder_cancel_and_reconciliation"
                from .protection_manager import DemoProtectionManager
                protection_cls = self.protection_manager_cls or DemoProtectionManager
                protection = protection_cls(self.client, self.state, circuit_breaker=self.breaker)
                final_entry = protection.cancel_entry_remainder_and_reconcile(client_order_id)
                entry_status = final_entry.get("status")
                if entry_status == "cancel_pending" or entry_status not in {
                    "filled", "canceled", "mmp_canceled"
                }:
                    return {
                        "mode": "demo_execution",
                        "status": "entry_cancel_or_fill_reconciliation_pending",
                        "entry": submitted,
                        "reconciliation": final_entry,
                        "position_lock_retained": bool(self.state.get_position_lock()),
                        "do_not_retry": True,
                        "order_submission_attempts": entry_attempts,
                    }
            elif entry_status not in {"filled", "canceled", "mmp_canceled"}:
                return {
                    "mode": "demo_execution",
                    "status": "entry_reconciliation_pending",
                    "entry": submitted,
                    "reconciliation": reconciled,
                    "position_lock_retained": bool(self.state.get_position_lock()),
                    "do_not_retry": True,
                    "order_submission_attempts": entry_attempts,
                }

            stage = "protective_oco_prepare"
            from .protection_manager import DemoProtectionManager
            protection_cls = self.protection_manager_cls or DemoProtectionManager
            protection = protection_cls(self.client, self.state, circuit_breaker=self.breaker)
            prepared = protection.prepare(entry_client_order_id=client_order_id)
            if prepared.get("status") == "no_position_to_protect":
                return {
                    "mode": "demo_execution",
                    "status": "entry_not_filled",
                    "entry": submitted,
                    "protection": prepared,
                    "position_lock_retained": bool(self.state.get_position_lock()),
                    "order_submission_attempts": entry_attempts,
                }
            if prepared.get("status") != "reserved":
                return {
                    "mode": "demo_execution",
                    "status": "protective_oco_not_ready",
                    "entry": submitted,
                    "protection": prepared,
                    "position_lock_retained": bool(self.state.get_position_lock()),
                    "do_not_retry": True,
                    "order_submission_attempts": entry_attempts,
                }

            stage = "protective_oco_submission"
            oco_attempts = 1
            oco = protection.submit_reserved(client_order_id)
            return {
                "mode": "demo_execution",
                "status": "entry_and_protection_active",
                "candidate": candidate,
                "entry": submitted,
                "entry_reconciliation": reconciled,
                "protection": oco,
                "position_lock_retained": bool(self.state.get_position_lock()),
                "order_submission_attempts": entry_attempts + oco_attempts,
            }
        except Exception as exc:
            self._record("orchestrator_execution_interrupted", {
                "stage": stage, "error_type": type(exc).__name__,
                "entry_submission_attempted": entry_attempts > 0,
                "oco_submission_attempted": oco_attempts > 0,
            })
            try:
                lock_active = bool(self.state.get_position_lock())
            except Exception:
                lock_active = True
            return {
                "mode": "demo_execution",
                "status": "interrupted_fail_closed",
                "stage": stage,
                "error_type": type(exc).__name__,
                "entry_submission_may_have_occurred": entry_attempts > 0,
                "oco_submission_may_have_occurred": oco_attempts > 0,
                "position_lock_retained": lock_active,
                "do_not_retry": True,
                "order_submission_attempts": entry_attempts + oco_attempts,
            }
