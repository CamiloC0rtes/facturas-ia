"""Offline benchmark of API scheduling with a simulated blocking pipeline.

Run: python benchmarks/baseline.py --delay 3 --concurrency 1 10 50 100
No real OCR, model calls, or invoices; not an end-to-end production benchmark.
"""
import argparse
import asyncio
import json
import platform
import time
from collections import Counter

import httpx
from facturas import api
from facturas.pipeline import Pipeline


def percentile(values, p):
    ordered = sorted(values)
    index = (len(ordered) - 1) * p
    low = int(index)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (index - low)


async def measure(n, delay):
    original = api.pipeline.procesar
    def simulated(*args, **kwargs):
        time.sleep(delay)
        return Pipeline()._rechazo("synthetic.pdf", "synthetic", "benchmark", "simulated")
    api.pipeline.procesar = simulated
    samples, codes, lag = [], Counter(), []
    stop = asyncio.Event()
    async def heartbeat():
        while not stop.is_set():
            start = time.perf_counter()
            await asyncio.sleep(0.05)
            lag.append(max(0, time.perf_counter() - start - 0.05))
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api.app),
                                     base_url="http://test") as client:
            async def request(i):
                start = time.perf_counter()
                try:
                    response = await client.post("/facturas", files={"archivo": (f"{i}.pdf", b"synthetic")})
                    codes[str(response.status_code)] += 1
                except Exception as exc:
                    codes[type(exc).__name__] += 1
                finally:
                    samples.append(time.perf_counter() - start)
            monitor = asyncio.create_task(heartbeat())
            await asyncio.sleep(0)
            start = time.perf_counter()
            await asyncio.gather(*(request(i) for i in range(n)))
            elapsed = time.perf_counter() - start
            stop.set()
            await monitor
        return {"concurrency": n, "seconds": elapsed, "requests_per_second": n / elapsed,
                "p50_seconds": percentile(samples, .5), "p95_seconds": percentile(samples, .95),
                "p99_seconds": percentile(samples, .99), "max_loop_lag_seconds": max(lag, default=0),
                "status_counts": dict(codes)}
    finally:
        api.pipeline.procesar = original


async def main(args):
    results = [await measure(n, args.delay) for n in args.concurrency]
    print(json.dumps({"python": platform.python_version(), "platform": platform.platform(),
                      "simulation_delay_seconds": args.delay, "results": results}, indent=2))
    if any(r["status_counts"] != {"200": r["concurrency"]} for r in results):
        raise SystemExit(1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--delay", type=float, default=3)
    parser.add_argument("--concurrency", type=int, nargs="+", default=[1, 10, 50, 100])
    args = parser.parse_args()
    if args.delay < 0 or any(n < 1 for n in args.concurrency):
        parser.error("delay must be nonnegative and concurrency positive")
    asyncio.run(main(args))
