import resource
from types import SimpleNamespace

from app_manager.udocker_compose import ServiceManager


def _manager(ulimits):
    manager = SimpleNamespace(
        config=SimpleNamespace(services={"web": {"ulimits": ulimits}})
    )
    manager._limit_value = ServiceManager._limit_value
    return manager


def test_limit_value_accepts_numbers_and_unlimited():
    assert ServiceManager._limit_value(256) == 256
    assert ServiceManager._limit_value("256") == 256
    assert ServiceManager._limit_value("unlimited") == resource.RLIM_INFINITY
    assert ServiceManager._limit_value("infinity") == resource.RLIM_INFINITY
    assert ServiceManager._limit_value("-1") == resource.RLIM_INFINITY


def test_limit_value_rejects_invalid_values():
    assert ServiceManager._limit_value(None) is None
    assert ServiceManager._limit_value(True) is None
    assert ServiceManager._limit_value("not-a-number") is None


def test_ulimit_values_support_soft_hard_and_scalar_forms():
    limits = ServiceManager._ulimit_values(
        _manager(
            {
                "nofile": {"soft": 128, "hard": 256},
                "core": 0,
                "nproc": {"soft": 64},
                "stack": {"hard": 512},
            }
        ),
        "web",
    )

    assert set(limits) == {
        (resource.RLIMIT_NOFILE, 128, 256),
        (resource.RLIMIT_CORE, 0, 0),
        (resource.RLIMIT_NPROC, 64, 64),
        (resource.RLIMIT_STACK, 512, 512),
    }


def test_ulimit_values_ignore_unknown_names(capsys):
    limits = ServiceManager._ulimit_values(
        _manager({"does_not_exist": 1, "nofile": 16}), "web"
    )

    assert limits == [(resource.RLIMIT_NOFILE, 16, 16)]
    assert "does_not_exist" in capsys.readouterr().err


def test_ulimit_values_ignore_missing_configuration():
    assert ServiceManager._ulimit_values(_manager(None), "web") == []
    assert ServiceManager._ulimit_values(_manager([]), "web") == []
