#!/usr/bin/env bash
set -euo pipefail

NETBOX_DOCKER_DIR="${NETBOX_DOCKER_DIR:-/home/ubuntu/afewell-hh/netbox-docker}"

if [ ! -d "$NETBOX_DOCKER_DIR" ]; then
  echo "NetBox Docker directory not found: $NETBOX_DOCKER_DIR" >&2
  echo "Set NETBOX_DOCKER_DIR to the correct path and re-run." >&2
  exit 1
fi

cd "$NETBOX_DOCKER_DIR"

# Pinned to the version CI is actually exercised and passing against
# (issue #781 Finding E) -- override with HHFAB_VERSION if a different
# version is deliberately being evaluated.
HHFAB_VERSION="${HHFAB_VERSION:-v0.52.3}"
# The container's default exec user (non-root, no sudo) can't write
# /usr/local/bin -- confirmed live. Install as root explicitly rather than
# let the installer's internal sudo fallback fail silently past set -e.
docker compose exec -u root netbox bash -c "curl -fsSL https://i.hhdev.io/hhfab | TAG=${HHFAB_VERSION} bash"
installed="$(docker compose exec -T netbox hhfab --version 2>/dev/null | awk '{print $3}')"
if [ "$installed" != "$HHFAB_VERSION" ]; then
  echo "hhfab install did not land ${HHFAB_VERSION} (found: ${installed:-none})." >&2
  exit 1
fi
echo "hhfab ${HHFAB_VERSION} installed in NetBox container."
