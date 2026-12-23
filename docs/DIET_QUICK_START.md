# DIET Quick Start Guide

**DIET (Design and Implementation Excellence Tools)** - Topology Planning for Pre-Sales

This guide covers the MVP features for designing Hedgehog network topologies, calculating switch requirements, and exporting wiring diagrams.

---

## Overview

The DIET module helps you:
1. Define server and switch configurations
2. Auto-calculate required switch quantities based on port demand
3. Export Hedgehog wiring diagram YAML for deployment

**Key Concepts:**
- **Reference Data**: Reusable device specifications (DeviceTypes, BreakoutOptions)
- **Topology Plan**: A design project containing server/switch classes
- **Server Class**: A group of identical servers (e.g., "32x GPU Training Servers")
- **Switch Class**: A group of identical switches with auto-calculated quantities
- **Connections**: How servers connect to switches (ports, speed, distribution)

---

## Prerequisites

- Hedgehog plugin installed using the [tested container baseline and installation checks](../INSTALLATION.md).
- User account with appropriate permissions:
  - `netbox_hedgehog.view_*` - View DIET objects
  - `netbox_hedgehog.add_*` - Create DIET objects
  - `netbox_hedgehog.change_*` - Edit objects, recalculate, export YAML
  - `netbox_hedgehog.delete_*` - Delete DIET objects

---

## Step 1: Set Up Device Types (NetBox Core)

Before using DIET, you need switch and server **DeviceTypes** in NetBox.

### Adding a DeviceType

1. Navigate to **Organization → Device Types**
2. Click **Add** button
3. Fill in the form:
   - **Manufacturer**: Select or create (e.g., "Celestica", "Dell")
   - **Model**: Device model name (e.g., "DS5000")
   - **Slug**: Auto-generated from model
   - **Part Number**: Optional manufacturer part number
   - **U Height**: Rack units (typically 1U or 2U)
   - **Is Full Depth**: Check if device is full-depth

4. Click **Create**

**Example: Celestica DS5000 Switch**
```
Manufacturer: Celestica
Model: DS5000
Slug: ds5000
U Height: 1
Is Full Depth: Yes
```

### Adding Interface Templates

After creating a DeviceType, add its port specifications:

1. Go to the DeviceType detail page
2. Scroll to **Interfaces** section
3. Click **Add Interface Template**
4. Fill in template details:
   - **Name**: Port naming pattern (e.g., "Ethernet{module}/{port}")
   - **Type**: Port type (e.g., "800GBASE-X QSFP-DD")
   - **Management Only**: Leave unchecked for data ports

**Example: DS5000 Ports**
```
Name: Ethernet1/{port}
Type: 800GBASE-X QSFP-DD
[Bulk create 64 ports using pattern]
```

---

## Step 2: Add Breakout Options

**BreakoutOptions** define how physical ports can be split into logical ports.

### Navigate to Breakout Options

1. In NetBox, click **Hedgehog** in the navigation menu
2. Under **Topology Planning (DIET)**, click **Breakout Options**

### Create a Breakout Option

1. Click **Add Breakout Option** button (green plus icon)
2. Fill in the form:
   - **Breakout ID**: Unique identifier (e.g., "2x400g", "4x200g")
   - **From Speed**: Native port speed in Gbps (e.g., 800)
   - **Logical Ports**: Number of ports after breakout (e.g., 2)
   - **Logical Speed**: Speed per logical port in Gbps (e.g., 400)
   - **Optic Type**: Optional (e.g., "QSFP-DD")

3. Click **Create**

**Example: 800G → 2x400G Breakout**
```
Breakout ID: 2x400g
From Speed: 800
Logical Ports: 2
Logical Speed: 400
Optic Type: QSFP-DD
```

**Common Breakout Options to Create:**
- 1x800g (no breakout): from_speed=800, logical_ports=1, logical_speed=800
- 2x400g: from_speed=800, logical_ports=2, logical_speed=400
- 4x200g: from_speed=800, logical_ports=4, logical_speed=200
- 8x100g: from_speed=800, logical_ports=8, logical_speed=100
- 4x25g: from_speed=100, logical_ports=4, logical_speed=25

---

## Step 3: Add Device Type Extensions

**DeviceTypeExtensions** add Hedgehog-specific metadata to your DeviceTypes.

### Navigate to Device Type Extensions

1. In Hedgehog menu, click **Device Type Extensions**

### Create an Extension

1. Click **Add Device Type Extension** button
2. Fill in the form:
   - **Device Type**: Select the DeviceType to extend
   - **MCLAG Capable**: Check if switch supports MCLAG
   - **Hedgehog Roles**: Check all applicable roles (checkboxes: Spine, Server Leaf, Border Leaf, Virtual/Management)
   - **Supported Breakouts**: JSON list of breakout IDs (e.g., `["1x800g", "2x400g", "4x200g"]`)
   - **Native Speed**: Port speed in Gbps (e.g., 800)
   - **Uplink Ports**: Default uplink count (e.g., 4)
   - **Notes**: Optional notes

3. Click **Create**

**Example: DS5000 Extension**
```
Device Type: Celestica DS5000
MCLAG Capable: No (unchecked)
Hedgehog Roles: ☑ Spine, ☑ Server Leaf (checkboxes)
Supported Breakouts: ["1x800g", "2x400g", "4x200g", "8x100g"]
Native Speed: 800
Uplink Ports: 4
```

---

## Step 4: Create a Topology Plan

Now you can design a network topology.

### Create the Plan

1. In Hedgehog menu, click **Topology Plans**
2. Click **Add Topology Plan** button
3. Fill in the form:
   - **Name**: Plan name (e.g., "Customer ABC - 128 GPU Cluster")
   - **Customer Name**: Optional customer name
   - **Status**: Select status (Draft, Review, Approved, Exported)
   - **Description**: Optional description

4. Click **Create**

You'll be redirected to the plan detail page.

---

## Step 5: Add Server Classes

**Server Classes** define groups of identical servers.

### Navigate from Plan Detail

On your plan's detail page, you'll see sections for:
- Server Classes
- Switch Classes
- Server Connections

### Add a Server Class

1. In the **Server Classes** section, click **Add Server Class**
   (or use navigation: Hedgehog → Server Classes → Add)

2. Fill in the form:
   - **Plan**: Select your plan (pre-filled if coming from plan detail)
   - **Server Class ID**: Unique identifier (e.g., "gpu-training")
   - **Description**: Human-readable name (e.g., "GPU Training Servers")
   - **Category**: Select category (GPU, Storage, Infrastructure)
   - **Server Device Type**: Select server DeviceType from NetBox
   - **Quantity**: Number of servers (e.g., 32) **← PRIMARY INPUT**
   - **GPUs per Server**: Optional GPU count (e.g., 8)
   - **Notes**: Optional notes

3. Click **Create**

**Example: GPU Training Servers**
```
Plan: Customer ABC - 128 GPU Cluster
Server Class ID: gpu-training
Description: GPU Training Servers with 8x H100
Category: GPU
Device Type: [Select your server type]
Quantity: 32
GPUs per Server: 8
```

---

## Step 6: Add Switch Classes

**Switch Classes** define switch types. Quantities are **auto-calculated** based on server port demand.

### Add a Switch Class

1. In the plan detail page, click **Add Switch Class**
   (or use navigation: Hedgehog → Switch Classes → Add)

2. Fill in the form:
   - **Plan**: Select your plan
   - **Switch Class ID**: Unique identifier (e.g., "frontend-leaf")
   - **Description**: Human-readable name (e.g., "Frontend Leaf Switches")
   - **Fabric**: Select fabric type (Frontend, Backend, Out-of-Band)
   - **Hedgehog Role**: Select role (Spine, Server Leaf, Border Leaf, Virtual)
   - **Device Type (with Hedgehog Extension)**: Select the switch extension
   - **Uplink Ports per Switch**: Uplink port count (e.g., 4)
   - **MCLAG Pair**: Check if switches are deployed in pairs
   - **Override Quantity**: Optional manual override (leave blank for auto-calc)
   - **Notes**: Optional notes

3. Click **Create**

**Example: Frontend Leaf Switches**
```
Plan: Customer ABC - 128 GPU Cluster
Switch Class ID: frontend-leaf
Description: Frontend Leaf Switches
Fabric: Frontend
Hedgehog Role: Server Leaf
Device Type (with Hedgehog Extension): Celestica DS5000
Uplink Ports per Switch: 4
MCLAG Pair: No
Override Quantity: [leave blank]
```

**Note:** The **calculated_quantity** and **effective_quantity** will be populated when you run the recalculate action.

### Working with Switch Port Zones

Port zones belong to one switch class in one topology plan; they are not shared templates.

- From a plan: open the plan and use **Port zones** in the Switch Classes card
  (`Switch Port Zones` list filtered to that plan).
- From a switch class: **View all zones** opens that plan and switch class; **Add Port Zone**
  preselects the switch class and returns you to the switch class on Save or Cancel.
- From the sidebar: **Switch Port Zones** first shows *Select a topology plan*. Choose a plan
  (optionally a switch class and a zone-name search) and press **Apply**; **Clear** resets.
  Choose **All plans** for cross-plan administration. Nothing is remembered between visits.
- Rows show the owning Plan and Switch Class. You only see plans and zones your NetBox
  permissions allow; an invalid or inaccessible selection shows an error instead of rows.

---

## Step 7: Add Server Connections

**Connections** define how servers connect to switches.

### Add a Connection

1. From plan detail page, click **Add Server Connection** button in the Server Connections section
   (or use navigation: Hedgehog → Topology Plans → [Your Plan] and scroll to Server Connections)

2. Fill in the form:
   - **Server Class**: Select the server class
   - **Connection ID**: Unique identifier (e.g., "gpu-frontend")
   - **Connection Name**: Human-readable name (e.g., "Frontend Data")
   - **Ports per Connection**: Number of ports (e.g., 2)
   - **Speed**: Port speed in Gbps (e.g., 200)
   - **Hedgehog Connection Type**: Select type (unbundled, bundled, mclag, eslag)
   - **Distribution**: How ports spread across switches:
     - **same-switch**: All ports to same switch
     - **alternating**: Ports alternate between switches
     - **rail-optimized**: Specific rail assignment (requires Rail field)
   - **Target Switch Class**: Select destination switch class
   - **Rail**: Required only for rail-optimized distribution (e.g., 1-8 for GPU rails)
   - **Port Type**: data, ipmi, or pxe
   - **Notes**: Optional notes

3. Click **Create**

**Example: GPU Server Frontend Connection**
```
Server Class: gpu-training
Connection ID: gpu-frontend
Connection Name: Frontend Data Ports
Ports per Connection: 2
Speed: 200
Hedgehog Connection Type: unbundled
Distribution: alternating
Target Switch Class: frontend-leaf
Port Type: data
```

**Validation Rules:**
- **Rail field** is required when distribution is "rail-optimized"
- Rail field is optional for other distribution types (can be left blank)
- Target switch class must belong to the same plan

---

## Step 8: Calculate Design (Switch Quantities)

After adding server classes, switch classes, and connections, trigger the calculation engine.

**Calculate vs. Generate:** **Calculate design** updates the saved switch quantities only. It does
not create, update or delete NetBox devices, interfaces, cables or modules, and it does not mark
existing inventory as in sync. **Generate/Update Devices** (Step 9) is the separate action that
writes NetBox inventory; it also recalculates automatically first.

### Run Calculate design

1. Go to your **Topology Plan detail page**
2. In the **Actions** card, click **Calculate design**

   **Required Permission:** `netbox_hedgehog.change_topologyplan` on that plan (no DCIM
   permissions needed). The button is disabled while a generation job is queued or in progress.

3. You'll see a success message: "Recalculated N switch classes for plan '[Plan Name]'. ..." If some
   classes fail you'll see a "Partially calculated" warning plus one error per failed class; if
   nothing is calculable (for example only mesh classes) you'll see a "Nothing to calculate" notice.

4. Check the **Switch Classes** section - each switch class now shows:
   - **Calculated Quantity**: Auto-calculated based on port demand
   - **Override Quantity**: Your manual override (if set)
   - **Effective Quantity**: Calculated OR Override (whichever applies)

**What the calculation does:**
- Sums total ports needed across all server connections targeting each switch class
- Accounts for port breakout (4x200G from 800G native ports)
- Subtracts uplink ports from available capacity
- Ensures MCLAG pairs are even-numbered
- Saves results to `calculated_quantity` field

---

## Step 9: Generate NetBox Devices (Optional)

**New in DIET-011:** You can now generate actual NetBox Device objects from your topology plan. This creates real devices, interfaces, and cables in NetBox for visualization, IP planning, and pre-deployment validation.

### When to Use Generate

- **Pre-deployment validation**: Create devices to verify your design before deployment
- **IP planning**: Generate devices to allocate IP addresses in NetBox
- **Visualization**: Use NetBox's rack and device views to see your topology
- **Documentation**: Generate a complete NetBox inventory from your plan

**Note:** This is optional. You can still export YAML without generating devices.

### Run Generate

1. Go to your **Topology Plan detail page**
2. Click the **Generate Devices** button

   **Required Permission:** `netbox_hedgehog.change_topologyplan`

3. You'll see a **preview page** showing:
   - Number of devices to create (servers + switches)
   - Number of interfaces to create
   - Number of cables to create
   - Site name where devices will be created (default: "Hedgehog")
   - Warnings if plan is empty or incomplete

   The **Start Device Generation** confirmation shows pre-generation estimates, not guaranteed
   totals: devices (servers and switches), server-link endpoint interfaces and server-link cables.
   Server-link counts exclude switch-to-switch fabric links and unused interfaces created from
   device templates; the generated inventory is the source for complete counts.

4. Review the preview and click **Generate** to confirm

5. You'll see a success message: "Generation complete: created N devices, M interfaces, P cables"

6. Navigate to **Devices → Devices** in NetBox to see your generated infrastructure

### What Gets Created

**Devices:**
- One Device per server (based on server class quantity)
- One Device per switch (based on switch effective quantity)
- All devices are tagged with `hedgehog-generated`
- Devices have custom fields: `hedgehog_plan_id`, `hedgehog_class`, `hedgehog_fabric`, `hedgehog_role`
- Device status: `Planned`
- Device site: `Hedgehog` (auto-created if doesn't exist)

**Interfaces:**
- Server interfaces for each connection (e.g., `enp1s0f0`, `enp1s0f1`)
- Switch interfaces with breakout naming (e.g., `Ethernet1/1/1`, `Ethernet1/1/2`)
- Interface type: `Other`
- Interfaces are enabled by default

**Cables:**
- One Cable per server-to-switch connection
- Cables connect server interfaces to allocated switch ports
- Cables are tagged with `hedgehog-generated`
- Cables are properly terminated on both ends

### Fabric Connections

When generating devices, HNP automatically creates fabric connections between
leaf and spine switches.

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

**Validation:**
- Generation requires UPLINK zones on leaf switches
- Generation requires FABRIC zones on spine switches
- Missing zones will produce validation errors

### Native Wiring Validation

For current hhfab, switches referencing `default` need a `Fabric/default`
definition in the validation inputs. Supply the target Fabric definitions explicitly:

```bash
python manage.py validate_wiring_yaml <plan_id> --fabric-config /path/to/fabric.yaml --verbosity=2
```

Run this inside the NetBox container, following the contributor guide. The supplied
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
python manage.py validate_case_128gpu_pipeline --skip-setup --fabric-config /path/to/fabric.yaml --output-dir /tmp/128gpu-exports
```

It reports the context hash and each artifact hash. Without `--skip-setup`, this
command runs the existing case setup with `--clean --generate`; that requires an
explicitly authorized disposable/setup database. Invalid Fabric input is rejected
before setup or output creation. An unavailable hhfab produces a final `SKIPPED`,
not a native `PASS`. CI supplies its committed, test-only fixture by an explicit
path; its values are not deployment defaults or customer/workbook settings.

### Regeneration and Updates

If you modify your plan after generation, you can regenerate:

1. Go back to the **Topology Plan detail page**
2. Click **Generate Devices** again
3. The preview will show:
   - **"Previously generated"** section with counts from last generation
   - **"Plan has changed since last generation"** warning (if applicable)
   - New counts reflecting updated plan

4. Click **Generate** to confirm

**What happens during regeneration:**
- All previously generated devices, interfaces, and cables are **deleted**
- New objects are created based on the current plan
- This ensures NetBox always reflects your latest design

**⚠️ Warning:** Regeneration is destructive. Any manual changes to generated devices (IP addresses, rack assignments, etc.) will be lost. If you need to preserve customizations, use the "Export YAML" workflow instead.

### Example: Generated Topology

**Before Generation:**
- Plan: "Customer ABC - 128 GPU Cluster"
- 32x GPU servers
- 2x Frontend leaf switches (calculated)

**After Generation:**
- 32x Server devices (`gpu-training-001` through `gpu-training-032`)
- 2x Switch devices (`frontend-leaf-01`, `frontend-leaf-02`)
- 64x Server interfaces (32 servers × 2 ports each)
- 64x Switch interfaces (ports allocated sequentially)
- 64x Cables connecting servers to switches

You can now:
- Assign IP addresses to interfaces
- Place devices in racks
- Document power connections
- Export NetBox inventory
- Validate design before deployment

### Viewing Generated Objects

**Navigate to Generated Devices:**
1. Go to **Devices → Devices**
2. Filter by tag: `hedgehog-generated`
3. Or filter by custom field: `hedgehog_plan_id=[your plan ID]`

**View Topology:**
1. Click on any generated device
2. View its interfaces in the **Interfaces** tab
3. Click on an interface to see cable connections
4. Follow cable to see connected device

**View Cables:**
1. Go to **Devices → Cables**
2. Filter by tag: `hedgehog-generated`
3. See all server-to-switch connections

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

Note: a web server reload does not prove the background worker has refreshed its code, and
a fresh interpreter read does not attest the resident worker's loaded modules.

---

## Step 10: Export YAML Wiring Diagram

Once your plan is complete, export it as Hedgehog wiring YAML.

### Export the Plan

1. Go to your **Topology Plan detail page**
2. Click the **Export YAML** button

   **Required Permission:** `netbox_hedgehog.change_topologyplan`

   **Note:** Export automatically runs recalculation first to ensure quantities are current.

3. A file downloads with the name `[plan-name].yaml`

4. Open the file to see generated Connection CRDs

   **Port configuration is profile-dependent:** Switch CRDs list each port under `portBreakouts` (breakout-capable, e.g. `1x100G`) or `portSpeeds` (speed-only, e.g. `100G`) according to that port's capability in the bundled switch profile for the device type's `hedgehog_profile_name`, not the switch's overall native speed. For example, on the Celestica DS2000, E1/49 and E1/56 are breakout-capable while E1/50-55 are speed-only 100G. A requested split or speed that a speed-only port does not support fails the export instead of being altered. The profile used is the one emitted in the Switch CRD (the inventory device's profile). A breakout-capable port always exports under `portBreakouts` (for example `4x10G`), whatever its source speed. If the profile is not bundled or the port is not found in it, the previous speed-based behavior is used; if the bundled profile data cannot be read or parsed, the export fails with a visible error instead. This has been checked only against the DS2000 profile and covers no other profiles.

**Example YAML Output:**
```yaml
# Generated by Hedgehog NetBox Plugin - Topology Planner
# Plan: customer-abc-128-gpu-cluster
# Generated: 2024-12-21T10:30:00Z

apiVersion: wiring.githedgehog.com/v1beta1
kind: Connection
metadata:
  name: server--gpu-training-001--unbundled--frontend-leaf-01--frontend-data
  namespace: default
spec:
  unbundled:
    link:
      server:
        port: gpu-training-001/enp1s0f0
      switch:
        port: frontend-leaf-01/Ethernet1/1/1
---
apiVersion: wiring.githedgehog.com/v1beta1
kind: Connection
metadata:
  name: server--gpu-training-001--unbundled--frontend-leaf-02--frontend-data
  namespace: default
spec:
  unbundled:
    link:
      server:
        port: gpu-training-001/enp1s0f1
      switch:
        port: frontend-leaf-02/Ethernet1/1/1
---
# ... (hundreds more connections)
```

**What's included in the YAML:**
- Server-to-switch Connection CRDs for all servers
- Proper port naming based on breakout configuration
- Switch port allocation (no duplicate ports)
- Metadata with plan name and generation timestamp

**Not included in MVP:**
- MCLAG domain connections (post-MVP)
- Switch or Server CRDs (only Connection CRDs)
- YAML export for fabric connections (post-MVP)

---

## Common Workflows

### Update Server Quantity

1. Go to **Server Classes** list or plan detail
2. Click the server class name
3. Click **Edit**
4. Change the **Quantity** field
5. Click **Update**
6. Go back to plan detail and click **Calculate design** to update switch quantities

### Override Calculated Switch Quantity

If you need more (or fewer) switches than calculated:

1. Go to **Switch Classes** list or plan detail
2. Click the switch class name
3. Click **Edit**
4. Enter a value in **Override Quantity** field
5. Click **Update**
6. The **Effective Quantity** will now use your override instead of the calculation

### Delete a Plan

1. Go to plan detail page
2. Click **Delete** button
3. Confirm deletion

**Note:** Deleting a plan also deletes all associated server classes, switch classes, and connections.

---

## Permissions Summary

| Action | Required Permission |
|--------|---------------------|
| View plans, classes, reference data | `netbox_hedgehog.view_topologyplan` (and related) |
| Create/edit plans, classes | `netbox_hedgehog.add_*`, `netbox_hedgehog.change_*` |
| Recalculate switch quantities | `netbox_hedgehog.change_topologyplan` |
| Generate NetBox devices | `netbox_hedgehog.change_topologyplan` |
| Export YAML | `netbox_hedgehog.change_topologyplan` |
| Delete plans, classes | `netbox_hedgehog.delete_*` |
| View generated devices in NetBox | `dcim.view_device`, `dcim.view_interface`, `dcim.view_cable` |

Superusers have all permissions by default.

---

## Navigation Quick Reference

**Hedgehog Menu → Topology Planning (DIET):**
- **Topology Plans** - Main planning interface
- **Server Classes** - Server configuration groups
- **Switch Classes** - Switch configuration with auto-calc
- **Breakout Options** - Port breakout definitions
- **Device Type Extensions** - Hedgehog metadata for switches

**NetBox Core (outside plugin):**
- **Organization → Manufacturers** - Device vendors
- **Organization → Device Types** - Switch/server models
- **Device Types → [Select] → Interface Templates** - Port specifications

---

## Troubleshooting

### "No switches calculated" after recalculate

**Cause:** No server connections target the switch class, or all servers have quantity=0.

**Fix:**
1. Verify server class quantity > 0
2. Add connections that target the switch class
3. Run recalculate again

### "Permission denied" on Recalculate or Export

**Cause:** User lacks `change_topologyplan` permission.

**Fix:** Contact NetBox administrator to grant `netbox_hedgehog.change_topologyplan` permission.

### Export YAML is empty or has few connections

**Cause:**
- Server classes have quantity=0
- No connections defined
- No effective switch quantity (calculated=0 and no override)

**Fix:**
1. Check server class quantities
2. Add connections between server and switch classes
3. Run recalculate to ensure switch effective_quantity > 0

### "Rail is required for rail-optimized distribution"

**Cause:** Creating a connection with distribution="rail-optimized" but rail field is empty.

**Fix:** Enter a rail number (e.g., 1-8) in the Rail field.

### Cannot add DeviceTypeExtension - "Device type already has an extension"

**Cause:** Each DeviceType can only have one extension.

**Fix:** Edit the existing extension instead of creating a new one.

### Generate Devices button shows "No server classes defined" or "No switch classes defined"

**Cause:** The plan doesn't have both servers and switches configured.

**Fix:**
1. Add at least one server class with quantity > 0
2. Add at least one switch class
3. Add connections between them
4. Run recalculate to ensure switch quantities are populated
5. Try generate again

### "Permission denied" on Generate Devices

**Cause:** User lacks `change_topologyplan` permission.

**Fix:** Contact NetBox administrator to grant `netbox_hedgehog.change_topologyplan` permission.

### Generate creates too many or too few devices

**Cause:** Server quantities or switch effective quantities don't match expectations.

**Fix:**
1. Check server class quantities in the plan
2. Check switch class effective_quantity (should show after recalculate)
3. If switch effective_quantity is wrong, check connections and run recalculate
4. If you want different switch quantities, set override_quantity on switch class

### After regeneration, my IP assignments / rack assignments are gone

**Cause:** Regeneration deletes and recreates all devices. Manual customizations are lost.

**Fix:**
- This is expected behavior for the MVP
- If you need to preserve customizations, don't regenerate - use the plan as reference only
- Post-MVP will support update-in-place instead of full regeneration

### Plan shows "Plan has changed since last generation" but I didn't change anything

**Cause:** Something in the plan changed (server quantity, switch quantity, connections) since last generation.

**Fix:**
- Review what changed (check server quantities, switch effective_quantity)
- If plan is correct, regenerate to sync NetBox with the plan
- If you don't want to regenerate, you can ignore the warning

---

## What's Not in MVP

The following features are planned but not yet available:

- **Templates**: Pre-configured topology plan templates
- **MCLAG Domain Connections**: Automatic generation of peer-link and session CRDs
- **Fabric Connections**: Spine-to-leaf uplink generation in YAML export
- **Switch/Server CRDs**: Only Connection CRDs are generated in YAML
- **Bulk Import/Export**: CSV import of server/switch classes
- **Visualization**: Interactive topology diagram preview
- **Update-in-place Generation**: Regeneration currently deletes/recreates all devices
- **Custom Site Selection**: Generated devices currently go to "Hedgehog" site only

These will be added in future releases after MVP.

---

## Container Commands Reference

If you need to work with the plugin code or database directly:

```bash
# All commands run from /home/ubuntu/afewell-hh/netbox-docker/

# Access Django shell
docker compose exec netbox python manage.py shell_plus

# Run tests
docker compose exec netbox python manage.py test netbox_hedgehog.tests.test_topology_planning

# Create migrations (developers only)
docker compose exec netbox python manage.py makemigrations netbox_hedgehog

# Apply migrations (developers only)
docker compose exec netbox python manage.py migrate netbox_hedgehog

# View logs
docker compose logs -f netbox
```

---

## Next Steps

After completing this guide, you should be able to:
- ✅ Create and manage Device Types in NetBox
- ✅ Define breakout options and device type extensions
- ✅ Build topology plans with server and switch classes
- ✅ Auto-calculate switch requirements based on port demand
- ✅ Generate NetBox devices for visualization and pre-deployment validation
- ✅ Export Hedgehog wiring YAML for deployment

**Recommended Workflow:**
1. Create a topology plan with servers, switches, and connections
2. Recalculate switch quantities
3. Generate NetBox devices to visualize and validate the design
4. Assign IPs, document rack positions, review topology
5. Export YAML for actual Hedgehog deployment
6. (Optional) Regenerate devices if plan changes

For more details on the operational features (managing live Hedgehog fabrics), see:
- [Quick Start Guide](QUICK_START.md) - Fabric management and CRD sync
- [User Guide](USER_GUIDE.md) - Complete operational workflows

For API access to DIET features, see:
- [API Reference](API_REFERENCE.md) - REST API endpoints

---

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

**Document Version:** DIET-011 (December 2024)
**Plugin Version:** 0.2.0
**NetBox Version:** 4.0+
