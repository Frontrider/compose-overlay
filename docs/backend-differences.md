# Backend differences

Docker Compose supports the full compose feature set. The embedded
udocker-compose engine supports only the features listed here.

## Images

- Pre-built images (`image:`); pull or load them with `udocker` before `up`

## Configuration

- `services`, `command`, `entrypoint`
- `environment` (mapping or list), `env_file`, `.env`
- `${VAR}`, `${VAR:-default}`, `$VAR`
- `profiles` enabled through `COMPOSE_PROFILES`
- `include` of additional compose files (path entries)
- `depends_on` ordering and `service_healthy` conditions
- `container_name`, `working_dir`, `user`
- `hostname` as the `HOSTNAME` environment variable
- `stop_signal`, `stop_grace_period`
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
- Bind mounts, with relative paths resolved against the project

## Ports

- `host:container` mappings and ranges in `P*` exec modes
- A single `container` port mapped to the same host port

## Networking

- Host networking for every service
- Service-name, container-name, hostname, `extra_hosts` and `external_links`
  resolution through the generated `/etc/hosts` file

## Commands

- `up`: `-d`, `--no-deps`, `--no-recreate`, `--remove-orphans`,
  `--abort-on-container-exit`, `--exit-code-from`, services
- `down`: `-v`, `--rmi`, services

Everything not listed here does not work with the udocker backend.
Implementation details are in [udocker.md](udocker.md).
