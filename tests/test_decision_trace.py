"""M-01 decision trace: full per-symbol gate evidence and replay.

Covers the exact evidence that was missing after the 2026-12-06 cycle:
every prefilter candidate is recorded (not just the analysed ones), every
gate is recorded (not just the first failure), and the stored trace
replays deterministically from its own snapshot.
"""
from datetime import datetime, timezone

from dataclasses import replace as _replace

import pytest

from nebula.decision_trace import (
    DecisionTrace, build_feed_completeness, build_snapshot_manifest,
    candles_sha256, check_feed_completeness, check_gate_completeness,
    check_snapshot_manifest, classify_feed_relations, compare_decisions,
    cycle_completion_status, is_valid_source_sha,
    MAX_FEED_RECEIPT_SPREAD_MS, replay_decisions,
    replay_pipeline, verify_metrics, verify_trace_integrity,
    _snapshot_hash, _unparseable_rows,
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


def test_retry_after_trace_store_failure_is_a_new_cycle(monkeypatch, tmp_path):
    """P2: a retry after a trace-store failure must not look like the
    first cycle completed. The failed attempt leaves no trace and no
    completion event; the retry is a fresh cycle with its own
    cycle_id, and its completion event points at the retry's trace.
    """
    runtime, state = _runtime(tmp_path, UniverseClient())
    real_store = state.store_decision_trace
    attempts = {"n": 0}

    def _fail_once(trace):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise RuntimeError("disk full")
        return real_store(trace)

    monkeypatch.setattr(state, "store_decision_trace", _fail_once)
    with pytest.raises(RuntimeErrorSafe):
        runtime.run_once()
    # The first attempt is invisible as a completed cycle.
    assert state.list_decision_traces() == []
    assert not any(e["event_type"] == "runtime_cycle_completed"
                   for e in state.list_events())

    result = runtime.run_once()
    assert attempts["n"] == 2
    trace = _stored_trace(state, result)
    assert trace is not None
    events = [e for e in state.list_events()
              if e["event_type"] == "runtime_cycle_completed"]
    assert len(events) == 1
    assert (events[0]["details"]["decision_trace_cycle_id"]
            == trace.cycle_id)
    assert len(state.list_decision_traces()) == 1
    assert verify_trace_integrity(trace)["status"] == "REPRODUCIBLE"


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


# ---------------------------------------------------------------------------
# F-01–F-06: pipeline replay, candle SHA, EMA recompute, required gates,
# source-SHA validity, cycle completion — audit-remediation package.
# ---------------------------------------------------------------------------

SOURCE_SHA = "a26a70b700bce56860546fd56f796076023c4611"


def _fresh_trace(tmp_path, client=None, **runtime_kwargs):
    runtime, state = _runtime(tmp_path, client or UniverseClient(),
                              **runtime_kwargs)
    result = runtime.run_once()
    return _stored_trace(state, result), state, result


def _verdict_kinds(verdict):
    return {m.get("kind") for m in verdict["mismatches"]}


def test_verify_trace_integrity_reproducible_on_fresh_cycle(tmp_path):
    trace, _, _ = _fresh_trace(tmp_path)
    verdict = verify_trace_integrity(trace, expected_source_sha=SOURCE_SHA)
    assert verdict["status"] == "REPRODUCIBLE"
    assert verdict["mismatches"] == []
    assert verdict["checked"]["symbols"] == 156
    assert verdict["checked"]["replay_symbols"] == 156


def test_replay_pipeline_matches_fresh_cycle_directly(tmp_path):
    trace, _, _ = _fresh_trace(tmp_path)
    replayed = replay_pipeline(
        instruments=trace.raw_instruments, tickers=trace.raw_tickers,
        candles=trace.raw_candles, policy=trace.config,
        now_ms=trace.now_ms, source_sha=trace.source_sha)
    assert replayed["not_reproducible"] == []
    assert replayed["trace"] is not None
    comparison = compare_decisions(trace, replayed["trace"])
    assert comparison["mismatches"] == []
    assert comparison["checked"] == 156


def test_verify_trace_integrity_on_stored_round_trip(tmp_path):
    trace, state, result = _fresh_trace(tmp_path)
    stored = state.get_decision_trace(result["decision_trace"]["cycle_id"])
    assert stored is not None
    # The DB round-trip keeps the raw feed and the evidence status.
    assert len(stored["raw_instruments"]) == 156
    assert len(stored["raw_tickers"]) == 156
    assert stored["evidence_status"] == "evidence"
    assert verify_trace_integrity(stored)["status"] == "REPRODUCIBLE"


def test_replay_catches_flipped_decision(tmp_path):
    trace, _, _ = _fresh_trace(tmp_path)
    tampered = DecisionTrace.from_dict(trace.to_dict())
    tampered.symbol("BTC-USDT").decision = "blocked"
    verdict = verify_trace_integrity(tampered)
    assert verdict["status"] == "NOT_REPRODUCIBLE"
    assert "decision_mismatch" in _verdict_kinds(verdict)


def test_replay_catches_tampered_gate_value(tmp_path):
    trace, _, _ = _fresh_trace(tmp_path)
    tampered = DecisionTrace.from_dict(trace.to_dict())
    btc = tampered.symbol("BTC-USDT")
    btc.gates = [
        _replace(g, value=1.0) if g.gate == "quote_volume" else g
        for g in btc.gates
    ]
    verdict = verify_trace_integrity(tampered)
    assert verdict["status"] == "NOT_REPRODUCIBLE"
    assert "metric_mismatch" in _verdict_kinds(verdict)
    assert "gate_mismatch" in _verdict_kinds(verdict)


def test_replay_catches_tampered_config(tmp_path):
    # The replay runs the tampered config, so the tamper is caught by
    # the decisions it changes (cut at 5 instead of 30), not by a
    # config_mismatch kind. A config change that alters NO decision is
    # a different claim: it is caught by the config-provenance split
    # (R-03, tested below), not by the decision replay — the two
    # statuses must not be confused.
    trace, _, _ = _fresh_trace(tmp_path)
    tampered = DecisionTrace.from_dict(trace.to_dict())
    tampered.config["max_symbols_to_analyze"] = 5
    verdict = verify_trace_integrity(tampered)
    assert verdict["status"] == "NOT_REPRODUCIBLE"
    assert "decision_mismatch" in _verdict_kinds(verdict)
    assert "stage_mismatch" in _verdict_kinds(verdict)


def test_ema_action_flip_is_caught_with_ema_values_untouched(tmp_path):
    # F-03: flipping the action (hold -> buy) while leaving all four
    # EMA values untouched must be caught — the action is part of the
    # recomputed comparison, not taken on trust.
    trace, _, _ = _fresh_trace(tmp_path)
    tampered = DecisionTrace.from_dict(trace.to_dict())
    btc = tampered.symbol("BTC-USDT")
    ema_gate = btc.gate("ema_signal")
    assert ema_gate is not None and isinstance(ema_gate.value, dict)
    stored_action = ema_gate.value["action"]
    flipped = "buy" if stored_action != "buy" else "hold"
    new_value = dict(ema_gate.value)
    new_value["action"] = flipped
    btc.gates = [
        _replace(g, value=new_value) if g.gate == "ema_signal" else g
        for g in btc.gates
    ]
    verdict = verify_trace_integrity(tampered)
    assert verdict["status"] == "NOT_REPRODUCIBLE"
    assert any(m.get("gate") == "ema_signal.action"
               for m in verdict["mismatches"])


def test_ema_value_and_candle_ts_tampering_are_caught(tmp_path):
    trace, _, _ = _fresh_trace(tmp_path)
    tampered = DecisionTrace.from_dict(trace.to_dict())
    btc = tampered.symbol("BTC-USDT")
    new_value = dict(btc.gate("ema_signal").value)
    new_value["fast_last"] = new_value["fast_last"] + 1.0
    btc.gates = [
        _replace(g, value=new_value) if g.gate == "ema_signal" else g
        for g in btc.gates
    ]
    verdict = verify_trace_integrity(tampered)
    assert verdict["status"] == "NOT_REPRODUCIBLE"
    assert any(m.get("gate") == "ema_signal.fast_last"
               for m in verdict["mismatches"])

    tampered = DecisionTrace.from_dict(trace.to_dict())
    btc = tampered.symbol("BTC-USDT")
    new_value = dict(btc.gate("ema_signal").value)
    new_value["candle_ts"] = new_value["candle_ts"] + 3_600_000
    btc.gates = [
        _replace(g, value=new_value) if g.gate == "ema_signal" else g
        for g in btc.gates
    ]
    verdict = verify_trace_integrity(tampered)
    assert verdict["status"] == "NOT_REPRODUCIBLE"
    assert any(m.get("gate") == "ema_signal.candle_ts"
               for m in verdict["mismatches"])


def test_candle_sha_tampering_is_caught(tmp_path):
    # F-02: changing one stored close without updating the hash must
    # be caught by the hash check itself.
    trace, _, _ = _fresh_trace(tmp_path)
    tampered = DecisionTrace.from_dict(trace.to_dict())
    btc = tampered.symbol("BTC-USDT")
    assert btc.candles
    btc.candles = [list(row) for row in btc.candles]
    btc.candles[0][4] = "999.0"
    verdict = verify_trace_integrity(tampered)
    assert verdict["status"] == "NOT_REPRODUCIBLE"
    assert any(m.get("gate") == "candles_sha256"
               for m in verdict["mismatches"])


def test_candle_snapshot_missing_or_empty_is_caught(tmp_path):
    trace, _, _ = _fresh_trace(tmp_path)
    # Hash recorded but candles gone: the snapshot is unavailable.
    tampered = DecisionTrace.from_dict(trace.to_dict())
    btc = tampered.symbol("BTC-USDT")
    btc.candles = None
    verdict = verify_trace_integrity(tampered)
    assert verdict["status"] == "NOT_REPRODUCIBLE"
    assert any(m.get("gate") == "candles_sha256"
               for m in verdict["mismatches"])
    assert any(m.get("kind") == "replay_incomplete"
               for m in verdict["mismatches"])

    # Empty snapshot with a hash: also a mismatch, never a pass.
    tampered = DecisionTrace.from_dict(trace.to_dict())
    btc = tampered.symbol("BTC-USDT")
    btc.candles = []
    verdict = verify_trace_integrity(tampered)
    assert verdict["status"] == "NOT_REPRODUCIBLE"
    assert any(m.get("gate") == "candles_sha256"
               for m in verdict["mismatches"])


def test_missing_raw_snapshot_is_not_reproducible(tmp_path):
    # F-01: a trace with symbols but no stored raw feed cannot be
    # replayed — the result must be NOT_REPRODUCIBLE, not a clean PASS.
    trace, _, _ = _fresh_trace(tmp_path)
    tampered = DecisionTrace.from_dict(trace.to_dict())
    tampered.raw_instruments = []
    tampered.raw_tickers = []
    verdict = verify_trace_integrity(tampered)
    assert verdict["status"] == "NOT_REPRODUCIBLE"
    assert "raw_snapshot_missing" in _verdict_kinds(verdict)


def test_missing_required_gate_fails_integrity(tmp_path):
    # F-04: dropping a required gate (here: spread) must fail the
    # integrity check, not replay clean.
    trace, _, _ = _fresh_trace(tmp_path)
    tampered = DecisionTrace.from_dict(trace.to_dict())
    btc = tampered.symbol("BTC-USDT")
    btc.gates = [g for g in btc.gates if g.gate != "spread"]
    verdict = verify_trace_integrity(tampered)
    assert verdict["status"] == "NOT_REPRODUCIBLE"
    assert any(m.get("kind") == "missing_required_gate"
               and m.get("gate") == "spread" for m in verdict["mismatches"])
    assert "extra_gate" in _verdict_kinds(verdict)


def test_missing_top30_cut_gate_fails_integrity(tmp_path):
    # F-04: a symbol cut by the top-N must carry volume_rank_analysis.
    state = StateStore(str(tmp_path / "cut.sqlite3"))
    policy = RuntimePolicy(bar="1H", candle_limit=100, max_symbols_to_analyze=5,
                           min_quote_volume=1_000_000, max_spread_pct=.25,
                           min_volatility_pct=.2, max_volatility_pct=5,
                           min_listing_age_days=30, min_data_points=51,
                           fast_ema=3, slow_ema=5)
    runtime = ReadOnlyRuntime(UniverseClient(), state, policy=policy,
                              clock=lambda: NOW, source_sha=SOURCE_SHA)
    result = runtime.run_once()
    trace = _stored_trace(state, result)
    assert verify_trace_integrity(trace)["status"] == "REPRODUCIBLE"
    tampered = DecisionTrace.from_dict(trace.to_dict())
    doge = tampered.symbol("DOGE-USDT")
    assert doge.stage == "universe"
    doge.gates = [g for g in doge.gates if g.gate != "volume_rank_analysis"]
    verdict = verify_trace_integrity(tampered)
    assert verdict["status"] == "NOT_REPRODUCIBLE"
    assert any(m.get("kind") == "missing_required_gate"
               and m.get("gate") == "volume_rank_analysis"
               for m in verdict["mismatches"])


def test_unrun_gates_are_not_read_as_passed(tmp_path):
    # F-04/F-09: a prefilter-blocked filler has no analysis gates —
    # that is "not evaluated", not a failure and not a pass. The
    # integrity check stays clean, and a failed gate stays recorded
    # as failed (never silently dropped).
    trace, _, _ = _fresh_trace(tmp_path)
    filler = next(s for s in trace.symbols if s.instrument.startswith("F"))
    assert filler.stage == "prefilter"
    assert filler.gate("data_points") is None
    assert filler.gate("ema_signal") is None
    assert verify_trace_integrity(trace)["status"] == "REPRODUCIBLE"
    completeness = check_gate_completeness(trace)
    assert completeness == []


def test_ranking_gates_on_analysis_stage_are_not_unexpected(tmp_path):
    # 2026-12-08 controlled cycle: rank_candidates evaluates
    # duplicate_candidate/candidate_well_formed/volatility for every
    # enriched candidate; one that fails ranking stays at stage
    # "analysis" carrying all three. That is complete evidence, not
    # an unexpected gate. A partial set is a dropped gate.
    trace, _, _ = _fresh_trace(tmp_path)
    ranked = next(s for s in trace.symbols if s.stage == "ranked")
    demoted = _replace(ranked, stage="analysis", gates=[
        g for g in ranked.gates
        if g.gate not in ("ema_signal", "bollinger_adx_signal",
                          "signal_computed", "equity_cap")])
    assert {g.gate for g in demoted.gates} >= {
        "duplicate_candidate", "candidate_well_formed", "volatility"}
    whole = _replace(trace, symbols=[
        demoted if s.instrument == demoted.instrument else s
        for s in trace.symbols])
    assert check_gate_completeness(whole) == []

    partial = _replace(demoted, gates=[
        g for g in demoted.gates if g.gate != "volatility"])
    broken = _replace(trace, symbols=[
        partial if s.instrument == partial.instrument else s
        for s in trace.symbols])
    mismatches = check_gate_completeness(broken)
    assert any(m.get("kind") == "missing_required_gate"
               and m.get("gate") == "volatility"
               for m in mismatches)


def test_source_sha_validation_and_evidence_marking(tmp_path):
    # F-06: only a full 40-hex commit SHA counts as evidence.
    assert is_valid_source_sha(SOURCE_SHA) is True
    assert is_valid_source_sha("unknown") is False
    assert is_valid_source_sha("a26a70b7") is False
    assert is_valid_source_sha("A26A70B700BCE56860546FD56F796076023C4611") is False
    assert is_valid_source_sha(None) is False
    assert is_valid_source_sha(123) is False

    # A runtime run without a valid SHA stores the trace marked
    # not-evidence; the integrity check refuses it as proof.
    runtime, state = _runtime(tmp_path, UniverseClient(),
                              source_sha="test-cut")
    result = runtime.run_once()
    trace = _stored_trace(state, result)
    assert trace.evidence_status == "not_evidence:invalid_source_sha"
    verdict = verify_trace_integrity(trace)
    assert verdict["status"] == "NOT_REPRODUCIBLE"
    assert "source_sha_invalid" in _verdict_kinds(verdict)
    status = cycle_completion_status(
        state, result["decision_trace"]["cycle_id"])
    assert status["evidence_valid"] is False
    assert status["complete"] is False

    # A well-formed SHA that is not the expected commit is caught
    # only when the expected commit is supplied — without it, the SHA
    # is checked against itself (documented limit of F-06).
    trace, _, _ = _fresh_trace(tmp_path)
    verdict = verify_trace_integrity(trace, expected_source_sha="0" * 40)
    assert verdict["status"] == "NOT_REPRODUCIBLE"
    assert "source_sha_mismatch" in _verdict_kinds(verdict)


def test_cycle_completion_status_agrees_on_all_readers(tmp_path, monkeypatch):
    # Success path: result, event, and trace all agree the cycle is
    # complete — and its decisions reproduce. PR #34 round 2: the
    # status now also carries the feed claim next to reproducibility,
    # so REPRODUCIBLE is never displayed on its own as a pass. Here
    # no expected feed was captured, so the feed reads UNBOUND and
    # the cycle is NOT evidence-grade — the old comment claiming
    # evidence-grade here was exactly the over-reading this fixes.
    (tmp_path / "a").mkdir()
    runtime, state = _runtime(tmp_path / "a", UniverseClient())
    result = runtime.run_once()
    cycle_id = result["decision_trace"]["cycle_id"]
    assert result["decision_trace"]["evidence_status"] == "evidence"
    assert cycle_completion_status(state, cycle_id) == {
        "cycle_id": cycle_id, "trace_recorded": True,
        "trace_corrupt": False, "event_recorded": True,
        "evidence_valid": True, "complete": True,
        # P1-D: a cycle whose trace replays clean is both complete
        # and reproducible — the two claims are reported separately.
        "reproducible": True, "reproducibility_status": "REPRODUCIBLE",
        # PR #34 round 2: feed status travels with reproducibility.
        "feed_status": "FEED_COMPLETE_UNBOUND", "evidence_grade": False,
    }

    # Store failure: run_once raises, so there is no result to misread;
    # no trace and no completion event exist either.
    (tmp_path / "b").mkdir()
    runtime2, state2 = _runtime(tmp_path / "b", UniverseClient())

    def _boom(trace):
        raise RuntimeError("disk full")

    monkeypatch.setattr(state2, "store_decision_trace", _boom)
    with pytest.raises(RuntimeErrorSafe):
        runtime2.run_once()
    assert state2.list_decision_traces() == []
    assert not any(e["event_type"] == "runtime_cycle_completed"
                   for e in state2.list_events())
    assert cycle_completion_status(state2, "any-cycle")["complete"] is False

    # Legacy event without a trace: incomplete, not a success.
    # PR #35: a missing trace reads FEED_COMPLETE_TRACE_MISSING —
    # UNBOUND is reserved for a stored trace with an unbound feed.
    (tmp_path / "c").mkdir()
    state3 = StateStore(str(tmp_path / "c" / "legacy.sqlite3"))
    state3.record_event("runtime_cycle_completed", None, {
        "decision_trace_cycle_id": "legacy-cycle", "bar": "1H"})
    status3 = cycle_completion_status(state3, "legacy-cycle")
    assert status3 == {
        "cycle_id": "legacy-cycle", "trace_recorded": False,
        "trace_corrupt": False, "event_recorded": True,
        "evidence_valid": False, "complete": False,
        "reproducible": False, "reproducibility_status": "trace_missing",
        "feed_status": "FEED_COMPLETE_TRACE_MISSING",
        "evidence_grade": False,
    }

    # Trace without its event: incomplete, not a success.
    (tmp_path / "d").mkdir()
    runtime4, state4 = _runtime(tmp_path / "d", UniverseClient())
    result4 = runtime4.run_once()
    cycle4 = result4["decision_trace"]["cycle_id"]
    import sqlite3

    raw = sqlite3.connect(str(tmp_path / "d" / "trace.sqlite3"))
    raw.execute("DELETE FROM audit_events "
                "WHERE event_type='runtime_cycle_completed'")
    raw.commit()
    raw.close()
    status4 = cycle_completion_status(state4, cycle4)
    assert status4["trace_recorded"] is True
    assert status4["event_recorded"] is False
    assert status4["complete"] is False


def test_cycle_completion_status_trace_missing_label(tmp_path, monkeypatch):
    # PR #35: a cycle with no stored trace at all reads
    # FEED_COMPLETE_TRACE_MISSING, never UNBOUND — UNBOUND is
    # reserved for a stored trace whose feed is not bound to an
    # expected feed. Both states are non-evidence-grade, but they
    # must not be confused in the report.
    (tmp_path / "a").mkdir()
    state = StateStore(str(tmp_path / "a" / "empty.sqlite3"))
    status = cycle_completion_status(state, "never-ran")
    assert status == {
        "cycle_id": "never-ran", "trace_recorded": False,
        "trace_corrupt": False, "event_recorded": False,
        "evidence_valid": False, "complete": False,
        "reproducible": False, "reproducibility_status": "trace_missing",
        "feed_status": "FEED_COMPLETE_TRACE_MISSING",
        "evidence_grade": False,
    }

    # Corrupt stored trace: get_decision_trace raises ValueError —
    # the same new label, with trace_corrupt set and
    # reproducibility_status trace_corrupt (the missing/corrupt
    # distinction already lives in those fields, not in feed_status).
    (tmp_path / "b").mkdir()
    runtime, state2 = _runtime(tmp_path / "b", UniverseClient())
    result = runtime.run_once()
    cycle_id = result["decision_trace"]["cycle_id"]

    def _corrupt(cycle):
        raise ValueError("corrupt stored JSON")

    monkeypatch.setattr(state2, "get_decision_trace", _corrupt)
    status2 = cycle_completion_status(state2, cycle_id)
    assert status2["feed_status"] == "FEED_COMPLETE_TRACE_MISSING"
    assert status2["trace_recorded"] is False
    assert status2["trace_corrupt"] is True
    assert status2["reproducibility_status"] == "trace_corrupt"
    assert status2["reproducible"] is False
    assert status2["evidence_grade"] is False
    assert status2["complete"] is False


def test_cycle_completion_status_missing_feed_record_is_mismatch(tmp_path):
    # PR #35 (unchanged behaviour, locked in): a stored trace whose
    # feed_completeness record is missing still goes through
    # verify_trace_integrity and reads FEED_COMPLETE_MISMATCH — it
    # must not collapse into the new TRACE_MISSING label, which is
    # reserved for "no trace at all".
    runtime, state = _runtime(tmp_path, UniverseClient())
    result = runtime.run_once()
    cycle_id = result["decision_trace"]["cycle_id"]
    import sqlite3

    raw = sqlite3.connect(str(tmp_path / "trace.sqlite3"))
    raw.execute("UPDATE decision_traces SET feed_completeness_json='{}' "
                "WHERE cycle_id=?", (cycle_id,))
    raw.commit()
    raw.close()
    status = cycle_completion_status(state, cycle_id)
    assert status["trace_recorded"] is True
    assert status["feed_status"] == "FEED_COMPLETE_MISMATCH"
    assert status["reproducible"] is False
    assert status["reproducibility_status"] == "NOT_REPRODUCIBLE"
    assert status["evidence_grade"] is False


# ---------------------------------------------------------------------------
# Synthetic XLM regression fixture: a reconstruction with verified
# anchors, NOT a historical reproduction of the 2026-12-06 cycle.
# ---------------------------------------------------------------------------

# Values below marked VERIFIED come from the reconciliation report
# (~/workspace/goals/nebula-trading-bot-v1/files/
# rekonsiliasi-mismatch-xlm-batas-20aset-2026-12-07.md). Values marked
# MODELLED are reconstruction choices, not historical evidence — the
# 2026-12-06 ticker snapshot was never stored, so this fixture is a
# reconstruction with verified anchors, NOT a replay of the real cycle:
# the prefilter rank is therefore NOT asserted here, and the spread and
# volatility are the fixture's own values, not the historical ones.


def _rows_from_closes(closes, *, latest_ts=XLM_CANDLE_TS):
    """OKX-style newest-first rows from oldest-first closes."""
    rows = []
    for i, close in enumerate(reversed(closes)):
        ts = latest_ts - i * 3_600_000
        rows.append([str(ts), f"{close:.10f}", f"{close * 1.005:.10f}",
                     f"{close * 0.995:.10f}", f"{close:.10f}",
                     "10", "1000", "1000", "1"])
    return rows


def _xlm_closes_with_margin(target=0.000022, count=200):
    """200 closes whose EMA20-EMA50 margin is the verified +0.000022.

    The first 199 closes are a fixed deterministic wobble around 0.11
    (MODELLED); only the last close is solved, by bisection — the EMA
    margin is strictly increasing in the last close, so the solution
    is unique. The achieved margin lands within 1e-9 of the verified
    value.
    """
    base = [0.11 + 0.0001 * ((i % 7) - 3) for i in range(count - 1)]
    low, high = 0.10, 0.12
    for _ in range(60):
        mid = (low + high) / 2
        detail = trend_signal_detail(
            _rows_from_closes(base + [mid]), 20, 50)
        margin = detail.ema_fast_last - detail.ema_slow_last
        if margin < target:
            low = mid
        else:
            high = mid
    return base + [(low + high) / 2]


class SyntheticXLMClient:
    """Minimal feed carrying the verified 2026-12-06 anchor values."""

    def __init__(self, xlm_candles):
        self.xlm_candles = xlm_candles
        # VERIFIED: XLM listTime 1611907686000 -> 2136 days at NOW.
        # VERIFIED: XLM quote volume (candle scale) 7,367,422.
        self.instruments = [
            _instrument("XLM", list_time="1611907686000"),
            _instrument("DOGE"),
            _instrument("BIGTIME"),
        ]
        self.tickers = [
            # VERIFIED: XLM candle-scale volume 7,367,422. (The
            # ticker-scale volume that day was never stored, so the
            # fixture reuses the verified candle-scale value here and
            # does NOT claim it is the historical ticker volume.)
            _ticker("XLM-USDT", volume=7_367_422, bid="0.11", ask="0.1102"),
            # VERIFIED: DOGE ticker 52,082,326 — the lowest among the
            # 28 shadow-cycle eligible.
            _ticker("DOGE-USDT", volume=52_082_326),
            # VERIFIED: BIGTIME ticker volume 706,977,950 and spread
            # 0.2323% (bid/ask below reproduce that spread).
            _ticker("BIGTIME-USDT", volume=706_977_950,
                    bid="0.9988385", ask="1.0011615"),
        ]

    def get_instruments(self):
        return self.instruments

    def get_tickers(self):
        return self.tickers

    def get_candles(self, inst_id, bar, limit):
        if inst_id == "XLM-USDT":
            return self.xlm_candles
        return _candles()


def test_synthetic_xlm_regression_fixture_replays_verified_anchors(tmp_path):
    """Synthetic regression fixture: verified anchors replay, not history.

    This is NOT a reproduction of the real 2026-12-06 cycle — the
    live ticker snapshot was never stored, so the fixture is a
    reconstruction whose closes, spread and volatility are modelled.
    Only the marked VERIFIED anchors (volumes, listing age, EMA
    margin, signal action/reason/candle) are historical evidence.
    """
    xlm_candles = _rows_from_closes(_xlm_closes_with_margin())
    state = StateStore(str(tmp_path / "xlm.sqlite3"))
    policy = RuntimePolicy(bar="1H", candle_limit=200, max_symbols_to_analyze=30,
                           min_quote_volume=1_000_000, max_spread_pct=.25,
                           min_volatility_pct=.2, max_volatility_pct=5,
                           min_listing_age_days=30, min_data_points=51,
                           fast_ema=20, slow_ema=50)
    runtime = ReadOnlyRuntime(SyntheticXLMClient(xlm_candles), state,
                              policy=policy, clock=lambda: NOW,
                              source_sha=SOURCE_SHA)
    result = runtime.run_once()
    trace = _stored_trace(state, result)

    xlm = trace.symbol("XLM-USDT")
    assert xlm is not None and xlm.decision == "eligible"
    # VERIFIED anchors, recorded by the trace:
    assert xlm.gate("quote_volume").value == 7_367_422
    assert xlm.gate("listing_age").value == 2136
    assert xlm.gate("ema_signal").value["action"] == "buy"
    assert xlm.gate("ema_signal").value["reason"] == "ema_bullish_cross"
    assert xlm.gate("ema_signal").value["candle_ts"] == XLM_CANDLE_TS
    margin = (xlm.gate("ema_signal").value["fast_last"]
              - xlm.gate("ema_signal").value["slow_last"])
    assert margin == pytest.approx(0.000022, abs=1e-9)
    # VERIFIED: DOGE ticker volume anchor.
    assert trace.symbol("DOGE-USDT").gate("quote_volume").value == 52_082_326
    # VERIFIED: BIGTIME volume + spread anchors, as stored in the raw
    # ticker row (BIGTIME is not allowlisted, so no spread gate is
    # recorded — the value is recomputed from the stored row).
    bigtime = trace.symbol("BIGTIME-USDT")
    assert bigtime.ticker_row["volCcy24h"] == "706977950"
    bid, ask = float(bigtime.ticker_row["bidPx"]), float(bigtime.ticker_row["askPx"])
    assert ((ask - bid) / ((ask + bid) / 2)) * 100.0 == pytest.approx(
        0.2323, abs=1e-4)
    # The whole reconstructed cycle replays cleanly from its snapshot.
    assert verify_trace_integrity(trace)["status"] == "REPRODUCIBLE"

    # Fragility, as the report notes: the +0.000022 margin is
    # razor-thin — a 0.001 move in the last close flips the signal.
    # The whole OHLC row is rebuilt from the new close so the row
    # stays valid (nudging the close alone would break the range).
    nudged = [list(row) for row in xlm_candles]
    new_close = float(nudged[0][4]) - 0.001
    nudged[0][1] = f"{new_close:.10f}"
    nudged[0][2] = f"{new_close * 1.005:.10f}"
    nudged[0][3] = f"{new_close * 0.995:.10f}"
    nudged[0][4] = f"{new_close:.10f}"
    assert trend_signal_detail(nudged, 20, 50).action == "hold"

# ---------------------------------------------------------------------------
# R-01: snapshot completeness manifest.
# ---------------------------------------------------------------------------

def test_snapshot_manifest_is_stored_and_matches_the_feed(tmp_path):
    trace, _, _ = _fresh_trace(tmp_path)
    manifest = trace.snapshot_manifest
    assert manifest["raw_instrument_count"] == 156
    assert manifest["raw_ticker_count"] == 156
    assert manifest["unparseable_instrument_rows"] == 0
    assert manifest["unparseable_ticker_rows"] == 0
    assert manifest["duplicate_instrument_ids"] == []
    assert manifest["duplicate_ticker_ids"] == []
    assert manifest["symbols_without_trace"] == []
    assert manifest["trace_symbols_without_instrument"] == []
    assert manifest["mapping"]["XLM-USDT"]["has_trace"] is True
    assert manifest["mapping"]["XLM-USDT"]["instrument_rows"] == 1
    assert manifest["mapping"]["XLM-USDT"]["ticker_rows"] == 1
    assert manifest["mapping"]["BTC-USDT"]["has_trace"] is True
    assert manifest["raw_instruments_sha256"] != manifest["raw_tickers_sha256"]
    import re as _re

    assert _re.fullmatch(r"[0-9a-f]{64}", manifest["manifest_sha256"])
    assert check_snapshot_manifest(trace) == []
    assert verify_trace_integrity(trace)["status"] == "REPRODUCIBLE"


def test_snapshot_manifest_survives_the_db_round_trip(tmp_path):
    trace, state, result = _fresh_trace(tmp_path)
    stored = state.get_decision_trace(result["decision_trace"]["cycle_id"])
    assert stored is not None
    assert stored["snapshot_manifest"]["raw_instrument_count"] == 156
    assert stored["snapshot_manifest"] == trace.snapshot_manifest
    assert verify_trace_integrity(stored)["status"] == "REPRODUCIBLE"


def test_manifest_catches_edited_raw_row_the_replay_cannot_see(tmp_path):
    # tickSz is never read by any gate, metric, or pipeline stage: the
    # pre-manifest checks (replay_decisions, verify_metrics, gate
    # completeness) all pass on this tamper — only the manifest, which
    # hashes the raw rows themselves, catches it. This is the exact
    # class of silent snapshot loss R-01 exists for.
    trace, _, _ = _fresh_trace(tmp_path)
    tampered = DecisionTrace.from_dict(trace.to_dict())
    tampered.raw_instruments[0]["tickSz"] = "0.2"
    assert replay_decisions(tampered)["mismatches"] == []
    assert verify_metrics(tampered)["mismatches"] == []
    assert check_gate_completeness(tampered) == []
    verdict = verify_trace_integrity(tampered)
    assert verdict["status"] == "NOT_REPRODUCIBLE"
    assert "snapshot_manifest_mismatch" in _verdict_kinds(verdict)


def test_manifest_catches_deleted_raw_row(tmp_path):
    trace, _, _ = _fresh_trace(tmp_path)
    tampered = DecisionTrace.from_dict(trace.to_dict())
    del tampered.raw_tickers[0]
    verdict = verify_trace_integrity(tampered)
    assert verdict["status"] == "NOT_REPRODUCIBLE"
    assert "snapshot_manifest_mismatch" in _verdict_kinds(verdict)


def test_manifest_catches_orphan_ticker_deletion_the_replay_ignores(tmp_path):
    # A ticker row with no instrument is ignored by the replay
    # entirely — only the manifest notices it is gone.
    class OrphanClient:
        def __init__(self):
            self.instruments = [_instrument("BTC")]
            self.tickers = [_ticker("BTC-USDT", volume=5_000_000),
                            _ticker("ETH-USDT", volume=4_000_000)]

        def get_instruments(self):
            return self.instruments

        def get_tickers(self):
            return self.tickers

        def get_candles(self, inst_id, bar, limit):
            return _candles()

    runtime, state = _runtime(tmp_path, OrphanClient())
    result = runtime.run_once()
    trace = _stored_trace(state, result)
    assert trace.snapshot_manifest["tickers_without_instrument"] == ["ETH-USDT"]
    tampered = DecisionTrace.from_dict(trace.to_dict())
    tampered.raw_tickers = [t for t in tampered.raw_tickers
                            if t["instId"] != "ETH-USDT"]
    assert replay_decisions(tampered)["mismatches"] == []
    assert verify_metrics(tampered)["mismatches"] == []
    assert check_gate_completeness(tampered) == []
    verdict = verify_trace_integrity(tampered)
    assert verdict["status"] == "NOT_REPRODUCIBLE"
    assert "snapshot_manifest_mismatch" in _verdict_kinds(verdict)


def test_manifest_catches_symbol_removed_from_trace(tmp_path):
    trace, _, _ = _fresh_trace(tmp_path)
    tampered = DecisionTrace.from_dict(trace.to_dict())
    tampered.symbols = [s for s in tampered.symbols
                        if s.instrument != "F000-USDT"]
    verdict = verify_trace_integrity(tampered)
    assert verdict["status"] == "NOT_REPRODUCIBLE"
    assert "snapshot_manifest_mismatch" in _verdict_kinds(verdict)


def test_trace_without_manifest_is_not_reproducible(tmp_path):
    # A legacy trace (or one whose manifest was stripped) cannot prove
    # its snapshot is complete — it must fail, never pass on the
    # strength of the replay alone.
    trace, _, _ = _fresh_trace(tmp_path)
    tampered = DecisionTrace.from_dict(trace.to_dict())
    tampered.snapshot_manifest = {}
    verdict = verify_trace_integrity(tampered)
    assert verdict["status"] == "NOT_REPRODUCIBLE"
    assert "snapshot_manifest_missing" in _verdict_kinds(verdict)

# ---------------------------------------------------------------------------
# R-02: gate schema validation (value types, outcome status, stage
# consistency, inter-gate dependencies).
# ---------------------------------------------------------------------------

def test_gate_schema_catches_malformed_value_types(tmp_path):
    # A gate value stored as a string used to pass every check: the
    # float-tolerance comparison coerces "5000000" and calls it equal
    # to 5000000. The schema check must catch the wrong type itself.
    trace, _, _ = _fresh_trace(tmp_path)
    tampered = DecisionTrace.from_dict(trace.to_dict())
    btc = tampered.symbol("BTC-USDT")
    btc.gates = [
        _replace(g, value="5000000") if g.gate == "quote_volume" else g
        for g in btc.gates
    ]
    verdict = verify_trace_integrity(tampered)
    assert verdict["status"] == "NOT_REPRODUCIBLE"
    assert any(m.get("kind") == "gate_schema_mismatch"
               and m.get("gate") == "quote_volume"
               for m in verdict["mismatches"])

    # A threshold with the wrong shape (a scalar where a range pair
    # belongs) is equally malformed.
    tampered = DecisionTrace.from_dict(trace.to_dict())
    btc = tampered.symbol("BTC-USDT")
    btc.gates = [
        _replace(g, threshold=0.25) if g.gate == "spread" else g
        for g in btc.gates
    ]
    verdict = verify_trace_integrity(tampered)
    assert verdict["status"] == "NOT_REPRODUCIBLE"
    assert any(m.get("kind") == "gate_schema_mismatch"
               and m.get("gate") == "spread"
               for m in verdict["mismatches"])


def test_gate_schema_catches_non_boolean_outcome_and_bad_comparison(tmp_path):
    trace, _, _ = _fresh_trace(tmp_path)
    # passed stored as the string "true" instead of the boolean True.
    tampered = DecisionTrace.from_dict(trace.to_dict())
    btc = tampered.symbol("BTC-USDT")
    btc.gates = [
        _replace(g, passed="true") if g.gate == "quote_volume" else g
        for g in btc.gates
    ]
    verdict = verify_trace_integrity(tampered)
    assert verdict["status"] == "NOT_REPRODUCIBLE"
    assert any(m.get("kind") == "gate_schema_mismatch"
               and m.get("gate") == "quote_volume"
               for m in verdict["mismatches"])

    # An informational gate that claims a pass/fail outcome.
    tampered = DecisionTrace.from_dict(trace.to_dict())
    btc = tampered.symbol("BTC-USDT")
    btc.gates = [
        _replace(g, passed=True) if g.gate == "ema_signal" else g
        for g in btc.gates
    ]
    verdict = verify_trace_integrity(tampered)
    assert verdict["status"] == "NOT_REPRODUCIBLE"
    assert any(m.get("kind") == "gate_schema_mismatch"
               and m.get("gate") == "ema_signal"
               for m in verdict["mismatches"])

    # A comparison the gate may never carry.
    tampered = DecisionTrace.from_dict(trace.to_dict())
    btc = tampered.symbol("BTC-USDT")
    btc.gates = [
        _replace(g, comparison="!=") if g.gate == "quote_volume" else g
        for g in btc.gates
    ]
    verdict = verify_trace_integrity(tampered)
    assert verdict["status"] == "NOT_REPRODUCIBLE"
    assert any(m.get("kind") == "gate_schema_mismatch"
               and m.get("gate") == "quote_volume"
               for m in verdict["mismatches"])


def test_gate_schema_catches_flipped_outcome_with_value_untouched(tmp_path):
    # Flipping passed while the value and threshold stay put: the
    # stored outcome no longer agrees with its own evidence.
    trace, _, _ = _fresh_trace(tmp_path)
    tampered = DecisionTrace.from_dict(trace.to_dict())
    btc = tampered.symbol("BTC-USDT")
    btc.gates = [
        _replace(g, passed=False) if g.gate == "quote_volume" else g
        for g in btc.gates
    ]
    verdict = verify_trace_integrity(tampered)
    assert verdict["status"] == "NOT_REPRODUCIBLE"
    assert any(m.get("kind") == "gate_schema_mismatch"
               and m.get("gate") == "quote_volume"
               for m in verdict["mismatches"])


def test_gate_schema_catches_malformed_ema_signal_value(tmp_path):
    trace, _, _ = _fresh_trace(tmp_path)
    # EMA detail missing keys.
    tampered = DecisionTrace.from_dict(trace.to_dict())
    btc = tampered.symbol("BTC-USDT")
    value = dict(btc.gate("ema_signal").value)
    del value["fast_last"]
    btc.gates = [
        _replace(g, value=value) if g.gate == "ema_signal" else g
        for g in btc.gates
    ]
    verdict = verify_trace_integrity(tampered)
    assert verdict["status"] == "NOT_REPRODUCIBLE"
    assert any(m.get("kind") == "gate_schema_mismatch"
               and m.get("gate") == "ema_signal"
               for m in verdict["mismatches"])

    # EMA detail stored as a string instead of an object.
    tampered = DecisionTrace.from_dict(trace.to_dict())
    btc = tampered.symbol("BTC-USDT")
    btc.gates = [
        _replace(g, value="buy") if g.gate == "ema_signal" else g
        for g in btc.gates
    ]
    verdict = verify_trace_integrity(tampered)
    assert verdict["status"] == "NOT_REPRODUCIBLE"
    assert any(m.get("kind") == "gate_schema_mismatch"
               and m.get("gate") == "ema_signal"
               for m in verdict["mismatches"])


def test_stage_manipulation_to_dodge_gate_obligations_is_caught(tmp_path):
    # Downgrading a ranked symbol to "prefilter" while keeping its
    # gates: the ranked gates are not evaluated at prefilter, so the
    # completeness check must flag them as unexpected.
    trace, _, _ = _fresh_trace(tmp_path)
    tampered = DecisionTrace.from_dict(trace.to_dict())
    tampered.symbol("BTC-USDT").stage = "prefilter"
    verdict = verify_trace_integrity(tampered)
    assert verdict["status"] == "NOT_REPRODUCIBLE"
    assert any(m.get("kind") == "unexpected_gate"
               for m in verdict["mismatches"])

    # Upgrading a prefilter filler to "ranked" while keeping only its
    # prefilter gates: the ranked obligations are missing.
    tampered = DecisionTrace.from_dict(trace.to_dict())
    filler = next(s for s in tampered.symbols
                  if s.instrument.startswith("F"))
    filler.stage = "ranked"
    verdict = verify_trace_integrity(tampered)
    assert verdict["status"] == "NOT_REPRODUCIBLE"
    assert any(m.get("kind") == "missing_required_gate"
               for m in verdict["mismatches"])

    # Changing the stage AND deleting the gates it dodges: the replay
    # recomputes the true stage from the snapshot, so the stored
    # stage still mismatches.
    tampered = DecisionTrace.from_dict(trace.to_dict())
    btc = tampered.symbol("BTC-USDT")
    btc.stage = "prefilter"
    btc.gates = [g for g in btc.gates
                 if g.gate in {"symbol_format", "instrument_unique",
                               "allowlist", "ticker_unique",
                               "spot_live_usdt", "ticker_parseable",
                               "ticker_values_valid", "spread_finite",
                               "volume_rank_prefilter"}]
    verdict = verify_trace_integrity(tampered)
    assert verdict["status"] == "NOT_REPRODUCIBLE"
    assert "stage_mismatch" in _verdict_kinds(verdict)


def test_duplicated_gate_is_caught(tmp_path):
    trace, _, _ = _fresh_trace(tmp_path)
    tampered = DecisionTrace.from_dict(trace.to_dict())
    btc = tampered.symbol("BTC-USDT")
    btc.gates = btc.gates + [btc.gate("spread")]
    verdict = verify_trace_integrity(tampered)
    assert verdict["status"] == "NOT_REPRODUCIBLE"
    assert any(m.get("kind") == "duplicate_gate"
               for m in verdict["mismatches"])


def test_symbol_removed_from_trace_is_caught(tmp_path):
    # Removing a symbol from the stored trace: the replay still finds
    # it in the raw feed (extra_symbol — the replay has a symbol the
    # stored trace lacks), the manifest records the missing trace
    # representation, and the replay cannot fetch its candles (they
    # were stored on the removed symbol record).
    trace, _, _ = _fresh_trace(tmp_path)
    tampered = DecisionTrace.from_dict(trace.to_dict())
    tampered.symbols = [s for s in tampered.symbols
                        if s.instrument != "BTC-USDT"]
    verdict = verify_trace_integrity(tampered)
    assert verdict["status"] == "NOT_REPRODUCIBLE"
    assert "extra_symbol" in _verdict_kinds(verdict)
    assert "snapshot_manifest_mismatch" in _verdict_kinds(verdict)


def test_gate_dependency_violations_are_caught(tmp_path):
    # data_points recorded while its prerequisite candle_fresh failed.
    trace, _, _ = _fresh_trace(tmp_path)
    tampered = DecisionTrace.from_dict(trace.to_dict())
    btc = tampered.symbol("BTC-USDT")
    btc.gates = [
        _replace(g, passed=False) if g.gate == "candle_fresh" else g
        for g in btc.gates
    ]
    verdict = verify_trace_integrity(tampered)
    assert verdict["status"] == "NOT_REPRODUCIBLE"
    assert any(m.get("kind") == "gate_dependency_mismatch"
               and m.get("gate") == "data_points"
               for m in verdict["mismatches"])

    # volatility recorded while volatility_available failed.
    tampered = DecisionTrace.from_dict(trace.to_dict())
    btc = tampered.symbol("BTC-USDT")
    btc.gates = [
        _replace(g, passed=False)
        if g.gate == "volatility_available" else g
        for g in btc.gates
    ]
    verdict = verify_trace_integrity(tampered)
    assert verdict["status"] == "NOT_REPRODUCIBLE"
    assert any(m.get("kind") == "gate_dependency_mismatch"
               and m.get("gate") == "volatility"
               for m in verdict["mismatches"])

# ---------------------------------------------------------------------------
# R-03 / R-04 / P1-D: the reproduction claim is three separate claims —
# signal decisions, configuration provenance, and source-SHA binding —
# and administrative completeness is not reproducibility.
# ---------------------------------------------------------------------------

def test_config_change_with_no_decision_change_is_detected(tmp_path):
    # R-03: candle_limit 100 -> 200 changes NO decision and NO
    # recorded gate value — the limit appears nowhere in the gates,
    # and the client returns the same rows either way — so the replay
    # with the tampered config reproduces the stored decisions
    # exactly. The decision claim therefore stays REPRODUCIBLE, while
    # the config claim must say INCOMPLETE when the true config is
    # supplied, and UNBOUND when no expected config is supplied. The
    # two must never be merged.
    #
    # (Not every config field is this invisible: max_symbols_to_analyze
    # 30 -> 100 with only 9 candidates changes no decision either,
    # but it IS caught by the decision replay, because the prefilter
    # rank gate records top_n as its threshold on every symbol. The
    # class of problem is real — candle_limit proves it — even though
    # the auditor's example field happens to be self-detecting.)
    trace, _, _ = _fresh_trace(tmp_path)
    expected = dict(trace.config)
    tampered = DecisionTrace.from_dict(trace.to_dict())
    tampered.config["candle_limit"] = 200

    verdict = verify_trace_integrity(tampered)
    assert verdict["status"] == "REPRODUCIBLE"
    assert verdict["decision_status"] == "SIGNAL_DECISION_REPRODUCIBLE"
    assert verdict["config_status"] == "RUNTIME_CONFIGURATION_UNBOUND"
    assert verdict["evidence_grade"] is False

    verdict = verify_trace_integrity(tampered, expected_config=expected)
    assert verdict["status"] == "REPRODUCIBLE"
    assert verdict["decision_status"] == "SIGNAL_DECISION_REPRODUCIBLE"
    assert verdict["config_status"] == "RUNTIME_CONFIGURATION_INCOMPLETE"
    assert any(m.get("kind") == "config_mismatch"
               for m in verdict["config_mismatches"])
    assert any("candle_limit" in m.get("detail", "")
               for m in verdict["config_mismatches"])
    assert verdict["evidence_grade"] is False


def test_entry_plan_policy_is_compared_not_silently_dropped(tmp_path):
    # R-03: entry_plan_policy is stored as a string and the replay
    # cannot reconstruct it. With an expected config its string is
    # compared like any other field; without one the config claim is
    # UNBOUND — the field must never vanish silently from provenance.
    trace, _, _ = _fresh_trace(tmp_path)
    expected = dict(trace.config)
    assert trace.config["entry_plan_policy"] is None

    tampered = DecisionTrace.from_dict(trace.to_dict())
    tampered.config["entry_plan_policy"] = "EntryPlanPolicy(max_leverage=2)"
    verdict = verify_trace_integrity(tampered, expected_config=expected)
    assert verdict["config_status"] == "RUNTIME_CONFIGURATION_INCOMPLETE"
    assert any(m.get("kind") == "config_mismatch"
               and "entry_plan_policy" in m.get("detail", "")
               for m in verdict["config_mismatches"])

    verdict = verify_trace_integrity(tampered)
    assert verdict["config_status"] == "RUNTIME_CONFIGURATION_UNBOUND"

    # The untampered trace with its own config as expected is
    # configuration-complete — including the None entry-plan policy.
    verdict = verify_trace_integrity(trace, expected_config=expected)
    assert verdict["config_status"] == "RUNTIME_CONFIGURATION_COMPLETE"


def test_expected_config_as_a_policy_object(tmp_path):
    # The caller may pass the live RuntimePolicy instead of a dict.
    from nebula.runtime import RuntimePolicy

    trace, _, _ = _fresh_trace(tmp_path)
    policy = RuntimePolicy(bar="1H", candle_limit=100, max_symbols_to_analyze=30,
                           min_quote_volume=1_000_000, max_spread_pct=.25,
                           min_volatility_pct=.2, max_volatility_pct=5,
                           min_listing_age_days=30, min_data_points=51,
                           fast_ema=3, slow_ema=5)
    verdict = verify_trace_integrity(trace, expected_config=policy)
    assert verdict["config_status"] == "RUNTIME_CONFIGURATION_COMPLETE"


def test_source_sha_binding_is_required_for_evidence_grade(tmp_path):
    # R-04: a well-formed 40-hex SHA alone is never evidence-grade.
    # PR #34: the same holds for the feed — evidence grade now needs
    # all FOUR claims (decision + config + provenance + feed) bound.
    trace, _, _ = _fresh_trace(tmp_path)
    expected = dict(trace.config)

    verdict = verify_trace_integrity(trace)
    assert verdict["status"] == "REPRODUCIBLE"
    assert verdict["provenance"] == "PROVENANCE_UNBOUND"
    assert verdict["feed_status"] == "FEED_COMPLETE_UNBOUND"
    assert verdict["evidence_grade"] is False

    # Binding the SHA alone is not enough either: the config and the
    # feed are still unbound.
    verdict = verify_trace_integrity(trace, expected_source_sha=SOURCE_SHA)
    assert verdict["provenance"] == "PROVENANCE_BOUND"
    assert verdict["config_status"] == "RUNTIME_CONFIGURATION_UNBOUND"
    assert verdict["feed_status"] == "FEED_COMPLETE_UNBOUND"
    assert verdict["evidence_grade"] is False

    # Binding SHA + config but not the feed is still not enough.
    verdict = verify_trace_integrity(
        trace, expected_source_sha=SOURCE_SHA, expected_config=expected)
    assert verdict["provenance"] == "PROVENANCE_BOUND"
    assert verdict["config_status"] == "RUNTIME_CONFIGURATION_COMPLETE"
    assert verdict["feed_status"] == "FEED_COMPLETE_UNBOUND"
    assert verdict["evidence_grade"] is False

    # All four claims together are evidence-grade.
    verdict = verify_trace_integrity(
        trace, expected_source_sha=SOURCE_SHA, expected_config=expected,
        expected_feed=dict(trace.feed_completeness))
    assert verdict["status"] == "REPRODUCIBLE"
    assert verdict["decision_status"] == "SIGNAL_DECISION_REPRODUCIBLE"
    assert verdict["config_status"] == "RUNTIME_CONFIGURATION_COMPLETE"
    assert verdict["provenance"] == "PROVENANCE_BOUND"
    assert verdict["feed_status"] == "FEED_COMPLETE_BOUND"
    assert verdict["evidence_grade"] is True


def test_valid_sha_from_another_real_commit_is_rejected_when_bound(tmp_path):
    # R-04: the trace carries a well-formed SHA from a different real
    # commit (dd15cb1a, the PR #31 merge). Without an expected SHA the
    # decision still reproduces — but the provenance is explicitly
    # UNBOUND, never a full PASS. With the expected SHA it is
    # rejected outright.
    trace, _, _ = _fresh_trace(tmp_path)
    other_sha = "dd15cb1a69912a78f356d8d127bb7a1a95803b32"
    tampered = DecisionTrace.from_dict(trace.to_dict())
    tampered.source_sha = other_sha

    verdict = verify_trace_integrity(tampered)
    assert verdict["status"] == "REPRODUCIBLE"
    assert verdict["provenance"] == "PROVENANCE_UNBOUND"
    assert verdict["evidence_grade"] is False

    verdict = verify_trace_integrity(tampered, expected_source_sha=SOURCE_SHA)
    assert verdict["status"] == "NOT_REPRODUCIBLE"
    assert verdict["provenance"] == "PROVENANCE_MISMATCH"
    assert "source_sha_mismatch" in _verdict_kinds(verdict)
    assert verdict["evidence_grade"] is False


def test_complete_cycle_with_failed_replay_is_not_reproducible(tmp_path):
    # P1-D: flip a stored decision in the database after a clean
    # cycle. The trace is still recorded, the completion event still
    # names the cycle, and the SHA is still well-formed — so the
    # cycle stays administratively complete — but its decisions no
    # longer reproduce, and the two claims must read differently.
    import sqlite3

    runtime, state = _runtime(tmp_path, UniverseClient())
    result = runtime.run_once()
    cycle_id = result["decision_trace"]["cycle_id"]
    before = cycle_completion_status(state, cycle_id)
    assert before["complete"] is True
    assert before["reproducible"] is True

    raw = sqlite3.connect(str(tmp_path / "trace.sqlite3"))
    raw.execute("UPDATE decision_trace_symbols SET decision='blocked' "
                "WHERE cycle_id=? AND instrument='BTC-USDT'", (cycle_id,))
    raw.commit()
    raw.close()

    after = cycle_completion_status(state, cycle_id)
    assert after["trace_recorded"] is True
    assert after["event_recorded"] is True
    assert after["evidence_valid"] is True
    assert after["complete"] is True
    assert after["reproducible"] is False
    assert after["reproducibility_status"] == "NOT_REPRODUCIBLE"


# ---------------------------------------------------------------------------
# PR #34: feed completeness — a partial snapshot must never pass as
# REPRODUCIBLE / evidence-grade.
#
# Background: the snapshot manifest (R-01) proves the stored rows are
# internally consistent, not that the snapshot is complete against the
# universe the exchange returned. A trace reconstructed from a partial
# feed (29 of 156 instruments) used to verify as REPRODUCIBLE and
# evidence-grade, because its manifest was consistent with its own 29
# rows. The feed-completeness record closes that hole in two layers:
# (1) the record, built by the runtime from the feed as received, is
# enforced against the stored rows and symbols before any replay;
# (2) evidence grade additionally requires the feed to be bound to an
# independently captured expected feed.
# ---------------------------------------------------------------------------

def _partial_trace(trace, keep=29):
    """Rebuild a trace from its first `keep` symbols and their rows.

    Simulates a reconstruction that never had the full feed. The
    manifest is rebuilt from the partial data, so it is internally
    consistent — the replay from the 29 stored rows reproduces the 29
    stored decisions exactly, which is why the old verifier blessed
    this trace. The original feed-completeness record is kept: it
    still declares the full 156-instrument feed.
    """
    kept = sorted(trace.symbols, key=lambda s: s.instrument)[:keep]
    kept_ids = {s.instrument for s in kept}
    partial = DecisionTrace.from_dict(trace.to_dict())
    partial.symbols = kept
    partial.raw_instruments = [r for r in trace.raw_instruments
                               if r.get("instId") in kept_ids]
    partial.raw_tickers = [r for r in trace.raw_tickers
                           if r.get("instId") in kept_ids]
    partial.snapshot_manifest = build_snapshot_manifest(
        partial.raw_instruments, partial.raw_tickers, kept)
    return partial


def test_truncated_trace_with_full_feed_record_is_rejected(tmp_path):
    # Truncation after the build: rows and symbols cut to 29 while the
    # feed record still declares the full 156-instrument feed. The
    # manifest is rebuilt from the partial rows and is consistent
    # with them — but the feed record still declares the full feed,
    # so the truncation is caught before any replay, even with SHA +
    # config + feed all bound. On the old code this verdict was
    # already NOT_REPRODUCIBLE (via rank-gate mismatches), but for
    # the wrong reason and without naming the missing symbols; the
    # feed_completeness_mismatch / feed_symbol_missing kinds are new.
    trace, _, _ = _fresh_trace(tmp_path)
    partial = _partial_trace(trace, keep=29)
    assert len(partial.symbols) == 29
    assert len(partial.raw_instruments) == 29

    verdict = verify_trace_integrity(
        partial, expected_source_sha=SOURCE_SHA,
        expected_config=dict(trace.config),
        expected_feed=dict(trace.feed_completeness))
    assert verdict["status"] == "NOT_REPRODUCIBLE"
    assert verdict["evidence_grade"] is False
    assert "feed_completeness_mismatch" in _verdict_kinds(verdict)
    assert "feed_symbol_missing" in _verdict_kinds(verdict)


def test_trace_without_feed_completeness_is_not_reproducible(tmp_path):
    # A legacy trace (or one whose feed record was stripped) cannot
    # prove its universe is complete — it must fail, never pass on
    # the strength of the replay alone. Mirrors the manifest test.
    trace, _, _ = _fresh_trace(tmp_path)
    tampered = DecisionTrace.from_dict(trace.to_dict())
    tampered.feed_completeness = {}
    verdict = verify_trace_integrity(tampered)
    assert verdict["status"] == "NOT_REPRODUCIBLE"
    assert "feed_completeness_missing" in _verdict_kinds(verdict)
    assert verdict["evidence_grade"] is False


def test_feed_completeness_record_is_checked_directly(tmp_path):
    trace, _, _ = _fresh_trace(tmp_path)
    assert check_feed_completeness(trace) == []
    record = trace.feed_completeness
    assert record["source"] == "okx"
    assert record["instrument_count"] == 156
    assert record["ticker_count"] == 156
    assert len(record["instrument_ids"]) == 156
    assert len(record["ticker_ids"]) == 156
    assert record["cycle_started_at_ms"] == trace.now_ms
    assert record["instruments_received_at_ms"] == trace.now_ms
    assert record["tickers_received_at_ms"] == trace.now_ms
    assert record["duplicate_instrument_rows"] == 0
    assert record["duplicate_ticker_rows"] == 0
    assert record["unparseable_instrument_rows"] == 0
    assert record["unparseable_ticker_rows"] == 0


def test_feed_completeness_tampering_is_caught(tmp_path):
    trace, _, _ = _fresh_trace(tmp_path)

    # (a) A well-formed record that disagrees with the stored rows:
    # rebuilt from a feed with one row removed. The record itself is
    # valid — the rows are not the feed it declares.
    tampered = DecisionTrace.from_dict(trace.to_dict())
    tampered.feed_completeness = build_feed_completeness(
        trace.raw_instruments[:-1], trace.raw_tickers,
        cycle_started_at_ms=trace.now_ms,
        instruments_received_at_ms=trace.now_ms,
        tickers_received_at_ms=trace.now_ms)
    verdict = verify_trace_integrity(tampered)
    assert verdict["status"] == "NOT_REPRODUCIBLE"
    assert "feed_completeness_mismatch" in _verdict_kinds(verdict)

    # (b) A record with its binding hash deleted is malformed, not
    # silently accepted.
    tampered = DecisionTrace.from_dict(trace.to_dict())
    del tampered.feed_completeness["feed_sha256"]
    verdict = verify_trace_integrity(tampered)
    assert verdict["status"] == "NOT_REPRODUCIBLE"
    assert "feed_completeness_malformed" in _verdict_kinds(verdict)

    # (c) A record whose declared ids were edited without rebuilding
    # its hash is malformed: the hash binds the record's own fields.
    tampered = DecisionTrace.from_dict(trace.to_dict())
    tampered.feed_completeness["instrument_ids"] = [
        "ZZZ-USDT" if i == "BTC-USDT" else i
        for i in tampered.feed_completeness["instrument_ids"]]
    verdict = verify_trace_integrity(tampered)
    assert verdict["status"] == "NOT_REPRODUCIBLE"
    assert "feed_completeness_malformed" in _verdict_kinds(verdict)


def test_one_missing_feed_symbol_fails_closed(tmp_path):
    # Removing one symbol from the stored trace: the feed record
    # still declares it, so the verifier names it as a missing feed
    # symbol — fail-closed, never silently dropped.
    trace, _, _ = _fresh_trace(tmp_path)
    tampered = DecisionTrace.from_dict(trace.to_dict())
    tampered.symbols = [s for s in tampered.symbols
                        if s.instrument != "F000-USDT"]
    verdict = verify_trace_integrity(tampered)
    assert verdict["status"] == "NOT_REPRODUCIBLE"
    assert "feed_symbol_missing" in _verdict_kinds(verdict)


def test_expected_feed_binding(tmp_path):
    trace, _, _ = _fresh_trace(tmp_path)
    expected = dict(trace.config)

    # (a) No expected feed: the feed is UNBOUND and the trace is
    # never evidence-grade, even with SHA + config bound.
    verdict = verify_trace_integrity(
        trace, expected_source_sha=SOURCE_SHA, expected_config=expected)
    assert verdict["status"] == "REPRODUCIBLE"
    assert verdict["feed_status"] == "FEED_COMPLETE_UNBOUND"
    assert verdict["evidence_grade"] is False

    # (b) The independently captured complete feed binds it: all
    # four claims together are evidence-grade.
    verdict = verify_trace_integrity(
        trace, expected_source_sha=SOURCE_SHA, expected_config=expected,
        expected_feed=dict(trace.feed_completeness))
    assert verdict["status"] == "REPRODUCIBLE"
    assert verdict["feed_status"] == "FEED_COMPLETE_BOUND"
    assert verdict["evidence_grade"] is True

    # (c) An expected feed from a different (partial) universe is a
    # mismatch, not a pass: the trace did not replay the complete
    # feed the auditor captured.
    partial = _partial_trace(trace, keep=29)
    other_feed = build_feed_completeness(
        partial.raw_instruments, partial.raw_tickers,
        cycle_started_at_ms=trace.now_ms,
        instruments_received_at_ms=trace.now_ms,
        tickers_received_at_ms=trace.now_ms)
    verdict = verify_trace_integrity(trace, expected_feed=other_feed)
    assert verdict["status"] == "NOT_REPRODUCIBLE"
    assert verdict["feed_status"] == "FEED_COMPLETE_MISMATCH"
    assert "feed_identity_mismatch" in _verdict_kinds(verdict)
    assert verdict["evidence_grade"] is False

    # (d) An unparseable expected feed cannot vouch for anything.
    verdict = verify_trace_integrity(trace, expected_feed={"source": "okx"})
    assert verdict["status"] == "NOT_REPRODUCIBLE"
    assert verdict["feed_status"] == "FEED_COMPLETE_MISMATCH"
    assert "feed_expected_unparseable" in _verdict_kinds(verdict)


class _PartialUniverseClient(UniverseClient):
    """First 29 instruments of the 156 feed: a reconstruction that
    never had the full universe. It re-runs the pipeline over its own
    29 rows, so its gates are computed over 29 — fully self-consistent
    on the old code, which is exactly the auditor's scenario."""

    def __init__(self, keep=29):
        super().__init__()
        self.instruments = self.instruments[:keep]
        self.tickers = self.tickers[:keep]


def test_partial_reconstruction_is_never_evidence_grade_without_expected_feed(tmp_path):
    # Threat-model boundary, stated as a test: the auditor's scenario,
    # verbatim — a reconstruction built from scratch from a partial
    # feed (29 of 156), with a self-consistent record for its own 29
    # rows. The old verifier blessed exactly this trace REPRODUCIBLE
    # and evidence-grade. The new verifier says, honestly, that its
    # decisions reproduce from its own snapshot — but its feed is
    # UNBOUND and it is never evidence-grade. Only the independently
    # captured complete feed rejects it outright. A forger who also
    # knows the full 156-id universe could fabricate a consistent
    # record; catching that needs an external signature, which is out
    # of scope (see the module docstring) — this test pins the
    # boundary so no later reader mistakes UNBOUND for a pass.
    runtime, state = _runtime(tmp_path, _PartialUniverseClient(keep=29))
    result = runtime.run_once()
    assert result["prefilter_count"] == 29
    partial = _stored_trace(state, result)

    verdict = verify_trace_integrity(partial)
    assert verdict["status"] == "REPRODUCIBLE"
    assert verdict["feed_status"] == "FEED_COMPLETE_UNBOUND"
    assert verdict["evidence_grade"] is False

    # Even with SHA + config bound, the feed stays unbound.
    verdict = verify_trace_integrity(
        partial, expected_source_sha=SOURCE_SHA,
        expected_config=dict(partial.config))
    assert verdict["status"] == "REPRODUCIBLE"
    assert verdict["provenance"] == "PROVENANCE_BOUND"
    assert verdict["config_status"] == "RUNTIME_CONFIGURATION_COMPLETE"
    assert verdict["feed_status"] == "FEED_COMPLETE_UNBOUND"
    assert verdict["evidence_grade"] is False

    # With the independently captured complete feed, it is rejected.
    trace, _, _ = _fresh_trace(tmp_path)
    verdict = verify_trace_integrity(
        partial, expected_feed=dict(trace.feed_completeness))
    assert verdict["status"] == "NOT_REPRODUCIBLE"
    assert verdict["feed_status"] == "FEED_COMPLETE_MISMATCH"
    assert "feed_identity_mismatch" in _verdict_kinds(verdict)
    assert verdict["evidence_grade"] is False


class _SizedClient:
    """Feed with exactly n instruments (8 allowlisted + XLM + fillers).

    No universe size is special: the completeness proof must work for
    any n the exchange returns, with no hardcoded 156 anywhere.
    """

    def __init__(self, n):
        self.instruments = []
        self.tickers = []
        volumes = {}
        for position, base in enumerate(ALLOWLISTED_8):
            volumes[base] = 500_000_000 - position * 50_000_000
        volumes["XLM"] = 7_367_422
        for i in range(max(0, n - 9)):
            base = f"F{i:03d}"
            volumes[base] = max(1_100_000, 60_000_000 - i * 300_000)
        for base, volume in volumes.items():
            self.instruments.append(_instrument(base))
            self.tickers.append(_ticker(f"{base}-USDT", volume=volume))

    def get_instruments(self):
        return self.instruments

    def get_tickers(self):
        return self.tickers

    def get_candles(self, inst_id, bar, limit):
        return _candles()


@pytest.mark.parametrize("size", [100, 200])
def test_feed_completeness_works_for_other_universe_sizes(tmp_path, size):
    runtime, state = _runtime(tmp_path, _SizedClient(size))
    result = runtime.run_once()
    assert result["prefilter_count"] == size
    stored = _stored_trace(state, result)
    assert len(stored.feed_completeness["instrument_ids"]) == size
    assert stored.feed_completeness["instrument_count"] == size
    verdict = verify_trace_integrity(
        stored, expected_source_sha=SOURCE_SHA,
        expected_config=dict(stored.config),
        expected_feed=dict(stored.feed_completeness))
    assert verdict["status"] == "REPRODUCIBLE"
    assert verdict["feed_status"] == "FEED_COMPLETE_BOUND"
    assert verdict["evidence_grade"] is True


def test_feed_completeness_survives_db_round_trip(tmp_path):
    trace, state, result = _fresh_trace(tmp_path)
    stored = state.get_decision_trace(result["decision_trace"]["cycle_id"])
    assert stored is not None
    assert len(stored["feed_completeness"]["instrument_ids"]) == 156
    assert stored["feed_completeness"]["instrument_count"] == 156
    assert stored["feed_completeness"]["ticker_count"] == 156
    assert stored["feed_completeness"]["source"] == "okx"
    assert verify_trace_integrity(stored)["status"] == "REPRODUCIBLE"


# ---------------------------------------------------------------------------
# PR #34 audit round 2 (M01-34-01/02/04/05/06, F-09, F-01, F-05):
# duplicate ids, provenance-bound expected-feed identity, the explicit
# instrument/ticker relation contract, unparseable-row status,
# per-response receipt times, builder input validation, and the
# documented limits of feed_sha256 / self-supplied expected feeds.
# ---------------------------------------------------------------------------

def _rehashed(record):
    """Copy of a feed record with feed_sha256 rebuilt for its fields.

    Lets a test mutate a field (source, endpoint, timing, count) and
    still present a record whose self-checksum is valid — so the
    verifier's answer tests the FIELD, not the hash.
    """
    copy = dict(record)
    copy["feed_sha256"] = _snapshot_hash(
        {k: v for k, v in copy.items() if k != "feed_sha256"})
    return copy


def _feed_kwargs(now_ms):
    return {"cycle_started_at_ms": now_ms,
            "instruments_received_at_ms": now_ms,
            "tickers_received_at_ms": now_ms}


def test_duplicate_instrument_ids_are_detected_and_rejected(tmp_path):
    # M01-34-01: the old set() erased duplicates before validation,
    # so a record built from 156 rows with one id twice looked like
    # 155 unique ids and passed. The record must now name the
    # duplicate — and the verifier must reject it outright.
    trace, _, _ = _fresh_trace(tmp_path)
    dup_rows = list(trace.raw_instruments) + [trace.raw_instruments[0]]
    assert len(dup_rows) == 157
    record = build_feed_completeness(
        dup_rows, trace.raw_tickers, **_feed_kwargs(trace.now_ms))
    assert record["instrument_count"] == 157
    assert record["duplicate_instrument_ids"] == ["BTC-USDT"]
    assert record["duplicate_instrument_rows"] == 1
    assert record["duplicate_ticker_rows"] == 0

    tampered = DecisionTrace.from_dict(trace.to_dict())
    tampered.raw_instruments = dup_rows
    tampered.feed_completeness = record
    verdict = verify_trace_integrity(tampered)
    assert verdict["status"] == "NOT_REPRODUCIBLE"
    assert verdict["evidence_grade"] is False
    assert "feed_completeness_malformed" in _verdict_kinds(verdict)


def test_duplicate_ticker_ids_are_detected_and_rejected(tmp_path):
    # M01-34-01, ticker side: one ticker row twice (157 rows, 156
    # unique) is a conflict the pipeline already fails per symbol
    # (ticker_unique gate) — and the feed record must not hide it.
    trace, _, _ = _fresh_trace(tmp_path)
    dup_rows = list(trace.raw_tickers) + [trace.raw_tickers[0]]
    record = build_feed_completeness(
        trace.raw_instruments, dup_rows, **_feed_kwargs(trace.now_ms))
    assert record["ticker_count"] == 157
    assert record["duplicate_ticker_ids"] == ["BTC-USDT"]
    assert record["duplicate_ticker_rows"] == 1

    tampered = DecisionTrace.from_dict(trace.to_dict())
    tampered.raw_tickers = dup_rows
    tampered.feed_completeness = record
    verdict = verify_trace_integrity(tampered)
    assert verdict["status"] == "NOT_REPRODUCIBLE"
    assert "feed_completeness_malformed" in _verdict_kinds(verdict)
    assert verdict["evidence_grade"] is False


def _dup_feed_trace(tmp_path, *, side):
    """A cycle run on a feed with one duplicated row (instrument or
    ticker side). The trace's symbols are built from the duplicated
    feed itself, so the replay matches — the only thing that can
    differ is what the record declares about the anomaly."""
    client = UniverseClient()
    if side == "instrument":
        client.instruments.append(dict(client.instruments[0]))
    else:
        client.tickers.append(dict(client.tickers[0]))
    trace, _, _ = _fresh_trace(tmp_path, client)
    return trace


def test_hidden_duplicate_instrument_id_is_recomputed_and_rejected(tmp_path):
    # F-10 (the red proof): the record's anomaly metadata was never
    # recomputed from the raw rows. An honest record that declares
    # the duplicate is rejected as malformed — but a record that
    # HIDES the duplicate by relabelling it as an unparseable row
    # (156 unique + 1 unparseable + 0 duplicate = 157 still adds
    # up), with feed_sha256 rebuilt, was internally consistent and
    # passed well-formedness AND every stored-vs-record check —
    # flipping the verdict from NOT_REPRODUCIBLE to REPRODUCIBLE +
    # FEED_COMPLETE_UNPARSEABLE on the old code. The verifier must
    # now recompute the six anomaly fields from the raw rows and
    # reject the lie before any replay.
    trace = _dup_feed_trace(tmp_path, side="instrument")
    honest = trace.feed_completeness
    assert honest["instrument_count"] == 157
    assert honest["duplicate_instrument_ids"] == ["BTC-USDT"]
    assert honest["duplicate_instrument_rows"] == 1
    assert honest["unparseable_instrument_rows"] == 0
    verdict = verify_trace_integrity(trace)
    assert verdict["status"] == "NOT_REPRODUCIBLE"
    assert "feed_completeness_malformed" in _verdict_kinds(verdict)

    lying = _rehashed(dict(
        honest,
        duplicate_instrument_ids=[],
        duplicate_instrument_rows=0,
        unparseable_instrument_rows=1))
    tampered = DecisionTrace.from_dict(trace.to_dict())
    tampered.feed_completeness = lying
    verdict = verify_trace_integrity(tampered)
    assert verdict["status"] == "NOT_REPRODUCIBLE"
    assert "feed_anomaly_metadata_mismatch" in _verdict_kinds(verdict)
    assert verdict["evidence_grade"] is False


def test_hidden_duplicate_ticker_id_is_recomputed_and_rejected(tmp_path):
    # F-10, ticker side: the same coordinated lie — a duplicated
    # ticker row hidden as an unparseable ticker row — must be
    # caught by recomputation from the raw ticker rows.
    trace = _dup_feed_trace(tmp_path, side="ticker")
    honest = trace.feed_completeness
    assert honest["ticker_count"] == 157
    assert honest["duplicate_ticker_ids"] == ["BTC-USDT"]
    assert honest["duplicate_ticker_rows"] == 1
    assert honest["unparseable_ticker_rows"] == 0
    verdict = verify_trace_integrity(trace)
    assert verdict["status"] == "NOT_REPRODUCIBLE"
    assert "feed_completeness_malformed" in _verdict_kinds(verdict)

    lying = _rehashed(dict(
        honest,
        duplicate_ticker_ids=[],
        duplicate_ticker_rows=0,
        unparseable_ticker_rows=1))
    tampered = DecisionTrace.from_dict(trace.to_dict())
    tampered.feed_completeness = lying
    verdict = verify_trace_integrity(tampered)
    assert verdict["status"] == "NOT_REPRODUCIBLE"
    assert "feed_anomaly_metadata_mismatch" in _verdict_kinds(verdict)
    assert verdict["evidence_grade"] is False


@pytest.mark.parametrize("field,value", [
    ("duplicate_instrument_ids", ["BTC-USDT"]),
    ("duplicate_ticker_ids", ["BTC-USDT"]),
    ("duplicate_instrument_rows", 1),
    ("duplicate_ticker_rows", 1),
    ("unparseable_instrument_rows", 1),
    ("unparseable_ticker_rows", 1),
])
def test_feed_anomaly_metadata_tamper_is_rejected(tmp_path, field, value):
    # F-10: every anomaly field, changed one at a time with the
    # checksum rebuilt, must yield NOT_REPRODUCIBLE. These are
    # regression tests, stated honestly: a single-field change on a
    # clean feed is mostly caught by well-formedness (the accounting
    # equation) already — the live hole the recomputation closes is
    # the coordinated lie in the two hidden-duplicate tests above,
    # where the lie stays internally consistent.
    trace, _, _ = _fresh_trace(tmp_path)
    record = _rehashed(dict(trace.feed_completeness, **{field: value}))
    tampered = DecisionTrace.from_dict(trace.to_dict())
    tampered.feed_completeness = record
    verdict = verify_trace_integrity(tampered)
    assert verdict["status"] == "NOT_REPRODUCIBLE", field
    assert verdict["evidence_grade"] is False, field


def test_honest_unparseable_feed_has_no_anomaly_mismatch(tmp_path):
    # F-10, no false positive: a feed with one genuinely unparseable
    # row, declared honestly, must NOT produce an anomaly mismatch.
    # The verdict stays REPRODUCIBLE + FEED_COMPLETE_UNPARSEABLE
    # (evidence False) — the recomputation agrees with the record.
    client = UniverseClient()
    client.instruments.append({})
    trace, _, _ = _fresh_trace(tmp_path, client)
    record = trace.feed_completeness
    assert record["instrument_count"] == 157
    assert record["unparseable_instrument_rows"] == 1
    assert record["duplicate_instrument_rows"] == 0
    verdict = verify_trace_integrity(trace)
    assert verdict["status"] == "REPRODUCIBLE"
    assert "feed_anomaly_metadata_mismatch" not in _verdict_kinds(verdict)
    assert verdict["feed_status"] == "FEED_COMPLETE_UNPARSEABLE"
    assert verdict["evidence_grade"] is False


def test_lying_unparseable_count_cannot_earn_a_bound_label(tmp_path):
    # P2 (audit F-10): the feed label used to come from the record's
    # DECLARED unparseable counts. A record that hides its
    # unparseable rows (declaring 0 while the raw feed has one, with
    # the counts adjusted so the accounting still adds up and the
    # checksum rebuilt) earned FEED_COMPLETE_UNBOUND with no
    # expected feed — and FEED_COMPLETE_BOUND when the expected feed
    # was the lying record itself — while the verdict was already
    # NOT_REPRODUCIBLE. The label is now computed from the raw rows
    # and any failed feed-completeness check is MISMATCH: precedence
    # MISMATCH > UNPARSEABLE > BOUND/UNBOUND.
    trace, _, _ = _fresh_trace(tmp_path, client=_UnparseableClient())
    honest = trace.feed_completeness
    assert honest["instrument_count"] == 157
    assert honest["ticker_count"] == 157
    assert honest["unparseable_instrument_rows"] == 1
    assert honest["unparseable_ticker_rows"] == 1
    lying = _rehashed(dict(
        honest,
        unparseable_instrument_rows=0,
        unparseable_ticker_rows=0,
        instrument_count=156,
        ticker_count=156))
    tampered = DecisionTrace.from_dict(trace.to_dict())
    tampered.feed_completeness = lying
    assert _unparseable_rows(tampered.raw_instruments) == 1
    assert _unparseable_rows(tampered.raw_tickers) == 1

    verdict = verify_trace_integrity(tampered)
    assert verdict["status"] == "NOT_REPRODUCIBLE"
    assert "feed_anomaly_metadata_mismatch" in _verdict_kinds(verdict)
    assert verdict["feed_status"] == "FEED_COMPLETE_MISMATCH"
    assert verdict["evidence_grade"] is False

    # The sharpest form of the old bug: the expected feed IS the
    # lying record, so the identity comparison matches — the old
    # label read BOUND here. It must read MISMATCH now.
    verdict = verify_trace_integrity(tampered, expected_feed=dict(lying))
    assert verdict["status"] == "NOT_REPRODUCIBLE"
    assert verdict["feed_status"] == "FEED_COMPLETE_MISMATCH"
    assert verdict["evidence_grade"] is False


def test_recomputed_unparseable_label_has_no_false_positive(tmp_path):
    # P2, no false positive: an honestly declared unparseable feed
    # must still read FEED_COMPLETE_UNPARSEABLE — the recomputed
    # label agrees with the honest declaration on both feeds, and
    # the label does not flip to MISMATCH merely because
    # unparseable rows exist. The verdict stays REPRODUCIBLE: the
    # anomaly is a feed claim, not a decision mismatch.
    trace, _, _ = _fresh_trace(tmp_path, client=_UnparseableClient())
    assert _unparseable_rows(trace.raw_instruments) == 1
    assert _unparseable_rows(trace.raw_tickers) == 1
    assert check_feed_completeness(trace) == []

    verdict = verify_trace_integrity(trace)
    assert verdict["status"] == "REPRODUCIBLE"
    assert "feed_anomaly_metadata_mismatch" not in _verdict_kinds(verdict)
    assert verdict["feed_status"] == "FEED_COMPLETE_UNPARSEABLE"
    assert verdict["evidence_grade"] is False

    verdict = verify_trace_integrity(
        trace, expected_feed=dict(trace.feed_completeness))
    assert verdict["status"] == "REPRODUCIBLE"
    assert verdict["feed_status"] == "FEED_COMPLETE_UNPARSEABLE"
    assert verdict["evidence_grade"] is False


def test_clean_feed_label_precedence_bottom_rungs(tmp_path):
    # P2, bottom of the precedence chain: a clean feed with no
    # feed-completeness failure reads UNBOUND with no expected feed
    # and BOUND when the independently captured feed matches — the
    # MISMATCH rung only fires when the completeness check itself
    # fails (or the expected feed is bad/differs).
    trace, _, _ = _fresh_trace(tmp_path)
    assert check_feed_completeness(trace) == []
    assert _unparseable_rows(trace.raw_instruments) == 0
    assert _unparseable_rows(trace.raw_tickers) == 0

    verdict = verify_trace_integrity(trace)
    assert verdict["status"] == "REPRODUCIBLE"
    assert verdict["feed_status"] == "FEED_COMPLETE_UNBOUND"
    assert verdict["evidence_grade"] is False

    verdict = verify_trace_integrity(
        trace, expected_feed=dict(trace.feed_completeness))
    assert verdict["status"] == "REPRODUCIBLE"
    assert verdict["feed_status"] == "FEED_COMPLETE_BOUND"
    assert verdict["evidence_grade"] is False


def test_feed_record_count_must_account_for_every_row(tmp_path):
    # M01-34-01: unique ids + unparseable rows + duplicate rows must
    # equal the row count exactly. A record whose count is off by one
    # — even with a valid self-checksum — does not describe the feed
    # it claims, so it is malformed.
    trace, _, _ = _fresh_trace(tmp_path)
    record = _rehashed(dict(trace.feed_completeness,
                            instrument_count=155))
    tampered = DecisionTrace.from_dict(trace.to_dict())
    tampered.feed_completeness = record
    verdict = verify_trace_integrity(tampered)
    assert verdict["status"] == "NOT_REPRODUCIBLE"
    assert "feed_completeness_malformed" in _verdict_kinds(verdict)

    record = _rehashed(dict(trace.feed_completeness,
                            instrument_count=157))
    tampered.feed_completeness = record
    verdict = verify_trace_integrity(tampered)
    assert verdict["status"] == "NOT_REPRODUCIBLE"
    assert "feed_completeness_malformed" in _verdict_kinds(verdict)


def test_expected_feed_identity_binds_provenance(tmp_path):
    # M01-34-02: the expected-feed identity now covers source,
    # endpoints, and receipt times. An expected feed that differs in
    # any of them cannot bind the trace: a different source/endpoint
    # fails well-formedness (it cannot vouch at all), a well-formed
    # feed from a different moment is an identity mismatch.
    trace, _, _ = _fresh_trace(tmp_path)
    base_kwargs = {"expected_source_sha": SOURCE_SHA,
                   "expected_config": dict(trace.config)}

    # (a) An expected feed naming a different source or endpoint
    # cannot vouch at all: it fails well-formedness first, so the
    # verdict is MISMATCH via feed_expected_unparseable — the
    # verifier only vouches for the OKX adapter in use.
    for field, value in (
            ("source", "other-exchange"),
            ("instruments_endpoint", "/api/v5/public/instruments-other"),
            ("tickers_endpoint", "/api/v5/market/tickers-other")):
        expected = _rehashed(dict(trace.feed_completeness,
                                  **{field: value}))
        verdict = verify_trace_integrity(trace, expected_feed=expected,
                                         **base_kwargs)
        assert verdict["status"] == "NOT_REPRODUCIBLE", field
        assert verdict["feed_status"] == "FEED_COMPLETE_MISMATCH", field
        assert "feed_expected_unparseable" in _verdict_kinds(verdict), field
        assert verdict["evidence_grade"] is False

    # (b) Receipt times are validated by proximity, not equality
    # (auditor decision 2026-12-08): a capture seconds from the cycle
    # binds; a capture far from the cycle cannot vouch for it. Each
    # mutation is re-hashed, so the verdict tests the field, not the
    # checksum.
    for field in ("instruments_received_at_ms",
                  "tickers_received_at_ms"):
        near = _rehashed(dict(
            trace.feed_completeness,
            **{field: trace.feed_completeness[field] + 5000}))
        verdict = verify_trace_integrity(trace, expected_feed=near,
                                         **base_kwargs)
        assert verdict["feed_status"] == "FEED_COMPLETE_BOUND", field
        far = _rehashed(dict(
            trace.feed_completeness,
            **{field: trace.feed_completeness[field] + 120_000}))
        verdict = verify_trace_integrity(trace, expected_feed=far,
                                         **base_kwargs)
        assert verdict["status"] == "NOT_REPRODUCIBLE", field
        assert verdict["feed_status"] == "FEED_COMPLETE_MISMATCH", field
        assert {"feed_identity_mismatch",
                "feed_expected_unparseable"} & _verdict_kinds(verdict), field
        assert verdict["evidence_grade"] is False

    # A TRACE record naming a disallowed source is malformed, not
    # silently accepted — the verifier only vouches for the OKX
    # adapter actually in use.
    tampered = DecisionTrace.from_dict(trace.to_dict())
    tampered.feed_completeness = _rehashed(
        dict(trace.feed_completeness, source="binance"))
    verdict = verify_trace_integrity(tampered)
    assert verdict["status"] == "NOT_REPRODUCIBLE"
    assert "feed_completeness_malformed" in _verdict_kinds(verdict)


def test_expected_feed_structural_binding_tolerates_price_moves(tmp_path):
    # Auditor decision 2026-12-08 (alternative c): an independently
    # captured expected feed whose ticker PRICES moved binds the
    # trace; a removed id or a changed ticker structure does not.
    trace, _, _ = _fresh_trace(tmp_path)
    base_kwargs = {"expected_source_sha": SOURCE_SHA,
                   "expected_config": dict(trace.config)}
    moved = [dict(r, last="1.5", bidPx="1.4", askPx="1.6",
                  volCcy24h="999", ts=str(NOW_MS + 3000))
             for r in trace.raw_tickers]
    expected = build_feed_completeness(
        trace.raw_instruments, moved,
        cycle_started_at_ms=trace.now_ms + 2000,
        instruments_received_at_ms=trace.now_ms + 2500,
        tickers_received_at_ms=trace.now_ms + 3000)
    assert expected["tickers_sha256"] != \
        trace.feed_completeness["tickers_sha256"]
    verdict = verify_trace_integrity(trace, expected_feed=expected,
                                     **base_kwargs)
    assert verdict["feed_status"] == "FEED_COMPLETE_BOUND"
    assert verdict["evidence_grade"] is True

    # Instrument row ORDER differs between independent OKX fetches
    # (proven 2026-12-08); shuffled instruments still bind, changed
    # instrument content does not.
    expected = build_feed_completeness(
        list(reversed(trace.raw_instruments)), moved,
        cycle_started_at_ms=trace.now_ms + 2000,
        instruments_received_at_ms=trace.now_ms + 2500,
        tickers_received_at_ms=trace.now_ms + 3000)
    verdict = verify_trace_integrity(trace, expected_feed=expected,
                                     **base_kwargs)
    assert verdict["feed_status"] == "FEED_COMPLETE_BOUND"
    changed = [dict(r, tickSz="999") for r in trace.raw_instruments]
    expected = build_feed_completeness(
        changed, moved,
        cycle_started_at_ms=trace.now_ms + 2000,
        instruments_received_at_ms=trace.now_ms + 2500,
        tickers_received_at_ms=trace.now_ms + 3000)
    verdict = verify_trace_integrity(trace, expected_feed=expected,
                                     **base_kwargs)
    assert verdict["feed_status"] == "FEED_COMPLETE_MISMATCH"

    # Historical trace with the legacy order-sensitive instruments
    # hash stays internally verifiable (auditor P1, PR #40).
    legacy = DecisionTrace.from_dict(trace.to_dict())
    legacy.feed_completeness = _rehashed(dict(
        trace.feed_completeness,
        instruments_sha256=_snapshot_hash(trace.raw_instruments)))
    verdict = verify_trace_integrity(legacy, **base_kwargs)
    assert "feed_completeness_mismatch" not in _verdict_kinds(verdict)

    for mutated in (moved[1:],
                    [dict(r, extraField="x") for r in moved],
                    [dict(r, last=1.5) for r in moved]):
        expected = build_feed_completeness(
            trace.raw_instruments, mutated,
            cycle_started_at_ms=trace.now_ms + 2000,
            instruments_received_at_ms=trace.now_ms + 2500,
            tickers_received_at_ms=trace.now_ms + 3000)
        verdict = verify_trace_integrity(trace, expected_feed=expected,
                                         **base_kwargs)
        assert verdict["feed_status"] == "FEED_COMPLETE_MISMATCH"
        assert verdict["evidence_grade"] is False


class _MissingTickerClient(UniverseClient):
    """One filler instrument (F000-USDT) with no ticker row."""

    def __init__(self):
        super().__init__()
        self.tickers = [t for t in self.tickers
                        if t["instId"] != "F000-USDT"]


def test_instrument_without_ticker_is_classified_not_rejected(tmp_path):
    # M01-34-04: a valid instrument with no ticker is LEGITIMATE per
    # the adapter contract — the pipeline records the per-symbol
    # ticker_unique gate as failed and the symbol is traced but never
    # a candidate. The feed is complete; the symbol is visibly
    # rejected per symbol, not silently dropped, and the feed check
    # must not reject the trace for it.
    trace, _, _ = _fresh_trace(tmp_path, client=_MissingTickerClient())
    assert check_feed_completeness(trace) == []
    verdict = verify_trace_integrity(
        trace, expected_source_sha=SOURCE_SHA,
        expected_config=dict(trace.config),
        expected_feed=dict(trace.feed_completeness))
    assert verdict["status"] == "REPRODUCIBLE"
    assert verdict["feed_status"] == "FEED_COMPLETE_BOUND"
    assert verdict["evidence_grade"] is True
    assert verdict["feed_relations"]["instruments_without_ticker"] == ["F000-USDT"]
    symbol = trace.symbol("F000-USDT")
    assert symbol is not None
    assert symbol.gate("ticker_unique") is not None
    assert symbol.gate("ticker_unique").passed is False
    assert symbol.decision == "blocked"


class _OrphanTickerClient(UniverseClient):
    """One ticker row (ORPHAN-USDT) with no instrument row."""

    def __init__(self):
        super().__init__()
        self.tickers = self.tickers + [
            _ticker("ORPHAN-USDT", volume=1_000_000)]


def test_ticker_without_instrument_is_classified_not_rejected(tmp_path):
    # M01-34-04: a ticker without an instrument is LEGITIMATE — the
    # pipeline only consults tickers for instruments in the feed, so
    # an orphan ticker is ignored (the tickers endpoint can return
    # instruments absent from the instruments response). It is
    # reported by the relation classification, not rejected, and no
    # SymbolTrace is invented for it.
    trace, _, _ = _fresh_trace(tmp_path, client=_OrphanTickerClient())
    assert check_feed_completeness(trace) == []
    verdict = verify_trace_integrity(
        trace, expected_source_sha=SOURCE_SHA,
        expected_config=dict(trace.config),
        expected_feed=dict(trace.feed_completeness))
    assert verdict["status"] == "REPRODUCIBLE"
    assert verdict["feed_status"] == "FEED_COMPLETE_BOUND"
    assert verdict["evidence_grade"] is True
    assert verdict["feed_relations"]["tickers_without_instrument"] == ["ORPHAN-USDT"]
    assert trace.symbol("ORPHAN-USDT") is None


def test_malformed_ids_are_classified_per_symbol_not_as_feed_failure(tmp_path):
    # M01-34-04: an id that is a non-empty string but does not match
    # <BASE>-USDT is a per-symbol rejection (symbol_format gate),
    # not a feed failure. The feed still declares it honestly.
    client = UniverseClient()
    client.instruments = client.instruments + [{
        "instId": "BTCUSDT", "instType": "SPOT", "baseCcy": "BTCUSDT",
        "quoteCcy": "USDT", "tickSz": "0.1", "lotSz": "0.001",
        "minSz": "0.001", "state": "live",
        "listTime": "1600000000000"}]
    client.tickers = client.tickers + [
        _ticker("BTCUSDT", volume=5_000_000)]
    trace, _, _ = _fresh_trace(tmp_path, client=client)
    assert check_feed_completeness(trace) == []
    assert classify_feed_relations(
        trace.raw_instruments, trace.raw_tickers)["malformed_ids"] == ["BTCUSDT"]
    symbol = trace.symbol("BTCUSDT")
    assert symbol is not None
    assert symbol.gate("symbol_format") is not None
    assert symbol.gate("symbol_format").passed is False
    assert symbol.decision == "blocked"


def test_feed_relations_classify_duplicates_and_unparseable(tmp_path):
    # M01-34-04: the classifier itself, on raw rows — duplicate ids
    # are conflicts, rows without a usable id are unparseable.
    trace, _, _ = _fresh_trace(tmp_path)
    rows = list(trace.raw_instruments) + [trace.raw_instruments[0]]
    rows = rows + [{"instType": "SPOT"}]
    tickers = list(trace.raw_tickers) + [trace.raw_tickers[1]]
    relations = classify_feed_relations(rows, tickers)
    assert relations["duplicate_instrument_ids"] == ["BTC-USDT"]
    assert relations["duplicate_ticker_ids"] == ["ETH-USDT"]
    assert relations["unparseable_instrument_rows"] == 1
    assert relations["unparseable_ticker_rows"] == 0
    assert relations["instruments_without_ticker"] == []
    assert relations["tickers_without_instrument"] == []


class _UnparseableClient(UniverseClient):
    """One instrument row and one ticker row with no usable instId."""

    def __init__(self):
        super().__init__()
        self.instruments = self.instruments + [
            {"instType": "SPOT", "state": "live"}]
        self.tickers = self.tickers + [
            {"bidPx": "99", "askPx": "99.1", "volCcy24h": "1000",
             "bidSz": "100", "askSz": "100", "ts": str(NOW_MS - 1000)}]


def test_feed_with_unparseable_rows_is_never_evidence_grade(tmp_path):
    # M01-34-05: a feed with rows the runtime could not identify gets
    # its own status, FEED_COMPLETE_UNPARSEABLE, and is never
    # evidence-grade — even with SHA + config bound and an expected
    # feed that matches. The record declares the anomaly honestly,
    # so the feed check itself passes; the anomaly is a feed claim,
    # not a decision mismatch, so the stored decisions still
    # reproduce. The same status applies with no expected feed at
    # all (it beats UNBOUND: the anomaly is known from the record).
    trace, state, result = _fresh_trace(
        tmp_path, client=_UnparseableClient())
    record = trace.feed_completeness
    assert record["unparseable_instrument_rows"] == 1
    assert record["unparseable_ticker_rows"] == 1
    assert check_feed_completeness(trace) == []

    verdict = verify_trace_integrity(
        trace, expected_source_sha=SOURCE_SHA,
        expected_config=dict(trace.config),
        expected_feed=dict(trace.feed_completeness))
    assert verdict["status"] == "REPRODUCIBLE"
    assert verdict["feed_status"] == "FEED_COMPLETE_UNPARSEABLE"
    assert verdict["evidence_grade"] is False
    assert verdict["feed_relations"]["unparseable_instrument_rows"] == 1
    assert verdict["feed_relations"]["unparseable_ticker_rows"] == 1

    verdict = verify_trace_integrity(trace)
    assert verdict["feed_status"] == "FEED_COMPLETE_UNPARSEABLE"
    assert verdict["evidence_grade"] is False

    cycle_id = result["decision_trace"]["cycle_id"]
    status = cycle_completion_status(state, cycle_id)
    assert status["feed_status"] == "FEED_COMPLETE_UNPARSEABLE"
    assert status["evidence_grade"] is False


def test_build_feed_completeness_rejects_uncomputable_input(tmp_path):
    # F-09: the builder is fail-closed. A feed that is not a list, a
    # row that is not a dict, a disallowed source/endpoint, or a
    # timing value that is not a positive int raises instead of
    # building a record from a structure that cannot be counted.
    trace, _, _ = _fresh_trace(tmp_path)
    good = _feed_kwargs(trace.now_ms)
    with pytest.raises(ValueError):
        build_feed_completeness("not-a-list", trace.raw_tickers, **good)
    with pytest.raises(ValueError):
        build_feed_completeness(trace.raw_instruments, None, **good)
    with pytest.raises(ValueError):
        build_feed_completeness(
            trace.raw_instruments + ["not-a-dict"], trace.raw_tickers,
            **good)
    with pytest.raises(ValueError):
        build_feed_completeness(
            trace.raw_instruments, trace.raw_tickers,
            source="binance", **good)
    with pytest.raises(ValueError):
        build_feed_completeness(
            trace.raw_instruments, trace.raw_tickers,
            instruments_endpoint="/other", **good)
    with pytest.raises(ValueError):
        build_feed_completeness(
            trace.raw_instruments, trace.raw_tickers,
            cycle_started_at_ms=True,
            instruments_received_at_ms=trace.now_ms,
            tickers_received_at_ms=trace.now_ms)
    with pytest.raises(ValueError):
        build_feed_completeness(
            trace.raw_instruments, trace.raw_tickers,
            cycle_started_at_ms="1796531507000",
            instruments_received_at_ms=trace.now_ms,
            tickers_received_at_ms=trace.now_ms)
    with pytest.raises(ValueError):
        build_feed_completeness(
            trace.raw_instruments, trace.raw_tickers,
            cycle_started_at_ms=0,
            instruments_received_at_ms=trace.now_ms,
            tickers_received_at_ms=trace.now_ms)


def test_feed_receipt_times_are_validated(tmp_path):
    # M01-34-06: each receipt must be at or after cycle start, and
    # both receipts within MAX_FEED_RECEIPT_SPREAD_MS of cycle start
    # and of each other — otherwise the two responses are not one
    # coherent snapshot and no record is built.
    trace, _, _ = _fresh_trace(tmp_path)
    now = trace.now_ms
    spread = MAX_FEED_RECEIPT_SPREAD_MS
    with pytest.raises(ValueError):
        build_feed_completeness(
            trace.raw_instruments, trace.raw_tickers,
            cycle_started_at_ms=now,
            instruments_received_at_ms=now - 1,
            tickers_received_at_ms=now)
    with pytest.raises(ValueError):
        build_feed_completeness(
            trace.raw_instruments, trace.raw_tickers,
            cycle_started_at_ms=now,
            instruments_received_at_ms=now,
            tickers_received_at_ms=now + spread + 1)
    with pytest.raises(ValueError):
        build_feed_completeness(
            trace.raw_instruments, trace.raw_tickers,
            cycle_started_at_ms=now,
            instruments_received_at_ms=now + spread + 1,
            tickers_received_at_ms=now)
    # Exactly at the bound is allowed: the tolerance is inclusive.
    record = build_feed_completeness(
        trace.raw_instruments, trace.raw_tickers,
        cycle_started_at_ms=now,
        instruments_received_at_ms=now,
        tickers_received_at_ms=now + spread)
    assert record["tickers_received_at_ms"] == now + spread


def test_runtime_stamps_each_response_receipt(tmp_path):
    # M01-34-06, runtime side: with a clock that advances 1 s per
    # call, the record stamps cycle start, instruments receipt, and
    # tickers receipt separately (run_once calls the clock exactly
    # three times: start, instruments, tickers).
    from datetime import timedelta

    calls = {"n": 0}

    def advancing_clock():
        value = NOW + timedelta(seconds=calls["n"])
        calls["n"] += 1
        return value

    state = StateStore(str(tmp_path / "trace.sqlite3"))
    policy = RuntimePolicy(bar="1H", candle_limit=100,
                           max_symbols_to_analyze=30,
                           min_quote_volume=1_000_000, max_spread_pct=.25,
                           min_volatility_pct=.2, max_volatility_pct=5,
                           min_listing_age_days=30, min_data_points=51,
                           fast_ema=3, slow_ema=5)
    runtime = ReadOnlyRuntime(UniverseClient(), state, policy=policy,
                              clock=advancing_clock,
                              source_sha="a26a70b700bce56860546fd56f796076023c4611")
    result = runtime.run_once()
    trace = _stored_trace(state, result)
    record = trace.feed_completeness
    assert record["cycle_started_at_ms"] == NOW_MS
    assert record["instruments_received_at_ms"] == NOW_MS + 1000
    assert record["tickers_received_at_ms"] == NOW_MS + 2000
    assert calls["n"] == 3


def test_feed_sha256_is_self_consistency_only_not_origin_authentication(tmp_path):
    # F-01 (residual, documented as a test): feed_sha256 is a
    # checksum of the record's own fields. A record built from
    # ENTIRELY FABRICATED rows — invented ids, never returned by OKX
    # — is well-formed and its hash verifies. That is by design: the
    # hash proves the record was not partially edited after it was
    # written, and authenticates NOTHING about where the data came
    # from. Origin is only established by Layer 2 (an independently
    # captured expected feed), never by this hash.
    from nebula.decision_trace import _feed_record_well_formed

    fabricated_instruments = [
        {"instId": "FAKE1-USDT", "instType": "SPOT", "state": "live",
         "quoteCcy": "USDT", "listTime": "1600000000000"},
        {"instId": "FAKE2-USDT", "instType": "SPOT", "state": "live",
         "quoteCcy": "USDT", "listTime": "1600000000000"}]
    fabricated_tickers = [
        _ticker("FAKE1-USDT", volume=10_000_000),
        _ticker("FAKE2-USDT", volume=9_000_000)]
    record = build_feed_completeness(
        fabricated_instruments, fabricated_tickers,
        **_feed_kwargs(NOW_MS))
    assert _feed_record_well_formed(record) is None
    # ...while a partial edit of the same record is caught, because
    # the hash binds the record's own fields.
    edited = dict(record, instrument_count=1)
    assert _feed_record_well_formed(edited) is not None


def test_self_supplied_expected_feed_proves_comparison_only_not_independence(tmp_path):
    # F-05 / M01-34-03 (trust boundary, stated as a test): passing
    # the trace's OWN feed record back as the expected feed proves
    # ONLY that the comparison logic works — identity matches, so
    # the feed binds and the trace reads evidence-grade HERE. It
    # must NEVER be cited as proof the feed was independently
    # captured: independence is a PROCEDURAL property (a feed record
    # captured separately at cycle time and stored apart from the
    # trace), not something verify_trace_integrity can establish
    # from the trace alone. Every other test in this file that uses
    # expected_feed=dict(trace.feed_completeness) uses the same
    # pattern for the same limited purpose — testing the comparison,
    # never vouching for independence.
    trace, _, _ = _fresh_trace(tmp_path)
    verdict = verify_trace_integrity(
        trace, expected_source_sha=SOURCE_SHA,
        expected_config=dict(trace.config),
        expected_feed=dict(trace.feed_completeness))
    assert verdict["feed_status"] == "FEED_COMPLETE_BOUND"
    assert verdict["evidence_grade"] is True
