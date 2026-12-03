from __future__ import annotations

import os
import shutil
import socket
import subprocess
import time
import uuid
from pathlib import Path

import pytest

from app_manager import cli
from app_manager.project import normalize_project_name
from steps import step

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parent.parent
SOURCE = ROOT / "tests" / "integration" / "all-features"
BUSYBOX_IMAGE = "busybox:latest"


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
        pytest.fail(f"could not pull {image}: {pulled.stderr}")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _stage(base: Path, http_port: int) -> Path:
    project = base / f"all-features-{uuid.uuid4().hex[:8]}"
    shutil.copytree(SOURCE, project)
    for path in project.rglob("*"):
        if path.is_file() and path.suffix in {".yaml", ".yml"}:
            text = path.read_text(encoding="utf-8")
            path.write_text(
                text.replace("${HTTP_PORT}", str(http_port)),
                encoding="utf-8",
            )
    out = project / "out"
    out.mkdir(exist_ok=True)
    (out / "index.html").write_text(
        "service-name-ok\n", encoding="utf-8"
    )
    os.chmod(out, 0o777)
    return project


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


def _wait_file(path: Path, timeout: float = 120.0) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.is_file() and path.stat().st_size:
            return path.read_text(encoding="utf-8")
        time.sleep(0.25)
    pytest.fail(f"{path} was not written")


def _wait_lines(path: Path, count: int, timeout: float = 120.0) -> list[str]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.is_file():
            lines = path.read_text(encoding="utf-8").splitlines()
            if len(lines) >= count:
                return lines
        time.sleep(0.25)
    pytest.fail(f"{path} did not reach {count} lines")


def test_all_supported_features_end_to_end(tmp_path):
    disabled = os.environ.get(
        "COMPOSE_OVERLAY_INTEGRATION", "1"
    ).strip().lower()
    if disabled in {"0", "false", "no", "off"}:
        pytest.skip("integration tests disabled")
    if os.name != "posix":
        pytest.skip("the integration tests need a POSIX host")
    if shutil.which("udocker") is None:
        pytest.skip("udocker is not installed")

    base = tmp_path / "all-features"
    project = _stage(base, _free_port())
    data = base / "data"
    _ensure_image(BUSYBOX_IMAGE)
    os.environ["COMPOSE_PROFILES"] = "extra"

    try:
        step("bring up the all-features stack")
        assert _app_manager(project, data, "up") == 0

        step("check command, entrypoint and environment behavior")
        assert _wait_file(project / "out" / "command") == "command\n"
        assert _wait_file(project / "out" / "entrypoint") == "entrypoint\n"
        assert _wait_file(project / "out" / "environment") == "hello"
        assert _wait_file(project / "out" / "environment_list") == "list"
        assert _wait_file(project / "out" / "env_file") == "from-file"
        assert _wait_file(project / "out" / "dotenv") == "from-dotenv"

        step("check container-level settings")
        assert _wait_file(project / "out" / "working_dir") == "/tmp\n"
        assert _wait_file(project / "out" / "user") == "1000\n"
        assert _wait_file(project / "out" / "hostname") == "feature-host"

        step("check host, link and resolver mappings")
        assert "feature-extra" in _wait_file(
            project / "out" / "extra_hosts"
        )
        assert "feature-db" in _wait_file(
            project / "out" / "external_links"
        )
        resolver = _wait_file(project / "out" / "dns")
        assert "nameserver 1.1.1.1" in resolver
        assert "nameserver 8.8.8.8" in resolver
        assert "search example.test" in resolver
        assert "options ndots:2" in resolver

        step("check the configured process limit")
        assert _wait_file(project / "out" / "ulimits") == "256\n"

        step("check rotating service logs")
        log_dir = project / ".udocker-compose" / "logs"
        rotated = _wait_file(log_dir / "logging.log.1")
        assert "0123456789abcdef" in rotated
        assert (log_dir / "logging.log").stat().st_size <= 2048
        assert (log_dir / "logging.log.1").stat().st_size <= 2048
        assert not (log_dir / "logging.log.2").exists()

        step("check dependency ordering and completed dependency")
        assert _wait_lines(project / "out" / "depends_on", 2) == [
            "first",
            "second",
        ]
        assert _wait_file(project / "out" / "completed_after") == "init\n"

        step("check health-gated dependency")
        assert _wait_file(project / "out" / "health_dep") == "health\n"

        step("check bind, named, local and anonymous volumes")
        assert _wait_file(project / "out" / "bind") == "bind\n"
        assert _wait_file(project / "out" / "anonymous") == "anonymous\n"
        assert _wait_file(project / "out" / "local_tmpfs") == "tmp\n"
        assert _wait_file(project / "out" / "local_bind") == "bind\n"
        assert (project / "local-data" / "value").read_text(
            encoding="utf-8"
        ) == "bind\n"
        key = normalize_project_name(project.name)
        assert _wait_file(
            data / "volumes" / key / "feature_data" / "named"
        ) == "named\n"

        step("check secrets, configs and includes")
        assert _wait_file(project / "out" / "secret") == "hunter2\n"
        assert _wait_file(project / "out" / "config") == "listen = true\n"
        assert _wait_file(project / "out" / "include") == "include\n"

        step("check container_name and service-name networking")
        assert (
            subprocess.run(
                ["udocker", "inspect", "all_features_named_container"],
                capture_output=True,
            ).returncode
            == 0
        )
        assert "service-name-ok" in _wait_file(project / "out" / "network")

        step("check tmpfs, extends and profiles")
        assert _wait_file(project / "out" / "tmpfs_service") == "tmpfs\n"
        assert _wait_file(project / "out" / "extends") == "app"
        assert _wait_file(project / "out" / "profile_extra") == "extra\n"

        step("check restart policy")
        assert _wait_lines(project / "out" / "restart", 2)[:2] == [
            "restart",
            "restart",
        ]

        step("check stop signal startup")
        assert _wait_file(project / "out" / "stop_started") == "started\n"
    finally:
        step("stop the all-features stack")
        _app_manager(project, data, "down")
        os.environ.pop("COMPOSE_PROFILES", None)

    step("check the configured stop signal ran during shutdown")
    assert _wait_file(project / "out" / "stop") == "stop\n"
