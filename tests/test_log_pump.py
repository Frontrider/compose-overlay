import types
from types import SimpleNamespace

import pytest

from app_manager.log_pump import RotatingWriter, parse_size
from app_manager.udocker_compose import ServiceManager, UdockerCompose


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (10, 10),
        ("10", 10),
        ("10b", 10),
        ("10k", 10 * 1024),
        ("1.5m", int(1.5 * 1024 ** 2)),
        ("1mb", 1024 ** 2),
        ("1MiB", 1024 ** 2),
        ("1g", 1024 ** 3),
    ],
)
def test_parse_size(value, expected):
    assert parse_size(value) == expected


def test_parse_size_rejects_invalid_values():
    with pytest.raises(ValueError):
        parse_size("not-a-size")


def test_rotating_writer_keeps_configured_backups(tmp_path):
    path = tmp_path / "service.log"
    writer = RotatingWriter(path, max_bytes=8, backup_count=2)

    writer.write(b"12345678")
    writer.write(b"abcdefgh")
    writer.write(b"ABCDEFGH")

    assert path.read_text() == "ABCDEFGH"
    assert (tmp_path / "service.log.1").read_text() == "abcdefgh"
    assert (tmp_path / "service.log.2").read_text() == "12345678"
    assert not (tmp_path / "service.log.3").exists()


def test_rotating_writer_splits_one_oversized_write(tmp_path):
    path = tmp_path / "service.log"
    writer = RotatingWriter(path, max_bytes=8, backup_count=2)

    writer.write(b"a" * 20)

    assert path.read_text() == "aaaa"
    assert (tmp_path / "service.log.1").read_text() == "aaaaaaaa"
    assert (tmp_path / "service.log.2").read_text() == "aaaaaaaa"


def test_rotating_writer_max_file_one_discards_old_data(tmp_path):
    path = tmp_path / "service.log"
    writer = RotatingWriter(path, max_bytes=4, backup_count=0)

    writer.write(b"aaaa")
    writer.write(b"bbbb")

    assert path.read_text() == "bbbb"
    assert not (tmp_path / "service.log.1").exists()


def _manager(logging):
    config = SimpleNamespace(
        services={"web": {"logging": logging}}
    )
    return SimpleNamespace(config=config)


def test_rotation_settings_reads_max_size_and_max_file():
    manager = _manager(
        {
            "driver": "json-file",
            "options": {"max-size": "1k", "max-file": "3"},
        }
    )

    assert ServiceManager._rotation_settings(manager, "web") == (1024, 2)


def test_rotation_settings_defaults_to_one_file():
    manager = _manager(
        {"driver": "json-file", "options": {"max-size": "10m"}}
    )

    assert ServiceManager._rotation_settings(manager, "web") == (
        10 * 1024 ** 2,
        0,
    )


def test_rotation_settings_ignores_unsupported_driver():
    manager = _manager(
        {
            "driver": "syslog",
            "options": {"max-size": "1k", "max-file": "2"},
        }
    )

    assert ServiceManager._rotation_settings(manager, "web") is None


def test_rotation_settings_requires_max_size():
    manager = _manager(
        {"driver": "json-file", "options": {"max-file": "2"}}
    )

    assert ServiceManager._rotation_settings(manager, "web") is None


@pytest.mark.parametrize(
    "logging",
    [
        None,
        "json-file",
        {},
        {"driver": "json-file"},
        {"driver": "json-file", "options": {"max-size": "nope"}},
        {"driver": "json-file", "options": {"max-size": "0"}},
        {
            "driver": "json-file",
            "options": {"max-size": "1k", "max-file": "nope"},
        },
        {
            "driver": "json-file",
            "options": {"max-size": "1k", "max-file": "0"},
        },
        {"driver": "json-file", "options": ["max-size=1k"]},
    ],
)
def test_rotation_settings_rejects_invalid_values(logging):
    assert ServiceManager._rotation_settings(_manager(logging), "web") is None


def test_log_history_ignores_non_numeric_backups(tmp_path):
    current = tmp_path / "web.log"
    current.write_text("new\n")
    (tmp_path / "web.log.1").write_text("old\n")
    (tmp_path / "web.log.tmp").write_text("temporary\n")

    manager = SimpleNamespace(
        state=SimpleNamespace(get_log_path=lambda name: current)
    )
    manager._log_history_paths = types.MethodType(
        UdockerCompose._log_history_paths, manager
    )

    assert UdockerCompose._read_log_history(manager, "web", None) == [
        "old",
        "new",
    ]


def _logs_command(tmp_path):
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    (log_dir / "web.log").write_text("new\n")
    (log_dir / "web.log.1").write_text("old\n")

    state = SimpleNamespace(
        init=lambda: None,
        get_log_path=lambda name: log_dir / f"{name}.log",
    )
    config = SimpleNamespace(
        services={"web": {}},
        get_startup_order=lambda: ["web"],
        get_service_names=lambda: ["web"],
    )
    manager = SimpleNamespace(state=state, config=config)
    for name in (
        "_filter_services",
        "_log_history_paths",
        "_read_log_history",
    ):
        setattr(
            manager,
            name,
            types.MethodType(getattr(UdockerCompose, name), manager),
        )
    return manager


def test_logs_command_reads_rotated_history(tmp_path, capsys):
    manager = _logs_command(tmp_path)

    UdockerCompose.cmd_logs(manager, ["web"], tail=None)

    output = capsys.readouterr().out
    assert "old" in output
    assert "new" in output


def test_logs_command_honors_tail_across_rotated_history(tmp_path, capsys):
    manager = _logs_command(tmp_path)

    UdockerCompose.cmd_logs(manager, ["web"], tail=1)

    output = capsys.readouterr().out
    assert "old" not in output
    assert "new" in output


def test_log_history_reads_rotated_files_oldest_first(tmp_path):
    current = tmp_path / "web.log"
    current.write_text("new\n")
    (tmp_path / "web.log.1").write_text("old\n")

    manager = SimpleNamespace(
        state=SimpleNamespace(get_log_path=lambda name: current)
    )
    manager._log_history_paths = types.MethodType(
        UdockerCompose._log_history_paths, manager
    )

    assert UdockerCompose._read_log_history(manager, "web", None) == [
        "old",
        "new",
    ]
    assert UdockerCompose._read_log_history(manager, "web", 1) == ["new"]
