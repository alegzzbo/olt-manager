"""Exclusive process ownership lock for olt-connection.service."""
from __future__ import annotations
import os
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows / non-POSIX (unit tests importing service handlers)
    fcntl = None  # type: ignore[assignment]


class OwnershipLock:
    def __init__(self, path: str):
        self.path = Path(path)
        self.fd: int | None = None

    def acquire(self) -> None:
        if fcntl is None:
            raise RuntimeError("OwnershipLock requires POSIX fcntl")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o660)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            raise RuntimeError("another olt-connection service owns this lock")
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode())
        self.fd = fd

    def release(self) -> None:
        if self.fd is not None:
            try:
                if fcntl is not None:
                    fcntl.flock(self.fd, fcntl.LOCK_UN)
            finally:
                os.close(self.fd)
                self.fd = None
