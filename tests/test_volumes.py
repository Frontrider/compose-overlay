import json
import os
from pathlib import Path

import pytest

from app_manager.project import Project, expand_includes
from app_manager import volumes as volumes_module
from app_manager.volumes import (
    MAPPING_FILENAME,
    STATE_DIR,
    VOLUMES_DIR,
    VolumeError,
    prepare_volume_links,
)
from compose_files import compose_text, stage_project
from steps import step

LOCAL_COMPOSE = """\
services:
  db:
    image: postgres
    volumes:
      - db_data:/var/lib/postgresql/data
volumes:
  db_data:
"""

def write_project(tmp_path, text=LOCAL_COMPOSE, name="demo"):
    compose = tmp_path / "compose.yaml"
    compose.write_text(text, encoding="utf-8")
    return Project(directory=tmp_path, compose_file=compose, project_name=name)


def data_dir(tmp_path):
    return (tmp_path / "data").resolve()


def test_local_volume_goes_under_data_volumes(tmp_path):
    step("create a project with one named volume")
    project = write_project(tmp_path)
    data = data_dir(tmp_path)

    step("prepare the udocker volume links")
    plan = prepare_volume_links(project, data)

    step("check the volume lives under the data folder and is mapped")
    volume_path = (data / VOLUMES_DIR / "demo" / "db_data").resolve()
    assert plan.mappings == {"demo_db_data": volume_path}
    assert volume_path.is_dir()

    step("check the udocker volume link points at the data folder")
    link = tmp_path / STATE_DIR / VOLUMES_DIR
    assert link.is_symlink()
    assert link.resolve() == (data / VOLUMES_DIR / "demo").resolve()
    assert (link / "db_data").resolve() == volume_path

    step("check the mapping file records the volume path")
    mapping = json.loads((data / MAPPING_FILENAME).read_text())
    assert mapping == {
        "version": 1,
        "volumes": {"demo_db_data": str(volume_path)},
    }


def test_volume_declared_in_included_file_is_mapped(tmp_path):
    step("write a volume definition in an included compose file")
    base = tmp_path / "base.yml"
    base.write_text(
        "services:\n"
        "  db:\n"
        "    image: postgres\n"
        "    volumes:\n"
        "      - db_data:/var/lib/postgresql/data\n"
        "volumes:\n"
        "  db_data:\n",
        encoding="utf-8",
    )
    project = write_project(
        tmp_path, "include:\n  - base.yml\nservices: {}\n"
    )
    step("expand the includes and prepare the volume links")
    project = expand_includes(project)
    data = data_dir(tmp_path)

    plan = prepare_volume_links(project, data)

    step("check the included volume is mapped under the data folder")
    volume_path = (data / VOLUMES_DIR / "demo" / "db_data").resolve()
    assert plan.mappings == {"demo_db_data": volume_path}
    assert volume_path.is_dir()


def test_compose_file_is_never_modified(tmp_path):
    step("create a project with one named volume")
    project = write_project(tmp_path)

    step("prepare the udocker volume links")
    prepare_volume_links(project, data_dir(tmp_path))

    step("check the compose file was not modified")
    assert project.compose_file.read_text() == LOCAL_COMPOSE
    step("check no extra files were written next to the compose file")
    assert sorted(
        path.name for path in tmp_path.iterdir() if path.is_file()
    ) == ["compose.yaml"]


def test_second_run_is_stable(tmp_path):
    step("create a project with one named volume")
    project = write_project(tmp_path)
    data = data_dir(tmp_path)

    step("prepare the volume links twice")
    first = prepare_volume_links(project, data)
    second = prepare_volume_links(project, data)

    step("check both runs produce the same mapping")
    assert first.mappings == second.mappings
    step("check the mapping file and udocker link still exist")
    assert (data / MAPPING_FILENAME).is_file()
    assert (tmp_path / STATE_DIR / VOLUMES_DIR).is_symlink()


def test_no_volumes_is_a_no_op(tmp_path):
    step("create a project without named volumes")
    project = write_project(
        tmp_path, "services:\n  web:\n    image: nginx\n"
    )
    data = data_dir(tmp_path)

    step("prepare the volume links")
    plan = prepare_volume_links(project, data)

    step("check nothing was created")
    assert plan.mappings == {}
    assert not data.exists()
    assert not (tmp_path / STATE_DIR).exists()


def test_existing_mapping_is_used(tmp_path):
    project = write_project(tmp_path)
    data = data_dir(tmp_path)
    data.mkdir()
    step("write an existing mapping to a custom folder")
    custom = (tmp_path / "custom").resolve()
    (data / MAPPING_FILENAME).write_text(
        json.dumps(
            {"version": 1, "volumes": {"demo_db_data": str(custom)}}
        ),
        encoding="utf-8",
    )

    step("prepare the volume links")
    plan = prepare_volume_links(project, data)

    step("check the custom mapping is used and linked")
    slot = data / VOLUMES_DIR / "demo" / "db_data"
    assert plan.mappings == {"demo_db_data": custom}
    assert slot.is_symlink()
    assert slot.resolve() == custom
    assert custom.is_dir()
    loaded = json.loads((data / MAPPING_FILENAME).read_text())
    assert loaded["volumes"]["demo_db_data"] == str(custom)


def test_relative_mapping_is_resolved_against_data_folder(tmp_path):
    project = write_project(tmp_path)
    data = data_dir(tmp_path)
    data.mkdir()
    step("write a mapping with a relative volume path")
    (data / MAPPING_FILENAME).write_text(
        json.dumps(
            {"version": 1, "volumes": {"demo_db_data": "storage/db"}}
        ),
        encoding="utf-8",
    )

    step("prepare the volume links")
    plan = prepare_volume_links(project, data)

    step("check the relative path was resolved against the data folder")
    assert plan.mappings["demo_db_data"] == (data / "storage" / "db").resolve()


def test_volume_name_key_is_used(tmp_path):
    step("define a volume with an explicit name")
    compose = """\
services:
  db:
    image: postgres
volumes:
  db_data:
    name: shared-volume
"""
    project = write_project(tmp_path, compose)
    data = data_dir(tmp_path)

    step("prepare the volume links")
    plan = prepare_volume_links(project, data)

    step("check the explicit volume name is used as the mapping key")
    assert "shared-volume" in plan.mappings
    assert plan.mappings["shared-volume"] == (
        data / VOLUMES_DIR / "demo" / "db_data"
    ).resolve()


def test_non_local_driver_warns_but_is_stored_locally(tmp_path):
    step("define a volume with an unsupported nfs driver")
    compose = """\
services:
  cache:
    image: redis
volumes:
  cache:
    driver: nfs
"""
    project = write_project(tmp_path, compose)
    data = data_dir(tmp_path)

    step("prepare the volume links")
    plan = prepare_volume_links(project, data)

    step("check a warning is reported and the volume is stored locally")
    assert any("driver 'nfs' is not supported" in w for w in plan.warnings)
    assert plan.mappings["demo_cache"].is_dir()


def test_external_volume_requires_a_mapping(tmp_path):
    step("define an external volume named existing")
    compose = """\
services:
  db:
    image: postgres
volumes:
  shared:
    external: true
    name: existing
"""
    project = write_project(tmp_path, compose)
    data = data_dir(tmp_path)

    step("prepare the volume links without a mapping")
    with pytest.raises(VolumeError, match="has no entry") as info:
        prepare_volume_links(project, data)

    step("check the error names the volume and mapping file")
    message = str(info.value)
    assert '"existing"' in message
    assert str(data / MAPPING_FILENAME) in message
    assert not data.exists()


def test_external_volume_uses_mapping(tmp_path):
    step("define an external volume named existing")
    compose = """\
services:
  db:
    image: postgres
volumes:
  shared:
    external: true
    name: existing
"""
    project = write_project(tmp_path, compose)
    data = data_dir(tmp_path)
    data.mkdir()
    step("map the external volume to a folder with existing data")
    external = (tmp_path / "shared-data").resolve()
    external.mkdir()
    (external / "keep.txt").write_text("keep me", encoding="utf-8")
    mapping_document = {
        "version": 1,
        "volumes": {"existing": str(external)},
    }
    (data / MAPPING_FILENAME).write_text(
        json.dumps(mapping_document), encoding="utf-8"
    )

    step("prepare the volume links")
    plan = prepare_volume_links(project, data)

    step("check the external folder is linked and its data is untouched")
    slot = data / VOLUMES_DIR / "demo" / "shared"
    assert plan.mappings == {"existing": external}
    assert slot.is_symlink()
    assert slot.resolve() == external
    assert (slot / "keep.txt").read_text(encoding="utf-8") == "keep me"
    assert json.loads((data / MAPPING_FILENAME).read_text()) == mapping_document


def test_external_volume_without_name_uses_volume_key(tmp_path):
    step("define an external volume without a name")
    compose = """\
services:
  db:
    image: postgres
volumes:
  shared:
    external: true
"""
    project = write_project(tmp_path, compose)
    data = data_dir(tmp_path)
    data.mkdir()
    step("map the volume key to an external folder")
    external = (tmp_path / "shared-data").resolve()
    external.mkdir()
    (data / MAPPING_FILENAME).write_text(
        json.dumps({"version": 1, "volumes": {"shared": str(external)}}),
        encoding="utf-8",
    )

    step("prepare the volume links")
    plan = prepare_volume_links(project, data)

    step("check the volume key is used and linked")
    slot = data / VOLUMES_DIR / "demo" / "shared"
    assert plan.mappings == {"shared": external}
    assert slot.is_symlink()
    assert slot.resolve() == external


def test_external_volume_legacy_name_form(tmp_path):
    step("define an external volume using the legacy name form")
    compose = """\
services:
  db:
    image: postgres
volumes:
  shared:
    external:
      name: actual
"""
    project = write_project(tmp_path, compose)
    data = data_dir(tmp_path)
    data.mkdir()
    step("map the legacy name to an external folder")
    external = (tmp_path / "shared-data").resolve()
    external.mkdir()
    (data / MAPPING_FILENAME).write_text(
        json.dumps({"version": 1, "volumes": {"actual": str(external)}}),
        encoding="utf-8",
    )

    step("prepare the volume links")
    plan = prepare_volume_links(project, data)

    step("check the legacy name maps to the external folder")
    assert plan.mappings == {"actual": external}


def test_external_volume_target_must_exist(tmp_path):
    step("define an external volume named existing")
    compose = """\
services:
  db:
    image: postgres
volumes:
  shared:
    external: true
    name: existing
"""
    project = write_project(tmp_path, compose)
    data = data_dir(tmp_path)
    data.mkdir()
    step("map the volume to a folder that does not exist")
    missing = (tmp_path / "missing").resolve()
    (data / MAPPING_FILENAME).write_text(
        json.dumps({"version": 1, "volumes": {"existing": str(missing)}}),
        encoding="utf-8",
    )

    step("check preparation fails in both write and dry-run modes")
    for write in (True, False):
        with pytest.raises(VolumeError, match="not an existing directory"):
            prepare_volume_links(project, data, write=write)


def test_external_volume_target_must_be_a_directory(tmp_path):
    step("define an external volume named existing")
    compose = """\
services:
  db:
    image: postgres
volumes:
  shared:
    external: true
    name: existing
"""
    project = write_project(tmp_path, compose)
    data = data_dir(tmp_path)
    data.mkdir()
    step("map the volume to a regular file")
    target = tmp_path / "not-a-directory"
    target.write_text("file", encoding="utf-8")
    (data / MAPPING_FILENAME).write_text(
        json.dumps({"version": 1, "volumes": {"existing": str(target)}}),
        encoding="utf-8",
    )

    step("check preparation rejects a non-directory target")
    with pytest.raises(VolumeError, match="not an existing directory"):
        prepare_volume_links(project, data)


def test_external_volume_cannot_use_managed_tree(tmp_path):
    step("define an external volume named existing")
    compose = """\
services:
  db:
    image: postgres
volumes:
  shared:
    external: true
    name: existing
"""
    project = write_project(tmp_path, compose)
    data = data_dir(tmp_path)
    step("map the volume inside the managed volume tree")
    managed = data / VOLUMES_DIR / "demo" / "shared"
    managed.mkdir(parents=True)
    (data / MAPPING_FILENAME).write_text(
        json.dumps({"version": 1, "volumes": {"existing": str(managed)}}),
        encoding="utf-8",
    )

    step("check the mapping is refused with a hint to choose another folder")
    with pytest.raises(VolumeError, match="must map outside") as info:
        prepare_volume_links(project, data)

    assert "choose another directory" in str(info.value)


def test_external_volume_does_not_overwrite_existing_slot_data(tmp_path):
    step("define an external volume named existing")
    compose = """\
services:
  db:
    image: postgres
volumes:
  shared:
    external: true
    name: existing
"""
    project = write_project(tmp_path, compose)
    data = data_dir(tmp_path)
    step("map the volume to an external folder while slot data exists")
    slot = data / VOLUMES_DIR / "demo" / "shared"
    slot.mkdir(parents=True)
    (slot / "old.txt").write_text("old", encoding="utf-8")
    external = (tmp_path / "shared-data").resolve()
    external.mkdir()
    (data / MAPPING_FILENAME).write_text(
        json.dumps({"version": 1, "volumes": {"existing": str(external)}}),
        encoding="utf-8",
    )

    step("check the existing slot data is refused and left in place")
    with pytest.raises(VolumeError, match="already exists"):
        prepare_volume_links(project, data)

    assert (slot / "old.txt").read_text(encoding="utf-8") == "old"


def test_local_bind_driver_opts_uses_device_path(tmp_path):
    step("define a local bind volume pointing at a host folder")
    target = (tmp_path / "host-data").resolve()
    target.mkdir()
    compose = f"""\
services:
  cache:
    image: redis
volumes:
  cache:
    driver: local
    driver_opts:
      type: none
      o: bind
      device: {target}
"""
    project = write_project(tmp_path, compose)
    data = data_dir(tmp_path)

    step("prepare the volume links")
    plan = prepare_volume_links(project, data)

    step("check the device path is used and linked")
    slot = data / VOLUMES_DIR / "demo" / "cache"
    assert plan.mappings == {"demo_cache": target}
    assert slot.is_symlink()
    assert slot.resolve() == target
    loaded = json.loads((data / MAPPING_FILENAME).read_text())
    assert loaded["volumes"]["demo_cache"] == str(target)


def test_local_bind_relative_device_is_project_relative(tmp_path):
    step("define a local bind volume with a relative device path")
    target = (tmp_path / "host-data").resolve()
    target.mkdir()
    compose = """\
services:
  cache:
    image: redis
volumes:
  cache:
    driver: local
    driver_opts:
      type: none
      o: bind
      device: ./host-data
"""
    project = write_project(tmp_path, compose)
    data = data_dir(tmp_path)

    step("prepare the volume links")
    plan = prepare_volume_links(project, data)

    step("check the relative device resolves against the project folder")
    assert plan.mappings == {"demo_cache": target}


def test_local_bind_read_only_warns(tmp_path):
    step("define a read-only local bind volume")
    target = (tmp_path / "host-data").resolve()
    target.mkdir()
    compose = f"""\
services:
  cache:
    image: redis
volumes:
  cache:
    driver: local
    driver_opts:
      type: none
      o: rbind,ro
      device: {target}
"""
    project = write_project(tmp_path, compose)
    data = data_dir(tmp_path)

    step("prepare the volume links")
    plan = prepare_volume_links(project, data)

    step("check the volume maps to the host folder with a read-only warning")
    assert plan.mappings == {"demo_cache": target}
    assert any("read-only is not supported" in w for w in plan.warnings)


def test_mapping_file_overrides_compose_bind_path(tmp_path):
    step("define a local bind volume and a mapping to another folder")
    device_path = (tmp_path / "host-data").resolve()
    device_path.mkdir()
    mapped = (tmp_path / "mapped").resolve()
    compose = f"""\
services:
  cache:
    image: redis
volumes:
  cache:
    driver: local
    driver_opts:
      type: none
      o: bind
      device: {device_path}
"""
    project = write_project(tmp_path, compose)
    data = data_dir(tmp_path)
    data.mkdir()
    (data / MAPPING_FILENAME).write_text(
        json.dumps({"version": 1, "volumes": {"demo_cache": str(mapped)}}),
        encoding="utf-8",
    )

    step("prepare the volume links")
    plan = prepare_volume_links(project, data)

    step("check the mapped folder wins over the compose bind path")
    slot = data / VOLUMES_DIR / "demo" / "cache"
    assert plan.mappings == {"demo_cache": mapped}
    assert slot.is_symlink()
    assert slot.resolve() == mapped
    assert mapped.is_dir()
    assert any("ignored" in w for w in plan.warnings)


def test_unsupported_local_driver_options_warn(tmp_path):
    step("define a local volume with unsupported nfs options")
    compose = """\
services:
  cache:
    image: redis
volumes:
  cache:
    driver: local
    driver_opts:
      type: nfs
      o: addr=10.0.0.1,rw
      device: :/export
"""
    project = write_project(tmp_path, compose)
    data = data_dir(tmp_path)

    step("prepare the volume links")
    plan = prepare_volume_links(project, data)

    step("check a warning is reported and the volume is stored locally")
    assert any("driver options are not supported" in w for w in plan.warnings)
    assert plan.mappings["demo_cache"].is_dir()


def test_tmpfs_driver_uses_system_temp(tmp_path, monkeypatch):
    step("define a tmpfs volume")
    compose = """\
services:
  cache:
    image: redis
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
    project = write_project(tmp_path, compose)
    data = data_dir(tmp_path)
    step("point the tmpfs root at a test folder")
    temp_root = (tmp_path / "system-temp").resolve()
    monkeypatch.setattr(volumes_module, "_tmpfs_root", lambda: temp_root)

    step("prepare the volume links")
    plan = prepare_volume_links(project, data)

    step("check the volume is linked under the system temp folder")
    path = (temp_root / "demo" / "cache").resolve()
    slot = data / VOLUMES_DIR / "demo" / "cache"
    assert plan.mappings == {"demo_cache": path}
    assert slot.is_symlink()
    assert slot.resolve() == path
    assert path.is_dir()
    loaded = json.loads((data / MAPPING_FILENAME).read_text())
    assert loaded["volumes"]["demo_cache"] == str(path)
    assert any("tmpfs is emulated" in w for w in plan.warnings)
    assert not any("driver options are not supported" in w for w in plan.warnings)


def test_tmpfs_cleanup_deletes_data_and_unlinks(tmp_path, monkeypatch):
    step("define a tmpfs volume")
    compose = """\
services:
  cache:
    image: redis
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
    project = write_project(tmp_path, compose)
    data = data_dir(tmp_path)
    step("point the tmpfs root at a test folder")
    temp_root = (tmp_path / "system-temp").resolve()
    monkeypatch.setattr(volumes_module, "_tmpfs_root", lambda: temp_root)

    step("prepare the tmpfs volume links")
    prepare_volume_links(project, data)
    path = (temp_root / "demo" / "cache").resolve()
    slot = data / VOLUMES_DIR / "demo" / "cache"
    assert path.is_dir()
    assert slot.is_symlink()

    step("clean up the tmpfs volumes")
    warnings = volumes_module.cleanup_tmpfs_volumes(project, data)

    step("check the data and link are gone but the mapping file remains")
    assert warnings == ()
    assert not path.exists()
    assert not slot.exists()
    assert not slot.is_symlink()
    assert (data / MAPPING_FILENAME).exists()


def test_tmpfs_cleanup_unlinks_custom_mapping_without_deleting(
    tmp_path, monkeypatch
):
    step("define a tmpfs volume mapped to a custom folder")
    compose = """\
services:
  cache:
    image: redis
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
    project = write_project(tmp_path, compose)
    data = data_dir(tmp_path)
    data.mkdir()
    custom = (tmp_path / "custom-tmpfs").resolve()
    custom.mkdir()
    (data / MAPPING_FILENAME).write_text(
        json.dumps({"version": 1, "volumes": {"demo_cache": str(custom)}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        volumes_module, "_tmpfs_root", lambda: (tmp_path / "system-temp").resolve()
    )

    step("prepare the volume links")
    prepare_volume_links(project, data)
    slot = data / VOLUMES_DIR / "demo" / "cache"
    assert slot.is_symlink()

    step("clean up the tmpfs volumes")
    warnings = volumes_module.cleanup_tmpfs_volumes(project, data)

    step("check the custom folder is kept and only the link is removed")
    assert custom.is_dir()
    assert not slot.exists()
    assert not slot.is_symlink()
    assert any("outside" in warning for warning in warnings)


def test_tmpfs_cleanup_orphans_undeletable_data(tmp_path, monkeypatch):
    step("define a tmpfs volume")
    compose = """\
services:
  cache:
    image: redis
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
    project = write_project(tmp_path, compose)
    data = data_dir(tmp_path)
    temp_root = (tmp_path / "system-temp").resolve()
    monkeypatch.setattr(volumes_module, "_tmpfs_root", lambda: temp_root)

    step("prepare the tmpfs volume links")
    prepare_volume_links(project, data)
    path = (temp_root / "demo" / "cache").resolve()
    slot = data / VOLUMES_DIR / "demo" / "cache"
    (path / "sentinel").write_text("old", encoding="utf-8")

    def fail_rmtree(target, *args, **kwargs):
        raise OSError("busy")

    step("make deletion fail and clean up the volume")
    monkeypatch.setattr(volumes_module.shutil, "rmtree", fail_rmtree)

    warnings = volumes_module.cleanup_tmpfs_volumes(project, data)

    step("check the data was moved aside and the link removed")
    assert not path.exists()
    assert not slot.exists()
    assert not slot.is_symlink()
    orphans = list((temp_root / "demo").glob(".cache.stale-*"))
    assert len(orphans) == 1
    assert (orphans[0] / "sentinel").read_text(encoding="utf-8") == "old"
    assert any("moved it" in warning for warning in warnings)

    prepare_volume_links(project, data)

    step("check a restart creates a fresh volume")
    assert path.is_dir()
    assert not (path / "sentinel").exists()
    assert slot.is_symlink()


def test_tmpfs_cleanup_uses_fresh_path_when_orphan_fails(tmp_path, monkeypatch):
    step("define a tmpfs volume")
    compose = """\
services:
  cache:
    image: redis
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
    project = write_project(tmp_path, compose)
    data = data_dir(tmp_path)
    temp_root = (tmp_path / "system-temp").resolve()
    monkeypatch.setattr(volumes_module, "_tmpfs_root", lambda: temp_root)

    step("prepare the tmpfs volume links")
    prepare_volume_links(project, data)
    path = (temp_root / "demo" / "cache").resolve()
    slot = data / VOLUMES_DIR / "demo" / "cache"
    (path / "sentinel").write_text("old", encoding="utf-8")

    def fail_rmtree(target, *args, **kwargs):
        raise OSError("busy")

    step("make deletion and renaming fail, then clean up the volume")
    monkeypatch.setattr(volumes_module.shutil, "rmtree", fail_rmtree)
    monkeypatch.setattr(
        volumes_module, "_rename_temp_path", lambda path, target: False
    )

    warnings = volumes_module.cleanup_tmpfs_volumes(project, data)

    step("check the old data is kept and the mapping points at a fresh folder")
    assert path.is_dir()
    assert (path / "sentinel").read_text(encoding="utf-8") == "old"
    assert not slot.exists()
    loaded = json.loads((data / MAPPING_FILENAME).read_text())
    fresh = Path(loaded["volumes"]["demo_cache"])
    assert fresh != path
    assert fresh.is_relative_to(temp_root)
    assert any("next start will use" in warning for warning in warnings)

    prepare_volume_links(project, data)

    step("check a restart uses the fresh folder")
    assert fresh.is_dir()
    assert not (fresh / "sentinel").exists()
    assert slot.is_symlink()
    assert slot.resolve() == fresh.resolve()


def test_existing_udocker_volumes_are_migrated(tmp_path):
    step("create an old udocker volume containing data")
    project = write_project(tmp_path)
    old = tmp_path / STATE_DIR / VOLUMES_DIR / "db_data"
    old.mkdir(parents=True)
    (old / "data.txt").write_text("keep me", encoding="utf-8")
    data = data_dir(tmp_path)

    step("prepare the volume links")
    prepare_volume_links(project, data)

    step("check the data moved and the udocker link was repointed")
    new = data / VOLUMES_DIR / "demo" / "db_data" / "data.txt"
    assert new.read_text(encoding="utf-8") == "keep me"
    link = tmp_path / STATE_DIR / VOLUMES_DIR
    assert link.is_symlink()
    assert link.resolve() == (data / VOLUMES_DIR / "demo").resolve()


def test_volume_data_is_moved_to_a_new_mapping(tmp_path):
    step("create a project and prepare its volume links")
    project = write_project(tmp_path)
    data = data_dir(tmp_path)
    prepare_volume_links(project, data)

    old = data / VOLUMES_DIR / "demo" / "db_data"
    (old / "data.txt").write_text("keep me", encoding="utf-8")

    step("point the mapping at a new folder")
    moved = (tmp_path / "moved").resolve()
    (data / MAPPING_FILENAME).write_text(
        json.dumps(
            {"version": 1, "volumes": {"demo_db_data": str(moved)}}
        ),
        encoding="utf-8",
    )

    step("prepare the volume links again")
    prepare_volume_links(project, data)

    step("check the data was moved and the volume linked to the new folder")
    slot = data / VOLUMES_DIR / "demo" / "db_data"
    assert slot.is_symlink()
    assert slot.resolve() == moved
    assert (moved / "data.txt").read_text(encoding="utf-8") == "keep me"


def test_conflicting_volume_data_is_refused(tmp_path):
    step("create a project and prepare its volume links")
    project = write_project(tmp_path)
    data = data_dir(tmp_path)
    prepare_volume_links(project, data)

    slot = data / VOLUMES_DIR / "demo" / "db_data"
    (slot / "old.txt").write_text("old", encoding="utf-8")
    step("point the mapping at a folder that already has data")
    custom = (tmp_path / "custom").resolve()
    custom.mkdir()
    (custom / "new.txt").write_text("new", encoding="utf-8")
    (data / MAPPING_FILENAME).write_text(
        json.dumps(
            {"version": 1, "volumes": {"demo_db_data": str(custom)}}
        ),
        encoding="utf-8",
    )

    step("check preparation is refused and both sets of data are kept")
    with pytest.raises(VolumeError, match="both"):
        prepare_volume_links(project, data)

    assert (slot / "old.txt").read_text(encoding="utf-8") == "old"
    assert (custom / "new.txt").read_text(encoding="utf-8") == "new"


def test_dry_run_writes_nothing(tmp_path):
    step("create a project with one named volume")
    project = write_project(tmp_path)
    data = data_dir(tmp_path)

    step("prepare the volume links in dry-run mode")
    plan = prepare_volume_links(project, data, write=False)

    step("check the planned mapping exists but nothing was written")
    assert plan.mappings == {
        "demo_db_data": (data / VOLUMES_DIR / "demo" / "db_data").resolve()
    }
    assert not data.exists()
    assert not (tmp_path / STATE_DIR).exists()


def test_malformed_mapping_file_is_rejected(tmp_path):
    project = write_project(tmp_path)
    data = data_dir(tmp_path)
    data.mkdir()
    step("write a malformed mapping file")
    (data / MAPPING_FILENAME).write_text("{", encoding="utf-8")

    step("check preparation reports it cannot read the volume map")
    with pytest.raises(VolumeError, match="cannot read volume map"):
        prepare_volume_links(project, data)


def test_bad_mapping_entry_is_rejected(tmp_path):
    project = write_project(tmp_path)
    data = data_dir(tmp_path)
    data.mkdir()
    step("write a mapping entry that is not a path")
    (data / MAPPING_FILENAME).write_text(
        json.dumps({"version": 1, "volumes": {"demo_db_data": 5}}),
        encoding="utf-8",
    )

    step("check preparation rejects the bad mapping entry")
    with pytest.raises(VolumeError, match="must map to a directory path"):
        prepare_volume_links(project, data)


def test_unknown_mapping_keys_are_preserved(tmp_path):
    project = write_project(tmp_path)
    data = data_dir(tmp_path)
    data.mkdir()
    step("write a mapping file with an extra key")
    (data / MAPPING_FILENAME).write_text(
        json.dumps(
            {"version": 1, "note": "keep", "volumes": {}}
        ),
        encoding="utf-8",
    )

    step("prepare the volume links")
    prepare_volume_links(project, data)

    step("check the extra key is preserved and the volume was added")
    loaded = json.loads((data / MAPPING_FILENAME).read_text())
    assert loaded["note"] == "keep"
    assert "demo_db_data" in loaded["volumes"]


def test_unsupported_yaml_tag_is_reported(tmp_path):
    step("write a compose file with an unsupported yaml tag")
    compose = """\
services:
  web:
    image: nginx
    ports: !unknown []
volumes: {}
"""
    project = write_project(tmp_path, compose)

    step("check preparation reports a parse error")
    with pytest.raises(VolumeError, match="cannot parse"):
        prepare_volume_links(project, data_dir(tmp_path))


def test_invalid_volume_name_is_reported(tmp_path):
    step("define a volume with an invalid name")
    compose = """\
services:
  db:
    image: postgres
volumes:
  "bad/name": {}
"""
    project = write_project(tmp_path, compose)

    step("check preparation reports the invalid volume name")
    with pytest.raises(VolumeError, match="invalid volume name"):
        prepare_volume_links(project, data_dir(tmp_path))


def test_project_name_is_normalized_from_directory(tmp_path):
    step("create a project folder whose name contains a space")
    project_dir = tmp_path / "My App"
    project_dir.mkdir()
    compose = project_dir / "compose.yaml"
    compose.write_text(LOCAL_COMPOSE, encoding="utf-8")
    project = Project(directory=project_dir, compose_file=compose)
    data = data_dir(tmp_path)

    step("prepare the volume links")
    plan = prepare_volume_links(project, data)

    step("check the project name was normalized in the mapping")
    assert plan.mappings == {
        "myapp_db_data": (
            data / VOLUMES_DIR / "myapp" / "db_data"
        ).resolve()
    }


def test_interpolated_volume_name_is_resolved(tmp_path, monkeypatch):
    step("define a volume whose name uses interpolation")
    monkeypatch.setenv("DB_VOLUME", "shared-volume")
    compose = """\
services:
  db:
    image: postgres
volumes:
  db_data:
    name: ${DB_VOLUME}
"""
    project = write_project(tmp_path, compose)
    data = data_dir(tmp_path)

    step("prepare the volume links")
    plan = prepare_volume_links(project, data)

    step("check the interpolated name is used")
    assert plan.mappings == {
        "shared-volume": (
            data / VOLUMES_DIR / "demo" / "db_data"
        ).resolve()
    }


def test_interpolated_volume_key_is_resolved(tmp_path, monkeypatch):
    step("define a volume key that uses interpolation")
    monkeypatch.setenv("DB_VOLUME", "dbdata")
    compose = """\
services:
  db:
    image: postgres
volumes:
  "${DB_VOLUME}": {}
"""
    project = write_project(tmp_path, compose)
    data = data_dir(tmp_path)

    step("prepare the volume links")
    plan = prepare_volume_links(project, data)

    step("check the interpolated volume key is mapped")
    assert plan.mappings == {
        "demo_dbdata": (
            data / VOLUMES_DIR / "demo" / "dbdata"
        ).resolve()
    }


def test_slot_and_data_path_are_the_same_directory(tmp_path):
    step("create a project with one named volume")
    project = write_project(tmp_path)
    data = data_dir(tmp_path)

    step("prepare the volume links")
    prepare_volume_links(project, data)

    step("check the slot and the udocker link are the same directory")
    slot = data / VOLUMES_DIR / "demo" / "db_data"
    via_link = tmp_path / STATE_DIR / VOLUMES_DIR / "db_data"
    assert os.path.samefile(slot, via_link)


def test_fixture_named_volume_is_mapped(tmp_path):
    step("load the named volume fixture and prepare the volume links")
    project = write_project(tmp_path, compose_text("volumes/named-volume"))
    data = data_dir(tmp_path)
    plan = prepare_volume_links(project, data)

    step("check the fixture volume is mapped under the data folder")
    assert plan.mappings == {
        "demo_db_data": (data / VOLUMES_DIR / "demo" / "db_data").resolve()
    }


def test_fixture_included_volume_is_staged(tmp_path):
    step("stage the fixture with its included compose file")
    project_dir = stage_project("volumes/included-volume", tmp_path)
    project = Project(
        directory=project_dir,
        compose_file=project_dir / "compose.yaml",
        project_name="demo",
    )
    project = expand_includes(project)

    step("prepare the volume links from the expanded fixture")
    data = data_dir(tmp_path)
    plan = prepare_volume_links(project, data)

    step("check the included volume is mapped under the data folder")
    assert plan.mappings == {
        "demo_db_data": (data / VOLUMES_DIR / "demo" / "db_data").resolve()
    }


def test_fixture_no_volumes_is_a_no_op(tmp_path):
    step("load the no-volumes fixture and prepare the volume links")
    project = write_project(tmp_path, compose_text("volumes/no-volumes"))
    plan = prepare_volume_links(project, data_dir(tmp_path))

    step("check the fixture creates no mappings or data")
    assert plan.mappings == {}
    assert not data_dir(tmp_path).exists()


def test_fixture_explicit_volume_name_uses_name_key(tmp_path):
    step("load the explicit volume name fixture")
    project = write_project(
        tmp_path, compose_text("volumes/explicit-volume-name")
    )
    data = data_dir(tmp_path)
    plan = prepare_volume_links(project, data)

    step("check the explicit name is used as the mapping key")
    assert plan.mappings == {
        "shared-volume": (
            data / VOLUMES_DIR / "demo" / "db_data"
        ).resolve()
    }


def test_fixture_nfs_driver_warns(tmp_path):
    step("load the nfs driver fixture")
    project = write_project(tmp_path, compose_text("volumes/nfs-driver"))
    plan = prepare_volume_links(project, data_dir(tmp_path))

    step("check the fixture volume is stored locally with a warning")
    assert any("driver 'nfs' is not supported" in w for w in plan.warnings)
    assert plan.mappings["demo_cache"].is_dir()


def test_fixture_external_volume_named_requires_mapping(tmp_path):
    step("load the named external volume fixture without a mapping")
    project = write_project(
        tmp_path, compose_text("volumes/external-volume-named")
    )

    step("check preparation requires a mapping entry")
    with pytest.raises(VolumeError, match="has no entry"):
        prepare_volume_links(project, data_dir(tmp_path))


def test_fixture_external_volume_key_uses_volume_key(tmp_path):
    step("load the unnamed external volume fixture and map its key")
    project = write_project(
        tmp_path, compose_text("volumes/external-volume-key")
    )
    data = data_dir(tmp_path)
    data.mkdir()
    external = (tmp_path / "shared-data").resolve()
    external.mkdir()
    (data / MAPPING_FILENAME).write_text(
        json.dumps({"version": 1, "volumes": {"shared": str(external)}}),
        encoding="utf-8",
    )

    step("check the volume key maps to the external folder")
    plan = prepare_volume_links(project, data)
    assert plan.mappings == {"shared": external}


def test_fixture_external_volume_legacy_name(tmp_path):
    step("load the legacy external volume fixture and map its name")
    project = write_project(
        tmp_path, compose_text("volumes/external-volume-legacy")
    )
    data = data_dir(tmp_path)
    data.mkdir()
    external = (tmp_path / "shared-data").resolve()
    external.mkdir()
    (data / MAPPING_FILENAME).write_text(
        json.dumps({"version": 1, "volumes": {"actual": str(external)}}),
        encoding="utf-8",
    )

    step("check the legacy name maps to the external folder")
    plan = prepare_volume_links(project, data)
    assert plan.mappings == {"actual": external}


def test_fixture_local_bind_device_placeholder(tmp_path):
    step("load the local bind fixture with a substituted device path")
    target = (tmp_path / "host-data").resolve()
    target.mkdir()
    project = write_project(
        tmp_path, compose_text("volumes/local-bind-device", TARGET=target)
    )
    data = data_dir(tmp_path)
    plan = prepare_volume_links(project, data)

    step("check the substituted device path is mapped and linked")
    slot = data / VOLUMES_DIR / "demo" / "cache"
    assert plan.mappings == {"demo_cache": target}
    assert slot.is_symlink()
    assert slot.resolve() == target


def test_fixture_local_bind_relative_device(tmp_path):
    step("load the relative local bind fixture")
    target = (tmp_path / "host-data").resolve()
    target.mkdir()
    project = write_project(
        tmp_path, compose_text("volumes/local-bind-relative-device")
    )
    plan = prepare_volume_links(project, data_dir(tmp_path))

    step("check the relative device resolves against the project folder")
    assert plan.mappings == {"demo_cache": target}


def test_fixture_local_bind_read_only_warns(tmp_path):
    step("load the read-only local bind fixture")
    target = (tmp_path / "host-data").resolve()
    target.mkdir()
    project = write_project(
        tmp_path, compose_text("volumes/local-bind-read-only", TARGET=target)
    )
    plan = prepare_volume_links(project, data_dir(tmp_path))

    step("check the fixture maps to the host folder with a warning")
    assert plan.mappings == {"demo_cache": target}
    assert any("read-only is not supported" in w for w in plan.warnings)


def test_fixture_unsupported_driver_options_warn(tmp_path):
    step("load the unsupported driver options fixture")
    project = write_project(
        tmp_path, compose_text("volumes/unsupported-driver-options")
    )
    plan = prepare_volume_links(project, data_dir(tmp_path))

    step("check the fixture volume is stored locally with a warning")
    assert any("driver options are not supported" in w for w in plan.warnings)
    assert plan.mappings["demo_cache"].is_dir()


def test_fixture_tmpfs_volume_uses_system_temp(tmp_path, monkeypatch):
    step("load the tmpfs fixture and point its root at a test folder")
    project = write_project(tmp_path, compose_text("volumes/tmpfs-volume"))
    temp_root = (tmp_path / "system-temp").resolve()
    monkeypatch.setattr(volumes_module, "_tmpfs_root", lambda: temp_root)

    step("prepare the volume links and check the tmpfs location")
    plan = prepare_volume_links(project, data_dir(tmp_path))
    assert plan.mappings == {
        "demo_cache": (temp_root / "demo" / "cache").resolve()
    }
    assert any("tmpfs is emulated" in w for w in plan.warnings)


def test_fixture_unsupported_yaml_tag_is_reported(tmp_path):
    step("load the unsupported yaml tag fixture")
    project = write_project(
        tmp_path, compose_text("volumes/unsupported-yaml-tag")
    )

    step("check preparation reports a parse error")
    with pytest.raises(VolumeError, match="cannot parse"):
        prepare_volume_links(project, data_dir(tmp_path))


def test_fixture_invalid_volume_name_is_reported(tmp_path):
    step("load the invalid volume name fixture")
    project = write_project(
        tmp_path, compose_text("volumes/invalid-volume-name")
    )

    step("check preparation reports the invalid volume name")
    with pytest.raises(VolumeError, match="invalid volume name"):
        prepare_volume_links(project, data_dir(tmp_path))


def test_fixture_interpolated_volume_name_is_resolved(tmp_path, monkeypatch):
    step("load the interpolated volume name fixture")
    monkeypatch.setenv("DB_VOLUME", "shared-volume")
    project = write_project(
        tmp_path, compose_text("volumes/interpolated-volume-name")
    )
    data = data_dir(tmp_path)
    plan = prepare_volume_links(project, data)

    step("check the interpolated name is used")
    assert plan.mappings == {
        "shared-volume": (
            data / VOLUMES_DIR / "demo" / "db_data"
        ).resolve()
    }


def test_fixture_interpolated_volume_key_is_resolved(tmp_path, monkeypatch):
    step("load the interpolated volume key fixture")
    monkeypatch.setenv("DB_VOLUME", "dbdata")
    project = write_project(
        tmp_path, compose_text("volumes/interpolated-volume-key")
    )
    data = data_dir(tmp_path)
    plan = prepare_volume_links(project, data)

    step("check the interpolated key is mapped")
    assert plan.mappings == {
        "demo_dbdata": (
            data / VOLUMES_DIR / "demo" / "dbdata"
        ).resolve()
    }
