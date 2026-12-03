import json

from app_manager import stats as stats_module
from app_manager.backend import ComposeBackend
from app_manager.project import Project
from app_manager.stats import (
    ContainerStats,
    MachineUsage,
    collect_container_stats,
    collect_containers,
    collect_machine_usage,
)
from compose_files import compose_text
from steps import step


def write_project(tmp_path, text, name="demo"):
    compose = tmp_path / "compose.yaml"
    compose.write_text(text, encoding="utf-8")
    return Project(directory=tmp_path, compose_file=compose, project_name=name)


def test_udocker_container_listing_returns_empty_details(tmp_path):
    step("create a project with two services")
    project = write_project(
        tmp_path,
        """\
services:
  web:
    image: nginx
  db:
    image: postgres
""",
    )
    backend = ComposeBackend(("udocker-compose",), kind="udocker-compose")

    step("list the stack without a Docker backend")
    report = collect_containers(project, backend)

    step("check every service is listed with empty details")
    assert [row.service for row in report.containers] == ["web", "db"]
    assert all(row.container is None for row in report.containers)
    assert all(row.id is None for row in report.containers)
    assert all(row.state is None for row in report.containers)


def test_docker_container_listing_is_parsed(tmp_path, monkeypatch):
    step("create a project with two services")
    project = write_project(
        tmp_path,
        """\
services:
  web:
    image: nginx
  db:
    image: postgres
""",
    )
    backend = ComposeBackend(("docker", "compose"), kind="docker")
    monkeypatch.setattr(stats_module, "which", lambda name: "/usr/bin/docker")

    def fake_run(argv, directory):
        if "ps" in argv:
            return "cid1\ncid2\n"
        if "inspect" in argv:
            return json.dumps(
                [
                    {
                        "Id": "cid1",
                        "Name": "/blog-web-1",
                        "State": {"Status": "running"},
                        "Config": {
                            "Labels": {
                                "com.docker.compose.service": "web"
                            }
                        },
                    },
                    {
                        "Id": "cid2",
                        "Name": "/blog-db-1",
                        "State": {"Status": "exited"},
                        "Config": {
                            "Labels": {
                                "com.docker.compose.service": "db"
                            }
                        },
                    },
                ]
            )
        return None

    monkeypatch.setattr(stats_module, "_run", fake_run)

    step("list the stack through Docker")
    report = collect_containers(project, backend)

    step("check the container names and states were parsed")
    assert [row.service for row in report.containers] == ["web", "db"]
    assert report.containers[0].container == "blog-web-1"
    assert report.containers[0].id == "cid1"
    assert report.containers[0].state == "running"
    assert report.containers[1].container == "blog-db-1"
    assert report.containers[1].state == "exited"


def test_docker_listing_falls_back_when_ps_fails(tmp_path, monkeypatch):
    step("create a project with one service")
    project = write_project(
        tmp_path,
        "services:\n  web:\n    image: nginx\n",
    )
    backend = ComposeBackend(("docker", "compose"), kind="docker")
    monkeypatch.setattr(stats_module, "which", lambda name: "/usr/bin/docker")
    monkeypatch.setattr(stats_module, "_run", lambda argv, directory: None)

    step("list the stack when Docker cannot be read")
    report = collect_containers(project, backend)

    step("check the service is still listed with empty details")
    assert report.containers[0].service == "web"
    assert report.containers[0].container is None
    assert report.containers[0].state is None


def test_service_filter_on_listing(tmp_path):
    step("create a project with two services")
    project = write_project(
        tmp_path,
        """\
services:
  web:
    image: nginx
  db:
    image: postgres
""",
    )
    backend = ComposeBackend(("udocker-compose",), kind="udocker-compose")

    step("list only the db service")
    report = collect_containers(project, backend, ("db",))

    step("check only the requested service is listed")
    assert [row.service for row in report.containers] == ["db"]


def test_unknown_service_filter_returns_nothing(tmp_path):
    step("create a project with one service")
    project = write_project(
        tmp_path,
        "services:\n  web:\n    image: nginx\n",
    )
    backend = ComposeBackend(("udocker-compose",), kind="udocker-compose")

    step("list a service that is not in the project")
    report = collect_containers(project, backend, ("missing",))

    step("check nothing is returned")
    assert report.containers == ()


def test_container_stats_are_parsed(monkeypatch):
    step("make a Docker backend available")
    backend = ComposeBackend(("docker", "compose"), kind="docker")
    monkeypatch.setattr(stats_module, "which", lambda name: "/usr/bin/docker")
    monkeypatch.setattr(
        stats_module,
        "_run",
        lambda argv, directory: json.dumps(
            {
                "ID": "cid1",
                "Name": "blog-web-1",
                "CPUPerc": "0.42%",
                "MemUsage": "12.34MiB / 1GiB",
                "MemPerc": "1.21%",
            }
        )
        + "\n",
    )

    step("read stats for one container")
    report = collect_container_stats("blog-web-1", backend)

    step("check the metrics were parsed for that container")
    assert report == ContainerStats(
        container="blog-web-1",
        cpu="0.42%",
        memory="12.34MiB / 1GiB",
        memory_percent="1.21%",
    )


def test_container_stats_are_empty_for_udocker():
    step("use a udocker backend")
    backend = ComposeBackend(("udocker-compose",), kind="udocker-compose")

    step("read stats for one container")
    report = collect_container_stats("blog-web-1", backend)

    step("check the container is named and its metrics are empty")
    assert report == ContainerStats("blog-web-1")


def test_container_stats_are_empty_when_read_fails(monkeypatch):
    step("make a Docker backend available")
    backend = ComposeBackend(("docker", "compose"), kind="docker")
    monkeypatch.setattr(stats_module, "which", lambda name: "/usr/bin/docker")
    monkeypatch.setattr(stats_module, "_run", lambda argv, directory: None)

    step("read stats when Docker cannot be read")
    report = collect_container_stats("blog-web-1", backend)

    step("check the metrics stay empty")
    assert report == ContainerStats("blog-web-1")


def test_stopped_container_values_become_empty(monkeypatch):
    step("make a Docker backend available")
    backend = ComposeBackend(("docker", "compose"), kind="docker")
    monkeypatch.setattr(stats_module, "which", lambda name: "/usr/bin/docker")
    monkeypatch.setattr(
        stats_module,
        "_run",
        lambda argv, directory: json.dumps(
            {
                "ID": "cid1",
                "Name": "blog-web-1",
                "CPUPerc": "--",
                "MemUsage": "--",
                "MemPerc": "--",
            }
        )
        + "\n",
    )

    step("read stats for a container that reports no values")
    report = collect_container_stats("blog-web-1", backend)

    step("check the dashes are returned as empty values")
    assert report.cpu is None
    assert report.memory is None
    assert report.memory_percent is None


def test_machine_usage_reads_cpu_and_memory(monkeypatch):
    step("make the machine readers return known values")
    monkeypatch.setattr(stats_module, "_read_cpu_percent", lambda: 12.5)
    monkeypatch.setattr(
        stats_module, "_read_memory", lambda: (1_000, 4_000, 25.0)
    )

    step("read whole-machine usage")
    usage = collect_machine_usage()

    step("check the machine values are present")
    assert usage == MachineUsage(
        cpu_percent=12.5,
        memory_used_bytes=1_000,
        memory_total_bytes=4_000,
        memory_used_percent=25.0,
    )


def test_machine_usage_empty_when_proc_is_unavailable(monkeypatch):
    step("make the machine readers unavailable")
    monkeypatch.setattr(stats_module, "_read_cpu_percent", lambda: None)
    monkeypatch.setattr(
        stats_module, "_read_memory", lambda: (None, None, None)
    )

    step("read whole-machine usage without a readable source")
    usage = collect_machine_usage()

    step("check every machine value stays empty")
    assert usage == MachineUsage()


def test_cpu_percent_is_calculated_from_samples():
    step("calculate CPU use from two counter samples")
    percent = stats_module._cpu_percent((100, 200), (100, 220))

    step("check the busy share is 100 percent")
    assert percent == 100.0

    step("calculate CPU use with half the delta idle")
    percent = stats_module._cpu_percent((100, 200), (110, 220))

    step("check the busy share is 50 percent")
    assert percent == 50.0


def test_meminfo_parsing_converts_kibibytes_to_bytes():
    step("parse a small meminfo sample")
    info = stats_module._parse_meminfo(
        ["MemTotal: 1000 kB\n", "MemAvailable: 400 kB\n"]
    )

    step("check the values are converted to bytes")
    assert info == {"MemTotal": 1_024_000, "MemAvailable": 409_600}


def test_machine_usage_and_container_stats_are_separate():
    step("build one machine usage result and one container result")
    machine = MachineUsage(
        cpu_percent=1.0,
        memory_used_bytes=2,
        memory_total_bytes=3,
        memory_used_percent=4.0,
    )
    container = ContainerStats(
        container="blog-web-1",
        cpu="0.1%",
        memory="1MiB / 2MiB",
        memory_percent="0.2%",
    )

    step("check the two result shapes have no fields in common")
    assert set(machine.to_dict()).isdisjoint(container.to_dict())
    assert "container" not in machine.to_dict()
    assert "cpu" not in machine.to_dict()
    assert "memory" not in machine.to_dict()
    assert "services" not in machine.to_dict()
    assert "cpu_percent" not in container.to_dict()
    assert "memory_total_bytes" not in container.to_dict()
    assert "containers" not in container.to_dict()


def test_fixture_two_services_lists_every_service(tmp_path):
    step("load the two-service compose fixture")
    project = write_project(tmp_path, compose_text("stats/two_services"))
    backend = ComposeBackend(("udocker-compose",), kind="udocker-compose")

    step("list the stack from the fixture")
    report = collect_containers(project, backend)

    step("check both fixture services are listed")
    assert [row.service for row in report.containers] == ["web", "db"]


def test_fixture_one_service_is_listed(tmp_path):
    step("load the one-service compose fixture")
    project = write_project(tmp_path, compose_text("stats/one_service"))
    backend = ComposeBackend(("udocker-compose",), kind="udocker-compose")

    step("list the stack from the fixture")
    report = collect_containers(project, backend)

    step("check the fixture service is listed")
    assert [row.service for row in report.containers] == ["web"]
