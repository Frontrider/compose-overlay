import json
import os
import subprocess

import pytest

from app_manager import backend as backend_module
from app_manager import cli
from app_manager import volumes as volumes_module
from app_manager.backends import COMPOSE_ENV, BackendError, ComposeBackend
from app_manager.project import normalize_project_name
from app_manager.stats import (
    ContainerInfo,
    ContainerStats,
    ContainersReport,
    MachineUsage,
)
from app_manager.volumes import MAPPING_FILENAME, STATE_DIR, VOLUMES_DIR
from compose_files import compose_text, stage_project
from steps import step


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch, tmp_path):
    monkeypatch.delenv(cli.PATH_ENV, raising=False)
    monkeypatch.delenv(COMPOSE_ENV, raising=False)
    monkeypatch.delenv("COMPOSE_OVERLAY_DATA", raising=False)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))


@pytest.fixture
def compose_dir(tmp_path, monkeypatch):
    (tmp_path / "compose.yaml").write_text("services: {}\n", encoding="utf-8")
    monkeypatch.setattr(
        cli,
        "resolve_backend",
        lambda spec=None: ComposeBackend(("docker", "compose"), kind="docker"),
    )
    return tmp_path


def test_up_dry_run(compose_dir, capsys):
    step("set up a compose folder")
    step("run compose-overlay up with build in dry-run mode")
    code = cli.main(["-C", str(compose_dir), "up", "--build", "--dry-run"])

    step("check that the planned compose command includes the build flag")
    assert code == 0
    out = capsys.readouterr().out.strip()
    assert out.startswith("docker compose -f ")
    assert out.endswith("up -d --build")


def test_down_dry_run_with_volumes(compose_dir, capsys):
    step("set up a compose folder")
    step("run compose-overlay down with volumes in dry-run mode")
    code = cli.main(["down", "-v", "-C", str(compose_dir), "--dry-run"])

    step("check that the planned down command removes volumes")
    assert code == 0
    assert capsys.readouterr().out.strip().endswith("down --volumes")


def test_path_before_command(compose_dir, capsys):
    step("set up a compose folder")
    step("run up with the compose path placed before the command")
    code = cli.main([str(compose_dir), "up", "--dry-run"])

    step("check that the path was accepted and up was planned")
    assert code == 0
    assert capsys.readouterr().out.strip().endswith("up -d")


def test_project_name_and_file(compose_dir, capsys):
    step("add a custom compose file")
    other = compose_dir / "custom.yml"
    other.write_text("services: {}\n", encoding="utf-8")

    step("run up with a custom compose file and project name")
    code = cli.main(
        [
            "-C",
            str(compose_dir),
            "-f",
            "custom.yml",
            "--project-name",
            "demo",
            "up",
            "--dry-run",
        ]
    )

    step("check that both the custom file and project name appear in the command")
    assert code == 0
    out = capsys.readouterr().out
    assert "custom.yml" in out
    assert "--project-name demo" in out


def test_multiple_compose_files_are_forwarded(compose_dir, capsys):
    step("create a base and an override compose file")
    override = compose_dir / "override.yml"
    override.write_text("services: {}\n", encoding="utf-8")

    step("run up with both files in dry-run mode")
    code = cli.main(
        [
            "-C",
            str(compose_dir),
            "-f",
            "compose.yaml",
            "-f",
            "override.yml",
            "up",
            "--dry-run",
        ]
    )

    step("check both files were forwarded")
    assert code == 0
    out = capsys.readouterr().out
    assert out.split().count("-f") == 2
    assert "override.yml" in out


def test_compose_file_environment_list_is_used(compose_dir, monkeypatch, capsys):
    step("create an override compose file")
    override = compose_dir / "override.yml"
    override.write_text("services: {}\n", encoding="utf-8")

    step("point COMPOSE_FILE at both files")
    monkeypatch.setenv(
        "COMPOSE_FILE",
        f"compose.yaml{os.pathsep}override.yml",
    )

    step("run up in dry-run mode")
    code = cli.main(["-C", str(compose_dir), "up", "--dry-run"])

    step("check both files were forwarded")
    assert code == 0
    out = capsys.readouterr().out
    assert out.split().count("-f") == 2
    assert "override.yml" in out


def test_global_flags_work_after_command(compose_dir, capsys):
    step("set up a compose folder")
    step("run up with global flags placed after the command")
    code = cli.main(["up", "-C", str(compose_dir), "--dry-run", "--verbose"])

    step("check that up was planned and the selected backend was reported")
    assert code == 0
    captured = capsys.readouterr()
    assert "up -d" in captured.out
    assert "backend: docker compose" in captured.err


def test_services_are_passed_through(compose_dir, capsys):
    step("set up a compose folder")
    step("run up naming two services")
    code = cli.main(["up", "-C", str(compose_dir), "--dry-run", "web", "worker"])

    step("check that both service names were passed to the backend")
    assert code == 0
    assert capsys.readouterr().out.strip().endswith("up -d web worker")


def test_double_dash_passthrough(compose_dir, capsys):
    step("set up a compose folder")
    step("run up passing extra flags after a double dash")
    code = cli.main(
        ["up", "-C", str(compose_dir), "--dry-run", "--", "--pull", "always"]
    )

    step("check that the extra flags were forwarded unchanged")
    assert code == 0
    assert capsys.readouterr().out.strip().endswith("up -d --pull always")


def test_attach_keeps_foreground(compose_dir, capsys):
    step("set up a compose folder")
    step("run up in attach mode in dry-run mode")
    code = cli.main(["up", "-C", str(compose_dir), "--attach", "--dry-run"])

    step("check that the planned command stays in the foreground")
    assert code == 0
    assert capsys.readouterr().out.strip().endswith("up")


def test_path_from_environment(compose_dir, monkeypatch, capsys):
    step("set the compose path through the environment")
    monkeypatch.setenv(cli.PATH_ENV, str(compose_dir))

    step("run up without passing a path")
    step("check that the environment path was used")
    assert cli.main(["up", "--dry-run"]) == 0
    assert capsys.readouterr().out.strip().endswith("up -d")


def test_path_given_twice_is_rejected(compose_dir):
    step("set up a compose folder")
    step("run up passing the compose path twice")
    step("check that the duplicate path is rejected")
    with pytest.raises(SystemExit) as info:
        cli.main([str(compose_dir), "up", "-C", str(compose_dir)])

    assert info.value.code == 2


def test_command_is_required():
    step("run compose-overlay without a command")
    step("check that a missing command is rejected")
    with pytest.raises(SystemExit) as info:
        cli.main([])

    assert info.value.code == 2


def test_missing_compose_file_returns_error(tmp_path, capsys):
    step("use an empty folder with no compose file")
    step("run up in the empty folder")
    code = cli.main(["-C", str(tmp_path), "up"])

    step("check that the missing compose file is reported")
    assert code == 2
    assert "no compose file found" in capsys.readouterr().err


def test_invalid_project_name_returns_error(compose_dir, capsys):
    step("set up a compose folder")
    step("run up with an invalid project name")
    code = cli.main(["-C", str(compose_dir), "--project-name", "Bad Name", "up"])

    step("check that the invalid project name is reported")
    assert code == 2
    assert "invalid project name" in capsys.readouterr().err


def test_backend_error_returns_error(compose_dir, monkeypatch, capsys):
    def fail(spec=None):
        raise BackendError("no compose command found")

    step("make backend resolution fail")
    monkeypatch.setattr(cli, "resolve_backend", fail)

    step("run up with a broken backend")
    code = cli.main(["-C", str(compose_dir), "up"])

    step("check that the backend error is reported")
    assert code == 2
    assert "no compose command found" in capsys.readouterr().err


def test_udocker_backend_dry_run(compose_dir, monkeypatch, capsys):
    step("select the udocker compose backend")
    monkeypatch.setattr(
        cli,
        "resolve_backend",
        lambda spec=None: ComposeBackend(("udocker-compose",), kind="udocker-compose"),
    )

    step("run up in dry-run mode")
    code = cli.main(["-C", str(compose_dir), "up", "--dry-run"])

    step("check that the udocker compose command was planned")
    assert code == 0
    out = capsys.readouterr().out.strip()
    assert out.startswith("udocker-compose -f ")
    assert out.endswith("up -d")


def test_docker_include_is_left_to_docker(compose_dir, capsys):
    step("create a compose file that includes a base file")
    base = compose_dir / "base.yml"
    base.write_text("services: {}\n", encoding="utf-8")
    (compose_dir / "compose.yaml").write_text(
        "include:\n  - base.yml\nservices: {}\n", encoding="utf-8"
    )

    step("run up with the docker backend in dry-run mode")
    code = cli.main(["-C", str(compose_dir), "up", "--dry-run"])

    out = capsys.readouterr().out.strip()
    step("check that the include file was left for docker to expand")
    assert code == 0
    assert out.split().count("-f") == 1
    assert str(base.resolve()) not in out


def test_udocker_include_files_are_forwarded(compose_dir, monkeypatch, capsys):
    step("create a compose file that includes a base file")
    base = compose_dir / "base.yml"
    base.write_text("services: {}\n", encoding="utf-8")
    (compose_dir / "compose.yaml").write_text(
        "include:\n  - base.yml\nservices: {}\n", encoding="utf-8"
    )
    step("select the udocker backend")
    monkeypatch.setattr(cli, "resolve_backend", lambda spec=None: udocker_backend())

    step("run up in dry-run mode")
    code = cli.main(["-C", str(compose_dir), "up", "--dry-run"])

    out = capsys.readouterr().out.strip()
    step("check that both compose files were forwarded")
    assert code == 0
    assert out.split().count("-f") == 2
    assert str(base.resolve()) in out
    assert out.endswith("up -d")


CADDY_COMPOSE = """\
services:
  app:
    image: app
    labels:
      caddy: blog.example.com
      caddy.reverse_proxy: 127.0.0.1:9000
"""


def test_up_writes_caddy_config(compose_dir, monkeypatch, tmp_path):
    step("create a compose file with caddy labels")
    (compose_dir / "compose.yaml").write_text(CADDY_COMPOSE, encoding="utf-8")
    target = tmp_path / "blog.caddy"
    monkeypatch.setattr(
        backend_module.subprocess,
        "run",
        lambda argv, cwd=None: subprocess.CompletedProcess(argv, 0),
    )

    step("run up with --caddy")
    code = cli.main(["-C", str(compose_dir), "--caddy", str(target), "up"])

    step("check the caddy file was generated")
    assert code == 0
    assert target.exists()
    assert "blog.example.com {" in target.read_text(encoding="utf-8")

    step("run down with --caddy")
    code = cli.main(["-C", str(compose_dir), "--caddy", str(target), "down"])

    step("check the generated caddy file was removed")
    assert code == 0
    assert not target.exists()


def test_caddy_dry_run_does_not_write(compose_dir, tmp_path):
    step("create a compose file with caddy labels")
    (compose_dir / "compose.yaml").write_text(CADDY_COMPOSE, encoding="utf-8")
    target = tmp_path / "blog.caddy"

    step("run up in dry-run mode with --caddy")
    code = cli.main(
        ["-C", str(compose_dir), "--caddy", str(target), "up", "--dry-run"]
    )

    step("check that no caddy file was written")
    assert code == 0
    assert not target.exists()


def test_stats_command_prints_one_container(compose_dir, monkeypatch, capsys):
    step("build a stats result for one container")
    report = ContainerStats(
        "blog-web-1", "0.42%", "12.34MiB / 1GiB", "1.21%"
    )
    monkeypatch.setattr(
        cli,
        "collect_container_stats",
        lambda container, backend: report,
    )

    step("run stats for that container")
    code = cli.main(["-C", str(compose_dir), "stats", "blog-web-1"])

    step("check the JSON output contains only container stats")
    assert code == 0
    data = json.loads(capsys.readouterr().out)
    assert set(data) == {"container", "cpu", "memory", "memory_percent"}
    assert data["container"] == "blog-web-1"
    assert data["cpu"] == "0.42%"


def test_stats_requires_a_container(compose_dir):
    step("run stats without a container argument")
    step("check that the missing container is rejected")
    with pytest.raises(SystemExit) as info:
        cli.main(["-C", str(compose_dir), "stats"])

    assert info.value.code == 2


def test_ps_command_prints_json(compose_dir, monkeypatch, capsys):
    step("build a container listing for one service")
    report = ContainersReport(
        "blog",
        (
            ContainerInfo(
                "web", "blog-web-1", "cid1", "running"
            ),
        ),
    )
    monkeypatch.setattr(
        cli,
        "collect_containers",
        lambda project, backend, services=(): report,
    )

    step("run the ps command")
    code = cli.main(["-C", str(compose_dir), "ps"])

    step("check the JSON listing contains the container")
    assert code == 0
    data = json.loads(capsys.readouterr().out)
    assert data == {
        "project": "blog",
        "containers": [
            {
                "service": "web",
                "container": "blog-web-1",
                "id": "cid1",
                "state": "running",
            }
        ],
    }


def test_usage_command_does_not_need_a_compose_file(
    tmp_path, monkeypatch, capsys
):
    step("build a whole-machine usage result")
    usage = MachineUsage(
        cpu_percent=12.5,
        memory_used_bytes=1_000,
        memory_total_bytes=4_000,
        memory_used_percent=25.0,
    )
    monkeypatch.setattr(cli, "collect_machine_usage", lambda: usage)

    step("run usage in a folder without a compose file")
    code = cli.main(["-C", str(tmp_path), "usage"])

    step("check the JSON output contains only machine usage")
    assert code == 0
    data = json.loads(capsys.readouterr().out)
    assert data == {
        "cpu_percent": 12.5,
        "memory_used_bytes": 1_000,
        "memory_total_bytes": 4_000,
        "memory_used_percent": 25.0,
    }


def test_udocker_choice_is_forwarded(compose_dir, monkeypatch):
    seen = {}

    def resolve(spec=None):
        seen["spec"] = spec
        return ComposeBackend(("udocker-compose",), kind="udocker-compose")

    step("select the udocker backend and record the requested choice")
    monkeypatch.setattr(cli, "resolve_backend", resolve)

    step("run up asking for the udocker compose command")
    code = cli.main(
        ["-C", str(compose_dir), "--compose-command", "udocker", "up", "--dry-run"]
    )

    step("check that the udocker choice was forwarded")
    assert code == 0
    assert seen["spec"] == "udocker"


VOLUME_COMPOSE = """\
services:
  db:
    image: postgres
    volumes:
      - db_data:/var/lib/postgresql/data
volumes:
  db_data:
"""


def udocker_backend():
    return ComposeBackend(("udocker-compose",), kind="udocker-compose")


def write_volume_compose(directory):
    (directory / "compose.yaml").write_text(VOLUME_COMPOSE, encoding="utf-8")


def test_udocker_up_prepares_volume_links(compose_dir, monkeypatch, tmp_path):
    step("create a compose file with one named volume")
    write_volume_compose(compose_dir)
    data = (tmp_path / "data").resolve()
    step("select the udocker backend and stub out compose runs")
    monkeypatch.setattr(cli, "resolve_backend", lambda spec=None: udocker_backend())
    calls = {}

    def fake_run(argv, cwd=None):
        calls["argv"] = list(argv)
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(backend_module.subprocess, "run", fake_run)

    step("run up with the udocker backend")
    code = cli.main(["-C", str(compose_dir), "--data", str(data), "up"])

    project_key = normalize_project_name(compose_dir.resolve().name)
    volume_path = (
        data / VOLUMES_DIR / project_key / "db_data"
    ).resolve()
    mapping = json.loads((data / MAPPING_FILENAME).read_text())

    step("check that the volume mapping and link were prepared")
    assert code == 0
    assert mapping["volumes"][f"{project_key}_db_data"] == str(volume_path)
    assert (compose_dir / STATE_DIR / VOLUMES_DIR).is_symlink()
    assert (compose_dir / "compose.yaml").read_text() == VOLUME_COMPOSE
    assert calls["argv"][calls["argv"].index("-f") + 1] == str(
        (compose_dir / "compose.yaml").resolve()
    )


def test_udocker_dry_run_does_not_write_volume_data(
    compose_dir, monkeypatch, tmp_path, capsys
):
    step("create a compose file with one named volume")
    write_volume_compose(compose_dir)
    data = (tmp_path / "data").resolve()
    step("select the udocker backend")
    monkeypatch.setattr(cli, "resolve_backend", lambda spec=None: udocker_backend())

    step("run up in dry-run mode with verbose output")
    code = cli.main(
        [
            "up",
            "-C",
            str(compose_dir),
            "--data",
            str(data),
            "--dry-run",
            "--verbose",
        ]
    )

    captured = capsys.readouterr()
    step("check that no volume data was written")
    assert code == 0
    assert not data.exists()
    assert not (compose_dir / STATE_DIR).exists()
    assert (
        str((compose_dir / "compose.yaml").resolve()) in captured.out
    )
    assert "volume " in captured.err
    assert "not written" in captured.err


def test_docker_up_does_not_touch_volume_data(compose_dir, tmp_path, capsys):
    step("create a compose file with one named volume")
    write_volume_compose(compose_dir)
    data = (tmp_path / "data").resolve()

    step("run up with the docker backend in dry-run mode")
    code = cli.main(["-C", str(compose_dir), "--data", str(data), "up", "--dry-run"])

    captured = capsys.readouterr()
    step("check that no volume data was written")
    assert code == 0
    assert not data.exists()
    assert not (compose_dir / STATE_DIR).exists()
    assert str((compose_dir / "compose.yaml").resolve()) in captured.out


def test_udocker_down_does_not_prepare_volumes(
    compose_dir, monkeypatch, tmp_path, capsys
):
    step("create a compose file with one named volume")
    write_volume_compose(compose_dir)
    data = (tmp_path / "data").resolve()
    step("select the udocker backend")
    monkeypatch.setattr(cli, "resolve_backend", lambda spec=None: udocker_backend())

    step("run down in dry-run mode")
    code = cli.main(
        ["down", "-C", str(compose_dir), "--data", str(data), "--dry-run"]
    )

    step("check that down did not prepare any volume data")
    assert code == 0
    assert not data.exists()
    assert not (compose_dir / STATE_DIR).exists()
    assert capsys.readouterr().out.strip().endswith("down")


def test_udocker_data_folder_from_environment(
    compose_dir, monkeypatch, tmp_path, capsys
):
    step("create a compose file with one named volume")
    write_volume_compose(compose_dir)
    data = (tmp_path / "env-data").resolve()
    step("set the data folder through the environment and select udocker")
    monkeypatch.setenv("COMPOSE_OVERLAY_DATA", str(data))
    monkeypatch.setattr(cli, "resolve_backend", lambda spec=None: udocker_backend())

    step("run up in dry-run mode with verbose output")
    code = cli.main(["-C", str(compose_dir), "up", "--dry-run", "--verbose"])

    step("check that the environment data folder was reported")
    assert code == 0
    assert str(data) in capsys.readouterr().err
    assert not data.exists()


def test_udocker_bad_volume_map_fails_up(
    compose_dir, monkeypatch, tmp_path, capsys
):
    step("create a compose file with one named volume")
    write_volume_compose(compose_dir)
    data = (tmp_path / "data").resolve()
    step("write a corrupt volume map and select udocker")
    data.mkdir()
    (data / MAPPING_FILENAME).write_text("{", encoding="utf-8")
    monkeypatch.setattr(cli, "resolve_backend", lambda spec=None: udocker_backend())

    step("run up in dry-run mode")
    code = cli.main(["-C", str(compose_dir), "--data", str(data), "up", "--dry-run"])

    step("check that the unreadable volume map is reported")
    assert code == 2
    assert "cannot read volume map" in capsys.readouterr().err


EXTERNAL_COMPOSE = """\
services:
  db:
    image: postgres
    volumes:
      - shared:/var/lib/postgresql/data
volumes:
  shared:
    external: true
    name: existing
"""


def test_udocker_external_volume_requires_mapping(
    compose_dir, monkeypatch, tmp_path, capsys
):
    step("create a compose file with an external volume")
    (compose_dir / "compose.yaml").write_text(EXTERNAL_COMPOSE, encoding="utf-8")
    data = (tmp_path / "data").resolve()
    step("select the udocker backend")
    monkeypatch.setattr(cli, "resolve_backend", lambda spec=None: udocker_backend())

    step("run up in dry-run mode without a mapping")
    code = cli.main(["-C", str(compose_dir), "--data", str(data), "up", "--dry-run"])

    step("check that the missing external mapping is reported")
    assert code == 2
    assert "has no entry" in capsys.readouterr().err
    assert not data.exists()


def test_udocker_external_volume_can_be_mapped(
    compose_dir, monkeypatch, tmp_path, capsys
):
    step("create a compose file with an external volume")
    (compose_dir / "compose.yaml").write_text(EXTERNAL_COMPOSE, encoding="utf-8")
    data = (tmp_path / "data").resolve()
    step("write a mapping for the external volume and select udocker")
    data.mkdir()
    external = (tmp_path / "external").resolve()
    external.mkdir()
    (data / MAPPING_FILENAME).write_text(
        json.dumps({"version": 1, "volumes": {"existing": str(external)}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(cli, "resolve_backend", lambda spec=None: udocker_backend())

    step("run up in dry-run mode with verbose output")
    code = cli.main(
        [
            "up",
            "-C",
            str(compose_dir),
            "--data",
            str(data),
            "--dry-run",
            "--verbose",
        ]
    )

    captured = capsys.readouterr()
    step("check that the mapped external volume was reported")
    assert code == 0
    assert "volume existing:" in captured.err
    assert str(external) in captured.err
    assert not (compose_dir / STATE_DIR).exists()


SECRET_COMPOSE = """\
services:
  app:
    image: app
    secrets:
      - db_password
secrets:
  db_password:
    file: ./secrets/db.txt
"""


def test_udocker_up_registers_secret_files(compose_dir, monkeypatch, tmp_path):
    step("create a compose file with one file-based secret")
    (compose_dir / "secrets").mkdir()
    source = compose_dir / "secrets" / "db.txt"
    source.write_text("hunter2", encoding="utf-8")
    (compose_dir / "compose.yaml").write_text(SECRET_COMPOSE, encoding="utf-8")
    data = (tmp_path / "data").resolve()
    step("select the udocker backend and stub out compose runs")
    monkeypatch.setattr(cli, "resolve_backend", lambda spec=None: udocker_backend())
    calls = {}

    def fake_run(argv, cwd=None):
        calls["argv"] = list(argv)
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(backend_module.subprocess, "run", fake_run)

    step("run up with the udocker backend")
    code = cli.main(["-C", str(compose_dir), "--data", str(data), "up"])

    project_key = normalize_project_name(compose_dir.resolve().name)
    mapping = json.loads((data / "secrets.json").read_text())
    step("check that the secret was registered in the mapping")
    assert code == 0
    assert mapping["secrets"][f"{project_key}_db_password"] == str(
        source.resolve()
    )
    assert calls["argv"][calls["argv"].index("-f") + 1] == str(
        (compose_dir / "compose.yaml").resolve()
    )


def test_docker_up_ignores_secret_files(compose_dir, tmp_path):
    step("create a compose file with one file-based secret")
    (compose_dir / "secrets").mkdir()
    (compose_dir / "secrets" / "db.txt").write_text(
        "hunter2", encoding="utf-8"
    )
    (compose_dir / "compose.yaml").write_text(SECRET_COMPOSE, encoding="utf-8")
    data = (tmp_path / "data").resolve()

    step("run up with the docker backend in dry-run mode")
    code = cli.main(["-C", str(compose_dir), "--data", str(data), "up", "--dry-run"])

    step("check that no secret data was written")
    assert code == 0
    assert not data.exists()
    assert not (compose_dir / STATE_DIR).exists()


def test_udocker_dry_run_does_not_write_secret_files(
    compose_dir, monkeypatch, tmp_path, capsys
):
    step("create a compose file with one file-based secret")
    (compose_dir / "secrets").mkdir()
    source = compose_dir / "secrets" / "db.txt"
    source.write_text("hunter2", encoding="utf-8")
    (compose_dir / "compose.yaml").write_text(SECRET_COMPOSE, encoding="utf-8")
    data = (tmp_path / "data").resolve()
    step("select the udocker backend")
    monkeypatch.setattr(cli, "resolve_backend", lambda spec=None: udocker_backend())

    step("run up in dry-run mode with verbose output")
    code = cli.main(
        [
            "up",
            "-C",
            str(compose_dir),
            "--data",
            str(data),
            "--dry-run",
            "--verbose",
        ]
    )

    captured = capsys.readouterr()
    step("check that the secret file was left untouched")
    assert code == 0
    assert not data.exists()
    assert not (compose_dir / STATE_DIR).exists()
    assert "secret " in captured.err
    assert "not written" in captured.err
    assert source.read_text(encoding="utf-8") == "hunter2"


TMPFS_COMPOSE = """\
services:
  app:
    image: app
    volumes:
      - cache:/cache
volumes:
  cache:
    driver: local
    driver_opts:
      type: tmpfs
      device: tmpfs
      o: size=64m
"""


def test_udocker_down_cleans_tmpfs_volumes(compose_dir, monkeypatch, tmp_path):
    step("create a tmpfs compose file and select the udocker backend")
    (compose_dir / "compose.yaml").write_text(TMPFS_COMPOSE, encoding="utf-8")
    data = (tmp_path / "data").resolve()
    temp_root = (tmp_path / "system-temp").resolve()
    monkeypatch.setattr(volumes_module, "_tmpfs_root", lambda: temp_root)
    monkeypatch.setattr(cli, "resolve_backend", lambda spec=None: udocker_backend())
    monkeypatch.setattr(
        backend_module.subprocess,
        "run",
        lambda argv, cwd=None: subprocess.CompletedProcess(argv, 0),
    )

    step("run up to create the tmpfs volume")
    assert cli.main(["-C", str(compose_dir), "--data", str(data), "up"]) == 0

    project_key = normalize_project_name(compose_dir.resolve().name)
    path = (temp_root / project_key / "cache").resolve()
    slot = data / VOLUMES_DIR / project_key / "cache"
    step("check that the tmpfs data folder was created and linked")
    assert path.is_dir()
    assert slot.is_symlink()

    step("run down and check that the tmpfs data was removed")
    assert cli.main(["-C", str(compose_dir), "--data", str(data), "down"]) == 0

    assert not path.exists()
    assert not slot.exists()
    assert not slot.is_symlink()


def test_udocker_up_resets_tmpfs_volumes(compose_dir, monkeypatch, tmp_path):
    step("create a tmpfs compose file and select the udocker backend")
    (compose_dir / "compose.yaml").write_text(TMPFS_COMPOSE, encoding="utf-8")
    data = (tmp_path / "data").resolve()
    temp_root = (tmp_path / "system-temp").resolve()
    monkeypatch.setattr(volumes_module, "_tmpfs_root", lambda: temp_root)
    monkeypatch.setattr(cli, "resolve_backend", lambda spec=None: udocker_backend())
    monkeypatch.setattr(
        backend_module.subprocess,
        "run",
        lambda argv, cwd=None: subprocess.CompletedProcess(argv, 0),
    )

    step("run up to create the tmpfs volume")
    assert cli.main(["-C", str(compose_dir), "--data", str(data), "up"]) == 0

    project_key = normalize_project_name(compose_dir.resolve().name)
    path = (temp_root / project_key / "cache").resolve()
    slot = data / VOLUMES_DIR / project_key / "cache"
    (path / "sentinel").write_text("old", encoding="utf-8")

    step("run up again to reset the tmpfs volume")
    assert cli.main(["-C", str(compose_dir), "--data", str(data), "up"]) == 0

    step("check that the old tmpfs data was cleared and the link kept")
    assert path.is_dir()
    assert not (path / "sentinel").exists()
    assert slot.is_symlink()


def test_udocker_up_no_recreate_keeps_tmpfs_data(
    compose_dir, monkeypatch, tmp_path
):
    step("create a tmpfs compose file and select the udocker backend")
    (compose_dir / "compose.yaml").write_text(TMPFS_COMPOSE, encoding="utf-8")
    data = (tmp_path / "data").resolve()
    temp_root = (tmp_path / "system-temp").resolve()
    monkeypatch.setattr(volumes_module, "_tmpfs_root", lambda: temp_root)
    monkeypatch.setattr(cli, "resolve_backend", lambda spec=None: udocker_backend())
    monkeypatch.setattr(
        backend_module.subprocess,
        "run",
        lambda argv, cwd=None: subprocess.CompletedProcess(argv, 0),
    )

    step("run up to create the tmpfs volume")
    assert cli.main(["-C", str(compose_dir), "--data", str(data), "up"]) == 0

    project_key = normalize_project_name(compose_dir.resolve().name)
    path = (temp_root / project_key / "cache").resolve()
    (path / "sentinel").write_text("old", encoding="utf-8")

    step("run up again with no-recreate")
    assert (
        cli.main(
            [
                "up",
                "-C",
                str(compose_dir),
                "--data",
                str(data),
                "--",
                "--no-recreate",
            ]
        )
        == 0
    )

    step("check that the tmpfs data was preserved")
    assert (path / "sentinel").read_text(encoding="utf-8") == "old"


@pytest.mark.parametrize(
    ("name", "expected"),
    (
        ("cli/empty", "services: {}"),
        ("cli/caddy", "caddy.reverse_proxy: 127.0.0.1:9000"),
        ("cli/include", "base.yml"),
        ("cli/volume", "db_data:"),
        ("cli/external_volume", "external: true"),
        ("cli/secret", "db_password:"),
        ("cli/tmpfs", "o: size=64m"),
    ),
)
def test_cli_compose_fixtures_are_readable(name, expected):
    step(f"read the compose fixture {name}")
    assert expected in compose_text(name)


def test_include_fixture_stages_main_and_base(compose_dir, monkeypatch, capsys):
    step("stage a compose fixture with an included base file")
    stage_project("cli/include", compose_dir)
    base = compose_dir / "base.yml"
    monkeypatch.setattr(cli, "resolve_backend", lambda spec=None: udocker_backend())

    step("run up in dry-run mode with the staged include fixture")
    code = cli.main(["-C", str(compose_dir), "up", "--dry-run"])

    step("check that the staged include files were forwarded")
    assert code == 0
    assert str(base.resolve()) in capsys.readouterr().out


def test_caddy_fixture_dry_run_does_not_write(compose_dir, tmp_path, capsys):
    step("load a compose fixture with caddy labels")
    (compose_dir / "compose.yaml").write_text(
        compose_text("cli/caddy"), encoding="utf-8"
    )
    target = tmp_path / "blog.caddy"

    step("run up in dry-run mode with the staged caddy fixture")
    code = cli.main(
        ["-C", str(compose_dir), "--caddy", str(target), "up", "--dry-run"]
    )

    step("check that the fixture loaded and no caddy file was written")
    assert code == 0
    assert not target.exists()
