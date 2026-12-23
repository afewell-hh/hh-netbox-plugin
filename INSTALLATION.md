# Hedgehog NetBox Plugin Installation

## Installation route and baseline

This guide describes the source-checkout route exercised by the repository's
[fresh-install workflow](.github/workflows/ci-diet-tests.yml) and
[browser workflow](.github/workflows/browser-ux-tests.yml). The baseline is
`netbox-community/netbox-docker` commit
`7d6f00662c90c9294911182935d41a6e66f8896b`, with image
`netboxcommunity/netbox:v4.4-3.4.2`. This identifies the tested environment, not a
compatibility promise for all NetBox 4.x versions.

Select and record the plugin repository commit you intend to install. Retain the
complete checkout for its management scripts and documentation. Package-manager
installation is a separate route: source-checkout tests do not establish the
contents or compatibility of a PyPI package, wheel or sdist.

## Prepare the deployment

Use a new, isolated NetBox environment for a fresh-install rehearsal. For an
existing environment, follow the upgrade considerations below before changing it.

1. Make the complete `netbox_hedgehog/` directory available read-only at
   `/opt/netbox/netbox/netbox_hedgehog` in every application container that imports
   the plugin, including the web service and background worker. Keep the bundled
   YAML cases, templates, static assets and `fabric_profiles/` files with the Python
   code. A source mount alone does not install dependencies.
2. Include the runtime dependencies declared in [setup.py](setup.py) in the
   deployment image's NetBox Python environment: `kubernetes`, `pyyaml` and
   `jsonschema`, respecting their declared minimum versions. Use the same image,
   source revision and configuration for web and worker services. The repository's
   `requirements.txt` is not a production installation recipe.
3. Merge the following settings into the NetBox deployment configuration. Preserve
   other plugins and their configuration; do not replace an existing configuration
   file wholesale.

```python
# NetBox configuration (for netbox-docker, configuration/plugins.py)
# Add to the existing PLUGINS list:
PLUGINS = ["netbox_hedgehog"]

# Host-level prerequisite, outside PLUGINS_CONFIG:
DATA_UPLOAD_MAX_MEMORY_SIZE = 10 * 1024 * 1024
```

The upload limit must be at least the plugin's configured interchange body limit;
retain a larger existing value if appropriate. The plugin checks this prerequisite
and refuses an insufficient value. See the
[interchange configuration details](README.md#paste-only-interchange-prerequisite)
if changing the default. Kubernetes credentials are not required for design-time
DIET calculation and generation; operational integration has separate configuration.

Confirm the effective Compose configuration mounts the intended source and uses
the intended image for both web and worker services. A Dockerfile on disk is not
proof that Compose built or selected that image. Manage credentials, ports and
persistent volumes using your NetBox deployment's existing procedures.

## Initialize and check migrations

Start the fresh environment using its NetBox Docker startup procedure. The NetBox
entrypoint runs migrations; wait for it to complete before starting another schema
operation or accepting requests. Check startup logs and stop on migration errors.
Do not run a competing `migrate` command while initialization is still active.

After initialization, run these checks from the selected netbox-docker deployment
directory, using its project and Compose configuration:

```bash
docker compose exec -T netbox python manage.py showmigrations netbox_hedgehog
docker compose exec -T netbox python manage.py migrate --check
docker compose exec -T netbox python manage.py check
```

Run Django/NetBox commands inside the container, not on the host. Plugin models
are active and require their migrations. The plugin's `post_migrate` hook invokes
`load_diet_reference_data` to install the canonical reference data, including
bundled switch profiles and module inventory. Confirm that bootstrap completed
successfully in the startup output. If it failed, diagnose that failure before
retrying; do not substitute a reset, purge or legacy seed command.

## Verify the usable DIET workflow

With the background worker running and a user granted the appropriate NetBox
ObjectPermissions, follow the [DIET Quick Start](docs/DIET_QUICK_START.md):

- Open a topology plan and its add/edit forms.
- Save valid inputs and calculate the design.
- Generate inventory, follow the background job to completion, and inspect the
  resulting devices, interfaces and cables against the intended design.
- Edit the plan, recalculate and update; verify the updated inventory and that
  unrelated plans remain unchanged.
- Download wiring YAML and BOM output and check them against the generated
  inventory. Preserve any explicitly unknown BOM quantities.

A visible navigation menu is not proof that migrations, generation or worker
execution work. Native wiring validation additionally requires the intended
caller's Fabric configuration; a successful source installation does not select
ASNs or qualify a target deployment. See
[export and validation guidance](docs/DIET_QUICK_START.md).

## Upgrading an existing environment

Back up the database and deployment configuration and review the selected
revision's migrations and release notes before upgrading. Rehearse against an
isolated copy and plan recovery before applying changes to shared data. Deploy web
and worker services together so they do not use different source revisions.
Reference-data bootstrap can update repository-owned catalog records; review its
effects on existing plans. Restart alone does not establish migration completion,
and checking out an older revision does not guarantee a safe database downgrade.

Do not use reset/purge commands as installation or upgrade steps. The
[contributor guide](docs/CONTRIBUTING.md) documents isolated development/testing
procedures and the authorization required for destructive operations.
