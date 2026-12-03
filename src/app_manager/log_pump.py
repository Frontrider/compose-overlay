"""Internal helper that copies service output into rotating log files."""

from __future__ import annotations

import os
import sys
from pathlib import Path


_SIZE_UNITS = {
    "b": 1,
    "k": 1024,
    "kb": 1024,
    "kib": 1024,
    "m": 1024 ** 2,
    "mb": 1024 ** 2,
    "mib": 1024 ** 2,
    "g": 1024 ** 3,
    "gb": 1024 ** 3,
    "gib": 1024 ** 3,
    "t": 1024 ** 4,
    "tb": 1024 ** 4,
    "tib": 1024 ** 4,
}


def parse_size(value) -> int:
    """Parse a Docker-style size such as ``10m`` into bytes."""

    if isinstance(value, bool):
        raise ValueError(f"invalid size: {value!r}")
    if isinstance(value, (int, float)):
        return int(value)

    text = str(value).strip().lower()
    for suffix, multiplier in sorted(
        _SIZE_UNITS.items(), key=lambda item: len(item[0]), reverse=True
    ):
        if not text.endswith(suffix):
            continue
        number = text[: -len(suffix)].strip()
        if not number:
            continue
        return int(float(number) * multiplier)
    return int(float(text))


class RotatingWriter:
    """Append bytes to a file, rotating it when it reaches ``max_bytes``."""

    def __init__(self, path: Path, max_bytes: int, backup_count: int):
        self.path = Path(path)
        self.max_bytes = max(1, int(max_bytes))
        self.backup_count = max(0, int(backup_count))
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def write(self, data: bytes) -> None:
        view = memoryview(data)
        while view:
            try:
                size = self.path.stat().st_size
            except OSError:
                size = 0
            if size >= self.max_bytes:
                self.rotate()
                size = 0
            chunk_size = min(len(view), self.max_bytes - size)
            if chunk_size <= 0:
                self.rotate()
                continue
            with self.path.open("ab") as handle:
                handle.write(view[:chunk_size])
            view = view[chunk_size:]

    def rotate(self) -> None:
        if self.backup_count <= 0:
            self.path.unlink(missing_ok=True)
            return
        oldest = self.path.with_name(
            f"{self.path.name}.{self.backup_count}"
        )
        oldest.unlink(missing_ok=True)
        for index in range(self.backup_count - 1, 0, -1):
            source = self.path.with_name(f"{self.path.name}.{index}")
            target = self.path.with_name(f"{self.path.name}.{index + 1}")
            if source.exists():
                os.replace(source, target)
        os.replace(self.path, self.path.with_name(f"{self.path.name}.1"))


def pump(log_path: Path, max_bytes: int, backup_count: int) -> None:
    writer = RotatingWriter(log_path, max_bytes, backup_count)
    stream = sys.stdin.buffer
    read = getattr(stream, "read1", stream.read)
    while True:
        data = read(65536)
        if not data:
            return
        writer.write(data)


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 3:
        print(
            "usage: log-pump LOG_PATH MAX_BYTES BACKUP_COUNT",
            file=sys.stderr,
        )
        return 2
    try:
        pump(Path(args[0]), parse_size(args[1]), int(args[2]))
    except (OSError, ValueError) as exc:
        print(f"log pump failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
