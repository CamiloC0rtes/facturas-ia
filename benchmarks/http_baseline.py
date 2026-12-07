"""Offline HTTP baseline: independent Uvicorn process, no external inference."""
import argparse
import asyncio
from collections import Counter
import json
import os
from pathlib import Path
import platform
import socket
import subprocess
import sys
import time

import httpx


def serve(delay, port):
    from facturas import api
    from contextlib import asynccontextmanager
    from simulated_provider import install_simulation
    import uvicorn

    original = api.app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(app):
        async with original(app):
            install_simulation(app, delay)
            yield

    api.app.router.lifespan_context = lifespan
    uvicorn.run(api.app, host="127.0.0.1", port=port, workers=1, log_level="warning")


def percentile(values, p):
    if not values:
        return None
    values = sorted(values)
    index = (len(values) - 1) * p
    low = int(index)
    return values[low] + (values[min(low + 1, len(values) - 1)] - values[low]) * (index - low)


def resources(pid):
    # Linux process only: CPU seconds and resident memory; no child aggregation.
    try:
        stat = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        status = Path(f"/proc/{pid}/status").read_text().splitlines()
        rss = next(int(line.split()[1]) for line in status if line.startswith("VmRSS:"))
        return (int(stat[11]) + int(stat[12])) / os.sysconf("SC_CLK_TCK"), rss
    except (OSError, ValueError, IndexError, StopIteration):
        return None


async def measure(url, pid, n, delay):
    timeout = max(15, n * delay + 30)
    limits = httpx.Limits(max_connections=n, max_keepalive_connections=n)
    codes, health_codes = Counter(), Counter()
    latencies, successful, health_latency, health_success, samples = [], [], [], [], []
    stop = asyncio.Event()
    gate = asyncio.Event()
    origin = 0.0

    async with httpx.AsyncClient(base_url=url, limits=limits, timeout=timeout, trust_env=False) as client, httpx.AsyncClient(base_url=url, timeout=2, trust_env=False) as probe:
        async def request(i):
            await gate.wait()
            try:
                response = await client.post("/facturas", files={"archivo": (f"{i}.pdf", f"%PDF-synthetic-{n}-{origin}-{i}".encode("ascii"))})
                codes[str(response.status_code)] += 1
                if response.status_code == 200:
                    successful.append(time.perf_counter() - origin)
            except httpx.HTTPError as exc:
                codes[type(exc).__name__] += 1
            finally:
                latencies.append(time.perf_counter() - origin)

        async def health():
            await gate.wait()
            while not stop.is_set():
                start = time.perf_counter()
                try:
                    response = await probe.get("/health")
                    health_codes[str(response.status_code)] += 1
                    if response.status_code == 200:
                        health_success.append(time.perf_counter() - start)
                except httpx.HTTPError as exc:
                    health_codes[type(exc).__name__] += 1
                health_latency.append(time.perf_counter() - start)
                try:
                    await asyncio.wait_for(stop.wait(), timeout=0.25)
                except TimeoutError:
                    pass

        async def sample():
            await gate.wait()
            while not stop.is_set():
                value = resources(pid)
                if value is not None:
                    samples.append(value)
                try:
                    await asyncio.wait_for(stop.wait(), timeout=0.1)
                except TimeoutError:
                    pass

        tasks = [asyncio.create_task(request(i)) for i in range(n)]
        monitors = [asyncio.create_task(health()), asyncio.create_task(sample())]
        await asyncio.sleep(0)
        initial = resources(pid)
        origin = time.perf_counter()
        gate.set()
        try:
            await asyncio.gather(*tasks)
        finally:
            elapsed = time.perf_counter() - origin
            final = resources(pid)
            stop.set()
            await asyncio.gather(*monitors)
        if initial is not None:
            samples.append(initial)
        if final is not None:
            samples.append(final)
    cpu = final[0] - initial[0] if initial is not None and final is not None else None
    return {
        "concurrency": n, "seconds": elapsed,
        "successful_requests_per_second": len(successful) / elapsed,
        "status_counts": dict(codes),
        "offered_latency_seconds": {f"p{p}": percentile(latencies, p/100) for p in (50,95,99)},
        "successful_latency_seconds": {f"p{p}": percentile(successful, p/100) for p in (50,95,99)},
        "health_status_counts": dict(health_codes),
        "health_attempts": len(health_latency),
        "health_success_p95_seconds": percentile(health_success, .95),
        "health_max_attempt_seconds": max(health_latency, default=None),
        "server_cpu_seconds": cpu,
        "server_mean_cpu_cores": cpu / elapsed if cpu is not None else None,
        "server_peak_sampled_rss_kib": max((x[1] for x in samples), default=None),
        "resource_samples": len(samples),
    }


async def main(args):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    env = dict(os.environ)
    env["FACTURAS_LLM_CONCURRENCY"] = "10"
    env["FACTURAS_MAX_INFLIGHT"] = str(max(args.concurrency))
    for key in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "FACTURAS_LLM"):
        env.pop(key, None)
    proc = subprocess.Popen([sys.executable, __file__, "--serve", "--delay", str(args.delay), "--port", str(port)], env=env)
    url = f"http://127.0.0.1:{port}"
    try:
        async with httpx.AsyncClient(timeout=1, trust_env=False) as client:
            for _ in range(120):
                if proc.poll() is not None:
                    raise RuntimeError("Uvicorn exited before readiness")
                try:
                    if (await client.get(url + "/health")).status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                await asyncio.sleep(.25)
            else:
                raise RuntimeError("Uvicorn readiness timeout")
        results = [await measure(url, proc.pid, n, args.delay) for n in args.concurrency]
        print(json.dumps({"python": platform.python_version(), "platform": platform.platform(),
                          "logical_cpus": os.cpu_count(), "simulation_delay_seconds": args.delay,
                          "workers": 1, "llm_concurrency": 10, "simulation": "async provider and synthetic OCR", "results": results}, indent=2))
        if any(r["status_counts"] != {"200": r["concurrency"]} or not r["health_attempts"] for r in results):
            raise SystemExit(1)
        if sys.platform.startswith("linux") and any(r["resource_samples"] < 2 for r in results):
            raise SystemExit("Missing Linux resource samples")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--delay", type=float, default=3)
    parser.add_argument("--concurrency", type=int, nargs="+", default=[1, 10, 50, 100])
    parser.add_argument("--serve", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--port", type=int, default=0, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.delay < 0 or any(n < 1 for n in args.concurrency):
        parser.error("delay must be nonnegative and concurrency positive")
    if args.serve:
        serve(args.delay, args.port)
    else:
        asyncio.run(main(args))
