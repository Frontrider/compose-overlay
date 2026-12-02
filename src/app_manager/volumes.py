"""Point udocker-compose named volumes at compose-overlay's data folder.

udocker-compose stores named volumes in ``<project>/.udocker-compose/volumes``.
For the udocker backend, compose-overlay replaces that directory with a symlink to
``<data>/volumes/<project>`` and records every named volume in
``<data>/volumes.json``.

The compose file is only read: it is never rewritten, and no second compose file
is produced.  The original file remains the single source of truth.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Optional

from .project import Project, merge_compose_documents, normalize_project_name

#: Must match udocker-compose's StateManager layout.
STATE_DIR = ".udocker-compose"
VOLUMES_DIR = "volumes"

MAPPING_FILENAME = "volumes.json"
MAPPING_VERSION = 1


class VolumeError(RuntimeError):
    """Raised when udocker named volumes cannot be prepared."""


@dataclass
class VolumeStore:
    """The ``volumes.json`` document plus its parsed name -> path map."""

    data_dir: Path
    document: dict[str, Any]
    volumes: dict[str, Path]
    dirty: bool = False

    @property
    def path(self) -> Path:
        return self.data_dir / MAPPING_FILENAME

    @classmethod
    def load(cls, data_dir: Path) -> "VolumeStore":
        path = data_dir / MAPPING_FILENAME
        if not path.exists():
            return cls(data_dir, {}, {})

        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise VolumeError(
                f"cannot read volume map {path}: {exc}; fix the JSON or restore "
                "the file, then run up again"
            ) from exc
        if not isinstance(document, dict):
            raise VolumeError(
                f"volume map {path} must contain a JSON object; fix the file, "
                "then run up again"
            )

        raw_volumes = document.get("volumes", {})
        if not isinstance(raw_volumes, dict):
            raise VolumeError(
                f"volume map {path}: 'volumes' must be an object; fix the file, "
                "then run up again"
            )

        volumes: dict[str, Path] = {}
        for name, value in raw_volumes.items():
            if (
                not isinstance(name, str)
                or not isinstance(value, str)
                or not value.strip()
            ):
                raise VolumeError(
                    f"volume map {path}: entry {name!r} must map to a directory "
                    "path; use a string path, then run up again"
                )
            volumes[name] = _mapping_path(data_dir, value)

        return cls(data_dir, document, volumes)

    def get(self, name: str) -> Optional[Path]:
        return self.volumes.get(name)

    def put(self, name: str, path: Path) -> None:
        if name not in self.volumes:
            self.volumes[name] = path
            self.dirty = True

    def set(self, name: str, path: Path) -> None:
        if self.volumes.get(name) != path:
            self.volumes[name] = path
            self.dirty = True

    def save(self) -> None:
        if not self.dirty:
            return

        document = dict(self.document)
        document.setdefault("version", MAPPING_VERSION)
        document["volumes"] = {
            name: str(path) for name, path in sorted(self.volumes.items())
        }
        text = json.dumps(document, indent=2, ensure_ascii=False) + "\n"
        _atomic_write(self.path, text)
        self.dirty = False


@dataclass(frozen=True)
class VolumePlan:
    """What compose-overlay did (or would do) with one project's named volumes."""

    data_dir: Path
    mappings: Mapping[str, Path] = field(default_factory=dict)
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class _Slot:
    """One volume's prepared state (for messages and linking)."""

    name: str
    path: Path
    target: Path
    kind: str


def prepare_volume_links(
    project: Project,
    data_dir: Path,
    *,
    write: bool = True,
) -> VolumePlan:
    """Prepare udocker's volume directory for ``project``.

    With ``write=False`` the plan is only computed: no directories, symlinks or
    mapping files are created.  This is what ``--dry-run`` uses.
    """

    document = _load_compose(project)
    declared = document.get("volumes")
    if declared is None:
        return VolumePlan(data_dir)
    if not isinstance(declared, dict):
        raise VolumeError(
            f"{project.compose_file}: top-level 'volumes' must be a mapping; "
            "fix the compose file, then run up again"
        )
    if not declared:
        return VolumePlan(data_dir)

    project_key = project.project_name or normalize_project_name(
        project.directory.name
    )
    managed_root = (data_dir / VOLUMES_DIR).resolve()
    project_root = (managed_root / _safe_component(project_key)).resolve()
    link_dir = project.directory / STATE_DIR / VOLUMES_DIR

    if project_root == link_dir or link_dir in project_root.parents:
        raise VolumeError(
            f"the data folder {data_dir} is inside the project's udocker state "
            "folder; choose another --data folder or APP_MANAGER_DATA"
        )

    store = VolumeStore.load(data_dir)
    warnings: list[str] = []
    mappings: dict[str, Path] = {}
    slots: list[_Slot] = []

    for key, config in declared.items():
        if not isinstance(key, str):
            raise VolumeError(
                f"volume names must be strings in {project.compose_file}; "
                "quote the name, then run up again"
            )
        if "$" in key:
            warnings.append(
                f"volume {key!r}: interpolation is not supported by compose-overlay; "
                f"use a literal volume name in {project.compose_file} "
                "(it is currently left to udocker)"
            )
            continue

        _validate_volume_key(key, project.compose_file)
        slot = project_root / key

        external = _external_name(key, config, project.compose_file)
        if external is not None:
            path = store.get(external)
            if path is None:
                raise VolumeError(
                    f"external volume {external!r} has no entry in the volume map "
                    f"at {store.path}; create or edit that file and add "
                    f"\"{external}\": \"/path/to/existing/directory\" inside its "
                    '"volumes" object, then run up again'
                )
            if not path.is_dir():
                raise VolumeError(
                    f"external volume {external!r} maps to {path}, which is not an "
                    "existing directory; create that directory or change the entry "
                    "in the volume map, then run up again"
                )
            if path.is_relative_to(managed_root):
                raise VolumeError(
                    f"external volume {external!r} must map outside compose-overlay's "
                    f"managed volume folder ({managed_root}); choose another "
                    "directory in the volume map, then run up again"
                )
            mappings[external] = path
            slots.append(_Slot(external, slot, path, "external"))
            continue

        tmpfs = _is_local_tmpfs(config)
        bind_path = None if tmpfs else _local_bind_path(config, project)
        tmpfs_default = (
            (
                _tmpfs_root()
                / _safe_component(project_key)
                / _safe_component(key)
            ).resolve()
            if tmpfs
            else None
        )

        if tmpfs:
            pass
        elif bind_path is None:
            driver_warning = _driver_warning(key, config)
            if driver_warning:
                warnings.append(driver_warning)
        elif _bind_read_only(config):
            warnings.append(
                f"volume {key!r}: read-only is not supported for local bind "
                "volumes by udocker; the directory will be writable"
            )

        map_key = _mapping_key(project_key, key, config, warnings)
        path = store.get(map_key)
        if path is None:
            if bind_path is not None:
                path = bind_path
            elif tmpfs_default is not None:
                path = tmpfs_default
            else:
                path = slot
            store.put(map_key, path)
        elif bind_path is not None and path != bind_path:
            warnings.append(
                f"volume {map_key!r}: using the mapped directory {path}; "
                f"the compose driver path {bind_path} is ignored"
            )
        if tmpfs and path == tmpfs_default:
            warnings.append(
                f"volume {map_key!r}: tmpfs is emulated with {path}; "
                "size limits and mount options are not enforced"
            )
        kind = "default" if path == slot else "local"

        mappings[map_key] = path
        slots.append(_Slot(map_key, slot, path, kind))

    if not slots:
        return VolumePlan(data_dir, {}, tuple(warnings))

    if write:
        ensure_dir(project_root.parent)
        _ensure_volume_root(link_dir, project_root, warnings)
        for prepared in slots:
            if prepared.kind == "default":
                _ensure_default_slot(prepared, warnings)
            elif prepared.kind == "external":
                _ensure_external_slot(prepared, warnings)
            else:
                _ensure_override_slot(prepared, warnings)
        store.save()

    return VolumePlan(data_dir, mappings, tuple(warnings))


def cleanup_tmpfs_volumes(project: Project, data_dir: Path) -> tuple[str, ...]:
    """Delete tmpfs data and unlink its volume slot after a successful down."""

    document = _load_compose(project)
    declared = document.get("volumes")
    if not isinstance(declared, dict) or not declared:
        return ()

    project_key = project.project_name or normalize_project_name(
        project.directory.name
    )
    project_root = (data_dir / VOLUMES_DIR / _safe_component(project_key)).resolve()
    tmpfs_root = _tmpfs_root()
    store = VolumeStore.load(data_dir)
    warnings: list[str] = []
    removed = False

    for key, config in declared.items():
        if not isinstance(key, str) or "$" in key:
            continue
        if not _is_local_tmpfs(config):
            continue
        try:
            _validate_volume_key(key, project.compose_file)
        except VolumeError:
            continue

        map_key = _mapping_key(project_key, key, config, warnings)
        path = store.get(map_key)
        if path is None:
            path = (
                tmpfs_root
                / _safe_component(project_key)
                / _safe_component(key)
            ).resolve()

        slot = project_root / key
        if slot.is_symlink():
            try:
                slot.unlink()
            except OSError as exc:
                warnings.append(
                    f"could not unlink tmpfs volume link {slot}: {exc}"
                )

        if path.is_relative_to(tmpfs_root) and path != tmpfs_root:
            if path.is_dir():
                try:
                    shutil.rmtree(path)
                    removed = True
                except OSError as exc:
                    _orphan_tmpfs_path(store, map_key, path, exc, warnings)
            elif path.exists():
                try:
                    path.unlink()
                    removed = True
                except OSError as exc:
                    _orphan_tmpfs_path(store, map_key, path, exc, warnings)
        elif path.exists():
            warnings.append(
                f"tmpfs data at {path} was not deleted because it is outside "
                f"{tmpfs_root}"
            )

    if store.dirty:
        try:
            store.save()
        except VolumeError as exc:
            warnings.append(
                f"could not update the volume map after resetting tmpfs: {exc}"
            )

    if removed:
        project_temp = tmpfs_root / _safe_component(project_key)
        try:
            project_temp.rmdir()
        except OSError:
            pass

    return tuple(warnings)


def _orphan_tmpfs_path(
    store: VolumeStore,
    map_key: str,
    path: Path,
    error: OSError,
    warnings: list[str],
) -> None:
    orphan = path.with_name(f".{path.name}.stale-{uuid.uuid4().hex[:8]}")
    if _rename_temp_path(path, orphan):
        warnings.append(
            f"could not delete tmpfs data at {path} ({error}); moved it to "
            f"{orphan} and left it for the OS"
        )
        return

    fresh = path.with_name(f"{path.name}-{uuid.uuid4().hex[:8]}")
    store.set(map_key, fresh)
    warnings.append(
        f"could not clean tmpfs data at {path} ({error}); the volume link was "
        f"removed and the next start will use {fresh}; the old directory is "
        "left for the OS"
    )


def _rename_temp_path(path: Path, target: Path) -> bool:
    try:
        path.rename(target)
    except OSError:
        return False
    return True


# ---------------------------------------------------------------------------
# Mapping file helpers
# ---------------------------------------------------------------------------


def _mapping_path(data_dir: Path, value: str) -> Path:
    path = Path(value.strip()).expanduser()
    if not path.is_absolute():
        path = data_dir / path
    return path.resolve()


def _atomic_write(path: Path, text: str) -> None:
    ensure_dir(path.parent)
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
        raise VolumeError(
            f"compose-overlay could not write {path}: {exc}; check permissions, "
            "then run up again"
        ) from exc
    finally:
        if temporary is not None:
            try:
                temporary.unlink()
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Compose parsing
# ---------------------------------------------------------------------------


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
        raise VolumeError(
            f"cannot read {path}: {exc}; check that the file is readable, "
            "then run up again"
        ) from exc
    except yaml.YAMLError as exc:
        raise VolumeError(
            f"cannot parse {path}: {exc}; fix the compose YAML, then run up again"
        ) from exc

    if document is None:
        return {}
    if not isinstance(document, dict):
        raise VolumeError(
            f"{path} does not contain a compose mapping; make sure it is a "
            "compose YAML file, then run up again"
        )
    return document


def _yaml():
    try:
        import yaml
    except ImportError as exc:  # pragma: no cover - declared dependency
        raise VolumeError(
            "PyYAML is required for udocker named-volume handling; install it "
            "with: pip install pyyaml"
        ) from exc
    return yaml


def _mapping_key(
    project_key: str, key: str, config: Any, warnings: list[str]
) -> str:
    if isinstance(config, dict):
        explicit = config.get("name")
        if isinstance(explicit, str) and explicit.strip():
            name = explicit.strip()
            if "$" not in name:
                return name
            warnings.append(
                f"volume {key!r}: name {name!r} uses interpolation; "
                f"using {project_key}_{key} as its mapping key. Set a literal "
                "name to control the mapping"
            )
    return f"{project_key}_{key}"


def _external_name(key: str, config: Any, compose_file: Path) -> Optional[str]:
    """Return the actual external volume name, or None for normal volumes."""

    if not isinstance(config, dict) or not config.get("external"):
        return None

    explicit = config.get("name")
    if isinstance(explicit, str) and explicit.strip():
        if "$" in explicit:
            raise VolumeError(
                f"{compose_file}: external volume {key!r} name {explicit!r} uses "
                "interpolation; use a literal name in the compose file, then run "
                "up again"
            )
        return explicit.strip()

    external = config.get("external")
    if isinstance(external, dict):
        legacy = external.get("name")
        if isinstance(legacy, str) and legacy.strip():
            if "$" in legacy:
                raise VolumeError(
                    f"{compose_file}: external volume {key!r} name {legacy!r} uses "
                    "interpolation; use a literal name in the compose file, then "
                    "run up again"
                )
            return legacy.strip()

    return key


def _driver_warning(key: str, config: Any) -> Optional[str]:
    if config is None:
        return None
    if not isinstance(config, dict):
        return (
            f"volume {key!r}: definition is not a mapping; treating it as a "
            "local volume. Fix the volume definition if that is not intended"
        )
    driver = config.get("driver")
    if driver and str(driver) != "local":
        return (
            f"volume {key!r}: driver {driver!r} is not supported by udocker; "
            "storing it as a local directory. Use a mapping entry to choose the "
            "directory"
        )
    if config.get("driver_opts"):
        return (
            f"volume {key!r}: driver options are not supported; storing it as a "
            "local directory. Use a mapping entry to choose the directory"
        )
    return None


def _bind_flags(options: dict[str, Any]) -> set[str]:
    raw = options.get("o")
    if not isinstance(raw, str):
        return set()
    return {part.strip().lower() for part in raw.split(",") if part.strip()}


def _tmpfs_root() -> Path:
    return (Path(tempfile.gettempdir()) / "compose-overlay").resolve()


def _is_local_tmpfs(config: Any) -> bool:
    if not isinstance(config, dict) or config.get("external"):
        return False
    driver = config.get("driver")
    if driver and str(driver) != "local":
        return False
    options = config.get("driver_opts")
    if not isinstance(options, dict):
        return False
    if str(options.get("type", "")).lower() != "tmpfs":
        return False
    device = options.get("device")
    if device is not None and str(device).strip().lower() not in {"", "tmpfs"}:
        return False
    return True


def _local_bind_path(config: Any, project: Project) -> Optional[Path]:
    """Return the host directory from a local-driver bind volume definition."""

    if not isinstance(config, dict) or config.get("external"):
        return None
    driver = config.get("driver")
    if driver and str(driver) != "local":
        return None
    options = config.get("driver_opts")
    if not isinstance(options, dict):
        return None
    volume_type = options.get("type")
    if volume_type is not None and str(volume_type).lower() not in {"none", "bind"}:
        return None
    if not _bind_flags(options) & {"bind", "rbind"}:
        return None
    device = options.get("device")
    if not isinstance(device, str) or not device.strip():
        return None
    path = Path(device.strip()).expanduser()
    if not path.is_absolute():
        path = project.directory / path
    return path.resolve()


def _bind_read_only(config: Any) -> bool:
    if not isinstance(config, dict):
        return False
    options = config.get("driver_opts")
    if not isinstance(options, dict):
        return False
    return "ro" in _bind_flags(options)


def _validate_volume_key(key: str, compose_file: Path) -> None:
    invalid = (
        not key
        or key in {".", ".."}
        or os.sep in key
        or (os.altsep is not None and os.altsep in key)
        or "\0" in key
    )
    if invalid:
        raise VolumeError(
            f"{compose_file}: invalid volume name {key!r}; use a name without "
            "path separators or '..', then run up again"
        )


def _safe_component(name: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._")
    if safe != name:
        digest = hashlib.sha1(name.encode("utf-8")).hexdigest()[:8]
        safe = f"{safe or 'volume'}-{digest}"
    return safe or "volume"


# ---------------------------------------------------------------------------
# Symlink and migration helpers
# ---------------------------------------------------------------------------


def ensure_dir(path: Path) -> None:
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise VolumeError(
            f"compose-overlay could not create {path}: {exc}; check permissions, "
            "then run up again"
        ) from exc
    if not path.is_dir():
        raise VolumeError(
            f"compose-overlay expected a directory at {path}, but a file is there; "
            "remove or rename it, then run up again"
        )


def _link_target(link: Path) -> Path:
    target = Path(os.readlink(link))
    if not target.is_absolute():
        target = link.parent / target
    return target.resolve()


def _is_empty_dir(path: Path) -> bool:
    try:
        next(path.iterdir())
    except StopIteration:
        return True
    return False


def _move(source: Path, destination: Path) -> None:
    if destination.exists():
        raise VolumeError(
            f"compose-overlay could not move {source}: {destination} already exists; "
            "move or remove one of them, then run up again"
        )
    ensure_dir(destination.parent)
    try:
        shutil.move(str(source), str(destination))
    except OSError as exc:
        raise VolumeError(
            f"compose-overlay could not move {source} to {destination}: {exc}; "
            "check permissions and free space, then run up again"
        ) from exc


def _merge_into(source: Path, destination: Path, warnings: list[str]) -> None:
    ensure_dir(destination)
    for child in list(source.iterdir()):
        target = destination / child.name
        if not target.exists():
            _move(child, target)
            warnings.append(f"moved existing volume data into {target}")
            continue
        if child.is_dir() and target.is_dir():
            if _is_empty_dir(child):
                child.rmdir()
                continue
            if _is_empty_dir(target):
                target.rmdir()
                _move(child, target)
                warnings.append(f"moved existing volume data into {target}")
                continue
        raise VolumeError(
            f"compose-overlay found volume data in both {source} and {destination}; "
            "move or remove one set, then run up again"
        )
    try:
        source.rmdir()
    except OSError as exc:
        raise VolumeError(
            f"compose-overlay could not remove {source} after moving its contents: "
            f"{exc}; remove it yourself, then run up again"
        ) from exc


def _ensure_volume_root(link: Path, root: Path, warnings: list[str]) -> None:
    """Make ``link`` a symlink to ``root``, migrating the old udocker layout."""

    ensure_dir(link.parent)
    ensure_dir(root.parent)

    if link.is_symlink():
        current = _link_target(link)
        if current == root:
            ensure_dir(root)
            return
        if current.exists():
            warnings.append(
                f"compose-overlay now stores volume data in {root}; data at "
                f"{current} was left in place. Move it if you need it"
            )
        link.unlink()
        ensure_dir(root)
        _symlink(root, link)
        return

    if link.exists():
        if not link.is_dir():
            raise VolumeError(
                f"compose-overlay cannot prepare the udocker volume folder because "
                f"{link} is a file; remove or rename it, then run up again"
            )
        if not root.exists():
            _move(link, root)
            warnings.append(f"moved existing udocker volume data into {root}")
        else:
            _merge_into(link, root, warnings)
    else:
        ensure_dir(root)

    _symlink(root, link)


def _symlink(target: Path, link: Path) -> None:
    if link.exists() or link.is_symlink():
        raise VolumeError(
            f"compose-overlay could not prepare {target}: {link} already exists; "
            "remove or rename it, then run up again"
        )
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError as exc:
        raise VolumeError(
            f"compose-overlay could not link {target} into the project: {exc}; "
            "check permissions and symlink support, then run up again"
        ) from exc


def _ensure_default_slot(prepared: _Slot, warnings: list[str]) -> None:
    slot = prepared.path
    if slot.is_symlink():
        old = _link_target(slot)
        slot.unlink()
        warnings.append(
            f"volume {prepared.name!r} now uses {slot}; data at {old} was left "
            "in place. Move it if you need it"
        )
    elif slot.exists() and not slot.is_dir():
        raise VolumeError(
            f"volume {prepared.name!r} cannot use {slot}: a file exists there; "
            "remove or rename that file, then run up again"
        )
    ensure_dir(slot)


def _ensure_override_slot(prepared: _Slot, warnings: list[str]) -> None:
    slot = prepared.path
    target = prepared.target
    name = prepared.name

    if slot == target:
        _ensure_default_slot(prepared, warnings)
        return
    if slot.is_relative_to(target) or target.is_relative_to(slot):
        raise VolumeError(
            f"volume {name!r} cannot map to {target} because that would create "
            "a recursive link; choose another directory in the volume map, then "
            "run up again"
        )

    if slot.is_symlink():
        if _link_target(slot) == target:
            ensure_dir(target)
            return
        old = _link_target(slot)
        slot.unlink()
        warnings.append(
            f"volume {name!r} now points at {target}; data at {old} was left "
            "in place. Move it if you need it"
        )
    elif slot.exists():
        if not slot.is_dir():
            raise VolumeError(
                f"volume {name!r} cannot use {slot}: a file exists there; "
                "remove or rename that file, then run up again"
            )
        if _is_empty_dir(slot):
            slot.rmdir()
        elif not target.exists():
            ensure_dir(target.parent)
            _move(slot, target)
            warnings.append(f"moved existing data for volume {name!r} to {target}")
        elif target.is_dir() and _is_empty_dir(target):
            target.rmdir()
            _move(slot, target)
            warnings.append(f"moved existing data for volume {name!r} to {target}")
        else:
            raise VolumeError(
                f"volume {name!r} has data in both {slot} and {target}; "
                "move or remove one of them, then run up again"
            )

    ensure_dir(target)
    _symlink(target, slot)


def _ensure_external_slot(prepared: _Slot, warnings: list[str]) -> None:
    """Link an external volume to pre-existing data (never create it)."""

    slot = prepared.path
    target = prepared.target
    name = prepared.name

    if slot.is_symlink():
        if _link_target(slot) == target:
            return
        old = _link_target(slot)
        slot.unlink()
        warnings.append(
            f"external volume {name!r} now points at {target}; data at {old} "
            "was left in place. Move it if you need it"
        )
    elif slot.exists():
        if not slot.is_dir():
            raise VolumeError(
                f"external volume {name!r} cannot use {slot}: a file exists "
                "there; remove or rename that file, then run up again"
            )
        if not _is_empty_dir(slot):
            raise VolumeError(
                f"external volume {name!r}: volume data already exists at "
                f"{slot}; move or remove it, then run up again"
            )
        slot.rmdir()

    _symlink(target, slot)
