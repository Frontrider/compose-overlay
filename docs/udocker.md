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
- A local-driver volume with `driver_opts.type: tmpfs` maps to
  `<system temp>/compose-overlay/<project>/<volume>`. This is a bind-mount
  approximation: `size` and other mount options are not enforced.
  - A successful `down` deletes the temp directory and unlinks the volume.
  - A full `up` clears the directory before containers start, unless
    `--no-recreate` or a service subset is used.
  - If the directory cannot be deleted, the link is removed and the directory
    is moved aside or the map is switched to a fresh path; the old directory
    is left under the temp folder for the OS.
  - A custom mapping outside the temp folder is unlinked but never deleted;
    cleanup reports a warning.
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
- Read-only mounts, volume copy-up, anonymous volumes and non-local volume
  drivers are not supported.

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
- `extends` is still not supported.

## Networking

All services run on the host network. udocker-compose writes one hosts file
mapping every service name, container name and configured hostname to
`127.0.0.1`. `external_links` aliases and `extra_hosts` entries are added to
the same shared file, and containers mount it at `/etc/hosts`. Container
service-name resolution therefore works, but there is no network isolation,
per-network aliasing, IPAM, `internal`/`external` networks or resolver
configuration. `network_mode`, `dns`, `dns_search` and `links` have no network
layer to configure.

## Ports

In `P*` exec modes, `host:container` mappings are passed to
`udocker run --publish`, and port ranges are expanded. A single port
(`"3000"`) maps host 3000 to container 3000, whereas Docker chooses a random
host port. Services share the host network, so they are reachable directly at
their bound ports; no NAT rules are added. `host_ip` is ignored, UDP mappings
are passed as TCP, mappings are not applied outside `P*` modes, and ports below
1024 need root.

## State and daemon lifecycle

State lives in `<project>/.udocker-compose/` (`state.json`, pid files, logs,
hosts file). `up -d` forks a background process and writes `compose.pid`; that
process supervises restarts. `down` stops it. A SIGTERM to that process runs
the shutdown path and removes the containers. Docker state is held by the
daemon.

## Startup

Services are topologically sorted by `depends_on` and started sequentially with
a one-second pause. Docker Compose starts independent services in parallel.
`depends_on` conditions are checked, but unhealthy dependencies do not stop
startup.

## Health checks

Checks run inline during `up` with `start_period`, `interval`, `timeout` and
`retries`; results are logged. They do not gate the command or appear in `ps`.
A check is executed as a separate `udocker run <container> sh -c <test>`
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

udocker-compose supports `${VAR}`, `${VAR:-default}` and `$VAR`, loading
`.env` from the project folder; the process environment wins. `${VAR-default}`,
`${VAR:?err}`, `${VAR:+alt}`, nested defaults and `$$` escaping are not
supported.

## Logs and exec

`logs` reads per-service files under `.udocker-compose/logs/` and uses `tail`;
`--tail` defaults to 50. `exec` runs a new `udocker run` process with the
service's run arguments rather than entering the existing process namespace.

## CLI flags

udocker-compose rejects `up --build`, `up --force-recreate`, `up --wait`,
`up --wait-timeout`, `down --remove-orphans`, `down --timeout` and takes
`down --rmi` as a bare switch rather than `--rmi TYPE`. Global options after
the subcommand are rejected by argparse.

## Unsupported features

Builds and automatic image pulling, network isolation and per-network DNS
features, privileged containers and security/resource controls, volume drivers
other than local directories, volume copy-up, read-only mounts, anonymous
volumes, labels, platform selection, `extends`, YAML override tags, `env_file`
long syntax, `deploy`/`scale`, `tty`/`stdin_open`, actual hostname overrides
and Docker Compose's full multi-file merge semantics are not supported.
