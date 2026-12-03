from __future__ import annotations

import os
import shutil
import socket
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from app_manager import cli

from parity_helpers import resolver_settings
from test_integration_all_features import (
    _app_manager,
    _stage,
    _wait_file,
    _wait_lines,
)
from steps import step

pytestmark = pytest.mark.integration

DEPENDENCY_FILES = ("depends_on", "completed_after", "health_dep")
STORAGE_FILES = (
    "bind",
    "named",
    "anonymous",
    "local_tmpfs",
    "local_bind",
    "tmpfs_service",
    "secret",
    "config",
)
SERVICE_FILES = ("network",)
RESOLVER_FILES = ("dns",)
LIMIT_FILES = ("ulimits",)


def _docker_available() -> bool:
    if shutil.which("docker") is None:
        return False
    compose = subprocess.run(
        ["docker", "compose", "version"],
        capture_output=True,
        text=True,
    )
    if compose.returncode != 0:
        return False
    daemon = subprocess.run(
        ["docker", "info"], capture_output=True, text=True
    )
    return daemon.returncode == 0


pytestmark = pytest.mark.skipif(
    not _docker_available(),
    reason="docker compose daemon is not available",
)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _docker_compose(
    project: Path, *args: str, profiles: str = "extra"
) -> int:
    env = os.environ.copy()
    env["COMPOSE_PROFILES"] = profiles
    return subprocess.run(
        ["docker", "compose", "-f", "compose.yaml", *args],
        cwd=project,
        env=env,
    ).returncode


def _wait_stack(project: Path) -> None:
    _wait_file(project / "out" / "command")
    _wait_lines(project / "out" / "depends_on", 2)
    _wait_file(project / "out" / "completed_after")
    _wait_file(project / "out" / "health_dep")
    _wait_file(project / "out" / "profile_extra")
    _wait_file(project / "out" / "stop_started")
    _wait_lines(project / "out" / "restart", 2)
    for name in (
        *STORAGE_FILES,
        *SERVICE_FILES,
        *RESOLVER_FILES,
        *LIMIT_FILES,
    ):
        _wait_file(project / "out" / name)


def _files(project: Path, names) -> dict[str, str]:
    return {
        name: (project / "out" / name).read_text(encoding="utf-8")
        for name in names
        if (project / "out" / name).is_file()
    }


def _container_running(project: Path, kind: str) -> bool:
    if kind == "docker":
        result = subprocess.run(
            [
                "docker",
                "inspect",
                "-f",
                "{{.State.Running}}",
                "all_features_named_container",
            ],
            cwd=project,
            capture_output=True,
            text=True,
        )
        return result.returncode == 0 and result.stdout.strip() == "true"
    result = subprocess.run(
        ["udocker", "inspect", "all_features_named_container"],
        capture_output=True,
        text=True,
    )
    return result.returncode == 0


def _run_stack(project: Path, data: Path | None, kind: str) -> dict:
    if kind == "docker":
        assert _docker_compose(project, "up", "-d") == 0
    else:
        os.environ["COMPOSE_PROFILES"] = "extra"
        assert _app_manager(project, data, "up") == 0

    _wait_stack(project)
    running = _container_running(project, kind)
    snapshot = {
        "files": _files(
            project,
            (
                *DEPENDENCY_FILES,
                *STORAGE_FILES,
                *SERVICE_FILES,
                *RESOLVER_FILES,
                *LIMIT_FILES,
            ),
        ),
        "container": running,
        "local_data": (
            project / "local-data" / "value"
        ).read_text(encoding="utf-8"),
    }

    if kind == "docker":
        assert _docker_compose(
            project, "down", "-v", "--remove-orphans"
        ) == 0
    else:
        assert _app_manager(project, data, "down") == 0
    _wait_file(project / "out" / "stop")
    return snapshot


@pytest.fixture(scope="module")
def runtime_results(tmp_path_factory):
    if os.environ.get(
        "COMPOSE_OVERLAY_INTEGRATION", "1"
    ).strip().lower() in {"0", "false", "no", "off"}:
        pytest.skip("integration tests disabled")
    if os.name != "posix":
        pytest.skip("the integration tests need a POSIX host")
    if shutil.which("udocker") is None:
        pytest.skip("udocker is not installed")

    base = tmp_path_factory.mktemp("runtime-parity")
    docker_project = _stage(base / "docker", _free_port())
    udocker_project = _stage(base / "udocker", _free_port())
    udocker_data = base / "udocker" / "data"

    docker_result = {}
    udocker_result = {}
    try:
        step("run the stack with real Docker Compose")
        docker_result = _run_stack(docker_project, None, "docker")

        step("run the same stack with compose-overlay and udocker")
        udocker_result = _run_stack(
            udocker_project, udocker_data, "udocker"
        )
    finally:
        os.environ.pop("COMPOSE_PROFILES", None)
        _docker_compose(
            docker_project, "down", "-v", "--remove-orphans"
        )
        _app_manager(udocker_project, udocker_data, "down")

    return docker_result, udocker_result


def test_dependency_results_match(runtime_results):
    docker, udocker = runtime_results
    assert {
        name: udocker["files"][name] for name in DEPENDENCY_FILES
    } == {
        name: docker["files"][name] for name in DEPENDENCY_FILES
    }


def test_stored_files_match(runtime_results):
    docker, udocker = runtime_results
    assert {
        name: udocker["files"][name] for name in STORAGE_FILES
    } == {
        name: docker["files"][name] for name in STORAGE_FILES
    }
    assert udocker["local_data"] == docker["local_data"]


def test_resolver_configuration_matches(runtime_results):
    docker, udocker = runtime_results
    assert {
        name: resolver_settings(udocker["files"][name])
        for name in RESOLVER_FILES
    } == {
        name: resolver_settings(docker["files"][name])
        for name in RESOLVER_FILES
    }


def test_process_limits_match(runtime_results):
    docker, udocker = runtime_results
    assert {
        name: udocker["files"][name] for name in LIMIT_FILES
    } == {
        name: docker["files"][name] for name in LIMIT_FILES
    }


def test_services_are_available(runtime_results):
    docker, udocker = runtime_results
    assert udocker["container"] == docker["container"] is True
    assert {
        name: udocker["files"][name] for name in SERVICE_FILES
    } == {
        name: docker["files"][name] for name in SERVICE_FILES
    }


CADDY_SOURCE = (
    Path(__file__).resolve().parent
    / "integration"
    / "whoami-caddy-parity"
)
WHOAMI_IMAGE = "traefik/whoami:latest"
CADDY_IMAGE = "caddy:2-alpine"
CADDY_DOCKER_IMAGE = "lucaslorentz/caddy-docker-proxy:2.9"


def _stage_caddy(
    base: Path,
    whoami_port: int,
    caddy_port: int,
) -> Path:
    project = base / "whoami-caddy"
    shutil.copytree(CADDY_SOURCE, project)
    compose = project / "compose.yaml"
    text = compose.read_text(encoding="utf-8")
    text = text.replace("${WHOAMI_PORT}", str(whoami_port))
    text = text.replace("${CADDY_PORT}", str(caddy_port))
    compose.write_text(text, encoding="utf-8")
    return project


def _ensure_docker_image(image: str) -> None:
    inspected = subprocess.run(
        ["docker", "image", "inspect", image],
        capture_output=True,
        text=True,
    )
    if inspected.returncode == 0:
        return
    pulled = subprocess.run(
        ["docker", "pull", image], capture_output=True, text=True
    )
    if pulled.returncode != 0:
        pytest.fail(f"could not pull {image}: {pulled.stderr}")


def _ensure_udocker_image(image: str) -> None:
    listed = subprocess.run(
        ["udocker", "images"], capture_output=True, text=True
    )
    if listed.returncode == 0 and (
        image in listed.stdout or image.split(":", 1)[0] in listed.stdout
    ):
        return
    pulled = subprocess.run(
        ["udocker", "pull", image], capture_output=True, text=True
    )
    if pulled.returncode != 0:
        pytest.fail(f"could not pull {image}: {pulled.stderr}")


def _app_manager_backend(
    project: Path, data: Path, backend: str, *args: str
) -> int:
    return cli.main(
        [
            "-C",
            str(project),
            "--compose-command",
            backend,
            "--data",
            str(data),
            *args,
        ]
    )


def _wait_for_url(url: str, headers=None) -> str:
    deadline = time.monotonic() + 120
    last_error = None
    while time.monotonic() < deadline:
        request = urllib.request.Request(url, headers=headers or {})
        try:
            with urllib.request.urlopen(request, timeout=2) as response:
                body = response.read().decode("utf-8", "replace")
                if response.status == 200 and body:
                    return body
        except (OSError, urllib.error.URLError) as exc:
            last_error = exc
        time.sleep(0.5)
    pytest.fail(f"{url} did not answer through caddy: {last_error}")


def _run_udocker_caddy_stack(project: Path, data: Path) -> str:
    caddyfile = project / "Caddyfile"
    os.environ["COMPOSE_PROFILES"] = "file"
    up = _app_manager_backend(
        project,
        data,
        "udocker",
        "--caddy",
        str(caddyfile),
        "up",
    )
    assert up == 0
    return caddyfile.read_text(encoding="utf-8")


def _stop_udocker_caddy_stack(project: Path, data: Path) -> None:
    os.environ["COMPOSE_PROFILES"] = "file"
    _app_manager_backend(
        project,
        data,
        "udocker",
        "--caddy",
        str(project / "Caddyfile"),
        "down",
    )


def _run_docker_caddy_stack(project: Path) -> None:
    assert _docker_compose(
        project, "up", "-d", profiles="labels"
    ) == 0


def _stop_docker_caddy_stack(project: Path) -> None:
    _docker_compose(
        project, "down", "-v", "--remove-orphans", profiles="labels"
    )


def test_caddy_routing_matches_docker(tmp_path):
    if shutil.which("udocker") is None:
        pytest.skip("udocker is not installed")

    whoami_port = _free_port()
    caddy_port = _free_port()
    while caddy_port == whoami_port:
        caddy_port = _free_port()

    docker_project = _stage_caddy(
        tmp_path / "docker", whoami_port, caddy_port
    )
    udocker_project = _stage_caddy(
        tmp_path / "udocker", whoami_port, caddy_port
    )
    udocker_data = tmp_path / "udocker-data"

    _ensure_docker_image(WHOAMI_IMAGE)
    _ensure_docker_image(CADDY_DOCKER_IMAGE)
    _ensure_udocker_image(WHOAMI_IMAGE)
    _ensure_udocker_image(CADDY_IMAGE)

    headers = {"X-Compose-Overlay-Test": "caddy"}
    url = f"http://127.0.0.1:{caddy_port}/"

    try:
        step("route through labels-driven caddy with Docker Compose")
        _run_docker_caddy_stack(docker_project)
        docker_body = _wait_for_url(url, headers)
        _stop_docker_caddy_stack(docker_project)

        step("route through generated Caddyfile with udocker")
        udocker_caddy = _run_udocker_caddy_stack(
            udocker_project, udocker_data
        )
        udocker_body = _wait_for_url(url, headers)

        step("check caddy routing and forwarded requests match")
        assert f":{caddy_port} {{" in udocker_caddy
        assert (
            f"reverse_proxy 127.0.0.1:{whoami_port}"
            in udocker_caddy
        )
        for body in (docker_body, udocker_body):
            assert "Hostname" in body
            assert "X-Forwarded-For" in body
            assert "X-Compose-Overlay-Test: caddy" in body
    finally:
        os.environ.pop("COMPOSE_PROFILES", None)
        _stop_docker_caddy_stack(docker_project)
        _stop_udocker_caddy_stack(udocker_project, udocker_data)
