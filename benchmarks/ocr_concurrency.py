"""Measure real OCR throughput and sampled process-tree memory on synthetic scans."""
import argparse
import asyncio
import json
import os
from pathlib import Path
import platform
import sys
import time

from facturas.ocr_pool import OCRPool, worker_info
from facturas.texto import extraer_texto

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import generar_demo as demo


def tree_rss(pid):
    """Linux RSS sum (shared pages may be counted multiple times)."""
    try:
        children = Path(f"/proc/{pid}/task/{pid}/children").read_text().split()
        status = Path(f"/proc/{pid}/status").read_text().splitlines()
        rss = next(int(line.split()[1]) for line in status if line.startswith("VmRSS:"))
    except (OSError, ValueError, StopIteration):
        return 0
    return rss + sum(tree_rss(int(child)) for child in children)


async def measure(pdf, expected, workers, threads, jobs):
    pool = OCRPool(workers, threads)
    stop = asyncio.Event()
    peak = 0
    latencies = []

    async def monitor():
        nonlocal peak
        while not stop.is_set():
            peak = max(peak, tree_rss(os.getpid()))
            try:
                await asyncio.wait_for(stop.wait(), timeout=.05)
            except TimeoutError:
                pass

    try:
        await pool.run(worker_info)
        start = time.perf_counter()

        async def request():
            result = await pool.extraer_texto(pdf)
            latencies.append(time.perf_counter() - start)
            assert result.metodo == "ocr"
            assert result.texto == expected.texto, "OCR text changed"

        sampler = asyncio.create_task(monitor())
        try:
            await asyncio.gather(*(request() for _ in range(jobs)))
            elapsed = time.perf_counter() - start
        finally:
            stop.set()
            await sampler
        ordered = sorted(latencies)
        index = (len(ordered) - 1) * .95
        low = int(index)
        p95 = ordered[low] + (ordered[min(low + 1, len(ordered)-1)] - ordered[low]) * (index-low)
        return {"workers": workers, "native_threads": threads, "jobs": jobs,
                "elapsed_seconds": elapsed, "documents_per_second": jobs / elapsed,
                "offered_p95_seconds": p95,
                "peak_sampled_tree_rss_kib": peak if sys.platform.startswith("linux") else None}
    finally:
        await pool.aclose()


async def main(args):
    pdf = demo.escanear(demo.factura_pdf())
    expected = extraer_texto(pdf)
    assert expected.metodo == "ocr"
    results = []
    for workers, threads in [(1,1), (1,2), (1,4), (2,1), (2,2), (3,1), (4,1)]:
        results.append(await measure(pdf, expected, workers, threads, args.jobs))
    print(json.dumps({"python": platform.python_version(), "platform": platform.platform(),
                      "logical_cpus": os.cpu_count(), "fixture": "one synthetic scan repeated",
                      "results": results}, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs", type=int, default=8)
    args = parser.parse_args()
    if args.jobs < 1:
        parser.error("jobs must be positive")
    asyncio.run(main(args))
