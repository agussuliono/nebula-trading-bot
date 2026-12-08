"""Durable protective OCO lifecycle; all exchange writes remain Demo-gated."""
import hashlib

from .config import SafetyError
from .exchange import OkxError
from .protection import build_spot_oco_exit
from .instruments import SpotInstrument, InstrumentRuleError
from decimal import Decimal


class ProtectionManagerError(RuntimeError):
    pass


ENTRY_TERMINAL = {"filled", "canceled", "mmp_canceled"}


class DemoProtectionManager:
    """Create one OCO only after entry execution is terminal and fill size is final.

    This deliberately waits for the entry order to stop accepting fills. Callers
    must cancel any unfilled entry remainder and reconcile it before preparation.
    """
    def __init__(self, client, state_store, circuit_breaker=None):
        self.client = client
        self.state = state_store
        if circuit_breaker is None and hasattr(client, "settings"):
            from .risk_controls import CircuitBreaker
            circuit_breaker = CircuitBreaker(state_store, client.settings.max_daily_loss_quote)
        self.circuit_breaker = circuit_breaker

    @staticmethod
    def _algo_id(entry_client_order_id: str) -> str:
        return "NBP" + hashlib.sha256(entry_client_order_id.encode()).hexdigest()[:25]

    def cancel_entry_remainder_and_reconcile(self, entry_client_order_id: str) -> dict:
        """Cancel any live entry remainder, then independently verify terminal state.

        A cancel acknowledgement is not a terminal order state. The method never
        creates protection until a subsequent order lookup reports filled/canceled.
        It is safe to call again after restart; it does not resubmit the entry.
        """
        entry = self.state.get_intent(entry_client_order_id)
        if not entry or entry["side"] != "buy":
            raise ProtectionManagerError("A known Spot buy entry is required")
        if entry["status"] in {"rejected", "mmp_canceled"}:
            return {"status": entry["status"], "filled_size": "0"}
        snapshot = self.state.get_order_snapshot(entry_client_order_id)
        if snapshot is None:
            raise ProtectionManagerError("Entry must be reconciled before cancellation")
        current = snapshot["exchange_state"]
        if current in ENTRY_TERMINAL:
            return {"status": current, "filled_size": snapshot["cumulative_fill_size"]}
        if current not in {"live", "partially_filled"}:
            raise ProtectionManagerError(f"Cannot safely cancel entry in state {current!r}")
        order_id = snapshot.get("exchange_order_id") or entry.get("exchange_order_id")
        if not order_id or not str(order_id).isdigit():
            raise ProtectionManagerError("Exchange order ID is missing; refusing blind cancellation")
        cancel_error = None
        try:
            self.client.cancel_order(inst_id=entry["instrument"], order_id=str(order_id))
        except SafetyError:
            # The order gate blocked the request before network I/O; leave state unchanged.
            raise ProtectionManagerError("Entry cancellation is blocked by the Demo order safety gate")
        except Exception as exc:
            # A cancel can race with a fill or time out after exchange acceptance.
            # Always query the order before deciding what happened.
            cancel_error = exc
        try:
            rows = self.client.get_order(entry["instrument"], entry_client_order_id)
        except Exception as exc:
            self.state.record_event("entry_cancel_or_lookup_ambiguous", entry_client_order_id,
                                    {"cancel_error_type": type(cancel_error).__name__ if cancel_error else None,
                                     "lookup_error_type": type(exc).__name__})
            raise ProtectionManagerError("Cancel outcome is not confirmed; keep position locked and reconcile again") from exc
        order = next((row for row in rows if row.get("clOrdId") == entry_client_order_id), None)
        if order is None:
            raise ProtectionManagerError("Order missing after cancel acknowledgement; do not assume canceled")
        try:
            new_snapshot = self.state.save_order_snapshot(entry_client_order_id, order)
        except (ValueError, TypeError) as exc:
            raise ProtectionManagerError("Final fill snapshot is invalid; position remains locked") from exc
        state = str(order.get("state", "unknown"))
        if state not in ENTRY_TERMINAL:
            self.state.update_intent(entry_client_order_id, state, order.get("ordId"))
            self.state.record_event("entry_cancel_not_terminal", entry_client_order_id,
                                    {"exchange_state": state,
                                     "cumulative_fill_size": new_snapshot["cumulative_fill_size"]})
            return {"status": "cancel_pending", "exchange_state": state,
                    "filled_size": new_snapshot["cumulative_fill_size"]}
        self.state.update_intent(entry_client_order_id, state, order.get("ordId"))
        if state in {"canceled", "mmp_canceled"} and Decimal(new_snapshot["cumulative_fill_size"]) == 0:
            self.state.release_terminal_zero_fill_entry_lock(entry_client_order_id)
        self.state.record_event("entry_cancel_finalized", entry_client_order_id,
                                {"exchange_state": state,
                                 "cumulative_fill_size": new_snapshot["cumulative_fill_size"],
                                 "cancel_ack_error_type": type(cancel_error).__name__ if cancel_error else None})
        return {"status": state, "filled_size": new_snapshot["cumulative_fill_size"]}

    def prepare(self, *, entry_client_order_id: str,
                take_profit: str | None = None, stop_loss: str | None = None) -> dict:
        entry = self.state.get_intent(entry_client_order_id)
        snapshot = self.state.get_order_snapshot(entry_client_order_id)
        if not entry or entry["side"] != "buy" or not snapshot:
            raise ProtectionManagerError("A reconciled Spot buy entry and fill snapshot are required")
        if snapshot["exchange_state"] not in ENTRY_TERMINAL:
            return {"status": "waiting_entry_terminal", "filled_size": snapshot["cumulative_fill_size"]}
        if entry["status"] not in ENTRY_TERMINAL:
            raise ProtectionManagerError("Local entry state is not terminal; reconcile it before protection")
        filled = snapshot["cumulative_fill_size"]
        if Decimal(filled) <= 0:
            return {"status": "no_position_to_protect", "filled_size": filled}
        lock = self.state.get_position_lock()
        if not lock or lock["owner_client_order_id"] != entry_client_order_id:
            raise ProtectionManagerError("Entry no longer owns the single-position lock")

        # For exchange-backed entries, protection must use the exact stop/target
        # that passed portfolio authorization before the entry was submitted.
        # Never accept a newly supplied, unreviewed OCO price pair.
        try:
            approved_plan = self.state.get_entry_risk_plan(entry_client_order_id)
        except ValueError as exc:
            raise ProtectionManagerError("Persisted entry risk plan is corrupt; protection is blocked") from exc
        exchange_backed = hasattr(self.client, "settings")
        if approved_plan is None and exchange_backed:
            raise ProtectionManagerError("No persisted portfolio-approved stop/target for this entry")

        # OKX cumulative fill size is gross execution size. If the fee is charged
        # in base currency, the spendable Spot inventory is smaller. Reconcile
        # every entry trade and size OCO from the net base inventory, not accFillSz.
        effective_average_fill = Decimal(str(snapshot["average_fill_price"]))
        gross_filled_quantity = Decimal(str(filled))
        if exchange_backed:
            try:
                self.sync_entry_fills(entry_client_order_id)
                order_id = snapshot.get("exchange_order_id") or entry.get("exchange_order_id")
                fills = self.state.list_fills(entry["instrument"], [str(order_id)])
                if not fills or any(row.get("side") != "buy" for row in fills):
                    raise ValueError("entry fill ledger is empty or contains a non-buy execution")
                ledger_gross = sum(
                    (Decimal(str(row["fill_size"])) for row in fills), Decimal("0")
                )
                if ledger_gross != gross_filled_quantity:
                    raise ValueError("trade-level fills do not reconcile to cumulative order fill")
                from .portfolio import calculate_inventory_basis
                inventory = calculate_inventory_basis(fills, entry["instrument"])
                net_base_quantity = inventory["quantity"]
                effective_average_fill = inventory["average_entry_price"]
                if not net_base_quantity.is_finite() or net_base_quantity <= 0:
                    raise ValueError("net base inventory after fees is not positive")
                filled = format(net_base_quantity, "f")
            except Exception as exc:
                raise ProtectionManagerError(
                    "Entry fills/fees could not be reconciled to net Spot inventory; OCO is blocked"
                ) from exc

        if not exchange_backed and snapshot.get("fee_currency") == entry["instrument"].split("-")[0]:
            # Snapshot-only path: size protection from net inventory after
            # the signed base-currency fee, matching the state boundary.
            net_quantity = gross_filled_quantity + Decimal(str(snapshot["fee"]))
            if not net_quantity.is_finite() or net_quantity <= 0:
                raise ProtectionManagerError(
                    "Net base inventory after snapshot fee is not positive; OCO is blocked"
                )
            filled = format(net_quantity, "f")

        if approved_plan is not None:
            try:
                approved_size = Decimal(str(approved_plan["size"]))
                approved_entry = Decimal(str(approved_plan["entry_price"]))
                approved_tp = Decimal(str(approved_plan["take_profit"]))
                approved_sl = Decimal(str(approved_plan["stop_loss"]))
                if (approved_plan.get("instrument") != entry["instrument"]
                        or not all(value.is_finite() and value > 0 for value in
                                   (approved_size, approved_entry, approved_tp, approved_sl,
                                    effective_average_fill, gross_filled_quantity))
                        or gross_filled_quantity > approved_size
                        or not approved_sl < effective_average_fill < approved_tp):
                    raise ValueError("approved plan does not safely cover actual entry fills")
                if ((take_profit is not None and Decimal(str(take_profit)) != approved_tp)
                        or (stop_loss is not None and Decimal(str(stop_loss)) != approved_sl)):
                    raise ProtectionManagerError(
                        "Requested OCO levels differ from the portfolio-approved entry plan"
                    )
            except ProtectionManagerError:
                raise
            except (KeyError, TypeError, ValueError, ArithmeticError) as exc:
                raise ProtectionManagerError(
                    "Persisted approved entry plan is invalid; protection is blocked"
                ) from exc
            take_profit, stop_loss = str(approved_tp), str(approved_sl)
        if take_profit is None or stop_loss is None:
            raise ProtectionManagerError("Approved take-profit and stop-loss are required")
        try:
            spec = SpotInstrument.from_okx(self.client.get_spot_instrument(entry["instrument"]))
            quantity = Decimal(filled)
            if spec.inst_id != entry["instrument"] or spec.quote_ccy != "USDT" or spec.state != "live":
                raise ProtectionManagerError("Protective exit instrument is not a live USDT Spot market")
            if quantity < spec.min_size or quantity % spec.lot_size != 0:
                raise ProtectionManagerError("Final filled quantity violates current Spot lotSz/minSz")
        except (AttributeError, InstrumentRuleError, ArithmeticError) as exc:
            if isinstance(exc, ProtectionManagerError):
                raise
            raise ProtectionManagerError("Could not validate protective quantity against current instrument rules") from exc
        algo_id = self._algo_id(entry_client_order_id)
        build_spot_oco_exit(instrument=entry["instrument"], filled_size=filled,
                            take_profit=take_profit, stop_loss=stop_loss,
                            algo_client_order_id=algo_id)
        try:
            return self.state.reserve_protection_intent(
                entry_client_order_id=entry_client_order_id, instrument=entry["instrument"],
                algo_client_order_id=algo_id, filled_size=filled,
                take_profit=take_profit, stop_loss=stop_loss)
        except ValueError as exc:
            raise ProtectionManagerError(str(exc)) from exc

    def reconcile(self, entry_client_order_id: str) -> dict:
        """Recover an OCO after restart/timeout by its durable algoClOrdId."""
        intent = self.state.get_protection_intent(entry_client_order_id)
        if not intent:
            raise ProtectionManagerError("No durable OCO intent exists")
        if intent["status"] in {"canceled", "failed"}:
            return intent
        try:
            rows = self.client.get_algo_order(intent["algo_client_order_id"])
        except Exception as exc:
            raise ProtectionManagerError("OCO lookup failed; position remains locked") from exc
        row = next((item for item in rows if item.get("algoClOrdId") == intent["algo_client_order_id"]), None)
        if row is None:
            if intent["status"] in {"active", "triggered", "canceled", "failed"}:
                raise ProtectionManagerError("Previously acknowledged/terminal OCO is missing from lookup; do not downgrade, release or resubmit")
            self.state.update_protection_intent(entry_client_order_id, "submission_unknown",
                                                error_type="AlgoNotFound")
            return self.state.get_protection_intent(entry_client_order_id)
        state = row.get("state")
        mapping = {"live": "active", "pause": "active",
                   # OKX documents partially_effective as a distinct algo state.
                   # It is not equivalent to an untouched live OCO: reconcile any
                   # spawned child orders and retain the position lock.
                   "partially_effective": "triggered", "effective": "triggered",
                   "canceled": "canceled", "order_failed": "failed",
                   # A partially failed OCO may still have spawned child orders.
                   # Keep it non-resubmittable but continue read-only reconciliation.
                   "partially_failed": "partially_failed"}
        mapped = mapping.get(state)
        if mapped is None:
            self.state.update_protection_intent(entry_client_order_id, "submission_unknown",
                                                error_type="UnrecognizedAlgoState")
            raise ProtectionManagerError(f"Unrecognized OKX algo state: {state!r}")
        updated = self.state.update_protection_intent(
            entry_client_order_id, mapped, exchange_algo_id=str(row.get("algoId") or "") or None,
            error_type=("ExchangeAlgoFailed" if mapped == "failed" else None))
        # A triggered, partially failed, or canceled OCO may all have
        # spawned child orders. Reconcile them read-only: no replacement
        # OCO is ever placed on this path, and the position lock is never
        # released here. An outcome without visible children is still
        # unresolved — keep the lock and surface the exact exchange state.
        if mapped in {"triggered", "partially_failed", "canceled"}:
            child_ids = row.get("ordIdList") or ([row["ordId"]] if row.get("ordId") else [])
            if child_ids or self.state.list_exit_child_orders(entry_client_order_id):
                return self.reconcile_exit_children(entry_client_order_id, child_order_ids=child_ids or None)
            # A partial or canceled outcome without visible children is still unresolved.
            # Keep the lock and surface the exact exchange state to the caller.
            return {**updated, "position_lock_retained": True,
                    "child_orders_reconciled": False}
        return updated

    def _ingest_order_fills(self, instrument: str, order_id: str, *, page_limit: int = 100,
                            max_pages: int = 10) -> int:
        """Fetch and validate a complete Spot fill-history sequence before accepting it."""
        if (not isinstance(instrument, str) or not instrument.endswith("-USDT")
                or not isinstance(order_id, str) or not order_id.isascii()
                or not order_id.isdigit() or isinstance(page_limit, bool)
                or not isinstance(page_limit, int) or not 1 <= page_limit <= 100
                or isinstance(max_pages, bool) or not isinstance(max_pages, int)
                or not 1 <= max_pages <= 100):
            raise ProtectionManagerError("Invalid instrument, order ID, or fill pagination bounds")
        cursor = None
        seen_bill_ids = set()
        inserted = 0
        for page_number in range(max_pages + 1):
            try:
                rows = self.client.get_fills_history(
                    instrument, order_id, limit=page_limit, after=cursor
                )
            except Exception as exc:
                raise ProtectionManagerError(
                    "Fill history page could not be retrieved; ledger completeness is unknown"
                ) from exc
            if not isinstance(rows, list) or len(rows) > page_limit:
                raise ProtectionManagerError("Fill history page is malformed or exceeds requested limit")
            if page_number == max_pages and rows:
                raise ProtectionManagerError(
                    "Fill history exceeds safe pagination limit; ledger is incomplete"
                )

            page_ids = []
            for fill in rows:
                if not isinstance(fill, dict):
                    raise ProtectionManagerError("Fill history contains a non-object record")
                bill_id = str(fill.get("billId") or "")
                trade_id = str(fill.get("tradeId") or "")
                if (not bill_id.isascii() or not bill_id.isdigit()
                        or not trade_id.isascii() or not trade_id.isdigit()
                        or bill_id in seen_bill_ids):
                    raise ProtectionManagerError("Fill history contains a missing or duplicate bill/trade ID")
                if (fill.get("instType") != "SPOT" or fill.get("instId") != instrument
                        or str(fill.get("ordId")) != order_id
                        or fill.get("side") not in {"buy", "sell"}
                        or str(fill.get("subType")) != ("1" if fill.get("side") == "buy" else "2")
                        or fill.get("tradeQuoteCcy") != "USDT"):
                    raise ProtectionManagerError("Fill history record does not match the requested Spot order")
                for field in ("fillTime", "ts"):
                    value = str(fill.get(field) or "")
                    if not value.isascii() or not value.isdigit():
                        raise ProtectionManagerError("Fill history record has an invalid timestamp")
                try:
                    size = Decimal(str(fill.get("fillSz")))
                    price = Decimal(str(fill.get("fillPx")))
                    fee = Decimal(str(fill.get("fee")))
                except Exception as exc:
                    raise ProtectionManagerError("Fill history record has malformed monetary values") from exc
                if (not size.is_finite() or size <= 0 or not price.is_finite()
                        or price <= 0 or not fee.is_finite()
                        or not str(fill.get("feeCcy") or "").strip()):
                    raise ProtectionManagerError("Fill history record has invalid size, price, or fee")
                page_ids.append(int(bill_id))

            # OKX after-cursor pagination returns records with billId older than
            # the cursor. Use the minimum ID so correctness is order-independent.
            if cursor is not None and any(value >= int(cursor) for value in page_ids):
                raise ProtectionManagerError("Fill history cursor did not move strictly toward older bills")
            if len(set(page_ids)) != len(page_ids):
                raise ProtectionManagerError("Fill history page contains duplicate bill IDs")
            if rows:
                for fill in rows:
                    inserted += int(self.state.save_fill(fill))
                seen_bill_ids.update(str(value) for value in page_ids)

            if len(rows) < page_limit:
                return inserted
            next_cursor = str(min(page_ids)) if page_ids else ""
            if not next_cursor or (cursor is not None and int(next_cursor) >= int(cursor)):
                raise ProtectionManagerError("Fill history pagination cursor did not advance")
            cursor = next_cursor
        raise ProtectionManagerError("Fill history exceeds safe pagination limit; ledger is incomplete")

    def sync_entry_fills(self, entry_client_order_id: str) -> int:
        """Synchronize entry executions before portfolio inventory is valued."""
        lock = self.state.get_position_lock()
        if not lock or lock.get("owner_client_order_id") != entry_client_order_id:
            raise ProtectionManagerError("Entry does not own the active position lock")
        entry = self.state.get_intent(entry_client_order_id)
        snapshot = self.state.get_order_snapshot(entry_client_order_id)
        if not entry or entry.get("side") != "buy" or not snapshot:
            raise ProtectionManagerError("A reconciled Spot entry and order snapshot are required")
        order_id = snapshot.get("exchange_order_id") or entry.get("exchange_order_id")
        if not order_id or not str(order_id).isdigit():
            raise ProtectionManagerError("Entry exchange order ID is unavailable")
        return self._ingest_order_fills(entry["instrument"], str(order_id))

    def reconcile_exit_children(self, entry_client_order_id: str, *,
                                child_order_ids: list[str] | None = None,
                                dust_limit: str = "0") -> dict:
        """Reconcile spawned sell orders and trade-level fills after OCO trigger.

        This is read-only. It never submits/replaces exits and never releases the
        position lock. A triggered algo is not proof that its child sell filled.
        """
        from .accounting import round_trip_accounting
        intent = self.state.get_protection_intent(entry_client_order_id)
        entry = self.state.get_intent(entry_client_order_id)
        if not intent or not entry:
            raise ProtectionManagerError("Persisted entry and OCO intent are required")
        ids = child_order_ids
        if ids is None:
            ids = [row["exchange_order_id"] for row in self.state.list_exit_child_orders(entry_client_order_id)]
        if not ids:
            return {"status": intent["status"], "child_orders": [],
                    "accounting": None, "position_lock_retained": True}
        try:
            stored = self.state.save_exit_child_orders(entry_client_order_id, intent["instrument"], ids)
            child_rows = []
            for child in stored:
                response = self.client.get_order_by_id(intent["instrument"], child["exchange_order_id"])
                order = next((item for item in response if str(item.get("ordId")) == child["exchange_order_id"]), None)
                if order is None:
                    raise ProtectionManagerError("OCO child order missing from order details; retain position lock")
                child_rows.append(self.state.update_exit_child_order(
                    entry_client_order_id, child["exchange_order_id"], order))
                self._ingest_order_fills(intent["instrument"], child["exchange_order_id"])
            entry_snapshot = self.state.get_order_snapshot(entry_client_order_id)
            order_ids = [row["exchange_order_id"] for row in child_rows]
            if entry_snapshot and entry_snapshot.get("exchange_order_id"):
                self._ingest_order_fills(intent["instrument"], entry_snapshot["exchange_order_id"])
                order_ids.append(entry_snapshot["exchange_order_id"])
            ledger = self.state.list_fills(intent["instrument"], order_ids)
            accounting = round_trip_accounting(ledger, instrument=intent["instrument"], dust_limit=dust_limit)
            self.state.record_event("oco_children_reconciled", entry_client_order_id,
                                    {"child_order_ids": order_ids[:-1] if entry_snapshot and entry_snapshot.get("exchange_order_id") else order_ids,
                                     "fill_count": len(ledger), "accounting_complete": accounting["accounting_complete"]})
            return {"status": intent["status"], "child_orders": child_rows,
                    "fill_count": len(ledger), "accounting": accounting,
                    "position_lock_retained": True}
        except ProtectionManagerError:
            raise
        except Exception as exc:
            self.state.record_event("oco_child_reconcile_ambiguous", entry_client_order_id,
                                    {"error_type": type(exc).__name__})
            raise ProtectionManagerError("OCO child/fill reconciliation incomplete; position lock remains held") from exc

    def finalize_position_if_flat(self, entry_client_order_id: str, *,
                                  accounting: dict, dust_limit: str = "0") -> dict:
        """Release the one-position lock only after fill-ledger AND fresh account checks."""
        from decimal import Decimal
        from .reconciliation import DemoAccountReconciler
        entry = self.state.get_intent(entry_client_order_id)
        protection = self.state.get_protection_intent(entry_client_order_id)
        if not entry or not protection:
            raise ProtectionManagerError("Entry and protection intent are required for finalization")
        if accounting.get("accounting_complete") is not True or accounting.get("is_flat_by_fill_ledger") is not True:
            return {"released": False, "reason": "fill_ledger_not_flat_or_incomplete"}
        try:
            snapshot = DemoAccountReconciler(self.client).snapshot(entry["instrument"])
        except Exception as exc:
            self.state.record_event("flat_reconcile_failed", entry_client_order_id,
                                    {"error_type": type(exc).__name__})
            raise ProtectionManagerError("Fresh account reconciliation failed; position lock remains held") from exc
        if not snapshot.is_flat(dust_limit):
            return {"released": False, "reason": "account_not_flat_or_open_orders_remain",
                    "available_base": str(snapshot.available_base),
                    "frozen_base": str(snapshot.frozen_base),
                    "has_open_orders": snapshot.has_open_orders}
        base_balance = snapshot.available_base + snapshot.frozen_base
        # Record realized P&L only after both the fill ledger and independent account
        # snapshot prove flat. The event key makes restart/retry idempotent.
        if self.circuit_breaker is not None:
            pnl = accounting.get("realized_pnl_quote")
            if pnl is None:
                return {"released": False, "reason": "realized_pnl_unavailable"}
            try:
                breaker_result = self.circuit_breaker.record_closed_trade(entry_client_order_id, pnl)
            except Exception as exc:
                self.state.record_event("daily_pnl_record_failed", entry_client_order_id,
                                         {"error_type": type(exc).__name__})
                raise ProtectionManagerError("Daily P&L could not be durably recorded; position lock remains held") from exc
        else:
            breaker_result = None
        try:
            released = self.state.release_position_lock_after_flat_check(
                position_client_order_id=entry_client_order_id,
                base_balance=str(base_balance), dust_limit=dust_limit,
                open_orders_checked=not snapshot.has_open_orders)
        except (ValueError, RuntimeError) as exc:
            raise ProtectionManagerError("Local execution state is not safe to release; position lock remains held") from exc
        return {"released": released, "reason": "verified_flat" if released else "position_lock_not_owned",
                "base_balance": str(base_balance), "has_open_orders": snapshot.has_open_orders,
                "daily_risk": breaker_result}

    def cancel_oco_for_exit(self, entry_client_order_id: str) -> dict:
        """Cancel the protective OCO so an SMA30 exit can sell (C-03).

        Fail-closed sequence: the algo must first be verified live
        on the exchange, the cancel is submitted, and the algo must
        then be verified canceled by a fresh lookup before this
        returns success. Any ambiguity raises and the caller must
        NOT sell — an unverified cancel may mean the OCO is still
        protecting (sell would double-exit) or already gone
        (position unprotected; the durable intent + event record
        that state for recovery instead of guessing).
        """
        intent = self.state.get_protection_intent(entry_client_order_id)
        if not intent:
            raise ProtectionManagerError("No durable OCO intent exists")
        if intent["status"] == "canceled":
            return {"status": "canceled", "already_canceled": True}
        if intent["status"] != "active":
            raise ProtectionManagerError(
                f"OCO is {intent['status']}; refusing SMA exit cancel")
        algo_client_id = intent["algo_client_order_id"]

        def lookup():
            rows = self.client.get_algo_order(algo_client_id)
            return next((row for row in rows
                         if row.get("algoClOrdId") == algo_client_id), None)

        try:
            row = lookup()
        except Exception as exc:
            raise ProtectionManagerError(
                "OCO lookup failed before SMA exit cancel; "
                "position remains protected and locked") from exc
        if row is None or row.get("state") not in {"live", "pause"}:
            raise ProtectionManagerError(
                "OCO is not verified live before SMA exit cancel; "
                f"exchange state={None if row is None else row.get('state')!r}")
        algo_id = str(row.get("algoId") or intent.get("exchange_algo_id") or "")
        if not algo_id.isdigit():
            raise ProtectionManagerError(
                "Exchange algo ID is missing; refusing blind OCO cancel")
        self.state.record_event("sma_exit_oco_cancel_requested",
                                entry_client_order_id,
                                {"instrument": intent["instrument"]})
        cancel_error = None
        try:
            self.client.cancel_algo_order(
                inst_id=intent["instrument"], algo_id=algo_id)
        except SafetyError as exc:
            raise ProtectionManagerError(
                "OCO cancel is blocked by the Demo order safety gate"
            ) from exc
        except Exception as exc:
            # A cancel can race with a trigger or time out after
            # exchange acceptance; the fresh lookup decides.
            cancel_error = exc
        try:
            row = lookup()
        except Exception as exc:
            self.state.record_event(
                "sma_exit_oco_cancel_ambiguous", entry_client_order_id,
                {"cancel_error_type": type(cancel_error).__name__
                 if cancel_error else None,
                 "lookup_error_type": type(exc).__name__})
            raise ProtectionManagerError(
                "OCO cancel outcome is not confirmed; do not sell, "
                "keep position locked and reconcile again") from exc
        if row is None or row.get("state") != "canceled":
            self.state.record_event(
                "sma_exit_oco_cancel_not_confirmed",
                entry_client_order_id,
                {"exchange_state": None if row is None
                 else row.get("state")})
            raise ProtectionManagerError(
                "OCO is not verified canceled after cancel request; "
                "do not sell")
        updated = self.state.update_protection_intent(
            entry_client_order_id, "canceled", exchange_algo_id=algo_id)
        self.state.record_event("sma_exit_oco_canceled",
                                entry_client_order_id,
                                {"instrument": intent["instrument"]})
        # Child-fill race: a child may have partially filled just
        # before the cancel landed. Discover children from the
        # verified-canceled algo row and reconcile their fills now,
        # before the caller sizes any sell. Failure is fail-closed:
        # the durable exit_requested lets the next cycle resume.
        child_ids = row.get("ordIdList") or (
            [row["ordId"]] if row.get("ordId") else [])
        child_reconciliation = None
        if child_ids or self.state.list_exit_child_orders(
                entry_client_order_id):
            child_reconciliation = self.reconcile_exit_children(
                entry_client_order_id,
                child_order_ids=child_ids or None)
        return {**updated, "already_canceled": False,
                "child_reconciliation": child_reconciliation}

    def position_inventory(self, entry_client_order_id: str) -> Decimal:
        """Net base inventory from the reconciled fill ledger."""
        self.sync_entry_fills(entry_client_order_id)
        return self.state.position_net_inventory(entry_client_order_id)

    def accounting_for_position(self, entry_client_order_id: str) -> dict:
        """Round-trip accounting over entry + linked exit fills.

        Mirrors reconcile_exit_children for the SMA30 exit, whose
        sell is a regular linked intent rather than an OCO child:
        ingest every fill, then let round_trip_accounting decide
        completeness/flatness. Read-only; never releases the lock.
        """
        from .accounting import round_trip_accounting
        entry = self.state.get_intent(entry_client_order_id)
        if not entry:
            raise ProtectionManagerError("Persisted entry intent is required")
        instrument = entry["instrument"]
        order_ids = []
        entry_snapshot = self.state.get_order_snapshot(entry_client_order_id)
        entry_order_id = (entry_snapshot or {}).get("exchange_order_id") \
            or entry.get("exchange_order_id")
        if entry_order_id:
            self._ingest_order_fills(instrument, str(entry_order_id))
            order_ids.append(str(entry_order_id))
        for sell in self.state.list_exit_intents(entry_client_order_id):
            sell_order_id = sell.get("exchange_order_id")
            if sell_order_id:
                self._ingest_order_fills(instrument, str(sell_order_id))
                order_ids.append(str(sell_order_id))
        for child in self.state.list_exit_child_orders(entry_client_order_id):
            child_id = child["exchange_order_id"]
            self._ingest_order_fills(instrument, child_id)
            if child_id not in order_ids:
                order_ids.append(child_id)
        ledger = self.state.list_fills(instrument, order_ids)
        return round_trip_accounting(ledger, instrument=instrument)

    def cancel_exit_remainder_and_reconcile(self, exit_client_order_id: str) -> dict:
        """Cancel any live SMA-exit sell remainder; verify terminal.

        Same pattern as cancel_entry_remainder_and_reconcile, for a
        sell intent: a cancel acknowledgement is not a terminal
        state, and ambiguity raises with the lock retained.
        """
        intent = self.state.get_intent(exit_client_order_id)
        if not intent or intent["side"] != "sell":
            raise ProtectionManagerError("A known Spot sell exit is required")
        snapshot = self.state.get_order_snapshot(exit_client_order_id)
        if snapshot is None:
            raise ProtectionManagerError(
                "Exit must be reconciled before cancellation")
        current = snapshot["exchange_state"]
        if current in ENTRY_TERMINAL:
            return {"status": current,
                    "filled_size": snapshot["cumulative_fill_size"]}
        if current not in {"live", "partially_filled"}:
            raise ProtectionManagerError(
                f"Cannot safely cancel exit in state {current!r}")
        order_id = snapshot.get("exchange_order_id") \
            or intent.get("exchange_order_id")
        if not order_id or not str(order_id).isdigit():
            raise ProtectionManagerError(
                "Exchange order ID is missing; refusing blind cancellation")
        cancel_error = None
        try:
            self.client.cancel_order(inst_id=intent["instrument"],
                                     order_id=str(order_id))
        except SafetyError as exc:
            raise ProtectionManagerError(
                "Exit cancellation is blocked by the Demo order "
                "safety gate") from exc
        except Exception as exc:
            cancel_error = exc
        try:
            rows = self.client.get_order(intent["instrument"],
                                         exit_client_order_id)
        except Exception as exc:
            self.state.record_event(
                "sma_exit_cancel_ambiguous", exit_client_order_id,
                {"cancel_error_type": type(cancel_error).__name__
                 if cancel_error else None,
                 "lookup_error_type": type(exc).__name__})
            raise ProtectionManagerError(
                "Exit cancel outcome is not confirmed; keep position "
                "locked and reconcile again") from exc
        order = next((row for row in rows
                      if row.get("clOrdId") == exit_client_order_id), None)
        if order is None:
            raise ProtectionManagerError(
                "Exit order missing after cancel acknowledgement; "
                "do not assume canceled")
        new_snapshot = self.state.save_order_snapshot(
            exit_client_order_id, order)
        state = str(order.get("state", "unknown"))
        if state not in ENTRY_TERMINAL:
            self.state.update_intent(exit_client_order_id, state,
                                     order.get("ordId"))
            return {"status": "cancel_pending", "exchange_state": state,
                    "filled_size": new_snapshot["cumulative_fill_size"]}
        self.state.update_intent(exit_client_order_id, state,
                                 order.get("ordId"))
        self.state.record_event("sma_exit_cancel_finalized",
                                exit_client_order_id,
                                {"exchange_state": state})
        return {"status": state,
                "filled_size": new_snapshot["cumulative_fill_size"]}

    def submit_reserved(self, entry_client_order_id: str) -> dict:
        intent = self.state.get_protection_intent(entry_client_order_id)
        if not intent:
            raise ProtectionManagerError("No durable OCO intent exists")
        if intent["status"] != "reserved":
            raise ProtectionManagerError(f"OCO is {intent['status']}; never resubmit automatically")
        # On the real exchange client, re-check immediately available base
        # inventory and outstanding orders just before placing the protective
        # OCO. A valid historical fill ledger alone does not prove the balance
        # is still free (fees, manual activity, or another order may have changed it).
        if hasattr(self.client, "settings"):
            from .reconciliation import DemoAccountReconciler
            try:
                account = DemoAccountReconciler(self.client).snapshot(intent["instrument"])
                required = Decimal(str(intent["filled_size"]))
                if not required.is_finite() or required <= 0:
                    raise ValueError("invalid persisted OCO size")
                if account.has_open_orders:
                    raise ValueError("open regular/algo orders exist for this instrument")
                if account.available_base < required:
                    raise ValueError("available base balance is below the protective OCO size")
            except Exception as exc:
                self.state.record_event(
                    "oco_pre_submit_balance_blocked", entry_client_order_id,
                    {"error_type": type(exc).__name__},
                )
                raise ProtectionManagerError(
                    "Fresh Spot balance/order check failed; protective OCO was not submitted"
                ) from exc
        # Durable state is changed before the network call. A crash or timeout
        # leaves an ambiguous intent that must be reconciled by algoClOrdId.
        self.state.update_protection_intent(entry_client_order_id, "submitting")
        try:
            response = self.client.place_spot_oco_exit(
                inst_id=intent["instrument"], size=intent["filled_size"],
                take_profit=intent["take_profit"], stop_loss=intent["stop_loss"],
                algo_client_order_id=intent["algo_client_order_id"])
        except (SafetyError, ValueError) as exc:
            # These errors are raised by local safety/parameter validation before
            # the HTTP request. Keep the immutable OCO intent reserved so it can
            # be retried manually after the gate or input is corrected. Network
            # errors remain submission_unknown and are never retried blindly.
            self.state.defer_protection_intent(
                entry_client_order_id, error_type=type(exc).__name__)
            raise
        except OkxError as exc:
            definitive = str(exc).startswith("OKX OCO rejected")
            status = "failed" if definitive else "submission_unknown"
            self.state.update_protection_intent(entry_client_order_id, status, error_type=type(exc).__name__)
            raise ProtectionManagerError("OCO submission failed; reconcile by algoClOrdId before any further action") from exc
        except Exception as exc:
            self.state.update_protection_intent(entry_client_order_id, "submission_unknown", error_type=type(exc).__name__)
            raise ProtectionManagerError("OCO outcome may be unknown; reconcile before retry") from exc
        if not response or not response[0].get("algoId") or response[0].get("sCode", "0") != "0":
            self.state.update_protection_intent(entry_client_order_id, "submission_unknown")
            raise ProtectionManagerError("OCO response is incomplete; reconcile by algoClOrdId")
        return self.state.update_protection_intent(entry_client_order_id, "active",
                                                   exchange_algo_id=str(response[0]["algoId"]))
