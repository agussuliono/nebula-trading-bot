"""P1-B: wider malformed coverage for the two scanner bugs.

Bug 1 (allowlist guard): malformed instrument ids of many shapes —
None, int, list, nested dict — must be rejected/ignored exactly as
the base does for the shapes the base handles, and without an
exception for the shapes where the base crashes (unhashable ids).
Bug 2 (_safe_comparison): threshold data of the wrong type — strings,
None, special numerics, non-finite values, objects whose comparisons
raise — must exclude the candidate, never crash the ranking, and
never hide the rejection: the failed gate is recorded in the trace.

Cases the BASE handles identically live in the differential test
(tests/test_scanner_differential.py). Cases where the base CRASHES
live here, as head-only hardening tests: the head is deliberately
fail-closed where the base raised, and the divergence is documented,
not hidden.
"""
from decimal import Decimal

import pytest

from nebula.scanner import MarketCandidate, build_candidates, rank_candidates

NOW_MS = 1796531507000
THRESHOLDS = dict(min_quote_volume=1_000_000, max_spread_pct=0.25,
                  min_volatility_pct=0.2, max_volatility_pct=5.0,
                  min_listing_age_days=30, min_data_points=51)


def _candidate(inst_id="BTC-USDT", **overrides):
    row = dict(inst_id=inst_id, quote_volume=5_000_000, spread_pct=0.1,
               volatility_pct=2.0, listing_age_days=365, data_points=80)
    row.update(overrides)
    return MarketCandidate(**row)


class _RaisingFloat(float):
    """A float whose comparisons raise (simulates conversion failure)."""

    _exc = ValueError

    def __ge__(self, other):
        raise self._exc("bad conversion")

    def __le__(self, other):
        raise self._exc("bad conversion")


def _raising_float(exc):
    return type(f"_Raising{exc.__name__}", (_RaisingFloat,), {"_exc": exc})


# --- Bug 1: unhashable instrument ids (the base crashes: TypeError) ---

@pytest.mark.parametrize("bad_id", [["BTC-USDT"], {"base": "BTC"}])
def test_rank_unhashable_inst_id_is_rejected_without_exception(bad_id):
    rejections = []
    trace = []
    out = rank_candidates([_candidate(bad_id), _candidate()],
                          rejections=rejections, trace=trace, **THRESHOLDS)
    # The malformed item is excluded; the valid item is unaffected.
    assert [c.inst_id for c in out] == ["BTC-USDT"]
    # A malformed id never reaches the allowlist check and never
    # produces an allowlist rejection.
    assert rejections == []
    record = next(r for r in trace if r["instrument"] == bad_id)
    assert record["gates"][0].gate == "allowlist"
    assert record["gates"][0].passed is None
    # The item is excluded by the duplicate and well-formed gates;
    # the threshold gates still evaluate its (valid) numbers.
    assert next(g for g in record["gates"]
                if g.gate == "duplicate_candidate").passed is False
    assert next(g for g in record["gates"]
                if g.gate == "candidate_well_formed").passed is False


# --- Bug 2: wrong-typed threshold data (the base crashes in isfinite) ---

@pytest.mark.parametrize("bad_volume", ["5000000", None, 10 ** 400])
def test_rank_wrong_typed_volume_is_rejected_without_exception(bad_volume):
    rejections = []
    out = rank_candidates([_candidate(quote_volume=bad_volume),
                           _candidate("ETH-USDT")],
                          rejections=rejections, **THRESHOLDS)
    assert [c.inst_id for c in out] == ["ETH-USDT"]
    assert rejections == []


@pytest.mark.parametrize("field,gate_name",
                         [("quote_volume", "quote_volume"),
                          ("spread_pct", "spread"),
                          ("volatility_pct", "volatility")])
def test_rank_value_error_from_comparison_excludes_candidate(field, gate_name):
    bad = _raising_float(ValueError)(5.0 if field != "spread_pct" else 0.1)
    trace = []
    out = rank_candidates([_candidate(**{field: bad}), _candidate("ETH-USDT")],
                          trace=trace, **THRESHOLDS)
    assert [c.inst_id for c in out] == ["ETH-USDT"]
    record = next(r for r in trace if r["instrument"] == "BTC-USDT")
    gate = next(g for g in record["gates"] if g.gate == gate_name)
    assert gate.passed is False


@pytest.mark.parametrize("field", ["quote_volume", "spread_pct",
                                   "volatility_pct"])
def test_rank_unexpected_exception_is_recorded_not_hidden(field):
    # An unexpected exception type from a comparison must not abort
    # the ranking and must not vanish: the item is excluded AND the
    # failure is recorded as a gate, so the rejection is visible.
    bad = _raising_float(RuntimeError)(5.0 if field != "spread_pct" else 0.1)
    trace = []
    out = rank_candidates([_candidate(**{field: bad}), _candidate("ETH-USDT")],
                          trace=trace, **THRESHOLDS)
    assert [c.inst_id for c in out] == ["ETH-USDT"]
    record = next(r for r in trace if r["instrument"] == "BTC-USDT")
    failed = next(g for g in record["gates"]
                  if g.gate == "candidate_well_formed")
    assert failed.passed is False
    assert "RuntimeError" in failed.reason


def test_rank_special_numeric_types_still_work():
    # Decimal and Fraction are real numbers: a well-formed Decimal
    # candidate ranks normally (the base accepts it too).
    from fractions import Fraction

    out = rank_candidates(
        [_candidate(quote_volume=Decimal("5000000")),
         _candidate("ETH-USDT", quote_volume=Fraction(4_000_000, 1))],
        **THRESHOLDS)
    assert [c.inst_id for c in out] == ["BTC-USDT", "ETH-USDT"]


def test_rank_non_finite_values_are_excluded():
    out = rank_candidates(
        [_candidate(quote_volume=float("nan")),
         _candidate("ETH-USDT", spread_pct=float("inf")),
         _candidate("SOL-USDT", volatility_pct=float("nan"))],
        **THRESHOLDS)
    assert out == []


def test_build_malformed_inst_ids_are_ignored_without_exception():
    def _instrument(inst_id):
        return {"instId": inst_id, "instType": "SPOT", "baseCcy": "BTC",
                "quoteCcy": "USDT", "state": "live",
                "listTime": "1600000000000"}

    def _ticker(inst_id):
        return {"instId": inst_id, "bidPx": "99", "askPx": "99.1",
                "volCcy24h": "5000000", "bidSz": "100", "askSz": "100",
                "ts": str(NOW_MS - 1000), "last": "99.05"}

    rejections = []
    trace = []
    out = build_candidates(
        [_instrument("BTC-USDT"), _instrument(None), _instrument(123),
         _instrument(["BTC-USDT"]), _instrument({"base": "BTC"})],
        [_ticker("BTC-USDT")],
        now_ms=NOW_MS, rejections=rejections, trace=trace, top_n=30)
    assert [c.inst_id for c in out] == ["BTC-USDT"]
    assert rejections == []
    # Every distinct instrument id got a trace record, including the
    # malformed ones — none of them silently vanished.
    assert {r["instrument"] for r in trace} == {
        "BTC-USDT", "123", "['BTC-USDT']", "{'base': 'BTC'}"}
