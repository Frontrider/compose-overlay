"""The embedded udocker-compose backend for hosts without Docker.

The compose engine ships with compose-overlay, so no separate ``udocker-compose``
command needs to be installed. It is still run in a child interpreter because
it manages daemon processes, signals and container lifecycles.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Optional

from ..backend import BackendError, ComposeBackend, is_executable, which

#: udocker-compose reads this to find the udocker binary.
UDOCKER_ENV = "UDOCKER_COMPOSE_UDOCKER"

#: The bundled engine, run as a script in a child interpreter.
EMBEDDED_PATH = Path(__file__).resolve().parent.parent / "udocker_compose.py"


def find() -> Optional[ComposeBackend]:
    """Return the embedded udocker backend when udocker is installed."""

    if not udocker_available():
        return None
    return _backend()


def resolve() -> ComposeBackend:
    """Resolve the explicit ``udocker``/``udocker-compose`` choice."""

    if not udocker_available():
        raise BackendError(
            "`udocker` was not found; install udocker or point "
            "UDOCKER_COMPOSE_UDOCKER at it"
        )
    return _backend()


def udocker_available() -> bool:
    configured = os.environ.get(UDOCKER_ENV)
    if configured:
        return is_executable(os.path.expanduser(configured))
    return which("udocker") is not None


def _backend() -> ComposeBackend:
    if not EMBEDDED_PATH.is_file():
        raise BackendError(
            "the embedded udocker-compose engine is missing; reinstall "
            "compose-overlay"
        )
    return ComposeBackend(
        (sys.executable, str(EMBEDDED_PATH)), kind="udocker-compose"
    )
