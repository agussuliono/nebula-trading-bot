"""Subprocess driver for the scanner differential test (F-07).

Reads a case JSON file, imports nebula.scanner from --code-dir, runs
build_candidates or rank_candidates, and prints a JSON summary of the
decisions. Run once per code version; the test compares the outputs.
"""
import argparse
import inspect
import json
import sys


def _summarise_candidates(candidates):
    return sorted(
        (c.inst_id, c.quote_volume, c.spread_pct, c.listing_age_days,
         c.data_points)
        for c in candidates)


def _summarise_rejections(rejections):
    return sorted(
        (d.instrument, d.stage, d.allowed, d.reason) for d in rejections)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--code-dir", required=True)
    parser.add_argument("--case", required=True)
    parser.add_argument("--fn", required=True, choices=["build", "rank"])
    args = parser.parse_args()
    sys.path.insert(0, args.code_dir)
    from nebula.scanner import (  # noqa: E402
        MarketCandidate, build_candidates, rank_candidates)

    with open(args.case, encoding="utf-8") as handle:
        case = json.load(handle)
    if args.fn == "build":
        kwargs = {}
        params = inspect.signature(build_candidates).parameters
        if "trace" in params:
            kwargs["trace"] = []
        if "top_n" in params:
            kwargs["top_n"] = 30
        rejections = []
        out = build_candidates(
            case["instruments"], case["tickers"], now_ms=case["now_ms"],
            max_ticker_age_ms=case.get("max_ticker_age_ms", 30_000),
            rejections=rejections, **kwargs)
        result = {"candidates": _summarise_candidates(out),
                  "rejections": _summarise_rejections(rejections)}
    else:
        items = [MarketCandidate(**row) for row in case["items"]]
        kwargs = {}
        params = inspect.signature(rank_candidates).parameters
        if "trace" in params:
            kwargs["trace"] = []
        rejections = []
        out = rank_candidates(items, **case["thresholds"],
                              rejections=rejections, **kwargs)
        result = {"ranked": [
            (c.inst_id, c.quote_volume, c.spread_pct, c.volatility_pct,
             c.listing_age_days, c.data_points) for c in out],
            "rejections": _summarise_rejections(rejections)}
    print(json.dumps(result, allow_nan=False))


if __name__ == "__main__":
    main()
