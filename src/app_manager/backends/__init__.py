"""Concrete compose backends and selection between them."""

from __future__ import annotations

import os
import shlex
from typing import Optional

from ..backend import BackendError, ComposeBackend, is_executable
from . import docker, udocker

#: Environment variable that can pick a backend name or a command prefix.
COMPOSE_ENV = "COMPOSE_OVERLAY_COMPOSE"

__all__ = [
    "BackendError",
    "COMPOSE_ENV",
    "ComposeBackend",
    "docker",
    "resolve_backend",
    "udocker",
]


def resolve_backend(spec: Optional[str] = None) -> ComposeBackend:
    """Pick the compose command to use.

    ``spec`` may be ``"auto"`` (the default), ``"docker"``, ``"docker-compose"``,
    ``"udocker"``/``"udocker-compose"`` or an arbitrary command prefix such as
    ``"python3 /path/to/compose"``.
    """

    raw = spec if spec is not None else os.environ.get(COMPOSE_ENV)
    raw = (raw or "").strip()
    lowered = raw.lower()

    if not raw or lowered == "auto":
        return _auto_backend()

    if lowered in {"docker", "docker-compose"}:
        return docker.resolve(lowered)

    if lowered in {"udocker", "udocker-compose"}:
        return udocker.resolve()

    try:
        parts = shlex.split(raw)
    except ValueError as exc:
        raise BackendError(f"cannot parse compose command {raw!r}: {exc}") from exc
    if not parts:
        raise BackendError("the compose command is empty")
    if not is_executable(parts[0]):
        raise BackendError(f"compose command not found: {parts[0]!r}")

    return ComposeBackend(tuple(parts), kind="custom")


def _auto_backend() -> ComposeBackend:
    found = docker.find()
    if found is not None:
        return found

    found = udocker.find()
    if found is not None:
        return found

    raise BackendError(
        "no compose command found: install the docker compose plugin "
        "(`docker compose version`) or the standalone `docker-compose`, or "
        "install `udocker` for the embedded udocker-compose backend; you can "
        "also pass --compose-command"
    )
