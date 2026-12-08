"""Full per-symbol decision trace for one read-only runtime cycle (M-01).

Why this module exists: the 2026-12-06 controlled cycle proved that the
runtime could analyse a symbol (XLM-USDT) and exclude it without recording
*which* gate excluded it. The state only kept the 27 eligible signals and
cycle counts, so the exclusion cause had to be reconstructed from public
data after the fact — and two candidate causes (top-30 ticker-volume rank
and runtime spread) could not be distinguished from the records.

A DecisionTrace closes that gap. For every instrument in the market feed
it records:

- the prefilter universe: ticker value, volume rank over all live Spot
  USDT instruments, and the top-30 outcome, including symbols that never
  reach analysis (the exact class of evidence that was missing for XLM);
- every gate result for every analysed symbol — all of them, not just the
  first failure — with the measured value, the threshold, and the
  comparison rule;
- the EMA20/50 detail (values at the last two closed candles) behind the
  signal, plus the raw ticker / instrument / candle rows the metrics were
  computed from, so the decision can be replayed deterministically;
- the commit SHA, the full runtime-policy configuration, the allowlist
  version and its hash, so the trace is tied to the exact code and
  configuration that produced it.

Reproduction contract
---------------------
``replay_decisions(trace)`` recomputes each symbol's eligible/blocked
decision from the stored gate values and the stored configuration only —
no re-fetch, no live data. ``verify_metrics(trace)`` recomputes the
metric values themselves (spread, volume, listing age, data points,
volatility, EMA) from the stored raw rows and compares them with the
stored gate values. A trace is reproducible when both checks report no
mismatch: the decision follows from the values, and the values follow
from the snapshot. The raw snapshot is what makes this stronger than the
2026-12-06 reconstruction, where the ticker volume and runtime spread
could not be recovered from any public source.

``replay_pipeline`` goes one step further (F-01): it re-runs the actual
pipeline — ``build_candidates``, the candle stage, ``rank_candidates``
and the configured signal detail function — from the raw feed stored
in the trace header, and ``compare_decisions`` diffs the replayed trace
against the stored one. ``verify_trace_integrity`` is the single choke
point that combines the replay, the metric verification (including the
candle SHA-256 check, F-02, and the full signal action/reason/
candle-timestamp recompute, F-03), the per-stage required-gate contract
(F-04/F-09) and
the source-SHA validity check (F-06). Any mandatory check that cannot
run — a missing raw snapshot, missing candles for an analysed symbol, an
unparseable configuration — makes the result NOT_REPRODUCIBLE, never
a silent PASS. The older ``replay_decisions`` remains as an internal
consistency check, but it is no longer the claim of independent
reproduction.

Feed completeness (PR #34): the manifest proves the stored rows are
internally consistent, not that the snapshot is complete against the
universe the exchange returned — a trace reconstructed from a partial
feed (29 of 156 instruments) used to pass as REPRODUCIBLE. Every trace
therefore also carries a feed-completeness record, built by the runtime
from the raw feed as received, declaring the full universe (counts,
full id sets, row hashes, provenance). The verifier enforces it before
any replay, and evidence grade additionally requires the feed to be
bound to an independently captured expected feed. See
``build_feed_completeness`` and ``check_feed_completeness``.

Two different volume ranks (F-08)
----------------------------------
Do not confuse them; they answer different questions over different
universes:

- ``volume_rank_prefilter`` — the ticker-volume rank of a symbol over
  the FULL live Spot USDT market universe, computed BEFORE the
  allowlist is applied. It is informational only: it answers "would
  this symbol have survived the historical top-30 cut over the full
  universe?" (the 2026-12-06 XLM question). It never changes candidacy.
- ``volume_rank_analysis`` — the volume rank of a candidate over the
  ALLOWLISTED candidate set, computed AFTER the prefilter, and the one
  the applied top-N cut (``max_symbols_to_analyze``) actually enforces.
  A symbol beyond this cut is recorded blocked at the "universe" stage.

Storage: the trace is persisted by ``StateStore.store_decision_trace``
in the ``decision_traces`` / ``decision_trace_symbols`` tables (additive
migration; a legacy database without a trace reads back as "not
recorded", never as a decision). The runtime persists the trace
fail-closed: if the store fails, the cycle aborts without a
``runtime_cycle_completed`` event, so no cycle can claim a trace that
was never stored.
"""
from dataclasses import dataclass, field
import hashlib
import json
import math
import re
import uuid


# Comparison rules understood by replay_decisions(). Every eligibility
# gate stores one of these; "info" marks a recorded value that is not an
# eligibility gate (for example the EMA signal, where hold is still
# eligible, and the prefilter volume rank, which is diagnostic in the
# allowlist era — the applied top-30 gate is volume_rank_analysis).
COMPARISON_GTE = ">="
COMPARISON_LTE = "<="
COMPARISON_RANGE = "range"
COMPARISON_BOOL = "bool"
COMPARISON_INFO = "info"


@dataclass(frozen=True)
class GateResult:
    """One evaluated gate: measured value, threshold, rule, outcome."""

    gate: str
    passed: bool | None  # None = informational, not an eligibility gate
    value: object = None
    threshold: object = None
    comparison: str = COMPARISON_INFO
    reason: str = ""

    def to_dict(self) -> dict:
        return {
            "gate": self.gate,
            "passed": self.passed,
            "value": self.value,
            "threshold": self.threshold,
            "comparison": self.comparison,
            "reason": self.reason,
        }

    @classmethod
    def from_dict(cls, raw: dict) -> "GateResult":
        return cls(
            gate=str(raw["gate"]),
            passed=raw.get("passed"),
            value=raw.get("value"),
            threshold=raw.get("threshold"),
            comparison=str(raw.get("comparison", COMPARISON_INFO)),
            reason=str(raw.get("reason", "")),
        )


def _recompute_gate(gate: GateResult) -> bool | None:
    """Re-evaluate one gate from its stored value and threshold.

    A value that cannot be compared (a string where a number belongs,
    an exotic type) is uncomputable, never a crash: the gate is
    reported as not passed. A verifier must never crash on the trace
    it is checking — a tampered gate must produce a mismatch, not an
    exception.
    """
    if gate.comparison == COMPARISON_INFO or gate.passed is None:
        return None
    try:
        if gate.comparison == COMPARISON_GTE:
            return gate.value is not None and gate.threshold is not None and gate.value >= gate.threshold
        if gate.comparison == COMPARISON_LTE:
            return gate.value is not None and gate.threshold is not None and gate.value <= gate.threshold
        if gate.comparison == COMPARISON_RANGE:
            return (
                gate.value is not None
                and isinstance(gate.threshold, (list, tuple))
                and len(gate.threshold) == 2
                and gate.threshold[0] <= gate.value <= gate.threshold[1]
            )
        if gate.comparison == COMPARISON_BOOL:
            return gate.value is True
    except (TypeError, ValueError, OverflowError):
        return False
    return False


@dataclass
class SymbolTrace:
    """The complete decision record for one instrument in one cycle."""

    instrument: str
    stage: str  # prefilter | universe | analysis | ranked
    decision: str  # eligible | blocked
    reasons: list[str] = field(default_factory=list)
    gates: list[GateResult] = field(default_factory=list)
    # Raw snapshot rows the metrics were computed from (None when the
    # symbol never reached that stage). Stored so replay needs no re-fetch.
    instrument_row: dict | None = None
    ticker_row: dict | None = None
    candles: list | None = None
    candles_sha256: str | None = None

    def to_dict(self) -> dict:
        return {
            "instrument": self.instrument,
            "stage": self.stage,
            "decision": self.decision,
            "reasons": list(self.reasons),
            "gates": [g.to_dict() for g in self.gates],
            "instrument_row": self.instrument_row,
            "ticker_row": self.ticker_row,
            "candles": self.candles,
            "candles_sha256": self.candles_sha256,
        }

    @classmethod
    def from_dict(cls, raw: dict) -> "SymbolTrace":
        return cls(
            instrument=str(raw["instrument"]),
            stage=str(raw["stage"]),
            decision=str(raw["decision"]),
            reasons=list(raw.get("reasons") or []),
            gates=[GateResult.from_dict(g) for g in raw.get("gates") or []],
            instrument_row=raw.get("instrument_row"),
            ticker_row=raw.get("ticker_row"),
            candles=raw.get("candles"),
            candles_sha256=raw.get("candles_sha256"),
        )

    def gate(self, name: str) -> GateResult | None:
        for item in self.gates:
            if item.gate == name:
                return item
        return None


def _snapshot_hash(rows) -> str:
    """Canonical SHA-256 of a raw feed list (order-sensitive, key-sorted)."""
    payload = json.dumps(
        rows, sort_keys=True, separators=(",", ":"), default=str).encode()
    return hashlib.sha256(payload).hexdigest()


def build_snapshot_manifest(raw_instruments, raw_tickers, symbols) -> dict:
    """Completeness manifest for the raw feed a trace claims to replay (R-01).

    The manifest pins, at trace-build time, everything the replay
    needs to be *complete* — not just the decisions: how many raw rows
    there were, their hashes, which symbols have an instrument row, a
    ticker row, and a trace record, and where the feed is ambiguous
    (duplicates, rows without an id, tickers without instruments).
    ``check_snapshot_manifest`` recomputes this from the stored rows
    and compares it with the stored copy: deleting, adding, or editing
    one raw row changes a count, a hash, or a mapping entry, so the
    tampered trace cannot replay clean. The manifest is a consistency
    check inside the trace, not a signature — it cannot catch a
    forger who rewrites the manifest to match tampered rows — but it
    does catch every accidental or partial loss of the snapshot.

    Rows that are not dicts, or dicts without a non-empty string
    ``instId``, cannot be mapped to a symbol; they are counted under
    ``unparseable_*_rows`` and must never be read as a symbol.
    """
    from collections import Counter

    instruments = [r for r in (raw_instruments or []) if isinstance(r, dict)]
    tickers = [r for r in (raw_tickers or []) if isinstance(r, dict)]
    inst_ids = [r.get("instId") for r in instruments]
    tick_ids = [r.get("instId") for r in tickers]
    inst_id_strs = [i for i in inst_ids if isinstance(i, str) and i]
    tick_id_strs = [i for i in tick_ids if isinstance(i, str) and i]
    inst_counts = Counter(inst_id_strs)
    tick_counts = Counter(tick_id_strs)
    trace_ids = {s.instrument for s in (symbols or [])}
    mapping = {}
    for inst_id in sorted(set(inst_id_strs)):
        mapping[inst_id] = {
            "instrument_rows": inst_counts[inst_id],
            "ticker_rows": tick_counts.get(inst_id, 0),
            "has_trace": inst_id in trace_ids,
        }
    manifest = {
        "raw_instrument_count": len(raw_instruments or []),
        "raw_ticker_count": len(raw_tickers or []),
        "unparseable_instrument_rows":
            len(raw_instruments or []) - len(inst_id_strs),
        "unparseable_ticker_rows":
            len(raw_tickers or []) - len(tick_id_strs),
        "raw_instruments_sha256": _snapshot_hash(raw_instruments or []),
        "raw_tickers_sha256": _snapshot_hash(raw_tickers or []),
        "duplicate_instrument_ids": sorted(
            i for i, n in inst_counts.items() if n > 1),
        "duplicate_ticker_ids": sorted(
            i for i, n in tick_counts.items() if n > 1),
        "instruments_without_ticker": sorted(
            i for i in set(inst_id_strs) if tick_counts.get(i, 0) == 0),
        "tickers_without_instrument": sorted(
            i for i in set(tick_id_strs) if inst_counts.get(i, 0) == 0),
        "symbols_without_trace": sorted(
            i for i in set(inst_id_strs) if i not in trace_ids),
        "trace_symbols_without_instrument": sorted(
            i for i in trace_ids if i not in set(inst_id_strs)),
        "mapping": mapping,
    }
    manifest["manifest_sha256"] = _snapshot_hash(
        {k: v for k, v in manifest.items()})
    return manifest


def check_snapshot_manifest(trace: "DecisionTrace") -> list[dict]:
    """Verify the stored snapshot manifest against the stored rows.

    Recomputes the manifest from the trace's own raw feed and symbol
    list and compares it field by field with the stored copy. A
    missing manifest, a deleted/added/edited raw row, a duplicate, or
    a symbol with no trace representation is a mismatch. Must run
    BEFORE any replay comparison: the replay can only be trusted when
    the snapshot it replays is provably the one the trace claims.
    """
    stored = trace.snapshot_manifest or {}
    if not stored:
        return [{
            "instrument": None, "kind": "snapshot_manifest_missing",
            "stored": None, "replayed": None,
            "detail": "trace carries no snapshot manifest; the raw feed "
                      "cannot be proven complete",
        }]
    recomputed = build_snapshot_manifest(
        trace.raw_instruments, trace.raw_tickers, trace.symbols)
    mismatches = []
    for key in sorted(set(stored) | set(recomputed)):
        if key == "manifest_sha256":
            continue
        if stored.get(key) != recomputed.get(key):
            mismatches.append({
                "instrument": None, "kind": "snapshot_manifest_mismatch",
                "stored": stored.get(key), "replayed": recomputed.get(key),
                "detail": f"snapshot manifest field {key!r} differs from "
                          "the stored raw feed",
            })
    if stored.get("manifest_sha256") != recomputed.get("manifest_sha256"):
        mismatches.append({
            "instrument": None, "kind": "snapshot_manifest_mismatch",
            "stored": stored.get("manifest_sha256"),
            "replayed": recomputed.get("manifest_sha256"),
            "detail": "snapshot manifest hash differs from the stored raw feed",
        })
    return mismatches


# ---------------------------------------------------------------------------
# Feed completeness (M-01 verifier hardening, PR #34).
#
# The snapshot manifest (R-01) proves the stored rows are internally
# consistent — it cannot prove the snapshot is COMPLETE against the
# universe the exchange actually returned. A trace reconstructed from
# a partial feed (29 of 156 instruments) carries a manifest that is
# perfectly consistent with its own 29 rows, so the old verifier
# blessed it REPRODUCIBLE and evidence-grade. That is the material
# hole this closes.
#
# The fix has two layers, mirroring the config (R-03) and SHA (R-04)
# provenance splits:
#
# Layer 1 — a feed-completeness record, built by the runtime at
# trace-build time from the raw feed AS RECEIVED, before any
# filtering, and stored as its own claim in the trace (not recomputed
# from the rows being re-checked). It pins the feed's provenance
# (source, endpoints, fetch time), its size, the FULL sorted identity
# of every instrument and ticker received, and the hashes of the raw
# rows. ``check_feed_completeness`` enforces it before any replay:
# the record must exist and be well-formed; the stored rows must be
# exactly the feed it declares; and every declared instrument must
# have a SymbolTrace — a missing symbol is fail-closed. A trace whose
# rows or symbols were truncated after the build therefore fails,
# because the build-time record still declares the full feed.
#
# Layer 2 — binding to an independently captured feed. The record
# alone cannot catch a reconstruction that was built from scratch
# from a partial feed and wrote a self-consistent record for its own
# 29 rows: that trace is internally reproducible, and the verifier
# says so honestly — but its feed is UNBOUND and it is never
# evidence-grade. Only an ``expected_feed`` supplied by the caller
# (the complete OKX response identity, captured independently at
# cycle time) binds it: a mismatch is NOT_REPRODUCIBLE. Evidence
# grade therefore requires the feed to be bound, exactly as it
# already required a bound config and a bound source SHA.
#
# Threat-model boundary, stated plainly: this is a completeness
# proof, not a signature. A forger who knows the full 156-id
# universe and rewrites rows, symbols, manifest AND feed record to
# match could still fabricate a consistent trace; catching that
# needs an external signature or a separately stored digest, which
# is out of scope here. What this closes is every partial trace
# that cannot produce the full feed identity: truncation after the
# build, missing symbols, and any reconstruction presented without
# an independently captured complete feed.
#
# No universe size is hardcoded anywhere here: the expected universe
# always comes from the feed record stored in the trace itself (or
# from the caller-supplied expected feed). A 100- or 200-instrument
# cycle verifies by the same code path as a 156-instrument one.
#
# PR #34 audit round 2 (M01-34-01/02/04/05/06, F-09, F-01, F-05):
# the record now also (a) detects duplicate instrument/ticker ids —
# a record declaring duplicates is rejected outright, because the
# old set() silently erased them before validation; (b) binds the
# full provenance (source, both endpoints, per-response receipt
# times) into the expected-feed identity, and only allows the values
# of the OKX adapter actually in use; (c) classifies the
# instrument/ticker relation explicitly (see
# ``classify_feed_relations``) instead of assuming every ticker has
# an instrument; (d) gives a feed with unparseable rows its own
# status, FEED_COMPLETE_UNPARSEABLE, which is never evidence-grade;
# (e) records when each response was actually received
# (``cycle_started_at_ms`` / ``instruments_received_at_ms`` /
# ``tickers_received_at_ms``) instead of one ``fetched_at_ms`` taken
# from the cycle clock. The receipt spread is bounded by
# MAX_FEED_RECEIPT_SPREAD_MS: each public read is at most 3 attempts
# x 10 s timeout + <=0.75 s backoff (~31 s), so 60 s covers the
# worst-case transport while still requiring the two responses to be
# one coherent snapshot.
#
# PR #34 round 3 (F-10): the record's anomaly metadata is never
# trusted from the record itself. ``check_feed_completeness``
# recomputes the six anomaly fields (duplicate ids/rows and
# unparseable rows, per feed) from the stored raw rows and rejects
# any field that differs (``feed_anomaly_metadata_mismatch``) before
# any replay — because a record that hides a duplicate by inflating
# the unparseable count, with ``feed_sha256`` rebuilt, was internally
# consistent and passed every earlier check.
#
# PR #34 round 3 P2: the feed label itself is computed from the
# same recomputed source. ``verify_trace_integrity`` counts the
# unparseable rows from the raw rows (never from the record's
# declaration) and reports FEED_COMPLETE_MISMATCH whenever the
# feed-completeness check fails — precedence MISMATCH >
# UNPARSEABLE > BOUND/UNBOUND — so a lying record can no longer
# earn a BOUND or UNBOUND label while its verdict is
# NOT_REPRODUCIBLE.
#
# ``feed_sha256`` is a checksum of the record's own fields only. It
# proves the record was not partially edited after it was written;
# it authenticates NOTHING about where the data came from. A
# self-consistent record built from fabricated rows verifies its own
# hash — that is by design, and it is why evidence grade additionally
# requires an independently captured expected feed (Layer 2). No
# claim anywhere in this module presents ``feed_sha256`` as proof of
# origin.
# ---------------------------------------------------------------------------

# The only feed source and endpoints the OKX adapter in use may claim.
# A record naming anything else is malformed: the verifier only knows
# how to vouch for this adapter's responses.
_ALLOWED_FEED_SOURCES = ("okx",)
_ALLOWED_INSTRUMENTS_ENDPOINTS = ("/api/v5/public/instruments",)
_ALLOWED_TICKERS_ENDPOINTS = ("/api/v5/market/tickers",)
# Maximum gap (ms) between cycle start and each response receipt, and
# between the two receipts. See the module docstring for the grounding.
MAX_FEED_RECEIPT_SPREAD_MS = 60_000

# Expected-feed identity (auditor decision 2026-12-08, alternative c):
# structural exact-match across two independent fetches. Counts, id
# sets, the raw instruments hash, and the ticker STRUCTURAL
# fingerprint must match exactly; dynamic ticker values (prices,
# volumes, timestamps) and receipt times legitimately differ between
# fetches seconds apart, so the raw tickers hash stays an internal
# snapshot-integrity check only and receipt times are validated by
# proximity (MAX_FEED_RECEIPT_SPREAD_MS), never exact equality.
_FEED_IDENTITY_FIELDS = (
    "source", "instruments_endpoint", "tickers_endpoint",
    "instrument_count", "ticker_count",
    "unparseable_instrument_rows", "unparseable_ticker_rows",
    "instrument_ids", "ticker_ids",
    "instruments_sha256", "tickers_structural_sha256",
)


def _instruments_hash(rows) -> str:
    """Order-insensitive hash of instrument rows.

    OKX returns the same instrument set in different row order
    between independent fetches (proven 2026-12-08: identical rows,
    different order), so the cross-fetch binding sorts by instId
    first. Content changes still change the hash.
    """
    ordered = sorted(
        rows if isinstance(rows, list) else [],
        key=lambda r: (r.get("instId") if isinstance(r, dict)
                       and isinstance(r.get("instId"), str) else "",
                       json.dumps(r, sort_keys=True,
                                  separators=(",", ":"), default=str)))
    return _snapshot_hash(ordered)


def _tickers_structural_hash(rows) -> str:
    """Fingerprint of ticker row STRUCTURE, tolerant of market moves.

    Per row: instId, instType, the exact field set, and each field's
    type — never a dynamic value. Detects added/removed/duplicated
    ids, missing fields, wrong types, and schema changes across two
    independent fetches, while price/volume/timestamp movement
    between those fetches does not break the binding.
    """
    normalized = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            normalized.append({"__non_dict__": type(row).__name__})
            continue
        normalized.append({
            "instId": row.get("instId")
                      if isinstance(row.get("instId"), str) else None,
            "instType": row.get("instType")
                        if isinstance(row.get("instType"), str) else None,
            "fields": sorted(str(k) for k in row),
            "types": {str(k): type(v).__name__
                      for k, v in sorted(row.items(),
                                         key=lambda kv: str(kv[0]))},
        })
    normalized.sort(key=lambda r: (
        r.get("instId") or "",
        json.dumps(r, sort_keys=True, separators=(",", ":"))))
    return _snapshot_hash(normalized)


def _valid_ms(value) -> bool:
    """A usable millisecond timestamp: a real int, never a bool."""
    return isinstance(value, int) and not isinstance(value, bool) \
        and value > 0


def _id_list(value) -> list[str]:
    """Sorted unique non-empty string ids from raw rows, or [] for bad input."""
    if not isinstance(value, list):
        return []
    return sorted({r["instId"] for r in value
                   if isinstance(r, dict)
                   and isinstance(r.get("instId"), str) and r["instId"]})


def _duplicate_ids(rows: list) -> tuple[list[str], int]:
    """(sorted ids appearing more than once, extra rows beyond the first).

    The id SET erases duplicates, so this must be computed from the
    raw rows before any set() is taken (M01-34-01).
    """
    counts: dict[str, int] = {}
    for row in rows:
        if isinstance(row, dict) and isinstance(row.get("instId"), str) \
                and row["instId"]:
            counts[row["instId"]] = counts.get(row["instId"], 0) + 1
    dup_ids = sorted(i for i, c in counts.items() if c > 1)
    dup_rows = sum(c - 1 for c in counts.values() if c > 1)
    return dup_ids, dup_rows


def _unparseable_rows(rows: list) -> int:
    """Rows carrying no usable instId: not a dict, or the id missing,
    empty, or not a string. Same predicate ``classify_feed_relations``
    uses (F-10): the count must be recomputed from the raw rows,
    never trusted from the record."""
    return sum(
        1 for r in rows
        if not isinstance(r, dict)
        or not isinstance(r.get("instId"), str) or not r["instId"])


def build_feed_completeness(raw_instruments, raw_tickers, *,
                            source="okx",
                            cycle_started_at_ms,
                            instruments_received_at_ms,
                            tickers_received_at_ms,
                            instruments_endpoint="/api/v5/public/instruments",
                            tickers_endpoint="/api/v5/market/tickers") -> dict:
    """Feed-completeness record for one cycle, built at receive time.

    Pins what the runtime actually received from the exchange before
    any filtering: the provenance (source, endpoints, per-response
    receipt times), the row counts, the FULL sorted identity of every
    instrument and ticker row, and the canonical hashes of the raw
    rows. ``feed_sha256`` binds the record's own fields, so a
    partially edited record is detectable without trusting any single
    field — it is a self-consistency checksum only, NOT proof that
    the data came from OKX (see the module docstring).

    Fail-closed input validation (F-09): both feeds must be lists and
    every row a dict — anything else raises ValueError instead of
    building a record from a structure that cannot be counted
    consistently. Rows that are dicts but carry no usable ``instId``
    are not structural errors: they are counted as unparseable rows
    (M01-34-05) and the record is built, so the verifier can give the
    feed its FEED_COMPLETE_UNPARSEABLE status. Duplicate ids are
    detected and recorded, never silently erased by a set(): a record
    declaring duplicates is rejected by ``_feed_record_well_formed``.
    Timing must be real ints (never bools), each receipt at or after
    cycle start, and both receipts within
    MAX_FEED_RECEIPT_SPREAD_MS of cycle start and of each other —
    otherwise the two responses are not one coherent snapshot and no
    record is built.
    """
    if not isinstance(raw_instruments, list) \
            or not isinstance(raw_tickers, list):
        raise ValueError("instruments and tickers must be lists")
    for rows, name in ((raw_instruments, "instrument"),
                       (raw_tickers, "ticker")):
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError(f"{name} rows must be dicts")
    if source not in _ALLOWED_FEED_SOURCES:
        raise ValueError(f"feed source {source!r} is not an allowed OKX adapter source")
    if instruments_endpoint not in _ALLOWED_INSTRUMENTS_ENDPOINTS:
        raise ValueError(f"instruments endpoint {instruments_endpoint!r} is not allowed")
    if tickers_endpoint not in _ALLOWED_TICKERS_ENDPOINTS:
        raise ValueError(f"tickers endpoint {tickers_endpoint!r} is not allowed")
    for name, value in (
            ("cycle_started_at_ms", cycle_started_at_ms),
            ("instruments_received_at_ms", instruments_received_at_ms),
            ("tickers_received_at_ms", tickers_received_at_ms)):
        if not _valid_ms(value):
            raise ValueError(f"{name} must be a positive integer (not a bool)")
    if instruments_received_at_ms < cycle_started_at_ms:
        raise ValueError("instruments_received_at_ms precedes cycle start")
    if tickers_received_at_ms < cycle_started_at_ms:
        raise ValueError("tickers_received_at_ms precedes cycle start")
    if abs(instruments_received_at_ms - tickers_received_at_ms) \
            > MAX_FEED_RECEIPT_SPREAD_MS:
        raise ValueError("instrument and ticker receipts are too far apart "
                         "to be one coherent snapshot")
    if instruments_received_at_ms - cycle_started_at_ms \
            > MAX_FEED_RECEIPT_SPREAD_MS:
        raise ValueError("instruments receipt is too far after cycle start")
    if tickers_received_at_ms - cycle_started_at_ms \
            > MAX_FEED_RECEIPT_SPREAD_MS:
        raise ValueError("tickers receipt is too far after cycle start")
    inst_ids = _id_list(raw_instruments)
    tick_ids = _id_list(raw_tickers)
    dup_inst_ids, dup_inst_rows = _duplicate_ids(raw_instruments)
    dup_tick_ids, dup_tick_rows = _duplicate_ids(raw_tickers)
    record = {
        "source": str(source),
        "instruments_endpoint": str(instruments_endpoint),
        "tickers_endpoint": str(tickers_endpoint),
        "cycle_started_at_ms": int(cycle_started_at_ms),
        "instruments_received_at_ms": int(instruments_received_at_ms),
        "tickers_received_at_ms": int(tickers_received_at_ms),
        "instrument_count": len(raw_instruments),
        "ticker_count": len(raw_tickers),
        "instrument_ids": inst_ids,
        "ticker_ids": tick_ids,
        "duplicate_instrument_ids": dup_inst_ids,
        "duplicate_ticker_ids": dup_tick_ids,
        "duplicate_instrument_rows": dup_inst_rows,
        "duplicate_ticker_rows": dup_tick_rows,
        "unparseable_instrument_rows":
            len(raw_instruments) - len(
                [r for r in raw_instruments
                 if isinstance(r.get("instId"), str) and r["instId"]]),
        "unparseable_ticker_rows":
            len(raw_tickers) - len(
                [r for r in raw_tickers
                 if isinstance(r.get("instId"), str) and r["instId"]]),
        "instruments_sha256": _instruments_hash(raw_instruments),
        "tickers_sha256": _snapshot_hash(raw_tickers),
        "tickers_structural_sha256": _tickers_structural_hash(raw_tickers),
    }
    record["feed_sha256"] = _snapshot_hash(record)
    return record


def _feed_identity(record: dict) -> dict:
    """The comparable identity of a feed record (counts, ids, hashes)."""
    return {key: record.get(key) for key in _FEED_IDENTITY_FIELDS}


def _feed_record_well_formed(record) -> str | None:
    """Return an error detail when a feed record is malformed, else None.

    A record is malformed when its provenance names anything other
    than the OKX adapter in use (M01-34-02), its receipt times are
    missing, non-integer, or incoherent (M01-34-06), its counts do
    not account exactly for its id sets (unique + unparseable +
    duplicate rows must equal the row count, M01-34-01), it declares
    any duplicate id (M01-34-01 — duplicates are rejected outright,
    never silently erased by a set), or its self-checksum does not
    match its own fields. Unparseable rows are NOT malformed: they
    are declared honestly and handled by the FEED_COMPLETE_UNPARSEABLE
    status in verify_trace_integrity (M01-34-05).
    """
    if not isinstance(record, dict) or not record:
        return "feed-completeness record is missing or not an object"
    if record.get("source") not in _ALLOWED_FEED_SOURCES:
        return "feed-completeness record source is not an allowed OKX adapter source"
    if record.get("instruments_endpoint") not in _ALLOWED_INSTRUMENTS_ENDPOINTS:
        return "feed-completeness record instruments endpoint is not allowed"
    if record.get("tickers_endpoint") not in _ALLOWED_TICKERS_ENDPOINTS:
        return "feed-completeness record tickers endpoint is not allowed"
    for key in ("cycle_started_at_ms", "instruments_received_at_ms",
                "tickers_received_at_ms"):
        if not _valid_ms(record.get(key)):
            return f"feed-completeness record has no valid {key}"
    started = record["cycle_started_at_ms"]
    inst_recv = record["instruments_received_at_ms"]
    tick_recv = record["tickers_received_at_ms"]
    if inst_recv < started or tick_recv < started:
        return "feed-completeness receipt precedes cycle start"
    if abs(inst_recv - tick_recv) > MAX_FEED_RECEIPT_SPREAD_MS:
        return "feed-completeness instrument/ticker receipts are too far apart"
    if inst_recv - started > MAX_FEED_RECEIPT_SPREAD_MS:
        return "feed-completeness instruments receipt is too far after cycle start"
    if tick_recv - started > MAX_FEED_RECEIPT_SPREAD_MS:
        return "feed-completeness tickers receipt is too far after cycle start"
    for key in ("instrument_count", "ticker_count",
                "unparseable_instrument_rows", "unparseable_ticker_rows",
                "duplicate_instrument_rows", "duplicate_ticker_rows"):
        value = record.get(key)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return f"feed-completeness record field {key!r} is not a non-negative integer"
    for key in ("instrument_ids", "ticker_ids",
                "duplicate_instrument_ids", "duplicate_ticker_ids"):
        value = record.get(key)
        if not isinstance(value, list) \
                or any(not isinstance(i, str) or not i for i in value) \
                or value != sorted(set(value)):
            return (f"feed-completeness record field {key!r} is not a "
                    "sorted list of unique non-empty instrument ids")
    for key in ("instruments_sha256", "tickers_sha256",
                "tickers_structural_sha256", "feed_sha256"):
        value = record.get(key)
        if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value or ""):
            return f"feed-completeness record field {key!r} is not a 64-hex SHA-256"
    # Exact accounting (M01-34-01): every row is either a unique id, an
    # unparseable row, or a duplicate row — a count that does not add
    # up means the record does not describe the feed it claims.
    if record["instrument_count"] != (
            len(record["instrument_ids"])
            + record["unparseable_instrument_rows"]
            + record["duplicate_instrument_rows"]):
        return ("feed-completeness instrument_count does not equal "
                "unique ids + unparseable rows + duplicate rows")
    if record["ticker_count"] != (
            len(record["ticker_ids"])
            + record["unparseable_ticker_rows"]
            + record["duplicate_ticker_rows"]):
        return ("feed-completeness ticker_count does not equal "
                "unique ids + unparseable rows + duplicate rows")
    if (record["duplicate_instrument_rows"] == 0) != (
            len(record["duplicate_instrument_ids"]) == 0):
        return "feed-completeness duplicate instrument rows/ids disagree"
    if (record["duplicate_ticker_rows"] == 0) != (
            len(record["duplicate_ticker_ids"]) == 0):
        return "feed-completeness duplicate ticker rows/ids disagree"
    if record["duplicate_instrument_rows"] > 0 \
            or record["duplicate_ticker_rows"] > 0:
        return "feed-completeness record declares duplicate instrument or ticker ids"
    expected_hash = _snapshot_hash(
        {k: v for k, v in record.items() if k != "feed_sha256"})
    if record["feed_sha256"] != expected_hash:
        return "feed-completeness feed_sha256 does not match the record's own fields"
    return None


def classify_feed_relations(raw_instruments, raw_tickers) -> dict:
    """Classify how the instrument and ticker rows relate to each other.

    The contract follows the adapter the runtime actually uses
    (``scanner.build_candidates`` over the OKX
    ``/api/v5/public/instruments`` + ``/api/v5/market/tickers``
    responses, both ``instType=SPOT``) — it does NOT assume every
    ticker has an instrument or vice versa:

    - ``instruments_without_ticker`` — valid instruments with no
      ticker row. LEGITIMATE: the pipeline records the per-symbol
      ``ticker_unique`` gate as failed ("no ticker for instrument")
      and the symbol is traced but never a candidate. A feed with
      such instruments is complete; the symbols are not silently
      dropped, they are visibly rejected per symbol.
    - ``tickers_without_instrument`` — ticker rows whose id has no
      instrument row. LEGITIMATE: the pipeline only consults tickers
      for instruments in the feed, so an orphan ticker is ignored.
      The tickers endpoint can return instruments absent from the
      instruments response (for example instruments in a different
      state), so an orphan ticker is not evidence of a missing
      instrument. It is reported, not rejected.
    - ``malformed_ids`` — non-empty string ids that do not match the
      ``<BASE>-USDT`` symbol format. The pipeline rejects those per
      symbol (``symbol_format`` gate); the feed itself is still
      complete. Rows with a missing, empty, or non-string id are not
      ids at all — they are counted under ``unparseable_*_rows``.
    - ``duplicate_instrument_ids`` / ``duplicate_ticker_ids`` —
      ids appearing more than once. A CONFLICT: the pipeline fails
      those symbols per symbol (``instrument_unique`` /
      ``ticker_unique`` gates), and a feed record declaring
      duplicates is rejected outright by ``_feed_record_well_formed``.

    Returns a dict of sorted id lists and row counts. Raises
    ValueError when either feed is not a list — the relation cannot
    be computed consistently from a non-list (fail-closed, F-09).
    """
    from .scanner import SYMBOL_RE

    if not isinstance(raw_instruments, list) \
            or not isinstance(raw_tickers, list):
        raise ValueError("instruments and tickers must be lists")
    inst_ids = _id_list(raw_instruments)
    tick_ids = _id_list(raw_tickers)
    inst_set, tick_set = set(inst_ids), set(tick_ids)
    dup_inst_ids, _ = _duplicate_ids(raw_instruments)
    dup_tick_ids, _ = _duplicate_ids(raw_tickers)
    return {
        "instruments_without_ticker": sorted(inst_set - tick_set),
        "tickers_without_instrument": sorted(tick_set - inst_set),
        "malformed_ids": sorted(
            {i for i in inst_set | tick_set if not SYMBOL_RE.fullmatch(i)}),
        "duplicate_instrument_ids": dup_inst_ids,
        "duplicate_ticker_ids": dup_tick_ids,
        "unparseable_instrument_rows": sum(
            1 for r in raw_instruments
            if not isinstance(r, dict)
            or not isinstance(r.get("instId"), str) or not r["instId"]),
        "unparseable_ticker_rows": sum(
            1 for r in raw_tickers
            if not isinstance(r, dict)
            or not isinstance(r.get("instId"), str) or not r["instId"]),
    }


def check_feed_completeness(trace: "DecisionTrace") -> list[dict]:
    """Enforce the feed-completeness record before any replay.

    Returns mismatches (empty when the trace proves its universe):
    a missing or malformed record; stored rows that are not the feed
    the record declares; a declared instrument with no SymbolTrace
    (missing symbol = fail-closed); or a SymbolTrace with no declared
    feed instrument. Must run BEFORE the replay comparison: a replay
    of a partial snapshot proves nothing about the real universe.

    F-10: the record's anomaly metadata is NEVER trusted from the
    record itself — the six anomaly fields (duplicate ids/rows and
    unparseable rows, per feed) are recomputed from the stored raw
    rows and compared field by field. ``_feed_record_well_formed``
    only proves the record is internally consistent (its counts add
    up and its checksum matches), so a record that hides a duplicate
    by inflating the unparseable count, with ``feed_sha256`` rebuilt,
    passed well-formedness AND every stored-vs-record check above.
    Each field that differs from its recomputed value is one
    ``feed_anomaly_metadata_mismatch``, so the verdict is
    NOT_REPRODUCIBLE before any replay.
    """
    record = trace.feed_completeness or {}
    if not record:
        return [{
            "instrument": None, "kind": "feed_completeness_missing",
            "stored": None, "replayed": None,
            "detail": "trace carries no feed-completeness proof; the "
                      "universe cannot be proven complete against the "
                      "feed the runtime received",
        }]
    malformed = _feed_record_well_formed(record)
    if malformed:
        return [{
            "instrument": None, "kind": "feed_completeness_malformed",
            "stored": None, "replayed": None, "detail": malformed,
        }]
    mismatches = []
    stored_inst_ids = sorted({r["instId"] for r in trace.raw_instruments
                              if isinstance(r, dict)
                              and isinstance(r.get("instId"), str)
                              and r["instId"]})
    stored_tick_ids = sorted({r["instId"] for r in trace.raw_tickers
                              if isinstance(r, dict)
                              and isinstance(r.get("instId"), str)
                              and r["instId"]})
    if stored_inst_ids != record["instrument_ids"]:
        mismatches.append({
            "instrument": None, "kind": "feed_completeness_mismatch",
            "stored": len(stored_inst_ids),
            "replayed": len(record["instrument_ids"]),
            "detail": "stored raw instruments are not the instrument set "
                      "the feed-completeness record declares",
        })
    if stored_tick_ids != record["ticker_ids"]:
        mismatches.append({
            "instrument": None, "kind": "feed_completeness_mismatch",
            "stored": len(stored_tick_ids),
            "replayed": len(record["ticker_ids"]),
            "detail": "stored raw tickers are not the ticker set the "
                      "feed-completeness record declares",
        })
    if len(trace.raw_instruments) != record["instrument_count"]:
        mismatches.append({
            "instrument": None, "kind": "feed_completeness_mismatch",
            "stored": len(trace.raw_instruments),
            "replayed": record["instrument_count"],
            "detail": "stored raw instrument count differs from the "
                      "feed-completeness record",
        })
    if len(trace.raw_tickers) != record["ticker_count"]:
        mismatches.append({
            "instrument": None, "kind": "feed_completeness_mismatch",
            "stored": len(trace.raw_tickers),
            "replayed": record["ticker_count"],
            "detail": "stored raw ticker count differs from the "
                      "feed-completeness record",
        })
    # Legacy records hashed instruments order-sensitively; internal
    # self-consistency accepts that hash so historical traces stay
    # verifiable. Cross-fetch identity binding above stays strict:
    # only the order-insensitive hash can bind an expected feed.
    if _instruments_hash(trace.raw_instruments) != record["instruments_sha256"] \
            and _snapshot_hash(trace.raw_instruments) \
            != record["instruments_sha256"]:
        mismatches.append({
            "instrument": None, "kind": "feed_completeness_mismatch",
            "stored": _instruments_hash(trace.raw_instruments),
            "replayed": record["instruments_sha256"],
            "detail": "stored raw instruments hash differs from the "
                      "feed-completeness record",
        })
    if _snapshot_hash(trace.raw_tickers) != record["tickers_sha256"]:
        mismatches.append({
            "instrument": None, "kind": "feed_completeness_mismatch",
            "stored": _snapshot_hash(trace.raw_tickers),
            "replayed": record["tickers_sha256"],
            "detail": "stored raw tickers hash differs from the "
                      "feed-completeness record",
        })
    if _tickers_structural_hash(trace.raw_tickers) != record.get(
            "tickers_structural_sha256"):
        mismatches.append({
            "instrument": None, "kind": "feed_completeness_mismatch",
            "stored": _tickers_structural_hash(trace.raw_tickers),
            "replayed": record.get("tickers_structural_sha256"),
            "detail": "stored raw tickers structural fingerprint "
                      "differs from the feed-completeness record",
        })
    # F-10: recompute the anomaly metadata from the stored raw rows
    # and compare every field against the record. The checks above
    # prove the id sets, counts, and hashes match — but none of them
    # recomputed these six fields, so a record that lies about them
    # (and rebuilds its checksum) sailed through. One mismatch per
    # field that differs; stored is the recomputed value, replayed is
    # the record's declaration.
    dup_inst_ids, dup_inst_rows = _duplicate_ids(trace.raw_instruments)
    dup_tick_ids, dup_tick_rows = _duplicate_ids(trace.raw_tickers)
    recomputed_anomalies = {
        "duplicate_instrument_ids": dup_inst_ids,
        "duplicate_ticker_ids": dup_tick_ids,
        "duplicate_instrument_rows": dup_inst_rows,
        "duplicate_ticker_rows": dup_tick_rows,
        "unparseable_instrument_rows":
            _unparseable_rows(trace.raw_instruments),
        "unparseable_ticker_rows": _unparseable_rows(trace.raw_tickers),
    }
    for field in sorted(recomputed_anomalies):
        recomputed = recomputed_anomalies[field]
        if record[field] != recomputed:
            mismatches.append({
                "instrument": None,
                "kind": "feed_anomaly_metadata_mismatch",
                "stored": recomputed,
                "replayed": record[field],
                "detail": f"feed-completeness record field {field!r} "
                          "does not match the value recomputed from "
                          "the stored raw rows",
            })
    trace_ids = {s.instrument for s in trace.symbols}
    declared = set(record["instrument_ids"])
    for inst in sorted(declared - trace_ids):
        mismatches.append({
            "instrument": inst, "kind": "feed_symbol_missing",
            "stored": "absent", "replayed": "declared",
            "detail": "feed instrument has no SymbolTrace; a missing "
                      "symbol is fail-closed, never silently dropped",
        })
    for inst in sorted(trace_ids - declared):
        mismatches.append({
            "instrument": inst, "kind": "feed_symbol_extra",
            "stored": "present", "replayed": "undeclared",
            "detail": "SymbolTrace has no declared feed instrument",
        })
    return mismatches


@dataclass
class DecisionTrace:
    """One cycle's full decision trace, including its provenance."""

    cycle_id: str
    candle_ts: int
    bar: str
    source_sha: str
    now_ms: int
    config: dict
    allowlist_version: str
    allowlist_sha256: str
    symbols: list[SymbolTrace] = field(default_factory=list)
    # Raw market feed exactly as the runtime received it (F-01): the
    # full instrument and ticker lists, frozen at cycle time so the
    # pipeline can be re-run from the trace alone, with no re-fetch.
    # A trace without them cannot be replayed and is NOT_REPRODUCIBLE.
    raw_instruments: list = field(default_factory=list)
    raw_tickers: list = field(default_factory=list)
    # Snapshot completeness manifest (R-01), built at trace-build time
    # from the raw feed and the symbol list. A trace without one (a
    # legacy trace) cannot prove its snapshot is complete and is
    # NOT_REPRODUCIBLE. The manifest is never auto-built on read: a
    # tampered trace re-serialised from tampered rows must keep its
    # stale manifest, so the check can catch it.
    snapshot_manifest: dict = field(default_factory=dict)
    # Feed-completeness record (PR #34), built by the runtime at
    # trace-build time from the raw feed AS RECEIVED, before any
    # filtering. It declares the full universe the runtime actually
    # received (counts, full id sets, row hashes, provenance). A
    # trace without one cannot prove its snapshot is complete and is
    # NOT_REPRODUCIBLE. Like the manifest it is never auto-built on
    # read: a trace truncated after the build keeps the record that
    # declares the full feed, so the check can catch it.
    feed_completeness: dict = field(default_factory=dict)
    # Evidence status (F-06): "evidence" only when source_sha is a valid
    # 40-hex commit SHA; anything else is recorded as
    # "not_evidence:invalid_source_sha" and must never be presented as
    # proof of a cycle. The runtime marks, never guesses.
    evidence_status: str = ""

    @property
    def raw_candles(self) -> dict:
        """Stored candles per instrument (the replay's candle input)."""
        return {
            s.instrument: s.candles
            for s in self.symbols
            if s.candles is not None
        }

    def to_dict(self) -> dict:
        return {
            "cycle_id": self.cycle_id,
            "candle_ts": self.candle_ts,
            "bar": self.bar,
            "source_sha": self.source_sha,
            "now_ms": self.now_ms,
            "config": self.config,
            "allowlist_version": self.allowlist_version,
            "allowlist_sha256": self.allowlist_sha256,
            "symbols": [s.to_dict() for s in self.symbols],
            "raw_instruments": list(self.raw_instruments),
            "raw_tickers": list(self.raw_tickers),
            "snapshot_manifest": dict(self.snapshot_manifest),
            "feed_completeness": dict(self.feed_completeness),
            "evidence_status": self.evidence_status,
        }

    @classmethod
    def from_dict(cls, raw: dict) -> "DecisionTrace":
        evidence = str(raw.get("evidence_status") or "")
        if not evidence and raw.get("source_sha") is not None:
            evidence = (
                "evidence"
                if is_valid_source_sha(str(raw["source_sha"]))
                else "not_evidence:invalid_source_sha"
            )
        return cls(
            cycle_id=str(raw["cycle_id"]),
            candle_ts=int(raw["candle_ts"]),
            bar=str(raw["bar"]),
            source_sha=str(raw["source_sha"]),
            now_ms=int(raw["now_ms"]),
            config=dict(raw.get("config") or {}),
            allowlist_version=str(raw.get("allowlist_version", "")),
            allowlist_sha256=str(raw.get("allowlist_sha256", "")),
            symbols=[SymbolTrace.from_dict(s) for s in raw.get("symbols") or []],
            raw_instruments=list(raw.get("raw_instruments") or []),
            raw_tickers=list(raw.get("raw_tickers") or []),
            snapshot_manifest=dict(raw.get("snapshot_manifest") or {}),
            feed_completeness=dict(raw.get("feed_completeness") or {}),
            evidence_status=evidence,
        )

    def symbol(self, instrument: str) -> SymbolTrace | None:
        for item in self.symbols:
            if item.instrument == instrument:
                return item
        return None

    def summary(self) -> dict:
        blocked = [s for s in self.symbols if s.decision == "blocked"]
        eligible = [s for s in self.symbols if s.decision == "eligible"]
        return {
            "cycle_id": self.cycle_id,
            "candle_ts": self.candle_ts,
            "bar": self.bar,
            "source_sha": self.source_sha,
            "allowlist_version": self.allowlist_version,
            "allowlist_sha256": self.allowlist_sha256,
            "evidence_status": self.evidence_status,
            "prefilter_count": len(self.symbols),
            "eligible_count": len(eligible),
            "blocked_count": len(blocked),
            "symbols": [
                {
                    "instrument": s.instrument,
                    "stage": s.stage,
                    "decision": s.decision,
                    "reasons": list(s.reasons),
                }
                for s in self.symbols
            ],
        }


def new_cycle_id() -> str:
    return str(uuid.uuid4())


def allowlist_sha256() -> str:
    """Pin the allowlist set: changing the set without a version bump fails a trace comparison."""
    from .allowlist import DEMO_ALLOWLISTED_INSTRUMENTS

    payload = "\n".join(sorted(DEMO_ALLOWLISTED_INSTRUMENTS)).encode()
    return hashlib.sha256(payload).hexdigest()


#: Version of the policy-config schema written into every trace.
#: Version 2 (audit C-05) adds this marker itself: a config carrying
#: it must also carry every strategy field, so a new-schema trace
#: that lost its strategy fields is rejected fail-closed instead of
#: silently defaulting to EMA. A config WITHOUT the marker predates
#: it: missing strategy fields there are legacy EMA by construction
#: ONLY when the trace carries no other new-era artifact — see
#: check_strategy_era(), which supplies the era evidence that does
#: not depend on this marker alone (reaudit C-05).
CONFIG_SCHEMA_VERSION = 2

#: The strategy identity a new-era config must carry in full.
_STRATEGY_FIELDS = ("strategy", "bb_period", "bb_std_mult",
                    "adx_period", "adx_threshold")
_STRATEGY_DEFAULTS = {
    "strategy": "ema",
    "bb_period": 30,
    "bb_std_mult": 2.5,
    "adx_period": 14,
    "adx_threshold": 25.0,
}
#: Gates only the Bollinger+ADX runtime records. Their presence on
#: any symbol proves the cycle ran the new strategy, whatever the
#: config claims.
_BOLLINGER_ERA_GATES = {"bollinger_adx_signal", "signal_candle_traded",
                        "lengan_c_pair", "equity_cap"}


def policy_config(policy) -> dict:
    """Serialize a RuntimePolicy so the trace pins the exact configuration."""
    entry_plan = policy.entry_plan_policy
    return {
        "config_schema_version": CONFIG_SCHEMA_VERSION,
        "bar": policy.bar,
        "candle_limit": policy.candle_limit,
        "max_symbols_to_analyze": policy.max_symbols_to_analyze,
        "min_quote_volume": policy.min_quote_volume,
        "max_spread_pct": policy.max_spread_pct,
        "min_volatility_pct": policy.min_volatility_pct,
        "max_volatility_pct": policy.max_volatility_pct,
        "min_listing_age_days": policy.min_listing_age_days,
        "min_data_points": policy.min_data_points,
        "fast_ema": policy.fast_ema,
        "slow_ema": policy.slow_ema,
        "strategy": policy.strategy,
        "bb_period": policy.bb_period,
        "bb_std_mult": policy.bb_std_mult,
        "adx_period": policy.adx_period,
        "adx_threshold": policy.adx_threshold,
        "max_candle_age_intervals": policy.max_candle_age_intervals,
        "max_ticker_age_ms": policy.max_ticker_age_ms,
        "entry_plan_policy": None if entry_plan is None else str(entry_plan),
        # C-02: the observed equity the Lengan C sizing cap used
        # (None = not observed; a bollinger buy then has no plan).
        "equity_quote": (None if getattr(policy, "equity_quote", None)
                         is None else format(policy.equity_quote, "f")),
    }


def candles_sha256(candles) -> str:
    payload = json.dumps(candles, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(payload).hexdigest()


_SHA_RE = re.compile(r"^[0-9a-f]{40}$")


def is_valid_source_sha(sha) -> bool:
    """True only for a full 40-hex commit SHA (F-06).

    "unknown", short SHAs, and anything else are not evidence-grade:
    a trace carrying one must be marked not_evidence, never presented
    as proof of a cycle.
    """
    return isinstance(sha, str) and bool(_SHA_RE.fullmatch(sha))


def finalize_symbol(symbol: SymbolTrace) -> None:
    """Set the final decision from the recorded gates (the replay rule).

    Eligible only when the symbol reached the ranked stage and every
    eligibility gate passed; anything else is blocked, with the failed
    gates' reasons listed. This is the same rule replay_decisions()
    applies, so a stored trace that replays cleanly is one whose
    decisions follow from its own gate values. The runtime delegates
    to this function so the two cannot drift apart.
    """
    failed = [g for g in symbol.gates
              if g.comparison != COMPARISON_INFO and g.passed is not True]
    symbol.reasons = [g.reason for g in failed if g.reason]
    symbol.decision = (
        "eligible" if symbol.stage == "ranked" and not failed else "blocked"
    )


def _close_enough(stored, recomputed) -> bool:
    if stored is None or recomputed is None:
        return stored == recomputed
    if isinstance(stored, bool) or isinstance(recomputed, bool):
        return stored == recomputed
    try:
        return math.isclose(float(stored), float(recomputed), rel_tol=0, abs_tol=1e-9)
    except (TypeError, ValueError):
        return stored == recomputed


def replay_decisions(trace: DecisionTrace) -> dict:
    """Recompute every symbol's decision from stored gates + config.

    Returns {"mismatches": [...], "checked": n}. A mismatch means the
    stored decision does not follow from the stored gate values — the
    trace is internally inconsistent and must not be trusted.
    """
    mismatches = []
    for symbol in trace.symbols:
        applicable = [g for g in symbol.gates if g.comparison != COMPARISON_INFO]
        if not applicable:
            replayed = "blocked"
            detail = "no eligibility gates recorded"
        else:
            failed = [g for g in applicable if _recompute_gate(g) is not True]
            replayed = "blocked" if failed else "eligible"
            detail = "; ".join(g.reason for g in failed if g.reason) or ""
        if replayed != symbol.decision:
            mismatches.append({
                "instrument": symbol.instrument,
                "stored": symbol.decision,
                "replayed": replayed,
                "stage": symbol.stage,
                "detail": detail,
            })
        elif replayed == "eligible" and symbol.stage != "ranked":
            mismatches.append({
                "instrument": symbol.instrument,
                "stored": symbol.decision,
                "replayed": replayed,
                "stage": symbol.stage,
                "detail": "eligible decision without ranked stage",
            })
    return {"mismatches": mismatches, "checked": len(trace.symbols)}


def verify_metrics(trace: DecisionTrace) -> dict:
    """Recompute metric values from the stored raw snapshot rows.

    Compares each stored gate value against the value recomputed from
    the raw ticker / instrument / candle rows kept in the trace. Returns
    {"mismatches": [...], "checked": n}. A mismatch means the stored
    value does not follow from the snapshot — the trace cannot be
    reproduced from its own data.

    F-02: the candle snapshot itself is verified — ``candles_sha256``
    is recomputed over the stored candles and must match the recorded
    hash. An empty, missing, or hash-mismatched snapshot is a mismatch,
    never a silent skip.
    F-03: the EMA signal is recomputed end-to-end with
    ``trend_signal_detail`` from the raw candles, and the WHOLE result
    is compared — action, reason, candle timestamp, and all four EMA
    values. Flipping the action (for example hold -> buy) while leaving
    the EMA values untouched is caught, because the action is part of
    the comparison. The same whole-result recompute applies to the
    Bollinger+ADX signal gate (``bollinger_adx_signal``) when the
    trace's strategy is ``bollinger_adx``: action, reason, candle
    timestamp, and all six indicator values are compared.
    """
    from .allowlist import LENGAN_C_PAIRS
    from .scanner import (
        candle_range_volatility, signal_candle_traded,
        valid_traded_candle_count,
    )
    from .strategy import (
        bollinger_adx_signal_detail, closed_candles, trend_signal_detail,
    )

    mismatches = []
    checked = 0

    def check(instrument, gate, stored, recomputed) -> None:
        nonlocal checked
        checked += 1
        if not _close_enough(stored, recomputed):
            mismatches.append({"instrument": instrument, "gate": gate,
                               "stored": stored, "recomputed": recomputed})

    for symbol in trace.symbols:
        ticker = symbol.ticker_row or {}
        instrument = symbol.instrument_row or {}
        spread_gate = symbol.gate("spread")
        if spread_gate is not None and ticker.get("bidPx") not in (None, "") and ticker.get("askPx") not in (None, ""):
            bid, ask = float(ticker["bidPx"]), float(ticker["askPx"])
            recomputed = ((ask - bid) / ((ask + bid) / 2)) * 100.0
            check(symbol.instrument, "spread", spread_gate.value, recomputed)
        volume_gate = symbol.gate("quote_volume")
        if volume_gate is not None and ticker.get("volCcy24h") not in (None, ""):
            check(symbol.instrument, "quote_volume", volume_gate.value,
                  float(ticker["volCcy24h"]))
        age_gate = symbol.gate("listing_age")
        if age_gate is not None and instrument.get("listTime") not in (None, ""):
            recomputed = (trace.now_ms - int(instrument["listTime"])) // 86_400_000
            check(symbol.instrument, "listing_age", age_gate.value, recomputed)
        # Reaudit-3: the frozen-pair claim is recomputed from the
        # instrument id alone — a flipped pair verdict cannot hide
        # behind the stored gate value.
        pair_gate = symbol.gate("lengan_c_pair")
        if pair_gate is not None:
            check(symbol.instrument, "lengan_c_pair", pair_gate.value,
                  symbol.instrument in LENGAN_C_PAIRS)
        # C-02: the equity-cap record must agree with the config's
        # pinned equity — tampering either one alone disagrees.
        equity_gate = symbol.gate("equity_cap")
        if equity_gate is not None:
            config_equity = trace.config.get("equity_quote")
            check(symbol.instrument, "equity_cap", equity_gate.value,
                  {"equity_quote": config_equity,
                   "equity_cap_applied": config_equity is not None})
        # F-02: verify the candle snapshot hash before trusting any
        # metric derived from the candles.
        vol_available = symbol.gate("volatility_available")
        if symbol.candles is not None:
            checked += 1
            if not symbol.candles:
                mismatches.append({"instrument": symbol.instrument,
                                   "gate": "candles_sha256",
                                   "stored": symbol.candles_sha256,
                                   "recomputed": None,
                                   "detail": "empty candle snapshot"})
            elif symbol.candles_sha256 is None:
                mismatches.append({"instrument": symbol.instrument,
                                   "gate": "candles_sha256",
                                   "stored": None,
                                   "recomputed": candles_sha256(symbol.candles),
                                   "detail": "candles stored without a hash"})
            elif candles_sha256(symbol.candles) != symbol.candles_sha256:
                mismatches.append({"instrument": symbol.instrument,
                                   "gate": "candles_sha256",
                                   "stored": symbol.candles_sha256,
                                   "recomputed": candles_sha256(symbol.candles),
                                   "detail": "candle snapshot hash mismatch"})
        elif symbol.candles_sha256 is not None:
            checked += 1
            mismatches.append({"instrument": symbol.instrument,
                               "gate": "candles_sha256",
                               "stored": symbol.candles_sha256,
                               "recomputed": None,
                               "detail": "candle hash recorded without candles"})
        elif vol_available is not None and vol_available.passed is True:
            # The symbol passed the volatility gate, so the runtime
            # enriched it from candles — but none are stored.
            checked += 1
            mismatches.append({"instrument": symbol.instrument,
                               "gate": "candles_sha256",
                               "stored": None, "recomputed": None,
                               "detail": "candles unavailable for an enriched symbol"})
        if symbol.candles:
            # A tampered candle row can break OHLC validation, so the
            # candle-derived checks run only when the rows validate.
            # A validation failure is recorded as a mismatch (the
            # snapshot cannot be reproduced), never raised: a verifier
            # must not crash on the trace it is checking.
            try:
                rows = closed_candles(symbol.candles)
            except ValueError as exc:
                checked += 1
                mismatches.append({"instrument": symbol.instrument,
                                   "gate": "candles_valid",
                                   "stored": symbol.candles_sha256,
                                   "recomputed": None,
                                   "detail": f"stored candles fail validation: {exc}"})
                rows = None
            if rows is not None:
                points_gate = symbol.gate("data_points")
                if points_gate is not None:
                    check(symbol.instrument, "data_points", points_gate.value,
                          valid_traded_candle_count(symbol.candles))
                # C-07: the signal-candle traded claim is recomputed
                # from the stored candles, like every other metric.
                traded_gate = symbol.gate("signal_candle_traded")
                if traded_gate is not None:
                    check(symbol.instrument, "signal_candle_traded",
                          traded_gate.value,
                          signal_candle_traded(symbol.candles))
                vol_gate = symbol.gate("volatility")
                if vol_gate is not None:
                    recomputed, _ = candle_range_volatility(symbol.candles, window=24)
                    check(symbol.instrument, "volatility", vol_gate.value, recomputed)
                # F-03: recompute the whole EMA signal from the raw candles
                # and compare action, reason, candle timestamp, and all four
                # EMA values — not the EMA values alone.
                ema_gate = symbol.gate("ema_signal")
                if ema_gate is not None:
                    fast = trace.config.get("fast_ema", 20)
                    slow = trace.config.get("slow_ema", 50)
                    try:
                        detail = trend_signal_detail(symbol.candles, fast, slow)
                    except (ValueError, TypeError) as exc:
                        checked += 1
                        mismatches.append({"instrument": symbol.instrument,
                                           "gate": "ema_signal",
                                           "stored": ema_gate.value, "recomputed": None,
                                           "detail": f"EMA recompute failed: {exc}"})
                    else:
                        stored_value = (
                            ema_gate.value if isinstance(ema_gate.value, dict) else {}
                        )
                        for key, recomputed in (
                            ("action", detail.action),
                            ("reason", detail.reason),
                            ("candle_ts", detail.candle_ts),
                            ("fast_last", detail.ema_fast_last),
                            ("slow_last", detail.ema_slow_last),
                            ("fast_prev", detail.ema_fast_prev),
                            ("slow_prev", detail.ema_slow_prev),
                        ):
                            check(symbol.instrument, f"ema_signal.{key}",
                                  stored_value.get(key), recomputed)
                # F-03 (Bollinger+ADX): same whole-result recompute for
                # the bollinger_adx_signal gate — action, reason, candle
                # timestamp, and all six indicator values.
                bb_gate = symbol.gate("bollinger_adx_signal")
                if bb_gate is not None:
                    bb_period = trace.config.get("bb_period", 30)
                    bb_mult = trace.config.get("bb_std_mult", 2.5)
                    adx_period = trace.config.get("adx_period", 14)
                    adx_threshold = trace.config.get("adx_threshold", 25.0)
                    try:
                        detail = bollinger_adx_signal_detail(
                            symbol.candles, bb_period, bb_mult,
                            adx_period, adx_threshold)
                    except (ValueError, TypeError) as exc:
                        checked += 1
                        mismatches.append({"instrument": symbol.instrument,
                                           "gate": "bollinger_adx_signal",
                                           "stored": bb_gate.value, "recomputed": None,
                                           "detail": f"Bollinger+ADX recompute failed: {exc}"})
                    else:
                        stored_value = (
                            bb_gate.value if isinstance(bb_gate.value, dict) else {}
                        )
                        for key, recomputed in (
                            ("action", detail.action),
                            ("reason", detail.reason),
                            ("candle_ts", detail.candle_ts),
                            ("sma30_last", detail.sma30_last),
                            ("bb_upper_last", detail.bb_upper_last),
                            ("close_last", detail.close_last),
                            ("adx_last", detail.adx_last),
                            ("plus_di_last", detail.plus_di_last),
                            ("minus_di_last", detail.minus_di_last),
                        ):
                            check(symbol.instrument, f"bollinger_adx_signal.{key}",
                                  stored_value.get(key), recomputed)
        elif symbol.gate("ema_signal") is not None or symbol.gate("bollinger_adx_signal") is not None:
            gate = symbol.gate("ema_signal") or symbol.gate("bollinger_adx_signal")
            checked += 1
            mismatches.append({"instrument": symbol.instrument,
                               "gate": gate.gate,
                               "stored": gate.value,
                               "recomputed": None,
                               "detail": "signal recorded without stored candles"})
    return {"mismatches": mismatches, "checked": checked}


# ---------------------------------------------------------------------------
# R-02: gate schema — what a recorded gate is allowed to look like.
# ---------------------------------------------------------------------------
# Every gate name maps each comparison it may carry to the (value kind,
# threshold kind) that comparison requires. Kinds:
#   "bool"    — a JSON boolean (never an int, never a string);
#   "number"  — int/float, never bool; "int" — int, never bool;
#   "pair"    — a 2-list/tuple of numbers (a range threshold);
#   "dict"    — a JSON object; a trailing "?" allows None as well;
#   None      — the field must be absent/None.
# A gate whose value has the wrong type (for example a quote_volume
# stored as the string "5000000") used to pass every check: the float
# tolerance comparison coerces the string and calls it equal. The
# schema check closes that hole — the shape of the evidence is itself
# evidence.
_GATE_SCHEMA = {
    "symbol_format": {COMPARISON_BOOL: ("bool", None)},
    "instrument_unique": {COMPARISON_BOOL: ("bool", None)},
    "allowlist": {COMPARISON_BOOL: ("bool", None),
                  COMPARISON_INFO: (None, None)},
    "ticker_unique": {COMPARISON_BOOL: ("bool", None)},
    "spot_live_usdt": {COMPARISON_BOOL: ("bool", None)},
    "ticker_parseable": {COMPARISON_BOOL: ("bool", None)},
    "ticker_values_valid": {COMPARISON_BOOL: ("bool", None)},
    "spread_finite": {COMPARISON_BOOL: ("bool", None)},
    "volume_rank_prefilter": {COMPARISON_INFO: ("int?", "int?")},
    "volume_rank_analysis": {COMPARISON_LTE: ("int", "int")},
    "quote_volume": {COMPARISON_GTE: ("number", "number")},
    "spread": {COMPARISON_RANGE: ("number", "pair")},
    "listing_age": {COMPARISON_GTE: ("number", "number")},
    "candle_fetch": {COMPARISON_BOOL: ("bool", None)},
    "closed_candles": {COMPARISON_INFO: ("int?", None)},
    "candle_fresh": {COMPARISON_LTE: ("int?", "int")},
    "data_points": {COMPARISON_GTE: ("number", "number")},
    "signal_candle_traded": {COMPARISON_BOOL: ("bool", None)},
    "volatility_available": {COMPARISON_GTE: ("int", "int")},
    "lengan_c_pair": {COMPARISON_BOOL: ("bool", None)},
    "candle_stage_error": {COMPARISON_BOOL: ("bool", None)},
    "duplicate_candidate": {COMPARISON_BOOL: ("bool", None)},
    "candidate_well_formed": {COMPARISON_BOOL: ("bool", None)},
    "volatility": {COMPARISON_RANGE: ("number", "pair")},
    "ema_signal": {COMPARISON_INFO: ("dict?", None)},
    "bollinger_adx_signal": {COMPARISON_INFO: ("dict?", None)},
    "equity_cap": {COMPARISON_INFO: ("dict?", None)},
    "signal_computed": {COMPARISON_BOOL: ("bool", None)},
}

_EMA_SIGNAL_KEYS = {
    "action", "reason", "candle_ts", "fast_last", "slow_last",
    "fast_prev", "slow_prev",
}

_BOLLINGER_ADX_SIGNAL_KEYS = {
    "action", "reason", "candle_ts", "sma30_last", "bb_upper_last",
    "close_last", "adx_last", "plus_di_last", "minus_di_last",
}


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _kind_ok(kind, value) -> bool:
    if kind is None:
        return value is None
    if kind == "bool":
        return isinstance(value, bool)
    if kind == "bool?":
        return value is None or isinstance(value, bool)
    if kind == "number":
        return _is_number(value)
    if kind == "number?":
        return value is None or _is_number(value)
    if kind == "int":
        return _is_int(value)
    if kind == "int?":
        return value is None or _is_int(value)
    if kind == "pair":
        return (isinstance(value, (list, tuple)) and len(value) == 2
                and all(_is_number(v) for v in value))
    if kind == "dict":
        return isinstance(value, dict)
    if kind == "dict?":
        return value is None or isinstance(value, dict)
    return False


def _validate_gate_schema(symbol: SymbolTrace, gate: GateResult) -> list[dict]:
    """Validate one recorded gate's shape (R-02).

    Checks the comparison is one the gate may carry, the value and
    threshold have the types that comparison requires, an
    informational gate never claims a pass/fail, an eligibility gate
    always carries a boolean outcome, and the stored outcome agrees
    with the outcome recomputed from the stored value and threshold.
    Returns a list of mismatches (empty when the gate is well-formed).
    """
    mismatches = []

    def add(detail):
        mismatches.append({
            "instrument": symbol.instrument, "kind": "gate_schema_mismatch",
            "gate": gate.gate, "stage": symbol.stage, "detail": detail,
        })

    schema = _GATE_SCHEMA.get(gate.gate)
    if schema is None:
        add(f"unknown gate {gate.gate!r} has no recorded schema")
        return mismatches
    if gate.comparison not in schema:
        add(f"comparison {gate.comparison!r} is not valid for gate "
            f"{gate.gate!r}")
        return mismatches
    value_kind, threshold_kind = schema[gate.comparison]
    if not _kind_ok(value_kind, gate.value):
        add(f"value {gate.value!r} does not match the required kind "
            f"{value_kind!r} for gate {gate.gate!r}")
    if not _kind_ok(threshold_kind, gate.threshold):
        add(f"threshold {gate.threshold!r} does not match the required "
            f"kind {threshold_kind!r} for gate {gate.gate!r}")
    if gate.comparison == COMPARISON_INFO:
        if gate.passed is not None:
            add(f"informational gate {gate.gate!r} must have passed None, "
                f"not {gate.passed!r}")
    else:
        if not isinstance(gate.passed, bool):
            add(f"eligibility gate {gate.gate!r} must carry a boolean "
                f"outcome, not {gate.passed!r}")
        elif _recompute_gate(gate) != gate.passed:
            add(f"stored outcome {gate.passed!r} disagrees with the "
                f"outcome recomputed from value {gate.value!r} and "
                f"threshold {gate.threshold!r}")
    if gate.gate == "ema_signal" and isinstance(gate.value, dict):
        keys = set(gate.value)
        if keys != _EMA_SIGNAL_KEYS:
            add(f"ema_signal value must carry exactly the keys "
                f"{sorted(_EMA_SIGNAL_KEYS)}, got {sorted(keys)}")
        else:
            for key in ("action", "reason"):
                if not isinstance(gate.value[key], str):
                    add(f"ema_signal.{key} must be a string, got "
                        f"{gate.value[key]!r}")
            if not _is_int(gate.value["candle_ts"]):
                add("ema_signal.candle_ts must be an integer")
            for key in ("fast_last", "slow_last", "fast_prev", "slow_prev"):
                value = gate.value[key]
                if value is not None and not _is_number(value):
                    add(f"ema_signal.{key} must be a number or None, got "
                        f"{value!r}")
    if gate.gate == "bollinger_adx_signal" and isinstance(gate.value, dict):
        keys = set(gate.value)
        if keys != _BOLLINGER_ADX_SIGNAL_KEYS:
            add(f"bollinger_adx_signal value must carry exactly the keys "
                f"{sorted(_BOLLINGER_ADX_SIGNAL_KEYS)}, got {sorted(keys)}")
        else:
            for key in ("action", "reason"):
                if not isinstance(gate.value[key], str):
                    add(f"bollinger_adx_signal.{key} must be a string, got "
                        f"{gate.value[key]!r}")
            if not _is_int(gate.value["candle_ts"]):
                add("bollinger_adx_signal.candle_ts must be an integer")
            for key in ("sma30_last", "bb_upper_last", "close_last",
                        "adx_last", "plus_di_last", "minus_di_last"):
                value = gate.value[key]
                if value is not None and not _is_number(value):
                    add(f"bollinger_adx_signal.{key} must be a number or "
                        f"None, got {value!r}")
    return mismatches


def _validate_gate_dependencies(symbol: SymbolTrace) -> list[dict]:
    """Validate inter-gate dependencies (R-02).

    Some gates can only exist because an earlier gate passed: data
    points are only counted on fresh candles, volatility is only
    available when enough points were counted, a ranked volatility
    gate only exists for an enriched symbol, and an EMA signal only
    exists for a symbol whose rank gates all passed. A trace that
    claims the later gate while denying (or dropping) the earlier one
    is inconsistent, even if each gate on its own looks well-formed.
    """
    mismatches = []

    def add(gate, detail):
        mismatches.append({
            "instrument": symbol.instrument,
            "kind": "gate_dependency_mismatch",
            "gate": gate, "stage": symbol.stage, "detail": detail,
        })

    def _passed(name):
        gate = symbol.gate(name)
        return gate is not None and gate.passed is True

    if symbol.gate("data_points") is not None and not _passed("candle_fresh"):
        add("data_points", "data_points recorded without a passing "
                           "candle_fresh gate")
    if symbol.gate("signal_candle_traded") is not None \
            and not _passed("data_points"):
        add("signal_candle_traded", "signal_candle_traded recorded "
                                    "without a passing data_points gate")
    if symbol.gate("volatility_available") is not None \
            and not _passed("data_points"):
        add("volatility_available", "volatility_available recorded "
                                    "without a passing data_points gate")
    traded = symbol.gate("signal_candle_traded")
    if symbol.gate("volatility_available") is not None \
            and traded is not None and traded.passed is not True:
        add("volatility_available", "volatility_available recorded "
                                    "although the signal candle did "
                                    "not trade")
    if symbol.gate("volatility") is not None \
            and not _passed("volatility_available"):
        add("volatility", "volatility recorded without a passing "
                          "volatility_available gate")
    # Reaudit-3: the frozen-pair gate is evaluated only after
    # volatility_available passes, and a symbol it rejects is never
    # enriched — so no rank gate may follow a failed pair gate.
    if symbol.gate("lengan_c_pair") is not None \
            and not _passed("volatility_available"):
        add("lengan_c_pair", "lengan_c_pair recorded without a "
                             "passing volatility_available gate")
    pair = symbol.gate("lengan_c_pair")
    if symbol.gate("volatility") is not None \
            and pair is not None and pair.passed is not True:
        add("volatility", "volatility recorded although the symbol "
                          "is outside the frozen Lengan C pair")
    if symbol.gate("ema_signal") is not None \
            and not _passed("volatility"):
        add("ema_signal", "ema_signal recorded without a passing "
                          "volatility gate")
    if symbol.gate("bollinger_adx_signal") is not None \
            and not _passed("volatility"):
        add("bollinger_adx_signal", "bollinger_adx_signal recorded "
                                     "without a passing volatility gate")
    # C-02: the equity-cap record only exists behind a Bollinger buy
    # signal; without that gate it is foreign evidence.
    if symbol.gate("equity_cap") is not None \
            and symbol.gate("bollinger_adx_signal") is None:
        add("equity_cap", "equity_cap recorded without a "
                          "bollinger_adx_signal gate")
    fresh = symbol.gate("candle_fresh")
    if fresh is not None and fresh.passed is True \
            and symbol.gate("closed_candles") is None:
        add("candle_fresh", "candle_fresh passed without a closed_candles "
                            "record")
    return mismatches


# ---------------------------------------------------------------------------
# F-04 / F-09: required-gate contract per stage
# ---------------------------------------------------------------------------
# For every symbol the trace claims a stage for, the gates that stage
# evaluates MUST be recorded. Three states are kept strictly apart:
#   evaluated     — the gate is recorded with a pass/fail outcome;
#   not evaluated — the symbol never reached the stage that runs the
#       gate, so its absence is expected and must NEVER be read as a
#       pass (a gate that never ran cannot have passed);
#   unavailable   — the gate was required but its data is absent, so
#       the decision cannot be reproduced (a mismatch, never a pass).
# A trace that drops a required gate fails this check instead of
# replaying "clean": the replay comparison alone cannot catch a gate
# that both the writer and the reader forgot.

_PREFILTER_GATES = {
    "symbol_format", "instrument_unique", "allowlist", "ticker_unique",
    "spot_live_usdt", "ticker_parseable", "ticker_values_valid",
    "spread_finite", "volume_rank_prefilter",
}
_UNIVERSE_GATES = _PREFILTER_GATES | {"volume_rank_analysis"}
_ANALYSIS_GATES = _UNIVERSE_GATES | {
    "quote_volume", "spread", "listing_age", "candle_fetch",
    "closed_candles", "candle_fresh", "data_points",
    "signal_candle_traded", "volatility_available", "lengan_c_pair",
    "candle_stage_error",
    # rank_candidates evaluates these for every enriched candidate,
    # eligible or not; a candidate that fails ranking stays at stage
    # "analysis" yet carries them (proven by the 2026-12-08 controlled
    # cycle: TRX/XLM). They are required only once ranking ran — see
    # the all-or-none rule in check_gate_completeness.
    "duplicate_candidate", "candidate_well_formed", "volatility",
}
_RANKED_GATES = _ANALYSIS_GATES | {
    "ema_signal", "bollinger_adx_signal", "signal_computed",
    "equity_cap",
}
_STAGE_GATES = {
    "prefilter": _PREFILTER_GATES,
    "universe": _UNIVERSE_GATES,
    "analysis": _ANALYSIS_GATES,
    "ranked": _RANKED_GATES,
}


def check_gate_completeness(trace: DecisionTrace) -> list[dict]:
    """Verify every symbol carries the gates its stage requires.

    Returns a list of mismatches (empty when complete). A missing
    required gate, a gate recorded for a stage that never runs it, a
    duplicated gate record, or an allowlist gate whose evaluated /
    not-evaluated state contradicts the symbol format are all
    mismatches. Conditional paths follow the runtime exactly: a symbol
    cut by the top-N records ``volume_rank_analysis`` and no candle
    gates; a symbol that failed the candle stage early records no
    later candle gates; a symbol whose candle stage raised records
    ``candle_stage_error`` and the replay — not this structural check
    — verifies its exact gate set.
    """
    mismatches = []
    for symbol in trace.symbols:
        names = [g.gate for g in symbol.gates]
        present = set(names)
        if len(names) != len(present):
            dupes = sorted({n for n in names if names.count(n) > 1})
            mismatches.append({
                "instrument": symbol.instrument, "kind": "duplicate_gate",
                "gate": ",".join(dupes), "stage": symbol.stage,
                "detail": "gate recorded more than once for one symbol",
            })
        allowed = _STAGE_GATES.get(symbol.stage)
        if allowed is None:
            mismatches.append({
                "instrument": symbol.instrument, "kind": "unknown_stage",
                "gate": None, "stage": symbol.stage,
                "detail": f"unknown trace stage {symbol.stage!r}",
            })
            continue
        # R-02: every recorded gate must be well-formed — right types,
        # a valid comparison, a boolean outcome for eligibility gates,
        # and an outcome that agrees with its own value/threshold.
        # A gate that merely *looks* recorded (a string where a number
        # belongs, a passed flag flipped while the value stayed) must
        # not pass this check.
        for gate in symbol.gates:
            mismatches.extend(_validate_gate_schema(symbol, gate))
        for name in sorted(present - allowed):
            mismatches.append({
                "instrument": symbol.instrument, "kind": "unexpected_gate",
                "gate": name, "stage": symbol.stage,
                "detail": f"gate {name} is not evaluated at stage {symbol.stage}",
            })
        required = set(_PREFILTER_GATES)
        if symbol.stage in ("universe", "analysis", "ranked"):
            if symbol.stage == "universe":
                required.add("volume_rank_analysis")
            else:
                # A symbol that passed the top-N cut never records the
                # cut gate: its absence is "not evaluated", not a gap.
                if "volume_rank_analysis" in present:
                    mismatches.append({
                        "instrument": symbol.instrument,
                        "kind": "unexpected_gate",
                        "gate": "volume_rank_analysis", "stage": symbol.stage,
                        "detail": "cut gate recorded for a symbol that passed the cut",
                    })
        if symbol.stage in ("analysis", "ranked"):
            required |= {"quote_volume", "spread", "listing_age"}
            if "candle_stage_error" not in present:
                required |= {"candle_fetch", "closed_candles", "candle_fresh"}
                fresh = symbol.gate("candle_fresh")
                if fresh is not None and fresh.passed is True:
                    required.add("data_points")
                    points = symbol.gate("data_points")
                    if points is not None and points.passed is True:
                        # C-07: a Bollinger+ADX cycle that got past
                        # data_points must record whether the signal
                        # candle traded; an EMA cycle never records
                        # the gate, so its presence there is foreign.
                        if trace.config.get("strategy") == "bollinger_adx":
                            required.add("signal_candle_traded")
                        elif "signal_candle_traded" in present:
                            mismatches.append({
                                "instrument": symbol.instrument,
                                "kind": "unexpected_gate",
                                "gate": "signal_candle_traded",
                                "stage": symbol.stage,
                                "detail": "signal_candle_traded is only "
                                          "evaluated for the "
                                          "bollinger_adx strategy",
                            })
                        traded = symbol.gate("signal_candle_traded")
                        if traded is None or traded.passed is True:
                            required.add("volatility_available")
                        # Reaudit-3: a Bollinger+ADX cycle that got
                        # past volatility_available must record the
                        # frozen-pair verdict; an EMA cycle never
                        # records the gate, so its presence there is
                        # foreign. (A pair gate without a passing
                        # volatility_available is caught by the
                        # dependency check.)
                        vol_available = symbol.gate("volatility_available")
                        if vol_available is not None \
                                and vol_available.passed is True:
                            if trace.config.get("strategy") == "bollinger_adx":
                                required.add("lengan_c_pair")
                            elif "lengan_c_pair" in present:
                                mismatches.append({
                                    "instrument": symbol.instrument,
                                    "kind": "unexpected_gate",
                                    "gate": "lengan_c_pair",
                                    "stage": symbol.stage,
                                    "detail": "lengan_c_pair is only "
                                              "evaluated for the "
                                              "bollinger_adx strategy",
                                })
        if symbol.stage == "analysis":
            # Ranking gates are all-or-none at analysis: present means
            # rank_candidates ran and the candidate failed ranking;
            # a partial set is a dropped gate, never a pass.
            ranking_gates = {"duplicate_candidate",
                             "candidate_well_formed", "volatility"}
            if present & ranking_gates:
                required |= ranking_gates
        if symbol.stage == "ranked":
            required |= {"duplicate_candidate", "candidate_well_formed",
                         "volatility"}
            if "signal_computed" not in present:
                # The required signal gate follows the trace's strategy:
                # "bollinger_adx" records bollinger_adx_signal, any
                # other strategy (including traces that predate the
                # strategy field, which are EMA by construction)
                # records ema_signal. The other signal gate must not
                # appear on the same symbol either — it is caught by
                # the unexpected-gate loop below.
                required.add("bollinger_adx_signal" if trace.config.get(
                    "strategy") == "bollinger_adx" else "ema_signal")
            if symbol.gate("ema_signal") is not None \
                    and symbol.gate("bollinger_adx_signal") is not None:
                mismatches.append({
                    "instrument": symbol.instrument,
                    "kind": "unexpected_gate",
                    "gate": "bollinger_adx_signal", "stage": symbol.stage,
                    "detail": "both signal gates recorded for one symbol; "
                              "the runtime records exactly one",
                })
            computed = symbol.gate("signal_computed")
            if computed is not None and computed.passed is not False:
                mismatches.append({
                    "instrument": symbol.instrument,
                    "kind": "unexpected_gate_value",
                    "gate": "signal_computed", "stage": symbol.stage,
                    "detail": "signal_computed is only ever recorded on failure",
                })
            # C-02: a ranked Bollinger buy must pin the equity its
            # sizing cap used (or its absence, which refuses the
            # plan); any other symbol never records the gate.
            signal_gate = symbol.gate("bollinger_adx_signal")
            is_bollinger_buy = (
                trace.config.get("strategy") == "bollinger_adx"
                and signal_gate is not None
                and isinstance(signal_gate.value, dict)
                and signal_gate.value.get("action") == "buy")
            if is_bollinger_buy:
                required.add("equity_cap")
            elif "equity_cap" in present:
                mismatches.append({
                    "instrument": symbol.instrument,
                    "kind": "unexpected_gate",
                    "gate": "equity_cap", "stage": symbol.stage,
                    "detail": "equity_cap is only evaluated for a "
                              "ranked bollinger_adx buy signal",
                })
        for name in sorted(required - present):
            mismatches.append({
                "instrument": symbol.instrument,
                "kind": "missing_required_gate",
                "gate": name, "stage": symbol.stage,
                "detail": f"required gate {name} not recorded for stage {symbol.stage}; "
                          "a gate that was not recorded must not be read as passed",
            })
        # R-02: inter-gate dependencies — a later gate must not claim
        # success its prerequisite denies or omits.
        mismatches.extend(_validate_gate_dependencies(symbol))
        # The allowlist gate must be evaluated exactly when the
        # instrument id is well-formed; for a malformed id it is
        # recorded as informational ("not evaluated").
        allowlist_gate = symbol.gate("allowlist")
        format_gate = symbol.gate("symbol_format")
        if allowlist_gate is None:
            mismatches.append({
                "instrument": symbol.instrument,
                "kind": "missing_required_gate",
                "gate": "allowlist", "stage": symbol.stage,
                "detail": "allowlist gate missing",
            })
        elif format_gate is not None and format_gate.passed is True \
                and allowlist_gate.passed is None:
            mismatches.append({
                "instrument": symbol.instrument,
                "kind": "gate_not_evaluated",
                "gate": "allowlist", "stage": symbol.stage,
                "detail": "allowlist not evaluated for a well-formed instrument id",
            })
        elif format_gate is not None and format_gate.passed is False \
                and allowlist_gate.passed is not None:
            mismatches.append({
                "instrument": symbol.instrument,
                "kind": "unexpected_gate_value",
                "gate": "allowlist", "stage": symbol.stage,
                "detail": "allowlist evaluated for a malformed instrument id",
            })
    return mismatches


# ---------------------------------------------------------------------------
# C-05 (reaudit): strategy-era evidence beyond the in-config marker
# ---------------------------------------------------------------------------

def check_strategy_era(trace: DecisionTrace) -> list[dict]:
    """Fail closed when a new-era trace lost its strategy identity.

    The config_schema_version marker alone cannot prove era: deleting
    the marker together with the strategy fields used to make a
    new-era trace read as legacy EMA. Era is therefore proven by ANY
    new-era artifact the record really carries:

    - the config_schema_version marker;
    - any strategy field in config (pre-marker PR #36 traces carry
      all five; a partial set is identity loss, not legacy);
    - a fixed_pct entry-plan policy string in config (fixed_pct
      exists only for Lengan C; the CLI sets it only alongside
      bollinger_adx);
    - a Bollinger+ADX-only gate (bollinger_adx_signal on ranked
      symbols, signal_candle_traded on symbols that passed
      data_points, lengan_c_pair on symbols that passed
      volatility_available) on any symbol.

    When era evidence exists, the strategy identity must be complete
    (all five fields); otherwise the trace is NOT_REPRODUCIBLE with
    the cause named — never silently read as legacy EMA. Gates that
    contradict a complete config identity (Bollinger gates under an
    EMA config, an EMA signal gate under a Bollinger config) are
    likewise mismatches, as is a fixed_pct plan string under a
    complete non-Bollinger identity (reaudit-3: fixed_pct was era
    evidence only against incomplete identity, so a complete EMA
    identity carrying it replayed clean). A trace with no era
    artifact at all is legacy EMA and keeps its historical replay.

    ``bar == "4H"`` is deliberately NOT era evidence: EMA on 4H is a
    legitimate configuration, and treating 4H as new-era would break
    historical EMA 4H replay. The residual is a Bollinger cycle in
    which no symbol passed data_points (so no era gate was recorded)
    whose marker and strategy fields were also deleted: nothing in
    the record then distinguishes it from a legacy EMA cycle, and
    its all-blocked decisions genuinely reproduce as EMA. No buy can
    hide that way — a buy requires a ranked symbol, which always
    carries the bollinger_adx_signal era gate.
    """
    config = trace.config if isinstance(trace.config, dict) else {}
    present_fields = [f for f in _STRATEGY_FIELDS if f in config]
    bollinger_gate_symbols = [
        s.instrument for s in trace.symbols
        if any(g.gate in _BOLLINGER_ERA_GATES for g in s.gates)]
    ema_gate_symbols = [
        s.instrument for s in trace.symbols
        if s.gate("ema_signal") is not None]
    evidence = []
    if "config_schema_version" in config:
        evidence.append("config_schema_version marker")
    if present_fields:
        evidence.append(f"strategy fields {present_fields}")
    plan = config.get("entry_plan_policy")
    fixed_pct = isinstance(plan, str) and "fixed_pct" in plan
    if fixed_pct:
        evidence.append("fixed_pct entry-plan policy")
    if bollinger_gate_symbols:
        evidence.append(
            f"Bollinger+ADX gates on {bollinger_gate_symbols}")
    mismatches = []
    identity_complete = len(present_fields) == len(_STRATEGY_FIELDS)
    strategy = config.get("strategy")
    if evidence and not identity_complete:
        missing = [f for f in _STRATEGY_FIELDS if f not in config]
        mismatches.append({
            "instrument": None, "kind": "strategy_era_unidentified",
            "stored": present_fields, "replayed": None,
            "detail": "trace carries new-era evidence ("
                      + "; ".join(evidence)
                      + f") but its strategy identity is incomplete "
                        f"(missing {missing}); a new-era trace that "
                        "lost its strategy identity must not be read "
                        "as legacy EMA",
        })
    if identity_complete and bollinger_gate_symbols \
            and strategy != "bollinger_adx":
        mismatches.append({
            "instrument": None, "kind": "strategy_era_contradiction",
            "stored": strategy, "replayed": "bollinger_adx",
            "detail": f"Bollinger+ADX gates recorded on "
                      f"{bollinger_gate_symbols} but config strategy "
                      f"is {strategy!r}; the gates prove the cycle "
                      "ran bollinger_adx",
        })
    if ema_gate_symbols and strategy == "bollinger_adx":
        mismatches.append({
            "instrument": None, "kind": "strategy_era_contradiction",
            "stored": strategy, "replayed": "ema",
            "detail": f"ema_signal gate recorded on "
                      f"{ema_gate_symbols} but config strategy is "
                      "'bollinger_adx'; the runtime records exactly "
                      "one strategy's signal gate",
        })
    if fixed_pct and identity_complete and strategy != "bollinger_adx":
        mismatches.append({
            "instrument": None, "kind": "strategy_era_contradiction",
            "stored": strategy, "replayed": "bollinger_adx",
            "detail": "entry_plan_policy carries fixed_pct, which "
                      "exists only for Lengan C (bollinger_adx), but "
                      f"config strategy is {strategy!r}; a fixed_pct "
                      "plan under a non-Bollinger identity is "
                      "contradictory",
        })
    return mismatches


# ---------------------------------------------------------------------------
# F-01: replay the actual pipeline from the stored raw snapshot
# ---------------------------------------------------------------------------

def _policy_from_config(config: dict):
    """Rebuild the RuntimePolicy a trace's config dict pins.

    ``entry_plan_policy`` is stored as a string and is not needed by
    the replay (no entry planning happens here), so it is always None.
    Every other field is required: a config missing a field cannot be
    replayed faithfully, and the RuntimePolicy validation rejects a
    tampered config instead of silently defaulting it.
    """
    from .runtime import RuntimePolicy

    fields = {
        "bar", "candle_limit", "max_symbols_to_analyze", "min_quote_volume",
        "max_spread_pct", "min_volatility_pct", "max_volatility_pct",
        "min_listing_age_days", "min_data_points", "fast_ema", "slow_ema",
        "max_candle_age_intervals", "max_ticker_age_ms",
    }
    # Strategy fields are optional ONLY in a legacy config (no
    # config_schema_version marker AND no strategy field at all):
    # traces written before the Bollinger+ADX strategy existed carry
    # none of them, and are EMA by construction — the only strategy
    # that existed then. Defaulting them (instead of failing) keeps
    # those traces replayable; a config that carries them is still
    # compared exactly by compare_decisions and by
    # verify_trace_integrity against an expected configuration. A
    # config WITH the marker (schema version 2, audit C-05) must
    # carry every strategy field: a new-schema trace that lost them
    # is corrupt or tampered, and defaulting it to EMA would silently
    # rewrite its strategy — fail closed instead. The same holds for
    # a config carrying SOME strategy fields without the marker
    # (reaudit C-05): partial identity is identity loss, never
    # legacy, so the missing fields are not defaulted either. An
    # unknown marker value is likewise rejected: this code cannot
    # faithfully replay a schema it does not understand. Era
    # evidence outside the config (Bollinger gates, fixed_pct plan
    # string) is checked at trace level by check_strategy_era().
    strategy_defaults = dict(_STRATEGY_DEFAULTS)
    if not isinstance(config, dict):
        raise ValueError("trace config must be a dict")
    missing = sorted(fields - set(config))
    if missing:
        raise ValueError(f"trace config is missing fields: {', '.join(missing)}")
    if "config_schema_version" in config:
        marker = config["config_schema_version"]
        if (isinstance(marker, bool) or not isinstance(marker, int)
                or marker != CONFIG_SCHEMA_VERSION):
            raise ValueError(
                f"unsupported config_schema_version {marker!r}; "
                f"this code replays schema version "
                f"{CONFIG_SCHEMA_VERSION} or legacy configs without "
                f"the marker")
    if "config_schema_version" in config or any(
            f in config for f in strategy_defaults):
        missing_strategy = sorted(set(strategy_defaults) - set(config))
        if missing_strategy:
            raise ValueError(
                "trace config carries strategy-era evidence (schema "
                "marker or partial strategy fields) but is missing "
                f"strategy fields: {', '.join(missing_strategy)}")
    kwargs = {key: config[key] for key in fields}
    for key, default in strategy_defaults.items():
        kwargs[key] = config.get(key, default)
    # C-02: equity_quote is optional only for traces written before
    # the equity wiring (absent reads as "not observed"); a present
    # value must parse as a positive finite decimal — RuntimePolicy
    # validation rejects anything else instead of defaulting it.
    equity_raw = config.get("equity_quote")
    if equity_raw is not None:
        from decimal import Decimal, InvalidOperation
        try:
            kwargs["equity_quote"] = Decimal(str(equity_raw))
        except (InvalidOperation, TypeError, ValueError) as exc:
            raise ValueError(
                f"trace config equity_quote is invalid: {equity_raw!r}"
            ) from exc
    return RuntimePolicy(entry_plan_policy=None, **kwargs)


def replay_pipeline(*, instruments, tickers, candles, policy, now_ms,
                    source_sha) -> dict:
    """Re-run the ACTUAL pipeline from a stored raw snapshot (F-01).

    Runs ``build_candidates``, the candle stage, ``rank_candidates``
    and the configured signal detail function (``trend_signal_detail``
    for EMA, ``bollinger_adx_signal_detail`` for Bollinger+ADX) — the
    same functions the runtime ran — over the raw instrument / ticker
    / candle rows, with no client and no state. Returns {"trace":
    DecisionTrace | None, "not_reproducible": [...], "checked":
    {"symbols": n}}.

    Anything the replay cannot run is reported in
    "not_reproducible" instead of being silently skipped: a missing
    candle set for an analysed symbol, an invalid configuration, or a
    prefilter failure. A replay that cannot run is NOT_REPRODUCIBLE,
    never a clean PASS. The older ``replay_decisions`` only re-checks
    stored gate values against stored thresholds; this function
    recomputes the gates themselves from the raw rows.
    """
    from .allowlist import ALLOWLIST_VERSION, LENGAN_C_PAIRS
    from .runtime import ReadOnlyRuntime
    from .scanner import (
        build_candidates, candle_range_volatility, rank_candidates,
        signal_candle_traded, valid_traded_candle_count,
    )
    from .strategy import (
        Signal, bollinger_adx_signal_detail, closed_candles,
        trend_signal_detail,
    )

    not_reproducible: list[str] = []
    try:
        policy = _policy_from_config(policy) if isinstance(policy, dict) else policy
        interval = ReadOnlyRuntime.BAR_MS[policy.bar]
    except (ValueError, TypeError, KeyError) as exc:
        return {"trace": None,
                "not_reproducible": [f"invalid config: {exc}"],
                "checked": {"symbols": 0}}

    traces: dict[str, SymbolTrace] = {}

    def trace_symbol(instrument: str) -> SymbolTrace:
        symbol = traces.get(instrument)
        if symbol is None:
            symbol = SymbolTrace(instrument=instrument, stage="prefilter",
                                 decision="blocked")
            traces[instrument] = symbol
        return symbol

    def merge_gates(symbol: SymbolTrace, gates: list[GateResult]) -> None:
        seen = {g.gate for g in symbol.gates}
        for gate in gates:
            if gate.gate not in seen:
                symbol.gates.append(gate)
                seen.add(gate.gate)

    # Prefilter: the actual build_candidates, over the stored feed.
    prefilter_records: list[dict] = []
    try:
        raw_candidates = build_candidates(
            instruments, tickers, now_ms=now_ms,
            max_ticker_age_ms=policy.max_ticker_age_ms,
            rejections=[], trace=prefilter_records,
            top_n=policy.max_symbols_to_analyze)
    except (ValueError, TypeError) as exc:
        return {"trace": None,
                "not_reproducible": [f"prefilter replay failed: {exc}"],
                "checked": {"symbols": 0}}
    for record in prefilter_records:
        symbol = trace_symbol(record["instrument"])
        symbol.instrument_row = record.get("instrument_row")
        symbol.ticker_row = record.get("ticker_row")
        merge_gates(symbol, record["gates"])

    # Top-N cut, exactly as the runtime applies it.
    raw_candidates.sort(key=lambda x: (x.quote_volume, -x.spread_pct),
                        reverse=True)
    for position, candidate in enumerate(raw_candidates):
        symbol = trace_symbol(candidate.inst_id)
        if position < policy.max_symbols_to_analyze:
            symbol.stage = "analysis"
        else:
            merge_gates(symbol, [GateResult(
                "volume_rank_analysis", False, position + 1,
                policy.max_symbols_to_analyze, COMPARISON_LTE,
                f"candidate volume rank {position + 1} exceeds "
                f"top-{policy.max_symbols_to_analyze}")])
            symbol.stage = "universe"

    # Candle stage, from the stored candles — no client call.
    enriched = []
    candles_by_id: dict[str, list] = {}
    for candidate in raw_candidates[:policy.max_symbols_to_analyze]:
        symbol = trace_symbol(candidate.inst_id)
        merge_gates(symbol, [
            GateResult(
                "quote_volume",
                candidate.quote_volume >= policy.min_quote_volume,
                candidate.quote_volume, policy.min_quote_volume,
                COMPARISON_GTE,
                "" if candidate.quote_volume >= policy.min_quote_volume
                else f"quote_volume {candidate.quote_volume} below minimum "
                     f"{policy.min_quote_volume}"),
            GateResult(
                "spread", 0 <= candidate.spread_pct <= policy.max_spread_pct,
                candidate.spread_pct, [0.0, policy.max_spread_pct],
                COMPARISON_RANGE,
                "" if 0 <= candidate.spread_pct <= policy.max_spread_pct
                else f"spread_pct {candidate.spread_pct} outside "
                     f"[0, {policy.max_spread_pct}]"),
            GateResult(
                "listing_age",
                candidate.listing_age_days >= policy.min_listing_age_days,
                candidate.listing_age_days, policy.min_listing_age_days,
                COMPARISON_GTE,
                "" if candidate.listing_age_days >= policy.min_listing_age_days
                else f"listing_age_days {candidate.listing_age_days} below "
                     f"minimum {policy.min_listing_age_days}"),
        ])
        if candidate.inst_id not in candles or candles[candidate.inst_id] is None:
            # The runtime evaluated this symbol's candle gates from
            # candles it fetched; without them the replay cannot run.
            not_reproducible.append(
                f"candles unavailable for {candidate.inst_id}")
            continue
        fetched = candles[candidate.inst_id]
        try:
            if not isinstance(fetched, list):
                raise ValueError("invalid candle response")
            merge_gates(symbol, [GateResult(
                "candle_fetch", True, True, None, COMPARISON_BOOL, "")])
            # Stored as soon as the fetch succeeds, exactly as the
            # runtime stores them, so a later failure is itself
            # reproducible from the same snapshot.
            symbol.candles = fetched
            symbol.candles_sha256 = candles_sha256(fetched)
            closed = closed_candles(fetched)
            merge_gates(symbol, [GateResult(
                "closed_candles", None, len(closed), None, COMPARISON_INFO,
                f"{len(closed)} confirmed candles")])
            if not closed:
                merge_gates(symbol, [GateResult(
                    "candle_fresh", False, None,
                    interval * policy.max_candle_age_intervals,
                    COMPARISON_LTE, "no confirmed candles")])
                continue
            last_ts = int(closed[-1][0])
            age_ms = now_ms - last_ts
            fresh = 0 <= age_ms <= interval * policy.max_candle_age_intervals
            merge_gates(symbol, [GateResult(
                "candle_fresh", fresh, age_ms,
                interval * policy.max_candle_age_intervals, COMPARISON_LTE,
                "" if fresh
                else f"last closed candle is {age_ms}ms old, limit "
                     f"{interval * policy.max_candle_age_intervals}ms")])
            if not fresh:
                continue
            points = valid_traded_candle_count(fetched)
            points_ok = points >= policy.min_data_points
            merge_gates(symbol, [GateResult(
                "data_points", points_ok, points, policy.min_data_points,
                COMPARISON_GTE,
                "" if points_ok
                else f"valid traded candles {points} below minimum "
                     f"{policy.min_data_points}")])
            if not points_ok:
                continue
            if policy.strategy == "bollinger_adx":
                # C-07 mirror of the runtime validation gate.
                traded = signal_candle_traded(fetched)
                merge_gates(symbol, [GateResult(
                    "signal_candle_traded", traded, traded, None,
                    COMPARISON_BOOL,
                    "" if traded
                    else "signal candle has no traded volume "
                         "(latest closed candle is not a valid "
                         "traded candle)")])
                if not traded:
                    continue
            volatility, volatility_points = candle_range_volatility(
                fetched, window=24)
            vol_ok = volatility_points >= 1
            merge_gates(symbol, [GateResult(
                "volatility_available", vol_ok, volatility_points, 1,
                COMPARISON_GTE,
                "" if vol_ok else "no volatility observations")])
            if not vol_ok:
                continue
            if policy.strategy == "bollinger_adx":
                # Reaudit-3 mirror of the runtime frozen-pair gate.
                in_pair = candidate.inst_id in LENGAN_C_PAIRS
                merge_gates(symbol, [GateResult(
                    "lengan_c_pair", in_pair, in_pair, None,
                    COMPARISON_BOOL,
                    "" if in_pair
                    else "outside the frozen Lengan C pair "
                         "(BTC-USDT, ETH-USDT); preregistration "
                         "2026-12-08")])
                if not in_pair:
                    continue
            candles_by_id[candidate.inst_id] = fetched
            enriched.append(type(candidate)(
                candidate.inst_id, candidate.quote_volume,
                candidate.spread_pct, volatility,
                candidate.listing_age_days, points))
        except Exception as exc:
            if not any(g.gate == "candle_stage_error" for g in symbol.gates):
                merge_gates(symbol, [GateResult(
                    "candle_stage_error", False, False, None,
                    COMPARISON_BOOL,
                    f"candle stage failed: {type(exc).__name__}")])

    # Ranking: the actual rank_candidates.
    rank_records: list[dict] = []
    ranked = rank_candidates(
        enriched, min_quote_volume=policy.min_quote_volume,
        max_spread_pct=policy.max_spread_pct,
        min_volatility_pct=policy.min_volatility_pct,
        max_volatility_pct=policy.max_volatility_pct,
        min_listing_age_days=policy.min_listing_age_days,
        min_data_points=policy.min_data_points,
        rejections=[], trace=rank_records,
    )
    ranked_ids = {c.inst_id for c in ranked}
    for record in rank_records:
        symbol = trace_symbol(record["instrument"])
        merge_gates(symbol, record["gates"])
        if record["instrument"] in ranked_ids:
            symbol.stage = "ranked"

    # Signal stage: the actual signal detail function for the
    # configured strategy — the same dispatch the runtime uses.
    for candidate in ranked:
        try:
            fetched = candles_by_id[candidate.inst_id]
            if policy.strategy == "bollinger_adx":
                detail = bollinger_adx_signal_detail(
                    fetched, policy.bb_period, policy.bb_std_mult,
                    policy.adx_period, policy.adx_threshold)
                signal = Signal(detail.action, detail.reason, detail.candle_ts)
                symbol = trace_symbol(candidate.inst_id)
                merge_gates(symbol, [GateResult(
                    "bollinger_adx_signal", None,
                    {"action": detail.action, "reason": detail.reason,
                     "sma30_last": detail.sma30_last,
                     "bb_upper_last": detail.bb_upper_last,
                     "close_last": detail.close_last,
                     "adx_last": detail.adx_last,
                     "plus_di_last": detail.plus_di_last,
                     "minus_di_last": detail.minus_di_last,
                     "candle_ts": detail.candle_ts},
                    None, COMPARISON_INFO, detail.reason)])
            else:
                detail = trend_signal_detail(
                    fetched, policy.fast_ema, policy.slow_ema)
                signal = Signal(detail.action, detail.reason, detail.candle_ts)
                symbol = trace_symbol(candidate.inst_id)
                merge_gates(symbol, [GateResult(
                    "ema_signal", None,
                    {"action": detail.action, "reason": detail.reason,
                     "fast_last": detail.ema_fast_last,
                     "slow_last": detail.ema_slow_last,
                     "fast_prev": detail.ema_fast_prev,
                     "slow_prev": detail.ema_slow_prev,
                     "candle_ts": detail.candle_ts},
                    None, COMPARISON_INFO, detail.reason)])
            if signal.candle_ts <= 0:
                merge_gates(symbol, [GateResult(
                    "signal_computed", False, False, None, COMPARISON_BOOL,
                    "signal has no candle timestamp")])
                continue
            if policy.strategy == "bollinger_adx" \
                    and signal.action == "buy":
                # C-02 mirror: the equity pinned in the config is
                # what the sizing cap used (or its absence).
                equity = policy.equity_quote
                merge_gates(symbol, [GateResult(
                    "equity_cap", None,
                    {"equity_quote": (None if equity is None
                                      else format(equity, "f")),
                     "equity_cap_applied": equity is not None},
                    None, COMPARISON_INFO,
                    "0.5% of observed equity caps Lengan C sizing"
                    if equity is not None else
                    "no observed equity: candidate plan refused "
                    "fail-closed (C-02)")])
        except Exception as exc:
            symbol = trace_symbol(candidate.inst_id)
            if not any(g.gate == "signal_computed" for g in symbol.gates):
                merge_gates(symbol, [GateResult(
                    "signal_computed", False, False, None, COMPARISON_BOOL,
                    f"signal or plan stage failed: {type(exc).__name__}")])

    bar_ms = ReadOnlyRuntime.BAR_MS[policy.bar]
    expected_slot = (now_ms // bar_ms) * bar_ms - bar_ms
    for symbol in traces.values():
        finalize_symbol(symbol)
    replayed = DecisionTrace(
        cycle_id="replay",
        candle_ts=expected_slot if expected_slot > 0 else 0,
        bar=policy.bar,
        source_sha=source_sha,
        now_ms=now_ms,
        config=policy_config(policy),
        allowlist_version=ALLOWLIST_VERSION,
        allowlist_sha256=allowlist_sha256(),
        symbols=[traces[key] for key in sorted(traces)],
        raw_instruments=list(instruments),
        raw_tickers=list(tickers),
        snapshot_manifest=build_snapshot_manifest(
            instruments, tickers,
            [traces[key] for key in sorted(traces)]),
        evidence_status=(
            "evidence" if is_valid_source_sha(source_sha)
            else "not_evidence:invalid_source_sha"),
    )
    return {"trace": replayed, "not_reproducible": not_reproducible,
            "checked": {"symbols": len(traces)}}


def _values_equal(left, right) -> bool:
    """Deep value comparison with float tolerance (for gate values)."""
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(
            _values_equal(left[key], right[key]) for key in left)
    if isinstance(left, (list, tuple)) and isinstance(right, (list, tuple)):
        return len(left) == len(right) and all(
            _values_equal(a, b) for a, b in zip(left, right))
    return _close_enough(left, right)


def compare_decisions(trace: DecisionTrace, replayed: DecisionTrace) -> dict:
    """Diff a stored trace against its pipeline replay.

    Compares the full symbol set, the volume ranks, every gate
    (presence, outcome, value, threshold, comparison, reason), the
    signal detail behind each signal, the final decisions, the candle
    hashes, and the provenance (source SHA, configuration, allowlist).
    Returns {"mismatches": [...], "checked": n}. Each mismatch names
    the symbol, the kind, both values, and the cause — a replay that
    disagrees anywhere is not a reproduction.
    """
    mismatches = []
    stored = {s.instrument: s for s in trace.symbols}
    played = {s.instrument: s for s in replayed.symbols}
    for inst in sorted(set(stored) - set(played)):
        mismatches.append({
            "instrument": inst, "kind": "missing_symbol",
            "stored": "present", "replayed": "absent",
            "detail": "symbol in stored trace but not in replay",
        })
    for inst in sorted(set(played) - set(stored)):
        mismatches.append({
            "instrument": inst, "kind": "extra_symbol",
            "stored": "absent", "replayed": "present",
            "detail": "symbol in replay but not in stored trace",
        })
    for inst in sorted(set(stored) & set(played)):
        left, right = stored[inst], played[inst]
        if left.stage != right.stage:
            mismatches.append({
                "instrument": inst, "kind": "stage_mismatch",
                "stored": left.stage, "replayed": right.stage,
                "detail": "stage differs between stored trace and replay",
            })
        if left.decision != right.decision:
            mismatches.append({
                "instrument": inst, "kind": "decision_mismatch",
                "stored": left.decision, "replayed": right.decision,
                "detail": "final decision differs between stored trace and replay",
            })
        left_gates = {g.gate: g for g in left.gates}
        right_gates = {g.gate: g for g in right.gates}
        for name in sorted(set(left_gates) - set(right_gates)):
            mismatches.append({
                "instrument": inst, "kind": "missing_gate",
                "gate": name, "stored": "present", "replayed": "absent",
                "detail": f"gate {name} recorded in stored trace but not reproduced",
            })
        for name in sorted(set(right_gates) - set(left_gates)):
            mismatches.append({
                "instrument": inst, "kind": "extra_gate",
                "gate": name, "stored": "absent", "replayed": "present",
                "detail": f"gate {name} reproduced but not recorded in stored trace",
            })
        for name in sorted(set(left_gates) & set(right_gates)):
            a, b = left_gates[name], right_gates[name]
            if a.passed != b.passed or a.comparison != b.comparison:
                mismatches.append({
                    "instrument": inst, "kind": "gate_mismatch", "gate": name,
                    "stored": (a.passed, a.comparison),
                    "replayed": (b.passed, b.comparison),
                    "detail": f"gate {name} outcome or comparison differs",
                })
            elif not _values_equal(a.value, b.value):
                mismatches.append({
                    "instrument": inst, "kind": "gate_mismatch", "gate": name,
                    "stored": a.value, "replayed": b.value,
                    "detail": f"gate {name} value differs",
                })
            elif not _values_equal(a.threshold, b.threshold):
                mismatches.append({
                    "instrument": inst, "kind": "gate_mismatch", "gate": name,
                    "stored": a.threshold, "replayed": b.threshold,
                    "detail": f"gate {name} threshold differs",
                })
            elif a.reason != b.reason:
                mismatches.append({
                    "instrument": inst, "kind": "gate_mismatch", "gate": name,
                    "stored": a.reason, "replayed": b.reason,
                    "detail": f"gate {name} reason differs",
                })
        if left.candles_sha256 != right.candles_sha256:
            mismatches.append({
                "instrument": inst, "kind": "candles_sha_mismatch",
                "stored": left.candles_sha256,
                "replayed": right.candles_sha256,
                "detail": "candle snapshot hash differs between stored trace and replay",
            })
    if trace.source_sha != replayed.source_sha:
        mismatches.append({
            "instrument": None, "kind": "source_sha_mismatch",
            "stored": trace.source_sha, "replayed": replayed.source_sha,
            "detail": "source SHA differs between stored trace and replay",
        })
    # The entry-plan policy is stored as a string and the replay never
    # plans entries, so it cannot be reconstructed here — it is
    # excluded from the *decision* comparison. It is NOT excluded
    # from provenance: verify_trace_integrity compares it as a string
    # against an expected configuration when one is supplied (R-03),
    # and reports the configuration UNBOUND when none is. Every other
    # config field must match exactly. Strategy fields defaulted by
    # _policy_from_config (traces predating the Bollinger+ADX strategy
    # carry none, and are EMA by construction) are normalised on both
    # sides first, so an old trace does not mismatch its own replay
    # merely for lacking fields that did not exist when it was written.
    strategy_defaults = {
        "strategy": "ema",
        "bb_period": 30,
        "bb_std_mult": 2.5,
        "adx_period": 14,
        "adx_threshold": 25.0,
    }

    def _with_strategy_defaults(config: dict) -> dict:
        merged = dict(config)
        for key, default in strategy_defaults.items():
            merged.setdefault(key, default)
        return merged

    compared_config = _with_strategy_defaults({
        key: value for key, value in trace.config.items()
        if key != "entry_plan_policy"
    })
    replayed_config = _with_strategy_defaults({
        key: value for key, value in replayed.config.items()
        if key != "entry_plan_policy"
    })
    # C-05: a legacy stored config has no schema marker; the replay
    # always writes the current one. The marker's ABSENCE in a legacy
    # trace is not a decision difference, so it is normalised away
    # only then — a stored marker is compared exactly.
    if "config_schema_version" not in trace.config:
        compared_config.pop("config_schema_version", None)
        replayed_config.pop("config_schema_version", None)
    # C-02: same normalisation for equity_quote — traces written
    # before the equity wiring carry no such field, and its absence
    # is not a decision difference; a stored value compares exactly.
    if "equity_quote" not in trace.config:
        compared_config.pop("equity_quote", None)
        replayed_config.pop("equity_quote", None)
    if compared_config != replayed_config:
        differing = sorted(
            key for key in set(compared_config) | set(replayed_config)
            if compared_config.get(key) != replayed_config.get(key))
        mismatches.append({
            "instrument": None, "kind": "config_mismatch",
            "stored": {k: compared_config.get(k) for k in differing},
            "replayed": {k: replayed_config.get(k) for k in differing},
            "detail": f"configuration differs on: {', '.join(differing)}",
        })
    if (trace.allowlist_version != replayed.allowlist_version
            or trace.allowlist_sha256 != replayed.allowlist_sha256):
        mismatches.append({
            "instrument": None, "kind": "allowlist_mismatch",
            "stored": (trace.allowlist_version, trace.allowlist_sha256),
            "replayed": (replayed.allowlist_version,
                         replayed.allowlist_sha256),
            "detail": "allowlist version or set hash differs",
        })
    # R-01: the replayed manifest is computed from the same raw rows,
    # so a stored manifest that no longer matches its own feed is a
    # second, independent catch for snapshot tampering.
    if trace.snapshot_manifest != replayed.snapshot_manifest:
        mismatches.append({
            "instrument": None, "kind": "snapshot_manifest_mismatch",
            "stored": (trace.snapshot_manifest or {}).get("manifest_sha256"),
            "replayed": (replayed.snapshot_manifest or {}).get("manifest_sha256"),
            "detail": "snapshot manifest differs between stored trace and replay",
        })
    return {"mismatches": mismatches,
            "checked": len(set(stored) & set(played))}


def _compare_config(stored: dict, expected: dict) -> list[dict]:
    """Diff a stored trace config against an expected configuration.

    Every field is compared, including ``entry_plan_policy`` as a
    string — it is never silently excluded from the provenance claim.
    A difference is a *config* mismatch, not a decision mismatch: a
    config change that alters no decision is still detected here,
    while the signal-decision claim stays separate (R-03). The replay
    cannot reconstruct ``entry_plan_policy`` (it never plans entries),
    so without an expected policy to compare against, that field's
    provenance is unbound — it must never be read as verified.
    """
    mismatches = []
    for key in sorted(set(stored) | set(expected)):
        if stored.get(key) != expected.get(key):
            mismatches.append({
                "instrument": None, "kind": "config_mismatch",
                "stored": stored.get(key), "expected": expected.get(key),
                "detail": f"configuration field {key!r} differs from the "
                          "expected configuration",
            })
    return mismatches


def verify_trace_integrity(trace, *, expected_source_sha=None,
                           expected_config=None, expected_feed=None) -> dict:
    """Single choke point: is this stored trace reproducible? (F-01–F-06)

    Runs, in order: the snapshot-manifest check (R-01); the
    feed-completeness check (PR #34); source-SHA validity (F-06) and
    identity against the expected commit when one is given; allowlist
    version/hash; metric verification from the raw snapshot — including
    the candle SHA-256 check (F-02) and the full EMA recompute (F-03);
    the per-stage required-gate contract (F-04/F-09) with gate schema
    validation (R-02); and the full pipeline replay with its
    comparison (F-01).

    The result keeps four claims strictly apart (R-03/R-04/P1-D/PR #34):

    - ``decision_status`` — ``SIGNAL_DECISION_REPRODUCIBLE`` when the
      replay, the metrics, the gates, the manifest, and the
      feed-completeness record all agree; the legacy ``status`` field
      carries the same verdict as ``REPRODUCIBLE`` /
      ``NOT_REPRODUCIBLE``. A decision can reproduce from the stored
      snapshot and config even when the config itself is not proven
      to be the runtime's.
    - ``config_status`` — ``RUNTIME_CONFIGURATION_COMPLETE`` only when
      an expected configuration was supplied and the stored config
      matches it on every field (including ``entry_plan_policy`` as a
      string); ``RUNTIME_CONFIGURATION_INCOMPLETE`` when it differs;
      ``RUNTIME_CONFIGURATION_UNBOUND`` when no expected configuration
      was supplied. A config change that alters no decision (for
      example ``max_symbols_to_analyze`` 30 -> 100 with only 9
      candidates) is detected here, not by the decision replay.
    - ``provenance`` — ``PROVENANCE_BOUND`` only when an expected
      source SHA was supplied and matches; ``PROVENANCE_UNBOUND``
      when none was supplied; ``PROVENANCE_MISMATCH`` when the
      expected SHA was supplied and the trace does not match it. A
      well-formed 40-hex SHA alone is never evidence-grade: without
      an expected SHA a stored SHA from a different real commit
      cannot be detected.
    - ``feed_status`` — ``FEED_COMPLETE_MISMATCH`` when the
      feed-completeness check itself fails (the record does not
      match its raw rows), or when a supplied expected feed is
      unparseable or differs from the trace; ``FEED_COMPLETE_BOUND``
      only when an expected feed was supplied and the trace's
      feed-completeness record matches it on every identity field
      (provenance, receipt times, counts, unparseable counts, full
      id sets, row hashes); ``FEED_COMPLETE_UNPARSEABLE`` when the
      raw rows genuinely contain unparseable rows (M01-34-05,
      counted from the rows, never from the record's declaration) —
      a feed with rows the runtime could not identify cannot be
      proven complete, so it is never evidence-grade until the
      anomaly is resolved, even when everything else reproduces;
      ``FEED_COMPLETE_UNBOUND`` when no expected feed was supplied
      and nothing above applies. Precedence: MISMATCH beats
      UNPARSEABLE beats BOUND/UNBOUND.
      A trace that is internally consistent but was reconstructed
      from a partial feed is UNBOUND: its decisions may reproduce
      from its own snapshot, but its universe is not proven to be
      the complete OKX response.
    - ``feed_relations`` — the instrument/ticker relation
      classification for the stored rows (see
      ``classify_feed_relations``): informational, never a pass/fail
      on its own. Instruments without tickers and tickers without
      instruments are legitimate per the adapter contract and are
      reported here, not rejected.
    - ``evidence_grade`` is True only when all four hold at once:
      decisions reproduce, the configuration is complete, the
      provenance is bound, and the feed is bound.

    Returns {"status", "decision_status", "config_status",
    "config_mismatches", "provenance", "feed_status",
    "feed_relations", "evidence_grade", "mismatches", "checked"}.
    Any check that cannot run — a missing raw snapshot, a missing
    feed-completeness record, missing candles for an analysed symbol,
    an unparseable configuration — makes the decision
    NOT_REPRODUCIBLE with the cause named, never a silent PASS.
    NEVER read ``status`` == "REPRODUCIBLE" on its own as a pass:
    it says the stored decisions follow from the stored snapshot,
    and says nothing about whether the snapshot is the complete
    feed — always read ``feed_status`` (and ``evidence_grade``)
    alongside it.
    """
    from .allowlist import ALLOWLIST_VERSION

    if isinstance(trace, dict):
        trace = DecisionTrace.from_dict(trace)
    mismatches: list[dict] = []
    config_mismatches: list[dict] = []

    def add(kind, *, instrument=None, stored=None, replayed=None, detail=""):
        mismatches.append({"instrument": instrument, "kind": kind,
                           "stored": stored, "replayed": replayed,
                           "detail": detail})

    # F-06 / R-04: the trace must carry a valid commit SHA to count as
    # evidence, and for evidence-grade work that SHA must be bound to
    # an expected commit supplied by the caller. A well-formed SHA
    # with no expected SHA is provenance-unbound, never a full PASS.
    provenance = "PROVENANCE_UNBOUND"
    if not is_valid_source_sha(trace.source_sha):
        add("source_sha_invalid", stored=trace.source_sha,
            detail="source_sha is not a valid 40-hex commit SHA; "
                   "this trace is not evidence")
        if expected_source_sha is not None:
            provenance = "PROVENANCE_MISMATCH"
    elif expected_source_sha is not None:
        if trace.source_sha != expected_source_sha:
            add("source_sha_mismatch", stored=trace.source_sha,
                replayed=expected_source_sha,
                detail="source_sha does not match the expected commit")
            provenance = "PROVENANCE_MISMATCH"
        else:
            provenance = "PROVENANCE_BOUND"
    if not trace.allowlist_version:
        add("allowlist_version_missing",
            detail="allowlist version is empty")
    elif trace.allowlist_version == ALLOWLIST_VERSION:
        if trace.allowlist_sha256 != allowlist_sha256():
            add("allowlist_sha_mismatch", stored=trace.allowlist_sha256,
                replayed=allowlist_sha256(),
                detail="allowlist set hash does not match the code in force")
    else:
        add("allowlist_version_unverifiable",
            stored=trace.allowlist_version,
            detail="allowlist version differs from the code in force; "
                   "its set hash cannot be recomputed")
    if trace.allowlist_sha256 is not None and not re.fullmatch(
            r"[0-9a-f]{64}", trace.allowlist_sha256 or ""):
        add("allowlist_sha_malformed", stored=trace.allowlist_sha256,
            detail="allowlist hash is not a 64-hex SHA-256")

    # R-03: configuration provenance is a separate claim from signal
    # reproduction. Without an expected configuration the stored
    # config cannot be proven to be the one the runtime ran with —
    # that is UNBOUND, not complete, and never a silent PASS. With
    # one, every field is compared, including entry_plan_policy as a
    # string: the replay cannot reconstruct it, so the expected
    # policy is the only thing that can vouch for it.
    if expected_config is None:
        config_status = "RUNTIME_CONFIGURATION_UNBOUND"
        config_mismatches.append({
            "instrument": None, "kind": "config_provenance_unbound",
            "stored": None, "expected": None,
            "detail": "no expected configuration was supplied, so the "
                      "stored configuration cannot be proven to be the "
                      "one the runtime ran with",
        })
    else:
        try:
            expected = (policy_config(expected_config)
                        if not isinstance(expected_config, dict)
                        else dict(expected_config))
        except Exception as exc:
            config_status = "RUNTIME_CONFIGURATION_INCOMPLETE"
            config_mismatches.append({
                "instrument": None, "kind": "config_expected_unparseable",
                "stored": None, "expected": None,
                "detail": f"expected configuration could not be read: "
                          f"{type(exc).__name__}",
            })
        else:
            config_mismatches.extend(
                _compare_config(trace.config, expected))
            config_status = (
                "RUNTIME_CONFIGURATION_INCOMPLETE" if config_mismatches
                else "RUNTIME_CONFIGURATION_COMPLETE")

    # R-01: the snapshot manifest is checked BEFORE any replay
    # comparison — a replay of a tampered snapshot proves nothing.
    mismatches.extend(check_snapshot_manifest(trace))

    # PR #34: the feed-completeness record is checked BEFORE any
    # replay comparison, alongside the manifest — a replay of a
    # partial snapshot proves nothing about the real universe.
    # The result is kept: the feed label below must never claim
    # BOUND/UNBOUND when this check failed (P2, audit F-10).
    feed_mismatches = check_feed_completeness(trace)
    mismatches.extend(feed_mismatches)

    # C-05 (reaudit): strategy-era evidence beyond the in-config
    # marker. A new-era trace that lost its strategy identity
    # (marker and strategy fields deleted together) must fail closed
    # here, before any replay can read it as legacy EMA.
    mismatches.extend(check_strategy_era(trace))

    # PR #34: feed binding is a separate claim from signal
    # reproduction, parallel to config provenance (R-03) and SHA
    # binding (R-04). The feed record alone proves the trace is
    # complete against the feed the runtime claims to have received;
    # only an independently captured expected feed proves that claim
    # is the complete OKX response. Without one the feed is UNBOUND,
    # never bound, and the trace is never evidence-grade.
    #
    # PR #34 round 2 (M01-34-02/05): the identity comparison now
    # covers the full provenance (source, both endpoints, receipt
    # times) as well as counts and unparseable counts. Precedence:
    # a supplied expected feed that is unparseable or differs is a
    # MISMATCH; otherwise a record that honestly declares unparseable
    # rows is UNPARSEABLE — never evidence-grade until the anomaly is
    # resolved — and only then is the feed BOUND or UNBOUND.
    # UNPARSEABLE is a feed claim, not a decision claim: the stored
    # decisions can still reproduce from the stored snapshot, so it
    # does not add a decision mismatch (that split is a deliberate
    # design decision, flagged for the auditor in the brief).
    # P2 (audit F-10): the feed label has ONE recomputed source of
    # truth. ``record_unparseable`` is counted from the raw rows by
    # ``_unparseable_rows()`` — the same helper
    # ``check_feed_completeness()`` uses — never from the record's
    # declared counts, because the declaration is exactly what a
    # lying record falsifies. And the label follows the precedence
    # MISMATCH > UNPARSEABLE > BOUND/UNBOUND: a failed
    # feed-completeness check is MISMATCH even when the record's
    # declared counts would have read BOUND or UNBOUND. The
    # expected-feed identity comparison still runs for its own
    # mismatch kinds; only the label precedence changes.
    record_unparseable = (_unparseable_rows(trace.raw_instruments)
                          + _unparseable_rows(trace.raw_tickers))
    feed_expected_bad = False
    feed_identity_differs = False
    if expected_feed is not None:
        if not isinstance(expected_feed, dict) or not expected_feed \
                or _feed_record_well_formed(expected_feed) is not None:
            feed_expected_bad = True
            add("feed_expected_unparseable",
                detail="expected feed is not a well-formed "
                       "feed-completeness record; it cannot vouch for "
                       "the trace's universe")
        else:
            differing = sorted(
                key for key in _FEED_IDENTITY_FIELDS
                if _feed_identity(trace.feed_completeness).get(key)
                != _feed_identity(expected_feed).get(key))
            # Receipt times are validated by proximity, not equality:
            # two independent fetches never share a receipt instant,
            # but a capture far from the cycle cannot vouch for it.
            for key in ("instruments_received_at_ms",
                        "tickers_received_at_ms"):
                stored_ms = trace.feed_completeness.get(key)
                expected_ms = expected_feed.get(key)
                if not _valid_ms(stored_ms) or not _valid_ms(expected_ms) \
                        or abs(stored_ms - expected_ms) \
                        > MAX_FEED_RECEIPT_SPREAD_MS:
                    differing.append(key)
            differing = sorted(set(differing))
            if differing:
                feed_identity_differs = True
                add("feed_identity_mismatch",
                    stored={k: _feed_identity(trace.feed_completeness).get(k)
                            for k in differing},
                    replayed={k: _feed_identity(expected_feed).get(k)
                              for k in differing},
                    detail="trace feed differs from the independently "
                           f"captured complete feed on: {', '.join(differing)}")
    if feed_mismatches or feed_expected_bad or feed_identity_differs:
        feed_status = "FEED_COMPLETE_MISMATCH"
    elif record_unparseable:
        feed_status = "FEED_COMPLETE_UNPARSEABLE"
    elif expected_feed is not None:
        feed_status = "FEED_COMPLETE_BOUND"
    else:
        feed_status = "FEED_COMPLETE_UNBOUND"

    # PR #34 round 2 (M01-34-04): classify the instrument/ticker
    # relation of the stored rows. Informational only — legitimate
    # classes (instrument without ticker, ticker without instrument)
    # are reported, never rejected. A relation that cannot be
    # computed from the stored rows is a mismatch, never a pass.
    try:
        feed_relations = classify_feed_relations(
            trace.raw_instruments, trace.raw_tickers)
    except ValueError as exc:
        feed_relations = {
            "instruments_without_ticker": [],
            "tickers_without_instrument": [],
            "malformed_ids": [],
            "duplicate_instrument_ids": [],
            "duplicate_ticker_ids": [],
            "unparseable_instrument_rows": 0,
            "unparseable_ticker_rows": 0,
        }
        add("feed_relation_unclassifiable",
            detail=f"instrument/ticker relation cannot be classified: {exc}")

    metrics = verify_metrics(trace)
    for item in metrics["mismatches"]:
        item.setdefault("kind", "metric_mismatch")
        mismatches.append(item)
    mismatches.extend(check_gate_completeness(trace))

    checked = {"symbols": len(trace.symbols),
               "metric_checks": metrics["checked"],
               "replay_symbols": 0}
    if trace.symbols and not trace.raw_instruments:
        # Symbols exist, so a feed existed — but no raw feed was
        # stored, so the pipeline cannot be re-run.
        add("raw_snapshot_missing",
            detail="trace has symbols but no stored raw feed; "
                   "the pipeline cannot be re-run from this trace")
    else:
        replayed = replay_pipeline(
            instruments=trace.raw_instruments,
            tickers=trace.raw_tickers,
            candles=trace.raw_candles,
            policy=trace.config,
            now_ms=trace.now_ms,
            source_sha=trace.source_sha)
        if replayed["trace"] is None:
            for reason in replayed["not_reproducible"]:
                add("replay_incomplete", detail=reason)
        else:
            checked["replay_symbols"] = replayed["checked"]["symbols"]
            for reason in replayed["not_reproducible"]:
                add("replay_incomplete", detail=reason)
            mismatches.extend(
                compare_decisions(trace, replayed["trace"])["mismatches"])

    decision_reproducible = not mismatches
    decision_status = ("SIGNAL_DECISION_REPRODUCIBLE"
                       if decision_reproducible else "NOT_REPRODUCIBLE")
    evidence_grade = bool(
        decision_reproducible
        and config_status == "RUNTIME_CONFIGURATION_COMPLETE"
        and provenance == "PROVENANCE_BOUND"
        and feed_status == "FEED_COMPLETE_BOUND")
    return {
        "status": "REPRODUCIBLE" if decision_reproducible
        else "NOT_REPRODUCIBLE",
        "decision_status": decision_status,
        "config_status": config_status,
        "config_mismatches": config_mismatches,
        "provenance": provenance,
        "feed_status": feed_status,
        "feed_relations": feed_relations,
        "evidence_grade": evidence_grade,
        "mismatches": mismatches,
        "checked": checked,
    }


def cycle_completion_status(state, cycle_id: str) -> dict:
    """One choke point for "is this cycle complete?" (F-05 area).

    A cycle is administratively complete only when BOTH the decision
    trace is stored AND a ``runtime_cycle_completed`` event names the
    same cycle_id — and the trace is evidence-grade (a valid source
    SHA, the format-level mark the runtime applies). Signals that
    were persisted before a trace-store failure stay recorded
    (idempotent by instrument/candle/action), but the cycle reads as
    incomplete on every status path: ``run_once`` raises instead of
    returning a result, no completion event exists, and this function
    reports complete=False. A legacy event without a trace, or a trace
    without its event, is equally incomplete. A partial cycle is never
    read as a success. A corrupt stored trace reads as not recorded,
    with ``trace_corrupt`` set, instead of crashing the reader.

    P1-D: administrative completeness and reproducibility are two
    different claims and are reported separately. ``complete`` says
    the paperwork is in place (trace + event + a well-formed SHA);
    ``reproducible`` says the stored decisions actually reproduce
    under ``verify_trace_integrity``. A cycle with a complete trace
    and event whose replay fails is complete=True and
    reproducible=False — the two must never be read as synonyms, and
    neither on its own is evidence-grade (that also needs the config
    provenance, SHA binding, and feed binding of
    verify_trace_integrity).

    PR #34 round 2 (terminology strictness): ``reproducible`` must
    never be displayed on its own as a PASS. This function therefore
    also returns the verdict's ``feed_status`` and ``evidence_grade``
    next to it, so any caller or report that shows reproducibility
    shows the feed claim alongside it. A cycle whose decisions
    reproduce from a partial, unbound feed reads reproducible=True
    with feed_status FEED_COMPLETE_UNBOUND and evidence_grade False —
    and that is the honest reading, not a pass.

    PR #35 (trace-missing label): when no trace is stored at all,
    the feed claim is FEED_COMPLETE_TRACE_MISSING, not UNBOUND —
    UNBOUND now only means "a trace exists but its feed is not bound
    to an expected feed". A missing/corrupt trace is distinguished
    from a stored trace whose feed record is missing: the latter
    goes through verify_trace_integrity and reads
    FEED_COMPLETE_MISMATCH. Both paths stay non-evidence-grade.
    """
    trace_corrupt = False
    try:
        trace = state.get_decision_trace(cycle_id)
    except ValueError:
        trace, trace_corrupt = None, True
    trace_recorded = trace is not None
    event_recorded = False
    for event in state.list_events(limit=1000):
        if event.get("event_type") != "runtime_cycle_completed":
            continue
        if (event.get("details") or {}).get("decision_trace_cycle_id") \
                == cycle_id:
            event_recorded = True
            break
    evidence_valid = bool(trace) and is_valid_source_sha(
        trace.get("source_sha"))
    if trace is None:
        reproducible = False
        reproducibility_status = (
            "trace_corrupt" if trace_corrupt else "trace_missing")
        # PR #35: no trace at all is not an unbound feed — it is a
        # missing trace. UNBOUND is reserved for a stored trace
        # whose feed is not bound to an expected feed.
        feed_status = "FEED_COMPLETE_TRACE_MISSING"
        evidence_grade = False
    else:
        verdict = verify_trace_integrity(trace)
        reproducible = verdict["status"] == "REPRODUCIBLE"
        reproducibility_status = verdict["status"]
        feed_status = verdict["feed_status"]
        evidence_grade = verdict["evidence_grade"]
    return {
        "cycle_id": cycle_id,
        "trace_recorded": trace_recorded,
        "trace_corrupt": trace_corrupt,
        "event_recorded": event_recorded,
        "evidence_valid": evidence_valid,
        "complete": bool(trace_recorded and event_recorded and evidence_valid),
        "reproducible": reproducible,
        "reproducibility_status": reproducibility_status,
        "feed_status": feed_status,
        "evidence_grade": evidence_grade,
    }
