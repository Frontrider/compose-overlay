import json
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from app_manager.compose_model import _port_key
from app_manager.project import Project, load_compose_document
from app_manager.udocker_compose import ComposeConfig

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "compose" / "extends"

FIELDS = {
    "scalars": ["image", "user", "command"],
    "same_file": ["image", "environment", "cap_add", "command"],
    "environment-mapping": ["environment"],
    "environment-list": ["environment"],
    "labels-mapping": ["labels"],
    "sequences-dedupe": ["cap_add"],
    "dns-dedupe": ["dns"],
    "ports": ["ports"],
    "ports-unique": ["ports"],
    "volumes-by-target": ["volumes"],
    "devices-by-target": ["devices"],
    "healthcheck": ["healthcheck"],
    "healthcheck-disable": ["healthcheck"],
    "build-merge": ["build"],
    "deploy-merge": ["deploy"],
    "deploy-policies": ["deploy"],
    "logging-merge": ["logging"],
    "logging-merge-same-driver": ["logging"],
    "logging-merge-no-base-driver": ["logging"],
    "mapping-extra": ["labels", "annotations", "storage_opt", "ulimits"],
    "sequence-extra": [
        "cap_drop",
        "device_cgroup_rules",
        "expose",
        "external_links",
        "security_opt",
    ],
    "list-extra": ["dns_search", "tmpfs"],
    "replace-mappings": ["depends_on", "networks"],
    "extra-hosts": ["extra_hosts"],
    "sysctls": ["sysctls"],
    "configs-target": ["configs"],
    "secrets-target": ["secrets"],
    "blkio-keyed": ["blkio_config"],
    "merge-tags": ["ports", "environment", "dns"],
    "file-base": ["image", "user"],
    "path-fields": ["build", "develop"],
    "cross_file": ["volumes"],
}


CASES = tuple(
    (name, field)
    for name, fields in FIELDS.items()
    for field in fields
)
_DOCKER_CACHE = {}
_OUR_CACHE = {}


def docker_compose_available():
    if shutil.which("docker") is None:
        return False
    result = subprocess.run(
        ["docker", "compose", "version"],
        capture_output=True,
        text=True,
    )
    return result.returncode == 0


pytestmark = pytest.mark.skipif(
    not docker_compose_available(),
    reason="docker compose is not available",
)


def _docker_config(name):
    if name in _DOCKER_CACHE:
        return _DOCKER_CACHE[name]
    directory = FIXTURES / name
    result = subprocess.run(
        [
            "docker",
            "compose",
            "-f",
            str(directory / "compose.yaml"),
            "config",
            "--format",
            "json",
        ],
        cwd=directory,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        detail = result.stderr or result.stdout
        if "format" in detail and (
            "unknown" in detail or "not defined" in detail
        ):
            result = subprocess.run(
                [
                    "docker",
                    "compose",
                    "-f",
                    str(directory / "compose.yaml"),
                    "config",
                ],
                cwd=directory,
                capture_output=True,
                text=True,
            )
            if result.returncode == 0:
                document = yaml.safe_load(result.stdout) or {}
                _DOCKER_CACHE[name] = document
                return document
        pytest.fail(
            f"docker compose config failed for {name}:\n"
            f"{result.stderr or result.stdout}"
        )
    document = json.loads(result.stdout)
    _DOCKER_CACHE[name] = document
    return document


def _our_config(name):
    if name in _OUR_CACHE:
        return _OUR_CACHE[name]
    directory = FIXTURES / name
    project = Project(
        directory=directory,
        compose_file=directory / "compose.yaml",
        project_name="demo",
    )
    document = load_compose_document(project)
    _OUR_CACHE[name] = document
    return document


def _ulimits(value):
    if not isinstance(value, dict):
        return value
    result = {}
    for key, item in value.items():
        if isinstance(item, dict):
            result[key] = {
                name: item[name]
                for name in ("soft", "hard")
                if name in item
            }
        elif isinstance(item, int):
            result[key] = {} if item == 0 else {
                "soft": item,
                "hard": item,
            }
        else:
            result[key] = item
    return result


def _logging(value):
    if not isinstance(value, dict):
        return value
    result = {}
    if "driver" in value:
        result["driver"] = value["driver"]
    if "options" in value:
        result["options"] = _mapping(value["options"])
    return result


def _filter_like(value, template):
    if isinstance(template, dict) and isinstance(value, dict):
        return {
            key: _filter_like(value[key], item)
            for key, item in template.items()
            if key in value
        }
    if (
        isinstance(template, list)
        and isinstance(value, list)
        and len(template) == len(value)
    ):
        return [
            _filter_like(item, expected)
            for item, expected in zip(value, template)
        ]
    return value


def _mapping(value):
    if isinstance(value, dict):
        return {
            str(key): "" if item is None else str(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        result = {}
        for item in value:
            if not isinstance(item, str):
                continue
            key, separator, item_value = item.partition("=")
            result[key.strip()] = item_value if separator else ""
        return result
    return {}


def _command(value):
    if isinstance(value, list):
        return [str(item).replace("$$", "$") for item in value]
    if isinstance(value, str):
        return [
            item.replace("$$", "$")
            for item in shlex.split(value)
        ]
    return value


def _path(value, directory):
    if not isinstance(value, str) or "://" in value:
        return value
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = directory / path
    return str(path.resolve())


def _volumes(value, directory):
    if not isinstance(value, list):
        return value
    result = []
    for item in value:
        if isinstance(item, str):
            parts = item.split(":")
            if len(parts) >= 2:
                source, target = parts[0], parts[1]
                mode = parts[2] if len(parts) > 2 else "rw"
                if source.startswith(("./", "../", "~", "/")):
                    source = _path(source, directory)
                result.append((source, target, mode))
            else:
                result.append((None, item, "rw"))
        elif isinstance(item, dict):
            source = item.get("source")
            if isinstance(source, str) and source.startswith(
                ("./", "../", "~", "/")
            ):
                source = _path(source, directory)
            result.append(
                (
                    source,
                    item.get("target"),
                    "ro" if item.get("read_only") else "rw",
                )
            )
    return result


def _refs(value, kind):
    if not isinstance(value, list):
        return value
    prefix = "/run/secrets/" if kind == "secrets" else "/"
    result = []
    for item in value:
        if isinstance(item, str):
            result.append((item, prefix + item))
        elif isinstance(item, dict):
            source = item.get("source")
            target = item.get("target")
            if not target and isinstance(source, str):
                target = prefix + source
            result.append((source, target))
    return sorted(result, key=str)


def _build_extra_hosts(value):
    if isinstance(value, dict):
        pairs = [(str(host), str(ip)) for host, ip in value.items()]
        return sorted(pairs)
    if isinstance(value, list):
        pairs = []
        for item in value:
            if not isinstance(item, str):
                continue
            separator = "=" if "=" in item else ":"
            host, _, ip = item.partition(separator)
            pairs.append((host.strip(), ip.strip()))
        return sorted(pairs)
    return value


def _extra_hosts(value):
    if isinstance(value, dict):
        return sorted(
            f"{host}:{ip}" for host, ip in value.items()
        )
    if isinstance(value, list):
        return sorted(str(item) for item in value)
    return value


def _healthcheck(value):
    if not isinstance(value, dict):
        return value
    return {
        key: value[key]
        for key in ("test", "interval", "timeout", "retries", "disable")
        if key in value
    }


def _build(value, directory):
    if not isinstance(value, dict):
        return value
    result = {}
    if "context" in value:
        result["context"] = _path(value["context"], directory)
    result["dockerfile"] = value.get("dockerfile", "Dockerfile")
    for key in ("args", "labels", "extra_hosts"):
        if key not in value:
            continue
        if key == "args":
            result[key] = _mapping(value[key])
        elif key == "labels":
            result[key] = _mapping(value[key])
        elif key == "extra_hosts":
            result[key] = _build_extra_hosts(value[key])
    additional = value.get("additional_contexts")
    if isinstance(additional, dict):
        result["additional_contexts"] = {
            key: _path(item, directory)
            if isinstance(item, str)
            else item
            for key, item in additional.items()
        }
    return result


def _bytes(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    text = str(value).strip().lower()
    try:
        return int(text)
    except ValueError:
        pass
    units = {
        "k": 1024,
        "kb": 1024,
        "m": 1024 ** 2,
        "mb": 1024 ** 2,
        "g": 1024 ** 3,
        "gb": 1024 ** 3,
        "t": 1024 ** 4,
        "tb": 1024 ** 4,
    }
    for suffix, multiplier in sorted(
        units.items(), key=lambda item: len(item[0]), reverse=True
    ):
        if text.endswith(suffix):
            try:
                return int(float(text[: -len(suffix)]) * multiplier)
            except ValueError:
                return value
    return value


def _deploy(value):
    if not isinstance(value, dict):
        return value
    result = {}
    if "replicas" in value:
        result["replicas"] = value["replicas"]
    if "labels" in value:
        result["labels"] = _mapping(value["labels"])
    for key in ("update_config", "rollback_config", "restart_policy"):
        if isinstance(value.get(key), dict):
            result[key] = value[key]
    placement = value.get("placement")
    if isinstance(placement, dict):
        projected = {}
        if "constraints" in placement:
            projected["constraints"] = list(placement["constraints"])
        if "preferences" in placement:
            projected["preferences"] = list(placement["preferences"])
        if projected:
            result["placement"] = projected
    resources = value.get("resources")
    if isinstance(resources, dict):
        projected = {}
        limits = resources.get("limits")
        if isinstance(limits, dict) and "memory" in limits:
            projected["limits"] = {"memory": _bytes(limits["memory"])}
        reservations = resources.get("reservations")
        if isinstance(reservations, dict):
            generic = reservations.get("generic_resources")
            if isinstance(generic, list):
                projected["reservations"] = {
                    "generic_resources": generic
                }
        if projected:
            result["resources"] = projected
    return result


def _develop(value, directory):
    if not isinstance(value, dict):
        return value
    watch = value.get("watch")
    if not isinstance(watch, list):
        return value
    result = []
    for item in watch:
        if not isinstance(item, dict):
            result.append(item)
            continue
        copy_item = {
            key: item[key]
            for key in ("action", "path", "target", "ignore")
            if key in item
        }
        if isinstance(copy_item.get("path"), str):
            copy_item["path"] = _path(copy_item["path"], directory)
        result.append(copy_item)
    return {"watch": result}


def _depends_on(value):
    if isinstance(value, dict):
        result = {}
        for name, item in value.items():
            if isinstance(item, dict):
                result[name] = item.get("condition", "service_started")
            else:
                result[name] = "service_started"
        return result
    if isinstance(value, list):
        return {str(item): "service_started" for item in value}
    return value


def _networks(value):
    if not isinstance(value, dict):
        return value
    result = {}
    for name, item in value.items():
        if isinstance(item, dict):
            result[name] = {
                "aliases": sorted(item.get("aliases") or [])
            }
        else:
            result[name] = {}
    return result


def _devices(value):
    if not isinstance(value, list):
        return value
    result = []
    for item in value:
        if isinstance(item, str):
            parts = item.split(":")
            source = parts[0] if parts else ""
            target = parts[1] if len(parts) > 1 else source
            permissions = parts[2] if len(parts) > 2 else "rwm"
            result.append((source, target, permissions))
        elif isinstance(item, dict):
            result.append(
                (
                    item.get("source"),
                    item.get("target"),
                    item.get("permissions", "rwm"),
                )
            )
        else:
            result.append(item)
    return result


def _blkio(value):
    if not isinstance(value, dict):
        return value
    result = {}
    for section, items in value.items():
        if not isinstance(items, list):
            result[section] = items
            continue
        entries = []
        for item in items:
            if not isinstance(item, dict):
                entries.append(item)
                continue
            path = item.get("path", item.get("Path"))
            rate = item.get("rate", item.get("Rate"))
            entries.append((path, _bytes(rate)))
        result[section] = entries
    return result


def _canonical(field, value, directory):
    if field in ("environment", "labels", "sysctls"):
        return _mapping(value)
    if field == "logging":
        return _logging(value)
    if field == "ulimits":
        return _ulimits(value)
    if field in (
        "cap_drop",
        "device_cgroup_rules",
        "expose",
        "external_links",
        "security_opt",
        "dns_search",
        "tmpfs",
    ):
        return [str(item) for item in value] if isinstance(value, list) else value
    if field == "command":
        return _command(value)
    if field == "ports":
        return sorted(
            _port_key(item) or str(item)
            for item in value or []
        )
    if field == "volumes":
        return _volumes(value, directory)
    if field == "devices":
        return _devices(value)
    if field in ("configs", "secrets"):
        return _refs(value, field)
    if field == "extra_hosts":
        return _build_extra_hosts(value)
    if field == "healthcheck":
        return _healthcheck(value)
    if field == "build":
        return _build(value, directory)
    if field == "deploy":
        return _deploy(value)
    if field == "develop":
        return _develop(value, directory)
    if field == "depends_on":
        return _depends_on(value)
    if field == "networks":
        return _networks(value)
    if field == "blkio_config":
        return _blkio(value)
    return value


@pytest.mark.parametrize("name", tuple(FIELDS))
def test_extends_service_sets_match_docker_compose_config(name):
    docker = _docker_config(name)
    ours = _our_config(name)
    assert set(docker.get("services", {})) == set(
        ours.get("services", {})
    )


@pytest.mark.parametrize(("name", "field"), CASES)
def test_extends_field_matches_docker_compose_config(name, field):
    directory = FIXTURES / name
    docker = _docker_config(name)
    ours = _our_config(name)
    docker_app = docker["services"]["app"]
    our_app = ours["services"]["app"]

    if field not in our_app:
        assert field not in docker_app, (
            f"{name}: docker compose has {field}, local model does not"
        )
        return

    docker_value = docker_app.get(field)
    if field not in ("blkio_config", "logging"):
        docker_value = _filter_like(
            docker_value, our_app[field]
        )
    assert _canonical(field, our_app[field], directory) == _canonical(
        field, docker_value, directory
    ), (
        f"{name}: parity mismatch for {field}\n"
        f"local={our_app[field]!r}\n"
        f"docker={docker_app.get(field)!r}"
    )


INVALID = {
    "cycle": "extends cycle",
    "undefined-volume": "undefined volume",
}


@pytest.mark.parametrize(("name", "message"), tuple(INVALID.items()))
def test_extends_invalid_fixture_fails_in_both_implementations(
    name, message
):
    directory = FIXTURES / name
    with pytest.raises(Exception, match=message):
        _our_config(name)

    result = subprocess.run(
        [
            "docker",
            "compose",
            "-f",
            str(directory / "compose.yaml"),
            "config",
            "--format",
            "json",
        ],
        cwd=directory,
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0, name
