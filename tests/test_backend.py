import subprocess
import sys
from dataclasses import replace

import pytest

from app_manager import backend as backend_module
from app_manager import backends as backends_module
from app_manager.backend import (
    BackendError,
    ComposeBackend,
    ComposeRunner,
    DownOptions,
    UpOptions,
    build_down_argv,
    build_up_argv,
    compose_global_args,
)
from app_manager.backends import docker as docker_backend
from app_manager.backends import resolve_backend
from app_manager.backends import udocker as udocker_backend
from app_manager.project import Project
from compose_files import compose_text
from steps import step


@pytest.fixture(autouse=True)
def clean_compose_env(monkeypatch):
    monkeypatch.delenv(backends_module.COMPOSE_ENV, raising=False)
    monkeypatch.delenv(udocker_backend.UDOCKER_ENV, raising=False)


def fake_which(paths):
    return lambda name: paths.get(name)


@pytest.fixture
def project(tmp_path) -> Project:
    compose = tmp_path / "compose.yaml"
    compose.write_text("services: {}\n", encoding="utf-8")
    return Project(directory=tmp_path, compose_file=compose)


def test_global_args(tmp_path, project):
    step("build the compose global arguments for a minimal project")
    step("check the compose file and project directory flags")
    assert compose_global_args(project) == [
        "-f",
        str(project.compose_file),
        "--project-directory",
        str(tmp_path),
    ]


def test_global_args_include_name_and_env_file(tmp_path, project):
    step("create a project with a name and an env file")
    env = tmp_path / ".env"
    step("build the compose global arguments")
    args = compose_global_args(
        replace(project, project_name="demo", env_file=env)
    )

    step("check the trailing name and env-file flags")
    assert args[-4:] == ["--project-name", "demo", "--env-file", str(env)]


def test_global_args_put_expanded_files_in_order(tmp_path, project):
    step("create a project with one included compose file")
    base = tmp_path / "base.yml"

    step("build the compose global arguments")
    args = compose_global_args(
        replace(
            project,
            included_files=(base,),
            compose_files=(base, project.compose_file),
            expanded=True,
        )
    )

    step("check that the included file comes first")
    assert args[:4] == [
        "-f",
        str(base),
        "-f",
        str(project.compose_file),
    ]


def test_up_defaults_to_detached(project):
    step("build the default up arguments")
    step("check that the command detaches by default")
    assert build_up_argv(project, UpOptions()) == ["up", "-d"]


def test_up_flags_and_services(project):
    step("build the up arguments with build, wait, services and extra flags")
    args = build_up_argv(
        project,
        UpOptions(
            build=True,
            force_recreate=True,
            remove_orphans=True,
            wait=True,
            wait_timeout=30,
            services=("web", "worker"),
            extra=("--pull", "always"),
        ),
    )

    step("check the resulting command-line arguments")
    assert args == [
        "up",
        "-d",
        "--build",
        "--force-recreate",
        "--remove-orphans",
        "--wait",
        "--wait-timeout",
        "30",
        "web",
        "worker",
        "--pull",
        "always",
    ]


def test_up_attach_drops_detached_flag(project):
    step("build the up arguments in attach mode")
    step("check that the detached flag is dropped")
    assert build_up_argv(project, UpOptions(attach=True)) == ["up"]


def test_down_defaults(project):
    step("build the default down arguments")
    step("check that no optional flags are added")
    assert build_down_argv(project, DownOptions()) == ["down"]


def test_down_flags(project):
    step("build the down arguments with volumes, rmi, timeout and extra flags")
    args = build_down_argv(
        project,
        DownOptions(
            volumes=True,
            remove_orphans=True,
            rmi="local",
            timeout=5,
            extra=("--dry-run",),
        ),
    )

    step("check the resulting command-line arguments")
    assert args == [
        "down",
        "--volumes",
        "--remove-orphans",
        "--rmi",
        "local",
        "--timeout",
        "5",
        "--dry-run",
    ]


def test_auto_prefers_docker_compose_plugin(monkeypatch):
    step("install docker with the compose plugin")
    monkeypatch.setattr(
        docker_backend,
        "which",
        fake_which({"docker": "/usr/bin/docker"}),
    )
    monkeypatch.setattr(docker_backend, "compose_plugin_available", lambda docker: True)

    step("resolve the backend automatically")
    backend = resolve_backend("auto")

    step("check that the docker compose plugin is selected")
    assert backend.command == ("/usr/bin/docker", "compose")
    assert backend.kind == "docker"


def test_falls_back_to_standalone(monkeypatch):
    step("install docker without the compose plugin")
    monkeypatch.setattr(
        docker_backend,
        "which",
        fake_which(
            {"docker": "/usr/bin/docker", "docker-compose": "/usr/bin/docker-compose"}
        ),
    )
    monkeypatch.setattr(docker_backend, "compose_plugin_available", lambda docker: False)

    step("resolve the backend automatically")
    backend = resolve_backend()

    step("check that the standalone docker-compose binary is used")
    assert backend.command == ("/usr/bin/docker-compose",)
    assert backend.kind == "docker-compose"


def test_falls_back_to_udocker_compose(monkeypatch):
    step("install only udocker")
    monkeypatch.setattr(docker_backend, "which", lambda name: None)
    monkeypatch.setattr(
        udocker_backend,
        "which",
        fake_which({"udocker": "/usr/bin/udocker"}),
    )

    step("resolve the backend automatically")
    backend = resolve_backend()

    step("check that the embedded udocker compose engine is used")
    assert backend.command == (
        sys.executable,
        str(udocker_backend.EMBEDDED_PATH),
    )
    assert backend.kind == "udocker-compose"


def test_docker_compose_wins_over_udocker(monkeypatch):
    step("install docker-compose and udocker together")
    monkeypatch.setattr(
        docker_backend,
        "which",
        fake_which(
            {"docker": "/usr/bin/docker", "docker-compose": "/usr/bin/docker-compose"}
        ),
    )
    monkeypatch.setattr(docker_backend, "compose_plugin_available", lambda docker: False)

    step("resolve the backend automatically")
    step("check that docker-compose takes precedence")
    assert resolve_backend().kind == "docker-compose"


def test_no_compose_command(monkeypatch):
    step("install no compose-capable tools")
    monkeypatch.setattr(docker_backend, "which", lambda name: None)
    monkeypatch.setattr(udocker_backend, "which", lambda name: None)

    step("try to resolve a backend")
    step("check that a backend error is raised")
    with pytest.raises(BackendError, match="no compose command"):
        resolve_backend()


def test_named_backend_requires_docker(monkeypatch):
    step("install no docker binary")
    monkeypatch.setattr(docker_backend, "which", lambda name: None)

    step("request the named docker backend")
    step("check that a backend error is raised")
    with pytest.raises(BackendError, match="`docker` was not found"):
        resolve_backend("docker")


def test_named_backend_requires_plugin(monkeypatch):
    step("install docker without the compose plugin")
    monkeypatch.setattr(docker_backend, "which", lambda name: "/usr/bin/docker")
    monkeypatch.setattr(docker_backend, "compose_plugin_available", lambda docker: False)

    step("request the named docker backend")
    step("check that a backend error mentions the compose plugin")
    with pytest.raises(BackendError, match="compose plugin"):
        resolve_backend("docker")


@pytest.mark.parametrize("spec", ["udocker", "udocker-compose", "UDocker"])
def test_explicit_udocker_backend(monkeypatch, spec):
    step("install only udocker")
    monkeypatch.setattr(
        udocker_backend,
        "which",
        fake_which({"udocker": "/usr/bin/udocker"}),
    )

    step("resolve the explicitly named udocker backend")
    backend = resolve_backend(spec)

    step("check that the embedded udocker compose engine is used")
    assert backend.command == (
        sys.executable,
        str(udocker_backend.EMBEDDED_PATH),
    )
    assert backend.kind == "udocker-compose"


def test_embedded_engine_is_runnable():
    step("run the embedded engine with the help flag")
    result = subprocess.run(
        [sys.executable, str(udocker_backend.EMBEDDED_PATH), "--help"],
        capture_output=True,
        text=True,
    )

    step("check that the engine starts and identifies itself")
    assert result.returncode == 0
    assert "udocker-compose" in result.stdout


def test_udocker_backend_requires_udocker(monkeypatch):
    step("install no udocker binary")
    monkeypatch.setattr(udocker_backend, "which", lambda name: None)

    step("request the named udocker backend")
    step("check that a backend error is raised")
    with pytest.raises(BackendError, match="`udocker` was not found"):
        resolve_backend("udocker")


def test_auto_udocker_backend_requires_udocker(monkeypatch):
    step("install no compose-capable tools")
    monkeypatch.setattr(docker_backend, "which", lambda name: None)
    monkeypatch.setattr(udocker_backend, "which", lambda name: None)

    step("resolve the backend automatically")
    step("check that a backend error is raised")
    with pytest.raises(BackendError, match="no compose command found"):
        resolve_backend()


def test_udocker_binary_from_environment(monkeypatch, tmp_path):
    step("create a fake udocker executable")
    udocker = tmp_path / "udocker"
    udocker.write_text("#!/bin/sh\n", encoding="utf-8")
    udocker.chmod(0o755)

    step("point the udocker environment variable at it")
    monkeypatch.setenv(udocker_backend.UDOCKER_ENV, str(udocker))

    step("resolve the udocker backend")
    backend = resolve_backend("udocker")

    step("check that the embedded engine is used")
    assert backend.kind == "udocker-compose"
    assert backend.command == (
        sys.executable,
        str(udocker_backend.EMBEDDED_PATH),
    )


def test_custom_command_prefix(monkeypatch):
    step("make a podman compose command available")
    monkeypatch.setattr(
        backends_module,
        "is_executable",
        lambda program: program == "podman",
    )

    step("resolve a custom backend from a command prefix")
    backend = resolve_backend("podman compose")

    step("check the resulting command and backend kind")
    assert backend.command == ("podman", "compose")
    assert backend.kind == "custom"


def test_custom_executable_path():
    step("resolve a custom backend from an executable path")
    step("check that the command contains only that executable")
    assert resolve_backend(sys.executable).command == (sys.executable,)


def test_custom_command_must_exist(monkeypatch):
    step("make no custom executables available")
    monkeypatch.setattr(backends_module, "is_executable", lambda program: False)

    step("resolve an unknown custom command")
    step("check that a backend error is raised")
    with pytest.raises(BackendError, match="not found"):
        resolve_backend("definitely-not-installed compose")


def test_unbalanced_quotes_are_rejected():
    step("resolve a custom command with unbalanced quotes")
    step("check that a backend error is raised")
    with pytest.raises(BackendError, match="cannot parse"):
        resolve_backend("docker 'compose")


def test_backend_from_environment(monkeypatch):
    step("select the docker backend through the environment")
    monkeypatch.setenv(backends_module.COMPOSE_ENV, "docker")
    monkeypatch.setattr(docker_backend, "which", lambda name: "/usr/bin/docker")
    monkeypatch.setattr(docker_backend, "compose_plugin_available", lambda docker: True)

    step("resolve the backend")
    step("check that the docker compose plugin is used")
    assert resolve_backend().command == ("/usr/bin/docker", "compose")




def test_runner_dry_run_prints_command(project, capsys):
    step("create a dry-run runner for a docker compose backend")
    runner = ComposeRunner(ComposeBackend(("docker", "compose")), project, dry_run=True)

    step("run an up command")
    assert runner.run(["up", "-d"]) == 0

    step("check the printed command")
    out = capsys.readouterr().out.strip()
    assert out.startswith("docker compose -f ")
    assert out.endswith("up -d")


def test_runner_streams_and_returns_code(project, monkeypatch):
    step("fake a compose process that exits with a failure code")
    calls = {}

    class Completed:
        returncode = 7

    def fake_run(argv, cwd=None):
        calls["argv"] = argv
        calls["cwd"] = cwd
        return Completed()

    monkeypatch.setattr(backend_module.subprocess, "run", fake_run)
    runner = ComposeRunner(ComposeBackend(("docker", "compose")), project)

    step("run a down command")
    assert runner.run(["down"]) == 7

    step("check the forwarded arguments, working directory and return code")
    assert calls["argv"][:2] == ["docker", "compose"]
    assert calls["argv"][-1] == "down"
    assert calls["cwd"] == str(project.directory)


def test_runner_maps_signals_to_shell_codes(project, monkeypatch):
    step("fake a compose process killed by a signal")

    class Killed:
        returncode = -15

    monkeypatch.setattr(
        backend_module.subprocess, "run", lambda argv, cwd=None: Killed()
    )

    runner = ComposeRunner(ComposeBackend(("docker", "compose")), project)

    step("run an up command")
    step("check that the signal maps to a shell exit code")
    assert runner.run(["up"]) == 143


def test_runner_reports_missing_executable(project, monkeypatch):
    step("fake a missing compose executable")

    def boom(argv, cwd=None):
        raise FileNotFoundError(2, "No such file or directory", argv[0])

    monkeypatch.setattr(backend_module.subprocess, "run", boom)
    runner = ComposeRunner(ComposeBackend(("docker", "compose")), project)

    step("run an up command")
    step("check that a backend error is raised")
    with pytest.raises(BackendError, match="failed to run"):
        runner.run(["up"])


def test_runner_verbose_prints_command(project, monkeypatch, capsys):
    step("fake a successful compose process")
    monkeypatch.setattr(
        backend_module.subprocess,
        "run",
        lambda argv, cwd=None: subprocess.CompletedProcess(argv, 0),
    )
    step("create a verbose runner")
    runner = ComposeRunner(
        ComposeBackend(("docker", "compose")), project, verbose=True
    )

    step("run an up command")
    assert runner.run(["up", "-d"]) == 0

    step("check the command echoed to stderr")
    assert capsys.readouterr().err.startswith("+ docker compose ")


def test_fixture_project_global_args(tmp_path):
    step("load the empty compose fixture")
    compose = tmp_path / "compose.yaml"
    compose.write_text(compose_text("backend/empty"), encoding="utf-8")
    project = Project(directory=tmp_path, compose_file=compose)

    step("build the compose global arguments from the fixture")
    args = compose_global_args(project)

    step("check the fixture compose file is passed")
    assert args == [
        "-f",
        str(compose),
        "--project-directory",
        str(tmp_path),
    ]
