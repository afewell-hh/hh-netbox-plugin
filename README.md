# NetBox Hedgehog Plugin

A NetBox plugin for managing Hedgehog fabric Custom Resource Definitions (CRDs) with a self-service catalog interface.

For **DIET topology planning**, start with the [local installation walkthrough](INSTALLATION.md)
and [first design](docs/DIET_QUICK_START.md). The lab covers calculation,
generation, updates and wiring and BOM downloads without a Kubernetes cluster.

## Features

- **Self-Service Catalog**: Web-based interface for creating and managing Hedgehog fabric CRDs
- **Inventory Management**: Track and monitor all fabric resources with status indicators
- **Kubernetes Integration**: Bi-directional synchronization with Kubernetes clusters
- **Multi-Fabric Support**: Manage multiple Hedgehog fabrics from a single NetBox instance
- **Real-Time Status**: Monitor CRD status and health with automatic updates

## Supported CRDs

### VPC API CRDs
- External
- ExternalAttachment  
- ExternalPeering
- IPv4Namespace
- VPC
- VPCAttachment
- VPCPeering

### Wiring API CRDs
- Connection
- Server
- Switch
- SwitchGroup
- VLANNamespace

## Installation

The [DIET topology release](https://github.com/afewell-hh/hh-netbox-plugin/releases/tag/release-2026-12-24-diet-topology.2)
uses source tag `release-2026-12-24-diet-topology.2`. Follow the
[installation guide](INSTALLATION.md) for the pinned NetBox Docker checkout,
shared web and worker image, migrations, login and verification. The earlier
`v0.2.0` tag points to different code. The tested route uses a source checkout.
Package-manager, wheel and sdist installation remain unverified.

## Configuration

The plugin supports the following configuration options:

- `kubernetes_config_file`: Path to Kubernetes config file (optional)
- `sync_interval`: Interval for automatic synchronization in seconds (default: 300)
- `enable_webhooks`: Enable webhook notifications (default: True)

### Paste-only interchange prerequisite

The paste-only interchange UI has a configurable encoded-body maximum of 10 MiB
by default. Configure the NetBox host setting to at least that value before
enabling the UI; the plugin checks this at startup/`manage.py check` and will
fail loudly rather than changing a host-wide security control:

```python
# NetBox configuration (not PLUGINS_CONFIG)
DATA_UPLOAD_MAX_MEMORY_SIZE = 10 * 1024 * 1024
```

If `PLUGINS_CONFIG['netbox_hedgehog']['interchange_import_limits']`
raises `max_encoded_body_bytes`, raise the host setting to the same or a larger
value and restart NetBox. A deliberately lower host setting is rejected and is
never overridden by the plugin.

## Usage

### Design a topology with DIET

Follow the [DIET Quick Start](docs/DIET_QUICK_START.md) to build and verify
a small plan. The Kubernetes workflows below are separate from the DIET lab.

### Managing Fabrics

1. Navigate to **Plugins > Hedgehog > Fabrics**
2. Click **Add Fabric** to create a new fabric configuration
3. Configure Kubernetes cluster connection details

### Creating CRDs

1. Go to **Plugins > Hedgehog > Catalog**
2. Select the CRD type you want to create
3. Fill out the dynamic form
4. Click **Apply to Kubernetes** to deploy

### Monitoring Status

The plugin provides real-time status monitoring for all CRDs:
- 🟢 **Live**: Resource is healthy in Kubernetes
- 🟡 **Syncing**: Resource is being synchronized
- 🔴 **Error**: Resource has errors or conflicts

## Development

See [Contributing](docs/CONTRIBUTING.md) for development setup and contribution guidelines.

## License

The [package metadata](setup.py) declares Apache License 2.0.

## Support

For support and questions, please visit [https://hedgehog.cloud/support](https://hedgehog.cloud/support).
