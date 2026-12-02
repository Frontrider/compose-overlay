"""Backend-agnostic compose machinery: types, arguments and execution.

The concrete backends live in :mod:`app_manager.backends`.
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from typing import Optional, Sequence, TextIO

from .project import Project


class BackendError(RuntimeError):
    """Raised when no usable compose command can be found or run."""


@dataclass(frozen=True)
class ComposeBackend:
    """The argv prefix used to reach compose, e.g. ``("docker", "compose")``.

    ``kind`` identifies the implementation so compose arguments can be mapped
    per backend (``docker``, ``docker-compose``, ``udocker-compose``, ``custom``).
    """

    command: tuple[str, ...]
    kind: str = "unknown"

    def __str__(self) -> str:
        return shlex.join(self.command)


@dataclass(frozen=True)
class UpOptions:
    build: bool = False
    force_recreate: bool = False
    remove_orphans: bool = False
    wait: bool = False
    wait_timeout: Optional[int] = None
    attach: bool = False
    services: Sequence[str] = field(default_factory=tuple)
    extra: Sequence[str] = field(default_factory=tuple)


@dataclass(frozen=True)
class DownOptions:
    volumes: bool = False
    remove_orphans: bool = False
    rmi: Optional[str] = None
    timeout: Optional[int] = None
    extra: Sequence[str] = field(default_factory=tuple)


def compose_global_args(project: Project) -> list[str]:
    """Options that belong before the compose subcommand."""

    args: list[str] = []
    for compose_file in (*project.included_files, project.compose_file):
        args.extend(["-f", str(compose_file)])
    args.extend(["--project-directory", str(project.directory)])
    if project.project_name:
        args.extend(["--project-name", project.project_name])
    if project.env_file is not None:
        args.extend(["--env-file", str(project.env_file)])
    return args


def build_up_argv(project: Project, options: UpOptions) -> list[str]:
    """Compose arguments for ``up`` (without the command prefix or globals)."""

    args = ["up"]
    if not options.attach:
        args.append("-d")
    if options.build:
        args.append("--build")
    if options.force_recreate:
        args.append("--force-recreate")
    if options.remove_orphans:
        args.append("--remove-orphans")
    if options.wait:
        args.append("--wait")
    if options.wait_timeout is not None:
        args.extend(["--wait-timeout", str(options.wait_timeout)])
    args.extend(options.services)
    args.extend(options.extra)
    return args


def build_down_argv(project: Project, options: DownOptions) -> list[str]:
    """Compose arguments for ``down`` (without the command prefix or globals)."""

    args = ["down"]
    if options.volumes:
        args.append("--volumes")
    if options.remove_orphans:
        args.append("--remove-orphans")
    if options.rmi:
        args.extend(["--rmi", options.rmi])
    if options.timeout is not None:
        args.extend(["--timeout", str(options.timeout)])
    args.extend(options.extra)
    return args


class ComposeRunner:
    """Run compose in the project folder, streaming output straight through."""

    def __init__(
        self,
        backend: ComposeBackend,
        project: Project,
        *,
        dry_run: bool = False,
        verbose: bool = False,
        stdout: Optional[TextIO] = None,
        stderr: Optional[TextIO] = None,
    ) -> None:
        self.backend = backend
        self.project = project
        self.dry_run = dry_run
        self.verbose = verbose
        self._stdout = stdout
        self._stderr = stderr

    def build(self, action_args: Sequence[str]) -> list[str]:
        return [
            *self.backend.command,
            *compose_global_args(self.project),
            *action_args,
        ]

    def run(self, action_args: Sequence[str]) -> int:
        argv = self.build(action_args)
        if self.dry_run:
            print(shlex.join(argv), file=self._out())
            return 0

        if self.verbose:
            print(f"+ {shlex.join(argv)}", file=self._err(), flush=True)

        try:
            completed = subprocess.run(argv, cwd=str(self.project.directory))
        except FileNotFoundError as exc:
            raise BackendError(f"failed to run {argv[0]!r}: {exc}") from exc
        except PermissionError as exc:
            raise BackendError(f"cannot execute {argv[0]!r}: {exc}") from exc
        except KeyboardInterrupt:
            return 130

        code = completed.returncode
        if code < 0:  # killed by a signal: report it the way shells do
            return 128 - code
        return code

    def _out(self) -> TextIO:
        return sys.stdout if self._stdout is None else self._stdout

    def _err(self) -> TextIO:
        return sys.stderr if self._stderr is None else self._stderr


def which(program: str) -> Optional[str]:
    return shutil.which(program)


def is_executable(program: str) -> bool:
    if os.sep in program:
        return os.path.isfile(program) and os.access(program, os.X_OK)
    return which(program) is not None
