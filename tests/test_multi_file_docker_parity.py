import json
import subprocess
from pathlib import Path

import pytest

from app_manager.project import Project, load_compose_document
from test_extends_docker_parity import (
    _canonical,
    _filter_like,
    docker_compose_available,
)

pytestmark = pytest.mark.skipif(
    not docker_compose_available(),
    reason="docker compose is not available",
)

FIXTURE = Path(__file__).resolve().parent / "integration" / "multi-file"


def _docker_config():
    result = subprocess.run(
        [
            "docker",
            "compose",
            "-f",
            str(FIXTURE / "compose.yaml"),
            "-f",
            str(FIXTURE / "override.yaml"),
            "config",
            "--format",
            "json",
        ],
        cwd=FIXTURE,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        pytest.fail(
            "docker compose config failed:\n"
            f"{result.stderr or result.stdout}"
        )
    return json.loads(result.stdout)


@pytest.fixture(scope="module")
def configs():
    docker = _docker_config()
    project = Project(
        directory=FIXTURE,
        compose_file=FIXTURE / "compose.yaml",
        compose_files=(
            FIXTURE / "compose.yaml",
            FIXTURE / "override.yaml",
        ),
        project_name="multi-file",
    )
    ours = load_compose_document(project)
    return docker, ours


def test_service_sets_match(configs):
    docker, ours = configs
    assert set(docker["services"]) == set(ours["services"])


@pytest.mark.parametrize(
    ("service", "field"),
    (
        ("app", "environment"),
        ("app", "command"),
        ("app", "logging"),
        ("app", "volumes"),
        ("app", "ports"),
        ("override_only", "image"),
    ),
)
def test_multi_file_merge_matches_docker(configs, service, field):
    docker, ours = configs
    docker_value = docker["services"][service].get(field)
    if field != "logging":
        docker_value = _filter_like(
            docker_value,
            ours["services"][service][field],
        )
    assert _canonical(
        field, ours["services"][service][field], FIXTURE
    ) == _canonical(field, docker_value, FIXTURE)
