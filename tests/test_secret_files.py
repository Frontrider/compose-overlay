import json
import os
import stat

import pytest

from app_manager.project import Project, expand_includes
from app_manager.secret_files import SecretError, prepare_secret_files
from compose_files import compose_text, stage_project
from steps import step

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

CONFIG_COMPOSE = """\
services:
  app:
    image: app
    configs:
      - app_conf
configs:
  app_conf:
    file: ./configs/app.conf
"""

EXTERNAL_SECRET_COMPOSE = """\
services:
  app:
    image: app
    secrets:
      - source: db_password
        mode: "0400"
secrets:
  db_password:
    external: true
    name: shared_password
"""


def write_project(tmp_path, text, name="demo"):
    compose = tmp_path / "compose.yaml"
    compose.write_text(text, encoding="utf-8")
    return Project(directory=tmp_path, compose_file=compose, project_name=name)


def data_dir(tmp_path):
    return (tmp_path / "data").resolve()


def test_file_secret_is_registered_in_place(tmp_path):
    step("create an existing secrets/db.txt file")
    (tmp_path / "secrets").mkdir()
    source = tmp_path / "secrets" / "db.txt"
    source.write_text("hunter2", encoding="utf-8")
    project = write_project(tmp_path, SECRET_COMPOSE)
    data = data_dir(tmp_path)

    step("prepare secret files")
    plan = prepare_secret_files(project, data)

    step("check that the existing file is registered and not moved")
    assert not source.is_symlink()
    assert source.read_text(encoding="utf-8") == "hunter2"
    assert project.compose_file.read_text(encoding="utf-8") == SECRET_COMPOSE
    mapping = json.loads((data / "secrets.json").read_text())
    assert mapping == {
        "version": 1,
        "secrets": {"demo_db_password": str(source.resolve())},
    }
    assert plan.mappings == {"secret demo_db_password": source.resolve()}


def test_missing_secret_source_links_managed_file(tmp_path):
    step("create a managed secret file under the data folder")
    project = write_project(tmp_path, SECRET_COMPOSE)
    data = data_dir(tmp_path)
    managed = data / "secrets" / "demo" / "db_password"
    managed.parent.mkdir(parents=True)
    managed.write_text("hunter2", encoding="utf-8")

    step("prepare secret files with a missing compose source")
    plan = prepare_secret_files(project, data)

    step("check the source symlink, mode and mapping")
    source = tmp_path / "secrets" / "db.txt"
    assert source.is_symlink()
    assert source.resolve() == managed.resolve()
    assert source.read_text(encoding="utf-8") == "hunter2"
    assert stat.S_IMODE(os.stat(managed).st_mode) == 0o444
    mapping = json.loads((data / "secrets.json").read_text())
    assert mapping["secrets"]["demo_db_password"] == str(managed.resolve())
    assert plan.mappings == {"secret demo_db_password": managed.resolve()}


def test_secret_declared_in_included_file_is_prepared(tmp_path):
    step("create a base file with a secret definition")
    base = tmp_path / "base.yml"
    base.write_text(
        "services:\n"
        "  app:\n"
        "    image: app\n"
        "    secrets:\n"
        "      - db_password\n"
        "secrets:\n"
        "  db_password:\n"
        "    file: ./secrets/db.txt\n",
        encoding="utf-8",
    )

    step("create a main file that includes it and a source file")
    (tmp_path / "secrets").mkdir()
    source = tmp_path / "secrets" / "db.txt"
    source.write_text("hunter2", encoding="utf-8")
    project = expand_includes(
        write_project(tmp_path, "include:\n  - base.yml\nservices: {}\n")
    )
    data = data_dir(tmp_path)

    step("prepare secret files from the merged documents")
    plan = prepare_secret_files(project, data)

    step("check that the included secret is registered")
    assert plan.mappings == {"secret demo_db_password": source.resolve()}


def test_external_secret_uses_mapped_file_and_mode(tmp_path):
    step("create an external secret file and map it in secrets.json")
    project = write_project(tmp_path, EXTERNAL_SECRET_COMPOSE)
    data = data_dir(tmp_path)
    data.mkdir()
    managed = (tmp_path / "shared-secret").resolve()
    managed.write_text("top secret", encoding="utf-8")
    mapping_document = {
        "version": 1,
        "secrets": {"shared_password": str(managed)},
    }
    (data / "secrets.json").write_text(
        json.dumps(mapping_document), encoding="utf-8"
    )

    step("prepare secret files")
    plan = prepare_secret_files(project, data)

    step("check the fallback link, mode and mapping")
    source = tmp_path / "secrets" / "db_password"
    assert source.is_symlink()
    assert source.resolve() == managed
    assert stat.S_IMODE(os.stat(managed).st_mode) == 0o400
    assert plan.mappings == {"secret shared_password": managed}
    assert json.loads((data / "secrets.json").read_text()) == mapping_document


def test_external_secret_without_file_errors(tmp_path):
    step("create an external secret without a mapping")
    project = write_project(tmp_path, EXTERNAL_SECRET_COMPOSE)
    data = data_dir(tmp_path)

    step("check that preparing it fails and names the file to create")
    with pytest.raises(SecretError, match="has no file") as info:
        prepare_secret_files(project, data)

    message = str(info.value)
    assert "secrets.json" in message
    assert "db_password" in message
    assert not data.exists()


def test_environment_secret_is_left_native(tmp_path):
    step("create an environment-based secret")
    compose = """\
services:
  app:
    image: app
    secrets:
      - db_password
secrets:
  db_password:
    environment: DB_PASSWORD
"""
    project = write_project(tmp_path, compose)
    data = data_dir(tmp_path)

    step("prepare secret files")
    plan = prepare_secret_files(project, data)

    step("check nothing is written and no data folder is created")
    assert plan.mappings == {}
    assert not data.exists()


def test_file_config_is_registered(tmp_path):
    step("create an existing configs/app.conf file")
    (tmp_path / "configs").mkdir()
    source = tmp_path / "configs" / "app.conf"
    source.write_text("listen = true\n", encoding="utf-8")
    project = write_project(tmp_path, CONFIG_COMPOSE)
    data = data_dir(tmp_path)

    step("prepare config files")
    plan = prepare_secret_files(project, data)

    step("check that the config is registered")
    mapping = json.loads((data / "configs.json").read_text())
    assert mapping == {
        "version": 1,
        "configs": {"demo_app_conf": str(source.resolve())},
    }
    assert plan.mappings == {"config demo_app_conf": source.resolve()}


def test_explicit_mode_is_applied_to_native_file(tmp_path):
    step("create a secret file and a service that requests mode 0400")
    compose = """\
services:
  app:
    image: app
    secrets:
      - source: db_password
        mode: "0400"
secrets:
  db_password:
    file: ./secrets/db.txt
"""
    (tmp_path / "secrets").mkdir()
    source = tmp_path / "secrets" / "db.txt"
    source.write_text("hunter2", encoding="utf-8")
    project = write_project(tmp_path, compose)

    step("prepare secret files")
    prepare_secret_files(project, data_dir(tmp_path))

    step("check that the file mode is 0400")
    assert stat.S_IMODE(os.stat(source).st_mode) == 0o400


def test_uid_and_gid_warn(tmp_path):
    step("create a secret that requests uid and gid")
    compose = """\
services:
  app:
    image: app
    secrets:
      - source: db_password
        uid: "1000"
        gid: "1000"
secrets:
  db_password:
    file: ./secrets/db.txt
"""
    (tmp_path / "secrets").mkdir()
    (tmp_path / "secrets" / "db.txt").write_text("hunter2", encoding="utf-8")
    project = write_project(tmp_path, compose)

    step("prepare secret files")
    plan = prepare_secret_files(project, data_dir(tmp_path))

    step("check that a warning says uid/gid are unsupported")
    assert any("uid/gid" in warning for warning in plan.warnings)


def test_dry_run_does_not_write_or_link(tmp_path):
    step("create an existing secret file")
    (tmp_path / "secrets").mkdir()
    source = tmp_path / "secrets" / "db.txt"
    source.write_text("hunter2", encoding="utf-8")
    project = write_project(tmp_path, SECRET_COMPOSE)
    data = data_dir(tmp_path)

    step("prepare in dry-run mode")
    plan = prepare_secret_files(project, data, write=False)

    step("check no link, no data folder and no change to the file")
    assert source.read_text(encoding="utf-8") == "hunter2"
    assert not source.is_symlink()
    assert not data.exists()
    assert plan.mappings == {"secret demo_db_password": source.resolve()}


def test_dry_run_does_not_link_missing_source(tmp_path):
    step("create a managed secret but no compose source")
    project = write_project(tmp_path, SECRET_COMPOSE)
    data = data_dir(tmp_path)
    managed = data / "secrets" / "demo" / "db_password"
    managed.parent.mkdir(parents=True)
    managed.write_text("hunter2", encoding="utf-8")

    step("prepare in dry-run mode")
    plan = prepare_secret_files(project, data, write=False)

    step("check the source and map were not created")
    source = (tmp_path / "secrets" / "db.txt").resolve()
    assert not source.exists()
    assert not (data / "secrets.json").exists()
    assert plan.mappings == {"secret demo_db_password": managed.resolve()}


def test_conflicting_source_and_mapping_error(tmp_path):
    step("create a compose secret and a different mapped secret")
    (tmp_path / "secrets").mkdir()
    source = tmp_path / "secrets" / "db.txt"
    source.write_text("from compose", encoding="utf-8")
    project = write_project(tmp_path, SECRET_COMPOSE)
    data = data_dir(tmp_path)
    data.mkdir()
    managed = (tmp_path / "mapped-secret").resolve()
    managed.write_text("from map", encoding="utf-8")
    (data / "secrets.json").write_text(
        json.dumps(
            {"version": 1, "secrets": {"demo_db_password": str(managed)}}
        ),
        encoding="utf-8",
    )

    step("check that preparing rejects the conflict")
    with pytest.raises(SecretError, match="exists at both"):
        prepare_secret_files(project, data)

    step("check that both files are left untouched")
    assert source.read_text(encoding="utf-8") == "from compose"
    assert managed.read_text(encoding="utf-8") == "from map"


def test_unknown_map_keys_are_preserved(tmp_path):
    step("create a secrets map with an unknown note key")
    (tmp_path / "secrets").mkdir()
    (tmp_path / "secrets" / "db.txt").write_text("hunter2", encoding="utf-8")
    project = write_project(tmp_path, SECRET_COMPOSE)
    data = data_dir(tmp_path)
    data.mkdir()
    (data / "secrets.json").write_text(
        json.dumps({"version": 1, "note": "keep", "secrets": {}}),
        encoding="utf-8",
    )

    step("prepare secret files")
    prepare_secret_files(project, data)

    step("check the note is preserved and the entry is added")
    loaded = json.loads((data / "secrets.json").read_text())
    assert loaded["note"] == "keep"
    assert "demo_db_password" in loaded["secrets"]


def test_malformed_map_is_rejected(tmp_path):
    step("write malformed secrets.json")
    project = write_project(tmp_path, SECRET_COMPOSE)
    data = data_dir(tmp_path)
    data.mkdir()
    (data / "secrets.json").write_text("{", encoding="utf-8")

    step("check that preparing it reports the unreadable map")
    with pytest.raises(SecretError, match="cannot read secrets map"):
        prepare_secret_files(project, data)


def test_fixture_file_secret_is_registered_in_place(tmp_path):
    step("create an existing secrets/db.txt file")
    (tmp_path / "secrets").mkdir()
    source = tmp_path / "secrets" / "db.txt"
    source.write_text("hunter2", encoding="utf-8")
    compose = compose_text("secret/file_secret")
    project = write_project(tmp_path, compose)
    data = data_dir(tmp_path)

    step("prepare secret files from the fixture")
    plan = prepare_secret_files(project, data)

    step("check that the fixture file is registered in place")
    assert project.compose_file.read_text(encoding="utf-8") == compose
    assert not source.is_symlink()
    assert plan.mappings == {"secret demo_db_password": source.resolve()}


def test_fixture_missing_secret_source_links_managed_file(tmp_path):
    step("create a managed secret file under the data folder")
    project = write_project(tmp_path, compose_text("secret/file_secret"))
    data = data_dir(tmp_path)
    managed = data / "secrets" / "demo" / "db_password"
    managed.parent.mkdir(parents=True)
    managed.write_text("hunter2", encoding="utf-8")

    step("prepare secret files from the fixture")
    plan = prepare_secret_files(project, data)

    step("check that the fixture source links to the managed file")
    source = tmp_path / "secrets" / "db.txt"
    assert source.is_symlink()
    assert source.resolve() == managed.resolve()
    assert plan.mappings == {"secret demo_db_password": managed.resolve()}


def test_fixture_secret_declared_in_included_file_is_prepared(tmp_path):
    step("stage the include fixture with its base file")
    stage_project("secret/include", tmp_path)

    step("create the included source file")
    (tmp_path / "secrets").mkdir()
    source = tmp_path / "secrets" / "db.txt"
    source.write_text("hunter2", encoding="utf-8")
    project = expand_includes(
        write_project(tmp_path, compose_text("secret/include"))
    )
    data = data_dir(tmp_path)

    step("prepare secret files from the fixture")
    plan = prepare_secret_files(project, data)

    step("check that the included secret is registered")
    assert plan.mappings == {"secret demo_db_password": source.resolve()}


def test_fixture_external_secret_uses_mapped_file_and_mode(tmp_path):
    step("create an external secret file and map it in secrets.json")
    project = write_project(
        tmp_path, compose_text("secret/external_secret")
    )
    data = data_dir(tmp_path)
    data.mkdir()
    managed = (tmp_path / "shared-secret").resolve()
    managed.write_text("top secret", encoding="utf-8")
    mapping_document = {
        "version": 1,
        "secrets": {"shared_password": str(managed)},
    }
    (data / "secrets.json").write_text(
        json.dumps(mapping_document), encoding="utf-8"
    )

    step("prepare secret files from the fixture")
    plan = prepare_secret_files(project, data)

    step("check the fixture fallback link, mode and mapping")
    source = tmp_path / "secrets" / "db_password"
    assert source.is_symlink()
    assert source.resolve() == managed
    assert stat.S_IMODE(os.stat(managed).st_mode) == 0o400
    assert plan.mappings == {"secret shared_password": managed}


def test_fixture_external_secret_without_file_errors(tmp_path):
    step("create an external secret without a mapping")
    project = write_project(
        tmp_path, compose_text("secret/external_secret")
    )
    data = data_dir(tmp_path)

    step("check that preparing the fixture fails and names the file")
    with pytest.raises(SecretError, match="has no file") as info:
        prepare_secret_files(project, data)

    message = str(info.value)
    assert "secrets.json" in message
    assert "db_password" in message
    assert not data.exists()


def test_fixture_environment_secret_is_left_native(tmp_path):
    step("create an environment-based secret from the fixture")
    project = write_project(
        tmp_path, compose_text("secret/environment_secret")
    )
    data = data_dir(tmp_path)

    step("prepare secret files from the fixture")
    plan = prepare_secret_files(project, data)

    step("check nothing is written and no data folder is created")
    assert plan.mappings == {}
    assert not data.exists()


def test_fixture_file_config_is_registered(tmp_path):
    step("create an existing configs/app.conf file")
    (tmp_path / "configs").mkdir()
    source = tmp_path / "configs" / "app.conf"
    source.write_text("listen = true\n", encoding="utf-8")
    project = write_project(tmp_path, compose_text("secret/file_config"))
    data = data_dir(tmp_path)

    step("prepare config files from the fixture")
    plan = prepare_secret_files(project, data)

    step("check that the fixture config is registered")
    mapping = json.loads((data / "configs.json").read_text())
    assert mapping == {
        "version": 1,
        "configs": {"demo_app_conf": str(source.resolve())},
    }
    assert plan.mappings == {"config demo_app_conf": source.resolve()}


def test_fixture_explicit_mode_is_applied_to_native_file(tmp_path):
    step("create a secret file and use the mode fixture")
    compose = compose_text("secret/explicit_mode")
    (tmp_path / "secrets").mkdir()
    source = tmp_path / "secrets" / "db.txt"
    source.write_text("hunter2", encoding="utf-8")
    project = write_project(tmp_path, compose)

    step("prepare secret files from the fixture")
    prepare_secret_files(project, data_dir(tmp_path))

    step("check that the fixture file mode is 0400")
    assert stat.S_IMODE(os.stat(source).st_mode) == 0o400


def test_fixture_uid_and_gid_warn(tmp_path):
    step("create a secret that requests uid and gid from the fixture")
    compose = compose_text("secret/uid_gid")
    (tmp_path / "secrets").mkdir()
    (tmp_path / "secrets" / "db.txt").write_text("hunter2", encoding="utf-8")
    project = write_project(tmp_path, compose)

    step("prepare secret files from the fixture")
    plan = prepare_secret_files(project, data_dir(tmp_path))

    step("check that a warning says uid/gid are unsupported")
    assert any("uid/gid" in warning for warning in plan.warnings)
