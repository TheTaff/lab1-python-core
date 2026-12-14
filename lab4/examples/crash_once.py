"""Аварийно завершает отдельный демонстрационный процесс в выбранной точке."""

import argparse
import os
import sys

from labcheck.cli import main


def crash_at(point: str, job_id: str) -> None:
    if point == target:
        print(f"{point} {job_id}", file=sys.stderr, flush=True)
        os._exit(73)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--at", required=True, choices=["before_save", "after_commit"])
    args, cli_arguments = parser.parse_known_args()
    target = args.at
    sys.exit(main(cli_arguments, checkpoint=crash_at))
