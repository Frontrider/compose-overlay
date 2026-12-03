# Backend differences

Docker Compose supports the full compose feature set. The embedded
udocker-compose engine supports only the features listed here.

## Images

- Pre-built images (`image:`), pulled automatically when missing during `up`
- Build images elsewhere and import them with `udocker load`

## Configuration

- `services`, `command`, `entrypoint`
- `environment` (mapping or list), `env_file`, `.env`
- `${VAR}`, `${VAR:-default}`, `${VAR-default}`, `${VAR:?err}`,
  `${VAR?err}`, `${VAR:+alt}`, `${VAR+alt}`, `$VAR`, `$$`
- `profiles` enabled through `COMPOSE_PROFILES`
- `include` of additional compose files (path entries)
- multiple `-f`/`COMPOSE_FILE` inputs and `compose.override.*` discovery
- `extends`, including same-file and cross-file references
- `!reset` / `!override` merge tags
- `depends_on` ordering, `service_healthy` and
  `service_completed_successfully` conditions
- `container_name`, `working_dir`, `user`
- `hostname` as the `HOSTNAME` environment variable
- `stop_signal`, `stop_grace_period`
- `ulimits` (best effort; limits that require raising host hard limits may fail)
- `logging.options` rotation with `max-size`/`max-file` for file-backed logs
- `extra_hosts`
- `external_links` aliases
- `secrets` with `file` or `environment` sources
- `configs` with `file` sources
- `restart` policies while the `up -d` daemon is running
- Health checks (`CMD` and `CMD-SHELL`)

## Volumes

- Named volumes, including compose-overlay-managed local volumes
- Local-driver bind volumes
- Local-driver tmpfs volumes (approximate)
- Service-level `tmpfs:` mounts (approximate, with a system temp directory)
- Anonymous service volumes (managed local directories)
- Volume copy-up into empty named and anonymous volumes
- Bind mounts, with relative paths resolved against the project

## Ports

- `host:container` mappings and ranges in `P*` exec modes
- A single `container` port mapped to the same host port

## Networking

- Host networking for every service
- Service-name, container-name, hostname, `extra_hosts` and `external_links`
  address aliases through the generated `/etc/hosts` file (no port aliasing or
  full DNS service discovery)
- `dns`, `dns_search` and `dns_opt` through a generated `/etc/resolv.conf`

## Commands

- `up`: `-d`, `--no-deps`, `--no-recreate`, `--remove-orphans`,
  `--abort-on-container-exit`, `--exit-code-from`, services
- `down`: `-v`, `--rmi`, services

Everything not listed here does not work with the udocker backend.
Implementation details are in [udocker.md](udocker.md).
