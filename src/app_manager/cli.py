"""Command line interface: ``compose-overlay [PATH] up|down|ps|stats|usage``."""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Optional, Sequence

from . import __version__
from .backend import (
    BackendError,
    ComposeBackend,
    ComposeRunner,
    DownOptions,
    UpOptions,
    build_down_argv,
    build_up_argv,
)
from .backends import resolve_backend
from .caddy import (
    CaddyError,
    CaddyPlan,
    prepare_caddy_config,
    remove_caddy_config,
)
from .data import DataError, resolve_data_dir
from .locking import LockError, ProjectLock
from .project import (
    Project,
    ProjectError,
    expand_includes,
    resolve_project,
)
from .secret_files import SecretError, SecretPlan, prepare_secret_files
from .stats import (
    collect_container_stats,
    collect_containers,
    collect_machine_usage,
)
from .volumes import (
    VolumeError,
    VolumePlan,
    cleanup_tmpfs_volumes,
    prepare_volume_links,
)

COMMANDS = ("up", "down", "ps", "stats", "usage")

PATH_ENV = "COMPOSE_OVERLAY_PATH"

EPILOG = """\
examples:
  compose-overlay up                        bring the current folder up
  compose-overlay ~/apps/blog up --build    target a folder by path
  compose-overlay -C ~/apps/blog down -v    remove it and its volumes
  compose-overlay up web worker             only some services
  compose-overlay up -- --pull always       anything after -- goes to compose
  compose-overlay ps                        list stack containers as JSON
  compose-overlay stats blog-web-1          CPU and memory for one container
  compose-overlay usage                     whole-machine CPU and memory
"""


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="compose-overlay",
        description=(
            "Give a compose folder an up/down lifecycle, plus container "
            "listing and usage commands. The target defaults to the current "
            "folder."
        ),
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
    )
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {__version__}"
    )
    _add_shared_options(parser, suppress=False)

    subparsers = parser.add_subparsers(
        dest="command", metavar="COMMAND", required=True
    )

    up = subparsers.add_parser(
        "up",
        help="create and start the stack (detached by default)",
        description="Create and start the stack, detached unless --attach is given.",
        allow_abbrev=False,
    )
    _add_shared_options(up, suppress=True)
    up.add_argument(
        "--build",
        action="store_true",
        help="build images before starting",
    )
    up.add_argument(
        "--force-recreate",
        action="store_true",
        help="recreate containers even if their config did not change",
    )
    up.add_argument(
        "--remove-orphans",
        action="store_true",
        help="remove containers for services not in the compose file",
    )
    up.add_argument(
        "--wait",
        action="store_true",
        help="wait for services to be healthy before returning",
    )
    up.add_argument(
        "--wait-timeout",
        type=_non_negative_int,
        metavar="SECONDS",
        help="timeout for --wait",
    )
    up.add_argument(
        "--attach",
        action="store_true",
        help="stay attached and stream logs instead of running detached",
    )
    up.add_argument(
        "services",
        nargs="*",
        metavar="SERVICE",
        help="services to bring up (default: all of them)",
    )

    down = subparsers.add_parser(
        "down",
        help="stop and remove the stack",
        description="Stop the stack and remove its containers and networks.",
        allow_abbrev=False,
    )
    _add_shared_options(down, suppress=True)
    down.add_argument(
        "-v",
        "--volumes",
        action="store_true",
        help="also remove named volumes",
    )
    down.add_argument(
        "--remove-orphans",
        action="store_true",
        help="remove containers for services not in the compose file",
    )
    down.add_argument(
        "--rmi",
        metavar="TYPE",
        help="remove images: 'all' or 'local'",
    )
    down.add_argument(
        "--timeout",
        type=_non_negative_int,
        metavar="SECONDS",
        help="shutdown timeout before killing containers",
    )

    ps = subparsers.add_parser(
        "ps",
        help="list the stack's containers",
        description="Print the stack's containers as JSON.",
        allow_abbrev=False,
    )
    _add_shared_options(ps, suppress=True)
    ps.add_argument(
        "services",
        nargs="*",
        metavar="SERVICE",
        help="services to list (default: all of them)",
    )

    stats = subparsers.add_parser(
        "stats",
        help="show CPU and memory for one container",
        description=(
            "Print CPU and memory details for one container as JSON. Fields "
            "that cannot be read are null."
        ),
        allow_abbrev=False,
    )
    _add_shared_options(stats, suppress=True)
    stats.add_argument(
        "container",
        metavar="CONTAINER",
        help="container name or ID to read",
    )

    usage = subparsers.add_parser(
        "usage",
        help="show whole-machine CPU and memory use",
        description=(
            "Print whole-machine CPU and memory use as JSON. This never "
            "includes container details."
        ),
        allow_abbrev=False,
    )
    _add_shared_options(usage, suppress=True)

    return parser


def _add_shared_options(parser: argparse.ArgumentParser, *, suppress: bool) -> None:
    """Target and behaviour options, on the parser and every subcommand.

    Repeated copies use argparse.SUPPRESS so values given before the command
    are not overwritten by the subcommand parser's defaults.
    """

    default = argparse.SUPPRESS if suppress else None
    flag_default = argparse.SUPPRESS if suppress else False

    parser.add_argument(
        "-C",
        "--path",
        default=default,
        metavar="DIR|FILE",
        help="folder holding the compose file, or a compose file itself "
        "(default: current folder)",
    )
    parser.add_argument(
        "-f",
        "--file",
        dest="compose_files",
        action="append",
        default=default,
        metavar="FILE",
        help="compose file to use, relative to the target folder; repeat for "
        "multiple files",
    )
    parser.add_argument(
        "--project-name",
        default=default,
        metavar="NAME",
        help="override the compose project name",
    )
    parser.add_argument(
        "--env-file",
        default=default,
        metavar="FILE",
        help="env file to load, relative to the target folder",
    )
    parser.add_argument(
        "--data",
        default=default,
        metavar="DIR",
        help="folder for compose-overlay data such as the udocker volume map "
        "(default: $COMPOSE_OVERLAY_DATA or the XDG data folder)",
    )
    parser.add_argument(
        "--caddy",
        default=default,
        metavar="FILE",
        help="write a Caddyfile generated from compose caddy labels to FILE",
    )
    parser.add_argument(
        "--compose-command",
        default=default,
        metavar="COMMAND",
        help="compose implementation: auto, docker, docker-compose, udocker, "
        "or a command prefix (default: auto)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=flag_default,
        help="print the compose command instead of running it",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        default=flag_default,
        help="show the resolved target and the command being run",
    )


def _non_negative_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected an integer, got {value!r}")
    if number < 0:
        raise argparse.ArgumentTypeError("must be zero or greater")
    return number


def _take_leading_path(argv: list[str]) -> tuple[Optional[str], list[str]]:
    """Support ``compose-overlay PATH up`` without shadowing the command name."""

    if len(argv) >= 2 and not argv[0].startswith("-") and argv[1] in COMMANDS:
        return argv[0], argv[1:]
    return None, argv


def main(argv: Optional[Sequence[str]] = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)

    passthrough: list[str] = []
    if "--" in raw:
        split_at = raw.index("--")
        raw, passthrough = raw[:split_at], raw[split_at + 1 :]

    leading_path, raw = _take_leading_path(raw)

    parser = build_parser()
    namespace = parser.parse_args(raw)

    if leading_path is not None and namespace.path is not None:
        parser.error("target given twice (as an argument and with -C/--path)")

    path = namespace.path
    if path is None:
        path = leading_path
    if path is None:
        path = os.environ.get(PATH_ENV) or None

    if namespace.command == "usage":
        print(
            json.dumps(
                collect_machine_usage().to_dict(),
                indent=2,
                ensure_ascii=False,
            )
        )
        return 0

    if namespace.command == "stats":
        try:
            backend = resolve_backend(namespace.compose_command)
        except BackendError as exc:
            return _fail(exc)
        report = collect_container_stats(namespace.container, backend)
        print(json.dumps(report.to_dict(), indent=2, ensure_ascii=False))
        return 0

    try:
        project = resolve_project(
            path,
            compose_files=namespace.compose_files,
            project_name=namespace.project_name,
            env_file=namespace.env_file,
        )
    except ProjectError as exc:
        return _fail(exc)

    try:
        backend = resolve_backend(namespace.compose_command)
    except BackendError as exc:
        return _fail(exc)

    if namespace.command in ("up", "down"):
        try:
            with ProjectLock.for_project(project.directory):
                return _execute_project_command(
                    namespace, project, backend, passthrough
                )
        except LockError as exc:
            return _fail(exc)

    return _execute_project_command(
        namespace, project, backend, passthrough
    )


def _execute_project_command(
    namespace,
    project: Project,
    backend: ComposeBackend,
    passthrough: Sequence[str],
) -> int:
    """Prepare project state and run one project-level compose command."""

    if backend.kind == "udocker-compose":
        try:
            project = expand_includes(project)
        except ProjectError as exc:
            return _fail(exc)

    if namespace.command == "ps":
        try:
            report = collect_containers(
                project, backend, tuple(namespace.services)
            )
        except ProjectError as exc:
            return _fail(exc)
        print(json.dumps(report.to_dict(), indent=2, ensure_ascii=False))
        return 0

    caddy_plan: Optional[CaddyPlan] = None
    if namespace.command == "up" and namespace.caddy:
        try:
            caddy_plan = prepare_caddy_config(
                project,
                namespace.caddy,
                write=not namespace.dry_run,
            )
        except CaddyError as exc:
            return _fail(exc)
        for warning in caddy_plan.warnings:
            print(f"compose-overlay: warning: {warning}", file=sys.stderr)

    plan: Optional[VolumePlan] = None
    secret_plan: Optional[SecretPlan] = None
    if backend.kind == "udocker-compose" and namespace.command == "up":
        try:
            data_dir = resolve_data_dir(namespace.data)
            if (
                not namespace.dry_run
                and not namespace.services
                and "--no-recreate" not in passthrough
                and "--no-start" not in passthrough
            ):
                try:
                    for warning in cleanup_tmpfs_volumes(project, data_dir):
                        print(
                            f"compose-overlay: warning: {warning}",
                            file=sys.stderr,
                        )
                except (VolumeError, OSError) as exc:
                    print(
                        "compose-overlay: warning: could not reset tmpfs volumes: "
                        f"{exc}",
                        file=sys.stderr,
                    )
            plan = prepare_volume_links(
                project, data_dir, write=not namespace.dry_run
            )
            secret_plan = prepare_secret_files(
                project, data_dir, write=not namespace.dry_run
            )
        except (DataError, VolumeError, SecretError) as exc:
            return _fail(exc)
        for warning in plan.warnings:
            print(f"compose-overlay: warning: {warning}", file=sys.stderr)
        for warning in secret_plan.warnings:
            print(f"compose-overlay: warning: {warning}", file=sys.stderr)

    if namespace.verbose:
        _report_target(
            project,
            backend,
            plan,
            secret_plan,
            caddy_plan=caddy_plan,
            dry_run=namespace.dry_run,
        )

    if namespace.command == "up":
        action_args = build_up_argv(
            project,
            UpOptions(
                build=namespace.build,
                force_recreate=namespace.force_recreate,
                remove_orphans=namespace.remove_orphans,
                wait=namespace.wait,
                wait_timeout=namespace.wait_timeout,
                attach=namespace.attach,
                services=tuple(namespace.services),
                extra=tuple(passthrough),
            ),
        )
    else:
        action_args = build_down_argv(
            project,
            DownOptions(
                volumes=namespace.volumes,
                remove_orphans=namespace.remove_orphans,
                rmi=namespace.rmi,
                timeout=namespace.timeout,
                extra=tuple(passthrough),
            ),
        )

    runner = ComposeRunner(
        backend,
        project,
        dry_run=namespace.dry_run,
        verbose=namespace.verbose,
    )
    try:
        code = runner.run(action_args)
    except BackendError as exc:
        return _fail(exc)

    if (
        code == 0
        and namespace.command == "down"
        and not namespace.dry_run
        and backend.kind == "udocker-compose"
    ):
        try:
            data_dir = resolve_data_dir(namespace.data)
            for warning in cleanup_tmpfs_volumes(project, data_dir):
                print(f"compose-overlay: warning: {warning}", file=sys.stderr)
        except (DataError, VolumeError, OSError) as exc:
            print(
                f"compose-overlay: warning: could not clean up tmpfs volumes: {exc}",
                file=sys.stderr,
            )

    if (
        code == 0
        and namespace.command == "down"
        and not namespace.dry_run
        and namespace.caddy
    ):
        try:
            for warning in remove_caddy_config(namespace.caddy):
                print(f"compose-overlay: warning: {warning}", file=sys.stderr)
        except CaddyError as exc:
            print(
                f"compose-overlay: warning: could not remove caddy config: {exc}",
                file=sys.stderr,
            )

    return code


def _report_target(
    project: Project,
    backend: ComposeBackend,
    plan: Optional[VolumePlan] = None,
    secret_plan: Optional[SecretPlan] = None,
    *,
    caddy_plan: Optional[CaddyPlan] = None,
    dry_run: bool = False,
) -> None:
    stderr = sys.stderr
    print(f"target: {project.directory}", file=stderr)
    for compose_file in project.compose_files:
        print(f"compose file: {compose_file}", file=stderr)
    for included in project.included_files:
        if included not in project.compose_files:
            print(f"included compose file: {included}", file=stderr)
    print(
        f"project name: {project.project_name or 'auto (from compose file)'}",
        file=stderr,
    )
    print(f"backend: {backend}", file=stderr)
    if plan is not None:
        print(f"data folder: {plan.data_dir}", file=stderr)
        for name, path in sorted(plan.mappings.items()):
            print(f"volume {name}: {path}", file=stderr)
    if secret_plan is not None:
        for name, path in sorted(secret_plan.mappings.items()):
            print(f"{name}: {path}", file=stderr)
    if caddy_plan is not None:
        print(f"caddy config: {caddy_plan.path}", file=stderr)
        for site in caddy_plan.sites:
            print(f"caddy site: {site}", file=stderr)
    if dry_run and (
        (plan and plan.mappings)
        or (secret_plan and secret_plan.mappings)
        or caddy_plan is not None
    ):
        print(
            "note: volume links, secret/config files and the caddy config are "
            "not written in --dry-run",
            file=stderr,
        )


def _fail(error: Exception) -> int:
    print(f"compose-overlay: error: {error}", file=sys.stderr)
    return 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
