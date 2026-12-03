#!/usr/bin/env python3
"""udocker-compose — A Docker Compose compatible orchestration tool for udocker

Features:
  - Parse docker-compose.yml (v2/v3)
  - Topological sorting of service dependencies and ordered startup
  - Simulated Docker networking (service name resolution via /etc/hosts injection)
  - Named volume management (mapped to local directories)
  - Process lifecycle management with automatic restart
  - Health checks
  - Log management

Usage:
  udocker-compose up [-d] [--no-recreate] [service...]
  udocker-compose down [-v]
  udocker-compose ps
  udocker-compose pull [service...]
  udocker-compose logs [-f] [-n N] [service...]
  udocker-compose restart [service...]
  udocker-compose stop [service...]
  udocker-compose start [service...]
  udocker-compose exec service command [args...]
  udocker-compose config
  udocker-compose run [--rm] service command [args...]
"""

import argparse
import hashlib
import json
import os
import re
import resource
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
from collections import defaultdict
from pathlib import Path

try:
    import yaml
except ImportError:
    print("Error: PyYAML is required. Please run: pip install pyyaml", file=sys.stderr)
    sys.exit(1)

try:
    from .compose_model import (
        ComposeModelError,
        interpolate,
        interpolate_string,
        load_compose_files,
        load_environment,
        merge_documents,
    )
    from .log_pump import parse_size
except ImportError:  # the engine is also launched as a standalone script
    from compose_model import (
        ComposeModelError,
        interpolate,
        interpolate_string,
        load_compose_files,
        load_environment,
        merge_documents,
    )
    from log_pump import parse_size

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
__version__ = "0.1.0"
COMPOSE_FILES = ["docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml"]
STATE_DIR_NAME = ".udocker-compose"
UDOCKER_BIN = os.environ.get("UDOCKER_COMPOSE_UDOCKER", "udocker")
EXEC_MODE = os.environ.get("UDOCKER_COMPOSE_EXECMODE", "P1")
NO_COLOR = os.environ.get("NO_COLOR", "").lower() in ("1", "true", "yes")
ULIMIT_RESOURCES = {
    "core": "RLIMIT_CORE",
    "cpu": "RLIMIT_CPU",
    "data": "RLIMIT_DATA",
    "fsize": "RLIMIT_FSIZE",
    "locks": "RLIMIT_LOCKS",
    "memlock": "RLIMIT_MEMLOCK",
    "msgqueue": "RLIMIT_MSGQUEUE",
    "nice": "RLIMIT_NICE",
    "nofile": "RLIMIT_NOFILE",
    "nproc": "RLIMIT_NPROC",
    "rss": "RLIMIT_RSS",
    "rtprio": "RLIMIT_RTPRIO",
    "rttime": "RLIMIT_RTTIME",
    "sigpending": "RLIMIT_SIGPENDING",
    "stack": "RLIMIT_STACK",
}


class DependencyConditionError(RuntimeError):
    """Raised when a dependency condition prevents startup."""


class HealthCheckError(DependencyConditionError):
    """Raised when a dependency does not become healthy."""


# ---------------------------------------------------------------------------
# Utility functions
# ---------------------------------------------------------------------------

def _strip_ansi(s):
    return re.sub(r"\x1b\[[0-9;]*m", "", s)


def _safe_path_component(value):
    """Make a value safe for use as one path component."""
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", value).strip("._")
    if safe != value:
        digest = hashlib.sha1(value.encode("utf-8")).hexdigest()[:8]
        safe = f"{safe or 'tmpfs'}-{digest}"
    return safe or "tmpfs"


def log_info(msg):
    if NO_COLOR:
        print(f"[+] {msg}")
    else:
        print(f"\033[32m[+]\033[0m {msg}")

def log_warn(msg):
    if NO_COLOR:
        print(f"[!] {msg}", file=sys.stderr)
    else:
        print(f"\033[33m[!]\033[0m {msg}", file=sys.stderr)

def log_error(msg):
    if NO_COLOR:
        print(f"[-] {msg}", file=sys.stderr)
    else:
        print(f"\033[31m[-]\033[0m {msg}", file=sys.stderr)

def log_debug(msg):
    if os.environ.get("UDOCKER_COMPOSE_DEBUG"):
        if NO_COLOR:
            print(f"[D] {msg}", file=sys.stderr)
        else:
            print(f"\033[36m[D]\033[0m {msg}", file=sys.stderr)

def run_cmd(cmd, check=True, capture=False, **kwargs):
    """Execute a shell command"""
    log_debug(f"exec: {cmd if isinstance(cmd, str) else ' '.join(cmd)}")
    stdout = subprocess.PIPE if capture else None
    stderr = subprocess.PIPE if capture else None
    r = subprocess.run(cmd, shell=isinstance(cmd, str), check=check,
                       stdout=stdout, stderr=stderr, text=True, **kwargs)
    return r

def udocker(*args, check=True, capture=False):
    """Call a udocker command"""
    cmd = [UDOCKER_BIN] + list(args)
    return run_cmd(cmd, check=check, capture=capture)

def find_compose_file(directory="."):
    """Find a compose file"""
    for name in COMPOSE_FILES:
        p = Path(directory) / name
        if p.exists():
            return p
    return None

def parse_duration(s):
    """Parse a Docker duration string (10s, 1m, 500ms)"""
    if isinstance(s, (int, float)):
        return float(s)
    s = str(s).strip()
    if s.endswith("ms"):
        return float(s[:-2]) / 1000
    elif s.endswith("s"):
        return float(s[:-1])
    elif s.endswith("m"):
        return float(s[:-1]) * 60
    elif s.endswith("h"):
        return float(s[:-1]) * 3600
    return float(s)

# ---------------------------------------------------------------------------
# YAML parsing and normalization
# ---------------------------------------------------------------------------

class ComposeConfig:
    """Parse and normalize docker-compose.yml"""

    def __init__(self, filepaths, project_name=None, profiles=None, env_overrides=None,
                 project_directory=None):
        # Accept a single path or a list of paths
        if isinstance(filepaths, (str, Path)):
            filepaths = [filepaths]
        self.filepaths = [Path(p).resolve() for p in filepaths if p]
        if not self.filepaths:
            raise ValueError("At least one compose file path is required")
        self.filepath = self.filepaths[0]
        self.project_dir = Path(project_directory).resolve() if project_directory else self.filepath.parent
        self.project_name = project_name or self.project_dir.name
        # Normalize project name: keep only alphanumeric characters and hyphens
        self.project_name = "".join(
            c if c.isalnum() or c in "-_" else "" for c in self.project_name
        ).lower()

        self.profiles = set(profiles or [])
        try:
            self.raw, self.env = load_compose_files(
                self.filepaths,
                self.project_dir,
                env_files=env_overrides,
            )
        except ComposeModelError as exc:
            raise ValueError(str(exc)) from exc

        self.services = {}
        self.networks = {}
        self.volumes = {}
        self.secrets = self.raw.get("secrets", {})
        self.configs = self.raw.get("configs", {})
        self._parse()

    @staticmethod
    def _merge_docs(base, override):
        return merge_documents(base, override)

    def _load_env(self, extra_files=None):
        return load_environment(self.project_dir, extra_files)

    @staticmethod
    def _interpolate(value, env):
        return interpolate(value, env)

    @staticmethod
    def _interpolate_string(text, env):
        return interpolate_string(text, env)

    def _parse(self):
        raw_services = self.raw.get("services", {})
        if not raw_services:
            raise ValueError("No services definition found in compose file")

        self.networks = self.raw.get("networks", {})
        self.volumes = self.raw.get("volumes", {})

        for name, svc_def in raw_services.items():
            svc_profiles = self._normalize_list(svc_def.get("profiles"))
            if svc_profiles and not (self.profiles & set(svc_profiles)):
                # Profiled service not enabled
                continue
            self.services[name] = self._normalize_service(name, svc_def)

        if not self.services:
            raise ValueError("No services definition found in compose file")

    def _normalize_service(self, name, svc):
        """Normalize a compose service definition into internal format"""
        normalized = {
            "name": name,
            "container_name": svc.get("container_name", f"{self.project_name}_{name}"),
            "image": svc.get("image"),
            "build": svc.get("build"),
            "command": self._normalize_command(svc.get("command")),
            "entrypoint": self._normalize_command(svc.get("entrypoint")),
            "environment": self._environment_with_files(
                svc.get("environment"), svc.get("env_file")
            ),
            "volumes": self._normalize_volumes(svc.get("volumes", [])),
            "ports": self._normalize_ports(svc.get("ports", [])),
            "expose": self._normalize_list(svc.get("expose", [])),
            "depends_on": self._normalize_depends(svc.get("depends_on")),
            "networks": self._normalize_list(svc.get("networks")) or list(self.networks.keys()) or ["default"],
            "restart": svc.get("restart", "no"),
            "user": svc.get("user"),
            "working_dir": svc.get("working_dir"),
            "hostname": svc.get("hostname", name),
            "labels": self._normalize_labels(svc.get("labels")),
            "stop_signal": svc.get("stop_signal", "SIGTERM"),
            "stop_grace_period": parse_duration(svc.get("stop_grace_period", "10s")),
            "healthcheck": svc.get("healthcheck"),
            "shm_size": svc.get("shm_size"),
            "extra_hosts": self._normalize_list(svc.get("extra_hosts")),
            "dns": self._normalize_list(svc.get("dns")),
            "dns_search": self._normalize_list(svc.get("dns_search")),
            "dns_opt": self._normalize_list(svc.get("dns_opt")),
            "tmpfs": self._normalize_tmpfs(svc.get("tmpfs")),
            "privileged": svc.get("privileged", False),
            "devices": self._normalize_list(svc.get("devices")),
            "cap_add": self._normalize_list(svc.get("cap_add")),
            "cap_drop": self._normalize_list(svc.get("cap_drop")),
            "group_add": self._normalize_list(svc.get("group_add")),
            "init": svc.get("init", False),
            "ulimits": svc.get("ulimits"),
            "logging": svc.get("logging"),
            "network_mode": svc.get("network_mode"),
            "external_links": self._normalize_list(svc.get("external_links")),
            "platform": svc.get("platform"),
            "stdin_open": svc.get("stdin_open", False),
            "tty": svc.get("tty", False),
            "read_only": svc.get("read_only", False),
            "runtime": svc.get("runtime"),
            "domainname": svc.get("domainname"),
            "secrets": self._normalize_secrets_or_configs(svc.get("secrets", [])),
            "configs": self._normalize_secrets_or_configs(svc.get("configs", [])),
            "profiles": self._normalize_list(svc.get("profiles")),
        }

        # Error if neither image nor build is specified
        if not normalized["image"] and not normalized["build"]:
            raise ValueError(f"Service '{name}' must specify either image or build")

        # If build is specified but no image, generate an image name
        if normalized["build"] and not normalized["image"]:
            normalized["image"] = f"{self.project_name}_{name}:latest"

        return normalized

    def _normalize_command(self, cmd):
        if cmd is None:
            return None
        if isinstance(cmd, list):
            return cmd
        return cmd  # String form, keep as-is

    def _normalize_tmpfs(self, value):
        """Normalize the service-level ``tmpfs`` option into a string list."""
        if value is None:
            return []
        if isinstance(value, str):
            return [value]
        if isinstance(value, list):
            entries = []
            for item in value:
                if not isinstance(item, str):
                    raise ValueError(
                        "tmpfs entries must be strings such as '/run:size=64m'"
                    )
                entries.append(item)
            return entries
        raise ValueError("tmpfs must be a string or a list of strings")

    def _normalize_env(self, env):
        """Normalize environment variables into a dict.

        A ``None`` value means the variable is unset and must be removed after
        env_file values are merged.
        """
        if env is None:
            return {}
        if isinstance(env, dict):
            result = {}
            for key, value in env.items():
                name = str(key)
                if value is None:
                    result[name] = self.env.get(name)
                else:
                    result[name] = str(value)
            return result
        if isinstance(env, list):
            result = {}
            for item in env:
                if not isinstance(item, str):
                    continue
                if "=" in item:
                    key, value = item.split("=", 1)
                    result[key] = value
                else:
                    result[item] = self.env.get(item)
            return result
        return {}

    def _environment_with_files(self, environment, env_files):
        merged = self._read_env_files(env_files)
        for key, value in self._normalize_env(environment).items():
            if value is None:
                merged.pop(key, None)
            else:
                merged[key] = value
        return merged

    def _read_env_files(self, value):
        merged: dict[str, str] = {}
        for entry in self._env_file_entries(value):
            path = entry["path"]
            if not path.exists():
                if entry["required"]:
                    raise ValueError(f"env_file not found: {path}")
                continue
            if not path.is_file():
                raise ValueError(f"env_file is not a file: {path}")
            try:
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeError) as exc:
                raise ValueError(f"cannot read env_file {path}: {exc}") from exc
            for key, item in self._read_env_values(text, entry["format"]):
                if item is None:
                    merged.pop(key, None)
                else:
                    merged[key] = item
        return merged

    def _env_file_entries(self, value):
        if value is None:
            return []
        if isinstance(value, (str, dict)):
            items = [value]
        elif isinstance(value, list):
            items = value
        else:
            raise ValueError("env_file must be a string, mapping or list")

        entries = []
        for item in items:
            if isinstance(item, str):
                path_text = item
                required = True
                fmt = "docker"
            elif isinstance(item, dict):
                path_text = item.get("path")
                required = item.get("required", True)
                fmt = item.get("format") or "docker"
                if not isinstance(path_text, str) or not path_text.strip():
                    raise ValueError("env_file mapping requires a path")
                if not isinstance(required, bool):
                    raise ValueError(
                        f"env_file {path_text}: required must be a boolean"
                    )
                if fmt not in ("docker", "raw"):
                    raise ValueError(
                        f"env_file {path_text}: unsupported format {fmt!r}"
                    )
            else:
                raise ValueError(f"invalid env_file entry: {item!r}")

            path = Path(path_text).expanduser()
            if not path.is_absolute():
                path = self.project_dir / path
            entries.append(
                {
                    "path": path.resolve(),
                    "required": required,
                    "format": fmt,
                }
            )
        return entries

    def _read_env_values(self, text, fmt):
        values = []
        for raw in text.splitlines():
            line = raw.strip() if fmt == "docker" else raw
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            if fmt == "raw":
                key, separator, value = line.partition("=")
                key = key.strip()
                if not key:
                    continue
                values.append((key, value if separator else None))
                continue
            parsed = self._parse_env_line(line)
            if parsed is not None:
                values.append(parsed)
        return values

    def _parse_env_line(self, line):
        positions = [
            position
            for position in (line.find("="), line.find(":"))
            if position >= 0
        ]
        if not positions:
            key = line.strip()
            return (key, None) if key else None

        position = min(positions)
        key = line[:position].strip()
        if not key:
            return None
        value = line[position + 1 :].strip()
        if not value:
            return key, ""
        if value.startswith("'"):
            return key, self._parse_single_quoted(value)
        if value.startswith('"'):
            return key, self._interpolate_string(
                self._parse_double_quoted(value), self.env
            )
        value = re.split(r"\s+#", value, maxsplit=1)[0].strip()
        return key, self._interpolate_string(value, self.env)

    @staticmethod
    def _parse_single_quoted(text):
        chars = []
        index = 1
        while index < len(text):
            char = text[index]
            if char == "\\" and index + 1 < len(text):
                following = text[index + 1]
                if following in ("'", "\\"):
                    chars.append(following)
                else:
                    chars.append(char)
                index += 1
                if following in ("'", "\\"):
                    index += 1
                continue
            if char == "'":
                return "".join(chars)
            chars.append(char)
            index += 1
        raise ValueError("unterminated single-quoted env value")

    @staticmethod
    def _parse_double_quoted(text):
        escapes = {
            "n": "\n",
            "r": "\r",
            "t": "\t",
            '"': '"',
            "\\": "\\",
        }
        chars = []
        index = 1
        while index < len(text):
            char = text[index]
            if char == "\\" and index + 1 < len(text):
                following = text[index + 1]
                chars.append(escapes.get(following, "\\" + following))
                index += 2
                continue
            if char == '"':
                return "".join(chars)
            chars.append(char)
            index += 1
        raise ValueError("unterminated double-quoted env value")

    def _normalize_list(self, val):
        if val is None:
            return []
        if isinstance(val, str):
            return [val]
        return list(val)

    def _normalize_labels(self, labels):
        """Normalize labels into a dict."""
        if labels is None:
            return {}
        if isinstance(labels, dict):
            return {k: str(v) for k, v in labels.items()}
        result = {}
        for item in labels:
            if "=" in item:
                k, v = item.split("=", 1)
                result[k.strip()] = v.strip()
            else:
                result[item.strip()] = ""
        return result

    def _normalize_secrets_or_configs(self, items):
        """Normalize secrets/configs references into {name, target, mode}."""
        result = []
        for item in items:
            if isinstance(item, str):
                result.append({"name": item, "target": None, "mode": "0444"})
            elif isinstance(item, dict):
                result.append({
                    "name": item.get("source", item.get("name")),
                    "target": item.get("target"),
                    "mode": item.get("mode", "0444"),
                })
        return result

    def _normalize_volumes(self, vols):
        """Normalize volumes into a [{host, container, mode}] list"""
        result = []
        for v in vols:
            if isinstance(v, str):
                parts = v.split(":")
                if len(parts) == 1:
                    result.append({"host": None, "container": parts[0], "mode": "rw"})
                elif len(parts) == 2:
                    result.append({"host": parts[0], "container": parts[1], "mode": "rw"})
                else:
                    result.append({"host": parts[0], "container": parts[1], "mode": parts[2]})
            elif isinstance(v, dict):
                result.append({
                    "host": v.get("source"),
                    "container": v.get("target"),
                    "mode": "ro" if v.get("read_only") else "rw",
                })
        return result

    def _normalize_ports(self, ports):
        """Normalize port mappings into [{host_port, container_port, protocol}]"""
        result = []
        for p in ports:
            if isinstance(p, (int, float)):
                result.append({"host": str(int(p)), "container": str(int(p)), "protocol": "tcp"})
            elif isinstance(p, str):
                # "8000:8000", "8000:8000/udp", "127.0.0.1:8000:8000", "8000-8010:8000-8010"
                proto = "tcp"
                if "/" in p:
                    p, proto = p.rsplit("/", 1)
                parts = p.split(":")
                if len(parts) == 1:
                    result.extend(self._expand_port_range(parts[0], parts[0], proto))
                elif len(parts) == 2:
                    result.extend(self._expand_port_range(parts[0], parts[1], proto))
                elif len(parts) == 3:
                    # host_ip:host_port:container_port — ignore host_ip
                    result.extend(self._expand_port_range(parts[1], parts[2], proto))
            elif isinstance(p, dict):
                result.extend(self._expand_port_range(
                    str(p.get("published", p.get("target"))),
                    str(p.get("target")),
                    p.get("protocol", "tcp"),
                ))
        return result

    def _expand_port_range(self, host_spec, container_spec, proto):
        """Expand port ranges like 8000-8010 into individual mappings."""
        host_ports = self._parse_port_range(host_spec)
        container_ports = self._parse_port_range(container_spec)
        if len(host_ports) != len(container_ports):
            raise ValueError(f"Port range mismatch: {host_spec} vs {container_spec}")
        return [{"host": h, "container": c, "protocol": proto} for h, c in zip(host_ports, container_ports)]

    def _parse_port_range(self, spec):
        """Parse '8000' or '8000-8010' into a list of port strings."""
        if "-" in spec:
            start, end = spec.split("-", 1)
            return [str(p) for p in range(int(start), int(end) + 1)]
        return [spec]

    def _normalize_depends(self, deps):
        """Normalize depends_on into [{name, condition}]"""
        if deps is None:
            return []
        if isinstance(deps, list):
            return [{"name": d, "condition": "service_started"} for d in deps]
        if isinstance(deps, dict):
            result = []
            for name, val in deps.items():
                condition = "service_started"
                if isinstance(val, dict):
                    condition = val.get("condition", "service_started")
                result.append({"name": name, "condition": condition})
            return result
        return []

    def get_service_names(self):
        return list(self.services.keys())

    def get_startup_order(self):
        """Topological sort, returns service names ordered by dependencies"""
        graph = defaultdict(set)
        in_degree = defaultdict(int)
        all_services = set(self.services.keys())

        for name, svc in self.services.items():
            in_degree.setdefault(name, 0)
            for dep in svc["depends_on"]:
                dep_name = dep["name"]
                if dep_name not in all_services:
                    raise ValueError(f"Service '{name}' depends on non-existent service '{dep_name}'")
                graph[dep_name].add(name)
                in_degree[name] += 1

        queue = [s for s in all_services if in_degree[s] == 0]
        order = []
        while queue:
            queue.sort()  # Stable sort
            node = queue.pop(0)
            order.append(node)
            for neighbor in sorted(graph[node]):
                in_degree[neighbor] -= 1
                if in_degree[neighbor] == 0:
                    queue.append(neighbor)

        if len(order) != len(all_services):
            raise ValueError("Circular dependency detected!")

        return order

    def get_depends_on(self, service_name):
        """Return depends_on entries as [{name, condition}]."""
        return self.services.get(service_name, {}).get("depends_on", [])

    def get_depends_on_names(self, service_name):
        """Return list of dependency service names."""
        return [d["name"] for d in self.get_depends_on(service_name)]


# ---------------------------------------------------------------------------
# State management
# ---------------------------------------------------------------------------

class StateManager:
    """Manage runtime state in the .udocker-compose/ directory"""

    def __init__(self, project_dir, project_name):
        self.base = Path(project_dir) / STATE_DIR_NAME
        self.project_name = project_name
        self.pids_dir = self.base / "pids"
        self.logs_dir = self.base / "logs"
        self.volumes_dir = self.base / "volumes"
        self.network_dir = self.base / "network"
        self.state_file = self.base / "state.json"
        self.compose_pid_file = self.base / "compose.pid"
        self._lock = threading.Lock()

    def init(self):
        """Create directory structure"""
        for d in [self.pids_dir, self.logs_dir, self.volumes_dir, self.network_dir]:
            d.mkdir(parents=True, exist_ok=True)
        if not self.state_file.exists():
            self._save_state({})

    def _load_state(self):
        with self._lock:
            try:
                return json.loads(self.state_file.read_text())
            except (json.JSONDecodeError, FileNotFoundError):
                return {}

    def _save_state(self, state):
        with self._lock:
            self.state_file.write_text(json.dumps(state, indent=2, ensure_ascii=False))

    def set_service_state(self, name, **kwargs):
        state = self._load_state()
        if name not in state:
            state[name] = {}
        state[name].update(kwargs)
        self._save_state(state)

    def get_service_state(self, name):
        return self._load_state().get(name, {})

    def remove_service_state(self, name):
        state = self._load_state()
        state.pop(name, None)
        self._save_state(state)

    def get_all_states(self):
        return self._load_state()

    def save_pid(self, service_name, pid):
        (self.pids_dir / f"{service_name}.pid").write_text(str(pid))

    def get_pid(self, service_name):
        with self._lock:
            pidfile = self.pids_dir / f"{service_name}.pid"
            if pidfile.exists():
                try:
                    pid = int(pidfile.read_text().strip())
                except ValueError:
                    pidfile.unlink(missing_ok=True)
                    return None

                # Reap our own child first. A zombie still answers os.kill(pid, 0),
                # so checking with waitpid is what tells us the service exited.
                try:
                    waited_pid, status = os.waitpid(pid, os.WNOHANG)
                except ChildProcessError:
                    # After the up daemon forks, service processes are no longer
                    # its children; fall back to a liveness check.
                    try:
                        os.kill(pid, 0)
                        return pid
                    except (ProcessLookupError, PermissionError):
                        pidfile.unlink(missing_ok=True)
                        return None
                except OSError:
                    pidfile.unlink(missing_ok=True)
                    return None

                if waited_pid == pid:
                    exit_code = self._waitstatus_to_exitcode(status)
                    self._set_last_exit_code_unlocked(service_name, exit_code)
                    pidfile.unlink(missing_ok=True)
                    return None

                return pid
            return None

    @staticmethod
    def _waitstatus_to_exitcode(status):
        if hasattr(os, "waitstatus_to_exitcode"):
            return os.waitstatus_to_exitcode(status)
        if os.WIFEXITED(status):
            return os.WEXITSTATUS(status)
        if os.WIFSIGNALED(status):
            return 128 + os.WTERMSIG(status)
        return 1

    def _set_last_exit_code_unlocked(self, name, code):
        try:
            state = json.loads(self.state_file.read_text())
        except (json.JSONDecodeError, FileNotFoundError):
            state = {}
        if name not in state:
            state[name] = {}
        state[name]["last_exit_code"] = code
        self.state_file.write_text(json.dumps(state, indent=2, ensure_ascii=False))

    def clear_pid(self, service_name):
        (self.pids_dir / f"{service_name}.pid").unlink(missing_ok=True)

    def get_last_exit_code(self, name):
        return self._load_state().get(name, {}).get("last_exit_code", 0)

    def clear_last_exit_code(self, name):
        state = self._load_state()
        if name in state and "last_exit_code" in state[name]:
            del state[name]["last_exit_code"]
            self._save_state(state)

    def save_compose_pid(self, pid):
        self.compose_pid_file.write_text(str(pid))

    def get_compose_pid(self):
        if self.compose_pid_file.exists():
            try:
                pid = int(self.compose_pid_file.read_text().strip())
                os.kill(pid, 0)
                return pid
            except (ValueError, ProcessLookupError, PermissionError):
                self.compose_pid_file.unlink(missing_ok=True)
        return None

    def clear_compose_pid(self):
        self.compose_pid_file.unlink(missing_ok=True)

    def get_log_path(self, service_name):
        return self.logs_dir / f"{service_name}.log"

    def get_volume_path(self, volume_name):
        return self.volumes_dir / volume_name

    def get_tmpfs_path(self, service_name, container_path):
        """Host directory backing one service-level tmpfs mount."""
        digest = hashlib.sha1(
            container_path.encode("utf-8")
        ).hexdigest()[:8]
        leaf = _safe_path_component(
            container_path.strip("/").replace("/", "_") or "root"
        )
        return (
            Path(tempfile.gettempdir())
            / "compose-overlay"
            / _safe_path_component(self.project_name)
            / ".tmpfs"
            / _safe_path_component(service_name)
            / f"{leaf}-{digest}"
        )

    def get_anonymous_volume_path(self, service_name, container_path):
        """Host directory backing one service-level anonymous volume."""
        digest = hashlib.sha1(
            container_path.encode("utf-8")
        ).hexdigest()[:8]
        leaf = _safe_path_component(
            container_path.strip("/").replace("/", "_") or "root"
        )
        return (
            self.base
            / "anonymous"
            / _safe_path_component(service_name)
            / f"{leaf}-{digest}"
        )

    def cleanup_anonymous_volumes(self, service_name):
        """Remove the managed data for one service's anonymous volumes."""
        service_dir = (
            self.base / "anonymous" / _safe_path_component(service_name)
        )
        shutil.rmtree(service_dir, ignore_errors=True)
        try:
            service_dir.parent.rmdir()
        except OSError:
            pass

    def get_hosts_file(self):
        return self.network_dir / "hosts"

    def get_resolv_conf_path(self, service_name):
        return self.network_dir / f"{_safe_path_component(service_name)}.resolv.conf"


# ---------------------------------------------------------------------------
# Network management — Simulated Docker networking
# ---------------------------------------------------------------------------

class NetworkManager:
    """Simulate Docker networking via /etc/hosts injection and bind mounts

    Principle:
      In Docker, containers on the same network can access each other by service name.
      In udocker, all containers share the host network stack, so:
      1. Generate a hosts file mapping all service names to 127.0.0.1
      2. Bind-mount that hosts file into each container's /etc/hosts
      3. Services communicate via localhost + their respective ports
    """

    def __init__(self, state: StateManager, config: ComposeConfig):
        self.state = state
        self.config = config

    def generate_hosts_file(self):
        """Generate an /etc/hosts file with all service name mappings"""
        hosts_path = self.state.get_hosts_file()
        lines = [
            "# Generated by udocker-compose — Simulated Docker networking",
            "127.0.0.1\tlocalhost",
            "::1\tlocalhost ip6-localhost ip6-loopback",
        ]

        # Add hostname and service name mappings for each service
        service_names = set()
        for name, svc in self.config.services.items():
            service_names.add(name)
            service_names.add(svc["container_name"])
            service_names.add(svc["hostname"])

        # Map all service names -> 127.0.0.1
        names_str = "\t".join(sorted(service_names))
        lines.append(f"127.0.0.1\t{names_str}")

        # Add external_links aliases (share host network, so map to localhost)
        for name, svc in self.config.services.items():
            for link in svc.get("external_links", []):
                alias = link.split(":", 1)[-1].strip() if ":" in link else link.strip()
                if alias:
                    lines.append(f"127.0.0.1\t{alias}")

        # Add extra_hosts
        for name, svc in self.config.services.items():
            for host_entry in svc.get("extra_hosts", []):
                if ":" in host_entry:
                    hostname, ip = host_entry.split(":", 1)
                    lines.append(f"{ip.strip()}\t{hostname.strip()}")

        hosts_path.write_text("\n".join(lines) + "\n")
        log_info(f"Network: generated hosts file ({len(service_names)} service names)")
        return hosts_path

    def inject_hosts_to_container(self, container_name):
        """Get the container rootfs path and copy the hosts file (fallback when -v mount is unreliable)"""
        try:
            r = udocker("inspect", "-p", container_name, capture=True, check=False)
            if r.returncode == 0 and r.stdout.strip():
                rootfs = Path(r.stdout.strip())
                etc_hosts = rootfs / "etc" / "hosts"
                if etc_hosts.parent.exists():
                    hosts_content = self.state.get_hosts_file().read_text()
                    etc_hosts.write_text(hosts_content)
                    log_debug(f"Injected hosts into {etc_hosts}")
                    return True
        except Exception as e:
            log_debug(f"hosts injection failed: {e}")
        return False

    def get_run_args(self):
        """Return network-related arguments for udocker run"""
        hosts_path = self.state.get_hosts_file()
        if hosts_path.exists():
            return ["-v", f"{hosts_path}:/etc/hosts"]
        return []

    def get_resolv_args(self, service_name):
        """Generate a service resolv.conf and return its bind arguments."""
        svc = self.config.services[service_name]
        nameservers = svc.get("dns", [])
        search = svc.get("dns_search", [])
        options = svc.get("dns_opt", [])
        if not (nameservers or search or options):
            return []

        host_nameservers, host_search, host_options = (
            self._host_resolver_settings()
        )
        nameservers = nameservers or host_nameservers
        search = search or host_search
        options = options or host_options

        path = self.state.get_resolv_conf_path(service_name)
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = [f"nameserver {item}" for item in nameservers]
        if search:
            lines.append(f"search {' '.join(search)}")
        if options:
            lines.append(f"options {' '.join(options)}")
        path.write_text("\n".join(lines) + "\n")
        log_info(f"Network: wrote resolver config for {service_name}")
        return [
            "-v",
            f"{path}:/etc/resolv.conf",
            "--novol=/etc/resolv.conf",
        ]

    @staticmethod
    def _host_resolver_settings():
        nameservers = []
        search = []
        options = []
        try:
            text = Path("/etc/resolv.conf").read_text(
                encoding="utf-8", errors="replace"
            )
        except OSError:
            return nameservers, search, options

        for line in text.splitlines():
            parts = line.split()
            if not parts:
                continue
            if parts[0] == "nameserver" and len(parts) > 1:
                nameservers.append(parts[1])
            elif parts[0] == "search" and len(parts) > 1:
                search = parts[1:]
            elif parts[0] == "domain" and len(parts) > 1:
                search = [parts[1]]
            elif parts[0] == "options" and len(parts) > 1:
                options = parts[1:]
        return nameservers, search, options


# ---------------------------------------------------------------------------
# Volume management
# ---------------------------------------------------------------------------

class VolumeManager:
    """Manage named volumes — mapped to local directories"""

    def __init__(self, state: StateManager, config: ComposeConfig):
        self.state = state
        self.config = config

    def ensure_volumes(self):
        """Create local directories for all named volumes"""
        for vol_name in self.config.volumes:
            vol_path = self.state.get_volume_path(vol_name)
            vol_path.mkdir(parents=True, exist_ok=True)
            log_debug(f"Volume '{vol_name}' -> {vol_path}")

    def resolve_volume_path(self, host_path, service_name):
        """Resolve volume path: named volume -> local directory, relative path -> absolute path"""
        if host_path is None:
            return None

        # Named volume
        if not host_path.startswith("/") and not host_path.startswith(".") and not host_path.startswith("~"):
            if host_path in self.config.volumes or host_path.replace("-", "_") in self.config.volumes:
                vol_path = self.state.get_volume_path(host_path)
                vol_path.mkdir(parents=True, exist_ok=True)
                return str(vol_path)

        # Relative path -> absolute path
        if host_path.startswith("."):
            return str(self.config.project_dir / host_path)

        # ~ expansion
        if host_path.startswith("~"):
            return str(Path(host_path).expanduser())

        return host_path

    def get_run_args(self, service_name):
        """Return the -v arguments for a service"""
        svc = self.config.services[service_name]
        args = []
        for vol in svc["volumes"]:
            container = vol["container"]
            if vol["host"] is None:
                host = str(
                    self.state.get_anonymous_volume_path(
                        service_name, container
                    )
                )
            else:
                host = self.resolve_volume_path(
                    vol["host"], service_name
                )
            if host:
                if vol.get("mode") == "ro":
                    log_warn(
                        f"Service '{service_name}' volume {container}: read-only "
                        "mounts are not supported by udocker; mounting it read-write"
                    )
                # Ensure host directory exists
                host_path = Path(host)
                if not host_path.exists():
                    host_path.mkdir(parents=True, exist_ok=True)
                    log_debug(f"Created mount directory: {host}")
                args.extend(["-v", f"{host}:{container}"])
        return args

    def _tmpfs_entries(self, service_name):
        """Return valid (container_path, options) service tmpfs entries."""
        svc = self.config.services[service_name]
        entries = []
        for raw in svc.get("tmpfs", []):
            spec = str(raw).strip()
            if not spec:
                continue
            target, separator, options = spec.partition(":")
            target = target.strip()
            if not target.startswith("/") or target == "/":
                log_warn(
                    f"Service '{service_name}' tmpfs target {target!r} is "
                    "invalid; skipping"
                )
                continue
            entries.append(
                (target, options.strip() if separator else "")
            )
        return entries

    @staticmethod
    def _ensure_tmpfs_dir(path):
        """Create a tmpfs backing directory with tmpfs-like defaults."""
        path.mkdir(parents=True, exist_ok=True)
        try:
            path.chmod(0o1777)
        except OSError:
            pass

    @staticmethod
    def _is_bind_source(source):
        return isinstance(source, str) and source.startswith(("/", ".", "~"))

    def populate_volumes(self, service_name, rootfs):
        """Copy image contents into empty named or anonymous volumes."""
        root = Path(rootfs)
        if not root.is_dir():
            return

        svc = self.config.services[service_name]
        for vol in svc["volumes"]:
            if self._is_bind_source(vol["host"]):
                continue

            container_path = vol["container"]
            if not isinstance(container_path, str) or container_path == "/":
                continue

            if vol["host"] is None:
                host = str(
                    self.state.get_anonymous_volume_path(
                        service_name, container_path
                    )
                )
            else:
                host = self.resolve_volume_path(
                    vol["host"], service_name
                )
            if not host:
                continue

            volume_path = Path(host)
            try:
                volume_path.mkdir(parents=True, exist_ok=True)
                if any(volume_path.iterdir()):
                    continue
            except OSError as exc:
                log_warn(
                    f"Could not inspect volume {volume_path} for copy-up: {exc}"
                )
                continue

            source = root / container_path.lstrip("/")
            if not source.is_dir():
                continue

            log_info(
                f"Copying image content into volume {volume_path} "
                f"from {container_path}"
            )
            try:
                shutil.copytree(
                    source,
                    volume_path,
                    dirs_exist_ok=True,
                    symlinks=True,
                )
            except (OSError, shutil.Error) as exc:
                log_warn(
                    f"Could not copy image content into volume "
                    f"{volume_path}: {exc}"
                )

    def get_tmpfs_args(self, service_name):
        """Bind service tmpfs entries to managed directories."""
        args = []
        for target, options in self._tmpfs_entries(service_name):
            host = self.state.get_tmpfs_path(service_name, target)
            self._ensure_tmpfs_dir(host)
            if options:
                log_warn(
                    f"Service '{service_name}' tmpfs {target}: options "
                    f"{options!r} are not enforced"
                )
            args.extend(["-v", f"{host}:{target}"])
        return args

    def reset_tmpfs(self, service_name):
        """Clear a service's tmpfs directories before it starts."""
        for target, _ in self._tmpfs_entries(service_name):
            path = self.state.get_tmpfs_path(service_name, target)
            if path.is_symlink() or path.is_file():
                path.unlink(missing_ok=True)
            else:
                shutil.rmtree(path, ignore_errors=True)
            self._ensure_tmpfs_dir(path)

    def cleanup_tmpfs(self, service_name):
        """Remove a service's managed tmpfs directories."""
        service_dir = None
        for target, _ in self._tmpfs_entries(service_name):
            path = self.state.get_tmpfs_path(service_name, target)
            service_dir = path.parent
            if path.is_symlink() or path.is_file():
                path.unlink(missing_ok=True)
            else:
                shutil.rmtree(path, ignore_errors=True)
        if service_dir is not None:
            try:
                service_dir.rmdir()
            except OSError:
                pass
            try:
                service_dir.parent.rmdir()
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Service manager
# ---------------------------------------------------------------------------

class ServiceManager:
    """Manage the full lifecycle of a single service"""

    def __init__(self, config: ComposeConfig, state: StateManager,
                 network: NetworkManager, volumes: VolumeManager):
        self.config = config
        self.state = state
        self.network = network
        self.volumes = volumes
        # Keep the Popen objects alive so subprocess does not reap them behind
        # our back before we can capture their exit codes.
        self.processes = {}
        # Rotating log pumps, keyed by service name.
        self.log_pumps = {}

    def pull(self, service_name, ignore_failures=False):
        """Pull a service image"""
        svc = self.config.services[service_name]
        image = svc["image"]

        if svc["build"] and not svc.get("image"):
            log_warn(f"Service '{service_name}' uses build, which udocker does not support. Please build elsewhere then save/load")
            return False

        log_info(f"Pulling image: {image}")
        r = udocker("pull", image, check=False)
        if r.returncode != 0:
            if ignore_failures:
                log_warn(f"Failed to pull {image}, ignoring")
                return True
            log_error(f"Failed to pull {image}")
            return False
        return True

    def image_present(self, image):
        """Return whether udocker already has this image locally."""
        if not image:
            return False
        r = udocker("inspect", image, check=False, capture=True)
        return r.returncode == 0

    def ensure_image(self, service_name):
        """Pull a missing service image before creating its container."""
        svc = self.config.services[service_name]
        image = svc["image"]
        if not image:
            log_error(f"Service '{service_name}' has no image")
            return False
        if self.image_present(image):
            log_debug(f"Image already available: {image}")
            return True
        if svc.get("build"):
            log_warn(
                f"Image '{image}' for service '{service_name}' is not "
                "available locally, and udocker cannot build it"
            )
            return False
        return self.pull(service_name)

    def create(self, service_name, force=False):
        """Create a container"""
        svc = self.config.services[service_name]
        container_name = svc["container_name"]
        image = svc["image"]

        # Check if container already exists
        r = udocker("inspect", container_name, check=False, capture=True)
        if r.returncode == 0 and not force:
            log_info(f"Container '{container_name}' already exists, skipping creation")
            return True

        if r.returncode == 0 and force:
            log_info(f"Removing old container '{container_name}'")
            udocker("rm", "-f", container_name, check=False)

        if not self.ensure_image(service_name):
            return False

        log_info(f"Creating container: {container_name} <- {image}")
        r = udocker("create", f"--name={container_name}", image, check=False)
        if r.returncode != 0:
            log_error(f"Failed to create container '{container_name}'")
            return False

        # Set execution mode
        udocker("setup", f"--execmode={EXEC_MODE}", container_name, check=False)

        # Inject hosts file into container rootfs
        self.network.inject_hosts_to_container(container_name)

        self.state.set_service_state(service_name,
                                     container_name=container_name,
                                     image=image,
                                     created=True)
        return True

    def _split_shell_like(self, value):
        if value is None:
            return []
        if isinstance(value, list):
            return list(value)
        return shlex.split(value)

    def _get_entrypoint_and_command(self, service_name):
        svc = self.config.services[service_name]
        raw_entrypoint = svc["entrypoint"]
        entrypoint = self._split_shell_like(raw_entrypoint)
        command = self._split_shell_like(svc["command"])
        return raw_entrypoint, entrypoint, command

    def _get_service_command(self, service_name):
        _, entrypoint, command = self._get_entrypoint_and_command(service_name)
        if entrypoint:
            return entrypoint[1:] + command
        return command

    def _resolve_secret_or_config(self, name, kind):
        """Resolve a secret/config definition to a host file path."""
        if kind == "secret":
            definitions = self.config.secrets
        else:
            definitions = self.config.configs
        definition = definitions.get(name, {})
        if "file" in definition:
            src = Path(definition["file"]).expanduser()
            if not src.is_absolute():
                src = self.config.project_dir / src
            return src if src.exists() else None
        if "environment" in definition:
            return None
        # Fallback: look for a local file named <name> in ./secrets or ./configs
        fallback = self.config.project_dir / ("secrets" if kind == "secret" else "configs") / name
        return fallback if fallback.exists() else None

    def _get_secrets_and_configs_args(self, service_name):
        """Map secrets/configs references to bind mounts or env vars."""
        svc = self.config.services[service_name]
        args = []
        for item in svc["secrets"]:
            src = self._resolve_secret_or_config(item["name"], "secret")
            target = item["target"] or f"/run/secrets/{item['name']}"
            if src:
                args.extend(["--volume", f"{src}:{target}"])
            else:
                # If only environment is defined, expose as env var
                definition = self.config.secrets.get(item["name"], {})
                if "environment" in definition:
                    env_name = definition["environment"]
                    value = os.environ.get(env_name, "")
                    args.extend(["-e", f"{env_name}={value}"])
        for item in svc["configs"]:
            src = self._resolve_secret_or_config(item["name"], "config")
            target = item["target"] or f"/{item['name']}"
            if src:
                args.extend(["--volume", f"{src}:{target}"])
        return args

    def _build_run_args(self, service_name, extra_args=None):
        """Build the full argument list for udocker run"""
        svc = self.config.services[service_name]
        container_name = svc["container_name"]
        args = []

        # Warn about unsupported options that were parsed but cannot be enforced
        unsupported = []
        for opt in ("shm_size", "privileged", "cap_add", "cap_drop",
                    "labels", "init",
                    "network_mode", "platform", "read_only", "runtime",
                    "group_add"):
            if svc.get(opt):
                unsupported.append(opt)
        for opt in unsupported:
            log_warn(f"Service '{service_name}' option '{opt}' is not supported by udocker, ignoring")

        # Environment variables
        for key, val in svc["environment"].items():
            if val is None:
                continue
            args.extend(["-e", f"{key}={val}"])

        # Volume mounts
        args.extend(self.volumes.get_run_args(service_name))

        # Service-level tmpfs mounts
        args.extend(self.volumes.get_tmpfs_args(service_name))

        # Network (hosts and resolver files)
        args.extend(self.network.get_run_args())
        args.extend(self.network.get_resolv_args(service_name))

        # Port mapping (Pn mode only)
        if EXEC_MODE.startswith("P"):
            for port in svc["ports"]:
                args.extend(["--publish", f"{port['host']}:{port['container']}"])

        # Working directory
        if svc["working_dir"]:
            args.extend(["-w", svc["working_dir"]])

        # User
        if svc["user"]:
            args.extend(["--user", str(svc["user"])])

        # Hostname (udocker does not support --hostname; use environment variable instead)
        args.extend(["-e", f"HOSTNAME={svc['hostname']}"])

        # Secrets / configs as bind mounts
        args.extend(self._get_secrets_and_configs_args(service_name))

        # entrypoint
        raw_entrypoint, entrypoint, _ = self._get_entrypoint_and_command(service_name)
        if raw_entrypoint == "":
            args.extend(["--entrypoint", ""])
        elif entrypoint:
            args.extend(["--entrypoint", entrypoint[0]])

        # Devices (Rn mode only)
        if svc["devices"] and EXEC_MODE.startswith("R"):
            for dev in svc["devices"]:
                args.extend(["--device", dev])

        # Extra arguments
        if extra_args:
            args.extend(extra_args)

        return args

    def _populate_volumes(self, service_name):
        container_name = self.config.services[service_name]["container_name"]
        result = udocker(
            "inspect", "-p", container_name, check=False, capture=True
        )
        rootfs = (result.stdout or "").strip()
        if result.returncode != 0 or not rootfs:
            log_debug(
                f"Could not inspect the rootfs for {container_name}; "
                "skipping volume copy-up"
            )
            return
        self.volumes.populate_volumes(service_name, rootfs)

    def _ulimit_values(self, service_name):
        svc = self.config.services[service_name]
        raw = svc.get("ulimits")
        if not isinstance(raw, dict):
            return []

        limits = []
        for name, spec in raw.items():
            resource_name = ULIMIT_RESOURCES.get(str(name))
            resource_id = (
                getattr(resource, resource_name)
                if resource_name and hasattr(resource, resource_name)
                else None
            )
            if resource_id is None:
                log_warn(
                    f"Service '{service_name}' ulimit {name!r} is not supported"
                )
                continue

            if isinstance(spec, dict):
                soft = self._limit_value(spec.get("soft"))
                hard = self._limit_value(spec.get("hard"))
                if soft is None:
                    soft = hard
                if hard is None:
                    hard = soft
            else:
                soft = hard = self._limit_value(spec)

            if soft is None and hard is None:
                continue
            limits.append((resource_id, soft, hard))
        return limits

    @staticmethod
    def _limit_value(value):
        if value is None or isinstance(value, bool):
            return None
        if isinstance(value, str):
            text = value.strip().lower()
            if text in ("unlimited", "infinity", "-1"):
                return resource.RLIM_INFINITY
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    def _preexec_fn(self, service_name, set_group=True):
        limits = self._ulimit_values(service_name)

        def apply_limits():
            if set_group:
                try:
                    os.setpgrp()
                except OSError:
                    pass
            for resource_id, soft, hard in limits:
                try:
                    resource.setrlimit(resource_id, (soft, hard))
                except (OSError, ValueError) as exc:
                    message = (
                        f"compose-overlay: could not set ulimit for "
                        f"{service_name}: {exc}\n"
                    )
                    try:
                        os.write(2, message.encode("utf-8", "replace"))
                    except OSError:
                        pass

        return apply_limits

    def _rotation_settings(self, service_name):
        """Return (max_bytes, backup_count) for a rotatable file log."""
        logging = self.config.services[service_name].get("logging")
        if not isinstance(logging, dict):
            return None

        driver = logging.get("driver")
        if driver and driver not in ("json-file", "local"):
            log_warn(
                f"Service '{service_name}' logging driver '{driver}' is not "
                "supported by udocker; text logs are written without rotation"
            )
            return None

        options = logging.get("options") or {}
        if not isinstance(options, dict):
            log_warn(
                f"Service '{service_name}' logging options must be a mapping; "
                "log rotation disabled"
            )
            return None

        max_size = options.get("max-size")
        max_file = options.get("max-file")
        if max_size is None:
            if max_file is not None:
                log_warn(
                    f"Service '{service_name}' logging option max-file "
                    "requires max-size; log rotation disabled"
                )
            return None

        try:
            max_bytes = parse_size(max_size)
        except (TypeError, ValueError):
            log_warn(
                f"Service '{service_name}' logging max-size "
                f"{max_size!r} is invalid; log rotation disabled"
            )
            return None
        if max_bytes <= 0:
            log_warn(
                f"Service '{service_name}' logging max-size must be "
                "positive; log rotation disabled"
            )
            return None

        if max_file is None:
            backup_count = 0
        else:
            try:
                files = int(max_file)
            except (TypeError, ValueError):
                log_warn(
                    f"Service '{service_name}' logging max-file "
                    f"{max_file!r} is invalid; log rotation disabled"
                )
                return None
            if files < 1:
                log_warn(
                    f"Service '{service_name}' logging max-file must be "
                    "at least 1; log rotation disabled"
                )
                return None
            backup_count = files - 1

        return max_bytes, backup_count

    def _start_log_pump(self, service_name, log_path, max_bytes, backup_count):
        """Start the helper that writes service output with rotation."""
        pump_path = Path(__file__).with_name("log_pump.py")
        if not pump_path.is_file():
            log_warn(
                "log rotation helper is missing; writing logs without rotation"
            )
            return None
        try:
            proc = subprocess.Popen(
                [
                    sys.executable,
                    str(pump_path),
                    str(log_path),
                    str(max_bytes),
                    str(backup_count),
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except (OSError, TypeError) as exc:
            log_warn(f"could not start log rotation helper: {exc}")
            return None
        self.log_pumps[service_name] = proc
        return proc

    def _stop_log_pump(self, service_name, timeout=0.25):
        """Stop a log pump once the service has closed its output."""
        proc = self.log_pumps.pop(service_name, None)
        if proc is None:
            return

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                return
            time.sleep(0.02)
        try:
            proc.terminate()
        except (ProcessLookupError, PermissionError):
            pass
        try:
            proc.wait(timeout=0.25)
        except (subprocess.TimeoutExpired, ChildProcessError, OSError):
            try:
                proc.kill()
            except (ProcessLookupError, PermissionError):
                pass

    def start(self, service_name, detach=True):
        """Start a service"""
        svc = self.config.services[service_name]
        container_name = svc["container_name"]

        # Check if already running
        pid = self.state.get_pid(service_name)
        if pid:
            log_info(f"Service '{service_name}' is already running (PID: {pid})")
            return True

        # A previous run may have left a pump waiting on a closed pipe.
        self._stop_log_pump(service_name)

        # Service tmpfs mounts are ephemeral and start empty.
        self.volumes.reset_tmpfs(service_name)

        # Build command
        run_args = self._build_run_args(service_name)
        self._populate_volumes(service_name)
        cmd_parts = [UDOCKER_BIN, "run"] + run_args + [container_name]
        cmd_parts.extend(self._get_service_command(service_name))

        log_info(f"Starting service: {service_name} (container: {container_name})")
        log_debug(f"Command: {' '.join(cmd_parts)}")

        if detach:
            log_path = self.state.get_log_path(service_name)
            header = (
                f"\n{'='*60}\n"
                f"=== {service_name} started at "
                f"{time.strftime('%Y-%m-%d %H:%M:%S')} ===\n"
                f"{'='*60}\n"
            )

            rotation = self._rotation_settings(service_name)
            log_file = None
            pump = None
            if rotation is not None:
                pump = self._start_log_pump(
                    service_name, log_path, *rotation
                )

            if pump is not None and pump.stdin is not None:
                try:
                    output = pump.stdin
                    output.write(header.encode("utf-8", "replace"))
                    output.flush()
                except (BrokenPipeError, OSError, ValueError):
                    log_warn(
                        f"log rotation helper for '{service_name}' exited; "
                        "writing logs without rotation"
                    )
                    try:
                        pump.stdin.close()
                    except (BrokenPipeError, OSError):
                        pass
                    self.log_pumps.pop(service_name, None)
                    pump = None

            if pump is None:
                log_file = open(log_path, "a")
                log_file.write(header)
                log_file.flush()
                output = log_file

            self.state.clear_last_exit_code(service_name)
            try:
                proc = subprocess.Popen(
                    cmd_parts,
                    stdout=output,
                    stderr=subprocess.STDOUT,
                    preexec_fn=self._preexec_fn(service_name),
                )
            except Exception:
                if log_file is not None:
                    log_file.close()
                if pump is not None and pump.stdin is not None:
                    try:
                        pump.stdin.close()
                    except (BrokenPipeError, OSError):
                        pass
                self._stop_log_pump(service_name)
                raise

            if log_file is not None:
                log_file.close()  # Child inherited the fd; parent can close its copy
            if pump is not None and pump.stdin is not None:
                pump.stdin.close()  # Child keeps the write end open

            self.processes[service_name] = proc
            self.state.save_pid(service_name, proc.pid)
            self.state.set_service_state(service_name, pid=proc.pid, status="running")
            log_info(f"  -> PID: {proc.pid}, log: {log_path}")
            return True
        else:
            # Foreground mode
            try:
                r = subprocess.run(
                    cmd_parts,
                    preexec_fn=self._preexec_fn(
                        service_name, set_group=False
                    ),
                )
                return r.returncode == 0
            except KeyboardInterrupt:
                return False

    @staticmethod
    def _signal_name_to_number(name):
        """Convert SIGTERM to signal.SIGTERM, fallback to int(name)."""
        if isinstance(name, int):
            return name
        name = str(name).upper()
        if not name.startswith("SIG"):
            name = "SIG" + name
        return getattr(signal, name, signal.SIGTERM)

    def stop(self, service_name, timeout=None):
        """Stop a service gracefully using its configured stop_signal and stop_grace_period."""
        pid = self.state.get_pid(service_name)
        if not pid:
            log_info(f"Service '{service_name}' is not running")
            return True

        svc = self.config.services[service_name]
        stop_signal = self._signal_name_to_number(svc["stop_signal"])
        timeout = timeout if timeout is not None else svc["stop_grace_period"]

        log_info(f"Stopping service: {service_name} (PID: {pid}, signal: {svc['stop_signal']})")
        try:
            os.killpg(os.getpgid(pid), stop_signal)
            # Wait for exit
            for _ in range(int(timeout * 10)):
                try:
                    os.kill(pid, 0)
                    time.sleep(0.1)
                except ProcessLookupError:
                    break
            else:
                # Timeout, force kill
                log_warn(f"Service '{service_name}' did not respond to {svc['stop_signal']}, sending SIGKILL")
                try:
                    os.killpg(os.getpgid(pid), signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
        except (ProcessLookupError, PermissionError):
            pass

        self.state.clear_pid(service_name)
        self.processes.pop(service_name, None)
        self._stop_log_pump(service_name)
        self.state.set_service_state(service_name, pid=None, status="stopped")
        return True

    def remove(self, service_name):
        """Remove a container"""
        svc = self.config.services[service_name]
        container_name = svc["container_name"]
        self.stop(service_name)
        self._stop_log_pump(service_name)
        log_info(f"Removing container: {container_name}")
        udocker("rm", "-f", container_name, check=False)
        self.volumes.cleanup_tmpfs(service_name)
        self.state.cleanup_anonymous_volumes(service_name)
        self.state.remove_service_state(service_name)

    def is_running(self, service_name):
        return self.state.get_pid(service_name) is not None

    def get_status(self, service_name):
        pid = self.state.get_pid(service_name)
        if pid:
            return f"running (PID: {pid})"
        svc_state = self.state.get_service_state(service_name)
        if svc_state.get("created"):
            return "stopped"
        return "not created"

    def check_health(self, service_name, timeout=60):
        """Execute a health check"""
        svc = self.config.services[service_name]
        hc = svc.get("healthcheck")
        if not hc or hc.get("disable"):
            return True

        test = hc.get("test")
        if not test:
            return True

        interval = parse_duration(hc.get("interval", "30s"))
        hc_timeout = parse_duration(hc.get("timeout", "10s"))
        retries = hc.get("retries", 3)
        start_period = parse_duration(hc.get("start_period", "0s"))

        container_name = svc["container_name"]

        # Wait for start_period
        if start_period > 0:
            log_debug(f"Health check: waiting for start period {start_period}s")
            time.sleep(start_period)

        # Build the check command
        if isinstance(test, list):
            if test[0] == "CMD-SHELL":
                check_cmd = test[1]
            elif test[0] == "CMD":
                check_cmd = " ".join(test[1:])
            else:
                check_cmd = " ".join(test)
        else:
            check_cmd = test

        for attempt in range(1, retries + 1):
            log_debug(f"Health check {service_name}: attempt {attempt}/{retries}")
            r = run_cmd(
                [UDOCKER_BIN, "run", container_name, "sh", "-c", check_cmd],
                check=False, capture=True,
            )
            if r.returncode == 0:
                log_info(f"Health check passed: {service_name}")
                return True
            if attempt < retries:
                time.sleep(interval)

        log_warn(f"Health check failed: {service_name} (after {retries} retries)")
        return False



# ---------------------------------------------------------------------------
# Automatic restart supervisor
# ---------------------------------------------------------------------------

class RestartSupervisor:
    """Monitor service processes and auto-restart according to restart policy"""

    def __init__(self, svc_manager: ServiceManager, config: ComposeConfig, state: StateManager):
        self.svc_manager = svc_manager
        self.config = config
        self.state = state
        self._running = False

    def start(self):
        """Monitor and restart services in a background thread"""
        self._running = True
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self):
        self._running = False

    def _loop(self):
        while self._running:
            time.sleep(5)
            for name, svc in self.config.services.items():
                policy = svc["restart"]
                if policy in ("no", "never"):
                    continue

                pid = self.state.get_pid(name)
                if pid is None:
                    svc_state = self.state.get_service_state(name)
                    if svc_state.get("status") == "running":
                        # Process has exited but status is still running — needs restart
                        last_exit = self.state.get_last_exit_code(name)
                        if policy == "on-failure" and last_exit == 0:
                            # Clean exit; mark as stopped so we don't loop
                            self.state.set_service_state(name, status="stopped")
                            continue
                        if policy in ("always", "unless-stopped", "on-failure"):
                            log_info(f"Auto-restarting: {name}")
                            self.state.clear_last_exit_code(name)
                            self.svc_manager.start(name, detach=True)


# ---------------------------------------------------------------------------
# Main orchestrator
# ---------------------------------------------------------------------------

class UdockerCompose:
    """Main entry point: parse commands and execute orchestration"""

    def __init__(self, compose_files=None, project_name=None, profiles=None, env_files=None,
                 project_directory=None):
        self.compose_files = []
        base_dir = Path(project_directory) if project_directory else None

        if compose_files:
            self.compose_files = [Path(f) for f in compose_files]
            if base_dir:
                self.compose_files = [
                    base_dir / f if not f.is_absolute() else f for f in self.compose_files
                ]
        else:
            compose_file_paths = os.environ.get("COMPOSE_FILE")
            if compose_file_paths:
                self.compose_files = []
                for p in compose_file_paths.split(os.pathsep):
                    p = p.strip()
                    if not p:
                        continue
                    fp = Path(p)
                    if base_dir and not fp.is_absolute():
                        fp = base_dir / fp
                    self.compose_files.append(fp)
            else:
                search_dir = str(base_dir) if base_dir else "."
                cf = find_compose_file(search_dir)
                if cf:
                    self.compose_files = [cf]

        if not self.compose_files:
            log_error(f"Compose file not found. Supported filenames: {', '.join(COMPOSE_FILES)}")
            sys.exit(1)

        missing = [str(f) for f in self.compose_files if not f.exists()]
        if missing:
            log_error(f"Compose file(s) not found: {', '.join(missing)}")
            sys.exit(1)

        self.config = ComposeConfig(self.compose_files, project_name, profiles=profiles,
                                    env_overrides=env_files, project_directory=project_directory)
        self.state = StateManager(self.config.project_dir, self.config.project_name)
        self.network = NetworkManager(self.state, self.config)
        self.volumes = VolumeManager(self.state, self.config)
        self.svc_mgr = ServiceManager(self.config, self.state, self.network, self.volumes)
        self.supervisor = RestartSupervisor(self.svc_mgr, self.config, self.state)
        self._shutdown_requested = False

    def _setup_shutdown_handlers(self):
        """Register SIGTERM/SIGINT handlers for foreground up mode."""
        def handler(sig, frame):
            self._shutdown_requested = True
        signal.signal(signal.SIGTERM, handler)
        signal.signal(signal.SIGINT, handler)

    def _daemonize(self):
        """Fork into background and return only in the grandchild process."""
        try:
            pid = os.fork()
            if pid > 0:
                sys.exit(0)
        except OSError as e:
            log_error(f"fork failed: {e}")
            sys.exit(1)

        os.setsid()

        try:
            pid = os.fork()
            if pid > 0:
                sys.exit(0)
        except OSError as e:
            log_error(f"second fork failed: {e}")
            sys.exit(1)

        sys.stdout.flush()
        sys.stderr.flush()
        with open(os.devnull, "r") as f:
            os.dup2(f.fileno(), sys.stdin.fileno())
        with open(os.devnull, "a+") as f:
            os.dup2(f.fileno(), sys.stdout.fileno())
            os.dup2(f.fileno(), sys.stderr.fileno())

    def _run_daemon_loop(self):
        """Run by the daemon child after up -d to supervise services."""

        def shutdown_handler(sig, frame):
            self._shutdown_requested = True

        signal.signal(signal.SIGTERM, shutdown_handler)
        signal.signal(signal.SIGINT, shutdown_handler)

        self.state.save_compose_pid(os.getpid())
        self.supervisor.start()
        try:
            while not self._shutdown_requested:
                time.sleep(1)
        except KeyboardInterrupt:
            pass
        finally:
            self.supervisor.stop()
            self.state.clear_compose_pid()
            self.cmd_down(remove_volumes=False, stop_daemon=False)

    def _filter_services(self, names):
        """Filter by specified service names, or return all if none specified"""
        if not names:
            return self.config.get_startup_order()
        for n in names:
            if n not in self.config.services:
                log_error(f"Unknown service: '{n}'")
                log_info(f"Available services: {', '.join(self.config.get_service_names())}")
                sys.exit(1)
        return names

    def cmd_up(self, services=None, detach=False, no_recreate=False,
                remove_orphans=False, abort_on_container_exit=False, exit_code_from=None,
                no_deps=False):
        """Start services (equivalent to docker-compose up)"""
        self.state.init()

        # Generate hosts file (networking)
        self.network.generate_hosts_file()

        # Create named volumes
        self.volumes.ensure_volumes()

        order = self.config.get_startup_order()
        targets = self._filter_services(services)
        # Filter by topological order
        order = [s for s in order if s in targets]

        # Also include dependent services unless --no-deps
        if no_deps:
            all_needed = set(targets)
            order = [s for s in order if s in all_needed]
        else:
            all_needed = set()
            def collect_deps(name):
                all_needed.add(name)
                for dep in self.config.get_depends_on_names(name):
                    collect_deps(dep)
            for s in targets:
                collect_deps(s)
            order = [s for s in self.config.get_startup_order() if s in all_needed]

        # Remove services that are running but no longer in compose
        if remove_orphans:
            self._remove_orphans()

        log_info(f"Startup order: {' -> '.join(order)}")
        print()

        for name in order:
            # Wait for dependency conditions before starting this service
            if not no_deps:
                try:
                    self._wait_for_dependency_conditions(name)
                except DependencyConditionError as exc:
                    log_error(str(exc))
                    sys.exit(1)

            # Pull image (if not available locally)
            svc = self.config.services[name]
            if svc["build"]:
                log_warn(f"Service '{name}' uses build directive — udocker does not support building.")
                log_warn(f"  Please build the image on a machine with Docker and docker save, then import with udocker load.")
                if not svc["image"]:
                    continue

            # Create container
            force = not no_recreate
            if not self.svc_mgr.create(name, force=force):
                log_error(f"Could not create the container for service '{name}'")
                sys.exit(1)

            # Inject hosts into container (double assurance)
            self.network.inject_hosts_to_container(svc["container_name"])

            # Start
            self.svc_mgr.start(name, detach=detach or len(order) > 1)

            # Health check
            self.svc_mgr.check_health(name)

            # Wait briefly for service to start
            time.sleep(1)

            print()

        if detach:
            # Daemonize: parent exits, grandchild keeps supervising
            print()
            self._print_status_table(order)
            print()
            for name in order:
                svc = self.config.services[name]
                for port in svc["ports"]:
                    log_info(f"  {name}: http://localhost:{port['host']}")
            log_info("Daemonizing...")
            self._daemonize()
            self._run_daemon_loop()
            return

        if len(order) > 1:
            # Foreground multi-service mode
            self._setup_shutdown_handlers()
            self.supervisor.start()
            print()
            self._print_status_table(order)
            print()

            # Print access info
            for name in order:
                svc = self.config.services[name]
                for port in svc["ports"]:
                    log_info(f"  {name}: http://localhost:{port['host']}")

            log_info("Press Ctrl+C to stop all services")
            exit_code = 0
            try:
                exit_code = self._wait_for_services(
                    order,
                    abort_on_container_exit=abort_on_container_exit,
                    exit_code_from=exit_code_from,
                )
            except KeyboardInterrupt:
                pass
            finally:
                self.supervisor.stop()
                self.cmd_down()
            if exit_code_from:
                sys.exit(exit_code)
        else:
            # Single service foreground mode
            if exit_code_from and exit_code_from != order[0]:
                log_warn(f"--exit-code-from service '{exit_code_from}' is not in the selected services")
            r = self.svc_mgr.start(order[0], detach=False)
            if exit_code_from == order[0]:
                # Try to obtain the exit code from the state
                last_exit = self.state.get_last_exit_code(order[0])
                if not r and last_exit == 0:
                    sys.exit(1)
                sys.exit(last_exit)

    def _remove_orphans(self):
        """Remove containers that are running but not in the current compose file."""
        known = set(self.config.services.keys())
        for state_name in list(self.state.get_all_states().keys()):
            if state_name not in known:
                pid = self.state.get_pid(state_name)
                if pid:
                    log_info(f"Removing orphan service: {state_name}")
                    self.svc_mgr.remove(state_name)

    def _wait_for_dependency_conditions(self, service_name):
        """Wait for dependency conditions before starting a service."""
        for dep in self.config.get_depends_on(service_name):
            dep_name = dep["name"]
            condition = dep.get("condition", "service_started")
            if condition == "service_started":
                continue
            if condition == "service_healthy":
                log_info(f"Waiting for {dep_name} to be healthy before starting {service_name}")
                if not self.svc_mgr.check_health(dep_name):
                    raise HealthCheckError(
                        f"service '{dep_name}' did not become healthy; "
                        f"not starting '{service_name}'"
                    )
            elif condition == "service_completed_successfully":
                log_info(f"Waiting for {dep_name} to complete before starting {service_name}")
                self._wait_for_successful_completion(dep_name, service_name)
            else:
                log_warn(
                    f"depends_on condition '{condition}' for '{dep_name}' is not supported"
                )

    def _wait_for_successful_completion(self, dep_name, service_name):
        """Block until a dependency exits, and require exit status zero."""
        last_notice = time.monotonic()
        while self.state.get_pid(dep_name) is not None:
            if time.monotonic() - last_notice >= 5:
                log_info(f"Still waiting for {dep_name} to complete")
                last_notice = time.monotonic()
            time.sleep(0.1)

        state = self.state.get_service_state(dep_name)
        if "last_exit_code" not in state:
            raise DependencyConditionError(
                f"could not determine the exit status of '{dep_name}'; "
                f"not starting '{service_name}'"
            )

        exit_code = state["last_exit_code"]
        if exit_code != 0:
            raise DependencyConditionError(
                f"service '{dep_name}' exited with code {exit_code}; "
                f"not starting '{service_name}'"
            )
        log_info(f"Service '{dep_name}' completed successfully")

    def _wait_for_services(self, services, abort_on_container_exit=False, exit_code_from=None):
        """Wait in foreground while services run. Returns exit code if requested."""
        tracked = set(services)
        while not self._shutdown_requested:
            time.sleep(1)
            exited = []
            for name in tracked:
                if self.state.get_pid(name) is None:
                    svc_state = self.state.get_service_state(name)
                    if svc_state.get("status") == "running":
                        exited.append(name)
            if exited:
                if abort_on_container_exit:
                    log_info(f"Service(s) exited: {', '.join(exited)}; stopping all services")
                    self._shutdown_requested = True
                if exit_code_from and exit_code_from in exited:
                    return self.state.get_last_exit_code(exit_code_from)
        return 0

    def cmd_down(self, remove_volumes=False, services=None, stop_daemon=True, remove_images=False):
        """Stop and remove all services"""
        self.state.init()
        if stop_daemon:
            daemon_pid = self.state.get_compose_pid()
            if daemon_pid:
                log_info(f"Stopping compose daemon (PID: {daemon_pid})")
                try:
                    os.kill(daemon_pid, signal.SIGTERM)
                    # Wait for daemon to exit (up to 15 seconds)
                    for _ in range(30):
                        if not self.state.get_compose_pid():
                            break
                        time.sleep(0.5)
                except ProcessLookupError:
                    self.state.clear_compose_pid()

        self.supervisor.stop()
        order = self.config.get_startup_order()
        if services:
            order = [s for s in order if s in services]
        # Stop in reverse order
        for name in reversed(order):
            self.svc_mgr.remove(name)

        if remove_volumes:
            log_info("Removing named volumes...")
            for vol_name in self.config.volumes:
                vol_path = self.state.get_volume_path(vol_name)
                if vol_path.exists():
                    shutil.rmtree(vol_path, ignore_errors=True)
                    log_info(f"  Removed: {vol_name}")

        if remove_images:
            log_info("Removing images...")
            seen = set()
            for name in order:
                image = self.config.services[name]["image"]
                if image and image not in seen:
                    seen.add(image)
                    udocker("rmi", "-f", image, check=False)

        self.state.clear_compose_pid()
        log_info("All services stopped and cleaned up")

    def cmd_ps(self, services=None):
        """Show service status"""
        names = self._filter_services(services)
        self._print_status_table(names)

    def _print_status_table(self, names):
        """Print status table"""
        header = f"{'SERVICE':<20} {'CONTAINER':<30} {'STATUS':<25} {'PORTS'}"
        print(header)
        print("-" * len(header) + "-" * 20)
        for name in names:
            svc = self.config.services[name]
            status = self.svc_mgr.get_status(name)
            ports = ", ".join(f"{p['host']}->{p['container']}/{p['protocol']}" for p in svc["ports"])
            container = svc["container_name"]
            # Color
            if "running" in status:
                status_colored = f"\033[32m{status}\033[0m"
            elif status == "stopped":
                status_colored = f"\033[33m{status}\033[0m"
            else:
                status_colored = f"\033[90m{status}\033[0m"
            visible_len = len(_strip_ansi(status_colored))
            padding = " " * (25 - visible_len)
            print(f"{name:<20} {container:<30} {status_colored}{padding} {ports}")

    def cmd_pull(self, services=None, ignore_failures=False):
        """Pull all images"""
        names = self._filter_services(services)
        failed = []
        for name in names:
            if not self.svc_mgr.pull(name, ignore_failures=ignore_failures):
                failed.append(name)
        if failed and not ignore_failures:
            sys.exit(1)

    def _log_history_paths(self, service_name):
        """Return rotated log files oldest first, then the current file."""
        current = self.state.get_log_path(service_name)
        rotated = []
        try:
            candidates = current.parent.glob(f"{current.name}.*")
        except OSError:
            candidates = []
        for candidate in candidates:
            suffix = candidate.name[len(current.name) + 1 :]
            if suffix.isdigit():
                rotated.append((int(suffix), candidate))
        rotated.sort()
        return [path for _, path in rotated] + [current]

    def _read_log_history(self, service_name, tail):
        lines = []
        for path in self._log_history_paths(service_name):
            try:
                lines.extend(
                    path.read_text(errors="replace").splitlines()
                )
            except OSError:
                continue
        if tail is not None and tail > 0:
            return lines[-tail:]
        return lines

    def cmd_logs(self, services=None, follow=False, tail=50, timestamps=False):
        """View logs"""
        self.state.init()
        names = self._filter_services(services)

        def format_line(name, line):
            if timestamps:
                ts = time.strftime("%Y-%m-%dT%H:%M:%S")
                return f"{ts} {name} {line}"
            return line

        if follow:
            # -F follows the path across rotation instead of the old inode.
            log_files = []
            for name in names:
                log_path = self.state.get_log_path(name)
                if log_path.exists():
                    log_files.append(str(log_path))
            if not log_files:
                log_warn("No log files found")
                return
            cmd = ["tail", "-F", "-n", str(tail)] + log_files
            try:
                subprocess.run(cmd)
            except KeyboardInterrupt:
                pass
        else:
            for name in names:
                log_path = self.state.get_log_path(name)
                if log_path.exists():
                    print(f"\033[36m=== {name} ===\033[0m")
                    lines = self._read_log_history(name, tail)
                    for line in lines:
                        print(format_line(name, line))
                    print()
                else:
                    log_warn(f"Service '{name}' has no logs")

    def cmd_restart(self, services=None):
        """Restart services"""
        names = self._filter_services(services)
        for name in names:
            self.svc_mgr.stop(name)
            time.sleep(1)
            self.svc_mgr.start(name, detach=True)

    def cmd_stop(self, services=None):
        """Stop services without removing containers"""
        names = self._filter_services(services)
        for name in reversed(names):
            self.svc_mgr.stop(name)

    def cmd_start(self, services=None, no_deps=False):
        """Start stopped services"""
        self.state.init()
        self.network.generate_hosts_file()
        targets = self._filter_services(services)
        if not no_deps:
            all_needed = set()
            def collect_deps(name):
                all_needed.add(name)
                for dep in self.config.get_depends_on_names(name):
                    collect_deps(dep)
            for s in targets:
                collect_deps(s)
            names = [s for s in self.config.get_startup_order() if s in all_needed]
        else:
            names = targets
        for name in names:
            svc = self.config.services[name]
            # Create container if it does not exist yet
            r = udocker("inspect", svc["container_name"], check=False, capture=True)
            if r.returncode != 0:
                self.svc_mgr.create(name, force=False)
            self.network.inject_hosts_to_container(svc["container_name"])
            self.svc_mgr.start(name, detach=True)

    def cmd_exec(self, service_name, command):
        """Execute a command in a service container"""
        if service_name not in self.config.services:
            log_error(f"Unknown service: '{service_name}'")
            sys.exit(1)

        svc = self.config.services[service_name]
        container_name = svc["container_name"]
        run_args = self.svc_mgr._build_run_args(service_name)

        cmd_parts = [UDOCKER_BIN, "run"] + run_args + [container_name] + command
        log_debug(f"exec: {' '.join(cmd_parts)}")
        r = subprocess.run(
            cmd_parts,
            preexec_fn=self.svc_mgr._preexec_fn(
                service_name, set_group=False
            ),
        )
        return r.returncode

    def cmd_run(self, service_name, command, rm=False):
        """Run a one-off command in a service container"""
        if service_name not in self.config.services:
            log_error(f"Unknown service: '{service_name}'")
            sys.exit(1)

        self.state.init()
        self.network.generate_hosts_file()
        self.volumes.ensure_volumes()

        svc = self.config.services[service_name]
        # Create temporary container
        tmp_name = f"{svc['container_name']}_run_{int(time.time())}"
        image = svc["image"]

        udocker("create", f"--name={tmp_name}", image, check=False)
        udocker("setup", f"--execmode={EXEC_MODE}", tmp_name, check=False)
        self.network.inject_hosts_to_container(tmp_name)

        run_args = self.svc_mgr._build_run_args(service_name)
        cmd_parts = [UDOCKER_BIN, "run"] + run_args

        # Use temporary container name
        cmd_parts.append(tmp_name)
        cmd_parts.extend(command)

        try:
            r = subprocess.run(
                cmd_parts,
                preexec_fn=self.svc_mgr._preexec_fn(
                    service_name, set_group=False
                ),
            )
            return r.returncode
        finally:
            if rm:
                udocker("rm", "-f", tmp_name, check=False)

    def cmd_kill(self, services=None, signal_name="SIGKILL"):
        """Send a signal to running services"""
        names = self._filter_services(services) if services else self.config.get_service_names()
        sig = ServiceManager._signal_name_to_number(signal_name)
        for name in names:
            pid = self.state.get_pid(name)
            if pid:
                log_info(f"Sending {signal_name} to {name} (PID: {pid})")
                try:
                    os.killpg(os.getpgid(pid), sig)
                except (ProcessLookupError, PermissionError):
                    pass
            else:
                log_warn(f"Service '{name}' is not running")

    def cmd_top(self, services=None):
        """Show processes for running services"""
        names = self._filter_services(services) if services else self.config.get_service_names()
        for name in names:
            pid = self.state.get_pid(name)
            if not pid:
                log_warn(f"Service '{name}' is not running")
                continue
            print(f"\033[36m=== {self.config.services[name]['container_name']} (PID {pid}) ===\033[0m")
            try:
                subprocess.run(["ps", "-f", "--ppid", str(pid), "-p", str(pid)])
            except FileNotFoundError:
                log_warn("'ps' command not available")
            print()

    def cmd_images(self):
        """List images used by services"""
        seen = set()
        print(f"{'REPOSITORY':<40} {'TAG':<15}")
        for name in self.config.get_startup_order():
            image = self.config.services[name]["image"]
            if not image or image in seen:
                continue
            seen.add(image)
            if ":" in image:
                repo, tag = image.rsplit(":", 1)
            else:
                repo, tag = image, "latest"
            print(f"{repo:<40} {tag:<15}")

    def cmd_port(self, service_name, private_port=None):
        """Show port mappings for a service"""
        if service_name not in self.config.services:
            log_error(f"Unknown service: '{service_name}'")
            sys.exit(1)
        svc = self.config.services[service_name]
        for p in svc["ports"]:
            if private_port and str(private_port) != p["container"]:
                continue
            print(f"{p['host']}->{p['container']}/{p['protocol']}")

    def cmd_cp(self, source, destination):
        """Copy files between host and containers (host path <-> container:path).

        Supports:
          udocker-compose cp HOST_PATH CONTAINER:PATH
          udocker-compose cp CONTAINER:PATH HOST_PATH
        """
        def split_path(spec):
            if ":" in spec:
                svc_or_container, path = spec.split(":", 1)
                return svc_or_container, path
            return None, spec

        src_service, src_path = split_path(source)
        dst_service, dst_path = split_path(destination)

        if src_service and dst_service:
            log_error("Copying between two containers is not supported")
            sys.exit(1)
        if not src_service and not dst_service:
            log_error("At least one path must be inside a container (use SERVICE:PATH)")
            sys.exit(1)

        if src_service:
            service_name = src_service
            direction = "from"
        else:
            service_name = dst_service
            direction = "to"

        if service_name not in self.config.services:
            log_error(f"Unknown service: '{service_name}'")
            sys.exit(1)

        container_name = self.config.services[service_name]["container_name"]

        # Get container rootfs path via udocker inspect
        r = udocker("inspect", "-p", container_name, capture=True, check=False)
        if r.returncode != 0 or not r.stdout.strip():
            log_error(f"Container '{container_name}' not found")
            sys.exit(1)
        rootfs = Path(r.stdout.strip())

        if direction == "from":
            src = rootfs / src_path.lstrip("/")
            dst = Path(dst_path)
            if not src.exists():
                log_error(f"Source path not found in container: {source}")
                sys.exit(1)
            if src.is_dir():
                shutil.copytree(src, dst / src.name if dst.is_dir() else dst, dirs_exist_ok=True)
            else:
                if dst.is_dir():
                    dst = dst / src.name
                shutil.copy2(src, dst)
            log_info(f"Copied {source} -> {destination}")
        else:
            src = Path(src_path)
            dst = rootfs / dst_path.lstrip("/")
            if not src.exists():
                log_error(f"Source path not found: {source}")
                sys.exit(1)
            dst.parent.mkdir(parents=True, exist_ok=True)
            if src.is_dir():
                shutil.copytree(src, dst, dirs_exist_ok=True)
            else:
                shutil.copy2(src, dst)
            log_info(f"Copied {source} -> {destination}")

    def cmd_rm(self, services=None, stop=False, force=False, volumes=False):
        """Remove stopped service containers."""
        names = self._filter_services(services) if services else self.config.get_service_names()
        for name in names:
            pid = self.state.get_pid(name)
            if pid and not stop and not force:
                log_warn(f"Service '{name}' is running; use --stop or --force to remove")
                continue
            if pid and (stop or force):
                self.svc_mgr.stop(name)
            svc = self.config.services[name]
            container_name = svc["container_name"]
            log_info(f"Removing container: {container_name}")
            rm_args = ["-f", container_name] if force else [container_name]
            udocker("rm", *rm_args, check=False)
            self.volumes.cleanup_tmpfs(name)
            self.state.cleanup_anonymous_volumes(name)
            self.state.remove_service_state(name)
        if volumes:
            log_info("Removing named volumes...")
            for vol_name in self.config.volumes:
                vol_path = self.state.get_volume_path(vol_name)
                if vol_path.exists():
                    shutil.rmtree(vol_path, ignore_errors=True)
                    log_info(f"  Removed: {vol_name}")

    def cmd_create(self, services=None):
        """Create containers without starting them."""
        self.state.init()
        self.network.generate_hosts_file()
        self.volumes.ensure_volumes()
        names = self._filter_services(services)
        for name in names:
            svc = self.config.services[name]
            if svc["build"] and not svc["image"]:
                log_warn(f"Service '{name}' uses build directive without image — skipping")
                continue
            if not self.svc_mgr.create(name, force=False):
                log_error(f"Could not create the container for service '{name}'")
                continue
            self.network.inject_hosts_to_container(svc["container_name"])
            self.state.set_service_state(name, status="created")
            log_info(f"Created container: {svc['container_name']}")

    def cmd_pause(self, services=None):
        """Pause running services by sending SIGSTOP."""
        names = self._filter_services(services) if services else self.config.get_service_names()
        for name in names:
            pid = self.state.get_pid(name)
            if pid:
                log_info(f"Pausing service: {name}")
                try:
                    os.killpg(os.getpgid(pid), signal.SIGSTOP)
                    self.state.set_service_state(name, status="paused")
                except (ProcessLookupError, PermissionError):
                    log_warn(f"Failed to pause {name}")
            else:
                log_warn(f"Service '{name}' is not running")

    def cmd_unpause(self, services=None):
        """Unpause services by sending SIGCONT."""
        names = self._filter_services(services) if services else self.config.get_service_names()
        for name in names:
            pid = self.state.get_pid(name)
            if pid:
                log_info(f"Unpausing service: {name}")
                try:
                    os.killpg(os.getpgid(pid), signal.SIGCONT)
                    self.state.set_service_state(name, status="running")
                except (ProcessLookupError, PermissionError):
                    log_warn(f"Failed to unpause {name}")
            else:
                log_warn(f"Service '{name}' is not running")

    def cmd_events(self, services=None):
        """Stream service state change events (simulated)."""
        self.state.init()
        names = set(self._filter_services(services) if services else self.config.get_service_names())
        last_states = {}
        print(f"{'TIMESTAMP':<25} {'SERVICE':<20} {'EVENT'}")
        try:
            while True:
                for name in names:
                    state = self.state.get_service_state(name)
                    status = state.get("status", "not created")
                    pid = self.state.get_pid(name)
                    if pid:
                        status = "running"
                    key = (name, status)
                    if key != last_states.get(name):
                        ts = time.strftime("%Y-%m-%d %H:%M:%S")
                        print(f"{ts:<25} {name:<20} {status}")
                        last_states[name] = key
                time.sleep(2)
        except KeyboardInterrupt:
            print()

    def cmd_config(self, services_only=False, volumes_only=False):
        """Validate and display configuration"""
        if services_only:
            for name in self.config.get_startup_order():
                print(name)
            return
        if volumes_only:
            for name in self.config.volumes:
                print(name)
            return

        print(f"Project: {self.config.project_name}")
        print(f"Compose file(s): {', '.join(str(f) for f in self.config.filepaths)}")
        print(f"Exec mode: {EXEC_MODE}")
        print()

        order = self.config.get_startup_order()
        print(f"Startup order: {' -> '.join(order)}")
        print()

        print("Services:")
        for name in order:
            svc = self.config.services[name]
            print(f"  {name}:")
            print(f"    image: {svc['image']}")
            print(f"    container: {svc['container_name']}")
            if svc["build"]:
                print(f"    build: {svc['build']} (not supported by udocker)")
            if svc["ports"]:
                ports = ", ".join(f"{p['host']}:{p['container']}" for p in svc["ports"])
                print(f"    ports: {ports}")
            if svc["expose"]:
                print(f"    expose: {', '.join(str(p) for p in svc['expose'])}")
            if svc["volumes"]:
                for v in svc["volumes"]:
                    src = v["host"] or "(anonymous)"
                    print(f"    volume: {src} -> {v['container']}")
            if svc["depends_on"]:
                deps = [f"{d['name']} ({d.get('condition', 'service_started')})" for d in svc["depends_on"]]
                print(f"    depends_on: {', '.join(deps)}")
            if svc["environment"]:
                print(f"    env: {len(svc['environment'])} vars")
            print(f"    restart: {svc['restart']}")
            print()

        print("Networks:")
        if self.config.networks:
            for net in self.config.networks:
                print(f"  {net} -> host network (/etc/hosts name mapping)")
        else:
            print("  default -> host network (/etc/hosts name mapping)")
        print()

        if self.config.volumes:
            print("Named volumes:")
            for vol in self.config.volumes:
                print(f"  {vol} -> {self.state.get_volume_path(vol)}")
            print()


# ---------------------------------------------------------------------------
# CLI Entry Point
# ---------------------------------------------------------------------------

def build_parser():
    parser = argparse.ArgumentParser(
        prog="udocker-compose",
        description="Docker Compose compatible orchestration tool for udocker",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=textwrap.dedent("""\
            Environment variables:
              UDOCKER_COMPOSE_UDOCKER   Path to udocker binary (default: udocker)
              UDOCKER_COMPOSE_EXECMODE  Execution mode (default: P1, options: P1,P2,F1-F4,R1-R3,S1)
              UDOCKER_COMPOSE_DEBUG     Set to 1 for debug output

            Examples:
              udocker-compose up -d                     # Start all services in background
              udocker-compose up redis postgres          # Start specific services only
              udocker-compose up --exit-code-from test   # Run and exit with test service code
              udocker-compose down -v                    # Stop and remove volumes
              udocker-compose logs -f new-api            # Follow logs
              udocker-compose exec new-api sh            # Execute shell in container
              udocker-compose config                     # Show parsed configuration
              udocker-compose kill -s SIGTERM web        # Send signal to service
              udocker-compose port web 80               # Show port mapping

            Limitations:
              - No docker build support (use save/load for images)
              - No network isolation (all services share host network)
              - Port mapping only works in Pn modes
              - Cannot bind ports < 1024
        """),
    )

    parser.add_argument("-f", "--file", action="append", help="Compose file path (can be given multiple times)")
    parser.add_argument("-p", "--project-name", help="Project name")
    parser.add_argument("--project-directory", help="Project working directory")
    parser.add_argument("--env-file", action="append", help="Path to env file (can be given multiple times)")
    parser.add_argument("--profile", action="append", help="Enable profile (can be given multiple times)")
    parser.add_argument("--ansi", choices=["auto", "never", "always"], default="auto",
                        help="Control ANSI output (default: auto)")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")

    sub = parser.add_subparsers(dest="command", help="Subcommands")

    # up
    p_up = sub.add_parser("up", help="Create and start services")
    p_up.add_argument("-d", "--detach", action="store_true", help="Run in background")
    p_up.add_argument("--no-recreate", action="store_true", help="Do not recreate existing containers")
    p_up.add_argument("--no-deps", action="store_true", help="Do not start linked services")
    p_up.add_argument("--remove-orphans", action="store_true", help="Remove containers not defined in compose file")
    p_up.add_argument("--abort-on-container-exit", action="store_true", help="Stop all services if any container exits")
    p_up.add_argument("--exit-code-from", metavar="SERVICE", help="Return the exit code of the selected service")
    p_up.add_argument("services", nargs="*", help="Service names")

    # down
    p_down = sub.add_parser("down", help="Stop and remove services")
    p_down.add_argument("-v", "--volumes", action="store_true", help="Also remove named volumes")
    p_down.add_argument("--rmi", action="store_true", help="Also remove images")
    p_down.add_argument("services", nargs="*", help="Service names")

    # ps
    p_ps = sub.add_parser("ps", help="List service status")
    p_ps.add_argument("-a", "--all", action="store_true", help="Show all services (default behavior)")
    p_ps.add_argument("services", nargs="*")

    # pull
    p_pull = sub.add_parser("pull", help="Pull images")
    p_pull.add_argument("--ignore-pull-failures", action="store_true", help="Ignore failing pulls")
    p_pull.add_argument("services", nargs="*")

    # logs
    p_logs = sub.add_parser("logs", help="View logs")
    p_logs.add_argument("-f", "--follow", action="store_true", help="Follow log output")
    p_logs.add_argument("-n", "--tail", type=int, default=50, help="Number of lines to show")
    p_logs.add_argument("-t", "--timestamps", action="store_true", help="Show timestamps")
    p_logs.add_argument("services", nargs="*")

    # restart
    p_restart = sub.add_parser("restart", help="Restart services")
    p_restart.add_argument("services", nargs="*")

    # stop
    p_stop = sub.add_parser("stop", help="Stop services")
    p_stop.add_argument("services", nargs="*")

    # start
    p_start = sub.add_parser("start", help="Start stopped services")
    p_start.add_argument("--no-deps", action="store_true", help="Do not start linked services")
    p_start.add_argument("services", nargs="*")

    # exec
    p_exec = sub.add_parser("exec", help="Execute command in container")
    p_exec.add_argument("service", help="Service name")
    p_exec.add_argument("exec_command", nargs=argparse.REMAINDER, help="Command to execute")

    # run
    p_run = sub.add_parser("run", help="Run a one-off command")
    p_run.add_argument("--rm", action="store_true", help="Remove container after exit")
    p_run.add_argument("service", help="Service name")
    p_run.add_argument("run_command", nargs=argparse.REMAINDER, help="Command to run")

    # kill
    p_kill = sub.add_parser("kill", help="Send a signal to services")
    p_kill.add_argument("-s", "--signal", default="SIGKILL", help="Signal to send (default: SIGKILL)")
    p_kill.add_argument("services", nargs="*")

    # top
    p_top = sub.add_parser("top", help="Show running processes")
    p_top.add_argument("services", nargs="*")

    # images
    sub.add_parser("images", help="List images used by services")

    # port
    p_port = sub.add_parser("port", help="Show port mappings")
    p_port.add_argument("service", help="Service name")
    p_port.add_argument("private_port", nargs="?", help="Container port to filter")

    # cp
    p_cp = sub.add_parser("cp", help="Copy files between host and container")
    p_cp.add_argument("source", help="Source path (HOST_PATH or SERVICE:PATH)")
    p_cp.add_argument("destination", help="Destination path (HOST_PATH or SERVICE:PATH)")

    # rm
    p_rm = sub.add_parser("rm", help="Remove stopped containers")
    p_rm.add_argument("-s", "--stop", action="store_true", help="Stop containers before removing")
    p_rm.add_argument("-f", "--force", action="store_true", help="Force removal")
    p_rm.add_argument("-v", "--volumes", action="store_true", help="Also remove named volumes")
    p_rm.add_argument("services", nargs="*", help="Service names")

    # create
    p_create = sub.add_parser("create", help="Create containers without starting")
    p_create.add_argument("services", nargs="*", help="Service names")

    # pause
    p_pause = sub.add_parser("pause", help="Pause services")
    p_pause.add_argument("services", nargs="*", help="Service names")

    # unpause
    p_unpause = sub.add_parser("unpause", help="Unpause services")
    p_unpause.add_argument("services", nargs="*", help="Service names")

    # events
    p_events = sub.add_parser("events", help="Stream service state events")
    p_events.add_argument("services", nargs="*", help="Service names")

    # config
    p_config = sub.add_parser("config", help="Show parsed configuration")
    p_config.add_argument("--services", action="store_true", help="List service names only")
    p_config.add_argument("--volumes", action="store_true", help="List volume names only")

    return parser


def main():
    parser = build_parser()
    args = parser.parse_args()

    if not args.command:
        parser.print_help()
        sys.exit(0)

    # Apply --ansi option globally
    global NO_COLOR
    if args.ansi == "never":
        NO_COLOR = True
    elif args.ansi == "always":
        NO_COLOR = False
    else:
        # auto: respect existing NO_COLOR env unless explicitly overridden
        NO_COLOR = os.environ.get("NO_COLOR", "").lower() in ("1", "true", "yes")

    # Signal handling — don't register SIGINT here, let KeyboardInterrupt propagate
    def sigterm_handler(sig, frame):
        print()
        log_info("Received SIGTERM, shutting down...")
        sys.exit(143)
    signal.signal(signal.SIGTERM, sigterm_handler)

    # Aggregate profiles from env + CLI
    profiles = list(args.profile) if args.profile else []
    if os.environ.get("COMPOSE_PROFILES"):
        profiles.extend(p.strip() for p in os.environ["COMPOSE_PROFILES"].split(",") if p.strip())

    try:
        uc = UdockerCompose(compose_files=args.file, project_name=args.project_name,
                            project_directory=args.project_directory,
                            profiles=profiles or None, env_files=args.env_file)
    except FileNotFoundError as e:
        log_error(str(e))
        sys.exit(1)
    except ValueError as e:
        log_error(f"Config error: {e}")
        sys.exit(1)

    cmd = args.command

    if cmd == "up":
        uc.cmd_up(services=args.services or None,
                   detach=args.detach,
                   no_recreate=args.no_recreate,
                   no_deps=args.no_deps,
                   remove_orphans=args.remove_orphans,
                   abort_on_container_exit=args.abort_on_container_exit,
                   exit_code_from=args.exit_code_from)
    elif cmd == "down":
        uc.cmd_down(remove_volumes=args.volumes,
                    services=args.services or None,
                    remove_images=args.rmi)
    elif cmd == "ps":
        uc.cmd_ps(services=args.services or None)
    elif cmd == "pull":
        uc.cmd_pull(services=args.services or None,
                    ignore_failures=args.ignore_pull_failures)
    elif cmd == "logs":
        uc.cmd_logs(services=args.services or None,
                    follow=args.follow, tail=args.tail, timestamps=args.timestamps)
    elif cmd == "restart":
        uc.cmd_restart(services=args.services or None)
    elif cmd == "stop":
        uc.cmd_stop(services=args.services or None)
    elif cmd == "start":
        uc.cmd_start(services=args.services or None, no_deps=args.no_deps)
    elif cmd == "exec":
        code = uc.cmd_exec(args.service, args.exec_command)
        sys.exit(code)
    elif cmd == "run":
        code = uc.cmd_run(args.service, args.run_command, rm=args.rm)
        sys.exit(code)
    elif cmd == "kill":
        uc.cmd_kill(services=args.services or None, signal_name=args.signal)
    elif cmd == "top":
        uc.cmd_top(services=args.services or None)
    elif cmd == "images":
        uc.cmd_images()
    elif cmd == "port":
        uc.cmd_port(args.service, args.private_port)
    elif cmd == "cp":
        uc.cmd_cp(args.source, args.destination)
    elif cmd == "rm":
        uc.cmd_rm(services=args.services or None,
                  stop=args.stop, force=args.force, volumes=args.volumes)
    elif cmd == "create":
        uc.cmd_create(services=args.services or None)
    elif cmd == "pause":
        uc.cmd_pause(services=args.services or None)
    elif cmd == "unpause":
        uc.cmd_unpause(services=args.services or None)
    elif cmd == "events":
        uc.cmd_events(services=args.services or None)
    elif cmd == "config":
        uc.cmd_config(services_only=args.services, volumes_only=args.volumes)
    else:
        parser.print_help()
        sys.exit(1)


if __name__ == "__main__":
    main()
