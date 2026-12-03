import pytest

from app_manager.udocker_compose import ComposeConfig
from compose_files import stage_project
from steps import step


def write_project(tmp_path, compose, files=None):
    (tmp_path / "compose.yaml").write_text(compose, encoding="utf-8")
    for name, text in (files or {}).items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return ComposeConfig(
        [tmp_path / "compose.yaml"],
        project_name="demo",
        project_directory=tmp_path,
    )


def service_env(tmp_path, compose, files=None):
    return write_project(tmp_path, compose, files).services["app"][
        "environment"
    ]


def fixture_project(tmp_path, name):
    stage_project(f"udocker_env/{name}", tmp_path)
    return ComposeConfig(
        [tmp_path / "compose.yaml"],
        project_name="demo",
        project_directory=tmp_path,
    )


def fixture_service_env(tmp_path, name):
    return fixture_project(tmp_path, name).services["app"]["environment"]


def test_short_env_files_merge_in_order(tmp_path):
    step("write two env files with overlapping values")
    files = {
        "a.env": "A=1\nB=one\n",
        "b.env": "B=two\nC=three\n",
    }

    step("write a service that lists both env files")
    env = service_env(
        tmp_path,
        """\
services:
  app:
    image: busybox
    env_file:
      - ./a.env
      - ./b.env
""",
        files,
    )

    step("check later files win and all files are included")
    assert env == {"A": "1", "B": "two", "C": "three"}


def test_long_env_file_syntax_with_optional_missing_file(tmp_path):
    step("write one existing env file")
    files = {"a.env": "A=1\n"}

    step("write a long-form env_file list with a missing optional file")
    env = service_env(
        tmp_path,
        """\
services:
  app:
    image: busybox
    env_file:
      - path: ./missing.env
        required: false
      - path: ./a.env
        required: true
""",
        files,
    )

    step("check the optional missing file was skipped")
    assert env == {"A": "1"}


def test_missing_required_env_file_errors(tmp_path):
    step("write a service with a missing required env file")
    step("check that parsing reports the missing file")
    with pytest.raises(ValueError, match="env_file not found"):
        write_project(
            tmp_path,
            """\
services:
  app:
    image: busybox
    env_file: ./missing.env
""",
        )


def test_env_file_formatting_and_interpolation(tmp_path, monkeypatch):
    step("set an environment variable for interpolation")
    monkeypatch.setenv("WHO", "world")

    step("write an env file exercising comments, quotes and interpolation")
    files = {
        "a.env": """\
# a comment
PLAIN=value
COLON: colon
QUOTED="some value"
SINGLE='$HOME'
SINGLE_ESCAPE='Let\\'s go!'
DOUBLE_ESCAPE="line\\tbreak"
INTERP="hello ${WHO}"
UNQUOTED=hello $WHO
SINGLE_INTERP='hello ${WHO}'
COMMENTED=value # comment
HASH=value#keep
EMPTY=
FIRST=old
FIRST
""",
    }

    step("parse the env file through a compose service")
    env = service_env(
        tmp_path,
        """\
services:
  app:
    image: busybox
    env_file: ./a.env
""",
        files,
    )

    step("check every env-file rule")
    assert env["PLAIN"] == "value"
    assert env["COLON"] == "colon"
    assert env["QUOTED"] == "some value"
    assert env["SINGLE"] == "$HOME"
    assert env["SINGLE_ESCAPE"] == "Let's go!"
    assert env["DOUBLE_ESCAPE"] == "line\tbreak"
    assert env["INTERP"] == "hello world"
    assert env["UNQUOTED"] == "hello world"
    assert env["SINGLE_INTERP"] == "hello ${WHO}"
    assert env["COMMENTED"] == "value"
    assert env["HASH"] == "value#keep"
    assert env["EMPTY"] == ""
    assert "FIRST" not in env


def test_raw_env_file_preserves_values(tmp_path):
    step("write a raw env file with dollar signs and quotes")
    files = {
        "raw.env": """\
RAW=$HOME
QUOTED="value"
SPACED=  value  
""",
    }

    step("parse the raw env file")
    env = service_env(
        tmp_path,
        """\
services:
  app:
    image: busybox
    env_file:
      - path: ./raw.env
        format: raw
""",
        files,
    )

    step("check the values were not interpolated or unquoted")
    assert env["RAW"] == "$HOME"
    assert env["QUOTED"] == '"value"'
    assert env["SPACED"] == "  value  "


def test_environment_overrides_and_unsets_env_file_values(
    tmp_path, monkeypatch
):
    step("write an env file with two values")
    files = {"a.env": "A=from-file\nB=from-file\n"}

    step("write an environment map that overrides A and unsets B")
    compose = """\
services:
  app:
    image: busybox
    env_file: ./a.env
    environment:
      A: from-environment
      B:
"""
    monkeypatch.delenv("B", raising=False)

    step("parse the service")
    env = service_env(tmp_path, compose, files)

    step("check A is overridden and B is removed")
    assert env["A"] == "from-environment"
    assert "B" not in env


def test_bare_environment_name_uses_process_environment(tmp_path, monkeypatch):
    step("write an env file with a default value")
    files = {"a.env": "FROM_HOST=file\n"}

    step("set the host value and use a bare environment entry")
    monkeypatch.setenv("FROM_HOST", "host")
    compose = """\
services:
  app:
    image: busybox
    env_file: ./a.env
    environment:
      - FROM_HOST
"""

    step("parse the service")
    env = service_env(tmp_path, compose, files)

    step("check the host value wins over the env file")
    assert env["FROM_HOST"] == "host"


def test_env_file_string_form_and_relative_subfolder(tmp_path):
    step("write an env file under a subfolder")
    files = {"config/a.env": "A=1\n"}

    step("reference it as a string from the service")
    env = service_env(
        tmp_path,
        """\
services:
  app:
    image: busybox
    env_file: config/a.env
""",
        files,
    )

    step("check the relative path was resolved")
    assert env == {"A": "1"}


def test_later_env_file_can_unset_a_value(tmp_path):
    step("write an env file that sets a value")
    step("write a later env file that unsets it")
    files = {
        "a.env": "A=1\nB=2\n",
        "b.env": "A\n",
    }

    step("parse both files in order")
    env = service_env(
        tmp_path,
        """\
services:
  app:
    image: busybox
    env_file:
      - ./a.env
      - ./b.env
""",
        files,
    )

    step("check the later unset removed the earlier value")
    assert env == {"B": "2"}


def test_invalid_env_file_format_errors(tmp_path):
    step("write an env_file mapping with an invalid format")
    step("check that parsing reports the unsupported format")
    with pytest.raises(ValueError, match="unsupported format"):
        write_project(
            tmp_path,
            """\
services:
  app:
    image: busybox
    env_file:
      - path: ./a.env
        format: yaml
""",
            {"a.env": "A=1\n"},
        )


def test_interpolation_escapes_a_literal_dollar(tmp_path, monkeypatch):
    step("set a host value for interpolation")
    monkeypatch.setenv("HOST_VALUE", "host")

    step("write a command with escaped and unescaped dollars")
    config = write_project(
        tmp_path,
        """\
services:
  app:
    image: busybox
    command:
      - sh
      - -c
      - "echo $$HOST_VALUE $HOST_VALUE $${HOST_VALUE}"
""",
    )

    step("check escaped dollars stay literal")
    assert config.services["app"]["command"] == [
        "sh",
        "-c",
        "echo $HOST_VALUE host ${HOST_VALUE}",
    ]


def test_interpolation_defaults_and_alternates(tmp_path, monkeypatch):
    step("set set, empty and missing interpolation inputs")
    monkeypatch.setenv("SET", "value")
    monkeypatch.setenv("EMPTY", "")
    monkeypatch.delenv("MISSING", raising=False)
    monkeypatch.delenv("OTHER", raising=False)

    cases = {
        "${MISSING:-fallback}": "fallback",
        "${MISSING-fallback}": "fallback",
        "${EMPTY:-fallback}": "fallback",
        "${EMPTY-fallback}": "",
        "${MISSING+alt}": "",
        "${SET+alt}": "alt",
        "${EMPTY+alt}": "alt",
        "${EMPTY:+alt}": "",
        "${MISSING:-${OTHER:-deep}}": "deep",
    }

    for expression, expected in cases.items():
        step(f"check interpolation {expression}")
        config = write_project(
            tmp_path,
            f"""\
services:
  app:
    image: busybox
    command: ["sh", "-c", "{expression}"]
""",
        )
        assert config.services["app"]["command"][2] == expected


def test_interpolation_required_errors(tmp_path, monkeypatch):
    step("make the required variable missing")
    monkeypatch.delenv("MISSING", raising=False)

    step("check :? reports the custom message")
    with pytest.raises(ValueError, match="required variable MISSING"):
        write_project(
            tmp_path,
            """\
services:
  app:
    image: busybox
    command: ["sh", "-c", "${MISSING:?boom}"]
""",
        )

    step("check ? reports the custom message")
    with pytest.raises(ValueError, match="required variable MISSING"):
        write_project(
            tmp_path,
            """\
services:
  app:
    image: busybox
    command: ["sh", "-c", "${MISSING?boom}"]
""",
        )


def test_fixture_short_env_files_merge_in_order(tmp_path):
    step("stage the short env files fixture")
    step("parse the service with both fixture env files")
    env = fixture_service_env(tmp_path, "short_env_files")

    step("check later fixture files win and all files are included")
    assert env == {"A": "1", "B": "two", "C": "three"}


def test_fixture_long_env_file_syntax_with_optional_missing_file(tmp_path):
    step("stage the long-form env_file fixture")
    step("parse the service with an optional missing fixture file")
    env = fixture_service_env(tmp_path, "long_env_file")

    step("check the optional missing file was skipped")
    assert env == {"A": "1"}


def test_fixture_missing_required_env_file_errors(tmp_path):
    step("stage the fixture with a missing required env file")
    step("check that parsing reports the missing file")
    with pytest.raises(ValueError, match="env_file not found"):
        fixture_project(tmp_path, "missing_required_env")


def test_fixture_env_file_formatting_and_interpolation(tmp_path, monkeypatch):
    step("set an environment variable for interpolation")
    monkeypatch.setenv("WHO", "world")

    step("stage the env-file formatting fixture")
    step("parse the fixture env file through a compose service")
    env = fixture_service_env(tmp_path, "env_file_formatting")

    step("check every env-file rule")
    assert env["PLAIN"] == "value"
    assert env["COLON"] == "colon"
    assert env["QUOTED"] == "some value"
    assert env["SINGLE"] == "$HOME"
    assert env["SINGLE_ESCAPE"] == "Let's go!"
    assert env["DOUBLE_ESCAPE"] == "line\tbreak"
    assert env["INTERP"] == "hello world"
    assert env["UNQUOTED"] == "hello world"
    assert env["SINGLE_INTERP"] == "hello ${WHO}"
    assert env["COMMENTED"] == "value"
    assert env["HASH"] == "value#keep"
    assert env["EMPTY"] == ""
    assert "FIRST" not in env


def test_fixture_raw_env_file_preserves_values(tmp_path):
    step("stage the raw env file fixture")
    step("parse the raw env file")
    env = fixture_service_env(tmp_path, "raw_env")

    step("check the values were not interpolated or unquoted")
    assert env["RAW"] == "$HOME"
    assert env["QUOTED"] == '"value"'
    assert env["SPACED"] == "  value  "


def test_fixture_environment_overrides_and_unsets_env_file_values(
    tmp_path, monkeypatch
):
    step("stage the environment override fixture")
    step("write an environment map that overrides A and unsets B")
    monkeypatch.delenv("B", raising=False)

    step("parse the service")
    env = fixture_service_env(tmp_path, "environment_overrides")

    step("check A is overridden and B is removed")
    assert env["A"] == "from-environment"
    assert "B" not in env


def test_fixture_bare_environment_name_uses_process_environment(
    tmp_path, monkeypatch
):
    step("stage the bare environment fixture")
    step("set the host value and use a bare environment entry")
    monkeypatch.setenv("FROM_HOST", "host")

    step("parse the service")
    env = fixture_service_env(tmp_path, "bare_environment")

    step("check the host value wins over the env file")
    assert env["FROM_HOST"] == "host"


def test_fixture_env_file_string_form_and_relative_subfolder(tmp_path):
    step("stage the relative subfolder env fixture")
    step("reference it as a string from the service")
    env = fixture_service_env(tmp_path, "relative_subfolder")

    step("check the relative path was resolved")
    assert env == {"A": "1"}


def test_fixture_later_env_file_can_unset_a_value(tmp_path):
    step("stage the later unset fixture")
    step("parse both fixture files in order")
    env = fixture_service_env(tmp_path, "later_unset")

    step("check the later unset removed the earlier value")
    assert env == {"B": "2"}


def test_fixture_invalid_env_file_format_errors(tmp_path):
    step("stage the invalid env_file format fixture")
    step("check that parsing reports the unsupported format")
    with pytest.raises(ValueError, match="unsupported format"):
        fixture_project(tmp_path, "invalid_env_format")
