"""Integration scenarios for udocker with a real whoami service.

The same test runs on the current host. Locally, the documented container
command runs pytest inside an image that has udocker installed; CI runs pytest
directly on the runner.

Skipped when udocker is unavailable or COMPOSE_OVERLAY_INTEGRATION=0 is set.
"""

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
from steps import step

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parent.parent
INTEGRATION_DIR = ROOT / "tests" / "integration"
WHOAMI_IMAGE = "traefik/whoami:latest"
CADDY_IMAGE = "caddy:2-alpine"


@pytest.fixture(scope="module", autouse=True)
def _integration_environment() -> None:
    disabled = os.environ.get(
        "COMPOSE_OVERLAY_INTEGRATION", "1"
    ).strip().lower()
    if disabled in {"0", "false", "no", "off"}:
        pytest.skip(
            "integration tests disabled by COMPOSE_OVERLAY_INTEGRATION"
        )
    if os.name != "posix":
        pytest.skip("the integration tests need a POSIX host")
    if shutil.which("udocker") is None:
        pytest.skip("udocker is not installed")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _stage_project(tmp_path: Path, name: str, **ports: int) -> Path:
    project = tmp_path / name
    project.mkdir()
    text = (INTEGRATION_DIR / name / "compose.yaml").read_text(
        encoding="utf-8"
    )
    for key, value in ports.items():
        text = text.replace(f"${{{key}}}", str(value))
    (project / "compose.yaml").write_text(text, encoding="utf-8")
    return project


def _ensure_image(image: str) -> None:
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
        detail = (pulled.stderr or pulled.stdout).strip()
        pytest.fail(f"could not pull {image}: {detail}")


def _wait_for(url: str, *, headers=None, timeout: float = 60.0) -> str:
    deadline = time.monotonic() + timeout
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
    pytest.fail(f"{url} did not answer: {last_error}")


def _app_manager(project: Path, data: Path, *args: str) -> int:
    return cli.main(
        [
            "-C",
            str(project),
            "--compose-command",
            "udocker",
            "--data",
            str(data),
            *args,
        ]
    )


def test_container_execution_with_udocker(tmp_path):
    step("pick a free localhost port")
    port = _free_port()

    step("stage the whoami compose file with that port")
    project = _stage_project(tmp_path, "whoami", WHOAMI_PORT=port)
    data = tmp_path / "data"

    step("make sure the whoami image is available")
    _ensure_image(WHOAMI_IMAGE)

    step("deploy the stack through udocker")
    try:
        assert _app_manager(project, data, "up") == 0

        step("wait for whoami to answer")
        body = _wait_for(f"http://127.0.0.1:{port}/")

        step("check the response came from whoami")
        assert "Hostname" in body
    finally:
        step("stop the udocker stack")
        _app_manager(project, data, "down")


def test_caddy_label_routing(tmp_path):
    step("pick free localhost ports for whoami and caddy")
    whoami_port = _free_port()
    caddy_port = _free_port()
    while caddy_port == whoami_port:
        caddy_port = _free_port()

    step("stage the whoami-caddy compose file with those ports")
    project = _stage_project(
        tmp_path,
        "whoami-caddy",
        WHOAMI_PORT=whoami_port,
        CADDY_PORT=caddy_port,
    )
    data = tmp_path / "data"
    caddyfile = project / "Caddyfile"

    step("make sure both images are available")
    _ensure_image(WHOAMI_IMAGE)
    _ensure_image(CADDY_IMAGE)

    step("deploy the stack with caddy routing")
    try:
        assert (
            _app_manager(
                project,
                data,
                "--caddy",
                str(caddyfile),
                "up",
            )
            == 0
        )

        step("check the labels generated the expected caddy site")
        text = caddyfile.read_text(encoding="utf-8")
        assert f":{caddy_port} {{" in text
        assert f"reverse_proxy 127.0.0.1:{whoami_port}" in text

        step("wait for caddy to route a marked request to whoami")
        body = _wait_for(
            f"http://127.0.0.1:{caddy_port}/",
            headers={"X-Compose-Overlay-Test": "caddy"},
        )

        step("check the request passed through caddy to whoami")
        assert "Hostname" in body
        assert "X-Forwarded-For" in body
        assert "X-Compose-Overlay-Test: caddy" in body
    finally:
        step("stop the udocker stack")
        _app_manager(
            project,
            data,
            "--caddy",
            str(caddyfile),
            "down",
        )
