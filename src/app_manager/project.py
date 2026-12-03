"""Resolve a target folder into a concrete docker compose project."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Optional, Sequence, Union

from .compose_model import (
    ComposeModelError,
    load_compose_files,
    load_yaml,
    merge_documents,
)

#: Compose files are looked for in the same order as the compose CLI itself.
COMPOSE_FILENAMES = (
    "compose.yaml",
    "compose.yml",
    "docker-compose.yaml",
    "docker-compose.yml",
)

#: Same rule compose applies to explicit project names.
PROJECT_NAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]*$")

PathLike = Union[str, os.PathLike]


class ProjectError(RuntimeError):
    """Raised when a target folder or compose file cannot be resolved."""


@dataclass(frozen=True)
class Project:
    """A resolved compose project: where it lives and how to address it."""

    directory: Path
    compose_file: Path
    project_name: Optional[str] = None
    env_file: Optional[Path] = None
    included_files: tuple[Path, ...] = ()
    compose_files: tuple[Path, ...] = ()
    expanded: bool = False

    def __post_init__(self):
        if not self.compose_files:
            object.__setattr__(self, "compose_files", (self.compose_file,))


def resolve_project(
    path: Optional[PathLike] = None,
    *,
    compose_file: Optional[PathLike] = None,
    compose_files: Optional[Sequence[PathLike]] = None,
    project_name: Optional[str] = None,
    env_file: Optional[PathLike] = None,
) -> Project:
    """Work out which folder and compose files ``path`` refers to.

    ``path`` defaults to the current folder. It may also point straight at a
    compose file, in which case its parent folder is the project directory.
    """

    if compose_file is not None and compose_files is not None:
        raise ProjectError(
            "pass either --file once or --file multiple times, not both"
        )

    base = Path(path).expanduser() if path is not None else Path.cwd()

    if base.is_file():
        if compose_file is not None or compose_files is not None:
            raise ProjectError(
                f"{base} is already a compose file; do not pass --file as well"
            )
        files = (_absolute(base),)
        directory = files[0].parent
    else:
        directory = _absolute(base)
        if not directory.exists():
            raise ProjectError(f"target folder does not exist: {directory}")
        if not directory.is_dir():
            raise ProjectError(f"target is not a folder: {directory}")
        files = _find_compose_files(directory, compose_file, compose_files)

    return Project(
        directory=directory,
        compose_file=files[0],
        project_name=_validate_project_name(project_name),
        env_file=_resolve_env_file(directory, env_file),
        compose_files=files,
    )


def _absolute(path: Path) -> Path:
    try:
        return path.resolve()
    except OSError as exc:  # pragma: no cover - unusual filesystem errors
        raise ProjectError(f"cannot resolve {path}: {exc}") from exc


def _find_compose_file(directory: Path, explicit: Optional[PathLike]) -> Path:
    if explicit is not None:
        candidate = _within(directory, explicit)
        if not candidate.is_file():
            raise ProjectError(f"compose file not found: {candidate}")
        return candidate
    return _find_default_compose_file(directory)


def _find_default_compose_file(directory: Path) -> Path:
    for name in COMPOSE_FILENAMES:
        candidate = directory / name
        if candidate.is_file():
            return candidate
    return _missing_compose_file(directory)


def _find_compose_files(
    directory: Path,
    compose_file: Optional[PathLike],
    compose_files: Optional[Sequence[PathLike]],
) -> tuple[Path, ...]:
    if compose_files is not None:
        return _resolve_compose_files(directory, compose_files)
    if compose_file is not None:
        return _resolve_compose_files(directory, [compose_file])

    configured = os.environ.get("COMPOSE_FILE")
    if configured:
        return _resolve_compose_files(
            directory,
            [
                item
                for item in configured.split(os.pathsep)
                if item.strip()
            ],
        )

    main = _find_default_compose_file(directory)
    for name in (
        "compose.override.yaml",
        "compose.override.yml",
        "docker-compose.override.yaml",
        "docker-compose.override.yml",
    ):
        candidate = directory / name
        if candidate.is_file():
            return (main, candidate)
    return (main,)


def _resolve_compose_files(
    directory: Path, values: Sequence[PathLike]
) -> tuple[Path, ...]:
    if not values:
        raise ProjectError("--file needs at least one compose file")
    files = []
    for value in values:
        if os.fspath(value) == "-":
            raise ProjectError(
                "compose files from stdin are not supported"
            )
        candidate = _within(directory, value)
        if not candidate.is_file():
            raise ProjectError(f"compose file not found: {candidate}")
        files.append(candidate)
    return tuple(files)


def _missing_compose_file(directory: Path) -> Path:
    looked_for = ", ".join(COMPOSE_FILENAMES)
    raise ProjectError(
        f"no compose file found in {directory} (looked for: {looked_for}); "
        "pass --file to point at a different one"
    )


def _resolve_env_file(directory: Path, env_file: Optional[PathLike]) -> Optional[Path]:
    if env_file is None:
        return None
    candidate = _within(directory, env_file)
    if not candidate.is_file():
        raise ProjectError(f"env file not found: {candidate}")
    return candidate


def _within(directory: Path, path: PathLike) -> Path:
    """Resolve ``path``, treating relative paths as relative to ``directory``."""

    candidate = Path(path).expanduser()
    if not candidate.is_absolute():
        candidate = directory / candidate
    return _absolute(candidate)


def _validate_project_name(name: Optional[str]) -> Optional[str]:
    if name is None:
        return None
    if not PROJECT_NAME_PATTERN.match(name):
        raise ProjectError(
            f"invalid project name {name!r}: use lowercase letters, digits, "
            "'-' and '_', starting with a letter or digit"
        )
    return name


def normalize_project_name(name: str) -> str:
    """Apply compose's default project-name normalization to ``name``."""

    normalized = re.sub(r"[^-_a-z0-9]", "", name.lower())
    return normalized or "default"


def expand_includes(project: Project) -> Project:
    """Resolve top-level ``include:`` entries into extra compose files.

    udocker-compose has no native ``include`` support, but it does merge
    multiple ``-f`` files. Each base file is preceded by its includes,
    dependencies first, so the including file wins on conflicts.
    """

    if project.expanded:
        return project

    expanded: list[Path] = []
    included: list[Path] = []
    for compose_file in project.compose_files:
        includes = _collect_includes(compose_file, (), set())
        expanded.extend(includes)
        included.extend(includes)
        expanded.append(compose_file)
    return replace(
        project,
        compose_files=tuple(expanded),
        included_files=tuple(included),
        expanded=True,
    )


def merge_compose_documents(
    base: Mapping[str, Any], override: Mapping[str, Any]
) -> dict[str, Any]:
    """Deep-merge two compose documents; ``override`` wins on conflicts."""

    return merge_documents(base, override)


def load_compose_document(project: Project) -> dict[str, Any]:
    """Load, interpolate and merge the project's compose files and includes."""

    project = expand_includes(project)
    try:
        document, _ = load_compose_files(
            project.compose_files,
            project.directory,
            env_files=(project.env_file,) if project.env_file else (),
        )
    except ComposeModelError as exc:
        raise ProjectError(str(exc)) from exc
    return document


def _collect_includes(
    compose_file: Path,
    stack: tuple[Path, ...],
    seen: set[Path],
) -> tuple[Path, ...]:
    document = _load_compose_yaml(compose_file)
    entries = document.get("include")
    if entries is None:
        return ()
    if not isinstance(entries, list):
        entries = [entries]

    included: list[Path] = []
    for entry in entries:
        for path in _include_paths(entry, compose_file):
            if path in stack:
                chain = " -> ".join(str(item) for item in (*stack, path))
                raise ProjectError(f"compose include cycle: {chain}")
            if path in seen:
                continue
            seen.add(path)
            included.extend(
                _collect_includes(path, (*stack, compose_file), seen)
            )
            included.append(path)
    return tuple(included)


def _include_paths(entry: Any, compose_file: Path) -> list[Path]:
    if isinstance(entry, str):
        raw: Any = entry
    elif isinstance(entry, dict):
        unknown = sorted(set(entry) - {"path"})
        if unknown:
            raise ProjectError(
                f"{compose_file}: include option(s) {', '.join(unknown)} are "
                "not supported by compose-overlay; use only 'path'"
            )
        raw = entry.get("path")
    else:
        raise ProjectError(
            f"{compose_file}: include entries must be a path or a mapping "
            "with a 'path' key"
        )

    values = [raw] if isinstance(raw, str) else raw
    if not isinstance(values, list):
        raise ProjectError(
            f"{compose_file}: include 'path' must be a string or a list of "
            "strings"
        )

    paths: list[Path] = []
    for value in values:
        if not isinstance(value, str) or not value.strip():
            raise ProjectError(
                f"{compose_file}: include paths must be non-empty strings"
            )
        if "$" in value:
            raise ProjectError(
                f"{compose_file}: include path {value!r} uses interpolation, "
                "which compose-overlay does not expand; use a literal path"
            )
        candidate = Path(value.strip()).expanduser()
        if not candidate.is_absolute():
            candidate = compose_file.parent / candidate
        paths.extend(_resolve_include_path(candidate, compose_file))
    return paths


def _resolve_include_path(candidate: Path, compose_file: Path) -> list[Path]:
    try:
        resolved = candidate.resolve()
    except OSError as exc:  # pragma: no cover - unusual filesystem errors
        raise ProjectError(
            f"cannot resolve included compose file {candidate}: {exc}"
        ) from exc

    if resolved.is_dir():
        try:
            return [_find_compose_file(resolved, None)]
        except ProjectError as exc:
            raise ProjectError(f"{compose_file}: {exc}") from exc
    if not resolved.is_file():
        raise ProjectError(
            f"{compose_file}: included compose file not found: {resolved}"
        )
    return [resolved]


def _load_compose_yaml(path: Path) -> dict[str, Any]:
    try:
        return load_yaml(path)
    except ComposeModelError as exc:
        raise ProjectError(str(exc)) from exc
