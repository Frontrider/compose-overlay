"""Resolve where compose-overlay keeps its own data."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

#: Environment variable that points at the data folder.
DATA_ENV = "COMPOSE_OVERLAY_DATA"


class DataError(RuntimeError):
    """Raised when the compose-overlay data folder cannot be resolved."""


def resolve_data_dir(explicit: Optional[str] = None) -> Path:
    """Return the data folder from ``--data``, the environment, or the XDG default.

    The folder is not created here; callers create it when they write to it.
    """

    raw = (explicit or "").strip()
    if not raw:
        raw = (os.environ.get(DATA_ENV) or "").strip()

    if raw:
        path = Path(raw).expanduser()
        if not path.is_absolute():
            path = Path.cwd() / path
        path = path.resolve()
        if path.exists() and not path.is_dir():
            raise DataError(
                f"the data folder is not a directory: {path}; choose a folder "
                "with --data or COMPOSE_OVERLAY_DATA"
            )
        return path

    xdg = (os.environ.get("XDG_DATA_HOME") or "").strip()
    if xdg:
        base = Path(xdg).expanduser()
        if not base.is_absolute():
            base = Path.cwd() / base
    else:
        try:
            base = Path.home() / ".local" / "share"
        except RuntimeError as exc:  # pragma: no cover - HOME always set in practice
            raise DataError(
                "cannot determine a data folder; set --data or "
                "COMPOSE_OVERLAY_DATA"
            ) from exc

    return (base / "compose-overlay").resolve()
