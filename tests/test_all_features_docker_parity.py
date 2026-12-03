import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from app_manager.project import (
    expand_includes,
    load_compose_document,
    resolve_project,
)
from app_manager.udocker_compose import ComposeConfig
from test_extends_docker_parity import (
    _canonical,
    _filter_like,
    docker_compose_available,
)

pytestmark = pytest.mark.skipif(
    not docker_compose_available(),
    reason="docker compose is not available",
)

FIXTURE = (
    Path(__file__).resolve().parent
    / "integration"
    / "all-features"
)

CASES = (
    ("command", "command"),
    ("entrypoint", "entrypoint"),
    ("environment", "environment"),
    ("environment_list", "environment"),
    ("dotenv", "command"),
    ("dotenv", "environment"),
    ("working_dir", "working_dir"),
    ("user", "user"),
    ("hostname", "hostname"),
    ("extra_hosts", "extra_hosts"),
    ("external_links", "external_links"),
    ("depends_second", "depends_on"),
    ("bind", "volumes"),
    ("named", "volumes"),
    ("named_container", "container_name"),
    ("secret", "secrets"),
    ("config", "configs"),
    ("network_server", "ports"),
    ("network_client", "command"),
    ("resolver", "dns"),
    ("resolver", "dns_search"),
    ("resolver", "dns_opt"),
    ("ulimits", "ulimits"),
    ("logging", "logging"),
    ("tmpfs_service", "tmpfs"),
    ("anonymous", "volumes"),
    ("local_tmpfs", "volumes"),
    ("local_bind", "volumes"),
    ("completed_after", "depends_on"),
    ("health_source", "healthcheck"),
    ("health_dep", "depends_on"),
    ("restart", "restart"),
    ("stop", "stop_signal"),
    ("stop", "stop_grace_period"),
    ("extends_app", "environment"),
    ("extends_app", "command"),
    ("profile_extra", "profiles"),
    ("included", "command"),
)


def _docker_config():
    env = os.environ.copy()
    env["HTTP_PORT"] = "18080"
    env["COMPOSE_PROFILES"] = "extra"
    result = subprocess.run(
        [
            "docker",
            "compose",
            "-f",
            str(FIXTURE / "compose.yaml"),
            "config",
            "--format",
            "json",
        ],
        cwd=FIXTURE,
        capture_output=True,
        text=True,
        env=env,
    )
    if result.returncode != 0:
        pytest.fail(
            "docker compose config failed:\n"
            f"{result.stderr or result.stdout}"
        )
    return json.loads(result.stdout)


@pytest.fixture(scope="module")
def parity_configs():
    old_http_port = os.environ.get("HTTP_PORT")
    old_profiles = os.environ.get("COMPOSE_PROFILES")
    os.environ["HTTP_PORT"] = "18080"
    os.environ["COMPOSE_PROFILES"] = "extra"
    try:
        docker = _docker_config()
        project = expand_includes(resolve_project(FIXTURE))
        ours = load_compose_document(project)
        engine = ComposeConfig(
            [*project.included_files, project.compose_file],
            project_name=project.project_name or project.directory.name,
            project_directory=project.directory,
        )
    finally:
        if old_http_port is None:
            os.environ.pop("HTTP_PORT", None)
        else:
            os.environ["HTTP_PORT"] = old_http_port
        if old_profiles is None:
            os.environ.pop("COMPOSE_PROFILES", None)
        else:
            os.environ["COMPOSE_PROFILES"] = old_profiles
    return docker, ours, engine


def test_service_sets_match(parity_configs):
    docker, ours, _ = parity_configs
    assert set(docker.get("services", {})) == set(
        ours.get("services", {})
    )


@pytest.mark.parametrize(("service", "field"), CASES)
def test_feature_matches_docker_compose_config(
    parity_configs, service, field
):
    docker, ours, _ = parity_configs
    docker_service = docker["services"][service]
    our_service = ours["services"][service]

    assert field in our_service
    docker_value = docker_service.get(field)
    if field != "logging":
        docker_value = _filter_like(
            docker_value, our_service[field]
        )
    assert _canonical(
        field, our_service[field], FIXTURE
    ) == _canonical(
        field, docker_value, FIXTURE
    ), (
        f"{service}: parity mismatch for {field}\n"
        f"local={our_service[field]!r}\n"
        f"docker={docker_service.get(field)!r}"
    )


def test_env_file_environment_matches_docker(parity_configs):
    docker, _, engine = parity_configs
    assert engine.services["env_file"]["environment"]["FROM_FILE"] == (
        "from-file"
    )
    assert (
        docker["services"]["env_file"]["environment"]["FROM_FILE"]
        == "from-file"
    )
