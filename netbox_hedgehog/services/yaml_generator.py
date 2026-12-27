"""
YAML Generation Service for Topology Plans (DIET-139)

This service generates Hedgehog wiring diagram YAML from NetBox inventory
(Devices, Interfaces, Cables) created by device generation.

IMPORTANT: This is an inventory-based export that reads actual NetBox objects,
NOT a plan-based generator. Port names come from Interface.name (authoritative).
"""

import re
import hashlib
from typing import Dict, Any, List
from collections import Counter, defaultdict

_LOW_SPEED_THRESHOLD_GBPS = 100
# Native wiring metadata and referenced object names reserve one label character.
# Fabric v0.51.4 api/meta/validation.go: MaxNameLength = 62.
_MAX_CRD_NAME_LENGTH = 62
_PORT_CAPABILITY_CACHE: Dict[str, Dict[str, Dict[str, Any]]] = {}

# hhfab's own resource-name validation rejects names over 62 characters --
# one less than the DNS-1123 label standard's 63 -- confirmed live against
# the installed hhfab v0.51.4 binary: "invalid resource name: name ... is
# too long, must be <= 62 characters" (issue #776).
_MAX_CRD_NAME_LENGTH = 62
from django.core.exceptions import ValidationError
from dcim.models import Cable, Interface, Device

from ..models.topology_planning import TopologyPlan, DeviceTypeExtension
from ..choices import FabricClassChoices, ConnectionTypeChoices
from ._fabric_utils import (
    _device_fabric_class,
    _is_legacy_managed_switch_without_fabric,
    _is_managed_device,
    _is_surrogate_device,
)


class YAMLGenerator:
    """
    Generates Hedgehog wiring YAML from NetBox inventory (DIET-139).

    This is an inventory-based generator that reads from:
    - Devices (for role detection)
    - Interfaces (for port names with breakout suffixes)
    - Cables (for connections)

    All created by DeviceGenerator and tagged with hedgehog_plan_id.
    """

    def __init__(
        self,
        plan: TopologyPlan = None,
        fabric: str = None,
        plan_id: int = None,
        fabric_config: List[Dict[str, Any]] = None,
    ):
        """
        Initialize the YAML generator for a specific plan.

        Args:
            plan: TopologyPlan instance to generate YAML for
            fabric: Optional managed fabric name. When set, only CRDs for that
                fabric are emitted. When None, all discovered managed fabrics
                are included.
            plan_id: Optional plan PK (alternative to passing plan instance)
            fabric_config: Optional parsed Fabric CRD dictionaries to embed
                unchanged. With None, no target Fabric configuration is emitted.
                Supply context once: embedded here, or alongside context-free
                wiring during validation, never both.
        """
        if plan is None and plan_id is not None:
            plan = TopologyPlan.objects.get(pk=plan_id)
        self.plan = plan
        self.plan_id = plan.pk if plan is not None else plan_id
        self.fabric = fabric
        self.fabric_config = fabric_config
        # Precompute mesh switch class IDs from plan state for export classification.
        # This replaces the old hedgehog_topology_mode device custom field approach.
        from ..choices import TopologyModeChoices
        if self.plan is not None:
            self._mesh_switch_class_ids = frozenset(
                self.plan.switch_classes.filter(
                    topology_mode=TopologyModeChoices.MESH
                ).values_list('switch_class_id', flat=True)
            )
        else:
            self._mesh_switch_class_ids = frozenset()
        self._device_crd_names: Dict[int, str] = {}
        valid_fabrics = self._managed_fabric_names_from_inventory() or self._managed_fabric_names_from_plan()
        if fabric is not None and fabric not in valid_fabrics:
            raise ValueError(
                f"Invalid fabric '{fabric}'. Must be one of: {valid_fabrics}"
            )

    def generate(self) -> str:
        """
        Generate complete Hedgehog wiring YAML with all CRD types.

        CRD generation order matches Kubernetes/Hedgehog dependencies:
        1. Caller-supplied Fabrics, when provided
        2. Namespaces (VLANNamespace, IPv4Namespace)
        3. SwitchGroups (referenced by Switches)
        4. Switches (referenced by Connections)
        5. Servers (referenced by Connections)
        6. Connections (uses all above)

        Returns:
            YAML string containing all CRD types

        Raises:
            ValidationError: If cable topology or device configuration is invalid
        """
        import yaml

        from .rack_policy import require_pooled_plan

        if self.plan is not None:
            require_pooled_plan(self.plan)
        # Step 1: Generate foundational CRDs
        fabric_crds = self._generate_fabrics()
        vlannamespace_crds = self._generate_vlannamespaces()
        ipv4namespace_crds = self._generate_ipv4namespaces()

        # Step 2: Generate Switch CRDs first so we know which SwitchGroups are referenced.
        switch_crds = self._generate_switches()

        # Collect the group names referenced by the included Switch CRDs.
        # This is the canonical source of truth per the Phase 2 spec (#290):
        # only emit SwitchGroup CRDs for groups that appear in Switch.spec.groups.
        referenced_groups = {
            g
            for crd in switch_crds
            for g in crd.get('spec', {}).get('groups', [])
        }

        # Step 3: Generate SwitchGroup CRDs scoped to referenced groups only.
        switchgroup_crds = self._generate_switchgroups(referenced_groups)

        effective_fabrics = self._effective_managed_fabrics(allow_empty=True)
        managed_switch_ids = self._managed_switch_ids_for_fabrics(effective_fabrics)
        if not managed_switch_ids and self.fabric is None:
            managed_switch_ids = {
                device.id
                for device in self._plan_devices()
                if _is_legacy_managed_switch_without_fabric(device)
            }
        if not managed_switch_ids and not self._regular_server_ids_from_inventory() and self.fabric is None:
            raise ValueError("No managed fabrics found for plan; cannot generate managed wiring export.")
        surrogate_ids = self._surrogate_device_ids_from_inventory()
        # Regular servers with at least one managed-switch connection.
        # _get_server_ids_for_fabric() also picks up surrogates cabled to those switches.
        connected_server_ids = self._get_server_ids_for_fabric(managed_switch_ids)
        if self.fabric:
            # Fabric-scoped: include only servers/surrogates connected to this fabric's switches.
            # Do NOT union global surrogate_ids — surrogates on other fabrics must be excluded.
            server_filter_ids = connected_server_ids
        else:
            # Full-plan: surrogates always included (constraint #3 / DIET-254);
            # regular servers need at least one managed-switch connection.
            server_filter_ids = surrogate_ids | (connected_server_ids - surrogate_ids)
        server_crds = self._generate_servers(filter_ids=server_filter_ids)

        # Step 4: Generate connection CRDs (existing logic, refactored)
        connection_crds = self._generate_connection_crds()

        # Step 5: Combine and order all documents
        documents = (
            sorted(fabric_crds, key=lambda d: d['metadata']['name']) +
            sorted(vlannamespace_crds, key=lambda d: d['metadata']['name']) +
            sorted(ipv4namespace_crds, key=lambda d: d['metadata']['name']) +
            sorted(switchgroup_crds, key=lambda d: d['metadata']['name']) +
            sorted(switch_crds, key=lambda d: d['metadata']['name']) +
            sorted(server_crds, key=lambda d: d['metadata']['name']) +
            sorted(connection_crds, key=lambda d: d['metadata']['name'])
        )

        # Step 6: Build YAML with header
        # NOTE: hhfab validate is strict and treats '---' followed by comments as a document
        # For now, omit header comments to pass validation (can be added back after fixing hhfab parsing)
        header_comment = (
            f"# Generated by Hedgehog NetBox Plugin - Topology Planner (DIET-143)\n"
            f"# Plan: {self.plan.name}\n"
            f"# Customer: {self.plan.customer_name or 'N/A'}\n"
            f"# Source: NetBox Inventory (Devices, Interfaces, Cables)\n"
            f"# Total CRDs: {len(documents)}\n"
        )

        if not documents:
            return header_comment + "\n# No inventory found in NetBox for this plan\n"

        # Serialize each document separately with --- separator before each
        yaml_parts = []
        for doc in documents:
            yaml_str = yaml.dump(doc, default_flow_style=False, sort_keys=False)
            yaml_parts.append(f"---\n{yaml_str}")

        # Return documents without header comment (hhfab doesn't accept comments before CRDs)
        return "".join(yaml_parts)

    def _plan_devices(self):
        return Device.objects.filter(
            custom_field_data__hedgehog_plan_id=str(self.plan.pk)
        ).select_related('device_type', 'role')

    def _managed_fabric_names_from_plan(self) -> list[str]:
        return list(
            self.plan.switch_classes.filter(
                fabric_class=FabricClassChoices.MANAGED,
            ).exclude(
                fabric_name='',
            ).order_by(
                'fabric_name'
            ).values_list(
                'fabric_name',
                flat=True,
            ).distinct()
        )

    def _managed_fabric_names_from_inventory(self) -> list[str]:
        names = {
            (device.custom_field_data or {}).get('hedgehog_fabric')
            for device in self._plan_devices()
            if _is_managed_device(device) and (device.custom_field_data or {}).get('hedgehog_fabric')
        }
        return sorted(names)

    def _effective_managed_fabrics(self, allow_empty: bool = False) -> list[str]:
        effective_fabrics = [self.fabric] if self.fabric else (
            self._managed_fabric_names_from_inventory() or self._managed_fabric_names_from_plan()
        )
        if not effective_fabrics and not allow_empty:
            raise ValueError("No managed fabrics found for plan; cannot generate managed wiring export.")
        return effective_fabrics

    def _managed_switch_ids_for_fabrics(self, fabric_names: list[str]) -> set[int]:
        return {
            device.id
            for device in self._plan_devices()
            if _is_managed_device(device)
            and (device.custom_field_data or {}).get('hedgehog_fabric') in fabric_names
        }

    def _surrogate_device_ids_from_inventory(self) -> set[int]:
        return {
            device.id
            for device in self._plan_devices()
            if _is_surrogate_device(device)
        }

    def _regular_server_ids_from_inventory(self) -> set[int]:
        return {
            device.id
            for device in self._plan_devices()
            if device.role.slug == 'server'
        }

    def _cable_to_link_data(self, cable: Cable) -> tuple:
        """
        Extract connection type and link data from a NetBox Cable (DIET-139).

        Args:
            cable: Cable instance from NetBox inventory

        Returns:
            Tuple of (connection_type, link_data_dict)
            - connection_type: 'unbundled' or 'fabric'
            - link_data_dict: Contains device/interface info for the link

        Raises:
            ValidationError: If cable has invalid topology
        """
        # Validate cable terminations (NetBox 4.x returns lists, not querysets)
        a_terminations = cable.a_terminations if isinstance(cable.a_terminations, list) else list(cable.a_terminations.all())
        b_terminations = cable.b_terminations if isinstance(cable.b_terminations, list) else list(cable.b_terminations.all())

        # Check termination counts (single-termination only for MVP)
        if len(a_terminations) == 0 or len(b_terminations) == 0:
            raise ValidationError("Cable has missing terminations on one or both sides.")

        if len(a_terminations) > 1 or len(b_terminations) > 1:
            raise ValidationError(
                "Cable has multiple terminations on one side. Single-termination cables only."
            )

        # Check termination types (must be Interface objects)
        if not isinstance(a_terminations[0], Interface) or not isinstance(b_terminations[0], Interface):
            raise ValidationError("Cable terminations must be Interface objects.")

        iface_a = a_terminations[0]
        iface_b = b_terminations[0]

        # Get devices
        device_a = iface_a.device
        device_b = iface_b.device

        # Determine connection type and validate roles
        conn_type = self._determine_connection_type(device_a, device_b, cable.id)

        if conn_type == 'excluded':
            return ('excluded', {})

        if conn_type == 'unbundled':
            # Server-switch connection (server side is 'server' or 'surrogate' kind)
            if self._endpoint_kind(device_a) in ('server', 'surrogate'):
                server_device, server_iface = device_a, iface_a
                switch_device, switch_iface = device_b, iface_b
            else:
                server_device, server_iface = device_b, iface_b
                switch_device, switch_iface = device_a, iface_a

            return ('unbundled', {
                'server_device': server_device,
                'server_iface': server_iface,
                'switch_device': switch_device,
                'switch_iface': switch_iface,
            })

        elif conn_type == 'mesh':
            # Mesh switch-switch connection: deterministic ordering by device name
            if device_a.name <= device_b.name:
                leaf1_device, leaf1_iface = device_a, iface_a
                leaf2_device, leaf2_iface = device_b, iface_b
            else:
                leaf1_device, leaf1_iface = device_b, iface_b
                leaf2_device, leaf2_iface = device_a, iface_a

            return ('mesh', {
                'leaf1_device': leaf1_device,
                'leaf1_iface': leaf1_iface,
                'leaf2_device': leaf2_device,
                'leaf2_iface': leaf2_iface,
            })

        elif conn_type == 'fabric':
            # Switch-switch connection (fabric)
            # Deterministic ordering: leaf/border before spine
            role_a = device_a.role.slug
            role_b = device_b.role.slug

            # Determine leaf vs spine
            if role_a in ('leaf', 'border') and role_b == 'spine':
                leaf_device, leaf_iface = device_a, iface_a
                spine_device, spine_iface = device_b, iface_b
            elif role_b in ('leaf', 'border') and role_a == 'spine':
                leaf_device, leaf_iface = device_b, iface_b
                spine_device, spine_iface = device_a, iface_a
            else:
                # Both same role - alphabetical by device name
                if device_a.name < device_b.name:
                    leaf_device, leaf_iface = device_a, iface_a
                    spine_device, spine_iface = device_b, iface_b
                else:
                    leaf_device, leaf_iface = device_b, iface_b
                    spine_device, spine_iface = device_a, iface_a

            return ('fabric', {
                'leaf_device': leaf_device,
                'leaf_iface': leaf_iface,
                'spine_device': spine_device,
                'spine_iface': spine_iface,
            })

        else:
            raise ValidationError(f"Unknown connection type: {conn_type}")

    def _create_unbundled_crd(self, link_data: Dict[str, Any]) -> Dict[str, Any]:
        """
        Create unbundled Connection CRD from link data.

        Args:
            link_data: Dictionary with server_device, server_iface, switch_device, switch_iface

        Returns:
            Connection CRD dictionary
        """
        server_device = link_data['server_device']
        server_iface = link_data['server_iface']
        switch_device = link_data['switch_device']
        switch_iface = link_data['switch_iface']

        # Sanitize each segment separately so the '--unbundled--' separator survives.
        # _sanitize_name collapses consecutive hyphens, which would destroy the separator.
        # Real-world example: server-03-fe-nic-1--unbundled--leaf-01
        server_part = self._sanitize_name(f"{server_device.name}-{server_iface.name}")
        switch_part = self._sanitize_name(switch_device.name)
        crd_name = f"{server_part}--unbundled--{switch_part}"
        crd_name = self._bounded_crd_name(crd_name)

        return {
            'apiVersion': 'wiring.githedgehog.com/v1beta1',
            'kind': 'Connection',
            'metadata': {
                'name': crd_name,
                'namespace': 'default',
            },
            'spec': {
                'unbundled': {
                    'link': {
                        'server': {
                            'port': f"{self._device_crd_name(server_device)}/{server_iface.name}",
                        },
                        'switch': {
                            'port': f"{self._device_crd_name(switch_device)}/{switch_iface.name}",
                        },
                    },
                },
            },
        }

    def _create_fabric_crd(
        self,
        leaf_device: Device,
        spine_device: Device,
        links: List[Dict[str, Any]]
    ) -> Dict[str, Any]:
        """
        Create fabric Connection CRD aggregating multiple links (DIET-139).

        Args:
            leaf_device: Leaf switch device
            spine_device: Spine switch device
            links: List of link_data dicts for this leaf-spine pair

        Returns:
            Connection CRD dictionary with aggregated fabric links

        Note:
            IP addresses (leaf.ip, spine.ip) are NOT included in the wiring diagram.
            Hedgehog's hhfab utility automatically injects IP addresses during the
            fabric build process. This is the standard workflow - HNP does not assign IPs.
        """
        # Generate CRD name (based on real-world example: spine-02--fabric--border-leaf-01)
        crd_name = self._sanitize_name(
            f"{spine_device.name}--fabric--{leaf_device.name}"
        )

        # Build fabric links array (one entry per cable)
        # NOTE: No IP addresses - hhfab injects them automatically during build
        fabric_links = []
        for link_data in links:
            fabric_links.append({
                'leaf': {
                    'port': f"{self._device_crd_name(link_data['leaf_device'])}/{link_data['leaf_iface'].name}",
                },
                'spine': {
                    'port': f"{self._device_crd_name(link_data['spine_device'])}/{link_data['spine_iface'].name}",
                },
            })

        return {
            'apiVersion': 'wiring.githedgehog.com/v1beta1',
            'kind': 'Connection',
            'metadata': {
                'name': crd_name,
                'namespace': 'default',
            },
            'spec': {
                'fabric': {
                    'links': fabric_links,
                },
            },
        }

    def _create_mesh_crd(
        self,
        switch_a: Device,
        switch_b: Device,
        links: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """
        Create a mesh Connection CRD for a point-to-point switch pair (DIET-309).

        IPs are unconditionally omitted (DIET-311): hhfab uses an all-or-nothing
        hydration model; injecting mesh IPs while switch-level IPs are absent
        produces HydrationStatusPartial which hhfab validate rejects.

        Args:
            switch_a: First switch device (alphabetically first)
            switch_b: Second switch device
            links: List of pre-formatted mesh link entry dicts:
                   {'leaf1': {'port': 'switch-a/E1/1'}, 'leaf2': {'port': 'switch-b/E1/2'}}
                   IPs must NOT be included (DIET-311).

        Returns:
            Connection CRD dictionary with spec.mesh.links
        """
        crd_name = self._sanitize_name(f"mesh--{switch_a.name}--{switch_b.name}")

        mesh_link_entries = list(links)

        return {
            'apiVersion': 'wiring.githedgehog.com/v1beta1',
            'kind': 'Connection',
            'metadata': {
                'name': crd_name,
                'namespace': 'default',
            },
            'spec': {
                'mesh': {
                    'links': mesh_link_entries,
                },
            },
        }

    def _create_mclag_domain_crd(
        self,
        switch1_device: Device,
        switch2_device: Device,
        peer_links: List[Dict[str, Any]],
        session_links: List[Dict[str, Any]]
    ) -> Dict[str, Any]:
        """
        Create MCLAG Domain Connection CRD from peer and session links (Issue #151).

        Args:
            switch1_device: First MCLAG peer switch
            switch2_device: Second MCLAG peer switch
            peer_links: List of link_data dicts for peer links
            session_links: List of link_data dicts for session links

        Returns:
            Connection CRD dictionary with mclagDomain spec
        """
        # Generate CRD name (format: switch1--mclag-domain--switch2)
        # Use alphabetical ordering for deterministic names
        if switch1_device.name < switch2_device.name:
            crd_name = self._sanitize_name(
                f"{switch1_device.name}--mclag-domain--{switch2_device.name}"
            )
        else:
            crd_name = self._sanitize_name(
                f"{switch2_device.name}--mclag-domain--{switch1_device.name}"
            )
            # Swap for consistency
            switch1_device, switch2_device = switch2_device, switch1_device

        # Build peer links array
        peer_links_list = []
        for link_data in peer_links:
            if link_data['device_a'] == switch1_device:
                port1 = f"{self._device_crd_name(switch1_device)}/{link_data['iface_a'].name}"
                port2 = f"{self._device_crd_name(switch2_device)}/{link_data['iface_b'].name}"
            else:
                port1 = f"{self._device_crd_name(switch1_device)}/{link_data['iface_b'].name}"
                port2 = f"{self._device_crd_name(switch2_device)}/{link_data['iface_a'].name}"

            peer_links_list.append({
                'switch1': {'port': port1},
                'switch2': {'port': port2}
            })

        # Build session links array
        session_links_list = []
        for link_data in session_links:
            if link_data['device_a'] == switch1_device:
                port1 = f"{self._device_crd_name(switch1_device)}/{link_data['iface_a'].name}"
                port2 = f"{self._device_crd_name(switch2_device)}/{link_data['iface_b'].name}"
            else:
                port1 = f"{self._device_crd_name(switch1_device)}/{link_data['iface_b'].name}"
                port2 = f"{self._device_crd_name(switch2_device)}/{link_data['iface_a'].name}"

            session_links_list.append({
                'switch1': {'port': port1},
                'switch2': {'port': port2}
            })

        return {
            'apiVersion': 'wiring.githedgehog.com/v1beta1',
            'kind': 'Connection',
            'metadata': {
                'name': crd_name,
                'namespace': 'default',
            },
            'spec': {
                'mclagDomain': {
                    'peerLinks': peer_links_list,
                    'sessionLinks': session_links_list
                }
            }
        }

    def _get_switch_redundancy_type(self, switch_device: Device) -> str:
        """Return the redundancy_type string for a switch, or '' on any lookup failure.

        Falls back to '' (not mclag/eslag) when:
        - self.plan is None
        - hedgehog_class custom field is absent
        - no matching PlanSwitchClass exists in the DB
        """
        if self.plan is None:
            return ''
        hedgehog_class_id = switch_device.custom_field_data.get('hedgehog_class', '')
        if not hedgehog_class_id:
            return ''
        from ..models.topology_planning import PlanSwitchClass
        try:
            switch_class = PlanSwitchClass.objects.get(
                plan=self.plan,
                switch_class_id=hedgehog_class_id,
            )
            return switch_class.redundancy_type or ''
        except PlanSwitchClass.DoesNotExist:
            return ''

    def _create_mclag_crd(
        self,
        server_device: Device,
        switch1_device: Device,
        switch2_device: Device,
        links: List[Dict[str, Any]]
    ) -> Dict[str, Any]:
        """
        Create MCLAG Connection CRD for server with dual-homed MCLAG (Issue #151).

        Args:
            server_device: Server device
            switch1_device: First switch in MCLAG pair
            switch2_device: Second switch in MCLAG pair
            links: List of link_data dicts (must have exactly 2 links)

        Returns:
            Connection CRD dictionary with mclag spec
        """
        # Generate CRD name (format: server--mclag--switch1--switch2)
        # Use alphabetical ordering for switches
        if switch1_device.name < switch2_device.name:
            crd_name = self._sanitize_name(
                f"{server_device.name}--mclag--{switch1_device.name}--{switch2_device.name}"
            )
        else:
            crd_name = self._sanitize_name(
                f"{server_device.name}--mclag--{switch2_device.name}--{switch1_device.name}"
            )
            switch1_device, switch2_device = switch2_device, switch1_device

        # Build MCLAG links array
        mclag_links = []
        for link_data in links:
            server_iface = link_data['server_iface']
            switch_device = link_data['switch_device']
            switch_iface = link_data['switch_iface']

            mclag_links.append({
                'server': {
                    'port': f"{self._device_crd_name(server_device)}/{server_iface.name}"
                },
                'switch': {
                    'port': f"{self._device_crd_name(switch_device)}/{switch_iface.name}"
                }
            })

        return {
            'apiVersion': 'wiring.githedgehog.com/v1beta1',
            'kind': 'Connection',
            'metadata': {
                'name': crd_name,
                'namespace': 'default',
            },
            'spec': {
                'mclag': {
                    'links': mclag_links
                }
            }
        }

    def _create_eslag_crd(
        self,
        server_device: Device,
        links: List[Dict[str, Any]]
    ) -> Dict[str, Any]:
        """
        Create ESLAG Connection CRD for server with ESLAG redundancy (Issue #151).

        Args:
            server_device: Server device
            links: List of link_data dicts (2-4 links to different switches)

        Returns:
            Connection CRD dictionary with eslag spec
        """
        # Collect unique switch devices from links
        switch_names = sorted(set(link_data['switch_device'].name for link_data in links))

        # Generate CRD name (format: server--eslag--switch1--switch2--...)
        crd_name = self._sanitize_name(
            f"{server_device.name}--eslag--{('--').join(switch_names)}"
        )

        # Build ESLAG links array
        eslag_links = []
        for link_data in links:
            server_iface = link_data['server_iface']
            switch_device = link_data['switch_device']
            switch_iface = link_data['switch_iface']

            eslag_links.append({
                'server': {
                    'port': f"{self._device_crd_name(server_device)}/{server_iface.name}"
                },
                'switch': {
                    'port': f"{self._device_crd_name(switch_device)}/{switch_iface.name}"
                }
            })

        return {
            'apiVersion': 'wiring.githedgehog.com/v1beta1',
            'kind': 'Connection',
            'metadata': {
                'name': crd_name,
                'namespace': 'default',
            },
            'spec': {
                'eslag': {
                    'links': eslag_links
                }
            }
        }

    def _create_bundled_crd(
        self,
        server_device: Device,
        switch_device: Device,
        links: List[Dict[str, Any]]
    ) -> Dict[str, Any]:
        """
        Create Bundled Connection CRD for server with LACP bond to single switch (Issue #151).

        Args:
            server_device: Server device
            switch_device: Switch device
            links: List of link_data dicts (multiple links to same switch)

        Returns:
            Connection CRD dictionary with bundled spec
        """
        # Generate CRD name (format: server--bundled--switch)
        crd_name = self._sanitize_name(
            f"{server_device.name}--bundled--{switch_device.name}"
        )

        # Build bundled links array
        bundled_links = []
        for link_data in links:
            server_iface = link_data['server_iface']
            switch_iface = link_data['switch_iface']

            bundled_links.append({
                'server': {
                    'port': f"{self._device_crd_name(server_device)}/{server_iface.name}"
                },
                'switch': {
                    'port': f"{self._device_crd_name(switch_device)}/{switch_iface.name}"
                }
            })

        return {
            'apiVersion': 'wiring.githedgehog.com/v1beta1',
            'kind': 'Connection',
            'metadata': {
                'name': crd_name,
                'namespace': 'default',
            },
            'spec': {
                'bundled': {
                    'links': bundled_links
                }
            }
        }

    def _endpoint_kind(self, device: Device) -> str:
        """Classify a device endpoint for CRD routing (DIET-250).

        Returns:
            'managed_switch' - frontend/backend switch, appears in Switch CRDs
            'server'         - role='server' with no fabric, appears in Server CRDs
            'surrogate'      - oob-mgmt switch, appears as Server CRD surrogate
            'excluded'       - in-band-mgmt, network-mgmt, legacy-oob, or unrecognized
        """
        fabric_class = _device_fabric_class(device)
        if fabric_class == FabricClassChoices.MANAGED or _is_legacy_managed_switch_without_fabric(device):
            return 'managed_switch'
        if _is_surrogate_device(device):
            return 'surrogate'
        fabric = device.custom_field_data.get('hedgehog_fabric', '')
        if not fabric and device.role.slug == 'server':
            return 'server'
        return 'excluded'

    def _is_mesh_endpoint(self, device: Device) -> bool:
        """Return True if device belongs to a mesh switch class in the plan.

        Classification is derived from plan state (PlanSwitchClass.topology_mode),
        not from the deprecated hedgehog_topology_mode device custom field.
        """
        switch_class_id = device.custom_field_data.get('hedgehog_class', '')
        return switch_class_id in self._mesh_switch_class_ids

    def _determine_connection_type(self, device_a: Device, device_b: Device, cable_id: int) -> str:
        """
        Determine Hedgehog connection type from endpoint kinds (DIET-139, DIET-250).

        Args:
            device_a: First device
            device_b: Second device
            cable_id: Cable ID for logging

        Returns:
            'mesh'      for managed_switch↔managed_switch in explicit mesh fabric
            'unbundled' for server↔managed_switch
            'fabric'    for managed_switch↔managed_switch
            'excluded'  for all other combinations (silent skip — no ValidationError)
        """
        kind_a = self._endpoint_kind(device_a)
        kind_b = self._endpoint_kind(device_b)

        # server/surrogate↔managed_switch → unbundled
        if kind_a in ('server', 'surrogate') and kind_b == 'managed_switch':
            return 'unbundled'
        if kind_b in ('server', 'surrogate') and kind_a == 'managed_switch':
            return 'unbundled'

        if kind_a == 'server' and kind_b == 'server':
            raise ValidationError("Server-to-server connections are not supported. Expected server↔switch or switch↔switch.")

        # managed_switch↔managed_switch — check for mesh topology before fabric
        if kind_a == 'managed_switch' and kind_b == 'managed_switch':
            if self._is_mesh_endpoint(device_a) and self._is_mesh_endpoint(device_b):
                return 'mesh'
            return 'fabric'

        # Everything else (surrogate↔surrogate, server↔surrogate, server↔server, excluded) — silent skip
        return 'excluded'

    def _bounded_crd_name(self, name: str) -> str:
        """Bound a normalized identifier without discarding distinct long tails."""
        if len(name) <= _MAX_CRD_NAME_LENGTH:
            return name
        suffix = hashlib.sha256(name.encode('utf-8')).hexdigest()[:16]
        prefix_length = _MAX_CRD_NAME_LENGTH - len(suffix) - 1
        return f"{name[:prefix_length].rstrip('-')}-{suffix}"

    def _sanitize_name(self, name: str) -> str:
        """
        Sanitize a name to be DNS-label safe.

        DNS labels must:
        - Be lowercase
        - Contain only alphanumeric characters and hyphens
        - Start and end with alphanumeric characters
        - Fit hhfab's stricter 62-character object/reference limit

        Args:
            name: Name to sanitize

        Returns:
            DNS-label safe name
        """
        # Convert to lowercase
        sanitized = name.lower()

        # Replace any non-alphanumeric (except hyphens) with hyphens
        sanitized = re.sub(r'[^a-z0-9-]', '-', sanitized)

        # Collapse multiple consecutive hyphens
        sanitized = re.sub(r'-+', '-', sanitized)

        # Remove leading/trailing hyphens
        sanitized = sanitized.strip('-')

        return self._bounded_crd_name(sanitized)

    def _device_crd_name(self, device: Device) -> str:
        """Return the CRD name for a device from the pre-populated map, or fall back to sanitized name."""
        return self._device_crd_names.get(device.pk, self._sanitize_name(device.name))

    def _generate_unique_crd_name(self, device: Device, existing_names: set) -> str:
        """
        Generate unique DNS-1123 compliant name with collision avoidance.

        Strategy:
        1. Sanitize device name to DNS-1123 format
        2. If unique, use as-is
        3. If collision, append device PK for guaranteed uniqueness

        Args:
            device: NetBox Device object (need name and pk)
            existing_names: Set of already-used CRD names (mutated by this method)

        Returns:
            Unique DNS-1123 label (max 62 chars)

        Example:
            Device(name="Server_01", pk=123) → "server-01"
            Device(name="Server-01", pk=124) (collision) → "server-01-124"
        """
        sanitized = self._sanitize_name(device.name)

        # If unique, return as-is
        if sanitized not in existing_names:
            existing_names.add(sanitized)
            return sanitized

        # Collision detected - add device PK suffix for guaranteed uniqueness
        suffix = str(device.pk)
        unique_name = f"{sanitized}-{suffix}"

        # Keep the existing collision suffix within the native metadata bound.
        if len(unique_name) > _MAX_CRD_NAME_LENGTH:
            # Keep suffix intact, truncate base
            max_base = _MAX_CRD_NAME_LENGTH - len(suffix) - 1
            unique_name = f"{sanitized[:max_base]}-{suffix}"

        existing_names.add(unique_name)
        return unique_name

    def _fallback_boot_mac(self, device_name: str) -> str:
        """Generate a deterministic boot MAC for legacy inventory lacking the custom field."""
        hash_bytes = hashlib.sha256(device_name.encode()).digest()
        mac_bytes = bytes([0x02]) + hash_bytes[1:6]
        return ':'.join(f'{b:02x}' for b in mac_bytes)

    def _generate_port_configuration(
        self, switch_class: 'PlanSwitchClass', profile_name: str = None
    ) -> Dict[str, Dict[str, Any]]:
        """
        Generate port configuration for a switch class using hhfab-compatible key format.

        Grouped ports use portGroupSpeeds keyed by the source group name.
        Individual ports use 'E1/<port>' in portBreakouts (breakout-capable, e.g.
        '1x100G', '4x10G') or portSpeeds (speed-only, e.g. '100G') according to its
        capability in the bundled switch profile. Ports the profile does not resolve (or
        profiles that are not bundled) keep the legacy rule: breakouts whose source speed
        is below the low-speed threshold use portSpeeds, others portBreakouts.
        portAutoNegs is always empty.

        Args:
            switch_class: PlanSwitchClass instance
            profile_name: Profile to resolve capabilities from. _generate_switches passes
                the inventory device's profile (the one emitted in Switch.spec.profile);
                when None, the switch class's device type extension profile is used.

        Returns:
            Dict with keys: portBreakouts, portSpeeds, portGroupSpeeds, portAutoNegs

        Example output for fe-gpu-leaf (odd ports = 4x200G, even ports = 1x800G):
            {
                'portBreakouts': {'E1/1': '4x200g', 'E1/3': '4x200g', ...,
                                  'E1/2': '1x800G', 'E1/4': '1x800G', ...},
                'portSpeeds': {},
                'portAutoNegs': {}
            }
        """
        from ..models.topology_planning import SwitchPortZone

        port_breakouts = {}

        # Query all port zones for this switch class
        zones = SwitchPortZone.objects.filter(switch_class=switch_class).order_by('priority')

        port_speeds = {}
        group_speeds = {}

        def set_speed(port, cap, speed):
            group = cap.get('group')
            if group is None:
                port_speeds[f'E1/{port}'] = speed
                return
            previous = group_speeds.setdefault(group, speed)
            if previous != speed:
                raise ValidationError(
                    f"Switch class {switch_class.switch_class_id}: port group {group} "
                    f"cannot use both {previous} and {speed} (E1/{port})"
                )

        profile_name = profile_name or switch_class.device_type_extension.hedgehog_profile_name

        # Per-port capability from the bundled local profile source. Empty when the profile
        # is not bundled; ports absent from it are "unresolved" and keep the legacy rule.
        port_caps = self._load_port_capabilities(profile_name)

        def _speed_only_error(port, cap, detail):
            supported = ', '.join(sorted({s.upper() for s in cap['supported']}))
            return ValidationError(
                f"Switch class {switch_class.switch_class_id}: port E1/{port} is speed-only "
                f"in profile '{profile_name}' (supported speeds: {supported}); {detail}"
            )

        for zone in zones:
            # Parse port_spec to get list of physical ports
            # Formats: "1-32", "1-63:2" (odds), "2-64:2" (evens)
            ports = self._parse_port_spec(zone.port_spec)

            if zone.breakout_option:
                bo = zone.breakout_option
                # Normalise breakout_id to hhfab-canonical form: lowercase 'x', uppercase 'G'
                # e.g. "2x400g" -> "2x400G", "4x200g" -> "4x200G", "1x800g" -> "1x800G"
                breakout_id = bo.breakout_id.replace('g', 'G')
                requested = f"{bo.logical_speed}G"
                for port in ports:
                    key = f"E1/{port}"
                    cap = port_caps.get(key)
                    if cap and cap['kind'] == 'speed':
                        # Speed-only port (e.g. DS2000 E1/50-55): single-lane supported speed
                        # only; the request is never silently altered.
                        if bo.logical_ports != 1 or requested.upper() not in {
                            s.upper() for s in cap['supported']
                        }:
                            raise _speed_only_error(
                                port, cap, f"cannot apply breakout '{bo.breakout_id}'"
                            )
                        set_speed(port, cap, requested)
                    elif cap and cap['kind'] == 'breakout':
                        # Resolved breakout-capable port: always portBreakouts, independent of
                        # the legacy numeric threshold (e.g. 4x10G, 1x50G).
                        port_breakouts[key] = breakout_id
                    elif bo.from_speed < _LOW_SPEED_THRESHOLD_GBPS:
                        # Unresolved port, legacy rule: hhfab uses portSpeeds for low-speed
                        # profiles (e.g. SFP28-25G); bare speed string '25G', not '1x25G'.
                        port_speeds[key] = requested
                    else:
                        port_breakouts[key] = breakout_id
            else:
                # No breakout_option configured: emit native speed as 1x<N>G.
                native_speed = switch_class.device_type_extension.native_speed
                for port in ports:
                    cap = port_caps.get(f"E1/{port}")
                    if cap and cap['kind'] == 'speed':
                        speed_str = f"{native_speed}G"
                        if speed_str.upper() not in {s.upper() for s in cap['supported']}:
                            raise _speed_only_error(
                                port, cap, f"native {speed_str} is not supported"
                            )
                        set_speed(port, cap, speed_str)
                    else:
                        port_breakouts[f"E1/{port}"] = f"1x{native_speed}G"

        return {
            'portBreakouts': port_breakouts,
            'portSpeeds': port_speeds,
            'portGroupSpeeds': group_speeds,
            'portAutoNegs': {}
        }

    @staticmethod
    def _load_port_capabilities(profile_name) -> Dict[str, Dict[str, Any]]:
        """
        Resolve per-port capability ('speed' or 'breakout') for a switch profile from the
        bundled local Go sources in netbox_hedgehog/fabric_profiles/ (no network, no Go
        execution, no catalog writes).

        Returns {} only when the profile is genuinely not bundled (documented fallback:
        callers keep the legacy speed-based behaviour). Unreadable or unparsable matched
        profile data raises ValidationError (visible through the export view) and is never
        cached, so a later call can recover. An unreadable unrelated file is skipped while
        searching; if the profile is then not found, the failure is raised instead of
        being treated as "not bundled".
        """
        if not profile_name:
            return {}
        if profile_name in _PORT_CAPABILITY_CACHE:
            return _PORT_CAPABILITY_CACHE[profile_name]

        from pathlib import Path
        from ..utils.fabric_import import FabricProfileGoParser

        profile_dir = Path(__file__).resolve().parents[1] / 'fabric_profiles'
        name_re = re.compile(r'ObjectMeta:\s*kmetav1\.ObjectMeta\s*\{\s*Name:\s*"([^"]+)"')
        matched_file = None
        unreadable = []
        for go_file in sorted(profile_dir.glob('*.go')):
            try:
                match = name_re.search(go_file.read_text(encoding='utf-8'))
            except (OSError, UnicodeDecodeError) as exc:
                unreadable.append(f"{go_file.name}: {exc}")
                continue
            if match and match.group(1) == profile_name:
                matched_file = go_file
                break

        if matched_file is None:
            if unreadable:
                raise ValidationError(
                    f"Cannot resolve port capabilities for profile '{profile_name}': "
                    f"bundled profile files were unreadable ({'; '.join(unreadable)})"
                )
            _PORT_CAPABILITY_CACHE[profile_name] = {}
            return {}

        try:
            spec = FabricProfileGoParser().parse_profile_from_file(str(matched_file))['spec']
            caps: Dict[str, Dict[str, Any]] = {}
            for port_name, port in spec['ports'].items():
                profile = spec['port_profiles'].get(port.get('profile'))
                if not profile:
                    continue
                if 'breakout' in profile:
                    caps[port_name] = {'kind': 'breakout'}
                elif 'speed' in profile and profile['speed'].get('supported'):
                    caps[port_name] = {
                        'kind': 'speed',
                        'supported': profile['speed']['supported'],
                    }
                    if 'group' in port:
                        caps[port_name]['group'] = port['group']
        except Exception as exc:
            raise ValidationError(
                f"Cannot resolve port capabilities for profile '{profile_name}' from "
                f"{matched_file.name}: {exc}"
            ) from exc
        _PORT_CAPABILITY_CACHE[profile_name] = caps
        return caps

    def _parse_port_spec(self, port_spec: str) -> List[int]:
        """
        Parse port_spec string into list of port numbers.

        Formats:
        - "1-32" → [1, 2, 3, ..., 32]
        - "1-63:2" → [1, 3, 5, ..., 63] (odds)
        - "2-64:2" → [2, 4, 6, ..., 64] (evens)
        - "1,5,9-12" → [1, 5, 9, 10, 11, 12]

        Args:
            port_spec: Port specification string

        Returns:
            List of port numbers
        """
        ports = []

        # Split by comma for multiple ranges
        parts = port_spec.split(',')

        for part in parts:
            part = part.strip()

            # Check for range with step (e.g., "1-63:2")
            if ':' in part:
                range_part, step = part.split(':')
                step = int(step)
            else:
                range_part = part
                step = 1

            # Check for range (e.g., "1-32")
            if '-' in range_part:
                start, end = range_part.split('-')
                start, end = int(start), int(end)
                ports.extend(range(start, end + 1, step))
            else:
                # Single port
                ports.append(int(range_part))

        return sorted(ports)

    def _map_netbox_role_to_hedgehog(self, device: Device) -> str:
        """
        Map NetBox device role to Hedgehog switch role.

        Priority:
        1. If device.custom_field_data['hedgehog_role'] is set, use it
        2. Otherwise map from device.role.slug

        Args:
            device: NetBox Device object

        Returns:
            Hedgehog role name (spine, server-leaf, border-leaf, mixed-leaf, virtual-edge)
        """
        # First check if hedgehog_role is explicitly set in custom fields
        hedgehog_role = device.custom_field_data.get('hedgehog_role')
        if hedgehog_role:
            return hedgehog_role

        # Fall back to role slug mapping
        mapping = {
            'spine': 'spine',
            'leaf': 'server-leaf',
            'border': 'border-leaf',
        }
        return mapping.get(device.role.slug, 'server-leaf')

    def _generate_switches(self) -> List[Dict[str, Any]]:
        """
        Generate Switch CRDs from NetBox Devices with switch roles (Issue #151).

        Reads:
        - Device.name, Device.role
        - custom_field_data['boot_mac', 'hedgehog_class']
        - device_type.devicetypeextension.hedgehog_profile_name
        - PlanSwitchClass.groups, redundancy_type, redundancy_group

        Returns:
            List of Switch CRD dicts with spec: {role, profile, boot, groups, redundancy}
        """
        from ..models.topology_planning import PlanSwitchClass

        switch_crds = []
        existing_names = set()

        effective_fabrics = set(self._effective_managed_fabrics(allow_empty=True))
        switches = [
            switch for switch in self._plan_devices().order_by('id')
            if (
                (
                    _is_managed_device(switch)
                    and (
                        not effective_fabrics
                        or (switch.custom_field_data or {}).get('hedgehog_fabric') in effective_fabrics
                    )
                )
                or (_is_legacy_managed_switch_without_fabric(switch) and self.fabric is None)
            )
            and (switch.custom_field_data or {}).get('hedgehog_role', self._map_netbox_role_to_hedgehog(switch))
        ]

        for switch in switches:
            # Get unique CRD name (collision-safe)
            crd_name = self._generate_unique_crd_name(switch, existing_names)
            self._device_crd_names[switch.pk] = crd_name

            # Get profile name from device type extension
            try:
                device_type_ext = switch.device_type.hedgehog_metadata
                profile_name = device_type_ext.hedgehog_profile_name
                if not profile_name:
                    raise ValidationError(
                        f"Switch {switch.name} device type '{switch.device_type.model}' "
                        f"missing hedgehog_profile_name in DeviceTypeExtension"
                    )
            except DeviceTypeExtension.DoesNotExist:
                raise ValidationError(
                    f"Switch {switch.name} device type '{switch.device_type.model}' "
                    f"has no DeviceTypeExtension record"
                )

            # Get boot MAC from custom field
            boot_mac = switch.custom_field_data.get('boot_mac')
            if not boot_mac:
                boot_mac = self._fallback_boot_mac(switch.name)

            # Build base spec
            spec = {
                'role': self._map_netbox_role_to_hedgehog(switch),
                'profile': profile_name,
                'boot': {
                    'mac': boot_mac
                }
            }

            # Add MCLAG/ESLAG fields (Issue #151)
            # Read hedgehog_class custom field to look up PlanSwitchClass
            hedgehog_class_id = switch.custom_field_data.get('hedgehog_class')
            if hedgehog_class_id:
                try:
                    switch_class = PlanSwitchClass.objects.get(
                        plan=self.plan,
                        switch_class_id=hedgehog_class_id
                    )

                    # Add groups field.
                    # Prefer switch_class.groups (persisted); fall back to [redundancy_group]
                    # when groups is empty but redundancy_group is set. This covers the case
                    # where PlanSwitchClass was created without calling full_clean() (e.g.
                    # objects.create() with redundancy_type set directly), which bypasses the
                    # clean()-side auto-population of groups from redundancy_group.
                    effective_groups = switch_class.groups or (
                        [switch_class.redundancy_group] if switch_class.redundancy_group else []
                    )
                    if effective_groups:
                        spec['groups'] = effective_groups

                    # Add redundancy field (if redundancy_type is set)
                    if switch_class.redundancy_type:
                        spec['redundancy'] = {
                            'type': switch_class.redundancy_type
                        }
                        if switch_class.redundancy_group:
                            spec['redundancy']['group'] = switch_class.redundancy_group

                except PlanSwitchClass.DoesNotExist:
                    # hedgehog_class is set but doesn't match any PlanSwitchClass
                    # This is a data consistency error - log but continue
                    pass

            # Add port configuration fields (DIET-151)
            # Generate portBreakouts, portSpeeds, portAutoNegs from SwitchPortZone data
            if hedgehog_class_id:
                try:
                    switch_class = PlanSwitchClass.objects.get(
                        plan=self.plan,
                        switch_class_id=hedgehog_class_id
                    )
                    port_config = self._generate_port_configuration(
                        switch_class, profile_name=profile_name
                    )
                    if port_config['portBreakouts']:
                        spec['portBreakouts'] = port_config['portBreakouts']
                    if port_config['portSpeeds']:
                        spec['portSpeeds'] = port_config['portSpeeds']
                    if port_config['portGroupSpeeds']:
                        spec['portGroupSpeeds'] = port_config['portGroupSpeeds']
                    if port_config['portAutoNegs']:
                        spec['portAutoNegs'] = port_config['portAutoNegs']
                except PlanSwitchClass.DoesNotExist:
                    pass

            # MVP: Omit VTEPIP (Phase 2: VPC integration)
            # ecmp: omitted when empty (hhfab validate rejects empty ecmp: {} — issue #302)

            switch_crds.append({
                'apiVersion': 'wiring.githedgehog.com/v1beta1',
                'kind': 'Switch',
                'metadata': {
                    'name': crd_name,
                    'namespace': 'default'
                },
                'spec': spec
            })

        return switch_crds

    def _get_server_ids_for_fabric(self, managed_switch_ids: set) -> set:
        """Return the set of server device IDs connected to the given switch IDs via cables.

        Uses CableTermination to traverse cable endpoints without loading full Cable objects.
        A server is included if it has at least one cable whose opposite endpoint lands on
        one of the managed switches.

        Args:
            managed_switch_ids: set of Device PKs for the target-fabric switches

        Returns:
            set of Device PKs for servers with at least one connection to those switches
        """
        from django.contrib.contenttypes.models import ContentType
        from dcim.models import CableTermination

        interface_ct = ContentType.objects.get_for_model(Interface)

        # Interface IDs on the target-fabric switches
        switch_iface_ids = set(
            Interface.objects.filter(
                device_id__in=managed_switch_ids
            ).values_list('id', flat=True)
        )
        if not switch_iface_ids:
            return set()

        # Cable IDs where at least one end lands on a target-fabric switch interface
        cable_ids = set(
            CableTermination.objects.filter(
                termination_type=interface_ct,
                termination_id__in=switch_iface_ids,
            ).values_list('cable_id', flat=True)
        )
        if not cable_ids:
            return set()

        # Interface IDs on the OTHER ends of those cables (excluding the switch side)
        server_side_iface_ids = (
            CableTermination.objects.filter(
                cable_id__in=cable_ids,
                termination_type=interface_ct,
            ).exclude(
                termination_id__in=switch_iface_ids,
            ).values_list('termination_id', flat=True)
        )

        # Device IDs where endpoint is a regular server or an oob-mgmt surrogate
        return set(
            device.id
            for device in Device.objects.filter(
                interfaces__id__in=server_side_iface_ids,
            ).distinct().select_related('role')
            if device.role.slug == 'server' or _is_surrogate_device(device)
        )

    def _generate_servers(self, filter_ids=None) -> List[Dict[str, Any]]:
        """
        Generate Server CRDs from NetBox Devices with server role (DIET-173 Phase 5).

        Includes Module metadata (NIC ModuleTypes with transceiver attributes)
        for visibility and documentation purposes.

        NOTE: Server CRD spec includes:
        - description (optional)
        - profile (optional, not used in MVP)
        Server interfaces are NOT included in Server CRD spec.
        Interfaces are referenced via Connection CRDs (unbundled/bundled/mclag).

        Reads:
        - Device.name, Device.comments

        Returns:
            List of Server CRD dicts with spec: {description}
        """
        server_crds = []
        existing_names = set()

        servers = [
            device for device in self._plan_devices().order_by('id')
            if device.role.slug == 'server' or _is_surrogate_device(device)
        ]
        if filter_ids is not None:
            servers = [device for device in servers if device.id in filter_ids]

        for server in servers:
            # Get unique CRD name (collision-safe)
            crd_name = self._generate_unique_crd_name(server, existing_names)
            self._device_crd_names[server.pk] = crd_name

            # Build spec with description
            spec = {}
            if server.comments:
                spec['description'] = server.comments

            server_crds.append({
                'apiVersion': 'wiring.githedgehog.com/v1beta1',
                'kind': 'Server',
                'metadata': {
                    'name': crd_name,
                    'namespace': 'default'
                },
                'spec': spec
            })

        return server_crds

    def _name_independent_bonds(self, bonds, other_connections):
        """Keep unique legacy names. Disambiguate every member of a collision."""
        counts = Counter(doc['metadata']['name'] for doc in other_connections)
        counts.update(doc['metadata']['name'] for _, _, doc in bonds)
        reserved = set(counts)
        # The declaration is unique per server. Use its original spelling so
        # e.g. "bond_a" and "bond-a" remain distinct after name normalization.
        # Sort only to make secondary collisions independent of cable order.
        for server, connection_id, doc in sorted(bonds, key=lambda bond: bond[:2]):
            base = doc['metadata']['name']
            if counts[base] == 1:
                continue
            identity = f'{server}\0{connection_id}'
            suffix = hashlib.sha256(identity.encode()).hexdigest()[:16]
            candidate = self._bounded_crd_name(f'{base}-{suffix}')
            attempt = 0
            while candidate in reserved:
                attempt += 1
                candidate = self._bounded_crd_name(f'{base}-{suffix}-{attempt}')
            reserved.add(candidate)
            doc['metadata']['name'] = candidate

    def _generate_connection_crds(self) -> List[Dict[str, Any]]:
        """
        Generate Connection CRDs from NetBox Cables with MCLAG/ESLAG/bundled support (Issue #151).

        Routes cables to appropriate CRD types based on hedgehog_zone classification:
        - 'peer' + 'session' → mclagDomain
        - 'server' → mclag/eslag/bundled (grouped by server and connection ID)
        - fabric (switch↔switch, no zone) → fabric
        - unbundled (server↔switch, single link) → unbundled

        Returns:
            List of Connection CRD dicts (all types)
        """
        # Query cables from NetBox inventory (order by ID for determinism)
        cables = Cable.objects.filter(
            custom_field_data__hedgehog_plan_id=str(self.plan.pk)
        ).order_by('id')

        effective_fabrics = self._effective_managed_fabrics(allow_empty=True)
        _managed_switch_ids = self._managed_switch_ids_for_fabrics(effective_fabrics)
        if not _managed_switch_ids:
            _managed_switch_ids = {
                device.id
                for device in self._plan_devices()
                if _is_legacy_managed_switch_without_fabric(device) and self.fabric is None
            }
        if not _managed_switch_ids:
            return []

        def _endpoint_is_allowed(device: Device) -> bool:
            """Return True if device may appear in a Connection CRD endpoint.

            Uses _endpoint_kind() as the single classification authority (DIET-250).
            - managed_switch: allowed only if in the scoped _managed_switch_ids set
            - server: always allowed
            - surrogate: always allowed (oob-mgmt devices emit as Server CRD surrogates)
            - excluded: never allowed
            """
            kind = self._endpoint_kind(device)
            if kind == 'managed_switch':
                return device.id in _managed_switch_ids
            return kind in ('server', 'surrogate')

        # Classify cables by zone and topology
        mclag_domain_links = defaultdict(lambda: {'peer': [], 'session': []})  # (sw1, sw2) -> {peer: [...], session: [...]}
        server_links = defaultdict(list)  # (server_device, connection_id) -> [link_data]
        fabric_links_by_pair = defaultdict(list)  # (leaf, spine) -> [link_data]
        mesh_links_by_pair = defaultdict(list)  # (switch_a, switch_b) -> [link_data]
        unbundled_crds = []

        for cable in cables:
            try:
                # Validate termination shape through the shared parser first.
                conn_type, link_data = self._cable_to_link_data(cable)

                if conn_type == 'excluded':
                    continue

                if conn_type == 'unbundled':
                    device_a = link_data['server_device']
                    iface_a = link_data['server_iface']
                    device_b = link_data['switch_device']
                    iface_b = link_data['switch_iface']
                elif conn_type == 'mesh':
                    device_a = link_data['leaf1_device']
                    iface_a = link_data['leaf1_iface']
                    device_b = link_data['leaf2_device']
                    iface_b = link_data['leaf2_iface']
                else:
                    device_a = link_data['leaf_device']
                    iface_a = link_data['leaf_iface']
                    device_b = link_data['spine_device']
                    iface_b = link_data['spine_iface']

                # Skip cables that touch an unmanaged switch endpoint.
                # Servers are always allowed; peer/session/fabric-only cables between
                # managed switches are allowed; management-fabric cables are excluded.
                if not _endpoint_is_allowed(device_a) or not _endpoint_is_allowed(device_b):
                    continue

                # Get hedgehog_zone classification
                zone = cable.custom_field_data.get('hedgehog_zone', '').lower()

                # Route by zone
                if zone == 'peer':
                    # MCLAG domain peer link
                    switch_pair = tuple(sorted([device_a.name, device_b.name]))
                    mclag_domain_links[switch_pair]['peer'].append({
                        'device_a': device_a,
                        'device_b': device_b,
                        'iface_a': iface_a,
                        'iface_b': iface_b
                    })

                elif zone == 'session':
                    # MCLAG domain session link
                    switch_pair = tuple(sorted([device_a.name, device_b.name]))
                    mclag_domain_links[switch_pair]['session'].append({
                        'device_a': device_a,
                        'device_b': device_b,
                        'iface_a': iface_a,
                        'iface_b': iface_b
                    })

                elif zone == 'server':
                    # Server connection (mclag/eslag/bundled - determine later by grouping)
                    # Only handle regular server↔managed_switch; surrogate on zone='server' is excluded
                    kind_a = self._endpoint_kind(device_a)
                    kind_b = self._endpoint_kind(device_b)
                    if kind_a == 'server' and kind_b == 'managed_switch':
                        server_device, server_iface = device_a, iface_a
                        switch_device, switch_iface = device_b, iface_b
                    elif kind_b == 'server' and kind_a == 'managed_switch':
                        server_device, server_iface = device_b, iface_b
                        switch_device, switch_iface = device_a, iface_a
                    else:
                        continue  # surrogate on wrong zone, server↔surrogate, etc.

                    # Group by (server, connection_id) -- not just server --
                    # so two distinct PlanServerConnections on the same server
                    # that happen to land on the same switch are never merged
                    # into one bundled/mclag/eslag CRD. Cables predating this
                    # field (or hand-built in tests) carry '' and fall back to
                    # the old server-only grouping, unchanged.
                    connection_id = cable.custom_field_data.get('hedgehog_connection_id', '') or ''
                    declared_conn_type = cable.custom_field_data.get('hedgehog_conn_type', '') or ''
                    server_links[(server_device, connection_id)].append({
                        'server_iface': server_iface,
                        'switch_device': switch_device,
                        'switch_iface': switch_iface,
                        'conn_type': declared_conn_type,
                    })

                elif zone == 'oob':
                    # OOB management connection: managed_switch↔surrogate → unbundled CRD
                    # surrogate↔surrogate and server↔surrogate are silently excluded
                    kind_a = self._endpoint_kind(device_a)
                    kind_b = self._endpoint_kind(device_b)
                    if kind_a == 'managed_switch' and kind_b == 'surrogate':
                        link_data = {
                            'server_device': device_b, 'server_iface': iface_b,
                            'switch_device': device_a, 'switch_iface': iface_a,
                        }
                    elif kind_b == 'managed_switch' and kind_a == 'surrogate':
                        link_data = {
                            'server_device': device_a, 'server_iface': iface_a,
                            'switch_device': device_b, 'switch_iface': iface_b,
                        }
                    else:
                        continue  # surrogate↔surrogate, server↔surrogate, etc.
                    unbundled_crds.append(self._create_unbundled_crd(link_data))

                else:
                    # No explicit zone classification - use endpoint-kind-based detection
                    if conn_type == 'unbundled':
                        unbundled_crds.append(self._create_unbundled_crd(link_data))
                    elif conn_type == 'mesh':
                        switch_pair = tuple(sorted([device_a.name, device_b.name]))
                        mesh_links_by_pair[switch_pair].append(link_data)
                    elif conn_type == 'fabric':
                        device_pair = (link_data['leaf_device'], link_data['spine_device'])
                        fabric_links_by_pair[device_pair].append(link_data)

            except ValidationError as e:
                raise ValidationError(f"Cable {cable.id}: {str(e)}")

        # Generate MCLAG domain CRDs
        mclag_domain_crds = []
        for switch_pair, links in mclag_domain_links.items():
            # Get switch devices by name (sorted alphabetically), scoped to this plan
            switch1 = self._plan_devices().get(name=switch_pair[0])
            switch2 = self._plan_devices().get(name=switch_pair[1])

            mclag_domain_crds.append(self._create_mclag_domain_crd(
                switch1, switch2,
                links['peer'], links['session']
            ))

        # Generate server connection CRDs (mclag/eslag/bundled/unbundled)
        server_conn_crds = []
        bonds = []
        for (server_device, connection_id), links in server_links.items():
            declared_conn_type = links[0].get('conn_type', '')

            if declared_conn_type == ConnectionTypeChoices.UNBUNDLED:
                # Explicit unbundled intent always wins, even when every port
                # of this connection happens to land on the same switch
                # instance (e.g. distribution=same_switch, or alternating
                # with only one calculated switch). Placement on a shared
                # switch does not imply the operator wants an LACP bond --
                # only hedgehog_conn_type=bundled/mclag/eslag does.
                for ld in links:
                    server_conn_crds.append(self._create_unbundled_crd({
                        'server_device': server_device,
                        'server_iface': ld['server_iface'],
                        'switch_device': ld['switch_device'],
                        'switch_iface': ld['switch_iface'],
                    }))

            elif len(links) == 1:
                # Single link → unbundled (should be rare with zone='server')
                link_data = links[0]
                server_conn_crds.append(self._create_unbundled_crd({
                    'server_device': server_device,
                    'server_iface': link_data['server_iface'],
                    'switch_device': link_data['switch_device'],
                    'switch_iface': link_data['switch_iface'],
                }))

            elif len(links) == 2:
                # 2 links → check if same switch (bundled) or different switches (mclag)
                switch1 = links[0]['switch_device']
                switch2 = links[1]['switch_device']

                if switch1 == switch2:
                    # Same switch → bundled
                    doc = self._create_bundled_crd(server_device, switch1, links)
                    bonds.append((server_device.name, connection_id, doc))
                else:
                    # Different switches → mclag only when switch class declares mclag intent
                    if self._get_switch_redundancy_type(switch1) == 'mclag':
                        doc = self._create_mclag_crd(server_device, switch1, switch2, links)
                        bonds.append((server_device.name, connection_id, doc))
                    else:
                        for ld in links:
                            server_conn_crds.append(self._create_unbundled_crd({
                                'server_device': server_device,
                                'server_iface': ld['server_iface'],
                                'switch_device': ld['switch_device'],
                                'switch_iface': ld['switch_iface'],
                            }))

            elif len(links) > 2:
                # 3+ links → check if same switch (bundled) or multiple switches (eslag)
                unique_switches = set(link['switch_device'] for link in links)

                if len(unique_switches) == 1:
                    # All same switch → bundled
                    doc = self._create_bundled_crd(server_device, links[0]['switch_device'], links)
                    bonds.append((server_device.name, connection_id, doc))
                else:
                    # Multiple switches → eslag only when switch class declares eslag intent
                    if self._get_switch_redundancy_type(links[0]['switch_device']) == 'eslag':
                        doc = self._create_eslag_crd(server_device, links)
                        bonds.append((server_device.name, connection_id, doc))
                    else:
                        for ld in links:
                            server_conn_crds.append(self._create_unbundled_crd({
                                'server_device': server_device,
                                'server_iface': ld['server_iface'],
                                'switch_device': ld['switch_device'],
                                'switch_iface': ld['switch_iface'],
                            }))

        # Generate fabric CRDs
        fabric_crds = []
        for (leaf_device, spine_device), links in fabric_links_by_pair.items():
            fabric_crds.append(self._create_fabric_crd(leaf_device, spine_device, links))

        # Generate mesh CRDs
        mesh_crds = []
        for switch_pair, raw_links in mesh_links_by_pair.items():
            switch_a = self._plan_devices().get(name=switch_pair[0])
            switch_b = self._plan_devices().get(name=switch_pair[1])
            # Pre-format link_data into the mesh CRD link entry format (IPs omitted per DIET-311)
            formatted_links = [
                {
                    'leaf1': {'port': f"{self._device_crd_name(ld['leaf1_device'])}/{ld['leaf1_iface'].name}"},
                    'leaf2': {'port': f"{self._device_crd_name(ld['leaf2_device'])}/{ld['leaf2_iface'].name}"},
                }
                for ld in raw_links
            ]
            mesh_crds.append(self._create_mesh_crd(switch_a, switch_b, formatted_links))

        connections = mclag_domain_crds + server_conn_crds + unbundled_crds + fabric_crds + mesh_crds
        self._name_independent_bonds(bonds, connections)
        return connections + [doc for _, _, doc in bonds]

    def _generate_fabrics(self) -> List[Dict[str, Any]]:
        """Emit only caller-owned target configuration, without choosing ASNs.

        A context-free export describes inventory-derived wiring. Native
        validation of switches requires the caller's matching Fabric context,
        either embedded here or supplied alongside that wiring artifact.
        """
        return self.fabric_config if self.fabric_config is not None else []

    def _generate_vlannamespaces(self) -> List[Dict[str, Any]]:
        """
        Generate VLANNamespace CRDs for VLAN range allocation.

        MVP: Returns single "default" namespace with range 1000-2999.
        Future: Read from TopologyPlan.vlan_ranges or user configuration.

        Returns:
            List with one VLANNamespace CRD dict
        """
        return [{
            'apiVersion': 'wiring.githedgehog.com/v1beta1',
            'kind': 'VLANNamespace',
            'metadata': {
                'name': 'default',
                'namespace': 'default'
            },
            'spec': {
                'ranges': [
                    {'from': 1000, 'to': 2999}
                ]
            }
        }]

    def _generate_ipv4namespaces(self) -> List[Dict[str, Any]]:
        """
        Generate IPv4Namespace CRDs for IP subnet allocation.

        MVP: Returns single "default" namespace with 10.0.0.0/16 (matches production sample).
        Future: Read from TopologyPlan.ip_ranges or user configuration.

        Returns:
            List with one IPv4Namespace CRD dict
        """
        return [{
            'apiVersion': 'vpc.githedgehog.com/v1beta1',
            'kind': 'IPv4Namespace',
            'metadata': {
                'name': 'default',
                'namespace': 'default'
            },
            'spec': {
                'subnets': ['10.0.0.0/16']  # Match production sample
            }
        }]

    def _generate_switchgroups(self, referenced_group_names: set) -> List[Dict[str, Any]]:
        """
        Generate SwitchGroup CRDs for MCLAG/ESLAG redundancy groups (Issue #151, #330).

        A SwitchGroup CRD has an empty spec ({}) — it is a pure marker object.
        Switch membership is tracked via Switch CRD spec.groups, NOT in SwitchGroup.
        Therefore no PlanMCLAGDomain record is required: the group name from the
        referenced set is sufficient. Ingest-created plans (DS5000 L3MH and others)
        set redundancy_group on PlanSwitchClass without creating PlanMCLAGDomain rows;
        requiring a matching PlanMCLAGDomain hard-blocked their frontend wiring export.

        Args:
            referenced_group_names: The set of group names that appear in spec.groups of
                the Switch CRDs included in this export artifact.

        Returns:
            List of SwitchGroup CRD dicts with empty spec: {}
        """
        if not referenced_group_names:
            return []

        return [
            {
                'apiVersion': 'wiring.githedgehog.com/v1beta1',
                'kind': 'SwitchGroup',
                'metadata': {
                    'name': group_name,
                    'namespace': 'default'
                },
                'spec': {}  # Empty spec per authoritative schema
            }
            for group_name in sorted(referenced_group_names)
        ]


def generate_yaml_for_plan(
    plan: TopologyPlan,
    fabric: str = None,
    fabric_config: List[Dict[str, Any]] = None,
) -> str:
    """
    Convenience function to generate YAML for a topology plan (DIET-139).

    This function reads from NetBox inventory (Devices, Interfaces, Cables)
    created by DeviceGenerator, NOT from the plan's class/connection definitions.

    Args:
        plan: TopologyPlan instance
        fabric: Optional managed fabric-name scope. When set, only CRDs for
            that fabric are emitted. When None, all discovered managed fabrics
            are included.
        fabric_config: Optional list of parsed Fabric CRD dicts to embed
            without synthesizing deployment settings. See
            YAMLGenerator.__init__ / _generate_fabrics.

    Returns:
        YAML string containing CRDs from NetBox inventory

    Raises:
        ValidationError: If cable topology is invalid
        ValueError: If fabric is not a valid managed fabric name
    """
    generator = YAMLGenerator(plan, fabric=fabric, fabric_config=fabric_config)
    return generator.generate()
