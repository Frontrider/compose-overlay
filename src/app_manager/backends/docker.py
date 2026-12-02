"""Docker Compose backends: the compose plugin and the standalone binary."""

from __future__ import annotations

import subprocess
from typing import Optional

from ..backend import BackendError, ComposeBackend, which

PROBE_TIMEOUT = 15


def find() -> Optional[ComposeBackend]:
    """Return the first usable Docker Compose backend, if any."""

    docker = which("docker")
    if docker is not None and compose_plugin_available(docker):
        return ComposeBackend((docker, "compose"), kind="docker")

    standalone = which("docker-compose")
    if standalone is not None:
        return ComposeBackend((standalone,), kind="docker-compose")

    return None


def resolve(spec: str) -> ComposeBackend:
    """Resolve an explicit ``docker`` or ``docker-compose`` choice."""

    if spec == "docker":
        return plugin_backend()
    return standalone_backend()


def plugin_backend() -> ComposeBackend:
    docker = which("docker")
    if docker is None:
        raise BackendError("`docker` was not found on PATH")
    if not compose_plugin_available(docker):
        raise BackendError(
            "`docker compose` is not available; install the compose plugin, "
            "or use --compose-command 'docker-compose'"
        )
    return ComposeBackend((docker, "compose"), kind="docker")


def standalone_backend() -> ComposeBackend:
    standalone = which("docker-compose")
    if standalone is None:
        raise BackendError("`docker-compose` was not found on PATH")
    return ComposeBackend((standalone,), kind="docker-compose")


def compose_plugin_available(docker: str) -> bool:
    """True when ``docker compose version`` answers."""

    try:
        result = subprocess.run(
            [docker, "compose", "version"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=PROBE_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0
