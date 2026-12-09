"""Сравнение одинаковых I/O и CPU нагрузок в разных режимах."""

import argparse
import json
import multiprocessing
import platform
import sys
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from pathlib import Path
from statistics import median
from time import perf_counter, sleep

from labcheck.lab2_similarity.models import Submission
from labcheck.lab2_similarity.pipeline import build_features


def io_work(number: int) -> int:
    sleep(0.05)
    return number


def cpu_work(number: int) -> int:
    source = "\n".join(
        f"def solve_{number}_{index}(items):\n"
        "    total = sum(value * value for value in items if value > 0)\n"
        "    return total\n"
        for index in range(120)
    )
    features = build_features(Submission(str(number), "benchmark", "synthetic", 1, str(number), source))
    return len(features.ast_ngrams or ())


def measure(work: Callable[[int], int], count: int, workers: int, mode: str) -> dict:
    started = perf_counter()
    errors = 0
    results = []
    if mode == "sequential":
        for number in range(count):
            try:
                results.append(work(number))
            except Exception:
                errors += 1
    else:
        if mode == "threads":
            pool = ThreadPoolExecutor(max_workers=workers)
        else:
            pool = ProcessPoolExecutor(max_workers=workers, mp_context=multiprocessing.get_context("spawn"))
        with pool:
            for future in [pool.submit(work, number) for number in range(count)]:
                try:
                    results.append(future.result())
                except Exception:
                    errors += 1
    elapsed = perf_counter() - started
    return {"wall_seconds": elapsed, "throughput_per_second": (count - errors) / elapsed,
            "errors": errors, "checksum": sum(results)}


def benchmark(count: int, workers: int, repeats: int) -> dict:
    workloads = {}
    for name, work, concurrent_mode in (("io", io_work, "threads"), ("cpu", cpu_work, "processes")):
        rows = {}
        for mode in ("sequential", concurrent_mode):
            runs = [measure(work, count, workers, mode) for _ in range(repeats)]
            rows[mode] = {
                "median_wall_seconds": median(run["wall_seconds"] for run in runs),
                "median_throughput_per_second": median(run["throughput_per_second"] for run in runs),
                "errors_per_run": [run["errors"] for run in runs],
                "checksums": [run["checksum"] for run in runs],
            }
        workloads[name] = rows
    return {
        "python": sys.version.split()[0], "platform": platform.platform(),
        "count": count, "workers": workers, "repeats": repeats, "workloads": workloads,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Замер конкурентной обработки")
    parser.add_argument("--count", type=int, default=20)
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    if min(args.count, args.workers, args.repeats) < 1:
        parser.error("count, workers и repeats должны быть положительными")
    output = json.dumps(benchmark(args.count, args.workers, args.repeats), indent=2)
    if args.out:
        args.out.write_text(output + "\n", encoding="utf-8")
    print(output)


if __name__ == "__main__":
    main()
