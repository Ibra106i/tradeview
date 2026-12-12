"""Side-by-side parity report for the Python (default :8000) and Rust (:8001) servers.

Compares every endpoint's shape and, where the values are deterministic, the
values too. Wall-clock fields and live feeds are excluded:

* ``start`` / ``end`` / ``ts`` / ``fetched_at`` / ``as_of`` / ``now*`` — captured
  at request time and necessarily differ between two calls.
* ``providers`` / ``provider_calls`` — which provider answered is an internal
  detail; the candles are the contract.
* ``news`` — the feed moves between the two calls.
* ``last_error`` in ``/health/providers`` — breaker state is process history.

    .venv/bin/python scripts/parity_report.py
    .venv/bin/python scripts/parity_report.py --py 8000 --rs 8010
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request
from typing import Any

STRUCTURAL = [
    "/health",
    "/health/providers",
    "/history?symbol=AAPL&tf=1d&adjusted=false",
    "/history?symbol=AAPL&tf=1d&adjusted=true",
    "/quote?symbol=AAPL",
    "/quotes?symbols=AAPL,MSFT,NOPE",
    "/market/status",
    "/market/status?market=DE",
    "/market/status?market=L",
    "/market/status?market=HK",
    "/market/status?market=KA",
    "/market/status?market=TW",
    "/market/status?market=XX",
    "/market/sectors",
    "/market/movers",
    "/news?symbol=AAPL",
    "/symbols",
    "/symbols?type=etf&limit=5",
    "/symbols/markets",
    "/symbols?market=US&limit=5",
    "/symbols?market=DE&limit=5",
    "/symbols?market=L&limit=5",
    "/symbols?market=DE&q=apple&limit=5",
    "/symbols?market=L&type=etf&limit=5",
    "/symbols?market=ZZ",
    "/symbols/search?q=app",
    "/symbols/AAPL",
    "/profile/AAPL",
    "/watchlists",
]

VALUES = [
    "/market/status?market=DE",
    "/quote?symbol=AAPL",
    "/quote?symbol=MRK.DE",
    "/quote?symbol=REL.L",
    "/quote?symbol=3774.HK",
    "/quote?symbol=2395.TW",
    "/quote?symbol=OGDC.KA",
    "/quotes?symbols=MRK.DE,REL.L,OGDC.KA",
    "/history?symbol=AAPL&tf=1d&adjusted=true",
    "/history?symbol=AAPL&tf=1d&adjusted=false",
    "/history?symbol=MRK.DE&tf=1d&adjusted=true",
    "/history?symbol=REL.L&tf=1d&adjusted=true",
    "/history?symbol=3774.HK&tf=1d&adjusted=true",
    "/history?symbol=2395.TW&tf=1d&adjusted=true",
    "/history?symbol=OGDC.KA&tf=1d&adjusted=true",
    "/history?symbol=AAPL&tf=1h&adjusted=false",
    "/symbols",
    "/symbols?market=US&limit=40",
    "/symbols?market=DE&limit=40",
    "/symbols?market=L&limit=40",
    "/symbols?market=DE&q=siemens&limit=10",
    "/symbols?market=US&type=etf&limit=20",
    "/symbols?market=DE&offset=2300&limit=50",
    "/symbols/markets",
    "/symbols/search?q=app",
    "/symbols/search?q=astra",
    "/symbols/search?q=siemens",
    "/symbols/search?q=merck",
    "/symbols/AAPL",
    "/symbols/AZN.L",
    "/watchlists",
]

# Fields that are wall-clock or live-feed by definition.
SKIP_FIELDS = {
    "start",
    "end",
    "ts",
    "fetched_at",
    "as_of",
    "now",
    "now_et",
    "now_local",
    "providers",
    "provider_calls",
    "last_error",
    "published_at",
    # Whether this particular request had to fall back to cached data depends on
    # each server's breaker/backoff history, not on the data contract. Both
    # sides still report the same candles and the same `missing_ranges`.
    "stale",
}

# Live quote numbers drift between two calls; history and static data do not.
TOLERANCE = {"price": 0.05, "change": 0.05, "change_percent": 0.3, "volume": 50_000}


def get(port: int, path: str) -> tuple[int, Any]:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=120) as response:
            return response.status, json.load(response)
    except urllib.error.HTTPError as error:
        return error.code, json.load(error)


def shape(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: ("<dynamic>" if key in SKIP_FIELDS else shape(item))
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [shape(value[0])] if value else []
    return type(value).__name__


def differences(left: Any, right: Any, path: str = "", found: list[str] | None = None) -> list[str]:
    found = found if found is not None else []
    leaf = path.rsplit(".", 1)[-1].rstrip("]").split("[")[0]
    if leaf in SKIP_FIELDS:
        return found
    if isinstance(left, dict) and isinstance(right, dict):
        for key in sorted(set(left) | set(right)):
            if key not in left or key not in right:
                found.append(f"{path}.{key}: missing on one side")
                continue
            differences(left[key], right[key], f"{path}.{key}", found)
    elif isinstance(left, list) and isinstance(right, list):
        if len(left) != len(right):
            found.append(f"{path}: length {len(left)} vs {len(right)}")
            return found
        for index, (a, b) in enumerate(zip(left, right)):
            differences(a, b, f"{path}[{index}]", found)
    elif isinstance(left, (int, float)) and isinstance(right, (int, float)) and not isinstance(left, bool):
        tolerance = TOLERANCE.get(leaf, 0.0)
        if abs(left - right) > tolerance:
            found.append(f"{path}: {left} vs {right}")
    elif left != right:
        found.append(f"{path}: {left!r} vs {right!r}")
    return found


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--py", type=int, default=8000, help="Python server port")
    parser.add_argument("--rs", type=int, default=8001, help="Rust server port")
    args = parser.parse_args()

    failed = 0
    print(f"structural parity ({args.py} vs {args.rs})")
    for path in STRUCTURAL:
        py_status, py_body = get(args.py, path)
        rs_status, rs_body = get(args.rs, path)
        same = py_status == rs_status and shape(py_body) == shape(rs_body)
        failed += not same
        print(f"  {'OK  ' if same else 'DIFF'} {path} ({py_status}/{rs_status})")

    print("\nvalue parity")
    for path in VALUES:
        _, py_body = get(args.py, path)
        _, rs_body = get(args.rs, path)
        problems = differences(py_body, rs_body)
        failed += bool(problems)
        print(f"  {'SAME' if not problems else 'DIFF'} {path}")
        for line in problems[:6]:
            print(f"       {line}")

    print(f"\n{'PASS' if not failed else 'FAIL'} ({failed} endpoint(s) differ)")
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
