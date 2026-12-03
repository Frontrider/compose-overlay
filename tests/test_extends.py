import pytest

from app_manager.project import Project, ProjectError, load_compose_document
from app_manager.udocker_compose import ComposeConfig
from compose_files import compose_text, stage_project
from steps import step


def fixture_project(tmp_path, name):
    compose = tmp_path / "compose.yaml"
    compose.write_text(
        compose_text(f"extends/{name}"), encoding="utf-8"
    )
    return Project(
        directory=tmp_path,
        compose_file=compose,
        project_name="demo",
    )


def load_services(tmp_path, name):
    return load_compose_document(fixture_project(tmp_path, name))["services"]


def test_same_file_extends_merges_mappings_sequences_and_scalars(tmp_path):
    step("load the same-file extends fixture")
    services = load_services(tmp_path, "same_file")
    app = services["app"]

    step("check inherited values and child overrides")
    assert app["image"] == "busybox"
    assert app["environment"] == {"BASE": "base", "OVERRIDE": "app"}
    assert app["cap_add"] == ["NET_ADMIN", "SYS_TIME"]
    assert app["command"] == ["sh", "-c", "echo app"]


def test_extends_merges_scalars_with_child_precedence(tmp_path):
    step("load the scalar merge fixture")
    app = load_services(tmp_path, "scalars")["app"]

    step("check inheritance and child overrides")
    assert app["image"] == "busybox"
    assert app["user"] == "1000"
    assert app["command"] == ["sh", "-c", "echo app"]


def test_extends_merges_environment_mappings(tmp_path):
    step("load the environment mapping fixture")
    app = load_services(tmp_path, "environment-mapping")["app"]

    step("check mapping keys merge with child values winning")
    assert app["environment"] == {
        "A": "one",
        "B": "app",
        "C": "three",
    }


def test_extends_merges_environment_list_syntax(tmp_path):
    step("load the environment list fixture")
    app = load_services(tmp_path, "environment-list")["app"]

    step("check list syntax merges like a mapping")
    assert app["environment"] == {
        "A": "one",
        "B": "app",
        "C": "three",
    }


def test_extends_merges_labels_mappings(tmp_path):
    step("load the labels fixture")
    app = load_services(tmp_path, "labels-mapping")["app"]

    step("check labels merge with child values winning")
    assert app["labels"] == {
        "base": "1",
        "shared": "app",
        "app": "2",
    }


def test_extends_appends_and_deduplicates_sequences(tmp_path):
    step("load the deduplicating sequence fixture")
    app = load_services(tmp_path, "sequences-dedupe")["app"]

    step("check base items come first and duplicates are removed")
    assert app["cap_add"] == [
        "NET_ADMIN",
        "SYS_TIME",
        "SYS_PTRACE",
    ]


def test_extends_deduplicates_dns_entries(tmp_path):
    step("load the dns fixture")
    app = load_services(tmp_path, "dns-dedupe")["app"]

    step("check dns entries are appended and duplicates are removed")
    assert app["dns"] == [
        "1.1.1.1",
        "8.8.8.8",
        "9.9.9.9",
    ]


def test_extends_merges_ports_with_deduplication(tmp_path):
    step("load the ports fixture")
    app = load_services(tmp_path, "ports")["app"]

    step("check ports append and duplicate mappings are removed")
    assert app["ports"] == [
        "8080:80",
        "8443:443",
        "9000:90",
    ]


def test_extends_merges_volumes_by_target(tmp_path):
    step("load the volumes fixture")
    app = load_services(tmp_path, "volumes-by-target")["app"]

    step("check child target replaces base and other targets append")
    assert app["volumes"] == [
        "other:/data",
        "cache:/cache",
        "logs:/logs",
    ]


def test_extends_merges_devices_by_target(tmp_path):
    step("load the devices fixture")
    app = load_services(tmp_path, "devices-by-target")["app"]

    step("check child target replaces base and other targets append")
    assert app["devices"] == [
        "/dev/b:/dev/x:r",
        "/dev/c:/dev/z:rwm",
        "/dev/d:/dev/w:rwm",
    ]


def test_extends_merges_healthcheck_mappings(tmp_path):
    step("load the healthcheck merge fixture")
    app = load_services(tmp_path, "healthcheck")["app"]

    step("check healthcheck keys merge with child values winning")
    assert app["healthcheck"] == {
        "test": ["CMD", "true"],
        "interval": "5s",
        "retries": 3,
    }


def test_extends_allows_disabling_a_base_healthcheck(tmp_path):
    step("load the healthcheck disable fixture")
    app = load_services(tmp_path, "healthcheck-disable")["app"]

    step("check the child can disable the inherited healthcheck")
    assert app["healthcheck"] == {
        "test": ["CMD", "true"],
        "disable": True,
    }


def test_extends_replaces_logging_when_driver_changes(tmp_path):
    step("load the logging fixture with a driver change")
    app = load_services(tmp_path, "logging-merge")["app"]

    step("check the child logging block replaces the base block")
    assert app["logging"] == {
        "driver": "local",
        "options": {"max-file": "3"},
    }


def test_extends_merges_logging_options_for_same_driver(tmp_path):
    step("load the logging fixture with a matching driver")
    app = load_services(tmp_path, "logging-merge-same-driver")["app"]

    step("check driver options merge with child values winning")
    assert app["logging"] == {
        "driver": "json-file",
        "options": {
            "max-size": "10m",
            "labels": "app",
            "max-file": "3",
        },
    }


def test_extends_merges_logging_options_when_one_driver_is_unset(tmp_path):
    step("load the logging fixture without a base driver")
    app = load_services(tmp_path, "logging-merge-no-base-driver")["app"]

    step("check the child driver is applied and options merge")
    assert app["logging"] == {
        "driver": "json-file",
        "options": {
            "max-size": "10m",
            "labels": "base",
            "max-file": "3",
        },
    }


def test_cross_file_extends_rebases_relative_paths(tmp_path):
    step("stage the cross-file fixture with its base compose file")
    directory = stage_project("extends/cross_file", tmp_path)
    project = Project(
        directory=directory,
        compose_file=directory / "compose.yaml",
        project_name="demo",
    )
    document = load_compose_document(project)
    app = document["services"]["app"]

    step("check paths still point at files beside the base compose file")
    assert app["env_file"] == str(
        (project.directory / "common.env").resolve()
    )
    assert app["volumes"] == [
        f"{(project.directory / 'data').resolve()}:/data"
    ]
    assert app["environment"] == {"FROM_FILE": "app"}

    step("check the engine sees the same merged service values")
    config = ComposeConfig(
        [project.compose_file],
        project_name="demo",
        project_directory=project.directory,
    )
    service = config.services["app"]
    assert service["image"] == "busybox"
    assert service["environment"]["FROM_FILE"] == "app"
    assert service["environment"]["EXTRA"] == "from-env-file"


def test_extends_merges_build_subkeys_path_aware(tmp_path):
    step("load the build merge fixture")
    app = load_services(tmp_path, "build-merge")["app"]

    step("check build context replaces but args and labels merge")
    assert app["build"]["context"] == "./app-context"
    assert app["build"]["dockerfile"] == "Basefile"
    assert app["build"]["args"] == {
        "A": "one",
        "B": "app",
        "C": "three",
    }
    assert app["build"]["labels"] == {
        "base": "1",
        "shared": "app",
    }
    assert app["build"]["extra_hosts"] == [
        "base-host:1.1.1.1",
        "app-host:2.2.2.2",
    ]


def test_extends_merges_deploy_subkeys_path_aware(tmp_path):
    step("load the deploy merge fixture")
    deploy = load_services(tmp_path, "deploy-merge")["app"]["deploy"]

    step("check scalars replace and nested fields merge")
    assert deploy["replicas"] == 2
    assert deploy["labels"] == {
        "base": "1",
        "shared": "app",
    }
    assert deploy["placement"]["constraints"] == [
        "node.role == manager",
        "node.labels.zone == east",
    ]
    assert deploy["resources"]["limits"] == {
        "cpus": "1",
        "memory": "1G",
    }


def test_extends_merges_depends_on_and_networks(tmp_path):
    step("load the merge-mappings fixture")
    app = load_services(tmp_path, "replace-mappings")["app"]

    step("check depends_on and networks merge by name")
    assert app["depends_on"] == {
        "db": {"condition": "service_started"},
        "cache": {"condition": "service_healthy"},
    }
    assert app["networks"] == {
        "default": {"aliases": ["base-alias"]},
        "frontend": {"aliases": ["app-alias"]},
    }


def test_extends_appends_extra_hosts(tmp_path):
    step("load the extra_hosts fixture")
    app = load_services(tmp_path, "extra-hosts")["app"]

    step("check extra_hosts entries are appended")
    assert app["extra_hosts"] == [
        "base-host:1.1.1.1",
        "shared-host:1.1.1.1",
        "shared-host:9.9.9.9",
    ]


def test_extends_merges_sysctls_in_list_and_mapping_forms(tmp_path):
    step("load the sysctls fixture")
    app = load_services(tmp_path, "sysctls")["app"]

    step("check list and mapping forms merge by key")
    assert app["sysctls"] == {
        "net.core.somaxconn": "1024",
        "kernel.msgmax": 131072,
    }


def test_extends_merges_configs_by_target(tmp_path):
    step("load the configs fixture")
    app = load_services(tmp_path, "configs-target")["app"]

    step("check the child config replaces the base target")
    assert app["configs"] == [
        {"source": "app-conf", "target": "/etc/app.conf"}
    ]


def test_extends_merges_secrets_by_target(tmp_path):
    step("load the secrets fixture")
    app = load_services(tmp_path, "secrets-target")["app"]

    step("check the child secret replaces the base target")
    assert app["secrets"] == [
        {"source": "app-secret", "target": "app-secret"}
    ]


def test_extends_keeps_equivalent_port_forms(tmp_path):
    step("load the ports fixture")
    app = load_services(tmp_path, "ports-unique")["app"]

    step("check equivalent short and long forms are both preserved")
    assert app["ports"] == [
        "8080:80",
        {"target": 80, "published": 8080, "protocol": "tcp"},
    ]


def test_extends_appends_blkio_device_entries(tmp_path):
    step("load the blkio fixture")
    app = load_services(tmp_path, "blkio-keyed")["app"]

    step("check device entries are appended")
    assert app["blkio_config"]["device_read_bps"] == [
        {"path": "/dev/a", "rate": "1mb"},
        {"path": "/dev/c", "rate": "2mb"},
        {"path": "/dev/a", "rate": "3mb"},
    ]


def test_extends_honors_reset_and_override_tags(tmp_path):
    step("load the merge-tags fixture")
    app = load_services(tmp_path, "merge-tags")["app"]

    step("check !override replaces and !reset removes values")
    assert app["ports"] == ["8443:443"]
    assert app["environment"] == {"KEEP": "base"}
    assert "dns" not in app


def test_extends_file_paths_are_relative_to_the_declaring_file(tmp_path):
    step("stage the nested extends file fixture")
    directory = stage_project("extends/file-base", tmp_path)
    project = Project(
        directory=directory,
        compose_file=directory / "compose.yaml",
        project_name="demo",
    )
    app = load_compose_document(project)["services"]["app"]

    step("check the nested file beside the declaring file was found")
    assert app["image"] == "busybox"
    assert app["user"] == "root"


def test_extends_rebases_additional_contexts_and_watch_paths(tmp_path):
    step("stage the path-fields fixture")
    directory = stage_project("extends/path-fields", tmp_path)
    project = Project(
        directory=directory,
        compose_file=directory / "compose.yaml",
        project_name="demo",
    )
    app = load_compose_document(project)["services"]["app"]
    common = directory / "common"

    step("check nested build and develop paths are rebased")
    assert app["build"]["context"] == str(common.resolve())
    assert app["build"]["additional_contexts"] == {
        "shared": str((common / "shared").resolve())
    }
    assert app["develop"]["watch"][0]["path"] == str(
        (common / "src").resolve()
    )


def test_extends_rejects_undefined_named_volume(tmp_path):
    step("load a fixture that references an undeclared volume")
    project = fixture_project(tmp_path, "undefined-volume")

    step("check the undefined volume is reported")
    with pytest.raises(ProjectError, match="undefined volume 'missing'"):
        load_compose_document(project)


def test_extends_cycle_is_rejected(tmp_path):
    step("load the cycle fixture")
    project = fixture_project(tmp_path, "cycle")

    step("check the cycle is reported")
    with pytest.raises(ProjectError, match="extends cycle"):
        load_compose_document(project)
