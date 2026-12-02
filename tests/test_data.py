import pytest

from app_manager.data import DATA_ENV, DataError, resolve_data_dir
from steps import step


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    monkeypatch.delenv(DATA_ENV, raising=False)
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)


def test_explicit_flag_wins(tmp_path, monkeypatch):
    step("set COMPOSE_OVERLAY_DATA and XDG_DATA_HOME to conflicting values")
    monkeypatch.setenv(DATA_ENV, str(tmp_path / "from-env"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))

    step("resolve the data folder with an explicit --data path")
    resolved = resolve_data_dir(str(tmp_path / "from-flag"))

    step("check that the explicit path wins")
    assert resolved == (tmp_path / "from-flag").resolve()


def test_environment_beats_xdg(tmp_path, monkeypatch):
    step("set COMPOSE_OVERLAY_DATA and XDG_DATA_HOME to different folders")
    monkeypatch.setenv(DATA_ENV, str(tmp_path / "from-env"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))

    step("resolve the data folder without an explicit path")
    resolved = resolve_data_dir()

    step("check that COMPOSE_OVERLAY_DATA wins over XDG_DATA_HOME")
    assert resolved == (tmp_path / "from-env").resolve()


def test_xdg_default(tmp_path, monkeypatch):
    step("set XDG_DATA_HOME and leave COMPOSE_OVERLAY_DATA unset")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))

    step("resolve the data folder")
    resolved = resolve_data_dir()

    step("check that it is XDG_DATA_HOME/compose-overlay")
    assert resolved == (tmp_path / "xdg" / "compose-overlay").resolve()


def test_home_default(tmp_path, monkeypatch):
    step("set HOME and leave both data variables unset")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))

    step("resolve the data folder")
    resolved = resolve_data_dir()

    step("check that it is under ~/.local/share/compose-overlay")
    assert resolved == (
        tmp_path / "home" / ".local" / "share" / "compose-overlay"
    ).resolve()


def test_relative_flag_is_resolved_from_cwd(tmp_path, monkeypatch):
    step("switch to the temporary working folder")
    monkeypatch.chdir(tmp_path)

    step("resolve a relative --data path")
    resolved = resolve_data_dir("data")

    step("check that it is resolved against the current folder")
    assert resolved == (tmp_path / "data").resolve()


def test_empty_environment_value_falls_back(tmp_path, monkeypatch):
    step("set COMPOSE_OVERLAY_DATA to whitespace and XDG_DATA_HOME to a folder")
    monkeypatch.setenv(DATA_ENV, "   ")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))

    step("resolve the data folder")
    resolved = resolve_data_dir()

    step("check that the whitespace value is ignored")
    assert resolved == (tmp_path / "xdg" / "compose-overlay").resolve()


def test_file_is_rejected(tmp_path):
    step("create a file where the data folder should be")
    path = tmp_path / "data"
    path.write_text("not a folder", encoding="utf-8")

    step("check that resolving it raises the not-a-directory error")
    with pytest.raises(DataError, match="not a directory"):
        resolve_data_dir(str(path))
