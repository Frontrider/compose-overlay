"""Container listing plus per-container and whole-machine usage.

The commands mirror Docker's shape:

- ``containers`` is the compose container listing.
- ``container_stats`` is a single-container ``docker stats`` read.
- ``machine_usage`` is the separate whole-machine fallback; it never includes
  container data.
"""

from __future__ import annotations

import json
import subprocess
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Iterable, Optional, Sequence

from .backend import ComposeBackend, compose_global_args, which
from .project import (
    Project,
    expand_includes,
    load_compose_document,
    normalize_project_name,
)


@dataclass(frozen=True)
class ContainerInfo:
    """One row of the stack listing."""

    service: str
    container: Optional[str] = None
    id: Optional[str] = None
    state: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ContainersReport:
    project: str
    containers: tuple[ContainerInfo, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "project": self.project,
            "containers": [asdict(item) for item in self.containers],
        }


@dataclass(frozen=True)
class ContainerStats:
    """Usage for exactly one container."""

    container: str
    cpu: Optional[str] = None
    memory: Optional[str] = None
    memory_percent: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class MachineUsage:
    """Whole-machine usage; independent of any container."""

    cpu_percent: Optional[float] = None
    memory_used_bytes: Optional[int] = None
    memory_total_bytes: Optional[int] = None
    memory_used_percent: Optional[float] = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def collect_containers(
    project: Project,
    backend: ComposeBackend,
    services: Sequence[str] = (),
) -> ContainersReport:
    """List the stack's containers; unavailable details stay empty."""

    merged = expand_includes(project)
    document = load_compose_document(merged)
    declared = document.get("services")
    names = list(declared) if isinstance(declared, dict) else []

    if services:
        wanted = set(services)
        names = [name for name in names if name in wanted]

    project_key = project.project_name or normalize_project_name(
        project.directory.name
    )
    if services and not names:
        return ContainersReport(project_key, ())

    if backend.kind in {"docker", "docker-compose"} and which("docker"):
        rows = _docker_containers(merged, backend, names)
    else:
        rows = [ContainerInfo(name) for name in names]

    return ContainersReport(project_key, tuple(rows))


def collect_container_stats(
    container: str, backend: ComposeBackend
) -> ContainerStats:
    """Read stats for one container, or leave the fields empty."""

    if backend.kind in {"docker", "docker-compose"} and which("docker"):
        output = _run(
            [
                "docker",
                "stats",
                "--no-stream",
                "--format",
                "{{json .}}",
                container,
            ],
            Path.cwd(),
        )
        values = _first_stat(output)
        if values:
            return ContainerStats(
                container=container,
                cpu=_value(values.get("CPUPerc")),
                memory=_value(values.get("MemUsage")),
                memory_percent=_value(values.get("MemPerc")),
            )

    return ContainerStats(container)


def collect_machine_usage() -> MachineUsage:
    """Read whole-machine CPU and memory use."""

    used, total, percent = _read_memory()
    return MachineUsage(
        cpu_percent=_read_cpu_percent(),
        memory_used_bytes=used,
        memory_total_bytes=total,
        memory_used_percent=percent,
    )


def _docker_containers(
    project: Project,
    backend: ComposeBackend,
    names: list[str],
) -> list[ContainerInfo]:
    ps_output = _run(
        [*backend.command, *compose_global_args(project), "ps", "-q", *names],
        project.directory,
    )
    ids = [
        line.strip()
        for line in (ps_output or "").splitlines()
        if line.strip()
    ]
    if not ids:
        return [ContainerInfo(name) for name in names]

    containers = _parse_inspect(
        _run(["docker", "inspect", *ids], project.directory)
    )

    by_service: dict[str, list[dict[str, Any]]] = {}
    for container in containers:
        service = container.get("service")
        if isinstance(service, str) and service:
            by_service.setdefault(service, []).append(container)

    rows: list[ContainerInfo] = []
    for name in names:
        found = by_service.pop(name, [])
        if not found:
            rows.append(ContainerInfo(name))
            continue
        for container in found:
            rows.append(
                ContainerInfo(
                    service=name,
                    container=container.get("name"),
                    id=container.get("id"),
                    state=container.get("state"),
                )
            )

    return rows


def _run(argv: Sequence[str], directory: Path) -> Optional[str]:
    try:
        completed = subprocess.run(
            list(argv),
            cwd=str(directory),
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    return completed.stdout


def _parse_inspect(output: Optional[str]) -> list[dict[str, Any]]:
    if not output:
        return []
    try:
        data = json.loads(output)
    except json.JSONDecodeError:
        return []
    if not isinstance(data, list):
        return []

    containers: list[dict[str, Any]] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        container_id = item.get("Id")
        if not isinstance(container_id, str):
            continue
        name = item.get("Name")
        if not isinstance(name, str):
            name = container_id[:12]
        name = name.lstrip("/")
        config = item.get("Config")
        labels = config.get("Labels") if isinstance(config, dict) else None
        service = None
        if isinstance(labels, dict):
            service = labels.get("com.docker.compose.service")
        state = item.get("State")
        status = state.get("Status") if isinstance(state, dict) else None
        containers.append(
            {
                "id": container_id,
                "name": name,
                "service": service if isinstance(service, str) else None,
                "state": status if isinstance(status, str) else None,
            }
        )
    return containers


def _first_stat(output: Optional[str]) -> dict[str, Any]:
    if not output:
        return {}
    for line in output.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict):
            return item
    return {}


def _value(value: Any) -> Optional[str]:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or text == "--":
        return None
    return text


def _read_cpu_percent() -> Optional[float]:
    first = _read_cpu_times()
    if first is None:
        return None
    time.sleep(0.1)
    second = _read_cpu_times()
    if second is None:
        return None
    return _cpu_percent(first, second)


def _cpu_percent(
    first: tuple[int, int], second: tuple[int, int]
) -> Optional[float]:
    idle_delta = second[0] - first[0]
    total_delta = second[1] - first[1]
    if total_delta <= 0:
        return None
    busy = max(min(total_delta - idle_delta, total_delta), 0)
    return round(100.0 * busy / total_delta, 1)


def _read_cpu_times() -> Optional[tuple[int, int]]:
    try:
        with open("/proc/stat", "r", encoding="utf-8") as handle:
            line = handle.readline()
    except OSError:
        return None
    parts = line.split()
    if not parts or parts[0] != "cpu":
        return None
    try:
        values = [int(part) for part in parts[1:]]
    except ValueError:
        return None
    if len(values) < 4:
        return None
    idle = values[3] + (values[4] if len(values) > 4 else 0)
    total = sum(values[:8]) if len(values) >= 8 else sum(values)
    return idle, total


def _read_memory() -> tuple[Optional[int], Optional[int], Optional[float]]:
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as handle:
            info = _parse_meminfo(handle)
    except OSError:
        return None, None, None

    total = info.get("MemTotal")
    if total is None or total <= 0:
        return None, None, None

    available = info.get("MemAvailable")
    if available is None:
        available = (
            info.get("MemFree", 0)
            + info.get("Buffers", 0)
            + info.get("Cached", 0)
        )
    used = max(total - available, 0)
    return used, total, round(100.0 * used / total, 1)


def _parse_meminfo(lines: Iterable[str]) -> dict[str, int]:
    info: dict[str, int] = {}
    for line in lines:
        key, separator, rest = line.partition(":")
        if not separator:
            continue
        parts = rest.split()
        if not parts:
            continue
        try:
            info[key.strip()] = int(parts[0]) * 1024
        except ValueError:
            continue
    return info
