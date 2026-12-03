"""Integration coverage for the supported compose features.

One shared udocker stack exercises the observable service features. Separate
stacks cover profiles and tmpfs cleanup.
"""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import tempfile
import time
import uuid
from pathlib import Path

import pytest

from app_manager import cli
from app_manager import volumes as volumes_module
from app_manager.project import normalize_project_name
from steps import step

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parent.parent
INTEGRATION_DIR = ROOT / "tests" / "integration"
BUSYBOX_IMAGE = "busybox:latest"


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


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _stage(name: str, base: Path, **values: object) -> Path:
    project = base / f"project-{uuid.uuid4().hex[:8]}"
    shutil.copytree(INTEGRATION_DIR / name, project)
    for path in project.rglob("*.yaml"):
        text = path.read_text(encoding="utf-8")
        for key, value in values.items():
            text = text.replace(f"${{{key}}}", str(value))
        path.write_text(text, encoding="utf-8")
    out = project / "out"
    out.mkdir(exist_ok=True)
    os.chmod(out, 0o777)
    return project


def _wait_file(path: Path, timeout: float = 60.0) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.is_file() and path.stat().st_size:
            return path.read_text(encoding="utf-8")
        time.sleep(0.25)
    pytest.fail(f"{path} was not written")


def _wait_lines(path: Path, count: int, timeout: float = 60.0) -> list[str]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.is_file():
            lines = path.read_text(encoding="utf-8").splitlines()
            if len(lines) >= count:
                return lines
        time.sleep(0.25)
    pytest.fail(f"{path} did not reach {count} lines")


@pytest.fixture(scope="module")
def feature_stack(tmp_path_factory):
    base = tmp_path_factory.mktemp("features")
    http_port = _free_port()
    project = _stage("features", base, HTTP_PORT=http_port)
    (project / "out" / "index.html").write_text(
        "service-name-ok\n", encoding="utf-8"
    )
    data = base / "data"
    _ensure_image(BUSYBOX_IMAGE)

    step("deploy the feature compose stack through udocker")
    assert _app_manager(project, data, "up") == 0
    try:
        yield project, data
    finally:
        step("stop the feature compose stack")
        _app_manager(project, data, "down")


def test_command(feature_stack):
    project, _ = feature_stack
    step("check the command output")
    assert _wait_file(project / "out" / "command") == "command\n"


def test_entrypoint(feature_stack):
    project, _ = feature_stack
    step("check the entrypoint output")
    assert _wait_file(project / "out" / "entrypoint") == "entrypoint\n"


def test_environment(feature_stack):
    project, _ = feature_stack
    step("check the environment value")
    assert _wait_file(project / "out" / "environment") == "hello"


def test_env_file(feature_stack):
    project, _ = feature_stack
    step("check the env_file value")
    assert _wait_file(project / "out" / "env_file") == "from-file"


def test_working_dir(feature_stack):
    project, _ = feature_stack
    step("check the working directory")
    assert _wait_file(project / "out" / "working_dir") == "/tmp\n"


def test_user(feature_stack):
    project, _ = feature_stack
    step("check the container user id")
    assert _wait_file(project / "out" / "user") == "1000\n"


def test_hostname(feature_stack):
    project, _ = feature_stack
    step("check the HOSTNAME environment value")
    assert _wait_file(project / "out" / "hostname") == "feature-host"


def test_extra_hosts(feature_stack):
    project, _ = feature_stack
    step("check the extra host entry")
    text = _wait_file(project / "out" / "extra_hosts")
    assert "feature-extra" in text
    assert "1.2.3.4" in text


def test_external_links(feature_stack):
    project, _ = feature_stack
    step("check the external link alias")
    assert "feature-db" in _wait_file(project / "out" / "external_links")


def test_depends_on(feature_stack):
    project, _ = feature_stack
    step("check the dependency start order")
    assert _wait_lines(project / "out" / "depends_on", 2) == [
        "first",
        "second",
    ]


def test_bind_volume(feature_stack):
    project, _ = feature_stack
    step("check the bind-mounted output")
    assert _wait_file(project / "out" / "bind") == "bind\n"


def test_named_volume(feature_stack):
    project, data = feature_stack
    key = normalize_project_name(project.name)
    path = data / "volumes" / key / "feature_data" / "named"
    step("check the named volume data")
    assert _wait_file(path) == "named\n"


def test_secret(feature_stack):
    project, _ = feature_stack
    step("check the mounted secret")
    assert _wait_file(project / "out" / "secret") == "hunter2\n"


def test_config(feature_stack):
    project, _ = feature_stack
    step("check the mounted config")
    assert _wait_file(project / "out" / "config") == "listen = true\n"


def test_include(feature_stack):
    project, _ = feature_stack
    step("check the included service output")
    assert _wait_file(project / "out" / "include") == "include\n"


def test_container_name(feature_stack):
    step("check the configured container name")
    result = subprocess.run(
        ["udocker", "inspect", "feature_named_container"],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


def test_service_name_resolution(feature_stack):
    project, _ = feature_stack
    step("check service-name resolution through /etc/hosts")
    try:
        text = _wait_file(project / "out" / "network")
    except BaseException:
        log_dir = project / ".udocker-compose" / "logs"
        for name in ("network_client", "network_server"):
            log = log_dir / f"{name}.log"
            if log.exists():
                print(f"--- {name}.log ---")
                print(log.read_text(encoding="utf-8", errors="replace"))
        raise
    assert "service-name-ok" in text


def test_profiles(tmp_path, monkeypatch):
    base = tmp_path / "profiles"
    project = _stage("features-profiles", base)
    data = base / "data"
    _ensure_image(BUSYBOX_IMAGE)

    step("bring up without enabling the extra profile")
    monkeypatch.delenv("COMPOSE_PROFILES", raising=False)
    try:
        assert _app_manager(project, data, "up") == 0
        assert _wait_file(project / "out" / "always") == "always\n"
        assert not (project / "out" / "extra").exists()
    finally:
        _app_manager(project, data, "down")

    step("bring up with the extra profile enabled")
    monkeypatch.setenv("COMPOSE_PROFILES", "extra")
    try:
        assert _app_manager(project, data, "up") == 0
        assert _wait_file(project / "out" / "extra") == "extra\n"
    finally:
        _app_manager(project, data, "down")


def test_unhealthy_dependency_stops_startup(tmp_path):
    base = tmp_path / "health-fail"
    project = _stage("features-health-fail", base)
    data = base / "data"
    _ensure_image(BUSYBOX_IMAGE)

    try:
        step("bring up a stack whose dependency never becomes healthy")
        code = _app_manager(project, data, "up")

        step("check startup fails and the dependent service did not start")
        assert code != 0
        assert not (project / "out" / "health_dep").exists()
    finally:
        step("clean up the failed stack")
        _app_manager(project, data, "down")


def test_completed_dependency_starts_dependent(tmp_path):
    base = tmp_path / "completed"
    project = _stage("features-completed", base)
    data = base / "data"
    _ensure_image(BUSYBOX_IMAGE)

    try:
        step("bring up a stack with a completed dependency")
        assert _app_manager(project, data, "up") == 0

        step("check the dependency finished before the dependent started")
        assert _wait_file(project / "out" / "after") == "init\n"
    finally:
        step("stop the completed-dependency fixture")
        _app_manager(project, data, "down")


def test_failed_completed_dependency_stops_startup(tmp_path):
    base = tmp_path / "completed-fail"
    project = _stage("features-completed-fail", base)
    data = base / "data"
    _ensure_image(BUSYBOX_IMAGE)

    try:
        step("bring up a stack whose dependency exits nonzero")
        code = _app_manager(project, data, "up")

        step("check startup fails and the dependent service did not start")
        assert code != 0
        assert not (project / "out" / "after_failed").exists()
    finally:
        step("clean up the failed completed-dependency fixture")
        _app_manager(project, data, "down")


def test_extends(tmp_path):
    base = tmp_path / "extends"
    project = _stage("extends", base)
    data = base / "data"
    _ensure_image(BUSYBOX_IMAGE)

    try:
        step("bring up the extends fixture")
        assert _app_manager(project, data, "up") == 0

        step("check cross-file inheritance, path rebasing and environment")
        assert _wait_file(project / "out" / "extends_file") == (
            "from-base-env\n"
        )
        assert (project / "common" / "data" / "probe").read_text(
            encoding="utf-8"
        ) == "from-base-env\n"

        step("check recursive same-file extends")
        assert _wait_file(project / "out" / "extends_recursive") == (
            "recursive\n"
        )
    finally:
        step("stop the extends fixture")
        _app_manager(project, data, "down")


def test_volume_copy_up(tmp_path):
    base = tmp_path / "copyup"
    project = _stage("features-copyup", base)
    data = base / "data"
    _ensure_image(BUSYBOX_IMAGE)
    key = normalize_project_name(project.name)
    volume_path = data / "volumes" / key / "copy_data"

    try:
        step("bring up the volume copy-up fixture")
        assert _app_manager(project, data, "up") == 0

        step("check the image contents were copied into the empty volume")
        assert _wait_file(project / "out" / "copyup") == "copied\n"
        assert _wait_file(volume_path / "passwd")

        step("check copy-up does not overwrite a non-empty volume")
        (volume_path / "passwd").write_text("changed\n", encoding="utf-8")
        assert _app_manager(project, data, "down") == 0
        assert _app_manager(project, data, "up") == 0
        assert (volume_path / "passwd").read_text(
            encoding="utf-8"
        ) == "changed\n"
    finally:
        step("stop the volume copy-up fixture")
        _app_manager(project, data, "down")


def test_anonymous_volume(tmp_path):
    base = tmp_path / "anonymous"
    project = _stage("features-anonymous", base)
    data = base / "data"
    _ensure_image(BUSYBOX_IMAGE)
    volume_root = project / ".udocker-compose" / "anonymous"

    try:
        step("bring up the anonymous-volume fixture")
        assert _app_manager(project, data, "up") == 0
        assert _wait_file(project / "out" / "anonymous") == "anonymous\n"

        step("check the anonymous volume is backed by a managed directory")
        values = list(volume_root.rglob("value"))
        assert values
        assert values[0].read_text(encoding="utf-8") == "anonymous\n"
    finally:
        step("stop the anonymous-volume fixture")
        _app_manager(project, data, "down")

    assert not volume_root.exists()


def test_service_tmpfs(tmp_path, capfd):
    base = tmp_path / "tmpfs-service"
    project = _stage("features-tmpfs-service", base)
    data = base / "data"
    _ensure_image(BUSYBOX_IMAGE)
    key = normalize_project_name(project.name)
    tmp_root = (
        Path(tempfile.gettempdir()) / "compose-overlay" / key / ".tmpfs"
    )

    try:
        step("bring up the service-level tmpfs fixture")
        assert _app_manager(project, data, "up") == 0
        assert _wait_file(project / "out" / "tmpfs_service") == (
            "tmpfs\nrun\n"
        )
    finally:
        step("stop the service-level tmpfs fixture")
        _app_manager(project, data, "down")

    captured = capfd.readouterr()
    assert "options 'size=1m' are not enforced" in captured.out + captured.err
    assert not tmp_root.exists()


def test_tmpfs_cleanup(tmp_path, monkeypatch):
    base = tmp_path / "tmpfs"
    project = _stage("features-tmpfs", base)
    data = base / "data"
    temp_root = (base / "system-temp").resolve()
    monkeypatch.setattr(volumes_module, "_tmpfs_root", lambda: temp_root)
    _ensure_image(BUSYBOX_IMAGE)

    key = normalize_project_name(project.name)
    path = temp_root / key / "cache" / "data"
    slot = data / "volumes" / key / "cache"

    try:
        step("bring up the tmpfs fixture")
        assert _app_manager(project, data, "up") == 0
        assert _wait_file(path) == "tmp\n"
        assert slot.is_symlink()
    finally:
        step("stop the tmpfs fixture")
        _app_manager(project, data, "down")

    assert not path.exists()
    assert not slot.is_symlink()


def test_restart_policy(tmp_path):
    base = tmp_path / "restart"
    project = _stage("features-restart", base)
    data = base / "data"
    _ensure_image(BUSYBOX_IMAGE)

    try:
        step("bring up the restart fixture")
        assert _app_manager(project, data, "up") == 0
        lines = _wait_lines(project / "out" / "restart", 2)
        assert lines[:2] == ["restart", "restart"]
    finally:
        step("stop the restart fixture")
        _app_manager(project, data, "down")


def test_stop_signal(tmp_path):
    base = tmp_path / "stop"
    project = _stage("features-stop", base)
    data = base / "data"
    _ensure_image(BUSYBOX_IMAGE)

    try:
        step("bring up the stop-signal fixture")
        assert _app_manager(project, data, "up") == 0
        assert _wait_file(project / "out" / "started") == "started\n"
    finally:
        step("stop the fixture with its configured signal")
        _app_manager(project, data, "down")

    assert _wait_file(project / "out" / "stop") == "stop\n"


def test_healthcheck(tmp_path, capfd):
    base = tmp_path / "health"
    project = _stage("features-health", base)
    data = base / "data"
    _ensure_image(BUSYBOX_IMAGE)

    try:
        step("bring up the healthcheck fixture")
        assert _app_manager(project, data, "up") == 0
        assert _wait_file(project / "out" / "health_dep") == "health\n"
    finally:
        step("stop the healthcheck fixture")
        _app_manager(project, data, "down")

    captured = capfd.readouterr()
    assert "Health check passed" in captured.out + captured.err
