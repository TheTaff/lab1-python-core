"""Снимок базы средствами SQLite с проверкой версии и целостности."""

import sqlite3
from contextlib import closing
from pathlib import Path

from labcheck.jobs import JobError


def copy_database(source: str | Path, destination: str | Path) -> None:
    src = Path(source).resolve()
    dst = Path(destination).resolve()
    with closing(sqlite3.connect(f"{src.as_uri()}?mode=ro", uri=True, timeout=5)) as origin:
        if origin.execute("PRAGMA user_version").fetchone()[0] != 1:
            raise JobError("incompatible_database", "ожидается база ЛР 4 версии 1")
        with dst.open("xb"):
            pass
        try:
            with closing(sqlite3.connect(dst)) as target:
                origin.backup(target)
                if target.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                    raise JobError("bad_backup", "снимок не прошёл проверку целостности")
                if target.execute("PRAGMA foreign_key_check").fetchone() is not None:
                    raise JobError("bad_backup", "нарушены связи в снимке")
        except BaseException:
            dst.unlink()
            raise
