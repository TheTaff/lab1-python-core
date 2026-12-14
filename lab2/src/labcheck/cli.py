from __future__ import annotations

import argparse
import json
import platform
import sys
from dataclasses import asdict
from pathlib import Path

from labcheck.eval_bench import benchmark_pipeline, evaluate_index, load_index, load_pairs, profile_hotspot, tune_index
from labcheck.similarity import top_candidates


def main() -> None:
    parser = argparse.ArgumentParser(description="Lab 2 Similarity & Evaluation CLI")
    parser.add_argument("--submissions", default="data/corpus_submissions.jsonl")
    parser.add_argument("--pairs", default="data/corpus_pairs.jsonl")
    parser.add_argument("--out", default="data/eval_summary.json")
    parser.add_argument("--top-for", help="идентификатор сдачи для выдачи кандидатов")
    parser.add_argument("--top-k", type=int, default=5)
    parser.add_argument("--method", choices=("token", "ast"), default="ast")
    args = parser.parse_args()

    errors: list[dict] = []
    index = load_index(args.submissions, errors=errors)
    if args.top_for is not None:
        if args.top_for not in index or args.top_k < 1:
            parser.error("нужна существующая сдача и положительное значение --top-k")
        # Выдача применяется и к сырым сдачам ЛР 1 без оценочного корпуса.
        matches = top_candidates(index[args.top_for], list(index.values()), limit=args.top_k, method=args.method)
        print(json.dumps({"candidates": [asdict(item) for item in matches], "submission_errors": errors},
                         ensure_ascii=False, indent=2))
        return

    pairs = load_pairs(args.pairs)
    tok_th, token_best = tune_index(index, pairs, method="token")
    ast_th, ast_best = tune_index(index, pairs, method="ast", token_threshold=tok_th)

    tok_eval = evaluate_index(index, pairs, "token", tok_th, "eval")
    ast_eval = evaluate_index(index, pairs, "ast", ast_th, "eval", token_threshold=tok_th)
    bench = benchmark_pipeline(sizes=(100, 1000, 5000), repeats=3, seed=42)
    hotspot = profile_hotspot(size=1000, seed=42)

    summary = {
        "env": {
            "python": sys.version.split()[0],
            "platform": platform.platform(),
            "seed": 42,
        },
        "tuned_thresholds": {"token": tok_th, "ast": ast_th},
        "best_grid_thresholds": {"token": token_best, "ast": ast_best},
        "tune_results": {"token": evaluate_index(index, pairs, "token", tok_th, "tune"),
                         "ast": evaluate_index(index, pairs, "ast", ast_th, "tune", token_threshold=tok_th)},
        "eval_results": {"token": tok_eval, "ast": ast_eval},
        "submission_errors": errors,
        "benchmark": bench,
        "cprofile_top10_unoptimized_1000": hotspot,
    }
    Path(args.out).write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
