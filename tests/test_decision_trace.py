"""M-01 decision trace: full per-symbol gate evidence and replay.

Covers the exact evidence that was missing after the 2026-12-06 cycle:
every prefilter candidate is recorded (not just the analysed ones), every
gate is recorded (not just the first failure), and the stored trace
replays deterministically from its own snapshot.
"""
from datetime import datetime, timezone

import pytest

from nebula.decision_trace import (
    DecisionTrace, replay_decisions, verify_metrics,
)
from nebula.runtime import ReadOnlyRuntime, RuntimePolicy, RuntimeErrorSafe
from nebula.state import StateStore
from nebula.strategy import ema, trend_signal, trend_signal_detail

# 2026-12-06 04:31:47 UTC: the forward-test cycle time. The XLM candle
# under dispute is 1796526000000 (03:00 UTC), 1h31m before this clock.
NOW = datetime.fromtimestamp(1796531507, tz=timezone.utc)
NOW_MS = 1796531507000
XLM_CANDLE_TS = 1796526000000

ALLOWLISTED_8 = ["BTC", "ETH", "SOL", "XRP", "ADA", "DOGE", "LTC", "NEAR"]


def _instrument(base, *, list_time="1600000000000", state="live",
                quote="USDT", inst_type="SPOT"):
    return {"instId": f"{base}-USDT", "instType": inst_type, "baseCcy": base,
            "quoteCcy": quote, "tickSz": "0.1", "lotSz": "0.001",
            "minSz": "0.001", "state": state, "listTime": list_time}


def _ticker(inst_id, *, volume, bid="99", ask="99.1", ts=None):
    return {"instId": inst_id, "bidPx": bid, "askPx": ask,
            "volCcy24h": str(volume), "bidSz": "100", "askSz": "100",
            "ts": str(ts if ts is not None else NOW_MS - 1000), "last": "99.05"}


def _candles(*, latest_ts=XLM_CANDLE_TS, count=80, closes=None):
    rows = []
    for i in range(count):
        ts = latest_ts - i * 3_600_000
        close = closes[i] if closes is not None else 100 + i * 0.01
        rows.append([str(ts), str(close), str(close * 1.01), str(close * 0.99),
                     str(close), "10", "1000", "1000", "1"])
    return rows


class UniverseClient:
    """156-instrument feed modelled on the 2026-12-06 cycle.

    Eight allowlisted high-volume assets, XLM with a low ticker volume
    (its prefilter rank falls below the top-30), and 147 non-allowlisted
    fillers — 30 of them above XLM's volume, the rest below it, so XLM's
    prefilter rank is 39.
    """

    def __init__(self):
        self.instruments = []
        self.tickers = []
        self.candle_calls = []
        volumes = {}
        for position, base in enumerate(ALLOWLISTED_8):
            volumes[base] = 500_000_000 - position * 50_000_000
        volumes["XLM"] = 7_367_422
        for i in range(147):
            base = f"F{i:03d}"
            volumes[base] = 60_000_000 - i * 400_000 if i < 30 else 7_000_000 - (i - 30) * 50_000
        for base, volume in volumes.items():
            self.instruments.append(_instrument(base))
            self.tickers.append(_ticker(f"{base}-USDT", volume=volume))

    def get_instruments(self):
        return self.instruments

    def get_tickers(self):
        return self.tickers

    def get_candles(self, inst_id, bar, limit):
        self.candle_calls.append(inst_id)
        return _candles()


def _runtime(tmp_path, client, *, source_sha="a26a70b700bce56860546fd56f796076023c4611"):
    state = StateStore(str(tmp_path / "trace.sqlite3"))
    policy = RuntimePolicy(bar="1H", candle_limit=100, max_symbols_to_analyze=30,
                           min_quote_volume=1_000_000, max_spread_pct=.25,
                           min_volatility_pct=.2, max_volatility_pct=5,
                           min_listing_age_days=30, min_data_points=51,
                           fast_ema=3, slow_ema=5)
    clock = lambda: NOW
    return ReadOnlyRuntime(client, state, policy=policy, clock=clock,
                           source_sha=source_sha), state


def _stored_trace(state, result):
    cycle_id = result["decision_trace"]["cycle_id"]
    stored = state.get_decision_trace(cycle_id)
    assert stored is not None
    return DecisionTrace.from_dict(stored)


def test_trace_records_all_156_prefilter_candidates_including_xlm_rank(tmp_path):
    runtime, state = _runtime(tmp_path, UniverseClient())
    result = runtime.run_once()

    assert result["prefilter_count"] == 156
    assert result["universe_count"] == 9  # 8 allowlisted + XLM
    assert result["eligible_count"] == 9
    trace = _stored_trace(state, result)
    assert trace.source_sha.startswith("a26a70b7")
    assert trace.config["max_symbols_to_analyze"] == 30
    assert trace.config["min_quote_volume"] == 1_000_000
    assert len(trace.symbols) == 156

    xlm = trace.symbol("XLM-USDT")
    assert xlm is not None
    # XLM is allowlisted in the current code, so it is analysed and
    # eligible — but the trace still records the evidence that answers
    # the 2026-12-06 question: over the full prefilter universe its
    # ticker-volume rank is 39, below the top-30 cut.
    rank_gate = xlm.gate("volume_rank_prefilter")
    assert rank_gate is not None
    assert rank_gate.value == 39
    assert rank_gate.threshold == 30
    assert "exceeds top-30" in rank_gate.reason
    assert xlm.decision == "eligible"

    # Every non-allowlisted filler is recorded as blocked at prefilter,
    # with the allowlist reason — none of them is silently absent.
    fillers = [s for s in trace.symbols if s.instrument.startswith("F")]
    assert len(fillers) == 147
    assert all(s.stage == "prefilter" and s.decision == "blocked" for s in fillers)
    assert all(
        s.gate("allowlist") is not None and s.gate("allowlist").passed is False
        for s in fillers
    )
    # The eight overlap assets are eligible and show all their gates.
    for base in ALLOWLISTED_8:
        symbol = trace.symbol(f"{base}-USDT")
        assert symbol.decision == "eligible"
        assert symbol.stage == "ranked"
        for gate in ("quote_volume", "spread", "volatility", "listing_age",
                     "data_points", "ema_signal"):
            assert symbol.gate(gate) is not None, base


def test_trace_records_all_failed_gates_not_just_the_first(tmp_path):
    # One allowlisted symbol failing spread AND volatility AND listing
    # age at the same time.
    client = UniverseClient()
    client.instruments = [_instrument("BTC", list_time=str(NOW_MS - 5 * 86_400_000))]
    client.tickers = [_ticker("BTC-USDT", volume=5_000_000, bid="90", ask="110")]
    swing = [100.0 if i % 2 == 0 else 200.0 for i in range(80)]
    client.get_candles = lambda inst_id, bar, limit: _candles(closes=swing)

    runtime, state = _runtime(tmp_path, client)
    result = runtime.run_once()
    assert result["eligible_count"] == 0
    trace = _stored_trace(state, result)
    btc = trace.symbol("BTC-USDT")
    assert btc is not None
    assert btc.decision == "blocked"
    assert btc.stage == "analysis"
    failed = {g.gate for g in btc.gates if g.passed is False}
    assert {"spread", "volatility", "listing_age"} <= failed
    assert btc.gate("spread").value == pytest.approx(20.0)
    assert btc.gate("volatility").value > 5.0
    assert btc.gate("listing_age").value == 5
    assert len(btc.reasons) == 3


def test_replay_and_metric_verification_are_clean_and_catch_tampering(tmp_path):
    runtime, state = _runtime(tmp_path, UniverseClient())
    result = runtime.run_once()
    trace = _stored_trace(state, result)

    replay = replay_decisions(trace)
    assert replay["mismatches"] == []
    assert replay["checked"] == 156
    verification = verify_metrics(trace)
    assert verification["mismatches"] == []
    assert verification["checked"] > 0

    # Flipping a stored decision is caught by replay.
    tampered = DecisionTrace.from_dict(trace.to_dict())
    tampered.symbol("BTC-USDT").decision = "blocked"
    assert replay_decisions(tampered)["mismatches"]
    # Flipping a stored metric value is caught by verification.
    from dataclasses import replace as _replace

    tampered = DecisionTrace.from_dict(trace.to_dict())
    btc = tampered.symbol("BTC-USDT")
    btc.gates = [
        _replace(g, value=1.0) if g.gate == "quote_volume" else g for g in btc.gates
    ]
    assert verify_metrics(tampered)["mismatches"]


def test_xlm_decision_replays_from_the_stored_snapshot(tmp_path):
    runtime, state = _runtime(tmp_path, UniverseClient())
    result = runtime.run_once()
    trace = _stored_trace(state, result)

    xlm = trace.symbol("XLM-USDT")
    # The stored snapshot alone answers the historical question: XLM's
    # ticker volume and prefilter rank are in the trace, and replaying
    # the gates from those stored values reproduces the recorded
    # decision with no mismatch.
    assert xlm.gate("quote_volume").value == 7_367_422
    assert xlm.gate("volume_rank_prefilter").value == 39
    assert replay_decisions(trace)["mismatches"] == []
    # The EMA behind XLM's signal replays from the stored candles.
    assert verify_metrics(trace)["mismatches"] == []


def test_applied_top30_analysis_cut_is_recorded_per_symbol(tmp_path):
    # Nine allowlisted candidates but max_symbols_to_analyze=5: the four
    # beyond the cut must be recorded as blocked by volume_rank_analysis
    # with their candidate rank — not silently absent.
    state = StateStore(str(tmp_path / "cut.sqlite3"))
    policy = RuntimePolicy(bar="1H", candle_limit=100, max_symbols_to_analyze=5,
                           min_quote_volume=1_000_000, max_spread_pct=.25,
                           min_volatility_pct=.2, max_volatility_pct=5,
                           min_listing_age_days=30, min_data_points=51,
                           fast_ema=3, slow_ema=5)
    runtime = ReadOnlyRuntime(UniverseClient(), state, policy=policy,
                              clock=lambda: NOW, source_sha="test-cut")
    result = runtime.run_once()
    assert result["eligible_count"] == 5
    trace = _stored_trace(state, result)
    for base, rank in (("DOGE", 6), ("LTC", 7), ("NEAR", 8), ("XLM", 9)):
        symbol = trace.symbol(f"{base}-USDT")
        assert symbol is not None
        assert symbol.stage == "universe"
        assert symbol.decision == "blocked"
        gate = symbol.gate("volume_rank_analysis")
        assert gate is not None and gate.passed is False
        assert gate.value == rank and gate.threshold == 5
    assert replay_decisions(trace)["mismatches"] == []


def test_trace_is_deterministic_for_identical_inputs(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    first_runtime, first_state = _runtime(tmp_path / "a", UniverseClient())
    first = first_runtime.run_once()
    second_runtime, second_state = _runtime(tmp_path / "b", UniverseClient())
    second = second_runtime.run_once()
    first_trace = _stored_trace(first_state, first)
    second_trace = _stored_trace(second_state, second)
    assert [s.to_dict() for s in first_trace.symbols] == [
        s.to_dict() for s in second_trace.symbols
    ]


def test_legacy_state_without_traces_reads_as_not_recorded(tmp_path):
    state = StateStore(str(tmp_path / "legacy.sqlite3"))
    state.record_event("runtime_cycle_completed", None, {"bar": "1H"})
    assert state.get_decision_trace("no-such-cycle") is None
    assert state.list_decision_traces() == []
    # The same database, opened again after the trace tables are dropped
    # (simulating a pre-trace database), still opens and keeps its data.
    import sqlite3

    raw = sqlite3.connect(str(tmp_path / "legacy.sqlite3"))
    raw.execute("DROP TABLE decision_traces")
    raw.execute("DROP TABLE decision_trace_symbols")
    raw.commit()
    raw.close()
    reopened = StateStore(str(tmp_path / "legacy.sqlite3"))
    assert reopened.get_decision_trace("no-such-cycle") is None
    assert reopened.list_decision_traces() == []
    assert any(e["event_type"] == "runtime_cycle_completed"
               for e in reopened.list_events())


def test_trace_round_trip_and_listing(tmp_path):
    runtime, state = _runtime(tmp_path, UniverseClient())
    result = runtime.run_once()
    stored = state.get_decision_trace(result["decision_trace"]["cycle_id"])
    assert stored is not None
    assert stored["source_sha"].startswith("a26a70b7")
    assert stored["config"]["max_symbols_to_analyze"] == 30
    assert len(stored["symbols"]) == 156
    listed = state.list_decision_traces()
    assert len(listed) == 1
    assert listed[0]["cycle_id"] == result["decision_trace"]["cycle_id"]


def test_trace_persistence_failure_aborts_the_cycle(monkeypatch, tmp_path):
    runtime, state = _runtime(tmp_path, UniverseClient())

    def _boom(trace):
        raise RuntimeError("disk full")

    monkeypatch.setattr(state, "store_decision_trace", _boom)
    with pytest.raises(RuntimeErrorSafe):
        runtime.run_once()
    assert not any(e["event_type"] == "runtime_cycle_completed"
                   for e in state.list_events())


def test_signal_detail_matches_trend_signal_and_exposes_ema_values():
    closes = [100 + i * 0.5 for i in range(80)]
    candles = _candles(closes=closes)
    detail = trend_signal_detail(candles, 3, 5)
    signal = trend_signal(candles, 3, 5)
    assert (detail.action, detail.reason, detail.candle_ts) == (
        signal.action, signal.reason, signal.candle_ts)
    fast, slow = ema(closes[::-1], 3), ema(closes[::-1], 5)
    assert detail.ema_fast_last == pytest.approx(fast[-1])
    assert detail.ema_slow_last == pytest.approx(slow[-1])
    assert detail.ema_fast_prev == pytest.approx(fast[-2])
    assert detail.closed_count == 80

    short = _candles(count=4)
    detail = trend_signal_detail(short, 3, 5)
    assert detail.action == "hold"
    assert detail.reason == "insufficient_closed_candles"
    assert detail.ema_fast_last is None
