"""Report request latency for a running Tradeview server.

    .venv/bin/python scripts/measure_latency.py --port 8000 --label python
    .venv/bin/python scripts/measure_latency.py --port 8001 --label rust

Warm-cache numbers only: run each server first, hit every endpoint once, then
measure. Boot time and cold-cache numbers are one-shot measurements and belong
in the review, not this loop.
"""

from __future__ import annotations

import argparse
import statistics
import time
import urllib.request

PATHS = [
    "/health",
    "/quote?symbol=AAPL",
    "/history?symbol=AAPL&tf=1d&adjusted=true",
    "/history?symbol=AAPL&tf=1h&adjusted=false",
    "/symbols?market=DE&limit=10000",
    "/watchlists",
]


def timed(port: int, path: str) -> float:
    start = time.perf_counter()
    with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=120) as response:
        response.read()
    return (time.perf_counter() - start) * 1000


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--label", default="server")
    parser.add_argument("--runs", type=int, default=20)
    args = parser.parse_args()

    print(f"{args.label} :{args.port}  p50 / min over {args.runs} runs")
    for path in PATHS:
        timed(args.port, path)  # warm
        samples = [timed(args.port, path) for _ in range(args.runs)]
        print(f"  {path:44s} {statistics.median(samples):7.2f} ms  ({min(samples):6.2f} ms)")


if __name__ == "__main__":
    main()
