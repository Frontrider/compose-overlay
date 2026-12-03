from app_manager.project import Project, load_compose_document
from app_manager.udocker_compose import ComposeConfig
from steps import step


def test_multi_file_merge_uses_compose_rules(tmp_path):
    base = tmp_path / "compose.yaml"
    base.write_text(
        """\
services:
  app:
    image: busybox
    command: ["sh", "-c", "echo base"]
    environment:
      A: one
      B: base
    ports:
      - "8080:80"
    volumes:
      - shared:/data
      - cache:/cache
volumes:
  shared:
  cache:
  other:
  logs:
""",
        encoding="utf-8",
    )
    override = tmp_path / "override.yaml"
    override.write_text(
        """\
services:
  app:
    command: ["sh", "-c", "echo override"]
    environment:
      B: override
      C: three
    ports:
      - target: 80
        published: 8080
        protocol: tcp
    volumes:
      - other:/data
      - logs:/logs
""",
        encoding="utf-8",
    )
    project = Project(
        directory=tmp_path,
        compose_file=base,
        compose_files=(base, override),
    )

    step("merge the two compose files")
    app = load_compose_document(project)["services"]["app"]

    step("check command, environment, ports and volumes")
    assert app["command"] == ["sh", "-c", "echo override"]
    assert app["environment"] == {
        "A": "one",
        "B": "override",
        "C": "three",
    }
    assert app["ports"] == [
        {"target": 80, "published": 8080, "protocol": "tcp"}
    ]
    assert app["volumes"] == [
        "other:/data",
        "cache:/cache",
        "logs:/logs",
    ]


def test_multi_file_logging_merge_follows_driver_rules(tmp_path):
    base = tmp_path / "compose.yaml"
    base.write_text(
        """\
services:
  same:
    image: busybox
    logging:
      driver: json-file
      options:
        max-size: 10m
        labels: base
  changed:
    image: busybox
    logging:
      driver: json-file
      options:
        max-size: 10m
        labels: base
""",
        encoding="utf-8",
    )
    override = tmp_path / "override.yaml"
    override.write_text(
        """\
services:
  same:
    logging:
      options:
        max-file: "3"
        labels: app
  changed:
    logging:
      driver: local
      options:
        max-file: "3"
""",
        encoding="utf-8",
    )
    project = Project(
        directory=tmp_path,
        compose_file=base,
        compose_files=(base, override),
    )

    step("merge two files with compatible and incompatible log drivers")
    services = load_compose_document(project)["services"]

    step("check options merge for the compatible driver")
    assert services["same"]["logging"] == {
        "driver": "json-file",
        "options": {
            "max-size": "10m",
            "labels": "app",
            "max-file": "3",
        },
    }

    step("check a driver change replaces the whole logging block")
    assert services["changed"]["logging"] == {
        "driver": "local",
        "options": {"max-file": "3"},
    }


def test_project_and_engine_share_yaml_and_environment_loading(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("GREETING", "hello")
    compose = tmp_path / "compose.yaml"
    compose.write_text(
        """\
services:
  app:
    image: busybox
    environment:
      GREETING: ${GREETING}
""",
        encoding="utf-8",
    )
    project = Project(
        directory=tmp_path,
        compose_file=compose,
        project_name="demo",
    )

    step("load the document through the planning path")
    planning = load_compose_document(project)

    step("load the same document through the engine path")
    engine = ComposeConfig(
        [compose],
        project_name="demo",
        project_directory=tmp_path,
    )

    step("check both paths see the same interpolated value")
    assert planning["services"]["app"]["environment"]["GREETING"] == "hello"
    assert engine.services["app"]["environment"]["GREETING"] == "hello"
