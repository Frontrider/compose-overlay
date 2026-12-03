"""Load compose fixtures used by the tests.

Every compose feature has a fixture directory under ``tests/compose``. Use
``compose_text`` for a single file or ``stage_project`` when the fixture also
contains include files, env files or other supporting data.
"""

from __future__ import annotations

import shutil
from pathlib import Path

FIXTURES = Path(__file__).resolve().parent / "compose"


def _substitute(text: str, values: dict[str, object]) -> str:
    for key, value in values.items():
        text = text.replace(f"${{{key}}}", str(value))
    return text


def compose_text(name: str, **values: object) -> str:
    path = FIXTURES / name / "compose.yaml"
    return _substitute(path.read_text(encoding="utf-8"), values)


def stage_project(name: str, target: Path, **values: object) -> Path:
    source = FIXTURES / name
    shutil.copytree(source, target, dirs_exist_ok=True)
    for path in target.rglob("*"):
        if path.is_file() and path.suffix in {".yaml", ".yml", ".env"}:
            text = path.read_text(encoding="utf-8")
            path.write_text(_substitute(text, values), encoding="utf-8")
    return target
