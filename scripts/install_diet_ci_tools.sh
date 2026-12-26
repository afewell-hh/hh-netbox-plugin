#!/usr/bin/env bash
# Linux x86-64 GitHub runners only. Keep the ORAS release checksum and the
# hhfab OCI manifest and executable hashes together when updating the pins.
set -euo pipefail

[[ $(uname -sm) == 'Linux x86_64' ]] || { echo "Unsupported DIET CI platform" >&2; exit 1; }
bin=$(mktemp -d "${RUNNER_TEMP:?}/diet-tools.XXXXXXXX")
oras_url=https://github.com/oras-project/oras/releases/download/v1.5.0/oras_1.5.0_linux_amd64.tar.gz
oras_sha=a3f9600ede822fa0eacc1160cb27243c1253f62cf2ddada7bebe203c551e6bb6
hhfab_repo=ghcr.io/githedgehog/fabricator/hhfab-linux-amd64
manifest=f146fe3b397beb5a569080b4caecf227c6b2377c3cb1c4cce497157432141917
hhfab_sha=b0148fafebcee851107516982d127b36a346670f9dbe3fe75d7352a20bfd48dc

cd "$bin"
echo "Downloading $oras_url"
curl --fail --show-error --silent --location --connect-timeout 15 --max-time 90 \
    --retry 2 --retry-max-time 120 "$oras_url" -o oras.tar.gz
echo "$oras_sha  oras.tar.gz" | sha256sum --check -
tar -xzf oras.tar.gz oras
./oras version

echo "Pulling hhfab v0.52.3 from $hhfab_repo@sha256:$manifest"
# The artifact is public. Do not use the runner's registry credentials.
printf '{}\n' > public-registry.json
timeout 180 ./oras pull --registry-config public-registry.json "$hhfab_repo@sha256:$manifest"
echo "$hhfab_sha  hhfab" | sha256sum --check -
chmod +x hhfab
./hhfab --version | grep -Fx 'hhfab version v0.52.3'
echo "DIET_HHFAB=$bin/hhfab" >> "${GITHUB_ENV:?}"
