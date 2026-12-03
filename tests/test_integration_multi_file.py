from __future__ import annotations

import os
import shutil
import subprocess
import time
import uuid
from pathlib import Path

import pytest

from app_manager import cli
from steps import step

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parent.parent
SOURCE = ROOT / "tests" / "integration" / "multi-file"
BUSYBOX_IMAGE = "busybox:latest"


def _ensure_image(image: str) -> None:
    listed = subprocess.run(
        ["udocker", "images"], capture_output=True, text=True
    )
    if listed.returncode == 0 and (
        image in listed.stdout or image.split(":", 1)[0] in listed.stdout
    ):
        return
    pulled = subprocess.run(
        ["udocker", "pull", image], capture_output=True, text=True
    )
    if pulled.returncode != 0:
        pytest.fail(f"could not pull {image}: {pulled.stderr}")


def _stage(base: Path) -> Path:
    project = base / f"multi-file-{uuid.uuid4().hex[:8]}"
    shutil.copytree(SOURCE, project)
    out = project / "out"
    out.mkdir(exist_ok=True)
    os.chmod(out, 0o777)
    return project


def test_multi_file_up(tmp_path):
    disabled = os.environ.get(
        "COMPOSE_OVERLAY_INTEGRATION", "1"
    ).strip().lower()
    if disabled in {"0", "false", "no", "off"}:
        pytest.skip("integration tests disabled")
    if os.name != "posix":
        pytest.skip("the integration tests need a POSIX host")
    if shutil.which("udocker") is None:
        pytest.skip("udocker is not installed")

    base = tmp_path / "multi-file"
    project = _stage(base)
    data = base / "data"
    _ensure_image(BUSYBOX_IMAGE)

    try:
        step("bring up two compose files")
        assert cli.main(
            [
                "-C",
                str(project),
                "--compose-command",
                "udocker",
                "--data",
                str(data),
                "-f",
                "compose.yaml",
                "-f",
                "override.yaml",
                "up",
            ]
        ) == 0

        step("check merged environment")
        deadline = time.monotonic() + 120
        output = project / "out" / "multi_file"
        while time.monotonic() < deadline:
            if output.is_file() and output.stat().st_size:
                text = output.read_text(encoding="utf-8")
                break
            time.sleep(0.25)
        else:
            pytest.fail(f"{output} was not written")

        assert "BASE=base" in text
        assert "SHARED=override" in text
        assert "EXTRA=extra" in text
    finally:
        step("stop the multi-file stack")
        cli.main(
            [
                "-C",
                str(project),
                "--compose-command",
                "udocker",
                "--data",
                str(data),
                "-f",
                "compose.yaml",
                "-f",
                "override.yaml",
                "down",
            ]
        )
