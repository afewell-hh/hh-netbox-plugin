# DIET Quick Start

Build a small plan using the reference catalog installed by the
[installation guide](../INSTALLATION.md). You will connect three servers
to one leaf, verify the actual wiring and BOM, then change the design to
four servers. Use a fresh local lab. Generation writes NetBox inventory,
and updating it replaces the generated objects for that plan.

This is a functional example with no spine, redundancy or optics. It
demonstrates port allocation and inventory. It does not qualify a reference
design, production Fabric or optical shopping list.

## Prerequisites

Sign in as your local lab administrator. For delegated access, see the
[permissions summary](#permissions-summary). The web service and worker
must both be running. Paths beginning with `/` are relative to your NetBox
site, which is <http://127.0.0.1:18814/> for the installation example.

The switch profile comes from the installed catalog. If you started with
the original release or `.1`, follow the [upgrade instructions](../INSTALLATION.md#upgrades)
to refresh the catalog before exporting wiring.

Use the existing device types, switch extension, module type and breakout
below. If choices are missing, check access and the migration/bootstrap logs.
Do not create duplicate catalog records or run a reset.

## 1. Create a plan and a server class

1. Open **Hedgehog → Topology Plans** (`/plugins/hedgehog/topology-plans/`).
   Choose **Add**, name the plan `First DIET lab`, leave it in **Draft**
   and choose **Create**. Bookmark its detail page.
2. On the plan choose **Add Server Class**. Verify **Topology Plan** is
   `First DIET lab`. Set **Server class ID** to `lab-server`, **Description**
   to `Lab servers`, **Category** to **Infrastructure**, **Quantity** to
   `3`, **GPUs per server** to `0` and **Server Device Type** to
   `Storage-Server-200G`. Leave rack placement off. Choose **Create**.
3. Open `/plugins/hedgehog/plan-server-nics/add/` in the same site.
   Select the new server class. Set **NIC ID** to `nic-fe` and search
   **Module Type** for `GPU-NVDPU-BA3220-C`. Select the BlueField-3 dual-port module
   and choose **Create**. This declares one dual-port card per server.
   The example uses only port index 0.

## 2. Add the leaf and its ports

1. Return to the plan and choose **Add Switch Class**. Select the same plan.
   Use **Switch class ID** `lab-leaf`, **Fabric Name** `frontend`,
   **Fabric Class** **Managed**, **Hedgehog role** **Server Leaf** and
   **Hedgehog metadata for celestica-ds5000**. Avoid the similar entry
   ending in `-clsp`. Keep the default **Spine-Leaf** mode
   for this lab. There are no spine links in this example. Leave redundancy,
   MCLAG and quantity override unset. Set uplink ports to `0` if shown.
   Choose **Create**.
2. Open `lab-leaf` from the plan. Choose **Add Port Zone** and check the
   selected switch. Enter **Zone name** `downlinks`, **Zone type** **Server**,
   **Port spec** `1-2`, **Breakout Option** `4x200g` and **Allocation
   strategy** **Sequential**. Leave the transceiver blank and keep the
   default priority. Choose **Create**. Two physical ports with four lanes
   each provide eight logical 200G slots.

## 3. Connect each server

From the plan, open **lab-server** and select **Add Connection**. Starting
from the server class scopes the NIC and zone choices. Use the values below.

| Field | Value |
| --- | --- |
| Server class | `lab-server` |
| Connection ID and name | `frontend` and `Lab frontend` |
| NIC and port index | `nic-fe` and `0` |
| Ports per connection | `1` |
| Hedgehog connection type | **Unbundled** |
| Distribution | **Same Switch** |
| Target zone | `lab-leaf` → `downlinks` |
| Speed and port type | `200` Gbps and **Data** |
| Rail and transceiver | Leave blank |

Choose **Create**. Return to the plan and check the server class, switch class
and connection before generating anything.

**Server-Link Review** shows **needs review** for the missing splitter/DAC
transceiver type. This is expected for the example. The zero optic counts
do not mean that no hardware is needed.

## 4. Calculate and generate

1. Under **Actions**, click **Calculate design**. The switch table should
   show one calculated and one effective leaf. Calculation saves switch
   quantities without creating inventory. A manual override takes precedence
   in the effective column. Review calculation errors before continuing.
2. Choose **Generate Devices**. In **Start Device Generation**, verify
   **4 devices**, **6 server-link endpoint interfaces** and **3 server-link
   cables**. Server-link estimates omit fabric links and unused interfaces
   from device templates. Inspect actual inventory for complete counts.
3. Click **Start Generation** once. Follow the redirect to the NetBox job.
   Refresh until its status is **Completed**. Reopen the plan and verify
   **In Sync** before using its downloads. Expect **4 devices, 3 interfaces,
   3 cables** here. This summary counts switch-side interfaces for the
   links. The earlier estimate counted both ends of each cable. NetBox
   also has uncabled interfaces. A queued or failed job is not a successful
   generation.
4. Open **Devices → Devices**, filter by `hedgehog-generated` and inspect
   the devices for this plan. On each server follow the cabled interface
   to its switch endpoint. The tag can include other plans, so also check
   the plan identifier. In this empty lab the [filtered list](http://127.0.0.1:18814/dcim/devices/?tag=hedgehog-generated)
   contains just the four new devices.

## 5. Verify the downloads

Use **Export YAML** and **Download BOM (CSV)** on the plan. YAML reads
existing generated inventory. It requires successful generation, devices
and cables. It never recalculates or updates a plan. One managed fabric
produces a YAML file. Multiple managed fabrics produce a ZIP with one YAML
file per fabric. Downloaded wiring omits deployment-specific Fabric settings.

Check that the Switch has `spec.profile: celestica-ds5000`. Compare the three
unbundled Connection links to the cable endpoints.

| Server port | Switch port |
| --- | --- |
| `lab-server-001/nic-fe-port0` | `lab-leaf-01/E1/1/1` |
| `lab-server-002/nic-fe-port0` | `lab-leaf-01/E1/1/2` |
| `lab-server-003/nic-fe-port0` | `lab-leaf-01/E1/1/3` |

The plan's generated BOM and CSV should agree on **3 servers, 1 switch
and 3 NICs**. Omitted optics do not establish assembly quantities. See
[physical link quantities](#physical-link-quantities-in-bom-exports).

### Optional native download for two Clos Fabrics

**Native wiring** is a separate option on eligible generated plans. Use it
when a single server has one unbundled NIC on each of two managed design
scopes. Each scope must use a separate Clos Fabric with one server leaf,
two spines and one link from the leaf to each spine. Use default device
names, one sequential server zone, one sequential uplink zone and one
sequential fabric zone per scope. Specify compatible breakout speeds on
all three zones. The two NICs use port index 0 and
`same-switch` distribution. Groups and redundancy are outside this flow.
The single-switch example above uses **Export YAML**.

1. Confirm the plan is **In Sync**. An operator with permission to change
   this plan can open **Native wiring**. Check both design scope names.
2. Enter a shared VLAN namespace and inclusive VLAN range. For each scope,
   enter the target Fabric, Clos domain, leaf ASN range, spine ASN,
   gateway ASN, IPv4 namespace and IPv4 network in CIDR notation. Use the
   target deployment's values and keep IPv4 namespace names to 11
   characters or fewer. Fabric names and IPv4 namespace names must
   be distinct. Keep ASNs and networks disjoint across the two Fabrics.
3. Choose **Download native YAML**. The file includes both Fabrics, their
   namespaces, six switches, one shared server and all six connections
   in the Kubernetes `default` namespace. Verify each NIC and switch port,
   including breakout lanes. Boot MACs are generated values. Verify hardware
   separately. Validate with `hhfab validate` in your Fabricator workspace
   using the new file alone in `include/`. Check reserved VLANs, subnets
   and existing deployment resources before using the output.

The inputs apply only to this download. Reopen the form after regeneration
and supply the placement again. If the plan or inventory disagrees with
the saved design, inspect the reported discrepancy before regenerating.
The original **Export YAML** download remains available as before.

## 6. Save, reopen and update

Open **lab-server → Edit**, change **Quantity** to `4` and save. Reopen
the plan. Expect **Out of Sync**. The previous generated inventory remains
until you update. **Calculate design** should still give one leaf.

**Updating or regenerating replaces the plan's generated devices, interfaces
and cables.** Manual customizations can be lost. Use **Cancel** if you
need to preserve them. Wiring YAML is not an inventory backup.

In this fresh lab, click **Update Devices**, read **Confirm Destructive
Regeneration** and choose **Yes, Continue**. The estimates should now
be **5 devices, 8 endpoints, 4 cables**. Choose **Start Generation**.
After the new job completes, reopen the plan and download both files again.
Expect 4 servers, 1 switch, 4 NICs and the same first three links plus
`lab-server-004/nic-fe-port0` to `lab-leaf-01/E1/1/4`. The **Regenerate
Devices** action on an unchanged plan carries the same replacement warning.

### Draft a management connection for each occupied rack

Leave **Rack policy** at **Existing distribution** for this walkthrough.
On a positioned server class with a defined rack density, choose **Add Connection**
and select the management NIC and IPMI port. Check the target zone, fabric,
topology and port range. Choose **One switch in each occupied rack** only for
a dedicated, unbundled management connection to a managed spine-leaf OOB
zone. Other connections on the same servers keep their own distribution.

On this development branch, open **Preview rack placement** to see each
planned device and its rack, U and face. Find a server in **Planned cable
endpoints**. Its management port should connect to the leaf at U1 in the
same rack. Its data port can connect to an unmounted shared leaf. Follow
the fabric column to check both spine paths. The preview saves nothing.

**Calculate design** saves switch quantities only after all
racks and fabrics pass. On a rack-local draft, **Switch Classes** shows
saved calculations and effective quantities including overrides. These values
can be out of date after an edit or a failed calculation, even after you sign
in again. Check **Preview rack placement** for the current proposal, correct
any shortage, then run **Calculate design** to refresh the saved values.

A previous pooled generation used the old distribution. **Sync unknown**
means the previous result cannot be verified. Preserve existing inventory
for review. Only a draft without a recorded generation or rack history
shows **No previous generation detected** in rack preview.

With seven servers at three per rack, the management
switches serve 3, 3 and 1 servers. Two usable ports per switch would leave
the first two racks short even when a different rack has free ports.

This first calculation supports one positioned server class in 42U racks, a
1U management leaf at U1, one native 1G copper management port per server,
and two effective spines per managed fabric. Shared data connections use
native 100G QSFP28 ports and their existing same-switch distribution. Each
fabric needs a dedicated leaf class and explicit native uplink and spine
zones. Check the preflight messages for unsupported configurations.

With generation permissions, the preview also checks the current default
site for name conflicts and examines inventory that replacement would
remove, including racks no longer in the design. Resolve foreign occupants,
reservations or cables crossing the plan boundary before proceeding. A
matching plan ID alone does not establish ownership. A planner with only
change access sees the design and a notice that inventory was not checked.
No space is reserved. The positions and links are proposals. Generation
and exports remain unavailable for this draft.

If the target changed, reopen the form and check it again. To withdraw the
constraint, explicitly choose **Existing distribution** and save. Run
**Calculate design** again and review the switch quantities before generating
devices. For example, seven servers in three racks can use two shared
four-port management switches after you withdraw the constraint. An old
confirmation can still show the previous counts. If direct generation
reports a mismatch, return to the plan, recalculate and reopen the preview.
An explicit quantity override still takes precedence. Changing the policy
does not clear a hold on unverified inventory.

Direct generation also checks plans that have always used **Existing
distribution**. For managed server leaves with an out-of-band (OOB) zone
in a spine-leaf fabric, it checks automatic leaf and spine quantities
against the current design. After changing server counts or eligible ports,
run **Calculate design** before generating. Missing or outdated automatic
quantities stop generation before it replaces your inventory.

Server connection forms, **Calculate design**, **Generate/Update** and
**Generate Devices** take turns on the same plan. Direct generation can
take several minutes. If it starts first, a connection edit waits until
generation finishes. A later rack-local edit leaves the previous wiring
in place and blocks downloads while the draft is active. If the edit
finishes first, a waiting calculation uses the new policy and both
generation actions stop on the rack-local draft.

If a job is queued or running, direct generation and connection edits
return you to the plan with a message. Check the job status and reopen
the form after the job finishes. Run **Calculate design** again after a
policy change. Other plans can be calculated independently. Coordinate
server class and switch port zone edits, command-line generation and
background workers separately. The form ordering described here does
not cover those paths.

## Permissions summary

Use NetBox Object Permissions for regular users. Grant the relevant actions
only for intended objects. Check both the user and group assignments.

| Action | Required access |
| --- | --- |
| Browse and author the example | View the plan, classes, NICs, zones, connections and reference objects, including DCIM device and module types. Add and change the plan objects being authored. |
| Calculate design | `netbox_hedgehog.change_topologyplan` on the plan |
| Generate, update or regenerate | Plan change plus `dcim.add_device`, `dcim.delete_device`, `dcim.add_interface`, `dcim.add_cable`, `dcim.delete_cable`. Rack-enabled plans additionally require `dcim.add_rack` and `dcim.delete_rack`. |
| Inspect job and inventory | `core.view_job` and view access to devices, interfaces, cables and modules |
| Download wiring YAML | `netbox_hedgehog.change_topologyplan` with access to this plan |
| Download BOM CSV | `netbox_hedgehog.view_topologyplan` on this plan |

## Troubleshooting

- **No NIC or target zone choices** — open **Add Connection** from the
  server class. Check the NIC belongs to that class and the zone is a
  Server or OOB zone on the same plan.
- **Unexpected quantity** — check server quantity, ports per connection,
  target zone, breakout, distribution and overrides. Calculate again.
  An empty plan cannot generate inventory.
- **Job stays pending** — from the deployment directory run
  `docker compose ps` and `docker compose logs --tail 100 netbox-worker`.
  Check that web and worker share the image, plugin source, configuration,
  database and task queue. Avoid submitting a second job.
- **Generation failed or exports are disabled** — inspect the job log
  and the plan's generation status. Correct missing prerequisites or
  port capacity errors. Calculation alone does not enable downloads.

## Reference for other plans

### Using other catalog entries

For a new design, check the NetBox **Devices** menu for the manufacturer,
device types, interface templates and module types you need. Use **Hedgehog**
→ **Device Type Extensions** to inspect a switch's roles and supported breakouts, and
**Breakout Options** to check native speed, logical speed and lane count.
Reuse existing entries. Each device type can have only one extension.
On Dell S5248F-ON and Edgecore DCS203, E1/1 through E1/48 use shared
speed settings. Dell groups four consecutive ports together and Edgecore
groups twelve. Use one supported speed per group, for example `1x25g`
for 25G. Export writes the speed under `spec.portGroupSpeeds` using the
group ID. A split or conflicting speeds within a group prevent export.

A custom switch needs a suitable Hedgehog profile for wiring export.
A NIC module type needs interface templates for the ports you reference.

For additional cards, create a distinct NIC ID per server class and card slot.
A connection uses consecutive NIC ports starting at its zero-based port index.
Use separate connection IDs for independent links or bonds. **Alternating**
spreads ports across switches. **Rail-optimized** requires an explicit rail.
Choose the connection type separately from the distribution. Optional
transceiver selections record intent on the zone and server connection.

### Working with Switch Port Zones

Each port zone belongs to one switch class in one topology plan.

- From a plan: open the plan and use **Port zones** in the Switch Classes card
  (`Switch Port Zones` list filtered to that plan).
- From a switch class: **View all zones** opens that plan and switch class; **Add Port Zone**
  preselects the switch class and returns you to the switch class on Save or Cancel.
- From the sidebar: **Switch Port Zones** first shows *Select a topology plan*. Choose a plan
  (optionally a switch class and a zone-name search) and press **Apply**; **Clear** resets.
  Choose **All plans** for cross-plan administration. Nothing is remembered between visits.
- Rows show the owning Plan and Switch Class. You only see plans and zones your NetBox
  permissions allow; an invalid or inaccessible selection shows an error instead of rows.

### Generation State Tracking

After generation, the plan tracks:
- When devices were last generated (`generated_at`)
- How many objects were created (`device_count`, `interface_count`, `cable_count`)
- Plan state at generation time (for change detection)

This helps detect when your plan has changed and needs regeneration.

If a plan was generated by older code, its saved snapshot may lack fields that newer
versions track (for example `place_in_racks`, `servers_per_rack`, `membership_only`). The
plan page then shows **Sync unknown** with "Saved generation snapshot is incomplete;
synchronization cannot be confirmed." Incomplete means *unknown*: it is neither "changed"
nor proof the plan is in sync. Generated inventory, BOM and downloads stay visible and
unchanged, and nothing is retried automatically. Real differences (quantities, classes,
connections, zones) still show **Out of Sync**.

If the page also warns that **stored rack-local evidence cannot be verified**,
the saved record cannot establish which switches and cables were generated.
Generation, wiring downloads and inventory or BOM exports are blocked. Changing
the rack selection back or removing a connection cannot validate that record.
**Calculate design** remains available to authorized editors when no job is busy.
It updates switch quantities and leaves the saved generation record intact.
Keep the previous inventory intact and have an administrator review it before
replacement. Rebuilding a snapshot from design inputs cannot verify wiring.

An upgrade preserves existing plans and does not certify earlier wiring. Even
a partial rack-local request or decision can trigger this warning. A missing
background job does not mean a request is safe to retry. Calculation also
stays disabled while delivery is uncertain. If an earlier job was queued
when this warning appeared, it may remain queued even after the job is gone.
The orphan reset command cannot clear that protected state. There is no
supported in-place repair or removal yet. If you need to start over, preserve the
original plan and inventory. Use a separate empty plan with distinct device
and rack names.

If you only edited a draft over an ordinary generated plan, reverting that edit
restores access when the original saved result still matches. To remove a
rack-local choice, edit the connection and select **Existing distribution**.
Deleting an active connection cannot substitute for that edit.

An active choice or saved rack-local evidence blocks plan deletion, generation
record deletion, case replacement and administrative reset of that plan.
Clearing the choice does not clear saved evidence. A batch containing a protected
plan stops before making changes. Shared device-type cleanup can affect multiple
plans, even when a reset names one plan.

Note: a web server reload does not prove the background worker has refreshed its code, and
a fresh interpreter read does not attest the resident worker's loaded modules.

### Fabric Connections

When generating devices, HNP can create fabric links when leaves and spines
are configured. The single leaf in the walkthrough has no such links.

**Topology:**
- In a declared Clos fabric, each participating leaf connects to every spine in its
  common spine domain. Management fabrics also need a declared topology family;
  their frontend/backend/OOB label does not select one.
- Example: 4 leaves × 2 spines × 16 uplinks per spine = 128 fabric cables

**Port Allocation:**
- Leaf switches: Ports allocated from `zone_type='uplink'` zones
- Spine switches: Ports allocated from `zone_type='fabric'` zones
- Breakout interfaces created automatically when needed (e.g., `E1/1/1`, `E1/1/2`)

**Link Distribution:**
- Clos intent requires the same link count and equivalent per-link capacity profile
  from each leaf to every spine in its common spine domain; different leaf classes
  may have different per-spine profiles.
- The implemented pre-write admission check applies to managed fabrics whose switch
  classes all have `topology_mode=SPINE_LEAF`, with one active spine class, at least two
  spines, and declared spine FABRIC zones. It excludes peer-zone-targeted fabrics.
- For each participating server/border leaf class, declared logical uplinks must be
  positive and exactly divisible by the spine count. Each spine must also have enough
  declared FABRIC capacity for the combined demand from participating leaf classes.
- Example: 6 uplinks, 3 spines → 2, 2, 2 links. Four uplinks across three spines are
  rejected before generated inventory is changed; HNP does not silently use 2, 1, 1.
- Mesh/mixed-mode fabrics, multiple active spine classes, fewer than two spines, and
  peer-zone targeting retain their existing behavior outside this admission check.
  Inactive classes and leaves explicitly declaring zero uplinks do not contribute demand.
  Those branches can still distribute a remainder unevenly; they do not establish
  Clos conformance or qualification of those cases.
- This check verifies logical link counts and declared capacity, not equivalent
  per-link speed/media profiles or physical compatibility. The topology field can
  also contain a model default; this check does not prove that the family was
  explicitly selected. These remain conformance gaps against the accepted contract.

**Zone requirements**

- Leaves with fabric uplinks require UPLINK zones
- Spines need FABRIC zones for leaf downlinks
- Missing zones will produce validation errors

### Native Wiring Validation

For current hhfab, switches referencing `default` need a `Fabric/default`
definition in the validation inputs. Supply the target Fabric definitions explicitly:

```bash
docker compose exec -T netbox python manage.py validate_wiring_yaml PLAN_ID --fabric-config /path/to/fabric.yaml --verbosity=2
```

Run this from the Compose directory. Replace the plan ID and use a file path
readable inside the container. The lab image does not install hhfab. The supplied
UTF-8 file must contain only `wiring.githedgehog.com/v1beta1` `Fabric` objects;
it is **not** the Fabricator `fab.yaml` file. Use the intended fabric/domain names,
ASN ranges and other settings. HNP does not choose those values or rename references.
Empty separator documents are allowed; empty, malformed or other-kind input is an error.

UI downloads and `export_wiring_yaml` without `--fabric-config` contain wiring
without target Fabric settings. They are not self-contained deployment artifacts.
To embed your target context, use `export_wiring_yaml <plan_id> --fabric-config
/path/to/fabric.yaml --output /path/to/wiring.yaml` inside the container.

Plan validation embeds the supplied parsed Fabric documents once in the generated
artifact. The lower-level `validate_yaml` helper also supports supplying original
Fabric YAML alongside an unchanged, context-free artifact. Do not combine an
embedded Fabric with a second copy: duplicate/conflicting identities are errors.
Neither input is rendered as a template.
The exporter name formatter uses hhfab's 62-character limit with deterministic
hash suffixes for overlong identifiers. Original NetBox device names are preserved;
exported device identifiers and port references use the same mapping.
Verbose output identifies both inputs by SHA256. Without `--fabric-config`, HNP adds
no context: missing Fabric references remain native validation failures. Native errors
are reported as native diagnostics; input parsing errors do not echo the file contents.

This validates the combined wiring and explicit Fabric input in the helper's existing
`hhfab init --dev` workspace. It does not qualify deployment settings, hardware or a
standalone wiring fragment for installation. Missing hhfab still produces the existing
explicit skipped-validation warning; that is not a validation pass.

The 128-GPU pipeline accepts the same input for the full export and every split
artifact. To validate an already generated demonstration plan:

```bash
docker compose exec -T netbox python manage.py validate_case_128gpu_pipeline --skip-setup --fabric-config /path/to/fabric.yaml --output-dir /tmp/128gpu-exports
```

It reports the context hash and each artifact hash. Without `--skip-setup`, this
command runs the existing case setup with `--clean --generate`; that requires an
explicitly authorized disposable/setup database. Invalid Fabric input is rejected
before setup or output creation. An unavailable hhfab produces a final `SKIPPED`,
not a native `PASS`. CI supplies its committed, test-only fixture by an explicit
path; its values are not deployment defaults or customer/workbook settings.

### Physical link quantities in BOM exports

`export_plan_bom PLAN_ID --format json --output bom.json` adds a `links` section
beside the existing `base_devices` and module `bom` sections. Link groups retain
original Cable IDs and quantities by fabric, link class and declared endpoint
media/connectors. A shared twin-port optic remains one module; its two connected
lanes are two physical links. Media is taken from installed optic declarations,
not a logical interface's generic form factor. These are declared modeling
quantities, without procurement SKUs, fiber lengths or hardware certification.

Use `--format links-csv --output links.csv` for one row per cable. Existing module
CSV and per-device CSV formats are unchanged. Missing optics, unsupported breakout
connector layouts, conflicting endpoint media, or unknown fabric membership remain
`unclassified`; their `additional_assembly_quantity` is unknown (JSON null or blank
CSV). They are still included in link counts. Compatible DAC/ACC/AOC assemblies
already represented by retained module rows have additional quantity zero and list
the module IDs; assemblies absent from the module BOM have additional quantity one.
For declared fiber links, additional assembly quantity one means one fiber patch
connection per Cable, separate from its endpoint optics. Link inventory quantities
and additional assembly quantities are separate totals. Medium-only AOC declarations
that leave multiple modules counted under existing suppression rules stay
unclassified; the export does not rewrite those rules or catalog metadata.
Exports do not backfill blank Cable types or change inventory.
