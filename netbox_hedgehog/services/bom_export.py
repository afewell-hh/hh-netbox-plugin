"""
Plan-scoped BOM export service.

Aggregates generated Module inventory into procurement-ready BOM line items.
Read-only — does not touch generation, models, or CustomField definitions.

DAC/AOC rule: switch-side cable-assembly modules are suppressed from line_items
and counted in suppressed_switch_cable_assembly_count for auditability.
"""
from __future__ import annotations

from dataclasses import dataclass

from dcim.models import Device, Module

from .rack_policy import require_pooled_plan

_CABLE_ASSEMBLY_MEDIUMS = frozenset({'DAC', 'ACC'})
_CABLE_ASSEMBLY_TYPES = frozenset({'DAC', 'ACC', 'AOC'})


def _render_gearbox(value) -> str:
    """Render gearbox_present for CSV: True->'true', False->'false', None->'Unknown'."""
    if value is None:
        return 'Unknown'
    return 'true' if value else 'false'

_SECTION_ORDER = {'nic': 0, 'server_transceiver': 1, 'switch_transceiver': 2}
_DEVICE_SECTION_ORDER = {'server': 0, 'switch': 1}


@dataclass(frozen=True)
class BOMLineItem:
    section: str
    module_type_id: int
    module_type_model: str
    module_type_description: str
    manufacturer: str
    quantity: int
    cage_type: str | None
    medium: str | None
    connector: str | None
    standard: str | None
    reach_class: str | None
    wavelength_nm: int | None
    lane_count: int | None
    host_serdes_gbps_per_lane: int | None
    optical_lane_pattern: str | None
    gearbox_present: bool | None
    cable_assembly_type: str | None
    breakout_topology: str | None
    is_cable_assembly: bool


@dataclass(frozen=True)
class BaseDeviceBOMLineItem:
    section: str
    role: str
    hedgehog_class: str
    manufacturer_name: str
    device_type_model: str
    quantity: int


@dataclass(frozen=True)
class PlanBOM:
    plan_id: int
    plan_name: str
    generated_at: str
    line_items: tuple
    base_device_items: tuple
    suppressed_switch_cable_assembly_count: int
    link_items: tuple = ()

    @property
    def base_device_total_qty(self) -> int:
        return sum(item.quantity for item in self.base_device_items)

    @property
    def module_total_qty(self) -> int:
        return sum(item.quantity for item in self.line_items)


def get_plan_bom(plan, *, include_links=False) -> PlanBOM:
    """Return an aggregated BOM for a generated plan.

    Modules are scoped via device__custom_field_data__hedgehog_plan_id.
    Switch-side DAC/ACC modules are suppressed; count preserved for audit.
    """
    require_pooled_plan(plan)
    plan_id = str(plan.pk)
    modules = Module.objects.filter(
        device__custom_field_data__hedgehog_plan_id=plan_id,
    ).select_related(
        'device', 'device__role',
        'module_bay',
        'module_type', 'module_type__manufacturer',
    )

    counts: dict[tuple, int] = {}
    meta: dict[tuple, dict] = {}
    suppressed = 0
    included_module_ids = set()

    for module in modules:
        section = _classify_module(module)
        attrs = module.module_type.attribute_data or {}
        medium = attrs.get('medium')
        cable_assembly_type = attrs.get('cable_assembly_type')
        is_cable_assembly = (
            medium in _CABLE_ASSEMBLY_MEDIUMS
            or cable_assembly_type in _CABLE_ASSEMBLY_TYPES
        )

        if section == 'switch_transceiver' and is_cable_assembly:
            suppressed += 1
            continue

        included_module_ids.add(module.pk)
        key = (section, module.module_type_id)
        counts[key] = counts.get(key, 0) + 1
        if key not in meta:
            mfr_obj = module.module_type.manufacturer
            meta[key] = {
                'module_type_model': module.module_type.model,
                'module_type_description': (module.module_type.description or '').strip(),
                'manufacturer': mfr_obj.name if mfr_obj else '',
                'cage_type': attrs.get('cage_type'),
                'medium': medium,
                'connector': attrs.get('connector'),
                'standard': attrs.get('standard'),
                'reach_class': attrs.get('reach_class'),
                'wavelength_nm': attrs.get('wavelength_nm'),
                'lane_count': attrs.get('lane_count'),
                'host_serdes_gbps_per_lane': attrs.get('host_serdes_gbps_per_lane'),
                'optical_lane_pattern': attrs.get('optical_lane_pattern'),
                'gearbox_present': attrs.get('gearbox_present'),
                'cable_assembly_type': cable_assembly_type,
                'breakout_topology': attrs.get('breakout_topology'),
                'is_cable_assembly': is_cable_assembly,
            }

    def _sort_key(item):
        sec, mt_id = item
        m = meta[item]
        return (_SECTION_ORDER.get(sec, 99), m['manufacturer'], m['module_type_model'])

    line_items = tuple(
        BOMLineItem(
            section=section,
            module_type_id=mt_id,
            quantity=counts[(section, mt_id)],
            **meta[(section, mt_id)],
        )
        for (section, mt_id) in sorted(counts.keys(), key=_sort_key)
    )

    base_device_items = _aggregate_base_devices(plan)

    gs = getattr(plan, 'generation_state', None)
    generated_at = gs.generated_at.isoformat() if gs else ''

    if include_links:
        from netbox_hedgehog.services.physical_link_bom import collect_plan_links
        link_items = collect_plan_links(plan, included_module_ids)
    else:
        link_items = ()

    return PlanBOM(
        plan_id=plan.pk,
        plan_name=plan.name,
        generated_at=generated_at,
        line_items=line_items,
        base_device_items=base_device_items,
        suppressed_switch_cable_assembly_count=suppressed,
        link_items=link_items,
    )


def _aggregate_base_devices(plan) -> tuple:
    """Aggregate generated devices by (section, role_slug, hedgehog_class, manufacturer, device_type_model)."""
    plan_id = str(plan.pk)
    devices = Device.objects.filter(
        custom_field_data__hedgehog_plan_id=plan_id,
    ).select_related('role', 'device_type', 'device_type__manufacturer')

    counts: dict[tuple, int] = {}
    meta: dict[tuple, dict] = {}

    for device in devices:
        role_slug = device.role.slug
        section = 'server' if role_slug == 'server' else 'switch'
        hedgehog_class = device.custom_field_data.get('hedgehog_class', '') or ''
        mfr_obj = device.device_type.manufacturer
        manufacturer_name = mfr_obj.name if mfr_obj else ''
        device_type_model = device.device_type.model

        key = (section, role_slug, hedgehog_class, manufacturer_name, device_type_model)
        counts[key] = counts.get(key, 0) + 1
        if key not in meta:
            meta[key] = {
                'role': role_slug,
                'hedgehog_class': hedgehog_class,
                'manufacturer_name': manufacturer_name,
                'device_type_model': device_type_model,
            }

    def _sort_key(item):
        section, role_slug, hedgehog_class, manufacturer_name, device_type_model = item
        return (
            _DEVICE_SECTION_ORDER.get(section, 99),
            hedgehog_class,
            manufacturer_name,
            device_type_model,
        )

    return tuple(
        BaseDeviceBOMLineItem(
            section=key[0],
            quantity=counts[key],
            **meta[key],
        )
        for key in sorted(counts.keys(), key=_sort_key)
    )


def render_bom_csv(bom: PlanBOM) -> str:
    """Return a CSV string for the given BOM, including the suppressed-count footer.

    Field order: section, module_type_model, module_type_description, hedgehog_class, manufacturer, quantity,
                 cage_type, medium, connector, standard, ...transceiver cols..., is_cable_assembly
    Base-device rows are prepended before module rows.
    Footer: # suppressed_switch_cable_assembly_count,N
    """
    import csv
    import io

    buf = io.StringIO()
    fieldnames = [
        'section', 'module_type_model', 'module_type_description', 'hedgehog_class', 'manufacturer', 'quantity',
        'cage_type', 'medium', 'connector', 'standard',
        'reach_class', 'wavelength_nm', 'host_lane_count', 'host_serdes_gbps_per_lane',
        'optical_lane_pattern', 'gearbox_present', 'cable_assembly_type', 'breakout_topology',
        'is_cable_assembly',
    ]
    writer = csv.DictWriter(buf, fieldnames=fieldnames, lineterminator='\n')
    writer.writeheader()
    for item in bom.base_device_items:
        writer.writerow({
            'section': item.section,
            'module_type_model': item.device_type_model,
            'module_type_description': '',
            'hedgehog_class': item.hedgehog_class,
            'manufacturer': item.manufacturer_name,
            'quantity': item.quantity,
            'cage_type': '', 'medium': '', 'connector': '', 'standard': '',
            'reach_class': '', 'wavelength_nm': '', 'host_lane_count': '',
            'host_serdes_gbps_per_lane': '', 'optical_lane_pattern': '',
            'gearbox_present': '', 'cable_assembly_type': '', 'breakout_topology': '',
            'is_cable_assembly': 'false',
        })
    for item in bom.line_items:
        writer.writerow({
            'section': item.section,
            'module_type_model': item.module_type_model,
            'module_type_description': item.module_type_description,
            'hedgehog_class': '',
            'manufacturer': item.manufacturer,
            'quantity': item.quantity,
            'cage_type': item.cage_type or '',
            'medium': item.medium or '',
            'connector': item.connector or '',
            'standard': item.standard or '',
            'reach_class': item.reach_class or '',
            'wavelength_nm': '' if item.wavelength_nm is None else item.wavelength_nm,
            'host_lane_count': '' if item.lane_count is None else item.lane_count,
            'host_serdes_gbps_per_lane': '' if item.host_serdes_gbps_per_lane is None else item.host_serdes_gbps_per_lane,
            'optical_lane_pattern': item.optical_lane_pattern or '',
            'gearbox_present': _render_gearbox(item.gearbox_present),
            'cable_assembly_type': item.cable_assembly_type or '',
            'breakout_topology': item.breakout_topology or '',
            'is_cable_assembly': 'true' if item.is_cable_assembly else 'false',
        })
    buf.write(f"# suppressed_switch_cable_assembly_count,{bom.suppressed_switch_cable_assembly_count}\n")
    return buf.getvalue()


@dataclass(frozen=True)
class PerDeviceBOMLineItem:
    device_name: str
    hedgehog_class: str
    device_role: str
    section: str
    module_type_id: int
    module_type_model: str
    manufacturer: str
    quantity: int
    cage_type: str | None
    medium: str | None
    connector: str | None
    standard: str | None
    reach_class: str | None
    wavelength_nm: int | None
    lane_count: int | None
    host_serdes_gbps_per_lane: int | None
    optical_lane_pattern: str | None
    gearbox_present: bool | None
    cable_assembly_type: str | None
    breakout_topology: str | None
    is_cable_assembly: bool


@dataclass(frozen=True)
class PlanBOMPerDevice:
    plan_id: int
    plan_name: str
    generated_at: str
    line_items: tuple
    suppressed_switch_cable_assembly_count: int


def get_plan_bom_by_device(plan) -> PlanBOMPerDevice:
    """Return a per-device BOM for a generated plan.

    Same query and suppression rules as get_plan_bom().
    Grouping key adds device_name, hedgehog_class, device_role — one row
    per (device_name, section, module_type_id) combination.
    """
    require_pooled_plan(plan)
    plan_id = str(plan.pk)
    modules = Module.objects.filter(
        device__custom_field_data__hedgehog_plan_id=plan_id,
    ).select_related(
        'device', 'device__role',
        'module_bay',
        'module_type', 'module_type__manufacturer',
    )

    counts: dict[tuple, int] = {}
    meta: dict[tuple, dict] = {}
    suppressed = 0

    for module in modules:
        section = _classify_module(module)
        attrs = module.module_type.attribute_data or {}
        medium = attrs.get('medium')
        cable_assembly_type = attrs.get('cable_assembly_type')
        is_cable_assembly = (
            medium in _CABLE_ASSEMBLY_MEDIUMS
            or cable_assembly_type in _CABLE_ASSEMBLY_TYPES
        )

        if section == 'switch_transceiver' and is_cable_assembly:
            suppressed += 1
            continue

        device_name = module.device.name
        hedgehog_class = module.device.custom_field_data.get('hedgehog_class', '')
        device_role = module.device.role.slug

        key = (device_name, hedgehog_class, device_role, section, module.module_type_id)
        counts[key] = counts.get(key, 0) + 1
        if key not in meta:
            mfr_obj = module.module_type.manufacturer
            meta[key] = {
                'module_type_model': module.module_type.model,
                'manufacturer': mfr_obj.name if mfr_obj else '',
                'cage_type': attrs.get('cage_type'),
                'medium': medium,
                'connector': attrs.get('connector'),
                'standard': attrs.get('standard'),
                'reach_class': attrs.get('reach_class'),
                'wavelength_nm': attrs.get('wavelength_nm'),
                'lane_count': attrs.get('lane_count'),
                'host_serdes_gbps_per_lane': attrs.get('host_serdes_gbps_per_lane'),
                'optical_lane_pattern': attrs.get('optical_lane_pattern'),
                'gearbox_present': attrs.get('gearbox_present'),
                'cable_assembly_type': cable_assembly_type,
                'breakout_topology': attrs.get('breakout_topology'),
                'is_cable_assembly': is_cable_assembly,
            }

    def _sort_key(key):
        device_name, hedgehog_class, device_role, section, mt_id = key
        m = meta[key]
        return (
            hedgehog_class,
            device_name,
            _SECTION_ORDER.get(section, 99),
            m['manufacturer'],
            m['module_type_model'],
        )

    line_items = tuple(
        PerDeviceBOMLineItem(
            device_name=key[0],
            hedgehog_class=key[1],
            device_role=key[2],
            section=key[3],
            module_type_id=key[4],
            quantity=counts[key],
            **meta[key],
        )
        for key in sorted(counts.keys(), key=_sort_key)
    )

    gs = getattr(plan, 'generation_state', None)
    generated_at = gs.generated_at.isoformat() if gs else ''

    return PlanBOMPerDevice(
        plan_id=plan.pk,
        plan_name=plan.name,
        generated_at=generated_at,
        line_items=line_items,
        suppressed_switch_cable_assembly_count=suppressed,
    )


def render_bom_per_device_csv(bom: PlanBOMPerDevice) -> str:
    """Return a CSV string for the per-device BOM.

    Field order: device_name, hedgehog_class, device_role, section,
                 module_type_model, manufacturer, quantity,
                 cage_type, medium, connector, standard, is_cable_assembly
    Footer: # suppressed_switch_cable_assembly_count,N
    """
    import csv
    import io

    buf = io.StringIO()
    fieldnames = [
        'device_name', 'hedgehog_class', 'device_role',
        'section', 'module_type_model', 'manufacturer', 'quantity',
        'cage_type', 'medium', 'connector', 'standard',
        'reach_class', 'wavelength_nm', 'host_lane_count', 'host_serdes_gbps_per_lane',
        'optical_lane_pattern', 'gearbox_present', 'cable_assembly_type', 'breakout_topology',
        'is_cable_assembly',
    ]
    writer = csv.DictWriter(buf, fieldnames=fieldnames, lineterminator='\n')
    writer.writeheader()
    for item in bom.line_items:
        writer.writerow({
            'device_name': item.device_name,
            'hedgehog_class': item.hedgehog_class,
            'device_role': item.device_role,
            'section': item.section,
            'module_type_model': item.module_type_model,
            'manufacturer': item.manufacturer,
            'quantity': item.quantity,
            'cage_type': item.cage_type or '',
            'medium': item.medium or '',
            'connector': item.connector or '',
            'standard': item.standard or '',
            'reach_class': item.reach_class or '',
            'wavelength_nm': '' if item.wavelength_nm is None else item.wavelength_nm,
            'host_lane_count': '' if item.lane_count is None else item.lane_count,
            'host_serdes_gbps_per_lane': '' if item.host_serdes_gbps_per_lane is None else item.host_serdes_gbps_per_lane,
            'optical_lane_pattern': item.optical_lane_pattern or '',
            'gearbox_present': _render_gearbox(item.gearbox_present),
            'cable_assembly_type': item.cable_assembly_type or '',
            'breakout_topology': item.breakout_topology or '',
            'is_cable_assembly': 'true' if item.is_cable_assembly else 'false',
        })
    buf.write(f"# suppressed_switch_cable_assembly_count,{bom.suppressed_switch_cable_assembly_count}\n")
    return buf.getvalue()


def _classify_module(module) -> str:
    """Single classification authority for BOM section assignment."""
    if module.module_bay.module_id is not None:
        return 'server_transceiver'
    if module.device.role.slug == 'server':
        return 'nic'
    return 'switch_transceiver'
