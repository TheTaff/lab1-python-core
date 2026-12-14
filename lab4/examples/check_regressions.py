"""Прогон наборов всех лабораторных из соответствующих каталогов."""

import os
import subprocess
import sys
from pathlib import Path


def main() -> int:
    root = Path(__file__).resolve().parents[2]
    for number in range(1, 5):
        project = root / f"lab{number}"
        print(f"lab{number}", flush=True)
        paths = (str(project / "src"), os.environ.get("PYTHONPATH", ""))
        env = {**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, paths)), "PYTHONDONTWRITEBYTECODE": "1"}
        if number == 1:
            command = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]
        else:
            command = [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"]
        result = subprocess.run(command, cwd=project, env=env, check=False)
        if result.returncode:
            return result.returncode
    return 0


if __name__ == "__main__":
    sys.exit(main())
