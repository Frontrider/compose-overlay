"""Shared Compose YAML loading, interpolation and document merging."""

from __future__ import annotations

import copy
import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Optional, Sequence, Union

PathLike = Union[str, os.PathLike]

_EXTENDS_SEQUENCES = {
    "cap_add",
    "cap_drop",
    "deploy.placement.constraints",
    "deploy.placement.preferences",
    "deploy.resources.reservations.generic_resources",
    "device_cgroup_rules",
    "dns",
    "dns_search",
    "expose",
    "external_links",
    "ports",
    "security_opt",
    "tmpfs",
}
_EXTENDS_LIST_SEQUENCES = {
    "env_file",
    "blkio_config.device_read_bps",
    "blkio_config.device_read_iops",
    "blkio_config.device_write_bps",
    "blkio_config.device_write_iops",
}
_EXTENDS_MAPPING_LIKES = {
    "environment",
    "labels",
    "sysctls",
    "depends_on",
    "networks",
    "build.args",
    "build.labels",
    "build.extra_hosts",
}
_EXTENDS_MAPPINGS = {
    "annotations",
    "build.args",
    "build.labels",
    "build.extra_hosts",
    "deploy.labels",
    "deploy.update_config",
    "deploy.rollback_config",
    "deploy.restart_policy",
    "deploy.resources.limits",
    "environment",
    "healthcheck",
    "labels",
    "sysctls",
    "storage_opt",
}
_EXTENDS_CONTAINERS = {
    "build",
    "deploy",
    "deploy.placement",
    "deploy.resources",
    "deploy.resources.reservations",
    "ulimits",
    "blkio_config",
}
_EXTENDS_KEYED_LISTS = {
    "volumes",
    "devices",
    "configs",
    "secrets",
}


class ComposeModelError(RuntimeError):
    """Raised when a compose document cannot be loaded or resolved."""


class _TaggedValue:
    """A value carrying a Compose merge tag until the merge step consumes it."""

    def __init__(self, tag: str, value: Any):
        self.tag = tag
        self.value = value


def load_environment(
    project_dir: Path,
    extra_files: Optional[Sequence[PathLike]] = None,
) -> dict[str, str]:
    """Load ``.env`` plus optional env files; the process environment wins."""

    env = dict(os.environ)
    env_files = [Path(project_dir) / ".env"]
    for extra in extra_files or ():
        if not extra:
            continue
        path = Path(extra).expanduser()
        if not path.is_absolute():
            path = Path(project_dir) / path
        env_files.append(path.resolve())

    for env_file in env_files:
        if not env_file.exists():
            continue
        try:
            text = env_file.read_text(encoding="utf-8")
        except OSError as exc:
            raise ComposeModelError(
                f"cannot read env file {env_file}: {exc}"
            ) from exc
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            if key and key not in env:
                env[key] = value.strip()
    return env


def load_yaml(path: PathLike) -> dict[str, Any]:
    """Read one YAML compose document."""

    source = Path(path)
    yaml = _yaml()
    try:
        with source.open("r", encoding="utf-8") as handle:
            document = yaml.safe_load(handle)
    except OSError as exc:
        raise ComposeModelError(
            f"cannot read {source}: {exc}; check that the file is readable"
        ) from exc
    except yaml.YAMLError as exc:
        raise ComposeModelError(
            f"cannot parse {source}: {exc}; fix the compose YAML"
        ) from exc

    if document is None:
        return {}
    if not isinstance(document, dict):
        raise ComposeModelError(
            f"{source} does not contain a compose mapping; make sure it is a "
            "compose YAML file"
        )
    return document


def merge_documents(
    base: Mapping[str, Any], override: Mapping[str, Any]
) -> dict[str, Any]:
    """Merge two compose documents using Compose's merge/override rules."""

    result = copy.deepcopy(dict(base))
    for key, value in override.items():
        if key == "services" and isinstance(result.get("services"), dict) and isinstance(value, dict):
            services = copy.deepcopy(result["services"])
            for name, service in value.items():
                if name in services:
                    services[name] = _merge_service(
                        services[name], service, multi_file=True
                    )
                elif not _is_reset(service):
                    services[name] = _normalize_tags(service)
            result["services"] = services
            continue

        merged = _merge_document_value(result.get(key), value)
        if merged is _MERGE_RESET:
            result.pop(key, None)
        else:
            result[key] = merged
    return result


def _merge_document_value(current: Any, incoming: Any) -> Any:
    if _is_reset(incoming):
        return _MERGE_RESET
    if _is_override(incoming):
        return _normalize_tags(_tag_value(incoming))

    current = _normalize_tags(current)
    if current is _MERGE_RESET:
        return _normalize_tags(incoming)
    if isinstance(current, dict) and isinstance(incoming, dict):
        result = copy.deepcopy(current)
        for key, value in incoming.items():
            merged = _merge_document_value(result.get(key), value)
            if merged is _MERGE_RESET:
                result.pop(key, None)
            else:
                result[key] = merged
        return result
    if isinstance(current, list) and isinstance(incoming, list):
        return [_normalize_tags(item) for item in (*current, *incoming)]
    return _normalize_tags(incoming)


def load_compose_files(
    filepaths: Sequence[PathLike],
    project_dir: Path,
    env_files: Optional[Sequence[PathLike]] = None,
) -> tuple[dict[str, Any], dict[str, str]]:
    """Load, interpolate and merge compose files in order."""

    env = load_environment(project_dir, env_files)
    cache: dict[Path, dict[str, Any]] = {}
    merged: dict[str, Any] = {}
    for filepath in filepaths:
        path = Path(filepath)
        document = _load_document(path, env, cache)
        document = resolve_extends(
            document, path, env, cache, Path(project_dir)
        )
        merged = merge_documents(merged, document)
    merged = _normalize_tags(merged)
    if filepaths:
        validate_compose_model(merged, Path(filepaths[-1]))
    return merged, env


def validate_compose_model(
    document: dict[str, Any], source_path: Path
) -> None:
    """Reject references to resources that are not declared at the top level."""

    services = document.get("services")
    if not isinstance(services, dict):
        return

    volumes = _resource_names(document, "volumes", source_path)
    networks = _resource_names(document, "networks", source_path)
    configs = _resource_names(document, "configs", source_path)
    secrets = _resource_names(document, "secrets", source_path)

    for name, service in services.items():
        if not isinstance(service, dict):
            continue
        _validate_service_volumes(
            name, service, volumes, source_path
        )
        _validate_service_networks(
            name, service, networks, source_path
        )
        _validate_service_refs(
            name, service, "configs", configs, source_path
        )
        _validate_service_refs(
            name, service, "secrets", secrets, source_path
        )


def _resource_names(
    document: Mapping[str, Any], section: str, source_path: Path
) -> dict[str, Any]:
    value = document.get(section)
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ComposeModelError(
            f"{source_path}: top-level '{section}' must be a mapping"
        )
    return {str(name): item for name, item in value.items()}


def _validate_service_volumes(
    service_name: str,
    service: Mapping[str, Any],
    volumes: Mapping[str, Any],
    source_path: Path,
) -> None:
    items = service.get("volumes")
    if not isinstance(items, list):
        return

    for item in items:
        if isinstance(item, str):
            parts = item.split(":")
            if len(parts) < 2:
                continue
            source = parts[0]
        elif isinstance(item, dict):
            volume_type = item.get("type")
            if volume_type not in (None, "volume"):
                continue
            source = item.get("source")
        else:
            continue

        if not isinstance(source, str) or not source:
            continue
        if source.startswith(("/", ".", "~")):
            continue
        if source not in volumes:
            raise ComposeModelError(
                f"{source_path}: service {service_name!r} refers to "
                f"undefined volume {source!r}"
            )


def _validate_service_networks(
    service_name: str,
    service: Mapping[str, Any],
    networks: Mapping[str, Any],
    source_path: Path,
) -> None:
    if service.get("network_mode"):
        return
    value = service.get("networks")
    if value is None:
        return
    if isinstance(value, str):
        names = [value]
    elif isinstance(value, list):
        names = value
    elif isinstance(value, dict):
        names = list(value)
    else:
        return

    for name in names:
        if name == "default":
            continue
        if name not in networks:
            raise ComposeModelError(
                f"{source_path}: service {service_name!r} refers to "
                f"undefined network {name!r}"
            )


def _validate_service_refs(
    service_name: str,
    service: Mapping[str, Any],
    section: str,
    declared: Mapping[str, Any],
    source_path: Path,
) -> None:
    items = service.get(section)
    if not isinstance(items, list):
        return

    for item in items:
        if isinstance(item, str):
            source = item
        elif isinstance(item, dict):
            source = item.get("source", item.get("name"))
        else:
            continue
        if isinstance(source, str) and source and source not in declared:
            raise ComposeModelError(
                f"{source_path}: service {service_name!r} refers to "
                f"undefined {section[:-1]} {source!r}"
            )


def resolve_extends(
    document: dict[str, Any],
    source_path: Path,
    env: Mapping[str, str],
    cache: dict[Path, dict[str, Any]],
    base_dir: Path,
) -> dict[str, Any]:
    """Resolve every service-level ``extends`` in one compose document."""

    services = document.get("services")
    if not isinstance(services, dict):
        return document

    result = dict(document)
    result["services"] = {
        name: _resolve_service(
            name, service, source_path, env, cache, (), base_dir
        )
        for name, service in services.items()
    }
    return result


def _resolve_service(
    name: str,
    service: Any,
    source_path: Path,
    env: Mapping[str, str],
    cache: dict[Path, dict[str, Any]],
    stack: tuple[tuple[Path, str], ...],
    base_dir: Path,
) -> Any:
    if not isinstance(service, dict):
        return copy.deepcopy(service)

    marker = (source_path.resolve(), name)
    extends = service.get("extends")
    if extends is None:
        return copy.deepcopy(service)

    if marker in stack:
        chain = " -> ".join(
            f"{path.name}:{service_name}"
            for path, service_name in (*stack, marker)
        )
        raise ComposeModelError(f"compose extends cycle: {chain}")

    base_file, base_name = _extends_target(extends, source_path, base_dir)
    base_document = _load_document(base_file, env, cache)
    base_services = base_document.get("services")
    if not isinstance(base_services, dict) or base_name not in base_services:
        raise ComposeModelError(
            f"{source_path}: extended service {base_name!r} was not found in "
            f"{base_file}"
        )

    base_service = _resolve_service(
        base_name,
        base_services[base_name],
        base_file,
        env,
        cache,
        (*stack, marker),
        base_dir,
    )
    base_service = _rebase_service_paths(base_service, base_file.parent)

    child = copy.deepcopy(service)
    child.pop("extends", None)
    return _merge_service(base_service, child)


def _extends_target(
    extends: Any, source_path: Path, base_dir: Path
) -> tuple[Path, str]:
    if isinstance(extends, str):
        if not extends.strip():
            raise ComposeModelError(
                f"{source_path}: extends service name must not be empty"
            )
        return source_path.resolve(), extends.strip()

    if not isinstance(extends, dict):
        raise ComposeModelError(
            f"{source_path}: extends must be a service name or a mapping with "
            "'service' and optional 'file'"
        )

    service = extends.get("service")
    if not isinstance(service, str) or not service.strip():
        raise ComposeModelError(
            f"{source_path}: extends mapping requires a non-empty 'service'"
        )

    raw_file = extends.get("file")
    if raw_file is None:
        return source_path.resolve(), service.strip()
    if not isinstance(raw_file, str) or not raw_file.strip():
        raise ComposeModelError(
            f"{source_path}: extends 'file' must be a non-empty path"
        )

    path = Path(raw_file.strip()).expanduser()
    if not path.is_absolute():
        path = source_path.parent / path
    return path.resolve(), service.strip()


def _load_document(
    path: Path,
    env: Mapping[str, str],
    cache: dict[Path, dict[str, Any]],
) -> dict[str, Any]:
    source = Path(path).resolve()
    if source in cache:
        return cache[source]

    try:
        raw_text = source.read_text(encoding="utf-8")
    except OSError as exc:
        raise ComposeModelError(
            f"cannot read {source}: {exc}; check that the file is readable"
        ) from exc
    document = _load_yaml_text(interpolate_string(raw_text, env), source)
    cache[source] = document
    return document


def _rebase_service_paths(service: Any, base_dir: Path) -> Any:
    if not isinstance(service, dict):
        return service

    result = copy.deepcopy(service)
    if "env_file" in result:
        result["env_file"] = _rebase_env_file(result["env_file"], base_dir)
    if "label_file" in result:
        result["label_file"] = _rebase_file_value(
            result["label_file"], base_dir
        )
    if "volumes" in result:
        result["volumes"] = _rebase_volumes(result["volumes"], base_dir)
    if "build" in result:
        result["build"] = _rebase_build(result["build"], base_dir)
    if "develop" in result:
        result["develop"] = _rebase_develop(result["develop"], base_dir)
    return result


def _rebase_env_file(value: Any, base_dir: Path) -> Any:
    if isinstance(value, str):
        return _rebase_path_value(value, base_dir)
    if isinstance(value, list):
        return [_rebase_env_file(item, base_dir) for item in value]
    if isinstance(value, dict) and isinstance(value.get("path"), str):
        result = copy.deepcopy(value)
        result["path"] = _rebase_path_value(result["path"], base_dir)
        return result
    return value


def _rebase_file_value(value: Any, base_dir: Path) -> Any:
    if isinstance(value, str):
        return _rebase_path_value(value, base_dir)
    if isinstance(value, list):
        return [
            _rebase_file_value(item, base_dir)
            for item in value
        ]
    return value


def _rebase_volumes(value: Any, base_dir: Path) -> Any:
    if not isinstance(value, list):
        return value

    result = []
    for item in value:
        if isinstance(item, str):
            parts = item.split(":")
            if len(parts) >= 2 and _is_explicit_relative(parts[0]):
                parts[0] = _rebase_path_value(parts[0], base_dir)
                item = ":".join(parts)
            result.append(item)
        elif isinstance(item, dict):
            source = item.get("source")
            if isinstance(source, str) and _is_explicit_relative(source):
                copy_item = copy.deepcopy(item)
                copy_item["source"] = _rebase_path_value(
                    source, base_dir
                )
                result.append(copy_item)
            else:
                result.append(copy.deepcopy(item))
        else:
            result.append(copy.deepcopy(item))
    return result


def _rebase_build(value: Any, base_dir: Path) -> Any:
    if isinstance(value, str):
        return _rebase_path_value(value, base_dir)
    if not isinstance(value, dict):
        return value

    result = copy.deepcopy(value)
    context = result.get("context")
    if isinstance(context, str):
        result["context"] = _rebase_path_value(context, base_dir)

    additional = result.get("additional_contexts")
    if isinstance(additional, dict):
        result["additional_contexts"] = {
            key: _rebase_additional_context(item, base_dir)
            for key, item in additional.items()
        }
    elif isinstance(additional, list):
        result["additional_contexts"] = [
            _rebase_additional_context(item, base_dir)
            for item in additional
        ]
    return result


def _rebase_additional_context(value: Any, base_dir: Path) -> Any:
    if not isinstance(value, str):
        return value
    if "=" in value:
        name, path = value.split("=", 1)
        if _is_explicit_relative(path):
            return f"{name}={_rebase_path_value(path, base_dir)}"
        return value
    if _is_explicit_relative(value):
        return _rebase_path_value(value, base_dir)
    return value


def _rebase_develop(value: Any, base_dir: Path) -> Any:
    if not isinstance(value, dict):
        return value
    result = copy.deepcopy(value)
    watch = result.get("watch")
    if isinstance(watch, list):
        for item in watch:
            if isinstance(item, dict) and isinstance(item.get("path"), str):
                item["path"] = _rebase_path_value(item["path"], base_dir)
    return result


def _is_explicit_relative(value: str) -> bool:
    return value.startswith(("~", "./", "../")) or value in {".", "..", "~"}


def _rebase_path_value(value: str, base_dir: Path) -> str:
    if "://" in value:
        return value
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = base_dir / path
    return str(path.resolve())


_MERGE_RESET = object()


def _merge_service(
    base: Any, override: Any, *, multi_file: bool = False
) -> dict[str, Any]:
    return _merge_tree(base, override, (), multi_file)


def _merge_tree(
    base: Any,
    override: Any,
    path: tuple[str, ...],
    multi_file: bool = False,
) -> Any:
    if not isinstance(override, dict):
        return _normalize_tags(override)

    if not isinstance(base, dict):
        base = {}

    result = copy.deepcopy(base)
    for key, value in override.items():
        if path == () and key == "extends":
            continue

        child_path = (*path, key)
        if key not in result:
            if _is_reset(value):
                continue
            result[key] = _normalize_tags(value)
            continue

        merged = _merge_value(
            result[key], value, child_path, multi_file
        )
        if merged is _MERGE_RESET:
            result.pop(key, None)
        else:
            result[key] = merged
    return result


def _merge_value(
    current: Any,
    incoming: Any,
    path: tuple[str, ...],
    multi_file: bool = False,
) -> Any:
    if _is_reset(incoming):
        return _MERGE_RESET
    if _is_override(incoming):
        return _normalize_tags(_tag_value(incoming))

    current = _normalize_tags(current)
    if current is _MERGE_RESET:
        return _normalize_tags(incoming)

    if ".".join(path) == "extra_hosts":
        return _append_extra_hosts(current, incoming)

    if ".".join(path) == "logging":
        return _merge_logging(current, incoming)

    if (
        path
        and path[0] == "ulimits"
        and isinstance(current, dict)
        and isinstance(incoming, dict)
    ):
        return _merge_tree(current, incoming, path, multi_file)

    rule = _path_rule(path)
    if multi_file:
        dotted = ".".join(path)
        if dotted in {"ports", "volumes", "configs", "secrets"}:
            rule = "keyed"
        elif (
            dotted in _EXTENDS_SEQUENCES
            or dotted in _EXTENDS_LIST_SEQUENCES
        ):
            rule = "list_sequence"

    if rule == "mapping":
        if isinstance(current, dict) and isinstance(incoming, dict):
            return _merge_tree(current, incoming, path, multi_file)
        return _normalize_tags(incoming)

    if rule == "mapping_like":
        return _merge_mapping_like(current, incoming, path[-1])

    if rule == "container":
        if isinstance(current, dict) and isinstance(incoming, dict):
            return _merge_tree(current, incoming, path, multi_file)
        return _normalize_tags(incoming)

    incoming = _normalize_tags(incoming)
    if rule == "sequence":
        if isinstance(current, list) and isinstance(incoming, list):
            return _dedupe([*current, *incoming])
        return copy.deepcopy(incoming)

    if rule == "list_sequence":
        if isinstance(current, list) and isinstance(incoming, list):
            return [*current, *incoming]
        return copy.deepcopy(incoming)

    if rule == "keyed":
        if isinstance(current, list) and isinstance(incoming, list):
            return _merge_keyed_list(current, incoming, ".".join(path))
        return copy.deepcopy(incoming)

    return copy.deepcopy(incoming)


def _merge_logging(base: Any, override: Any) -> Any:
    """Merge logging, keeping base options only for a compatible driver.

    Compose only merges driver options when both definitions use the same
    driver, or when one of them leaves the driver unset. A driver change
    replaces the whole logging block.
    """

    base = _normalize_tags(base)
    override = _normalize_tags(override)
    if not isinstance(base, dict) or not isinstance(override, dict):
        return copy.deepcopy(override)

    if (
        "driver" in base
        and "driver" in override
        and base.get("driver") != override.get("driver")
    ):
        return copy.deepcopy(override)

    result = copy.deepcopy(base)
    for key, value in override.items():
        if key == "options":
            if value is None:
                continue
            if isinstance(result.get(key), dict) and isinstance(value, dict):
                options = copy.deepcopy(result[key])
                options.update(copy.deepcopy(value))
                result[key] = options
            else:
                result[key] = copy.deepcopy(value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def _path_rule(path: tuple[str, ...]) -> str:
    dotted = ".".join(path)
    if dotted in _EXTENDS_KEYED_LISTS:
        return "keyed"
    if dotted in _EXTENDS_SEQUENCES:
        return "sequence"
    if dotted in _EXTENDS_LIST_SEQUENCES:
        return "list_sequence"
    if dotted in _EXTENDS_MAPPING_LIKES:
        return "mapping_like"
    if dotted in _EXTENDS_MAPPINGS:
        return "mapping"
    if dotted in _EXTENDS_CONTAINERS:
        return "container"
    return "replace"


def _merge_mapping_like(base: Any, override: Any, key: str) -> Any:
    if key == "extra_hosts":
        return _merge_extra_hosts(base, override)
    if key == "depends_on":
        result = _depends_values(_normalize_tags(base))
        result.update(_depends_values(_normalize_tags(override)))
        return result

    result = _mapping_values(_normalize_tags(base), key)
    if isinstance(override, dict):
        for item_key, item_value in override.items():
            name = str(item_key)
            if _is_reset(item_value):
                result.pop(name, None)
            elif _is_override(item_value):
                result[name] = _normalize_tags(_tag_value(item_value))
            else:
                result[name] = _normalize_tags(item_value)
    else:
        result.update(_mapping_values(_normalize_tags(override), key))
    return result


def _depends_values(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return {
            str(name): copy.deepcopy(item)
            for name, item in value.items()
        }
    if isinstance(value, list):
        return {
            str(name): {"condition": "service_started"}
            for name in value
        }
    return {}


def _mapping_values(value: Any, key: str) -> dict[str, Any]:
    if isinstance(value, dict):
        return {
            str(item_key): copy.deepcopy(item_value)
            for item_key, item_value in value.items()
        }
    if not isinstance(value, list):
        return {}

    result: dict[str, Any] = {}
    for item in value:
        if not isinstance(item, str):
            continue
        if key == "environment":
            name, separator, raw_value = item.partition("=")
            result[name.strip()] = raw_value if separator else None
        else:
            name, separator, raw_value = item.partition("=")
            result[name.strip()] = raw_value if separator else ""
    return result


def _append_extra_hosts(base: Any, override: Any) -> list[str]:
    return [*_extra_host_items(base), *_extra_host_items(override)]


def _extra_host_items(value: Any) -> list[str]:
    value = _normalize_tags(value)
    if isinstance(value, dict):
        return [f"{host}:{ip}" for host, ip in value.items()]
    if isinstance(value, list):
        return [str(item) for item in value]
    return []


def _merge_extra_hosts(base: Any, override: Any) -> list[str]:
    result = _extra_host_values(_normalize_tags(base))
    if isinstance(override, dict):
        for host, ip in override.items():
            name = str(host)
            if _is_reset(ip):
                result.pop(name, None)
            elif _is_override(ip):
                result[name] = str(_normalize_tags(_tag_value(ip)))
            else:
                result[name] = "" if ip is None else str(_normalize_tags(ip))
    else:
        result.update(_extra_host_values(_normalize_tags(override)))
    return [f"{host}:{ip}" for host, ip in result.items()]


def _extra_host_values(value: Any) -> dict[str, str]:
    if isinstance(value, dict):
        return {
            str(host): "" if ip is None else str(ip)
            for host, ip in value.items()
        }
    if not isinstance(value, list):
        return {}
    result: dict[str, str] = {}
    for item in value:
        if not isinstance(item, str):
            continue
        host, separator, ip = item.partition(":")
        result[host.strip()] = ip.strip() if separator else ""
    return result


def _merge_keyed_list(
    base: list[Any], override: list[Any], kind: str
) -> list[Any]:
    result = copy.deepcopy(base)
    positions = {
        _item_key(item, kind): index
        for index, item in enumerate(result)
        if _item_key(item, kind) is not None
    }

    for item in override:
        key = _item_key(item, kind)
        if key is not None and key in positions:
            result[positions[key]] = copy.deepcopy(item)
        else:
            result.append(copy.deepcopy(item))
            if key is not None:
                positions[key] = len(result) - 1
    return result


def _item_key(item: Any, kind: str) -> Optional[str]:
    if kind == "ports":
        return _port_key(item)
    if kind in ("configs", "secrets"):
        return _reference_target(item, kind)
    if kind.startswith("blkio_config."):
        return _blkio_key(item)
    return _mount_target(item)


def _mount_target(item: Any) -> Optional[str]:
    if isinstance(item, str):
        parts = item.split(":")
        if len(parts) > 1:
            return parts[1]
        return parts[0]
    if isinstance(item, dict):
        target = item.get("target")
        return target if isinstance(target, str) else None
    return None


def _reference_target(item: Any, kind: str) -> Optional[str]:
    if isinstance(item, str):
        source = item
        target = None
    elif isinstance(item, dict):
        source = item.get("source", item.get("name"))
        target = item.get("target")
    else:
        return None

    if isinstance(target, str) and target:
        return target
    if isinstance(source, str) and source:
        prefix = "/run/secrets/" if kind == "secrets" else "/"
        return prefix + source
    return None


def _port_key(item: Any) -> Optional[str]:
    if isinstance(item, dict):
        ip = str(item.get("host_ip", "") or "")
        target = str(item.get("target", "") or "")
        published = str(item.get("published", "") or "")
        protocol = str(item.get("protocol", "tcp") or "tcp").lower()
        return f"{ip}|{published}|{target}|{protocol}"

    if not isinstance(item, str):
        return None

    spec = item
    protocol = "tcp"
    if "/" in spec:
        spec, protocol = spec.rsplit("/", 1)
    parts = spec.split(":")
    if len(parts) == 1:
        ip, published, target = "", "", parts[0]
    elif len(parts) == 2:
        ip, published, target = "", parts[0], parts[1]
    elif len(parts) == 3:
        ip, published, target = parts
    else:
        return None
    return f"{ip}|{published}|{target}|{protocol.lower()}"


def _blkio_key(item: Any) -> Optional[str]:
    if isinstance(item, dict):
        path = item.get("path")
        return path if isinstance(path, str) else None
    if isinstance(item, str):
        return item.split(":", 1)[0]
    return None


def _dedupe(items: list[Any]) -> list[Any]:
    result = []
    for item in items:
        if item not in result:
            result.append(copy.deepcopy(item))
    return result


def _is_reset(value: Any) -> bool:
    return isinstance(value, _TaggedValue) and value.tag == "!reset"


def _is_override(value: Any) -> bool:
    return isinstance(value, _TaggedValue) and value.tag == "!override"


def _tag_value(value: Any) -> Any:
    return value.value if isinstance(value, _TaggedValue) else value


def _normalize_tags(value: Any) -> Any:
    """Unwrap tags and apply reset markers outside an active merge."""

    if isinstance(value, _TaggedValue):
        if value.tag == "!reset":
            return _MERGE_RESET
        return _normalize_tags(value.value)
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            normalized = _normalize_tags(item)
            if normalized is not _MERGE_RESET:
                result[key] = normalized
        return result
    if isinstance(value, list):
        result = []
        for item in value:
            normalized = _normalize_tags(item)
            if normalized is not _MERGE_RESET:
                result.append(normalized)
        return result
    return value


def interpolate(value: Any, env: Mapping[str, str]) -> Any:
    """Recursively substitute ``${VAR}`` / ``$VAR`` in compose values."""

    if isinstance(value, dict):
        return {key: interpolate(item, env) for key, item in value.items()}
    if isinstance(value, list):
        return [interpolate(item, env) for item in value]
    if isinstance(value, str):
        return interpolate_string(value, env)
    return value


def interpolate_string(text: str, env: Mapping[str, str]) -> str:
    """Substitute Compose-style variables in one string."""

    result = []
    index = 0
    while index < len(text):
        char = text[index]
        if char != "$":
            result.append(char)
            index += 1
            continue

        if index + 1 < len(text) and text[index + 1] == "$":
            result.append("$")
            index += 2
            continue

        if index + 1 < len(text) and text[index + 1] == "{":
            end = _closing_brace(text, index + 2)
            if end == -1:
                result.append(char)
                index += 1
                continue
            result.append(_interpolate_braced(text[index + 2 : end], env))
            index = end + 1
            continue

        match = re.match(r"[A-Za-z_][A-Za-z0-9_]*", text[index + 1 :])
        if match:
            name = match.group(0)
            result.append(env.get(name, ""))
            index += 1 + len(name)
            continue

        result.append(char)
        index += 1
    return "".join(result)


def _load_yaml_text(text: str, path: Path) -> dict[str, Any]:
    yaml = _yaml()
    try:
        document = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ComposeModelError(
            f"cannot parse {path}: {exc}; fix the compose YAML"
        ) from exc

    if document is None:
        return {}
    if not isinstance(document, dict):
        raise ComposeModelError(
            f"{path} does not contain a compose mapping; make sure it is a "
            "compose YAML file"
        )
    return document


def _closing_brace(text: str, start: int) -> int:
    depth = 1
    index = start
    while index < len(text):
        if text[index] == "$" and index + 1 < len(text):
            if text[index + 1] == "{":
                depth += 1
                index += 2
                continue
            if text[index + 1] == "$":
                index += 2
                continue
        if text[index] == "}":
            depth -= 1
            if depth == 0:
                return index
        index += 1
    return -1


def _interpolate_braced(content: str, env: Mapping[str, str]) -> str:
    match = re.match(
        r"^([A-Za-z_][A-Za-z0-9_]*)"
        r"(?:(:-|-|:\?|\?|:\+|\+)(.*))?$",
        content,
        re.DOTALL,
    )
    if match is None:
        raise ComposeModelError(f"invalid interpolation format: ${{{content}}}")

    name = match.group(1)
    operator = match.group(2)
    operand = match.group(3) or ""
    value = env.get(name)

    if operator is None:
        return value or ""

    if operator == ":-":
        if value is None or value == "":
            return interpolate_string(operand, env)
        return value

    if operator == "-":
        if value is None:
            return interpolate_string(operand, env)
        return value

    if operator == ":?":
        if value is None or value == "":
            raise ComposeModelError(_required_message(name, operand))
        return value

    if operator == "?":
        if value is None:
            raise ComposeModelError(_required_message(name, operand))
        return value

    if operator == ":+":
        if value is not None and value != "":
            return interpolate_string(operand, env)
        return ""

    if operator == "+":
        if value is not None:
            return interpolate_string(operand, env)
        return ""

    return ""


def _required_message(name: str, detail: str) -> str:
    if detail:
        return f"required variable {name} is missing a value: {detail}"
    return f"required variable {name} is missing a value"


def _yaml():
    try:
        import yaml
    except ImportError as exc:  # pragma: no cover - declared dependency
        raise ComposeModelError(
            "PyYAML is required to read compose files; install it with: "
            "pip install pyyaml"
        ) from exc

    if not getattr(yaml.SafeLoader, "_compose_overlay_tags", False):
        def construct_tagged(loader, node):
            if isinstance(node, yaml.MappingNode):
                value = loader.construct_mapping(node, deep=True)
            elif isinstance(node, yaml.SequenceNode):
                value = loader.construct_sequence(node, deep=True)
            else:
                value = loader.construct_scalar(node)
            return _TaggedValue(node.tag, value)

        yaml.SafeLoader.add_constructor("!reset", construct_tagged)
        yaml.SafeLoader.add_constructor("!override", construct_tagged)
        yaml.SafeLoader._compose_overlay_tags = True

    return yaml
