"""Manage file-based secrets and configs for the udocker backend.

udocker-compose reads a file secret/config from the compose ``file:`` path, or
from ``<project>/secrets|configs/<name>`` when no file is given. compose-overlay
registers those paths in ``<data>/secrets.json`` / ``<data>/configs.json`` and,
when the source is missing or external, supplies a managed file from
``<data>/secrets|configs`` through a symlink at the path udocker-compose reads.

The compose file is only read, never rewritten.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Optional

from .project import Project, merge_compose_documents, normalize_project_name

MAPPING_VERSION = 1

DIRS = {"secret": "secrets", "config": "configs"}
MAPS = {"secret": "secrets.json", "config": "configs.json"}


class SecretError(RuntimeError):
    """Raised when file-based secrets/configs cannot be prepared."""


@dataclass
class FileStore:
    """One map file: ``secrets.json`` or ``configs.json``."""

    data_dir: Path
    filename: str
    section: str
    document: dict[str, Any]
    entries: dict[str, Path]
    dirty: bool = False

    @property
    def path(self) -> Path:
        return self.data_dir / self.filename

    @classmethod
    def load(cls, data_dir: Path, filename: str, section: str) -> "FileStore":
        path = data_dir / filename
        if not path.exists():
            return cls(data_dir, filename, section, {}, {})

        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise SecretError(
                f"cannot read {section} map {path}: {exc}; fix the JSON or "
                "restore the file, then run up again"
            ) from exc
        if not isinstance(document, dict):
            raise SecretError(
                f"{section} map {path} must contain a JSON object; fix the file, "
                "then run up again"
            )

        raw = document.get(section, {})
        if not isinstance(raw, dict):
            raise SecretError(
                f"{section} map {path}: '{section}' must be an object; fix the "
                "file, then run up again"
            )

        entries: dict[str, Path] = {}
        for name, value in raw.items():
            if (
                not isinstance(name, str)
                or not isinstance(value, str)
                or not value.strip()
            ):
                raise SecretError(
                    f"{section} map {path}: entry {name!r} must map to a file "
                    "path; use a string path, then run up again"
                )
            entries[name] = _mapping_path(data_dir, value)

        return cls(data_dir, filename, section, document, entries)

    def get(self, name: str) -> Optional[Path]:
        return self.entries.get(name)

    def put(self, name: str, path: Path) -> None:
        if name not in self.entries:
            self.entries[name] = path
            self.dirty = True

    def save(self) -> None:
        if not self.dirty:
            return
        document = dict(self.document)
        document.setdefault("version", MAPPING_VERSION)
        document[self.section] = {
            name: str(path) for name, path in sorted(self.entries.items())
        }
        text = json.dumps(document, indent=2, ensure_ascii=False) + "\n"
        _atomic_write(self.path, text)
        self.dirty = False


@dataclass(frozen=True)
class SecretPlan:
    data_dir: Path
    mappings: Mapping[str, Path] = field(default_factory=dict)
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class _Target:
    kind: str
    key: str
    map_key: str
    source: Path
    managed: Path
    mode: Optional[int]


def prepare_secret_files(
    project: Project,
    data_dir: Path,
    *,
    write: bool = True,
) -> SecretPlan:
    """Prepare file-based secrets and configs for ``project``.

    With ``write=False`` nothing is created, moved, chmodded or saved; the plan
    is only computed. This is what ``--dry-run`` uses.
    """

    document = _load_compose(project)
    services = document.get("services")
    if not isinstance(services, dict) or not services:
        return SecretPlan(data_dir)

    top: dict[str, dict[str, Any]] = {}
    for kind, key in (("secret", "secrets"), ("config", "configs")):
        value = document.get(key)
        if value is None:
            value = {}
        if not isinstance(value, dict):
            raise SecretError(
                f"{project.compose_file}: top-level '{key}' must be a mapping; "
                "fix the compose file, then run up again"
            )
        top[kind] = value

    warnings: list[str] = []
    refs = _collect_references(services, warnings)
    if not refs:
        return SecretPlan(data_dir, {}, tuple(warnings))

    project_key = project.project_name or normalize_project_name(
        project.directory.name
    )
    stores = {
        "secret": FileStore.load(data_dir, MAPS["secret"], "secrets"),
        "config": FileStore.load(data_dir, MAPS["config"], "configs"),
    }

    mappings: dict[str, Path] = {}
    targets: list[_Target] = []

    for (kind, key), info in refs.items():
        definition = top[kind].get(key, {})
        if not isinstance(definition, dict):
            warnings.append(
                f"{kind} {key!r}: definition is not a mapping; treating it as "
                "an external file"
            )
            definition = {}

        if (
            kind == "secret"
            and "environment" in definition
            and "file" not in definition
        ):
            continue

        if "$" in key:
            warnings.append(
                f"{kind} {key!r}: interpolation is not supported by "
                "compose-overlay; leaving it to udocker"
            )
            continue

        _validate_key(key, project.compose_file, kind)

        source = _file_source(definition, kind, key, project, warnings)
        if source is None:
            continue

        if not source.exists() and not source.is_relative_to(project.directory):
            raise SecretError(
                f"{kind} {key!r}: source {source} is outside the project and "
                "does not exist; create it before running compose-overlay, then run "
                "up again"
            )

        map_key = _map_key(project_key, key, definition, kind, warnings)
        store = stores[kind]
        default = (
            data_dir
            / DIRS[kind]
            / _safe_name(project_key)
            / _safe_name(key)
        )

        managed = store.get(map_key)
        if managed is None:
            if source.exists() and source.is_symlink():
                warnings.append(
                    f"{kind} {key!r}: source {source} is a symlink; "
                    "leaving it unmanaged"
                )
                continue
            if source.exists() and source.is_file():
                managed = source
                store.put(map_key, source)
            elif default.exists() and default.is_file():
                managed = default
                store.put(map_key, default)
            else:
                raise SecretError(
                    f"{kind} {key!r} has no file; put one at {default} or add "
                    f"\"{map_key}\": \"/path/to/file\" to {store.path}, then "
                    "run up again"
                )

        managed = managed.resolve()
        if not managed.is_file():
            raise SecretError(
                f"{kind} {key!r} maps to {managed}, which is not an existing "
                f"file; create it or change the entry in {store.path}, then run "
                "up again"
            )

        if source.is_symlink() and not source.exists():
            raise SecretError(
                f"{kind} {key!r}: source {source} is a broken symlink; remove "
                f"it or point it at {managed}, then run up again"
            )
        if source.exists():
            if not source.is_file():
                raise SecretError(
                    f"{kind} {key!r}: source {source} is not a file; replace it "
                    "with a file, then run up again"
                )
            if source.resolve() != managed:
                raise SecretError(
                    f"{kind} {key!r} exists at both {source} and {managed}; "
                    "move or remove one of them, then run up again"
                )

        if info["uid"] or info["gid"]:
            warnings.append(
                f"{kind} {key!r}: uid/gid are not supported by udocker; the "
                "file keeps its host ownership"
            )
        mode = _resolve_mode(
            kind,
            key,
            tuple(info["modes"]),
            source,
            managed,
            project,
            data_dir,
            warnings,
        )

        mappings[f"{kind} {map_key}"] = managed
        targets.append(_Target(kind, key, map_key, source, managed, mode))

    if write:
        for store in stores.values():
            store.save()
        for target in targets:
            _prepare_target(target)

    return SecretPlan(data_dir, mappings, tuple(warnings))


def _prepare_target(target: _Target) -> None:
    if not target.source.exists():
        _ensure_dir(target.source.parent)
        _symlink_file(target.managed, target.source, target)
    if target.mode is not None:
        _chmod(target.managed, target.mode, target)


def _resolve_mode(
    kind: str,
    key: str,
    modes: tuple[Any, ...],
    source: Path,
    managed: Path,
    project: Project,
    data_dir: Path,
    warnings: list[str],
) -> Optional[int]:
    parsed: list[int] = []
    for raw in modes:
        mode = _parse_mode(raw)
        if mode is None:
            warnings.append(f"{kind} {key!r}: invalid mode {raw!r}; ignoring it")
            continue
        parsed.append(mode)

    if parsed:
        explicit = True
        distinct = sorted(set(parsed))
        if len(distinct) > 1:
            warnings.append(
                f"{kind} {key!r}: multiple modes are used; applying "
                f"{distinct[0]:04o}"
            )
        mode = distinct[0]
    elif managed != source:
        explicit = False
        mode = 0o444
    else:
        return None

    inside_project = managed.is_relative_to(project.directory)
    inside_data = managed.is_relative_to(data_dir)
    if not inside_project and not inside_data:
        if explicit:
            warnings.append(
                f"{kind} {key!r}: mode {mode:04o} was not applied to {managed}; "
                "the file is outside the project and data folder"
            )
        return None
    return mode


def _collect_references(
    services: dict[str, Any], warnings: list[str]
) -> dict[tuple[str, str], dict[str, Any]]:
    refs: dict[tuple[str, str], dict[str, Any]] = {}
    for service_name, service in services.items():
        if not isinstance(service, dict):
            continue
        for kind, section in (("secret", "secrets"), ("config", "configs")):
            items = service.get(section)
            if items is None:
                continue
            if not isinstance(items, list):
                warnings.append(
                    f"service {service_name!r}: {section} must be a list; "
                    "skipping it"
                )
                continue
            for item in items:
                if isinstance(item, str):
                    key, mode, uid, gid = item, None, None, None
                elif isinstance(item, dict):
                    key = item.get("source", item.get("name"))
                    mode = item.get("mode")
                    uid = item.get("uid")
                    gid = item.get("gid")
                else:
                    warnings.append(
                        f"service {service_name!r}: invalid {section} entry; "
                        "skipping it"
                    )
                    continue
                if not isinstance(key, str) or not key:
                    warnings.append(
                        f"service {service_name!r}: {section} entry has no "
                        "source name; skipping it"
                    )
                    continue
                info = refs.setdefault(
                    (kind, key), {"modes": [], "uid": False, "gid": False}
                )
                if mode is not None:
                    info["modes"].append(mode)
                if uid is not None:
                    info["uid"] = True
                if gid is not None:
                    info["gid"] = True
    return refs


def _file_source(
    definition: Any,
    kind: str,
    key: str,
    project: Project,
    warnings: list[str],
) -> Optional[Path]:
    if isinstance(definition, dict):
        file_value = definition.get("file")
        if isinstance(file_value, str) and file_value.strip():
            if "$" in file_value:
                warnings.append(
                    f"{kind} {key!r}: file path uses interpolation; "
                    "leaving it to udocker"
                )
                return None
            path = Path(file_value.strip()).expanduser()
            if not path.is_absolute():
                path = project.directory / path
            return path.resolve()
    return (project.directory / DIRS[kind] / key).resolve()


def _map_key(
    project_key: str,
    key: str,
    definition: Any,
    kind: str,
    warnings: list[str],
) -> str:
    if isinstance(definition, dict):
        name = definition.get("name")
        if isinstance(name, str) and name.strip():
            if "$" not in name:
                return name.strip()
            warnings.append(
                f"{kind} {key!r}: name {name!r} uses interpolation; "
                f"using {project_key}_{key} as its mapping key"
            )
    return f"{project_key}_{key}"


def _validate_key(key: str, compose_file: Path, kind: str) -> None:
    invalid = (
        not key
        or key in {".", ".."}
        or os.sep in key
        or (os.altsep is not None and os.altsep in key)
        or "\0" in key
    )
    if invalid:
        raise SecretError(
            f"{compose_file}: invalid {kind} name {key!r}; use a name without "
            "path separators or '..', then run up again"
        )


def _parse_mode(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if 0 <= value <= 0o777 else None
    if isinstance(value, str):
        text = value.strip().lower()
        if text.startswith("0o"):
            text = text[2:]
        try:
            mode = int(text, 8)
        except ValueError:
            return None
        return mode if 0 <= mode <= 0o777 else None
    return None


def _mapping_path(data_dir: Path, value: str) -> Path:
    path = Path(value.strip()).expanduser()
    if not path.is_absolute():
        path = data_dir / path
    return path.resolve()


def _load_compose(project: Project) -> dict[str, Any]:
    document: dict[str, Any] = {}
    for path in (*project.included_files, project.compose_file):
        document = merge_compose_documents(document, _load_compose_file(path))
    return document


def _load_compose_file(path: Path) -> dict[str, Any]:
    yaml = _yaml()
    try:
        with path.open("r", encoding="utf-8") as handle:
            document = yaml.safe_load(handle)
    except OSError as exc:
        raise SecretError(
            f"cannot read {path}: {exc}; check that the file is readable, "
            "then run up again"
        ) from exc
    except yaml.YAMLError as exc:
        raise SecretError(
            f"cannot parse {path}: {exc}; fix the compose YAML, then run up again"
        ) from exc
    if document is None:
        return {}
    if not isinstance(document, dict):
        raise SecretError(
            f"{path} does not contain a compose mapping; make sure it is a "
            "compose YAML file, then run up again"
        )
    return document


def _yaml():
    try:
        import yaml
    except ImportError as exc:  # pragma: no cover - declared dependency
        raise SecretError(
            "PyYAML is required for udocker secret/config handling; install it "
            "with: pip install pyyaml"
        ) from exc
    return yaml


def _ensure_dir(path: Path) -> None:
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise SecretError(
            f"compose-overlay could not create {path}: {exc}; check permissions, "
            "then run up again"
        ) from exc
    if not path.is_dir():
        raise SecretError(
            f"compose-overlay expected a directory at {path}, but a file is there; "
            "remove or rename it, then run up again"
        )


def _symlink_file(managed: Path, source: Path, target: _Target) -> None:
    if source.exists() or source.is_symlink():
        raise SecretError(
            f"compose-overlay could not prepare {target.kind} {target.key!r}: "
            f"{source} already exists; remove or rename it, then run up again"
        )
    try:
        source.symlink_to(managed)
    except OSError as exc:
        raise SecretError(
            f"compose-overlay could not link {target.kind} {target.key!r} to "
            f"{managed}: {exc}; check permissions and symlink support, then "
            "run up again"
        ) from exc


def _chmod(path: Path, mode: int, target: _Target) -> None:
    try:
        os.chmod(path, mode)
    except OSError as exc:
        raise SecretError(
            f"compose-overlay could not set mode {mode:04o} on {path} for "
            f"{target.kind} {target.key!r}: {exc}; check permissions, then run "
            "up again"
        ) from exc


def _atomic_write(path: Path, text: str) -> None:
    _ensure_dir(path.parent)
    temporary: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            delete=False,
        ) as handle:
            temporary = Path(handle.name)
            handle.write(text)
        os.replace(temporary, path)
        temporary = None
    except OSError as exc:
        raise SecretError(
            f"compose-overlay could not write {path}: {exc}; check permissions, "
            "then run up again"
        ) from exc
    finally:
        if temporary is not None:
            try:
                temporary.unlink()
            except OSError:
                pass


def _safe_name(name: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._")
    if safe != name:
        digest = hashlib.sha1(name.encode("utf-8")).hexdigest()[:8]
        safe = f"{safe or 'file'}-{digest}"
    return safe or "file"
