"""Wire the test step printer into pytest."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from steps import configure  # noqa: E402


def pytest_configure(config: Any) -> None:
    configure(config)
