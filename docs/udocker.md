# udocker backend

Implementation details for `compose-overlay`'s udocker backend. The supported
feature list is in [backend-differences.md](backend-differences.md).

The udocker-compose engine is embedded in compose-overlay, so only `udocker` itself
is external. `compose-overlay` only runs `up` and `down`; the command and flag notes
below describe engine behavior that affects those two commands or that
compose-overlay would hit when forwarding arguments.

## Data folder

The data folder comes from `--data`, then `COMPOSE_OVERLAY_DATA`, then
`$XDG_DATA_HOME/compose-overlay` (or `~/.local/share/compose-overlay`). It stores the
udocker volume, secret and config maps:

```text
<data>/
  volumes.json
  volumes/
    <project>/
      <volume>/
  secrets.json
  secrets/
    <project>/
      <key>
  configs.json
  configs/
    <project>/
      <key>
```

## Images

Before creating a service container, `up` checks whether its image exists
locally with `udocker inspect`. If it is missing, `up` runs `udocker pull` and
then continues. Images already present are not re-pulled. Services using
`build:` are not pulled automatically; build those images elsewhere and import
them with `udocker load`. The Compose `pull_policy` field is ignored; the
behavior is always pull when missing.

## Named volumes

`udocker-compose` keeps named volumes under
`<project>/.udocker-compose/volumes`. For the udocker backend, `compose-overlay`
makes that directory a symlink to `<data>/volumes/<project>`.

`volumes.json` maps the effective volume name (`<project>_<volume>`, or a
top-level `name:`) to a directory. Each non-external volume gets a path in this
order:

1. an existing entry in `volumes.json`,
2. a local-driver bind path from `driver_opts`,
3. a temp directory for `driver_opts.type: tmpfs`, otherwise
   `<data>/volumes/<project>/<volume>`.

Missing entries are added automatically:

```json
{
  "version": 1,
  "volumes": {
    "blog_db_data": "/home/me/.local/share/compose-overlay/volumes/blog/db_data"
  }
}
```

- Existing entries are never overwritten. Editing a path moves local volume
  data on the next `up` when the old and new paths do not both contain data.
  Relative paths are resolved against the data folder.
- A local volume can point at a host directory with Compose's local-driver
  bind form:

  ```yaml
  volumes:
    data:
      driver: local
      driver_opts:
        type: none
        o: bind
        device: /srv/data
  ```

  Relative `device` paths resolve against the project folder. `ro` is not
  enforced by udocker.
- A local-driver **named volume** with `driver_opts.type: tmpfs` maps to
  `<system temp>/compose-overlay/<project>/<volume>`. This is a bind-mount
  approximation: `size` and other mount options are not enforced. It is not the
  same as the service-level `tmpfs:` key.
  - A successful `down` deletes the temp directory and unlinks the volume.
  - A full `up` clears the directory before containers start, unless
    `--no-recreate` or a service subset is used.
  - If the directory cannot be deleted, the link is removed and the directory
    is moved aside or the map is switched to a fresh path; the old directory
    is left under the temp folder for the OS.
  - A custom mapping outside the temp folder is unlinked but never deleted;
    cleanup reports a warning.
- Service-level `tmpfs:` entries are emulated with disk-backed directories under
  `<system temp>/compose-overlay/<project>/.tmpfs/<service>/...`. `size` and
  other mount options are logged but not enforced. The directory is cleared on
  start and removed when the service is removed or `down` runs.
- Service volumes with no source (`- /data`) are anonymous volumes. They map to
  `<project>/.udocker-compose/anonymous/<service>/<path-hash>` and persist across
  stop, start and restart. They are removed when the service container is
  removed or `down` runs.
- Empty named and anonymous volumes are populated from the container image
  target before the service starts. Non-empty volumes are left untouched.
  Bind mounts are not copied.
- `external: true` volumes are not created or added to the file automatically.
  Add an entry keyed by the external name (`name:`, legacy `external.name`, or
  the volume key) pointing at an existing directory, for example
  `"shared": "/srv/data/shared"`. External paths must be outside
  `<data>/volumes` so that `down -v` cannot remove them. Editing an external
  path only retargets the link; compose-overlay does not move external data.
- Existing `.udocker-compose/volumes` directories are migrated into the data
  folder on the first `up`; conflicting non-empty directories stop the run.
- `down -v` removes default volume directories through udocker; directories
  reached through custom mappings, external volumes and tmpfs temp directories
  are preserved or cleaned separately.
- The compose file is never rewritten and no second compose file is generated.
- `--dry-run` only computes and reports the plan; it creates no directories,
  symlinks or mapping files.
- Read-only mounts and non-local volume drivers are not supported. udocker's
  `-v` has no `:ro` mode, and PRoot's fake root bypasses permission bits, so
  `chmod` is not a reliable substitute. compose-overlay warns and mounts
  read-only requests read-write.

## Secrets and configs

File-based secrets/configs use `secrets.json` and `configs.json` in the data
folder. They map the effective name (`<project>_<key>`, or a top-level
`name:`) to a file, with defaults under
`<data>/secrets|configs/<project>/<key>`.

- An existing `file:` source is registered in place; compose-overlay does not move
  it.
- If a source inside the project is missing, compose-overlay uses the
  mapped/default file and creates a symlink at the path udocker-compose reads
  (`file:` or `<project>/secrets|configs/<key>`). A missing source outside the
  project is an error.
- `external: true` and definitions without `file:` use the same fallback and
  managed file. Create the file under `<data>/secrets|configs/<project>/<key>`
  or add a map entry; otherwise `up` fails with the path to create.
- An explicit service `mode` is applied when the file is inside the project or
  data folder; data-managed files default to `0444`. `uid`/`gid` are not
  applied.
- Environment-based secrets stay native; udocker sets the environment variable.
- No compose file is rewritten or generated.
- `down` does not remove secret/config files.

## Include

`udocker-compose` has no native `include:`, so compose-overlay expands basic
top-level `include:` entries into extra `-f` files. udocker-compose merges
those files into one configuration, with included files before the main file so
the main file wins on conflicts.

- An entry may be a path string or a mapping with `path` (a string or a list).
- compose-overlay merges the same files when preparing volume and secret/config
  maps, so declarations in included files are handled too.
- Paths are relative to the file that declares them. A directory is resolved
  to the compose file inside it. Paths are literal; `${VAR}` interpolation is
  not applied.
- Nested includes work; cycles are rejected.
- Only `path` is supported. An entry with `project_directory`, `env_file` or
  any other option is rejected rather than silently ignored.
- Relative bind paths and `env_file` values inside included files resolve
  against the main project directory, not the included file's directory.

## Extends

`extends` supports the shorthand same-file form and the full form:

```yaml
services:
  app:
    extends:
      file: common.yaml
      service: base
```

- References are resolved recursively; cycles are rejected with the chain.
- A missing service or file is an error.
- Mappings merge by key, sequences are appended (with deduplication where Compose
  specifies it), and child scalars win. Volumes and devices are merged by
  container target.
- Relative `env_file`, bind-volume, build-context, additional-context,
  `label_file` and watch paths from an extended file are rebased so they still
  point at the original files.
- `!reset` and `!override` are honored while merging extended services.
- Top-level volumes, networks, secrets and configs referenced by an extended
  service are not imported automatically; declare them in the project.
- `file` is resolved relative to the compose file that declares `extends`.

## Multiple compose files

Multiple compose files may be passed by repeating `-f/--file`, by setting
`COMPOSE_FILE` with the platform path separator, or through automatic
`compose.override.yaml` discovery. Files are merged left to right using
Compose's merge rules:

- scalars replace
- mappings merge by key
- sequences append, with deduplication where Compose requires it
- ports, volumes, secrets and configs use their structured unique keys
- `environment`, `labels`, `depends_on` and networks merge by name
- `!reset` and `!override` tags are honored
- relative paths resolve against the base project directory

Includes are expanded before each compose file in the same order, and `extends`
is resolved per file before merging.

## Env files

Service-level `env_file` supports the short string form, the list form, and the
long syntax with `path`, `required` and `format`. Relative paths resolve from
the project directory. Files are processed top to bottom; later files override
earlier ones, and a bare `VAR` line unsets a previously loaded value.
`environment` overrides `env_file`. A bare or null environment entry resolves
from the process environment; if it cannot be resolved, the value is removed.

`format: docker` (the default) handles comments, `=` and `:` delimiters,
single/double quotes, escapes, inline comments, and interpolation for unquoted
and double-quoted values. `format: raw` keeps values as written, including
quotes and `$` signs. A missing file is an error unless `required: false` is
set.

## Networking

All services run on the host network. udocker-compose writes one hosts file
mapping every service name, container name and configured hostname to
`127.0.0.1`. `external_links` aliases and `extra_hosts` entries are added to
the same shared file, and containers mount it at `/etc/hosts`. Container
service-name resolution therefore works for ordinary `getaddrinfo` lookups.
Aliases resolve only to `127.0.0.1`; there is no port aliasing. When a service's
published host port differs from its container port, other services must use the
host port. Service `dns`, `dns_search` and `dns_opt` generate a per-service
`/etc/resolv.conf`; unspecified values fall back to the host resolver. Full DNS
service discovery is not provided. There is no network isolation, per-network
aliasing, IPAM or `internal`/`external` network configuration. `network_mode`
and `links` have no network layer to configure.

## Ports

In `P*` exec modes, `host:container` mappings are passed to
`udocker run --publish`, and port ranges are expanded. A single port
(`"3000"`) maps host 3000 to container 3000, whereas Docker chooses a random
host port. Services share the host network, so they are reachable directly at
their bound ports; no NAT rules are added. `host_ip` is ignored, UDP mappings
are passed as TCP, mappings are not applied outside `P*` modes, and ports below
1024 need root.

## Process limits

Service `ulimits` are applied to the udocker child process before exec and are
inherited by PRoot and the container process. Lowering limits, or setting hard
limits within the host's allowed range, works. Attempts to raise limits beyond
the host hard limit are logged and left unapplied.

## Log rotation

Service `logging.options.max-size` and `max-file` are honored for file-backed
logs. `driver: json-file` and `driver: local` use the normal text log files;
other drivers log a warning and keep text logging without rotation. `max-file`
includes the current file, so `max-file: 2` keeps `service.log` and
`service.log.1`. Rotation applies to detached services, where output is routed
through an internal log pump.

## State and daemon lifecycle

State lives in `<project>/.udocker-compose/` (`state.json`, pid files, logs,
hosts file). `up -d` forks a background process and writes `compose.pid`; that
process supervises restarts. `down` stops it. A SIGTERM to that process runs
the shutdown path and removes the containers. Docker state is held by the
daemon.

## Concurrent commands

`compose-overlay` serializes `up` and `down` per project with an advisory lock
file under `<system temp>/compose-overlay-<uid>/locks/`. A second process waits
for the first to finish and prints a waiting notice. The lock covers Caddy,
volume and secret preparation as well as the compose command itself, and is
released when the process exits. `ps`, `stats` and `usage` do not take the lock.
The `up -d` daemon does not keep it after forking, so later `up`/`down` calls
are not blocked by the running daemon.

## Startup

Services are topologically sorted by `depends_on` and started sequentially with
a one-second pause. Docker Compose starts independent services in parallel.
An unhealthy `service_healthy` dependency stops the startup sequence: the
dependent service is not started and `up` exits nonzero. A
`service_completed_successfully` dependency is waited for until it exits; a
nonzero exit aborts startup before the dependent service is started.
`up --no-deps` skips dependency conditions.

## Health checks

Checks run inline during `up` with `start_period`, `interval`, `timeout` and
`retries`; results are logged. An unhealthy `service_healthy` dependency stops
startup. Health checks do not provide an `up --wait` gate and do not appear in
`ps`. A check is executed as a separate `udocker run <container> sh -c <test>`
process, so images without `/bin/sh` cannot be checked.

## Naming

The project name comes from `-p/--project-name` or the project folder name.
A top-level `name:` is ignored. Containers are named `<project>_<service>`
unless `container_name` is set; Docker Compose v2 uses
`<project>-<service>-<index>`. `hostname:` is not applied; udocker sets
`HOSTNAME` as an environment variable instead.

## Profiles

Service-level `profiles`, repeated `--profile`, and `COMPOSE_PROFILES` are
supported.

## Interpolation and env files

udocker-compose supports `${VAR}`, `${VAR:-default}`, `${VAR-default}`,
`${VAR:?err}`, `${VAR?err}`, `${VAR:+alt}`, `${VAR+alt}`, `$VAR`, and `$$`.
Defaults and alternates may contain nested expressions. `.env` is loaded from
the project folder and the process environment wins. The planning code and the
embedded engine use the same YAML loading, interpolation, environment resolution
and document merge implementation, so volume, secret and Caddy planning see the
same compose document as the engine.

## Logs and exec

`logs` reads per-service files under `.udocker-compose/logs/`, including
rotated backups, and `--tail` defaults to 50. Following uses `tail -F`, so it
keeps reading after a rotation. `exec` runs a new `udocker run` process with the
service's run arguments rather than entering the existing process namespace.

## CLI flags

udocker-compose rejects `up --build`, `up --force-recreate`, `up --wait`,
`up --wait-timeout`, `down --remove-orphans`, `down --timeout` and takes
`down --rmi` as a bare switch rather than `--rmi TYPE`. Global options after
the subcommand are rejected by argparse.

## Difficult to support/not worth it until there is a need for it.

- Volume drivers other than local directories. This requires external tool integration, and also expects clustering. At that point regular docker is more viable.

## Impossible to support with unrooted termux

- `deploy`/`scale` for replication, mostly important for swarm which udocker won't support, and it also does not match the intended scale.
- Local image building; build images elsewhere and import them with
  `udocker load`.
- Actual hostname overrides in the default udocker/PRoot path. Containers share
  the host UTS namespace, so `hostname:` cannot be applied without namespace
  privileges. Only the `HOSTNAME` environment variable is set for applications
  that read it.
- Privileged containers, because udocker runs rootless and PRoot cannot grant
  host privileges.
- Labels, because udocker has no container metadata or label layer.
- Security and resource controls that need kernel or namespace privileges
  (`cap_add`, `cap_drop`, `shm_size`, `init`, `read_only`). If we have those
  privileges docker can be used instead of udocker.
- Docker logging drivers other than `json-file`/`local`-style text files.
- Network isolation, per-network aliasing, IPAM and
  internal/external networks. Udocker binds everything to localhost.
- Read-only mounts; udocker bind mounts are always writable.

## Not worth supporting

- `tty`/`stdin_open`. Not worth it at the current scale.
- Per-service platform selection and alternative runtimes. Everything will be ARM anyway.
