"""
Device generation service for topology planning.

Creates NetBox Devices, Interfaces, and Cables from a TopologyPlan.
"""

import hashlib
import logging
import math
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Iterable

logger = logging.getLogger(__name__)

# A private rollback proof can witness one real ordinary generation. No
# observer is installed in normal use, and both pooled guards still apply.
_pooled_observer = ContextVar('pooled_observer', default=None)

# Several dcim fields this generator writes into are fixed-width
# VARCHARs; an unbounded name (e.g. a long server_class_id/
# switch_class_id slugged straight into the fallback naming scheme, or
# simply concatenated with a device name to build a "unique" serial)
# raises a hard DataError at save() -- confirmed live for Device.name
# (64) and Module.serial (50).
_MAX_DEVICE_NAME_LENGTH = 64
_MAX_MODULE_SERIAL_LENGTH = 50


def _truncate_for_field(value: str, max_length: int) -> str:
    """Truncate a generated value to fit a fixed-width DB column,
    preserving uniqueness via a content-hash suffix when truncation is
    needed (two different long values that share a prefix must not
    collapse to the same string -- same failure class already fixed for
    Connection CRD names in yaml_generator.py, issue #776).
    """
    if len(value) <= max_length:
        return value
    digest = hashlib.sha256(value.encode()).hexdigest()[:8]
    max_base = max_length - len(digest) - 1
    return f"{value[:max_base].rstrip('-')}-{digest}"


def _truncate_device_name(name: str) -> str:
    return _truncate_for_field(name, _MAX_DEVICE_NAME_LENGTH)

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils.text import slugify

from dcim.choices import DeviceStatusChoices, InterfaceTypeChoices, SiteStatusChoices
from dcim.models import Cable, Device, DeviceRole, Interface, Site
from extras.models import Tag

from netbox_hedgehog.choices import (
    FabricClassChoices,
    ConnectionDistributionChoices,
    DeviceCategoryChoices,
    HedgehogRoleChoices,
    PortTypeChoices,
    PortZoneTypeChoices,
    GenerationStatusChoices,
)
from netbox_hedgehog.models.topology_planning import (
    GenerationState,
    NamingTemplate,
    PlanServerConnection,
    PlanServerNIC,
    PlanSwitchClass,
    TopologyPlan,
)
from netbox_hedgehog.services.port_allocator import PortAllocatorV2
from netbox_hedgehog.services.port_specification import PortSpecification
from netbox_hedgehog.services.transceiver_bay_policy import (
    is_virtual_placeholder_module_type,
    is_virtual_placeholder_switch_device_type,
)
from netbox_hedgehog.services._fabric_utils import _is_managed_device
from netbox_hedgehog.utils.snapshot_builder import build_plan_snapshot

# Transceiver attribute dimensions swept pairwise at post-generation.
# Retained for backward-compat with tests that import/assert on _SWEEP_DIMS.
# The sweep loop itself now delegates to evaluate_xcvr_pair() (DIET-450).
_SWEEP_DIMS = ('cage_type', 'medium', 'connector', 'standard')

# Maps rule engine reason codes to the attribute dimension name used in mismatch_type.
# Only codes that produce a non-match outcome are listed.
_REASON_DIM = {
    'R_MEDIUM_MISMATCH': 'medium',
    'R_CAGE_MISMATCH': 'cage_type',
    'R_CONNECTOR_MISMATCH': 'connector',
}


@dataclass(frozen=True)
class GenerationResult:
    device_count: int
    interface_count: int
    cable_count: int


def render_inventory_name(template, site_slug, category, class_id, index, fabric='', role=''):
    """One renderer for a planned identity and the eventual NetBox object."""
    rack = category == DeviceCategoryChoices.RACK
    if template:
        name = template.render({
            'site': site_slug, 'class': class_id, 'category': category,
            'fabric': fabric or '', 'role': role or '', 'rack': index if rack else 0, 'index': index,
        })
    elif rack:
        name = f'{site_slug}-{slugify(class_id)}-rack-{index:02d}'
    elif category == DeviceCategoryChoices.SERVER:
        name = f'{slugify(class_id)}-{index:03d}'
    else:
        name = f'{slugify(class_id)}-{index:02d}'
    return name if rack else _truncate_device_name(name)


def inventory_template(plan, category):
    return (
        NamingTemplate.objects.filter(plan=plan, device_category=category).first()
        or NamingTemplate.objects.filter(plan__isnull=True, device_category=category).first()
    )


class DeviceGenerator:
    """
    Generate NetBox devices/interfaces/cables from a TopologyPlan.
    """

    DEFAULT_SITE_NAME = "Hedgehog"
    DEFAULT_SITE_SLUG = "hedgehog"
    DEFAULT_TAG_SLUG = "hedgehog-generated"
    DEFAULT_ROLE_COLOR = "9e9e9e"

    # DIET-607: fixed rack geometry, shared by preflight, creation, and the
    # position formula so all three stay consistent (never read a not-yet-
    # created Rack's defaults).
    DEFAULT_RACK_U_HEIGHT = 42
    DEFAULT_RACK_STARTING_UNIT = 1

    def __init__(self, plan: TopologyPlan, site: Site | None = None, logger=None):
        from .rack_policy import require_pooled_generation

        ready = require_pooled_generation(plan, allow_uncalculated=True)
        self.plan = plan
        self.site = site
        self.tag = None
        if ready:
            self._ensure_defaults()
        self.port_allocator = PortAllocatorV2()
        self.logger = logger

        self._device_cache: dict[str, Device] = {}
        self._interface_cache: dict[tuple[int, str], Interface] = {}
        self._rail_count_cache: dict[tuple[str, str], int] = {}  # (server_class_id, switch_class_id) -> total_rails
        # DIET-607 rack placement: server_class.pk -> list[Rack] (ordinal order).
        self._class_racks: dict[int, list] = {}
        # DIET-607 locality report accumulator, keyed
        # (server_class.pk, rack_index, switch.pk, zone.pk).
        self._locality_cells: dict[tuple, dict] = {}

    def _ensure_defaults(self):
        self.site = self.site or self._ensure_default_site()
        self.tag = self.tag or self._ensure_default_tag()

    def _cleanup_generated_objects(self) -> None:
        """
        Delete all previously generated objects for this plan.

        Order (DIET-607): locality rows -> Cables -> Devices -> Racks. Racks
        are deleted LAST because Device.rack is on_delete=PROTECT; devices must
        go first to release the protect. Locality rows hold no PROTECT targets
        and are deleted first for determinism. All deletions are plan-scoped.
        """
        from dcim.models import Cable, Rack
        from netbox_hedgehog.models.topology_planning import PlanLocalityRange
        from .rack_policy import require_pooled_generation

        require_pooled_generation(self.plan)
        plan_id = str(self.plan.pk)

        # 0) Locality report rows (plan-scoped; CASCADE FKs, no PROTECT targets).
        PlanLocalityRange.objects.filter(plan=self.plan).delete()

        # 1) Cables FIRST to avoid termination-protection issues.
        cables_to_delete = Cable.objects.filter(
            tags__slug=self.DEFAULT_TAG_SLUG,
            custom_field_data__hedgehog_plan_id=plan_id,
        )
        if cables_to_delete.count() > 0:
            cables_to_delete.delete()

        # 2) Devices (interfaces cascade). Releases Device.rack PROTECT.
        devices_to_delete = Device.objects.filter(
            tags__slug=self.DEFAULT_TAG_SLUG,
            custom_field_data__hedgehog_plan_id=plan_id,
        )
        if devices_to_delete.count() > 0:
            devices_to_delete.delete()

        # 3) Racks LAST (now free of plan devices). Plan-scoped via tag + CF.
        racks_to_delete = Rack.objects.filter(
            tags__slug=self.DEFAULT_TAG_SLUG,
            custom_field_data__hedgehog_plan_id=plan_id,
        )
        if racks_to_delete.count() > 0:
            racks_to_delete.delete()

    @staticmethod
    @contextmanager
    def _cached_custom_field_defaults():
        """
        Memoize NetBox CustomField default lookups for the duration of generation.

        NetBox's component instantiation path calls
        ``CustomField.objects.get_defaults_for_model(model)`` repeatedly for the
        same component models. That helper traverses ObjectType resolution and
        schema introspection on each call, which becomes a major cost multiplier
        for large virtual plans. Cache by model class within this run only.
        """
        from extras.models.customfields import CustomField
        from core.models import ObjectType
        from django.db import connection

        cf_manager_cls = type(CustomField.objects)
        original_cf = cf_manager_cls.get_defaults_for_model
        cf_cache: dict[type, dict] = {}

        ot_manager_cls = type(ObjectType.objects)
        original_ot = ot_manager_cls.get_for_model
        ot_cache: dict[tuple[type, bool], object] = {}

        introspection = connection.introspection
        original_table_names = introspection.table_names
        table_names_cache = None

        def cached_cf(manager_self, model):
            # NetBox calls get_defaults_for_model() with either a model class or a
            # model *instance* (features.py CustomFieldsMixin.save passes ``self``).
            # An unsaved instance is unhashable, so key the cache by class — custom
            # field defaults are per-model, never per-instance.  Mirrors cached_ot().
            key = model if isinstance(model, type) else model.__class__
            if key not in cf_cache:
                cf_cache[key] = original_cf(manager_self, model)
            return cf_cache[key]

        def cached_ot(manager_self, model, for_concrete_model=True):
            key = (model if isinstance(model, type) else model.__class__, for_concrete_model)
            if key not in ot_cache:
                ot_cache[key] = original_ot(manager_self, model, for_concrete_model=for_concrete_model)
            return ot_cache[key]

        def cached_table_names(cursor=None, include_views=False):
            nonlocal table_names_cache
            if table_names_cache is None:
                table_names_cache = original_table_names(cursor=cursor, include_views=include_views)
            return table_names_cache

        cf_manager_cls.get_defaults_for_model = cached_cf
        ot_manager_cls.get_for_model = cached_ot
        introspection.table_names = cached_table_names
        try:
            yield
        finally:
            cf_manager_cls.get_defaults_for_model = original_cf
            ot_manager_cls.get_for_model = original_ot
            introspection.table_names = original_table_names

    @transaction.atomic
    def generate_all(self) -> GenerationResult:
        """
        Generate devices, interfaces, and cables for the plan.
        Deletes any previously generated objects before creating new ones.

        Admission (#661): before any cleanup or write, explicitly SPINE_LEAF
        managed fabrics with one active spine class and an effective spine
        count S >= 2 are rejected with a ValidationError when a leaf class's
        declared logical uplinks cannot be split equally across all S spines
        or the per-spine fabric-port capacity would be exceeded. A rejected
        plan leaves previously generated inventory and GenerationState intact.
        """
        from .rack_policy import require_pooled_generation

        # A retained caller may still have prefetched the old local counts.
        # Generate and snapshot from a fresh plan, just like admission.
        self.plan = TopologyPlan.objects.get(pk=self.plan.pk)
        require_pooled_generation(self.plan)
        self._ensure_defaults()
        observer = _pooled_observer.get()
        if observer is not None:
            observer.start(self.plan)
        # #661 equal-spine admission: read-only, must run before cleanup/writes.
        self._preflight_equal_spine_admission()

        # Fail fast, before any writes or cleanup, if the plan's connection
        # distributions would over-subscribe a switch-port zone.  Otherwise the
        # exhaustion is only discovered deep inside the O(connections) write loop
        # (minutes in, everything rolled back), which reads as a hang (#598).
        self._preflight_zone_capacity()

        # DIET-607: validate rack placement (capacity/u_height/mixed-distribution)
        # and foreign occupants BEFORE any cleanup/writes, so a failure leaves the
        # prior generated state completely intact.
        self._preflight_rack_placement()

        # CAGE37 C05: pure mapped-NIC layout preflight before cleanup/writes.
        # Captures the immutable resolved layouts actually used for placement.
        self._preflight_nic_cage_layouts()

        # Reset per-run rack/locality accumulators.
        self._class_racks = {}
        self._locality_cells = {}

        with self._cached_custom_field_defaults():
            # Milestone 1: Starting device generation
            if self.logger:
                self.logger.info(f"Starting device generation for plan: {self.plan.name}")

            # Phase 1/6: Cleaning up old objects
            if self.logger:
                self.logger.info("Phase 1/6: Cleaning up previously generated objects")
            self._cleanup_generated_objects()

            devices = []
            interfaces = []
            cables = []

            # DIET-607: create opt-in racks before server devices so placement
            # can reference them.
            self._create_racks(devices)

            # Stage 2: missing-bay error accumulator.  Populated by
            # _create_nested_transceiver_module() and _create_switch_transceiver_module()
            # when a transceiver FK is set but the required ModuleBay is absent.
            self._bay_placement_errors: list = []

            # #445: Deduplication set for switch-side transceiver placement.
            # Keyed by (device.pk, cage_name) so that breakout child ports that
            # share a parent cage (e.g. E1/27/1 and E1/27/2 → cage E1/27) only
            # trigger one Module placement per physical cage per generation run.
            self._placed_switch_xcvr_bays: set[tuple[int, str]] = set()

            # CAGE37 C06: mapped server-optic dedup keyed by (NIC Module pk, cage).
            self._placed_mapped_optics: dict[tuple[int, str], object] = {}

            # Phase 2/6: Creating switch devices
            if self.logger:
                self.logger.info("Phase 2/6: Creating switch devices")
            switch_devices = self._create_switch_devices(devices)

            # Phase 3/6: Creating server devices
            if self.logger:
                self.logger.info("Phase 3/6: Creating server devices")
            server_devices = self._create_server_devices(devices)

            # Phase 4/6: Creating connections (interfaces and cables)
            if self.logger:
                self.logger.info("Phase 4/6: Creating interfaces and cables")
            interfaces, cables = self._create_connections(
                switch_devices,
                server_devices,
            )

            # DIET-607: persist the locality report accumulated during wiring.
            self._persist_locality_ranges()

            # Mesh connections are part of the same wiring phase.
            if self.logger:
                self.logger.info("Phase 4/6: Creating mesh connections (if any mesh-mode fabrics)")
            mesh_ifaces, mesh_cables = self._create_mesh_connections(self.plan, switch_devices)
            interfaces.extend(mesh_ifaces)
            cables.extend(mesh_cables)

            # Phase 5/6: Tagging and finalizing
            if self.logger:
                self.logger.info("Phase 5/6: Tagging objects and finalizing generation")
            self._tag_objects(devices, interfaces, cables)

            # Milestone 7a: Bay-placement hard-fail check (Stage 2, #345).
            # If any transceiver FK was set but the required ModuleBay was absent,
            # generation must not succeed.  Collected by placement helpers above.
            if self._bay_placement_errors:
                self._upsert_generation_state(
                    device_count=len(devices),
                    interface_count=len(interfaces),
                    cable_count=len(cables),
                    status=GenerationStatusChoices.FAILED,
                    mismatch_report={'bay_errors': self._bay_placement_errors},
                )
                return GenerationResult(
                    device_count=len(devices),
                    interface_count=len(interfaces),
                    cable_count=len(cables),
                )

            # Milestone 7b: Post-generation pairwise transceiver compatibility sweep (Stage 2).
            # Runs after all objects are created; collects all mismatches before failing.
            mismatches = self._run_compatibility_sweep()
            if mismatches:
                self._upsert_generation_state(
                    device_count=len(devices),
                    interface_count=len(interfaces),
                    cable_count=len(cables),
                    status=GenerationStatusChoices.FAILED,
                    mismatch_report={'mismatches': mismatches},
                )
                # Return result anyway so callers can inspect counts; status signals failure.
                return GenerationResult(
                    device_count=len(devices),
                    interface_count=len(interfaces),
                    cable_count=len(cables),
                )

            self._upsert_generation_state(
                device_count=len(devices),
                interface_count=len(interfaces),
                cable_count=len(cables),
            )

            if observer is not None:
                observer.finish(self.plan, devices, cables, self._class_racks)
            return GenerationResult(
                device_count=len(devices),
                interface_count=len(interfaces),
                cable_count=len(cables),
            )

    @classmethod
    def _ensure_default_site(cls) -> Site:
        site, _ = Site.objects.get_or_create(
            slug=cls.DEFAULT_SITE_SLUG,
            defaults={
                'name': cls.DEFAULT_SITE_NAME,
                'status': SiteStatusChoices.STATUS_ACTIVE,
            },
        )
        return site

    @classmethod
    def _ensure_default_tag(cls) -> Tag:
        tag, _ = Tag.objects.get_or_create(
            slug=cls.DEFAULT_TAG_SLUG,
            defaults={
                'name': cls.DEFAULT_TAG_SLUG,
                'color': cls.DEFAULT_ROLE_COLOR,
            },
        )
        return tag

    @classmethod
    def _ensure_role(cls, slug: str) -> DeviceRole:
        role, _ = DeviceRole.objects.get_or_create(
            slug=slug,
            defaults={
                'name': slug.replace('-', ' ').title(),
                'color': cls.DEFAULT_ROLE_COLOR,
            },
        )
        return role

    def _create_switch_devices(self, devices: list[Device]) -> dict[str, Device]:
        switch_devices: dict[str, Device] = {}

        for switch_class in self.plan.switch_classes.all():
            switch_role = self._resolve_switch_category(switch_class.hedgehog_role)
            role = self._ensure_role(switch_role)

            for index in range(switch_class.effective_quantity):
                name = self._render_device_name(
                    category=switch_role,
                    class_id=switch_class.switch_class_id,
                    index=index + 1,
                    fabric=switch_class.fabric_name or "",
                    role=switch_class.hedgehog_role or "",
                )
                device = Device(
                    name=name,
                    device_type=switch_class.device_type_extension.device_type,
                    role=role,
                    site=self.site,
                    status=DeviceStatusChoices.STATUS_PLANNED,
                )
                custom_fields = {
                    'hedgehog_plan_id': str(self.plan.pk),
                    'hedgehog_class': switch_class.switch_class_id,
                    'hedgehog_fabric': switch_class.fabric_name or "",
                    'hedgehog_fabric_class': switch_class.fabric_class or "",
                    'hedgehog_role': switch_class.hedgehog_role or "",
                    'boot_mac': self._generate_boot_mac(name),
                }
                device.custom_field_data = custom_fields
                device.save()
                devices.append(device)

                switch_devices[name] = device
                self._device_cache[name] = device

        return switch_devices

    def _create_server_devices(self, devices: list[Device]) -> dict[str, Device]:
        server_devices: dict[str, Device] = {}
        role = self._ensure_role(DeviceCategoryChoices.SERVER)

        for server_class in self.plan.server_classes.all():
            racks = self._class_racks.get(server_class.pk) or []
            spr = server_class.servers_per_rack
            u_height = getattr(server_class.server_device_type, 'u_height', 0) or 0
            for index in range(server_class.quantity):
                name = self._render_device_name(
                    category=DeviceCategoryChoices.SERVER,
                    class_id=server_class.server_class_id,
                    index=index + 1,
                )
                device = Device(
                    name=name,
                    device_type=server_class.server_device_type,
                    role=role,
                    site=self.site,
                    status=DeviceStatusChoices.STATUS_PLANNED,
                )
                # DIET-607: deterministic rack membership + optional U position.
                if racks and spr:
                    rack = racks[index // spr]
                    device.rack = rack
                    if not server_class.membership_only:
                        slot = index % spr
                        device.position = (
                            self.DEFAULT_RACK_U_HEIGHT - (slot + 1) * u_height + 1
                        )
                        device.face = 'front'
                device.custom_field_data = {
                    'hedgehog_plan_id': str(self.plan.pk),
                    'hedgehog_class': server_class.server_class_id,
                }
                device.save()
                devices.append(device)

                server_devices[name] = device
                self._device_cache[name] = device

        return server_devices

    # ------------------------------------------------------------------ #
    # DIET-607 rack placement + locality report
    # ------------------------------------------------------------------ #

    @staticmethod
    def _rack_enabled_classes(plan):
        return [
            sc for sc in plan.server_classes.all()
            if sc.place_in_racks and sc.servers_per_rack
        ]

    def _preflight_rack_placement(self) -> None:
        """Validate rack placement before any cleanup/writes (DIET-607).

        Hard-fails on: mixed distributions to one zone (I11), zero/negative
        u_height with positioned placement (I9), rack capacity over-subscription
        (I7), and — for EVERY pre-existing plan-generated rack scheduled for
        cleanup, regardless of the plan's current place_in_racks — a foreign
        (non-plan) occupant that would block PROTECT deletion (I10).
        """
        from dcim.models import Rack

        plan_id = str(self.plan.pk)

        # I10: foreign occupant in any rack we would delete during cleanup.
        # NOTE: a plain .exclude(custom_field_data__hedgehog_plan_id=plan_id)
        # misses devices whose JSON key is ABSENT (SQL NOT NULL -> NULL), which
        # is exactly the manual-device case; check in Python instead.
        for rack in Rack.objects.filter(
            tags__slug=self.DEFAULT_TAG_SLUG,
            custom_field_data__hedgehog_plan_id=plan_id,
        ):
            for occupant in rack.devices.all():
                if (occupant.custom_field_data or {}).get('hedgehog_plan_id') != plan_id:
                    raise ValidationError(
                        f"Rack '{rack.name}' contains non-plan device "
                        f"'{occupant.name}'; refusing to delete. Remove it before "
                        "regenerating."
                    )

        for server_class in self._rack_enabled_classes(self.plan):
            spr = server_class.servers_per_rack

            # I11: one distribution per zone for a rack-enabled class.
            zone_distributions: dict[int, set] = {}
            for conn in server_class.connections.all():
                zone_distributions.setdefault(conn.target_zone_id, set()).add(
                    conn.distribution
                )
            for zone_id, dists in zone_distributions.items():
                if len(dists) > 1:
                    raise ValidationError(
                        f"Rack-enabled class '{server_class.server_class_id}' has "
                        f"mixed distributions {sorted(dists)} targeting one zone; "
                        "a rack-placed class must use one distribution per zone."
                    )

            u_height = getattr(server_class.server_device_type, 'u_height', 0) or 0
            if not server_class.membership_only:
                # I9: positioned placement needs a positive-height device type.
                if u_height <= 0:
                    raise ValidationError(
                        f"Server class '{server_class.server_class_id}' uses device "
                        f"type '{server_class.server_device_type}' with u_height <= 0; "
                        "enable membership_only or choose a rackable device type."
                    )
                # I7: rack capacity.
                if spr * u_height > self.DEFAULT_RACK_U_HEIGHT:
                    raise ValidationError(
                        f"Rack capacity exceeded: {spr} servers x {u_height}U > "
                        f"{self.DEFAULT_RACK_U_HEIGHT}U for class "
                        f"'{server_class.server_class_id}'."
                    )

    def _create_racks(self, devices: list) -> None:
        """Create ceil(quantity/servers_per_rack) plan-scoped racks per opted-in
        class, with explicit geometry/status (DIET-607)."""
        from dcim.models import Rack
        from dcim.choices import RackStatusChoices

        for server_class in self._rack_enabled_classes(self.plan):
            spr = server_class.servers_per_rack
            rack_count = math.ceil(server_class.quantity / spr)
            racks = []
            for rack_index in range(rack_count):
                rack = Rack(
                    site=self.site,
                    name=self._render_rack_name(server_class, rack_index),
                    status=RackStatusChoices.STATUS_PLANNED,
                    u_height=self.DEFAULT_RACK_U_HEIGHT,
                    starting_unit=self.DEFAULT_RACK_STARTING_UNIT,
                )
                rack.custom_field_data = {'hedgehog_plan_id': str(self.plan.pk)}
                rack.save()
                rack.tags.add(self.tag)
                racks.append(rack)
            self._class_racks[server_class.pk] = racks

    def _render_rack_name(self, server_class, rack_index: int) -> str:
        """Dedicated rack-object name renderer (distinct from the device
        template's {rack} variable)."""
        return render_inventory_name(
            self._get_naming_template(DeviceCategoryChoices.RACK), self.site.slug,
            DeviceCategoryChoices.RACK, server_class.server_class_id, rack_index,
        )

    def _record_locality(self, *, server_class, server_index, switch_device,
                         zone, distribution, alloc_seq, logical_name,
                         physical_port, switch_instances, total_rails,
                         servers_per_domain) -> None:
        spr = server_class.servers_per_rack
        rack_index = server_index // spr
        key = (server_class.pk, rack_index, switch_device.pk, zone.pk)
        cell = self._locality_cells.get(key)
        if cell is None:
            cell = {
                'server_class': server_class,
                'rack_index': rack_index,
                'switch': switch_device,
                'zone': zone,
                'distribution': distribution,
                'entries': [],  # (alloc_seq, logical_name, physical_port, server_index)
                'total_servers': server_class.quantity,
                'num_switches': len(switch_instances),
                'total_rails': total_rails,
                'servers_per_domain': servers_per_domain,
            }
            self._locality_cells[key] = cell
        cell['entries'].append((alloc_seq, logical_name, physical_port, server_index))

    def _persist_locality_ranges(self) -> None:
        from netbox_hedgehog.models.topology_planning import PlanLocalityRange

        plan_id = str(self.plan.pk)
        rows = []
        for cell in self._locality_cells.values():
            # Same-plan provenance guard (DIET-607 correction 6).
            sc = cell['server_class']
            switch = cell['switch']
            zone = cell['zone']
            if sc.plan_id != self.plan.pk:
                raise ValidationError("Locality row server_class belongs to another plan.")
            if zone.switch_class.plan_id != self.plan.pk:
                raise ValidationError("Locality row zone belongs to another plan.")
            if (switch.custom_field_data or {}).get('hedgehog_plan_id') != plan_id:
                raise ValidationError("Locality row switch is not plan-generated.")

            entries = sorted(cell['entries'], key=lambda e: e[0])
            logical_sequence = [e[1] for e in entries]
            physical_sequence = [e[2] for e in entries]
            ordinals = [e[3] for e in entries]
            rows.append(PlanLocalityRange(
                plan=self.plan,
                server_class=sc,
                rack=self._class_racks[sc.pk][cell['rack_index']],
                switch=switch,
                zone=zone,
                rack_index=cell['rack_index'],
                distribution=cell['distribution'],
                alloc_seq_start=entries[0][0],
                alloc_seq_end=entries[-1][0],
                server_ordinal_start=min(ordinals),
                server_ordinal_end=max(ordinals),
                logical_name_first=logical_sequence[0],
                logical_name_last=logical_sequence[-1],
                logical_sequence=logical_sequence,
                physical_sequence=physical_sequence,
                physical_ports_distinct=sorted(set(physical_sequence)),
                port_count=len(entries),
                spans_boundary=self._rack_spans_boundary(cell),
            ))
        if rows:
            PlanLocalityRange.objects.bulk_create(rows)

    def _rack_spans_boundary(self, cell) -> bool:
        """True iff the rack's full ordinal range crosses an ordinal-partition
        boundary of the distribution (same-switch group / rail domain). False
        for alternating and rail capacity-sharing (no ordinal partition)."""
        sc = cell['server_class']
        spr = sc.servers_per_rack
        rack_index = cell['rack_index']
        lo = rack_index * spr
        hi = min((rack_index + 1) * spr, cell['total_servers']) - 1
        if hi <= lo:
            return False
        dist = cell['distribution']

        if dist == ConnectionDistributionChoices.SAME_SWITCH:
            return (
                self._same_switch_group_index(lo, cell['total_servers'], cell['num_switches'])
                != self._same_switch_group_index(hi, cell['total_servers'], cell['num_switches'])
            )
        if dist == ConnectionDistributionChoices.RAIL_OPTIMIZED:
            total_rails = cell['total_rails']
            num_switches = cell['num_switches']
            spd = cell['servers_per_domain']
            # Domain-based partitioning only when num_switches >= total_rails.
            if total_rails and num_switches >= total_rails and spd:
                return (lo // spd) != (hi // spd)
            return False  # capacity-sharing: no ordinal partition
        return False  # alternating and any other: no ordinal partition

    @staticmethod
    def _same_switch_group_index(server_index, total_servers, num_switches) -> int:
        """Mirror _select_switch_instance same-switch grouping to find the
        switch (group) index a given ordinal falls in."""
        if num_switches <= 1 or not total_servers:
            return 0
        base = total_servers // num_switches
        extra = total_servers % num_switches
        lower = 0
        for switch_index in range(num_switches):
            size = base + (1 if switch_index < extra else 0)
            upper = lower + size
            if server_index < upper:
                return switch_index
            lower = upper
        return num_switches - 1

    def _create_connections(
        self,
        switch_devices: dict[str, Device],
        server_devices: dict[str, Device],
    ) -> tuple[list[Interface], list[Cable]]:
        interfaces: list[Interface] = []
        cables: list[Cable] = []

        for server_class in self.plan.server_classes.all():
            for server_index in range(server_class.quantity):
                server_name = self._render_device_name(
                    category=DeviceCategoryChoices.SERVER,
                    class_id=server_class.server_class_id,
                    index=server_index + 1,
                )
                server_device = server_devices[server_name]

                # Two-pass NIC-first generation (DIET-294):
                # Pass 1: create one Module per PlanServerNIC that has at least one connection.
                # NICs with no connections are skipped (no physical module installed).
                used_nic_pks = set(
                    server_class.connections.values_list('nic_id', flat=True).distinct()
                )
                nic_to_module: dict[int, object] = {}  # nic.pk → Module
                for nic_def in server_class.nics.select_related('module_type').filter(pk__in=used_nic_pks):
                    module = self._create_module_for_nic(
                        device=server_device,
                        nic_def=nic_def,
                    )
                    nic_to_module[nic_def.pk] = module

                # Pass 2: wire connections using the already-created modules.
                for connection_def in server_class.connections.select_related(
                    'nic', 'target_zone', 'target_zone__switch_class'
                ).all():
                    zone = connection_def.target_zone
                    switch_class = zone.switch_class
                    switch_instances = self._get_switch_instances(
                        switch_class,
                        switch_devices,
                    )
                    if not switch_instances:
                        raise ValidationError(
                            f"No switch instances available for {switch_class.switch_class_id}."
                        )

                    # Pre-calculate total_rails and servers_per_domain for rail-optimized connections
                    total_rails = None
                    servers_per_domain = None
                    if connection_def.distribution == ConnectionDistributionChoices.RAIL_OPTIMIZED:
                        total_rails = self._get_total_rails_for_target(
                            server_class,
                            zone,
                        )
                        num_sw = len(switch_instances)
                        if total_rails and num_sw >= total_rails:
                            # Domain-based: compute how many servers fit in one first-hop rail domain.
                            # Each domain has total_rails switches (one per rail); each switch serves
                            # zone_capacity / ports_per_connection servers for its rail.
                            zone_capacity = self.port_allocator.capacity_for_zone(zone)
                            ppc = connection_def.ports_per_connection or 1
                            servers_per_domain = max(1, zone_capacity // ppc)

                    module = nic_to_module.get(connection_def.nic_id)
                    if module is None:
                        raise ValidationError(
                            f"No Module found for NIC pk={connection_def.nic_id} "
                            f"on server device {server_device.name}. "
                            "Ensure Pass 1 created the module correctly."
                        )

                    for port_index in range(connection_def.ports_per_connection):
                        switch_device = self._select_switch_instance(
                            switch_instances,
                            connection_def.distribution,
                            server_index,
                            port_index,
                            rail=connection_def.rail,
                            total_rails=total_rails,
                            servers_per_domain=servers_per_domain,
                            total_servers=server_class.quantity,
                        )
                        switch_port = self.port_allocator.allocate(
                            switch_device.name,
                            zone,
                            1,
                        )[0]

                        # DIET-607: record locality for rack-enabled classes.
                        # alloc_seq = the per-(switch,zone) cursor index of this
                        # port = cursor-after-allocate minus one.
                        if server_class.place_in_racks and server_class.servers_per_rack:
                            alloc_seq = self.port_allocator._cursors[
                                (switch_device.name, zone.pk)
                            ] - 1
                            self._record_locality(
                                server_class=server_class,
                                server_index=server_index,
                                switch_device=switch_device,
                                zone=zone,
                                distribution=connection_def.distribution,
                                alloc_seq=alloc_seq,
                                logical_name=switch_port.name,
                                physical_port=switch_port.physical_port,
                                switch_instances=switch_instances,
                                total_rails=total_rails,
                                servers_per_domain=servers_per_domain,
                            )

                        switch_interface = self._get_or_create_interface(
                            device=switch_device,
                            name=switch_port.name,
                            interfaces=interfaces,
                            custom_fields={
                                'hedgehog_plan_id': str(self.plan.pk),
                                'hedgehog_zone': zone.zone_name,
                                'hedgehog_physical_port': switch_port.physical_port,
                                'hedgehog_breakout_index': switch_port.breakout_index,
                            },
                            interface_type=self._speed_to_interface_type(connection_def.speed),
                        )

                        # DIET-334 Stage 2: place switch-side transceiver Module.
                        self._create_switch_transceiver_module(
                            switch_device, switch_port.name, zone
                        )

                        # Get server interface from Module using port_index (DIET-294 NIC-first)
                        actual_port_index = connection_def.port_index + port_index

                        # DIET-334 Stage 2: place server-side transceiver per wired port.
                        # Called inside the per-port loop so multi-port connections
                        # (ports_per_connection > 1) get one Module per physical port.
                        xcvr_module = self._create_nested_transceiver_module(
                            server_device, module, connection_def,
                            actual_port_index=actual_port_index,
                        )

                        server_interface = self._get_module_interface_by_port_index(
                            device=server_device,
                            module=module,
                            port_index=actual_port_index,
                        )

                        # NOTE: server-side interfaces are NOT added to `interfaces` list.
                        # interface_count and hedgehog-generated tag are switch-side only.

                        cable = Cable(
                            a_terminations=[server_interface],
                            b_terminations=[switch_interface],
                        )
                        cable.custom_field_data = {
                            'hedgehog_plan_id': str(self.plan.pk),
                            # yaml_generator._generate_connection_crds() groups
                            # server cables by this field to detect mclag/eslag/
                            # bundled vs. unbundled (DIET-139/#151); without it
                            # every server cable silently falls back to a plain
                            # unbundled CRD regardless of redundancy_type.
                            'hedgehog_zone': zone.zone_type,
                            # Carry the declared connection identity and type
                            # through to export so yaml_generator can (a) keep
                            # distinct PlanServerConnections on the same server
                            # from being merged just because they share a
                            # switch, and (b) honor an explicitly 'unbundled'
                            # connection even when its ports happen to land on
                            # the same switch instance, instead of silently
                            # upgrading it to a bundled/LACP CRD based on
                            # topology alone.
                            'hedgehog_connection_id': connection_def.connection_id,
                            'hedgehog_conn_type': connection_def.hedgehog_conn_type,
                        }
                        cable.save()
                        cables.append(cable)

        fabric_interfaces, fabric_cables = self._create_fabric_connections(switch_devices)
        interfaces.extend(fabric_interfaces)
        cables.extend(fabric_cables)

        surr_interfaces, surr_cables = self._create_surrogate_uplink_connections(switch_devices)
        interfaces.extend(surr_interfaces)
        cables.extend(surr_cables)

        peer_interfaces, peer_cables = self._create_peer_zone_uplink_connections(switch_devices)
        interfaces.extend(peer_interfaces)
        cables.extend(peer_cables)

        return interfaces, cables

    def _create_fabric_connections(
        self,
        switch_devices: dict[str, Device],
    ) -> tuple[list[Interface], list[Cable]]:
        interfaces: list[Interface] = []
        cables: list[Cable] = []

        if not switch_devices:
            return interfaces, cables

        switch_classes = {
            switch_class.switch_class_id: switch_class
            for switch_class in self.plan.switch_classes.all()
        }

        for fabric in self._managed_fabric_names_from_plan():
            leaves = [
                device
                for device in switch_devices.values()
                if device.custom_field_data.get('hedgehog_fabric') == fabric
                and _is_managed_device(device)
                and device.custom_field_data.get('hedgehog_role')
                in (HedgehogRoleChoices.SERVER_LEAF, HedgehogRoleChoices.BORDER_LEAF)
            ]
            spines = [
                device
                for device in switch_devices.values()
                if device.custom_field_data.get('hedgehog_fabric') == fabric
                and _is_managed_device(device)
                and device.custom_field_data.get('hedgehog_role') == HedgehogRoleChoices.SPINE
            ]

            if not leaves or not spines:
                continue

            leaves = sorted(leaves, key=lambda device: device.name)
            spines = sorted(spines, key=lambda device: device.name)

            for leaf in leaves:
                leaf_class = self._get_switch_class_for_device(leaf, switch_classes)

                # Explicit standalone signal: uplink_ports_per_switch=0 means this leaf
                # has uplink-capable ports but intentionally has no spine connections
                # in the DIET model (e.g. a border/gateway leaf). Skip fabric wiring.
                if leaf_class.uplink_ports_per_switch == 0:
                    continue

                uplink_zones = leaf_class.port_zones.filter(
                    zone_type=PortZoneTypeChoices.UPLINK
                ).order_by('priority', 'zone_name')

                if not uplink_zones.exists():
                    raise ValidationError(
                        f"Leaf switch class '{leaf_class.switch_class_id}' has no uplink zones defined."
                    )

                leaf_ports = self._allocate_ports_for_zones(leaf.name, uplink_zones)
                total_uplinks = len(leaf_ports)

                if total_uplinks == 0:
                    continue

                # For fabrics guarded by _preflight_equal_spine_admission the
                # remainder is always 0; non-zero remainders remain only for held
                # branches (S<2, multi-spine-class, mixed/legacy fabrics).
                base = total_uplinks // len(spines)
                remainder = total_uplinks % len(spines)
                cursor = 0

                for spine_index, spine in enumerate(spines):
                    link_count = base + (1 if spine_index < remainder else 0)
                    if link_count == 0:
                        continue

                    spine_class = self._get_switch_class_for_device(spine, switch_classes)
                    fabric_zones = spine_class.port_zones.filter(
                        zone_type=PortZoneTypeChoices.FABRIC
                    ).order_by('priority', 'zone_name')

                    if not fabric_zones.exists():
                        raise ValidationError(
                            f"Spine switch class '{spine_class.switch_class_id}' has no fabric zones defined."
                        )

                    spine_ports = self._allocate_ports_for_zones(
                        spine.name,
                        fabric_zones,
                        count=link_count,
                    )

                    leaf_slice = leaf_ports[cursor:cursor + link_count]
                    cursor += link_count

                    for (leaf_zone, leaf_port), (spine_zone, spine_port) in zip(leaf_slice, spine_ports):
                        leaf_interface = self._get_or_create_interface(
                            device=leaf,
                            name=leaf_port.name,
                            interfaces=interfaces,
                            custom_fields={
                                'hedgehog_plan_id': str(self.plan.pk),
                                'hedgehog_zone': leaf_zone.zone_name,
                                'hedgehog_physical_port': leaf_port.physical_port,
                                'hedgehog_breakout_index': leaf_port.breakout_index,
                            },
                            interface_type=self._interface_type_for_zone(leaf_zone),
                        )
                        self._create_switch_transceiver_module(leaf, leaf_port.name, leaf_zone)

                        spine_interface = self._get_or_create_interface(
                            device=spine,
                            name=spine_port.name,
                            interfaces=interfaces,
                            custom_fields={
                                'hedgehog_plan_id': str(self.plan.pk),
                                'hedgehog_zone': spine_zone.zone_name,
                                'hedgehog_physical_port': spine_port.physical_port,
                                'hedgehog_breakout_index': spine_port.breakout_index,
                            },
                            interface_type=self._interface_type_for_zone(spine_zone),
                        )
                        self._create_switch_transceiver_module(spine, spine_port.name, spine_zone)

                        cable = Cable(
                            a_terminations=[leaf_interface],
                            b_terminations=[spine_interface],
                        )
                        cable.custom_field_data = {
                            'hedgehog_plan_id': str(self.plan.pk),
                        }
                        cable.save()
                        cables.append(cable)

        return interfaces, cables

    def _create_surrogate_uplink_connections(
        self,
        switch_devices: dict[str, Device],
    ) -> tuple[list[Interface], list[Cable]]:
        """
        Generate oob-zone cables between surrogate (oob-mgmt) switch instances
        and their target managed switch instances (DIET-254 Phase 5, Option A).

        For each surrogate switch class that has an oob-type zone with peer_zone set:
          - Each surrogate instance allocates all ports from the uplink zone.
          - Ports are connected to the peer managed switch instances in alternating order.
          - Cables are tagged hedgehog_zone='oob' so yaml_generator routes them as
            managed_switch<->surrogate unbundled Connection CRDs.

        This method is deterministic: surrogate and managed switch instances are
        sorted by name before connection assignment.
        """
        interfaces: list[Interface] = []
        cables: list[Cable] = []

        for switch_class in self.plan.switch_classes.all():
            if switch_class.fabric_class != FabricClassChoices.UNMANAGED:
                continue

            # Find oob-type uplink zones with an explicit peer_zone target (Option A)
            uplink_zones = list(
                switch_class.port_zones.filter(
                    zone_type=PortZoneTypeChoices.OOB,
                ).exclude(peer_zone=None).select_related('peer_zone__switch_class')
            )
            if not uplink_zones:
                continue

            # Sorted surrogate instances for determinism
            surrogate_devices = sorted(
                [
                    d for d in switch_devices.values()
                    if d.custom_field_data.get('hedgehog_class') == switch_class.switch_class_id
                ],
                key=lambda d: d.name,
            )
            if not surrogate_devices:
                continue

            for uplink_zone in uplink_zones:
                peer_zone = uplink_zone.peer_zone
                managed_class_id = peer_zone.switch_class.switch_class_id

                # Sorted managed switch instances for determinism
                managed_devices = sorted(
                    [
                        d for d in switch_devices.values()
                        if d.custom_field_data.get('hedgehog_class') == managed_class_id
                    ],
                    key=lambda d: d.name,
                )
                if not managed_devices:
                    raise ValidationError(
                        f"No managed switch instances found for '{managed_class_id}' "
                        f"(peer of surrogate '{switch_class.switch_class_id}')."
                    )

                num_managed = len(managed_devices)
                uplink_port_count = self._get_zone_logical_port_count(uplink_zone)

                for surrogate_device in surrogate_devices:
                    for port_idx in range(uplink_port_count):
                        # Alternate across managed switch instances
                        managed_device = managed_devices[port_idx % num_managed]

                        # Allocate one port from the surrogate's uplink zone
                        surr_port = self.port_allocator.allocate(
                            surrogate_device.name, uplink_zone, 1
                        )[0]

                        # Allocate one port from the managed switch's peer zone
                        mgmt_port = self.port_allocator.allocate(
                            managed_device.name, peer_zone, 1
                        )[0]

                        surr_iface = self._get_or_create_interface(
                            device=surrogate_device,
                            name=surr_port.name,
                            interfaces=interfaces,
                            custom_fields={
                                'hedgehog_plan_id': str(self.plan.pk),
                                'hedgehog_zone': uplink_zone.zone_name,
                                'hedgehog_physical_port': surr_port.physical_port,
                                'hedgehog_breakout_index': surr_port.breakout_index,
                            },
                            interface_type=self._interface_type_for_zone(uplink_zone),
                        )
                        # Surrogate switches are virtual placeholders; the guard inside
                        # _create_switch_transceiver_module skips them automatically.
                        self._create_switch_transceiver_module(surrogate_device, surr_port.name, uplink_zone)

                        mgmt_iface = self._get_or_create_interface(
                            device=managed_device,
                            name=mgmt_port.name,
                            interfaces=interfaces,
                            custom_fields={
                                'hedgehog_plan_id': str(self.plan.pk),
                                'hedgehog_zone': peer_zone.zone_name,
                                'hedgehog_physical_port': mgmt_port.physical_port,
                                'hedgehog_breakout_index': mgmt_port.breakout_index,
                            },
                            interface_type=self._interface_type_for_zone(peer_zone),
                        )
                        self._create_switch_transceiver_module(managed_device, mgmt_port.name, peer_zone)

                        cable = Cable(
                            a_terminations=[surr_iface],
                            b_terminations=[mgmt_iface],
                        )
                        cable.custom_field_data = {
                            'hedgehog_plan_id': str(self.plan.pk),
                            'hedgehog_zone': 'oob',
                        }
                        cable.save()
                        cables.append(cable)

        return interfaces, cables

    def _create_peer_zone_uplink_connections(
        self,
        switch_devices: dict[str, Device],
    ) -> tuple[list[Interface], list[Cable]]:
        """
        Wire managed-fabric leaves to spine-tier devices via explicit peer_zone
        uplink targeting (DIET-271).

        Scope guard: only uplink-type zones (zone_type=UPLINK) on managed-fabric
        (frontend/backend) leaves that have peer_zone set. OOB zones are handled
        exclusively in _create_surrogate_uplink_connections() and are never
        touched here.

        uplink_ports_per_switch=0 guard: that guard lives in
        _create_fabric_connections() and controls the standard fabric wiring path
        only. This method runs independently — a leaf with
        uplink_ports_per_switch=0 and a peer_zone uplink zone receives no
        standard fabric cables and does receive peer_zone cables. This is the
        deterministic rule for fe-border-leaf.

        Distribution: same load-balanced base/remainder algorithm as
        _create_fabric_connections().
        """
        interfaces: list[Interface] = []
        cables: list[Cable] = []

        if not switch_devices:
            return interfaces, cables

        switch_classes = {
            sc.switch_class_id: sc
            for sc in self.plan.switch_classes.all()
        }

        for fabric in self._managed_fabric_names_from_plan():
            leaves = sorted(
                [
                    d for d in switch_devices.values()
                    if d.custom_field_data.get('hedgehog_fabric') == fabric
                    and _is_managed_device(d)
                    and d.custom_field_data.get('hedgehog_role')
                    in (HedgehogRoleChoices.SERVER_LEAF, HedgehogRoleChoices.BORDER_LEAF)
                ],
                key=lambda d: d.name,
            )

            for leaf in leaves:
                leaf_class = self._get_switch_class_for_device(leaf, switch_classes)

                # Only UPLINK zones with peer_zone set — never OOB zones
                peer_uplink_zones = list(
                    leaf_class.port_zones.filter(
                        zone_type=PortZoneTypeChoices.UPLINK,
                        peer_zone__isnull=False,
                    ).select_related('peer_zone__switch_class')
                    .order_by('priority', 'zone_name')
                )

                if not peer_uplink_zones:
                    continue

                for uplink_zone in peer_uplink_zones:
                    peer_zone = uplink_zone.peer_zone
                    target_class_id = peer_zone.switch_class.switch_class_id

                    target_devices = sorted(
                        [
                            d for d in switch_devices.values()
                            if d.custom_field_data.get('hedgehog_class') == target_class_id
                        ],
                        key=lambda d: d.name,
                    )

                    if not target_devices:
                        raise ValidationError(
                            f"No '{target_class_id}' devices found for peer_zone"
                            f" on zone '{uplink_zone.zone_name}' (leaf '{leaf.name}')."
                        )

                    leaf_ports = self._allocate_ports_for_zones(leaf.name, [uplink_zone])
                    total_uplinks = len(leaf_ports)

                    if total_uplinks == 0:
                        continue

                    base = total_uplinks // len(target_devices)
                    remainder = total_uplinks % len(target_devices)
                    cursor = 0

                    for t_idx, target_device in enumerate(target_devices):
                        link_count = base + (1 if t_idx < remainder else 0)
                        if link_count == 0:
                            continue

                        spine_ports = self.port_allocator.allocate(
                            target_device.name, peer_zone, link_count
                        )

                        leaf_slice = leaf_ports[cursor:cursor + link_count]
                        cursor += link_count

                        for (leaf_zone, leaf_port), spine_port in zip(leaf_slice, spine_ports):
                            leaf_iface = self._get_or_create_interface(
                                device=leaf,
                                name=leaf_port.name,
                                interfaces=interfaces,
                                custom_fields={
                                    'hedgehog_plan_id': str(self.plan.pk),
                                    'hedgehog_zone': leaf_zone.zone_name,
                                    'hedgehog_physical_port': leaf_port.physical_port,
                                    'hedgehog_breakout_index': leaf_port.breakout_index,
                                },
                                interface_type=self._interface_type_for_zone(leaf_zone),
                            )
                            self._create_switch_transceiver_module(leaf, leaf_port.name, leaf_zone)

                            spine_iface = self._get_or_create_interface(
                                device=target_device,
                                name=spine_port.name,
                                interfaces=interfaces,
                                custom_fields={
                                    'hedgehog_plan_id': str(self.plan.pk),
                                    'hedgehog_zone': peer_zone.zone_name,
                                    'hedgehog_physical_port': spine_port.physical_port,
                                    'hedgehog_breakout_index': spine_port.breakout_index,
                                },
                                interface_type=self._interface_type_for_zone(peer_zone),
                            )
                            self._create_switch_transceiver_module(target_device, spine_port.name, peer_zone)

                            cable = Cable(
                                a_terminations=[leaf_iface],
                                b_terminations=[spine_iface],
                            )
                            cable.custom_field_data = {
                                'hedgehog_plan_id': str(self.plan.pk),
                            }
                            cable.save()
                            cables.append(cable)

        return interfaces, cables

    def _get_switch_class_for_device(
        self,
        device: Device,
        switch_classes: dict[str, PlanSwitchClass],
    ) -> PlanSwitchClass:
        class_id = device.custom_field_data.get('hedgehog_class')
        switch_class = switch_classes.get(class_id)
        if not switch_class:
            raise ValidationError(
                f"Switch class '{class_id}' is missing for device '{device.name}'."
            )
        return switch_class

    def _allocate_ports_for_zones(self, switch_name, zones, count: int | None = None):
        allocated: list[tuple[object, object]] = []

        # Zones are consumed in the given order. For a counted request, each
        # zone contributes only its actual remaining (unallocated) slots for
        # this switch, so later requests advance past an exhausted zone
        # instead of re-requesting it. The uncounted path is unchanged.
        for zone in zones:
            zone_capacity = self._get_zone_logical_port_count(zone)
            if count is not None:
                remaining = count - len(allocated)
                if remaining <= 0:
                    break
                zone_remaining = self.port_allocator.remaining_for_zone(switch_name, zone)
                zone_capacity = min(zone_capacity, zone_remaining, remaining)

            if zone_capacity <= 0:
                continue

            slots = self.port_allocator.allocate(switch_name, zone, zone_capacity)
            allocated.extend((zone, slot) for slot in slots)

        if count is not None and len(allocated) < count:
            raise ValidationError(
                f"Not enough ports available on switch '{switch_name}' to allocate {count} links."
            )

        return allocated

    @staticmethod
    def _get_zone_logical_port_count(zone) -> int:
        if not zone.breakout_option:
            raise ValidationError(
                f"SwitchPortZone '{zone.zone_name}' has no breakout_option defined."
            )

        port_list = PortSpecification(zone.port_spec).parse()
        logical_ports = zone.breakout_option.logical_ports or 1
        return len(port_list) * logical_ports

    def _interface_type_for_zone(self, zone) -> str:
        speed = None
        breakout = zone.breakout_option
        if breakout:
            speed = breakout.logical_speed or breakout.from_speed
        return self._speed_to_interface_type(speed or 0)

    def _get_or_create_interface(
        self,
        device: Device,
        name: str,
        interfaces: list[Interface],
        custom_fields: dict,
        interface_type: str = InterfaceTypeChoices.TYPE_OTHER,
    ) -> Interface:
        cache_key = (device.pk, name)
        if cache_key in self._interface_cache:
            return self._interface_cache[cache_key]

        existing = Interface.objects.filter(device=device, name=name).first()
        if existing:
            existing.custom_field_data = {
                **(existing.custom_field_data or {}),
                **custom_fields,
            }
            existing.save()
            interfaces.append(existing)
            self._interface_cache[cache_key] = existing
            return existing

        interface = Interface(
            device=device,
            name=name,
            type=interface_type,
            enabled=True,
        )
        interface.custom_field_data = custom_fields
        interface.save()
        interfaces.append(interface)
        self._interface_cache[cache_key] = interface
        return interface

    @staticmethod
    def _speed_to_interface_type(speed_gbps: int) -> str:
        """
        Map connection speed to NetBox interface type (Issue #138, AC#8).

        NOTE: This uses connection_def.speed, which is correct because the port
        allocator only allocates from zones where breakout logical_speed matches
        connection speed. This is a design invariant - if they diverge, port
        allocation will fail before we reach this point.

        Args:
            speed_gbps: Connection speed in Gbps (e.g., 800, 400, 200, 100, 40, 25, 10, 1)

        Returns:
            NetBox InterfaceTypeChoices constant
        """
        speed_map = {
            800: InterfaceTypeChoices.TYPE_800GE_QSFP_DD,
            400: InterfaceTypeChoices.TYPE_400GE_QSFP_DD,
            200: InterfaceTypeChoices.TYPE_200GE_QSFP56,
            100: InterfaceTypeChoices.TYPE_100GE_QSFP28,
            40: InterfaceTypeChoices.TYPE_40GE_QSFP_PLUS,
            25: InterfaceTypeChoices.TYPE_25GE_SFP28,
            10: InterfaceTypeChoices.TYPE_10GE_SFP_PLUS,
            1: InterfaceTypeChoices.TYPE_1GE_SFP,
        }
        return speed_map.get(speed_gbps, InterfaceTypeChoices.TYPE_OTHER)

    def _tag_objects(
        self,
        devices: Iterable[Device],
        interfaces: Iterable[Interface],
        cables: Iterable[Cable],
    ) -> None:
        for device in devices:
            device.tags.add(self.tag)
        for interface in interfaces:
            interface.tags.add(self.tag)
        for cable in cables:
            cable.tags.add(self.tag)

    def _upsert_generation_state(
        self,
        device_count: int,
        interface_count: int,
        cable_count: int,
        status: str = GenerationStatusChoices.GENERATED,
        mismatch_report=None,
    ) -> None:
        # C08: saved extension is the admitted preflight capture, never a fresh
        # post-placement reread; changed provenance raises (atomic rollback).
        if hasattr(self, '_nic_capture_extension'):
            self._recheck_nic_layout_provenance()
            snapshot = build_plan_snapshot(self.plan, nic_cage_extension=self._nic_capture_extension)
        else:  # caller outside generate_all preflight: unchanged live behavior
            snapshot = build_plan_snapshot(self.plan)
        GenerationState.objects.filter(plan=self.plan).delete()
        state = GenerationState(
            plan=self.plan,
            device_count=device_count,
            interface_count=interface_count,
            cable_count=cable_count,
            snapshot=snapshot,
            status=status,
            mismatch_report=mismatch_report,
        )
        state.save()

    def _run_compatibility_sweep(self) -> list:
        """
        Stage 2: post-generation pairwise transceiver compatibility sweep.

        Delegates all transceiver compatibility decisions to the rule engine
        (services/transceiver_rules.py) via evaluate_xcvr_pair(). This ensures
        the same semantics are used here and in the connection review UX.

        Rule ordering is enforced by the rule engine:
          medium mismatch → blocked (highest priority)
          approved asymmetric pair → match (no mismatch reported)
          cage mismatch → needs_review
          connector mismatch → needs_review
          otherwise → match

        Collects ALL mismatches before returning — aggregate-all-mismatches-then-fail
        per approved spec.

        Returns a list of mismatch dicts (empty list = all compatible).
        """
        from netbox_hedgehog.models.topology_planning import PlanServerConnection
        from netbox_hedgehog.services.transceiver_rules import OUTCOME_BLOCKED, evaluate_xcvr_pair

        mismatches = []
        connections = PlanServerConnection.objects.filter(
            server_class__plan=self.plan
        ).select_related(
            'transceiver_module_type',
            'target_zone__transceiver_module_type',
            'server_class',
        )

        for conn in connections:
            server_mt = getattr(conn, 'transceiver_module_type', None)
            zone_mt = getattr(conn.target_zone, 'transceiver_module_type', None)
            if server_mt is None or zone_mt is None:
                continue

            s_attrs = server_mt.attribute_data or {}
            z_attrs = zone_mt.attribute_data or {}

            result = evaluate_xcvr_pair(s_attrs, z_attrs)
            # Only true structural blockers (e.g. medium mismatch) fail generation.
            # needs_review outcomes (cage/connector mismatch) are allowed through.
            if result.outcome != OUTCOME_BLOCKED:
                continue

            # Map rule reason code to the attribute dimension name used in mismatch_type.
            dim = _REASON_DIM.get(result.reason_code, 'cage_type')
            mismatches.append({
                'connection_id': conn.pk,
                'server_device': str(conn.server_class.server_class_id),
                'switch_port': conn.target_zone.zone_name,
                'mismatch_type': dim,
                'server_end': s_attrs.get(dim, ''),
                'switch_end': z_attrs.get(dim, ''),
            })

        return mismatches

    def _render_device_name(
        self,
        category: str,
        class_id: str,
        index: int,
        fabric: str | None = None,
        role: str | None = None,
    ) -> str:
        return render_inventory_name(
            self._get_naming_template(category), self.site.slug, category, class_id, index, fabric, role,
        )

    def _get_naming_template(self, category: str) -> NamingTemplate | None:
        return inventory_template(self.plan, category)

    def _resolve_switch_category(self, hedgehog_role: str | None) -> str:
        if hedgehog_role == HedgehogRoleChoices.SPINE:
            return DeviceCategoryChoices.SPINE
        if hedgehog_role == HedgehogRoleChoices.BORDER_LEAF:
            return DeviceCategoryChoices.BORDER
        if hedgehog_role == HedgehogRoleChoices.VIRTUAL:
            return DeviceCategoryChoices.OOB
        return DeviceCategoryChoices.LEAF

    def _get_switch_instances(
        self,
        switch_class: PlanSwitchClass,
        switch_devices: dict[str, Device],
    ) -> list[Device]:
        devices = []
        for index in range(switch_class.effective_quantity):
            name = self._render_device_name(
                category=self._resolve_switch_category(switch_class.hedgehog_role),
                class_id=switch_class.switch_class_id,
                index=index + 1,
                fabric=switch_class.fabric_name or "",
                role=switch_class.hedgehog_role or "",
            )
            if name in switch_devices:
                devices.append(switch_devices[name])
        return devices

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

    def _get_total_rails_for_target(
        self,
        server_class: 'PlanServerClass',
        target_zone,
    ) -> int:
        """
        Calculate total number of distinct rails for rail-optimized connections
        targeting a specific zone.

        Results are cached by (server_class_id, zone.pk) to avoid
        recomputation in loops.
        """
        cache_key = (server_class.server_class_id, target_zone.pk)

        if cache_key in self._rail_count_cache:
            return self._rail_count_cache[cache_key]

        rail_optimized_connections = server_class.connections.filter(
            distribution=ConnectionDistributionChoices.RAIL_OPTIMIZED,
            target_zone=target_zone,
            rail__isnull=False,
        )

        distinct_rails = rail_optimized_connections.values_list('rail', flat=True).distinct()
        total_rails = len(distinct_rails)

        self._rail_count_cache[cache_key] = total_rails

        return total_rails

    def _preflight_equal_spine_admission(self) -> None:
        """
        Pre-cleanup equal-spine admission for explicit Clos fabrics (#661).

        Applies only to managed fabrics where every managed switch class is
        explicitly ``topology_mode=SPINE_LEAF``, exactly one spine class has a
        positive effective quantity, that spine class declares FABRIC zones and
        its effective quantity (override honoured, never modified) is S >= 2.

        For each participating leaf class (server/border leaf, effective
        quantity > 0, ``uplink_ports_per_switch != 0``); such a leaf with no
        UPLINK zones is rejected as missing configuration:

        * declared logical uplinks U (sum of allocator ``capacity_for_zone``
          over all its UPLINK zones, the same zones the fabric wiring path
          consumes) must be positive and divisible by S, so every spine gets
          exactly U/S links from every leaf;
        * sum(quantity * U / S) over those classes must not exceed one spine's
          logical capacity (sum of ``capacity_for_zone`` over its FABRIC zones).

        Pure reads: ``capacity_for_zone`` does not consume allocator cursors.
        Summed multi-zone capacity is usable because counted wiring requests
        in ``_allocate_ports_for_zones`` consume each zone's remaining slots in
        order and advance to the next zone once one is exhausted.
        Held branches keep their prior behaviour and are not evaluated here:
        mesh or mixed-mode fabrics, multiple active spine classes, S < 2,
        intentional ``uplink_ports_per_switch == 0`` leaves, inactive classes,
        and fabrics using peer_zone uplink targeting. This check makes no
        speed, media, optics or all-Clos-family claim.

        Raises:
            ValidationError: naming fabric, classes, counts and the
            divisibility or capacity cause.
        """
        from netbox_hedgehog.choices import TopologyModeChoices

        leaf_roles = (HedgehogRoleChoices.SERVER_LEAF, HedgehogRoleChoices.BORDER_LEAF)
        errors: list[str] = []

        for fabric in self._managed_fabric_names_from_plan():
            classes = list(
                self.plan.switch_classes.filter(
                    fabric_name=fabric,
                    fabric_class=FabricClassChoices.MANAGED,
                ).order_by('switch_class_id')
            )
            if not classes or any(
                sc.topology_mode != TopologyModeChoices.SPINE_LEAF for sc in classes
            ):
                continue

            spine_classes = [
                sc for sc in classes
                if sc.hedgehog_role == HedgehogRoleChoices.SPINE and sc.effective_quantity > 0
            ]
            if len(spine_classes) != 1:
                continue
            spine_class = spine_classes[0]
            spine_count = spine_class.effective_quantity
            if spine_count < 2:
                continue

            fabric_zones = list(
                spine_class.port_zones.filter(zone_type=PortZoneTypeChoices.FABRIC)
            )
            if not fabric_zones:
                continue

            leaf_classes = [
                sc for sc in classes
                if sc.hedgehog_role in leaf_roles and sc.effective_quantity > 0
            ]
            if any(
                sc.port_zones.filter(
                    zone_type=PortZoneTypeChoices.UPLINK, peer_zone__isnull=False,
                ).exists()
                for sc in leaf_classes
            ):
                continue

            per_spine_capacity = sum(
                self.port_allocator.capacity_for_zone(zone) for zone in fabric_zones
            )

            demand_per_spine = 0
            fabric_errors: list[str] = []
            for leaf_class in leaf_classes:
                if leaf_class.uplink_ports_per_switch == 0:
                    continue
                uplink_zones = list(
                    leaf_class.port_zones.filter(zone_type=PortZoneTypeChoices.UPLINK)
                )
                if not uplink_zones:
                    # Missing configuration, not mathematical infeasibility:
                    # reject before cleanup rather than failing mid-write.
                    fabric_errors.append(
                        f"missing configuration in fabric '{fabric}': active leaf "
                        f"class '{leaf_class.switch_class_id}' (quantity "
                        f"{leaf_class.effective_quantity}) declares no UPLINK port "
                        f"zones; add an UPLINK zone so it can connect to the "
                        f"{spine_count} spines of spine class "
                        f"'{spine_class.switch_class_id}'."
                    )
                    continue
                uplinks = sum(
                    self.port_allocator.capacity_for_zone(zone) for zone in uplink_zones
                )
                if uplinks <= 0:
                    fabric_errors.append(
                        f"equal-spine distribution infeasible in fabric '{fabric}': "
                        f"leaf class '{leaf_class.switch_class_id}' declares {uplinks} "
                        f"logical uplinks; at least one uplink per spine is required "
                        f"for {spine_count} spines of spine class "
                        f"'{spine_class.switch_class_id}'."
                    )
                    continue
                if uplinks % spine_count != 0:
                    fabric_errors.append(
                        f"equal-spine distribution infeasible in fabric '{fabric}': "
                        f"leaf class '{leaf_class.switch_class_id}' has {uplinks} "
                        f"logical uplinks per switch, not divisible by spine count "
                        f"{spine_count} of spine class '{spine_class.switch_class_id}'. "
                        f"Every leaf must connect an equal number of uplinks to every "
                        f"spine; choose a spine quantity that divides {uplinks}."
                    )
                    continue
                demand_per_spine += leaf_class.effective_quantity * (uplinks // spine_count)

            if not fabric_errors and demand_per_spine > per_spine_capacity:
                fabric_errors.append(
                    f"equal-spine distribution infeasible in fabric '{fabric}': "
                    f"each of the {spine_count} spines of spine class "
                    f"'{spine_class.switch_class_id}' needs {demand_per_spine} fabric "
                    f"ports but has capacity {per_spine_capacity}. Exceeds per-spine "
                    f"fabric capacity; choose a larger valid spine quantity or fewer leaves."
                )
            errors.extend(fabric_errors)

        if errors:
            raise ValidationError(
                ["Generation blocked: equal-spine admission check failed "
                 "(pre-write; generated inventory unchanged)."] + errors
            )

    def _preflight_zone_capacity(self) -> None:
        """
        Fast, pre-write capacity check for server-facing switch-port zones.

        Replays the same per-port switch selection used by _create_connections
        (via _select_switch_instance) but performs pure arithmetic — no DB
        writes — to compute how many logical ports each switch instance would
        need in each target zone.  If any instance's demand exceeds the zone
        capacity, generation is rejected up front with an actionable message
        instead of exhausting the zone mid-write and rolling back (#598/#599).

        Raises:
            ValidationError: listing every over-subscribed (instance, zone) pair.
        """
        from collections import defaultdict

        demand: dict[tuple[int, int], int] = defaultdict(int)
        # zone_pk -> (zone_name, switch_class_id, capacity, num_instances)
        zone_meta: dict[int, tuple[str, str, int, int]] = {}
        capacity_cache: dict[int, int] = {}

        for server_class in self.plan.server_classes.all():
            total_servers = server_class.quantity
            for connection_def in server_class.connections.select_related(
                'target_zone', 'target_zone__switch_class'
            ).all():
                zone = connection_def.target_zone
                switch_class = zone.switch_class
                num_switches = switch_class.effective_quantity
                if num_switches <= 0:
                    # No switch instances for this class; the main loop raises a
                    # clearer "No switch instances available" error.  Skip here.
                    continue

                if zone.pk not in capacity_cache:
                    capacity_cache[zone.pk] = self.port_allocator.capacity_for_zone(zone)
                capacity = capacity_cache[zone.pk]
                zone_meta[zone.pk] = (
                    zone.zone_name,
                    switch_class.switch_class_id,
                    capacity,
                    num_switches,
                )

                # Mirror the rail-optimized pre-calculation in _create_connections.
                total_rails = None
                servers_per_domain = None
                if connection_def.distribution == ConnectionDistributionChoices.RAIL_OPTIMIZED:
                    total_rails = self._get_total_rails_for_target(server_class, zone)
                    if total_rails and num_switches >= total_rails:
                        ppc = connection_def.ports_per_connection or 1
                        servers_per_domain = max(1, capacity // ppc)

                # instances are placeholder indices; _select_switch_instance only
                # uses len() and indexes into them, so it returns the int index.
                instances = list(range(num_switches))
                for server_index in range(total_servers):
                    for port_index in range(connection_def.ports_per_connection):
                        idx = self._select_switch_instance(
                            instances,
                            connection_def.distribution,
                            server_index,
                            port_index,
                            rail=connection_def.rail,
                            total_rails=total_rails,
                            servers_per_domain=servers_per_domain,
                            total_servers=total_servers,
                        )
                        demand[(zone.pk, idx)] += 1

        errors: list[str] = []
        for (zone_pk, idx), needed in sorted(demand.items()):
            zone_name, switch_class_id, capacity, num_switches = zone_meta[zone_pk]
            if needed > capacity:
                errors.append(
                    f"Zone '{zone_name}' on {switch_class_id} instance "
                    f"{idx + 1}/{num_switches} requires {needed} logical ports "
                    f"but capacity is {capacity}. Check the connection "
                    f"distribution or switch quantities for this fabric."
                )
        if errors:
            raise ValidationError(
                ["Generation blocked: connection distribution over-subscribes "
                 "switch ports (pre-write capacity check)."] + errors
            )

    def _select_switch_instance(
        self,
        switch_instances: list[Device],
        distribution: str,
        server_index: int,
        port_index: int,
        rail: int | None = None,
        total_rails: int | None = None,
        servers_per_domain: int | None = None,
        total_servers: int | None = None,
    ) -> Device:
        if len(switch_instances) == 1:
            return switch_instances[0]

        if distribution == ConnectionDistributionChoices.ALTERNATING:
            return switch_instances[port_index % len(switch_instances)]
        if distribution == ConnectionDistributionChoices.SAME_SWITCH:
            if total_servers is None or total_servers <= 0:
                return switch_instances[server_index % len(switch_instances)]

            num_switches = len(switch_instances)
            base_group_size = total_servers // num_switches
            extra_servers = total_servers % num_switches
            lower_bound = 0

            for switch_index in range(num_switches):
                group_size = base_group_size + (1 if switch_index < extra_servers else 0)
                upper_bound = lower_bound + group_size
                if server_index < upper_bound:
                    return switch_instances[switch_index]
                lower_bound = upper_bound

            return switch_instances[-1]
        if distribution == ConnectionDistributionChoices.RAIL_OPTIMIZED:
            # Rail-optimized: all servers' NIC at position N connect to the same rail's switch.
            # Two sub-cases:
            #
            # A) num_switches < total_rails (capacity-sharing):
            #    Multiple rails are served by one switch. Map by:
            #        rails_per_switch = ceil(total_rails / num_switches)
            #        switch_index = rail // rails_per_switch
            #    server_index is irrelevant here (all servers share same mapping).
            #
            # B) num_switches >= total_rails (domain-based / repeated first-hop domains):
            #    Each domain has exactly total_rails switches (one per rail).
            #    Domains repeat when server demand exceeds one switch's capacity.
            #        domain_index = server_index // servers_per_domain
            #        switch_index = domain_index * total_rails + rail
            #    This ensures servers 0..N-1 use domain 0 and servers N..2N-1 use domain 1,
            #    each domain using the same rail→switch-within-domain mapping.
            if rail is None:
                raise ValidationError(
                    "Rail number required for rail-optimized distribution"
                )
            if total_rails is None or total_rails == 0:
                raise ValidationError(
                    "Total rails required for rail-optimized distribution"
                )

            num_switches = len(switch_instances)

            if num_switches >= total_rails:
                # Domain-based: repeated first-hop rail domains
                if servers_per_domain is None or servers_per_domain <= 0:
                    raise ValidationError(
                        "servers_per_domain required for rail-optimized distribution "
                        "when num_switches >= total_rails"
                    )
                domain_index = server_index // servers_per_domain
                switch_index = domain_index * total_rails + rail
            else:
                # Capacity-sharing: multiple rails map to one switch
                rails_per_switch = math.ceil(total_rails / num_switches)
                switch_index = rail // rails_per_switch

            # Safety clamp — should never fire for well-formed plans
            switch_index = min(switch_index, num_switches - 1)
            return switch_instances[switch_index]

        return switch_instances[server_index % len(switch_instances)]

    def _preflight_nic_cage_layouts(self) -> None:
        """CAGE37 C05: read-only validation of every opted-in NIC layout.

        Raises ValidationError before any cleanup/write. Stores the captured
        immutable layouts in ``self._nic_layouts`` (nic.pk -> NicCageLayout);
        placement uses only this capture and never rereads metadata.
        """
        from netbox_hedgehog.services.nic_cage_layout import capture_plan_layouts

        capture = capture_plan_layouts(self.plan)
        self._nic_layouts = dict(capture.layouts)
        # Snapshot evidence describing exactly this admitted capture (C08); None
        # when no plan NIC type opts in, so legacy snapshots stay unchanged.
        self._nic_capture_extension = capture.extension

    def _recheck_nic_layout_provenance(self) -> None:
        """C08 capture rule: before commit, the current provenance must still equal
        the admitted capture; otherwise raise through the atomic boundary (rollback).

        No new fencing/serializability claim: a race after this check leaves the
        saved captured evidence describing actual generation, and the current
        comparison then reports dirty.
        """
        from netbox_hedgehog.services.nic_cage_layout import build_snapshot_extension, canonical_sha256

        captured = getattr(self, '_nic_capture_extension', None)
        current = build_snapshot_extension(self.plan)
        if captured is None and current is None:
            return
        if captured is None or current is None or canonical_sha256(captured) != canonical_sha256(current):
            raise ValidationError(
                '[nic_layout_provenance_changed] NIC cage layout/profile/template/mode/optic '
                'provenance changed during generation; rolled back, regenerate.',
                code='nic_layout_provenance_changed',
            )

    @staticmethod
    def _resolve_root_nic_bay(device: Device, nic_def):
        """CAGE37 C12: top-level NIC slot is (device, exact nic_id, module IS NULL).

        Never matches a same-named nested cage inside another NIC. Duplicate or
        corrupt root candidates raise rather than selecting/deleting one.
        """
        from dcim.models import ModuleBay

        candidates = list(
            ModuleBay.objects.filter(device=device, name=nic_def.nic_id, module__isnull=True)
        )
        if len(candidates) > 1:
            raise ValidationError(
                f"[nic_root_bay_duplicate] {device.name}: {len(candidates)} top-level "
                f"bays named {nic_def.nic_id!r}."
            )
        if candidates:
            bay = candidates[0]
            if bay.device_id != device.pk or bay.parent_id is not None or bay.module_id is not None:
                raise ValidationError(
                    f"[nic_root_bay_corrupt] {device.name}: bay {nic_def.nic_id!r} is not a root slot."
                )
            return bay
        bay = ModuleBay(device=device, name=nic_def.nic_id, label=f'NIC slot {nic_def.nic_id}')
        bay.save()
        return bay

    def _create_module_for_nic(
        self,
        device: Device,
        nic_def,
    ):
        """
        Create ModuleBay and Module for a PlanServerNIC (DIET-294 NIC-first).

        Creates a ModuleBay named after nic_def.nic_id and instantiates a Module
        with nic_def.module_type.  NetBox automatically creates Interfaces from
        the ModuleType's InterfaceTemplates.  Interfaces are prefixed with
        nic_id so names are globally unique on the device.

        Args:
            device: Server Device instance
            nic_def: PlanServerNIC instance

        Returns:
            Module instance (newly created or existing)
        """
        return self._install_nic(self.plan.pk, device, nic_def)

    @classmethod
    def _install_nic(cls, plan_id, device, nic_def):
        from dcim.models import Module, Interface

        # CAGE37 C12: resolve the TOP-LEVEL NIC slot only (module IS NULL), so a
        # same-named nested cage inside another NIC can never capture this card.
        module_bay = cls._resolve_root_nic_bay(device, nic_def)

        # Occupancy check on the bay itself (not filtered by device), so a
        # wrong-device occupant is detected rather than silently ignored.
        existing_module = Module.objects.filter(module_bay=module_bay).first()
        if existing_module:
            owned = (existing_module.custom_field_data or {}).get('hedgehog_plan_id') == str(plan_id)
            if (
                existing_module.device_id != device.pk
                or existing_module.module_type_id != nic_def.module_type_id
                or not owned
            ):
                raise ValidationError(
                    f"[nic_root_bay_conflict] {device.name}: slot {nic_def.nic_id!r} occupied by "
                    f"module pk={existing_module.pk} (type {existing_module.module_type_id}); "
                    "refusing to adopt, replace or delete it."
                )
            return existing_module

        module = Module(
            device=device,
            module_bay=module_bay,
            module_type=nic_def.module_type,
            serial=_truncate_for_field(f"{device.name}-{nic_def.nic_id}", _MAX_MODULE_SERIAL_LENGTH),  # deterministic
            status='active',
        )
        module.custom_field_data = {
            'hedgehog_plan_id': str(plan_id),
        }
        module.save()

        # Rename auto-created interfaces: prefix with nic_id for uniqueness.
        # "p0" → "nic-fe-p0", "port0" → "nic-be-rail-0-port0"
        for iface in Interface.objects.filter(device=device, module=module):
            iface.name = _truncate_for_field(f"{nic_def.nic_id}-{iface.name}", 64)
            iface.save()

        return module

    def _create_nested_transceiver_module(
        self,
        device: Device,
        nic_module,
        connection,
        actual_port_index: int = None,
    ):
        """
        Stage 2: place transceiver Module in the nested port-cage bay inside the NIC Module.

        Object chain: device -> NIC module bay -> NIC Module -> cage-N bay -> transceiver Module.

        Must be called once per wired port, inside the per-port loop. Pass actual_port_index
        (connection.port_index + loop offset) so that multi-port connections place one Module
        per physical port rather than one Module for the whole connection.

        The cage-N ModuleBay is auto-instantiated by NetBox when the NIC Module is installed
        (driven by ModuleBayTemplate children on the NIC ModuleType, added by
        populate_transceiver_bays). If the nested bay is absent and the connection has a
        transceiver FK set, this is a hard error — generation will be marked FAILED (#345).

        Returns the created/existing transceiver Module, or None if FK is null.
        """
        if is_virtual_placeholder_module_type(getattr(nic_module, 'module_type', None)):
            # Virtual placeholder NIC ModuleTypes intentionally skip nested
            # transceiver cage/module instantiation. The plan still retains
            # transceiver intent for review and compatibility checks.
            return None

        layout = getattr(self, '_nic_layouts', {}).get(getattr(connection, 'nic_id', None))
        if layout is not None:
            return self._place_mapped_optic(device, nic_module, connection, layout, actual_port_index)

        xcvr_mt = getattr(connection, 'transceiver_module_type', None)
        if xcvr_mt is None:
            return None

        from dcim.models import ModuleBay, Module

        cage_index = actual_port_index if actual_port_index is not None else connection.port_index
        cage_name = f'cage-{cage_index}'
        nested_bay = ModuleBay.objects.filter(
            module=nic_module,
            name=cage_name,
        ).first()

        if nested_bay is None:
            self._bay_placement_errors.append({
                'error_type': 'missing_nested_bay',
                'device': device.name,
                'cage': cage_name,
                'connection_id': connection.pk,
                'hint': 'Run populate_transceiver_bays to add ModuleBayTemplates to NIC ModuleTypes.',
            })
            return None

        existing = Module.objects.filter(module_bay=nested_bay).first()
        if existing is not None:
            if existing.module_type_id == xcvr_mt.pk:
                return existing
            existing.delete()

        module = Module(
            device=device,
            module_bay=nested_bay,
            module_type=xcvr_mt,
            status='planned',
            serial=_truncate_for_field(f'{device.name}-{cage_name}', _MAX_MODULE_SERIAL_LENGTH),
        )
        module.custom_field_data = {'hedgehog_plan_id': str(self.plan.pk)}
        module.save()
        return module

    def _place_mapped_optic(self, device, nic_module, connection, layout, actual_port_index):
        """CAGE37 C06: one installed optic per (actual NIC Module, physical cage).

        Uses the preflight-captured layout only. Missing/wrong nested instance bay
        or conflicting occupant raises ValidationError through generate_all's
        atomic boundary (never the legacy FAILED-and-return accumulator) and
        never deletes/replaces an existing optic.
        """
        from dcim.models import ModuleBay, Module

        index = actual_port_index if actual_port_index is not None else connection.port_index
        cage_name = layout.cage_for_index(index)
        key = (nic_module.pk, cage_name)
        placed = self._placed_mapped_optics.get(key)
        if placed is not None:
            if placed.module_type_id != connection.transceiver_module_type_id:
                raise ValidationError(
                    f"[nic_layout_runtime_optic_conflict] {device.name} {cage_name!r}: conflicting optic types."
                )
            return placed

        bays = list(ModuleBay.objects.filter(device=device, module=nic_module, name=cage_name))
        if len(bays) != 1 or bays[0].parent_id != nic_module.module_bay_id:
            raise ValidationError(
                f"[nic_layout_runtime_missing_bay] {device.name}: NIC module pk={nic_module.pk} "
                f"has {len(bays)} correctly scoped nested bay(s) named {cage_name!r}."
            )
        nested_bay = bays[0]
        xcvr_type_id = connection.transceiver_module_type_id
        existing = Module.objects.filter(module_bay=nested_bay).first()
        if existing is not None:
            if existing.module_type_id != xcvr_type_id or existing.device_id != device.pk:
                raise ValidationError(
                    f"[nic_layout_runtime_occupant_conflict] {device.name} {cage_name!r}: "
                    f"occupied by module pk={existing.pk}."
                )
            self._placed_mapped_optics[key] = existing
            return existing

        module = Module(
            device=device,
            module_bay=nested_bay,
            module_type_id=xcvr_type_id,
            status='planned',
            serial=f'{device.name}-{nic_module.module_bay.name}-{cage_name}',
        )
        module.custom_field_data = {'hedgehog_plan_id': str(self.plan.pk)}
        module.save()
        self._placed_mapped_optics[key] = module
        return module

    @staticmethod
    def _parent_cage_name(port_name: str) -> str:
        """
        Derive the physical parent cage name from a (possibly breakout) port name.

        Non-breakout port:    'E1/27'   → 'E1/27'  (unchanged)
        Breakout child port:  'E1/27/1' → 'E1/27'  (strip last /lane index)

        ModuleBayTemplates are created by populate_transceiver_bays using
        InterfaceTemplate names (parent cage names).  Breakout child ports
        share one physical transceiver in the parent cage.
        """
        parts = port_name.split('/')
        # Three-part name (e.g. E1, 27, 1) means breakout child port
        if len(parts) >= 3:
            return '/'.join(parts[:-1])
        return port_name

    def _create_switch_transceiver_module(
        self,
        device: Device,
        port_name: str,
        zone,
    ):
        """
        Stage 2: place transceiver Module in the switch port bay for a given port.

        For breakout zones, `port_name` is a child port (e.g. 'E1/27/1').  The
        physical ModuleBay is keyed by the parent cage ('E1/27'), which is what
        populate_transceiver_bays creates from InterfaceTemplate names.  Multiple
        logical child ports that share the same parent cage must each call this
        method, but only the first call places the Module; subsequent calls for
        the same (device, cage) pair are silently skipped via _placed_switch_xcvr_bays.

        If the bay is absent and the zone has a transceiver FK set, this is a hard
        error — generation will be marked FAILED (#345).

        Returns the created/existing transceiver Module, or None if zone FK is null.
        """
        if is_virtual_placeholder_switch_device_type(device.device_type):
            # Virtual placeholder switch types intentionally skip switch-side
            # transceiver bay/module instantiation. The plan still retains
            # transceiver intent for review and compatibility checks.
            return None

        xcvr_mt = getattr(zone, 'transceiver_module_type', None)
        if xcvr_mt is None:
            return None

        # #445: resolve breakout child port name to parent physical cage name.
        cage_name = self._parent_cage_name(port_name)

        # Deduplicate: skip if we already placed a transceiver in this bay this run.
        dedup_key = (device.pk, cage_name)
        if dedup_key in self._placed_switch_xcvr_bays:
            return None

        from dcim.models import ModuleBay, Module

        bay = ModuleBay.objects.filter(device=device, name=cage_name).first()
        if bay is None:
            self._bay_placement_errors.append({
                'error_type': 'missing_switch_bay',
                'device': device.name,
                'port': cage_name,
                'zone': zone.zone_name,
                'hint': 'Run populate_transceiver_bays to add ModuleBayTemplates to switch DeviceTypes.',
            })
            return None

        existing = Module.objects.filter(device=device, module_bay=bay).first()
        if existing is not None:
            if existing.module_type_id == xcvr_mt.pk:
                self._placed_switch_xcvr_bays.add(dedup_key)
                return existing
            existing.delete()

        module = Module(
            device=device,
            module_bay=bay,
            module_type=xcvr_mt,
            status='planned',
            serial=_truncate_for_field(f'{device.name}-{cage_name}', _MAX_MODULE_SERIAL_LENGTH),
        )
        module.custom_field_data = {'hedgehog_plan_id': str(self.plan.pk)}
        module.save()
        self._placed_switch_xcvr_bays.add(dedup_key)
        return module

    def _get_module_interface_by_port_index(
        self,
        device: Device,
        module,
        port_index: int,
    ) -> 'Interface':
        """
        Get Module interface by port index (DIET-173 Phase 5).

        Retrieves the interface at the specified port_index from the Module.
        Interfaces are sorted by name (natural order) to ensure consistent
        zero-based indexing (p0=index 0, p1=index 1, etc.).

        Args:
            device: Server Device instance
            module: Module instance
            port_index: Zero-based port index

        Returns:
            Interface instance at port_index

        Raises:
            ValidationError: If port_index exceeds available interfaces
        """
        from dcim.models import Interface

        # Get all interfaces for this Module, sorted by name with natural ordering
        # Use Python sorting with natural key to handle multi-digit numbers correctly
        # (e.g., port1, port2, ..., port10, not port1, port10, port2)
        import re

        def natural_sort_key(iface):
            """Extract numeric parts for natural sorting (port1, port2, ..., port10)"""
            parts = re.split(r'(\d+)', iface.name)
            return [int(p) if p.isdigit() else p.lower() for p in parts]

        module_interfaces = sorted(
            Interface.objects.filter(
                device=device,
                module=module
            ),
            key=natural_sort_key
        )

        if not module_interfaces:
            raise ValidationError(
                f"No interfaces found for Module {module.module_type} on device {device.name}. "
                f"Module may not have instantiated interfaces yet."
            )

        if port_index >= len(module_interfaces):
            raise ValidationError(
                f"Port index {port_index} exceeds available interfaces (0-{len(module_interfaces) - 1}) "
                f"on Module {module.module_type}."
            )

        return module_interfaces[port_index]

    def _render_device_name_for_switch_class(self, switch_class, index: int) -> str:
        """Helper: render a device name for a given switch_class and 1-based index."""
        return self._render_device_name(
            category=self._resolve_switch_category(switch_class.hedgehog_role),
            class_id=switch_class.switch_class_id,
            index=index,
            fabric=switch_class.fabric_name or "",
            role=switch_class.hedgehog_role or "",
        )

    def _compute_cables_per_pair(self, fabric_name: str, total_switches: int, mesh_classes: list) -> int:
        """
        Return how many parallel cables to create per switch pair in a mesh fabric.

        2-switch mesh: cables_per_pair = total mesh ports per switch (all ports connect
        to the single peer).

        3-switch mesh: cables_per_pair = total mesh ports // 2 (ports split evenly across
        the two peer connections each switch participates in).

        Raises ValidationError if:
        - mesh zone port counts differ across switch classes (asymmetric capacity)
        - 3-switch capacity is not divisible by 2
        """
        from netbox_hedgehog.choices import PortZoneTypeChoices
        from netbox_hedgehog.services.port_specification import PortSpecification

        port_counts = []
        for sc in mesh_classes:
            mesh_zones = list(sc.port_zones.filter(
                zone_type=PortZoneTypeChoices.MESH
            ).order_by('priority', 'zone_name'))
            total = sum(
                len(PortSpecification(z.port_spec).parse())
                * ((z.breakout_option.logical_ports or 1) if z.breakout_option else 1)
                for z in mesh_zones
            )
            port_counts.append(total)

        if len(set(port_counts)) > 1:
            raise ValidationError(
                f"Mesh fabric '{fabric_name}' has asymmetric mesh zone capacity across "
                f"switch classes: {port_counts}. All switch classes must contribute the "
                f"same number of mesh ports."
            )

        port_count = port_counts[0] if port_counts else 0

        if total_switches == 2:
            return port_count

        # 3-switch: ports must split evenly across 2 peer connections
        if port_count % 2 != 0:
            raise ValidationError(
                f"Mesh fabric '{fabric_name}' has {port_count} mesh port(s) per switch, "
                f"which is not divisible by 2. A 3-switch mesh requires an even number "
                f"of mesh ports so they can be split evenly across both peer connections."
            )
        return port_count // 2

    def _create_mesh_connections(self, plan, switch_devices: dict[str, Device]):
        """
        Allocate mesh links for all explicit mesh fabrics and create NetBox cables.

        Returns:
            tuple(list[Interface], list[Cable]) — mesh interfaces and cables created,
            for inclusion in the caller's tagging/counting/cleanup lifecycle.

        For each fabric where switch classes have topology_mode='mesh':
        1. Hard-validates that fabric switch total is 2 or 3.
        2. Hard-validates that each switch class has at least one MESH-type zone.
        3. Hard-validates that each MESH zone has enough ports (n_switches-1 per switch).
        4. Calls allocate_mesh_links() to get/update PlanMeshLink rows.
        5. For each PlanMeshLink, locates the two switch devices by name.
        6. Allocates one MESH-zone port from each device (no fallback).
        7. Creates a Cable between those interfaces.
        8. Stores the chosen port names back on the PlanMeshLink.
        """
        from netbox_hedgehog.utils.mesh_allocator import allocate_mesh_links
        from netbox_hedgehog.choices import TopologyModeChoices
        from netbox_hedgehog.services.port_specification import PortSpecification

        mesh_interfaces = []
        mesh_cables = []

        fabric_names = list(
            plan.switch_classes.filter(
                topology_mode=TopologyModeChoices.MESH,
            ).values_list('fabric_name', flat=True).distinct()
        )

        for fabric_name in fabric_names:
            mesh_classes = list(plan.switch_classes.filter(
                fabric_name=fabric_name,
                topology_mode=TopologyModeChoices.MESH,
            ))
            total_switches = sum(sc.effective_quantity for sc in mesh_classes)

            # Hard validation 1: fabric switch count must be 2 or 3
            if total_switches not in (2, 3):
                raise ValidationError(
                    f"Mesh fabric '{fabric_name}' has {total_switches} switches; "
                    f"mesh requires exactly 2 or 3."
                )

            ports_needed_per_switch = total_switches - 1  # 1 for 2-switch, 2 for 3-switch

            # Hard validation 2 & 3: each switch class must have a MESH zone with
            # enough ports to connect to all other mesh switches.
            for sc in mesh_classes:
                mesh_zones = list(sc.port_zones.filter(
                    zone_type=PortZoneTypeChoices.MESH
                ).order_by('priority', 'zone_name'))
                if not mesh_zones:
                    raise ValidationError(
                        f"Mesh switch class '{sc.switch_class_id}' in fabric '{fabric_name}' "
                        f"has no MESH-type port zones defined. "
                        f"Add a zone with zone_type=MESH before generating."
                    )
                total_mesh_ports = sum(
                    len(PortSpecification(z.port_spec).parse()) for z in mesh_zones
                )
                if total_mesh_ports < ports_needed_per_switch:
                    raise ValidationError(
                        f"Mesh switch class '{sc.switch_class_id}' in fabric '{fabric_name}' "
                        f"has only {total_mesh_ports} MESH zone port(s) but needs "
                        f"{ports_needed_per_switch} (for a {total_switches}-switch mesh)."
                    )

            cables_per_pair = self._compute_cables_per_pair(
                fabric_name, total_switches, mesh_classes
            )

            mesh_links = allocate_mesh_links(
                plan,
                fabric_name,
                render_device_name_fn=self._render_device_name_for_switch_class,
            )

            for mesh_link in mesh_links:
                device_a = switch_devices.get(mesh_link.leaf1_name)
                device_b = switch_devices.get(mesh_link.leaf2_name)
                if device_a is None or device_b is None:
                    raise ValidationError(
                        f"Mesh link {mesh_link.leaf1_name}↔{mesh_link.leaf2_name}: "
                        f"one or both switch devices not found."
                    )

                switch_class_a = mesh_link.switch_class_a
                switch_class_b = mesh_link.switch_class_b

                def _pick_mesh_interfaces(device, switch_class, count):
                    """Allocate count ports from MESH zones; returns list of Interface."""
                    mesh_zones = list(switch_class.port_zones.filter(
                        zone_type=PortZoneTypeChoices.MESH
                    ).order_by('priority', 'zone_name')) if switch_class else []

                    if not mesh_zones:
                        raise ValidationError(
                            f"Device '{device.name}': switch class '{switch_class.switch_class_id}' "
                            f"has no MESH-type port zones."
                        )

                    ports = self._allocate_ports_for_zones(device.name, mesh_zones, count=count)
                    if not ports:
                        raise ValidationError(
                            f"Device '{device.name}': no available ports in MESH zones of "
                            f"switch class '{switch_class.switch_class_id}'. "
                            f"Add more ports to the MESH zone for this fabric size."
                        )

                    ifaces = []
                    for zone, port in ports:
                        iface = self._get_or_create_interface(
                            device=device,
                            name=port.name,
                            interfaces=mesh_interfaces,
                            custom_fields={
                                'hedgehog_plan_id': str(plan.pk),
                                'hedgehog_zone': zone.zone_name,
                                'hedgehog_physical_port': port.physical_port,
                                'hedgehog_breakout_index': port.breakout_index,
                            },
                            interface_type=self._interface_type_for_zone(zone),
                        )
                        self._create_switch_transceiver_module(device, port.name, zone)
                        ifaces.append(iface)
                    return ifaces

                ifaces_a = _pick_mesh_interfaces(device_a, switch_class_a, cables_per_pair)
                ifaces_b = _pick_mesh_interfaces(device_b, switch_class_b, cables_per_pair)

                first_iface_a = None
                first_iface_b = None
                for iface_a, iface_b in zip(ifaces_a, ifaces_b):
                    cable = Cable(
                        a_terminations=[iface_a],
                        b_terminations=[iface_b],
                    )
                    cable.custom_field_data = {
                        'hedgehog_plan_id': str(plan.pk),
                    }
                    cable.save()
                    mesh_cables.append(cable)
                    if first_iface_a is None:
                        first_iface_a = iface_a
                        first_iface_b = iface_b

                # Store first allocated port names back on PlanMeshLink
                mesh_link.leaf1_port = first_iface_a.name
                mesh_link.leaf2_port = first_iface_b.name
                mesh_link.save(update_fields=['leaf1_port', 'leaf2_port'])

                if self.logger:
                    self.logger.info(
                        f"Mesh cables created ({cables_per_pair}): "
                        f"{mesh_link.leaf1_name}/{first_iface_a.name} ↔ "
                        f"{mesh_link.leaf2_name}/{first_iface_b.name} (first port)"
                    )

        return mesh_interfaces, mesh_cables

    @staticmethod
    def _generate_boot_mac(device_name: str) -> str:
        """
        Generate deterministic boot MAC address for switch devices.

        Uses locally administered MAC address range (02:00:00:xx:xx:xx)
        with device name for determinism (stable across regenerations).

        Args:
            device_name: NetBox device name (ensures same device = same MAC)

        Returns:
            MAC address string in format "02:00:00:xx:xx:xx"
        """
        import hashlib

        # Hash device name for deterministic MAC generation
        # Using name ensures stability even if device ordering changes
        hash_bytes = hashlib.sha256(device_name.encode()).digest()

        # Locally administered MAC: bit 1 of first octet = 1 (0x02)
        # Unicast: bit 0 of first octet = 0
        mac_bytes = bytes([0x02]) + hash_bytes[1:6]

        return ':'.join(f'{b:02x}' for b in mac_bytes)
