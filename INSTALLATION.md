# Install the DIET topology release

This walkthrough starts **a new local NetBox lab** at <http://127.0.0.1:18814/>.
It uses the [published source release](https://github.com/afewell-hh/hh-netbox-plugin/releases/tag/release-2026-12-24-diet-topology.2)
and NetBox Docker at `7d6f00662c90c9294911182935d41a6e66f8896b` with
`netboxcommunity/netbox:v4.4-3.4.2` (tested with NetBox 4.4.10).
For an existing installation, read [Upgrades](#upgrades) first. Do not run this
fresh-lab recipe in a shared deployment.

## 1. Get both repositories

Use Linux with Bash, Git, OpenSSL, Docker Engine and Docker Compose v2 with
`--wait` support. Allow access to GitHub, Docker Hub and PyPI. You need a free
local port 18814 and a browser on the Docker host. No Kubernetes credentials
or hhfab binary are required to try DIET. Use a clean shell without existing
Compose or NetBox environment overrides. Run each block in order in the same
shell, starting in a writable parent directory with no existing `diet-lab`
directory. Stop if any command fails.

```bash
docker compose version
mkdir diet-lab
cd diet-lab
git clone --depth 1 --branch release-2026-12-24-diet-topology.2 \
  https://github.com/afewell-hh/hh-netbox-plugin.git
git -C hh-netbox-plugin rev-parse HEAD
git clone https://github.com/netbox-community/netbox-docker.git
cd netbox-docker
git checkout --detach 7d6f00662c90c9294911182935d41a6e66f8896b
```

Compare the plugin SHA with the commit linked from the release page.
Use the tag ending in `.2`. The original December 24 release left switch
profile names blank. The `.1` release repaired the names but missed 48
grouped ports each on Dell S5248F-ON and Edgecore DCS203.
Detached HEAD is expected. The earlier `v0.2.0` tag points elsewhere, even
though the plugin reports version 0.2.0. Keep the complete checkout. PyPI,
wheel and sdist installations are outside this guide.

## 2. Build the shared web and worker image

Stay in `diet-lab/netbox-docker`. The pinned checkout defaults to a different
image version. This command explicitly selects the tested base and adds the
[plugin dependencies](setup.py) to its NetBox virtual environment. It sends
only the Dockerfile to the builder.

```bash
docker build -t diet-netbox:2026-12-24 - <<'DOCKERFILE'
FROM netboxcommunity/netbox:v4.4-3.4.2
RUN /usr/local/bin/uv pip install --python /opt/netbox/venv/bin/python --no-cache \
    'kubernetes>=24.0.0' 'pyyaml>=6.0' 'jsonschema>=4.0.0'
DOCKERFILE
```

## 3. Configure the lab once

These commands are for the two **fresh clones** above. They create a private
Compose project and random local credentials. Save `.env` securely, keep it out
of Git and avoid sharing expanded Compose output or logs containing secrets.
Do not rerun this block on an initialized lab. Changing the database password
in a file does not rotate it in an existing volume.

```bash
test ! -e .env && test ! -e docker-compose.override.yml || exit 1
printf '\n/.env\n' >> .git/info/exclude
(
  umask 077
  cat > .env <<ENV
COMPOSE_PROJECT_NAME=dietlab$(openssl rand -hex 6)
DIET_SECRET=$(openssl rand -hex 40)
DIET_PEPPER=$(openssl rand -hex 32)
DIET_DB=$(openssl rand -hex 24)
DIET_TASKS=$(openssl rand -hex 24)
DIET_CACHE=$(openssl rand -hex 24)
ENV
)
cat >> configuration/plugins.py <<'PY'
PLUGINS = ["netbox_hedgehog"]
DATA_UPLOAD_MAX_MEMORY_SIZE = 10 * 1024 * 1024
PY
cat > docker-compose.override.yml <<'YAML'
x-diet: &diet
  image: diet-netbox:2026-12-24
  pull_policy: never
  environment:
    SECRET_KEY: ${DIET_SECRET:?missing .env}
    API_TOKEN_PEPPER_1: ${DIET_PEPPER:?missing .env}
    DB_PASSWORD: ${DIET_DB:?missing .env}
    REDIS_PASSWORD: ${DIET_TASKS:?missing .env}
    REDIS_CACHE_PASSWORD: ${DIET_CACHE:?missing .env}
    SKIP_SUPERUSER: "true"
    ALLOWED_HOSTS: "localhost 127.0.0.1"
    CORS_ORIGIN_ALLOW_ALL: "false"
  volumes:
    - ../hh-netbox-plugin/netbox_hedgehog:/opt/netbox/netbox/netbox_hedgehog:ro
services:
  netbox:
    <<: *diet
    ports:
      - "127.0.0.1:18814:8080"
  netbox-worker:
    <<: *diet
  postgres:
    environment:
      POSTGRES_PASSWORD: ${DIET_DB:?missing .env}
  redis:
    environment:
      REDIS_PASSWORD: ${DIET_TASKS:?missing .env}
  redis-cache:
    environment:
      REDIS_PASSWORD: ${DIET_CACHE:?missing .env}
YAML
docker compose config --quiet
docker compose config --images
```

Check that both NetBox services use `diet-netbox:2026-12-24`. The read-only
mount is the inner **netbox_hedgehog** directory, including bundled profiles,
cases, templates and assets. Mounting the repository root there breaks imports.
The upload limit is a NetBox host setting. See the
[interchange prerequisite](README.md#paste-only-interchange-prerequisite).

Docker normally assigns a free network automatically. **Only if your host has
exhausted Docker's default address pools**, choose an unused subnet that does
not overlap any local, VPN or container route. For example, if 10.253.84.0/24
is free, append this once before starting the services.

```bash
cat >> docker-compose.override.yml <<'YAML'
networks:
  default:
    ipam:
      config:
        - subnet: 10.253.84.0/24
YAML
docker compose config --quiet
```

## 4. Start and verify NetBox

Start the database and queues, then the web service. The entrypoint runs
migrations and the plugin loads its reference catalog. First boot can take
several minutes. Wait for success before starting the worker. Do not run a
second migration process during startup. Docker may temporarily report
`unhealthy` while migrations are still progressing. The loop waits up to ten
minutes for a positive health check and only then starts the worker.

```bash
docker compose up -d --wait --wait-timeout 180 postgres redis redis-cache
docker compose up -d netbox
(
  set -e
  web=$(docker compose ps -q netbox)
  for attempt in {1..120}; do
    state=$(docker inspect -f '{{.State.Status}} {{.State.Health.Status}}' "$web")
    case "$state" in
      'running healthy') exit 0 ;;
      running*) sleep 5 ;;
      *) echo "$state" >&2; exit 1 ;;
    esac
  done
  echo "Web startup timed out. Check the NetBox logs." >&2
  exit 1
) && docker compose up -d --no-deps --wait --wait-timeout 180 netbox-worker
```

Continue only after the worker is healthy.

```bash
docker compose ps
docker compose exec -T netbox python manage.py showmigrations netbox_hedgehog
docker compose exec -T netbox python manage.py migrate --check
docker compose exec -T netbox python manage.py check
for service in netbox netbox-worker; do
  docker compose exec -T "$service" python -c \
    'import kubernetes, yaml, jsonschema, netbox_hedgehog as h; print(h.__file__, h.config.version)'
done
```

Expect five healthy services, all plugin migrations marked `[X]`, a successful
migration check, and no system check errors. Both imports should report
`/opt/netbox/netbox/netbox_hedgehog/__init__.py` and `0.2.0`. The
`post_migrate` hook runs `load_diet_reference_data` automatically. Look for
`Successfully loaded DIET reference data` and `Initialisation is done` in
`docker compose logs netbox`. If startup fails, inspect the first error with
`docker compose logs --tail 150 netbox netbox-worker`. Resolve configuration,
image or mount differences before proceeding. Never use a reset or purge to
work around a failed migration.

On a fresh database, look for `Switch profiles imported: 20` in the web
logs. These are 18 hardware profiles and two virtual profiles. The static
management switch is separate. Bootstrap records the profile names needed
for wiring export automatically. In **Devices → Device Types**, check
the interface templates for Dell S5248F-ON (56) and Edgecore DCS203 (58).
On both, E1/1 through E1/48 should be 25G SFP28. Use the Quick Start download to verify
the actual switch profile and ports. A repeat import can report zero new
device types when the catalog already exists.

## 5. Sign in and run your first design

Create a **local lab administrator** interactively. Choose your own username,
email and unique password. Automatic superuser creation is disabled.

```bash
docker compose exec netbox python manage.py createsuperuser
```

Open <http://127.0.0.1:18814/login/> on the Docker host, sign in and open
[Topology Plans](http://127.0.0.1:18814/plugins/hedgehog/topology-plans/).
A fresh list should be empty. Follow the [DIET Quick Start](docs/DIET_QUICK_START.md)
to calculate, generate and update one small plan. Verify the completed job,
actual cable endpoints, downloaded wiring and BOM. A working login by itself
does not exercise the worker. Native validation is optional and requires
separately supplied target Fabric configuration.

## 6. Stop or resume

From this same `diet-lab/netbox-docker` directory, wait for outstanding jobs
to finish. Stop the project without deleting volumes.

```bash
docker compose stop
```

To resume, keep the two checkouts and original `.env`. Repeat the startup
and verification commands in step 4. Sign in with the existing account.

## Upgrades

Back up the database, media, configuration and secrets. Rehearse against an
isolated copy before changing a shared installation. Review migrations and
release notes and prepare database recovery. Reference bootstrap can update
repository-owned catalog records. An older source checkout alone cannot reverse
database changes.

Preserve existing plugin lists, credentials, volumes, host settings and
configuration. Merge `netbox_hedgehog` into `PLUGINS` and retain an upload limit
at least as large as the configured interchange limit. Coordinate the web and
worker upgrade to use the **same** image, dependencies, configuration and
source revision. Drain jobs first, allow web initialization to finish and
verify migrations before starting the updated worker. Recheck your known plan
and exports. The local HTTP example does not cover production TLS, backups or
access policy. Use scoped [NetBox permissions](docs/DIET_QUICK_START.md#permissions-summary)
for regular users.

### Upgrade from the original topology release or .1

Both earlier releases need the same one-time catalog refresh. A restart
can skip the migration hook on an up-to-date database. With jobs drained
and the worker stopped, switch both services to the corrected source,
start the web service and verify its health. From the Compose directory,
re-import the bundled profiles once with the updated web container.

The flag below also enables the 10G and 25G single-lane options required
for Edgecore DCS203 calculation when its existing list exactly matches
the old imported defaults. A deliberate restriction identical to those
defaults is indistinguishable. Omit the flag if you want to retain that
restriction. Other nonempty lists and custom profile names are preserved.

```bash
docker compose exec -T netbox python manage.py import_fabric_profiles \
  --source-dir /opt/netbox/netbox/netbox_hedgehog/fabric_profiles --repair-group-speeds --verbosity 2
```

Check for 20 processed profiles and no import errors before starting the
updated worker. This runs the ordinary offline profile import, which can
also normalize model names and add missing templates and breakouts. It
fills missing profile names and preserves populated names, including a
previously configured DS5000. For custom profiles outside this catalog,
repeat the import from their original trusted source. Reopen the plan and
retry **Export YAML**. No regeneration is needed solely for a missing name.

On a standard `.1` catalog the refresh adds 96 interface templates. Check
the two device types as described above. Existing device interfaces are
separate from templates. Review existing inventory and any custom changes
before planning updates. Do not replace deployed devices as an upgrade step.
