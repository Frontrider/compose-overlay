from pathlib import Path
from types import SimpleNamespace

from app_manager.udocker_compose import NetworkManager


def _network(tmp_path, config, monkeypatch, host=([], [], [])):
    state = SimpleNamespace(
        get_resolv_conf_path=lambda name: tmp_path / f"{name}.resolv.conf"
    )
    monkeypatch.setattr(
        NetworkManager,
        "_host_resolver_settings",
        staticmethod(lambda: host),
    )
    return NetworkManager(
        state, SimpleNamespace(services={"web": config})
    )


def test_no_dns_options_leave_the_default_resolver(tmp_path, monkeypatch):
    network = _network(
        tmp_path,
        {},
        monkeypatch,
        host=(["1.1.1.1"], ["host.test"], ["ndots:5"]),
    )

    assert network.get_resolv_args("web") == []
    assert not (tmp_path / "web.resolv.conf").exists()


def test_explicit_dns_options_are_written_and_mounted(
    tmp_path, monkeypatch
):
    network = _network(
        tmp_path,
        {
            "dns": ["1.1.1.1", "8.8.8.8"],
            "dns_search": ["example.test"],
            "dns_opt": ["ndots:2"],
        },
        monkeypatch,
        host=(["9.9.9.9"], ["host.test"], ["ndots:5"]),
    )

    args = network.get_resolv_args("web")

    path = tmp_path / "web.resolv.conf"
    assert path.read_text() == (
        "nameserver 1.1.1.1\n"
        "nameserver 8.8.8.8\n"
        "search example.test\n"
        "options ndots:2\n"
    )
    assert args == [
        "-v",
        f"{path}:/etc/resolv.conf",
        "--novol=/etc/resolv.conf",
    ]


def test_missing_dns_fields_fall_back_to_the_host(tmp_path, monkeypatch):
    network = _network(
        tmp_path,
        {"dns": ["9.9.9.9"]},
        monkeypatch,
        host=(
            ["1.1.1.1"],
            ["host.test", "lan.test"],
            ["ndots:5", "timeout:1"],
        ),
    )

    network.get_resolv_args("web")

    path = tmp_path / "web.resolv.conf"
    assert path.read_text() == (
        "nameserver 9.9.9.9\n"
        "search host.test lan.test\n"
        "options ndots:5 timeout:1\n"
    )


def test_host_resolver_parser_reads_nameservers_search_and_options(
    monkeypatch,
):
    original = Path.read_text

    def fake_read_text(self, *args, **kwargs):
        if str(self) == "/etc/resolv.conf":
            return (
                "# generated\n"
                "nameserver 1.1.1.1\n"
                "nameserver 8.8.8.8\n"
                "search example.test lan.test\n"
                "options ndots:2 timeout:1\n"
            )
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", fake_read_text)

    assert NetworkManager._host_resolver_settings() == (
        ["1.1.1.1", "8.8.8.8"],
        ["example.test", "lan.test"],
        ["ndots:2", "timeout:1"],
    )


def test_host_resolver_parser_treats_domain_as_search(monkeypatch):
    original = Path.read_text

    def fake_read_text(self, *args, **kwargs):
        if str(self) == "/etc/resolv.conf":
            return "domain example.test\n"
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", fake_read_text)

    assert NetworkManager._host_resolver_settings() == (
        [],
        ["example.test"],
        [],
    )


def test_host_resolver_parser_tolerates_a_missing_file(monkeypatch):
    original = Path.read_text

    def fake_read_text(self, *args, **kwargs):
        if str(self) == "/etc/resolv.conf":
            raise OSError("missing")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", fake_read_text)

    assert NetworkManager._host_resolver_settings() == ([], [], [])
