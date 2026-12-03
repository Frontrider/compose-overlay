from types import SimpleNamespace

from app_manager import udocker_compose as engine
from steps import step


class FakeResult:
    def __init__(self, returncode):
        self.returncode = returncode
        self.stdout = ""


def manager_with(monkeypatch, responses, service=None):
    calls = []

    def fake_udocker(*args, check=True, capture=False):
        calls.append(args)
        return FakeResult(responses[args[0]])

    monkeypatch.setattr(engine, "udocker", fake_udocker)
    config = SimpleNamespace(
        services={
            "app": service
            or {"image": "busybox:latest", "build": None},
        }
    )
    return engine.ServiceManager(config, None, None, None), calls


def test_ensure_image_does_not_pull_a_cached_image(monkeypatch):
    step("make the image appear locally available")
    manager, calls = manager_with(monkeypatch, {"inspect": 0})

    step("ensure the image is available")
    assert manager.ensure_image("app") is True

    step("check only the local image lookup ran")
    assert [call[0] for call in calls] == ["inspect"]


def test_ensure_image_pulls_a_missing_image(monkeypatch):
    step("make the image appear missing")
    manager, calls = manager_with(
        monkeypatch, {"inspect": 1, "pull": 0}
    )

    step("ensure the image is available")
    assert manager.ensure_image("app") is True

    step("check the image was pulled after the lookup")
    assert [call[0] for call in calls] == ["inspect", "pull"]


def test_ensure_image_reports_a_failed_pull(monkeypatch):
    step("make the image missing and the pull fail")
    manager, calls = manager_with(
        monkeypatch, {"inspect": 1, "pull": 1}
    )

    step("check ensure_image reports failure")
    assert manager.ensure_image("app") is False
    assert [call[0] for call in calls] == ["inspect", "pull"]


def test_ensure_image_does_not_pull_a_build_only_service(monkeypatch):
    step("make a build service whose image is missing")
    manager, calls = manager_with(
        monkeypatch,
        {"inspect": 1},
        service={"image": "demo_app:latest", "build": {"context": "."}},
    )

    step("check the missing build image is not pulled")
    assert manager.ensure_image("app") is False
    assert [call[0] for call in calls] == ["inspect"]
