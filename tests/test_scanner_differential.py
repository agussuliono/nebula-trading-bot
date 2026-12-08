"""F-07: differential test — scanner base (a26a70b7) vs head.

Runs build_candidates()/rank_candidates() from BOTH code versions in
separate subprocesses on identical inputs and requires identical
decisions (candidate sets, ranking order, and allowlist rejections).
The base is materialised from the local git history
(`git archive a26a70b7`) into a scratch directory; the worktree under
test is never modified. Any difference is a behaviour change
introduced by the M-01 trace work and must be fixed, not documented.
"""
import json
import subprocess
import sys
from pathlib import Path

import pytest

BASE_SHA = "a26a70b700bce56860546fd56f796076023c4611"
WORKTREE = Path(__file__).resolve().parent.parent
HEAD_SRC = WORKTREE / "src"
DRIVER = Path(__file__).resolve().parent / "scanner_diff_driver.py"

NOW_MS = 1796531507000
THRESHOLDS = {
    "min_quote_volume": 1_000_000,
    "max_spread_pct": 0.25,
    "min_volatility_pct": 0.2,
    "max_volatility_pct": 5.0,
    "min_listing_age_days": 30,
    "min_data_points": 51,
}


def _instrument(base, **overrides):
    row = {"instId": f"{base}-USDT", "instType": "SPOT", "baseCcy": base,
           "quoteCcy": "USDT", "tickSz": "0.1", "lotSz": "0.001",
           "minSz": "0.001", "state": "live", "listTime": "1600000000000"}
    row.update(overrides)
    return row


def _ticker(inst_id, *, volume=5_000_000, bid="99", ask="99.1", ts=None,
            bid_sz="100", ask_sz="100"):
    return {"instId": inst_id, "bidPx": bid, "askPx": ask,
            "volCcy24h": str(volume), "bidSz": bid_sz, "askSz": ask_sz,
            "ts": str(ts if ts is not None else NOW_MS - 1000), "last": "99.05"}


def _build_case(instruments, tickers, **extra):
    case = {"instruments": instruments, "tickers": tickers,
            "now_ms": NOW_MS}
    case.update(extra)
    return case


def _candidate(inst_id, *, volume=5_000_000, spread=0.1, volatility=2.0,
               age=365, points=80):
    return {"inst_id": inst_id, "quote_volume": volume, "spread_pct": spread,
            "volatility_pct": volatility, "listing_age_days": age,
            "data_points": points}


BUILD_CASES = [
    ("empty", _build_case([], [])),
    ("single-allowlisted",
     _build_case([_instrument("BTC")], [_ticker("BTC-USDT")])),
    ("duplicate-instrument",
     _build_case([_instrument("BTC"), _instrument("BTC", listTime="1610000000000")],
                 [_ticker("BTC-USDT")])),
    ("duplicate-ticker",
     _build_case([_instrument("BTC")],
                 [_ticker("BTC-USDT"), _ticker("BTC-USDT")])),
    ("missing-ticker",
     _build_case([_instrument("BTC")], [])),
    ("ticker-without-instrument",
     _build_case([_instrument("BTC")], [_ticker("ETH-USDT")])),
    ("malformed-ids",
     _build_case([_instrument("BTC"),
                  {"instId": "btc-usdt", "instType": "SPOT", "baseCcy": "btc",
                   "quoteCcy": "USDT", "state": "live",
                   "listTime": "1600000000000"},
                  {"instId": "BTCUSDT", "instType": "SPOT", "baseCcy": "BTC",
                   "quoteCcy": "USDT", "state": "live",
                   "listTime": "1600000000000"},
                  {"instId": "BTC-USDC", "instType": "SPOT", "baseCcy": "BTC",
                   "quoteCcy": "USDC", "state": "live",
                   "listTime": "1600000000000"}],
                 [_ticker("BTC-USDT"), _ticker("btc-usdt"),
                  _ticker("BTCUSDT"), _ticker("BTC-USDC")])),
    ("malformed-ids-typed",
     # P1-B: instrument ids of many shapes — None, int, list, nested
     # dict — plus their tickers. The base handles all of these
     # without an exception (they are grouped under str(instId) and
     # fail the shape gate); the head must agree exactly.
     _build_case([_instrument("BTC"),
                  {"instId": None, "instType": "SPOT", "baseCcy": "BTC",
                   "quoteCcy": "USDT", "state": "live",
                   "listTime": "1600000000000"},
                  {"instId": 123, "instType": "SPOT", "baseCcy": "BTC",
                   "quoteCcy": "USDT", "state": "live",
                   "listTime": "1600000000000"},
                  {"instId": ["BTC-USDT"], "instType": "SPOT",
                   "baseCcy": "BTC", "quoteCcy": "USDT", "state": "live",
                   "listTime": "1600000000000"},
                  {"instId": {"base": "BTC"}, "instType": "SPOT",
                   "baseCcy": "BTC", "quoteCcy": "USDT", "state": "live",
                   "listTime": "1600000000000"}],
                 [_ticker("BTC-USDT"), _ticker("123"),
                  _ticker("['BTC-USDT']"), _ticker("{'base': 'BTC'}")])),
    ("bad-volume-string",
     _build_case([_instrument("BTC")],
                 [_ticker("BTC-USDT", volume="not-a-number")])),
    ("non-usdt-quote",
     _build_case([_instrument("BTC", quoteCcy="USDC")],
                 [_ticker("BTC-USDT")])),
    ("not-live",
     _build_case([_instrument("BTC", state="suspended")],
                 [_ticker("BTC-USDT")])),
    ("futures-type",
     _build_case([_instrument("BTC", instType="FUTURES")],
                 [_ticker("BTC-USDT")])),
    ("nan-bid",
     _build_case([_instrument("BTC")],
                 [_ticker("BTC-USDT", bid=float("nan"))])),
    ("inf-volume",
     _build_case([_instrument("BTC")],
                 [_ticker("BTC-USDT", volume="Infinity")])),
    ("zero-ask-size",
     _build_case([_instrument("BTC")],
                 [_ticker("BTC-USDT", ask_sz="0")])),
    ("negative-volume",
     _build_case([_instrument("BTC")],
                 [_ticker("BTC-USDT", volume="-5")])),
    ("stale-ticker",
     _build_case([_instrument("BTC")],
                 [_ticker("BTC-USDT", ts=NOW_MS - 60_000)])),
    ("future-ticker",
     _build_case([_instrument("BTC")],
                 [_ticker("BTC-USDT", ts=NOW_MS + 60_000)])),
    ("future-listing",
     _build_case([_instrument("BTC", listTime=str(NOW_MS + 1_000_000))],
                 [_ticker("BTC-USDT")])),
    ("zero-listing",
     _build_case([_instrument("BTC", listTime="0")],
                 [_ticker("BTC-USDT")])),
    ("non-allowlisted",
     _build_case([_instrument("PEPE")], [_ticker("PEPE-USDT")])),
    ("ranking-tie",
     _build_case([_instrument("BTC"), _instrument("ETH")],
                 [_ticker("BTC-USDT"), _ticker("ETH-USDT")])),
    ("non-dict-rows",
     _build_case(["not-a-dict", _instrument("BTC")],
                 ["not-a-dict", _ticker("BTC-USDT")])),
    ("ask-below-bid",
     _build_case([_instrument("BTC")],
                 [_ticker("BTC-USDT", bid="100", ask="99")])),
    ("ask-equals-bid",
     _build_case([_instrument("BTC")],
                 [_ticker("BTC-USDT", bid="99", ask="99")])),
    ("mixed-feed",
     _build_case([_instrument("BTC"), _instrument("ETH"), _instrument("PEPE"),
                  _instrument("DOGE"), _instrument("XLM")],
                 [_ticker("BTC-USDT"),
                  _ticker("ETH-USDT", ts=NOW_MS - 60_000),
                  _ticker("PEPE-USDT"),
                  _ticker("DOGE-USDT"), _ticker("DOGE-USDT")])),
]

RANK_CASES = [
    ("basic",
     {"items": [_candidate("BTC-USDT", volume=5_000_000),
                _candidate("ETH-USDT", volume=4_000_000),
                _candidate("SOL-USDT", volume=6_000_000)],
      "thresholds": THRESHOLDS}),
    ("duplicates",
     {"items": [_candidate("BTC-USDT"), _candidate("BTC-USDT")],
      "thresholds": THRESHOLDS}),
    ("malformed",
     {"items": [_candidate("BTC-USDC"), _candidate("btc-usdt"),
                _candidate("BTCUSDT"), _candidate("BTC-USDT")],
      "thresholds": THRESHOLDS}),
    ("malformed-ids-typed",
     # P1-B: candidate ids of many shapes — None, int, lowercase —
     # must be rejected exactly as the base rejects them, with the
     # valid candidate unaffected. (Unhashable ids — list, dict — crash
     # the base's duplicate counting, so they are covered by the
     # head-only hardening tests instead.)
     {"items": [_candidate(None), _candidate(123),
                _candidate("btc-usdt"), _candidate("BTC-USDT")],
      "thresholds": THRESHOLDS}),
    ("non-allowlisted",
     {"items": [_candidate("PEPE-USDT"), _candidate("BTC-USDT")],
      "thresholds": THRESHOLDS}),
    ("nan-values",
     {"items": [_candidate("BTC-USDT", volume=float("nan")),
                _candidate("ETH-USDT", spread=float("inf")),
                _candidate("SOL-USDT", volatility=float("nan"))],
      "thresholds": THRESHOLDS}),
    ("wrong-types",
     {"items": [_candidate("BTC-USDT", age="30"),
                _candidate("ETH-USDT", points=51.0),
                _candidate("SOL-USDT")],
      "thresholds": THRESHOLDS}),
    ("wrong-types-extended",
     # P1-B: listing-age / data-points fields of the wrong type —
     # string, float, None, bool — must exclude exactly as the base
     # excludes them. (Wrong-typed quote_volume / spread crash the
     # base's finiteness check, so they are covered head-only.)
     {"items": [_candidate("BTC-USDT", age="30"),
                _candidate("ETH-USDT", age=30.0),
                _candidate("SOL-USDT", age=None),
                _candidate("XRP-USDT", age=True),
                _candidate("ADA-USDT", points="51"),
                _candidate("DOGE-USDT", points=51.0),
                _candidate("LTC-USDT", points=None),
                _candidate("NEAR-USDT")],
      "thresholds": THRESHOLDS}),
    ("threshold-failures",
     {"items": [_candidate("BTC-USDT", volume=999_999),
                _candidate("ETH-USDT", spread=0.26),
                _candidate("SOL-USDT", volatility=0.19),
                _candidate("XRP-USDT", volatility=5.01),
                _candidate("ADA-USDT", age=29),
                _candidate("DOGE-USDT", points=50),
                _candidate("LTC-USDT")],
      "thresholds": THRESHOLDS}),
    ("ties",
     {"items": [_candidate("BTC-USDT", volume=5_000_000, spread=0.2),
                _candidate("ETH-USDT", volume=5_000_000, spread=0.1),
                _candidate("SOL-USDT", volume=5_000_000, spread=0.1,
                           volatility=2.6)],
      "thresholds": THRESHOLDS}),
    ("empty", {"items": [], "thresholds": THRESHOLDS}),
]


@pytest.fixture(scope="module")
def base_src(tmp_path_factory):
    dest = tmp_path_factory.mktemp("nebula-base")
    try:
        archive = subprocess.run(
            ["git", "-C", str(WORKTREE), "archive", BASE_SHA],
            stdout=subprocess.PIPE, check=True)
    except subprocess.CalledProcessError:
        # CI checks out shallow (fetch-depth: 1), so the base commit
        # object is absent and `git archive` fails with exit 128.
        # Fetch just that commit, then retry. A base that cannot be
        # obtained is a HARD failure: a differential test that cannot
        # compare base vs head must FAIL, never skip or pass silently.
        fetch = subprocess.run(
            ["git", "-C", str(WORKTREE), "fetch", "--depth", "1",
             "origin", BASE_SHA],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        if fetch.returncode != 0:
            pytest.fail(
                f"differential base {BASE_SHA} is not in this checkout "
                f"and could not be fetched from origin "
                f"(git fetch exit {fetch.returncode}): "
                f"{fetch.stderr.strip()}")
        archive = subprocess.run(
            ["git", "-C", str(WORKTREE), "archive", BASE_SHA],
            stdout=subprocess.PIPE, check=True)
    subprocess.run(["tar", "-x", "-C", str(dest)], input=archive.stdout,
                   check=True)
    return dest / "src"


def _run_driver(code_dir, fn, case, tmp_path, name):
    case_path = tmp_path / f"{name}.json"
    case_path.write_text(json.dumps(case), encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, str(DRIVER), "--code-dir", str(code_dir),
         "--case", str(case_path), "--fn", fn],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        timeout=120)
    assert proc.returncode == 0, (
        f"driver failed for {code_dir} ({fn}/{name}): {proc.stderr}")
    return json.loads(proc.stdout)


@pytest.mark.parametrize("name,case", BUILD_CASES,
                         ids=[name for name, _ in BUILD_CASES])
def test_build_candidates_base_matches_head(name, case, base_src, tmp_path):
    assert (_run_driver(base_src, "build", case, tmp_path, f"build-{name}")
            == _run_driver(HEAD_SRC, "build", case, tmp_path, f"build-{name}"))


@pytest.mark.parametrize("name,case", RANK_CASES,
                         ids=[name for name, _ in RANK_CASES])
def test_rank_candidates_base_matches_head(name, case, base_src, tmp_path):
    assert (_run_driver(base_src, "rank", case, tmp_path, f"rank-{name}")
            == _run_driver(HEAD_SRC, "rank", case, tmp_path, f"rank-{name}"))
