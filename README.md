# HGX B300 teaching design · two-server review files

[HNP #828](https://github.com/afewell-hh/hh-netbox-plugin/issues/828) · [Stable .2 source](https://github.com/afewell-hh/hh-netbox-plugin/commit/bed7d1261d7630b3590a602880d166eaf665aa5f)

This branch contains **13 unchanged files** from the original two-server compatibility proof. Start with the [context diagram](CONTEXT.md), [plan](inputs/hgxb300_teaching_proof.yaml) and [connection map](outputs/connectivity-map.csv). Compare the [inventory](outputs/netbox_inventory.json) and [physical cage observations](outputs/cage-readback.json) with each plane.

| Plane | Wiring | Diagram | Host channel |
|---|---|---|---|
| A | [YAML](outputs/wiring-scaleout-plane-a.yaml) | [Draw.io](outputs/plane-a.drawio) | port-0 |
| B | [YAML](outputs/wiring-scaleout-plane-b.yaml) | [Draw.io](outputs/plane-b.drawio) | port-1 |

For compute-001, rail 1 uses NIC 0 and rail 5 uses NIC 4. In each plane those channels reach leaf 01 at E1/1/1 and E1/1/2 respectively. Each CX8 position uses one modeled cage across both planes. The 16 logical links have 32 endpoints. Media, addressing and identifiers are synthetic. The experimental SN5600 profile used explicit catalog input. This exercise gives no hardware, procurement or deployment qualification.

## What can be checked here

Run `sha256sum -c SHA256SUMS` from the downloaded branch root. The [public manifest](public-manifest.json) indexes all 37 original entries by size and digest and marks which are included. This README, the public manifest and the checksum list are new distribution metadata. The original check script is for inspection only here. It depends on private run logs.

The original ZIP is 49,889 bytes with SHA-256 `2c5a12f52137b60107f8584fbab654c6cf945d6b954856ba4be696fc25a41f1b`. GitHub's Download ZIP packages this public subset separately. Use the private original for independent receipt and recheck its digest before opening. The public subset omits local environment information, raw logs and setup material. It cannot satisfy the original-archive review gate. The original proof lacks a teaching CSV and complete per-export provenance. No full assembly or OCP submission has been made here.
