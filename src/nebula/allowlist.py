"""Canonical Demo asset allowlist (M-05): single source of truth.

The Demo API key is hard-limited to 20 assets. The runtime universe, the
entry planner, and the final execution guard all consult this one frozen
set; no other module may define its own asset list. The list is a
module-level constant, so a restart cannot widen or drop it, and there is
no environment override: changing the permitted assets requires a code
change, review, and a new allowlist version.

Deny-by-default: an unknown, malformed, or non-USDT instrument is
rejected, never allowed. Every rejection carries the symbol, the stage
that rejected it, the decision, and the reason, so it can be written to
the audit log. Audit recording is fail-closed (M05-08): a rejection whose
audit write fails is a visible error, never a silent skip.
"""
from dataclasses import dataclass
import re


# Bump whenever the permitted set changes; the version is recorded with
# every allowlist decision so an audit can tell which list was in force.
ALLOWLIST_VERSION = "2026-12-07-m05-v1"

# Canonical Demo asset allowlist: the 20 assets the Demo API key permits,
# as set by the bot owner. Base currencies only; instruments are always
# "<BASE>-USDT" Spot.
DEMO_ASSET_ALLOWLIST = frozenset({
    "BTC", "ETH", "BNB", "XRP", "SOL", "TRX", "HYPE", "DOGE", "XMR", "LINK",
    "ADA", "XLM", "BCH", "NEAR", "LTC", "CC", "AVAX", "UNI", "XAUT", "SUI",
})

DEMO_ALLOWLISTED_INSTRUMENTS = frozenset(
    f"{asset}-USDT" for asset in DEMO_ASSET_ALLOWLIST
)

# Lengan C (Bollinger+ADX) preregistration scope 2026-12-08: the
# frozen experiment covers ONLY these two instruments, a strict
# subset of the Demo allowlist above. This is a strategy-scope
# restriction, not a second Demo allowlist: it can only narrow what
# the bollinger_adx strategy may rank/signal/plan, never widen what
# the Demo key permits. Like the allowlist it is a module constant
# with no environment override; changing the pair requires a code
# change, review, and a new preregistration.
LENGAN_C_PAIRS = frozenset({"BTC-USDT", "ETH-USDT"})

_INST_ID_RE = re.compile(r"^([A-Z0-9]{2,20})-USDT$")

REASON_ALLOWED = "allowed"
REASON_ASSET_NOT_ALLOWLISTED = "asset_not_in_demo_allowlist"
REASON_INSTRUMENT_MALFORMED = "instrument_malformed"


class AllowlistError(ValueError):
    """An instrument was refused by the Demo asset allowlist."""


class AllowlistAuditError(RuntimeError):
    """An allowlist rejection could not be written to the audit log.

    M05-08: audit logging is part of the security control, not an optional
    extra. A rejection whose audit record is missing is indistinguishable
    from a rejection that never happened, so a recording failure must be
    visible to the caller instead of silently skipped.
    """


@dataclass(frozen=True)
class AllowlistDecision:
    instrument: str
    stage: str
    allowed: bool
    reason: str
    allowlist_version: str = ALLOWLIST_VERSION

    def as_audit_details(self) -> dict:
        return {
            "instrument": self.instrument,
            "stage": self.stage,
            "decision": "allowed" if self.allowed else "rejected",
            "reason": self.reason,
            "allowlist_version": self.allowlist_version,
        }


def base_ccy_of(inst_id) -> str | None:
    """Return the base currency of a "<BASE>-USDT" instrument, else None."""
    if not isinstance(inst_id, str):
        return None
    match = _INST_ID_RE.fullmatch(inst_id)
    return match.group(1) if match else None


def is_allowed_asset(base_ccy) -> bool:
    return isinstance(base_ccy, str) and base_ccy in DEMO_ASSET_ALLOWLIST


def is_allowed_instrument(inst_id) -> bool:
    base = base_ccy_of(inst_id)
    return base is not None and base in DEMO_ASSET_ALLOWLIST


def check_allowlist(inst_id, *, stage: str) -> AllowlistDecision:
    """Decide whether an instrument may proceed at the given stage.

    Only the canonical Demo allowlist is ever consulted: there is no
    caller-supplied override (M05-12). A custom set can only be exercised
    by tests that monkeypatch the module constant, never by production
    code. Never raises for a bad instrument: a malformed value is a
    rejection, so callers that must stop use :func:`require_allowlist`
    instead.
    """
    instrument = inst_id if isinstance(inst_id, str) else ""
    base = base_ccy_of(inst_id)
    if base is None:
        return AllowlistDecision(instrument, stage, False, REASON_INSTRUMENT_MALFORMED)
    if base not in DEMO_ASSET_ALLOWLIST:
        return AllowlistDecision(instrument, stage, False, REASON_ASSET_NOT_ALLOWLISTED)
    return AllowlistDecision(instrument, stage, True, REASON_ALLOWED)


def require_allowlist(inst_id, *, stage: str) -> None:
    """Raise :class:`AllowlistError` unless the instrument is allowlisted."""
    decision = check_allowlist(inst_id, stage=stage)
    if not decision.allowed:
        raise AllowlistError(
            f"Instrument {decision.instrument or repr(inst_id)} is not permitted "
            f"by the Demo asset allowlist (version {ALLOWLIST_VERSION}, "
            f"stage={stage}, reason={decision.reason}); refusing"
        )


def record_allowlist_rejection(state_store, decision: AllowlistDecision) -> None:
    """Persist an allowlist rejection to the audit log, fail-closed (M05-08).

    Policy: a rejection is only complete when its audit record is durably
    stored. If there is no state store, no ``record_event`` method, or the
    write itself fails, this raises :class:`AllowlistAuditError` instead of
    returning silently. Callers treat that as a visible failure of the
    operation they were performing (the order stays refused; the runtime
    cycle aborts without reporting success), so no status can ever claim
    the audit is complete when a rejection event was not persisted. An
    allowed decision needs no audit record and returns silently.
    """
    if decision.allowed:
        return
    if state_store is None:
        raise AllowlistAuditError(
            "Cannot record allowlist rejection for "
            f"{decision.instrument or '?'}: no state store available"
        )
    record = getattr(state_store, "record_event", None)
    if record is None:
        raise AllowlistAuditError(
            "Cannot record allowlist rejection for "
            f"{decision.instrument or '?'}: state store has no record_event"
        )
    try:
        record("allowlist_rejected", None, decision.as_audit_details())
    except Exception as exc:
        raise AllowlistAuditError(
            "Allowlist rejection audit write failed for "
            f"{decision.instrument or '?'} (stage={decision.stage}, "
            f"reason={decision.reason}); refusing to proceed without audit"
        ) from exc
