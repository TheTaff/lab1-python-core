from __future__ import annotations

import cProfile
import io
import json
import pstats
import random
import statistics
import time
import tracemalloc
from pathlib import Path

from labcheck.models import CodeFeatures, Submission
from labcheck.pipeline import build_features, extract_template_ngrams, iter_feature_pipeline, iter_submissions
from labcheck.similarity import compare_pair_ast, compare_pair_tokens


def load_templates(jsonl_path: str | Path, *, errors: list[dict] | None = None) -> dict[str, set[tuple[str, ...]]]:
    templates: dict[str, set[tuple[str, ...]]] = {}
    for sub in iter_submissions(jsonl_path, errors=errors):
        if sub.is_template:
            templates.setdefault(sub.assignment_id, set()).update(extract_template_ngrams(sub.code))
    return templates


def load_index(submissions_path: str | Path, *, errors: list[dict] | None = None) -> dict[str, CodeFeatures]:
    templates = load_templates(submissions_path, errors=errors)
    return {f.submission_id: f for f in iter_feature_pipeline(submissions_path, templates)}


def load_pairs(path: str | Path) -> list[dict]:
    with Path(path).open("r", encoding="utf-8") as source:
        return [json.loads(line) for line in source if line.strip()]


def evaluate_pairs(
    submissions_path: str | Path, pairs_path: str | Path, method: str, threshold: float,
    split_filter: str, *, token_threshold: float | None = None,
) -> dict:
    errors: list[dict] = []
    index, pairs = load_index(submissions_path, errors=errors), load_pairs(pairs_path)
    if token_threshold is None:
        token_threshold = tune_index(index, pairs, "token")[0] if method == "ast" else 0.65
    result = evaluate_index(index, pairs, method, threshold, split_filter, token_threshold=token_threshold)
    result["submission_errors"] = errors
    return result


def evaluate_index(index: dict[str, CodeFeatures], pairs: list[dict], method: str,
                   threshold: float, split_filter: str, *, token_threshold: float = 0.65) -> dict:
    tp = fp = tn = fn = undefined_cnt = 0
    errors, skipped = [], []
    for pair in pairs:
        if pair.get("split") != split_filter:
            continue
        left, right = index.get(pair["left_id"]), index.get(pair["right_id"])
        if left is None or right is None or left.assignment_id != right.assignment_id or left is right:
            skipped.append({"left_id": pair["left_id"], "right_id": pair["right_id"]})
            continue
        reupload = left.student_id == right.student_id
        if method == "ast":
            result = compare_pair_ast(left, right, threshold, reupload, token_threshold=token_threshold)
        else:
            result = compare_pair_tokens(left, right, threshold, reupload)
        expected = pair["derivation_relation"]
        predicted = result.review_required
        undefined_cnt += result.score is None
        if expected and predicted:
            tp += 1
        elif not expected and not predicted:
            tn += 1
        else:
            fp += predicted
            fn += not predicted
            errors.append({
                "type": "FP" if predicted else "FN", "left_id": pair["left_id"], "right_id": pair["right_id"],
                "score": result.score, "template_only": pair.get("template_only", False),
                "shared_template_ngrams": len(left.template_ngrams & right.template_ngrams),
                "note": pair.get("note", ""),
            })

    total = tp + fp + tn + fn
    precision = tp / (tp + fp) if (tp + fp) else 0.0
    recall = tp / (tp + fn) if (tp + fn) else 0.0
    f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) else 0.0
    undefined_rate = undefined_cnt / total if total else 0.0

    return {
        "split": split_filter,
        "method": method,
        "threshold": threshold,
        "confusion_matrix": {"TP": tp, "FP": fp, "TN": tn, "FN": fn},
        "precision": round(precision, 4),
        "recall": round(recall, 4),
        "f1": round(f1, 4),
        "undefined_count": undefined_cnt,
        "undefined_rate": round(undefined_rate, 4),
        "errors": errors,
        "skipped_pairs": skipped,
    }


def tune_index(index: dict[str, CodeFeatures], pairs: list[dict], method: str,
               *, token_threshold: float = 0.65) -> tuple[float, list[float]]:
    results = [evaluate_index(index, pairs, method, step / 100, "tune", token_threshold=token_threshold)
               for step in range(20, 95, 5)]
    best_f1 = max(result["f1"] for result in results)
    best = [result["threshold"] for result in results if result["f1"] == best_f1]
    center = (best[0] + best[-1]) / 2
    return min(best, key=lambda threshold: (round(abs(threshold - center), 9), -threshold)), best


def tune_threshold(submissions_path: str | Path, pairs_path: str | Path, method: str) -> float:
    index, pairs = load_index(submissions_path), load_pairs(pairs_path)
    token_threshold = tune_index(index, pairs, "token")[0] if method == "ast" else 0.65
    return tune_index(index, pairs, method, token_threshold=token_threshold)[0]


def generate_synthetic_submissions(count: int, seed: int = 42) -> list[Submission]:
    rng = random.Random(seed)
    items: list[Submission] = []
    for idx in range(count):
        a_var = f"val_{rng.randint(1, 50)}"
        b_var = f"acc_{rng.randint(1, 50)}"
        limit = rng.randint(10, 200)
        code = "\n".join([
            f"def solve_{idx}(items):",
            f"    {b_var} = 0",
            f"    for {a_var} in items:",
            f"        if {a_var} > {limit}:",
            f"            {b_var} += {a_var} * 2",
            f"        else:",
            f"            {b_var} -= 1",
            f"    return {b_var}",
        ])
        items.append(
            Submission(
                submission_id=f"syn_{idx:05d}",
                assignment_id=f"hw_{idx % 5}",
                student_id=f"stud_{idx}",
                attempt=1,
                family_id=f"fam_{idx}",
                code=code,
            )
        )
    return items


def benchmark_pipeline(sizes: tuple[int, ...] = (100, 1000, 5000), repeats: int = 3, seed: int = 42) -> dict:
    """Измеряет медианное wall time и peak memory (tracemalloc) до и после оптимизации AST."""
    report: dict[str, dict] = {"unoptimized": {}, "optimized": {}}
    for mode, fast_flag in (("unoptimized", False), ("optimized", True)):
        for size in sizes:
            subs = generate_synthetic_submissions(size, seed=seed)
            times_ms: list[float] = []
            peaks_kb: list[float] = []
            for _ in range(repeats):
                tracemalloc.start()
                t0 = time.perf_counter()
                processed = 0
                for s in subs:
                    feat = build_features(s, fast_ast=fast_flag)
                    if not feat.is_empty:
                        processed += 1
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                _, peak_bytes = tracemalloc.get_traced_memory()
                tracemalloc.stop()
                times_ms.append(elapsed_ms)
                peaks_kb.append(peak_bytes / 1024.0)

            report[mode][str(size)] = {
                "median_wall_ms": round(statistics.median(times_ms), 2),
                "median_peak_kb": round(statistics.median(peaks_kb), 2),
                "runs_ms": [round(x, 2) for x in times_ms],
            }
    return report


def profile_hotspot(size: int = 1000, seed: int = 42) -> str:
    subs = generate_synthetic_submissions(size, seed=seed)
    pr = cProfile.Profile()
    pr.enable()
    for s in subs:
        build_features(s, fast_ast=False)
    pr.disable()
    buf = io.StringIO()
    stats = pstats.Stats(pr, stream=buf).sort_stats("tottime")
    stats.print_stats(10)
    return buf.getvalue()
