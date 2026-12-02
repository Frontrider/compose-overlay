"""Human-readable step output for tests."""

from __future__ import annotations

import sys
from typing import Any

_CONFIG: Any = None

def configure(config: Any) -> None:
    global _CONFIG
    _CONFIG = config


def _write(message: str) -> None:
    stream = sys.__stdout__
    if stream is None:  # pragma: no cover - unusual runner setup
        return
    try:
        print(message, file=stream, flush=True)
    except (OSError, ValueError):
        pass


def step(message: str) -> None:
    """Print one meaningful step, bypassing capsys/capfd buffers."""

    manager = None
    if _CONFIG is not None:
        manager = _CONFIG.pluginmanager.getplugin("capturemanager")

    if manager is None:
        _write(f"  - {message}")
        return

    suspend = getattr(manager, "global_and_fixture_disabled", None)
    if suspend is None:  # pragma: no cover - old pytest without the helper
        _write(f"  - {message}")
        return

    with suspend():
        _write(f"  - {message}")
