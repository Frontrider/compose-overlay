import pytest

from app_manager.caddy import (
    CaddyError,
    MARKER,
    prepare_caddy_config,
    remove_caddy_config,
)
from app_manager.project import Project
from compose_files import compose_text, stage_project
from steps import step


def write_project(tmp_path, text, name="demo"):
    compose = tmp_path / "compose.yaml"
    compose.write_text(text, encoding="utf-8")
    return Project(directory=tmp_path, compose_file=compose, project_name=name)


def test_basic_site_and_explicit_upstream(tmp_path):
    step("create a compose file with one caddy site")
    project = write_project(
        tmp_path,
        """\
services:
  app:
    image: app
    labels:
      caddy: blog.example.com
      caddy.reverse_proxy: 127.0.0.1:9000
""",
    )
    target = tmp_path / "caddy" / "blog.caddy"

    step("generate the caddy config")
    plan = prepare_caddy_config(project, target)

    step("check the site and directive were rendered")
    text = target.read_text(encoding="utf-8")
    assert plan.sites == ("blog.example.com",)
    assert plan.warnings == ()
    assert text.startswith(MARKER)
    assert "blog.example.com {" in text
    assert "\treverse_proxy 127.0.0.1:9000" in text


def test_upstreams_uses_published_port(tmp_path):
    step("create a service that publishes container port 80 on host port 8080")
    project = write_project(
        tmp_path,
        """\
services:
  app:
    image: app
    ports:
      - "8080:80"
    labels:
      caddy: blog.example.com
      caddy.reverse_proxy: "{{upstreams 80}}"
""",
    )
    target = tmp_path / "blog.caddy"

    step("generate the caddy config")
    prepare_caddy_config(project, target)

    step("check the upstream uses the published host port")
    assert "reverse_proxy 127.0.0.1:8080" in target.read_text(encoding="utf-8")


def test_upstreams_without_port_uses_all_ports(tmp_path):
    step("create a service with two published ports")
    project = write_project(
        tmp_path,
        """\
services:
  app:
    image: app
    ports:
      - "8080:80"
      - "8443:443"
    labels:
      caddy: blog.example.com
      caddy.reverse_proxy: "{{upstreams}}"
""",
    )
    target = tmp_path / "blog.caddy"

    step("generate the caddy config")
    prepare_caddy_config(project, target)

    step("check both upstreams were rendered")
    text = target.read_text(encoding="utf-8")
    assert "127.0.0.1:8080" in text
    assert "127.0.0.1:8443" in text


def test_multiple_indexed_sites(tmp_path):
    step("create one service with two indexed caddy sites")
    project = write_project(
        tmp_path,
        """\
services:
  app:
    image: app
    ports:
      - "8080:80"
    labels:
      caddy_0: blog.example.com
      caddy_0.reverse_proxy: "{{upstreams 80}}"
      caddy_1: api.example.com
      caddy_1.reverse_proxy: 127.0.0.1:9000
""",
    )
    target = tmp_path / "sites.caddy"

    step("generate the caddy config")
    plan = prepare_caddy_config(project, target)

    step("check both site blocks were rendered")
    text = target.read_text(encoding="utf-8")
    assert plan.sites == ("blog.example.com", "api.example.com")
    assert "blog.example.com {" in text
    assert "api.example.com {" in text
    assert "\treverse_proxy 127.0.0.1:8080" in text
    assert "\treverse_proxy 127.0.0.1:9000" in text


def test_list_labels_are_supported(tmp_path):
    step("create a service whose labels use the list form")
    project = write_project(
        tmp_path,
        """\
services:
  app:
    image: app
    labels:
      - "caddy=blog.example.com"
      - "caddy.reverse_proxy=127.0.0.1:9000"
""",
    )
    target = tmp_path / "blog.caddy"

    step("generate the caddy config")
    prepare_caddy_config(project, target)

    step("check the list labels produced a site block")
    text = target.read_text(encoding="utf-8")
    assert "blog.example.com {" in text
    assert "\treverse_proxy 127.0.0.1:9000" in text


def test_labels_in_included_file(tmp_path):
    step("create an included file that carries the caddy label")
    base = tmp_path / "base.yml"
    base.write_text(
        """\
services:
  app:
    image: app
    labels:
      caddy: blog.example.com
      caddy.reverse_proxy: 127.0.0.1:9000
""",
        encoding="utf-8",
    )

    step("create a main file that includes it")
    project = write_project(
        tmp_path, "include:\n  - base.yml\nservices: {}\n"
    )
    target = tmp_path / "blog.caddy"

    step("generate the caddy config from the merged documents")
    plan = prepare_caddy_config(project, target)

    step("check the included label produced a site block")
    assert plan.sites == ("blog.example.com",)
    assert "reverse_proxy 127.0.0.1:9000" in target.read_text(encoding="utf-8")


def test_directive_without_site_warns(tmp_path):
    step("create caddy directives without a site address")
    project = write_project(
        tmp_path,
        """\
services:
  app:
    image: app
    labels:
      caddy.reverse_proxy: 127.0.0.1:9000
""",
    )
    target = tmp_path / "blog.caddy"

    step("generate the caddy config")
    plan = prepare_caddy_config(project, target)

    step("check a warning is reported and no site is written")
    assert plan.sites == ()
    assert any("need a site address" in warning for warning in plan.warnings)
    assert "No caddy labels found" in target.read_text(encoding="utf-8")


def test_last_directive_wins(tmp_path):
    step("create two services for the same site with different upstreams")
    project = write_project(
        tmp_path,
        """\
services:
  first:
    image: first
    labels:
      caddy: blog.example.com
      caddy.reverse_proxy: 127.0.0.1:9000
  second:
    image: second
    labels:
      caddy: blog.example.com
      caddy.reverse_proxy: 127.0.0.1:9001
""",
    )
    target = tmp_path / "blog.caddy"

    step("generate the caddy config")
    prepare_caddy_config(project, target)

    step("check the later service wins for the same directive")
    text = target.read_text(encoding="utf-8")
    assert "127.0.0.1:9001" in text
    assert "127.0.0.1:9000" not in text


def test_no_labels_still_writes_a_header(tmp_path):
    step("create a compose file without caddy labels")
    project = write_project(
        tmp_path, "services:\n  app:\n    image: app\n"
    )
    target = tmp_path / "empty.caddy"

    step("generate the caddy config")
    plan = prepare_caddy_config(project, target)

    step("check the file exists and says there are no labels")
    text = target.read_text(encoding="utf-8")
    assert plan.sites == ()
    assert text.startswith(MARKER)
    assert "No caddy labels found" in text


def test_dry_run_does_not_write(tmp_path):
    step("create a compose file with one caddy site")
    project = write_project(
        tmp_path,
        """\
services:
  app:
    image: app
    labels:
      caddy: blog.example.com
      caddy.reverse_proxy: 127.0.0.1:9000
""",
    )
    target = tmp_path / "blog.caddy"

    step("generate in dry-run mode")
    plan = prepare_caddy_config(project, target, write=False)

    step("check the plan is complete but nothing was written")
    assert plan.sites == ("blog.example.com",)
    assert not target.exists()


def test_upstreams_without_ports_errors(tmp_path):
    step("create a service that uses upstreams but publishes no ports")
    project = write_project(
        tmp_path,
        """\
services:
  app:
    image: app
    labels:
      caddy: blog.example.com
      caddy.reverse_proxy: "{{upstreams}}"
""",
    )

    step("check that generation reports the missing ports")
    with pytest.raises(CaddyError, match="publishes no ports"):
        prepare_caddy_config(project, tmp_path / "blog.caddy")


def test_remove_generated_config(tmp_path):
    step("create and write a generated caddy config")
    project = write_project(
        tmp_path,
        """\
services:
  app:
    image: app
    labels:
      caddy: blog.example.com
      caddy.reverse_proxy: 127.0.0.1:9000
""",
    )
    target = tmp_path / "blog.caddy"
    prepare_caddy_config(project, target)

    step("remove the generated config")
    warnings = remove_caddy_config(target)

    step("check the file is gone and no warning was reported")
    assert warnings == ()
    assert not target.exists()


def test_remove_leaves_foreign_config(tmp_path):
    step("create a caddy config that compose-overlay did not write")
    target = tmp_path / "blog.caddy"
    target.write_text("# my own config\n", encoding="utf-8")

    step("try to remove it")
    warnings = remove_caddy_config(target)

    step("check the file was left in place with a warning")
    assert target.exists()
    assert any("not written by compose-overlay" in warning for warning in warnings)


@pytest.mark.parametrize(
    ("name", "sites", "warnings", "contains"),
    (
        ("caddy/basic_site", ("blog.example.com",), (), ()),
        (
            "caddy/published_port",
            ("blog.example.com",),
            (),
            ("reverse_proxy 127.0.0.1:8080",),
        ),
        (
            "caddy/all_ports",
            ("blog.example.com",),
            (),
            ("127.0.0.1:8080", "127.0.0.1:8443"),
        ),
        (
            "caddy/multiple_indexed_sites",
            ("blog.example.com", "api.example.com"),
            (),
            ("reverse_proxy 127.0.0.1:9000",),
        ),
        ("caddy/list_labels", ("blog.example.com",), (), ()),
        ("caddy/directive_without_site", (), ("need a site address",), ()),
        (
            "caddy/last_directive_wins",
            ("blog.example.com",),
            (),
            ("127.0.0.1:9001",),
        ),
        ("caddy/no_labels", (), (), ("No caddy labels found",)),
    ),
)
def test_caddy_compose_fixtures(
    tmp_path, name, sites, warnings, contains
):
    step(f"load the caddy fixture {name}")
    project = write_project(tmp_path, compose_text(name))
    target = tmp_path / "blog.caddy"

    step("generate the caddy config from the fixture")
    plan = prepare_caddy_config(project, target)

    step("check the fixture sites, warnings and generated content")
    assert plan.sites == sites
    for warning in warnings:
        assert any(warning in item for item in plan.warnings)
    text = target.read_text(encoding="utf-8")
    for expected in contains:
        assert expected in text


def test_caddy_fixture_missing_ports_errors(tmp_path):
    step("load the caddy fixture that uses upstreams without ports")
    project = write_project(tmp_path, compose_text("caddy/missing_ports"))

    step("check that generation reports the missing ports")
    with pytest.raises(CaddyError, match="publishes no ports"):
        prepare_caddy_config(project, tmp_path / "blog.caddy")


def test_basic_site_from_fixture(tmp_path):
    step("load a compose fixture with one caddy site")
    project = write_project(tmp_path, compose_text("caddy/basic_site"))
    target = tmp_path / "blog.caddy"

    step("generate the caddy config from the fixture")
    plan = prepare_caddy_config(project, target)

    step("check the fixture produced the expected site")
    assert plan.sites == ("blog.example.com",)


def test_include_fixture_stages_main_and_base(tmp_path):
    step("stage a compose fixture with an included base file")
    stage_project("caddy/include", tmp_path)
    project = Project(
        directory=tmp_path,
        compose_file=tmp_path / "compose.yaml",
        project_name="demo",
    )
    target = tmp_path / "blog.caddy"

    step("generate the caddy config from the staged include fixture")
    plan = prepare_caddy_config(project, target)

    step("check the staged include produced the expected site")
    assert plan.sites == ("blog.example.com",)
    assert "reverse_proxy 127.0.0.1:9000" in target.read_text(encoding="utf-8")
