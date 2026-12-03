from pathlib import Path

import pytest

from app_manager.project import (
    COMPOSE_FILENAMES,
    ProjectError,
    expand_includes,
    resolve_project,
)
from compose_files import compose_text, stage_project
from steps import step


def write_compose(directory: Path, name: str = "compose.yaml") -> Path:
    path = directory / name
    path.write_text("services: {}\n", encoding="utf-8")
    return path


def test_defaults_to_current_directory(tmp_path, monkeypatch):
    step("create a compose file in the temporary folder")
    compose = write_compose(tmp_path)

    step("switch into that folder and resolve the project without a path")
    monkeypatch.chdir(tmp_path)
    project = resolve_project()

    step("check that the folder and compose file are the current ones")
    assert project.directory == tmp_path.resolve()
    assert project.compose_file == compose.resolve()
    assert project.project_name is None
    assert project.env_file is None


def test_explicit_folder(tmp_path):
    step("create a compose file in a folder")
    compose = write_compose(tmp_path)

    step("resolve the project by passing that folder")
    project = resolve_project(tmp_path)

    step("check that the compose file and folder are resolved")
    assert project.compose_file == compose.resolve()
    assert project.directory == tmp_path.resolve()


def test_prefers_compose_yaml_over_docker_compose(tmp_path):
    step("create both docker-compose.yml and compose.yaml")
    write_compose(tmp_path, "docker-compose.yml")
    preferred = write_compose(tmp_path, "compose.yaml")

    step("resolve the project folder")
    project = resolve_project(tmp_path)

    step("check that compose.yaml is preferred")
    assert project.compose_file == preferred.resolve()


def test_default_override_file_is_included(tmp_path):
    step("create a base file and a compose override")
    main = write_compose(tmp_path)
    override = write_compose(tmp_path, "compose.override.yaml")

    step("resolve the project folder")
    project = resolve_project(tmp_path)

    step("check both files are part of the project")
    assert project.compose_file == main.resolve()
    assert project.compose_files == (
        main.resolve(),
        override.resolve(),
    )


def test_falls_back_to_docker_compose_yml(tmp_path):
    step("create only docker-compose.yml")
    fallback = write_compose(tmp_path, "docker-compose.yml")

    step("resolve the project folder")
    project = resolve_project(tmp_path)

    step("check that docker-compose.yml is used")
    assert project.compose_file == fallback.resolve()


def test_missing_compose_file_lists_candidates(tmp_path):
    step("leave the folder without a compose file")
    step("check that resolving it lists every candidate name")
    with pytest.raises(ProjectError) as info:
        resolve_project(tmp_path)

    message = str(info.value)
    for name in COMPOSE_FILENAMES:
        assert name in message


def test_path_may_be_a_compose_file(tmp_path):
    step("create a compose file with a custom name")
    compose = write_compose(tmp_path, "stack.yml")

    step("resolve the project by passing the compose file itself")
    project = resolve_project(compose)

    step("check that its parent folder is the project directory")
    assert project.directory == tmp_path.resolve()
    assert project.compose_file == compose.resolve()


def test_compose_file_cannot_be_combined_with_file_path(tmp_path):
    step("create a compose file")
    compose = write_compose(tmp_path)

    step("check that passing a compose file and --file is rejected")
    with pytest.raises(ProjectError, match="already a compose file"):
        resolve_project(compose, compose_file="compose.yaml")


def test_explicit_compose_file_is_relative_to_folder(tmp_path):
    step("create the default compose file and a custom one")
    write_compose(tmp_path)
    custom = write_compose(tmp_path, "custom.yml")

    step("resolve using a relative --file name")
    project = resolve_project(tmp_path, compose_file="custom.yml")

    step("check that it was resolved against the project folder")
    assert project.compose_file == custom.resolve()


def test_absolute_compose_file_is_kept(tmp_path):
    step("create a compose file in another folder")
    other = tmp_path / "elsewhere"
    other.mkdir()
    compose = write_compose(other)

    step("resolve the project folder with an absolute --file path")
    project = resolve_project(tmp_path, compose_file=compose)

    step("check that the absolute file is kept")
    assert project.compose_file == compose.resolve()
    assert project.directory == tmp_path.resolve()


def test_missing_explicit_compose_file(tmp_path):
    step("resolve a folder with a --file that does not exist")
    step("check that the missing compose file is reported")
    with pytest.raises(ProjectError, match="compose file not found"):
        resolve_project(tmp_path, compose_file="nope.yml")


def test_env_file_is_relative_to_folder(tmp_path):
    step("create a compose file and a custom env file")
    write_compose(tmp_path)
    env = tmp_path / ".env.local"
    env.write_text("A=1\n", encoding="utf-8")

    step("resolve using a relative --env-file name")
    project = resolve_project(tmp_path, env_file=".env.local")

    step("check that the env file was resolved against the folder")
    assert project.env_file == env.resolve()


def test_missing_env_file(tmp_path):
    step("create a compose file")
    write_compose(tmp_path)

    step("check that a missing --env-file is reported")
    with pytest.raises(ProjectError, match="env file not found"):
        resolve_project(tmp_path, env_file=".env.missing")


def test_project_name_is_validated(tmp_path):
    step("create a compose file")
    write_compose(tmp_path)

    step("resolve with a valid explicit project name")
    project = resolve_project(tmp_path, project_name="my-app_1")

    step("check that the name is kept")
    assert project.project_name == "my-app_1"


@pytest.mark.parametrize("name", ["", "Bad Name", "-leading", "UPPER", "with/slash"])
def test_invalid_project_names_are_rejected(tmp_path, name):
    step("create a compose file")
    write_compose(tmp_path)

    step(f"resolve with the invalid project name {name!r}")
    step("check that the name is rejected")
    with pytest.raises(ProjectError, match="invalid project name"):
        resolve_project(tmp_path, project_name=name)


def test_missing_folder(tmp_path):
    step("check that a non-existent target folder is reported")
    with pytest.raises(ProjectError, match="does not exist"):
        resolve_project(tmp_path / "nope")


def test_include_files_are_expanded(tmp_path):
    step("create a base compose file")
    base = tmp_path / "base.yml"
    base.write_text("services: {}\n", encoding="utf-8")

    step("create a main compose file that includes the base file")
    main = tmp_path / "compose.yaml"
    main.write_text(
        "include:\n  - base.yml\nservices: {}\n", encoding="utf-8"
    )

    step("resolve and expand the includes")
    project = expand_includes(resolve_project(main))

    step("check that the base file is listed as included")
    assert project.included_files == (base.resolve(),)


def test_nested_includes_come_before_their_parent(tmp_path):
    step("create a deeply included compose file")
    deep = tmp_path / "deep.yml"
    deep.write_text("services: {}\n", encoding="utf-8")

    step("create a middle file that includes it")
    middle = tmp_path / "middle.yml"
    middle.write_text(
        "include:\n  - deep.yml\nservices: {}\n", encoding="utf-8"
    )

    step("create the main file that includes the middle file")
    main = tmp_path / "compose.yaml"
    main.write_text(
        "include:\n  - middle.yml\nservices: {}\n", encoding="utf-8"
    )

    step("expand the includes")
    project = expand_includes(resolve_project(main))

    step("check that dependencies come before their parent")
    assert project.included_files == (deep.resolve(), middle.resolve())


def test_mapping_include_with_path_list(tmp_path):
    step("create two compose files to include")
    one = tmp_path / "one.yml"
    one.write_text("services: {}\n", encoding="utf-8")
    two = tmp_path / "two.yml"
    two.write_text("services: {}\n", encoding="utf-8")

    step("create a main file whose include entry lists both paths")
    main = tmp_path / "compose.yaml"
    main.write_text(
        "include:\n  - path:\n      - one.yml\n      - two.yml\n"
        "services: {}\n",
        encoding="utf-8",
    )

    step("expand the includes")
    project = expand_includes(resolve_project(main))

    step("check that both included files are listed in order")
    assert project.included_files == (one.resolve(), two.resolve())


def test_include_cycle_is_rejected(tmp_path):
    step("create two compose files that include each other")
    first = tmp_path / "first.yml"
    second = tmp_path / "second.yml"
    first.write_text("include:\n  - second.yml\n", encoding="utf-8")
    second.write_text("include:\n  - first.yml\n", encoding="utf-8")

    step("check that the include cycle is reported")
    with pytest.raises(ProjectError, match="include cycle"):
        expand_includes(resolve_project(first))


def test_missing_include_is_rejected(tmp_path):
    step("create a main file that includes a missing file")
    main = tmp_path / "compose.yaml"
    main.write_text("include:\n  - missing.yml\n", encoding="utf-8")

    step("check that the missing include is reported")
    with pytest.raises(ProjectError, match="included compose file not found"):
        expand_includes(resolve_project(main))


def test_unsupported_include_option_is_rejected(tmp_path):
    step("create a base compose file")
    base = tmp_path / "base.yml"
    base.write_text("services: {}\n", encoding="utf-8")

    step("create an include entry with project_directory")
    main = tmp_path / "compose.yaml"
    main.write_text(
        "include:\n  - path: base.yml\n    project_directory: .\n",
        encoding="utf-8",
    )

    step("check that the unsupported include option is reported")
    with pytest.raises(ProjectError, match="not supported"):
        expand_includes(resolve_project(main))


def test_fixture_empty_compose_is_resolved(tmp_path):
    step("load the empty compose fixture")
    compose = tmp_path / "compose.yaml"
    compose.write_text(compose_text("project/empty"), encoding="utf-8")

    step("resolve the project from the fixture file")
    project = resolve_project(compose)

    step("check the fixture file is the project compose file")
    assert project.compose_file == compose.resolve()
    assert project.directory == tmp_path.resolve()


def test_fixture_include_files_are_expanded(tmp_path):
    step("stage the include fixture")
    stage_project("project/include_base", tmp_path)
    base = tmp_path / "base.yml"
    main = tmp_path / "compose.yaml"

    step("resolve and expand the fixture includes")
    project = expand_includes(resolve_project(main))

    step("check the fixture base file is listed as included")
    assert project.included_files == (base.resolve(),)


def test_fixture_nested_includes_come_before_their_parent(tmp_path):
    step("stage the nested include fixture")
    stage_project("project/nested_includes", tmp_path)
    deep = tmp_path / "deep.yml"
    middle = tmp_path / "middle.yml"
    main = tmp_path / "compose.yaml"

    step("expand the fixture includes")
    project = expand_includes(resolve_project(main))

    step("check the fixture dependencies come before their parent")
    assert project.included_files == (deep.resolve(), middle.resolve())


def test_fixture_mapping_include_with_path_list(tmp_path):
    step("stage the mapped include fixture")
    stage_project("project/include_path_list", tmp_path)
    one = tmp_path / "one.yml"
    two = tmp_path / "two.yml"
    main = tmp_path / "compose.yaml"

    step("expand the fixture includes")
    project = expand_includes(resolve_project(main))

    step("check both fixture paths are listed in order")
    assert project.included_files == (one.resolve(), two.resolve())


def test_fixture_include_cycle_is_rejected(tmp_path):
    step("stage the include cycle fixture")
    stage_project("project/include_cycle", tmp_path)
    first = tmp_path / "first.yml"

    step("check the fixture cycle is reported")
    with pytest.raises(ProjectError, match="include cycle"):
        expand_includes(resolve_project(first))


def test_fixture_missing_include_is_rejected(tmp_path):
    step("stage the missing include fixture")
    stage_project("project/missing_include", tmp_path)
    main = tmp_path / "compose.yaml"

    step("check the fixture missing include is reported")
    with pytest.raises(ProjectError, match="included compose file not found"):
        expand_includes(resolve_project(main))


def test_fixture_unsupported_include_option_is_rejected(tmp_path):
    step("stage the unsupported include fixture")
    stage_project("project/unsupported_include", tmp_path)
    main = tmp_path / "compose.yaml"

    step("check the fixture unsupported option is reported")
    with pytest.raises(ProjectError, match="not supported"):
        expand_includes(resolve_project(main))
