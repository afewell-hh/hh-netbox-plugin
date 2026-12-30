# HGX B300 teaching slice

Only the two scale-out planes are in the compatibility check. The other two networks show the boundaries of the proposed course material.

```text
                           SCALE-OUT  /  COMPATIBILITY SLICE

  compute-001 and -002
  CX8 positions 0 + 4      port-0 x 4     plane A              2 x 400G to each
  NVIDIA rails 1 + 5  +-----------------> SN5600 leaf 01  +---> A spine 01
                      |    400G each                      +---> A spine 02
                      |
                      |    port-1 x 4     plane B              2 x 400G to each
                      +-----------------> SN5600 leaf 01  +---> B spine 01
                           400G each                      +---> B spine 02

                           CONTEXT ONLY  /  UNVALIDATED

  BlueField-3 ports   - - - - - - - - ->  Converged client and storage network
  Management ports    - - - - - - - - ->  Separate out-of-band management network
```

Both hosts contribute two 400G endpoints per plane. All spine devices in the slice are SN5600. Plane names refer to scale-out fabrics. Legacy examples use “backend” for scale-out. The A and B sides of a cable only describe its two terminations. No frontend, storage or management links enter these exports.
