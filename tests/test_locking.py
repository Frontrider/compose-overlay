import os
import subprocess
import sys
import time
from pathlib import Path

from app_manager.locking import ProjectLock
from steps import step

ROOT = Path(__file__).resolve().parent.parent


def test_project_lock_waits_for_another_process(tmp_path):
    lock_path = tmp_path / "project.lock"
    holder = """
import sys
import time
from pathlib import Path
from app_manager.locking import ProjectLock

with ProjectLock(Path(sys.argv[1])):
    print("locked", flush=True)
    time.sleep(1.5)
"""
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT / "src")

    step("start a process that holds the project lock")
    process = subprocess.Popen(
        [sys.executable, "-c", holder, str(lock_path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )

    try:
        assert process.stdout is not None
        assert process.stdout.readline().strip() == "locked"

        step("wait for the lock from the test process")
        started = time.monotonic()
        with ProjectLock(lock_path):
            elapsed = time.monotonic() - started

        step("check the test process waited for the holder")
        assert elapsed >= 1.0
    finally:
        process.wait(timeout=10)
