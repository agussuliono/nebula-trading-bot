"""Demo asset allowlist (M-05): one source of truth, deny-by-default.

Covers the four enforced layers — universe, ranking, entry planner, and
the final execution guard (order manager + exchange adapter) — plus the
fail-closed audit log (M05-08), the removed scanner override (M05-12),
allowlist versioning on plans and intents (M05-11), restart/recovery
behaviour for legacy state (M05-10), and the content/version pin. All
tests are offline; no order is ever sent to an exchange.
"""
import hashlib
import inspect
import json
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

from nebula.allowlist import (
    ALLOWLIST_VERSION,
    DEMO_ASSET_ALLOWLIST,
    DEMO_ALLOWLISTED_INSTRUMENTS,
    AllowlistAuditError,
    AllowlistDecision,
    AllowlistError,
    base_ccy_of,
    check_allowlist,
    is_allowed_asset,
    is_allowed_instrument,
    record_allowlist_rejection,
    require_allowlist,
)
from nebula.entry_plan import EntryPlanError, EntryPlanPolicy, build_entry_plan
from nebula.instruments import SpotInstrument
from nebula.orders import DemoOrderManager, OrderManagerError
from nebula.protection_manager import DemoProtectionManager, ProtectionManagerError
from nebula.runtime import ReadOnlyRuntime, RuntimeErrorSafe, RuntimePolicy
from nebula.scanner import MarketCandidate, build_candidates, rank_candidates
from nebula.state import StateStore

# The 20 assets the Demo API key permits, as set by the bot owner.
CANONICAL_20 = {
    "BTC", "ETH", "BNB", "XRP", "SOL", "TRX", "HYPE", "DOGE", "XMR", "LINK",
    "ADA", "XLM", "BCH", "NEAR", "LTC", "CC", "AVAX", "UNI", "XAUT", "SUI",
}

# The 19 runtime-eligible assets the Demo key does NOT permit (M-05 finding).
FORBIDDEN_19 = [
    "BETH", "COMP", "FET", "FLOKI", "HBAR", "ICP", "INJ", "OKB", "ONDO",
    "ONT", "OP", "PEPE", "RSR", "SHIB", "STETH", "SUSHI", "THETA", "WLD",
    "XMU",
]

# The 8 assets in the intersection of runtime-eligible 27 and the key's 20.
ALLOWED_OVERLAP_8 = ["ADA", "BTC", "DOGE", "ETH", "LTC", "NEAR", "SOL", "XRP"]


# --- Canonical list -------------------------------------------------------



def _seed_canceled_protection(state, owner="NBentry",
                              instrument="BTC-USDT", size="2"):
    """C03-04: an independent sell now requires a canceled OCO intent."""
    with state._connect() as db:
        db.execute(
            "INSERT INTO protection_intents(entry_client_order_id,"
            "instrument,algo_client_order_id,filled_size,take_profit,"
            "stop_loss,status) VALUES(?,?,?,?,?,?,?)",
            (owner, instrument, "NBP" + owner, size, "130", "90",
             "canceled"))

def test_canonical_allowlist_is_exactly_the_20_key_assets():
    assert DEMO_ASSET_ALLOWLIST == frozenset(CANONICAL_20)
    assert len(DEMO_ASSET_ALLOWLIST) == 20
    assert DEMO_ALLOWLISTED_INSTRUMENTS == {f"{a}-USDT" for a in CANONICAL_20}
    assert len(DEMO_ALLOWLISTED_INSTRUMENTS) == 20
    assert ALLOWLIST_VERSION == "2026-12-07-m05-v1"


def test_allowlist_is_immutable():
    assert isinstance(DEMO_ASSET_ALLOWLIST, frozenset)
    with pytest.raises(AttributeError):
        DEMO_ASSET_ALLOWLIST.add("PEPE")


def test_check_allowlist_decisions_carry_symbol_stage_decision_reason_version():
    allowed = check_allowlist("BTC-USDT", stage="universe")
    assert allowed == AllowlistDecision(
        "BTC-USDT", "universe", True, "allowed", ALLOWLIST_VERSION)
    assert allowed.as_audit_details() == {
        "instrument": "BTC-USDT", "stage": "universe", "decision": "allowed",
        "reason": "allowed", "allowlist_version": ALLOWLIST_VERSION,
    }

    forbidden = check_allowlist("PEPE-USDT", stage="execution_guard")
    assert forbidden.allowed is False
    assert forbidden.reason == "asset_not_in_demo_allowlist"
    assert forbidden.allowlist_version == ALLOWLIST_VERSION

    for bad in ("BTC-USDC", "btc-usdt", "BTCUSDT", "", "X-USDT", None, 123):
        decision = check_allowlist(bad, stage="universe")
        assert decision.allowed is False
        assert decision.reason == "instrument_malformed"


def test_base_ccy_and_asset_predicates():
    assert base_ccy_of("XLM-USDT") == "XLM"
    assert base_ccy_of("BTC-USDC") is None
    assert base_ccy_of("not-an-instrument") is None
    assert is_allowed_asset("XLM") is True
    assert is_allowed_asset("PEPE") is False
    assert is_allowed_instrument("XLM-USDT") is True
    assert is_allowed_instrument("PEPE-USDT") is False


def test_require_allowlist_raises_only_for_rejected():
    require_allowlist("BTC-USDT", stage="execution_guard")
    with pytest.raises(AllowlistError, match="allowlist"):
        require_allowlist("PEPE-USDT", stage="execution_guard")


# --- Layer 1: universe builder --------------------------------------------

def _live_feed(*, assets):
    now_ms = 1_800_000_000_000
    instruments, tickers = [], []
    for asset in assets:
        inst_id = f"{asset}-USDT"
        instruments.append({
            "instId": inst_id, "instType": "SPOT", "baseCcy": asset,
            "quoteCcy": "USDT", "tickSz": "0.1", "lotSz": "0.001",
            "minSz": "0.001", "state": "live", "listTime": "1600000000000",
        })
        tickers.append({
            "instId": inst_id, "bidPx": "99", "askPx": "99.1",
            "volCcy24h": "5000000", "bidSz": "100", "askSz": "100",
            "ts": str(now_ms - 1000),
        })
    return instruments, tickers, now_ms


def test_universe_rejects_all_19_forbidden_assets():
    instruments, tickers, now_ms = _live_feed(
        assets=FORBIDDEN_19 + ALLOWED_OVERLAP_8)
    rejections = []
    got = build_candidates(instruments, tickers, now_ms=now_ms,
                           rejections=rejections)
    assert {c.inst_id for c in got} == {f"{a}-USDT" for a in ALLOWED_OVERLAP_8}
    assert len(rejections) == len(FORBIDDEN_19)
    assert {d.instrument for d in rejections} == {
        f"{a}-USDT" for a in FORBIDDEN_19}
    assert all(d.stage == "universe" for d in rejections)
    assert all(d.allowed is False for d in rejections)
    assert all(d.reason == "asset_not_in_demo_allowlist" for d in rejections)
    assert all(d.allowlist_version == ALLOWLIST_VERSION for d in rejections)


def test_universe_ignores_malformed_and_non_usdt_instruments_before_allowlist():
    # Shape validation (SYMBOL_RE) rejects these before the allowlist stage,
    # so they produce no candidate and no allowlist rejection record.
    instruments = [
        {"instId": "BTC-USDC", "state": "live", "quoteCcy": "USDC",
         "listTime": "1000"},
        {"instId": "btc-usdt", "state": "live", "quoteCcy": "USDT",
         "listTime": "1000"},
    ]
    tickers = [
        {"instId": "BTC-USDC", "bidPx": "99", "askPx": "101", "bidSz": "10",
         "askSz": "10", "volCcy24h": "100000", "ts": str(86_400_000 * 10 - 1000)},
        {"instId": "btc-usdt", "bidPx": "99", "askPx": "101", "bidSz": "10",
         "askSz": "10", "volCcy24h": "100000", "ts": str(86_400_000 * 10 - 1000)},
    ]
    rejections = []
    got = build_candidates(instruments, tickers, now_ms=86_400_000 * 10,
                           rejections=rejections)
    assert got == []
    assert rejections == []


# --- Layer 1b: ranking -----------------------------------------------------

def test_ranking_rejects_all_19_forbidden_assets():
    items = [
        MarketCandidate(f"{a}-USDT", 1000, 0.1, 1.0, 100, 80)
        for a in FORBIDDEN_19 + ALLOWED_OVERLAP_8
    ]
    rejections = []
    got = rank_candidates(
        items, min_quote_volume=100, max_spread_pct=0.5,
        min_volatility_pct=0.2, max_volatility_pct=3,
        min_listing_age_days=30, min_data_points=50, rejections=rejections)
    assert {c.inst_id for c in got} == {f"{a}-USDT" for a in ALLOWED_OVERLAP_8}
    assert {d.instrument for d in rejections} == {
        f"{a}-USDT" for a in FORBIDDEN_19}
    assert all(d.stage == "universe_rank" for d in rejections)


# --- Layer 2: entry planner -----------------------------------------------

BAR_MS = 3_600_000
BASE_TS = 1_700_000_000_000


def _instrument(inst_id, base_ccy):
    return SpotInstrument(
        inst_id=inst_id, base_ccy=base_ccy, quote_ccy="USDT",
        tick_size=Decimal("0.1"), lot_size=Decimal("0.001"),
        min_size=Decimal("0.001"), state="live",
    )


def _candles():
    rows = []
    for index, close in enumerate((100, 101, 102)):
        ts = BASE_TS + index * BAR_MS
        rows.append([str(ts), str(close), str(close + 2), str(close - 2),
                     str(close), "10", "1000", "1000", "1"])
    return list(reversed(rows))


def _plan_kwargs(*, instrument):
    return dict(
        candles=_candles(),
        signal=SimpleNamespace(action="buy", candle_ts=BASE_TS + 2 * BAR_MS),
        entry_price="110.0", instrument=instrument,
        policy=EntryPlanPolicy(
            risk_budget_quote="10", max_notional_quote="1000", atr_period=2,
            stop_atr_multiple="2", reward_risk="2", fee_bps="10",
            slippage_bps="10"),
        now_ms=BASE_TS + 3 * BAR_MS, bar_ms=BAR_MS,
    )


def test_planner_builds_plan_for_allowlisted_asset():
    plan = build_entry_plan(**_plan_kwargs(instrument=_instrument("BTC-USDT", "BTC")))
    assert plan["instrument"] == "BTC-USDT"
    assert plan["orders_submitted"] == 0
    # M05-11: the plan is bound to the allowlist version in force.
    assert plan["allowlist_version"] == ALLOWLIST_VERSION


@pytest.mark.parametrize("asset", FORBIDDEN_19)
def test_planner_rejects_all_19_forbidden_assets(asset):
    with pytest.raises(EntryPlanError, match="allowlist"):
        build_entry_plan(**_plan_kwargs(
            instrument=_instrument(f"{asset}-USDT", asset)))


# --- Layer 3: final execution guard (order manager) ------------------------

class _FakeOrderClient:
    def __init__(self):
        self.place_calls = 0
        self.last_order = None

    def get_spot_instrument(self, inst_id):
        return {"instType": "SPOT", "instId": inst_id,
                "baseCcy": inst_id.split("-")[0], "quoteCcy": "USDT",
                "tickSz": "0.1", "lotSz": "0.001", "minSz": "0.001",
                "state": "live"}

    def place_spot_limit(self, **kwargs):
        self.place_calls += 1
        self.last_order = kwargs
        return [{"ordId": "123"}]

    def get_order(self, inst_id, client_order_id):
        return []

    def get_pending_orders(self, inst_type="SPOT"):
        return []


def _manager(tmp_path, client):
    return DemoOrderManager(client, StateStore(str(tmp_path / "state.db")))


def test_guard_rejects_all_19_forbidden_assets_without_touching_exchange(tmp_path):
    client = _FakeOrderClient()
    manager = _manager(tmp_path, client)
    for index, asset in enumerate(FORBIDDEN_19):
        with pytest.raises(OrderManagerError, match="allowlist"):
            manager.submit_limit(
                inst_id=f"{asset}-USDT", side="buy", size="0.01",
                price="100", client_order_id=f"NB{index:03d}", candle_ts=123)
    assert client.place_calls == 0
    assert manager.state.get_intent("NB000") is None
    events = [e for e in manager.state.list_events(limit=100)
              if e["event_type"] == "allowlist_rejected"]
    assert len(events) == len(FORBIDDEN_19)
    assert {e["details"]["instrument"] for e in events} == {
        f"{a}-USDT" for a in FORBIDDEN_19}
    assert all(e["details"]["stage"] == "execution_guard" for e in events)
    assert all(e["details"]["decision"] == "rejected" for e in events)
    assert all(e["details"]["reason"] == "asset_not_in_demo_allowlist"
               for e in events)
    assert all(e["details"]["allowlist_version"] == ALLOWLIST_VERSION
               for e in events)


def test_guard_allows_allowlisted_asset(tmp_path):
    client = _FakeOrderClient()
    manager = _manager(tmp_path, client)
    result = manager.submit_limit(
        inst_id="BTC-USDT", side="buy", size="0.01", price="50000",
        client_order_id="NB123", candle_ts=123)
    assert result["status"] == "acknowledged"
    assert client.place_calls == 1


def test_guard_rejects_malformed_instrument(tmp_path):
    client = _FakeOrderClient()
    manager = _manager(tmp_path, client)
    for bad in ("BTC-USDC", "btc-usdt", "BTCUSDT"):
        with pytest.raises(OrderManagerError, match="allowlist"):
            manager.submit_limit(
                inst_id=bad, side="buy", size="0.01", price="50000",
                client_order_id="NB999", candle_ts=123)
    assert client.place_calls == 0


# --- Layer 3b: final execution guard (exchange adapter) --------------------

class _Response:
    def __init__(self, payload, status_code=200):
        self.payload = payload
        self.status_code = status_code
        self.headers = {"Content-Type": "application/json"}

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload


class _RecordingSession:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def request(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        if not self.responses:
            raise AssertionError("Unexpected extra HTTP request")
        return self.responses.pop(0)


def _enabled_settings():
    from nebula.config import Settings
    return Settings(
        api_key="demo-api-key", secret_key="demo-secret-key",
        passphrase="demo-passphrase", enable_demo_orders=True,
        max_drawdown_pct=0.05, kill_switch=False,
        max_daily_loss_quote=100, max_risk_quote=5, max_position_quote=200,
    )


def test_adapter_rejects_forbidden_asset_before_any_http():
    from nebula.exchange import OkxDemoClient
    session = _RecordingSession()
    client = OkxDemoClient(_enabled_settings(), session=session)
    for asset in FORBIDDEN_19:
        with pytest.raises(ValueError, match="allowlist"):
            client.place_spot_limit(
                inst_id=f"{asset}-USDT", side="buy", size="0.01",
                price="100", client_order_id="NB123")
        with pytest.raises(ValueError, match="allowlist"):
            client.place_spot_oco_exit(
                inst_id=f"{asset}-USDT", size="0.01", take_profit="120",
                stop_loss="90", algo_client_order_id="NBP123")
    assert session.calls == []


def test_adapter_allows_allowlisted_asset():
    # A sell is used so the test exercises the allowlist pass-through
    # without needing the one-shot startup/risk permits that guard buys.
    from nebula.exchange import OkxDemoClient
    session = _RecordingSession(
        _Response({"code": "0", "msg": "", "data": [{"sCode": "0"}]}),
        _Response({"code": "0", "msg": "", "data": [{"ordId": "123", "sCode": "0"}]}))
    client = OkxDemoClient(_enabled_settings(), session=session)
    client.get_spot_instrument = lambda inst_id: {
        "instType": "SPOT", "instId": inst_id, "baseCcy": "BTC",
        "quoteCcy": "USDT", "tickSz": "0.1", "lotSz": "0.0001",
        "minSz": "0.0001", "state": "live",
    }
    result = client.place_spot_limit(
        inst_id="BTC-USDT", side="sell", size="0.01", price="50000",
        client_order_id="NB123")
    assert result[0]["ordId"] == "123"
    assert len(session.calls) == 2  # precheck + order


# --- Audit log --------------------------------------------------------------
# M05-08: audit recording is fail-closed. A rejection whose audit write
# fails must be a visible error, never a silent skip.

def test_rejection_audit_log_records_symbol_stage_decision_reason(tmp_path):
    state = StateStore(str(tmp_path / "audit.db"))
    decision = check_allowlist("PEPE-USDT", stage="execution_guard")
    record_allowlist_rejection(state, decision)
    record_allowlist_rejection(
        state, check_allowlist("BTC-USDT", stage="execution_guard"))
    events = [e for e in state.list_events()
              if e["event_type"] == "allowlist_rejected"]
    assert len(events) == 1
    assert events[0]["details"] == {
        "instrument": "PEPE-USDT", "stage": "execution_guard",
        "decision": "rejected", "reason": "asset_not_in_demo_allowlist",
        "allowlist_version": ALLOWLIST_VERSION,
    }


def test_rejection_audit_fails_closed_without_a_state_store():
    decision = check_allowlist("PEPE-USDT", stage="execution_guard")
    with pytest.raises(AllowlistAuditError, match="no state store"):
        record_allowlist_rejection(None, decision)
    with pytest.raises(AllowlistAuditError, match="no record_event"):
        record_allowlist_rejection(SimpleNamespace(), decision)
    # An allowed decision needs no audit record and stays silent.
    record_allowlist_rejection(
        None, check_allowlist("BTC-USDT", stage="execution_guard"))


def test_rejection_audit_fails_closed_when_the_write_fails(tmp_path):
    state = StateStore(str(tmp_path / "audit-fail.db"))

    class _FailingStore:
        def record_event(self, *args, **kwargs):
            # Simulates an unwritable database at the storage boundary.
            raise sqlite3.OperationalError("attempt to write a readonly database")

    decision = check_allowlist("PEPE-USDT", stage="execution_guard")
    with pytest.raises(AllowlistAuditError, match="audit write failed") as excinfo:
        record_allowlist_rejection(_FailingStore(), decision)
    assert isinstance(excinfo.value.__cause__, sqlite3.OperationalError)


def test_manager_guard_audit_failure_is_visible_not_silent(tmp_path):
    # The order is refused AND the missing audit record is visible: the
    # caller gets AllowlistAuditError, not a plain refusal.
    state = StateStore(str(tmp_path / "audit-fail-manager.db"))
    client = _FakeOrderClient()
    manager = DemoOrderManager(client, state)
    manager.state.record_event = _raising_record_event
    with pytest.raises(AllowlistAuditError, match="audit write failed"):
        manager.submit_limit(
            inst_id="PEPE-USDT", side="buy", size="0.01",
            price="100", client_order_id="NB001", candle_ts=123)
    assert client.place_calls == 0
    assert manager.state.get_intent("NB001") is None


def _raising_record_event(*args, **kwargs):
    raise sqlite3.OperationalError("attempt to write a readonly database")


def test_runtime_cycle_aborts_when_audit_recording_fails(tmp_path, monkeypatch):
    # No cycle result and no runtime_cycle_completed event may claim the
    # audit is complete when a rejection event was not persisted.
    state = StateStore(str(tmp_path / "runtime-audit-fail.db"))
    policy = RuntimePolicy(
        bar="1H", candle_limit=100, max_symbols_to_analyze=30,
        min_quote_volume=1_000_000, max_spread_pct=0.5,
        min_volatility_pct=0.1, max_volatility_pct=5,
        min_listing_age_days=30, min_data_points=51,
        fast_ema=3, slow_ema=5)
    clock = lambda: datetime.fromtimestamp(1_800_000_000, tz=timezone.utc)
    runtime = ReadOnlyRuntime(
        _FakePublicClient(FORBIDDEN_19 + ALLOWED_OVERLAP_8), state,
        policy=policy, clock=clock)
    monkeypatch.setattr(state, "record_event", _raising_record_event)
    with pytest.raises(RuntimeErrorSafe, match="audit recording failed"):
        runtime.run_once()
    assert not [e for e in state.list_events(limit=100)
                if e["event_type"] == "runtime_cycle_completed"]


# --- Runtime integration ----------------------------------------------------

class _FakePublicClient:
    def __init__(self, assets):
        self.assets = assets

    def get_instruments(self):
        return [{
            "instId": f"{a}-USDT", "instType": "SPOT", "baseCcy": a,
            "quoteCcy": "USDT", "tickSz": "0.1", "lotSz": "0.001",
            "minSz": "0.001", "state": "live", "listTime": "1600000000000",
        } for a in self.assets]

    def get_tickers(self):
        return [{
            "instId": f"{a}-USDT", "bidPx": "99", "askPx": "99.1",
            "volCcy24h": "5000000", "bidSz": "100", "askSz": "100",
            "ts": "1799999999000", "last": "99.05",
        } for a in self.assets]

    def get_candles(self, inst_id, bar, limit):
        now_ms = 1_800_000_000_000
        latest = now_ms - 3_600_000
        rows = []
        for i in range(80):
            ts = latest - i * 3_600_000
            close = 100 + i * 0.01
            rows.append([str(ts), str(close), str(close * 1.01),
                         str(close * 0.99), str(close), "10", "1000",
                         "1000", "1"])
        return rows


def test_runtime_cycle_excludes_forbidden_assets_and_audit_logs_them(tmp_path):
    state = StateStore(str(tmp_path / "runtime.db"))
    policy = RuntimePolicy(
        bar="1H", candle_limit=100, max_symbols_to_analyze=30,
        min_quote_volume=1_000_000, max_spread_pct=0.5,
        min_volatility_pct=0.1, max_volatility_pct=5,
        min_listing_age_days=30, min_data_points=51,
        fast_ema=3, slow_ema=5)
    clock = lambda: datetime.fromtimestamp(1_800_000_000, tz=timezone.utc)
    runtime = ReadOnlyRuntime(
        _FakePublicClient(FORBIDDEN_19 + ALLOWED_OVERLAP_8), state,
        policy=policy, clock=clock)
    result = runtime.run_once()

    assert result["allowlist_version"] == ALLOWLIST_VERSION
    assert result["universe_count"] == len(ALLOWED_OVERLAP_8)
    assert result["eligible_count"] == len(ALLOWED_OVERLAP_8)
    assert {s["instrument"] for s in result["signals"]} == {
        f"{a}-USDT" for a in ALLOWED_OVERLAP_8}
    assert len(result["allowlist_rejections"]) == len(FORBIDDEN_19)
    assert {r["instrument"] for r in result["allowlist_rejections"]} == {
        f"{a}-USDT" for a in FORBIDDEN_19}
    events = [e for e in state.list_events(limit=100)
              if e["event_type"] == "allowlist_rejected"]
    assert len(events) == len(FORBIDDEN_19)
    cycle = next(e for e in state.list_events(limit=100)
                 if e["event_type"] == "runtime_cycle_completed")
    assert cycle["details"]["allowlist_rejections"] == len(FORBIDDEN_19)
    assert cycle["details"]["allowlist_version"] == ALLOWLIST_VERSION


# --- Persistence across restart ----------------------------------------------

def test_allowlist_survives_fresh_process_and_ignores_environment(tmp_path):
    code = (
        "import json, os\n"
        "from nebula.allowlist import ALLOWLIST_VERSION, DEMO_ASSET_ALLOWLIST\n"
        "print(json.dumps({'version': ALLOWLIST_VERSION,\n"
        "                  'assets': sorted(DEMO_ASSET_ALLOWLIST),\n"
        "                  'type': type(DEMO_ASSET_ALLOWLIST).__name__}))\n"
    )
    repo_root = __import__("pathlib").Path(__file__).resolve().parent.parent
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(repo_root),
        env={"PATH": "/usr/bin:/bin", "PYTHONPATH": "src",
             "NEBULA_ALLOWLIST": "PEPE,SHIB",
             "NEBULA_DEMO_ASSETS": "PEPE"},
        capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["version"] == ALLOWLIST_VERSION
    assert data["assets"] == sorted(CANONICAL_20)
    assert data["type"] == "frozenset"

# --- M05-12: no allowlist override in production code ---------------------

def test_production_helpers_accept_no_allowlist_override():
    # The canonical set is the only one. Tests that need a different set
    # monkeypatch the module constant; no production caller may pass one.
    for fn in (check_allowlist, require_allowlist, is_allowed_instrument,
               build_candidates, rank_candidates):
        assert "allowlist" not in inspect.signature(fn).parameters, fn.__name__


# --- M05-11: allowlist version on plans and intents -----------------------

def test_entry_plan_and_intents_carry_allowlist_version(tmp_path):
    plan = build_entry_plan(**_plan_kwargs(instrument=_instrument("BTC-USDT", "BTC")))
    assert plan["allowlist_version"] == ALLOWLIST_VERSION

    state = StateStore(str(tmp_path / "versioned.db"))
    risk_plan = {
        "instrument": "BTC-USDT", "size": "0.01", "entry_price": "50000",
        "stop_loss": "48000", "take_profit": "52000",
        "risk_to_stop_quote": "20",
    }
    assert state.reserve_entry_intent("NBVER", "BTC-USDT", 123, "buy", risk_plan)
    intent = state.get_intent("NBVER")
    assert intent["allowlist_version"] == ALLOWLIST_VERSION
    persisted = state.get_entry_risk_plan("NBVER")
    assert persisted["allowlist_version"] == ALLOWLIST_VERSION
    assert persisted["instrument"] == "BTC-USDT"

    # A filled position can reserve an exit intent; it carries the same stamp.
    state.update_intent("NBVER", "submitting")
    state.update_intent("NBVER", "acknowledged", "10001")
    state.update_intent("NBVER", "filled", "10001")
    state.save_order_snapshot("NBVER", {
        "ordId": "10001", "state": "filled", "sz": "0.01",
        "accFillSz": "0.01", "avgPx": "50000",
        "fee": "-0.01", "feeCcy": "USDT",
    })
    _seed_canceled_protection(state, owner="NBVER", size="1")
    assert state.reserve_exit_intent(
        "NBVEREXIT", "BTC-USDT", 200, "sell", "NBVER", size="0.005")
    assert state.get_intent("NBVEREXIT")["allowlist_version"] == ALLOWLIST_VERSION


def test_legacy_intent_without_allowlist_version_reads_as_unknown(tmp_path):
    # Rows written before the migration have NULL: "version unknown",
    # never silently presented as the current version.
    db_path = str(tmp_path / "legacy-version.db")
    state = StateStore(db_path)
    with sqlite3.connect(db_path) as db:
        db.execute(
            "INSERT INTO intents(client_order_id,instrument,candle_ts,side,status)"
            " VALUES(?,?,?,?,?)",
            ("NBOLD", "BTC-USDT", 1, "buy", "reserved"),
        )
    assert state.get_intent("NBOLD")["allowlist_version"] is None


# --- M05-10: restart / legacy-state recovery -------------------------------

def _seed_legacy_pepe_position(store, entry_id="NBLEGACYPEPE"):
    """A pre-allowlist filled PEPE position with a reserved OCO intent
    and a legacy OCO child order — the exact state a restart must not
    turn into a new order write."""
    store.reserve_entry_intent(entry_id, "PEPE-USDT", 123, "buy")
    store.update_intent(entry_id, "submitting")
    store.update_intent(entry_id, "acknowledged", "10001")
    store.update_intent(entry_id, "filled", "10001")
    store.save_order_snapshot(entry_id, {
        "ordId": "10001", "state": "filled", "sz": "0.01",
        "accFillSz": "0.004", "avgPx": "0.01",
        "fee": "-0.01", "feeCcy": "USDT",
    })
    store.reserve_protection_intent(
        entry_client_order_id=entry_id, instrument="PEPE-USDT",
        algo_client_order_id="NBPLEGACYOCO", filled_size="0.004",
        take_profit="0.02", stop_loss="0.005",
    )
    store.save_exit_child_orders(entry_id, "PEPE-USDT", ["20001"])
    return entry_id


class _GuardedOcoClient:
    """Protection client whose OCO placement IS the real adapter guard.

    It deliberately has no ``settings`` attribute, so the protection
    manager skips the live balance pre-check (which would need HTTP
    reads) and goes straight to the production ``place_spot_oco_exit``.
    """
    def __init__(self, adapter):
        self.place_spot_oco_exit = adapter.place_spot_oco_exit


def test_restart_cannot_resubmit_legacy_forbidden_intent(tmp_path):
    db_path = str(tmp_path / "legacy-restart.db")
    first = StateStore(db_path)
    entry_id = _seed_legacy_pepe_position(first)
    # A second legacy intent, still reserved (never submitted).
    first.reserve_intent("NBLEGACYRESERVED", "PEPE-USDT", 124, "buy")

    # "Restart": brand-new store and manager objects over the same file.
    restarted = StateStore(db_path)
    client = _FakeOrderClient()
    manager = DemoOrderManager(client, restarted)

    with pytest.raises(OrderManagerError, match="allowlist"):
        manager.submit_limit(
            inst_id="PEPE-USDT", side="buy", size="0.01",
            price="0.01", client_order_id="NBNEW1", candle_ts=200)
    assert client.place_calls == 0
    assert restarted.get_intent("NBNEW1") is None

    # The pre-restart reserved intent is reconciled locally only: marked
    # rejected, never submitted, no exchange write of any kind.
    outcome = manager.reconcile("NBLEGACYRESERVED")
    assert outcome["status"] == "rejected"
    assert client.place_calls == 0

    # The filled legacy entry stays terminal; reconcile is a read-only no-op.
    assert manager.reconcile(entry_id)["status"] == "filled"
    assert client.place_calls == 0


def test_restart_cannot_place_protective_oco_for_legacy_forbidden_position(tmp_path):
    from nebula.exchange import OkxDemoClient
    db_path = str(tmp_path / "legacy-oco.db")
    first = StateStore(db_path)
    entry_id = _seed_legacy_pepe_position(first)

    # Restart with fresh objects over the same file; any HTTP attempt
    # raises inside the recording session.
    restarted = StateStore(db_path)
    session = _RecordingSession()
    adapter = OkxDemoClient(_enabled_settings(), session=session)
    protection = DemoProtectionManager(_GuardedOcoClient(adapter), restarted)

    with pytest.raises(AllowlistError, match="allowlist"):
        protection.submit_reserved(entry_id)
    assert session.calls == []
    # The OCO intent is deferred back to reserved, never submitted.
    assert restarted.get_protection_intent(entry_id)["status"] == "reserved"


def test_cancel_still_works_for_legacy_forbidden_orders():
    # Cancelling removes exposure; it is not a new order, so the
    # allowlist guard deliberately does not apply to it.
    from nebula.exchange import OkxDemoClient
    session = _RecordingSession(
        _Response({"code": "0", "msg": "", "data": [{"ordId": "10001", "sCode": "0"}]}),
        _Response({"code": "0", "msg": "", "data": [{"algoId": "20001", "sCode": "0"}]}),
    )
    client = OkxDemoClient(_enabled_settings(), session=session)
    assert client.cancel_order(inst_id="PEPE-USDT", order_id="10001")[0]["ordId"] == "10001"
    assert client.cancel_algo_order(inst_id="PEPE-USDT", algo_id="20001")[0]["algoId"] == "20001"
    assert len(session.calls) == 2


# --- Version pin (auditor recommendation 3.3) -------------------------------

def test_allowlist_content_and_version_are_pinned_together():
    # The content hash and the version are pinned as one pair. Changing
    # the set without updating this pin fails loudly; updating the pin
    # means consciously choosing a new version for the changed set.
    content = ",".join(sorted(DEMO_ASSET_ALLOWLIST))
    digest = hashlib.sha256(content.encode()).hexdigest()
    assert (ALLOWLIST_VERSION, digest) == (
        "2026-12-07-m05-v1",
        "123d30f3b4207bc763f213a0eb4fd549e1b0462052191bfb0537734607be2dcd",
    )

# --- M05-10: extended legacy recovery package ------------------------------
# The auditor's re-audit (2026-12-07) left M05-10 PARTIALLY CLOSED: the
# PEPE `reserved` scenario was proven, but six more legacy states were
# not. Every test below simulates a restart with fresh manager/store
# objects over the same state file, and asserts zero order writes
# (place_calls / write_calls) unless the case is explicitly about a
# permitted new order for a still-allowed asset.

class _ReconcileOrderClient(_FakeOrderClient):
    """Order client with configurable read responses; counts every write."""

    def __init__(self, *, order_rows=None, order_by_id_rows=None, pending=None):
        super().__init__()
        self.order_rows = list(order_rows or [])
        self.order_by_id_rows = order_by_id_rows
        self.pending = list(pending or [])

    def get_order(self, inst_id, client_order_id):
        return [dict(row) for row in self.order_rows]

    def get_order_by_id(self, inst_id, order_id):
        rows = (self.order_by_id_rows if self.order_by_id_rows is not None
                else self.order_rows)
        return [dict(row) for row in rows]

    def get_pending_orders(self, inst_type="SPOT"):
        return list(self.pending)


class _RecoveryProtectionClient:
    """Protection client for restart tests: read-only except a loud write trap."""

    def __init__(self, *, algo_rows=None, child_rows=None, fills=None):
        self.algo_rows = list(algo_rows or [])
        self.child_rows = {str(k): [dict(r) for r in v]
                           for k, v in (child_rows or {}).items()}
        self.fills = {str(k): [dict(f) for f in v]
                      for k, v in (fills or {}).items()}
        self.write_calls = []

    def get_algo_order(self, algo_client_order_id):
        return [dict(row) for row in self.algo_rows]

    def get_order_by_id(self, inst_id, order_id):
        return [dict(row) for row in self.child_rows.get(str(order_id), [])]

    def get_fills_history(self, instrument, order_id, limit=100, after=None):
        return [dict(f) for f in self.fills.get(str(order_id), [])]

    def place_spot_oco_exit(self, **kwargs):
        self.write_calls.append(kwargs)
        raise AssertionError("recovery path must never place an OCO")


def _fill(*, instrument, order_id, trade_id, side, size, price,
          fee="0", fee_ccy="USDT"):
    return {
        "instId": instrument, "ordId": str(order_id), "tradeId": str(trade_id),
        "side": side, "fillSz": size, "fillPx": price,
        "fee": fee, "feeCcy": fee_ccy, "fillTime": "1800000000000",
        "billId": str(trade_id), "instType": "SPOT",
        "subType": "1" if side == "buy" else "2",
        "tradeQuoteCcy": "USDT", "ts": "1800000000001",
    }


def _seed_legacy_pepe_entry(store, entry_id="NBLEGACYPEPE"):
    """Pre-allowlist filled PEPE position with a reserved OCO intent
    and NO child orders (the lock-retention seed for case 5)."""
    store.reserve_entry_intent(entry_id, "PEPE-USDT", 123, "buy")
    store.update_intent(entry_id, "submitting")
    store.update_intent(entry_id, "acknowledged", "10001")
    store.update_intent(entry_id, "filled", "10001")
    store.save_order_snapshot(entry_id, {
        "ordId": "10001", "state": "filled", "sz": "0.01",
        "accFillSz": "0.004", "avgPx": "0.01",
        "fee": "-0.01", "feeCcy": "USDT",
    })
    store.reserve_protection_intent(
        entry_client_order_id=entry_id, instrument="PEPE-USDT",
        algo_client_order_id="NBPLEGACYOCO", filled_size="0.004",
        take_profit="0.02", stop_loss="0.005",
    )
    return entry_id


def _insert_legacy_intent_null_version(db_path, client_order_id, instrument,
                                       status, exchange_order_id=None):
    """A row written before the allowlist migration: allowlist_version NULL."""
    with sqlite3.connect(db_path) as db:
        db.execute(
            "INSERT INTO intents(client_order_id,instrument,candle_ts,side,"
            "status,exchange_order_id) VALUES(?,?,?,?,?,?)",
            (client_order_id, instrument, 1, "buy", status, exchange_order_id),
        )


# --- Case 1: legacy intent `submitting` after the process died -------------

def test_restart_reconciles_legacy_submitting_without_resubmitting(tmp_path):
    db_path = str(tmp_path / "legacy-submitting.db")
    first = StateStore(db_path)
    entry_id = "NBSUBMITPEPE"
    first.reserve_entry_intent(entry_id, "PEPE-USDT", 123, "buy")
    first.update_intent(entry_id, "submitting")

    restarted = StateStore(db_path)
    client = _ReconcileOrderClient()
    manager = DemoOrderManager(client, restarted)

    # No order is found on the exchange: the intent stays blocked, and the
    # blocked intent keeps the single-position slot (fail-closed).
    outcome = manager.reconcile(entry_id)
    assert outcome["status"] == "submission_unknown"
    assert client.place_calls == 0
    assert restarted.get_position_lock()["owner_client_order_id"] == entry_id

    # A fresh client_order_id for the same forbidden asset is still refused.
    with pytest.raises(OrderManagerError, match="allowlist"):
        manager.submit_limit(
            inst_id="PEPE-USDT", side="buy", size="0.01", price="0.01",
            client_order_id="NBNEW2", candle_ts=200)
    assert client.place_calls == 0


def test_restart_reconciles_legacy_submitting_found_live_on_exchange(tmp_path):
    db_path = str(tmp_path / "legacy-submitting-live.db")
    first = StateStore(db_path)
    entry_id = "NBSUBMITPEPE"
    first.reserve_entry_intent(entry_id, "PEPE-USDT", 123, "buy")
    first.update_intent(entry_id, "submitting")

    restarted = StateStore(db_path)
    live = {"clOrdId": entry_id, "ordId": "10001", "state": "live",
            "sz": "0.01", "accFillSz": "0", "avgPx": "0.01",
            "fee": "0", "feeCcy": "USDT"}
    client = _ReconcileOrderClient(order_rows=[live])
    manager = DemoOrderManager(client, restarted)

    outcome = manager.reconcile(entry_id)
    assert outcome["status"] == "live"
    assert outcome["exchange_order_id"] == "10001"
    assert restarted.get_order_snapshot(entry_id)["exchange_state"] == "live"
    assert client.place_calls == 0


def test_restart_never_resubmits_same_client_order_id(tmp_path):
    # A client_order_id is never reused: submitting the same id again is a
    # duplicate error, not a second order — even for an allowed asset.
    db_path = str(tmp_path / "legacy-same-id.db")
    first = StateStore(db_path)
    entry_id = "NBSAMEID"
    first.reserve_entry_intent(entry_id, "BTC-USDT", 123, "buy")
    first.update_intent(entry_id, "submitting")

    restarted = StateStore(db_path)
    client = _FakeOrderClient()
    manager = DemoOrderManager(client, restarted)

    with pytest.raises(OrderManagerError, match="Duplicate or previously attempted"):
        manager.submit_limit(
            inst_id="BTC-USDT", side="buy", size="0.01", price="50000",
            client_order_id=entry_id, candle_ts=123)
    assert client.place_calls == 0
    assert restarted.get_intent(entry_id)["status"] == "submitting"


# --- Case 2: legacy intent `acknowledged`, exchange status unreconciled ----

def test_restart_reconciles_legacy_acknowledged_without_new_order(tmp_path):
    db_path = str(tmp_path / "legacy-ack.db")
    first = StateStore(db_path)
    entry_id = "NBACKPEPE"
    first.reserve_entry_intent(entry_id, "PEPE-USDT", 123, "buy")
    first.update_intent(entry_id, "submitting")
    first.update_intent(entry_id, "acknowledged", "10001")

    restarted = StateStore(db_path)
    live = {"clOrdId": entry_id, "ordId": "10001", "state": "live",
            "sz": "0.01", "accFillSz": "0", "avgPx": "0.01",
            "fee": "0", "feeCcy": "USDT"}
    client = _ReconcileOrderClient(order_by_id_rows=[live])
    manager = DemoOrderManager(client, restarted)

    outcome = manager.reconcile(entry_id)
    assert outcome["status"] == "live"
    assert outcome["exchange_order_id"] == "10001"
    assert restarted.get_order_snapshot(entry_id)["exchange_state"] == "live"
    assert client.place_calls == 0


def test_restart_legacy_acknowledged_missing_stays_blocked(tmp_path):
    db_path = str(tmp_path / "legacy-ack-missing.db")
    first = StateStore(db_path)
    entry_id = "NBACKPEPE"
    first.reserve_entry_intent(entry_id, "PEPE-USDT", 123, "buy")
    first.update_intent(entry_id, "submitting")
    first.update_intent(entry_id, "acknowledged", "10001")

    restarted = StateStore(db_path)
    client = _ReconcileOrderClient()
    manager = DemoOrderManager(client, restarted)

    outcome = manager.reconcile(entry_id)
    assert outcome["status"] == "submission_unknown"
    assert client.place_calls == 0


# --- Case 3: legacy protection intent `submission_unknown` -----------------

def test_restart_submission_unknown_oco_never_resubmits(tmp_path):
    db_path = str(tmp_path / "legacy-oco-unknown.db")
    first = StateStore(db_path)
    entry_id = _seed_legacy_pepe_position(first)
    first.update_protection_intent(entry_id, "submission_unknown")

    restarted = StateStore(db_path)
    client = _RecoveryProtectionClient(algo_rows=[])
    protection = DemoProtectionManager(client, restarted)

    result = protection.reconcile(entry_id)
    assert result["status"] == "submission_unknown"
    assert client.write_calls == []

    with pytest.raises(ProtectionManagerError, match="never resubmit"):
        protection.submit_reserved(entry_id)
    assert client.write_calls == []
    assert restarted.get_protection_intent(entry_id)["status"] == "submission_unknown"


def test_restart_submission_unknown_oco_recovers_when_found_live(tmp_path):
    db_path = str(tmp_path / "legacy-oco-unknown-live.db")
    first = StateStore(db_path)
    entry_id = _seed_legacy_pepe_position(first)
    first.update_protection_intent(entry_id, "submission_unknown")

    restarted = StateStore(db_path)
    client = _RecoveryProtectionClient(algo_rows=[
        {"algoClOrdId": "NBPLEGACYOCO", "algoId": "9993", "state": "live"}])
    protection = DemoProtectionManager(client, restarted)

    result = protection.reconcile(entry_id)
    assert result["status"] == "active"
    assert result["exchange_algo_id"] == "9993"
    assert client.write_calls == []


# --- Case 4: legacy partial OCO with child orders formed -------------------

def _partial_oco_client(*, algo_state, algo_id="9992"):
    return _RecoveryProtectionClient(
        algo_rows=[{"algoClOrdId": "NBPLEGACYOCO", "algoId": algo_id,
                    "state": algo_state, "ordIdList": ["20001"]}],
        child_rows={"20001": [{"ordId": "20001", "state": "filled",
                               "sz": "0.004", "accFillSz": "0.004",
                               "avgPx": "0.02", "fee": "0", "feeCcy": "USDT"}]},
        fills={
            "20001": [_fill(instrument="PEPE-USDT", order_id="20001",
                            trade_id="80001", side="sell", size="0.004",
                            price="0.02")],
            "10001": [_fill(instrument="PEPE-USDT", order_id="10001",
                            trade_id="70001", side="buy", size="0.004",
                            price="0.01", fee="-0.01")],
        },
    )


def _assert_partial_oco_reconciled(restarted, client, result, expected_status):
    assert result["status"] == expected_status
    assert result["position_lock_retained"] is True
    assert len(result["child_orders"]) == 1
    assert result["child_orders"][0]["state"] == "filled"
    assert result["child_orders"][0]["cumulative_fill_size"] == "0.004"
    assert result["accounting"]["accounting_complete"] is True
    assert client.write_calls == []
    assert restarted.get_position_lock()["owner_client_order_id"] == "NBLEGACYPEPE"


def test_restart_partially_failed_oco_reconciles_children_without_new_writes(tmp_path):
    db_path = str(tmp_path / "legacy-oco-partial-fail.db")
    first = StateStore(db_path)
    entry_id = _seed_legacy_pepe_position(first)
    first.update_protection_intent(entry_id, "partially_failed")

    restarted = StateStore(db_path)
    client = _partial_oco_client(algo_state="partially_failed")
    protection = DemoProtectionManager(client, restarted)

    result = protection.reconcile(entry_id)
    _assert_partial_oco_reconciled(restarted, client, result, "partially_failed")

    # Reconciling again is idempotent: no duplicate children, no writes.
    again = protection.reconcile(entry_id)
    assert again["status"] == "partially_failed"
    assert len(restarted.list_exit_child_orders(entry_id)) == 1
    assert client.write_calls == []


def test_restart_partially_effective_oco_reconciles_children_without_new_writes(tmp_path):
    db_path = str(tmp_path / "legacy-oco-partial-effective.db")
    first = StateStore(db_path)
    entry_id = _seed_legacy_pepe_position(first)
    first.update_protection_intent(entry_id, "triggered")

    restarted = StateStore(db_path)
    client = _partial_oco_client(algo_state="partially_effective")
    protection = DemoProtectionManager(client, restarted)

    result = protection.reconcile(entry_id)
    _assert_partial_oco_reconciled(restarted, client, result, "triggered")


def test_restart_oco_moves_laterally_between_triggered_and_partially_failed(tmp_path):
    # Local state says the OCO already triggered; fresh exchange evidence
    # says a leg failed. The lateral move must not block child reconciliation.
    db_path = str(tmp_path / "legacy-oco-triggered-to-failed.db")
    first = StateStore(db_path)
    entry_id = _seed_legacy_pepe_position(first)
    first.update_protection_intent(entry_id, "triggered")

    restarted = StateStore(db_path)
    client = _partial_oco_client(algo_state="partially_failed")
    protection = DemoProtectionManager(client, restarted)

    result = protection.reconcile(entry_id)
    _assert_partial_oco_reconciled(restarted, client, result, "partially_failed")


def test_restart_partially_failed_oco_never_regresses_to_triggered(tmp_path):
    # The opposite direction is deliberately BLOCKED: partially_failed is
    # terminal (pinned by test_partially_failed_protection_state_cannot_be_
    # resubmitted_or_regressed). Exchange evidence that contradicts a
    # terminal local state stays blocked for human resolution: no writes,
    # no downgrade, the lock stays held, and the child rows stay intact.
    db_path = str(tmp_path / "legacy-oco-failed-to-triggered.db")
    first = StateStore(db_path)
    entry_id = _seed_legacy_pepe_position(first)
    first.update_protection_intent(entry_id, "partially_failed")

    restarted = StateStore(db_path)
    client = _partial_oco_client(algo_state="partially_effective")
    protection = DemoProtectionManager(client, restarted)

    with pytest.raises(ValueError, match="terminal OCO state"):
        protection.reconcile(entry_id)
    assert client.write_calls == []
    assert restarted.get_protection_intent(entry_id)["status"] == "partially_failed"
    assert restarted.get_position_lock()["owner_client_order_id"] == entry_id
    children = restarted.list_exit_child_orders(entry_id)
    assert len(children) == 1
    assert children[0]["exchange_order_id"] == "20001"


def test_restart_submission_unknown_oco_partially_failed_reconciles_children(tmp_path):
    # The most realistic legacy partial case: the OCO placement outcome was
    # unknown, and on restart the exchange reports it partially failed with
    # a child order already formed. Children must be reconciled, no new write.
    db_path = str(tmp_path / "legacy-oco-unknown-partial.db")
    first = StateStore(db_path)
    entry_id = _seed_legacy_pepe_position(first)
    first.update_protection_intent(entry_id, "submission_unknown")

    restarted = StateStore(db_path)
    client = _partial_oco_client(algo_state="partially_failed")
    protection = DemoProtectionManager(client, restarted)

    result = protection.reconcile(entry_id)
    _assert_partial_oco_reconciled(restarted, client, result, "partially_failed")


# --- Case 5: legacy position lock is never released by reconciliation ------

@pytest.mark.parametrize("status,algo_state", [
    ("reserved", None),
    ("submitting", None),
    ("submission_unknown", None),
    ("active", "live"),
    ("triggered", "effective"),
    ("partially_failed", "partially_failed"),
])
def test_restart_position_lock_survives_protection_reconcile(tmp_path, status, algo_state):
    db_path = str(tmp_path / f"legacy-lock-{status}.db")
    first = StateStore(db_path)
    entry_id = _seed_legacy_pepe_entry(first)
    if status != "reserved":
        # "reserved" is the initial state; update_protection_intent has no
        # reserved target.
        first.update_protection_intent(entry_id, status)

    restarted = StateStore(db_path)
    algo_rows = [] if algo_state is None else [
        {"algoClOrdId": "NBPLEGACYOCO", "algoId": "9994", "state": algo_state,
         "ordIdList": []}]
    client = _RecoveryProtectionClient(algo_rows=algo_rows)
    protection = DemoProtectionManager(client, restarted)

    protection.reconcile(entry_id)
    assert client.write_calls == []
    lock = restarted.get_position_lock()
    assert lock is not None
    assert lock["owner_client_order_id"] == entry_id

    # The filled entry itself reconciles as a no-op; the lock is untouched.
    manager = DemoOrderManager(_FakeOrderClient(), restarted)
    assert manager.reconcile(entry_id)["status"] == "filled"
    assert restarted.get_position_lock()["owner_client_order_id"] == entry_id


def test_finalize_refuses_to_release_lock_while_exit_unresolved(tmp_path):
    db_path = str(tmp_path / "legacy-lock-finalize.db")
    first = StateStore(db_path)
    entry_id = _seed_legacy_pepe_entry(first)
    first.update_protection_intent(entry_id, "triggered")

    restarted = StateStore(db_path)
    client = _RecoveryProtectionClient(algo_rows=[
        {"algoClOrdId": "NBPLEGACYOCO", "algoId": "9994", "state": "effective",
         "ordIdList": []}])
    protection = DemoProtectionManager(client, restarted)
    result = protection.reconcile(entry_id)
    assert result["status"] == "triggered"

    outcome = protection.finalize_position_if_flat(
        entry_id, accounting={"accounting_complete": False,
                              "is_flat_by_fill_ledger": False})
    assert outcome["released"] is False
    assert restarted.get_position_lock()["owner_client_order_id"] == entry_id


# --- Case 6: legacy asset with NULL allowlist_version ----------------------

def test_legacy_allowed_asset_with_null_version_follows_current_allowlist(tmp_path):
    db_path = str(tmp_path / "legacy-null-btc.db")
    first = StateStore(db_path)
    _insert_legacy_intent_null_version(
        db_path, "NBOLDACK", "BTC-USDT", "acknowledged", "10001")
    assert first.get_intent("NBOLDACK")["allowlist_version"] is None

    restarted = StateStore(db_path)
    live = {"clOrdId": "NBOLDACK", "ordId": "10001", "state": "live",
            "sz": "0.01", "accFillSz": "0", "avgPx": "50000",
            "fee": "0", "feeCcy": "USDT"}
    client = _ReconcileOrderClient(order_by_id_rows=[live])
    manager = DemoOrderManager(client, restarted)

    outcome = manager.reconcile("NBOLDACK")
    assert outcome["status"] == "live"
    # Reconciliation never backfills a historical version: NULL stays "unknown".
    assert restarted.get_intent("NBOLDACK")["allowlist_version"] is None
    assert client.place_calls == 0

    # A new order for the still-allowed asset is judged by the CURRENT
    # allowlist, not by the legacy row's missing version.
    result = manager.submit_limit(
        inst_id="BTC-USDT", side="buy", size="0.01", price="50000",
        client_order_id="NBNEWBTC", candle_ts=200)
    assert result["status"] == "acknowledged"
    assert client.place_calls == 1
    assert restarted.get_intent("NBNEWBTC")["allowlist_version"] == ALLOWLIST_VERSION


def test_legacy_forbidden_asset_with_null_version_still_refused(tmp_path):
    db_path = str(tmp_path / "legacy-null-pepe.db")
    first = StateStore(db_path)
    _insert_legacy_intent_null_version(
        db_path, "NBOLDPEPE", "PEPE-USDT", "acknowledged", "10001")
    assert first.get_intent("NBOLDPEPE")["allowlist_version"] is None

    restarted = StateStore(db_path)
    client = _ReconcileOrderClient()
    manager = DemoOrderManager(client, restarted)

    # The missing version is not a permission: a new PEPE order is refused
    # by the current allowlist.
    with pytest.raises(OrderManagerError, match="allowlist"):
        manager.submit_limit(
            inst_id="PEPE-USDT", side="buy", size="0.01", price="0.01",
            client_order_id="NBNEWPEPE", candle_ts=200)
    assert client.place_calls == 0

    # Read-only reconciliation of the legacy intent still works and stays
    # blocked without any order write.
    outcome = manager.reconcile("NBOLDPEPE")
    assert outcome["status"] == "submission_unknown"
    assert restarted.get_intent("NBOLDPEPE")["allowlist_version"] is None
    assert client.place_calls == 0

# --- Case 7: triggered OCO reported `canceled` by the exchange ------------
# Verdict re-audit 2026-12-07 21.35 WIB left M05-10 PARTIALLY CLOSED on
# exactly this gap: local `triggered` + exchange `canceled` was rejected
# by the state machine, so reconcile raised before the child orders were
# ever reconciled and the position stayed locked pending manual resolution.
# Every test below simulates a restart with fresh manager/store objects
# over the same state file and asserts zero order writes.

def _canceled_oco_client(*, child_state="filled", child_fill="0.004",
                         ord_id_list=("20001",), algo_id="9992"):
    """Exchange reports the OCO canceled, with a child order already formed."""
    child_rows = {}
    fills = {}
    if ord_id_list:
        child_rows = {"20001": [{"ordId": "20001", "state": child_state,
                                 "sz": "0.004", "accFillSz": child_fill,
                                 "avgPx": "0.02", "fee": "0", "feeCcy": "USDT"}]}
        fills = {
            "20001": [_fill(instrument="PEPE-USDT", order_id="20001",
                            trade_id="80001", side="sell", size=child_fill,
                            price="0.02")],
            "10001": [_fill(instrument="PEPE-USDT", order_id="10001",
                            trade_id="70001", side="buy", size="0.004",
                            price="0.01", fee="-0.01")],
        }
    return _RecoveryProtectionClient(
        algo_rows=[{"algoClOrdId": "NBPLEGACYOCO", "algoId": algo_id,
                    "state": "canceled", "ordIdList": list(ord_id_list)}],
        child_rows=child_rows, fills=fills)


class _FlatAccountClient(_RecoveryProtectionClient):
    """Recovery client plus a flat account view for finalize tests."""

    def get_balance(self):
        return [{"details": [
            {"ccy": "PEPE", "availBal": "0", "frozenBal": "0", "liab": "0"},
            {"ccy": "USDT", "availBal": "100", "frozenBal": "0", "liab": "0"},
        ]}]

    def get_pending_orders(self, inst_type="SPOT"):
        return []

    def get_pending_algo_orders(self, kind):
        return []


def test_restart_triggered_oco_canceled_reconciles_filled_child_without_new_oco(tmp_path):
    # Requirement 1 + 2: local `triggered`, exchange says `canceled`, the
    # child sell is fully filled. The child must be reconciled (fill
    # evidence intact) with no new OCO and no other order write.
    db_path = str(tmp_path / "legacy-oco-triggered-canceled.db")
    first = StateStore(db_path)
    entry_id = _seed_legacy_pepe_position(first)
    first.update_protection_intent(entry_id, "triggered")

    restarted = StateStore(db_path)
    client = _canceled_oco_client()
    protection = DemoProtectionManager(client, restarted)

    result = protection.reconcile(entry_id)
    _assert_partial_oco_reconciled(restarted, client, result, "canceled")
    assert restarted.get_protection_intent(entry_id)["status"] == "canceled"

    # Fill evidence survives reconcile: both the entry buy and the child
    # sell executions are readable from the persisted ledger afterwards.
    ledger = restarted.list_fills("PEPE-USDT", ["20001", "10001"])
    assert {row["trade_id"] for row in ledger} == {"70001", "80001"}
    assert {row["fill_size"] for row in ledger} == {"0.004"}

    # Reconciling again is idempotent: a locally canceled OCO is terminal
    # and is returned without any further exchange write.
    again = protection.reconcile(entry_id)
    assert again["status"] == "canceled"
    assert len(restarted.list_exit_child_orders(entry_id)) == 1
    assert client.write_calls == []


def test_restart_triggered_oco_canceled_reconciles_partially_filled_child(tmp_path):
    # Requirement 1 + 2 with a partially filled child: the child is
    # reconciled to its real filled size, the accounting stays incomplete,
    # and no write is attempted.
    db_path = str(tmp_path / "legacy-oco-triggered-canceled-partial.db")
    first = StateStore(db_path)
    entry_id = _seed_legacy_pepe_position(first)
    first.update_protection_intent(entry_id, "triggered")

    restarted = StateStore(db_path)
    client = _canceled_oco_client(child_state="partially_filled",
                                  child_fill="0.002")
    protection = DemoProtectionManager(client, restarted)

    result = protection.reconcile(entry_id)
    assert result["status"] == "canceled"
    assert result["position_lock_retained"] is True
    assert len(result["child_orders"]) == 1
    assert result["child_orders"][0]["state"] == "partially_filled"
    assert result["child_orders"][0]["cumulative_fill_size"] == "0.002"
    # Buy 0.004 vs sell 0.002: the position is not flat, so the accounting
    # is explicitly incomplete — nothing may be finalized from it.
    assert result["accounting"]["accounting_complete"] is False
    assert result["accounting"]["is_flat_by_fill_ledger"] is False
    assert client.write_calls == []
    assert restarted.get_position_lock()["owner_client_order_id"] == entry_id

    # Requirement 3 (negative side): finalize refuses while the exit is
    # unresolved, and the lock stays held.
    outcome = protection.finalize_position_if_flat(entry_id, accounting=result["accounting"])
    assert outcome["released"] is False
    assert restarted.get_position_lock()["owner_client_order_id"] == entry_id


def test_restart_triggered_oco_canceled_without_children_keeps_lock(tmp_path):
    # A canceled OCO with no child orders at all: the status still reaches
    # its true terminal state, but there is nothing to reconcile and the
    # lock is retained — the position is unresolved, not flat.
    db_path = str(tmp_path / "legacy-oco-triggered-canceled-nochild.db")
    first = StateStore(db_path)
    entry_id = _seed_legacy_pepe_entry(first)
    first.update_protection_intent(entry_id, "triggered")

    restarted = StateStore(db_path)
    client = _canceled_oco_client(ord_id_list=())
    protection = DemoProtectionManager(client, restarted)

    result = protection.reconcile(entry_id)
    assert result["status"] == "canceled"
    assert result["position_lock_retained"] is True
    assert result["child_orders_reconciled"] is False
    assert client.write_calls == []
    assert restarted.get_protection_intent(entry_id)["status"] == "canceled"
    assert restarted.get_position_lock()["owner_client_order_id"] == entry_id

    outcome = protection.finalize_position_if_flat(
        entry_id, accounting={"accounting_complete": False,
                              "is_flat_by_fill_ledger": False})
    assert outcome["released"] is False
    assert restarted.get_position_lock()["owner_client_order_id"] == entry_id


def test_finalize_after_triggered_canceled_releases_lock_only_when_flat(tmp_path):
    # Requirement 3 (positive side): once the canceled OCO's filled child
    # proves the round trip flat AND a fresh account snapshot agrees, the
    # lock may be released. Before that point it is held (see the two
    # tests above); the release here is the evidence-gated exception.
    db_path = str(tmp_path / "legacy-oco-triggered-canceled-flat.db")
    first = StateStore(db_path)
    entry_id = _seed_legacy_pepe_position(first)
    first.update_protection_intent(entry_id, "triggered")

    restarted = StateStore(db_path)
    client = _FlatAccountClient(
        algo_rows=[{"algoClOrdId": "NBPLEGACYOCO", "algoId": "9992",
                    "state": "canceled", "ordIdList": ["20001"]}],
        child_rows={"20001": [{"ordId": "20001", "state": "filled",
                               "sz": "0.004", "accFillSz": "0.004",
                               "avgPx": "0.02", "fee": "0", "feeCcy": "USDT"}]},
        fills={
            "20001": [_fill(instrument="PEPE-USDT", order_id="20001",
                            trade_id="80001", side="sell", size="0.004",
                            price="0.02")],
            "10001": [_fill(instrument="PEPE-USDT", order_id="10001",
                            trade_id="70001", side="buy", size="0.004",
                            price="0.01", fee="-0.01")],
        },
    )
    protection = DemoProtectionManager(client, restarted)

    assert restarted.get_position_lock()["owner_client_order_id"] == entry_id
    result = protection.reconcile(entry_id)
    assert result["status"] == "canceled"
    assert result["accounting"]["accounting_complete"] is True
    assert result["accounting"]["is_flat_by_fill_ledger"] is True

    outcome = protection.finalize_position_if_flat(entry_id, accounting=result["accounting"])
    assert outcome["released"] is True
    assert outcome["reason"] == "verified_flat"
    assert restarted.get_position_lock() is None
    assert client.write_calls == []


def test_restart_triggered_oco_canceled_never_resubmits(tmp_path):
    # A canceled OCO is terminal: it can never be submitted again, even
    # though the local state reached `canceled` through reconciliation.
    db_path = str(tmp_path / "legacy-oco-triggered-canceled-noresubmit.db")
    first = StateStore(db_path)
    entry_id = _seed_legacy_pepe_position(first)
    first.update_protection_intent(entry_id, "triggered")

    restarted = StateStore(db_path)
    client = _canceled_oco_client()
    protection = DemoProtectionManager(client, restarted)

    assert protection.reconcile(entry_id)["status"] == "canceled"
    with pytest.raises(ProtectionManagerError, match="never resubmit"):
        protection.submit_reserved(entry_id)
    assert client.write_calls == []
    assert restarted.get_protection_intent(entry_id)["status"] == "canceled"


def test_restart_canceled_oco_never_regresses_to_triggered(tmp_path):
    # A locally canceled OCO is returned as-is, even when the exchange
    # reports it live again: terminal state is never downgraded.
    db_path = str(tmp_path / "legacy-oco-canceled-to-triggered.db")
    first = StateStore(db_path)
    entry_id = _seed_legacy_pepe_position(first)
    first.update_protection_intent(entry_id, "canceled")

    restarted = StateStore(db_path)
    client = _RecoveryProtectionClient(algo_rows=[
        {"algoClOrdId": "NBPLEGACYOCO", "algoId": "9992",
         "state": "effective", "ordIdList": ["20001"]}])
    protection = DemoProtectionManager(client, restarted)

    result = protection.reconcile(entry_id)
    assert result["status"] == "canceled"
    assert client.write_calls == []
    assert restarted.get_position_lock()["owner_client_order_id"] == entry_id
    assert len(restarted.list_exit_child_orders(entry_id)) == 1


def test_restart_triggered_oco_canceled_never_returns_to_active(tmp_path):
    # The opposite direction stays blocked: a triggered OCO cannot be
    # moved back to `active` on a stale live read — contradictory evidence
    # stays blocked for human resolution, with no writes and the lock held.
    db_path = str(tmp_path / "legacy-oco-triggered-to-active.db")
    first = StateStore(db_path)
    entry_id = _seed_legacy_pepe_position(first)
    first.update_protection_intent(entry_id, "triggered")

    restarted = StateStore(db_path)
    client = _RecoveryProtectionClient(algo_rows=[
        {"algoClOrdId": "NBPLEGACYOCO", "algoId": "9992", "state": "live"}])
    protection = DemoProtectionManager(client, restarted)

    with pytest.raises(ValueError, match="terminal OCO state"):
        protection.reconcile(entry_id)
    assert client.write_calls == []
    assert restarted.get_protection_intent(entry_id)["status"] == "triggered"
    assert restarted.get_position_lock()["owner_client_order_id"] == entry_id
    children = restarted.list_exit_child_orders(entry_id)
    assert len(children) == 1
    assert children[0]["exchange_order_id"] == "20001"


def test_restart_partially_failed_oco_canceled_stays_blocked(tmp_path):
    # Scope boundary, deliberately NOT changed by this package: a
    # `partially_failed` OCO still cannot move to `canceled`. Only the
    # auditor-named `triggered -> canceled` forward move is allowed;
    # whether `partially_failed -> canceled` should also be allowed is a
    # separate decision for the auditor, not smuggled in here.
    db_path = str(tmp_path / "legacy-oco-partialfail-to-canceled.db")
    first = StateStore(db_path)
    entry_id = _seed_legacy_pepe_position(first)
    first.update_protection_intent(entry_id, "partially_failed")

    restarted = StateStore(db_path)
    client = _canceled_oco_client()
    protection = DemoProtectionManager(client, restarted)

    with pytest.raises(ValueError, match="terminal OCO state"):
        protection.reconcile(entry_id)
    assert client.write_calls == []
    assert restarted.get_protection_intent(entry_id)["status"] == "partially_failed"
    assert restarted.get_position_lock()["owner_client_order_id"] == entry_id
    children = restarted.list_exit_child_orders(entry_id)
    assert len(children) == 1
    assert children[0]["exchange_order_id"] == "20001"
