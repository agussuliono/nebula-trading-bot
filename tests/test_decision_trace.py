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
    DecisionTrace, candles_sha256, check_gate_completeness,
    compare_decisions, cycle_completion_status, is_valid_source_sha,
    replay_decisions, replay_pipeline, verify_metrics,
    verify_trace_integrity,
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
    # config_mismatch kind. Honest limit: a config change that alters
    # NO decision is not detectable from the trace alone — the config
    # is pinned in the trace for the reader to compare against the
    # known policy, it is not self-authenticating.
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
    # complete — and the trace is evidence-grade.
    (tmp_path / "a").mkdir()
    runtime, state = _runtime(tmp_path / "a", UniverseClient())
    result = runtime.run_once()
    cycle_id = result["decision_trace"]["cycle_id"]
    assert result["decision_trace"]["evidence_status"] == "evidence"
    assert cycle_completion_status(state, cycle_id) == {
        "cycle_id": cycle_id, "trace_recorded": True,
        "trace_corrupt": False, "event_recorded": True,
        "evidence_valid": True, "complete": True,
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
    (tmp_path / "c").mkdir()
    state3 = StateStore(str(tmp_path / "c" / "legacy.sqlite3"))
    state3.record_event("runtime_cycle_completed", None, {
        "decision_trace_cycle_id": "legacy-cycle", "bar": "1H"})
    status3 = cycle_completion_status(state3, "legacy-cycle")
    assert status3 == {
        "cycle_id": "legacy-cycle", "trace_recorded": False,
        "trace_corrupt": False, "event_recorded": True,
        "evidence_valid": False, "complete": False,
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


# ---------------------------------------------------------------------------
# Historical XLM fixture: anchor values from verified 2026-12-06 evidence.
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


class HistoricalXLMClient:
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


def test_historical_xlm_anchor_values_replay(tmp_path):
    xlm_candles = _rows_from_closes(_xlm_closes_with_margin())
    state = StateStore(str(tmp_path / "xlm.sqlite3"))
    policy = RuntimePolicy(bar="1H", candle_limit=200, max_symbols_to_analyze=30,
                           min_quote_volume=1_000_000, max_spread_pct=.25,
                           min_volatility_pct=.2, max_volatility_pct=5,
                           min_listing_age_days=30, min_data_points=51,
                           fast_ema=20, slow_ema=50)
    runtime = ReadOnlyRuntime(HistoricalXLMClient(xlm_candles), state,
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
