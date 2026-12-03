# Compose Overlay

This is a small python program that manages deployments set up via docker compose.
Compatible with termux's udocker. 
Derived from:
https://github.com/apnn633/udocker-compose
https://github.com/jimkardy/ucompose-for-udocker


This is NOT a full 100% compatibility layer with docker compose, but most likely close enough for small deployments that scale for your phone/tablet. parsing is tested against the real docker compose's output to improve parity as much as possible.

This is a lot of jank and deliberate approximations to provide something that should work.

Was also made with a back and forth with deepseek to accelerate development. 100% of the code is up for a replacement if you can do it better or cleaner.
It's not that I don't care about the quality of this code, but it is also niche enough that getting it working is more important than how it was done.


## What it does

Give it a folder that holds a compose file and it overlays `up`, `down`, `ps`,
`stats` and `usage` on that folder. It is a thin, predictable wrapper around a
compose CLI: resolve the target, then run `... up -d` or `... down` in that
folder, streaming output and the exit code straight through.

With Docker Compose, everything the compose CLI supports works here too:
`include`, profiles, `name:`, healthchecks, build contexts and so on. The
udocker backend supports only the subset listed in
[docs/backend-differences.md](docs/backend-differences.md).

```bash
compose-overlay up                         # bring the current folder up
compose-overlay ~/apps/blog up --build     # path first, then the command
compose-overlay -C ~/apps/blog down -v     # path via -C, remove volumes
compose-overlay up web worker              # only some services
compose-overlay up -- --pull always        # anything after -- goes to compose
compose-overlay up --dry-run               # show the command, run nothing
compose-overlay ps                         # list stack containers as JSON
compose-overlay stats blog-web-1           # CPU and memory for one container
compose-overlay usage                      # whole-machine CPU and memory
```

## Install

Requires Python 3.9+, PyYAML, and either Docker Compose or `udocker`. The
udocker-compose engine is bundled with compose-overlay; no separate
`udocker-compose` command is needed.

```bash
pip install --user .
# or
pipx install .
```

For development:

```bash
pip install -e '.[dev]'
pytest
```

Each test prints the steps it runs.

The integration tests run directly on the current host. `udocker` is a
development dependency, so installing the dev extras is enough; run
`udocker install` once before the tests.

```bash
pip install -e '.[dev]'
udocker install
pytest -m integration
```

CI does the same on the runner. The tests pull whoami, caddy and busybox images
and exercise the supported compose features, including the direct and
caddy-routed whoami scenarios. Opt out with:

```bash
COMPOSE_OVERLAY_INTEGRATION=0 pytest
```

They are also marked `integration`, so `pytest -m "not integration"` skips
them.

## Release

Tagging `X.Y.Z` on `master` (for example `1.2.3`) runs the release workflow,
builds `compose_overlay-<version>-py3-none-any.whl`, smoke-tests it in a fresh
virtual environment, and attaches it to the GitHub release. The tag must be
`X.Y.Z` without a prefix; it overrides the version in `pyproject.toml` and
`src/app_manager/__init__.py` for that build.

Build the wheel locally with:

```bash
python -m build --wheel
```

## Usage

```text
compose-overlay [PATH] <command> [options]
```

### Picking the target

The target may be:

- a folder that contains a compose file (`-C/--path`, or the first argument
  before the command),
- a compose file itself,
- omitted, which means the current folder.

Precedence: `-C/--path`, then a leading path argument, then `COMPOSE_OVERLAY_PATH`,
then the current folder.

```bash
compose-overlay up                        # current folder
compose-overlay /srv/apps/blog up         # folder before the command
compose-overlay -C /srv/apps/blog up      # same, with -C
compose-overlay up -C /srv/apps/blog      # -C also works after the command
compose-overlay /srv/apps/blog/compose.yml down
```

### Compose file lookup

In order: `compose.yaml`, `compose.yml`, `docker-compose.yaml`,
`docker-compose.yml`, followed by a matching `*.override.*` file when present.
Use `-f/--file` to point at a different file; repeat it to merge multiple files.
`COMPOSE_FILE` is also honored. Relative names are resolved against the target
folder, and later files override earlier ones with Compose merge rules.

Compose still loads `.env` from the project folder on its own. Use
`--env-file` to load a different one.

### Commands

#### `up`

Creates and starts the stack, detached (`-d`) unless `--attach` is given.

| option | effect |
| --- | --- |
| `--build` | build images before starting |
| `--force-recreate` | recreate containers even if their config did not change |
| `--remove-orphans` | remove containers for services no longer in the file |
| `--wait` | wait for services to be healthy |
| `--wait-timeout SECONDS` | timeout for `--wait` |
| `--attach` | stay in the foreground and stream logs |
| `SERVICE...` | only start these services |

#### `down`

Stops the stack and removes its containers and networks.

| option | effect |
| --- | --- |
| `-v`, `--volumes` | also remove named volumes |
| `--remove-orphans` | remove containers for services no longer in the file |
| `--rmi TYPE` | remove images (`all` or `local`) |
| `--timeout SECONDS` | shutdown timeout before containers are killed |

#### `ps`

Lists the stack's containers as JSON, like `docker compose ps`. Service names
can be passed as a filter:

```bash
compose-overlay ps
compose-overlay ps web db
```

```json
{
  "project": "blog",
  "containers": [
    {
      "service": "web",
      "container": "blog-web-1",
      "id": "3f4e...",
      "state": "running"
    }
  ]
}
```

When the backend cannot provide a detail, the affected field is `null`.

#### `stats CONTAINER`

Reads CPU and memory for exactly one container, like
`docker stats CONTAINER`. Call it per container after `ps`; it never lists the
stack:

```bash
compose-overlay stats blog-web-1
```

```json
{
  "container": "blog-web-1",
  "cpu": "0.42%",
  "memory": "12.34MiB / 1GiB",
  "memory_percent": "1.21%"
}
```

Fields are `null` when Docker cannot provide them. udocker currently returns
empty fields here.

#### `usage`

Returns CPU and memory for the whole machine. This is a separate fallback and
never includes container details:

```bash
compose-overlay usage
```

```json
{
  "cpu_percent": 12.3,
  "memory_used_bytes": 3720000000,
  "memory_total_bytes": 16000000000,
  "memory_used_percent": 23.2
}
```

The values are read from `/proc`, so no compose file or backend is needed. On
platforms without `/proc`, the fields are `null`.

### Options that work before or after the command

`-C/--path`, `-f/--file`, `--project-name`, `--env-file`, `--data`,
`--caddy`, `--compose-command`, `--dry-run`, `--verbose`.

- `--dry-run` prints the exact compose command instead of running it; useful
  for checking how a path resolves.
- `--verbose` reports the resolved target and prints the command to stderr
  before running it.

Anything after `--` is appended to the compose call verbatim. Services given
to `up` and passthrough arguments are both forwarded.

By default the compose command derives the project name from the compose file
or folder name. `--project-name` overrides it and is validated with compose's
naming rules. The udocker backend ignores a top-level `name:`; details are in
[docs/udocker.md](docs/udocker.md).

### Choosing the compose command

Auto-detection tries, in order:

1. `docker compose`, when the plugin answers `docker compose version`;
2. the standalone `docker-compose`;
3. the embedded udocker-compose engine, when `udocker` is available.

You can force one with `--compose-command`:

```bash
compose-overlay --compose-command docker up
compose-overlay --compose-command docker-compose up
compose-overlay --compose-command udocker up            # embedded udocker-compose
COMPOSE_OVERLAY_COMPOSE=udocker compose-overlay up
```

## udocker

When Docker is not installed but [udocker](https://github.com/indigo-dc/udocker)
is, `compose-overlay` uses its embedded udocker-compose engine. Only `udocker`
itself has to be installed; it is found on `PATH` or through
`UDOCKER_COMPOSE_UDOCKER`.

The engine keeps its runtime state in `.udocker-compose/` inside the project
folder. Implementation details and limits of the udocker backend, including
named-volume, secret/config and tmpfs handling, are in
[docs/udocker.md](docs/udocker.md).

The data folder for those maps comes from `--data`, then `COMPOSE_OVERLAY_DATA`,
then `$XDG_DATA_HOME/compose-overlay` (or `~/.local/share/compose-overlay`).

```bash
compose-overlay --data ~/compose-overlay-data up
COMPOSE_OVERLAY_DATA=~/compose-overlay-data compose-overlay up
```

## Exit codes

- `0`: compose succeeded, or `--dry-run` printed the command.
- otherwise: compose's own exit code; a signal becomes `128 + n`.
- `2`: usage problem, missing folder or compose file, invalid project name, or
  no compose command available.
- `130`: interrupted.

## Caddy

`--caddy FILE` turns compose labels into a Caddyfile at `FILE` on `up`. This is
the udocker polyfill for Docker’s label metadata: Docker-based Caddy proxies can
read labels directly, while udocker has no equivalent runtime metadata, so
compose-overlay materializes the selected labels into a file. The result is a
snapshot taken during `up`, not live label discovery:

```bash
compose-overlay up --caddy /etc/caddy/conf.d/blog.caddy
```

`FILE` may be relative to the current folder; missing parent folders are
created. On a successful `down`, compose-overlay removes the file only if it was
generated by compose-overlay. `--dry-run` parses and reports the result without
writing anything.

Use one generated file per project, for example
`/etc/caddy/conf.d/<project>.caddy`, and load the folder from your main
Caddyfile with `import conf.d/*.caddy`.

Supported labels follow the usual caddy-docker-proxy shape:

```yaml
services:
  app:
    image: app
    ports:
      - "8080:80"
    labels:
      caddy: blog.example.com
      caddy.reverse_proxy: "{{upstreams 80}}"
```

That produces:

```caddyfile
blog.example.com {
	reverse_proxy 127.0.0.1:8080
}
```

- `caddy` or `caddy_<n>` is the site address. Use `caddy_1`, `caddy_2`, ... for
  more sites.
- `caddy.<directive>` or `caddy_<n>.<directive>` adds a directive to that site.
  The directive is written as `<directive> <value>`.
- `{{upstreams}}` uses all published service ports; `{{upstreams 80}}` selects
  the published host port for container port 80. Upstreams are written as
  `127.0.0.1:<port>`. When a port has no explicit host side, the container port
  is used; that matches udocker's host networking, while Docker users should
  publish an explicit `host:container` mapping.
- The last value for the same site and directive wins.
- Directives that need nested blocks, global Caddy options and label value
  interpolation are not supported.

Labels are read from the main compose file and its `include` files. This works
with both backends; udocker services are on the host network, so the generated
loopback upstreams are correct there.

## Supported compose features

With a Docker backend, every feature of the installed compose CLI is supported.

The udocker backend supports only the subset listed in
[docs/backend-differences.md](docs/backend-differences.md); implementation
details are in [docs/udocker.md](docs/udocker.md).

## Layout

```text
src/app_manager/
  cli.py        argument parsing and command dispatch
  project.py    target folder / compose file / include resolution
  compose_model.py  shared YAML loading, interpolation and merging
  locking.py    process-level project lock
  data.py       --data / COMPOSE_OVERLAY_DATA / XDG data folder
  volumes.py    udocker named-volume mapping and links
  secret_files.py  udocker secret/config file mapping and links
  caddy.py      compose caddy labels to Caddyfile
  stats.py      CPU/memory details for the stack
  udocker_compose.py  embedded udocker compose engine
  backend.py    backend-agnostic pieces: types, argv, runner
  backends/
    __init__.py backend selection (auto, names, custom command prefix)
    docker.py   docker compose plugin + standalone docker-compose
    udocker.py  udocker-compose
docs/
  backend-differences.md  udocker-compose supported feature set
  udocker.md              udocker backend implementation details
tests/
```
