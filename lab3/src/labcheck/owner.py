"""Блокировка на время CLI-пакета. ОС освобождает её при завершении процесса."""

import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from labcheck.jobs import JobError

if os.name == "nt":
    import msvcrt
else:
    import fcntl


@contextmanager
def executor_owner(database: str | Path) -> Iterator[None]:
    path = Path(f"{Path(database).resolve()}.lock")
    with path.open("a+b") as lock:
        try:
            if os.name == "nt":
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise JobError("executor_busy", "для этой базы уже выполняется пакет") from exc
        except OSError as exc:
            # Windows сообщает о конфликте блокировок через EACCES, а не EAGAIN.
            if os.name == "nt" and exc.errno == 13:
                raise JobError("executor_busy", "для этой базы уже выполняется пакет") from exc
            raise
        yield
